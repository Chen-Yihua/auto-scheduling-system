"""POST /internal/scheduled-sync：密鑰驗證、所有帳號逐一同步、失敗不影響其他帳號、回應只有筆數。"""
import logging
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from httpx import AsyncClient
from httpx._transports.asgi import ASGITransport
from pymongo.errors import PyMongoError

import routers.scheduled_sync as scheduled_sync_router
from core.credential_crypto import encrypt_secret
from core.database import db
from main import app
from platforms.github import GITHUB
from platforms.jira import JIRA
from platforms.moodle import MOODLE
from platforms.platform_fetch_retry import NonRetryableError
from tests.integration.platform_http_fakes import skip_retry_delay
from tests.unit.sync_fakes import FakeLookup

SECRET = "scheduler-test-secret"
AUTH = {"Authorization": f"Bearer {SECRET}"}
USERS = ["sched-u1", "sched-u2", "sched-u3"]
CATEGORY_USERS = ["ok", "fails", "superseded", "unlinked", "unlinked-writing", "incomplete", "db-error"]
PAST = datetime(2026, 1, 1, tzinfo=timezone.utc)

# 每個平台用憑證認出是哪個使用者，抓到的項目 id 帶上使用者，才看得出寫到誰身上
PLATFORM_FIELDS = {
    "github": lambda uid: {"apiKey": f"token-{uid}"},
    "jira": lambda uid: {"apiKey": f"token-{uid}", "domain": "team.atlassian.net"},
    "moodle": lambda uid: {"username": uid, "password": f"token-{uid}"},
}
SECRET_FIELD = {"github": "apiKey", "jira": "apiKey", "moodle": "password"}


def _user_of(credentials: dict) -> str:
    secret = credentials.get("token") or credentials.get("api_key") or credentials.get("password") or ""
    return secret.removeprefix("token-")


@pytest_asyncio.fixture(autouse=True)
async def isolated_accounts(monkeypatch):
    monkeypatch.setattr(scheduled_sync_router, "SCHEDULED_SYNC_SECRET", SECRET)
    skip_retry_delay(monkeypatch)
    # 不在清單裡的項目逐筆查詢的結果是「刪除」；不能真的連平台
    FakeLookup().install(monkeypatch, GITHUB, JIRA)


async def _link(uid: str, platform: str, **extra) -> None:
    fields = PLATFORM_FIELDS[platform](uid)
    secret_field = SECRET_FIELD[platform]
    fields[secret_field] = encrypt_secret(fields[secret_field])
    await db.linkedAccounts.insert_one({
        "_id": f"{uid}_{platform}", "clerk_id": uid, "platform": platform, "status": "connected",
        "username": uid, "link_id": f"link-{uid}-{platform}", **fields, **extra,
    })


class _OnDeleteMissing:
    """寫項目的交易走到刪除平台上已不存在的項目時，對指定的使用者先執行動作（刪帳號、丟例外）。"""

    def __init__(self, inner, actions: dict):
        self._inner = inner
        self._actions = actions

    def __getattr__(self, name):
        return getattr(self._inner, name)

    async def delete_one(self, filter, *args, **kwargs):
        action = self._actions.get(filter.get("user_id"))
        if action is not None:
            await action()
        return await self._inner.delete_one(filter, *args, **kwargs)


def _fetch_by_user(monkeypatch, platform, behaviours: dict | None = None, calls: list | None = None):
    """依使用者決定回傳的項目或丟出的例外；沒列的使用者回一筆 id 為 "<uid>-<平台>" 的項目。"""
    behaviours = behaviours or {}

    async def fetch(credentials):
        uid = _user_of(credentials)
        if calls is not None:
            calls.append(uid)
        behaviour = behaviours.get(uid)
        if isinstance(behaviour, Exception):
            raise behaviour
        if callable(behaviour):
            return await behaviour()
        return [{"id": f"{uid}-{platform.name}", "platform_title": f"{uid} 的項目", "number": 1,
                 "platform_status": "open", "platform_url": "https://example.com", "key": "K-1", "course_name": "課"}]

    monkeypatch.setattr(platform, "fetch_items", fetch)


async def _post(headers: dict | None = None):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        return await ac.post("/internal/scheduled-sync", headers=headers or {})


# ---------- 密鑰驗證 ----------

@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [
    {},
    {"Authorization": "Bearer wrong-secret"},
    {"Authorization": SECRET},
    {"Authorization": f"Token {SECRET}"},
    {"Authorization": "Bearer "},
    {"Authorization": "Bearer"},
], ids=["missing", "wrong-secret", "no-scheme", "other-scheme", "empty-after-bearer", "bearer-only"])
async def test_rejects_bad_authorization_without_syncing(monkeypatch, headers):
    """AC6：沒帶 Authorization、密鑰錯誤、格式不是 Bearer <值>、Bearer 後面是空的 → 401，而且不同步任何帳號。"""
    await _link("sched-u1", "github")
    calls = []
    _fetch_by_user(monkeypatch, GITHUB, calls=calls)

    res = await _post(headers)

    assert res.status_code == 401
    assert res.json()["error_code"] == "UNAUTHENTICATED"
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("server_secret", [None, ""], ids=["unset", "empty-string"])
@pytest.mark.parametrize("headers", [{"Authorization": "Bearer "}, {"Authorization": "Bearer anything"}, {}],
                         ids=["empty-bearer", "some-value", "missing"])
