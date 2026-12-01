# 更新手動任務時，在寫入那一步擋下主任務不能有的欄位

- 狀態：已核准
- 等級：高風險（改變同時操作時的資料一致性保證：「修改任務」和「新增階段」同時進行時，主任務上會留下什麼資料）
- 規格審查：有
- issue：#125
- PR：（開 PR 後補）

## 簡短說明

`update_manual_task_by_id` 擋主任務 `status` 的判斷已經走不到。改成在寫入資料庫的同一個操作裡確認「不是主任務」，讓經過 `update_manual_task_by_id` 的呼叫端，包括同時操作的情況，都不會把主任務不能有的欄位寫進資料庫。

## 背景

issue：https://github.com/Chen-Yihua/auto-scheduling-system/issues/125

`update_manual_task_by_id`（`backend/crud/manual_task.py:484`）裡的 `if data.get("is_parent"): computed.add("status")`（`:493-494`）永遠不成立：#42（PR #124）之後，三個呼叫端都只傳改到的欄位，不傳 `is_parent`。

- `update_manual_task`（`backend/routers/manual_task.py:281`）
- `update_scheduling_fields`（`backend/crud/schedulable_items.py:162`）
- `set_done`（`backend/crud/schedulable_items.py:180`）

主任務的欄位現在不會被寫入，靠的是三個呼叫端先讀任務、是主任務就回 400（`PARENT_ONLY_FROM_SUBTASKS`，`backend/routers/manual_task.py:27`、`:293`；`set_done` 的 `:188`；`update_scheduling_fields` 只擋 `duration`，`:169`）。建立帶子任務的任務時也用 `PARENT_ONLY_FROM_SUBTASKS` 檢查輸入（`_create_with_subtasks`，`backend/routers/manual_task.py:96`，用 `getattr` 讀 `ManualTaskInput` 的欄位）。

任務不存在時，現在丟的是 400（`No valid fields to update`，`backend/crud/manual_task.py:497-498`）：寫入沒改到任何文件就先丟 400，後面的 404（`:499-501`）只有寫入成功後、重新讀取前任務剛好被刪掉才會走到。

這個做法有兩個缺口：

1. 新的呼叫端忘了先擋，主任務的欄位就會被寫入。
2. 讀取和寫入之間有空檔。實際案例：使用者對一般任務 A 同時送出「修改任務，狀態改成 In Progress」與「新增階段」。
   1. 修改任務的請求讀到 A，A 還不是主任務，通過檢查。
   2. 新增階段的請求把 A 轉成主任務，轉換時 `$unset` 掉 `status`、`completed_at`、`priority`、`duration`、`inference_reason`、`inference_hint`（`backend/crud/manual_task.py:230-244`）。
   3. 修改任務的請求寫入，`status` 與 `completed_at` 被寫進已經是主任務的 A。

讀取時，主任務的 `status`、`priority`、`duration` 會被依子任務算出的值蓋過（`_with_parent_fields`，`backend/crud/manual_task.py:33`），`completed_at` 和 `inference_hint` 不會，會留在回應裡。主任務不會變回一般任務。

## 需求

1. `update_manual_task_by_id` 收到的資料含有任何一個「主任務不能有的欄位」時，只在任務寫入當下不是主任務時才寫入。
2. 「主任務不能有的欄位」是 `status`、`completed_at`、`priority`、`duration`、`inference_hint`。
3. 需求 1 擋下時，整筆資料都不寫入，丟 `InvalidRequestError`（400），訊息是 `PARENT_FIELDS_REJECTED`（「主任務不能設定優先序、時長、給 AI 的提醒或狀態，這些由子任務決定」）。
4. 資料不含「主任務不能有的欄位」時，主任務照常寫入（例如改標題、描述、截止日）。
5. 一般任務與子任務的寫入行為不變，包括欄位都和資料庫相同時回 400（`No valid fields to update`）。
6. 寫入時找不到符合條件的任務時，再查一次任務：任務不存在就丟 `NotFoundError`（404），不論資料含哪些欄位。現在是 400，這是行為改變。
7. 刪掉走不到的 `if data.get("is_parent")` 判斷，函式說明與註解寫出現在的行為。

