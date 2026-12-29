# 系統架構

架構圖見 [architecture.drawio](architecture.drawio)。

## 組成

| 部分 | 技術 | 部署 | 職責 |
|---|---|---|---|
| 前端 | Nuxt 3、Vue 3、Nuxt UI | Vercel | 畫面；每個資料來源一個 composable 負責抓資料與錯誤處理 |
| 前端 server route | Nitro（`frontend/server/api/`） | Vercel | 代理 LeetCode GraphQL：瀏覽器直接呼叫會被 CORS 擋下 |
| 後端 | FastAPI | Docker → Google Cloud Run | 任務、外部平台同步、排程、帳號連結 |
| 資料庫 | MongoDB | — | 持久化資料 |
| 快取 | Redis（選用） | — | 限流計數、排程建議的快照（30 分鐘）、排程的鎖；正式環境後端只跑一個 instance（[ADR 0007](decisions/0007-single-instance-schedule-lock.md)）；未設定 `REDIS_URL` 時改用記憶體，多個 instance 之間不共用 |
| 身分驗證 | Clerk | — | 前端登入；後端以 JWKS 驗證每個請求的 JWT |
| 定時觸發 | GitHub Actions（`.github/workflows/scheduled-sync.yml`） | — | 每天台灣時間 12:00 呼叫後端 `POST /internal/scheduled-sync`，同步所有外部平台帳號（[ADR 0003](decisions/0003-scheduled-sync-trigger.md)） |

Hacker News 不經過後端，由瀏覽器直接呼叫公開 API。

## 後端分層

```
routers/     HTTP 進出：驗證登入、組回應；各層都丟 core/errors.py 的例外，不用 HTTPException
   │
   ├── crud/        讀寫 MongoDB
   ├── services/    商業邏輯（排程計算、AI 推估、Google Calendar、工作效率統計）
   └── platforms/   外部平台 adapter（GitHub、Jira、Moodle），由 PLATFORMS 註冊表統一產生路由；同步會呼叫 services/google/ 刪 Google 事件（[ADR 0010](decisions/0010-platforms-use-calendar.md)）
   │
core/        共用：資料庫連線（讀出的 datetime 一律帶 UTC 時區）、加密、限流、快取、錯誤型別與全域例外處理
schemas/     Pydantic 模型：API 的 request / response 格式
```

crud、services、platforms 丟 `core/errors.py` 的例外，由 `core/exception_handlers.py` 轉成狀態碼；資料庫錯誤和未預期的例外由全域 handler 回 503 / 500。

## MongoDB collections

| collection | 內容 | 主鍵 |
|---|---|---|
| `users` | 使用者（由 Clerk webhook 與 `POST /users/` 建立）；選填的 `schedule_preferences` 存排程精靈上次填的偏好 | Clerk user id |
| `linkedAccounts` | 外部平台帳號，憑證加密儲存；另存最近一次的同步結果（成功時間、失敗的 `error_code`）與開始時間，以及每次連結產生的 `link_id` | `{clerk_id}_{platform}` |
| `manual_tasks` | 手動建立的任務；主任務（`is_parent`，階段順序存在 `subtask_ids`，見 ADR 0001）和子任務（`parent_id`）也存在這裡；改到階段的寫入（建立主任務、新增或刪除階段、刪除任務、修改階段、拖拉排序）用交易，見 ADR 0008 | uuid |
| `github_issues`、`jira_issues`、`moodle_assignments` | 外部平台項目的同步快取，加上使用者設定的排程欄位。平台來的值存在 `platform_` 開頭的欄位（`platform_title`、`platform_status`、`platform_url`、`platform_completed_at`，Jira 另有 `platform_priority`、`platform_due_date`，Moodle 另有 `platform_due_date`），使用者設定的值用系統欄位名稱（`priority`、`due_date`、`done`、`completed_at` 等），見 [ADR 0006](decisions/0006-platform-field-prefix.md) | `(user_id, id)` |
| `googleCalendarTokens` | Google OAuth token | Clerk user id |

## 主要資料流

