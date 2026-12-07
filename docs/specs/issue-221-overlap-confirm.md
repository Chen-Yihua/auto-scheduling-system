# 同一個使用者同時只有一個產生排程建議或確認排程在進行

- 狀態：已核准
- 等級：高風險（改變同時操作時的資料一致性，以及和 Google 日曆同步的一致性；改部署設定）
- 規格審查：有
- issue：#221
- PR：#224

## 簡短說明

同一個使用者的「產生排程建議」與「確認排程」改成同一時間只能有一個在進行，另一個回 409 `REQUEST_IN_PROGRESS`。寫回 Google 事件編號改成只在任務還沒有事件編號時寫入，寫不進去就刪掉剛建立的 Google 事件。查空檔不再用 60 秒快取，確認寫入後產生的建議會用最新的空檔。

## 背景

issue：[#221](https://github.com/Chen-Yihua/auto-scheduling-system/issues/221)

使用者在分頁 A 確認排程、後端還在逐筆建立 Google 事件時，在分頁 B 重新產生建議並確認，同一個任務可能在 Google 日曆上有兩個事件，或兩個不同的任務排進同一個時段。

重現步驟（從程式碼推出，還沒有在畫面上實際重現）：

1. 在分頁 A 產生排程建議，建議裡有多個任務。
2. 在分頁 A 按「確認」。後端開始逐筆在 Google 日曆建立事件。
3. 分頁 A 還在寫入時，在分頁 B 產生排程建議。
4. 分頁 A 寫完之前，在分頁 B 按「確認」。
5. 偶爾發生：分頁 B 要在分頁 A 寫完之前完成第 3、4 步；建議裡的任務越多，分頁 A 寫入越久，越容易發生。

- 實際：
  - 分頁 A 還沒寫回事件編號的任務，分頁 B 會再建立一個事件。後寫進資料庫的事件編號蓋掉先寫的，被蓋掉的事件沒有任何任務記錄它，之後重新排程或刪除任務時都處理不到，會一直留在日曆上。
  - 分頁 B 產生建議時查到的空檔不含分頁 A 還沒寫的事件，所以分頁 B 可能把別的任務排進分頁 A 正要寫的時段。分頁 B 確認前的檢查也看不到分頁 A 還沒寫的事件，擋不下來。
- 預期：每個任務在 Google 日曆上只有一個由確認排程建立的事件；確認寫入的時段不會和另一個確認正在寫的事件撞期。

根本原因：產生建議與確認的檢查，都假設讀到的任務與 Google 空檔是完整的，但另一個確認可能正在寫入：

- `POST /schedule/suggest`（`backend/routers/schedule.py:139`）讀任務、查空檔、存快照（產生建議時存在快取裡的建議內容），沒有擋同一個使用者正在進行的確認。
- `POST /schedule/confirm`（`backend/routers/schedule.py:160`）用 `check_suggestion_still_valid`（`backend/services/scheduler.py:345`）檢查，只跳過已有 `calendar_event_id` 的任務（`backend/services/scheduler.py:375`）與已被占用的時段；另一個確認還沒寫到的任務與事件都看不到。
- `create_calendar_events_for_scheduled_tasks`（`backend/services/google_calendar.py:154`）逐筆建立 Google 事件後，呼叫 `set_calendar_event_id_for_composite`（`backend/crud/schedulable_items.py:237`）寫回。手動任務走 `set_calendar_event_id`（`backend/crud/manual_task.py:503`），外部項目走 `_update_external`（`backend/crud/schedulable_items.py:60`），兩者都不帶條件，直接覆寫 `calendar_event_id`。

其他相關的現況：

- #218（PR #222）讓同一份快照只能被一個確認請求拿到（`cache_pop`），第二個確認回 409 `SUGGESTION_EXPIRED`。這次處理的是兩份不同的快照包含同一個任務。
- 快照的 key 只依使用者區分（`_suggestion_snapshot_key`），每次產生建議都蓋掉舊的快照。
- 清掉事件編號的 `clear_calendar_event_id_for_composite`（`backend/crud/schedulable_items.py:221`）已經是條件寫入：filter 裡帶目前的事件編號。
- `core/cache.py` 有 `cache_set_if_absent`（key 不存在才寫入）、`cache_pop`、`cache_delete`；沒有「值相同才刪」。
- 正式環境沒有設 `REDIS_URL`，快取存在記憶體，instance（Cloud Run 上跑後端的一份程式）之間不共用；`.github/workflows/deploy.yml:160` 每次部署帶 `--max-instances=3`。開發者在 Cloud Run 只用一個 instance。
- `REQUEST_IN_PROGRESS`（409）已經存在，ADR 0005 對照表的定義是「同一個請求還在處理中；稍後重試會成功」，用在 Idempotency-Key 重送（`backend/routers/manual_task.py:280`）與同一個主任務的階段衝突（`:371`）。
- 查空檔的 `get_free_slots_for_user`（`backend/services/google_calendar.py:110`）把結果存進快取 `free_slots:<使用者 id>`，有效 60 秒（`FREE_SLOTS_CACHE_TTL_SECONDS`，`:27`）。產生建議讀快取（`backend/routers/schedule.py:113`）；確認用 `use_cache=False` 不讀快取（`:183`），但查到的結果仍會寫進快取。確認時還沒建立事件，所以確認完成後 60 秒內產生的建議，用的是寫入前的空檔，會把任務排進剛被占用的時段（確認前的檢查會擋下，但使用者看到一份確認不了的建議）。這份快取是 2026-09-06 為了合併 `/oauth/available` 與產生建議的重複查詢加的；`/oauth/available` 已不存在，現在只有產生建議與確認會查空檔。
- 前端確認收到 409 `SUGGESTION_EXPIRED` 時，會自動重新產生建議（`frontend/composables/useSchedule.ts:128`）；其他錯誤顯示通用的錯誤提示，說明是「伺服器暫時發生錯誤，請稍後再試一次」加上後端的 `detail`。產生建議失敗時，畫面上的建議會清空（`frontend/composables/useSchedule.ts:62`）。

## 需求

### 每個使用者一把鎖

1. 每個使用者有一把排程的鎖，存在快取裡（`core/cache.py`，有設 Redis 時在 Redis，沒設時在記憶體）。
2. 產生建議（`POST /schedule/suggest`）在讀任務之前拿鎖，存好快照之後釋放。
3. 確認（`POST /schedule/confirm`）在拿快照之前拿鎖，回傳結果之前釋放。
4. 拿不到鎖時，產生建議與確認都回 409 `REQUEST_IN_PROGRESS`，`detail` 是「排程正在產生或寫入中，請稍後再試」，不做其他事。
5. 確認拿不到鎖時，快照留在快取裡，不被拿走。
6. 產生建議與確認不論成功或丟出錯誤，都釋放自己拿到的鎖。
7. 釋放鎖時，只有鎖還是自己拿的那一把才刪；自己的鎖已過期、被別的請求拿走時，不刪別人的鎖。
8. 鎖的有效時間 300 秒；程式沒走到釋放（例如 instance 被關掉）時，過期後別的請求可以再拿。
9. `.github/workflows/deploy.yml` 的 `--max-instances` 改成 1：記憶體裡的鎖只在同一個 instance 內有效。

### 寫回事件編號（鎖失效時的備援）

10. 確認寫回事件編號時，只在任務的 `calendar_event_id` 是空的（`null` 或沒有這個欄位）時寫入，條件放在同一次資料庫寫入的 filter（篩選條件）裡。手動任務與外部項目都一樣。
11. 寫不進去時，刪掉剛在 Google 建立的事件；Google 回 404 或 410 也算刪除成功。
12. 寫不進去、而任務還在時，這個任務列在 `failed`，原因是「任務已經排入行事曆」，`error_code` 是 `null`。
13. 寫不進去、而任務已不存在（或不屬於這個使用者）時，這個任務列在 `failed`，原因是「任務已不存在」，`error_code` 是 `null`。
14. 刪除剛建立的事件失敗時，記錄 log（含任務 id 與事件 id），繼續處理下一筆。
15. 刪除剛建立的事件失敗時，`failed` 的原因後面加上「；多建立的 Google 日曆事件沒有刪掉，請到 Google 日曆手動刪除」。
16. 寫不進去的任務，同一次確認裡同一個主任務後面的階段不寫入，原因是「前一個階段寫入失敗」（`PREVIOUS_STAGE_WRITE_FAILED`）。

### 前端

17. 產生建議或確認收到 409 `REQUEST_IN_PROGRESS` 時，顯示提示，說明用後端的 `detail`，不自動重試，也不自動重新產生建議。

### 文件

18. `docs/api.md`：`POST /schedule/suggest` 與 `POST /schedule/confirm` 加上「同一個使用者的產生建議或確認正在進行時回 409 `REQUEST_IN_PROGRESS`；確認稍後重試時，快照已被用掉會回 409 `SUGGESTION_EXPIRED`」；`/schedule/confirm` 原本「同一份建議同時確認時……其他回 409 `SUGGESTION_EXPIRED`」改成回 409 `REQUEST_IN_PROGRESS`；`failed` 的 `error_code` 說明改成「寫入前檢查不通過，或寫回時任務已排入行事曆、已不存在時是 `null`」。
19. `docs/architecture.md`：快取那一列加上「排程的鎖」，並寫明正式環境後端只跑一個 instance（[ADR 0007](decisions/0007-single-instance-schedule-lock.md)）。
20. 新增 ADR 0007（排程的鎖存在快取，後端只跑一個 instance；`REQUEST_IN_PROGRESS` 也用在同一個使用者的產生建議或確認正在進行），`docs/decisions/README.md` 清單加一列；ADR 0005 的狀態改成「部分被 [0007](0007-single-instance-schedule-lock.md) 取代」，清單同步，其他內容不改。
21. 更新被這份規格改掉行為的舊規格狀態，其他內容不改：
    - `docs/specs/issue-218-confirm-race.md` 的狀態改成「部分被 [issue-221-overlap-confirm](issue-221-overlap-confirm.md) 取代（AC2）」：同一份建議的第二個確認，在第一個確認進行中送到時，改回 409 `REQUEST_IN_PROGRESS`。
    - `docs/specs/issue-82-status-codes-phase2.md` 的狀態改成「部分被 [調整限流次數並補上限流的驗收條件](issue-100-rate-limits.md) 取代（需求 7 的限流文字）、部分被 [issue-221-overlap-confirm](issue-221-overlap-confirm.md) 取代（AC8 的「確認排程寫回事件 id 時外部項目不存在，確認仍成功」）」：寫回時外部項目不存在，改照需求 13 列在 `failed` 並刪掉剛建立的事件。

### 查空檔

22. `get_free_slots_for_user` 每次都向 Google 查空檔，不讀也不寫快取；拿掉 `use_cache` 參數與 `FREE_SLOTS_CACHE_TTL_SECONDS`。
23. `docs/architecture.md` 快取那一列拿掉「短期快取」：拿掉空檔快取後，沒有其他程式用到。

## 不做

- 不從產生建議一路鎖到確認寫完：中間是使用者考慮的時間，沒有上限；同一個分頁改偏好再產生建議也會被自己鎖住；使用者直接在 Google 日曆加的行程鎖不住，確認前仍要檢查。
- 不支援多個 instance：記憶體裡的鎖跨不了 instance。要調高 instance 數前要先設定 `REDIS_URL`（ADR 0007）。
- 不處理只跑一個 instance 時鎖仍會失效的情況：請求跑超過鎖的有效時間、部署切換版本時新舊版本短暫同時接請求。這些情況和多個 instance 一樣，需求 10–16 仍擋下同一個任務的第二個事件，但兩個不同的任務仍可能撞期。
- 不處理「確認寫入的可能是別的分頁產生的建議」（快照只依使用者區分）：另開 [#223](https://github.com/Chen-Yihua/auto-scheduling-system/issues/223)。
- 寫回資料庫本身丟出例外（例如連不上 MongoDB）時，不刪剛建立的 Google 事件，維持現在的行為（例外往外丟）：這時分不出資料庫到底有沒有寫進去，刪掉可能讓任務指向已刪除的事件。
- 刪除多建立的事件失敗時，不存下來之後重試：要新增 collection 或背景工作；這種情況要「鎖失效」加上「刪除剛好失敗」才會發生。
- 前端不新增「稍後自動重試」：寫入通常幾秒內完成，使用者再按一次即可。

## 假設

1. 拿不到鎖回 409 `REQUEST_IN_PROGRESS`，不新增 `SCHEDULE_BUSY`；這是擴大既有代碼的用途（原定義是「同一個請求還在處理中；稍後重試會成功」），記在 ADR 0007。依據：ADR 0005 規定只有呼叫者處理方式不同才分成不同的 `error_code`；這次前端的處理方式（顯示說明、讓使用者稍後再試）和原本的用途相同。
2. 鎖的有效時間 300 秒。依據：和 Cloud Run 的請求時間上限相同（開發者確認主控台是預設的 300 秒，deploy.yml 也沒有改）；正常的請求在鎖過期前就會結束並釋放。
3. 鎖的值是每次拿鎖時產生的隨機字串（`secrets.token_hex`），釋放時比對這個值。
4. Redis 的「值相同才刪」用 Lua script（在 Redis 伺服器上一次執行完的小程式）在同一個指令裡比對與刪除。依據：Redis 官方文件建議的單一 instance 鎖寫法；GET 和 DEL 分開送時，中間別的請求可能已經拿到鎖。
5. 產生建議收到 `REQUEST_IN_PROGRESS` 時，畫面上的建議照現有的錯誤處理清空。依據：現在產生建議的任何錯誤都會清空；使用者稍後再按產生即可。
6. 鎖的 key 是 `schedule_lock:<使用者 id>`。
7. 判斷「任務還在」時，條件寫入不成立後再讀一次這個任務；讀不到（不存在或不屬於這個使用者）就是「任務已不存在」。

## 驗收條件

| # | 需求 | 條件 |
|---|---|---|
| AC1 | 2、3、4 | 照重現步驟：分頁 A 確認還在建立 Google 事件時，分頁 B 產生建議並確認 → 每個任務在 Google 只建立一個事件，任務的 `calendar_event_id` 是那個事件的編號 |
| AC2 | 2、4 | 鎖被別的請求拿著時，產生建議回 409 `REQUEST_IN_PROGRESS`，不查空檔、不存快照，原本的快照不變 |
| AC3 | 3、4、5 | 鎖被別的請求拿著時，確認回 409 `REQUEST_IN_PROGRESS`，不建立 Google 事件，快照還在快取裡 |
| AC4 | 3、5 | 鎖被別的請求拿著時確認回 409，鎖釋放後再確認一次 → 照原本的快照寫入 |
| AC5 | 6 | 產生建議成功、或計算建議時丟出錯誤之後，同一個使用者再產生建議可以拿到鎖 |
| AC6 | 6 | 確認成功、或建立 Google 事件時丟出錯誤之後，同一個使用者再產生建議可以拿到鎖 |
| AC7 | 6 | 確認回 409 `SUGGESTION_EXPIRED`（沒有快照）之後，同一個使用者再產生建議可以拿到鎖 |
| AC8 | 1 | 不同使用者各自拿鎖，一個使用者拿著鎖時，另一個使用者照常產生建議 |
| AC9 | 7 | 沒設 Redis：自己的鎖過期、被另一個值拿走後，用自己的值釋放 → 另一個值的鎖還在 |
| AC10 | 7 | 有設 Redis：釋放鎖用一個 Lua script 比對值與刪除，值不同時不刪 |
| AC11 | 8 | 拿鎖時有效時間是 300 秒；沒設 Redis 時，鎖過期後可以再拿 |
| AC12 | 9 | `.github/workflows/deploy.yml` 部署後端時帶 `--max-instances=1` |
| AC13 | 10、11、12 | 鎖失效（兩個確認都拿得到鎖），兩個確認寫回同一個手動任務 → `calendar_event_id` 是先寫回的事件編號；後寫回的那個 Google 事件被刪掉；後寫回的確認把這個任務列在 `failed`，原因是「任務已經排入行事曆」 |
| AC14 | 10、11、12 | 同 AC13，但任務是外部項目（例如 GitHub issue） |
| AC15 | 11 | 刪除多建立的事件時 Google 回 404 或 410 → 原因是「任務已經排入行事曆」，不加手動刪除的說明 |
| AC16 | 13 | Google 事件建立後、寫回前，任務被刪掉（手動任務與外部項目各一例）→ 剛建立的 Google 事件被刪掉，這個任務列在 `failed`，原因是「任務已不存在」 |
| AC17 | 14、15 | 刪除多建立的事件失敗（Google 5xx 或連不上）→ 記錄 log，原因是「任務已經排入行事曆；多建立的 Google 日曆事件沒有刪掉，請到 Google 日曆手動刪除」，下一筆照常寫入 |
| AC18 | 16 | 階段 1 寫回時已被別的確認寫入 → 同一次確認的階段 2 不建立 Google 事件，原因是「前一個階段寫入失敗」 |
| AC19 | 10 | 任務的 `calendar_event_id` 是 `null` 或沒有這個欄位時，確認照常寫回事件編號與時段（手動任務與外部項目都一樣） |
| AC20 | 17 | 前端產生建議收到 409 `REQUEST_IN_PROGRESS` → 顯示含後端 `detail` 的提示，不再送出產生建議 |
| AC21 | 17 | 前端確認收到 409 `REQUEST_IN_PROGRESS` → 顯示含後端 `detail` 的提示，不自動重新產生建議 |
| AC22 | 22 | 確認寫入後立刻產生建議 → 產生建議重新向 Google 查空檔，建議不會排進確認剛寫入的時段 |

## 實作計畫

1. `backend/core/cache.py`：新增 `cache_delete_if_equals(key, value) -> bool`：快取裡的值等於 `value` 才刪，回傳有沒有刪。
   - Redis：Lua script `if redis.call("get", KEYS[1]) == ARGV[1] then return redis.call("del", KEYS[1]) else return 0 end`；`ARGV[1]` 是和 `cache_set_if_absent` 相同的 JSON 字串。
   - 記憶體：比對與 `pop` 之間沒有 `await`；過期的當作不存在、不刪。
2. `backend/routers/schedule.py`：
   - 新增 async context manager `_schedule_lock(user_id)`：用 `cache_set_if_absent("schedule_lock:<user_id>", token, 300)` 拿鎖，拿不到丟 `ConflictError("排程正在產生或寫入中，請稍後再試", error_code="REQUEST_IN_PROGRESS")`；`finally` 用 `cache_delete_if_equals` 釋放。
   - `suggest_schedule`：從 `_compute_suggestion` 到 `cache_set` 包在鎖裡。
   - `confirm_schedule`：從 `cache_pop` 到 `create_calendar_events_for_scheduled_tasks` 回傳包在鎖裡；#218 的放回快照邏輯不改。
3. `backend/crud/manual_task.py` 的 `set_calendar_event_id`：filter 加 `"calendar_event_id": None`，回傳是否寫入（`matched_count == 1`）。
4. `backend/crud/schedulable_items.py`：
   - `set_calendar_event_id_for_composite` 回傳結果：寫入、任務已有事件編號、任務不存在三種之一。外部項目改用帶 `"calendar_event_id": None` 的 `update_one`，不再走 `_update_external`；`_update_external` 的 docstring 拿掉「確認排程寫回事件 id」那一句。
   - 寫不進去時再讀一次任務（手動任務 `_id` + `user_id`，外部項目 `id` + `user_id`），分出後兩種。
5. `backend/services/google_calendar.py` 的 `create_calendar_events_for_scheduled_tasks`：寫不進去時，用 `delete_calendar_event(access_token, calendar_id, event_id)` 刪掉剛建立的事件（404、410 當作成功）；`httpx.HTTPStatusError`、`httpx.RequestError` 時 `logger.exception` 後在原因加上手動刪除的說明。這個任務加進 `failed_ids` 與 `failed`，不加進 `confirmed`。
6. `frontend/utils/errorMessages.ts`：新增 `isRequestInProgressError`。`frontend/composables/useSchedule.ts` 的產生建議與確認，收到它時顯示 warning 提示（說明用 `getErrorDetail`），不重試、不重新產生。
7. `backend/services/google_calendar.py` 的 `get_free_slots_for_user`：拿掉 `use_cache` 參數、讀寫快取的程式、`FREE_SLOTS_CACHE_TTL_SECONDS`，docstring 拿掉 `use_cache` 的說明；沒用到的 `cache_get`、`cache_set` import 一起拿掉。`backend/routers/schedule.py` 確認時的呼叫拿掉 `use_cache=False`。
   - `unit/test_google_calendar_service.py` 的 `test_get_free_slots_second_call_within_ttl_uses_cache_not_live_api`、`test_get_free_slots_different_users_have_independent_cache` 刪掉：它們驗證的是這次拿掉的行為。
   - `unit/test_schedule_router.py` 斷言 `free_slots_calls == [False]` 的測試（確認不讀快取），改成只斷言確認時查過一次空檔。
   - `unit/test_schedule_router.py::test_confirm_schedule_writes_the_snapshot_without_recomputing` 的 docstring 拿掉「檢查時不用快取的行事曆」。
   - `frontend/tests/e2e/schedule.signed-in.spec.ts:93` 的註解（不看 freeBusy 的理由是後端暫存 60 秒）刪掉：拿掉快取後理由不成立，斷言不用改。
   - 其他測試裡假的查空檔函式簽名帶 `use_cache=True` 的不用改：呼叫端不再傳這個參數，預設值不影響結果。
8. `.github/workflows/deploy.yml`：`--max-instances=3` 改成 `--max-instances=1`，上方加一行註解：排程的鎖存在記憶體，調高前要先設定 `REDIS_URL`（ADR 0007）。
9. 文件照需求 18–21、23；ADR 0007 照草稿 `.drafts/issue-221-overlap-confirm-adr-single-instance-lock.md`。
10. 既有測試 `integration/test_schedule_api.py::test_issue_218_confirm_race_ac1_ac2_second_confirm_gets_409_and_writes_nothing`：第二個確認的預期改成 409 `REQUEST_IN_PROGRESS`（需求 21），docstring 寫明 AC2 已被這份規格取代。
11. 測試照「測試對應」。

考慮過、沒選的做法：

- **只做條件寫入（不加鎖）**：解決同一個任務兩個事件，但不解決兩個不同的任務撞期。
- **建立 Google 事件前先在資料庫佔住任務**（例如 `calendar_event_id` 先寫暫時值）：請求中斷時任務會卡在「寫入中」，要另外設計逾時；所有讀 `calendar_event_id` 的地方都要認得暫時值；欄位意義改變。
- **只在產生建議開始時檢查鎖、不拿鎖**：產生建議開始後、存快照前，另一個確認開始寫入時，快照仍是用舊空檔算的。
- **從產生建議一路鎖到確認寫完**：見「不做」第 1 條。
- **新增 `SCHEDULE_BUSY`**：見假設 1。
- **鎖存在 MongoDB、加 Redis、開 session affinity**：見 ADR 0007。

## 測試對應

| AC | 測試或驗證步驟 | 預期結果 | 改程式前是否失敗 |
|---|---|---|---|
| AC1 | `integration/test_schedule_api.py`：兩個手動任務 t1、t2 用真的 crud 與記憶體資料庫；換掉取得 Google token、查空檔與 `google_calendar.create_calendar_event`（記下每次呼叫，每次回傳不同的事件編號）。先產生建議，再送確認（分頁 A）；假的建立事件在第一次被呼叫時（t1 還沒寫回），在裡面用同一個 client 送產生建議與確認（分頁 B）並記下回應 | t1、t2 各只被建立一個 Google 事件；資料庫的 `calendar_event_id` 是各自那次的編號；分頁 B 的產生建議回 409 `REQUEST_IN_PROGRESS` | 是（改程式前分頁 B 會再為 t1、t2 建立事件，t1 共 2 次） |
| AC2 | `unit/test_schedule_router.py`：先用 `cache_set` 存快照、用 `cache_set_if_absent` 佔住這個使用者的鎖，再呼叫 `suggest_schedule`，假的查空檔記下呼叫 | 丟出 `ConflictError`、`error_code` 是 `REQUEST_IN_PROGRESS`；查空檔沒被呼叫；`cache_get` 讀到原本的快照 | 是 |
| AC3 | `unit/test_schedule_router.py`：存快照、佔住鎖，呼叫 `confirm_schedule`，假的建立事件記下呼叫 | 丟出 `REQUEST_IN_PROGRESS`；建立事件沒被呼叫；`cache_get` 讀到原本的快照 | 是 |
| AC4 | 接 AC3：用佔鎖時的值釋放鎖，再呼叫 `confirm_schedule` | 寫入的內容和原本的快照相同 | 是 |
| AC5 | `unit/test_schedule_router.py`：呼叫 `suggest_schedule` 成功後再呼叫一次；另一例假的讀任務丟例外，之後換回正常再呼叫 | 第二次都成功，沒有丟 `REQUEST_IN_PROGRESS` | 否（目前沒有鎖；防止漏掉釋放） |
| AC6 | `unit/test_schedule_router.py`：確認成功後呼叫 `suggest_schedule`；另一例假的 `create_calendar_events_for_scheduled_tasks` 丟例外，之後呼叫 `suggest_schedule` | 都成功 | 否（同上） |
| AC7 | `unit/test_schedule_router.py`：沒有快照時呼叫 `confirm_schedule`，再呼叫 `suggest_schedule` | 第一次丟 `SUGGESTION_EXPIRED`，第二次成功 | 否（同上） |
| AC8 | `unit/test_schedule_router.py`：佔住使用者 A 的鎖，用使用者 B 呼叫 `suggest_schedule` | 成功 | 否（同上） |
| AC9 | `unit/test_cache.py`：沒設 Redis，`cache_set_if_absent(key, "v1", ttl)`，讓它過期，`cache_set_if_absent(key, "v2", ttl)`，`cache_delete_if_equals(key, "v1")` | 回 `False`；`cache_get` 回 `"v2"`；再 `cache_delete_if_equals(key, "v2")` 回 `True`，`cache_get` 回 `None` | 否（新函式） |
| AC10 | `unit/test_cache.py`：換上假的 Redis client，記下 `eval`（或 script）收到的 script、keys、args | 送出的是比對值與刪除的 Lua script，key 與 JSON 字串的值正確；script 回 0 時函式回 `False`、回 1 時回 `True` | 否（新函式） |
| AC11 | `unit/test_schedule_router.py`：換上記下參數的 `cache_set_if_absent`，呼叫 `suggest_schedule`；`unit/test_cache.py` 既有「過期後可再寫入」的測試涵蓋過期 | 拿鎖的 key 是 `schedule_lock:<使用者 id>`、`ttl_seconds` 是 300 | 否 |
| AC12 | `grep -n "max-instances" .github/workflows/deploy.yml` | 只有一行 `--max-instances=1` | 不適用（設定） |
| AC13 | `integration/test_schedule_api.py`：同 AC1 的設定，但把 `_schedule_lock` 換成不擋的版本（模擬多個 instance）；換掉 `google_calendar.delete_calendar_event` 記下呼叫。分頁 A 建立 t1 事件（`event-1`）時，在裡面讓分頁 B 產生建議並確認（B 為 t1 建立並寫回 `event-2`） | 資料庫 t1 的 `calendar_event_id` 是 `event-2`；`delete_calendar_event` 收到 `event-1`；分頁 A 的回應 `failed` 有 t1，原因「任務已經排入行事曆」、`error_code` 是 `null`；`confirmed` 沒有 t1 | 是（改程式前 t1 被改成 `event-1`，沒有刪除呼叫） |
| AC14 | `unit/test_google_calendar_service.py`：外部項目（GitHub）已有 `calendar_event_id`，呼叫 `create_calendar_events_for_scheduled_tasks` 寫入它 | 資料庫的 `calendar_event_id` 不變；刪除呼叫收到新建立的事件；`failed` 原因同 AC13 | 是 |
| AC15 | 同 AC14 的設定，假的刪除丟 404 的 `HTTPStatusError`；另一例 410 | 原因是「任務已經排入行事曆」，沒有手動刪除的說明 | 是 |
| AC16 | `unit/test_google_calendar_service.py`：假的建立事件在回傳前從資料庫刪掉這個任務；一例手動任務，一例外部項目（GitHub） | 兩例的刪除呼叫都收到這個事件；`failed` 原因都是「任務已不存在」 | 是（改程式前寫回時什麼都不做，也不刪事件） |
| AC17 | 同 AC14 的設定，假的刪除丟 503 的 `HTTPStatusError`；另一例丟 `httpx.ConnectError`；建議裡還有下一個任務 | 原因是「任務已經排入行事曆；多建立的 Google 日曆事件沒有刪掉，請到 Google 日曆手動刪除」；`caplog` 有含任務 id 與事件 id 的錯誤 log；下一個任務照常寫入 | 是 |
| AC18 | `unit/test_google_calendar_service.py`：同一個主任務的階段 1、2 依序寫入，階段 1 在資料庫已有 `calendar_event_id`（寫入前檢查之後才被寫入） | 階段 1 原因「任務已經排入行事曆」；階段 2 沒有建立 Google 事件，原因是 `PREVIOUS_STAGE_WRITE_FAILED` | 是 |
| AC19 | 既有的 `unit/test_manual_task_crud.py`（手動任務沒有這個欄位）、`unit/test_schedulable_items.py`（手動任務、外部項目沒有這個欄位）、`integration/test_schedule_api.py::test_issue_218_confirm_race_ac3_calendar_event_id_is_the_only_google_event`（欄位是 `None`）；新增一例：外部項目的 `calendar_event_id` 是 `None` 時呼叫 `set_calendar_event_id_for_composite` | 既有測試照常通過；新增的一例寫入事件編號與時段，回傳「寫入」 | 否（防止條件寫錯，例如寫成 `$exists: false`） |
| AC20 | `frontend/tests/composables/useSchedule.test.ts`：產生建議回 409 `REQUEST_IN_PROGRESS`（`detail` 是「排程正在產生或寫入中，請稍後再試」） | `toast.add` 收到的說明含這段 `detail`、不含「伺服器暫時發生錯誤」；`/schedule/suggest` 只被呼叫一次 | 是（改程式前說明是「伺服器暫時發生錯誤…」） |
| AC21 | 同上，確認回 409 `REQUEST_IN_PROGRESS` | 提示同 AC20；確認後沒有呼叫 `/schedule/suggest` | 是 |
| AC22 | `unit/test_google_calendar_service.py`：換掉取得 token 與 `fetch_freebusy`；第一次回傳沒有忙碌時段，第二次回傳 2030-01-01 09:00–10:00 忙碌（模擬確認剛寫入的事件）；同一個使用者連續呼叫兩次 `get_free_slots_for_user`。假的 freebusy 回傳的 `timeMin`、`timeMax` 要包含 2030-01-01 09:00–10:00，否則改程式前也會通過 | `fetch_freebusy` 被呼叫兩次；第二次的空檔不含 09:00–10:00 | 是（改程式前第二次用快取，仍含 09:00–10:00） |

## 修改紀錄

| 日期 | 修改 | 原因 | 確認者 |
|---|---|---|---|
| 2026-12-07 | 需求 21 加上 issue-82 規格的狀態更新 | 實作審查第 1 輪 #1：issue-82 的 AC8 定義過「寫回時外部項目不存在，確認仍成功」，被需求 13、AC16 取代 → 需求 21；沒有改驗收條件，檢查過 AC16、AC19 與測試對應不用改 | 開發者 |

## 請你決定

無
