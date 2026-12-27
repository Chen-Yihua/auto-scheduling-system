# 外部平台同步的寫入改用交易

- 狀態：部分被 [外部平台同步分清楚刪除、完成與改派](issue-203-sync-deletion.md) 取代（AC8）
- 等級：高風險（改變同時同步、同步途中帳號變更、寫到一半失敗時的資料狀態，屬於和外部平台同步的一致性）
- 規格審查：有
- PR：#254

## 簡短說明

外部平台同步（GitHub、Jira、Moodle）抓完資料後的寫入，改成在一個交易（transaction：多筆資料庫寫入要嘛全部寫入，要嘛全部不寫入）裡完成。寫到一半失敗，或寫入途中帳號被重新連結、刪除時，這次同步寫入的項目全部退回。原本的寫入鎖拿掉，兩次同步同時寫入改由交易的衝突偵測處理。

## 背景

同步寫入項目要寫很多份文件，現在一筆一筆寫，有三個問題：

- 寫到一半資料庫出錯時，已寫入的項目留著，卻沒有刪掉平台上已不存在的項目，也沒有記下同步結果，資料庫留下一半新、一半舊的資料。
- 寫入途中帳號被重新連結或刪除時，舊連結已寫入的項目留著，要等連結後的同步（`backend/crud/linked_account.py:118-119`）寫完才會被換掉。
- 為了不讓兩次同步交錯寫入，用了寫入鎖，要另外處理鎖過期與釋放。

現在的流程（`backend/platforms/linked_account_sync.py` 的 `sync_account`，規格見 [issue-13](issue-13-scheduled-sync.md) 實作計畫第 2 點）：

1. 讀帳號、記下 `link_id`（每次連結產生的值），抓資料（不上鎖）。
2. 在 `linkedAccounts` 上搶寫入鎖（`sync_lock_owner`、`sync_lock_until`，5 分鐘過期）；等 10 秒拿不到就回「等不到鎖」，立即同步沒有舊資料時回 503 `SERVICE_UNAVAILABLE`。
3. 比對 `sync_started_at`，比較早開始的同步放棄（被取代）；否則寫入自己的 `sync_started_at`。
4. 逐筆 upsert（有就更新、沒有就新增）項目。
5. 重讀帳號：`link_id` 變了回「帳號已變更」，鎖不是自己的回「鎖被拿走」。兩種都不刪項目、不寫同步結果，但第 4 步寫入的項目留著。
6. 刪掉平台上已不存在的項目，寫入同步結果，釋放鎖。

交易的共用函式 `run_transaction`（`backend/core/database.py`，重跑的時間上限 10 秒）與規則見 [ADR 0008](../decisions/0008-multi-document-transactions.md)：抓資料（呼叫外部平台）不放進交易。MongoDB 對交易的行為（規格審查時在測試用的 MongoDB 7 實測）：

- 兩個交易寫同一份文件：後寫的那個立刻衝突，由驅動程式整個重跑。
- 交易讀完一份文件後，交易外先改了它，交易再寫這份文件時衝突、重跑。
- 交易已經寫了一份文件、還沒提交時，交易外要改這份文件，會等交易提交後才寫入。

## 需求

### 寫入一起成功或一起不寫入

1. 同步抓完資料後，寫入項目、刪除平台上已不存在的項目、寫入 `sync_started_at` 與同步結果，在同一個交易裡完成；任何一步失敗，全部不寫入。
2. 抓取失敗時，寫入 `sync_started_at` 與同步結果（`last_sync_error_code`）在同一個交易裡完成，項目不動。

### 同步途中帳號變更

3. 交易一開始讀帳號：帳號不存在或 `link_id` 和抓資料前不同，回「帳號已變更」，什麼都不寫入。
4. 交易讀完帳號後、寫入帳號文件前，帳號被重新連結、更新憑證或刪除：這次同步寫入的項目全部退回，`sync_started_at`、同步結果都不變，回「帳號已變更」；重新連結、更新憑證、刪除帳號的請求不用等同步結束。
5. 同步交易已經寫入帳號文件、還沒提交時才到的重新連結、更新憑證或刪除帳號，等同步提交後才寫入；同步的結果保留，之後照現有規則處理（重新連結後跑連結後的同步；刪除帳號時項目留著，和現在取消連結相同）。

