# 確認排程時有變化就不寫入，改成只重排受影響的任務

- 狀態：已核准
- 等級：高風險（改變寫入 Google 日曆前的檢查，屬於和外部系統同步的一致性；快照格式、API 回應格式改變）
- 規格審查：有
- issue：#238（這份是兩個 PR 的第 2 個；演算法在第 1 個，見 `issue-238-replan-algorithm.md`）
- PR：#258

## 簡短說明

分頁 A 按確認時，如果任務或 Google 日曆在產生建議後有變化，系統一筆都不寫入；分頁 A 自動拿到調整後的建議（只有受影響的任務被移動），使用者看過再確認。

## 背景

issue：[#238](https://github.com/Chen-Yihua/auto-scheduling-system/issues/238)

- 情況：使用者產生排程建議後、按確認前，任務排程用到的值（時長、截止日期、優先序、順序）被改了。改的可能是使用者在其他分頁，也可能是外部平台同步。這時按確認，系統仍照舊建議的時段寫入日曆。
- 根本原因：存建議時只存了時段，沒存當時用的任務值，所以確認時比不出任務被改過。確認前的檢查（`check_suggestion_still_valid`）只檢查任務是否還在、是否已完成或已排入、時段是否已過或被占用。
- 修法：存建議時一起存這些值。確認時比對，有變化就不寫入，用第 1 個 PR 的局部重排產生調整後的建議，請使用者看過再確認。
- 重現步驟：
  1. 分頁 A 產生排程建議，任務 X 被排進一個 1 小時的時段。
  2. 分頁 B 把 X 的所需時長改成 3 小時。
  3. 分頁 A 按確認排程。
  4. 每次都會發生。
- 實際：Google 日曆建立 1 小時的事件，確認結果顯示成功。
- 預期：分頁 A 一筆都不寫入，畫面顯示調整後的建議：X 被移到放得下 3 小時的時段、標「已調整」，其他任務留在原位。

現況：

- 產生建議時，後端只用前端這次帶上來的排程偏好（不工作時段、緩衝、每日上限），不讀後端存的偏好。
- 前端確認收到 409 `SUGGESTION_EXPIRED`（排程建議已過期）時，顯示提示並用上次的偏好整份重新產生建議，畫面停在第 3 步（`frontend/composables/useSchedule.ts:153`）。

## 需求

### 確認時有變化就不寫入

1. 分頁 A 產生建議時，系統記下比對要用的資料：當時所有待排任務（未排程、未完成、不是主任務）的值，以及建議與無法排入清單。
2. 分頁 A 按確認時，系統用第 1 個 PR 的規則找出受影響的任務。有任何要拿掉、要重排或要新加入的任務時，一筆都不寫入 Google 日曆，回 409 `SUGGESTION_OUTDATED`（排程建議產生後任務或行事曆有變更）。
3. 沒有受影響的任務時，照原建議全部寫入，包括 Google 日曆只空出時段、新行程沒和建議重疊、只有「無法排入」清單裡的任務被刪除或完成的情況。

### 分頁 A 自動拿到調整後的建議

4. 分頁 A 收到 409 `SUGGESTION_OUTDATED` 後，自動用上次的偏好要求調整後的建議，並帶上原建議的編號。
5. 系統用原建議與現在的資料，照第 1 個 PR 的規則局部重排，存成一份新的建議（新編號），回傳給分頁 A。回傳內容包括每個任務的標記（已調整、新加入），以及被拿掉的任務名稱。
6. 原建議已過期，或已被別的分頁的新建議取代時，系統整份重新產生，回傳時標明是整份重新產生。
7. 調整後的建議再按確認時，照第 2、3 條再比對一次。

### 畫面

8. 分頁 A 拿到調整後的建議時，畫面中間跳出提示框，標題「部分任務或日曆有變更」，依下面的分類列出系統做的調整；沒有的分類不顯示：
   1. 移動時段：任務名稱、原本的時段、新的時段。
   2. 新加入：任務名稱與時段。
   3. 被拿掉（已刪除、已完成或已排程）：任務名稱。
   4. 排不進去（原本在建議裡、這次放不下）：任務名稱與原因。
   使用者按打叉關掉提示框後，看過建議再按確認排程。
9. 調整後的建議裡，任務旁標上「已調整」或「新加入」。
10. 有任何分類有內容時，畫面停在第 3 步，不自動再確認。
11. 四個分類都沒有時（系統沒有改任何時段），不跳提示框，直接用調整後的建議確認排程，結果和使用者按確認相同。這樣自動確認只做一次；自動確認又回 409 `SUGGESTION_OUTDATED` 時，照第 8～10 條處理，四個分類仍都沒有時，停在第 3 步，等使用者再按確認。
12. 拿到的是整份重新產生的建議時（第 6 條），提示照現有 `SUGGESTION_EXPIRED` 的文字，任務不標記。

### 舊快照

13. 有設 Redis 時，部署前留下、沒有比對用資料的快照，確認時回 409 `SUGGESTION_EXPIRED`，照現有流程整份重新產生。沒設 Redis 時（目前的正式環境），快照存在記憶體，部署後就消失，不會遇到。

## 不做

- 不把建議外的變化當成受影響，例如已排程的任務被改：由 #242 處理。
- 不處理比對之後、寫入 Google 之前才發生的修改：同類問題由 #246 追蹤。
- 不處理「前面的階段變回待排、後面的階段仍在日曆上」：由 #256 處理。
- 排程精靈不另外保留或重新讀取任務資料：改過的值都已存進資料庫；精靈蓋掉其他分頁修改的問題已補充在 #123。
- 局部重排本身的規則與限制見第 1 個 PR 的規格。

## 驗收條件

### 有變化時不寫入，拿到調整後的建議

| # | 需求 | 條件 |
|---|---|---|
| AC1 | 1、2、4、5、8、9 | 照重現步驟：分頁 A 確認回 409 `SUGGESTION_OUTDATED`，X 與其他任務都沒有建立 Google 事件；分頁 A 接著拿到的建議裡，X 的時段長 3 小時、標「已調整」，其他任務的時段和原建議完全相同；提示框的「移動時段」列出 X 與原本、新的時段，沒有其他分類 |
| AC2 | 2、4、5、8 | 分頁 B 新增一個任務：分頁 A 確認回 409，不寫入；調整後的建議加入新任務、標「新加入」，原本的任務留在原位 |
| AC3 | 2、4、5、8 | 分頁 B 刪除建議裡的任務：分頁 A 確認回 409，不寫入；調整後的建議沒有這個任務，提示框的「被拿掉」列出它的名稱 |
| AC4 | 2 | 建議裡某一筆的時段被 Google 日曆上的新行程占用：確認回 409，不寫入 |
| AC5 | 7 | 調整後的建議再按確認：沒有新的變化時，全部照調整後的時段寫入；又有新的變化時，再回 409，再拿到一次調整後的建議 |
| AC6 | 6、12 | 分頁 A 確認回 409 後，分頁 B 產生了新建議，分頁 A 再要求調整：拿到整份重新產生的建議，提示照 `SUGGESTION_EXPIRED` 的現有文字，任務不標記 |

### 沒有變化時照原建議寫入

| # | 需求 | 條件 |
|---|---|---|
| AC7 | 3 | 產生建議後，Google 日曆空出一段時段、新行程沒和建議重疊，或「無法排入」清單裡的任務被刪除：確認不回 409，建議裡每一筆都照原時段建立 Google 事件 |

### 畫面

| # | 需求 | 條件 |
|---|---|---|
| AC8 | 8、9、10 | 分頁 A 拿到調整後的建議：畫面中間跳出需求 8 的提示框，按打叉才關掉；畫面停在第 3 步，任務旁標上「已調整」或「新加入」；沒有自動再確認 |
| AC9 | 4 | 要求調整後的建議失敗時，結果和現在「建議過期後重新產生失敗」相同：建議清空、確認按鈕不顯示、顯示錯誤提示 |
| AC10 | 4 | 調整後的建議確認成功後，下一次產生建議不帶原建議編號，是整份重新產生 |

### 舊快照

| # | 需求 | 條件 |
|---|---|---|
| AC11 | 13 | 沒有比對用資料的快照，帶它的編號確認：回 409 `SUGGESTION_EXPIRED`，不寫入 |

### 技術保證

| # | 需求 | 條件 |
|---|---|---|
| AC12 | 1 | 比對用的資料和計算建議用的是同一次讀到的任務：讀取之後、存快照之前才發生的修改，確認時也會被當成變化 |
| AC13 | 2、5 | 確認與產生調整後的建議，各自在這個使用者的排程鎖之內完成，期間不建立任何 Google 事件；確認回 409 時，原建議的快照放回去給調整用，但已有更新的快照時不蓋掉它；產生調整後的建議時重新讀取任務與日曆，確認回 409 之後才發生的變化也會反映 |
| AC14 | 4 | 原建議編號沒帶或格式和建議編號相同（1–64 個字元的字串）時接受；格式不對回 422 |
| AC15 | 1、2 | 確認時查詢前一個階段事件的結束時間失敗：和讀取任務或空檔失敗一樣，放回快照、不寫入 |
| AC16 | 11 | 分頁 B 只改了建議裡任務的優先序，分頁 A 按確認：重新產生的建議時段都沒變，不跳提示框，直接寫入日曆，結果和按確認相同；自動確認又遇到同樣情況時，停在第 3 步等使用者再按確認 |

### 回歸保證

| # | 既有行為 | 保護它的測試 |
|---|---|---|
| R1 | 產生建議後沒有變化，確認時全部照快照寫入 | `backend/tests/integration/test_schedule_api.py` 既有的 suggest → confirm 測試 |
| R2 | 快照過期、編號不是最新的，回 409 `SUGGESTION_EXPIRED`，前端顯示原本的提示並整份重新產生 | `backend/tests/integration/test_schedule_api.py` issue-223-tab-suggestion AC1、AC3；`frontend/tests/composables/useSchedule.test.ts` issue-223-tab-suggestion AC6 |
| R3 | 寫入 Google 時個別失敗（例如授權失效）照舊列在 `failed`，其他照寫 | `backend/tests/unit/test_schedule_router.py`、`backend/tests/integration/test_schedule_api.py` 既有寫入失敗的測試 |
| R4 | 讀取任務或空檔失敗時放回快照，已有新快照時不蓋掉；放回失敗時保留原本的錯誤 | `backend/tests/unit/test_schedule_router.py` issue-218-confirm-race AC7、AC8、AC9、AC13 |
| R5 | 寫入 Google 時前一個階段失敗，同一主任務後面的階段不寫入 | `backend/tests/unit/test_google_calendar_service.py` 既有的前一個階段失敗測試；`backend/tests/unit/test_scheduler.py` 的 `test_ac26_valid_later_stage_carries_previous_stage_id_so_writer_can_skip_it`（改成新的標記函式的測試，斷言不變） |

現有測試的改法：
- 直接把快照放進快取再確認的測試，改成放入帶比對用資料的快照（和該測試假的任務、空檔一致），其他斷言不變。
- 預期確認前檢查列出 `failed`（時段已過、時段被占用、任務不存在、已完成、已排入）的 API 與 router 測試，改成預期 409 `SUGGESTION_OUTDATED`、沒有建立事件。
- `backend/tests/unit/test_scheduler.py` 裡 `check_suggestion_still_valid` 的單元測試（staged-tasks AC26 等）隨函式刪掉；R5 的那一個改成新標記函式的測試。

## 實作計畫

- `backend/routers/schedule.py`：
  - `_compute_suggestion` 一併回傳它讀到的任務；`suggest_schedule` 用同一份資料，以第 1 個 PR 的「取出比對用的值」存進快照，連同無法排入清單（AC12）。
  - `confirm_schedule`：拿快照、讀目前的任務、空檔、前一個階段事件的結束時間後，呼叫第 1 個 PR 的「找出受影響的任務」。有受影響的就丟 `ConflictError(..., error_code="SUGGESTION_OUTDATED")`，用 `cache_set_if_absent` 放回原快照（AC13）；這個 409 不能被現有「讀取失敗時放回快照」的 `except` 再處理一次。沒有比對用資料的快照丟 `SUGGESTION_EXPIRED`（AC11）。
  - 沒有受影響的任務時，照現在的方式幫同一主任務後面的階段標上前一個階段的 id，寫入時前一個失敗就跳過（R5）。`check_suggestion_still_valid` 的其他檢查由「找出受影響的任務」取代，刪掉。
  - `suggest_schedule` 的 request 加選填的 `base_suggestion_id`（1–64 字元，AC14）：是這個使用者最新的快照時，重新讀取任務、空檔、事件結束時間，呼叫第 1 個 PR 的局部重排，存成新快照；不是時整份重新產生（需求 6）。同樣在排程鎖之內。
- 回應格式（`backend/schemas/schedule.py`，同步 `frontend/types/`）：
  - `ScheduledTask` 加 `change`：`"adjusted"`、`"added"` 或 null；`change` 是 `adjusted` 時另外帶 `previous_start`、`previous_end`（原建議的時段），其他時候是 null。
  - `ScheduleSuggestion` 加 `removed`（被拿掉的任務的 `task_id`、`title`）、`dropped`（原本在建議裡、重排後放不下的任務的 `task_id`、`title`、`reason`）與 `rebuilt`（是不是整份重新產生）。
- `backend/core/errors.py`：新增 `SUGGESTION_OUTDATED`，409；同步 `backend/tests/unit/test_exception_handlers.py`、`frontend/tests/support/fetchError.ts`。前端的處理和 `SUGGESTION_EXPIRED` 不同（局部調整 vs 整份重新產生），符合 ADR 0005；新增 ADR 0009 把它加進對照表（草稿 `.drafts/issue-238-task-fields-changed-adr-suggestion-outdated.md`），ADR 0005 狀態改成「部分被 0007、0009 取代」，`docs/decisions/README.md` 清單同步。
- 前端：
  - `frontend/utils/errorMessages.ts`：新增判斷 `SUGGESTION_OUTDATED` 的函式。
  - `frontend/composables/useSchedule.ts`：收到 `SUGGESTION_OUTDATED` 時，用上次的偏好加上原建議編號要求調整後的建議，顯示需求 8 的提示框或需求 12 的提示；四個分類都沒有時照需求 11 自動確認一次。原建議編號只用在這一次，不存進上次的偏好（AC10）。
  - `frontend/components/tasks/ScheduleSuggestion.vue`：依 `change` 標上「已調整」「新加入」；需求 8 的提示框（用專案既有的 modal 元件），按打叉關閉。
- 文件：
  - `docs/api.md`：開頭「狀態碼照 ADR 0005 的對照表」加註 ADR 0009；`POST /schedule/suggest` 加 `base_suggestion_id`、`change`、`previous_start`、`previous_end`、`removed`、`dropped`、`rebuilt`；`POST /schedule/confirm` 加 409 `SUGGESTION_OUTDATED`，`failed` 的說明改成只有寫入 Google 時的失敗。
  - `docs/architecture.md`「排程建議與確認」加上：確認時有變化就不寫入，只重排受影響的任務。
  - `docs/specs/staged-tasks.md` 的狀態接在現有紀錄後面加上「；部分被 [issue-238-task-fields-changed](issue-238-task-fields-changed.md) 取代（AC26 中確認前檢查失效的情況）」：確認前檢查失效時，現在整份不寫入、局部重排，不再逐筆列在 `failed`；寫入時前一個階段失敗仍照 AC26。

考慮過、沒選的做法：

- 確認時直接局部重排後寫入：會寫入使用者沒看過的時段，違反「確認寫入的是使用者看到的建議」。
- 確認回 409 時直接帶調整後的建議：錯誤回應帶資料和其他 API 不一致；拆成「確認回 409、再帶原編號產生建議」可以沿用產生建議的流程與限流。
- 只擋受影響的那幾筆，其他照寫：受影響的任務這次排不進去，使用者要再產生一次。

## 測試對應

### API：`backend/tests/integration/test_schedule_api.py`

| AC | 情境 | 預期 |
|---|---|---|
| AC1 | 重現 bug：任務 X（60 分）、B 產生建議 → `PATCH /schedule/tasks/fields` 把 X 改成 180 分 → 確認 → 帶原編號產生建議 | 確認回 409 `SUGGESTION_OUTDATED`，假 Google 沒收到建立事件的呼叫；調整後 X 的 `end - start` 是 180 分、`change` 是 `adjusted`，B 的時段和原建議相同、`change` 是 null |
| AC2 | 產生建議後新增一個任務 → 確認 → 帶原編號產生建議 | 409；新任務 `change` 是 `added`，原本的任務時段不變 |
| AC3 | 產生建議後刪除建議裡的任務 → 確認 → 帶原編號產生建議 | 409；`removed` 有這個任務，`scheduled` 沒有它 |
| AC1 | 同 AC1 的資料 | X 的 `previous_start`、`previous_end` 等於原建議的時段；B 的是 null |
| AC4 | 產生建議後，假 Google 的忙碌時段蓋住 X 的時段 → 確認 | 409，沒有建立事件 |
| AC5 | 調整後的建議直接確認 | 回 200，照調整後的時段建立事件 |
| AC5 | 調整後的建議確認前，再把另一個任務的時長改掉 → 確認 | 再回 409 |
| AC6 | 確認回 409 後，另一個分頁產生新建議，再帶原編號產生建議 | `rebuilt` 是 true，是整份重新產生的結果 |
| AC7 | 產生建議後，假 Google 的空檔多出一段，和建議沒重疊 → 確認 | 回 200，全部照原時段建立事件 |
| AC7 | 產生建議時有一筆無法排入，之後刪掉它 → 確認 | 回 200，全部照原時段建立事件 |
| AC13 | 確認回 409 後、帶原編號產生建議前，再新增一個任務 | 調整後的建議也包含這個任務 |
| AC14 | `base_suggestion_id` 是空字串、65 個字元、數字 | 都回 422 |

### Router：`backend/tests/unit/test_schedule_router.py`

| AC | 情境 | 預期 |
|---|---|---|
| AC11 | 快取裡放一份沒有比對用資料的快照 → 確認 | 丟出 `SUGGESTION_EXPIRED`，沒有呼叫建立事件 |
| AC12 | 產生建議時讀到 X 是 60 分，之後資料改成 180 分（產生建議只讀一次） | 快照記的是 60 分；確認時丟出 `SUGGESTION_OUTDATED` |
| AC13 | 確認判斷有變化 | 沒有呼叫建立事件；原快照放回；放回前已有新快照時，新快照不變；同一個使用者接著產生建議可以拿到鎖 |
| AC15 | 確認時查前一個階段事件的結束時間丟出例外 | 快照放回，沒有呼叫建立事件，例外照原樣丟出 |

### 前端

| AC | 測試位置 | 情境 | 預期 |
|---|---|---|---|
| AC8 | `frontend/tests/composables/useSchedule.test.ts` | 確認回 409 `SUGGESTION_OUTDATED`，產生建議回 2 筆 `adjusted`、1 筆 `added`、1 筆 `removed`、1 筆 `dropped` | 呼叫一次產生建議，帶上次的偏好與原編號；提示框的資料有四個分類，各列出對應的任務（移動時段含原本與新的時段、排不進去含原因）；沒有再呼叫確認 |
| AC8 | 同上 | `dropped` 是空的 | 提示框沒有「排不進去」分類 |
| AC16 | 同上 | 確認回 409 `SUGGESTION_OUTDATED`，產生建議的四個分類都是空的，再確認成功 | 不顯示提示框；用新的建議編號呼叫一次確認，結果和使用者按確認相同 |
| AC16 | 同上 | 自動確認又回 409 `SUGGESTION_OUTDATED`，再產生的建議四個分類仍都是空的 | 不再自動確認，停在第 3 步，不顯示提示框 |
| AC6 | 同上 | 回應 `rebuilt` 是 true | 顯示 `SUGGESTION_EXPIRED` 的現有提示 |
| AC9 | 同上 | 確認回 409 `SUGGESTION_OUTDATED`，產生建議失敗 | 建議清空、建議編號清掉，和 `SUGGESTION_EXPIRED` 的對應測試結果相同 |
| AC10 | 同上 | 調整後的建議確認成功，接著重新產生建議 | 這次的 request 沒有 `base_suggestion_id` |
| AC8 | `ScheduleSuggestion` 的元件測試 | `change` 是 `adjusted`、`added`、null 的任務 | 分別顯示「已調整」「新加入」、不顯示 |
| AC8 | `ScheduleSuggestion` 的元件測試 | 有調整內容 | 提示框顯示在畫面中間，按打叉後關閉 |
| AC8 | `frontend/tests/utils/errorMessages.test.ts` | `SUGGESTION_OUTDATED` 與 `SUGGESTION_EXPIRED` 都是 409 | 各自的判斷函式分得開 |
