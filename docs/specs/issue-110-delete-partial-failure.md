# 刪除任務時資料庫寫入做到一半失敗，當作刪除成功

- 狀態：部分被 [階段與拖拉排序的資料庫寫入改用交易](stage-transactions.md) 取代（AC1～AC11、AC15）
- 等級：高風險（改變刪除任務時，資料庫寫入中途失敗後的回應與資料狀態，屬於資料一致性）
- 規格審查：有
- issue：[#110](https://github.com/Chen-Yihua/auto-scheduling-system/issues/110)
- PR：[#215](https://github.com/Chen-Yihua/auto-scheduling-system/pull/215)

## 簡短說明

刪除主任務或子任務要寫兩次資料庫。第一次寫入成功、第二次失敗時，任務已經從使用者看得到的地方消失，但 API 回錯誤。改成：第一次寫入成功就算刪除成功，第二次寫入失敗只寫 warning log，回應和完全成功時一樣。

## 背景

刪除任務時資料庫只完成第一次寫入，畫面顯示刪除失敗，但任務已經從任務清單消失。來源：[#110](https://github.com/Chen-Yihua/auto-scheduling-system/issues/110)。

用詞：這份規格的「`subtask_ids`」指主任務文件上記錄階段順序的欄位；「任務清單」指 `GET /manual-tasks/me` 回傳、畫面上顯示的任務。

重現步驟（後端 unit 測試模擬資料庫失敗；實際使用時要資料庫剛好在兩次寫入之間失敗，偶爾才會發生）：

1. 建立一個有兩個階段的主任務。
2. 刪除第一個階段（子任務），讓資料庫在「刪子任務文件」這一步失敗。
3. 實際：API 回 500，畫面顯示刪除失敗；重新載入後，這個階段已經不在任務清單裡；再刪一次回 404「Task not found」。
4. 預期：API 回成功，畫面和資料一致。

根本原因（`main` `de0b614`）：

- 刪除的順序是：檢查擁有者 → 刪 Google Calendar 事件 → 寫資料庫（`backend/routers/manual_task.py:390-416`）。資料庫的部分有三種兩步寫入，第二步的例外直接往外丟，由現有的資料庫錯誤處理回應：一般資料庫錯誤 500 `INTERNAL_ERROR`，連線失敗 503 `SERVICE_UNAVAILABLE`（`backend/main.py:80-82`、`backend/core/exception_handlers.py:81-88`）：
  - 刪子任務（主任務還有其他子任務）：先把它移出 `subtask_ids`，再刪它的文件（`backend/crud/manual_task.py:274-295` 的 `delete_subtask`）。
  - 刪主任務唯一的子任務：先刪主任務文件，再刪所有子任務文件（`backend/crud/manual_task.py:298-316` 的 `delete_parent_if_only_subtask`）。
  - 刪主任務：先刪主任務文件，再刪所有子任務文件（`backend/crud/manual_task.py:359-369` 的 `delete_parent_with_subtasks`）。
- 第一步完成後，讀取時就看不到這些任務：不在 `subtask_ids` 裡、或主任務已經不在的子任務，不會出現在任務清單（`backend/crud/manual_task.py:62-71`），單筆讀取與擁有者檢查回 404（`backend/crud/manual_task.py:410-420`）。所以重試回 404，留下的文件不會被這個流程刪掉。留下的文件在刪除帳號時會一起刪（`backend/crud/user.py:62`）；帶 Idempotency-Key 的子任務文件，同一個 key 超過 5 分鐘後重送新增時也會刪掉（[issue-36](issue-36-stale-subtask-key.md)）。
- 刪子任務的流程（`backend/routers/manual_task.py:347-370` 的 `_delete_subtask_records`）依序嘗試三步，第 3 步是：子任務已經不在 `subtask_ids` 裡（前一次刪除只完成第一步，或另一個請求同時刪了它）時，刪掉它剩下的文件（[issue-30](issue-30-delete-calendar-events.md) AC25）。這一步只有一次寫入，失敗時也是任務已經看不到、卻回錯誤。
- 「從 Google 日曆被刪除的事件」的處理（`POST /schedule/removed-events/resolve`）刪除任務時也用同一個流程（`backend/routers/schedule.py:268`）。這裡沒有接住資料庫的例外，第二步失敗時整個請求回錯誤，後面的項目都沒處理。這裡只會刪到有事件編號的一般任務與子任務，不會刪主任務。
- issue-30 AC16 把這個情況列為例外，交由 #110 決定。

開發者決定（需求問答）：第一次寫入成功就當作刪除成功；不用 MongoDB 交易（另開 [#213](https://github.com/Chen-Yihua/auto-scheduling-system/issues/213) 之後評估）；留下的文件這次不清（另開 [#214](https://github.com/Chen-Yihua/auto-scheduling-system/issues/214) 之後評估）。

這份規格取代 issue-30 AC16 裡「這次請求的資料庫寫入做到一半失敗」的例外。

## 需求

1. 刪除子任務時，子任務已經移出 `subtask_ids`、刪它的文件失敗，算刪除成功。
2. 刪除主任務唯一的子任務時，主任務文件已經刪掉、刪子任務文件失敗，算刪除成功。
3. 刪除主任務時，主任務文件已經刪掉、刪子任務文件失敗，算刪除成功。
4. 刪除子任務時，它已經不在 `subtask_ids` 裡（`_delete_subtask_records` 第 3 步），刪它剩下的文件失敗，算刪除成功。
5. 需求 1～4 的情況，回應和完全成功時一樣。
6. 需求 1～4 的情況，後端寫一筆 warning log，記下可能沒刪掉的文件屬於哪個任務。
7. 第一次寫入（移出 `subtask_ids`、刪主任務文件）就失敗時，行為不變：照現有的資料庫錯誤處理回錯誤，任務都保留。需求 4 的刪文件不算在這裡。
8. `POST /schedule/removed-events/resolve` 刪除任務時，需求 1、2、4 的情況也算這一項成功。
9. 同時刪除的結果和依序刪除一樣（issue-30 AC17、AC24），不因這次修改而改變。

## 不做

- MongoDB 交易：開發者決定之後在 [#213](https://github.com/Chen-Yihua/auto-scheduling-system/issues/213) 評估。
- 清理留下的文件：開發者決定之後在 [#214](https://github.com/Chen-Yihua/auto-scheduling-system/issues/214) 評估。這些文件讀取時不會出現。
- 第二步失敗時把第一步改回去（把子任務 id 插回 `subtask_ids`、寫回主任務文件）：補回去的寫入也可能失敗，而且同時有人新增或刪除階段時，插回原位會讓順序錯掉。
- 一般任務：刪除只有一次寫入，行為不變。
- 前端：成功回應的內容不變，不用改。
- 資料庫以外的例外（例如程式錯誤）：照舊往外丟，只處理資料庫的錯誤（`PyMongoError`）。

## 假設

1. warning log 記主任務 id，刪的是單一子任務時另外記子任務 id；不記 `user_id`（任務 id 就查得到擁有者）。例外的細節和現有的資料庫錯誤處理一樣用 `exc_info` 記。訊息寫「可能」留下文件：連線或逾時錯誤時，資料庫可能其實已經刪掉了。（主 session 判斷）
2. 需求 4 也算成功：這時任務已經看不到，和需求 1～3 的狀態相同。（開發者交給主 session 決定）

## 驗收條件

| # | 需求 | 條件 |
|---|---|---|
| AC1 | 1、5 | 主任務有兩個狀態都是 To Do 的子任務，刪除其中一個時，移出 `subtask_ids` 成功、刪它的文件丟資料庫錯誤 → 回應和完全成功時相同（`{"task ID": <id>, "deleted": true}`），不是錯誤 |
| AC2 | 1 | AC1 之後，任務清單裡沒有被刪的子任務；主任務還在，進度是 0/1；另一個子任務的文件和刪除前相同 |
| AC3 | 1 | AC1 之後，再刪除同一個子任務回 404 |
| AC4 | 2、5 | 刪除主任務唯一的子任務時，刪主任務文件成功、刪子任務文件丟資料庫錯誤 → 回應和完全成功時相同 |
| AC5 | 2 | AC4 之後，任務清單裡沒有這個主任務，也沒有它的子任務 |
| AC6 | 3、5 | 刪除有兩個子任務的主任務時，刪主任務文件成功、刪子任務文件丟資料庫錯誤 → 回應和完全成功時相同 |
| AC7 | 3 | AC6 之後，任務清單裡沒有這個主任務，也沒有它的子任務 |
| AC8 | 4、5 | 子任務已經不在 `subtask_ids` 裡、文件還在時，`_delete_subtask_records` 走到第 3 步、刪文件丟資料庫錯誤 → 不丟例外 |
| AC9 | 6 | AC1、AC8 的情況，寫一筆 WARNING：「刪除任務時刪子任務文件失敗，可能留下子任務文件 parent_id=<主任務 id> subtask_id=<子任務 id>」 |
| AC10 | 6 | AC4、AC6 的情況，寫一筆 WARNING：「刪除任務時刪子任務文件失敗，可能留下子任務文件 parent_id=<主任務 id>」 |
| AC11 | 6 | AC9、AC10 的 log 訊息不含 `user_id` |
| AC12 | 7 | 刪除子任務時，移出 `subtask_ids` 就丟資料庫錯誤 → 回錯誤，`subtask_ids` 和所有子任務文件都和刪除前相同 |
| AC13 | 7 | 刪除主任務唯一的子任務時，刪主任務文件就丟資料庫錯誤 → 回錯誤，主任務與子任務文件都和刪除前相同 |
| AC14 | 7 | 刪除主任務時，刪主任務文件就丟資料庫錯誤 → 回錯誤，主任務與所有子任務文件都和刪除前相同 |
| AC15 | 8 | `POST /schedule/removed-events/resolve` 的 `delete` 有一個子任務，刪它時發生 AC1 的情況 → 這一項不在 `failed` 裡，同一個請求後面的項目照常處理 |
| AC16 | 1～4 | 不變條件：需求 1～4 的情況，要刪的 Google Calendar 事件在寫資料庫之前就已經刪掉（issue-30 AC15 不變） |
| AC17 | 9 | 不變條件：issue-30 AC17、AC24 仍成立 |

## 實作計畫

1. `backend/crud/manual_task.py`
   - 新增一個內部函式，執行「第一次寫入成功後，刪掉剩下的子任務文件」：接到 `PyMongoError` 時寫 AC9 或 AC10 的 warning log（`exc_info`）並正常結束，其他例外照舊往外丟（需求 1～6、假設 1）。
   - `delete_subtask_document`、`delete_parent_if_only_subtask` 的第二步、`delete_parent_with_subtasks` 的第二步改用這個函式。`delete_subtask_document` 只用在已經不在 `subtask_ids` 裡的子任務（`delete_subtask` 的第二步、`_delete_subtask_records` 的第 3 步），所以整個函式都可以改成這樣（需求 4）。
   - 第一次寫入（`update_one`、刪主任務的 `delete_one`）不包，例外照舊往外丟（需求 7）。
   - 更新這些函式的 docstring 與「這一步失敗時……」的註解：第二步失敗時寫 log、當作成功。
2. `backend/routers/manual_task.py`：`delete_manual_task`、`_delete_subtask_records` 的 docstring 補上「資料庫第二步失敗時當作成功」。流程與條件更新的 filter 都不改（需求 9）。
3. `backend/routers/schedule.py`：不改。`_delete_task_records` 不再因為第二步失敗丟例外，AC15 自然成立。
4. `docs/specs/issue-30-delete-calendar-events.md`：狀態改成「部分被 [刪除任務時資料庫寫入做到一半失敗，當作刪除成功](issue-110-delete-partial-failure.md) 取代（AC16）」，其他內容不動。
5. `docs/api.md`：`DELETE /manual-tasks/{task_id}` 這一列沒有寫資料庫失敗的情況，不用改。

要改的既有測試（開發者決定這個情況改成刪除成功，所以這兩個測試的預期要跟著改，不是實作錯了）：

- `backend/tests/unit/test_manual_task_router.py` 的 `test_issue30_ac24_retry_after_document_deletion_failed_returns_404`：目前預期第一次刪除丟 `PyMongoError`。改成第一次回成功、重試回 404（AC1、AC3），測試名稱與 docstring 照新行為改。
- 同一個檔案的 `test_issue36_ac4_retry_after_failed_subtask_delete_adds_subtask`：拿掉包住 `delete_subtask` 的 `pytest.raises(PyMongoError)`，改成檢查 `delete_subtask` 回 `True`。後面「子任務已移出 `subtask_ids`、文件還在」的檢查和重送的部分不變；issue-36 的規格不用改。

考慮過、沒選的做法：

- **MongoDB 交易**：兩次寫入要嘛都成功、要嘛都不做。ADR 0001 決定不用（需要正式環境是 replica set；測試用的 mongomock 不支援交易），開發者決定之後在 #213 評估。
- **第二步失敗時把第一步改回去**：見「不做」。
- **在 router 接住例外**：router 分不出例外是第一次寫入還是第二次寫入丟的，所以只能在 crud 裡、第二次寫入的地方接住。

## 測試對應

測試放 `backend/tests/unit/test_manual_task_router.py`（從 router 刪除，模擬資料庫在某一步失敗），AC15 放 `backend/tests/unit/test_schedule_router.py`。模擬失敗的做法和既有的 `test_issue30_ac24_retry_after_document_deletion_failed_returns_404` 相同（monkeypatch collection 的 `delete_one`／`delete_many`／`update_one`）。

| AC | 測試或驗證步驟 | 預期結果 | 改程式前是否失敗 |
|---|---|---|---|
| AC1 | 兩個子任務，`delete_one` 第一次呼叫丟 `PyMongoError`，刪除第一個子任務 | 回傳 `{"task ID": ids[0], "deleted": True}` | 是（丟 `PyMongoError`） |
| AC2 | 接 AC1，讀任務清單 | 清單有主任務（進度 `{"done": 0, "total": 1}`）與 `ids[1]`，沒有 `ids[0]`；`ids[1]` 的文件和刪除前相同 | 是（AC1 的請求就失敗） |
| AC3 | 接 AC1，再刪除 `ids[0]` | 丟 `NotFoundError` | 否 |
| AC4 | 只有一個子任務，`delete_many` 丟 `PyMongoError`，刪除這個子任務 | 回傳成功 | 是 |
| AC5 | 接 AC4，讀任務清單 | 清單是空的（測試使用者只有這個主任務） | 是 |
| AC6 | 兩個子任務，`delete_many` 丟 `PyMongoError`，刪除主任務 | 回傳成功 | 是 |
| AC7 | 接 AC6，讀任務清單 | 清單是空的 | 是 |
| AC8 | 先讀出子任務、再把它移出 `subtask_ids`（文件留著），`delete_one` 丟 `PyMongoError`，直接呼叫 `_delete_subtask_records`（擁有者檢查會擋下不在 `subtask_ids` 裡的子任務，所以做法和既有的 issue-30 AC25 測試相同，不經過 endpoint） | 不丟例外 | 是 |
| AC9 | AC1、AC8 的測試用 `caplog` 檢查 | 剛好一筆 WARNING，訊息是 `刪除任務時刪子任務文件失敗，可能留下子任務文件 parent_id=<parent["id"]> subtask_id=<子任務 id>` | 是 |
| AC10 | AC4、AC6 的測試用 `caplog` 檢查 | 剛好一筆 WARNING，訊息是 `刪除任務時刪子任務文件失敗，可能留下子任務文件 parent_id=<parent["id"]>` | 是 |
| AC11 | AC9、AC10 的測試 | 訊息不含測試使用者的 `user_id` | 是 |
| AC12 | `update_one` 丟 `PyMongoError`，刪除子任務 | 丟 `PyMongoError`；`subtask_ids` 與兩個子任務文件和刪除前相同 | 否 |
| AC13 | 只有一個子任務，`delete_one` 丟 `PyMongoError`，刪除這個子任務 | 丟 `PyMongoError`；主任務與子任務文件和刪除前相同 | 否 |
| AC14 | `delete_one` 丟 `PyMongoError`，刪除主任務 | 丟 `PyMongoError`；主任務與子任務文件和刪除前相同 | 否 |
| AC15 | resolve 的 `delete` 放兩個事件已被刪除的項目，第一個是子任務並模擬 AC1 的失敗 | 回應的 `failed` 是空的；第二個項目也已刪除 | 是 |
| AC16 | 既有的 issue-30 刪除事件測試；AC1、AC4、AC6 的測試另外檢查要刪的事件已經刪掉 | 事件已刪 | 否 |
| AC17 | 既有的 `test_issue30_ac17_*`、`test_issue30_ac24_*`（改寫後的那一個除外）照跑 | 通過 | 否 |

## 修改紀錄

| 日期 | 修改 | 原因 | 確認者 |
|---|---|---|---|

## 請你決定

無
