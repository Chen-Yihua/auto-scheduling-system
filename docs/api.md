# 後端 API 一覽

「登入」欄為 ✅ 的 endpoint 需要帶 Clerk JWT（`Authorization: Bearer <token>`），沒帶或驗證失敗回 401 `UNAUTHENTICATED`。向 Clerk 取得公鑰失敗，而且手上沒有可以驗證這個 token 的公鑰時（沒有 24 小時內取得的公鑰，或 token 指定的公鑰不在裡面），回 502 `UPSTREAM_ERROR` 或 504 `UPSTREAM_TIMEOUT`。request / response 的欄位定義見 `backend/schemas/` 或後端的 `/docs`。

## 錯誤回應

本後端產生的錯誤回應都是 `{"detail": <給人看的訊息>, "error_code": <原因>}`：狀態碼表示類別，`error_code` 表示具體原因，前端依 `error_code` 判斷畫面，`detail` 只用來顯示。422 的 `detail` 是驗證錯誤的清單，不帶輸入值。狀態碼一律照 [ADR 0005](decisions/0005-merge-api-error-codes.md) 的對照表（新增的列見 [ADR 0009](decisions/0009-suggestion-outdated-error-code.md)），由 `error_code` 決定；對照表沒有的 `error_code` 一律回 500 `INTERNAL_ERROR`。外部服務限流（429 `RATE_LIMITED`）時，對方回應帶秒數的 `Retry-After` 會一併帶上（跨來源也讀得到）。Cloud Run 自己回的回應與網路錯誤沒有 `error_code`。

## 限流

- 計算單位：有 Clerk 登入的請求依使用者計算次數（不論用哪個 token）；沒有 Clerk 登入的（定時同步、PR 摘要機器人）有 `Authorization` header 依 header 的雜湊，否則依來源 IP。
- 每個 endpoint 各自計算次數。
- 只有兩處共用次數：建立任務與新增子任務共用「會呼叫 AI 的請求」每小時 10 次；PR 摘要機器人的 `opened` 事件每小時 10 次是所有 PR、所有來源合計。
- 本系統限流回的 429 `RATE_LIMITED` 帶 `Retry-After`（距離可以再呼叫的秒數，至少 1，跨來源也讀得到）。
- 沒設定 `REDIS_URL` 時次數存在記憶體，多個 instance 各算各的。

## 使用者

| 方法 | 路徑 | 登入 | Request | Response | 說明 |
|---|---|---|---|---|---|
| GET | `/users/me` | ✅ | — | `UserOut` | 目前登入的使用者 |
| POST | `/users/` | ✅ | `UserCreate` | `UserOut`（201） | 註冊目前登入的使用者，已註冊回 409 `ALREADY_EXISTS` |
| PUT | `/users/me` | ✅ | `UserUpdate` | — | 更新使用者資料；沒有可更新的欄位回 400 |
| GET | `/users/me/schedule-preferences` | ✅ | — | `SavedSchedulePreferences` | 排程精靈上次存的偏好（不含時區）；沒存過回預設值（沒有時段、緩衝 0、沒有每日上限） |
| PUT | `/users/me/schedule-preferences` | ✅ | `SavedSchedulePreferences` | — | 整份換掉偏好，只留最近一次；每週規律、一次性例外各最多 50 條，`days_of_week` 最多 7 個且每個是 0–6，`start_time`、`end_time` 是 `null` 或 `HH:MM`（00:00–23:59），`buffer_minutes` 是 0–1440、`daily_max_minutes` 是 `null` 或 1–1440，不符回 422；`POST /schedule/suggest` 不受這些上限影響 |
| DELETE | `/users/me` | ✅ | — | — | 刪除使用者 |
| POST | `/users/webhook/clerk` | Svix 簽章 | Clerk 事件 | — | Clerk 使用者事件同步；簽章錯誤或伺服器沒設定密鑰回 401 |

## 外部平台帳號

