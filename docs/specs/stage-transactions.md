# 階段與拖拉排序的資料庫寫入改用交易

- 狀態：部分被 [issue-256-stage-order](issue-256-stage-order.md) 取代（AC20 中插入位置之後有未完成階段、要拿排程鎖的情況）
- 等級：高風險（改變同時操作與中途失敗後的資料狀態；新增 ADR 0008，部分取代 ADR 0001）
- 規格審查：有
- PR：[#252](https://github.com/Chen-Yihua/auto-scheduling-system/pull/252)

## 簡短說明

建立主任務、新增或刪除階段、刪除任務、修改階段、拖拉排序，各自的資料庫寫入改用交易（transaction：多筆資料庫寫入要嘛全部寫入，要嘛全部不寫入）。兩個請求同時改同一條主任務的階段時（#247），後寫入的請求用最新的資料重新檢查階段之間的限制。

## 背景

改到階段的操作要寫好幾份文件，現在是一份一份寫的，所以有兩個問題：寫到一半失敗時要靠補救程式處理；兩個請求同時改同一條主任務時，寫入的結果可能違反階段之間的限制（#247）。

階段順序存在主任務的 `subtask_ids`（[ADR 0001](../decisions/0001-subtask-order-on-parent.md)），子任務各自是一份文件。現在各流程的寫法：

- 建立主任務：`insert_many` 寫入主任務與子任務，失敗時刪掉已寫入的文件（`backend/crud/manual_task.py` 的 `create_manual_task_with_subtasks`）。
- 新增階段：先寫子任務文件，再更新主任務的 `subtask_ids`；更新失敗或條件不成立時刪掉剛寫入的子任務（`insert_subtask`）。帶 Idempotency-Key 的子任務文件寫入了、卻不在 `subtask_ids` 裡時，重送回 409 `REQUEST_IN_PROGRESS`，放超過 5 分鐘才當作殘留文件刪掉（[issue-36](issue-36-stale-subtask-key.md)，`backend/routers/manual_task.py` 的 `_subtask_result_for_key`）。
- 刪除：先刪 Google Calendar 事件，再寫資料庫。資料庫的第一次寫入（移出 `subtask_ids` 或刪主任務文件）成功、第二次（刪子任務文件）失敗時，當作刪除成功，只寫 warning log（[issue-110](issue-110-delete-partial-failure.md)）。刪子任務時條件連續 3 輪不成立，回 409 `REQUEST_IN_PROGRESS`（`_delete_subtask_records`）。
- 拖拉排序（`PUT /schedule/reorder`）：每個項目各自 `update_one`（`backend/crud/schedulable_items.py` 的 `reorder_schedulable_items`、`backend/crud/manual_task.py` 的 `write_manual_task_order`）。兩個分頁同時拖拉時，兩邊的寫入會交錯，最後的順序可能是兩份的混合；寫到一半失敗時，只有一部分項目換了順序。
- `POST /schedule/removed-events/resolve` 刪除任務時，用的是和 `DELETE /manual-tasks/{task_id}` 相同的刪除函式；只接住 `NotFoundError`、`ConflictError` 列進 `failed`，資料庫錯誤讓整個請求回 500（`backend/routers/schedule.py:305-308`）。

階段之間的限制（後面的階段優先序不能高於前面；截止日不能早於前面的階段、不能晚於主任務）由 `validate_stage_chain` 檢查。改到這些欄位的流程都是先讀出整條階段、檢查完再寫入，檢查用的是讀取當下的資料（#247）：

1. 主任務 P 的階段 1 是「高」、階段 2 是「中」。分頁 A 準備把階段 2 改成「高」，分頁 B 同時準備把階段 1 改成「中」。
2. A 檢查：階段 1 是「高」，階段 2 改成「高」合法。B 檢查：階段 2 是「中」，階段 1 改成「中」也合法。
3. A、B 都寫入。結果階段 1 是「中」、階段 2 是「高」，違反「後面的階段優先序不能高於前面」。

修改一般任務時不檢查階段限制（`validate_task_change`）。一般任務在讀取之後被另一個請求「新增第 1 個階段」轉成主任務時，修改照樣寫入，主任務的截止日可能早於它的階段。

交易只能在 replica set（MongoDB 的多節點組態；交易需要它，單一節點也可以）上執行。後端測試從 PR #250 開始連本機 Docker 裡真的 MongoDB（單節點 replica set）。開發者確認：本機開發時後端連的是 MongoDB Atlas（和正式環境共用，#78），Atlas 支援交易。e2e 測試的 MongoDB 不是 replica set：本機用 `mongodb-memory-server` 的單機模式（`frontend/tests/e2e/support/startMongo.mjs`），CI 用 `docker run mongo:7`（`.github/workflows/deploy.yml` 的 `frontend-e2e-test`）。

## 需求

### 寫入一起成功或一起不寫入

1. 建立帶子任務的主任務時，主任務與所有子任務一起寫入；任何一筆失敗，全部不寫入，回錯誤。
2. 新增階段時（包括一般任務新增第 1 個子任務、變成主任務），寫入子任務文件與更新主任務一起成功或一起不寫入。條件不成立（已達 10 個上限、插入位置不存在、一般任務已經不能轉換）時，回 400，什麼都不寫入。
3. 刪除子任務時，移出 `subtask_ids` 與刪子任務文件一起成功或一起不寫入；它是主任務唯一的子任務時，刪主任務與所有子任務文件一起成功或一起不寫入。
4. 刪除主任務時，刪主任務與所有子任務文件一起成功或一起不寫入。
5. 需求 3、4 的資料庫寫入失敗時，回錯誤，任務都保留，使用者可以重試。Google Calendar 事件在寫資料庫之前就已經刪掉，不復原；重試時已經不存在的事件當作刪除成功。
6. 拖拉排序時，所有項目（手動任務與外部平台項目）的順序與優先序一起寫入；任何一筆失敗，全部不寫入，回錯誤。
7. `POST /schedule/removed-events/resolve` 刪除任務時資料庫出錯：整個請求回錯誤；這一項的任務保留，前面已處理的項目維持處理後的結果，還沒處理的項目不處理，和現在遇到資料庫錯誤時相同。

### 同時操作同一條主任務

8. 下面這些操作，在寫入的同時用寫入當下的資料檢查整條階段：修改任務（`PUT /manual-tasks/{task_id}`）、設定截止日與時長（`PATCH /schedule/tasks/fields`）、拖拉排序、新增階段、刪除子任務、刪除主任務。修改的任務在讀取後被轉成主任務時，也用轉換後的階段檢查。
9. 兩個需求 8 的操作同時改同一條主任務時，後寫入的那個用先寫入的結果重新檢查：合法就寫入並回成功；不合法就回 400（說明哪個階段違反限制，訊息格式和現在相同），什麼都不寫入。
10. 主任務在讀取之後被另一個請求刪掉時，新增階段、修改階段回 404，什麼都不寫入。
11. 兩個分頁同時拖拉排序時，後寫入的那份完整順序生效，不會是兩份的混合。
12. 刪除子任務不再因為同時有其他請求改同一個主任務的階段而回 409 `REQUEST_IN_PROGRESS`：後寫入的刪除用最新的資料重新判斷要刪什麼。
13. 新增階段時，重新檢查用的是重新讀到的階段；AI 推斷的優先序要依重新讀到的階段重新調整（`adjust_inferred_priorities`），不重新呼叫 Gemini。

### Idempotency-Key

14. 新增階段時，同一個 Idempotency-Key 的兩個請求同時送出：只新增一個子任務，兩個請求都回傳新增後的主任務，`priority_adjustments`（AI 推斷的優先序被調整的紀錄）是先寫入那次存的；不回 409 `REQUEST_IN_PROGRESS`。
15. 新增階段時，用 Idempotency-Key 找到的子任務文件不在任何主任務的 `subtask_ids` 裡（這次修改前留下的殘留文件），而且 `parent_id` 是這次請求的主任務：刪掉這份文件，照新的請求新增，不管這份文件放了多久。刪除和新增一起成功或一起不寫入。
16. 建立任務與新增階段帶已經用過的 Idempotency-Key 時，回傳第一次的結果；key 用在另一個主任務或另一種請求時，回 409 `IDEMPOTENCY_KEY_REUSED`。這兩項和現在相同。

### 重試的時間上限

17. 交易因為和其他操作衝突而重跑時，整個交易（包括重跑）有時間上限；超過時回 500 `INTERNAL_ERROR` 或 503 `SERVICE_UNAVAILABLE`（和其他資料庫錯誤相同），什麼都不寫入。

## 不做

- **確認排程與刪除任務同時進行（#241）、確認排程時任務被標記完成（#246）**：確認排程會呼叫 Google，不放進交易（ADR 0008）；#241 已決定用其他做法，另外處理。
- **連結帳號時同時更新帳號憑證（#248）、Google token 換新時同時重新連接（#249）**：不在這次的範圍，之後照 ADR 0008 另外做。
- **清掉這次修改前留下的殘留子任務文件（#214）**：讀取時照 ADR 0001 的規則忽略，不影響使用者看到的結果。只有需求 15 的情況（同一個 key 重送）會順便刪掉。
- **一般任務同一個欄位的同時修改**：兩個分頁同時改同一個一般任務的同一個欄位，後寫入的蓋掉前面的，和現在相同（#123）。
- **標記完成（`PATCH /schedule/tasks/done`）**：只改一份文件，不檢查階段之間的限制，不放進交易。
- **刪除失敗時復原已刪的 Google Calendar 事件**：和現在相同，重試時當作已刪除。
- **resolve 刪除時資料庫出錯，把這一項列進 `failed`、繼續處理後面的項目**：和現在相同，整個請求回錯誤（需求 7）。

## 假設

1. PR #250（後端測試改連真的 MongoDB）先合併，這次的分支從合併後的 `main` 開。依據：開發者決定。不成立時：後端測試仍用 mongomock，交易無法執行，這次的測試全部無法驗證。

## 驗收條件

### 寫到一半失敗時，資料和操作前相同

| # | 需求 | 條件 |
|---|---|---|
| AC1 | 1 | 建立帶 3 個子任務的主任務，主任務與子任務寫入後、交易提交前資料庫出錯：回 500 `INTERNAL_ERROR`；資料庫裡沒有這次的主任務，也沒有任何一個子任務 |
| AC2 | 2 | 主任務已有 2 個子任務，新增第 3 個時，子任務已寫入、更新主任務的步驟資料庫出錯：回 500；新的子任務文件不存在，主任務的 `subtask_ids` 和原本相同 |
| AC3 | 2 | 一般任務新增第 1 個子任務時，子任務已寫入、更新任務的步驟資料庫出錯：回 500；新的子任務文件不存在，任務仍是一般任務，文件內容和原本相同 |
| AC4 | 2 | 主任務已有 10 個子任務，新增第 11 個：回 400（訊息和現在相同）；資料庫裡沒有新的子任務文件，`subtask_ids` 不變 |
| AC5 | 3、5 | 主任務有 2 個子任務，刪除第 1 個時，已移出 `subtask_ids`、刪子任務文件的步驟資料庫出錯：回 500；`subtask_ids` 仍有 2 個 id，兩份子任務文件都還在；這個子任務的 Google 事件已經刪掉，任務的 `calendar_event_id` 不變 |
| AC6 | 3、5 | AC5 之後重試刪除同一個子任務：回成功；Google 回 404 當作已刪除；主任務剩 1 個子任務，被刪的子任務文件不存在 |
| AC7 | 3、5 | 刪除主任務唯一的子任務時，已刪主任務文件、刪子任務文件的步驟資料庫出錯：回 500；主任務與子任務文件都還在，`subtask_ids` 不變 |
| AC8 | 4、5 | 刪除有 2 個子任務的主任務時，已刪主任務文件、刪子任務文件的步驟資料庫出錯：回 500；主任務與 2 份子任務文件都還在 |
| AC9 | 6 | 拖拉排序送出 2 個手動任務與 1 個外部平台項目的新順序，前面的項目已寫入、寫入最後一個項目時資料庫出錯：回 500；3 個項目的 `sort_order` 與 `priority` 都和拖拉前相同 |
| AC10 | 7 | resolve 的 `delete` 依序有子任務 S 與一般任務 T，刪 S 的子任務文件時資料庫出錯：整個請求回 500；S 與它的主任務都還在；T 沒有被刪 |

### 同時改同一條主任務，結果仍符合階段的限制

| # | 需求 | 條件 |
|---|---|---|
| AC11 | 8、9 | 主任務 P 的階段 1 是「高」、階段 2 是「中」。請求 A 把階段 2 改成「高」，請求 B 同時把階段 1 改成「中」，兩個各自單獨看都合法。A 先寫入成功後，B 用 A 寫入後的階段重新檢查，違反限制，回 400，階段 1 維持「高」。兩個修改合起來合法時（A 把階段 2 改成「低」），兩個都成功。資料庫裡不會出現「後面的階段優先序高於前面」（#247） |
| AC12 | 8、9 | 階段 1、2 的截止日是 D1 < D2。兩個請求同時用 `PATCH /schedule/tasks/fields`，A 把階段 1 改成 Y、B 把階段 2 改成 X，D1 < X < Y < D2，兩個各自單獨看都合法：先寫入的成功，後寫入的回 400；資料庫裡階段 1 的截止日不晚於階段 2 |
| AC13 | 8、9 | 主任務截止日 P、某個階段截止日 S（S < P）。A 把主任務截止日提前到 M（S ≤ M < P），B 同時把那個階段的截止日延後到 N（M < N ≤ P），兩個各自單獨看都合法：先寫入的成功，後寫入的回 400；資料庫裡沒有晚於主任務截止日的階段 |
| AC14 | 8、9 | 一般任務 T 的截止日是 12/31。修改請求（截止日改成 12/10）和新增第 1 個階段（截止日 12/20）同時進行：先提交的成功，後提交的回 400。修改先讀、新增先提交時，T 是主任務、截止日維持 12/31；新增先讀、修改先提交時，T 仍是一般任務、截止日 12/10，沒有新的子任務 |
| AC15 | 8、9、13 | 新增階段（放在最後，優先序填「高」）讀完階段後，另一個請求把最後一個階段改成「低」並提交：新增回 400，沒有新增子任務。同樣情況，新階段的優先序由 AI 推斷為「高」：依最新的階段調整成「低」，新增成功，`priority_adjustments` 記錄這次調整 |
| AC16 | 8、11 | 3 個任務，請求 A 送出順序 [1,2,3]、請求 B 送出 [3,2,1]；B 讀完後、寫入前，A 提交；B 再繼續：兩個都回成功；3 個任務的 `sort_order` 都等於 B 送出的順序 |
| AC17 | 8、12 | 主任務剩 2 個子任務，同時送出兩個子任務的刪除：兩個都回成功；主任務、兩個子任務與它們的 Google 事件都刪掉，不會留下沒有子任務的主任務；兩個請求都不回 409 |
| AC18 | 2、8、9、12 | 主任務有 3 個子任務。刪除第 2 個子任務 S，同時另一個請求在第 3 個之後新增階段（位置 4）。新增先提交時：兩個都成功，`subtask_ids` 不含 S、含新的子任務，S 的文件不存在。刪除先提交時：刪除成功；新增回 400（插入位置已經不存在），沒有寫入新的子任務文件 |
| AC19 | 10 | 新增階段或修改階段讀到主任務之後，另一個請求把主任務刪掉並提交：新增、修改都回 404；資料庫裡沒有新的子任務文件 |

### 同一個 Idempotency-Key

| # | 需求 | 條件 |
|---|---|---|
| AC20 | 14 | 對主任務 P 用同一個 Idempotency-Key 同時送出兩個新增階段（新階段的優先序由 AI 推斷，會被調整）：只多一個子任務；兩個請求都回 201，內容是新增後的主任務與子任務，兩個回應的新子任務 id 相同，`priority_adjustments` 相同；都不回 409 |
| AC21 | 15 | 資料庫裡有帶 key K、`parent_id` 是 P、不在 `subtask_ids` 裡的子任務文件（`created` 是現在），用 K 對 P 新增階段：回 201，舊文件被刪掉，`subtask_ids` 多一個新的子任務 |
| AC22 | 15 | AC21 的情況，P 已有 10 個子任務：回 400，舊文件與 `subtask_ids` 都不變 |
| AC23 | 15 | AC21 的情況改成一般任務 T（舊文件的 `parent_id` 是 T，T 仍是一般任務）：回 201，T 變成主任務，`subtask_ids` 只有新的子任務，舊文件被刪掉 |
| AC24 | 14、15 | AC21 的情況，兩個用 K 的重送同時送出：只多一個子任務，舊文件被刪掉；兩個都回 201，回應的新子任務 id 相同 |

### 技術保證

| # | 需求 | 條件 |
|---|---|---|
| AC25 | 17 | 交易寫入資料後一直和其他操作衝突、超過時間上限：回 500 或 503（和其他資料庫錯誤相同），這次操作寫入的資料都沒有留下 |
| AC26 | 9 | 主任務上用來讓同時的交易互相衝突的內部欄位（`stage_version`）不出現在任何 API 回應裡 |
| AC27 | 9 | 改版前建立、沒有 `stage_version` 的主任務，同時有兩個請求改它的階段時，結果和 AC11 相同 |
| AC28 | 6、8 | 本機與 CI 的 e2e 測試連的 MongoDB 支援交易：`schedule.signed-in.spec.ts` 的拖拉排序（`PUT /schedule/reorder`）、確認截止日與時長（`PATCH /schedule/tasks/fields`），以及 `tasks.signed-in.spec.ts` 的修改任務（`PUT /manual-tasks/{task_id}`），都照常通過 |

### 回歸保證

| # | 既有行為 | 保護它的測試 |
|---|---|---|
| R1 | 用同一個 Idempotency-Key 重送建立任務、新增階段，回傳第一次的結果，不重複建立；第一次已經成功時，重送不呼叫 Gemini、不扣 AI 次數 | `test_manual_task_router.py`、`test_manual_task_api.py` 既有的 idempotency 測試；issue-36 AC9 的測試保留 |
| R2 | key 用在另一個主任務或另一種請求時回 409 `IDEMPOTENCY_KEY_REUSED` | 既有 `test_issue36_ac10_...`、`test_subtask_idempotency_conflicts_have_their_own_error_codes`（刪掉其中 `REQUEST_IN_PROGRESS` 那一例）與建立任務的 key 重用測試 |
| R3 | 刪除時先刪 Google Calendar 事件，事件刪除失敗（409 `REAUTH_REQUIRED`、502／503／504）時任務都保留 | `test_manual_task_router.py` 既有的 issue-30 刪事件測試 |
| R4 | 同時或重複刪除同一個子任務，只刪它和它的事件，其他子任務不變；後到的請求回成功或 404 | 既有 `test_issue30_ac24_...`。其中 `test_issue30_ac24_retry_after_document_deletion_failed_returns_404` 和 AC5、AC6 是同一個情境，併進 AC5、AC6 的測試（在那裡多驗其他子任務不變）後刪除；`test_issue30_ac24_stage_added_meanwhile_retries_and_deletes_only_this_subtask` 與 `test_issue30_ac24_stages_keep_changing_for_three_rounds_returns_request_in_progress` 驗證的是 3 輪重試，刪除 |
| R5 | 子任務已經不在 `subtask_ids` 裡、文件還在時，刪除它會刪掉這份文件 | 既有 `test_issue30_ac25_subtask_already_removed_from_list_has_its_document_deleted` |
| R6 | 階段之間的限制與錯誤訊息不變（優先序、截止日、10 個上限、插入位置、已完成或已排入行事曆的一般任務不能拆成階段） | `test_manual_task_router.py`、`test_manual_task_crud.py`、`test_schedule_router.py` 既有的階段限制測試 |
| R7 | 修改任務只寫入這次改到的欄位，不會把別的請求剛清掉的 `calendar_event_id` 寫回；任務在讀取後被轉成主任務時，不寫入主任務不能有的欄位 | 既有 `update_manual_task_by_id` 的測試 |
| R8 | 拖拉排序的所有 400 檢查（不屬於自己的 id、主任務不能排序、優先序違反限制）都在寫入任何項目前完成，不合法時整批不寫；沒送 priority 的項目只寫順序 | `test_schedule_router.py` 既有的拖拉排序測試 |
| R9 | 只能讀寫自己的任務：別人的任務回 404，不刪、不改任何東西 | 既有 `test_delete_manual_task_refuses_other_users_task_and_keeps_it`、`test_update_manual_task_refuses_other_users_task_and_leaves_it_unchanged`、`test_ac15_other_users_task_returns_404`（`unit/test_manual_task_router.py`）、`test_ac15_add_subtask_to_other_users_task_returns_404`（`integration/test_manual_task_api.py`）、`test_fields_and_done_with_missing_external_id_is_404` 的 `manual:other`（`integration/test_schedule_api.py`）；拖拉排序由 R8 保護 |

## 實作計畫

整體做法見 [ADR 0008](../decisions/0008-multi-document-transactions.md)。

### 交易的共用函式

- `backend/core/database.py` 新增一個執行交易的函式：開 session、用 `with_transaction` 執行傳入的函式，外面包 `pymongo.timeout(10)`，讓重試的總時間不超過 10 秒（需求 17）。不用 pymongo 預設的 120 秒上限：HTTP 請求不該等那麼久。逾時錯誤交給既有的資料庫錯誤處理（`ExecutionTimeout` 回 500，`NetworkTimeout` 屬於 `ConnectionFailure` 回 503），不另外處理。
- crud 裡會在交易中用到的讀寫函式加上選填的 `session` 參數，交易裡每次讀寫都帶它，讀取也保留 `user_id` 條件。
- 交易裡只放資料庫讀寫與檢查；Gemini 與 Google Calendar 的呼叫放在交易之前（ADR 0008）。

### 建立主任務（需求 1）

- `create_manual_task_with_subtasks` 在交易裡 `insert_many`，移除失敗時刪文件的補救程式。
- 同一個 key 撞到唯一索引（`DuplicateKeyError`／`BulkWriteError` 11000）時，交易已經撤銷；在交易外用 key 找第一次的結果回傳，和現在相同。

### 新增階段（需求 2、8～10、13～15）

- router 的流程：
  1. 交易外：讀任務。帶 key 時，在呼叫 Gemini 前用 key 查，照順序判斷，符合就停：
     1. 子任務已在 `subtask_ids` 裡 → 回傳第一次的結果。
     2. `parent_id` 是別的主任務 → 409 `IDEMPOTENCY_KEY_REUSED`。
     3. 不在清單裡 → 繼續往下。
  2. 交易外：用讀到的資料先檢查（早點擋下不合法的請求，不浪費 Gemini 次數），再呼叫 Gemini 推斷缺的欄位。
  3. 交易內：再用 key 查一次，照順序判斷，符合就停：
     1. 已在 `subtask_ids` 裡 → 回傳第一次的結果（AC20、AC24 重跑時會走到）。
     2. 不在清單裡、`parent_id` 是這個主任務 → 刪掉（需求 15），繼續第 4 步。
  4. 交易內：重新讀主任務（不在回 404）與整條階段、重新檢查 10 個上限與插入位置、依最新的階段重新算 `adjust_inferred_priorities`、`validate_stage_chain`、寫入子任務、更新主任務的 `subtask_ids`（或轉成主任務）並把 `stage_version` 加 1。
- 不合法時在交易內丟 `InvalidRequestError`／`NotFoundError`，交易撤銷，什麼都沒寫入；移除 `insert_subtask` 裡刪掉剛寫入子任務的補救程式。
- 同一個 key 的兩個請求同時送出：後提交的那個寫入子任務時，對方還沒提交是寫入衝突（驅動程式重跑），對方已提交是撞到唯一索引，交易撤銷；在交易外用 key 找到已提交的結果回傳（需求 14），`priority_adjustments` 用那筆子任務存的。
- 用 key 找到的文件不在 `subtask_ids` 裡：交易外與交易內都讀不到其他交易還沒提交的資料，所以讀到的一定是這次修改前留下的殘留文件。部署切換期間，舊版程式剛寫入、還沒放進主任務的子任務可能被新版當成殘留文件刪掉；要同一個 key 剛好在這幾秒內重送才會發生，接受這個風險。
- 移除 `STALE_SUBTASK_AFTER`、`delete_stale_subtask_document`、「同一個請求還在處理中」的 409。

### 刪除（需求 3～5、7、8、12）

- Google Calendar 事件照現在的順序先刪（交易外）。
- 刪子任務：交易內讀主任務的 `subtask_ids`，依讀到的狀態決定：
  1. 清單有它、而且至少 2 個 → 移出清單、刪它的文件、`stage_version` 加 1。
  2. 清單只有它 → 刪主任務與 `parent_id` 是這個主任務的所有子任務文件。
  3. 主任務不在、或它不在清單裡 → 刪它的文件。
- 移除 `SUBTASK_DELETE_ATTEMPTS` 的 3 輪重試與 409、`_delete_leftover_subtask_documents` 的「失敗當作成功」與 warning log。
- 刪主任務：交易內刪主任務與所有子任務文件。
- resolve（`backend/routers/schedule.py`）不改：資料庫錯誤照現在往外丟（需求 7）；`ConflictError` 已不會從刪除函式丟出，`except` 裡移除它。

### 修改任務、設定截止日與時長（需求 8～10）

- `PUT /manual-tasks/{task_id}`、`PATCH /schedule/tasks/fields` 對手動任務一律在交易內：重新讀任務（不在回 404）、是主任務或子任務時讀整條階段並 `validate_task_change`、寫入、主任務的 `stage_version` 加 1。
- 一般任務也在交易內讀寫：「新增第 1 個階段」的交易會寫同一份任務文件，兩個交易一定互相衝突；後提交的重跑時讀到轉換後的主任務，照主任務檢查（AC14）。
- `update_manual_task_by_id` 的寫入條件（只寫改到的欄位、主任務不能有的欄位只在不是主任務時寫入）保留。

### 拖拉排序（需求 6、8、11）

- `reorder_schedulable_items` 的檢查與所有寫入放進同一個交易：重新讀自己的任務、檢查（R8 的順序不變）、寫外部平台項目與手動任務，每個受影響的主任務把 `stage_version` 加 1。
- 兩個拖拉排序同時送出時，寫到同一批項目會衝突，後提交的重跑，結果是後提交那份的完整順序（需求 11）。

### `stage_version`（需求 9、AC26、AC27）

- 主任務上的內部欄位，所有改到階段的交易都加 1，讓兩個同時改同一條主任務的交易一定會寫到同一份文件。MongoDB 偵測到寫入衝突後，驅動程式重跑後提交的交易，重跑時讀到先提交的結果。
- 不加進任何 schema，不出現在 API 回應；舊的主任務沒有這個欄位，`$inc` 會從 0 開始，不用轉換資料。

### 測試環境

- `frontend/tests/e2e/support/startMongo.mjs` 改用 `MongoMemoryReplSet`（單一成員）。
- `.github/workflows/deploy.yml` 的 `frontend-e2e-test`：`docker run mongo:7` 加 `--replSet`，啟動後初始化 replica set，等到可寫入再往下（做法和 `backend/scripts/start_test_mongo.sh` 相同）。
- `frontend/tests/e2e/support/e2eEnv.ts` 的 `mongoUri` 加 `?directConnection=true`：replica set 在容器內用 `localhost:27017` 初始化，不加的話驅動程式會改連那個位址。同步改 `frontend/tests/e2e-support/e2eConfig.test.ts` 檢查連線字串與 docker run 指令的地方。

### 要刪或改的既有測試

- 刪除：issue-36 AC1～AC8、AC11 的測試（`test_manual_task_router.py`、`test_manual_task_crud.py` 的 `delete_stale_subtask_document` 測試）；issue-110 AC1～AC11 的測試；R4 列的兩個 3 輪重試測試；`test_subtask_idempotency_conflicts_have_their_own_error_codes` 的 `REQUEST_IN_PROGRESS` 那一例。
- 改寫：`test_issue32_ac6_concurrent_add_subtask_returns_adjustments_of_first_write` 改用兩個請求真的同時送出（併進 AC20）；issue-110 AC15 的測試改成 AC10；issue-30 AC17 的同時刪除測試改成 AC17。

### 文件

- 新增 `docs/decisions/0008-...md`（ADR 0008）；`docs/decisions/0001-...md` 狀態改成「部分被 0008 取代」；`docs/decisions/README.md` 清單更新。
- `docs/api.md`：`POST /manual-tasks/{task_id}/subtasks` 移除 409 `REQUEST_IN_PROGRESS` 與 5 分鐘的說明；`DELETE /manual-tasks/{task_id}` 移除 3 輪後 409 的說明，寫明資料庫寫入失敗時任務保留。
- `docs/architecture.md`：`manual_tasks` 那一列補上「改到階段的寫入用交易，見 ADR 0008」；第 52 行 resolve「不用資料庫交易」改成現狀（清編號不用交易；刪除任務照 ADR 0008）。
- `backend/README.md`：本機 MongoDB 必須是 replica set（Atlas 或用 `--replSet` 啟動的 MongoDB），單機 MongoDB 不能用交易。
- `backend/crud/manual_task.py:185`、`backend/routers/schedule.py:373`、`:447` 等提到「不用交易（ADR 0001）」的 docstring 改成現在的做法。
- 規格狀態：
  - `docs/specs/issue-110-delete-partial-failure.md` 改成「部分被 [本規格] 取代（AC1～AC11、AC15）」。
  - `docs/specs/issue-36-stale-subtask-key.md` 改成「部分被 [本規格] 取代（AC1～AC8、AC11）」。

### 考慮過、沒選的做法

- **只用單一文件的條件寫入，加上 `stage_version` 比對、不符合回 409**：要使用者重新整理再送一次，即使兩邊的修改合起來合法；寫到一半失敗的補救程式也都還在。
- **用鎖讓同一個主任務的操作一個一個來**：要處理鎖過期與沒釋放的情況；MongoDB 交易已經會偵測衝突並重跑。
- **把 Gemini 呼叫也放進交易**：交易重跑會重複呼叫 Gemini、多扣次數，Gemini 的回應時間也會讓交易拖長、更容易衝突。
- **用 pymongo 預設的 120 秒重試上限**：HTTP 請求會卡太久。
- **resolve 把資料庫錯誤列進 `failed`、繼續處理後面的項目**：新增行為，和同一支 API 對 Google 錯誤的處理（整個請求回錯誤）不一致。

## 測試對應

- 模擬資料庫在某一步出錯：讓真的寫入先執行，再 monkeypatch 下一步的 collection 方法丟非暫時性的 `PyMongoError`，確認先寫入的資料也被撤銷。
- 模擬同時操作：用 `asyncio.Event` 讓一個請求在讀完、寫入前停住，等另一個請求提交後再繼續。不要讓一個請求在寫入後、提交前停住去等另一個請求提交：另一個請求寫同一份文件會一直衝突、重跑，直到逾時。

| AC / R | 測試位置 | 情境 | 預期 |
|---|---|---|---|
| AC1 | `backend/tests/unit/test_manual_task_router.py` | 建立帶 3 個子任務的主任務，`insert_many` 真的寫入後丟 `PyMongoError` | 丟 `PyMongoError`；資料庫裡沒有這個主任務，也沒有 `parent_id` 是它的文件 |
| AC2 | 同上 | 2 個子任務的主任務新增第 3 個，子任務寫入後、更新主任務時丟 `PyMongoError` | 丟 `PyMongoError`；新子任務文件不存在；`subtask_ids` 和原本相同 |
| AC3 | 同上 | 一般任務新增第 1 個子任務，子任務寫入後、更新任務時丟 `PyMongoError` | 丟 `PyMongoError`；新子任務文件不存在；任務文件和原本完全相同 |
| AC4 | 同上 | 10 個子任務的主任務新增第 11 個 | `InvalidRequestError`；文件數與 `subtask_ids` 不變 |
| AC5 | 同上 | 2 個子任務，刪第 1 個，移出 `subtask_ids` 後、刪子任務文件時丟 `PyMongoError` | 丟 `PyMongoError`；`subtask_ids` 仍 2 個；兩份文件都在；Google 刪除被呼叫過一次 |
| AC6 | 同上 | 接 AC5，恢復資料庫後再刪同一個子任務，Google 回 404 | 回成功；`subtask_ids` 只剩另一個；被刪的文件不存在；另一個子任務的文件和刪除前相同 |
| AC7 | 同上 | 主任務只有 1 個子任務，刪它，刪主任務文件後、刪子任務文件時丟 `PyMongoError` | 丟 `PyMongoError`；主任務與子任務文件都在 |
| AC8 | 同上 | 刪有 2 個子任務的主任務，刪主任務文件後、刪子任務文件時丟 `PyMongoError` | 丟 `PyMongoError`；主任務與 2 份子任務文件都在 |
| AC9 | `backend/tests/unit/test_schedule_router.py` | 拖拉 2 個手動任務、1 個 GitHub 項目，前面寫入後、最後一筆寫入丟 `PyMongoError` | 丟 `PyMongoError`；3 個項目的 `sort_order`、`priority` 和拖拉前相同 |
| AC10 | 同上 | resolve 的 `delete` 依序是子任務 S、一般任務 T，刪 S 的子任務文件時丟 `PyMongoError` | 丟 `PyMongoError`；S 與主任務還在；T 還在 |
| AC11 | `backend/tests/unit/test_manual_task_router.py` | 階段 1「高」、階段 2「中」；B（階段 1 改成「中」）讀完階段後停住，A 把階段 2 改成「高」並提交，B 再繼續 | 重現 #247：改程式前 B 會成功。A 成功；B 丟 `InvalidRequestError`；資料庫裡階段 1「高」、階段 2「高」 |
| AC11 | 同上 | 同上，但 A 把階段 2 改成「低」 | A、B 都成功；資料庫裡階段 1「中」、階段 2「低」 |
| AC12 | `backend/tests/unit/test_schedule_router.py` | D1 < X < Y < D2；B（階段 2 改成 X）讀完後停住，A 把階段 1 改成 Y 並提交，B 再繼續 | A 成功；B 丟 `InvalidRequestError`；資料庫裡階段 1 是 Y、階段 2 是 D2 |
| AC13 | `backend/tests/unit/test_manual_task_router.py` | S < M < N ≤ P；B（階段改成 N）讀完後停住，A 把主任務截止日改成 M 並提交，B 再繼續 | A 成功；B 丟 `InvalidRequestError`；主任務截止日 M，階段截止日 S |
| AC14 | 同上 | 一般任務 T 截止日 12/31；修改（截止日改 12/10）讀到 T 後停住，新增第 1 個階段（截止日 12/20）並提交，修改再繼續 | 重現：改程式前修改會成功。修改丟 `InvalidRequestError`；T 的截止日 12/31，是主任務 |
| AC14 | 同上 | 新增第 1 個階段（截止日 12/20）讀完 T 後停住，另一個請求把 T 的截止日改成 12/10 並提交，新增再繼續 | 新增丟 `InvalidRequestError`；T 仍是一般任務，截止日 12/10；沒有新的子任務文件 |
| AC15 | 同上 | 新增階段（最後、優先序「高」）讀完階段後停住，另一個請求把最後一個階段改成「低」並提交，新增再繼續 | 新增丟 `InvalidRequestError`；子任務數不變 |
| AC15 | 同上 | 同上，但新階段的優先序由 AI 推斷為「高」 | 新增成功；新階段的優先序是「低」；`priority_adjustments` 記錄從「高」調成「低」 |
| AC16 | `backend/tests/unit/test_schedule_router.py` | 3 個任務；B（[3,2,1]）讀完後停住，A（[1,2,3]）提交，B 再繼續 | 兩個都成功；3 個任務的 `sort_order` 都等於 B 的順序 |
| AC16 | 同上 | 3 個任務；B（[3,2,1]）寫完第一筆後停住；A（[1,2,3]）開始寫入，確認 A 因寫入衝突至少重跑一次後放行 B | 兩個都成功；3 個任務的 `sort_order` 都等於 A 的順序，不是兩份混合（改程式前會得到混合的順序） |
| AC17 | `backend/tests/unit/test_manual_task_router.py` | 2 個子任務都有事件，用 `asyncio.gather` 同時刪兩個 | 兩個都回成功；主任務與兩份子任務文件都不存在；兩個事件都被刪；沒有 `ConflictError` |
| AC18 | 同上 | 3 個子任務；刪 S（第 2 個）讀完後停住，在位置 4 新增並提交，刪除再繼續 | 兩個都成功；`subtask_ids` 不含 S、含新子任務；S 的文件不存在 |
| AC18 | 同上 | 3 個子任務；在位置 4 新增讀完後停住，刪 S 並提交，新增再繼續 | 刪除成功；新增丟 `InvalidRequestError`；沒有新的子任務文件 |
| AC19 | 同上 | 新增階段讀完後停住，刪主任務並提交，新增再繼續；修改階段同樣情境 | 新增、修改都丟 `NotFoundError`；沒有新的子任務文件 |
| AC20 | 同上 | 同一個 key 的兩個新增階段，新階段優先序由 AI 推斷會被調整；第二個請求讀完後停住，第一個提交，第二個再繼續 | 子任務只多一個；兩個回傳的主任務、子任務、`priority_adjustments` 相同；沒有 `ConflictError` |
| AC21 | 同上 | 插入帶 key K、`parent_id` = P、不在 `subtask_ids` 的子任務文件（`created` 現在），用 K 對 P 新增 | 201；舊文件 `_id` 查不到；`subtask_ids` 多一個新 id，該文件帶 K |
| AC22 | 同上 | 同 AC21，P 有 10 個子任務 | `InvalidRequestError`；舊文件還在；`subtask_ids` 不變 |
| AC23 | 同上 | 同 AC21，一般任務 T | 201；T 的 `is_parent` 為 true；`subtask_ids` 只有新 id；舊文件不存在 |
| AC24 | 同上 | 同 AC21，兩個用 K 的重送，第二個讀完後停住，第一個提交，第二個再繼續 | 子任務只多一個；舊文件不存在；兩個回應的新子任務 id 相同 |
| AC25 | `backend/tests/unit/test_database_transaction.py`（新檔，並補進 `backend/tests/README.md`「跨模組的測試」） | 交易的函式先寫入一筆，再丟帶 `TransientTransactionError` 標籤的錯誤，時間上限改成很短 | 丟 `PyMongoError`（逾時）；那一筆不在資料庫裡 |
| AC26 | `backend/tests/integration/test_manual_task_api.py` | 修改一個階段後 `GET /manual-tasks/me`、`GET /manual-tasks/{id}`、`GET /schedule/tasks` | 回應裡沒有 `stage_version` |
| AC27 | `backend/tests/unit/test_manual_task_router.py` | AC11 的第一個情境，主任務文件沒有 `stage_version` | 結果和 AC11 相同 |
| AC28 | CI 的 `frontend-e2e-test`；本機 `npm run test:e2e` | 跑 `schedule.signed-in.spec.ts`、`tasks.signed-in.spec.ts` | 通過 |