## 不做

- 不改三個呼叫端既有的檢查：它們在寫入前就回 400，訊息和現在一樣；寫入那一步的檢查是最後一道防線。
- 不清理資料庫裡已經留在主任務上的這些欄位：讀取時 `status`、`priority`、`duration` 會被蓋過；留下 `completed_at`、`inference_hint` 需要同時操作剛好交錯，查不到實際發生過。
- 不處理 `inference_reason`：只在建立任務和新增階段時由 AI 推斷寫入，不經過 `update_manual_task_by_id`，`PUT` 也不接受這個欄位。
- 不改拖拉排序（`write_manual_task_order`，`backend/crud/manual_task.py:406-418`）直接寫入 `priority` 的路徑：它不經過 `update_manual_task_by_id`，而讀取時主任務的 `priority` 會被蓋成 None，使用者看不到差別。
- 不改編輯視窗「拆成階段」的操作方式：另開 #198。
- 不改 `update_scheduling_fields` 對主任務只擋 `duration` 的檢查：它能改的欄位只有 `due_date`、`duration`，`due_date` 主任務可以改。

## 假設

1. 寫入被擋下後，再查一次任務來分辨原因：查不到回 404（需求 6），是主任務回需求 3 的 400。查完之後任務又被刪掉這類更晚的變化不另外處理，因為回傳的錯誤仍然正確描述寫入當下的狀態之一。
2. 「主任務不能有的欄位」集中定義在 `backend/crud/manual_task.py`，`PARENT_FIELDS_REJECTED` 一起搬過去；router 的 `PARENT_ONLY_FROM_SUBTASKS`（檢查使用者輸入，不含 `completed_at`）改成從 crud 引用，內容不變。

## 驗收條件

| # | 需求 | 條件 |
|---|---|---|
| AC1 | 1、2、3 | 資料庫裡的任務是主任務時，呼叫 `update_manual_task_by_id` 帶 `status`，結果是丟出訊息為 `PARENT_FIELDS_REJECTED` 的 `InvalidRequestError` |
| AC2 | 1、2 | 對每一個「主任務不能有的欄位」（`status`、`completed_at`、`priority`、`duration`、`inference_hint`）各做一次 AC1 的操作，結果都是 400，而且資料庫裡的主任務和呼叫前完全相同 |
| AC3 | 3 | 資料庫裡的任務是主任務時，呼叫帶 `title` 與 `status`，結果是 400，而且 `title` 也沒有寫入 |
| AC8 | 1 | 不變條件：「修改任務」的請求讀到一般任務之後、寫入之前，任務被轉成主任務，結果是 `update_manual_task`（`PUT /manual-tasks/{task_id}`）丟出訊息為 `PARENT_FIELDS_REJECTED` 的 `InvalidRequestError`（400）；資料庫裡的主任務文件和轉換完成當下相同 |
| AC4 | 4 | 資料庫裡的任務是主任務時，呼叫帶 `title`、`description`、`due_date`，結果是三個欄位都寫入並回傳更新後的任務 |
| AC5 | 5 | 一般任務帶 `status`、`completed_at`、`priority`、`duration`、`inference_hint`，結果是全部寫入 |
| AC7 | 5 | 一般任務帶的欄位都和資料庫相同時，結果是 `InvalidRequestError`（400），訊息和現在一樣 |
| AC6 | 6 | 任務不存在時帶 `status`，結果是 `NotFoundError`（404） |
| AC9 | 6 | 任務不存在時只帶 `title`，結果是 `NotFoundError`（404） |

## 實作計畫