| 方法 | 路徑 | 登入 | Request | Response | 說明 |
|---|---|---|---|---|---|
| GET | `/users/me/linked-accounts/` | ✅ | — | `list[LinkedAccountOut]` | 憑證一律遮蔽；`last_synced_at` 是最近一次成功同步的時間，沒有同步紀錄時是 `null` |
| POST | `/users/me/linked-accounts/` | ✅ | `LinkedAccountCreate` | `LinkedAccountOut`（201） | 儲存前實際驗證憑證，平台拒絕憑證回 400 `INVALID_CREDENTIALS`；成功後馬上同步該平台一次，同步失敗仍回 201；限流 10/時 |
| PATCH | `/users/me/linked-accounts/{platform}` | ✅ | `LinkedAccountUpdate` | — | 改到憑證時重新驗證，驗證成功後馬上同步該平台一次，同步失敗仍回成功；驗證期間帳號被刪除、重新連結或被另一個請求更新時不寫入、不同步，回 404；沒有可更新的欄位回 400；限流 10/時 |
| DELETE | `/users/me/linked-accounts/{platform}` | ✅ | — | — | |

## 外部平台項目

外部平台每天台灣時間 12:00 定時同步一次（見下方「內部」）。

- `GET` 只讀資料庫，不向平台抓資料。header `X-Synced-At` 是最近一次成功同步的時間（沒有同步紀錄時不帶）；最近一次同步因憑證失效失敗時帶 `X-Auth-Error: true`。尚未連結回 409 `NOT_LINKED`。
- `POST`（立即同步）一律即時向平台抓資料、寫進資料庫：
  - 成功時回傳資料庫寫入後這個帳號的全部項目（包括這次沒在清單裡的已完成項目，不包括這次刪掉的項目）。
  - 失敗時有舊資料就退回舊資料，並帶 `X-Data-Stale: true`；憑證失效另外帶 `X-Auth-Error: true`。
  - 失敗時沒有舊資料，照失敗的原因回錯誤，例如尚未連結 409 `NOT_LINKED`、憑證失效或無法解密 409 `REAUTH_REQUIRED`、平台故障 502、限流 429、逾時 504。
  - 被比較晚開始的同步取代時，回資料庫目前的項目。
- 同步（立即同步、定時同步、連結帳號或更新憑證後的同步）會更新已排程、有事件編號、未完成的項目（規格 `specs/issue-242-sync-bell.md` 需求 1～6、[ADR 0010](decisions/0010-platforms-use-calendar.md)）：
  - 沒有自訂截止日期的項目，平台截止日期改成另一個時間點（或原本沒有、現在有了，而且排程結束時間晚於它），改回未排程：刪 Google 事件、清事件編號與排程時段。
  - 平台回報完成而且排程開始時間還沒到，刪 Google 事件、清事件編號與排程時段。
  - 刪 Google 事件在寫入資料庫之前完成；任何錯誤都不讓同步失敗：平台資料照樣寫入，這個項目的事件編號不變。
  - 以上的結果都記成項目的通知，見「通知」。
- 同步分清楚平台上的刪除、完成與改派（規格 `specs/issue-203-sync-deletion.md`）：
  - GitHub、Jira 只抓平台上未完成的項目。
  - 資料庫裡未完成、卻不在這次清單裡的項目，逐筆向平台查詢，分成已刪除、已完成、改派給別人；查不出結果的那一筆不變。
  - Moodle 完整爬完時沒爬到的作業刪除；有頁面打不開、被導回登入頁、是錯誤頁或不是預期的頁面時，這次同步算失敗。
  - 要刪除的項目有事件編號、排程開始時間還沒到、使用者有連接 Google 日曆時，同步先刪 Google 事件再刪項目；刪失敗時項目留著並記通知，同步照常算成功。
- 這三個 header 跨來源也讀得到。
- 回應的每筆項目只含平台來的欄位（`platform_` 開頭，或沒有對應系統欄位的平台原名），不含使用者設定的 `priority`、`duration`、`due_date`、`sort_order`、`calendar_event_id`、`done`、`completed_at`、`scheduled_start`、`scheduled_end`；使用者設定的值由 `/schedule/tasks` 提供（[ADR 0006](decisions/0006-platform-field-prefix.md)）。立即同步成功時，回應的值和這次寫進資料庫的相同。

