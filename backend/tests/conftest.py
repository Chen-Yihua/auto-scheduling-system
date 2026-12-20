import os
import pytest
import pytest_asyncio
from cryptography.fernet import Fernet

# 測試一律用下面的假值，不沿用本機 .env 或 shell 的設定，測試才不會碰到真的服務
# 加密用的金鑰每次測試隨機產生即可，不影響 production（production 由環境變數注入）
os.environ["SECRET_ENCRYPTION_KEY"] = Fernet.generate_key().decode()

# Gemini client 由下面的 fixture 建立；測試會替換模型呼叫，不會真的打 Gemini
os.environ["GEMINI_API_KEY"] = "test-gemini-key"

# core.user_login 在 import 時就檢查這兩個變數；測試不會真的打 Clerk，給假值即可
os.environ["CLERK_JWKS_URL"] = "https://test.clerk.invalid/.well-known/jwks.json"
os.environ["CLERK_ISSUER"] = "https://test.clerk.invalid"

# 關掉全域限流，避免測試短時間內重複呼叫被擋；限流本身在 test_rate_limit.py 用獨立的 Limiter 測試
os.environ["DISABLE_RATE_LIMIT"] = "true"
# 空字串代表不用 Redis，改用記憶體快取
os.environ["REDIS_URL"] = ""

from pymongo import AsyncMongoClient, uri_parser
from pymongo.errors import PyMongoError
from core import cache, database
from services import task_inference
from services.google import calendar_client
from routers import pr_review_webhook

# 測試用的 MongoDB 由 scripts/start_test_mongo.sh 啟動；交易需要 replica set，所以不能用 mongomock 之類的假資料庫
TEST_MONGO_URI = os.environ.get("TEST_MONGO_URI", "mongodb://127.0.0.1:27019/?directConnection=true")
TEST_DB_NAME = "auto_scheduling_test"
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}

# 每個測試開始前會刪光資料，連到本機以外的資料庫（例如誤設成正式環境）就停下來
_hosts = {host for host, _ in uri_parser.parse_uri(TEST_MONGO_URI)["nodelist"]}
if not _hosts <= _LOCAL_HOSTS:
    raise RuntimeError(f"TEST_MONGO_URI 只能連本機，目前是 {sorted(_hosts)}")

# 在收集測試檔之前就換成測試資料庫：測試檔裡的 `from core.database import db` 在 import 時就會讀取 db
# 和正式環境一樣設 tz_aware，讀出的 datetime 才帶 UTC 時區
test_client = AsyncMongoClient(TEST_MONGO_URI, tz_aware=True, serverSelectionTimeoutMS=3000)
test_db = test_client[TEST_DB_NAME]
database.client = test_client
database.db = test_db

@pytest_asyncio.fixture(scope="session", autouse=True)
async def override_mongodb():
    try:
        hello = await test_client.admin.command("hello")
    except PyMongoError as e:
        pytest.exit(f"連不到測試用的 MongoDB（{TEST_MONGO_URI}），先執行 backend/scripts/start_test_mongo.sh：{e}", returncode=1)
    if "setName" not in hello:
        pytest.exit("測試用的 MongoDB 不是 replica set，交易無法使用；用 backend/scripts/start_test_mongo.sh 啟動", returncode=1)

    # 測試不經過 app 的 lifespan，Gemini client 要在這裡建立
    task_inference.open_client()
    pr_review_webhook.open_client()

    # 不能刪：每次讀 db.<名稱> 都回新的 collection 物件，先固定下來，測試 monkeypatch 某個 collection 的方法才會生效
    for name in ("linkedAccounts", "users", "manual_tasks", "googleCalendarTokens",
                 "github_issues", "jira_issues", "moodle_assignments"):
        setattr(database.db, name, test_db[name])

    # 清掉上次跑完留下的資料，再建好和正式環境相同的索引：每個測試只清資料、不刪索引，看到的索引才都一樣
    await test_client.drop_database(TEST_DB_NAME)
    await database.ensure_indexes()

    yield

    if pr_review_webhook.client is not None:
        await pr_review_webhook.close_client()
    task_inference.close_client()
    await test_client.close()
    database.client = None
    database.db = None


@pytest_asyncio.fixture(autouse=True)
async def isolate_test_database(override_mongodb):
    """整個測試共用一個測試資料庫和記憶體快取；每個測試開始前清空，測試結果才不會受執行順序影響。"""
    # 不用 drop：每個測試都重建 collection 與索引，整套測試會慢一半以上
    for name in await database.db.list_collection_names():
        await database.db[name].delete_many({})
    cache._memory_store.clear()


@pytest.fixture(autouse=True)
def no_google_retry_delay(monkeypatch):
    """Google 請求重試時不實際等待。"""
    async def no_wait(seconds):
        pass

    monkeypatch.setattr(calendar_client, "_sleep", no_wait)


@pytest.fixture
def no_sync_after_link(monkeypatch):
    """
    連結或更新帳號後的同步換成假的，記錄被同步的 (平台, 使用者)。
    沒換掉的話會用測試的假憑證真的去抓 GitHub、Jira、開 Chrome 登入 Moodle。
    連結後的同步本身由 integration/test_linked_account_sync_scenario.py 負責。
    """
    import crud.linked_account as linked_account_crud
    from platforms.linked_account_sync import SyncOutcome, SyncResult

    calls = []

    async def fake_sync(platform, clerk_id):
        calls.append((platform.name, clerk_id))
        return SyncResult(SyncOutcome.SUCCEEDED)

    monkeypatch.setattr(linked_account_crud, "sync_account", fake_sync)
    return calls


def _fake_login(app, sub: str) -> dict:
    """
    用 dependency_overrides 假裝 sub 已登入。
    和真的 get_current_clerk_user 一樣把使用者 id 存進 request.state，限流才會依使用者計算。
    """
    from fastapi import Request
    from core.user_login import get_current_clerk_user

    user = {"sub": sub}

    async def fake_get_current_clerk_user(request: Request):
        request.state.clerk_user_id = sub
        return user

    app.dependency_overrides[get_current_clerk_user] = fake_get_current_clerk_user
    return user


@pytest.fixture
def logged_in_user():
    """
    用 dependency_overrides 假裝已登入。
    寫成 fixture 才能保證測試失敗時也會清掉，否則會影響後面驗證「未登入被擋」的測試。
    """
    from main import app

    user = _fake_login(app, "test_user_123")
    yield user
    app.dependency_overrides.clear()


@pytest.fixture
def login_as(logged_in_user):
    """換成另一個使用者登入，回傳 login_as(sub)；結束時由 logged_in_user 清掉。"""
    from main import app

    return lambda sub: _fake_login(app, sub)


@pytest.fixture
def enabled_rate_limit():
    """開啟全域限流（conftest 預設關閉）；測試前後都清空次數。"""
    from core.rate_limit import limiter

    limiter.reset()
    limiter.enabled = True
    yield
    limiter.enabled = False
    limiter.reset()
