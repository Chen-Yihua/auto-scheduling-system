# 確認排程只寫入這個分頁畫面上的建議

- 狀態：已核准
- 等級：高風險（決定確認時寫進 Google 日曆的是哪一份建議，涉及和外部系統同步的一致性與同時操作）
- 規格審查：有
- issue：#223
- PR：[#229](https://github.com/Chen-Yihua/auto-scheduling-system/pull/229)

## 簡短說明

使用者在兩個分頁各自產生排程建議時，在先產生的分頁按「確認」，會寫入另一個分頁的建議。這次讓確認請求帶上建議編號，只有編號是這個使用者最新那份建議時才寫入；不是時回 409，前端提示並重新產生建議。

## 背景

issue：[#223](https://github.com/Chen-Yihua/auto-scheduling-system/issues/223)

重現步驟（從程式碼推出，還沒在畫面上重現過；實作前先用 AC1 的測試確認重現）：

1. 使用者在分頁 A 產生排程建議 X。
2. 同一個使用者在分頁 B 產生排程建議 Y（例如用不同的偏好設定，或任務已經改過）。
3. 回到分頁 A 按「確認排程並寫入 Calendar」。

- 實際：寫進 Google 日曆的是建議 Y，分頁 A 的使用者沒看過 Y 的時段。
- 預期：寫入的是這個分頁畫面上的建議；那份建議已經不能用時，告訴使用者並重新產生。

根本原因：

- 快照（產生建議時存在快取裡的建議內容）的 key 只依使用者區分（`backend/routers/schedule.py:77`），每次產生建議都蓋掉舊的快照（`:174`）。
- 確認不收任何識別，直接用 `cache_pop` 拿這個使用者目前的快照寫入（`backend/routers/schedule.py:200`）；前端確認時不送內容（`frontend/composables/useSchedule.ts:112`）。

設計需要的現況：

- 同一個使用者的產生建議與確認，同一時間只有一個在進行（#221 的 `_schedule_lock`）。鎖可能失效（ADR 0007），所以 #218 另外用 `cache_pop` 讓同一份快照只被一個確認拿到。
- 確認在建立任何 Google 事件之前失敗時，用 `cache_set_if_absent` 放回快照，已有新快照時不蓋掉。
- `core/cache.py` 有設 Redis 時用 Redis，沒設時用記憶體；正式環境沒有設，部署後快取清空。已經有一個用 Lua script 做的原子操作（比對和刪除一次做完，中間不會插入別的操作）`cache_delete_if_equals`（釋放鎖用）。
- 前端確認收到 409 `SUGGESTION_EXPIRED`（排程建議已過期）時，顯示提示並自動重新產生建議。產生建議失敗時，畫面上的建議清空、確認按鈕不顯示。

## 需求

### 確認只寫入帶來的那份建議

1. 產生建議成功時，回應帶一個新的建議編號（`suggestion_id`，猜不到的隨機字串），和快照存在一起；每個使用者只保留最新的一份快照，產生新建議就取代舊的。
2. 確認請求帶 `suggestion_id`；編號是這個使用者最新那份快照的編號時，照現在的流程寫入那份快照。
3. 這個使用者沒有快照（已過期或已確認），或編號不是最新那份快照的時，回 409 `SUGGESTION_EXPIRED`（`detail` 照舊是「排程建議已過期，請重新產生」），不建立任何 Google 事件，最新的快照不受影響。
4. 比對編號和拿走快照是同一個不可分割的操作：拿到的一定是請求編號的那份，同一份快照只會被一個確認拿到；鎖失效時也一樣。

### 請求格式錯誤時不寫入

5. 確認沒帶 body、沒帶 `suggestion_id`，或 `suggestion_id` 不是 1 到 64 個字元的字串時，回 422 `VALIDATION_ERROR`（request 不符合格式），不建立任何 Google 事件，快照不變。

### 舊分頁提示並重新產生

6. 前端確認時，送出最近一次成功產生建議時拿到的 `suggestion_id`。
7. 前端確認收到 409 `SUGGESTION_EXPIRED` 時，提示的標題是「排程建議已失效」，內容是「這份建議已過期，或已在其他分頁重新產生。正在重新產生排程建議，完成後請確認內容再按確認排程」，並照舊自動重新產生建議。

## 不做

- 不讓每個分頁各保留一份建議：較早的建議是照當時的任務與空檔算的，另一個分頁確認後，較早那份的部分項目會寫入失敗；只留最新一份，使用者確認的一定是看過的最新結果。
- 不處理兩個分頁輪流失效：分頁 A 收到 409 後自動重新產生的建議，會取代分頁 B 的建議；分頁 B 按確認同樣收到 409、重新產生。不會寫錯資料，每次重新產生後都要使用者再按確認，不會自己循環。
- 不讓沒帶編號的頁面照常確認：部署前就開著的舊頁面，以及前端比後端先上線時拿不到編號的頁面，確認會回 422，重新整理或按「重新產生」後就正常。回 409 的話，前端會自動重新產生，但舊頁面下一次確認仍不帶編號，會一直卡住。
- 不處理快取裡改版前格式的快照（沒有建議編號）：正式環境部署後快取就清空；本機有設 Redis 時最多 30 分鐘後過期。

## 驗收條件

### 按確認只寫入這個分頁畫面上的建議

| # | 需求 | 條件 |
|---|---|---|
| AC1 | 1、2、3 | 同一個使用者產生建議 X、再產生建議 Y 後，帶 X 的 `suggestion_id` 確認：回 409 `SUGGESTION_EXPIRED`，不建立任何 Google 事件；接著帶 Y 的 `suggestion_id` 確認，建立的 Google 事件就是 Y 的 `scheduled` |
| AC2 | 2 | 帶最新那份快照的 `suggestion_id` 確認：回 200，建立的 Google 事件就是那份建議的 `scheduled` |
| AC3 | 3 | 帶的 `suggestion_id` 不是這個使用者最新那份快照的（沒有快照、已確認過、別的使用者的、不存在的）：回 409 `SUGGESTION_EXPIRED`，`detail` 是「排程建議已過期，請重新產生」，不建立任何 Google 事件；這個使用者最新的快照內容不變，帶它的編號仍然可以確認 |

### 請求格式錯誤時不寫入

| # | 需求 | 條件 |
|---|---|---|
| AC4 | 5 | 確認請求的 `suggestion_id` 沒帶或不是 1 到 64 個字元的字串：回 422 `VALIDATION_ERROR`，不建立任何 Google 事件；之後帶正確的編號確認回 200 |

### 舊分頁按確認時提示並重新產生

| # | 需求 | 條件 |
|---|---|---|
| AC5 | 6 | 前端按「確認排程並寫入 Calendar」時，body 是 `{ suggestion_id: <最近一次成功產生建議時拿到的編號> }`，包括收到 409 後自動重新產生拿到的新編號 |
| AC6 | 7 | 前端確認收到 409 `SUGGESTION_EXPIRED` 時，顯示標題「排程建議已失效」、內容「這份建議已過期，或已在其他分頁重新產生。正在重新產生排程建議，完成後請確認內容再按確認排程」的提示，並重新產生建議 |

### 技術保證

| # | 需求 | 條件 |
|---|---|---|
| AC7 | 1 | 同一個使用者每次產生建議，`suggestion_id` 都不同 |
| AC8 | 4 | 快取的「編號相同才拿走」在編號相同時拿到快照，之後快取裡沒有這份快照；比對與取出之間不會插入其他快取操作（有沒有設 Redis 都一樣） |
| AC9 | 4 | 快取的「編號相同才拿走」在編號不同、沒有快照或已過期時拿不到，快取裡的快照與有效時間都不變（有沒有設 Redis 都一樣） |
| AC10 | 4 | 鎖失效（兩個請求都拿得到鎖）時，兩個帶同一個 `suggestion_id` 的確認同時送到：只有一個建立 Google 事件，另一個回 409 `SUGGESTION_EXPIRED` |

### 回歸保證

呼叫確認的既有測試改成帶產生建議拿到的 `suggestion_id`，讀寫快照的測試改成新的快照格式，原有行為的驗證要求不變；這是 API 與快照格式改變，不是配合錯誤行為。現有測試足以保護下列行為，不用另外補。

| # | 既有行為 | 保護它的測試（`backend/tests/` 下） |
|---|---|---|
| R1 | 確認在建立任何 Google 事件之前失敗時放回建議，帶同一個編號可以再確認；已有更新的建議時不蓋掉 | `unit/test_schedule_router.py` 的 `test_issue_218_confirm_race_ac7_*`、`ac8_*`、`ac9_*`、`ac13_*` |
| R2 | 開始建立 Google 事件之後失敗，不放回建議 | 同上 `ac11_*`：第二次確認帶同一個編號，證明 409 是因為沒放回 |
| R3 | 同一個使用者同時只有一個產生建議或確認在進行；拿不到鎖回 409 `REQUEST_IN_PROGRESS`，建議留著；回任何結果後都釋放鎖 | `unit/test_schedule_router.py` 的 `test_issue_221_overlap_confirm_ac2_*` 到 `ac9_*`、`ac11_*`；`integration/test_schedule_api.py` 的 `test_issue_221_overlap_confirm_ac1_*` |
| R4 | 鎖失效時，兩個確認寫回同一個任務，後寫回的事件被刪掉 | `integration/test_schedule_api.py` 的 `test_issue_221_overlap_confirm_ac13_*`：兩個分頁各帶自己的編號 |
| R5 | 確認每分鐘限流 10 次；422 不計入 | `integration/test_google_endpoints_rate_limit_api.py`：確認要拿得到快照、帶它的編號，才會走到呼叫 Google |
| R6 | 沒登入時確認回 401，不看 body | `integration/test_schedule_api.py` 的 `test_confirm_schedule_requires_login` |
| R7 | 錯誤代碼與錯誤回應格式 | `integration/test_error_codes_api.py`、`integration/test_error_responses_api.py` |
| R8 | 確認寫入的是快照、不重新計算；確認後快照被拿走 | `unit/test_schedule_router.py` 的 `test_confirm_schedule_writes_the_snapshot_without_recomputing`；`integration/test_schedule_api.py` 的 `test_suggest_then_confirm_writes_exactly_what_the_user_saw` |
| R9 | 有鎖時兩個確認同時送到，只建立一個事件，任務的 `calendar_event_id` 就是那個事件 | `integration/test_schedule_api.py` 的 `test_issue_218_confirm_race_ac1_ac2_*`、`ac3_*` |

## 實作計畫

### 後端

- `backend/core/cache.py`：新增「欄位相同才拿走」的原子操作（例如 `cache_pop_if_field_equals(key, field, value)`）。Redis 用一個 Lua script 讀出、用 `cjson` 解開比對欄位、相同才刪並回傳原本的字串（不要解開再編碼：空清單會變成 `{}`）；key 不存在時 `GET` 在 Lua 裡是 `false`，要先判斷再解開。記憶體版在同一段同步程式裡比對與刪除。CI 沒有 Redis，這個 script 合併前至少要用真實的 Redis 驗證一次；無法驗證時，請開發者確認是否接受風險。不改 CI。
- `backend/schemas/schedule.py`：`ScheduleSuggestion` 加 `suggestion_id`；新增確認的 request model `ScheduleConfirmInput`（`suggestion_id` 長度 1 到 64）。
- 編號用 `secrets.token_hex(16)` 產生（32 個字元，和 `_schedule_lock` 的 token 同一種做法）；確認時接受 1 到 64 個字元，之後換格式不用改 API。
- `backend/routers/schedule.py`：
  - 產生建議：產生編號，快照改存 `{suggestion_id, scheduled}`，key 不變（每個使用者一份），回應帶編號。
  - 確認：拿到鎖之後，用上面的原子操作拿快照；拿不到就回 `SUGGESTION_EXPIRED`。之後的檢查、建立事件、失敗時放回，照現在的流程。
- 文件：`docs/api.md` 的 `POST /schedule/suggest`（回應多編號）、`POST /schedule/confirm`（request 改成 `ScheduleConfirmInput`；編號不是最新的一份也回 409 `SUGGESTION_EXPIRED`；沒帶或格式不對回 422）；`docs/architecture.md`「排程建議與確認」寫明每個使用者只留最新一份快照、確認要帶它的編號。

### 前端

- `frontend/types/schedule.ts`：`ScheduleSuggestion` 加 `suggestion_id`。
- `frontend/composables/useSchedule.ts`：記下最近一次成功產生建議的編號（失敗時清掉），確認時送出；改 409 `SUGGESTION_EXPIRED` 的提示文字。

### 為什麼用原子的「編號相同才拿走」

拿快照有三種做法，都要在鎖失效時仍然只寫入請求那份、只寫一次：

| 做法 | 鎖失效時的問題 |
|---|---|
| 先 `cache_get` 比對，相同再 `cache_pop`，拿到的不同就放回（或直接 `cache_pop` 再比對，不同就放回） | 比對與拿走之間有空檔，要再比對一次、拿錯就放回：放回前，帶正確編號的確認會讀不到而誤回 409；放回會把別人快照的有效時間重設成 30 分鐘；三步的組合要另外寫測試插進空檔才驗得到 |
| 原子的「編號相同才拿走」（採用） | 沒有空檔：拿不到就是不符，不用放回，別人的快照完全不動 |
| 快照拆成「目前編號」與「內容」兩個 key，用既有的 `cache_delete_if_equals` 搶編號 | 不用新的 Lua script，但每次產生建議要清掉舊內容，否則記憶體版的舊內容不會被清（記憶體版只在讀到時才刪過期資料）；兩個 key 的寫入順序也要另外保證 |

Redis 官方文件對「比對後刪除」建議用 Lua script 一次做完，和這個 repo 釋放鎖的做法相同。

考慮過、沒選的其他做法：

- 每個分頁各留一份快照：開發者選了只留最新一份，理由見「不做」。
- 確認時由前端送整份建議內容：前端可以竄改，後端還要重新驗證；現在用快照就是為了避免這點。

## 測試對應

| AC | 測試位置 | 情境與驗證細節 |
|---|---|---|
| AC1（重現 bug） | `backend/tests/integration/test_schedule_api.py` | 產生 X 後改偏好或任務再產生 Y，讓兩份的 `scheduled` 不同；確認 Y 時比對建立的事件標題與時段。修正前要因為寫入了 Y 而失敗，不能因為回應還沒有 `suggestion_id` 就先失敗（取不到時送任意字串） |
| AC2 | 同上 | 產生建議後帶它的編號確認 |
| AC3 | 同上 | 參數化：沒產生過建議；快照已過期；同一個編號確認第二次；P 帶 Q 的編號（之後 P、Q 各自帶自己的編號都回 200）；帶 64 個字元、和快照不同的編號（之後帶正確編號回 200，建立的事件和快照相同） |
| AC4 | 同上 | 參數化：不帶 body、`{}`、`""`、65 個字元、數字 `123`，都回 422 並檢查 `error_code`。另外驗證合法最小長度：1 個字元的編號通過格式檢查，回 409 `SUGGESTION_EXPIRED` 而不是 422。最後帶正確編號回 200 |
| AC5 | `frontend/tests/composables/useSchedule.test.ts` | 產生建議回 `s1` 後確認，body 是 `{ suggestion_id: 's1' }`；409 後自動重新產生回 `s2`，再確認時 body 是 `{ suggestion_id: 's2' }`。改既有「確認沒有 body」的測試 |
| AC6 | 同上 | 比對 toast 的 title、description 完整文字，接著呼叫 `/schedule/suggest`；重新產生成功後不會自動再呼叫確認。重新產生失敗時，照產生建議失敗的既有處理：畫面上的建議清空、不顯示確認按鈕，也不呼叫確認。改既有「排程建議已過期」的測試 |
| AC7 | `backend/tests/integration/test_schedule_api.py` | 連續產生兩次建議 |
| AC8 | `backend/tests/unit/test_cache.py` | 記憶體版與 Redis 版（CI 用替身確認比對與刪除在同一次 script 呼叫裡）。script 合併前用真實的 Redis 驗證編號相同、不同、沒有、已過期四種，以及確認回 200 與 409，結果寫在 PR 描述；無法驗證時請開發者確認是否接受風險。router 只用這個操作拿快照、不另外呼叫 `cache_get`、`cache_pop`，由實作審查對照程式確認 |
| AC9 | 同上 | 編號不同、沒有、已過期三種，值與有效時間都沒變；Redis 版的驗證同 AC8 |
| AC10 | `backend/tests/integration/test_schedule_api.py` | 讓 `_schedule_lock` 不擋；第二個確認在第一個查空檔時送出，兩個帶同一個編號。每個任務只建立一個事件 |
