# 重試只針對暫時性錯誤，限流時延後重試

- 狀態：已核准
- 等級：一般
- 規格審查：沒有（由盤點重試策略的討論直接定案，實作審查時補寫這份規格）
- PR：#244

## 簡短說明
後端與前端只重試暫時性的錯誤。Google Calendar API 加上重試。立即同步與定時同步在請求沒進到後端時重送。後端呼叫外部服務被限流時，要等的時間不長就延後重試。

## 背景
盤點各功能的重試後，發現下面這些缺口：

- Google Calendar API 回 5xx 時，後端不重試，前端也不重送（`UPSTREAM_ERROR` 不重送），使用者只能自己再按一次。
- 抓外部平台資料時，只有 `NonRetryableError` 不重試。回應無法解析、程式錯誤、3xx、其他 4xx 也會重試，但這些重試也一樣會失敗。
- 立即同步是不帶 `Idempotency-Key` 的 POST，所以 Cloud Run 回沒有 `error_code` 的 503 時，前端不重送。
- 定時同步只呼叫一次，Cloud Run 暫時不能用時，整次同步就失敗。
- 外部服務限流時一律不重試，即使對方只要求等幾秒。

## 需求

### 抓外部平台資料
1. 抓 GitHub、Jira、Moodle 的資料時，只有平台回 5xx、Moodle 爬取失敗、連不上、逾時會重試，總共最多 2 次。
2. 3xx、其他 4xx、回應無法解析、程式錯誤不重試。
3. GitHub、Jira 限流時，對方給了 10 秒內的 `Retry-After`，就等那麼久再重試；沒給秒數或超過 10 秒，不重試。

### Google Calendar API
4. Google 回 5xx、連不上時重試，總共最多 3 次，間隔 1、2 秒再加 0～1 秒隨機。
5. Google 限流時，照 `Retry-After` 等；沒給秒數時，照第 4 條的間隔等；要等超過 10 秒就不重試。
6. 用量上限（`quotaExceeded`、`dailyLimitExceeded`）、逾時、其他 4xx 不重試。
7. 建立事件不會因為重試多建一個。
8. 確認排程逐筆建立事件時，有一筆試滿 3 次仍失敗，之後每筆只送一次。

### 前端重送
9. 立即同步只在請求沒進到後端時重送：沒有收到回應，或 Cloud Run 回沒有 `error_code` 的 502、503。
10. 前端收到 429 不重送：後端呼叫外部服務時已經延後重試過，前端再重送會讓次數相乘。

### 定時同步
11. GitHub Actions 呼叫定時同步，只在 502、503 時隔 30 秒重試，總共最多 3 次。

## 不做
- Gemini 不重試：開發者決定這次不處理。
- 前端收到 429 不重送：本系統和外部服務的限流都用 `RATE_LIMITED`，前端分不出來；後端已經延後重試過外部服務。
- 立即同步、定時同步遇到 504 或逾時不重送：Cloud Run 的請求逾時也回 504，這時後端可能還在同步，重送會讓同步重疊。

## 驗收條件

### 只有暫時性錯誤會重試
| # | 需求 | 條件 |
|---|---|---|
| AC1 | 1、2 | 立即同步 GitHub 或 Jira、沒有舊資料時，對方回 5xx、連不上、逾時，送 2 次；回 3xx、其他 4xx、回應無法解析，只送 1 次。狀態碼與 `error_code` 和原本相同 |
| AC2 | 2 | 抓資料時遇到程式本身的錯誤，只執行 1 次 |
| AC3 | 4、6 | Google 回 5xx 或連不上，重試成功就回傳結果；一直失敗時送滿 3 次。用量上限、逾時、404 只送 1 次 |

### 限流時延後重試
| # | 需求 | 條件 |
|---|---|---|
| AC4 | 3 | 立即同步 GitHub 或 Jira、沒有舊資料時，對方回 429 帶 `Retry-After: 5`，等 5 秒後再送一次，仍限流就回 429 `RATE_LIMITED`；帶 11 秒或沒帶時只送 1 次 |
| AC5 | 5 | Google 回 429 帶 `Retry-After: 7`，等 7 秒再送；帶 11 秒時只送 1 次；沒帶時照指數退避重試 |
| AC6 | 10 | 前端收到本後端的 429，不論有沒有 `Retry-After`、是不是立即同步，都不重送 |

### 不重複寫入、不等太久
| # | 需求 | 條件 |
|---|---|---|
| AC7 | 7 | 建立事件時第一次其實已建立、只是回 5xx，重試收到 409 時當作建立成功，兩次送出的事件 id 相同；第一次就回 409 時照常回錯誤 |
| AC8 | 8 | 同一個請求裡，第一筆建立事件試滿 3 次仍 5xx 後，第二筆只送 1 次 |
| AC9 | 9 | 立即同步遇到 Cloud Run 的 503 會重送；遇到沒有 `error_code` 的 504、`UPSTREAM_TIMEOUT`、`SERVICE_UNAVAILABLE` 不重送 |
| AC10 | 11 | 定時同步遇到 503 後成功，共送 2 次；一直 503 送 3 次後失敗；504、500、逾時只送 1 次 |