async def test_rejects_everything_when_server_secret_not_configured(monkeypatch, server_secret, headers):
    """AC7：後端沒設定 SCHEDULED_SYNC_SECRET 或是空字串時，不論帶什麼都回 401，也不同步。"""
    monkeypatch.setattr(scheduled_sync_router, "SCHEDULED_SYNC_SECRET", server_secret)
    await _link("sched-u1", "github")
    calls = []
    _fetch_by_user(monkeypatch, GITHUB, calls=calls)

    res = await _post(headers)

    assert res.status_code == 401
    assert calls == []


# ---------- 同步所有帳號 ----------

@pytest.mark.asyncio
async def test_syncs_every_linked_platform_of_every_user(monkeypatch):
    """AC5、AC14、AC70：帶正確密鑰時，每個使用者的每個已連結平台都同步並寫進資料庫；回應只有三個筆數。"""
    for uid in USERS[:2]:
        for platform in ("github", "jira", "moodle"):
            await _link(uid, platform)
    for platform in (GITHUB, JIRA, MOODLE):
        _fetch_by_user(monkeypatch, platform)

    res = await _post(AUTH)

    assert res.status_code == 200
    assert res.json() == {"succeeded": 6, "failed": 0, "skipped": 0}
    for uid in USERS[:2]:
        for platform in (GITHUB, JIRA, MOODLE):
            assert await platform.collection.find_one({"user_id": uid, "id": f"{uid}-{platform.name}"}) is not None
            account = await db.linkedAccounts.find_one({"_id": f"{uid}_{platform.name}"})
            assert account is not None and account["last_synced_at"] is not None


@pytest.mark.asyncio
async def test_failed_accounts_do_not_stop_others_and_keep_their_items(monkeypatch, caplog):
    """AC8、AC9、AC10、AC11、AC12：一個帳號憑證失效、一個未預期的例外，第三個仍同步；失敗帳號的項目不變、
    連結保留、log 記下使用者 id、平台與 error_code，整個過程的 log 不含明文或密文憑證。"""
    for uid in USERS:
        await _link(uid, "github")
        await db.github_issues.insert_one({"id": f"old-{uid}", "platform_title": "舊資料", "user_id": uid})
    _fetch_by_user(monkeypatch, GITHUB, {
        "sched-u1": NonRetryableError("401 Unauthorized", error_code="REAUTH_REQUIRED"),
        "sched-u2": RuntimeError("unexpected bug"),
    })
    ciphertexts = [doc["apiKey"] async for doc in db.linkedAccounts.find({})]

    with caplog.at_level(logging.DEBUG):
        res = await _post(AUTH)

    assert res.json() == {"succeeded": 1, "failed": 2, "skipped": 0}
    assert await db.github_issues.find_one({"user_id": "sched-u3", "id": "sched-u3-github"}) is not None
    for uid in ("sched-u1", "sched-u2"):
        assert [d["id"] async for d in db.github_issues.find({"user_id": uid})] == [f"old-{uid}"]
    assert await db.linkedAccounts.find_one({"_id": "sched-u1_github"}) is not None
    failure_logs = [r.getMessage() for r in caplog.records if "sched-u1" in r.getMessage()]
    assert any("github" in m and "REAUTH_REQUIRED" in m for m in failure_logs)
    assert any("sched-u2" in r.getMessage() and "INTERNAL_ERROR" in r.getMessage() for r in caplog.records)
    for uid in USERS:
        assert f"token-{uid}" not in caplog.text
    for ciphertext in ciphertexts:
        assert ciphertext not in caplog.text


@pytest.mark.asyncio
async def test_undecryptable_account_is_skipped_and_others_continue(monkeypatch):
    """AC15：解密某個帳號的憑證失敗 → 算進 skipped、不改它的同步結果，並繼續處理其他帳號。"""
    await _link("sched-u1", "github", apiKey="encrypted-with-another-key", last_sync_error_code="UPSTREAM_ERROR",
                last_synced_at=PAST)
    await _link("sched-u2", "github")
    _fetch_by_user(monkeypatch, GITHUB)
    before = await db.linkedAccounts.find_one({"_id": "sched-u1_github"})

    res = await _post(AUTH)

    assert res.json() == {"succeeded": 1, "failed": 0, "skipped": 1}
    assert await db.linkedAccounts.find_one({"_id": "sched-u1_github"}) == before
    assert await db.github_issues.find_one({"user_id": "sched-u2"}) is not None


