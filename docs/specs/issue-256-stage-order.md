# 前面的階段改回未排程時，後面已排程的階段一起改回未排程

- issue：[#256](https://github.com/Chen-Yihua/auto-scheduling-system/issues/256)
- 狀態：部分被 [修改已排程的任務後，Google 日曆與排程跟著更新](issue-242-edit-scheduled.md) 取代（AC5、AC8 裡「取消完成的階段還有事件編號」的情況、AC21 裡完成按鈕與修改任務的通知、R6）
- 等級：高風險（要刪 Google 日曆事件、清事件編號，屬於和外部系統同步的一致性）
- 規格審查：有
- PR：#259

## 簡短說明

在已排程的階段前面插入新階段，或把前面的階段取消完成時，後面已排程、還沒完成的階段一起改回未排程；排程時跳過已完成的階段，讓還沒完成的階段一律照階段順序排，避免排出來的階段順序反過來。

## 背景

issue：#256。

**重現步驟**：

1. 主任務的階段 1、2 已確認排程，排進 Google 日曆。
2. 在任務管理頁的階段 1 前面插入新階段；或者，階段 1 已完成（未排程）、階段 2 已排程時，把階段 1 取消完成。
3. 產生排程建議並確認。

**實際**：插入的新階段（或取消完成的階段）是未排程，後面的階段仍保留原本的 Google 事件。產生排程建議時，前面的階段可能被排在後面階段的時段之後，使用者照日曆做事會先做到後面的階段，畫面上沒有提示。

**預期**：前面的階段變成未排程時，後面已排程、還沒完成的階段一起改回未排程（刪 Google 事件、清事件編號與排程時段），之後一起重新排程。

**根本原因**：只有「重新排程」（`POST /schedule/tasks/reschedule`、`POST /schedule/removed-events/resolve`）會讓後面的階段一起改回未排程（`_release_later_stages`，`backend/routers/schedule.py`）。下面三個入口只寫資料庫，不動後面階段的事件：

- 插入階段：`POST /manual-tasks/{task_id}/subtasks`（`add_subtask`，`backend/routers/manual_task.py`）。
- 完成按鈕：`PATCH /schedule/tasks/done`（`set_done`，`backend/crud/schedulable_items.py`）。
- 修改任務：`PUT /manual-tasks/{task_id}`（`update_manual_task`，`backend/routers/manual_task.py`）。

產生排程建議時，一個階段只受「前一個」階段限制：前一個階段已排程時，用它在 Google 上的結束時間；前一個階段已完成時不受限制（`build_schedule_suggestion`、`earliest_start`，`backend/services/scheduler.py`）。所以前一個階段已完成、更前面還有沒完成的階段時，這個階段可能被排在更前面的階段之前。推算期限、確認排程寫入失敗時跳過後面的階段、#238 的局部重排，也都只看前一個（或下一個）階段，已完成就不受限制。

**現有操作 Google 日曆的做法**：

- 刪除任務、重新排程都是先刪 Google 事件，成功後才寫資料庫；Google 失敗時資料庫不動，使用者再操作一次，已不存在的事件當作刪除成功（`delete_calendar_events`）。
- 刪除每個事件時，遇到 Google 暫時失敗（5xx、短時間限流、連不上）會自動再送，最多送 3 次（逾時不再送），仍然失敗才回錯誤（`backend/services/google/calendar_client.py`）。

**排程鎖**：同一個使用者的產生建議與確認排程共用一把鎖，同一時間只有一個在進行；拿不到鎖時回 409 `REQUEST_IN_PROGRESS`（`_schedule_lock`，`backend/routers/schedule.py`）。確認排程寫回事件編號時，只檢查任務原本沒有編號。

**相關 issue**：#242 處理「修改已排程的任務本身」與「已排程的任務改成完成」，也會改 `update_manual_task` 與 `set_done`。#242 和 #256 原文的必要條件都寫「先儲存、成功後才刪 Google 事件」；這份規格依開發者的決定改成先刪 Google 事件，失敗時整個操作不生效（需求 4～7）。#242 之後要沿用這個順序。

## 需求

### 前面的階段變成未排程時，後面的階段一起改回未排程

1. 符合下面任一種時，系統讓這個階段後面已排程、還沒完成的階段一起改回未排程：刪掉它們的 Google 事件，清掉事件編號與排程時段。
   - 使用者插入新階段，新階段的狀態不是已完成。
   - 使用者用完成按鈕或修改任務，把階段從已完成改成未完成，而且這個階段沒有事件編號。
2. 後面的階段如果是未排程或已完成，系統不會動它們。
3. 下面幾種情況，系統不動其他階段，也不呼叫 Google：
   - 插入位置或取消完成的階段後面，沒有已排程、還沒完成的階段。
   - 插入的新階段一開始就是已完成。
   - 取消完成的階段還有事件編號。

### 失敗時整個操作不生效

4. 系統照順序處理：
   1. 先檢查操作合不合法，包括截止日與優先序的階段限制。
   2. 刪掉後面階段的 Google 事件。
   3. 最後把「插入或取消完成」和「清掉後面階段的事件編號」寫進資料庫，兩者一起成功或一起不寫入。
5. 檢查不通過時，系統回原本的錯誤，不呼叫 Google，什麼都不改。
6. 刪除 Google 事件失敗（自動重試後仍失敗）時，系統回 Google 的錯誤，不寫入資料庫：
   - 插入的階段不存在，取消完成的階段還是已完成，後面的階段都保留事件編號。
   - 已經刪掉的事件不復原。
   - 使用者再操作一次時，已經不存在的事件當作刪除成功。
7. Google 事件刪掉後，寫入資料庫失敗時，系統回錯誤，資料庫不變。這些階段的 Google 事件已經不在了，下次使用者打開「處理已刪除的事件」時，它們會列在裡面。
8. 寫入資料庫前，系統再讀一次後面的階段，照順序比對刪除前讀到的，符合就停：
   1. 某個要清的階段已經沒有事件編號（例如同時有人按了重新排程）、已經被刪除，或已經被標成完成：不寫這個階段，繼續比對下一個階段。
   2. 某個要清的階段的事件編號換成另一個，或多出新的已排程、還沒完成的後面階段：回 409 `REQUEST_IN_PROGRESS`，訊息是「階段的排程剛被其他操作變更，請重新整理後再試」，什麼都不寫入。
   3. 都沒有差異：照需求 4 寫入。
9. 插入的位置或取消完成的階段之後，有還沒完成的階段（不論有沒有排程）時，系統要拿到產生建議、確認排程共用的排程鎖才處理：
   - 同一個使用者正在產生建議或確認排程時，系統回 409 `REQUEST_IN_PROGRESS`，訊息是現有的「排程正在產生或寫入中，請稍後再試」，什麼都不改。
   - 帶同一個 Idempotency-Key（防止重送的編號）、同時送出兩個要拿鎖的插入時，第二個拿不到鎖也回 409 `REQUEST_IN_PROGRESS`；第一個照常處理。之後再用同一個 key 送一次，回第一次的結果。
   - 之後的階段都已完成、插在最後，或屬於需求 3 的後兩種情況（插入的新階段是已完成、取消完成的階段還有事件編號）時，不拿鎖：這些情況不會讓順序反過來。

### 排程跳過已完成的階段

10. 排程時，系統跳過已完成的階段（不論它在不在日曆上），把「前面最近一個還沒完成的階段」當作前一個階段。下面每一條規則都照這個定義：
    - 開始時間不早於前一個階段的結束時間加緩衝；前一個階段已排程時，用它在 Google 上的結束時間。那個事件在 Google 上已經不存在時，不受先後限制（照舊，不再往前找）。
    - 前一個階段排不進去時，這個階段也不排，原因是「前一個階段還沒排入」。
    - 確認排程寫入 Google 時，前一個階段寫入失敗，這個階段也不寫入。
    - #238 的局部重排判斷要不要重排、能不能放回原時段時，用的前一個階段。
11. 沒有截止日的階段，用「後面最近一個還沒完成的階段」推算期限（它的期限減去它的時長）。
12. 前面的階段都已完成時，這個階段不受先後限制。
13. 系統不排已完成的階段，也不改它的狀態或刪它的 Google 事件。

### 使用者看得到的提示

14. 插入階段的表單裡，選的位置後面有已排程、還沒完成的階段時，表單上方顯示「後面已排程的階段會改回未排程」。換成後面沒有這類階段的位置時，提示消失。
15. 操作成功、而且有後面的階段改回未排程時，畫面跳出通知：「後面的階段已改回未排程，請重新產生排程建議」，並列出每個階段的編號與標題。
16. 操作成功、而且有後面的階段改回未排程時，畫面重新載入任務清單與首頁日曆，改回未排程的階段顯示成未排程，日曆上不再顯示它們的舊事件。

## 不做

- 後面已完成的階段不改回未完成：完成狀態由使用者決定；排程跳過已完成的階段（需求 10）之後，它們不會讓順序反過來。
- 不處理取消完成的階段本身還留著舊 Google 事件的情況：這個階段算已排程，它的舊事件怎麼處理屬於 #242。
- 不做 #242 的「記在項目上、使用者看過才清掉」通知：使用者操作時就在畫面上，即時通知收得到。#242 完成後，再決定要不要改成一致的做法。
- 請求失敗後，系統不自動再送一次整個操作，由使用者再操作一次（刪除每個事件時既有的自動重試照舊）。
- 帶相同 Idempotency-Key 依序重送插入請求時，回第一次的結果，`released_stages` 是空陣列，不重新列出改回未排程的階段：第一次的回應沒有存下這份清單。
- 外部平台項目不處理：外部平台項目沒有階段。

## 驗收條件

### 前面的階段變成未排程時，後面的階段一起改回未排程

| # | 需求 | 條件 |
|---|---|---|
| AC1 | 1 | 主任務的階段 1、2 已排程：在階段 1 前面插入狀態是 To Do 的新階段，回應成功。原本的階段 1、2（現在是階段 2、3）的 Google 事件刪除，事件編號與排程時段清掉。回應列出這兩個階段。之後產生排程建議並確認，新階段排在它們之前 |
| AC2 | 1 | 階段 1 已完成、沒有事件編號，階段 2 已排程：用完成按鈕（`PATCH /schedule/tasks/done`）把階段 1 改成未完成，回應成功。階段 2 的 Google 事件刪除，事件編號與排程時段清掉，回應列出階段 2 |
| AC3 | 1 | 同 AC2 的資料：改用修改任務（`PUT /manual-tasks/{id}`）把階段 1 的狀態改成 To Do 或 In Progress，結果和 AC2 相同 |
| AC4 | 2 | 插入位置後面有：已排程未完成的階段、已排程已完成的階段、未排程的階段。只有已排程未完成的階段改回未排程，其他兩個的狀態、事件編號、排程時段都不變 |
| AC5 | 3 | 下面每種情況都回成功，不呼叫 Google，其他階段的事件編號與排程時段不變，回應的 `released_stages`（改回未排程的階段清單）是空的：新階段插在最後；插入的新階段狀態是已完成；取消完成的階段還有事件編號；取消完成的階段後面只有未排程或已完成的階段 |

### 失敗時整個操作不生效

| # | 需求 | 條件 |
|---|---|---|
| AC6 | 4、5 | 在已排程的階段前面插入新階段，或用修改任務取消完成，但截止日或優先序不符合階段的限制：回 400，不呼叫 Google，沒有新增階段，取消完成的階段還是已完成，後面的階段保留事件編號 |
| AC7 | 4、6 | 在已排程的階段前面插入新階段或取消完成，刪除 Google 事件時 Google 回授權失效，或自動重試後仍暫時失敗：回對應的錯誤（`REAUTH_REQUIRED` 409，或 502／503／504），沒有新增階段，取消完成的階段還是已完成，後面的階段都保留事件編號。Google 恢復後，用同一個 Idempotency-Key 再插入一次，成功，而且只新增一個階段 |
| AC8 | 9 | 同一個使用者正在產生建議或確認排程時，在之後還有未完成階段的位置插入新階段，或取消完成之後還有未完成階段的階段（不論那些階段有沒有排程）：回 409 `REQUEST_IN_PROGRESS`，不呼叫 Google，什麼都不改。插在最後，或之後的階段都已完成時，照常成功。帶同一個 Idempotency-Key 同時送出兩個這類插入：只多一個階段，第二個回 409 `REQUEST_IN_PROGRESS`，之後用同一個 key 再送，回第一次的結果 |

### 技術保證

| # | 需求 | 條件 |
|---|---|---|
| AC9 | 4、7 | Google 事件刪掉之後，寫入資料庫失敗（例如在交易裡重新檢查時，前一個階段已被別的請求改成不合法）：回 400 與原本的訊息；插入或取消完成沒有寫入，後面的階段都保留事件編號，不會只清掉一部分；之後 `GET /schedule/removed-events` 會列出這些階段 |
| AC10 | 8 | Google 事件刪掉之後、寫入資料庫之前，後面某個階段的事件編號已被清掉、階段已被刪除，或已被標成完成：回成功；其他階段照常改回未排程；被標成完成的那個階段維持已完成，事件編號與排程時段不變 |
| AC11 | 8 | Google 事件刪掉之後、寫入資料庫之前，後面某個階段的事件編號換成另一個，或多出新的已排程、還沒完成的後面階段：回 409 `REQUEST_IN_PROGRESS`，訊息是「階段的排程剛被其他操作變更，請重新整理後再試」；什麼都不寫入 |

### 排程時，還沒完成的階段一律照階段順序排

| # | 需求 | 條件 |
|---|---|---|
| AC12 | 10 | 階段 1 未完成、未排程，階段 2 已完成，階段 3 未完成、未排程：產生排程建議，階段 3 的開始時間不早於階段 1 的結束時間加緩衝。階段 2 已完成、但日曆上還有未來的事件時，結果相同，階段 3 不用等那個事件結束 |
| AC13 | 10 | 同 AC12 的資料，階段 1 排不進去：階段 3 也列在「無法排入」，原因是「前一個階段還沒排入」。局部重排時，固定的階段 3 也一樣 |
| AC14 | 10 | 階段 1 已排程、未完成，階段 2 已完成，階段 3 未排程：階段 3 排在階段 1 在 Google 上的事件結束加緩衝之後 |
| AC15 | 10 | 確認排程時，階段 1 寫入 Google 失敗，階段 2 已完成，階段 3 也在這次建議裡：階段 3 不寫入，原因是「前一個階段寫入失敗」 |
| AC16 | 10 | 局部重排：階段 2 已完成，重排的階段 1 新時段結束加緩衝晚於固定的階段 3 的開始時間，階段 3 改成重排；階段 1 已排程、在 Google 上被延後而壓到階段 3 時，階段 3 列為要重排；階段 1 第一次放不下、最後排進去時，沒用到階段 3 的時段，階段 3 回到原時段 |
| AC17 | 11 | 階段 1 沒有截止日、未完成，階段 2 已完成，階段 3 有截止日：階段 1 的期限是階段 3 的截止日減去階段 3 的時長 |
| AC18 | 12、13 | 階段 1、2 都已完成，階段 3 未完成：階段 3 不受先後限制。建議裡沒有階段 1、2，它們的狀態與 Google 事件不變 |
| AC19 | 1、10 | 階段 1 已完成、未排程，階段 2 已完成，階段 3 已排程：把階段 1 取消完成，階段 3 改回未排程；之後產生建議並確認，階段 3 排在階段 1 之後 |

### 使用者看得到的提示

| # | 需求 | 條件 |
|---|---|---|
| AC20 | 14 | 在任務管理頁打開插入階段的表單：選的位置後面有已排程未完成的階段時，表單上方顯示「後面已排程的階段會改回未排程」；選最後的位置，或後面的階段都是未排程或已完成時，不顯示 |
| AC21 | 15 | 插入、完成按鈕、修改任務成功，而且回應的 `released_stages` 有階段時，畫面跳出「後面的階段已改回未排程，請重新產生排程建議」，並列出每個階段的編號與標題；`released_stages` 是空的時不跳 |
| AC22 | 16 | 插入、完成按鈕、修改任務成功，而且回應的 `released_stages` 有階段時，任務清單與首頁日曆重新載入，改回未排程的階段顯示「未排程」；`released_stages` 是空的時，完成按鈕不重新載入 |

### 回歸保證

| # | 既有行為 | 保護它的測試 |
|---|---|---|
| R1 | 插入階段的既有行為不變：一般任務插入第 1 個階段會變成主任務；插入位置不合法時回 400；帶相同 Idempotency-Key 重送時回第一次的結果 | `backend/tests/integration/test_manual_task_api.py` 的 `test_ac10_ac12_add_subtask_to_plain_task_converts_it`、`test_ac11_ac14_add_subtask_errors_return_400`、`test_ac40_add_subtask_retry_with_same_idempotency_key_returns_first_result`；`backend/tests/unit/test_manual_task_crud.py` 的 `test_ac10_inserting_shifts_later_stages_by_one`。`backend/tests/unit/test_manual_task_router.py` 的 `test_stage_transactions_ac20_same_key_sent_twice_at_the_same_time_adds_one_stage` 改成插在最後（不拿鎖），驗證要求不變；插入位置之後有未完成階段的情況改照 AC8 |
| R2 | 完成按鈕標記與取消完成的既有行為不變，包括外部平台項目 | `backend/tests/integration/test_schedule_api.py` 的 `test_update_schedule_task_done_success`、`test_fields_and_done_existing_external_item_still_updates`；`frontend/tests/composables/useSchedulableTasks.test.ts` 的 toggleDone 測試 |
| R3 | 重新排程與處理已刪除的事件，讓後面的階段一起改回未排程的行為不變 | `backend/tests/integration/test_schedule_api.py` 的 `test_reschedule_tasks_returns_succeeded_and_failed`、`test_issue42_removed_events_returns_items_with_later_stages`；`backend/tests/integration/test_schedule_scenario.py` 的 `test_issue42_ac29_rescheduled_previous_stage_and_later_stage_are_scheduled_in_order` |
| R4 | 修改任務（`PUT`）的既有行為不變：成功時回更新後的任務；不存在或不屬於自己回 404；不能用它改 `parent_id`、`stage`、`is_parent`；違反階段限制回 400 | `backend/tests/integration/test_manual_task_api.py` 的 `test_update_manual_task_success`、`test_update_manual_task_not_found`、`test_ac38_put_ignores_parent_id_stage_and_is_parent` |
| R5 | 沒有已完成階段夾在中間時，階段任務的排程規則不變（先後順序、前一個排不進、已排程用事件時間、推算期限、確認時前一個寫入失敗、局部重排） | `backend/tests/unit/test_scheduler.py` 的 staged-tasks AC21～AC26 與 issue-238-replan-algorithm 的測試，包括 `test_ac24_previous_stage_event_no_longer_exists_puts_no_constraint_and_is_not_rescheduled`（前一個階段的事件已不存在時不受限制）；`backend/tests/unit/test_google_calendar_service.py` 的前一個階段失敗測試。staged-tasks AC23 的測試（前一個階段已完成時不受限制）要改成：前面的階段都已完成時不受限制；更前面還有沒完成的階段時，照 AC12 |
| R6 | 今日卡片修改已排程的任務後，照舊先儲存、再呼叫重新排程 | 手動任務：`frontend/tests/composables/useTaskForm.test.ts` 的 AC27、AC28、AC30、AC31（今日卡片先 PUT 再重新排程、只跳一個通知）與 `onEdit 會 PUT 任務並刷新列表`；外部平台項目：`frontend/tests/components/TodayTasks.test.ts` 的 `AC29`、`AC31`、`AC32b`、`AC30` |

## 實作計畫

- **後端，共用的處理**：把「找出後面已排程、還沒完成的階段」（`_later_scheduled_stages`）抽成三個入口都能用的函式。三個入口照同一個順序處理：
  1. 在交易外先做完所有檢查（截止日、優先序與其他階段限制）。插入階段的優先序檢查要在 Gemini 推斷之後、刪 Google 之前先做一次，不能只在交易裡做。
  2. 照需求 9 拿排程鎖（`_schedule_lock`）。拿到鎖之後才算出要改回未排程的階段。需求 8 的差異仍可能因為不拿鎖的操作（重新排程、刪除階段、標記完成、需求 3 的取消完成）而發生，要照需求 8 處理。
  3. 刪 Google 事件。
  4. 在交易裡重新讀取、重新檢查，照需求 8 比對，寫入插入或取消完成，並用「編號還是刪除前讀到的那一個」為條件，清掉每個階段的事件編號與排程時段。
  - 現有的 `clear_calendar_event_id` 沒有接 session，要改成能在交易裡用。
  - 鎖目前在 `backend/routers/schedule.py`，需要時移到兩個 router 都能用的地方。
- **插入階段**：`add_subtask` 的 Gemini 推斷照現在一樣放在交易前。刪 Google 事件放在 Gemini 推斷之後、交易之前，推斷失敗時才不會先刪了事件。
- **完成按鈕**：`set_done` 改成在交易裡讀取與寫入。
- **修改任務**：`update_manual_task` 在交易外先判斷狀態是不是從已完成改成未完成，並先做完檢查。
- **回應格式**：
  - 三個 API 的回應加上 `released_stages`（改回未排程的後面階段，每一項有 `task_id`、`stage`、`title`），預設是空陣列。
  - 插入階段改用另一個繼承 `ManualTaskWithSubtasksOut` 的回應型別，建立任務（`POST /manual-tasks/`）的回應不變。重送時回空陣列。
  - `PUT /manual-tasks/{id}` 改用另一個繼承 `ManualTaskOut` 的回應型別，不影響 `GET`。
  - `PATCH /schedule/tasks/done` 的回應加上這個欄位。
  - 同步改 `frontend/types/`。
- **前端**：
  - 插入表單的提示用已載入的階段資料判斷（AC20）。
  - 三個入口成功、`released_stages` 不是空的時跳通知（AC21），並重新載入任務清單與首頁日曆（AC22，用 `triggerCalendarReload`）。插入階段已經有「已新增階段」的通知，改回未排程的通知另外跳一則，不合併。
- **排程跳過已完成的階段**（`backend/services/scheduler.py`、`backend/routers/schedule.py`）：新增「前面最近一個還沒完成的階段」與「後面最近一個還沒完成的階段」的查詢，取代所有用「階段編號 ± 1」找前後階段、再判斷已完成就不受限制的地方：
  - `earliest_start` 與處理順序（等前一個階段處理完再排）。
  - `_derived_deadlines`（推算期限）。
  - `mark_previous_stage_writes`（確認寫入時標上前一個階段的 id，寫入失敗就跳過）。
  - 「找出受影響的任務」的需求 1.6 判斷；局部重排的固定階段檢查（前一個階段沒排入時跟著不排）、前一個階段排進去後放回原時段的判斷，以及 `_fits_original_slot`。
  - `backend/routers/schedule.py` 的 `_previous_stage_event_ids`（要查 Google 結束時間的前一個階段事件）。
- **規格狀態**：
  - `docs/specs/staged-tasks.md` 的狀態接在現有紀錄後面加上「；部分被 [issue-256-stage-order](issue-256-stage-order.md) 取代（AC21、AC22、AC23、AC24、AC25、AC26）」。這幾條的「前一個階段」改成前面最近一個還沒完成的階段。
  - `docs/specs/stage-transactions.md` 的狀態改成「部分被 [issue-256-stage-order](issue-256-stage-order.md) 取代（AC20 中插入位置之後有未完成階段、要拿排程鎖的情況）」。
  - `docs/specs/issue-238-replan-algorithm.md` 的狀態改成「部分被 [issue-256-stage-order](issue-256-stage-order.md) 取代（AC6、AC12、AC13、AC17）」。這幾條的「前一個階段」改成前面最近一個還沒完成的階段。
- **文件**：更新 `docs/api.md` 三個 endpoint 的回應欄位與新增的錯誤（Google 錯誤、`REQUEST_IN_PROGRESS`）。

**考慮過、沒選的做法**：

- 前端儲存後，另外呼叫重新排程 API（今日卡片的做法）：前端漏呼叫或頁面中途關閉時，順序仍會反過來；而且兩個請求之間 Google 失敗時，操作已經寫入，不符合需求 6。
- 產生排程建議時，偵測到順序反過來，就把後面的階段一起重排：要改排程演算法與確認排程的流程，改動最大。
- 先寫資料庫，Google 失敗再改回去：改回去本身也可能失敗，沒有現成的流程收拾。
- 每個階段各一把鎖：確認排程只拿使用者層級的鎖，擋不住它；要擋就得連確認排程一起改。

## 測試對應

Google 回 503 的情境，mock 要在自動重試的每一次都回 503，並把重試前的等待設成 0。

### AC1：`backend/tests/integration/test_manual_task_api.py`

| 情境 | 預期 |
|---|---|
| 階段 1、2 已排程，在位置 1 插入 To Do 的新階段（重現 bug） | 回 201。Google 刪除呼叫包含原階段 1、2 的事件；兩個階段的 `calendar_event_id`、`scheduled_start`、`scheduled_end` 是 None；`released_stages` 列出它們（階段 2、3） |
| 階段 1、2 已排程，在位置 2 插入 In Progress 的新階段 | 只有原階段 2 改回未排程，階段 1 保留事件編號 |

### AC1：`backend/tests/integration/test_schedule_scenario.py`

| 情境 | 預期 |
|---|---|
| 階段 1、2 確認排程後，在位置 1 插入新階段，再產生建議並確認（重現 bug） | 新階段的開始時間早於原階段 1、2 的開始時間，三個階段依階段順序排入 |

### AC2、AC3：`backend/tests/integration/test_schedule_api.py`、`backend/tests/integration/test_manual_task_api.py`

| 情境 | 預期 |
|---|---|
| 階段 1 已完成、沒有事件編號，階段 2、3 已排程，`PATCH /schedule/tasks/done` 把階段 1 改成未完成（重現 bug） | 回成功；Google 刪除呼叫包含階段 2、3 的事件；兩者事件編號與時段清掉；`released_stages` 列出階段 2、3 |
| 同樣的資料，`PUT /manual-tasks/{id}` 把階段 1 的狀態改成 In Progress（重現 bug） | 結果同上 |

### AC4、AC5：`backend/tests/integration/test_manual_task_api.py`、`backend/tests/integration/test_schedule_api.py`

| 情境 | 預期 |
|---|---|
| 插入位置後面有已排程未完成、已排程已完成、未排程的階段各一個 | 只有已排程未完成的那一個被清掉編號；其他兩個的狀態、編號、時段不變 |
| 新階段插在最後 | 不呼叫 Google；其他階段不變；`released_stages` 是空陣列 |
| 插入狀態是 Done 的新階段 | 同上 |
| 取消完成的階段還有事件編號 | 同上 |
| 取消完成的階段後面只有未排程或已完成的階段 | 同上 |

### AC6、AC7：`backend/tests/integration/test_manual_task_api.py`、`backend/tests/integration/test_schedule_api.py`

| 情境 | 預期 |
|---|---|
| AC6：在已排程的階段前面插入截止日不合法的新階段 | 回 400；Google 沒有被呼叫；階段數不變；後面的階段保留事件編號 |
| AC6：在已排程的階段前面插入優先序高於前一個階段的新階段 | 回 400；Google 沒有被呼叫；階段數不變 |
| AC6：`PUT` 把已完成的階段改成 To Do，同時改出不合法的截止日 | 回 400；Google 沒有被呼叫；階段還是已完成 |
| AC7：插入時 Google 刪除回 401（授權失效） | 回 409 `REAUTH_REQUIRED`；階段數不變；後面的階段保留事件編號 |
| AC7：插入時 Google 刪除一直回 503 | 回 502 `UPSTREAM_ERROR`（Google 暫時失敗）；結果同上 |
| AC7：`PATCH /schedule/tasks/done` 取消完成，Google 刪除一直回 503 | 回 502 `UPSTREAM_ERROR`（Google 暫時失敗）；階段仍是 Done；後面的階段保留事件編號 |
| AC7：`PUT` 取消完成，Google 刪除一直回 503 | 回 502 `UPSTREAM_ERROR`（Google 暫時失敗）；階段仍是 Done；後面的階段保留事件編號 |
| AC7：Google 失敗後恢復，用同一個 Idempotency-Key 再插入 | 回 201；只新增一個階段；後面的階段改回未排程 |

### AC8：`backend/tests/integration/test_manual_task_api.py`、`backend/tests/integration/test_schedule_api.py`

| 情境 | 預期 |
|---|---|
| 排程鎖已被拿走時，在已排程的階段前面插入 | 回 409 `REQUEST_IN_PROGRESS`；Google 沒有被呼叫；階段數不變 |
| 排程鎖已被拿走時，在未排程、未完成的階段前面插入（重現同時確認排程的情況） | 回 409 `REQUEST_IN_PROGRESS`；階段數不變 |
| 排程鎖已被拿走時，`PATCH /schedule/tasks/done`、`PUT` 取消完成之後還有未完成階段的階段 | 都回 409 `REQUEST_IN_PROGRESS`；階段還是已完成 |
| 排程鎖已被拿走時，插在最後 | 回 201，照常新增 |
| 同一個 Idempotency-Key 同時送出兩個在已排程階段前面的插入：第一個拿著鎖時第二個進來 | 第二個回 409 `REQUEST_IN_PROGRESS`；第一個回 201；子任務只多一個；之後用同一個 key 再送，回第一次的結果 |
| 排程鎖已被拿走時，插入狀態是 Done 的新階段（之後還有未完成的階段） | 回 201，照常新增 |
| 排程鎖已被拿走時，取消完成一個還有事件編號的階段（之後還有未完成的階段） | 回成功 |
| 排程鎖已被拿走時，取消完成的階段之後只有已完成的階段 | 回成功 |

### AC9～AC11：`backend/tests/integration/test_manual_task_api.py`

| 情境 | 預期 |
|---|---|
| AC9：Google 刪除成功後，交易裡的重新檢查不通過（在刪除與交易之間把前一個階段的截止日改成不合法） | 回 400 與原本的訊息；階段數不變；後面的階段都保留事件編號；mock Google 回報這些事件不存在時，`GET /schedule/removed-events` 列出這些階段 |
| AC10：Google 刪除成功後、交易前，後面某個階段的事件編號已被清掉 | 回成功；其他階段照常改回未排程；那個階段維持沒有事件編號 |
| AC10：Google 刪除成功後、交易前，後面某個階段被刪除 | 回成功；其他階段照常改回未排程 |
| AC10：Google 刪除成功後、交易前，後面某個階段被標成完成 | 回成功；那個階段維持已完成，事件編號與排程時段不變；其他階段照常改回未排程 |
| AC11：Google 刪除成功後、交易前，後面某個階段的事件編號換成另一個 | 回 409 `REQUEST_IN_PROGRESS`；階段數不變；所有階段的事件編號維持交易前的值 |
| AC11：Google 刪除成功後、交易前，後面多出一個已排程、未完成的階段 | 同上 |

### AC12～AC18：`backend/tests/unit/test_scheduler.py`、`backend/tests/unit/test_google_calendar_service.py`

| 情境 | 預期 |
|---|---|
| AC12：階段 1 未排程、階段 2 已完成、階段 3 未排程，空檔只在階段 1 能排的時段之前與之後各一段（重現 bug） | 階段 3 的開始時間不早於階段 1 結束加緩衝 |
| AC12：同上，階段 3 的排序值比階段 1 前面（同優先序） | 階段 3 仍排在階段 1 之後，不會被列成「無法排入」 |
| AC12：同上，但階段 2 已完成且有未來的事件 | 結果同上；階段 3 的開始時間不受那個事件限制 |
| AC13：同 AC12，階段 1 放不下 | 階段 3 在「無法排入」，原因「前一個階段還沒排入」 |
| AC13（局部重排）：階段 2 已完成，重排的階段 1 放不下 | 固定的階段 3 列在「無法排入」，原因「前一個階段還沒排入」 |
| AC16（局部重排）：階段 2 已完成，階段 1 第一次放不下、空出階段 3 後排進去，但沒用到階段 3 的時段 | 階段 3 回到原時段，沒有標記 |
| AC14：階段 1 已排程（事件結束時間 E）、階段 2 已完成、階段 3 未排程 | 階段 3 的開始時間不早於 E 加緩衝 |
| AC15：階段 1、3 在建議裡，階段 2 已完成，寫入階段 1 失敗 | 階段 3 沒有呼叫建立事件，列在失敗，原因「前一個階段寫入失敗」 |
| AC16：階段 2 已完成，重排的階段 1 新時段壓到固定的階段 3 | 階段 3 改成重排 |
| AC16：階段 2 已完成，已排程的階段 1 在 Google 上被延後，壓到建議裡階段 3 的開始時間 | 階段 3 列為要重排 |
| AC17：階段 1 沒有截止日、階段 2 已完成、階段 3 截止日 D、時長 M | 階段 1 的期限是 D − M |
| AC18：階段 1、2 已完成，階段 3 未完成 | 階段 3 排在最早的空檔；建議裡沒有階段 1、2 |

### AC14：`backend/tests/unit/test_schedule_router.py`

| 情境 | 預期 |
|---|---|
| 階段 1 已排程（ev-1）、階段 2 已完成且有事件（ev-2）、階段 3 未排程，產生建議 | 只向 Google 查 ev-1 的結束時間，不查 ev-2；階段 3 排在 ev-1 結束加緩衝之後 |

### AC19：`backend/tests/integration/test_schedule_scenario.py`

| 情境 | 預期 |
|---|---|
| 階段 1 已完成、未排程，階段 2 已完成，階段 3 已確認排程；把階段 1 取消完成，再產生建議並確認（重現 bug） | 取消完成後階段 3 沒有事件編號；確認後階段 3 的開始時間晚於階段 1 的結束時間 |

### AC20：`frontend/tests/components/TaskEditModal.test.ts`

| 情境 | 預期 |
|---|---|
| 主任務的階段 2 已排程，選位置 1 或 2 | 表單上方顯示「後面已排程的階段會改回未排程」 |
| 選最後的位置 | 不顯示 |
| 後面的階段只有已完成（有事件編號）或未排程的 | 不顯示 |

### AC21、AC22：`frontend/tests/composables/useTaskForm.test.ts`、`frontend/tests/composables/useSchedulableTasks.test.ts`

| 情境 | 預期 |
|---|---|
| AC21：插入成功，回應的 `released_stages` 有兩個階段 | 除了「已新增階段」，另外跳一則通知：「後面的階段已改回未排程，請重新產生排程建議」，列出兩個階段的編號與標題 |
| AC21：修改任務成功，`released_stages` 有一個階段 | 跳同樣的通知 |
| AC21：完成按鈕取消完成成功，`released_stages` 有一個階段 | 跳同樣的通知 |
| AC21：`released_stages` 是空陣列 | 不跳這則通知 |
| AC22：完成按鈕取消完成成功，`released_stages` 有一個階段 | 重新載入任務清單，並呼叫首頁日曆重新載入 |
| AC22：插入、修改任務成功，`released_stages` 有階段 | 呼叫首頁日曆重新載入 |
| AC22：完成按鈕成功，`released_stages` 是空陣列 | 不重新載入任務清單，不呼叫首頁日曆重新載入 |
