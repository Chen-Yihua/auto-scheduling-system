# AI 推斷階段優先序時參考前後階段

- 狀態：已核准
- 等級：一般（只改送給 AI 的 prompt 內容與推斷函式的參數；不碰資料一致性、權限、外部同步，階段標題本來就會送給 Gemini）
- 規格審查：沒有（問答的決定只影響這次新增的 prompt 內容，沒有改變既有的優先序檢查與事後調整規則，也沒有待決定的事）
- issue：[#115](https://github.com/Chen-Yihua/auto-scheduling-system/issues/115)
- PR：[#232](https://github.com/Chen-Yihua/auto-scheduling-system/pull/232)

## 簡短說明

AI 推斷階段的優先序時，讓 AI 知道「後面的階段優先序不能高於前面的階段」，並看到整條階段裡其他階段的優先序，減少事後自動調整。

## 背景

[#115](https://github.com/Chen-Yihua/auto-scheduling-system/issues/115)：AI 推斷的階段優先序常和前後階段衝突，系統只能事後調整，使用者看到的優先序和 AI 寫的理由（`inference_reason`）對不上。

例：使用者建立「期末報告」，階段 1「蒐集資料」填「中」，階段 2「寫初稿」沒填。AI 推斷階段 2 是「高」，理由寫「最花時間、最重要」；系統把它調成「中」，並在建立成功的提示說明有階段被調整。

現況：

- 子任務推斷用 `SUBTASK_FIELD_INFERENCE_PROMPT`（`backend/prompts/task_inference.py`），只寫階段「依序進行」，沒寫優先序的先後限制。
- `_fill_inferred_fields`（`backend/routers/manual_task.py`）只把缺優先序或缺時長的階段交給 `infer_missing_subtask_fields`（`backend/services/task_inference.py`），AI 看不到使用者已填好優先序的其他階段。
- 「新增階段」時，AI 只看得到新的那一個階段，看不到既有的前後階段。
- 事後調整由 `adjust_inferred_priorities`（`backend/crud/manual_task.py`，[staged-tasks](staged-tasks.md) AC6）負責。優先序檢查 `validate_stage_priorities` 比對整條階段，已完成的階段也算在內。

## 需求

### prompt 的內容

1. 子任務推斷的 prompt 寫明：後面的階段優先序不能高於前面的階段（High > Medium > Low）。
2. prompt 依階段順序列出整條階段，包括已完成的階段。
3. 不需要推斷的階段只列標題和優先序。
4. 需要推斷的階段（缺優先序或缺時長）列標題、描述、提醒，並標出要推斷；使用者已填優先序、只缺時長的，也列出使用者填的優先序。
5. AI 只回傳需要推斷的階段，依階段順序每個一筆。

### 適用的流程

6. 「建立主任務＋階段」與「新增階段」都照需求 1–5 組 prompt，各自仍只呼叫 AI 一次。

## 不做

- 不改 `adjust_inferred_priorities` 與 `validate_stage_priorities`：AI 仍可能回傳衝突的值，事後調整保留當作保底。
- AI 答錯時不重問：會多花 LLM 呼叫與時間，也不保證會對（issue 已討論）。
- AI 照整條階段的數量回傳時，不猜哪幾筆對應要推斷的階段，照筆數不符處理，全部套用預設值：猜錯時值會填到錯的階段，使用者看不出來；套用預設值至少會提示「AI 無法判斷」。
- 不需要推斷的階段不送描述和提醒：AI 判斷先後只需要標題和優先序，不多送使用者的資料。

## 驗收條件

### AI 推斷時知道規則和前後階段的優先序

| # | 需求 | 條件 |
|---|---|---|
| AC1 | 1 | 組出的子任務推斷 prompt 含有「後面的階段優先序不能高於前面的階段」的規則，並寫出 High > Medium > Low |
| AC2 | 2、3、4、5、6 | 建立主任務＋階段，部分階段缺優先序或時長：AI 只被呼叫一次；prompt 依階段順序列出整條階段，不需要推斷的階段只有標題和優先序，需要推斷的階段有標題、描述、提醒並標出要推斷，使用者已填的優先序也列出；AI 回傳的每一筆依序填到需要推斷的階段，使用者填的優先序不被 AI 的值取代 |
| AC3 | 2、3、5、6 | 對既有主任務新增一個缺優先序的階段：prompt 依階段順序列出插入後的整條階段，包括已完成的階段；原本的階段只有標題和優先序，新的階段在插入的位置並標出要推斷；AI 回傳的那一筆填到新的階段 |

### 回歸保證

| # | 既有行為 | 保護它的測試 |
|---|---|---|
| R1 | AI 回傳的優先序仍和前後階段衝突時，照 staged-tasks AC6 調整，並回傳調整清單 | `tests/unit/test_manual_task_router.py::test_ac6_inferred_priority_higher_than_previous_stage_is_lowered_and_reported`、`::test_ac6_inferred_priority_lower_than_user_filled_next_stage_is_raised`、`tests/unit/test_manual_task_crud.py` 的 `adjust_inferred_priorities` 測試、`tests/integration/test_manual_task_api.py` 使用 `_adjusting_inference` 的測試。假推斷函式改成新的參數，驗證內容不變 |
| R2 | AI 呼叫失敗、格式錯誤、筆數不符、有值不合法時，需要推斷的階段全部套用預設值（Medium、60 分鐘） | `tests/unit/test_task_inference.py::test_ac5_any_failure_falls_back_to_defaults_for_all_subtasks`，改成新的參數；「筆數不符」的情境改成 3 個階段、只有 1 個要推斷、AI 回傳 3 筆（照整條階段的數量回傳），確認筆數是和需要推斷的階段比 |
| R3 | 沒有階段需要推斷時不呼叫 AI | `tests/unit/test_task_inference.py::test_no_subtask_needs_inference_does_not_call_gemini`，改成新的參數 |

## 實作計畫

- `backend/services/task_inference.py`：`infer_missing_subtask_fields` 改成接收整條階段，以及需要推斷的階段位置；回傳依那些位置的順序。筆數檢查改成和需要推斷的階段數比。
- `backend/prompts/task_inference.py`：
  - `SUBTASK_FIELD_INFERENCE_PROMPT` 加上優先序的先後規則；說明列表是整條階段、只回傳標出要推斷的階段。
  - `SUBTASK_LINE` 拆成「不需要推斷」與「需要推斷」兩種行。優先序沿用 `High`／`Medium`／`Low`，和 AI 輸出的值一致；需要推斷的階段沒填優先序時寫「（待推斷）」。
- `backend/routers/manual_task.py`：`_fill_inferred_fields` 把整條階段交給推斷函式。建立時整條就是這次的子任務；新增階段時整條是插入新階段後的 `chain`，只推斷新的階段。
- 測試：
  - 改 `tests/unit/test_task_inference.py` 既有的 AC5 測試的參數。
  - 改 `tests/unit/test_manual_task_router.py`、`tests/integration/test_manual_task_api.py` 的假推斷函式參數。
  - 新增下面「測試對應」的測試，測試名稱與 docstring 的 AC 編號寫 `issue-115-stage-priority-prompt`。
  - R2、R3 的既有測試改到時，名稱與 docstring 的 AC 編號補上規格名 `staged-tasks`（例如 `staged-tasks AC5`）。
- 不用改 `docs/api.md`、`docs/architecture.md`、`frontend/types/`：endpoint 與回應格式都不變。

## 測試對應

測試資料 S：3 個階段，依序是「High、有填時長」「優先序和時長都沒填」「Low、有填時長」，每個階段都有描述和提醒。

### AC1：`tests/unit/test_task_inference.py`

| 情境 | 預期 |
|---|---|
| 用 S 組 prompt | prompt 含「後面的階段優先序不能高於前面的階段」與 High > Medium > Low |

### AC2：`tests/unit/test_task_inference.py`

| 情境 | 預期 |
|---|---|
| 用 S 組 prompt | 3 個階段依序列出；階段 1、3 沒有描述和提醒；階段 2 有描述和提醒，並標出要推斷；回傳 1 筆 |
| S 的階段 3 時長改成沒填（優先序仍是 Low） | 階段 3 列出 Low，並標出要推斷；回傳 2 筆 |
| 3 個階段都沒填優先序和時長 | 3 個都標出要推斷；回傳 3 筆 |
| 只有 1 個階段，優先序和時長都沒填 | prompt 只列這個階段，並標出要推斷；回傳 1 筆 |
| 階段用建立主任務時的輸入格式產生：第 1 個 High、有填時長；第 2 個 Low、時長沒填 | 兩個階段的優先序寫成 `High`／`Low`，prompt 不含 `PriorityEnum` |

### AC2：`tests/unit/test_manual_task_router.py`

| 情境 | 預期 |
|---|---|
| 用 S 建立 | 假推斷函式收到整條 3 個階段與位置 [1]；階段 2 的優先序和時長是推斷的值；階段 1、3 不變 |
| 某個階段填了優先序、沒填時長，假推斷回傳不同的優先序 | 優先序維持使用者填的值；時長是推斷的值；`inferred_fields`（記錄哪些欄位是 AI 推斷的）只有 duration |
| 第 1 個和最後一個要推斷、中間填 Medium，假推斷對兩個位置回傳不同的值 | 假推斷函式收到位置 [0, 2]；兩個值各自填到第 1 個和最後一個階段，沒有對調 |

### AC3：`tests/unit/test_manual_task_router.py`

| 情境 | 預期 |
|---|---|
| 主任務有 2 個階段（High、Low），在位置 2 新增 | 假推斷函式收到原階段 1、新階段、原階段 2，與位置 [1]；新的階段拿到推斷的值 |
| 主任務有已完成的階段 | 已完成的階段出現在假推斷函式收到的整條階段裡 |
| 插在最前面（位置 1） | 假推斷函式收到位置 [0]；新的階段排第 1 個 |
| 沒指定位置（預設放最後） | 假推斷函式收到最後一個位置；新的階段排最後 |
| 對一般任務新增第 1 個階段（任務轉成主任務） | 假推斷函式收到只有新階段的整條階段與位置 [0]；新的階段拿到推斷的值 |
