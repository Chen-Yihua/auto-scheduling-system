# 刪除任務時發現確認排程剛寫入的事件，不刪任務

- 狀態：已核准
- 等級：高風險（同時操作時資料庫與 Google 日曆的一致性）
- 規格審查：有
- issue：#241
- PR：[#273](https://github.com/Chen-Yihua/auto-scheduling-system/pull/273)

## 簡短說明
刪除任務時，如果確認排程剛好在刪除途中替任務寫回 Google 事件編號，系統不刪任務，回 409 請使用者重試；重試時系統會讀到新的事件並一起刪掉。修正後不會出現「任務已刪，但 Google 日曆還留著它的事件」。

## 背景
issue：[#241](https://github.com/Chen-Yihua/auto-scheduling-system/issues/241)

**重現步驟**
1. 產生排程建議，建議裡包含任務 X。
2. 在分頁 A 按確認排程。
3. 確認還在寫入 Google 日曆時，在分頁 B 刪除任務 X（或 X 所屬的主任務）。
4. 要剛好在刪除「讀任務」之後、「刪資料庫」之前，確認排程替 X 寫回事件編號，才會發生。

**實際**：X 已刪除，Google 日曆上 X 的事件還在，系統裡沒有任何紀錄指向它，使用者只能手動刪掉。

**預期**：任務刪除成功時，它在 Google 日曆上的事件一定已經刪掉。

**根本原因**
- 刪除（`delete_manual_task`，`backend/routers/manual_task.py`）三種任務都照同一個順序：讀任務 → 依讀到的 `calendar_event_id`（事件編號）刪 Google 事件 → 刪資料庫。刪資料庫時不檢查事件編號在這段期間有沒有變。
  - 一般任務：`delete_manual_task_by_id`（`backend/crud/manual_task.py`），一次 `delete_one`，沒有用交易。
  - 子任務：`delete_subtask`，在交易裡讀主任務的 `subtask_ids` 決定怎麼刪（stage-transactions，ADR 0008）。
  - 主任務：`delete_parent_with_subtasks`，在交易裡刪主任務與所有 `parent_id` 是它的文件；要刪的事件在交易前就讀好（`_calendar_events_to_delete`），只取 `subtask_ids` 裡的子任務。
- 確認排程先在 Google 建立事件，再用有條件的寫入（事件編號還是空的才寫）記下事件編號（`set_calendar_event_id_for_composite`）。任務已經被刪時寫入不成立，會刪掉剛建的事件，所以「刪除整個做完後才寫回」的順序沒有問題。出問題的只有：刪除讀任務（還沒有事件）→ 確認排程寫回事件編號 → 刪除刪掉資料庫。
- 刪除不拿排程鎖（同一個使用者同時只能有一個產生建議或確認在進行的鎖），確認排程寫入途中可以刪除。

**同一組刪除函式的另一個呼叫端**：「處理已刪除的事件」（`POST /schedule/removed-events/resolve`，`backend/routers/schedule.py` 的 `_delete_removed_item`）刪任務時，也照「讀任務 → 刪 Google 事件 → `_delete_task_records`」的順序，不拿排程鎖。它逐項處理，單一項目的問題列在 `failed`、繼續處理下一項；現在只接住 `NotFoundError`。它要刪的任務一定還記著舊的事件編號，所以只有「舊編號先被清掉、再被確認排程寫回」時才會在刪除途中變成新的編號，比刪除任務更少見。事件編號已被換掉的項目，現在列在 `failed`，原因是 `EVENT_ID_CHANGED_DETAIL`（「任務的 Google 日曆事件已經變更，請重新整理後再試」），`error_code` 是 `null`。

**不在子任務清單裡的文件**：主任務可能有 `parent_id` 是它、但不在 `subtask_ids` 裡的文件，是改用交易前留下的：新增子任務失敗，或刪除子任務時移出清單後刪文件失敗（issue-30 AC25、issue-110）。後者可能還記著事件編號，但那個事件當時已從 Google 刪掉。這些文件不會顯示、也不會被排程（任務清單與排程讀的 `get_manual_tasks_by_user_id` 用 `_with_parents_computed` 排除它們）；確認排程寫回只接受事件編號是空的文件，也不會改寫它們。

**現有可沿用的做法**：修改已排程的任務（`apply_change`，`backend/services/scheduled_edit.py`）在交易裡重新讀事件編號，和刪 Google 前讀到的不同時回 409 `REQUEST_IN_PROGRESS`（「任務的 Google 日曆事件已經變更，請重新整理後再試」），什麼都不寫入。

**交易的寫入衝突**：交易開始後，它要刪的文件被交易外的寫入改掉時，交易會寫入衝突，由 `run_transaction`（`backend/core/database.py`）整個重跑，重跑時讀到的是新的內容。衝突看的是交易有沒有寫這份文件，不是有沒有讀過。

**前端**：刪除失敗時，前端用 toast 顯示「刪除失敗」與後端回的說明（`showDeleteError`，`frontend/composables/useTaskForm.ts`），409 `REQUEST_IN_PROGRESS` 不用另外處理。

## 需求

### 刪除時發現新的事件編號
1. 刪除任務時，系統在刪資料庫的同一次寫入（一般任務）或同一個交易（子任務、主任務）裡，檢查要檢查的任務的事件編號；每個事件編號都只能是空的，或是這次刪除已經從 Google 刪掉的事件。
2. 要檢查的任務：
   - 刪主任務：交易裡讀到的主任務 `subtask_ids` 裡的子任務。
   - 刪子任務：這個子任務。
   - 刪一般任務：這個任務。
3. 第 1 條的檢查不成立時，資料庫什麼都不寫入，回 409 `REQUEST_IN_PROGRESS`，說明是「任務的 Google 日曆事件已經變更，請重新整理後再試」。
4. 第 3 條的情況，系統不刪新的 Google 事件；任務與新的事件編號都保留，使用者再按一次刪除時照一般流程刪掉兩者。
5. 第 3 條的情況，這次刪除已經刪掉的 Google 事件不復原，和 Google 刪事件失敗時相同。
6. 刪主任務，或刪掉主任務唯一的子任務而連帶刪掉整個主任務時，交易仍刪掉所有 `parent_id` 是它的文件，包括不在 `subtask_ids` 裡的，這些文件不檢查事件編號。

### 「處理已刪除的事件」刪任務時
7. 「處理已刪除的事件」（`POST /schedule/removed-events/resolve`）刪任務時，同樣照第 1、2 條檢查。
8. 第 7 條的檢查不成立時，這一項不寫入資料庫，列在 `failed`，原因是「任務的 Google 日曆事件已經變更，請重新整理後再試」，`error_code` 是 `null`；繼續處理下一項，已處理的項目照舊。

## 不做
- 不讓刪除拿排程鎖：開發者已決定。鎖可能失效（ADR 0007），保證要靠資料庫的條件。
- 不在後端自動刪新的 Google 事件再重試：開發者決定回 409 讓使用者重試，和修改已排程任務的做法一致；這種情況要剛好卡在很短的時間點才會發生。
- 一般任務的刪除不改用交易：只動一份文件，刪除時加條件就能保證。
- 刪一般任務讀完之後，另一個分頁對它「新增階段」把它轉成主任務：只刪掉原本的文件，新的子任務留成看不到的文件。和事件無關，現在的程式也會這樣，開發者決定另開 issue（#272）。

## 驗收條件

### 刪除途中被寫入的事件不會留在日曆上
| # | 需求 | 條件 |
|---|---|---|
| AC1 | 1、2、3、4 | 照背景的重現步驟：刪除一般任務 X，在系統讀完 X、刪 Google 事件之後、刪資料庫之前，確認排程替 X 寫回新的事件編號 → 回 409 `REQUEST_IN_PROGRESS`；X 還在，事件編號是新的那個；新的 Google 事件沒有被刪。使用者再刪一次 → 回成功，X 不存在，新的 Google 事件被刪掉 |
| AC2 | 1、2、3、4 | 主任務有兩個以上子任務，刪除子任務 S，在系統讀完 S、刪 Google 事件之後、刪資料庫之前，確認排程替 S 寫回新的事件編號 → 回 409 `REQUEST_IN_PROGRESS`；主任務、所有子任務、`subtask_ids` 都不變，S 的事件編號是新的那個；新的 Google 事件沒有被刪。再刪一次 → 只刪 S 和新的事件 |
| AC3 | 1、2、3、4 | 刪除主任務唯一的子任務 S，在系統讀完 S、刪 Google 事件之後、刪資料庫之前，確認排程替 S 寫回新的事件編號 → 回 409 `REQUEST_IN_PROGRESS`；主任務與 S 都還在，S 的事件編號是新的那個。再刪一次 → 主任務、S、新的事件都不存在 |
| AC4 | 1、2、3、4、5 | 刪除主任務 P（子任務 S1 原本有事件、S2 沒有），在系統讀完子任務、刪掉 S1 的 Google 事件之後、刪資料庫之前，確認排程替 S2 寫回新的事件編號 → 回 409 `REQUEST_IN_PROGRESS`；P 和所有子任務都還在；S1 的事件已從 Google 刪掉、不復原；S2 的事件編號是新的那個，新的 Google 事件沒有被刪。再刪一次 → P、所有子任務、S2 的新事件都不存在 |

### 事件編號被清掉、沒有變，或文件不在清單裡時照常刪除
| # | 需求 | 條件 |
|---|---|---|
| AC5 | 1 | 刪除途中（讀完任務、刪 Google 事件之後），任務的事件編號被清掉（例如另一個分頁改了所需時長，任務改回未排程） → 照常刪除，回成功，任務不存在 |
| AC6 | 1 | 刪主任務時，子任務沒有事件，或子任務的事件就是這次刪掉的那些 → 照常刪除，結果和現在相同 |
| AC7 | 2、6 | 主任務另外有一份 `parent_id` 是它、不在 `subtask_ids` 裡、事件編號是舊值的文件 → 刪主任務回成功，主任務與所有 `parent_id` 是它的文件都不存在 |

### 「處理已刪除的事件」逐項處理
| # | 需求 | 條件 |
|---|---|---|
| AC8 | 7、8 | 「處理已刪除的事件」要刪任務 A、B（依序），刪 A 時，在刪 Google 事件之後、刪資料庫之前，A 的舊事件編號先被清掉（另一個分頁把 A 改回待排），接著確認排程替 A 寫回新的事件編號 → 回 200；A 還在，事件編號是新的那個，`failed` 有 A，原因是「任務的 Google 日曆事件已經變更，請重新整理後再試」，`error_code` 是 `null`；B 照常刪除 |

### 技術保證
| # | 需求 | 條件 |
|---|---|---|
| AC9 | 1、3、4、7、8 | 不變條件：刪除任務（`DELETE /manual-tasks/{task_id}`）回成功、或「處理已刪除的事件」刪掉任務時，被刪的任務（刪主任務時是 `subtask_ids` 裡的子任務）在資料庫刪除當下記著的事件，都已經從 Google 刪掉；不會出現任務已刪、事件還在 |
| AC10 | 1 | 子任務、主任務：確認排程在交易開始之後、交易提交之前才寫回 → 交易重跑時讀到新的事件編號，照 AC2～AC4 回 409，資料庫不寫入 |
| AC11 | 1、3 | 一般任務刪除時事件編號不是空的、也不是已刪掉的那個：任務還在回 409 `REQUEST_IN_PROGRESS`；任務已不存在回 404（和現在相同） |

### 回歸保證
| # | 既有行為 | 保護它的測試 |
|---|---|---|
| R1 | 沒有同時確認排程時，三種任務的刪除結果不變（issue-30 AC1～AC8） | `backend/tests/unit/test_manual_task_router.py` 的 `test_issue30_ac1_...`～`test_issue30_ac8_...` |
| R2 | 同時刪最後兩個子任務時，整個主任務刪掉，兩個請求都成功（issue-30 AC17） | `test_manual_task_router.py` 的 `test_issue30_ac17_concurrent_deletes_of_last_two_subtasks_delete_whole_parent` |
| R3 | 同時重複刪同一個子任務，只刪它和它的事件；後到的回成功或 404（issue-30 AC24、AC25） | `test_manual_task_router.py` 的 `test_issue30_ac24_...`、`test_issue30_ac25_...` |
| R4 | Google 刪事件失敗時任務保留，重試可以刪除；資料庫寫入失敗時任務保留 | `backend/tests/integration/test_manual_task_scenario.py` 的 `test_issue30_ac13_ac14_plain_task_delete_fails_on_google_then_retry_succeeds`、`test_staged_task_delete_parent_fails_midway_then_retry_succeeds`；`test_manual_task_router.py` 的 `test_issue_110_delete_partial_failure_ac12_...`～`ac14_...`、`test_stage_transactions_ac5_ac6_...`～`ac8_...` |
| R5 | 刪別人的或不存在的任務回 404，不刪任何東西 | `test_manual_task_router.py` 的 `test_delete_manual_task_refuses_other_users_task_and_keeps_it`；`test_manual_task_crud.py` 的 `test_delete_manual_task_by_id_raises_404_when_nothing_deleted` |

## 實作計畫

- **把「已刪掉的事件」傳進刪資料庫的函式**：`delete_manual_task` 把交給 `delete_calendar_events` 的事件清單傳給 `_delete_task_records`，再傳給三個 crud 函式。
- **子任務（`delete_subtask`）**：交易裡讀這個子任務的文件，文件還在、事件編號不是空的也不在已刪清單時丟 409；文件已不在照現在的第 3 種情況處理（R3）。
- **主任務（`delete_parent_with_subtasks`）**：交易裡讀主任務的 `subtask_ids` 與這些子任務，逐一照需求 1 檢查，不成立丟 409；檢查通過後照現在的方式刪主任務與所有 `parent_id` 文件（需求 6）。
- **一般任務（`delete_manual_task_by_id`）**：`delete_one` 的 filter 加上「事件編號是空的或在已刪清單裡」。沒刪到時再讀一次：不存在回 404，還在回 409（AC11）。
- **寫入衝突的保證**：三種刪除都會刪掉每一份被檢查的文件，所以確認排程在交易開始後寫回時，交易會寫入衝突、重跑（AC10）。之後改成「只讀不寫」時這個保證會消失。
- **409 的說明**：沿用「任務的 Google 日曆事件已經變更，請重新整理後再試」，`error_code` 是 `REQUEST_IN_PROGRESS`。這段文字現在在 `scheduled_edit.py` 與 `routers/schedule.py` 各有一份，移到一處共用，不再另外寫一份。
- **「處理已刪除的事件」**：`_delete_removed_item` 傳入已刪的事件；`_delete_task_records` 丟出的這個 409 接住後列進 `failed`（`error_code` 是 `null`，和現在編號已被換掉的項目相同）。用專屬的例外類別或錯誤代碼分辨，不接住其他 `ConflictError`。
- **文件**：`docs/api.md` 的 `DELETE /manual-tasks/{task_id}` 加上「刪除途中任務被寫入新的 Google 事件時回 409 `REQUEST_IN_PROGRESS`，任務保留，可以重試」；`POST /schedule/removed-events/resolve` 的「單一項目的問題」加上「刪除途中任務被寫入新的 Google 事件」。`delete_manual_task` 的 docstring 一併更新。
- **舊規格**：`docs/specs/issue-30-delete-calendar-events.md` 的狀態接上「部分被 [issue-241-delete-during-confirm](issue-241-delete-during-confirm.md) 取代（AC15 的例外）」：AC15 原本排除「刪除和確認排程同時送出」，這次不再排除。
- 前端不用改（背景「前端」）。

**考慮過、沒選的做法**
- 刪除也拿排程鎖：開發者已決定不採用；鎖可能失效（ADR 0007），而且確認排程寫入期間刪除會被擋住。
- 發現新事件時後端在交易外刪掉它、再重跑交易（issue 原本建議的做法）：使用者看不到錯誤，但要另外決定重試上限、多一個迴圈要測；開發者選擇回 409。
- 一般任務也改用交易：只動一份文件，條件寫在同一次 `delete_one` 已經足夠，交易多了重跑成本，保證沒有增加。
- 刪主任務時檢查所有 `parent_id` 文件：刪除失敗留下的文件記著已刪的舊事件編號，不在這次的已刪清單裡，主任務會永遠回 409。
- 把 Google 刪事件放進交易：交易可能重跑，會重複呼叫外部服務（ADR 0008）。

## 測試對應

在刪 Google 事件的那一步（`delete_calendar_events`）插入「確認排程寫回事件編號」，模擬背景第 4 步的時間點。

| AC / R | 測試位置 | 情境 | 預期 |
|---|---|---|---|
| AC1（重現 bug） | `backend/tests/unit/test_manual_task_router.py` | 一般任務 X 沒有事件；刪除時在刪 Google 事件的那一步，呼叫 `set_calendar_event_id_for_composite` 替 X 寫回 `new-event` | 回 409 `REQUEST_IN_PROGRESS`；X 還在，事件編號是 `new-event`；Google 沒有刪 `new-event`。再刪一次：回成功，X 不存在，Google 刪了 `new-event` |
| AC2（重現 bug） | 同上 | 主任務有 S1、S2，S1 沒有事件；刪 S1 時在刪 Google 事件的那一步替 S1 寫回 `new-event` | 回 409；主任務、S1、S2、`subtask_ids` 都不變，S1 的事件編號是 `new-event`；Google 沒有刪 `new-event`。再刪一次：只剩主任務與 S2，Google 刪了 `new-event` |
| AC3（重現 bug） | 同上 | 主任務只有 S，S 沒有事件；刪 S 時替 S 寫回 `new-event` | 回 409；主任務與 S 都還在，S 的事件編號是 `new-event`。再刪一次：主任務與 S 都不存在，Google 刪了 `new-event` |
| AC4（重現 bug） | 同上 | 主任務 P 有 S1（事件 `ev-1`）、S2（沒有事件）；刪 P 時在刪 Google 事件的那一步替 S2 寫回 `new-event` | 回 409；P、S1、S2 都還在；Google 刪了 `ev-1`、沒有刪 `new-event`；S2 的事件編號是 `new-event`。再刪一次：P、S1、S2 都不存在，Google 刪了 `new-event` |
| AC5 | 同上 | 一般任務 X 有 `ev-1`；刪 Google 事件的那一步把 X 的事件編號清成空的 | 回成功，X 不存在 |
| AC5 | 同上 | 子任務 S 有 `ev-1`；刪 Google 事件的那一步把 S 的事件編號清成空的 | 回成功，S 不存在 |
| AC6 | 同上 | 主任務 P 的 S1 有 `ev-1`、S2 沒有事件，刪除途中沒有其他寫入 | 回成功；P、S1、S2 都不存在；Google 刪了 `ev-1` |
| AC7 | 同上 | 主任務 P 有 S1（清單裡），另有一份 `parent_id` 是 P、不在 `subtask_ids` 裡、事件編號是 `old-event` 的文件；刪 P | 回成功；P、S1、那份文件都不存在；Google 沒有被要求刪 `old-event` |
| AC8 | `backend/tests/unit/test_schedule_router.py` | 「處理已刪除的事件」要刪 A、B（兩個一般任務，事件都已從 Google 刪除）；刪 A 時在刪 Google 事件的那一步，先用 `clear_calendar_event_id_for_composite` 清掉 A 的舊編號，再用 `set_calendar_event_id_for_composite` 寫回 `new-event` | 回 200；A 還在，事件編號是 `new-event`；`failed` 是 `[(A, "任務的 Google 日曆事件已經變更，請重新整理後再試", null)]`；B 不存在 |
| AC9 | — | 由 AC1～AC8 的測試一起驗證：回成功的情況檢查被刪任務的事件都已刪；回 409 的情況檢查任務還在 | — |
| AC10 | `backend/tests/unit/test_manual_task_crud.py` | 子任務：在交易讀完子任務之後、交易第一個寫入之前（只插入一次），用不帶 session 的寫入替它寫回 `new-event` | 丟 409；資料庫都不變，事件編號是 `new-event` |
| AC10 | 同上 | 主任務：同樣的時間點替清單裡的某個子任務寫回 `new-event` | 丟 409；主任務與所有子任務都還在 |
| AC11 | 同上 | 一般任務的事件編號是 `new-event`，已刪清單是空的，呼叫刪除 | 丟 409；任務還在 |
| AC11 | 同上 | 一般任務不存在，呼叫刪除 | 丟 404 |