### 同時有兩次同步

6. 同一個帳號同時有兩次同步時，以比較晚開始抓資料的那一次為準，不論哪一次先寫完；資料庫的項目與同步結果是那一次的完整結果，不會混合兩次的項目。
7. 拿掉寫入鎖：同步不再等鎖，也不再有「等不到鎖」與「鎖被拿走」兩種結果。立即同步不再因為等不到鎖回 503 `SERVICE_UNAVAILABLE`；「等不到鎖時退回舊資料，`X-Auth-Error` 照資料庫記的最近一次同步結果」的規則（issue-101，PR #210）不再適用。

### 既有資料、重跑與等待

8. 帳號上留著舊的寫入鎖欄位（`sync_lock_owner`、`sync_lock_until`，包括還沒過期的）時，同步照常寫入，並清掉這兩個欄位。
9. 同步只更新平台來的欄位，不改使用者設定的欄位（priority、duration、done、completed_at 等）；依資料庫既有值決定的平台欄位（`platform_completed_at`、資料庫沒有而平台已完成的項目不寫入），用交易（包括重跑）時讀到的值。
10. 交易重跑超過時間上限時，什麼都不寫入，照現在資料庫錯誤的處理回應（立即同步回 500 或 503，定時同步算進 `failed`）；有舊資料也不退回。
11. 交易外的單筆寫入（使用者改外部項目的排程欄位或完成狀態、確認排程寫回事件編號、刪除使用者）遇到同步交易已寫入、還沒提交的文件時，等同步交易結束才寫入（最多約 10 秒），寫入結果照現有規則。

## 不做

- **刪除帳號途中其他請求寫入留下的資料（#253）**：只靠交易擋不住刪除之後才開始的寫入，另外處理。
- **更新憑證期間帳號被刪除又重新連結（#248）、換新 Google token 時重新連接（#249）**：只改一份文件，用寫入條件處理，不用交易。
- **把抓資料放進交易**：抓資料要呼叫外部平台（Moodle 要開瀏覽器），不能放進交易（ADR 0008）。
- **改 ADR 0005 錯誤碼表裡「同步時等不到寫入鎖」的描述**：ADR 記錄當時的決定，不改內容。
- **部署切換期間新舊版本同時同步**：舊版（拿鎖、逐筆寫入）比較早開始的同步，可能在新版提交後才寫入項目、蓋掉新版寫入的平台欄位；舊版之後會發現鎖不是自己的，不刪項目、不寫結果。部分平台欄位可能暫時是舊的，平台上已刪除的項目也可能暫時重新出現；下一次同步就會更正，接受這個風險。

## 假設

1. 用批次寫入後，一次同步能在 10 秒內寫完，這 10 秒也包括等另一次同步提交的時間。依據：實作改用 `bulk_write`，一次往返寫入所有項目；目前沒有實際的項目筆數資料。不成立時：項目很多的帳號每次同步都逾時、什麼都寫不進去，立即同步回 500 或 503。

## 驗收條件

### 寫到一半失敗或帳號變更時，項目和同步前相同

| # | 需求 | 條件 |
|---|---|---|
| AC1 | 1、4 | 資料庫裡已有項目 X、Y。同步抓到 Y、Z，寫入項目期間、還沒寫入同步結果前，帳號被重新連結（`link_id` 改變）：這次同步回「帳號已變更」；資料庫的項目仍是 X、Y，內容和同步前相同；`sync_started_at`、`last_synced_at`、`last_sync_error_code` 都和同步前相同；重新連結的請求不用等同步結束就完成 |
| AC2 | 1、4 | AC1 的情況改成帳號被刪除：回「帳號已變更」；立即同步回 409 `NOT_LINKED`；這次同步沒有留下任何項目 |
| AC3 | 1 | 同步抓到 Y、Z，刪除已不存在的項目時資料庫出錯：項目、`sync_started_at`、同步結果都和同步前相同；立即同步回錯誤，定時同步這個帳號算進 `failed` |
| AC4 | 2、4 | 抓取失敗；交易讀完帳號、寫入前，帳號被重新連結：回「帳號已變更」；`last_sync_error_code` 和 `sync_started_at` 都和同步前相同 |
| AC5 | 5 | 同步交易已寫入帳號文件、還沒提交時，帳號被重新連結：重新連結等同步提交後才寫入；最後 `link_id` 是重新連結的值，同步寫入的項目與同步結果保留 |

