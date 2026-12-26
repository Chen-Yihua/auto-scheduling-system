# 後端測試：哪種測試寫在哪個檔案

## 資料夾：先看有沒有走 HTTP

```
tests/
├── conftest.py      共用設定（測試資料庫、假登入 logged_in_user），所有子資料夾都會自動使用；測試資料庫與記憶體快取在每個測試開始前清空
├── http_mock.py     對外 HTTP 的假回應（mock_http）
├── unit/            單元測試：不碰 HTTP，直接呼叫函式（crud、router 函式、services、cache、crypto…）
└── integration/     整合 / API 測試：用 AsyncClient 打 endpoint（*_api、*_scenario，以及
                     資料庫錯誤處理、兜底 500、CORS、限流）
```

跑測試前先啟動測試用的 MongoDB（`bash scripts/start_test_mongo.sh`，已經在跑時會直接沿用）。只跑其中一類：

```bash
pytest tests/unit          # 幾秒內跑完，開發時常跑
pytest tests/integration   # 走 HTTP 的測試
pytest                     # 全部（CI 用這個）
```

新增測試時：先決定「有沒有走 HTTP」放進對應資料夾，再照下面的檔名規則命名。
每個模組的測試依「測到哪一層」分成最多四種檔案：

| 檔名 | 怎麼測 | 負責測什麼 | 不測什麼 |
|---|---|---|---|
| `unit/test_<x>_crud.py`（外部平台是 `test_<x>_platform.py`） | 直接呼叫 `crud/<x>.py`（或 `platforms/<x>.py`）的函式 | 商業邏輯、資料轉換、對外 API 呼叫（翻頁、重試規則、錯誤分類） | HTTP、狀態碼 |
| `unit/test_<x>_router.py` | 直接呼叫 router 函式，例如 `await platform_router.get_platform_items(...)` | router 自己的判斷分支：查不到帳號 / 解密失敗 / 同步失敗各回什麼 error_code、有沒有設回應 header（資料庫連不上由全域 handler 統一處理，見 `integration/test_db_error_handling.py`） | 路由註冊、登入驗證、JSON 格式 |
| `integration/test_<x>_api.py` | 走 HTTP：`AsyncClient(ASGITransport(app=main.app))` + `logged_in_user` fixture | 「接線」：路由有註冊、登入驗證有掛上、`response_model` 的 JSON 格式、狀態碼與 `detail` 真的送得出去、請求內容驗證（422） | 每個錯誤分支（交給 router 測試） |
| `integration/test_<x>_scenario.py` | 走 HTTP，串多個步驟 | 端對端情境（例如建立 -> 查詢 -> 刪除） | 單一分支 |

`_api.py` 的標準結構是三種測試：**成功**、**典型錯誤**（例如未綁定帳號回 409、找不到回 404），以及**沒登入被擋**。
所有 `_api.py` 都用 `AsyncClient` + `logged_in_user` fixture；資料庫與外部服務怎麼換成假的，見下面「資料庫與外部服務怎麼換成假的」。

## 各模組現況

| 模組 | crud / 邏輯 | router | api | 其他 |
|---|---|---|---|---|
| github / jira / moodle | ✅（`_platform`） | ✅（共用 `test_platform_router.py`） | ✅（另有三個平台共用的 `test_platform_sync_api.py`） | `test_linked_account_sync.py`（同步流程與同時同步）、`test_linked_account_sync_items.py`（平台項目讀寫）、`test_platform_fetch_retry.py`（抓取重試）、`test_platform_datetimes_scenario.py` |
| 定時同步 | — | ✅（`test_scheduled_sync_router.py`） | ✅ | |
| google calendar | ✅（`test_google_tokens.py`） | ✅ | ✅ | `test_google_calendar_service.py`、`_client` |
| schedule | ✅（`test_scheduler.py`） | ✅ | ✅ | `_scenario` |
| analytics | ✅（`test_productivity.py`） | — | ✅ | `_scenario` |
| linked account | ✅ | ✅ | ✅ | `_scenario`、`_secrets`、`test_linked_account_sync_scenario.py`（連結後同步） |
| manual task | ✅ | ✅ | ✅ | `_scenario`、`test_task_inference.py` |
| user | ✅ | — | ✅ | `test_user_webhook.py` |
| PR review webhook | — | ✅（`test_pr_review_webhook.py`） | ✅（`test_pr_review_webhook_api.py`，只測限流） | |

`—` 代表沒有獨立的測試檔（該層沒有額外分支，或已由其他測試涵蓋）。

## 跨模組的測試

測的是共用元件，不屬於單一模組：

- `integration/`（走 HTTP）：`test_db_error_handling.py`（資料庫例外集中處理：連線類錯誤 503、其他 500）、
  `test_unhandled_error_handling.py`（兜底：沒預期的例外回帶 CORS 的 JSON 500）、
  `test_cors.py`、`test_rate_limit.py`、`test_google_endpoints_rate_limit_api.py`（可能呼叫 Google 的 8 個 endpoint 的限流）。
