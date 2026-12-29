# 編輯任務時清空截止日期

- 狀態：部分被 [issue-260-reinfer-on-edit](issue-260-reinfer-on-edit.md) 取代（R1）
- 等級：一般（改 `PUT /manual-tasks/{task_id}` 收到 `null` 的處理，以及清空截止日期算不算「改了」；改回未排程沿用 #242 的規則，不改刪除 Google 事件的流程）
- 規格審查：有
- issue：[#260](https://github.com/Chen-Yihua/auto-scheduling-system/issues/260)（拆成 2 個 PR，這是第 1 個；第 2 個是編輯時把所需時長、優先序留空交給 AI 重新推斷）
- PR：#267

## 簡短說明

使用者在任務管理頁或今日卡片編輯手動任務，把截止日期改成「無期限」後儲存，任務的截止日期要真的被清空；任務已排入行事曆時照 #242 的規則改回未排程。

## 背景

issue：[#260](https://github.com/Chen-Yihua/auto-scheduling-system/issues/260)

重現步驟：

1. 有一個截止日期是某天的手動任務。
2. 在任務管理頁打開它的編輯表單，按清除截止日期（顯示「無期限」），儲存。
3. 通知是「儲存成功」，重新打開表單，截止日期仍是原本的日期。每次都會發生。

預期：任務沒有截止日期，重新打開表單顯示「無期限」。

根本原因：

- 表單選「無期限」時送 `due_date: null`（`frontend/composables/useTaskForm.ts` 的 `onEdit`）。`PUT /manual-tasks/{task_id}` 用 `model_dump(exclude_none=True)` 取要寫入的欄位，`null` 被當成沒送而丟掉（`backend/routers/manual_task.py` 的 `update_manual_task`）。提示文字（`inference_hint`，給 AI 推斷時參考的文字）清空時也送 `null`，同樣存不進去。
- 判斷要不要改回未排程時，送 `None` 的欄位一律不算改了（`backend/services/scheduled_edit.py` 的 `_field_changed`）。編輯表單上方的提示也特別把清空截止日期排除在外（`useTaskForm.ts` 的 `scheduleFieldsChanged`）。這兩處照 [issue-242-edit-scheduled](issue-242-edit-scheduled.md) 的需求 7 與「不做」寫成，那份規格把清空留給 #260。

其他現況：

- 沒有截止日期的階段不參與階段之間的截止日限制（`validate_stage_due_dates`），所以清空主任務或子任務的截止日期不會違反限制。
- 排程頁用的 `PATCH /schedule/tasks/fields` 也用 `exclude_none` 丟掉 `null`，但前端呼叫它的兩個地方都只送有值的欄位，使用者不會在排程頁遇到這個 bug。排程頁的清除由 #201 處理。
- 今日卡片的「修改」打開的是同一個編輯表單（`TaskEditModal`，共用 `useTaskForm`），所以修正一起套用到今日卡片。
- 一般任務和子任務建立時，所需時長、優先序一定會被填上（使用者填或 AI 推斷），編輯表單打開時都有值。
- 描述清空時表單送空字串，現在就能清空。回應格式的描述一定是字串，所以描述不能存成 `null`。
- 主任務不能有所需時長、優先序、提示文字、狀態；`PUT` 帶這幾個欄位而且有值時回 400，值是 `null` 時現在被當成沒送、回 200。

## 需求

### 清空截止日期

1. 使用者在編輯表單把手動任務（一般任務、主任務、子任務）的截止日期改成「無期限」並儲存後，任務沒有截止日期。
2. 任務已排入行事曆、還沒完成時，清空截止日期算「改了截止日期」，照 #242 的規則改回未排程；子任務的話，後面已排程、還沒完成的階段一起改回未排程。
3. 任務原本就沒有截止日期時，再送「無期限」不算改了。
4. 已排入行事曆、還沒完成的任務，使用者在表單清空截止日期時，表單上方出現「儲存後會從 Google 日曆移除這個任務的時段…任務回到排程清單。」的提示；改回原本的日期時提示消失。

### 其他欄位

5. 使用者清空提示文字並儲存後，任務沒有提示文字。
6. 這次請求沒有帶的欄位，保留原本的值。
7. `PUT` 對標題、描述、狀態送 `null` 時回 422，整筆不寫入。描述照現在的方式，送空字串可以清空。
8. 所需時長、優先序送 `null` 時，照現在的方式保留原本的值。
9. 主任務收到所需時長、優先序、提示文字的 `null` 時，照現在的方式當成沒送，回 200。

## 不做

- 編輯時把所需時長、優先序留空交給 AI 重新推斷：是 #260 的第 2 個 PR。這個 PR 先維持需求 8 的現狀，讓第 1 個 PR 可以單獨合併。
- `PATCH /schedule/tasks/fields` 的清除（包括外部項目改回平台的截止日期）：由 #201 處理，沿用這次「只看有送的欄位」的做法。今日卡片的外部項目表單清空截止日期時，仍不顯示提示、不改回未排程。
- 把 `PUT /manual-tasks/{task_id}` 改名成 `PATCH`：它實際上已經只改有送的欄位，改名會動到 API 與前端，使用者感覺不到差別。

## 驗收條件

### 清空截止日期會存下來

| # | 需求 | 條件 |
|---|---|---|
| AC1 | 1 | 截止日期是某天的手動任務（一般任務、主任務、子任務），在任務管理頁的編輯表單按清除截止日期（顯示「無期限」）後儲存：通知是「儲存成功」，任務的截止日期（`due_date`）是 `null`，重新打開表單顯示「無期限」；其他階段的截止日期不變 |
| AC2 | 6 | 編輯時沒有改截止日期，只改標題後儲存：截止日期不變；`PUT` 只送標題時，截止日期、所需時長、優先序、提示文字都不變 |

### 已排程的任務清空截止日期會改回未排程

| # | 需求 | 條件 |
|---|---|---|
| AC3 | 2 | 已排入行事曆、狀態 To Do、截止日期是某天的一般任務，清空截止日期後儲存：`released`（這個任務改回未排程）是 true，Google 事件被刪除，事件編號與排程時段是 `null`，截止日期是 `null` |
| AC4 | 2 | 已排入行事曆的子任務清空截止日期後儲存：它和後面已排程、還沒完成的階段都改回未排程，`released_stages`（一起改回未排程的後面階段）列出後面的階段 |
| AC5 | 3 | 已排入行事曆、本來就沒有截止日期的任務，送 `due_date: null` 並只改描述：`released` 是 false，不呼叫 Google，事件編號不變 |
| AC6 | 4 | 打開已排入行事曆、狀態 To Do、截止日期是某天的任務的編輯表單，按清除截止日期：表單上方出現「…任務回到排程清單。」的提示；重新選回原本的日期，提示消失 |

### 其他欄位

| # | 需求 | 條件 |
|---|---|---|
| AC7 | 5 | 有提示文字的一般任務，清空提示文字後儲存：提示文字是 `null` |

### 技術保證

| # | 需求 | 條件 |
|---|---|---|
| AC8 | 7 | `PUT` 送 `title: null`、`description: null` 或 `status: null`：回 422，任務的所有欄位不變，不呼叫 Google；描述送空字串時回 200，描述是空字串 |
| AC9 | 9 | 主任務 `PUT` 送 `inference_hint: null`、`priority: null` 或 `duration: null`（各自一次，另帶新標題）：回 200，標題更新，主任務的其他欄位不變 |

### 回歸保證

| # | 既有行為 | 保護它的測試 |
|---|---|---|
| R1 | 所需時長、優先序送 `null` 時保留原本的值，已排程的任務不改回未排程 | 要補測試，見測試對應 |
| R2 | 截止日期改成另一個日期時，已排程的任務改回未排程 | `backend/tests/integration/test_manual_task_api.py` 的 `test_issue_242_edit_scheduled_ac1_each_schedule_field_unschedules_the_task` |
| R3 | `PATCH /schedule/tasks/fields` 沒帶的欄位保留原值；外部項目的截止日期設成和平台相同時間點不算改了 | `backend/tests/integration/test_schedule_api.py` 的 `test_issue_242_edit_scheduled_ac1_fields_on_a_scheduled_*`、`test_issue_242_edit_scheduled_ac2_fields_with_the_platform_due_date_do_not_count_as_a_change` |
| R4 | 今日卡片的外部項目表單清空截止日期時，不顯示提示 | `frontend/tests/components/TodayTasks.test.ts` 的 issue-242-edit-scheduled AC17 外部項目表單測試，不改 |

## 實作計畫

- `PUT /manual-tasks/{task_id}` 改成只取請求裡有帶的欄位（Pydantic 的 `exclude_unset`），帶了 `null` 的欄位寫成 `null`。這是常見的部分更新做法（JSON Merge Patch，RFC 7396：`null` 代表移除，沒帶代表不改）。
  - 標題、描述、狀態送 `null` 在 `ManualTaskUpdate` 驗證時回 422。
  - 所需時長、優先序是 `null` 的，在階段檢查與判斷改回未排程之前，就從這次的修改內容拿掉（需求 8）；只在寫入時拿掉的話，判斷會把它當成改了。第 2 個 PR 會改成交給 AI 推斷。
  - 主任務：主任務不能有的欄位（所需時長、優先序、提示文字）值是 `null` 的；狀態的 `null` 照需求 7 回 422，同樣在檢查之前拿掉（需求 9）；有值的照現在的規則回 400。
- `scheduled_edit.py` 判斷欄位有沒有改時，改成看 `changes` 有沒有這個欄位：有帶而且是 `None`、原本有值，算改了；原本也是 `None`，不算。`PATCH /schedule/tasks/fields` 仍用 `exclude_none`，`changes` 不會出現 `None`，行為不變。
- 前端 `useTaskForm.ts` 的 `scheduleFieldsChanged`：截止日期從有值改成「無期限」算改了。送出的內容不用改（已經送 `null`）。
- 舊規格與既有測試：
  - [issue-242-edit-scheduled](issue-242-edit-scheduled.md) 的狀態改成「部分被 [issue-260-clear-due-date](issue-260-clear-due-date.md) 取代（AC17）」：AC17 的「清空截止日期時不顯示」（手動任務表單）被這份的 AC6 取代。那份需求 7 的「送 `null` 的欄位不算改了」也由這份的需求 2、3 改寫，它的 AC2 條文在修正後仍成立。
  - `test_issue_242_edit_scheduled_ac2_changes_that_do_not_count_keep_the_task_scheduled` 的 `null-due-date` 案例，任務原本就沒有截止日期，修正後照樣通過，不改測試資料；docstring 加上這份的 AC5。
  - `frontend/tests/components/TaskEditModal.test.ts` 的 issue-242-edit-scheduled AC17 拿掉「清空截止日期時沒有提示」那段，改由這份的 AC6 測試。
- 文件：`docs/api.md` 的 `PUT /manual-tasks/{task_id}` 改寫 `null` 的處理：截止日期、提示文字送 `null` 會清空；標題、描述、狀態送 `null` 回 422；所需時長、優先序送 `null` 保留原值；主任務送主任務不能有的欄位的 `null` 當成沒送。

## 測試對應

| AC / R | 測試位置 | 情境 | 預期 |
|---|---|---|---|
| AC1（重現 bug） | `backend/tests/integration/test_manual_task_api.py` | 截止日期是某天的一般任務，`PUT` 送表單會送的完整內容、`due_date: null`，再 `GET` | 回 200；`GET` 回的 `due_date` 是 `null`；其他欄位是送出的值 |
| AC1 | `test_manual_task_api.py` | 有 2 個階段、各有截止日期的主任務：`PUT` 主任務 `due_date: null`；另一個案例 `PUT` 階段 2 `due_date: null` | 都回 200；被清空的那個 `due_date` 是 `null`；其他階段與主任務的截止日期不變 |
| AC1 | `frontend/tests/composables/useTaskForm.test.ts` | 既有測試：`onEdit` 選「無期限」送 `due_date: null`；`startEditTask` 打開 `due_date` 是 `null` 的任務 | 不改、不重寫 |
| AC2 | `test_manual_task_api.py` | 有截止日期、所需時長、優先序、提示文字的一般任務，`PUT` 只送 `title` | 回 200；標題更新；截止日期、所需時長、優先序、提示文字都和原本相同 |
| AC3 | `test_manual_task_api.py` | 已排程、To Do、有截止日期的一般任務，`PUT` 送 `due_date: null` | `released` 是 true；mock Google 收到刪除這個事件；`due_date`、事件編號、排程時段都是 `null` |
| AC4 | `test_manual_task_api.py` | 3 個階段都已排程、To Do、有截止日期，`PUT` 階段 2 `due_date: null` | 階段 2、3 的事件刪除、事件編號是 `null`；`released_stages` 是階段 3；階段 1 不變 |
| AC5 | `test_manual_task_api.py` | 既有的 issue-242 AC2 `null-due-date` 案例：已排程、沒有截止日期的任務，送 `due_date: null`、新的描述 | `released` 是 false；沒有呼叫 Google；事件編號不變（只在 docstring 加上這份的 AC5） |
| AC6 | `frontend/tests/components/TaskEditModal.test.ts` | 打開已排程、To Do、有截止日期的任務；清除截止日期；選回原本的日期 | 清除後出現 `reschedule-note`，含「…任務回到排程清單。」；選回原日期後消失 |
| AC7 | `test_manual_task_api.py` | 有提示文字的一般任務，`PUT` 送 `inference_hint: null` | 回 200；`inference_hint` 是 `null` |
| AC8 | `test_manual_task_api.py` | 已排程的一般任務，各自送 `title: null`、`description: null`、`status: null` | 都回 422；任務文件和送出前完全相同；沒有呼叫 Google |
| AC8 | `test_manual_task_api.py` | 一般任務送 `description: ""` | 回 200；描述是空字串 |
| AC9 | `test_manual_task_api.py` | 主任務各自送 `inference_hint: null`、`priority: null`、`duration: null`，都另帶新標題 | 都回 200；標題更新；主任務文件的其他欄位不變 |
| R1 | `test_manual_task_api.py` | 已排程、時長 60、優先序 High 的一般任務，`PUT` 送 `duration: null`、`priority: null` 和新的描述 | 回 200；`released` 是 false；時長仍是 60、優先序仍是 High；描述更新；沒有呼叫 Google |
| R1 | `test_manual_task_api.py` | 已排程的階段 2（階段 1 優先序 High、階段 2 Medium），`PUT` 階段 2 送 `priority: null` 和新的描述 | 回 200；沒有因為優先序檢查回 400；`released` 是 false；優先序仍是 Medium |