### 同時有兩次同步，結果是比較晚開始那次的完整結果

| # | 需求 | 條件 |
|---|---|---|
| AC6 | 6 | 同步 S1 先開始、S2 後開始，兩次抓到的項目不同；S1 在交易裡讀完帳號、寫入前停住，S2 寫入並提交，S1 再繼續：S1 回「被取代」；資料庫的項目、同步結果都是 S2 的，沒有 S1 獨有的項目 |
| AC7 | 6 | 兩次抓到的項目至少一筆相同。S2 寫完項目、寫帳號前停住；S1 開始寫入、因衝突重跑，重跑時等 S2 提交後才繼續：S1 回「被取代」；資料庫的項目與同步結果都是 S2 的完整結果 |
| AC8 | 6、7 | 資料庫沒有舊資料。另一次比較早開始的同步寫完項目、還沒提交時按立即同步，兩次抓到的項目至少一筆相同：立即同步不回 503；因衝突重跑，等對方提交後寫入，回這次抓到的項目 |
| AC9 | 6、7 | 另一次比較晚開始的同步寫完項目、還沒提交時按立即同步，兩次抓到的項目至少一筆相同：立即同步因衝突重跑，等對方提交後回資料庫目前的項目（被取代） |

### 技術保證

| # | 需求 | 條件 |
|---|---|---|
| AC10 | 8 | 帳號上有別人的、還沒過期的 `sync_lock_owner`、`sync_lock_until`：同步照常寫入項目與同步結果，寫完後這兩個欄位不存在 |
| AC11 | 9 | 同步交易讀完帳號、批次寫入項目前，使用者把 Y 的 priority 改成「高」並提交，同步因衝突至少重跑一次：最後 Y 的 priority 是「高」，平台欄位是這次同步抓到的值 |
| AC12 | 10 | 交易一直衝突、超過時間上限：什麼都不寫入；立即同步回 500 或 503（和其他資料庫錯誤相同），定時同步算進 `failed` |
| AC13 | 3～7 | 定時同步的計數：「被取代」「帳號已變更」算進 `skipped`，抓取失敗與資料庫錯誤算進 `failed`；不再有「等不到鎖」「鎖被拿走」 |
| AC14 | 11 | 同步交易寫入項目 Y 之後、提交前，使用者把 Y 標記完成：使用者的請求等同步提交後才寫入，最後 Y 是已完成，平台欄位是這次同步抓到的值 |

### 回歸保證

| # | 既有行為 | 保護它的測試 |
|---|---|---|
| R1 | 比較早開始的同步比較晚寫入時，項目與同步結果是比較晚開始那次的，比較早開始的不能刪掉比較晚開始那次寫入的項目（issue-13 AC46～AC48） | `test_linked_account_sync.py` 的 `test_earlier_sync_finishing_later_is_superseded` |
| R2 | 同步更新既有項目時保留使用者設定的欄位；不改其他使用者的資料（issue-13 AC49、AC50） | `test_linked_account_sync.py`、`test_linked_account_sync_items.py` 既有測試 |
| R3 | 寫入前帳號已被刪除或重新連結，不寫入任何項目與同步結果（issue-13 AC54、AC55） | `test_account_deleted_during_fetch_writes_nothing`、`test_relinked_during_fetch_writes_nothing` |
| R4 | 立即同步的回應：被取代回資料庫目前的項目；憑證解不開回 `REAUTH_REQUIRED`；憑證不完整回 `NOT_LINKED`；同步途中帳號刪除回 `NOT_LINKED`；換成另一次連結回資料庫目前的項目（issue-13 AC57、AC60～AC62、AC64、AC65） | `test_platform_router.py` 既有測試；`test_results_replaced_by_another_sync_return_db_items` 拿掉 `LOCK_LOST` 參數；`test_account_deleted_while_writing_is_not_linked` 改成不用 `paused_write` 的鎖設定，驗證不變 |
| R5 | 抓取失敗時有舊資料就退回舊資料並帶 `X-Data-Stale: true`，沒有就照失敗原因回錯誤 | `test_platform_router.py` 既有測試 |
| R6 | 憑證解不開時不寫任何欄位（issue-13 AC60、AC61） | `test_undecryptable_credentials_write_nothing` |
| R7 | 立即同步成功與退回舊資料時，回應項目都不含使用者設定的欄位（ADR 0006） | `test_platform_sync_api.py` 的 `test_ac1_ac2_sync_response_has_no_user_fields`，退回舊資料的情境改成用抓取失敗製造，驗證不變 |
| R8 | 同步寫入的完成狀態照 ADR 0006：資料庫沒有、平台已完成的項目不寫入；平台沒給完成時間時保留舊的 `platform_completed_at`；平台未完成時是 None（issue-13 AC15、AC16、AC41～AC46） | `test_linked_account_sync_items.py` 既有測試 |