- `unit/`（不走 HTTP）：`test_user_login.py`（登入驗證）、`test_cache.py`、`test_credential_crypto.py`、
  `test_db_indexes.py`、`test_database_transaction.py`（交易的共用函式：一起提交、衝突重跑與時間上限）、`test_platform_adapter.py`（新平台少寫屬性時 import 就失敗）、`test_app_lifespan.py`（app 啟動時建立連線、關閉時釋放）、`test_logging.py`、`test_ci_env_requirements.py`、
  `test_datetimes.py`（時間轉成帶時區的 UTC）等。

## 資料庫與外部服務怎麼換成假的

測試不能連到真的資料庫或外部服務。依碰到的對象照下面做：

1. **MongoDB**：測 crud 這類直接讀寫資料庫的函式，用 conftest 接好的測試資料庫（本機 Docker 裡真的 MongoDB，索引和正式環境相同）：準備資料就 `insert_one` 進去，檢查結果就從資料庫讀回來。
   只有測試資料庫做不出來的情況，才用 `monkeypatch` 換掉 collection 的方法：資料庫錯誤（例如 `ServerSelectionTimeoutError`）、要在特定時間點撞到另一個請求（例如 `DuplicateKeyError`）、確認某個操作沒有發生。
   測 router、service 這類上一層的函式時，可以把 crud 函式換成回傳固定值的假函式；要讀寫的資料只有一兩筆時（例如 Google token），直接放進測試資料庫通常更簡單。
2. **GitHub、Jira、Google、Discord 這類 HTTP 服務**：測送出的請求與回應處理的函式（例如 `platforms/github.py`、`services/google/calendar_client.py`）用 `tests/http_mock.py` 的 `mock_http`。它讓程式照常建立 `httpx.AsyncClient`，只換掉送出請求的那一段，回傳收到的請求給測試檢查網址、參數、header、timeout。不要自己寫假的 client 類別。測上一層的函式時，直接把這些函式換成回傳固定值或丟例外的假函式。
3. **Moodle（Selenium）**：換掉 `webdriver.Chrome` 或 `_login_to_moodle`。
4. **Gemini**：換掉 `client.models.generate_content`（PR 摘要是 `client.aio.models.generate_content`）。
5. **登入（Clerk）**：用 `logged_in_user` fixture。只有測 JWT 驗證本身（`test_user_login.py`）才自己簽 token。
6. **連結帳號後的同步**：會呼叫 `create_linked_account`、`update_linked_account_by_clerk_id` 或連結帳號 API 的測試，要用 `no_sync_after_link` fixture；不用的話會拿測試的假憑證真的去抓平台。

`_api.py` 測的是「接線」，所以也可以直接換掉 crud 函式（`monkeypatch` 或 `@patch`）；`_scenario.py` 要串起多個步驟，用真的 crud 加測試資料庫。

## 共用工具

- `conftest.py` 的 `logged_in_user` fixture：假裝已登入的使用者（`{"sub": "test_user_123"}`），測試結束後一定會還原。需要「已登入」時把它加進測試函式的參數，或在檔案開頭寫 `pytestmark = pytest.mark.usefixtures("logged_in_user")`。不想登入（測「沒登入被擋」）就不要用它。
- `conftest.py` 的 `login_as` fixture：換成另一個使用者登入，用在要測「依使用者計算」的測試。`enabled_rate_limit` fixture：開啟全域限流（預設關閉），測試前後都清空次數。
- `conftest.py` 的 `no_sync_after_link` fixture：連結或更新帳號後的同步換成假的，回傳被同步的 `(平台, 使用者)` 清單。
- `http_mock.py`：`mock_http(monkeypatch, 結果)` 換掉對外 HTTP。結果可以是固定的 `httpx.Response`、要丟的 httpx 例外，或依請求決定結果的函式；回傳收到的請求清單。
- `integration/platform_http_fakes.py`：外部平台 API 測試共用的帳號資料、假回應內容（`response`）與不等重試的設定。
- `integration/stage_release_fakes.py`：階段改回未排程的 API 測試共用的階段資料、假的 Google 刪除事件（`google`、`google_http_503`）與排程鎖。

## 每個測試的說明寫法

每個測試函式開頭用 docstring（一到兩行）寫「**什麼情境 → 預期什麼行為（為什麼）**」，
例如：`token 失效（NonRetryableError）要回 REAUTH_REQUIRED，跟一般暫時性失敗（UPSTREAM_ERROR）分開——重試也沒用。`

- docstring 寫的是「測什麼」：情境、預期結果、背後的規則或要防的問題。
- 「怎麼測」（怎麼 mock、為什麼用某個假物件、為什麼走 HTTP）不放進 docstring，
  需要說明時寫成測試裡面、靠近該段程式碼的 `#` 註解。
- 名稱已經說完的不用重複。
- 寫到 AC 編號時，照 [docs/specs/README.md](../../docs/specs/README.md#測試裡的-ac-編號) 在編號前面標出規格名。

所有測試檔案都已補齊（新增測試時請照這個格式寫）。