### 回歸保證
| # | 既有行為 | 保護它的測試 |
|---|---|---|
| R1 | 對方回帶秒數的 `Retry-After` 時原樣帶上，日期格式或沒帶時不帶 | `backend/tests/integration/test_github_api.py`、`test_jira_api.py` 的 `*_forwards_retry_after_seconds` |
| R2 | GET 和帶 `Idempotency-Key` 的 POST 的重送規則不變 | `frontend/tests/utils/fetchRetry.test.ts` 的 `decideRetry` 測試 |

## 實作計畫
- `backend/platforms/platform_fetch_retry.py`：`fetch_with_retry` 只重試 `UpstreamError` 與 httpx 的 `TransportError`；`UpstreamError` 帶 `retry_after` 時至少等那麼久。
- `backend/platforms/platform_api_errors.py`：5xx 以外的錯誤回應丟 `NonRetryableError`；限流帶 10 秒內 `Retry-After` 時丟帶 `retry_after` 的 `UpstreamError`。
- `backend/core/upstream_errors.py`：10 秒的上限（`MAX_RATE_LIMIT_WAIT_SECONDS`）與解析 `Retry-After` 的共用函式。
- `backend/services/google/calendar_client.py`：所有請求經過同一個送出函式，負責重試與等待。建立事件時用 uuid4 的 hex 當事件 id（符合 Google 的 base32hex 字元與長度限制）。`RetryBudget` 由確認排程的迴圈共用。
- `frontend/utils/fetchRetry.ts`：新增 `resendSafe` 選項，立即同步設成 `true`。
- `.github/workflows/scheduled-sync.yml`：用 shell 迴圈判斷狀態碼，取代 `curl --retry`，因為 `curl --retry` 遇到逾時、500、504 也會重試。
- `backend/README.md`「錯誤處理」照新規則改寫；`docs/api.md` 立即同步的限流狀態碼改成 429。

## 測試對應
| AC / R | 測試位置 | 情境 | 預期 |
|---|---|---|---|
| AC1 | `backend/tests/integration/test_github_api.py`、`test_jira_api.py` 的 `test_*_fetch_error_without_cached_data` | 5xx、連不上、逾時、3xx、其他 4xx、回應不是 JSON | 前三種送 2 次，後三種送 1 次；狀態碼、`error_code` 不變 |
| AC2 | `backend/tests/unit/test_platform_fetch_retry.py` | 抓資料丟 `KeyError`、`InvalidResponseError` | 只執行 1 次就往外拋 |
| AC3 | `backend/tests/unit/test_google_calendar_client.py` | 503 或連不上後 200；一直 503；`quotaExceeded`、逾時、404 | 送 2 次並回傳結果；送 3 次後丟錯；只送 1 次 |
| AC4 | `test_github_api.py`、`test_jira_api.py` 的 `test_*_fetch_error_without_cached_data`（`429-short-retry-after`）；`test_github_platform.py`、`test_jira_platform.py` 的 `test_fetch_*_rate_limit_retries_only_when_wait_is_short` | 429 帶 5、10、11 秒 | 5、10 秒可重試，11 秒不重試；立即同步送 2 次、回 429 |
| AC5 | `test_google_calendar_client.py` | 429 帶 7 秒後 200；429 帶 11 秒；429、403 `rateLimitExceeded` 沒帶秒數 | 等 7 秒再送；只送 1 次；重試後成功 |
| AC6 | `frontend/tests/utils/fetchRetry.test.ts` | GET、立即同步遇到 429，帶與不帶 `Retry-After` | 都不重送 |
| AC7 | `test_google_calendar_client.py` | 第一次 503、第二次 409；第一次就 409 | 回傳送出的事件 id，兩次 id 相同；丟出錯誤 |
| AC8 | `test_google_calendar_client.py` 的 `test_retry_budget_stops_retrying_after_one_call_exhausts_it` | 同一個 `RetryBudget` 建立兩筆事件，Google 一直 503 | 總共送 4 次 |
| AC9 | `fetchRetry.test.ts` | 立即同步遇到 503 後成功；遇到沒有 `error_code` 的 504、`UPSTREAM_TIMEOUT`、`SERVICE_UNAVAILABLE` | 送 2 次；只送 1 次 |
| AC10 | 手動驗證：用假的 `curl` 執行 workflow 的 shell 迴圈 | 503 後 200；連續 503；504；500；逾時 | 2 次成功；3 次失敗；其他 1 次失敗 |
