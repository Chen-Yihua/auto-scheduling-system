# Moodle 帳號名稱與密碼不寫進後端 log

- 狀態：已核准
- 等級：高風險（改變「個資、憑證不出現在 log」的保證）
- 規格審查：有
- issue：#99
- PR：#204

## 簡短說明

Moodle 登入失敗時，後端 log 不出現使用者的 Moodle 帳號名稱與密碼；`LOG_LEVEL=DEBUG` 時，Selenium 也不把登入表單輸入的帳號名稱與密碼寫進 log。

## 背景

issue：[#99](https://github.com/Chen-Yihua/auto-scheduling-system/issues/99)

使用者改了 Moodle 密碼、沒有回本系統更新時，每天的定時同步（#13）都會登入失敗，並在 Cloud Run 的 log 留下該使用者的 Moodle 帳號名稱（通常是學號）。

會寫出帳號名稱的地方：

1. `_login_to_moodle` 登入後沒導向 `https://moodle.nccu.edu.tw/my/` 時丟 `NonRetryableError`，訊息帶帳號名稱：
   - 停在 SSO 登入頁（帳密錯誤）：`f"Moodle 登入失敗，使用者：{username}"`（`backend/platforms/moodle.py:97`）。
   - 導向其他頁面：`f"Moodle 登入後導向非預期的頁面，使用者：{username}，網址：{current_url}"`（`backend/platforms/moodle.py:98-100`）。這裡也寫出完整網址，包括 `?` 後面的參數。
2. 同步（手動的 `POST /moodle/sync`、連結後同步、定時同步都經過這裡）：`fetch_with_retry` 把例外訊息寫進 log（`backend/platforms/sync.py:75`），最後一次失敗再寫一次含 traceback 的 log（`backend/platforms/sync.py:89`），traceback 的最後一行就是例外訊息。
3. 連結（`POST /users/me/linked-accounts/`）或修改（`PATCH /users/me/linked-accounts/moodle`）Moodle 帳號時的驗證：兩者都經過 `MoodlePlatform._verify`。導向其他頁面時，`_verify` 把例外訊息寫進 log（`backend/platforms/moodle.py:232`）。停在登入頁時只丟 `AppError("Moodle 帳號或密碼錯誤")`，不寫 log。

目前的例外訊息不帶密碼，但 issue 的必要條件要求 log 也不能出現密碼。

另外，`LOG_LEVEL=DEBUG` 時（預設是 INFO，`backend/core/logging_config.py`），Selenium 會在 DEBUG 層級記下每個送給瀏覽器的指令內容，其中包括 `send_keys` 輸入的帳號名稱與密碼（本機的 Selenium 4.49 是 `selenium/webdriver/remote/remote_connection.py:406`）。`backend/requirements.txt` 沒有固定 Selenium 版本，正式環境裝到的版本可能在別的模組寫這些內容。

已經不會寫出帳號名稱的地方：回給前端的 `detail`（`test_moodle_fetch_error_without_cached_data` 已驗證）、手動同步失敗時 router 的 log（`backend/platforms/router.py:46` 只寫 `error_code`）、定時同步自己的 log（`backend/routers/scheduled_sync.py:64` 只寫例外類別名稱）、連結後同步失敗的 log（`backend/crud/linked_account.py:30` 只寫例外類別名稱）。

## 需求

1. 同步 Moodle 時登入失敗（停在登入頁或導向其他頁面），後端 log 不出現 Moodle 帳號名稱與密碼。
2. 連結或修改 Moodle 帳號時驗證失敗（停在登入頁或導向其他頁面），後端 log 不出現 Moodle 帳號名稱與密碼。
3. 登入後導向其他頁面時，log 只記網址的 host 與 path，不記 `?` 後面的參數與 `#` 後面的片段；網址沒有 host（例如 `about:blank`）時只記 path。
4. `LOG_LEVEL=DEBUG` 時，`selenium` 底下的 logger 不輸出 DEBUG log。

## 不做

- 不加 log 過濾器去遮掉帳號名稱：從例外訊息拿掉就不會寫進 log，過濾器只能遮掉已知的字串。
- 不處理其他平台（GitHub、Jira）例外訊息裡的第三方回應原文：和 Moodle 帳號無關，issue 沒提到。
- 不處理 Selenium 以外的套件在 DEBUG 層級的 log：例如 urllib3 只記網址與狀態碼，不記請求內容。
- 不處理設了 Selenium 的 `SE_DEBUG` 環境變數的情況：那是明確要求 Selenium 輸出除錯 log 的開關，Selenium 被 import 時會自己把 `selenium` logger 設成 DEBUG，蓋掉需求 4 的設定，帳號名稱與密碼會寫進 log。repo 內沒有任何地方設它。
- 不清除已寫進 Cloud Run 的舊 log：log 依 Cloud Logging 的保存期限自動刪除（`_Default` bucket 預設 30 天）。

## 假設

1. 測試只走 `POST /moodle/sync`，不另外測定時同步（`POST /internal/scheduled-sync`）：兩者寫 log 的地方都是 `fetch_with_retry`，定時同步自己的 log 只寫例外類別名稱。
2. Selenium 的 log 整個 `selenium` logger 固定在 INFO 以上，不只 `selenium.webdriver.remote.remote_connection`：Selenium 版本沒固定，之後改了寫指令內容的模組名稱，仍然擋得住。
3. 導向其他頁面時，log 裡的 host 與 path 不帶個資：SSO 的錯誤頁網址是固定的頁面路徑，例如 `i.nccu.edu.tw/sso_app/Error.aspx`。

## 驗收條件

| # | 需求 | 條件 |
|---|---|---|
| AC1 | 1 | `POST /moodle/sync` 時登入停在 SSO 登入頁，後端 log（含 traceback）不出現該帳號的 Moodle 帳號名稱 |
| AC2 | 1 | `POST /moodle/sync` 時登入後導向其他頁面，後端 log（含 traceback）不出現該帳號的 Moodle 帳號名稱 |
| AC3 | 1 | AC1、AC2 的情況，後端 log 不出現該帳號的 Moodle 密碼 |
| AC4 | 1 | AC1、AC2 的 log 仍帶 `user_id`，看得出是哪個使用者同步失敗 |
| AC5 | 2 | 連結 Moodle 帳號時登入停在 SSO 登入頁，後端 log 不出現送出的 Moodle 帳號名稱與密碼 |
| AC6 | 2 | 連結 Moodle 帳號時登入後導向其他頁面，後端 log 不出現送出的 Moodle 帳號名稱與密碼 |
| AC7 | 2 | 修改 Moodle 帳號時登入失敗（停在登入頁或導向其他頁面），後端 log 不出現新的與原本的 Moodle 帳號名稱，也不出現新的密碼 |
| AC8 | 3 | 登入後導向 `https://i.nccu.edu.tw/sso_app/Error.aspx?id=stu-secret-name#frag`：例外訊息是 `Moodle 登入後導向非預期的頁面：i.nccu.edu.tw/sso_app/Error.aspx` |
| AC9 | 3 | 登入後停在 `about:blank`：例外訊息是 `Moodle 登入後導向非預期的頁面：blank` |
| AC10 | 4 | `LOG_LEVEL=DEBUG` 時，`selenium.webdriver.remote.remote_connection` 與 `selenium.webdriver.common.service` 寫的 DEBUG log 都不會輸出 |
| AC11 | 4 | `LOG_LEVEL=DEBUG` 時，其他 logger（例如 `platforms.sync`）仍輸出 DEBUG log |

## 實作計畫

1. `backend/platforms/moodle.py` 的 `_login_to_moodle`：
   - 停在登入頁：訊息改成 `Moodle 登入失敗`。
   - 導向其他頁面：訊息改成 `Moodle 登入後導向非預期的頁面：<host><path>`，用 `urlparse(current_url)` 取 `hostname` 與 `path`，`hostname` 是 `None` 時只用 `path`。
   - 這是源頭修正：例外訊息不帶帳號名稱，`fetch_with_retry` 與 `_verify` 寫 log 的地方都不用改。
2. `backend/core/logging_config.py` 的 `setup_logging`：`basicConfig` 之後，把 `selenium` logger 的層級設成 `max(level, logging.INFO)`。加一行註解寫原因：Selenium 的 DEBUG log 會帶 `send_keys` 輸入的帳密。
3. 測試（見「測試對應」）。另外把兩個既有測試假函式的訊息改成新格式，免得之後的人照著寫：`backend/tests/unit/test_linked_account_secrets.py:23`、`backend/tests/integration/test_linked_account_scenario.py:94` 改成 `NonRetryableError("Moodle 登入失敗")`。
4. 規格存進 `docs/specs/issue-99-moodle-username-log.md`。不用更新 `docs/api.md`、`docs/architecture.md`：沒改 endpoint、服務或模組分層。

考慮過、沒選的做法：

- **加 logging 過濾器，把 log 裡的帳號名稱換成遮罩**：要在每筆 log 比對所有使用者的帳號名稱，而且只擋得住已知的字串。從例外訊息拿掉帳號名稱比較簡單，也擋得住 traceback。
- **`fetch_with_retry` 不寫例外訊息與 traceback**：其他平台排查時需要這些資訊，問題只出在 Moodle 的訊息內容。
- **導向其他頁面時照舊記完整網址**：無法確認 SSO 的網址參數會不會帶使用者資訊（開發者選擇只記 host 與 path）。
- **只把 `selenium.webdriver.remote.remote_connection` 調到 INFO**：見假設 2。

## 測試對應

測試用的帳號名稱是 `stu-secret-name`，密碼是 `pw-secret-value`。log 的檢查用 `caplog.set_level(logging.DEBUG)` 收集所有層級，檢查 `caplog.text`（含 traceback）。AC1–AC7 的假瀏覽器沿用 `backend/tests/integration/test_moodle_api.py` 的 `_fake_browser`；AC8、AC9 沿用 `backend/tests/unit/test_moodle_platform.py` 的 `_mock_chrome`。AC10、AC11 用 `capsys` 檢查 stderr：`setup_logging()` 的 `basicConfig(force=True)` 會移除 root logger 上原有的 handler，包括 `caplog` 的。登入頁網址用 `https://i.nccu.edu.tw/Login.aspx?ReturnUrl=%2fsso_app%2fMoodleSSO2.aspx&e=1`，其他頁面用 `https://i.nccu.edu.tw/sso_app/Error.aspx`。

| AC | 測試或驗證步驟 | 預期結果 | 改程式前是否失敗 |
|---|---|---|---|
| AC1 | `test_moodle_api.py`：連結帳號 `stu-secret-name`／`pw-secret-value`、沒有舊資料，假瀏覽器停在登入頁，`POST /moodle/sync` | 回 409 `REAUTH_REQUIRED`；`caplog.text` 不含 `stu-secret-name` | 是 |
| AC2 | 同上，假瀏覽器停在其他頁面 | 回 502 `UPSTREAM_ERROR`；`caplog.text` 不含 `stu-secret-name` | 是 |
| AC3 | AC1、AC2 的測試另外檢查 | `caplog.text` 不含 `pw-secret-value` | 否（不變條件） |
| AC4 | AC1、AC2 的測試另外檢查 | `caplog.text` 含 `user_id=<測試使用者的 id>` | 否（既有行為） |
| AC5 | `test_moodle_api.py`：沒有連結帳號，假瀏覽器停在登入頁，`POST /users/me/linked-accounts/` 送 `username: stu-secret-name`、`password: pw-secret-value` | 回 400 `INVALID_CREDENTIALS`；資料庫沒有這筆帳號；`caplog.text` 不含 `stu-secret-name`、`pw-secret-value` | 否（停在登入頁原本就不寫 log，防止之後改壞） |
| AC6 | 同上，假瀏覽器停在其他頁面 | 回 502 `UPSTREAM_ERROR`；`caplog.text` 不含 `stu-secret-name`、`pw-secret-value` | 是 |
| AC7 | `test_moodle_api.py`（參數化兩個案例）：先連結 `stu-old-name`，`PATCH /users/me/linked-accounts/moodle` 送 `username: stu-secret-name`、`password: pw-secret-value`；假瀏覽器停在其他頁面／停在登入頁 | 其他頁面：回 502 `UPSTREAM_ERROR`；登入頁：回 400 `INVALID_CREDENTIALS`。兩者 `caplog.text` 都不含 `stu-secret-name`、`stu-old-name`、`pw-secret-value` | 其他頁面：是；登入頁：否（不變條件） |
| AC8 | `test_moodle_platform.py`：假瀏覽器停在 `https://i.nccu.edu.tw/sso_app/Error.aspx?id=stu-secret-name#frag`，直接呼叫 `_login_to_moodle` | 丟 `NonRetryableError`，`str(exc)` 等於 `Moodle 登入後導向非預期的頁面：i.nccu.edu.tw/sso_app/Error.aspx`，`error_code` 是 `UPSTREAM_ERROR` | 是 |
| AC9 | 同上，假瀏覽器停在 `about:blank` | `str(exc)` 等於 `Moodle 登入後導向非預期的頁面：blank` | 是 |
| AC10 | `test_logging.py`：`LOG_LEVEL=DEBUG` 呼叫 `setup_logging()`，用 `selenium.webdriver.remote.remote_connection` 與 `selenium.webdriver.common.service` 兩個 logger 各寫一筆 DEBUG log，用 `capsys` 讀 stderr | 兩筆都沒有輸出；測完把 `LOG_LEVEL` 還原成 INFO 並重跑 `setup_logging()` | 是 |
| AC11 | 同一個測試，另外用 `platforms.sync` logger 寫一筆 DEBUG log | 有輸出這筆 log | 否（既有行為） |

## 修改紀錄

| 日期 | 修改 | 原因 | 確認者 |
|---|---|---|---|

## 請你決定

無
