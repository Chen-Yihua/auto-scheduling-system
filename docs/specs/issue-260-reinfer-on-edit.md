# 編輯任務時把所需時長、優先序留空交給 AI 重新推斷

- 狀態：已核准
- 等級：一般（編輯時多一次 Gemini 呼叫與次數計算；已排程的任務照 #242 的規則判斷要不要改回未排程，不改刪除 Google 事件的流程）
- 規格審查：有
- issue：[#260](https://github.com/Chen-Yihua/auto-scheduling-system/issues/260)（拆成 2 個 PR，這是第 2 個；第 1 個是 [issue-260-clear-due-date](issue-260-clear-due-date.md)）
- PR：#268

## 簡短說明

使用者在編輯表單把一般任務或子任務的所需時長、優先序交給 AI 後儲存，系統請 Gemini 重新推斷，和新增任務時留空的做法一樣。優先序選單加上「交給 AI 判斷」選項，讓優先序在編輯時也能交給 AI。

## 背景

issue：[#260](https://github.com/Chen-Yihua/auto-scheduling-system/issues/260)

- 優先序和所需時長存檔後一定要有值：排程用它們決定先後與佔用的時段，階段之間的優先序檢查也要比較每個階段的優先序。標題必填；截止日期、描述、提示文字可以留空。
- 新增任務、新增階段時，所需時長、優先序留空由 Gemini 推斷；Gemini 失敗（呼叫失敗、格式錯誤、值不合法）時填預設值（中、60 分鐘），理由是「AI 無法判斷，套用預設值」（`backend/services/task_inference.py`）。
- 編輯時留空，表單送 `null`，`PUT /manual-tasks/{task_id}` 保留原本的值（[issue-260-clear-due-date](issue-260-clear-due-date.md) 需求 8）。畫面上是空的，存檔後卻還是舊值，使用者容易誤會。
- 所需時長是數字輸入框，刪掉數字就是留空。優先序是只有「高、中、低」的下拉選單，編輯時已經帶入原本的值，選過之後沒辦法取消（`TaskEditModal.vue` 的 `USelect`），所以編輯時無法把優先序留空。任務本身、建立時的階段列、新增階段的表單三個優先序選單共用 `priorityItems`。
- 會呼叫 Gemini 的請求，每個使用者每小時 10 次，建立任務與新增階段共用（`_consume_gemini_quota`），超過回 429。建立任務時，截止日的限制在呼叫 Gemini 前檢查；呼叫後才驗證失敗的，次數照算。
- 新增階段時，AI 推斷的優先序比前一個階段高會被調成前一個階段的值，比後面的階段低會被調成後面的值，回應的 `priority_adjustments` 列出被調整的階段（`adjust_inferred_priorities`）。
- 已排程、還沒完成的任務改成完成時，不論排程欄位改了什麼都不會改回未排程；時段還沒開始時移除事件（`scheduled_edit.py` 的 `decide`）。
- 編輯表單上方的提示：已排程的任務改了排程欄位時顯示「儲存後會從 Google 日曆移除這個任務的時段…」（`willReschedule`）；改成完成而且時段還沒開始時顯示「儲存後會從 Google 日曆移除這個任務的時段」（`willRemoveEvent`）。所需時長、優先序清空時目前不顯示。
- 主任務沒有所需時長、優先序，它們由子任務決定。

## 需求

### 交給 AI 的方式

1. 優先序下拉選單的選項是「交給 AI 判斷、高、中、低」，選「交給 AI 判斷」儲存時送出的優先序是 `null`。選單一開始的值照順序判斷，符合一條就停：
   1. 編輯任務：任務原本的優先序。
   2. 對一般任務新增第 1 個階段：任務原本的優先序；任務沒有優先序時是「交給 AI 判斷」。
   3. 新增任務、建立時的階段列、其他新增階段：「交給 AI 判斷」。
2. 所需時長維持現在的做法：刪掉數字就是留空，送出 `null`。

### 重新推斷

3. 使用者編輯一般任務或子任務，把所需時長、優先序其中一個或兩個交給 AI 後儲存：系統請 Gemini 推斷這些欄位，存下推斷的值。沒交給 AI 的欄位照使用者填的值存。
4. 推斷時用這次儲存後的標題、描述、提示文字；子任務另外參考主任務的標題與描述、整條階段與其他階段的優先序，和新增階段時一樣。
5. Gemini 失敗時，交給 AI 的欄位填預設值（中、60 分鐘）。
6. 子任務推斷出的優先序違反階段順序時，照新增階段的規則自動調整成相鄰階段的值。
7. 有欄位由 AI 補上時，任務的「AI 補上的欄位」（`inferred_fields`）與「AI 的理由」（`inference_reason`）改成這次的結果；沒有欄位要推斷時，兩者保持原值。
8. 主任務收到所需時長、優先序的 `null` 時，照現在的方式當成沒送，不呼叫 Gemini。

### Gemini 次數

9. 有欄位要推斷的儲存，計入每小時 10 次的 Gemini 次數（和建立任務、新增階段共用），一次儲存算一次。
10. 超過次數時回 429，這次修改整筆不寫入；通知說明要等多久，並提示「也可以自己填寫優先度與所需時間後再送出」。
11. 截止日的階段限制在呼叫 Gemini 前檢查，違反時回 400，不呼叫 Gemini、不計次數。呼叫 Gemini 後才知道違反的（例如使用者自己填的優先序違反階段順序），照建立任務的規則仍然計次。

### 已排程的任務

12. 已排入行事曆、還沒完成的任務，儲存後也不是完成時，用推斷完（含自動調整）的值和原本的值比較：不同就照 #242 的規則改回未排程；相同就不算改了，任務留在行事曆上。
13. 任務已排入行事曆、原本還沒完成時，編輯表單上方的提示照順序判斷，符合一條就停：
    1. 表單的狀態改成完成：照原本的規則，時段還沒開始時顯示「儲存後會從 Google 日曆移除這個任務的時段」，否則不顯示。
    2. 有其他會改回未排程的修改：顯示原本的「儲存後會從 Google 日曆移除…任務回到排程清單。」。
    3. 所需時長或優先序交給 AI：顯示「AI 重新推斷的值和原本不同時，儲存後會從 Google 日曆移除這個任務的時段（後面已排程的階段也會一起移除），任務回到排程清單。」。
    4. 其他（例如填回原本的值）：不顯示提示。

### 儲存後的通知

14. 有欄位是 AI 補上的時候，儲存後的通知列出補上的值和 AI 的理由，格式和建立任務時一樣，標題改成「已儲存，AI 幫你補上 …」，不另外顯示「儲存成功」。子任務的優先序被自動調整時，說明調整的原因，和新增階段時一樣。
15. 這次沒有欄位交給 AI 時，即使任務存著建立時 AI 補上的欄位，也不顯示 AI 補上的通知。
16. 同一次儲存也改回未排程、移除了 Google 事件，或 Google 標題沒更新成功時，原本的通知照樣顯示。

## 不做

- 新增任務、新增階段時的推斷規則：不改，只把優先序選單的預設顯示改成「交給 AI 判斷」。
- 推斷完、寫入前，別的分頁剛好改了相鄰階段的優先序：交易裡照現有規則重新檢查，違反時回 400，不在交易裡重新調整（理由見實作計畫）。
- `PATCH /schedule/tasks/fields` 不重新推斷：排程頁的清除由 #201 處理。

## 驗收條件

### 優先序可以交給 AI

| # | 需求 | 條件 |
|---|---|---|
| AC1 | 1 | 打開優先序是「高」的任務的編輯表單，優先序選「交給 AI 判斷」後儲存：送出 `priority: null`；新增任務時優先序選單一開始顯示「交給 AI 判斷」，沒改就送出 `priority: null`；建立時的階段列、新增階段的表單也有這個選項 |

### 交給 AI 的欄位由 AI 補上

| # | 需求 | 條件 |
|---|---|---|
| AC2 | 3、4、7、14 | 時長 60、優先序 High 的一般任務，在編輯表單把所需時長、優先序其中一個或兩個交給 AI 並儲存：Gemini 收到這次的標題、描述、提示文字；交給 AI 的欄位存推斷的值，其他欄位存使用者填的值；`inferred_fields` 是這次交給 AI 的欄位，`inference_reason` 是這次的理由；通知是「已儲存，AI 幫你補上 …」並附理由，沒有「儲存成功」 |
| AC3 | 5 | Gemini 失敗時，把兩個欄位交給 AI 後儲存：回 200，優先序是中、時長 60，理由是「AI 無法判斷，套用預設值」 |
| AC4 | 3、4、6、14 | 子任務把優先序交給 AI 並改了標題後儲存，推斷出的優先序比前一個階段高：Gemini 收到主任務的標題與描述、整條階段，推斷的是這個階段，這個階段的標題是新標題；優先序存成前一個階段的值；回應的 `priority_adjustments` 列出這個階段；通知說明調整的原因，和新增階段時一樣 |
| AC5 | 7、15 | 建立時由 AI 補過時長的任務（`inferred_fields` 是 `["duration"]`），編輯時只改標題後儲存：不呼叫 Gemini，不計次數，`inferred_fields`、`inference_reason` 不變；通知是「儲存成功」，沒有 AI 補上的通知 |
| AC6 | 8 | 主任務 `PUT` 送 `priority: null` 或 `duration: null`：回 200，不呼叫 Gemini，不計次數 |

### Gemini 次數

| # | 需求 | 條件 |
|---|---|---|
| AC7 | 9、10 | 這個小時已用完 10 次，清空所需時長後儲存：回 429，任務的所有欄位不變，不呼叫 Gemini 與 Google；通知說明要等多久，附「也可以自己填寫優先度與所需時間後再送出」；表單保持開著 |
| AC8 | 9 | 一次儲存把兩個欄位都交給 AI：次數只增加 1 |
| AC9 | 11 | 子任務清空所需時長，同時把截止日期改成晚於主任務的截止日：回 400，不呼叫 Gemini，次數不增加，任務不變 |

### 已排程的任務

| # | 需求 | 條件 |
|---|---|---|
| AC10 | 12 | 已排入行事曆、To Do、時長 60、優先序 High 的一般任務，只把所需時長交給 AI 後儲存：推斷出 90 時，`released`（這個任務改回未排程）是 true，Google 事件刪除，時長 90；推斷出 60 時，`released` 是 false，不呼叫 Google，事件編號不變 |
| AC11 | 6、12 | 3 個已排入行事曆的子任務，優先序依序是中、中、低，把階段 2 的優先序交給 AI：推斷出低時，階段 2 存成低，階段 2、3 改回未排程，`released_stages`（一起改回未排程的後面階段）列出階段 3；推斷出高、被自動調回中時，和原本相同，不改回未排程，不呼叫 Google |
| AC12 | 13 | 打開已排入行事曆、To Do 的任務的表單：清空所需時長，出現「AI 重新推斷的值和原本不同時…」的提示；填回原值，提示消失；清空所需時長並改截止日期，顯示「儲存後會從 Google 日曆移除…任務回到排程清單。」；清空所需時長並把狀態改成 Done、時段在明天，顯示「儲存後會從 Google 日曆移除這個任務的時段」，沒有「AI 重新推斷…」的提示；優先序選「交給 AI 判斷」時和清空所需時長一樣 |

### 通知

| # | 需求 | 條件 |
|---|---|---|
| AC13 | 16 | 已排程的任務清空所需時長、推斷值和原本不同：同時顯示 AI 補上的通知與「已改回未排程，請重新產生排程建議」的通知 |

### 回歸保證

| # | 既有行為 | 保護它的測試 |
|---|---|---|
| R1 | 新增任務、新增階段時留空由 AI 推斷，次數照算 | `backend/tests/unit/test_manual_task_router.py`、`backend/tests/integration/test_manual_task_api.py` 既有的建立與新增階段推斷測試 |
| R2 | 編輯時清空截止日期、提示文字會清掉 | `test_manual_task_api.py` 的 `test_issue_260_clear_due_date_ac1_*`、`ac7_*` |
| R3 | 標題、描述、狀態送 `null` 回 422 | `test_manual_task_api.py` 的 `test_issue_260_clear_due_date_ac8_*` |
| R4 | 修改別人的任務或不存在的任務回 404；送 `null` 時也不呼叫 Gemini、不計次數 | `test_update_manual_task_refuses_other_users_task_and_leaves_it_unchanged`；要補送 `duration: null` 的情境，見測試對應 |
| R5 | 新增任務、建立時的階段列、新增階段，優先序維持預設送出時送 `priority: null`；被限流時附「也可以自己填寫優先度與所需時間後再送出」 | `frontend/tests/composables/useTaskForm.test.ts` 的「onSubmit 沒填 priority 時送 null」與限流測試（AC43、AC45、AC46）；改成用 `resetForm()`、`addSubtaskRow()`、`startAddSubtask()` 之後的預設值，不直接設 `''`，驗證要求不變 |
| R6 | 對一般任務新增第 1 個階段時，表單帶入原本的優先序和時長 | `useTaskForm.test.ts` 的 AC12「對一般任務新增第 1 個子任務時，表單預先填入原本的優先序和時長」 |

## 實作計畫

- 推斷放在 `PUT /manual-tasks/{task_id}` 的 router，在 `apply_change` 之前做（交易外），和新增階段一樣：交易可能重跑，Gemini 放在交易裡會重複呼叫、重複扣次數（ADR 0008）。
  1. 先讀任務（不是自己的或不存在時照現在回 404），決定要不要推斷：一般任務或子任務，而且這次 `priority` 或 `duration` 送了 `null`。主任務照現在的規則拿掉這兩個 `null`（需求 8）。
  2. 子任務先用這次的修改檢查截止日的階段限制（需求 11）。
  3. 一般任務：計次數，呼叫 `infer_missing_task_fields`，標題、描述、提示文字用這次的值，沒帶的用存著的值。
  4. 子任務：用現有的 `_fill_inferred_fields`（只推斷這個位置，它會計次數），把這次的修改套到這個階段後組成整條階段；推斷出優先序時呼叫 `adjust_inferred_priorities`，被調整的轉成 `priority_adjustments`。
  5. 推斷完的值與 `inferred_fields`、`inference_reason` 寫進這次的 `changes`，再交給 `apply_change`。判斷要不要改回未排程時比較的就是推斷完的值（需求 12），不用改 `scheduled_edit.py`。
- 交易裡照現有的 `check` 再檢查一次階段限制。別的請求剛好在推斷後改了相鄰階段，使調整後的值違反順序時，回 400。不在交易裡重新調整：調整後的值會和交易外判斷「要不要改回未排程」用的值不同，要連刪 Google 事件的決定一起重做；這種情況很少見，不值得。
- `ManualTaskUpdatedOut` 加 `priority_adjustments`（預設空清單），同步改 `frontend/types/manualTask.ts`。
- 前端：
  - `priorityItems` 加「交給 AI 判斷」選項。下拉選單的選項值不能是空字串，所以用一個代表「交給 AI」的值，送出時轉成 `null`；新增任務、建立時的階段列、新增階段的預設值改成它，`startAddSubtask` 帶入原本優先序時、任務沒有優先序也用它。任務本身、建立時的階段列、新增階段的表單三個選單都會有這個選項。
  - 前端所有用空字串判斷「交給 AI」的地方（送出時的 `|| null`、限流時要不要附提示、表單上方的提示）都改成判斷這個值。
  - 文字：優先序欄位的提示改成「不確定可選『交給 AI 判斷』」，placeholder 拿掉；上方說明框與提示文字欄位的「留空」改成「留空或選『交給 AI 判斷』」。
  - `onEdit`：這次送了 `null` 的欄位，而且回應的 `inferred_fields` 有值時，用建立任務的格式顯示 AI 補上的通知；子任務附上調整說明（沿用 `inferredStagesText`）。沒送 `null` 時不看 `inferred_fields`（需求 15）。原本的改回未排程等通知照樣顯示（需求 16）。
  - 失敗時：交給 AI 的欄位有值、而且是 429 時，附上「也可以自己填寫…」的提示，和建立任務一樣。
  - 新的提示：需求 13 的條件成立時顯示，`willReschedule` 與 `willRemoveEvent` 優先。`TaskEditModal.vue` 加這段提示。
- 規格與文件：
  - [issue-260-clear-due-date](issue-260-clear-due-date.md) 的狀態改成「部分被 [issue-260-reinfer-on-edit](issue-260-reinfer-on-edit.md) 取代（R1）」。
  - `useTaskForm.test.ts` 的 AC43 編輯限流案例：`fakeTask()` 沒有時長，照需求 10 會附提示而失敗；這個案例的任務補上時長，保留「兩個欄位都有值時，限流不附提示」的情境，有欄位交給 AI 的情境由這份的 AC7 測試。
  - 既有的 `test_issue_260_clear_due_date_r1_*` 兩個測試（送 `null` 保留原值）改寫成這份 AC10、AC11 的情境。
  - `docs/api.md` 的 `PUT /manual-tasks/{task_id}`：所需時長、優先序送 `null` 由 AI 推斷、計入 Gemini 次數、超過回 429；回應多 `priority_adjustments`。
  - `docs/architecture.md` 的 AI 說明：Gemini 在建立任務、新增階段、編輯時所需時長或優先序留空時呼叫。

## 測試對應

測試裡 Gemini 一律用 mock（照既有的 `infer_missing_task_fields`、`infer_missing_subtask_fields` monkeypatch 寫法）。

| AC / R | 測試位置 | 情境 | 預期 |
|---|---|---|---|
| AC1 | `frontend/tests/components/TaskEditModal.test.ts` | 打開優先序「高」的任務，選「交給 AI 判斷」後儲存；新增任務不改優先序就儲存；建立時的階段列與新增階段的選單 | 編輯送出 `priority: null`；新增時選單顯示「交給 AI 判斷」、送出 `priority: null`；三個選單都有這個選項 |
| AC2 | `backend/tests/integration/test_manual_task_api.py` | 時長 60、High 的一般任務，`PUT` 送新標題、`duration: null`、`priority: High`；mock 回 90 與理由 | 回 200；mock 收到新標題、存著的描述與提示文字；時長 90、High；`inferred_fields` 是 `["duration"]`；`inference_reason` 是 mock 的理由 |
| AC2 | `test_manual_task_api.py` | 一般任務送 `duration: null`、`priority: null`；mock 回 Low、30 | 兩個都是 mock 的值；`inferred_fields` 兩個欄位 |
| AC2 | `frontend/tests/composables/useTaskForm.test.ts` | 打開任務，清空時長後 `onEdit`，回應 `inferred_fields: ["duration"]`、`duration: 90` | 只有一則通知，標題「已儲存，AI 幫你補上 預估時長：90 分鐘」，說明是理由 |
| AC3 | `test_manual_task_api.py` | 讓 Gemini 用戶端丟錯（不 mock `infer_missing_task_fields` 本身），送兩個 `null` | 回 200；Medium、60；理由「AI 無法判斷，套用預設值」 |
| AC4 | `test_manual_task_api.py` | 主任務有標題與描述；階段 1 Medium、階段 2 Low；`PUT` 階段 2 送新標題與 `priority: null`；mock 推斷 High | mock 收到主任務的標題與描述、整條階段，推斷位置是階段 2，階段 2 是新標題；階段 2 是 Medium；`priority_adjustments` 一筆：這個階段、from High、to Medium、比較的是階段 1 |
| AC4 | `useTaskForm.test.ts` | 編輯子任務清空優先序，回應帶 `priority_adjustments` | 通知說明含「AI 判斷為「高」，但前一個階段「…」是「中」，已改成「中」」 |
| AC5 | `test_manual_task_api.py` | `inferred_fields` 是 `["duration"]`、有理由的任務只改標題 | 沒有呼叫 mock；次數沒增加；兩個欄位不變 |
| AC5 | `useTaskForm.test.ts` | 打開 `inferred_fields: ["duration"]` 的任務，只改標題後 `onEdit`，回應帶相同的 `inferred_fields` | 通知是「儲存成功」；沒有 AI 補上的通知 |
| AC6 | `test_manual_task_api.py` | 主任務送 `priority: null`、`duration: null` 與新標題 | 回 200；沒有呼叫 mock；次數沒增加 |
| AC7 | `test_manual_task_api.py` | 先用完 10 次，再送 `duration: null` | 回 429；任務文件不變；沒有呼叫 mock 與 Google |
| AC7 | `useTaskForm.test.ts` | 清空時長後 `onEdit`，後端回 429 | 通知說明是「也可以自己填寫優先度與所需時間後再送出」；Modal 仍開著 |
| AC8 | `test_manual_task_api.py` | 送兩個 `null` | 次數只增加 1 |
| AC9 | `test_manual_task_api.py` | 主任務截止日 1/10，子任務送 `duration: null`、`due_date` 1/20 | 回 400；沒有呼叫 mock；次數沒增加；任務文件不變 |
| AC10 | `test_manual_task_api.py` | 已排程、To Do、時長 60、High，只送 `duration: null`；mock 回 90 | `released` 是 true；Google 收到刪除；時長 90；事件編號是 `null` |
| AC10 | `test_manual_task_api.py` | 同樣的任務只送 `duration: null`；mock 回 60（改寫 `test_issue_260_clear_due_date_r1_*` 的一般任務測試） | `released` 是 false；沒有呼叫 Google；事件編號不變；時長 60 |
| AC11 | `test_manual_task_api.py` | 3 個階段已排程，優先序中、中、低；階段 2 送 `priority: null`；mock 推斷 Low（改寫 `test_issue_260_clear_due_date_r1_*` 的階段測試） | 階段 2 是 Low；階段 2、3 的事件刪除；`released_stages` 是階段 3；階段 1 不變 |
| AC11 | `test_manual_task_api.py` | 同上，mock 推斷 High | 階段 2 是 Medium；`released` 是 false；沒有呼叫 Google |
| AC12 | `TaskEditModal.test.ts` | 打開已排程、To Do 的任務；清空時長；填回原值；清空時長並改截止日期；清空時長並把狀態改成 Done（`scheduled_start` 在明天）；優先序選「交給 AI 判斷」 | 依序：「AI 重新推斷的值和原本不同時…」；沒有提示；「…任務回到排程清單。」；「儲存後會從 Google 日曆移除這個任務的時段」；「AI 重新推斷的值和原本不同時…」 |
| AC13 | `useTaskForm.test.ts` | 清空時長後 `onEdit`，回應 `released: true`、`inferred_fields: ["duration"]` | 兩則通知：AI 補上的、「已改回未排程，請重新產生排程建議」 |
| R4 | `test_manual_task_api.py` | 修改別人的任務，送 `duration: null` | 回 404；沒有呼叫 mock；次數沒增加；任務不變 |