1. `backend/crud/manual_task.py`
   1. 新增「主任務不能有的欄位」的定義（`PARENT_ONLY_FROM_SUBTASKS` 加上 `completed_at`），並把 `PARENT_ONLY_FROM_SUBTASKS`、`PARENT_FIELDS_REJECTED` 從 router 搬過來。
   2. `update_manual_task_by_id`：刪掉 `if data.get("is_parent")`；`computed` 拿掉 `status`。寫入的資料含有任何一個「主任務不能有的欄位」時，`update_one` 的篩選條件加上 `"is_parent": {"$ne": True}`。
   3. `matched_count == 0` 時（不論資料含哪些欄位）再 `find_one` 一次：查不到丟 `NotFoundError`；是主任務丟 `InvalidRequestError(PARENT_FIELDS_REJECTED)`。`matched_count == 1` 而 `modified_count == 0` 時維持現在的 400。
   4. 更新函式說明與註解：主任務不能有的欄位在寫入時擋下，不依賴呼叫端。
2. `backend/routers/manual_task.py`：`PARENT_ONLY_FROM_SUBTASKS`、`PARENT_FIELDS_REJECTED` 改成從 crud 引用。`:96`（建立任務）與 `:293`（修改任務）都繼續用四個欄位的 `PARENT_ONLY_FROM_SUBTASKS`，不換成含 `completed_at` 的五個欄位：`ManualTaskInput` 沒有 `completed_at`，`:96` 的 `getattr` 會丟 `AttributeError`，帶子任務的建立請求全部變成 500。

為什麼這樣做：檢查和寫入放在 MongoDB 的同一個 `update_one`，中間沒有空檔。同一個檔案裡「轉成主任務」（`:230`）與「清掉日曆事件」（`clear_calendar_event_id`，`:469`）也是把前提條件放在篩選條件裡。

考慮過、沒選的做法：

- 只刪掉判斷、在函式說明寫「由呼叫端擋」：新的呼叫端忘了擋就會寫入，同時操作的情況也不處理。
- 函式裡先 `find_one` 確認是不是主任務，再過濾欄位：查詢和寫入之間仍有空檔，同時操作的情況不處理。
- 擋下時只丟掉那幾個欄位、其他照寫、回 200：使用者送出的狀態沒寫進去卻看到成功，和三個呼叫端遇到主任務都回 400 不一致。

## 測試對應

| AC | 測試或驗證步驟 | 預期結果 |
|---|---|---|
| AC1、AC2 | `backend/tests/unit/test_manual_task_crud.py`：記憶體資料庫放一筆主任務，對五個欄位參數化呼叫 `update_manual_task_by_id` | 每個都丟 `InvalidRequestError`，訊息是 `PARENT_FIELDS_REJECTED`；資料庫裡的文件和呼叫前相等 |
| AC3 | 同檔：主任務帶 `title` 與 `status` | 400；資料庫裡的 `title` 是舊值 |
| AC8 | `backend/tests/unit/test_manual_task_router.py`（照既有同時操作測試的模式，例如 issue-30 AC24）：記憶體資料庫放一筆一般任務（To Do）；`monkeypatch` 換掉 `get_manual_task_by_id`：呼叫原本的函式讀到一般任務後，在回傳給 router 前呼叫 `manual_task_crud.insert_subtask(..., position=1, convert=True)` 把任務轉成主任務（不在測試裡照抄 `$set`／`$unset`），並記下轉換完成當下的文件；直接呼叫 `update_manual_task` 把狀態改成 In Progress | 丟出 `InvalidRequestError`，訊息是 `PARENT_FIELDS_REJECTED`；資料庫裡的主任務文件和記下的文件相等（沒有 `status`、`completed_at` 這兩個 key，`updated` 也沒有被這次修改改掉） |
| AC4 | 同檔 `test_manual_task_crud.py`：主任務帶 `title`、`description`、`due_date` | 回傳與資料庫都是新值 |
| AC5 | 同檔 `test_manual_task_crud.py`：一般任務帶五個欄位 | 資料庫裡五個欄位都是新值 |
| AC7 | 既有的 `test_update_manual_task_by_id_raises_400_when_nothing_modified` | 照舊通過 |
| AC6 | `test_manual_task_crud.py`：任務不存在、帶 `status` | `NotFoundError` |
| AC9 | `test_manual_task_crud.py`：任務不存在、只帶 `title` | `NotFoundError` |

## 修改紀錄

| 日期 | 修改 | 原因 | 確認者 |
|---|---|---|---|

## 請你決定

無