@pytest.mark.asyncio
async def test_syncing_one_user_does_not_touch_another_users_data(monkeypatch):
    """AC50：同步一個使用者時，另一個使用者的項目（即使 id 相同）與 linkedAccounts 欄位不變。"""
    await _link("sched-u1", "github")
    await _link("sched-u2", "github", apiKey="encrypted-with-another-key", last_synced_at=PAST)
    await db.github_issues.insert_one({"id": "shared-id", "platform_title": "u2 的項目", "user_id": "sched-u2"})
    await db.github_issues.insert_one({"id": "u2-only", "platform_title": "u2 獨有", "user_id": "sched-u2"})

    async def u1_items():
        return [{"id": "shared-id", "platform_title": "u1 的項目", "number": 1, "platform_status": "open",
                 "platform_url": "https://example.com"}]

    _fetch_by_user(monkeypatch, GITHUB, {"sched-u1": u1_items})
    u2_account_before = await db.linkedAccounts.find_one({"_id": "sched-u2_github"})
    u2_items_before = [d async for d in db.github_issues.find({"user_id": "sched-u2"})]

    await _post(AUTH)

    assert await db.linkedAccounts.find_one({"_id": "sched-u2_github"}) == u2_account_before
    assert [d async for d in db.github_issues.find({"user_id": "sched-u2"})] == u2_items_before


@pytest.mark.asyncio
async def test_each_result_is_counted_in_its_category(monkeypatch):
    """AC66、AC67、AC70、sync-transactions AC13：成功算 succeeded；抓取失敗（有舊資料）、寫入時資料庫出錯算 failed；被取代、帳號已變更（抓資料期間或寫入項目期間刪除）、憑證資料不完整算 skipped。"""
    future = datetime.now(timezone.utc) + timedelta(hours=1)
    await _link("ok", "github")
    await _link("fails", "github")
    await db.github_issues.insert_one({"id": "old", "platform_title": "舊資料", "user_id": "fails"})
    await _link("superseded", "github", sync_started_at=future)
    await _link("unlinked", "github")
    await _link("unlinked-writing", "github")
    await _link("incomplete", "github", apiKey="")
    await _link("db-error", "github")
    # 這兩個使用者的交易要刪掉平台上已不存在的項目
    for uid in ("unlinked-writing", "db-error"):
        await db.github_issues.insert_one({"id": "old", "platform_title": "平台上已刪除", "user_id": uid})

    async def unlink():
        await db.linkedAccounts.delete_one({"_id": "unlinked_github"})
        return []

    async def unlink_writing():
        await db.linkedAccounts.delete_one({"_id": "unlinked-writing_github"})

    async def database_error():
        raise PyMongoError("write failed")

    _fetch_by_user(monkeypatch, GITHUB, {
        "fails": NonRetryableError("401", error_code="REAUTH_REQUIRED"),
        "unlinked": unlink,
    })
    monkeypatch.setattr(db, "github_issues", _OnDeleteMissing(
        db.github_issues, {"unlinked-writing": unlink_writing, "db-error": database_error},
    ))

    res = await _post(AUTH)

    assert res.json() == {"succeeded": 1, "failed": 2, "skipped": 4}


# ---------- 限流 ----------

@pytest.mark.asyncio
async def test_ac5_ac6_ac7_sixth_call_in_an_hour_is_429_and_syncs_nothing(monkeypatch, enabled_rate_limit):
    """issue-100 AC5、AC6、AC7：同一個密鑰一小時內前 5 次回 200，第 6 次回 429 RATE_LIMITED，而且第 6 次不同步任何帳號。"""
    await _link("sched-u1", "github")
    calls = []
    _fetch_by_user(monkeypatch, GITHUB, calls=calls)

    responses = [await _post(AUTH) for _ in range(6)]

    assert [r.status_code for r in responses[:5]] == [200] * 5
    assert responses[5].status_code == 429
    assert responses[5].json()["error_code"] == "RATE_LIMITED"
    assert 60 < int(responses[5].headers["Retry-After"]) <= 3600  # 每小時的上限，不是每分鐘或每天
    assert calls == ["sched-u1"] * 5


@pytest.mark.asyncio
async def test_ac3_different_secrets_are_counted_separately(monkeypatch, enabled_rate_limit):
    """issue-100 AC3：沒有 Clerk 登入的請求照 Authorization header 計算，兩個不同的密鑰各呼叫 5 次都不回 429。"""
    _fetch_by_user(monkeypatch, GITHUB)
    wrong = {"Authorization": "Bearer wrong-secret"}

    statuses = []
    for headers in (AUTH, wrong):
        statuses += [(await _post(headers)).status_code for _ in range(5)]

    assert 429 not in statuses
    assert statuses == [200] * 5 + [401] * 5
