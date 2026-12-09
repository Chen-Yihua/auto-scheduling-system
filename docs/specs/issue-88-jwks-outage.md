# Clerk 故障時登入驗證不拖慢後端、不重複抓 JWKS

- 狀態：已核准
- 等級：高風險（改變登入驗證的流程與保證：Clerk 抓不到時改用舊的公鑰驗證；改變向外部系統 Clerk 抓取資料的可靠性處理）
- 規格審查：有
- issue：#88
- PR：#235

## 簡短說明

Clerk 故障時，後端改用最後一份可用的 JWKS（Clerk 用來驗證登入 token 的公鑰清單）繼續驗證，抓取失敗後 30 秒內不再抓，抓取也不再卡住整個後端；JWKS 裡非 RSA 的 key 不再造成 500。

## 背景

issue：[#88](https://github.com/Chen-Yihua/auto-scheduling-system/issues/88)

Clerk 故障、而且後端的 JWKS 快取已過期時，一次登入驗證會卡住整個後端，前端重送後最多變成三次。

重現步驟：

1. 使用者登入後使用系統，後端成功抓到 JWKS（快取 5 分鐘）。
2. Clerk 故障（連不上或逾時），而且距離上次成功抓取超過 5 分鐘。
3. 使用者打開任何需要登入的頁面。

- 預期：已登入的使用者照常使用；其他 endpoint 不受影響。
- 實際：後端向 Clerk 抓 JWKS，逾時前所有請求（包括不需要登入的 endpoint）都在等；逾時後回 504 `UPSTREAM_TIMEOUT`（外部服務逾時），前端把它當暫時性錯誤再送 2 次，每次都再抓一次。

根本原因：

- PyJWT 2.14.0 的 `PyJWKClient.fetch_data` 用同步的 `urllib` 抓 JWKS，連線與每次讀取最多等 30 秒（`fastapi-clerk-auth` 0.0.9 的 `jwks_client_timeout` 預設值）；`ClerkHTTPBearer.__call__` 是 `async`，直接呼叫同步的 `_decode_token`，所以抓取期間 event loop 被佔住。後端是單一 uvicorn process（`backend/Dockerfile`）。
- `JWKSetCache.get()` 在快取過期後回 `None`，抓取失敗時不會沿用舊的 keys；PyJWT 只記「上次成功抓取的時間」（`_last_successful_fetch`），沒有記失敗，所以 Clerk 故障期間每個請求都會重新抓。
- PyJWT 把 HTTP 成功、JSON 解析得出來的回應都當成抓取成功：`{"keys": []}` 這類 key 結構錯誤的 JSON 也會寫進快取、更新 `_last_successful_fetch`；JSON 是 `null` 時會清空快取。
- 前端的重送規則（`frontend/utils/fetchRetry.ts`）把 `UPSTREAM_TIMEOUT` 當暫時性錯誤，GET 總共最多送 3 次；不重送 `UPSTREAM_ERROR`（外部服務錯誤）。

另一個問題：JWKS 裡有非 RSA 的 key（例如 EC），token 用 RS256 簽、header 的 `kid` 指到那把 key 時，`jwt.decode(..., algorithms=["RS256"])` 丟 `TypeError`（已用 PyJWT 2.14.0 實測），`backend/core/security.py` 的 `_decode_token` 只接 `jwt.PyJWTError`，所以回 500。Clerk 目前只用 RSA，只有 Clerk 改用其他演算法時才會出現。

這兩個問題來自 PR #86 的實作審查；`PyJWKClient` 卡住 event loop 在 `docs/specs/issue-82-status-codes-phase2.md` 列為「不做」。

## 需求

這份規格用到的詞：

- **JWKS 快取**：PyJWT 存的 JWKS，5 分鐘後過期。
- **抓取失敗**：向 Clerk 抓 JWKS 時連不上、逾時、HTTP 錯誤，或照現在的方式從回應取得 signing key（驗證 token 簽章用的公鑰）時出錯，例如不是 JSON、是 `null`、沒有 key、key 欄位型別錯誤、沒有 signing key。分類成 502 `UPSTREAM_ERROR` 或 504 `UPSTREAM_TIMEOUT` 的規則和現在相同。
- **最後可用公鑰**：最後一次沒有抓取失敗時取得的 signing keys，連同取得的時間。只保留最新的一份。
- **退避**：抓取失敗後 30 秒內，後端不向 Clerk 抓。
- **cooldown**：上次成功抓取後 30 秒內，不為 JWKS 裡找不到的 `kid` 重新抓（現有規則）。

### 取得驗證 token 的公鑰

1. 後端照下面的順序找 token 的 `kid` 對應的公鑰：
   1. JWKS 快取沒過期、解析得出 signing key 時，用它找 `kid`。找到就到第 5 步；找不到就到第 4 步。
   2. 在退避期間時，不向 Clerk 抓。有 24 小時內的最後可用公鑰就用它找 `kid`，找到就到第 5 步；找不到 `kid`，或沒有 24 小時內的最後可用公鑰，回 502 `UPSTREAM_ERROR`，停止。
   3. 向 Clerk 抓 JWKS：
      - 成功時，更新最後可用公鑰，用它找 `kid`。找到就到第 5 步；找不到回 401 `UNAUTHENTICATED`（未通過登入驗證），停止。
      - 抓取失敗時，開始退避，記一筆含例外的 error log。有 24 小時內的最後可用公鑰就用它找 `kid`，找到就到第 5 步；找不到 `kid`，或沒有 24 小時內的最後可用公鑰，照抓取失敗的分類回 502 或 504，停止。
   4. `kid` 在 JWKS 快取裡找不到時，照順序判斷：
      1. 在 cooldown 內：回 401，停止。
      2. 在退避期間：回 502 `UPSTREAM_ERROR`，停止。
      3. 向 Clerk 重新抓。成功時更新最後可用公鑰，找得到 `kid` 就到第 5 步，找不到回 401，停止。抓取失敗時開始退避、記一筆含例外的 error log，照分類回 502 或 504，停止。
   5. 找到的 key 不是 RSA 時，回 401，並記一筆 warning log，內容只有 `kid` 與 key 類型、不含 token，不重新抓，停止。是 RSA 時照現在的方式驗證簽章、期限與 issuer，失敗回 401。
2. 24 小時從最後可用公鑰取得的時間起算；抓取失敗不會更新這個時間。

### 不卡住後端

3. 登入驗證向 Clerk 抓 JWKS 時，event loop 不被佔住，不需要登入驗證的請求照常處理。
4. 抓取期間，其他登入驗證請求等這次抓取結束後再照需求 1 判斷，同一時間最多只有一個請求向 Clerk 抓。
5. 向 Clerk 抓 JWKS 時，連線與每次讀取的逾時是 5 秒。

## 不做

- 不改前端的重送規則，也不改 ADR 0005：有了退避，前端重送 `UPSTREAM_TIMEOUT` 時後端立刻回 502 `UPSTREAM_ERROR`，前端就停止重送，一次頁面請求最多向 Clerk 抓 1 次。
- 不新增 `error_code`。
- 不改 `algorithms=["RS256"]`：Clerk 改用其他演算法時才一起改。
- 不改 JWKS 快取 5 分鐘、cooldown 30 秒。
- 不改用 httpx 等非同步 HTTP client 重寫 JWKS 的抓取（理由見「實作計畫」）。
- 不把最後可用公鑰存到 process 以外：後端重啟或 Cloud Run 起新 instance 時沒有最後可用公鑰，Clerk 又故障時照需求 1 回 502／504。

## 假設

- Clerk 故障時前端仍拿得到新的 session token，例如 Clerk 部分故障，或只有後端到 Clerk 的網路有問題。依據：session token 由 Clerk 發出，有效期是 Clerk 的設定，這個 repo 查不到。不成立時（Clerk 整個停擺），前端拿不到新 token：AC1～AC4、AC8、AC11 裡「已登入的使用者照常使用」沒有效果；AC5～AC7、AC9、AC10、AC12（不拖慢後端、不重複抓、非 RSA 的 key）不受影響。

## 驗收條件

### Clerk 故障時，已登入的使用者照常使用

| # | 需求 | 條件 |
|---|---|---|
| AC1 | 1 | JWKS 快取已過期、最後可用公鑰在 24 小時內，Clerk 連不上或逾時：帶有效 token 的請求通過驗證（不是 502／504），向 Clerk 抓了 1 次，並記一筆含例外的 error log |
| AC2 | 1 | 承 AC1，失敗後 30 秒內再來的請求：不向 Clerk 抓；有效 token 通過，簽章錯誤或過期的 token 回 401 |
| AC3 | 1、2 | 有最後可用公鑰、JWKS 快取過期後，Clerk 回 key 結構錯誤（`{"keys": []}`）或 `null`：當成抓取失敗，帶有效 token 的請求用最後可用公鑰通過；30 秒內再來的請求不向 Clerk 抓；最後可用公鑰的取得時間不變 |
| AC4 | 1、2 | 最後可用公鑰取得超過 24 小時、Clerk 連不上或逾時：照分類回 502 `UPSTREAM_ERROR` 或 504 `UPSTREAM_TIMEOUT`；期間曾再成功取得時，從最後那次起算 |

### 沒有最後可用公鑰時，Clerk 故障只抓一次

| # | 需求 | 條件 |
|---|---|---|
| AC5 | 1 | 沒有 24 小時內的最後可用公鑰、抓取失敗後 30 秒內再來的請求：不向 Clerk 抓，回 502 `UPSTREAM_ERROR`（上次是逾時也一樣）；30 秒後的請求會再向 Clerk 抓一次，成功就通過驗證，之後不再退避 |
| AC6 | 1 | 退避期間 JWKS 快取還沒過期時（例如 `kid` 找不到的重新抓取失敗後），帶有效 token 的請求照常通過，不向 Clerk 抓 |

### `kid` 找不到時，Clerk 故障回 502／504，不回 401

| # | 需求 | 條件 |
|---|---|---|
| AC7 | 1 | JWKS 快取有效、`kid` 找不到、超過 cooldown 而重新抓失敗：照分類回 502 或 504；30 秒內再帶未知 `kid` 的請求不向 Clerk 抓，回 502 `UPSTREAM_ERROR`；30 秒後再帶未知 `kid` 的請求會再向 Clerk 抓一次 |
| AC8 | 1 | JWKS 快取過期、Clerk 故障、正在用最後可用公鑰時，`kid` 不在最後可用公鑰裡：這次抓取失敗的請求照分類回 502 或 504，退避期間的請求回 502 `UPSTREAM_ERROR`，都不回 401 |

### 非 RSA 的 key 不再回 500

| # | 需求 | 條件 |
|---|---|---|
| AC9 | 1 | JWKS 同時有 RSA key 和 EC key，用 RS256 簽、`kid` 指到 EC key 的 token：回 401 `UNAUTHENTICATED`，不重新抓，warning log 有 `kid` 與 key 類型、沒有 token；`kid` 指到 RSA key 的有效 token 照常通過 |

### 技術保證

| # | 需求 | 條件 |
|---|---|---|
| AC10 | 3 | 一個登入驗證正在等 Clerk 回應 JWKS 時，event loop 上的其他工作照常完成，不必等那個抓取結束 |
| AC11 | 1、4 | JWKS 快取已過期、Clerk 故障時，同時進來的多個登入驗證請求只向 Clerk 抓 1 次；有最後可用公鑰時全部通過，沒有時第一個照分類回 502 或 504、其他回 502 `UPSTREAM_ERROR` |
| AC12 | 5 | 向 Clerk 抓 JWKS 用 5 秒逾時 |

### 回歸保證

| # | 既有行為 | 保護它的測試 |
|---|---|---|
| R1 | 沒帶 token、scheme 錯、token 格式錯誤 → 401，不抓 JWKS（Clerk 故障時也是） | `backend/tests/unit/test_security.py` 的 `test_missing_token_or_wrong_scheme_is_401`、`test_malformed_token_is_401_even_when_clerk_is_down` |
| R2 | 有效 token 通過；簽章錯、過期、issuer 錯 → 401 | 同檔 `test_valid_token_is_accepted_with_real_jwks_client`、`test_invalid_signature_expired_or_wrong_claims_is_401` |
| R3 | cooldown：成功抓取後 30 秒內不為找不到的 `kid` 重新抓；超過後重新抓一次，找得到就通過、找不到 401、抓取失敗 502／504 | 同檔 `test_unknown_kid_within_cooldown_is_401_without_refetch`、`test_random_kids_after_successful_fetch_do_not_refetch`、`test_unknown_kid_after_cooldown_refetches_and_finds_rotated_key`、`test_unknown_kid_still_missing_after_refetch_is_401`、`test_refetch_failure_after_cooldown_is_upstream_error` |
| R4 | 第一次抓 JWKS 失敗的分類（502／504）、detail 不帶例外內容、log 有例外 | 同檔 `test_jwks_fetch_failure_is_upstream_error` |
| R5 | 取得 keys 以外的例外照未處理的例外回 500 | 同檔 `test_unexpected_exception_outside_jwks_fetch_is_not_converted` |
| R6 | 限流用 Clerk 使用者 id 計算；`get_current_clerk_user` 的行為 | 同檔 `test_ac48_rate_limit_key_is_the_clerk_user_id_after_login` 與 `get_current_clerk_user` 的測試 |

## 實作計畫

改 `backend/core/security.py`、`backend/tests/unit/test_security.py`、`docs/api.md`。

- **不卡住 event loop**：`ClerkJWTBearer` 覆寫 `__call__`，照 `fastapi-clerk-auth` 0.0.9 原本的流程，只把 `_decode_token` 改用 `fastapi.concurrency.run_in_threadpool` 執行。專案的 `platforms/moodle.py` 已用同樣方式處理同步呼叫。
- **同時的請求只抓一次**：保留 `PyJWKClient._client_lock`（`threading.RLock`）包住需求 1 的整段判斷；請求在 thread 裡等 lock，前一個請求失敗後，後面的請求看到退避就不再抓。代價：抓取期間（連線與每次讀取各最多 5 秒），其他登入驗證請求在 thread 裡等，佔用 anyio 共用的 thread pool（預設 40 個，和 Moodle 抓取、Gemini 推論共用）。
- **最後可用公鑰與退避**：`ClerkJWTBearer` 自己記最後可用公鑰（解析後的 signing keys 與取得時間）和上次抓取失敗的時間，不依賴 `JWKSetCache` 的內部欄位：PyJWT 在 key 結構錯誤時也會寫進快取。JWKS 快取裡的內容解析不出 signing key 時，當成需要抓取（需求 1 第 2、3 步），不等 5 分鐘快取過期。
- **cooldown 照舊用 PyJWT 的 `_last_successful_fetch`**：它在 key 結構錯誤時也會更新，但那時 JWKS 快取解析不出 signing key，走不到需求 1 第 4 步，結果相同。R3 的既有測試因此不用改。
- **R5 的測試**：實作不再透過 `jwks_client.match_kid` 比對 `kid` 時，`test_unexpected_exception_outside_jwks_fetch_is_not_converted` 改成替換實作實際比對 `kid` 的函式；驗證的保證（取得 keys 以外的例外回 500）不變。
- **逾時**：`clerk_config` 設 `jwks_client_timeout=5`。Clerk 的 JWKS 是靜態 JSON，正常情況下不到 1 秒就會回應。
- **非 RSA 的 key**：找到 key 後、`jwt.decode` 前檢查 key 類型。不改成接 `TypeError`：同一個 `TypeError` 也可能是程式的 bug，照 R5 應該回 500。
- 更新類別 docstring 裡依賴的私有成員清單。
- `docs/api.md` 開頭的登入說明改成：向 Clerk 取得公鑰失敗，而且手上沒有可以驗證這個 token 的公鑰時（沒有 24 小時內取得的公鑰，或 token 指定的公鑰不在裡面），回 502 `UPSTREAM_ERROR` 或 504 `UPSTREAM_TIMEOUT`。

考慮過、沒選的做法：

- **改用 httpx 非同步抓 JWKS**：要自己重寫 `PyJWKClient` 的抓取、快取與 key 解析，程式碼多、要維護的行為多；thread pool 已足以讓 event loop 不被卡住。
- **前端對登入驗證的錯誤不重送，或新增不重送的 `error_code`**：要改 ADR 0005 與前端；後端退避後重送會立刻失敗，不需要。
- **快取過期就直接回錯誤、不用舊公鑰**：開發者選擇沿用最後可用公鑰，Clerk 故障期間已登入的使用者照常使用。代價是 Clerk 因 key 外洩而換 key、後端又連不上 Clerk 時，後端最多 24 小時仍接受舊 key 簽的 token。
- **`kid` 不在最後可用公鑰裡時回 401**：Clerk 可能剛換 key，後端抓不到新的 JWKS 時確定不了 token 無效；回 401 會讓前端當成登入失效。

## 測試對應

測試都在 `backend/tests/unit/test_security.py`，用現有的 `FakeOpener` 模擬 Clerk。控制時間照現有測試的做法，直接調整記錄的時間（例如把取得時間、失敗時間往前移），不替換全域的 `time.monotonic`：asyncio 與 anyio 也用它。

| AC / R | 情境 | 預期 |
|---|---|---|
| AC1 | 第一次抓取成功；JWKS 快取過期；Clerk 連不上，帶有效 token（重現 bug） | 200，`FakeOpener.calls` 是 2，有含 `exc_info` 的 error log |
| AC1 | 同上，但 Clerk 逾時（重現 bug） | 200，`calls` 是 2 |
| AC2 | 承 AC1 第一個情境，10 秒內依序送有效 token、簽章錯誤的 token、過期的 token | 200、401、401；`calls` 仍是 2 |
| AC3 | 第一次抓取成功；JWKS 快取過期；Clerk 回 `{"keys": []}`，帶有效 token；10 秒內再送一次 | 都是 200，`calls` 是 2 |
| AC3 | 同上，但 Clerk 回 `null` | 都是 200，`calls` 是 2 |
| AC3 | 第一次抓取成功；最後可用公鑰的取得時間往前移 24 小時又 1 秒；JWKS 快取過期後 Clerk 回 `{"keys": []}`；再把失敗時間往前移 31 秒，Clerk 連不上 | 兩次都是 502 `UPSTREAM_ERROR`（格式錯誤沒有延長 24 小時） |
| AC4 | 第一次抓取成功；取得時間往前移 24 小時又 1 秒；JWKS 快取過期；Clerk 連不上／逾時 | 502 `UPSTREAM_ERROR`／504 `UPSTREAM_TIMEOUT` |
| AC4 | 第一次抓取成功後，把第一次的取得時間往前移 24 小時又 1 秒；JWKS 快取過期時再成功抓一次（取得時間是現在）；再讓快取過期，Clerk 連不上 | 200 |
| AC5 | 從來沒成功過，Clerk 逾時；10 秒內再送 | 第一次 504 `UPSTREAM_TIMEOUT`，第二次 502 `UPSTREAM_ERROR`，`calls` 是 1 |
| AC5 | 承上，失敗時間往前移 31 秒，Clerk 恢復；再送一次 | 第一次 200，`calls` 是 2；第二次 200，`calls` 仍是 2 |
| AC6 | 第一次抓取成功；cooldown 過後帶未知 `kid`，重新抓失敗；10 秒內帶有效 token | 有效 token 200，`calls` 是 2 |
| AC7 | 第一次抓取成功；cooldown 過後帶未知 `kid`，重新抓連不上；10 秒內再帶另一個未知 `kid` | 502 `UPSTREAM_ERROR`、502 `UPSTREAM_ERROR`，`calls` 是 2 |
| AC7 | 同上，但重新抓逾時 | 504 `UPSTREAM_TIMEOUT`、502 `UPSTREAM_ERROR`，`calls` 是 2 |
| AC7 | 承第一個情境，失敗時間往前移 31 秒，再帶未知 `kid`，Clerk 回含 `k1` 的 JWKS | 401，`calls` 是 3 |
| AC8 | 第一次抓取成功（只有 `k1`）；JWKS 快取過期；Clerk 連不上，帶 `kid` 是 `k2` 的 token；10 秒內再送一次 | 502 `UPSTREAM_ERROR`、502 `UPSTREAM_ERROR`，`calls` 是 2 |
| AC8 | 同上，但 Clerk 逾時 | 504 `UPSTREAM_TIMEOUT`、502 `UPSTREAM_ERROR` |
| AC9 | JWKS 有 RSA key `k1` 與 EC key `e1`；token 用 RSA 私鑰以 RS256 簽、header 的 `kid` 是 `e1`（重現 bug）；cooldown 過後再送一次；另送 `kid` 是 `k1` 的有效 token | `e1` 兩次都是 401 `UNAUTHENTICATED`，`calls` 一直是 1；warning log 含 `e1` 與 `EC`、不含 token 字串；`k1` 的 200 |
| AC10 | `FakeOpener.open` 等一個 `threading.Event`（等待加逾時，錯的實作會失敗而不是卡住）才回應；驗證進行中另跑一個 asyncio 工作，工作完成後才設定 `Event` | 那個工作在 `Event` 設定前完成；設定後驗證回 200 |
| AC11 | 有最後可用公鑰、JWKS 快取已過期；`FakeOpener.open` 第一次被呼叫後等待，直到 5 個驗證請求都已開始才失敗（連不上）；5 個都帶有效 token | 全部 200，`calls` 只比快取過期前多 1 |
| AC11 | 同上，但沒有最後可用公鑰、第一次抓取逾時 | 1 個 504 `UPSTREAM_TIMEOUT`、4 個 502 `UPSTREAM_ERROR`，`calls` 是 1 |
| AC12 | 記錄 `FakeOpener.open` 收到的 `timeout` | 是 5 |