| 方法 | 路徑 | 登入 | Response | 限流 |
|---|---|---|---|---|
| GET | `/github/issues` | ✅ | `list[GitHubIssue]` | — |
| GET | `/jira/issues` | ✅ | `list[JiraIssue]` | — |
| GET | `/moodle/assignments` | ✅ | `list[MoodleAssignment]` | — |
| POST | `/github/sync` | ✅ | `list[GitHubIssue]` | 10/時 |
| POST | `/jira/sync` | ✅ | `list[JiraIssue]` | 10/時 |
| POST | `/moodle/sync` | ✅ | `list[MoodleAssignment]` | 10/時 |

## 通知

頁首鈴鐺的通知，存在項目文件的 `notice` 欄位，同一個項目只留最新一筆。

| 方法 | 路徑 | 登入 | Request | Response | 說明 |
|---|---|---|---|---|---|
| GET | `/notifications` | ✅ | — | `list[NotificationOut]` | 使用者所有有通知的項目（手動任務與各平台），新的在前面；沒有時回空陣列 |
| POST | `/notifications/dismiss` | ✅ | `{item_id, created_at}`（`item_id` 是組合 id，也就是帶來源前綴的 id，例如 `jira:10001`；放 body：Moodle 的 id 是網址） | 204 | 只在項目的通知時間等於 `created_at` 時才清掉（關閉前又有新通知時，新的不清）；項目不存在、不屬於自己、時間不同都回 204、什麼都不改；`item_id` 格式錯誤回 400 `INVALID_REQUEST` |

## 手動任務

| 方法 | 路徑 | 登入 | Request | Response | 說明 |
|---|---|---|---|---|---|
| POST | `/manual-tasks/` | ✅ | `ManualTaskInput`，header `Idempotency-Key`（選填） | `ManualTaskWithSubtasksOut`（201） | priority / duration 未填時由 AI 推估；帶 `subtasks`（1～10 個）時建立主任務和依序編號的子任務，整批只算一次請求；限流 20/分；另外會呼叫 AI 的請求（有 priority 或 duration 沒填，帶子任務時任何一個子任務沒填）每個使用者每小時 10 次，和新增子任務共用，超過回 429 `RATE_LIMITED`，不建立任務；相同 `Idempotency-Key` 重送回傳第一次的結果；key 已用在新增子任務回 409 `IDEMPOTENCY_KEY_REUSED` |
| POST | `/manual-tasks/{task_id}/subtasks` | ✅ | `SubtaskCreate`，header `Idempotency-Key`（選填） | `SubtaskAddedOut`（201） | 在 `position`（預設最後）插入子任務；插入位置後面有還沒完成的階段時，要拿排程鎖（同一個使用者的產生建議、確認排程共用，同一時間只有一個在進行；拿不到回 409 `REQUEST_IN_PROGRESS`）；新階段不是已完成、後面有已排程且還沒完成的階段時，先刪掉它們的 Google 事件，再在同一個交易裡插入並清掉它們的事件編號與排程時段，回應的 `released_stages` 列出這些階段（`task_id`、`stage`、`title`；重送時是空陣列）；刪 Google 事件失敗（授權失效 409 `REAUTH_REQUIRED`、Google 暫時失敗 502／503／504）時不插入；寫入前發現後面階段的事件編號被換掉或多出已排程階段，回 409 `REQUEST_IN_PROGRESS`；對一般任務新增時它會變成主任務；相同 `Idempotency-Key` 重送回傳第一次的結果，同一個 key 同時送出兩個也只新增一個；寫入子任務與更新主任務在同一個交易（多筆資料庫寫入要嘛全部寫入，要嘛全部不寫入）裡，中途失敗什麼都不留下；限流 20/分；新的子任務有 priority 或 duration 沒填時，和建立任務共用每小時 10 次的 AI 次數 |
| GET | `/manual-tasks/me` | ✅ | — | `list[ManualTaskOut]` | 沒有任務回空陣列；主任務和子任務各一筆，主任務的狀態與進度依子任務計算；每筆有 `scheduled_start`（確認排程時存下的事件開始時間，沒有排程或舊資料是 `null`） |
| GET | `/manual-tasks/{task_id}` | ✅ | — | `ManualTaskOut` | 只能查自己的 |
| PUT | `/manual-tasks/{task_id}` | ✅ | `ManualTaskUpdate` | `ManualTaskUpdatedOut`（多 `released_stages`、`released`、`event_removed`、`calendar_title_updated`、`priority_adjustments`） | 部分更新，沒帶的欄位保留原值；截止日期、提示文字送 `null` 會清空；標題、描述、狀態送 `null` 回 422（描述送空字串可以清空）；所需時長、優先序送 `null`（一般任務與子任務）由 Gemini 重新推斷，用這次儲存後的標題、描述、提示文字，子任務另外參考主任務與整條階段；Gemini 失敗時填預設值（中、60 分鐘）；和建立任務、新增階段共用每小時 10 次的 Gemini 次數，一次儲存算一次，超過回 429、整筆不寫入；子任務推斷的優先序違反階段順序時自動調整，`priority_adjustments` 列出被調整的階段；已排程的任務用推斷完的值判斷要不要改回未排程；主任務送它不能有的欄位（所需時長、優先序、提示文字）的 `null` 當成沒送，不呼叫 Gemini；主任務只能改標題、描述、截止日；違反階段之間的優先序或截止日限制回 400。已排程（有事件編號）的任務：改了所需時長、截止日期（包括清空）、優先序、To Do 與 In Progress 之間的狀態，或從已完成改成未完成時，改回未排程（刪 Google 事件、清掉事件編號與排程時段，`released` 是 true）；從未完成改成完成而且 `scheduled_start` 晚於現在時，刪事件並清掉編號與排程時段（`event_removed` 是 true）；`scheduled_start` 已經過了或沒有值時事件保留；只改標題時，寫入後把 Google 事件的標題改成新標題（`calendar_title_updated` 是 true；失敗時新標題照樣存，值是 false；沒有更新標題時是 `null`）。改回未排程的是階段、後面有還沒完成的階段時，拿排程鎖（拿不到回 409 `REQUEST_IN_PROGRESS`），後面已排程的階段一起改回未排程，`released_stages` 列出它們（自己沒有事件編號的階段取消完成也一樣）。順序：檢查 → 刪後面階段與自己的 Google 事件 → 同一個交易裡重新判斷並寫入、清編號；刪 Google 事件失敗（授權失效 409 `REAUTH_REQUIRED`、Google 暫時失敗 502／503／504）時不寫入；寫入前發現任務被其他操作改過，回 409 `REQUEST_IN_PROGRESS` |
| DELETE | `/manual-tasks/{task_id}` | ✅ | — | — | 主任務連同子任務一起刪；三種任務都先刪掉要刪的任務在 Google Calendar 上的事件（不管事件時間），成功後才刪任務（需要時 Google 授權失效或沒有連接回 409 `REAUTH_REQUIRED`、Google 暫時失敗回 502／503／504，任務都保留）；刪掉主任務唯一的子任務時整個主任務一起刪；資料庫的寫入在同一個交易裡，寫入失敗時回 500 或 503，任務都保留，可以重試（已刪的事件重試時當作刪除成功）；刪除途中任務被寫入新的 Google 事件時回 409 `REQUEST_IN_PROGRESS`，任務保留，可以重試；限流 10/分 |