## 實作計畫

### `backend/platforms/linked_account_sync.py`

- 抓資料前的步驟不變：讀帳號、記 `link_id`、解密憑證、抓資料。
- 抓完後用 `run_transaction` 執行一個交易，裡面依序：
  1. 用 session 讀帳號；不存在或 `link_id` 不同 → 回「帳號已變更」。
  2. 已存的 `sync_started_at` 比這次晚 → 回「被取代」。
  3. 抓取成功時，用 session 讀既有項目、批次 upsert 項目（`bulk_write`）、刪除已不存在的項目。
  4. 最後才寫帳號文件：`sync_started_at`、同步結果（成功時 `last_synced_at`、`last_sync_error_code: None`；失敗時 `last_sync_error_code`），`$unset` 舊的 `sync_lock_owner`、`sync_lock_until`（需求 8）。寫入條件帶 `_id` 與 `link_filter`。
- 帳號文件放最後寫的原因：第 3 步期間，交易外的重新連結、刪除帳號可以直接寫入，交易第 4 步寫帳號時衝突、重跑，重跑時第 1 步回「帳號已變更」（需求 4）。先寫帳號的話，交易外的寫入會等同步提交，同步不會退回。兩次同步最後都寫同一份帳號文件，所以仍然一定會互相衝突（需求 6）。
- 第 4 步的條件沒對到（帳號在交易外被刪掉、衝突以外的情況）時，回「帳號已變更」並丟例外讓交易撤銷，不留下第 3 步的寫入。
- 「帳號已變更」「被取代」在第 1、2 步時還沒寫入任何東西，正常回傳。
- 移除 `_acquire_lock`、`_changed_or_lost`、`LOCK_TTL`、`LOCK_WAIT_SECONDS`、`LOCK_POLL_SECONDS`，以及 `SyncOutcome.LOCK_TIMEOUT`、`SyncOutcome.LOCK_LOST`。
- `upsert_items`、`delete_missing_items` 加選填的 `session`；`upsert_items` 改用 `bulk_write`。
- 模組 docstring 改成現在的做法。

### 呼叫端

- `backend/platforms/router.py`：移除 `LOCK_TIMEOUT` 的分支（`_stale_or_raise` 的 503、`sync_platform_items_now` 的判斷），註解「被取代、鎖被拿走、帳號已變更」改成「被取代、帳號已變更」。
- `backend/routers/scheduled_sync.py`：不用改，`_SKIPPED` 沒有鎖的兩種結果；其他結果照舊算 `failed`。
- `backend/crud/linked_account.py`：不用改，只看是不是 `SUCCEEDED`。

### 測試

