# 換新 Google token 時不刪掉、不蓋掉重新連接存的 token

- 狀態：已核准
- 等級：高風險（同時操作時 Google 授權 token 的資料一致性）
- 規格審查：有
- issue：#249
- PR：[#274](https://github.com/Chen-Yihua/auto-scheduling-system/pull/274)

## 簡短說明
後端用舊的 refresh token 向 Google 換新的途中，使用者重新連接 Google Calendar。換新結束後，後端不再刪掉或蓋掉重新連接存的 token，這次請求改用資料庫裡現在的 access token。

## 背景
issue：[#249](https://github.com/Chen-Yihua/auto-scheduling-system/issues/249)

**重現步驟**
1. 讓使用者的 Google 授權失效，例如到 Google 帳戶移除這個應用程式的存取權。
2. 分頁 A 打開需要 Google 日曆的頁面。Google 回 401 後，後端用舊的 refresh token 向 Google 換新。
3. 分頁 A 換新的回應回來之前，使用者在分頁 B 完成重新連接 Google Calendar。

**實際**
- Google 拒絕舊的 refresh token（`invalid_grant`）時，後端刪除 token，刪掉的是分頁 B 剛存的 token，使用者又看到要重新連接。
- Google 換新成功時，後端把舊的 refresh token 寫回，蓋掉分頁 B 剛存的。使用者重新連接時換了 Google 帳號的話，之後讀寫的會是舊帳號的日曆。

**預期**：分頁 B 存的 token 留著；分頁 A 這次請求改用分頁 B 存的 access token。

**根本原因**
- 換新（`refresh_google_calendar_token`，`backend/services/google/oauth.py`）先讀出 refresh token，向 Google 換新，再依結果寫入資料庫。
  - `invalid_grant`：`delete_google_calendar_token`（`backend/crud/google_tokens.py`）刪除，條件只有使用者 ID。
  - 成功：`update_google_calendar_token`（同一檔）寫入 access token 與 refresh token，條件只有使用者 ID。Google 沒回新的 refresh token 時，把讀到的舊值重新加密寫回。
- 重新連接（`POST /oauth/callback`，`backend/routers/google_calendar.py`）用 `save_google_calendar_token` 整份換掉 token，不看換新有沒有在進行。
- 所以換新讀出之後、寫入之前，重新連接存的 token 會被刪掉或蓋掉。

**現況**
- token 加密後存入，同一個值每次加密的結果都不同。
- 唯一呼叫換新的地方是 `_get_access_token_and_calendars`（`backend/services/google/calendar_service.py`）：Google 回 401 時換新一次，再用換新後的 access token 重試；重試仍回 401 時回「請重新連接」（`ReauthRequiredError`）。
- 前端連接時帶 `prompt: 'consent'`，重新連接時 Google 會回新的 refresh token。

## 需求

### 換新期間 token 被換掉
1. 換新後要刪除或寫入 token 時，只在資料庫的 refresh token 還是換新前讀到的那一個時才刪、才寫。
2. 第 1 條的「還是同一個」與刪除或寫入，在同一次資料庫操作完成，不另外先讀再判斷。
3. 第 1 條不成立時，不刪也不寫，這次換新回傳資料庫裡現在的 access token。
4. 第 3 條時資料庫已經沒有 token（或沒有 access token），回「請重新連接」，和現在 `invalid_grant` 的回應相同。
5. 第 3 條時資料庫裡現在的 access token 解密失敗，回「請重新連接」，不刪 token，和讀 access token 解密失敗時相同。

### 兩個請求同時換新
6. Google 換新成功但沒回新的 refresh token 時，只更新 access token，資料庫的 refresh token 保持原樣。
7. 兩個請求用同一個 refresh token 同時換新，都成功時兩個請求都正常回傳 access token，不回錯誤。

## 不做
- 換新改拿鎖（同一個使用者同時只能有一個換新）：寫入條件已經擋住覆蓋，鎖多一個要處理過期與等待的機制，不換得更多保證。
- 第 3 條時不再向 Google 重試換新：資料庫裡現在的 access token 是剛拿到的；不能用時，呼叫端重試時 Google 仍回 401，會照現在的流程回「請重新連接」。
- 重新連接那一邊（`save_google_calendar_token`）不改：重新連接是使用者剛授權的最新結果，本來就該整份換掉。

## 驗收條件

### 重新連接存的 token 不會被換新刪掉或蓋掉
| # | 需求 | 條件 |
|---|---|---|
| AC1 | 1、3 | 照背景的重現步驟：換新讀出 refresh token 之後、Google 回 `invalid_grant` 之前，使用者重新連接 → 資料庫留著重新連接存的 access token 與 refresh token；這次換新回傳重新連接存的 access token，不回錯誤 |
| AC2 | 1、3 | 換新讀出 refresh token 之後、Google 換新成功之前，使用者重新連接 → 資料庫的 access token 與 refresh token 是重新連接存的，沒被換新的結果蓋掉；這次換新回傳重新連接存的 access token |
| AC3 | 4 | 換新讀出 refresh token 之後、寫入之前，token 被刪掉（例如另一個請求換新收到 `invalid_grant` 刪掉了）→ 不重新寫入 token，回 409 `REAUTH_REQUIRED`（請重新連接） |
| AC4 | 5 | 換新寫入時 token 已被換掉，資料庫裡現在的 access token 解密失敗 → 回 409 `REAUTH_REQUIRED`（請重新連接），資料庫的 token 不變 |

### 兩個請求同時換新都成功
| # | 需求 | 條件 |
|---|---|---|
| AC5 | 6、7 | 兩個請求用同一個 refresh token 換新，Google 都成功、都沒回新的 refresh token → 兩個請求都回傳各自拿到的 access token；資料庫的 refresh token 解密後仍是原本的值，而且密文沒變 |
| AC6 | 1、3、7 | 兩個請求用同一個 refresh token 換新，Google 都成功，先寫入的請求帶回新的 refresh token → 後寫入的請求不寫入，回傳資料庫裡現在的 access token（先寫入的那一個），不回錯誤；資料庫留著先寫入的 access token 與 refresh token |

### 技術保證
| # | 需求 | 條件 |
|---|---|---|
| AC7 | 2 | 刪除與寫入的資料庫條件包含「refresh token 的密文等於換新前讀到的密文」，由同一次刪除或寫入判斷，不靠先讀再比對 |

### 回歸保證
| # | 既有行為 | 保護它的測試 |
|---|---|---|
| R1 | 沒有同時重新連接時，換新成功寫入新的 access token、回傳它；Google 沒回新的 refresh token 時沿用舊的 | `backend/tests/unit/test_google_oauth.py` 的 `test_refresh_google_token_logs_info_on_success` |
| R2 | 沒有同時重新連接時，Google 換新成功並回新的 refresh token → 資料庫存新的 refresh token | 沒有測試，要補測試，見測試對應 |
| R3 | 沒有同時重新連接時，`invalid_grant` 刪除 token、回「請重新連接」 | `test_google_oauth.py` 的 `test_refresh_google_token_raises_401_and_clears_doc_when_google_rejects_it` |
| R4 | `invalid_grant` 後刪除 token 發生資料庫錯誤，仍回「請重新連接」 | `test_google_oauth.py` 的 `test_refresh_google_calendar_token_still_401s_when_cleanup_delete_fails` |
| R5 | refresh token 解密失敗時回請重新連接，不刪 token | `backend/tests/unit/test_google_calendar_service.py` 的 `test_get_free_slots_requires_reauth_when_refresh_token_cannot_be_decrypted` |
| R6 | 資料庫沒有 refresh token 時回請重新連接 | `test_google_oauth.py` 的 `test_refresh_google_calendar_token_raises_401_when_no_refresh_token_stored` |
| R7 | 其他錯誤（連不到 Google、429、5xx、`unauthorized_client`、`invalid_client`、回應格式錯誤）不刪 token，錯誤代碼不變 | `test_google_oauth.py` 的 `test_refresh_google_calendar_token_keeps_token_when_failure_is_not_the_token`、`..._requires_reauth_without_deleting_when_unauthorized_client`、`test_refresh_error_codes`、`test_refresh_invalid_200_token_payload_is_fixed_upstream_error_and_keeps_tokens`、`test_refresh_timeout_is_upstream_timeout`、`test_refresh_google_calendar_token_raises_502_when_google_unreachable` |

## 實作計畫

- **讀取**：換新開始時讀出整份 token 文件，保留 refresh token 的密文，解密後的明文送給 Google。解密失敗、沒有 refresh token 的處理不變。
- **有條件的刪除與寫入**：`backend/crud/google_tokens.py` 的刪除與寫入，filter 從只有使用者 ID 改成「使用者 ID + refresh token 密文等於讀到的密文」，回傳有沒有刪到或寫到（`deleted_count`、`matched_count`）。
  - Google 沒回新的 refresh token：只 `$set` access token 與 `updated_at`。
  - Google 回了新的 refresh token：一起 `$set` 加密後的新 refresh token。
  - 比對用讀出的密文，不能用明文重新加密：同一個值每次加密的結果不同。
- **條件不成立時**：`refresh_google_calendar_token` 重讀資料庫裡現在的 access token（`get_google_calendar_token`）並回傳；沒有 token 時丟 `ReauthRequiredError`；解密失敗時丟 `ReauthRequiredError`，不刪 token。記一筆 info log，只寫 clerk_id，不寫 token。
- **`invalid_grant` 刪除發生 `PyMongoError`**：照現在回「請重新連接」。
- 呼叫端（`calendar_service.py`）不用改：它拿到的 access token 不能用時，原本就會回「請重新連接」。
- 不用改 `docs/api.md`、`docs/architecture.md`、`frontend/types/`：endpoint、回應格式與 collection 都不變。

**考慮過、沒選的做法**
- 比對 `created_at`（重新連接時才更新的時間）或另加版本欄位：能分辨「重新連接」與「另一個請求換新」，但要新增或依賴額外欄位；比對 refresh token 密文配合需求 6，兩個同時換新的情況也能正常寫入，不用改資料結構。
- 條件不成立時回錯誤請使用者重新整理：開發者選擇改用資料庫裡現在的 access token，使用者不會看到錯誤。
- 換新拿鎖：見「不做」。

## 測試對應

### AC1～AC6、R2：`backend/tests/unit/test_google_oauth.py`

「重新連接」用 `save_google_calendar_token` 模擬，在換新讀出 refresh token 之後、寫入資料庫之前呼叫。

| AC / R | 情境 | 預期 |
|---|---|---|
| AC1（重現 bug） | 存舊 token；Google 回應前重新連接存 new-access／new-refresh；Google 回 `invalid_grant` | 換新回傳 new-access；資料庫的 access token、refresh token 解密後是 new-access、new-refresh |
| AC2（重現 bug） | 存舊 token；Google 回應前重新連接存 new-access／new-refresh；Google 回 200，access token 是 refreshed-access、沒有 refresh token | 換新回傳 new-access；資料庫解密後是 new-access、new-refresh |
| AC2 | 同上，但 Google 也回了新的 refresh token rotated-refresh | 換新回傳 new-access；資料庫解密後是 new-access、new-refresh |
| AC3 | 存舊 token；Google 回應前刪掉整份 token；Google 回 200 | 丟 `ReauthRequiredError`（`REAUTH_REQUIRED`）；資料庫沒有 token 文件 |
| AC3 | 存舊 token；Google 回應前刪掉整份 token；Google 回 `invalid_grant` | 丟 `ReauthRequiredError`（`REAUTH_REQUIRED`）；資料庫沒有 token 文件 |
| AC4 | 存舊 token；Google 回應前把文件換成另一份，其中 access token 是解不開的密文；Google 回 200 | 丟 `ReauthRequiredError`（`REAUTH_REQUIRED`）；資料庫文件和換上去的那份相同 |
| AC5 | 存舊 token；兩個換新都讀出後，Google 依序回 200（access-1、access-2，都沒有 refresh token） | 兩個換新各回 access-1、access-2，都沒丟錯；資料庫的 refresh token 密文和一開始存的相同 |
| AC6 | 存舊 token；兩個換新都讀出後，第一個 Google 回 200（access-1、rotated-refresh），第二個回 200（access-2、沒有 refresh token） | 第一個回 access-1；第二個回 access-1，沒丟錯；資料庫解密後是 access-1、rotated-refresh |
| R2 | 存舊 token；Google 回 200（new-access、rotated-refresh） | 回 new-access；資料庫解密後是 new-access、rotated-refresh |

### AC7：`backend/tests/unit/test_google_tokens.py`

AC1、AC2 分不出「寫入條件比對」和「Google 回應後先讀再比對」，所以另外直接測 crud 的有條件刪除與寫入。

| 情境 | 預期 |
|---|---|
| 存一份 token；用不相符的密文呼叫有條件寫入 | 回傳沒有寫到；資料庫文件不變 |
| 存一份 token；用不相符的密文呼叫有條件刪除 | 回傳沒有刪到；資料庫文件還在 |
| 存一份 token；用讀出的密文呼叫有條件寫入、有條件刪除 | 分別回傳有寫到、有刪到 |