**外部平台同步**：GitHub Actions 每天台灣時間 12:00 呼叫一次定時同步，依序處理所有帳號；使用者按「立即同步」、連結帳號或更新憑證時也會同步。打開頁面只讀資料庫，不向平台抓資料。同步共用 `platforms/linked_account_sync.py`：GitHub、Jira 只抓平台上未完成的項目，資料庫裡未完成卻不在清單裡的項目逐筆向平台查詢，分出已刪除、已完成、改派給別人；Moodle 完整爬完時沒爬到的作業刪除，有頁面出錯就整次失敗。抓到的資料 upsert 進對應的 collection，確定平台上已不存在的項目會刪除（已排程、時段還沒開始的先刪 Google 事件，刪除失敗時項目留著並記通知），並在 `linkedAccounts` 記下同步結果。抓取失敗時不動項目，只記下失敗的原因；立即同步失敗時退回資料庫的舊資料，並以 `X-Data-Stale` / `X-Auth-Error` header 告訴前端。同一個帳號同時有兩次同步時，以比較晚開始抓資料的那次為準：寫入在一個交易裡完成（ADR 0008），先比對開始時間，兩次同步同時寫入時由交易的衝突決定誰重跑。同步時，已排程、未完成的項目在平台上改了截止日期或已完成，會先刪 Google 事件（寫入資料庫之前，不在交易裡），再在交易裡清掉事件編號與排程時段並記通知；刪除失敗時平台資料照樣寫入，只記通知（[ADR 0010](decisions/0010-platforms-use-calendar.md)）。同步只 `$set` 平台回傳的欄位，所以使用者設定的欄位（priority、duration、due_date、done、completed_at 等）不會被覆蓋。資料庫裡沒有、平台上已經完成的項目不寫入；平台完成但沒給完成時間時，`platform_completed_at` 保留資料庫已有的值，沒有就記這次同步的時間；平台未完成時是 `null`。

**可排程項目**：`crud/schedulable_items.py` 把手動任務和三個平台的項目統一成同一種格式，id 加上來源前綴（例如 `github:42`）。外部平台項目的 `priority`、`due_date` 是使用者設定的值，沒設時用平台的值（`platform_priority`、`platform_due_date`，另外一併回傳）；平台回報完成或使用者手動標記完成，任一成立就是完成。排程精靈、標記完成和工作效率統計都用這份清單。沒有優先度的項目，排程演算法當成 `Medium`。

**排程建議與確認**：`POST /schedule/suggest` 以 Google Calendar 空檔扣掉不工作時段後計算建議，並把結果存成快照（存在快取，不存 MongoDB）；`POST /schedule/confirm` 只寫入快照內容，不重新計算，同一份快照只能確認一次。每個使用者只留最新一份快照，產生建議時帶一個 `suggestion_id`，確認要帶它：編號不是最新那份的就不寫入（回 409），避免在別的分頁寫入使用者沒看過的建議。快照同時存了產生建議時各任務的排程用值：確認時比對，建議裡的任務或時段有變化、或出現新的待排任務時，一筆都不寫入（回 409 `SUGGESTION_OUTDATED`），前端帶原建議編號再產生建議時，只重排受影響的任務、其他任務留在原時段，使用者看過再確認。

**鈴鐺通知**：需要使用者回頭看的事（改回未排程、Google 日曆沒更新）存在項目文件的選填欄位 `notice`（情況代碼、是否有後面的階段一起改回未排程、時間），同一個項目只留最新一筆，項目刪掉通知一起消失；使用者操作的通知和修改在同一個交易裡寫入。`routers/notifications.py` 提供讀取與關閉，通知文字由前端依情況代碼組出。

**在 Google 上被刪除的事件**：確認排程後任務存下 Google 日曆事件編號，有編號就算已排入。進入排程精靈時，`GET /schedule/removed-events` 逐一向 Google 查已排入、還沒完成的項目的事件還在不在，列出已被刪除的讓使用者選擇；`POST /schedule/removed-events/resolve` 照選擇刪除任務或清掉編號（回到待排）。清編號不用資料庫交易：先刪 Google 上的事件、後清編號，清除時以「編號還是處理時讀到的那一個」為條件，中途失敗時留下的項目下次查詢會再列出；刪除任務的資料庫寫入照 ADR 0008 用交易。修改任務、調整截止日與時長、標記完成都只寫入改到的欄位，不會把清掉的編號寫回。

**AI**：Gemini 用於推估任務的優先度與所需時間（建立任務、新增階段、編輯任務時所需時間或優先度留空才呼叫，有限流），以及 GitHub PR 摘要機器人（`POST /webhook`，結果貼到 Discord，供本專案自己的開發流程使用）。