## 排程

`task_id` 一律是帶來源前綴的組合 id（例如 `github:42`）。

| 方法 | 路徑 | 登入 | Request | Response | 說明 |
|---|---|---|---|---|---|
| GET | `/schedule/tasks` | ✅ | — | `list[SchedulableTaskOut]` | 手動任務和外部平台項目的統一清單；外部平台項目的 `priority`、`due_date` 是使用者設定的值，沒設時用平台的值，平台的值另外放在 `platform_priority`、`platform_due_date`（手動任務是 `null`）；每筆帶 `scheduled_start`、`scheduled_end`（確認排程時存下的事件時段，使用者在 Google 上拖動事件不會更新；沒存過是 `null`） |
| PUT | `/schedule/reorder` | ✅ | `ScheduleReorderInput` | `list[SchedulableTaskOut]` | 拖拉排序的結果；`priority` 選填，沒送的項目只寫 `sort_order`、不動優先度，檢查階段優先序時用資料庫裡的值；任何一項不合法時整批回 400、什麼都不寫入：id 不存在或不屬於自己、組合 id 格式錯誤或來源前綴不認得、主任務、讓後面階段的優先序高於前面階段 |
| PATCH | `/schedule/tasks/fields` | ✅ | `ScheduleTaskFieldsUpdate` | `{task_id, updated, released, released_stages, calendar_title_updated}` | 截止日期、所需時長；已排程的手動任務與外部項目改了之後改回未排程，處理同 `PUT /manual-tasks/{task_id}`（`released_stages` 的 `task_id` 是組合 id；外部項目比較實際生效的截止日期，也就是有使用者自訂的 `due_date` 用它，沒有用平台的）；`calendar_title_updated` 一律是 `null`；子任務違反階段之間的截止日限制回 400；任務不存在或不屬於自己（包括外部來源）回 404；組合 id 格式錯誤或來源前綴不認得回 400；沒帶任何欄位時同樣檢查 id，合法才回 200、不寫入 |
| PATCH | `/schedule/tasks/done` | ✅ | `ScheduleTaskDoneUpdate` | `{task_id, done, released, event_removed, released_stages}` | 標記完成或取消完成；已排程的項目標記完成、取消完成時的處理同 `PUT /manual-tasks/{task_id}`（`released_stages` 的 `task_id` 是組合 id；外部項目取消完成後平台仍回報完成時，項目仍是已完成，不呼叫 Google）；主任務回 400；任務不存在或不屬於自己（包括外部來源）回 404；組合 id 格式錯誤或來源前綴不認得回 400 |
| POST | `/schedule/suggest` | ✅ | `ScheduleSuggestInput`（偏好加選填的 `base_suggestion_id`） | `ScheduleSuggestion` | 產生建議並存成快照，回應帶新的 `suggestion_id`；每個使用者只留最新一份快照，不寫入行事曆；`base_suggestion_id` 要是 1–64 個字元的字串，否則回 422；帶了而且是這個使用者最新那份快照的編號時，只重排受影響的任務（其他任務留在原時段），回應的 `scheduled` 每一筆帶 `change`（`adjusted` 時段被移動、`added` 新加入，固定的是 `null`；`adjusted` 另帶 `previous_start`、`previous_end`，是原建議的時段）、`removed`（被拿掉的任務的 `task_id`、`title`）、`dropped`（原本在建議裡、重排後放不下的任務的 `task_id`、`title`、`reason`）；不是最新的、已過期或舊格式的快照則整份重新產生，`rebuilt` 是 `true`；同一個使用者的產生建議或確認正在進行時回 409 `REQUEST_IN_PROGRESS`；限流 10/分 |
| POST | `/schedule/confirm` | ✅ | `ScheduleConfirmInput` | `ScheduleConfirmResult` | 把快照寫入 Google Calendar；`suggestion_id` 沒帶或不是 1–64 個字元的字串回 422；快照過期，或 `suggestion_id` 不是最新那份快照的，回 409 `SUGGESTION_EXPIRED`（不建立事件、最新的快照不變）；同一個使用者的產生建議或確認正在進行時回 409 `REQUEST_IN_PROGRESS`（快照留著），稍後重試時快照已被用掉會回 409 `SUGGESTION_EXPIRED`；快照沒有比對用的資料（舊格式）也回 409 `SUGGESTION_EXPIRED`；建議裡的任務或時段在產生建議後有變化，或出現新的待排任務時，一筆都不寫入，回 409 `SUGGESTION_OUTDATED`（快照放回去，前端帶原編號呼叫 `/schedule/suggest` 取得調整後的建議）；`failed` 每一筆帶 `error_code`（只有寫入 Google 時的失敗：失敗原因，或寫回時任務已排入行事曆、已不存在、已經完成時是 `null`；前一個階段寫入失敗時後面的階段也列入，任務已經完成不擋後面的階段）；限流 10/分 |
| GET | `/schedule/removed-events` | ✅ | — | `list[RemovedCalendarEventOut]` | 已排入、還沒完成、不是主任務的項目裡，Google 日曆上的事件已被刪除的（Google 回 404、410 或狀態 `cancelled`）；階段任務帶 `later_stages`（勾選重新排程時會一起移除的後面階段）。依序向 Google 查詢，任何一個失敗整個請求就失敗：沒有連接、Google 回 401 或權限不足回 409 `REAUTH_REQUIRED`；Google 限流 429 `RATE_LIMITED`、逾時 504 `UPSTREAM_TIMEOUT`、Google 回 400 時 500 `INTERNAL_ERROR`、沒有主要行事曆或其他 Google 問題 502 `UPSTREAM_ERROR`；限流 10/分 |
| POST | `/schedule/removed-events/resolve` | ✅ | `ResolveRemovedEventsInput`（`reschedule`、`delete` 兩份組合 id 清單） | `ResolveRemovedEventsResult` | 先刪除 `delete` 的手動任務（規則同刪除任務），再清掉 `reschedule` 項目的 Google 日曆事件編號讓它回到待排；勾選的階段後面已排入、還沒完成、不在這次請求裡的階段，事件從 Google 刪除、編號一起清掉。處理每一項前再向 Google 確認事件仍然不存在，事件還在或已經沒有編號時不處理、算成功。單一項目的問題列在 `failed`（帶 `reason`、`error_code`；編號已被換掉時 `error_code` 是 `null`），繼續處理下一項：組合 id 格式錯誤、不存在或不屬於自己、要刪除外部項目、刪除途中任務被寫入新的 Google 事件。Google 與資料庫的錯誤停止處理、照 `/schedule/removed-events` 的狀態碼回應，已處理成功的不復原；限流 10/分 |
| POST | `/schedule/tasks/reschedule` | ✅ | `RescheduleTasksInput`（`task_ids`，組合 id，至少 1 筆，重複的只處理一次） | `RescheduleTasksResult` | 把已排進 Google 日曆的任務放回待排：先刪除 Google 事件（已不存在的 404、410 當作成功），再清掉 `calendar_event_id`、`scheduled_start`、`scheduled_end`；階段任務後面已排入、還沒完成、不在這次請求裡的階段一併處理。沒有 `calendar_event_id` 的任務不呼叫 Google，算成功。單一任務的問題列在 `failed`（帶 `reason`、`error_code`；編號已被換掉時 `error_code` 是 `null`），繼續處理下一個：組合 id 格式錯誤、不存在或不屬於自己、主任務、已完成。Google 的錯誤（包括授權失效 409 `REAUTH_REQUIRED`）停止處理、狀態碼同 `/schedule/removed-events`，已處理成功的不復原；`task_ids` 是空的回 422；限流 10/分 |