- 模擬同時操作：讓一方在讀完帳號後、或寫完項目（批次寫入，同一批的項目都算已寫入）後停住。不要讓交易已寫入某份文件時停住，再用另一個交易或交易外的寫入改同一份文件並等它完成：那一方會一直衝突或一直等。
- `backend/tests/unit/sync_fakes.py`：`PausingCollection` 改成也能攔 `bulk_write`（或改在交易函式裡的指定步驟停住）；刪除 `expire_lock`、`hold_lock_by_someone_else`。
- 兩次同步交錯的測試（AC7～AC9）：讓重跑的一方在第二次嘗試開頭等對方的 task 完成才繼續，結果才固定。
- 刪除只驗證鎖的測試：
  - `test_linked_account_sync.py`：autouse fixture `fast_lock_polling`、`test_lock_held_by_another_sync_times_out_without_writing`、`test_later_sync_waits_for_lock_while_earlier_sync_writes`、`test_earlier_sync_whose_lock_expired_cannot_delete_or_record`、`test_sync_releases_only_its_own_lock`、`test_earlier_sync_taking_expired_lock_of_later_sync_is_superseded`、`test_lock_taken_while_writing_items_is_lock_lost`。
  - `test_platform_router.py`：`test_lock_timeout`、`test_lock_taken_while_writing_returns_db_items`。
  - `test_platform_sync_api.py`：`test_lock_wait_timeout`、`test_issue_101_lock_timeout_auth_error_follows_db`。
- 改寫：
  - `test_linked_account_sync.py` 的 `test_relinked_while_writing_items_cannot_delete_or_record`、`test_account_deleted_while_writing_items_is_account_changed` 改成驗證 AC1、AC2。
  - `test_scheduled_sync_api.py` 的 `test_each_result_is_counted_in_its_category`：拿掉 locked 帳號與 `LOCK_WAIT_SECONDS`；`_DeletesAccountOnWrite` 改成在寫項目時刪帳號（不是寫帳號時），預期的計數照 AC13 調整，驗證每一種結果都算進正確的類別。
  - `test_scheduled_sync_router.py` 的 `test_each_outcome_is_counted_in_its_category`：拿掉兩種鎖的結果，預期改成 `failed: 1, skipped: 4`，docstring 一起改。
  - R4、R7 列的測試照上表改。

### 文件

- `docs/api.md` 第 47 行：刪掉「等不到寫入鎖」那一條。
- `docs/architecture.md` 第 39 行：`linkedAccounts` 不再存寫入鎖；同步的寫入用交易（ADR 0008）。
- `docs/architecture.md` 第 46 行：不再先拿鎖，改成在交易裡比對開始時間，兩次同步同時寫入時由交易的衝突決定誰重跑。
- `docs/specs/issue-13-scheduled-sync.md` 狀態加上「部分被 [外部平台同步的寫入改用交易](sync-transactions.md) 取代（需求 13a 的等不到鎖與鎖被拿走、需求 24b、24e、AC51、AC52、AC53、AC58、AC59、AC63、AC67 的等不到鎖與鎖被拿走、AC68、AC69，實作計畫第 1、2、4、5 點的寫入鎖）」。AC69 由本規格 AC1 取代（寫入項目期間更新憑證，項目也退回）。

### 考慮過、沒選的做法

- **保留寫入鎖，只把寫入放進交易**：鎖和交易做的是同一件事（讓兩次同步不要交錯寫入），留著要多維護鎖過期、釋放的邏輯。
- **交易一開始就寫帳號文件**：寫入項目期間的重新連結、刪除帳號會等同步提交，同步不會退回，需求 4 做不到。
- **寫入失敗時逐筆刪掉這次寫入的項目**：補救本身也可能失敗，而且分不出哪些項目原本就存在（ADR 0008 放棄的做法）。

## 測試對應

