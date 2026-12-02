# 階段任務的成功提示說明 AI 補了什麼與理由

- 狀態：已核准
- 等級：一般（只改前端成功提示的文字、樣式與顯示時間；後端、API、資料都不動）
- 規格審查：有
- issue：[#117](https://github.com/Chen-Yihua/auto-scheduling-system/issues/117)
- PR：#205

## 簡短說明

建立階段任務、新增單一階段時，成功提示要像一般任務一樣，說明 AI 幫哪些階段補了哪些欄位、理由是什麼。優先序被自動調整過的階段，畫面上的值、調整說明和理由不能互相矛盾。

## 背景

issue：[#117](https://github.com/Chen-Yihua/auto-scheduling-system/issues/117)。

使用者建立任務時沒填優先權或預估時長，交給 AI 推斷。目前兩種任務的成功提示不一致：

- 一般任務：提示寫「已建立，AI 幫你補上 優先權：High、預估時長：60 分鐘」，說明文字是 AI 的理由（`frontend/composables/useTaskForm.ts` 的 `buildInferenceSummary`）。
- 建立階段任務：提示只寫「已建立主任務和 3 個階段」，不論有沒有 AI 補值都用 AI 樣式（藍色、sparkles 圖示）。有階段的優先序被自動調整時，說明文字第一行是「因後面階段比前面優先序高，已自動調整優先序：」，接著每個被調整的階段一行（同一檔案的 `buildStagedSummary`、`adjustedStagesText`，規則見 [issue-32 規格](issue-32-priority-adjustments.md) 需求 9～15）。提示沒說 AI 補了哪些階段的哪些欄位，也沒有理由。
- 新增單一階段：提示寫「已新增階段」，加上同樣的調整說明，用成功樣式（綠色勾勾）（同一檔案的 `onAddSubtask`）。

使用者因此不知道哪些值是 AI 填的、依據是什麼，只能打開每個階段看；而目前前端沒有任何畫面顯示 AI 的理由（`inference_reason`），打開也看不到。

後端已經把每個階段各自的 `inferred_fields`（AI 補的欄位）、`inference_reason` 存進資料庫，也放在回應的 `subtasks` 裡（`backend/routers/manual_task.py` 的 `_fill_inferred_fields`），只是前端沒用。新增單一階段的回應帶的是主任務的全部階段，沒有直接標出哪一個是這次新增的；只有新階段的優先序被調整時，`priority_adjustments` 裡的 `subtask_id` 是它的 id。

AI 推斷的優先序和前後階段衝突時會被自動調整（`backend/crud/manual_task.py` 的 `adjust_inferred_priorities`），但 `inference_reason` 不會跟著改。例如理由寫「期限很近，判斷為高」，實際值已經被調成「中」。

## 需求

### 標題與樣式

1. 建立階段任務時，有任何階段被列出（見需求 5），提示標題是「已建立主任務和 N 個階段，AI 幫 M 個階段補上欄位」：N 是回應裡的階段數，M 是被列出的階段數。
2. 建立階段任務時，沒有任何階段被列出，提示標題是「已建立主任務和 N 個階段」，沒有說明文字。
3. 新增單一階段時，有階段被列出，提示標題是「已新增階段，AI 幫你補上欄位」；沒有時是「已新增階段」，沒有說明文字。
4. 有階段被列出時，提示用 AI 樣式（`color: 'info'`、`icon: 'i-lucide-sparkles'`），並顯示 10 秒（`duration: 10000`）；沒有時用成功樣式（`color: 'success'`、`icon: 'i-lucide-check'`），顯示時間照預設。建立階段任務、新增單一階段都照這條。

### 列出哪些階段

5. 被列出的階段是：建立階段任務時，回應 `subtasks` 裡 `inferred_fields` 不是空的所有階段，依階段順序；新增單一階段時，只有這次新增的階段，而且它的 `inferred_fields` 不是空的。
6. 新增單一階段時，照順序判斷哪一個是這次新增的階段，找到就停：
   1. 回應的 `priority_adjustments` 有一筆的 `subtask_id` 在回應的 `subtasks` 裡：就是那個階段。
   2. 回應的 `subtasks` 裡，id 不在送出前已載入的這個主任務的階段裡的，剛好只有一個：就是那個階段。一般任務新增第 1 個階段時，送出前沒有階段。
   3. 都不符合：視為找不到，沒有階段被列出。

### 每個階段的段落

7. 每個被列出的階段寫一段，段落之間不空行，每一行用 `\n` 分隔。
8. 段落的第一行是「「<階段標題>」：<補上的欄位>」。補上的欄位依 `inferred_fields` 的順序用「、」連接，優先權寫「優先權：<值>」，預估時長寫「預估時長：<分鐘數> 分鐘」；值用回應裡那個階段目前的值。
9. 段落的第二行是「AI 的理由：<inference_reason>」；`inference_reason` 是空字串或沒有值時，沒有這一行。
10. 優先序在提示裡一律用中文（高、中、低），照 `frontend/utils/labels.ts` 的 `priorityLabel`。

### 被自動調整的階段

11. 被列出的階段在 `priority_adjustments` 裡有一筆，而且它目前的優先權等於那一筆的 `to_priority` 時，「優先權：<值>」後面緊接著括號寫出調整說明（寫法見需求 12、13）。
12. 比較的階段在回應的 `subtasks` 裡時，括號寫「（AI 判斷為「<from_priority>」，但<位置>「<比較的階段標題>」是「<to_priority>」，已改成「<to_priority>」）」：
    - 比較的階段在 `subtasks` 裡排在被調整的階段前面時，<位置>是「前一個階段」，否則是「後面的階段」。
    - 比較的階段標題用回應裡它目前的標題；「是「<to_priority>」」用 `to_priority`，不讀比較的階段目前的值，因為調整就是改成它當時的值。
13. 比較的階段不在回應的 `subtasks` 裡時，括號寫「（AI 判斷為「<from_priority>」，已自動調整為「<to_priority>」）」。
14. 被調整的階段目前的優先權不等於 `to_priority`（例如重送前在別的分頁改過）時，不寫括號，只寫「優先權：<目前的值>」。
15. 調整說明只出現在該階段的段落裡，不再另外顯示「因後面階段比前面優先序高，已自動調整優先序：」那一段。

### 一般任務

16. 一般任務的提示，優先權改用中文，例如「已建立，AI 幫你補上 優先權：高、預估時長：60 分鐘」。其他不變。

## 不做

- 不改後端存的 `inference_reason`：AI 的理由是自由文字，沒辦法可靠地改寫；改用需求 12 在畫面上寫出 AI 原本的判斷，讓理由對得上。
- 不在編輯畫面顯示 AI 的理由：目前沒有這個畫面，這次不新增。
- 不改後端回應格式來標出新增的階段：需求 6 在新階段被調整時一定找得到它。
- 這個分頁上次載入任務列表之後，別的分頁新增過這個主任務的階段，而且這次的新階段沒有被調整時（需求 6 第 3 步）：提示照沒有 AI 補值處理，不說明 AI 補了什麼。編輯視窗只在打開任務頁時載入任務列表，所以不只是同時送出才會發生，但要兩個分頁都在改同一個主任務的階段。
- 同一個 `Idempotency-Key` 重送前，使用者在別的分頁改過某個階段的優先權或時長時，提示仍會把它列為 AI 補的欄位，值顯示目前的值：編輯不會清掉 `inferred_fields`，一般任務重送時也是這樣。調整說明照需求 14 不顯示，所以不會和值矛盾。
- LLM 呼叫失敗時，每個 AI 補值的階段理由都是「AI 無法判斷，套用預設值」，照列，不合併成一句：情況少見，合併要另外判斷哪些理由相同。

## 假設

1. 顯示 10 秒是先用的值，開發者看到實際畫面後可以再調。滑鼠移到提示上時會暫停計時（Nuxt UI 的 toast 用 reka-ui，`pointermove`、`focusin` 會暫停）。

## 驗收條件

| # | 需求 | 條件 |
|---|---|---|
| AC1 | 1 | 建立 3 個階段、其中 2 個階段有 AI 補值時，標題是「已建立主任務和 3 個階段，AI 幫 2 個階段補上欄位」 |
| AC2 | 5、7、8、9 | 建立階段任務時，說明文字依階段順序只列有 AI 補值的階段，每段第一行是補上的欄位、第二行是 AI 的理由，段落之間不空行 |
| AC3 | 2、4 | 建立階段任務、所有階段都是使用者自己填齊時，標題是「已建立主任務和 N 個階段」，沒有說明文字，用成功樣式，不指定顯示時間 |
| AC4 | 4 | 建立階段任務、有階段被列出時，用 AI 樣式，顯示 10 秒 |
| AC5 | 8 | 一個階段只補了預估時長時，那一段第一行只寫「預估時長：<分鐘數> 分鐘」 |
| AC6 | 9 | 某個階段的 `inference_reason` 是空字串或沒有值時，那一段只有第一行 |
| AC7 | 11、12 | 比較的階段排在被調整的階段前面時，「優先權」後面的括號寫「但前一個階段「<標題>」是「<值>」」 |
| AC8 | 12 | 比較的階段排在被調整的階段後面時，括號寫「但後面的階段「<標題>」是「<值>」」 |
| AC9 | 15 | 有階段被調整時，說明文字不出現「因後面階段比前面優先序高，已自動調整優先序：」 |
| AC10 | 13 | 比較的階段不在回應的 `subtasks` 裡時，括號寫「（AI 判斷為「<值>」，已自動調整為「<值>」）」 |
| AC11 | 14 | 被調整的階段目前的優先權不等於 `to_priority` 時，「優先權：<目前的值>」後面沒有括號 |
| AC12 | 3、5、6 | 新增單一階段、新階段有 AI 補值時，標題是「已新增階段，AI 幫你補上欄位」，說明文字只列新階段，不列其他也有 `inferred_fields` 的既有階段 |
| AC13 | 4 | 新增單一階段、新階段有 AI 補值時，用 AI 樣式，顯示 10 秒 |
| AC14 | 3、4 | 新增單一階段、新階段是使用者自己填齊時，標題是「已新增階段」，沒有說明文字，用成功樣式 |
| AC15 | 6、11 | 新增單一階段、新階段的優先序被調整時，調整說明在新階段那一段的「優先權」後面 |
| AC16 | 6 | 一般任務新增第 1 個階段（變成主任務）、新階段有 AI 補值時，提示列出新階段 |
| AC17 | 6 | 新增單一階段、回應裡有 2 個送出前沒有的階段、而且 `priority_adjustments` 是空的時，標題是「已新增階段」，沒有說明文字 |
| AC18 | 6 | 新增單一階段、回應裡有 2 個送出前沒有的階段、`priority_adjustments` 指向其中一個時，提示列出那一個 |
| AC19 | 16 | 一般任務 AI 補了優先權時，標題寫「優先權：高」，不是「High」 |

## 實作計畫

程式只改 `frontend/composables/useTaskForm.ts`：

1. 把 `adjustedStagesText` 換成組段落的函式：輸入回應的 `subtasks`、要列出的階段、`priority_adjustments`，依需求 7～15 組說明文字；調整用 `subtask_id` 對到階段，前後位置用兩個階段在 `subtasks` 裡的索引比較（和現在的做法相同）。
2. `buildStagedSummary` 改用新函式，依需求 1、2 組標題，並回傳有沒有階段被列出，讓 `onSubmit` 依需求 4 選樣式與顯示時間。
3. `onAddSubtask` 送出前記下這個主任務已載入的階段 id，回應後依需求 6 找出新階段，依需求 3、4 組提示。
4. `buildInferenceSummary` 的優先權改用 `priorityLabel`。

另外：

- `frontend/tests/composables/useTaskForm.test.ts`：issue-32 的提示測試（斷言 `ADJUSTED_HEADER` 開頭的舊格式）改成新格式。這次是開發者決定改提示格式，不是配合錯誤的行為。一般任務測試裡斷言標題的部分，若用到優先權也改成中文。
- `docs/specs/issue-32-priority-adjustments.md`：「狀態」改成「部分被 [issue-117 規格](issue-117-staged-inference-toast.md) 取代（AC10、AC11、AC15）」。被取代的是它的需求 9、10、11、15。

## 測試對應

都在 `frontend/tests/composables/useTaskForm.test.ts`，用 mock 的 `$fetch` 回應，檢查 `toast.add` 收到的內容。說明文字用 `split('\n')` 比對整個陣列。

共用的建立階段任務回應 R1（3 個階段）：

- s1「蒐集資料」：`priority: 'High'`、`duration: 60`、`inferred_fields: ['priority', 'duration']`、`inference_reason: '資料量大'`
- s2「寫初稿」：`priority: 'Medium'`、`duration: 120`、`inferred_fields: []`
- s3「排版」：`priority: 'Medium'`、`duration: 30`、`inferred_fields: ['duration']`、`inference_reason: '排版通常很快'`
- `priority_adjustments: []`

| AC | 測試或驗證步驟 | 預期結果 |
|---|---|---|
| AC1 | 建立階段任務，回應 R1 | 標題「已建立主任務和 3 個階段，AI 幫 2 個階段補上欄位」 |
| AC2、AC5 | 同 AC1 | 說明文字 `['「蒐集資料」：優先權：高、預估時長：60 分鐘', 'AI 的理由：資料量大', '「排版」：預估時長：30 分鐘', 'AI 的理由：排版通常很快']` |
| AC3 | 回應 R1，但 3 個階段的 `inferred_fields` 都是 `[]` | 標題「已建立主任務和 3 個階段」；`description` 是 undefined；`color: 'success'`、`icon: 'i-lucide-check'`；沒有 `duration` |
| AC4 | 同 AC1 | `color: 'info'`、`icon: 'i-lucide-sparkles'`、`duration: 10000` |
| AC6 | 回應 R1，s1 的 `inference_reason: ''`、s3 的 `inference_reason: null` | 說明文字 `['「蒐集資料」：優先權：高、預估時長：60 分鐘', '「排版」：預估時長：30 分鐘']` |
| AC7、AC9 | 回應 2 個階段：s1「蒐集資料」`priority: 'Medium'`、`inferred_fields: []`；s2「寫初稿」`priority: 'Medium'`、`duration: 120`、`inferred_fields: ['priority', 'duration']`、`inference_reason: '期限很近'`；調整 s2 from High to Medium、比較 s1 | 說明文字 `['「寫初稿」：優先權：中（AI 判斷為「高」，但前一個階段「蒐集資料」是「中」，已改成「中」）、預估時長：120 分鐘', 'AI 的理由：期限很近']` |
| AC7 | AC7 的回應，但 s1「蒐集資料」的 `priority: 'High'`（重送前在別的分頁改過） | 第一行仍是「「寫初稿」：優先權：中（AI 判斷為「高」，但前一個階段「蒐集資料」是「中」，已改成「中」）、預估時長：120 分鐘」：比較的階段的值用 `to_priority` |
| AC8 | 回應 2 個階段：s1「蒐集資料」`priority: 'Medium'`、`inferred_fields: ['priority']`、`inference_reason: '可以慢慢來'`；s2「寫初稿」`priority: 'Medium'`、`inferred_fields: []`；調整 s1 from Low to Medium、比較 s2 | 說明文字 `['「蒐集資料」：優先權：中（AI 判斷為「低」，但後面的階段「寫初稿」是「中」，已改成「中」）', 'AI 的理由：可以慢慢來']` |
| AC10 | AC7 的回應，但調整的 `compared_subtask_id` 是 `'gone'` | 第一行「「寫初稿」：優先權：中（AI 判斷為「高」，已自動調整為「中」）、預估時長：120 分鐘」 |
| AC11 | AC7 的回應，但 s2 的 `priority: 'High'` | 第一行「「寫初稿」：優先權：高、預估時長：120 分鐘」 |
| AC12 | 編輯主任務 p1（已載入階段 a、b），在位置 2 新增；回應 a「階段一」`inferred_fields: ['priority']`、`inference_reason: '舊理由'`，new「插入的階段」`duration: 45`、`inferred_fields: ['duration']`、`inference_reason: '中等份量'`，b「階段二」`inferred_fields: []`；`priority_adjustments: []` | 標題「已新增階段，AI 幫你補上欄位」；說明文字 `['「插入的階段」：預估時長：45 分鐘', 'AI 的理由：中等份量']` |
| AC13 | 同 AC12 | `color: 'info'`、`icon: 'i-lucide-sparkles'`、`duration: 10000` |
| AC14 | AC12 的回應，但 new 的 `inferred_fields: []` | 標題「已新增階段」；`description` 是 undefined；`color: 'success'`、`icon: 'i-lucide-check'`；沒有 `duration` |
| AC15 | AC12 的回應，但 new `priority: 'Medium'`、`inferred_fields: ['priority', 'duration']`，a 的 `priority: 'Medium'`；調整 new from High to Medium、比較 a | 說明文字第一行「「插入的階段」：優先權：中（AI 判斷為「高」，但前一個階段「階段一」是「中」，已改成「中」）、預估時長：45 分鐘」 |
| AC16 | 編輯一般任務 t1（沒有階段）新增第 1 個階段；回應 1 個階段 new「第一步」`priority: 'Low'`、`inferred_fields: ['priority']`、`inference_reason: '不急'` | 標題「已新增階段，AI 幫你補上欄位」；說明文字 `['「第一步」：優先權：低', 'AI 的理由：不急']` |
| AC17 | AC12 的回應，再加一個送出前沒有的階段 other（`inferred_fields: ['duration']`）；`priority_adjustments: []` | 標題「已新增階段」；`description` 是 undefined；`color: 'success'`、`icon: 'i-lucide-check'`；沒有 `duration` |
| AC18 | AC15 的回應，再加一個送出前沒有的階段 other（`inferred_fields: ['duration']`） | 說明文字 `['「插入的階段」：優先權：中（AI 判斷為「高」，但前一個階段「階段一」是「中」，已改成「中」）、預估時長：45 分鐘', 'AI 的理由：中等份量']` |
| AC19 | 一般任務回應 `inferred_fields: ['priority']`、`priority: 'High'` | 標題「已建立，AI 幫你補上 優先權：高」 |

## 修改紀錄

| 日期 | 修改 | 原因 | 確認者 |
|---|---|---|---|

## 請你決定

無
