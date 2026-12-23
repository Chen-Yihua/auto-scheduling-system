# 更新外部平台憑證時，舊的更新不能蓋掉新的連結

- 狀態：已核准
- 等級：高風險（改變同時操作時資料會變成什麼：兩個操作重疊時，誰的憑證留在資料庫）
- 規格審查：有
- issue：#248
- PR：#255

## 簡短說明

更新外部平台的憑證時，後端要先向平台驗證，等待期間使用者可能在別的分頁刪除帳號、重新連結，或也改了憑證。修正後，等待中的那次更新驗證完時，如果帳號已經被別的操作換掉，就不寫入，請使用者重新整理頁面；先完成的操作保留。

## 背景

issue：[#248](https://github.com/Chen-Yihua/auto-scheduling-system/issues/248)

重現步驟（以 Moodle 為例，驗證要開瀏覽器，可能十幾秒）：

1. 使用者在分頁 A 更新 Moodle 的密碼，送出後後端開始向 Moodle 驗證。
2. 驗證還沒完成時，使用者在分頁 B 刪除 Moodle 帳號，再用另一組帳號密碼重新連結。分頁 B 的連結成功。
3. 分頁 A 的驗證完成，後端把分頁 A 送出的帳號密碼寫進資料庫。

- 實際：資料庫裡變成分頁 A 那組帳號密碼，分頁 B 剛連結的被蓋掉。之後同步的是分頁 A 那組帳號，畫面上沒有任何提示。
- 預期：分頁 A 不寫入，顯示錯誤；資料庫裡保留分頁 B 連結的帳號。

GitHub、Jira 更新憑證時也要驗證，有同樣的問題，只是驗證比較快，比較不容易碰到。原因見「實作計畫」。

## 需求

### 舊的更新不能蓋掉新的連結

下面的「分頁 A 的更新」指：分頁 A 送出憑證更新，後端還在向平台驗證。

1. 分頁 A 的更新驗證期間，分頁 B 刪除了帳號（之後有沒有重新連結都一樣）：分頁 A 驗證完後不寫入，顯示「帳號已刪除或重新連結，請重新整理頁面後再試」。
2. 分頁 B 的刪除與重新連結照常完成，不受分頁 A 影響。
3. 分頁 A 和分頁 C 同時更新同一個帳號的憑證，驗證時間重疊：先寫入的保留；後寫入的那個不寫入，顯示同樣的錯誤。
4. 分頁 A 不寫入時，也不會用分頁 A 的憑證同步。
5. 分頁 A 驗證期間沒有別的分頁刪除、重新連結或更新憑證時，分頁 A 照常更新。系統在這段時間跑了一次同步，也照常更新。
6. GitHub、Jira、Moodle 都照第 1–5 條處理。
7. 上線前就連結、之後沒換過憑證的帳號，也照第 1–5 條處理。

## 不做

- 不分開顯示「被刪除」和「被重新連結」：兩種情況使用者要做的事一樣，都是重新整理頁面，所以顯示同一句。
- 前端不改：前端現在就會在「<平台> 儲存失敗」下面顯示後端給的說明，不會自動重新整理頁面。
- 不處理「頁面開著很久、畫面上的帳號早已過時」：後端只看得到分頁 A 驗證的這段時間內有沒有別的操作，看不到使用者的畫面有多舊。
- 不改「只改帳號狀態這類不需要驗證的欄位」的更新：沒有驗證的等待時間，就沒有這個問題。
- 不改新增連結：同一個平台已經連結時，新增連結本來就會失敗，顯示已經綁定過。

## 驗收條件

### 舊的更新不能蓋掉新的連結

| # | 需求 | 條件 |
|---|---|---|
| AC1 | 1、2、4、6 | GitHub、Jira、Moodle 各自：分頁 A 的更新驗證期間，分頁 B 刪除帳號後重新連結 → 分頁 A 收到 404，說明是「帳號已刪除或重新連結，請重新整理頁面後再試」；資料庫裡是分頁 B 連結的帳號，完全沒被改；沒有用分頁 A 的憑證同步 |
| AC2 | 3、4 | 分頁 A 的更新驗證期間，分頁 C 先更新了同一個帳號的憑證 → 分頁 A 收到 404，說明是「帳號已刪除或重新連結，請重新整理頁面後再試」；資料庫裡是分頁 C 的憑證，完全沒被改；沒有用分頁 A 的憑證同步 |
| AC3 | 1、4 | 分頁 A 的更新驗證期間，分頁 B 刪除帳號、沒有重新連結 → 分頁 A 收到 404，說明是「帳號已刪除或重新連結，請重新整理頁面後再試」；資料庫裡沒有這個帳號；沒有同步 |

### 沒有別的操作時照常更新

| # | 需求 | 條件 |
|---|---|---|
| AC4 | 5 | 分頁 A 的更新驗證期間，系統剛好跑完一次同步、寫下同步結果，沒有人刪除、重新連結或更新憑證 → 分頁 A 照常更新、同步一次，回成功 |

### 技術保證

| # | 需求 | 條件 |
|---|---|---|
| AC5 | 7 | 上線前連結、之後沒換過憑證的帳號：分頁 A 的更新驗證期間沒有別的操作時照常更新；分頁 B 刪除後重新連結，或分頁 C 先更新了憑證時，分頁 A 收到 404，說明是「帳號已刪除或重新連結，請重新整理頁面後再試」，資料庫裡的帳號完全沒被改，沒有用分頁 A 的憑證同步 |
| AC6 | 1、3 | 後端檢查「帳號有沒有被換掉」和寫入之間沒有空檔：不會有別的操作剛好在檢查通過之後、寫入之前換掉帳號 |

### 回歸保證

| # | 既有行為 | 保護它的測試 |
|---|---|---|
| R1 | 只改不需重新驗證的欄位（例如 `status`）時，不檢查 `link_id`、不換 `link_id`、不同步，照常寫入 | `backend/tests/unit/test_linked_account_crud.py` 的 `test_update_github_account_basic`；`backend/tests/integration/test_linked_account_sync_scenario.py` 的 `test_update_without_reverify_does_not_sync` |
| R2 | 要更新憑證的帳號一開始就不存在：不呼叫平台驗證，PATCH 回 404 | `test_linked_account_crud.py` 的 `test_update_account_that_does_not_exist_returns_false_without_calling_platform`；PATCH 回應的 `detail` 改成「帳號已刪除或重新連結，請重新整理頁面後再試」，見 R4 |
| R3 | 沒有同時變更時，更新憑證照常驗證、加密後寫入、換新的 `link_id`，並同步一次 | `test_linked_account_crud.py` 的 `test_update_github_account_with_token`、`test_update_jira_account_with_domain_reverifies` 等更新測試；`test_linked_account_sync_scenario.py` 裡 AC42、AC43 的測試 |
| R4 | PATCH 找不到帳號時回 404 `NOT_FOUND` | `backend/tests/unit/test_linked_account_router.py` 的 `test_update_linked_account_fail`、`backend/tests/integration/test_linked_account_api.py` 的 `test_update_linked_account_not_found`：斷言的 `detail` 從 "Linked account not found" 改成「帳號已刪除或重新連結，請重新整理頁面後再試」，其他斷言不變 |

## 實作計畫

原因：更新憑證的流程（`update_linked_account_by_clerk_id`，`backend/crud/linked_account.py:99`）是讀出帳號 → 向平台驗證 → 產生新的 `link_id`（每次連結或更新憑證時換新的值，用來分辨是哪一次連結）→ 用 `update_one({"_id": ...})` 寫入（`:115`）。寫入條件只有 `_id`（`{clerk_id}_{platform}`），刪除後重新連結的帳號 `_id` 相同，所以會被寫到。

判斷「帳號被換掉」的方式：比對驗證前讀到的 `link_id` 和寫入時資料庫裡的 `link_id`。刪除後重新連結、另一個請求更新憑證，都會換掉 `link_id`；同步只寫同步結果的欄位（`sync_started_at`、`last_synced_at`、`last_sync_error_code` 等，和連結資訊存在同一份帳號文件），不換 `link_id`，所以不會被誤擋（需求 5）。上線前建立的帳號沒有 `link_id`：驗證前讀到的帳號沒有 `link_id` 時，要求資料庫裡的帳號也還是沒有 `link_id`，重新連結或更新過的帳號一定有 `link_id`，所以會被擋下（需求 7）。這個規則和同步用的 `_link_filter`（`backend/platforms/linked_account_sync.py`）相同。

1. `backend/crud/linked_account.py` 的 `update_linked_account_by_clerk_id`：需要重新驗證時，記下驗證前讀到的 `link_id`，寫入條件改成 `_id` 加上 `link_id` 的條件。不需重新驗證時，寫入條件維持只有 `_id`。
2. `link_id` 條件的規則和同步共用同一個函式。把 `backend/platforms/linked_account_sync.py` 的 `_link_filter` 改成公開的函式，讓 crud 引用，不在兩個地方各寫一份。
3. `backend/routers/linked_account.py` 的 PATCH：404 的 `detail` 改成「帳號已刪除或重新連結，請重新整理頁面後再試」。crud 回傳 False 時，分不出是一開始就不存在，還是驗證期間被換掉，所以所有 PATCH 的 404 都用同一句。
4. `docs/api.md` 的 PATCH `/users/me/linked-accounts/{platform}` 那一列補上：驗證期間帳號被刪除、重新連結或被另一個請求更新時不寫入、不同步，回 404。

考慮過、沒選的做法：

- **用交易包住「讀出、比對、寫入」**：只寫一份文件，`update_one` 帶條件本身就是原子操作（不會被別的寫入從中間插進來），交易是多餘的。驗證要十幾秒，也不能放進交易。
- **新增版本號欄位**：`link_id` 已經在每次連結、更新憑證時換新，同步也已經用它判斷，不需要另一個欄位。
- **回 409 加新的 error_code**：開發者選了回 404（見「不做」第 1 條）。
- **由前端帶上 `link_id`**：可以偵測畫面過時，但要改 API 回應與前端，超出 issue 的範圍（見「不做」第 3 條）。

## 測試對應

測試都放在 `backend/tests/unit/test_linked_account_crud.py`，用 `no_sync_after_link` fixture 檢查有沒有觸發同步。「驗證期間」的做法是：把平台驗證換成假的，在假的驗證函式裡改動資料庫。除非該列另外寫明，下表的「帳號」是資料庫裡已連結的帳號，`link_id` 是 `link-1`，存著舊的憑證。

| AC / R | 情境 | 預期 |
|---|---|---|
| AC1（重現 bug） | GitHub、Jira、Moodle 各一次（參數化，替換的是各平台的 `verify_credentials`，讓 `verify_account_update`，包括 Moodle 的覆寫，照常執行）：更新憑證，在驗證期間刪掉帳號，再插入重新連結的帳號（`link_id` 是 `link-2`、另一組憑證） | 回傳 False；資料庫裡的帳號和重新連結時插入的完全相同；沒有觸發同步。修正前這個測試會失敗：資料庫裡的憑證會變成這次更新的值 |
| AC2 | GitHub 帳號；更新 `apiKey`，在驗證期間把帳號的 `link_id` 改成 `link-2`、token 改成另一個值（模擬另一個請求先寫入） | 回傳 False；資料庫裡的帳號和先寫入的結果完全相同；沒有觸發同步 |
| AC3 | GitHub 帳號；更新 `apiKey`，在驗證期間刪掉帳號 | 回傳 False；資料庫裡找不到這個 `_id`；沒有觸發同步 |
| AC4 | GitHub 帳號；更新 `apiKey`，在驗證期間改掉 `last_sync_error_code`、`sync_started_at`，`link_id` 不動 | 回傳 True；token 是新的值；`link_id` 換成新值、不是 `link-1`；同步一次 |
| AC5 | 沒有 `link_id` 的舊 GitHub 帳號，驗證期間沒有變更 | 回傳 True；token 是新的值，有了新的 `link_id`；同步一次 |
| AC5 | 沒有 `link_id` 的舊 GitHub 帳號，驗證期間刪掉後插入有 `link_id` 的重新連結帳號 | 回傳 False；資料庫裡的帳號和重新連結時插入的完全相同；沒有觸發同步 |
| AC5 | 沒有 `link_id` 的舊 GitHub 帳號，驗證期間另一個請求先寫入（帳號有了 `link_id`、token 改成另一個值） | 回傳 False；資料庫裡的帳號和先寫入的結果完全相同；沒有觸發同步 |
| AC6 | 實作審查時檢查程式 | 比對 `link_id` 和寫入是同一次資料庫操作；AC1、AC2 的測試也會因為缺少 `link_id` 的比對而失敗 |

AC1–AC3、AC5 的 404 與 `detail`，由 R4 改過的 router 測試與 API 測試涵蓋：crud 回傳 False 時，PATCH 一律回這個 404。
