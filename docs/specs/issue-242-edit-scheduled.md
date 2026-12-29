# 修改已排程的任務後，Google 日曆與排程跟著更新

- issue：[#242](https://github.com/Chen-Yihua/auto-scheduling-system/issues/242)
- 狀態：部分被 [issue-260-clear-due-date](issue-260-clear-due-date.md) 取代（AC17）
- 等級：高風險（要刪除、修改 Google 日曆事件並清事件編號，屬於和外部系統同步的一致性）
- 規格審查：有
- PR：#261

## 簡短說明

使用者在任務管理頁或今日卡片修改已排程的任務、把它改成完成或取消完成時，系統讓 Google 日曆與排程跟著更新：改了會影響排程的欄位就改回未排程，只改標題就更新日曆上的標題，改成完成就移除還沒開始的時段。

這份規格是 #242 的第 1 個 PR，只處理使用者自己的操作。外部平台同步時截止日期變了、以及頁首的鈴鐺通知，由第 2 個 PR 處理。

## 背景

issue：#242。

**重現步驟**：

1. 有一個所需時長 1 小時的任務，確認排程後排在某天 10:00–11:00。
2. 在任務管理頁把它的所需時長改成 3 小時（或改截止日期、優先序、標題），儲存。

**實際**：儲存成功。Google 日曆上的事件仍是 10:00–11:00、標題不變。任務還有事件編號，算已排程，下次產生排程建議也不會重新排它。畫面上沒有提示。

**預期**：改了時長、截止日期、優先序，或狀態在 To Do 與 In Progress 之間切換時，任務改回未排程；只改標題時，日曆上的標題跟著改；只改描述這類欄位時不變。

**根本原因**：

- 任務管理頁儲存時只呼叫 `PUT /manual-tasks/{task_id}`（`update_manual_task`，`backend/routers/manual_task.py`），它只寫資料庫，不動這個任務的事件編號與 Google 事件。
- 今日卡片是前端在儲存成功後，再另外呼叫 `POST /schedule/tasks/reschedule`（`useTaskForm.ts` 的 `onEdit`、`TodayTasks.vue` 的 `saveExternal`）。不管改了什麼欄位都改回未排程，而且順序是先存資料庫、再刪 Google 事件。
- 完成按鈕 `PATCH /schedule/tasks/done`（`set_done`，`backend/crud/schedulable_items.py`）和表單改成 Done 都不動 Google 事件，所以已完成的任務在日曆上留著還沒開始的時段。

**現有操作 Google 日曆的做法**（#256，`docs/specs/issue-256-stage-order.md` 需求 4～9）：

- 先刪 Google 事件，成功後才寫資料庫；Google 失敗時整個操作不生效，使用者再操作一次，已不存在的事件當作刪除成功。
- 刪除每個事件時，遇到 Google 暫時失敗會自動再送，最多送 3 次。
- 子任務後面的階段要一起改回未排程時，由 `backend/services/stage_release.py` 處理：拿排程鎖、刪 Google 事件、在交易裡比對並清掉事件編號。

**其他現況**：

- Google 事件的標題就是任務自己的標題（子任務也是），不含主任務的標題（`calendar_service.py` 建立事件時用 `task["title"]`）。
- 排程不使用主任務的截止日期；它只用來檢查子任務的截止日期不能晚於它。
- 任務管理頁的表單每次儲存都送出所有欄位，後端要比對存著的值，才知道哪些欄位真的改了。
- `PUT /manual-tasks/{task_id}` 與 `PATCH /schedule/tasks/fields` 把送來的 `null` 當成沒送，所以現在沒辦法把截止日期、時長、優先序清空。今日卡片的外部項目表單只送改過的截止日期。
- 外部項目在今日卡片只能改截止日期與時長（`PATCH /schedule/tasks/fields`）。外部項目的截止日期是使用者自訂的 `due_date`，沒有才用平台的 `platform_due_date`。外部項目的平台回報完成、或使用者標記完成，任一個成立就算已完成（`schedulable_items.py` 的 `_normalize_external`）。
- 排程精靈也用 `PATCH /schedule/tasks/fields` 儲存未排程項目的時長與截止日期。
- `scheduled_start`（排程時段的開始時間）是確認排程時存下的，使用者在 Google 上拖動事件後不會更新；這個欄位上線前排進日曆的任務沒有這個值（`docs/specs/schedule-wizard-empty.md`「不做」）。任務管理頁讀的 `GET /manual-tasks/me` 回應沒有這個欄位。

## 需求

這份規格說的「改回未排程」是：刪掉 Google 事件，清掉事件編號（`calendar_event_id`）與排程時段（`scheduled_start`、`scheduled_end`）。「排程欄位」是：所需時長、截止日期、優先序，以及 To Do 與 In Progress 之間的狀態。

### 儲存時系統做哪件事

1. 使用者修改一個已排程的任務時，系統照順序判斷，符合就停。適用任務管理頁與今日卡片的表單、完成按鈕；手動任務與外部項目都一樣，包括 `PUT /manual-tasks/{task_id}`、`PATCH /schedule/tasks/fields`（不論收到手動任務還是外部項目）、`PATCH /schedule/tasks/done`。
   1. 原本未完成、這次改成完成：照需求 3。
   2. 原本已完成、這次儲存後變成未完成：這個任務改回未排程。
   3. 原本未完成、這次改了排程欄位：這個任務改回未排程。
   4. 標題改了：照需求 5 更新 Google 事件的標題，任務維持已排程。已完成、還留著事件的任務也一樣。
   5. 其他：任務維持已排程，不呼叫 Google。
2. 需求 1.2、1.3 改回未排程的是階段時，它後面已排程、還沒完成的階段一起改回未排程，規則同 #256 需求 1～2。

### 改成完成

3. 改成完成時，照存下來的排程時段開始時間判斷：
   1. `scheduled_start` 晚於現在：改回未排程，任務是已完成。
   2. `scheduled_start` 不晚於現在，或沒有這個值：Google 事件、事件編號與排程時段都不變，任務是已完成；標題也改了時，照需求 5 更新 Google 事件的標題。
4. 改成完成時，後面的階段不受影響。

### 只改標題

5. 更新標題時，系統先儲存，再把 Google 事件的標題改成新標題，時段不變。
6. 更新 Google 事件的標題失敗時（例如授權失效、事件已在 Google 上被刪掉、自動重試後仍失敗），新標題照樣存進任務，任務維持已排程，回應告訴前端標題沒有更新成功。

### 判斷「改了」

7. 送出的值和存著的相同、沒送的欄位、送 `null` 的欄位，都不算改了。
8. 截止日期比較時間點；外部項目比較實際生效的截止日期（有 `due_date` 用它，沒有用 `platform_due_date`）。
9. 外部項目取消完成後，平台仍回報完成時，項目仍是已完成，不算需求 1.2，不呼叫 Google。

### 順序與失敗

10. 需求 1.2、1.3、2、3.1 要刪 Google 事件時，系統照順序處理：
    1. 先檢查修改合不合法，包括截止日與優先序的階段限制。檢查不通過時回原本的錯誤，不呼叫 Google，什麼都不改。
    2. 刪掉後面階段與這個任務的 Google 事件。
    3. 在同一個資料庫交易裡，寫入這次的修改，清掉這個任務與後面階段的事件編號與排程時段，一起成功或一起不寫入。
11. 刪除 Google 事件失敗（自動重試後仍失敗）時，系統回 Google 的錯誤，這次的修改不寫入：任務的欄位、狀態、事件編號都不變。已經刪掉的事件不復原；使用者再操作一次時，已經不存在的事件當作刪除成功。
12. 寫入資料庫前，系統在交易裡再讀一次這個任務，照順序比對刪除前讀到的，符合就停：
    1. 照需求 1 重新判斷，結果和刪除前不同（例如另一個分頁剛把任務改成完成，或剛改了存著的時長）：回 409 `REQUEST_IN_PROGRESS`（請求正在處理中），訊息是「任務剛被其他操作變更，請重新整理後再試」，什麼都不寫入。
    2. 已經沒有事件編號（例如同時有人按了重新排程）：照樣寫入這次的修改。
    3. 換成另一個事件編號：回 409 `REQUEST_IN_PROGRESS`，訊息是重新排程現有的「任務的 Google 日曆事件已經變更，請重新整理後再試」，什麼都不寫入。
    4. 沒有差異：照需求 10 寫入。

    需求 1.4、1.5 沒有刪 Google 事件，交易裡重新判斷的結果不同時，也照 12.1 回 409。
13. 後面階段的比對、刪除後寫入資料庫失敗的處理，照 #256 需求 7～8。
14. 需求 1.2、1.3 改回未排程的是階段，而且它後面有還沒完成的階段（不論有沒有排程）時，系統要拿到產生建議、確認排程共用的排程鎖才處理；拿不到時回 409 `REQUEST_IN_PROGRESS`，訊息是現有的「排程正在產生或寫入中，請稍後再試」，不呼叫 Google，什麼都不改。這份規格的其他情況不拿鎖；#256 的插入與取消完成（沒有事件編號的階段）照 #256 需求 9。

### 畫面

15. 編輯已排程的任務時，表單上方的提示照順序判斷，符合就停：
    1. 原本未完成、狀態改成 Done：`scheduled_start` 晚於現在時，顯示「儲存後會從 Google 日曆移除這個任務的時段」；否則不顯示。
    2. 原本已完成、狀態改成未完成；或原本未完成、改了排程欄位：顯示現有的「儲存後會從 Google 日曆移除這個任務的時段（後面已排程的階段也會一起移除），任務回到排程清單。」
    3. 其他：不顯示。

    「改了」照需求 7、8 判斷。任務管理頁、今日卡片的手動任務表單與外部項目表單都一樣；欄位改回原本的值時，提示消失。
16. 儲存或按完成按鈕成功後，只跳一個通知，照順序判斷，符合就停：
    1. 任務改回未排程：「〈標題〉已改回未排程，請重新產生排程建議」；有後面的階段一起改回未排程時，另外寫「後面的階段也已改回未排程」並列出每個階段的編號與標題。
    2. 改成完成、移除了 Google 事件：「〈標題〉已完成，已從 Google 日曆移除」。
    3. 更新標題失敗：「已儲存，但 Google 日曆上的標題沒有更新成功」（警告）。
    4. 這個任務沒有改回未排程、但後面的階段改回未排程（#256 的取消完成）：標題「儲存成功」，內容寫「後面的階段已改回未排程，請重新產生排程建議」並列出每個階段的編號與標題。表單與完成按鈕都一樣。
    5. 其他：現有的通知（例如「儲存成功」）。
17. 失敗時跳錯誤通知，表單不關閉。Google 授權失效或沒有連接時，通知附「重新連接」按鈕。表單、今日卡片的外部項目表單、完成按鈕都一樣。
18. 任務改回未排程或移除 Google 事件後，任務清單與首頁日曆重新載入。

## 不做

- 外部平台同步時截止日期變了、頁首的鈴鐺通知：由 #242 的第 2 個 PR 處理。這個 PR 的通知先用跳出後幾秒消失的提示（toast），第 2 個 PR 再換成鈴鐺。
- 清空截止日期、時長、優先序：現在的 API 不支援（送 `null` 當成沒送），這次不改，由 #260 處理。表單清空截止日期時不顯示提示，任務維持已排程（需求 7、15）。
- 改主任務的截止日期時，不讓子任務改回未排程：排程不使用主任務的截止日期，改了之後已排好的時段不會變成錯的。
- 改某個階段時，前面的階段維持已排程。前面的階段沒有自己的截止日期時，期限是從後面的階段推算的，所以把後面階段的截止日期提早後，前面階段已排好的時段可能晚於新的期限；這種情況少見，重排時會顯示「排不進」，由使用者自己把前面的階段重新排程。
- 改成完成時，已經開始或已經結束的事件不刪：保留日曆上實際做事的紀錄。
- 改成完成時不向 Google 查事件的實際時間，照存下來的 `scheduled_start` 判斷：使用者在 Google 上拖動過事件時可能判斷錯，但多查一次 Google 會讓完成按鈕變慢、也多一種失敗；沒有這個值的舊資料一律保留事件，不會刪掉做過的紀錄。
- 之前改成完成、還留著事件的舊資料不批次清理，只在使用者取消完成時照需求 1.2 處理。
- 這三個 endpoint 不加限流：和這次要修的問題無關。

## 驗收條件

### 改了排程欄位，任務改回未排程

| # | 需求 | 條件 |
|---|---|---|
| AC1 | 1.3、16、18 | 未完成、已排程的任務，在任務管理頁或今日卡片改了所需時長、截止日期、優先序，或把狀態在 To Do 與 In Progress 之間切換，並儲存（手動任務與外部項目都一樣）：回應成功；Google 事件刪除；欄位已更新，事件編號與排程時段清掉；前端只送一次儲存的請求，不呼叫 `POST /schedule/tasks/reschedule`；通知是「〈標題〉已改回未排程，請重新產生排程建議」；任務清單與首頁日曆重新載入 |
| AC2 | 1.5、7、8 | 已排程的任務只改描述，送出的欄位都和存著的相同，或外部項目把截止日期設成和平台截止日期同一個時間點：任務維持已排程，事件編號與排程時段不變，不呼叫 Google，通知是「儲存成功」 |
| AC3 | 2、16 | 階段 1、2、3 都已排程：改階段 2 的時長並儲存，階段 2、3 改回未排程，階段 1 維持已排程；通知寫「後面的階段也已改回未排程」並列出階段 3 |

### 只改標題，日曆上的標題跟著改

| # | 需求 | 條件 |
|---|---|---|
| AC4 | 1.4、5 | 已排程的任務（未完成，或已完成但還留著事件）只改標題並儲存：Google 事件的標題變成新標題，時段不變；任務的標題已更新，狀態、事件編號與排程時段不變；通知是「儲存成功」 |
| AC5 | 6、16 | 只改標題，但更新 Google 事件的標題時 Google 回授權失效、事件已不存在，或自動重試後仍暫時失敗：回應成功；新標題已存進任務，事件編號與排程時段不變；通知是「已儲存，但 Google 日曆上的標題沒有更新成功」 |
| AC6 | 1 | 未完成的任務同時改標題和所需時長：任務改回未排程，不呼叫更新事件標題 |
| AC7 | 1 | 已完成、還留著事件的任務同時改所需時長和標題：任務維持已完成與已排程，Google 事件的標題變成新標題 |

### 改成完成

| # | 需求 | 條件 |
|---|---|---|
| AC8 | 1.1、3.1、16、18 | 已排程、`scheduled_start` 在未來的任務，在表單把狀態改成 Done 並儲存，或按完成按鈕（手動任務與外部項目都一樣）：Google 事件刪除；任務是已完成，事件編號與排程時段清掉，不出現在待排清單；通知是「〈標題〉已完成，已從 Google 日曆移除」；任務清單與首頁日曆重新載入 |
| AC9 | 3.2 | 已排程、`scheduled_start` 已經過了（事件進行中或已結束）或沒有 `scheduled_start` 的任務改成完成：不刪 Google 事件；任務是已完成，事件編號與排程時段不變；同時改了標題時，Google 事件的標題變成新標題 |
| AC10 | 4 | 階段 1、2 都已排程、`scheduled_start` 都在未來：把階段 1 改成完成，只刪階段 1 的事件；階段 2 的事件、事件編號與排程時段不變 |
| AC11 | 1.1 | `scheduled_start` 在未來的任務，同時改所需時長和改成 Done：任務是已完成，事件刪除，不改回未排程、不在待排清單 |

### 取消完成時還留著事件

| # | 需求 | 條件 |
|---|---|---|
| AC12 | 1.2、2、16、18 | 已完成、還有事件編號的任務，用表單或完成按鈕改成未完成（手動任務與外部項目都一樣）：Google 事件刪除；任務是未完成（表單選的狀態，完成按鈕是 To Do），事件編號與排程時段清掉，出現在待排清單；是階段時，後面已排程、還沒完成的階段也改回未排程並列在通知裡；任務清單與首頁日曆重新載入 |
| AC13 | 9 | 外部項目的平台已回報完成、使用者也標記過完成、還有事件編號：按完成按鈕取消完成，項目仍是已完成，不呼叫 Google，事件編號與排程時段不變 |
| AC25 | 16.4 | 已完成、沒有事件編號的階段，後面有已排程的階段：用表單或完成按鈕改成未完成，成功後只跳一個通知，標題是「儲存成功」，內容是「後面的階段已改回未排程，請重新產生排程建議」並列出每個階段的編號與標題 |

### 失敗時修改不生效

| # | 需求 | 條件 |
|---|---|---|
| AC14 | 10 | 已排程的階段改截止日期，但新的截止日期違反階段限制：回 400，不呼叫 Google，任務的欄位與事件編號都不變 |
| AC15 | 11、17 | 要改回未排程、改成完成（`scheduled_start` 在未來）或取消完成時，刪除 Google 事件回授權失效：回 409 `REAUTH_REQUIRED`（要重新連接 Google）；任務的欄位、狀態、事件編號都不變；錯誤通知附「重新連接」按鈕，表單不關閉。任務管理頁與今日卡片的表單、外部項目表單、完成按鈕都一樣 |
| AC16 | 11、17 | 刪除 Google 事件時 Google 自動重試後仍暫時失敗：回 502 `UPSTREAM_ERROR`（Google 暫時失敗），任務的欄位、狀態、事件編號都不變，錯誤通知沒有「重新連接」按鈕，表單不關閉；Google 恢復後再儲存一次，成功改回未排程 |

### 表單上方的提示

| # | 需求 | 條件 |
|---|---|---|
| AC17 | 15 | 打開未完成、已排程的任務的表單：一開始不顯示提示；改了任一個排程欄位後，顯示「…任務回到排程清單。」；改回原本的值，提示消失；只改標題或描述、或清空截止日期時不顯示。任務管理頁與今日卡片的手動任務表單、外部項目表單都一樣 |
| AC18 | 15 | 未完成、已排程的任務，在表單把狀態改成 Done：`scheduled_start` 在未來時，顯示「儲存後會從 Google 日曆移除這個任務的時段」；已經過了或沒有這個值時不顯示，同時改了時長也一樣不顯示 |
| AC19 | 15 | 打開已完成、還有事件編號的任務，把狀態改成 To Do：顯示「…任務回到排程清單。」 |

### 技術保證

| # | 需求 | 條件 |
|---|---|---|
| AC20 | 12 | Google 事件刪掉之後、寫入資料庫之前，這個任務的事件編號已被清掉：回成功，這次的修改照樣寫入，事件編號維持清掉 |
| AC21 | 12 | Google 事件刪掉之後、寫入資料庫之前，這個任務的事件編號換成另一個：回 409 `REQUEST_IN_PROGRESS`，訊息是「任務的 Google 日曆事件已經變更，請重新整理後再試」；任務的欄位、狀態、事件編號維持交易前的值 |
| AC22 | 10、13 | 階段改回未排程時，Google 事件刪掉之後寫入資料庫失敗（例如交易裡重新檢查時階段限制不通過）：回原本的錯誤；這個任務與後面階段的欄位、事件編號都沒有寫入，不會只清掉一部分 |
| AC23 | 14 | 排程鎖已被拿走時：改已排程階段的時長，或取消完成一個還有事件編號的階段，而它後面有還沒完成的階段：回 409 `REQUEST_IN_PROGRESS`，不呼叫 Google，什麼都不改。後面的階段都已完成，或不是階段時，照常成功 |
| AC24 | 12 | 改時長時，Google 事件刪掉之後、寫入資料庫之前，任務被另一個請求改成完成：回 409 `REQUEST_IN_PROGRESS`，訊息是「任務剛被其他操作變更，請重新整理後再試」；任務維持另一個請求寫入的狀態，這次的時長沒有寫入 |

### 回歸保證

| # | 既有行為 | 保護它的測試 |
|---|---|---|
| R1 | 修改還沒排程的任務，行為不變：不呼叫 Google，通知是「儲存成功」 | `backend/tests/integration/test_manual_task_api.py` 的 `test_update_manual_task_success`；`frontend/tests/composables/useTaskForm.test.ts` 的 `onEdit 會 PUT 任務並刷新列表` |
| R2 | 修改任務（`PUT`）的既有行為不變：不存在或不屬於自己回 404；不能改 `parent_id`、`stage`、`is_parent`；違反階段限制回 400 | `test_manual_task_api.py` 的 `test_update_manual_task_not_found`、`test_ac38_put_ignores_parent_id_stage_and_is_parent` |
| R3 | #256：還沒排程的階段取消完成時，後面已排程的階段一起改回未排程；插入階段的行為不變 | `test_manual_task_api.py`、`backend/tests/integration/test_schedule_api.py` 裡 issue-256-stage-order AC1～AC4、AC6～AC11 的測試，下面三個跟著改：
  - `test_manual_task_api.py` 的 `test_issue_256_stage_order_ac8_uncompleting_before_open_stages_is_rejected_while_the_schedule_lock_is_taken`：`with_event`（取消完成有 `ev-3` 的 s3，這時 s4 已改成 To Do）改成預期 409 `REQUEST_IN_PROGRESS`、s3 仍是已完成、`ev-3` 不刪，對應本規格 AC23；其他斷言不變。
  - `test_manual_task_api.py` 的 `test_issue_256_stage_order_ac5_uncompleting_a_stage_that_still_has_an_event_does_not_release_anything`：刪掉，改由本規格 AC12 的測試涵蓋。
  - `test_schedule_api.py` 的 `test_issue_256_stage_order_ac5_unmarking_done_releases_nothing_when_the_stage_has_an_event_or_nothing_is_scheduled_after`：刪掉，改由本規格 AC12、AC8 的測試涵蓋；「後面沒有已排程的階段」由 `test_issue_256_stage_order_ac5_uncompleting_a_stage_followed_only_by_unscheduled_or_done_stages_releases_nothing` 保護 |
| R4 | 重新排程（`POST /schedule/tasks/reschedule`）與今日卡片的批次重新排程不變 | `test_schedule_api.py` 的 `test_reschedule_tasks_returns_succeeded_and_failed`；`frontend/tests/components/TodayTasks.test.ts` 的 AC35～AC37 |
| R5 | 完成按鈕標記與取消完成沒有事件編號的任務（包括外部項目），行為不變 | `test_schedule_api.py` 的 `test_update_schedule_task_done_success`、`test_fields_and_done_existing_external_item_still_updates`；`frontend/tests/composables/useSchedulableTasks.test.ts` 的 toggleDone 測試 |
| R6 | 今日卡片的外部項目表單只送改過的截止日期，沒改的平台截止日期不會變成使用者自訂的 | `frontend/tests/components/TodayTasks.test.ts` 的 AC30a |
| R7 | 排程精靈用 `PATCH /schedule/tasks/fields` 儲存未排程的項目，行為不變：不呼叫 Google | `test_schedule_api.py` 的 `test_update_schedule_task_fields_success`；`frontend/tests/composables/useScheduleWizard.test.ts` 裡呼叫 `/schedule/tasks/fields` 的測試 |

## 實作計畫

**後端**

- 新增一個共用的判斷函式，照需求 1、3、7～9 回傳這次要做哪件事：改回未排程、改成完成並刪事件、只更新標題，或都不做。三個 endpoint 在交易外先讀任務、呼叫它；交易裡重新讀到的任務再判斷一次，結果不同時照需求 12.1 回 409。
- 要刪事件的情況，擴充 `services/stage_release.py` 的 `run_with_release`：除了後面的階段，也處理這個任務自己的事件。刪除順序是先後面的階段、再自己（和 `_reschedule_item` 相同）；交易裡用「事件編號還是刪除前讀到的那一個」為條件清掉自己的編號與排程時段（需求 12），並寫入這次的修改。排程鎖照需求 14。
- 需求 12.2（編號已被清掉）照樣寫入修改；12.1 用新的訊息常數，12.3 沿用重新排程的 `EVENT_ID_CHANGED_DETAIL`。
- 只更新標題：交易寫入成功後，呼叫新加的 `patch_calendar_event_summary`（`calendar_client.py`，Google Calendar API 的 `events.patch`，只送 `summary`，重試規則同其他呼叫）。失敗不丟錯，回應帶 `calendar_title_updated: false`。
- 回應格式：
  - `PUT /manual-tasks/{task_id}`（`ManualTaskUpdatedOut`）加 `released`（這個任務改回未排程）、`event_removed`（改成完成時移除了事件）、`calendar_title_updated`（更新標題是否成功；沒有更新標題時是 `null`）。
  - `PATCH /schedule/tasks/fields` 回 `{task_id, updated, released, released_stages, calendar_title_updated}`；`PATCH /schedule/tasks/done` 加 `released`、`event_removed`。
  - `released_stages` 沿用 #256 的格式。
- `ManualTaskOut` 加 `scheduled_start`，讓任務管理頁可以判斷需求 15.1。
- `set_done`、`update_scheduling_fields` 改成可以帶 session，在 `run_with_release` 的交易裡寫入。外部項目的清編號沿用 `clear_calendar_event_id_for_composite` 的條件寫入，改成可以帶 session。

**前端**

- `useTaskForm.ts`：拿掉 `editFromToday` 與儲存後呼叫 `rescheduleTasks`；`willReschedule` 改成依需求 15 比較表單的值與打開時的值，任務管理頁與今日卡片共用。錯誤時，授權失效用 `reauthToast`，其他照 `showError`。
- `TodayTasks.vue`：外部項目表單拿掉儲存後的 `rescheduleTasks`，提示依需求 15 只在截止日期或時長改了時顯示。
- `useSchedulableTasks.ts`：`saveTaskFields`、`toggleDone` 依回應跳需求 16 的通知，改回未排程或移除事件時重新載入清單與日曆（`triggerCalendarReload`）；遇到授權失效用 `reauthToast`。
- `utils/rescheduleToasts.ts`：新增需求 16 的通知；`afterSaveRescheduleToast` 不再使用，刪掉。
- `frontend/types/` 同步新的回應欄位與 `scheduled_start`。

**文件**

- `docs/api.md` 更新三個 endpoint 的說明與回應，以及 `GET /manual-tasks/me` 多了 `scheduled_start`。
- 舊規格的狀態：
  - `schedule-wizard-empty.md`：部分被取代（AC27～AC33，包括 AC32a、AC32b）。
  - `issue-256-stage-order.md`：部分被取代（AC5、AC8 裡「取消完成的階段還有事件編號」的情況、AC21 裡完成按鈕與修改任務的通知、R6）。

**考慮過、沒選的做法**

- 沿用前端儲存後再呼叫 `POST /schedule/tasks/reschedule`：順序是先存再刪 Google，和 #256 相反；而且兩次請求中間失敗時，會留下「已儲存、沒改回未排程」的狀態。
- 只更新標題也用「先呼叫 Google、成功才存」：標題失敗不影響排程，開發者決定新標題照樣存，所以標題放在交易之後。
- 改成完成一律刪事件（issue 原本的決定）：會刪掉日曆上已經做過的紀錄，開發者改成只刪還沒開始的。
- 改成完成時向 Google 查事件的實際時間：見「不做」。

## 測試對應

### 後端：`backend/tests/integration/test_manual_task_api.py`

| AC / R | 情境 | 預期 |
|---|---|---|
| AC1（重現 bug） | 已排程、To Do 的任務，`PUT` 把時長從 60 改成 180 | 回 200，`released` 是 true；mock Google 收到刪除這個事件；時長 180，事件編號、排程時段都是 `null` |
| AC1 | 同上的任務，各自只改 `due_date`、`priority`、`status` To Do → In Progress、In Progress → To Do | 每一個都回 200、`released` 是 true；事件刪除；該欄位已更新；事件編號是 `null` |
| AC2 | 只改 `description`；所有欄位都送和存著相同的值；`due_date` 送 `null` | `released` 是 false；沒有呼叫 Google；事件編號不變 |
| AC3 | 階段 1、2、3 都已排程，`PUT` 改階段 2 的時長 | 階段 2、3 的事件刪除、編號清掉，`released_stages` 只有階段 3；階段 1 不變 |
| AC4 | 未完成的任務只改標題；已完成、有事件編號的任務只改標題 | mock Google 收到 `events.patch`，只帶新的 `summary`；`calendar_title_updated` 是 true；狀態與事件編號不變 |
| AC5 | 只改標題，`events.patch` 分別回 401、404、一直回 503 | 回 200，`calendar_title_updated` 是 false；任務標題已更新；事件編號不變 |
| AC6 | 未完成的任務同時改標題與時長 | 只呼叫刪除，不呼叫 `events.patch`；`released` 是 true |
| AC7 | 已完成、有事件編號的任務同時改時長與標題 | 不呼叫刪除；呼叫 `events.patch`；狀態 Done，事件編號不變 |
| AC8 | `scheduled_start` 在明天，`PUT` 把狀態改成 Done | 事件刪除；狀態 Done，`event_removed` 是 true，事件編號、排程時段是 `null` |
| AC9 | `scheduled_start` 在一小時前、在昨天、沒有值，各自 `PUT` 改成 Done；另一個案例在昨天、同時改標題 | 前三個不呼叫 Google，`event_removed` 是 false，事件編號與排程時段不變；最後一個只呼叫 `events.patch` |
| AC10 | 階段 1、2 都已排程、`scheduled_start` 在明天，`PUT` 把階段 1 改成 Done | 只刪階段 1 的事件；階段 2 不變 |
| AC11 | `scheduled_start` 在明天，同時改時長與改成 Done | 事件刪除；狀態 Done；`released` 是 false、`event_removed` 是 true |
| AC12 | 已完成、有事件編號的一般任務，`PUT` 把狀態改成 In Progress | 事件刪除；狀態 In Progress，事件編號、排程時段是 `null`，`released` 是 true |
| AC12 | 階段 1 已完成、有事件編號，階段 2 已排程，`PUT` 把階段 1 改成 To Do | 階段 1、2 的事件刪除、編號清掉；`released_stages` 是階段 2 |
| AC14 | 已排程的階段 2，`PUT` 把截止日期改到晚於階段 3 | 回 400；沒有呼叫 Google；欄位與事件編號不變 |
| AC15 | 改時長時 Google 刪除回 401 | 回 409 `REAUTH_REQUIRED`；時長、事件編號不變 |
| AC16 | 改時長時 Google 刪除一直回 503；之後 Google 恢復再送一次 | 第一次回 502 `UPSTREAM_ERROR`，任務不變；第二次回 200，改回未排程 |
| AC20 | 改時長，在刪除 Google 之後、交易之前把這個任務的事件編號清掉 | 回 200；時長已更新；事件編號是 `null` |
| AC21 | 同上，但把事件編號換成另一個 | 回 409 `REQUEST_IN_PROGRESS` 與訊息「任務的 Google 日曆事件已經變更，請重新整理後再試」；時長與事件編號維持交易前的值 |
| AC24 | 改時長，在刪除 Google 之後、交易之前把任務改成 Done | 回 409 `REQUEST_IN_PROGRESS` 與訊息「任務剛被其他操作變更，請重新整理後再試」；狀態 Done，時長維持原值 |
| R1 | 沒有事件編號的手動任務，`PUT` 改時長（不 mock CRUD，用 Google fake） | 回 200；Google fake 沒有收到呼叫；`released` 是 false |
| AC22 | 階段 2 改時長，刪除 Google 之後、交易之前把階段 1 的截止日期改成讓階段 2 不合法 | 回 400；階段 2 的時長與事件編號、階段 3 的事件編號都維持原值 |
| AC23 | 排程鎖被拿走：改階段 1（後面有未完成的階段 2）的時長；取消完成有事件編號的階段 1（後面有未完成的階段 2）；改最後一個階段的時長；改一般任務的時長 | 前兩個回 409 `REQUEST_IN_PROGRESS`，不呼叫 Google，什麼都沒改；後兩個回 200 並改回未排程 |

### 後端：`backend/tests/integration/test_schedule_api.py`

| AC / R | 情境 | 預期 |
|---|---|---|
| AC1 | 已排程的外部項目，`PATCH /schedule/tasks/fields` 改 `due_date`；另一個案例改 `duration`；另一個案例送已排程的手動任務改 `duration` | 每一個都回 200，`released` 是 true；事件刪除；欄位更新；事件編號、排程時段是 `null` |
| AC2 | 外部項目沒有 `due_date`，送和 `platform_due_date` 同一時間點的 `due_date` | `released` 是 false；沒有呼叫 Google |
| AC8 | 已排程、`scheduled_start` 在明天的手動任務與外部項目，各自 `PATCH /schedule/tasks/done` 標成完成 | 事件刪除；`event_removed` 是 true；事件編號是 `null` |
| AC9 | `scheduled_start` 在昨天的手動任務，`PATCH /schedule/tasks/done` 標成完成 | 不呼叫 Google；`event_removed` 是 false；事件編號不變 |
| AC12 | 已完成、有事件編號的手動任務與外部項目（只有使用者標記完成），各自取消完成 | 事件刪除；`released` 是 true；事件編號是 `null`；項目是未完成 |
| AC13 | 外部項目平台回報完成、使用者也標記完成、有事件編號，取消完成 | 回 200；不呼叫 Google；`released` 是 false；事件編號不變；項目仍是已完成 |
| AC15 | `PATCH /schedule/tasks/done` 標成完成（`scheduled_start` 在明天），Google 刪除回 401 | 回 409 `REAUTH_REQUIRED`；項目仍未完成，事件編號不變 |
| R5 | 沒有事件編號的手動任務與外部項目，`PATCH /schedule/tasks/done` 標記完成、再取消完成（不 mock `set_done`，用 Google fake） | 都回 200；Google fake 沒有收到呼叫；`released`、`event_removed` 都是 false |
| R7 | 沒有事件編號的手動任務與外部項目，`PATCH /schedule/tasks/fields` 改時長與截止日期（不 mock，用 Google fake） | 回 200；欄位已更新；Google fake 沒有收到呼叫；`released` 是 false |

### 前端：`frontend/tests/composables/useTaskForm.test.ts`

| AC / R | 情境 | 預期 |
|---|---|---|
| AC1 | 任務管理頁編輯已排程的任務，`PUT` 回 `released: true` | 只有一個通知「〈標題〉已改回未排程，請重新產生排程建議」；重新載入清單，呼叫 `triggerCalendarReload` |
| AC1 | 從今日卡片編輯已排程的任務並儲存 | 只呼叫一次 `PUT`；沒有呼叫 `/schedule/tasks/reschedule` |
| AC2 | `PUT` 回 `released: false`、`calendar_title_updated: null` | 通知是「儲存成功」 |
| AC3 | `PUT` 回 `released: true` 與一個 `released_stages` | 只有一個通知，標題同 AC1，內容含「後面的階段也已改回未排程」與階段 3 的編號與標題 |
| AC5 | `PUT` 回 `calendar_title_updated: false` | 只有一個警告通知「已儲存，但 Google 日曆上的標題沒有更新成功」 |
| AC8 | `PUT` 回 `event_removed: true` | 通知「〈標題〉已完成，已從 Google 日曆移除」；重新載入清單與日曆 |
| AC15 | `PUT` 回 409 `REAUTH_REQUIRED` | 跳附「重新連接」按鈕的通知；表單不關閉 |
| AC16 | `PUT` 回 502 `UPSTREAM_ERROR` | 錯誤通知，沒有「重新連接」按鈕；表單不關閉 |
| AC25 | `PUT` 回 `released: false` 與一個 `released_stages` | 只有一個通知，標題「儲存成功」，內容含「後面的階段已改回未排程，請重新產生排程建議」與階段的編號與標題 |

### 前端：`frontend/tests/components/TaskEditModal.test.ts`

| AC / R | 情境 | 預期 |
|---|---|---|
| AC17 | 打開已排程、To Do 的任務；依序改時長、改回原值；改截止日期；改優先序；狀態改 In Progress；只改標題；清空截止日期 | 一開始沒有 `reschedule-note`；改了任一排程欄位後出現「…任務回到排程清單。」；改回原值後消失；只改標題、清空截止日期時沒有 |
| AC18 | `scheduled_start` 在明天的任務把狀態改成 Done；在一小時前的、沒有 `scheduled_start` 的，各自把狀態改成 Done；在一小時前的，同時改時長與改成 Done | 第一個顯示「儲存後會從 Google 日曆移除這個任務的時段」；其他都不顯示 |
| AC19 | 已完成、有事件編號的任務：只改標題；把狀態改成 To Do | 前者不顯示；後者顯示「…任務回到排程清單。」 |

### 前端：`frontend/tests/components/TodayTasks.test.ts`

這個檔案把 `useSchedulableTasks` 整個 mock 掉，通知內容由 `useSchedulableTasks.test.ts` 驗；這裡驗呼叫的參數（包括傳給 `saveTaskFields` 的是任務標題）與表單狀態。

| AC / R | 情境 | 預期 |
|---|---|---|
| AC1 | 外部項目（標題和 id 不同）表單改截止日期並儲存 | 只呼叫一次 `saveTaskFields`，第二個參數是任務標題；沒有呼叫重新排程 |
| AC15 | 外部項目表單儲存，`saveTaskFields` 回傳失敗 | 表單不關閉 |
| AC17 | 打開已排程的外部項目表單；改時長；改回原值；清空截止日期 | 一開始沒有提示；改了時長後出現；改回後消失；清空截止日期時沒有 |

### 前端：`frontend/tests/composables/useSchedulableTasks.test.ts`

| AC / R | 情境 | 預期 |
|---|---|---|
| AC8 | `toggleDone` 標成完成，回應 `event_removed: true` | 通知「〈標題〉已完成，已從 Google 日曆移除」；重新載入清單與日曆 |
| AC12 | `toggleDone` 取消完成，回應 `released: true` | 通知「〈標題〉已改回未排程，請重新產生排程建議」；重新載入清單與日曆 |
| AC15 | `toggleDone` 回 409 `REAUTH_REQUIRED` | 狀態還原；跳附「重新連接」按鈕的通知 |
| AC25 | `toggleDone` 取消完成，回應 `released: false` 與一個 `released_stages` | 只有一個通知，標題「儲存成功」，內容含「後面的階段已改回未排程，請重新產生排程建議」與階段的編號與標題 |

