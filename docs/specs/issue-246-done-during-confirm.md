# 確認排程寫入途中標記完成的任務不寫入 Google 日曆

- 狀態：已核准
- 等級：高風險（同時操作時資料庫與 Google 日曆的一致性）
- 規格審查：有
- issue：#246
- PR：[#270](https://github.com/Chen-Yihua/auto-scheduling-system/pull/270)

## 簡短說明
確認排程逐筆寫入 Google 日曆的途中，任務被標記完成（使用者在另一個分頁標記，或外部平台同步帶回完成），這筆不再寫入日曆，改列在確認結果的失敗清單。

## 背景
issue：[#246](https://github.com/Chen-Yihua/auto-scheduling-system/issues/246)

**重現步驟**
1. 產生排程建議，建議裡包含任務 X。
2. 在分頁 A 按確認排程。
3. 確認還在寫入 Google 日曆、還沒寫到 X 時，在分頁 B 把 X 標記完成。

**實際**：X 已經是完成，Google 日曆仍建立 X 的事件，X 記下事件編號，確認結果把 X 算成成功。

**預期**：Google 上不留 X 的事件，X 沒有事件編號，X 列在確認結果的 `failed`（寫入失敗的清單），原因是「任務已經完成」；其他項目照常寫入。

**根本原因**
- 確認排程（`confirm_schedule`，`backend/routers/schedule.py`）在排程鎖（同一個使用者同時只能有一個產生建議或確認在進行的鎖）裡先比對產生建議時與現在的任務，任務已完成就整份不寫入，回 409 `SUGGESTION_OUTDATED`（建議已過時）。比對通過後，`create_calendar_events_for_scheduled_tasks`（`backend/services/google/calendar_service.py`）逐筆建立 Google 事件、寫回事件編號，之後不再看完成狀態。
- 寫回事件編號（`set_calendar_event_id_for_composite`，`backend/crud/schedulable_items.py`；手動任務呼叫 `set_calendar_event_id`，`backend/crud/manual_task.py`）的寫入條件只有「還沒有事件編號」。
- 標記完成不拿排程鎖：`PATCH /schedule/tasks/done`、`PUT /manual-tasks/{id}` 改成完成時不拿；外部平台同步也不拿。所以完成狀態可以在比對之後、寫回之前改變。逐筆呼叫 Google 的時間隨建議的項目數變長。

**現有可沿用的流程**：寫回不成立時，會刪掉剛建立的 Google 事件，這筆列入 `failed`（`_delete_unrecorded_event`）。

**「已完成」的判斷**（和確認前的比對相同）
- 手動任務：`status` 是 `Done`。
- 外部平台項目：使用者標記的 `done`，或平台回報完成（`platform.is_done`），任一成立。平台回報完成：GitHub 是 `platform_status` 為 `closed`；Jira 是 `status_category` 為 `done`；Moodle 沒有平台完成狀態，只看使用者標記。

**階段任務**：寫入前，系統替每個階段標上建議裡的前一個階段（`mark_previous_stage_writes`），找前一個階段時跳過已完成的階段。寫入迴圈裡前一個階段失敗時，後面的階段不寫入，原因是「前一個階段寫入失敗」。

## 需求

### 寫回時任務已經完成
1. 確認排程寫回事件編號時，任務已經完成，就不寫回事件編號與排程時段。
2. 第 1 條的任務，系統刪掉剛建立的 Google 事件。
3. 第 1 條的任務列在 `failed`，原因是「任務已經完成」，`error_code`（失敗代碼）是 `null`。
4. 手動任務與外部平台項目都適用第 1–3 條與第 7–10 條；外部平台項目的「已完成」包含使用者標記與平台回報完成。
5. 「任務還沒完成」和「還沒有事件編號」放在同一次寫入的條件裡判斷，不另外先讀再判斷。
6. 刪除 Google 事件失敗時，原因後面接上現有的「多建立的 Google 日曆事件沒有刪掉」說明，和其他寫回失敗相同。

### 寫回時任務已經完成，而且已經有事件編號
7. 寫回時任務已經完成、而且已經有事件編號（例如兩次確認排程重疊，另一次先寫回）：同樣照第 2、3、6 條處理，原因是「任務已經完成」。
8. 第 7 條已有的事件還沒開始（排程開始時間晚於寫回當下）時，系統清掉任務的事件編號與排程時段，並刪掉這個 Google 事件；已經開始或已經過去的事件保留。這和使用者把排了時段的任務標記完成時的規則相同。
9. 第 8 條清事件編號時，只在事件編號還是寫回時讀到的那一個才清；已被換掉或清掉就不清、也不刪那個 Google 事件。
10. 第 8 條刪除 Google 事件失敗時，原因後面同樣接上第 6 條的說明；剛建立的與已有的事件都刪不掉時，說明只接一次。

### 不影響其他項目
11. 第 1、7 條的任務不擋同一個主任務後面的階段，後面的階段照常寫入。
12. 第 1、7 條的任務不影響同一次確認的其他項目，已經寫入的項目照舊。

## 不做
- 不讓標記完成拿排程鎖：#241 已決定刪除不拿排程鎖，這裡一致用寫入條件。
- 不在建立 Google 事件前另外檢查完成狀態：檢查後仍可能被標記完成，最後還是要靠寫入條件，多一次讀取不換得保證。
- 「任務已經完成」算不算「不用處理」、提示要不要和需要處理的失敗分開顯示，留給 #225。這次只新增這個原因。
- 標記完成先讀任務、確認排程再寫回事件編號、標記完成最後提交：標記完成提交時沿用第一次讀到的「沒有事件」，不刪剛寫回的事件，任務會變成已完成但留著 Google 事件。這次的寫入條件擋不到這個順序，要改的是標記完成那一邊。
  - 使用者標記完成：兩次讀寫之間只有資料庫操作，空檔是毫秒級，機率極低，接受。
  - 外部平台同步：讀資料到寫入之間要呼叫平台與 Google，空檔有好幾秒，另開 issue 追蹤（#269）。
- 寫回時讀到已完成、清已有的事件編號之前，任務又被改回未完成（手動任務被取消完成，或外部平台重新開啟）：已有的未來事件照樣被清掉，任務回到待排。要先有兩次確認排程重疊，再碰上毫秒級的空檔，機率極低；發生時資料庫和 Google 仍一致，使用者重新排即可，所以接受。
- 寫回失敗後重讀任務挑原因之前，任務又被取消完成：原因會挑成「任務已經排入行事曆」，後面的階段多被擋下。機率很低，Google 事件照樣刪掉，資料庫和日曆不會不一致，所以接受。

## 驗收條件

### 寫入途中完成的任務不會留在日曆上
| # | 需求 | 條件 |
|---|---|---|
| AC1 | 1、2、3 | 照背景的重現步驟：確認排程寫入途中、還沒寫到手動任務 X 時，使用者把 X 標記完成 → X 沒有 `calendar_event_id`（事件編號）與排程時段，Google 上建立的 X 事件被刪掉，確認結果的 `failed` 有 X，原因是「任務已經完成」，`error_code` 是 `null`，`confirmed`（寫入成功的清單）沒有 X |
| AC2 | 1、2、3、4 | 寫回時外部平台項目已經完成（使用者標記 `done`，或平台回報完成：GitHub 已關閉、Jira 狀態類別是 done）→ 項目沒有事件編號與排程時段，剛建立的 Google 事件被刪掉，`failed` 原因是「任務已經完成」，`error_code` 是 `null` |
| AC3 | 6 | 寫回時任務已經完成，而刪除剛建立的 Google 事件失敗 → `failed` 原因是「任務已經完成」接上「多建立的 Google 日曆事件沒有刪掉」的說明 |

### 另一次確認排程先寫入的已完成任務
| # | 需求 | 條件 |
|---|---|---|
| AC4 | 4、7、8 | 寫回時任務（手動任務或外部平台項目）已經完成，而且已有另一次確認寫入的事件，事件還沒開始 → 任務沒有事件編號與排程時段；已有的 Google 事件和剛建立的事件都被刪掉；`failed` 原因是「任務已經完成」，`error_code` 是 `null` |
| AC5 | 7、8 | 寫回時手動任務已經完成，而且已有另一次確認寫入的事件，事件已經開始 → 任務的事件編號與排程時段不變；已有的 Google 事件保留；剛建立的事件被刪掉；`failed` 原因是「任務已經完成」 |
| AC6 | 10 | AC4 的情況，刪除已有的 Google 事件失敗，或兩個事件都刪不掉 → 任務沒有事件編號與排程時段；刪得掉的事件被刪掉；`failed` 原因是「任務已經完成」接上一次「多建立的 Google 日曆事件沒有刪掉」的說明 |

### 其他項目照常寫入
| # | 需求 | 條件 |
|---|---|---|
| AC7 | 11 | 同一個主任務的階段 1、階段 2 都在建議裡，寫回階段 1 時階段 1 已經完成 → 階段 1 列在 `failed`（任務已經完成），階段 2 照常建立 Google 事件並寫回，列在 `confirmed` |
| AC8 | 12 | 建議有 A、X、B 三個任務，寫回 X 時 X 已經完成 → A、B 寫入並列在 `confirmed`，只有 X 列在 `failed` |

### 技術保證
| # | 需求 | 條件 |
|---|---|---|
| AC9 | 5 | 寫回事件編號的資料庫寫入條件包含「任務還沒完成」：任務已完成時寫入不成立，不靠先讀再判斷 |
| AC10 | 4、5 | 外部平台寫入條件裡的「平台回報完成」，和 `platform.is_done` 對每個平台的判斷一致（GitHub、Jira、Moodle） |
| AC11 | 9 | AC4 的情況，清事件編號前事件編號已被換成別的 → 不清事件編號，不刪那個 Google 事件（剛建立的事件照樣刪掉） |

### 回歸保證
| # | 既有行為 | 保護它的測試 |
|---|---|---|
| R1 | 沒有同時標記完成時，確認排程的結果不變 | `backend/tests/unit/test_google_calendar_service.py` 裡呼叫 `create_calendar_events_for_scheduled_tasks` 的現有測試（issue-221-overlap-confirm AC13～AC18 等）；`backend/tests/integration/test_schedule_api.py` 裡 `/schedule/confirm` 的現有測試（issue-238 AC1～AC7、issue-221-overlap-confirm AC13 等） |
| R2 | 寫回時任務沒有完成、已經排入行事曆，或已不存在：原因不變，仍會擋後面的階段 | `test_google_calendar_service.py` 的 `test_issue_221_overlap_confirm_ac13_manual_task_already_scheduled_...`、`..._ac14_external_item_already_scheduled_...`、`..._ac16_task_deleted_before_write_back_deletes_new_event`、`..._ac18_later_stage_is_not_written_when_previous_stage_write_back_fails`；`test_schedulable_items.py` 的 `test_issue_221_overlap_confirm_ac13_composite_write_keeps_existing_event_id_and_tells_why_not_written`；`test_schedule_api.py` 的 issue-221-overlap-confirm AC13 測試。「已不存在仍擋後面的階段」沒有測試，要補測試，見測試對應 |
| R3 | 確認前就已完成的任務算「要拿掉」：整份不寫入，回 409 `SUGGESTION_OUTDATED` | `backend/tests/unit/test_scheduler.py` 的 `test_issue_238_replan_algorithm_ac4_deleted_done_scheduled_or_split_tasks_are_removed`（這次不改確認前的比對） |

## 實作計畫

- **寫入條件**：
  - 手動任務：`set_calendar_event_id` 的 filter 加上 `status` 不是 `Done`。
  - 外部平台項目：filter 加上 `done` 不是 true，以及「平台沒回報完成」的條件。
  - 「平台沒回報完成」的條件由各平台的 adapter（`PlatformAdapter`）提供，和 `is_done` 寫在同一個類別，預設（Moodle）是沒有額外條件。這樣新增平台時兩者放在一起改。AC10 用測試確保兩者一致。
- **分辨失敗原因**：寫入不成立時，`set_calendar_event_id_for_composite` 照現在的做法再讀一次項目，判斷順序：
  1. 不存在 → 任務已不存在。
  2. 已完成 → 新增的結果「已完成」。
  3. 其他 → 任務已經排入行事曆。

  已完成排在已排入前面：同時符合兩者時照需求 7 算已完成。這次讀取只用來挑原因，寫不寫入由寫入條件決定。「已完成」的結果要帶出讀到的事件編號與排程開始時間，給下一步判斷要不要清掉。
- **清掉已有的事件（需求 8～10）**：在寫入迴圈裡，先用現有的「事件編號還是這一個才清」（`clear_calendar_event_id_for_composite`）清資料庫，清成功才刪 Google 事件。先清資料庫再刪 Google：刪 Google 失敗時，資料庫不會指著已刪掉的事件，只會在 Google 留下沒有任務記錄的事件，用第 6 條的說明請使用者手動刪。「還沒開始」用寫回當下的時間比對，和標記完成（`scheduled_edit.decide`）相同。
- **寫入迴圈**：`create_calendar_events_for_scheduled_tasks` 收到「已完成」時，刪掉剛建立的事件（需要時再清掉已有的事件），列入 `failed`，但不加入擋後面階段的集合（`failed_ids`）。
- **文件**：`docs/api.md` 的 `/schedule/confirm` 說明 `failed` 的 `error_code` 是 `null` 的情況，加上「任務已經完成」。`frontend/types/schedule.ts` 的 `error_code` 註解一併更新。回應格式不變，前端程式不用改。

**考慮過、沒選的做法**
- 標記完成也拿排程鎖：寫入途中要等整個確認結束，使用者標記完成會被擋住；#241 已決定刪除不拿排程鎖，這裡一致。
- 用交易先讀、用 `is_done` 判斷、再寫：可以直接重用 `is_done`，但多一次讀取與交易的重試成本，而單次寫入的條件已經足夠保證。
- 建立 Google 事件前先檢查完成狀態：檢查後到寫回前仍可能被標記完成，最後還是要靠寫入條件，見「不做」。
- 清已有的事件時先刪 Google 再清資料庫（標記完成的做法）：清資料庫失敗（編號被換掉）時 Google 事件已經刪了，資料庫的另一個編號不受影響，但刪掉的事件可能是使用者還要的；先清資料庫，條件不成立就什麼都不刪，比較安全。

## 測試對應
| AC / R | 測試位置 | 情境 | 預期 |
|---|---|---|---|
| AC1（重現 bug） | `backend/tests/integration/test_schedule_api.py` | 手動任務 X 產生建議、確認；在第一次建立 Google 事件時，呼叫標記完成的 API 把 X 改成完成 | X 沒有事件編號與排程時段；Google 建立的事件被刪掉；`failed` 是 `[(X, "任務已經完成", null)]`；`confirmed` 是空的 |
| AC2 | `backend/tests/unit/test_google_calendar_service.py` | 寫回前 GitHub 項目使用者標記 `done` | 項目沒有事件編號與排程時段；剛建立的事件被刪掉；`failed` 原因是「任務已經完成」，`error_code` 是 `null` |
| AC2 | 同上 | 寫回前 GitHub 項目 `platform_status` 是 `closed`（使用者沒標記） | 項目沒有事件編號與排程時段；剛建立的事件被刪掉；`failed` 原因是「任務已經完成」，`error_code` 是 `null` |
| AC2 | 同上 | 寫回前 Jira 項目 `status_category` 是 `done`（使用者沒標記） | 項目沒有事件編號與排程時段；剛建立的事件被刪掉；`failed` 原因是「任務已經完成」，`error_code` 是 `null` |
| AC2 | 同上 | 寫回前 Moodle 項目使用者標記 `done` | 項目沒有事件編號與排程時段；剛建立的事件被刪掉；`failed` 原因是「任務已經完成」，`error_code` 是 `null` |
| AC3 | 同上 | 手動任務寫回前已完成，刪除 Google 事件回 500 | `failed` 原因是「任務已經完成」接上「多建立的 Google 日曆事件沒有刪掉」的說明 |
| AC4 | `backend/tests/unit/test_google_calendar_service.py` | 手動任務 `Done`、已有事件 `other-event`、排程開始時間在未來，寫回 | 任務沒有事件編號與排程時段；Google 刪掉 `other-event` 與剛建立的事件；`failed` 原因是「任務已經完成」，`error_code` 是 `null` |
| AC4 | 同上 | GitHub 項目使用者標記 `done`、已有事件、開始時間在未來，寫回 | 項目沒有事件編號與排程時段；Google 刪掉已有的事件與剛建立的事件；`failed` 原因是「任務已經完成」 |
| AC5 | 同上 | 手動任務 `Done`、已有事件 `other-event`、排程開始時間在過去，寫回 | 任務的事件編號還是 `other-event`、排程時段不變；Google 只刪剛建立的事件；`failed` 原因是「任務已經完成」 |
| AC6 | 同上 | AC4 的情況，刪除 `other-event` 回 500 | 任務沒有事件編號與排程時段；剛建立的事件被刪掉；`failed` 原因是「任務已經完成」接上「多建立的 Google 日曆事件沒有刪掉」的說明 |
| AC6 | 同上 | AC4 的情況，刪除 `other-event` 與剛建立的事件都回 500 | 任務沒有事件編號與排程時段；`failed` 原因是「任務已經完成」接上一次（不重複）「多建立的 Google 日曆事件沒有刪掉」的說明 |
| AC7 | 同上 | 階段 1 已完成且已有還沒開始的事件（AC4 的情況），階段 2 的前一個階段是階段 1 | 階段 1 的已有事件被清掉；階段 2 建立事件、寫回、在 `confirmed` |
| AC7 | 同上 | 階段 1 寫回前已完成，階段 2 的前一個階段是階段 1 | 階段 1 在 `failed`（任務已經完成）；階段 2 建立事件、寫回、在 `confirmed` |
| AC8 | 同上 | A、X、B 依序寫入，X 寫回前已完成 | A、B 在 `confirmed` 且有事件編號；`failed` 只有 X |
| AC9 | `backend/tests/unit/test_schedulable_items.py` | 手動任務 `status` 是 `Done`、沒有事件編號，呼叫寫回（「同一次寫入」本身由實作審查看寫入條件確認，測試只驗結果） | 回傳「已完成」；任務沒有事件編號與排程時段 |
| AC9 | 同上 | 手動任務已完成，而且已有事件編號 | 回傳「已完成」；事件編號不變 |
| AC10 | `backend/tests/unit/test_schedulable_items.py` | GitHub（`open`、`closed`、沒有 `platform_status` 欄位）、Jira（`done`、非 `done`、沒有 `status_category` 欄位）、Moodle 各一筆未標記 `done` 的項目，呼叫寫回 | 寫入成不成立和 `platform.is_done` 相反：`is_done` 是 true 的回傳「已完成」、沒寫入；false 的寫入 |
| AC11 | `backend/tests/unit/test_google_calendar_service.py` | AC4 的情況，在清事件編號前把任務的事件編號改成 `newer-event` | 任務的事件編號還是 `newer-event`；Google 沒有刪 `other-event`、也沒刪 `newer-event`，只刪剛建立的事件 |
| R2 | `backend/tests/unit/test_google_calendar_service.py` | 階段 1 寫回時已被刪掉，階段 2 的前一個階段是階段 1 | 階段 2 不建立 Google 事件，原因是「前一個階段寫入失敗」 |
