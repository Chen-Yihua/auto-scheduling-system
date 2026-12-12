# 抓外部平台項目遇到限流不重試

- 狀態：部分被 [重試只針對暫時性錯誤，限流時延後重試](retry-policy.md) 取代（需求 1、AC1：限流帶 10 秒內的 `Retry-After` 時重試；R2：只有 5xx、連不上、逾時重試）
- 等級：一般
- 規格審查：沒有（只改一種回應的重試與否，狀態碼、`error_code` 與退回舊資料的行為不變）
- PR：#236

## 簡短說明
抓 GitHub、Jira 項目時遇到 429（限流），改成不重試，和 GitHub 用 403 回報的限流一樣。

## 背景
抓項目失敗時最多試 2 次，兩次間隔 1 秒（`backend/platforms/sync.py` 的 `fetch_with_retry`）。GitHub 用 403 回報的限流不重試，但 GitHub、Jira 回 429 時會重試（[issue-77-error-codes](issue-77-error-codes.md) 需求 5 的表）。

被限流時，對方要求等的時間通常比 1 秒長，所以重試幾乎一定還是失敗，只多用掉一次額度。這也和 `backend/README.md`「錯誤處理」寫的「不在限流時重送」不一致。

## 需求
1. 抓 GitHub、Jira 項目時，對方回 429，不重試。
2. 沒有舊資料時的狀態碼、`error_code`（`RATE_LIMITED`）、`Retry-After`、有舊資料時退回舊資料且不設 `X-Auth-Error`，都和原本相同。

## 驗收條件

| # | 需求 | 條件 |
|---|---|---|
| AC1 | 1、2 | 立即同步 GitHub 或 Jira，對方回 429、而且沒有舊資料時，只向對方送 1 次請求，回 429 `RATE_LIMITED` |

### 回歸保證
| # | 既有行為 | 保護它的測試 |
|---|---|---|
| R1 | 對方回帶秒數的 `Retry-After` 時原樣帶上，日期格式或沒帶時不帶 | `backend/tests/integration/test_github_api.py`、`test_jira_api.py` 的 `*_forwards_retry_after_seconds` |
| R2 | 5xx、連不上、逾時、其他 4xx、3xx、回應無法解析仍重試 1 次 | `test_github_api.py`、`test_jira_api.py` 的 `*_fetch_error_without_cached_data` 其他參數 |

## 實作計畫
- `backend/platforms/http_errors.py` 的 `fetch_error`：判斷是限流時，不論狀態碼都丟 `NonRetryableError`。
- `NonRetryableError`、`UpstreamError`、`fetch_with_retry` 的 docstring 照新規則更新。

## 測試對應
| AC / R | 測試位置 | 情境 | 預期 |
|---|---|---|---|
| AC1 | `backend/tests/unit/test_github_platform.py`、`test_jira_platform.py` 的 `test_fetch_*_classifies_error_responses` | 對方回 429 | 丟 `NonRetryableError`，`error_code` 是 `RATE_LIMITED` |
| AC1 | `backend/tests/integration/test_github_api.py`、`test_jira_api.py` 的 `test_*_fetch_error_without_cached_data` | 沒有舊資料，`POST /<平台>/sync` 時對方回 429 | 請求送了 1 次，回 429 `RATE_LIMITED` |