## 工作效率統計

| 方法 | 路徑 | 登入 | Request | Response | 說明 |
|---|---|---|---|---|---|
| GET | `/analytics/productivity` | ✅ | query `timezone`（IANA 時區，預設 `UTC`） | `ProductivitySummary` | 彙總可排程項目的完成狀況與週趨勢；時區不合法回 400 |

## Google Calendar

| 方法 | 路徑 | 登入 | Request | 說明 |
|---|---|---|---|---|
| POST | `/oauth/callback` | ✅ | `OAuthCallbackPayload` | 用授權碼換 token；授權碼無效回 400 `INVALID_REQUEST`；限流 10/分 |
| GET | `/oauth/status` | ✅ | — | 是否已連接 |
| GET | `/oauth/calendars` | ✅ | — | 使用者的行事曆清單；尚未連接回 409 `NOT_LINKED`，授權失效回 409 `REAUTH_REQUIRED`；限流 10/分 |

## 其他

| 方法 | 路徑 | 登入 | 說明 |
|---|---|---|---|
| POST | `/webhook` | GitHub 簽章 | PR 摘要機器人；簽章錯誤或伺服器沒設定密鑰回 401；限流 30/分（每個來源 IP）；`opened` 事件另外每小時 10 次（所有 PR、所有來源合計），超過時不呼叫 Gemini、不送 Discord，PR 留言寫摘要產生失敗 |
| GET | `/health` | — | 健康檢查 |

## 內部

| 方法 | 路徑 | 登入 | Response | 說明 |
|---|---|---|---|---|
| POST | `/internal/scheduled-sync` | 共用密鑰（`Authorization: Bearer <SCHEDULED_SYNC_SECRET>`） | `{"succeeded": n, "failed": n, "skipped": n}` | 由 GitHub Actions 每天呼叫（[ADR 0003](decisions/0003-scheduled-sync-trigger.md)），依序同步所有已連結的平台帳號；回應只帶筆數。密鑰錯誤、格式不對或伺服器沒設定密鑰回 401 `UNAUTHENTICATED`；限流 5/時 |

## 前端 server route

| 方法 | 路徑 | 說明 |
|---|---|---|
| GET | `/api/leetcode` | 代理 LeetCode 每日一題，不需登入 |