| AC / R | 測試位置 | 情境 | 預期 |
|---|---|---|---|
| AC1 | `backend/tests/unit/test_linked_account_sync.py` | 資料庫有 X、Y；同步抓到 Y、Z，寫完項目、寫帳號前停住；另一個請求改帳號的 `link_id`（設 2 秒上限）；同步再繼續 | 改 `link_id` 的請求在上限內完成；同步回「帳號已變更」；項目仍是 X、Y 且內容不變；Z 不存在；三個同步欄位和同步前相同 |
| AC2 | 同上 | 同 AC1，改成刪除帳號 | 刪除在上限內完成；回「帳號已變更」；項目仍是 X、Y；Z 不存在 |
| AC2 | `backend/tests/unit/test_platform_router.py` | 立即同步寫完項目、寫帳號前停住，帳號被刪除，再繼續 | 409 `NOT_LINKED` |
| AC3 | `backend/tests/unit/test_linked_account_sync.py` | 資料庫有 X、Y；同步抓到 Y、Z，刪除已不存在的項目時丟 `PyMongoError` | 丟 `PyMongoError`；項目仍是 X、Y 且 Y 的內容不變；Z 不存在；同步欄位不變 |
| AC3 | `backend/tests/unit/test_scheduled_sync_router.py` | 定時同步時某個帳號的同步丟 `PyMongoError` | 這個帳號算進 `failed`，下一個帳號照常同步 |
| AC4 | `backend/tests/unit/test_linked_account_sync.py` | 抓取失敗；交易讀完帳號後停住，另一個請求改 `link_id`，再繼續 | 回「帳號已變更」；`last_sync_error_code`、`sync_started_at` 不變 |
| AC5 | 同上 | 同步寫完帳號文件、提交前停住；另一個 task 改 `link_id`（不等它完成）；放行同步，再等改 `link_id` 的 task 完成 | 放行同步前，改 `link_id` 的 task 還沒完成；同步成功；最後 `link_id` 是新的值；項目是同步抓到的 |
| AC6 | 同上 | S1 先開始、S2 後開始，抓到的項目不同；S1 讀完帳號後停住；S2 寫入並提交；S1 繼續 | S1 回「被取代」；項目與同步結果都是 S2 的；沒有 S1 獨有的項目 |
| AC7 | 同上 | 兩次抓到的項目有一筆相同；S2 寫完項目、寫帳號前停住；S1 開始寫入，確認 S1 因衝突重跑後放行 S2，S1 的第二次嘗試等 S2 完成才繼續 | S1 回「被取代」；項目與同步結果都是 S2 的完整結果 |
| AC8 | `backend/tests/unit/test_platform_router.py` | 資料庫沒有項目；比較早開始的同步寫完項目、寫帳號前停住；立即同步開始（項目有一筆相同），確認它因衝突重跑後放行對方，立即同步的第二次嘗試等對方完成才繼續 | 立即同步回這次抓到的項目，不回 503 |
| AC9 | 同上 | 比較晚開始的同步寫完項目、寫帳號前停住；立即同步開始（項目有一筆相同），確認它因衝突重跑後放行對方，立即同步的第二次嘗試等對方完成才繼續 | 立即同步回資料庫目前的項目（對方的） |
| AC10 | `backend/tests/unit/test_linked_account_sync.py` | 帳號上有別人的、10 分鐘後才過期的鎖欄位 | 同步成功；項目寫入；帳號沒有 `sync_lock_owner`、`sync_lock_until` |
| AC11 | 同上 | 交易讀完帳號後、批次寫入項目前停住；另一個請求把 Y 的 priority 改成「High」並等它完成；同步繼續 | 同步至少重跑一次；Y 的 priority 是「High」；Y 的平台欄位是這次抓到的值 |
| AC12 | 同上 | `run_transaction` 的時間上限改成很短，讓交易一直遇到暫時性錯誤 | 丟 `PyMongoError`；項目與同步欄位都不變 |
| AC13 | `backend/tests/integration/test_scheduled_sync_api.py` | 改寫後的 `test_each_result_is_counted_in_its_category` | 被取代、帳號已變更算 `skipped`；抓取失敗、資料庫錯誤算 `failed`；成功算 `succeeded` |
| AC13 | `backend/tests/unit/test_scheduled_sync_router.py` | 改寫後的 `test_each_outcome_is_counted_in_its_category` | 被取代、帳號已變更算 `skipped`；抓取失敗、資料庫錯誤算 `failed` |
| AC14 | `backend/tests/unit/test_linked_account_sync.py` | 同步寫完 Y、提交前停住；另一個 task 呼叫標記完成（不等它完成）；放行同步，再等標記完成的 task | 標記完成在同步提交後完成；Y 是已完成；Y 的平台欄位是同步抓到的值 |
