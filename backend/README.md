# Auto-Scheduling Backend（FastAPI + MongoDB）

本專案為自動排程系統的後端伺服器，使用 [FastAPI](https://fastapi.tiangolo.com/) 搭配 MongoDB 開發，支援 RESTful API 與 Swagger 文件，並具備良好的擴充性與結構化設計。

---

## 需求

- **Python 3.11**（CI 與 Docker 部署都用這個版本）
- **MongoDB**：MongoDB Atlas，或用 `--replSet` 啟動的 MongoDB（replica set）。階段與拖拉排序的寫入用交易（ADR 0008），交易需要 replica set，單機 MongoDB 不能用
- **Redis**（選用）：不設定就用記憶體，本機開發夠用
- **Chrome / Chromium 和 chromedriver**（選用）：只有要用 Moodle 帳號連結、作業同步時才需要，後端會用 Selenium 開 headless Chrome；正式環境的 Dockerfile 已內建。預設路徑是 `/usr/bin/chromium` 和 `/usr/bin/chromedriver`（Debian/Ubuntu 用 apt 安裝的位置），安裝在其他位置時用 `CHROME_BIN`、`CHROMEDRIVER_PATH` 指定

---

## 專案結構說明

```text
backend/
├── main.py                  # FastAPI app 入口（掛路由、CORS、rate limiter、錯誤處理、啟動時建索引）
├── requirements.txt         # 正式環境的套件（Docker image 只裝這份）
├── requirements-dev.txt     # 本機開發與 CI 用：正式環境套件 + 測試工具（pytest、pyright）
├── .env.example             # 環境變數範本（複製成 .env 並填值）
├── Dockerfile               # 正式環境用的 image（Cloud Run 部署用這個 build）
├── core/                    # 所有功能（登入、外部服務、任務、排程）共用、跟業務無關的基礎設施
│   ├── database.py          # Mongo 連線設定、啟動時建索引（ensure_indexes）
│   ├── user_login.py        # 系統使用者登入：驗證 Clerk JWT（取得 JWKS 失敗和 token 無效分開回應）
│   ├── credential_crypto.py # 外部服務憑證（平台 key、密碼、Google token）的加解密與遮罩
│   ├── cache.py             # 通用 TTL 快取（Redis，沒設定就退回記憶體）
│   ├── rate_limit.py        # 流量限制（slowapi），key 用 Authorization header 雜湊
│   ├── datetimes.py         # 時間一律轉成帶時區的 UTC
│   ├── errors.py            # 各層丟的例外，以及 error_code → 狀態碼的對照表（ADR 0005），唯一決定錯誤狀態碼的地方
│   ├── upstream_errors.py   # 外部服務（GitHub、Jira、Moodle、Google）的錯誤對應到哪個 error_code、給使用者看的說明
│   ├── exception_handlers.py # 集中處理錯誤：所有例外轉成 {detail, error_code}，狀態碼查 errors.py 的對照表
│   └── logging_config.py    # logging 設定
├── schemas/                 # Pydantic 資料結構（輸入/輸出，每個資源分開定義）
├── crud/                    # 資料庫讀寫
│   ├── user.py              # 系統使用者（Clerk 登入的人）
│   ├── linked_account.py    # 連結帳號：使用者在 GitHub、Jira、Moodle 的帳號與憑證
│   ├── manual_task.py       # 手動任務
│   ├── schedulable_items.py # 手動任務 + 外部平台項目合併成「可排程任務」
│   └── google_tokens.py     # Google Calendar 授權 token 的存取，加密後存入（不是連結帳號）
├── services/                # 不屬於單一資料表的商業邏輯
│   ├── scheduler.py         # 排程演算法（pure function，不碰資料庫）
│   ├── task_inference.py    # 用 Gemini 推斷任務優先度/時長
│   ├── productivity.py      # 工作效率統計
│   └── google/              # Google Calendar
│       ├── calendar_service.py # 以使用者為單位操作 Google Calendar（空檔查詢、寫入排程）
│       ├── calendar_client.py  # Google Calendar API 的封裝
│       ├── oauth.py            # 向 Google 換新 access_token
│       ├── api_errors.py       # 判斷 Google 錯誤回應是不是限流、權限不足
│       └── api_urls.py         # Google API 的網址
├── platforms/               # 外部平台（GitHub/Jira/Moodle），每個平台一個 adapter，見下方「如何新增外部平台」
│   ├── base.py              # PlatformAdapter：一個平台要提供的所有東西
│   ├── __init__.py          # PLATFORMS 註冊表
│   ├── router.py            # 所有平台共用的「取得項目」「立即同步」API，路由依註冊表自動產生
│   ├── linked_account_sync.py # 一個連結帳號一次同步的流程（鎖、記錄結果），以及平台項目的資料庫讀寫
│   ├── platform_fetch_retry.py # 抓資料失敗時丟的例外、重試規則與失敗原因的分類
│   ├── platform_api_errors.py  # 判斷 GitHub、Jira 錯誤回應是不是限流、憑證被拒
│   └── github.py / jira.py / moodle.py
├── prompts/                 # LLM prompt 模板
├── routers/                 # API 路由層，只管 HTTP、驗證、rate limit
└── tests/                   # pytest：unit/（不碰 HTTP）與 integration/（走 HTTP），見下方「測試」
```

命名：`user` 指系統使用者（Clerk 登入的人）；`linked_account` 指使用者在外部平台（GitHub、Jira、Moodle）的帳號。Google Calendar 的授權另外叫 `google_tokens`，不算連結帳號。

外部服務的程式在哪：

| 外部服務 | 程式 |
|---|---|
| GitHub、Jira、Moodle（任務來源） | `platforms/` |
| Google Calendar | `services/google/`、`crud/google_tokens.py`、`routers/google_calendar.py` |
| Gemini | `services/task_inference.py`、`routers/pr_review_webhook.py` |
| Clerk（登入） | `core/user_login.py`、`routers/user.py`（webhook） |
| GitHub（PR 審查的開發工具） | `routers/pr_review_webhook.py` |

### 目前有的路由

| Router | 對應功能 |
|---|---|
| `user` | 使用者資料、Clerk webhook |
| `linked_account` | 連結 GitHub/Jira/Moodle 帳號（含驗證、加密） |
| `manual_task` | 手動任務 CRUD，缺 priority/duration 時用 Gemini 推斷 |
| `platforms/router.py` | `GET /github/issues`、`/jira/issues`、`/moodle/assignments` 讀資料庫；`POST /github/sync`、`/jira/sync`、`/moodle/sync` 立即同步（失敗時退回舊資料）。依 `PLATFORMS` 自動產生 |
| `scheduled_sync` | `POST /internal/scheduled-sync`：GitHub Actions 每天呼叫，同步所有外部平台帳號（共用密鑰驗證） |
| `google_calendar` | Google Calendar 授權、行事曆列表（路徑前綴 `/oauth`） |
| `schedule` | 排程建議、確認排程 |
| `pr_review_webhook` | GitHub PR 摘要機器人（Gemini + Discord），跟使用者功能無關，是這個 repo 自己開發流程用的 |

### 錯誤處理

錯誤處理的檔案：

| 檔案 | 負責 |
|---|---|
| `core/errors.py` | 各層丟的例外，以及 error_code → 狀態碼的對照表 |
| `core/exception_handlers.py` | 所有例外轉成 `{"detail", "error_code"}` 的回應 |
| `core/upstream_errors.py` | 所有外部服務共用：錯誤要對應到哪個 error_code、給使用者看的說明 |
| `platforms/platform_api_errors.py` | 看懂 GitHub、Jira 的錯誤回應 |
| `services/google/api_errors.py` | 看懂 Google 的錯誤回應 |
| `platforms/platform_fetch_retry.py` | 抓平台資料失敗時要不要重試 |
| `services/google/calendar_client.py` | 呼叫 Google Calendar API 失敗時要不要重試 |

重試：

- 抓外部平台（GitHub、Jira、Moodle）的資料（`platforms/platform_fetch_retry.py`）：
  - 定時同步、立即同步、連結帳號後的同步都經過這裡。
  - 平台回 5xx、Moodle 爬取失敗、連不上、逾時時重試，總共最多 2 次。
  - 限流時，對方給了 10 秒內的 `Retry-After` 才等那麼久再重試。
  - 限流沒給秒數時不重試：GitHub 要求等到額度重置或至少 1 分鐘。
- 呼叫 Google Calendar API（`services/google/calendar_client.py`）：
  - Google 回 5xx、限流、連不上時重試，總共最多 3 次。
  - 限流時照 `Retry-After` 等；沒給秒數時照 Google 的建議用指數退避；要等超過 10 秒就不重試。
  - 逾時、用量上限（`quotaExceeded`、`dailyLimitExceeded`）不重試。
  - 確認排程逐筆建立事件時，有一筆試滿 3 次仍失敗，之後每筆只送一次（`RetryBudget`）。
  - 建立事件時由後端產生事件 id，重試不會多建一個。
  - access_token 過期時換新後再呼叫一次，這是換新憑證，不算重試。
- 其他呼叫外部服務的地方，後端不重試，例如 Google OAuth、Gemini、Clerk、連結帳號時驗證憑證、PR 摘要 webhook 呼叫 GitHub 與 Discord。
- 前端（`frontend/utils/fetchRetry.ts`）總共最多送 3 次，限流（429）不重送：
  - GET 和帶 `Idempotency-Key` 的 POST：沒有收到回應、Cloud Run 回沒有 `error_code` 的 502/503/504，或 `error_code` 是 `SERVICE_UNAVAILABLE`、`UPSTREAM_TIMEOUT` 時重送。
  - 設了 `resendSafe` 的 POST（立即同步）：只在沒有收到回應、Cloud Run 回沒有 `error_code` 的 502/503 時重送。後端已經重試過平台，前端再重送會讓次數相乘。
- 定時同步由 GitHub Actions 呼叫，只在 502、503 時隔 30 秒重試，總共最多 3 次（`.github/workflows/scheduled-sync.yml`）。

- 所有層（routers、crud、services、platforms）都丟 `core/errors.py` 的例外，不用 `HTTPException`，由 `core/exception_handlers.py` 轉成 `{"detail", "error_code"}` 的回應。
- 丟例外時只選 `error_code`，照 [ADR 0005](../docs/decisions/0005-merge-api-error-codes.md) 的對照表選原因：類別的預設 `error_code` 不是實際原因時，建構時用 `error_code=` 指定。狀態碼一律由 `core/errors.py` 的對照表決定，丟例外的地方不指定；新增原因時同時更新對照表與 ADR 0005，對照表沒有的 `error_code` 會被當成 500 `INTERNAL_ERROR`。`detail` 只能是固定的文字或使用者自己送出、非機密的值，第三方回應原文只記 log。
- 外部服務的錯誤用 `core/upstream_errors.py` 的 `upstream_error_code`（錯誤回應）、`request_error_code`（連不上、逾時）決定 `error_code`，`upstream_detail` 產生說明；各平台只判斷是不是限流、是不是憑證被拒，不為單一平台新增 `error_code`。限流時用 `retry_after_header` 帶出對方的 `Retry-After`（`headers=`）。
- 資料庫錯誤、Redis 錯誤和未預期的例外不用自己 `try/except`，由全域 handler 處理：資料庫連不上與 Redis 故障回 503，其他資料庫錯誤與未預期的例外回 500。
- 重送原則：只有暫時性錯誤（沒有回應、逾時、依賴暫時不能用）才重送，重送多少次都不會成功的錯誤（4xx、程式錯誤）不重送；後端呼叫外部服務被限流時延後重送：對方給了 `Retry-After` 就至少等那麼久，要等超過 10 秒（`core/upstream_errors.py` 的 `MAX_RATE_LIMIT_WAIT_SECONDS`）就不重送，回 429 讓使用者稍後再試；前端收到 429 不重送，避免和後端的重試相乘。同步呼叫（前端呼叫本後端）每次總共最多 3 次；之後新增非同步工作時，每個工作總共最多 5 次。後端呼叫外部平台的重試另見 `platforms/platform_fetch_retry.py`。

---

## 安裝與啟動方式

### 1. 建立虛擬環境

#### macOS / Linux

```bash
python -m venv .venv
source .venv/bin/activate
```

#### Windows

```powershell
python -m venv .venv
.venv\Scripts\activate
```

### 2. 安裝依賴套件

```bash
pip install -r requirements-dev.txt
```

本機開發要跑測試，所以裝 `requirements-dev.txt`（已包含 `requirements.txt`）。新增正式環境要用的套件時寫進 `requirements.txt`，只有測試要用的寫進 `requirements-dev.txt`。

### 3. 建立 `.env` 檔案

複製 `.env.example` 成 `backend/.env`，把值填齊：

```env
# 【必填】Clerk（身分驗證）：沒設定，伺服器啟動時會直接報錯。要跟前端用同一個 Clerk 專案
CLERK_ISSUER=
CLERK_JWKS_URL=

# 【必填】Gemini（任務優先度/時長推斷、PR 摘要機器人）
GEMINI_API_KEY=

# 加密第三方帳密用的金鑰，用這行產生：
# python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
SECRET_ENCRYPTION_KEY=

# MongoDB。不設定時預設 mongodb://localhost:27017 與資料庫 auto_scheduling_db；
# 用 MongoDB Atlas 就填連線字串：mongodb+srv://帳號:密碼@cluster.mongodb.net/...
# 連本機的 MongoDB 時，它必須是 replica set（用 --replSet 啟動），否則交易會失敗
MONGO_URI=
MONGO_DB=

# Google Calendar OAuth
GOOGLE_CLIENT_ID=
GOOGLE_CLIENT_SECRET=
GOOGLE_REDIRECT_URI=

# CORS 白名單，逗號分隔，不設定預設只放行 http://localhost:3000
CORS_ALLOWED_ORIGINS=http://localhost:3000

# Clerk Dashboard > Webhooks 給的 Signing Secret（whsec_ 開頭），用來驗證 /users/webhook/clerk。
# 不設定就一律回 401；本機沒有要測 Clerk webhook 可以留空
CLERK_WEBHOOK_SIGNING_SECRET=

# 以下四個是 GitHub PR 摘要機器人用的，本機開發沒有要測這個功能可以留空
DISCORD_MR_WEBHOOK_URL=
DISCORD_MAIN_WEBHOOK_URL=
GITHUB_WEBHOOK_SECRET=
GITHUB_BOT_TOKEN=

# Redis，不設定就用記憶體（本機開發/單一 instance 夠用）；
# 設定後自動改用 Redis 做流量限制的計數跟快取的共用儲存
REDIS_URL=

# 日誌等級（DEBUG / INFO / WARNING / ERROR），不設定預設 INFO
LOG_LEVEL=INFO
```

### 4. 啟動伺服器

```bash
uvicorn main:app --reload
```

打開瀏覽器 👉 [http://localhost:8000/docs](http://localhost:8000/docs) 查看 Swagger UI 文件

### 測試連線

```bash
curl http://localhost:8000/health
```

或直接在瀏覽器打開 `http://localhost:8000/health`，若成功會顯示：

```json
{ "status": "ok" }
```

---

## 如何新增一個新的 Entity（以 Note 為例）

新增一個資料實體要 5 步：Schema → CRUD → Router → 註冊 → 測試。

### 1. Schema（`schemas/note.py`）

```python
from pydantic import BaseModel

class NoteCreate(BaseModel):
    title: str
    content: str

class NoteOut(NoteCreate):
    id: str
    user_id: str
```

### 2. CRUD 操作（`crud/note.py`）

```python
from uuid import uuid4
from core import database
from schemas.note import NoteCreate

async def create_note(user_id: str, note: NoteCreate) -> dict:
    # 自己產生字串 id 存進 _id：唯一性由 _id 保證，也不用處理 ObjectId 的轉換
    note_id = str(uuid4())
    await database.get_db().notes.insert_one({"_id": note_id, "user_id": user_id, **note.model_dump()})
    return {"id": note_id, "user_id": user_id, **note.model_dump()}
```

資料庫連線在 app 啟動時才建立，所以用 `database.get_db()` 取得，不要在 import 時寫 `from core.database import db`：那時候拿到的會是 `None`。

資料庫連不上不用在這裡 `try/except`，見上方「錯誤處理」。

### 3. 路由（`routers/note.py`）

```python
from fastapi import APIRouter, Depends
from crud import note as note_crud
from core.user_login import get_current_clerk_user
from schemas.note import NoteCreate, NoteOut

router = APIRouter(prefix="/notes", tags=["notes"])

@router.post("/", response_model=NoteOut)
async def create_note(note: NoteCreate, clerk_user: dict = Depends(get_current_clerk_user)):
    # 擁有者一律用登入者本人的 id，不接受前端指定
    return await note_crud.create_note(clerk_user["sub"], note)
```

### 4. 註冊到 `main.py`

```python
from routers import note
app.include_router(note.router)
```

### 5. 寫測試

- `tests/unit/test_note_crud.py`：直接呼叫 crud 函式，測每個分岔。
- `tests/integration/test_note_api.py`：走 HTTP，測路由、登入驗證、回應格式。
- **只要有「使用者只能動自己的資料」的規則，一定要測「使用者 B 存取使用者 A 的資料會被擋」**。這種規則很容易漏測，拿掉也不會有其他測試失敗。

規則與範例見 [`tests/README.md`](tests/README.md)。

---

## 如何新增外部平台（以 GitLab 為例）

外部平台的所有差異（怎麼抓資料、怎麼轉格式、怎麼驗證帳號、存在哪裡、怎樣算完成）
都集中在 `platforms/` 底下的 adapter。共用流程——對外 API、重試與退回舊資料、
排程整合、帳號連結、資料庫索引——都讀 `PLATFORMS` 註冊表，不用跟著改。

1. `schemas/gitlab.py`：API 回傳格式（Pydantic model）
2. `platforms/gitlab.py`：繼承 `PlatformAdapter`（見 `platforms/base.py` 每個欄位的說明）。
   - 填好所有類別屬性。
   - 實作 `credentials_from_account`、`fetch_items`、`verify_credentials`。
   - 平台能回報完成狀態的話，再覆寫 `is_done`。
3. `platforms/__init__.py`：把 `GITLAB` 加進 `PLATFORMS`
4. 測試：抓資料、轉格式、帳號驗證寫在 `tests/unit/test_gitlab_crud.py`；
   共用流程的測試（`tests/integration/test_platform_sync_api.py`）把新平台加進 `PLATFORM_CASES` 就會一起跑，漏加的話測試會失敗

少寫類別屬性或方法時，import 就會丟 `TypeError`。

前端另外要加這個平台的顯示元件和帳號設定欄位。

## 測試

測試連本機 Docker 裡真的 MongoDB（單節點 replica set，port 27019），跑測試前先啟動；已經在跑時會直接沿用。要先開 Docker Desktop，WSL 裡才有 `docker` 指令。

```bash
bash scripts/start_test_mongo.sh           # 啟動測試用的 MongoDB
pytest                                     # 全部測試
pytest --cov=. --cov-report=term-missing   # 含覆蓋率（CI 用這個）
pytest tests/unit                          # 只跑單元測試（幾秒內跑完，開發時常跑）
pytest tests/integration                   # 只跑走 HTTP 的測試
```

測試依「有沒有走 HTTP」分成兩個資料夾（詳細規則見 [`tests/README.md`](tests/README.md)）：

- **單元測試**（`tests/unit/`）：不碰 HTTP，直接呼叫函式，資料庫、外部 API 都 mock 掉，測邏輯對不對。
- **API 測試**（`tests/integration/test_*_api.py`）：走 HTTP 打 endpoint，確認路由、登入驗證、回應格式都接對了。
- **端對端情境測試**（`tests/integration/test_*_scenario.py`）：不 mock 資料庫，用測試資料庫串好幾個真的 HTTP 呼叫，驗證「上一步寫的資料，下一步真的讀得到、也真的反映更新」——例如建立任務 → 列表看得到 → 編輯 → 確認更新落地 → 刪除 → 確認查不到。

> 測試資料庫在 `tests/conftest.py` 接好，只能連本機（`TEST_MONGO_URI` 指到別的主機時直接停止），每個測試開始前會清空資料。新增會碰資料庫的測試直接讀寫它就好，不用自己建連線。
