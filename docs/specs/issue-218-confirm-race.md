# 同一份排程建議只能被一個確認請求寫入 Google 日曆

- 狀態：部分被 [issue-221-overlap-confirm](issue-221-overlap-confirm.md) 取代（AC2）
- 等級：高風險（改變同時操作時的資料一致性，以及和 Google 日曆同步的一致性）
- 規格審查：有
- issue：#218
- PR：#222

## 簡短說明

同一份排程建議的兩個確認請求同時送到時，只有一個請求寫入 Google 日曆，另一個回 409 `SUGGESTION_EXPIRED`，不建立任何事件。

## 背景

issue：[#218](https://github.com/Chen-Yihua/auto-scheduling-system/issues/218)

使用者在兩個分頁幾乎同時按「確認排程」，或網路重送同一個確認請求時，同一個任務會在 Google 日曆上建立兩個事件。

重現步驟（從程式碼推出，還沒有在畫面上實際重現）：

1. 在分頁 A 打開排程頁，產生排程建議。
2. 在分頁 B 打開同一個排程頁。
3. 在兩個分頁幾乎同時按「確認」。第二個請求要在第一個請求刪掉快照（產生建議時存在快取裡的建議內容）之前送到。

- 實際：兩個分頁都顯示確認成功，Google 日曆上同一個任務、同一個時段出現兩個事件。後寫進資料庫的事件編號會蓋掉先寫的，所以其中一個事件沒有任何任務記錄它，之後在系統裡重新排程或刪除任務時也不會處理到它。
- 預期：同一份建議只寫入一次，比較晚送到的請求不建立任何事件。

根本原因：`POST /schedule/confirm`（`backend/routers/schedule.py:160`）讀快照和刪快照是兩次分開的操作，中間還有其他 `await`：

1. `cache_get(snapshot_key)` 讀快照（`backend/routers/schedule.py:175`）。
2. `get_all_schedulable_items` 讀任務（`backend/routers/schedule.py:180`）。
3. `get_free_slots_for_user(user_id, use_cache=False)` 向 Google 查空檔（`backend/routers/schedule.py:181`）。
4. `cache_delete(snapshot_key)` 刪快照（`backend/routers/schedule.py:185`）。
5. `create_calendar_events_for_scheduled_tasks` 逐筆建立 Google 事件（`backend/routers/schedule.py:186`）。

第二個請求在第一個請求走到第 4 步之前做第 1 步，就會讀到同一份快照。寫入前的檢查 `check_suggestion_still_valid`（`backend/services/scheduler.py:345`）判斷任務是否已寫入過，只看任務有沒有 `calendar_event_id`（`backend/services/scheduler.py:375`）；兩個請求都在寫入前讀任務，所以兩邊都會通過這項檢查。

其他相關的現況：

- `backend/core/cache.py` 只提供 `cache_get`、`cache_set`、`cache_delete`。有設 `REDIS_URL` 時用 Redis，沒設時用記憶體。
- 快照的 key 只依使用者區分（`_suggestion_snapshot_key`）。每次產生建議（`POST /schedule/suggest`）都會用新的快照蓋掉舊的，有效時間 30 分鐘（`SUGGESTION_SNAPSHOT_TTL_SECONDS`）。
- 前端收到 409 `SUGGESTION_EXPIRED` 時，會顯示「排程建議已過期」並自動重新產生建議（`frontend/composables/useSchedule.ts` 的 `confirmSchedule`）。
- 現在讀任務或查空檔失敗時，快照還在，使用者可以直接再按一次「確認」。

## 需求

1. 同一份快照只能被一個確認請求拿到：讀快照和刪快照要合成一次不能被其他請求插進來的操作，有設 Redis、沒設 Redis 時都要成立。
2. 沒拿到快照的確認請求回 409 `SUGGESTION_EXPIRED`，不建立任何 Google 事件。行為和「先後送出兩次」時一樣。
3. 拿到快照之後、開始建立 Google 事件之前失敗時（讀任務失敗、查空檔失敗），把快照放回快取，讓使用者可以直接再按一次「確認」。
4. 放回快照時，如果快取裡已經有別的快照（使用者在這段時間重新產生了建議），不放回，保留比較新的快照。
5. 開始建立 Google 事件之後，不論成功或失敗都不放回快照。
6. 放回快照本身失敗時，仍回傳原本的錯誤，放回的失敗另外記 log。

## 不做

- 不處理「兩份不同的建議包含同一個任務」的情況：例如分頁 A 確認後還在逐筆寫入 Google 時，分頁 B 重新產生建議並確認。這種情況需要在資料庫寫回事件編號時加上條件，並在條件不成立時刪掉多建立的 Google 事件。修法要開發者另外決定，已開 [#221](https://github.com/Chen-Yihua/auto-scheduling-system/issues/221) 追蹤。
- 放回快照時，如果使用者在這段時間產生的新建議已經被確認掉、快取裡沒有快照，仍會放回原本的快照。原因：前端確認成功後會馬上重新產生建議（`frontend/composables/useSchedule.ts` 的 `confirmSchedule`），通常會產生新的快照；放回的快照裡已經寫入的任務，確認時會被 `check_suggestion_still_valid` 擋下；和新建議寫入中重疊的情況屬於 #221。
- 拿走快照後請求被中斷（例如 instance 關閉），快照不放回。結果是下一次確認回 409、前端重新產生建議，不會重複建立事件。
- 比較晚的請求不回傳第一個請求的確認結果：要多存一份確認結果、處理等待與逾時，而前端收到 409 時已經會重新產生建議。
- 前端不改：前端已經會處理 409 `SUGGESTION_EXPIRED`。

## 假設

1. 放回快照時，有效時間重新給 30 分鐘（`SUGGESTION_SNAPSHOT_TTL_SECONDS`），不另外記剩下的時間。依據：只有失敗時才放回，多給的時間最多 30 分鐘，影響很小；確認前仍會用當下的任務與空檔檢查每一筆。
2. 「開始建立 Google 事件之前」指的是呼叫 `create_calendar_events_for_scheduled_tasks` 之前。這個函式裡面也可能在建立第一個事件前失敗（例如取得 access token 失敗），但從外面分不出它是在建立事件前還是後失敗，所以呼叫它之後的失敗一律不放回。依據：同一個請求剛查過空檔、已經取得過 token，在這兩步之間失敗的機率很低；放錯的代價是重複事件，不放的代價只是使用者要重新產生建議。
3. Redis 用交易（`MULTI`/`EXEC`）把 GET 和 DEL 一起送出，不用 `GETDEL` 指令。依據：`GETDEL` 要 Redis 6.2 以上，正式環境 Redis 的版本查不到；交易在所有版本都能用，效果一樣。
4. 放回快照失敗時回傳原本的錯誤（需求 6），不回傳快取的錯誤。依據：原本的錯誤（例如要重新授權 Google）才是使用者要處理的；快照沒放回時，下一次確認回 409、前端重新產生建議，不會重複建立事件。

## 驗收條件

| # | 需求 | 條件 |
|---|---|---|
| AC1 | 1、2 | 同一份建議的第二個確認請求，在第一個請求開始建立 Google 事件之前送到時，每個任務只建立一個 Google 事件 |
| AC2 | 2 | 同一份建議的第二個確認請求，在第一個請求開始建立 Google 事件之前送到時，第二個請求回 409 `SUGGESTION_EXPIRED`，不建立任何 Google 事件 |
| AC3 | 1 | 同一份建議的第二個確認請求，在第一個請求開始建立 Google 事件之前送到時，每個任務的 `calendar_event_id` 是 Google 上那個唯一事件的編號 |
| AC4 | 1 | 沒設 Redis 時，從快取拿快照後，快取裡不再有這個快照；再拿一次得到「沒有」 |
| AC5 | 1 | 有設 Redis 時，拿快照是用同一個交易送出 GET 與 DEL，回傳 GET 的內容 |
| AC6 | 1、2 | 快照不存在或已過期時，拿快照得到「沒有」，確認請求回 409 `SUGGESTION_EXPIRED`（有設、沒設 Redis 都一樣） |
| AC7 | 3 | 確認時查空檔失敗：回傳查空檔的錯誤，快照放回快取；接著再送一次確認，照原本的快照寫入 |
| AC8 | 3 | 確認時讀任務失敗：快照放回快取 |
| AC9 | 4 | 確認時查空檔失敗，而這段時間使用者產生了新的建議：快取裡保留新的快照，不被舊的蓋掉 |
| AC10 | 4 | 有設 Redis 時，放回快照用「key 不存在才寫入」（`SET NX`）並帶 30 分鐘的有效時間 |
| AC11 | 5 | 呼叫建立 Google 事件之後失敗（例如寫回資料庫失敗）：快照不放回，再送一次確認回 409 `SUGGESTION_EXPIRED` |
| AC12 | 1 | 只送出一次確認時，建議裡的任務照常寫入 Google 日曆並記下事件編號；同一份建議再確認一次回 409 |
| AC13 | 6 | 確認時查空檔失敗，而放回快照也失敗：回傳查空檔的錯誤，不是快取的錯誤 |

## 實作計畫

1. `backend/core/cache.py`：
   - 新增 `cache_pop(key)`：讀出值並刪掉，回傳讀到的值，沒有或過期時回 `None`。
     - Redis：`pipeline(transaction=True)` 送出 GET 與 DEL，取 GET 的結果。
     - 記憶體：`_memory_store.pop(key, None)`，過期的當作沒有。`dict.pop` 中間沒有 `await`，同一個 event loop 裡的其他請求插不進來。
   - 新增 `cache_set_if_absent(key, value, ttl_seconds)`：key 不存在（記憶體裡過期的也算不存在）才寫入。
     - Redis：`set(key, payload, ex=ttl_seconds, nx=True)`。
     - 記憶體：先檢查再寫入，中間沒有 `await`。
2. `backend/routers/schedule.py` 的 `confirm_schedule`：
   - 一開始用 `cache_pop` 拿快照，拿不到就丟 `ConflictError(..., error_code="SUGGESTION_EXPIRED")`。
   - 讀任務、查空檔、`check_suggestion_still_valid` 包在 `try` 裡；丟出例外時用 `cache_set_if_absent` 放回原本的快照（原本存在快取裡的 list，不是轉換後的 `scheduled`），再把例外原樣丟出。
   - 放回時丟出的例外用 `logger.exception` 記下後忽略，丟出的仍是原本的例外。
   - 拿掉原本寫入前的 `cache_delete` 與它的註解，改在 `cache_pop` 那裡用一行註解寫原因：讀和刪分開時，兩個請求會拿到同一份快照，重複建立事件。
3. 更新 `docs/api.md` 的 `/schedule/confirm` 說明：同一份建議同時確認時，只有一個請求寫入，其他回 409 `SUGGESTION_EXPIRED`。
4. 測試照「測試對應」。

考慮過、沒選的做法：

- 另外加一把鎖（Redis `SET NX` 的鎖 key）：拿到鎖的請求才能確認。要多處理鎖的過期與釋放，效果和讀刪合一相同。
- 只在資料庫寫回事件編號時加條件：寫回時兩個 Google 事件都已經建立了，還要回頭刪掉多的那個，不能單獨解決這個 issue。留給 #221。
- 放回快照時直接 `cache_set`：使用者在這段時間重新產生的建議會被舊的快照蓋掉，下一次確認就會寫入使用者沒看到的內容。

## 測試對應

| AC | 測試或驗證步驟 | 預期結果 | 改程式前是否失敗 |
|---|---|---|---|
| AC1 | `integration/test_schedule_api.py`：產生建議後才換上假的查空檔（產生建議也會查空檔，先換上的話第二個請求會在快照存好之前送出，改程式前也會通過），再送 `POST /schedule/confirm`（第一個請求）；假的查空檔第一次被呼叫時（第一個請求查空檔時），在裡面用同一個 client 再送一次 `POST /schedule/confirm`（第二個請求）並記下回應，之後的呼叫直接回傳空檔；假的建立事件記下每次呼叫。不用 `asyncio.Event` 等兩個請求都進到查空檔：修好後第二個請求不會查空檔，測試會卡住 | 建立事件的函式總共被呼叫一次，寫入的任務清單和建議相同 | 是（改程式前第二個請求也拿得到快照，建立事件被呼叫 2 次） |
| AC2 | 同 AC1 的測試 | 第一個請求回 200；第二個請求回 409、`error_code` 是 `SUGGESTION_EXPIRED` | 是 |
| AC3 | `integration/test_schedule_api.py`：同 AC1 的時序，但讀任務與寫回用真的 crud 和記憶體資料庫（手動任務）；換掉查空檔、取得 Google token（`google_calendar._get_access_token_and_primary_calendar_id`）與建立 Google 事件（`google_calendar.create_calendar_event`，每次回傳不同的事件編號） | Google 建立事件只被呼叫一次，資料庫裡任務的 `calendar_event_id` 等於那次回傳的編號 | 是 |
| AC4 | `unit/test_cache.py`：沒設 Redis，`cache_set` 後 `cache_pop` 兩次 | 第一次回傳存的值，第二次回 `None`，`cache_get` 也回 `None` | 否（新函式） |
| AC5 | `unit/test_cache.py`：換上假的 Redis client，記下 pipeline 送出的指令與 `transaction` 參數 | 用 `transaction=True` 的 pipeline 依序送 GET、DEL，回傳 GET 的 JSON 解析結果 | 否（新函式） |
| AC6 | `unit/test_cache.py`：記憶體快取過期後 `cache_pop`；假 Redis 的 GET 回 `None`。確認 API 的 409 由既有的 `unit/test_schedule_router.py::test_confirm_schedule_returns_409_when_suggestion_expired` 涵蓋 | `cache_pop` 都回 `None`；既有測試照常通過（丟出 `SUGGESTION_EXPIRED`） | 否（新函式） |
| AC7 | `unit/test_schedule_router.py`：存快照後，假的查空檔丟 `ExternalServiceError`；確認一次，換回正常的查空檔再確認一次 | 第一次丟出同一個例外，`cache_get` 讀得到原本的快照；第二次寫入的內容和原本的快照相同 | 否（目前快照在查空檔之後才刪，所以剛好通過；這條防止改成先拿快照後漏掉放回） |
| AC8 | `unit/test_schedule_router.py`：假的讀任務丟例外 | 丟出同一個例外，`cache_get` 讀得到原本的快照 | 否（同上，目前剛好通過） |
| AC9 | `unit/test_schedule_router.py`：假的查空檔在丟例外前，用 `cache_set` 存一份新的快照 | 例外丟出後，`cache_get` 讀到的是新的快照 | 否（目前也不會蓋掉，因為目前沒刪就丟例外） |
| AC10 | `unit/test_cache.py`：假 Redis 記下 `set` 的參數；記憶體版本測「已有值時不覆寫、沒有或已過期時寫入」 | Redis 收到 `nx=True`、`ex=ttl_seconds`；記憶體版本行為如前 | 否（新函式） |
| AC11 | `unit/test_schedule_router.py`：假的 `create_calendar_events_for_scheduled_tasks` 丟例外 | 丟出例外後 `cache_get` 回 `None`；再呼叫一次 `confirm_schedule` 丟出 `SUGGESTION_EXPIRED` | 否 |
| AC12 | 既有的 `integration/test_schedule_api.py::test_suggest_then_confirm_writes_exactly_what_the_user_saw` | 照常通過 | 否 |
| AC13 | `unit/test_schedule_router.py`：假的查空檔丟 `ExternalServiceError`，`cache_set_if_absent` 換成丟 `redis.exceptions.ConnectionError` 的假函式 | 丟出的是那個 `ExternalServiceError` | 不適用（新行為） |

## 修改紀錄

| 日期 | 修改 | 原因 | 確認者 |
|---|---|---|---|

## 請你決定

無
