# 調整限流次數並補上限流的驗收條件

- 狀態：已核准
- 等級：高風險（改變多個 endpoint 防濫用的限流保護，包括計算次數的單位，屬於「其他安全性」；Gemini 的計次涉及同時送達的請求）
- 規格審查：有
- issue：[#100](https://github.com/Chen-Yihua/auto-scheduling-system/issues/100)、[#122](https://github.com/Chen-Yihua/auto-scheduling-system/issues/122)
- PR：[#197](https://github.com/Chen-Yihua/auto-scheduling-system/pull/197)

## 簡短說明

會呼叫外部服務的 endpoint 改用新的限流次數：外部平台同步、帳號連結、Gemini 改成每小時 10 次，Google 日曆相關的改成每分鐘 10 次。有登入的請求改成依使用者計算次數。被限流時告訴使用者大約要等幾分鐘。另外為「平台讀取不限流」與「定時同步每小時 5 次」補上驗收條件和穩定的測試。

## 背景

- [#100](https://github.com/Chen-Yihua/auto-scheduling-system/issues/100)：「平台 `GET` 不限流」與「`POST /internal/scheduled-sync` 每小時 5 次」只寫在 [issue-13 規格](issue-13-scheduled-sync.md)的實作計畫第 3、5 點，沒有驗收條件。之後被改掉時，審查不會當成違反需求。
  - 定時同步的限流測試讀 slowapi 的內部屬性 `_route_limits`（[test_scheduled_sync_router.py:97-101](../../backend/tests/unit/test_scheduled_sync_router.py#L97-L101)），slowapi 改版時可能失效。
  - 平台 `GET` 不限流的測試只測 Moodle 連打 7 次（[test_platform_sync_api.py:167](../../backend/tests/integration/test_platform_sync_api.py#L167)）。
- [#122](https://github.com/Chen-Yihua/auto-scheduling-system/issues/122)：排程相關的 API 可能呼叫 Google Calendar API（有事件或沒有快取時），但沒有限流。單一使用者一直重新整理排程頁，或用腳本反覆呼叫，就可能用完專案共用的 Google API 額度，讓其他使用者的排程也失敗。
- 現在的限流（`docs/api.md`）：

  | Endpoint | 現在 | 會呼叫 |
  |---|---|---|
  | `POST /github/sync`、`/jira/sync`、`/moodle/sync` | 10、30、5 次/分 | 外部平台 |
  | `POST /users/me/linked-accounts/`、`PATCH /users/me/linked-accounts/{platform}` | 10 次/分 | 外部平台（驗證憑證、連結後同步一次） |
  | `POST /manual-tasks/`、`POST /manual-tasks/{id}/subtasks` | 20 次/分 | Gemini（只在有欄位沒填時） |
  | `POST /webhook`（PR 摘要機器人） | 30 次/分 | Gemini（只在 `opened` 事件）、GitHub、Discord |
  | `POST /internal/scheduled-sync` | 5 次/時 | 所有外部平台 |
  | 排程、Google 日曆、刪除任務共 8 個（見需求 13） | 無 | Google |

- 計算次數的單位：有 `Authorization` header 時，依整個 header 的雜湊計算，否則依來源 IP（[rate_limit.py:16-24](../../backend/core/rate_limit.py#L16-L24)）。Clerk 的登入 token 大約每 60 秒換一次，token 一換次數就從 0 開始，所以同一個使用者實際上擋不住。後端測試的假登入（`logged_in_user`）不帶 header，次數依 IP 計算，所以測不出來。
- 每個 endpoint 各自計算次數。沒設定 `REDIS_URL` 時，次數存在記憶體，多個 Cloud Run instance 各算各的。
- 帶子任務建立時，主任務不能填優先度與所需時間（[manual_task.py:85-86](../../backend/routers/manual_task.py#L85-L86)）；缺欄位的子任務一起呼叫 Gemini 一次（[manual_task.py:58-66](../../backend/routers/manual_task.py#L58-L66)）。相同 `Idempotency-Key` 重送時，先找已存在的任務，找到就直接回傳。
- PR 摘要機器人呼叫 Gemini 失敗時，不送 Discord，PR 留言寫「⚠️ 自動摘要產生失敗，請人工確認此次變更內容。」（[pr_review_webhook.py:178-179](../../backend/routers/pr_review_webhook.py#L178-L179)）。合併到 `main` 的通知是另一條路徑，不呼叫 Gemini。
- 被限流時後端回 429 `RATE_LIMITED`，`detail` 是「請求太頻繁，請稍後再試」。前端的標題是「請求太頻繁，請稍後再試」（[errorMessages.ts:28-30](../../frontend/utils/errorMessages.ts#L28-L30)）。toast 的說明有兩種做法：
  - `describeError` 不附加限流的 `detail`。
  - 建立任務、新增階段（[useTaskForm.ts:195-202](../../frontend/composables/useTaskForm.ts#L195-L202)）和排程精靈的「儲存排序失敗」「更新任務失敗」（`useScheduleWizard.ts`）直接把 `detail` 當說明；排程精靈沒有 `detail` 時說明是「伺服器暫時發生錯誤，請稍後再試一次」。
- 上限改成以小時計算後，使用者可能要等快一小時，畫面卻只說「稍後」。
- 外部服務限流時，後端把對方回的秒數 `Retry-After` 原樣轉給前端，可能是 0（`core/errors.py`）。CORS 已經讓前端讀得到 `Retry-After`（[main.py:73](../../backend/main.py#L73)）。
- 排程頁打開時各呼叫 `GET /oauth/calendars` 與 `GET /schedule/removed-events` 一次（[schedule.vue:72-82](../../frontend/pages/schedule.vue#L72-L82)）；首頁、帳號設定也會呼叫 `GET /oauth/calendars`。
- E2E 測試啟動真的後端，限流是開著的（[e2eConfig.ts:97-120](../../frontend/tests/e2e/support/e2eConfig.ts#L97-L120)）；後端測試則用 `DISABLE_RATE_LIMIT=true` 關掉限流（`backend/tests/conftest.py`）。

## 需求

**計算次數的單位**

1. 有 Clerk 登入的請求，依 Clerk 使用者 id 計算次數，不論用的是哪個 token。
2. 沒有 Clerk 登入的請求（定時同步、PR 摘要機器人）照現在計算：有 `Authorization` header 依 header 的雜湊，否則依來源 IP。

**不限流的讀取與定時同步**

3. 平台 `GET`（`/github/issues`、`/jira/issues`、`/moodle/assignments`）不限流。
4. `POST /internal/scheduled-sync` 維持每小時 5 次。
5. 定時同步被限流時，不同步任何帳號。

**外部平台與帳號連結**

6. `POST /github/sync`、`POST /jira/sync`、`POST /moodle/sync` 每個使用者每小時各 10 次。
7. `POST /users/me/linked-accounts/`、`PATCH /users/me/linked-accounts/{platform}` 每個使用者每小時各 10 次。

**建立任務的 Gemini**

8. `POST /manual-tasks/`、`POST /manual-tasks/{id}/subtasks` 維持每分鐘 20 次。
9. 另外，會呼叫 Gemini 的請求每個使用者每小時 10 次，兩個 endpoint 共用這 10 次。
10. 會呼叫 Gemini 的請求是：
    - 不帶子任務時，任務沒填優先度或所需時間。
    - 帶子任務時，任何一個子任務沒填優先度或所需時間；整批只算一次。
    - 新增階段時，新的階段沒填優先度或所需時間。
11. 在決定要呼叫 Gemini 之前計算次數。之後的步驟失敗，次數不退回。
12. 超過第 9 條時，回 429 `RATE_LIMITED`，不呼叫 Gemini，不建立任務。

**Google 日曆**

13. 下面 8 個 endpoint 每個使用者每分鐘各 10 次：`POST /schedule/suggest`、`POST /schedule/confirm`、`GET /schedule/removed-events`、`POST /schedule/removed-events/resolve`、`POST /schedule/tasks/reschedule`、`DELETE /manual-tasks/{id}`、`POST /oauth/callback`、`GET /oauth/calendars`。
14. 被第 13 條限流時，不呼叫 Google。

**PR 摘要機器人**

15. `POST /webhook` 維持每分鐘 30 次。
16. 另外，`opened` 事件每小時 10 次，所有 PR、所有來源 IP 一起計算。其他事件不算。
17. 超過第 16 條時，照 Gemini 失敗的處理：不呼叫 Gemini，不送 Discord，PR 留言寫「⚠️ 自動摘要產生失敗，請人工確認此次變更內容。」。

**被限流時的畫面**

18. 本系統限流回的 429 帶 `Retry-After`，值是距離可以再呼叫的秒數，至少 1。
19. 用限流標題的畫面（`getFriendlyErrorTitle`）收到帶 `Retry-After` 的 `RATE_LIMITED` 時，`Retry-After` 是正整數就顯示「請求太頻繁，請在約 N 分鐘後再試」，N 是秒數除以 60 無條件進位。
20. `Retry-After` 是 0、沒帶或不是整數時，照現在顯示「請求太頻繁，請稍後再試」。沒有 `error_code` 的 429（不是本後端回的）不論有沒有 `Retry-After`，也照現在顯示。
21. 建立任務、新增階段、編輯任務、刪除任務（`useTaskForm` 的錯誤提示）與排程精靈的「儲存排序失敗」「更新任務失敗」被限流時，toast 的說明不顯示後端的 `detail`，也不顯示「伺服器暫時發生錯誤」。
22. 建立任務、新增階段被限流，而且送出的內容有優先度或所需時間沒填時，toast 的說明顯示「也可以自己填寫優先度與所需時間後再送出」。

## 不做

- 不改 `POST /users/webhook/clerk` 的限流（現在沒有）：Clerk 呼叫時會先驗證 svix 簽章，簽章錯誤不碰資料庫。
- 不改只讀寫資料庫的 endpoint（現在都沒有限流）。
- 不處理多個 Cloud Run instance 各算各的次數：要靠設定 `REDIS_URL`，這次不改部署。
- 不改 `useUserSync` 的限流訊息：`POST /users/` 不在這次範圍，訊息維持「請稍後再重新整理頁面」。
- 不改其他沒用限流標題的畫面（例如已刪除事件的查詢失敗、重新排程的結果提示、行事曆自動查詢）：它們有自己的文字，不顯示限流標題。
- 不新增 `error_code`：超過第 9 條時用現有的 `RATE_LIMITED`（ADR 0005：不為單一情況新增 `error_code`）。前端因此分不出是被 20 次/分還是 Gemini 的 10 次/時擋下，第 22 條改用「有沒有欄位沒填」判斷要不要提示。

## 假設

1. 第 19 條也套用在外部服務（例如 Google）限流、帶 `Retry-After` 的回應：前端看到的都是 `RATE_LIMITED`，訊息的意思相同。
2. E2E 的後端關掉限流，和後端測試相同：E2E 不測限流，而新的上限可能被 E2E 自己的請求用完。
3. 第 1 條改變所有現有限流的計算單位，包括維持不變的建立任務 20 次/分：同一個使用者的不同 token 原本各算各的，改成合併計算。正常使用一次只有一個 token，不受影響。

## 已接受的風險

- 兩個相同 `Idempotency-Key` 的建立任務請求同時送達（例如前端在第一個還沒處理完時重送），兩個都會在呼叫 Gemini 前計算次數，算兩次。發生機率低，代價是使用者少一次額度。

## 驗收條件

**計算次數的單位**

| # | 需求 | 條件 |
|---|---|---|
| AC1 | 1 | 在同一個使用者用兩個不同的 token 合計呼叫 `POST /github/sync` 11 次時，第 11 次要回 429 |
| AC2 | 1 | 在兩個不同的使用者各呼叫 `POST /github/sync` 10 次時，每一次都要回 200 |
| AC3 | 2 | 在用兩個不同的密鑰各呼叫 `POST /internal/scheduled-sync` 5 次時，每一次都不能回 429 |
| AC48 | 1 | 在 Clerk 登入驗證（`get_current_clerk_user`）成功時，限流計算次數的單位要是該使用者的 id |

**不限流的讀取與定時同步**

| # | 需求 | 條件 |
|---|---|---|
| AC4 | 3 | 在同一個使用者一分鐘內呼叫平台 `GET` 11 次時（三個平台各自測），每一次都要回 200 |
| AC5 | 4 | 在一小時內用同一個密鑰呼叫 `POST /internal/scheduled-sync` 時，前 5 次要回 200 |
| AC6 | 4 | 在一小時內用同一個密鑰第 6 次呼叫 `POST /internal/scheduled-sync` 時，要回 429 `RATE_LIMITED` |
| AC7 | 5 | 在第 6 次呼叫定時同步被限流時，系統不能同步任何帳號 |

**外部平台與帳號連結**

| # | 需求 | 條件 |
|---|---|---|
| AC8 | 6 | 在同一個使用者一小時內呼叫 `POST /{platform}/sync` 時，前 10 次要回 200（三個平台各自測） |
| AC9 | 6 | 在同一個使用者一小時內第 11 次呼叫 `POST /{platform}/sync` 時，要回 429 `RATE_LIMITED`（三個平台各自測） |
| AC10 | 6 | 在同一個使用者用完 `POST /github/sync` 的 10 次後，呼叫 `POST /jira/sync` 要回 200 |
| AC11 | 7 | 在同一個使用者一小時內第 11 次呼叫 `POST /users/me/linked-accounts/` 時，要回 429 `RATE_LIMITED` |
| AC12 | 7 | 在同一個使用者一小時內第 11 次呼叫 `PATCH /users/me/linked-accounts/{platform}` 時，要回 429 `RATE_LIMITED` |

**建立任務的 Gemini**

| # | 需求 | 條件 |
|---|---|---|
| AC13 | 9、12 | 在同一個使用者一小時內第 11 次送出沒填優先度的建立任務請求時，要回 429 `RATE_LIMITED` |
| AC14 | 12 | 在 AC13 被限流時，不能呼叫 Gemini |
| AC15 | 12 | 在 AC13 被限流時，資料庫不能新增任務 |
| AC16 | 10 | 在同一個使用者已用完 10 次後，送出優先度與所需時間都填了的建立任務請求，要回 201 |
| AC17 | 10 | 在送出 10 次優先度與所需時間都填了的建立任務請求後，送出沒填優先度的請求，要回 201，並呼叫 Gemini |
| AC18 | 10 | 在一小時內送出 10 次、每次帶 3 個沒填優先度的子任務的建立請求時，10 次都要回 201 |
| AC19 | 10 | 在 AC18 之後送出第 11 次帶子任務、有子任務沒填優先度的建立請求時，要回 429 |
| AC20 | 10 | 在已用完 10 次後，送出所有子任務都填了兩個欄位的建立請求，要回 201 |
| AC49 | 10 | 在已用完 10 次後，新增優先度與所需時間都填了的階段，要回 201 |
| AC21 | 9 | 在一小時內用 `POST /manual-tasks/` 和 `POST /manual-tasks/{id}/subtasks` 合計送出 10 次會呼叫 Gemini 的請求後，第 11 次（不論哪個 endpoint）要回 429 |
| AC22 | 10 | 在用相同 `Idempotency-Key` 依序重送已成功的建立任務請求時，重送不能算進次數 |
| AC23 | 11 | 在呼叫 Gemini 之後驗證失敗（例如使用者自己填的階段優先序不合法，回 400）時，這次仍要算進次數 |
| AC24 | 8 | 在同一個使用者一分鐘內第 21 次呼叫 `POST /manual-tasks/`（兩個欄位都填）時，要回 429 |
| AC25 | 9 | 在 `DISABLE_RATE_LIMIT=true` 時，送出 11 次沒填優先度的建立任務請求，每一次都要回 201 |

**Google 日曆**

| # | 需求 | 條件 |
|---|---|---|
| AC26 | 13 | 在同一個使用者一分鐘內第 11 次呼叫需求 13 的任一個 endpoint 時，要回 429 `RATE_LIMITED`（8 個 endpoint 各自測） |
| AC27 | 14 | 在 AC26 被限流時，不能呼叫 Google |
| AC28 | 13 | 在同一個使用者用完 `POST /schedule/suggest` 的 10 次後，呼叫 `GET /schedule/removed-events` 不能回 429 |
| AC29 | 13 | 在同一個使用者一分鐘內打開排程頁（`GET /oauth/calendars`、`GET /schedule/removed-events`）、產生建議、確認排程各一次時，每一次都不能回 429 |

**PR 摘要機器人**

| # | 需求 | 條件 |
|---|---|---|
| AC30 | 16、17 | 在一小時內收到第 11 個 `opened` 事件時，不能呼叫 Gemini |
| AC31 | 17 | 在 AC30 的情況下，不能送 Discord |
| AC32 | 17 | 在 AC30 的情況下，PR 留言要是「⚠️ 自動摘要產生失敗，請人工確認此次變更內容。」 |
| AC33 | 16 | 在一小時內已收到 10 個 `opened` 事件後，收到已合併到 `main` 的 `closed` 事件時，Discord 要收到合併通知 |
| AC34 | 16 | 在 `opened` 事件來自不同的來源 IP 時，仍要一起算進每小時 10 次 |
| AC35 | 15 | 在同一個來源 IP 一分鐘內第 31 次呼叫 `POST /webhook` 時，要回 429 |

**被限流時的畫面**

| # | 需求 | 條件 |
|---|---|---|
| AC36 | 18 | 在每小時的限流（`POST /github/sync`）回 429 時，`Retry-After` 要是 1 到 3600 之間的整數 |
| AC37 | 18 | 在每分鐘的限流（`POST /schedule/suggest`）回 429 時，`Retry-After` 要是 1 到 60 之間的整數 |
| AC38 | 18 | 在建立任務超過 Gemini 的次數回 429 時，`Retry-After` 要是 1 到 3600 之間的整數 |
| AC39 | 19 | 在前端收到 `Retry-After: 61` 的 `RATE_LIMITED` 時，標題要是「請求太頻繁，請在約 2 分鐘後再試」 |
| AC40 | 19 | 在前端收到 `Retry-After: 30` 的 `RATE_LIMITED` 時，標題要是「請求太頻繁，請在約 1 分鐘後再試」 |
| AC41 | 20 | 在前端收到 `Retry-After: 0`、沒帶 `Retry-After`、或 `Retry-After` 是日期格式的 `RATE_LIMITED` 時，標題要是「請求太頻繁，請稍後再試」 |
| AC42 | 20 | 在前端收到沒有 `error_code`、帶 `Retry-After: 120` 的 429 時，標題要是「請求太頻繁，請稍後再試」 |
| AC43 | 21 | 在建立任務收到 `RATE_LIMITED` 時，toast 的說明不能包含後端的 `detail` |
| AC50 | 21 | 在刪除任務收到 `RATE_LIMITED` 時，toast 的說明不能包含後端的 `detail` |
| AC44 | 21 | 在排程精靈「儲存排序失敗」「更新任務失敗」收到 `RATE_LIMITED` 時，toast 的說明不能包含後端的 `detail` 或「伺服器暫時發生錯誤」 |
| AC45 | 22 | 在建立任務時沒填優先度、收到 `RATE_LIMITED` 時，toast 的說明要是「也可以自己填寫優先度與所需時間後再送出」 |
| AC46 | 22 | 在新增階段時沒填所需時間、收到 `RATE_LIMITED` 時，toast 的說明要是「也可以自己填寫優先度與所需時間後再送出」 |
| AC47 | 22 | 在建立任務時兩個欄位都填了、收到 `RATE_LIMITED` 時，toast 不能有說明 |
| AC51 | 22 | 在新增階段時兩個欄位都填了、收到 `RATE_LIMITED` 時，toast 不能有說明 |

## 實作計畫

1. **計算次數的單位（需求 1、2）**：
   - `core/security.py` 的 `get_current_clerk_user` 驗證成功後，把 Clerk 使用者 id 存進 `request.state`。
   - `core/rate_limit.py` 的 `rate_limit_key` 先看 `request.state` 有沒有使用者 id，有就用 `user:<id>`；沒有才照現在的 header 雜湊或 IP。slowapi 在 FastAPI 解析完 dependency 之後才檢查限流，所以讀得到。
   - 測試的 `logged_in_user`（`backend/tests/conftest.py`）改成同樣把使用者 id 存進 `request.state`，否則 integration 測試仍依 IP 計算，測不出需求 1。
2. **限流次數**：
   - `platforms/github.py`、`jira.py`、`moodle.py` 的 `rate_limit` 改成 `"10/hour"`。
   - `routers/linked_account.py` 兩個 endpoint 改成 `"10/hour"`。
   - 需求 13 的 8 個 endpoint 加上 `@limiter.limit("10/minute")`（`schedule.py`、`manual_task.py`、`google_calendar.py`），並加上 slowapi 要求的 `request: Request` 參數。
3. **Gemini 的次數（需求 9～12、16、17）**：只在真的要呼叫 Gemini 時才計算，所以不能用 endpoint 的 decorator。在 `core/rate_limit.py` 加一個函式，用 `limiter.limiter.hit` 對指定的 key 計算次數，和 endpoint 的限流共用同一個儲存位置。`limiter.enabled` 是 false 時不計算（AC25）。
   - 建立任務：key 是 `gemini-task:<使用者 id>`，兩個 endpoint 共用。放在檢查完 `Idempotency-Key`、截止日之後，呼叫 Gemini 之前。超過時丟出會變成 429 `RATE_LIMITED` 的例外，帶 `Retry-After`。
   - PR 摘要機器人：key 是固定字串，只在 `opened` 時計算。超過時不呼叫 Gemini，讓 `summary` 維持 `None`，走現有的失敗處理。
4. **`Retry-After`（需求 18）**：`rate_limit_exceeded_handler` 讀 `request.state.view_rate_limit`（slowapi 丟出例外前寫入的超過的限流與 key），用 `limiter.limiter.get_window_stats` 算出到期時間，減掉現在時間後無條件進位，至少 1。第 3 點的例外用同樣的方式算。
5. **前端（需求 19～22）**：
   - `utils/errorMessages.ts`：`ErrorLike` 補 `response.headers`；`getFriendlyErrorTitle` 照需求 19、20 決定標題。
   - `useTaskForm.ts` 的 `showError`（建立、新增階段、編輯、刪除共用）：`RATE_LIMITED` 時不帶 `detail`；建立任務、新增階段時，送出的內容有欄位沒填才帶提示文字。
   - `useScheduleWizard.ts` 兩處：`RATE_LIMITED` 時不帶說明。
6. **E2E（假設 2）**：`tests/e2e/support/e2eConfig.ts` 後端的 `env` 加上 `DISABLE_RATE_LIMIT: 'true'`。
7. **測試**：
   - 刪掉 `test_scheduled_sync_endpoint_is_rate_limited`（讀 `_route_limits`），改成 integration 實際打到第 6 次。
   - `test_sync_over_rate_limit_returns_429`（issue-13 AC26）改成新的次數。
   - `test_rate_limit.py` 現有的「不同 token 是不同 key」測試改成符合需求 1、2：沒有使用者 id 時才依 token。
   - `test_security.py` 直接呼叫 `get_current_clerk_user` 的地方，跟著新的 `request` 參數改。
8. **文件**：
   - `docs/api.md`：各 endpoint 的限流欄位改成新的次數；寫明有登入時依使用者計算、429 帶 `Retry-After`。
   - 舊規格的狀態加上「部分被 [調整限流次數並補上限流的驗收條件](issue-100-rate-limits.md) 取代」：
     - `issue-13-scheduled-sync.md`（需求 23、AC26）
     - `issue-77-error-codes.md`（AC1(1)、AC12 的限流文字）
     - `issue-82-status-codes-phase2.md`（需求 7 的限流文字）

**考慮過、沒選的做法**

- 建立任務整個 endpoint 改成 10 次/時：會擋下兩個欄位都填、不呼叫 Gemini 的建立（開發者選了只算呼叫 Gemini 的請求）。
- 超過 Gemini 次數時用預設值建立任務：使用者不會發現欄位不是 AI 推估的（開發者選了回 429）。
- 用 slowapi 的 `headers_enabled=True` 帶 `Retry-After`：它要求每個被限流的 endpoint 都有 `response` 參數或回傳 `Response`，否則丟出例外；改在 handler 算比較集中。
- PR 摘要超過次數時另外送一種 Discord 訊息：要多寫一種訊息格式，PR 留言已經告訴開發者沒有摘要（開發者選了照失敗處理）。
- 維持依 token 計算：Clerk token 約每 60 秒換一次，每小時的上限擋不住同一個使用者（開發者選了依使用者計算）。

## 測試對應

| AC | 測試或驗證步驟 | 預期結果 |
|---|---|---|
| AC1、AC2 | integration `test_platform_sync_api.py`：開啟限流；AC1 用同一個使用者 id、兩個不同的 `Authorization` 交替呼叫 11 次；AC2 兩個使用者各 10 次 | AC1 第 11 次 429；AC2 全部 200 |
| AC48 | unit `test_security.py`：用真正的 `get_current_clerk_user`（只 mock JWT 解碼結果），驗證成功後對同一個 request 呼叫 `rate_limit_key` | key 是 `user:<sub>`，和 `Authorization` 無關 |
| AC3 | integration `test_scheduled_sync_api.py`：開啟限流，兩個密鑰各呼叫 5 次 | 沒有 429（密鑰錯的回 401） |
| AC4 | integration `test_platform_sync_api.py`：開啟限流，三個平台各呼叫 `GET` 11 次 | 全部 200 |
| AC5～AC7 | integration `test_scheduled_sync_api.py`：開啟限流，同一個密鑰呼叫 6 次，記下同步函式被呼叫的次數 | 前 5 次 200、第 6 次 429 `RATE_LIMITED`；同步只執行 5 次 |
| AC8～AC10 | integration `test_platform_sync_api.py`：三個平台各呼叫 11 次；另外用完 GitHub 後呼叫 Jira 1 次 | 前 10 次 200、第 11 次 429；Jira 200 |
| AC11、AC12 | integration `test_linked_account_api.py`：開啟限流，各呼叫 11 次（mock 平台驗證） | 第 11 次 429 `RATE_LIMITED` |
| AC13～AC15 | integration `test_manual_task_api.py`：mock Gemini 並記下呼叫次數；送 11 次沒填優先度的請求 | 前 10 次 201；第 11 次 429 `RATE_LIMITED`；Gemini 被呼叫 10 次；資料庫 10 筆任務 |
| AC16 | 同上，之後送 1 次兩個欄位都填的請求 | 201；Gemini 呼叫次數不變 |
| AC17 | 先送 10 次兩個欄位都填的請求，再送 1 次沒填優先度的 | 201；Gemini 被呼叫 1 次 |
| AC18～AC20 | 送 10 次各帶 3 個沒填優先度子任務的請求，再送 1 次同樣的、1 次子任務都填了的 | 前 10 次 201、Gemini 被呼叫 10 次；第 11 次 429；都填了的 201 |
| AC49 | 用完 10 次後，`POST /manual-tasks/{id}/subtasks` 新增兩個欄位都填的階段 | 201；Gemini 呼叫次數不變 |
| AC21 | 交替用兩個 endpoint 送 10 次會呼叫 Gemini 的請求，再各送 1 次 | 第 11、12 次都是 429 |
| AC22 | 送 1 次帶 `Idempotency-Key` 的請求，用同一個 key 重送 5 次，再送 9 次不同 key 的請求（共 15 次，刻意不超過每分鐘 20 次） | 全部 201（重送沒算進次數） |
| AC23 | 送 1 次帶子任務的請求：階段 1 填低、階段 2 填高（使用者填的優先序衝突），其中一個階段沒填所需時間，所以先呼叫 Gemini 再回 400；再送 9 次正常請求、第 10 次 | 第 1 次 400、Gemini 被呼叫；接著 9 次 201、第 10 次 429 |
| AC24 | 開啟限流，一分鐘內送 21 次兩個欄位都填的請求 | 第 21 次 429 |
| AC25 | 不開啟限流（conftest 預設），送 11 次沒填優先度的請求 | 全部 201 |
| AC26、AC27 | integration `test_google_endpoints_rate_limit_api.py`：開啟限流，mock Google 並記下呼叫次數；每個 endpoint 呼叫 11 次 | 第 11 次 429 `RATE_LIMITED`；第 11 次沒有呼叫 Google |
| AC28 | 用完 `POST /schedule/suggest` 後呼叫 `GET /schedule/removed-events` | 不是 429 |
| AC29 | 開啟限流，依序呼叫 `GET /oauth/calendars`、`GET /schedule/removed-events`、`POST /schedule/suggest`、`POST /schedule/confirm` 各一次 | 都不是 429 |
| AC30～AC32 | integration `test_pr_review_webhook_api.py`（走 HTTP：限流開著時 unit 測試的假請求會先被擋下）：mock Gemini、Discord、GitHub 留言；送 11 個不同 PR 編號的 `opened` 事件；另外把時間往後調 61 秒再送第 11 個，確認是每小時計算 | Gemini 被呼叫 10 次；Discord 收到 10 則；第 11 次的 PR 留言是失敗文字 |
| AC33 | 接著送 1 個已合併到 `main` 的 `closed` 事件 | Discord 收到合併通知 |
| AC34 | integration `test_pr_review_webhook_api.py`：11 個 `opened` 事件用不同的來源 IP（只有走 HTTP 才能換來源 IP） | 第 11 個仍不呼叫 Gemini |
| AC35 | integration：同一個來源 IP 送 31 次 `POST /webhook`（簽章正確、不是 `pull_request` 事件） | 第 31 次 429 |
| AC36～AC38 | integration：照各 AC 觸發限流 | `Retry-After` 是範圍內的整數 |
| AC39～AC42 | vitest `errorMessages.test.ts`：用 `apiError`／`httpError` 帶 headers | 照各 AC 的標題 |
| AC43、AC45～AC47、AC50、AC51 | vitest `useTaskForm.test.ts` | 照各 AC 的說明 |
| AC44 | vitest `useScheduleWizard.test.ts` | 說明不含 `detail` 與「伺服器暫時發生錯誤」 |

## 修改紀錄

| 日期 | 修改 | 原因 | 確認者 |
|---|---|---|---|
| 2026-12-01 | 測試對應：AC26、AC27 改到 `test_google_endpoints_rate_limit_api.py`；AC30～AC34 改成 integration `test_pr_review_webhook_api.py`，並補上不同 PR 編號與時間往後調的步驟 | 開發者同意照實際的測試位置更新（實作審查第 1 輪 #1～#3）；AC 本身沒有改，檢查過 AC28、AC29、AC35 的測試對應不用改 | 開發者 |

## 請你決定

無
