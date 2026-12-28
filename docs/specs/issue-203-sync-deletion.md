# 外部平台同步分清楚刪除、完成與改派，刪除已排程項目時一起刪 Google 事件

- issue：[#203](https://github.com/Chen-Yihua/auto-scheduling-system/issues/203)
- 狀態：已核准
- 等級：高風險（改變同步刪除資料庫項目的判斷，並刪除 Google 日曆事件，屬於和外部系統同步的一致性）
- 規格審查：有
- PR：#265

## 簡短說明

外部平台同步不再刪掉「這次沒抓到」的全部項目。GitHub、Jira 只抓未完成的項目，不在清單裡的項目逐筆向平台查詢，分出刪除、完成或改派；Moodle 有頁面打不開時，這次同步算失敗。刪除已排程、還沒開始的項目時，一起刪掉 Google 日曆上的事件。

## 背景

issue：#203。

**現在的情況**：同步抓回使用者相關的全部項目（含已完成），寫入後刪掉資料庫裡這次沒抓到的項目（`backend/platforms/linked_account_sync.py` 的 `delete_missing_items`）。系統分不出「沒抓到」的原因：

- 項目在平台上被刪除、Jira issue 改派給別人：應該刪掉，現在也刪掉。
- GitHub、Jira 清單超過 1000 筆被擠掉、GitHub 搜尋少回結果：不應該刪，現在被刪掉。之後再出現時如果已經完成，因為「資料庫裡沒有、平台上已完成的項目不寫入」（`docs/architecture.md`、`upsert_items`），不會再進來，完成紀錄與使用者設定的優先度、截止日一起消失。
- Moodle（`fetch_moodle_assignments`）：
  - 課程頁或作業頁打不開（`driver.get` 丟例外）、讀不到課程連結或作業連結：記 warning 跳過，那些作業被當成刪除。
  - 課程頁是錯誤頁或被導回登入頁：找不到作業區塊，當成「這門課沒有作業」，那門課的作業被刪掉。
  - 作業頁是錯誤頁：作業留著，但截止日期被清成空的。
- 被刪掉的項目如果已排程，Google 日曆上的事件留著，系統不再追蹤，佔掉之後排程的空檔（Google 的 freebusy 會把它當成忙碌時段）。

**現有的同步**（`sync_account`，規格見 [sync-transactions](sync-transactions.md)、[issue-242-sync-bell](issue-242-sync-bell.md)）：

1. 讀帳號、記下 `link_id`，抓資料（`fetch_with_retry`，失敗時照 [retry-policy](retry-policy.md) 重試）。
2. 抓到資料後、交易之前：已排程、未完成的項目，這次平台回報完成而且 `scheduled_start`（排程時段的開始時間）在未來，或截止日期在平台上變了，先逐筆刪 Google 事件（`delete_calendar_events`，事件已不存在當作刪除成功）。
3. 在同一個交易裡：寫入項目、刪掉沒抓到的項目、對第 2 步的項目清事件編號（只在事件編號還是刪除前讀到的那一個時）並記鈴鐺通知、寫入同步結果。比較晚開始抓資料的同步為準；帳號刪除或換成另一次連結時整次放棄。交易可能重跑，所以交易裡不呼叫平台或 Google（ADR 0008）。
4. 立即同步成功時，回應這次寫入的項目（`SyncResult.items`）。

**平台的完成狀態**：GitHub 是 `state == closed`（issue 關閉、PR 關閉或合併）；Jira 是 `statusCategory == done`；Moodle 沒有，只靠使用者標記。

**目前抓清單的查詢**：GitHub search `involves:@me is:issue`、`involves:@me is:pull-request`（作者、負責人、被提及、留言都算）；Jira JQL `assignee=currentUser() ORDER BY updated DESC`。兩者都最多 10 頁 × 100 筆。

**確認排程**只寫入沒有事件編號的項目（issue-242-sync-bell「不做」最後一項）。

## 需求

這份規格說的「平台狀態未完成」是平台沒有回報完成（GitHub `platform_status` 不是 `closed`；Jira `status_category` 不是 `done`），和使用者有沒有標記完成（`done`）無關。

### 抓清單

1. GitHub、Jira 抓清單時只抓平台狀態未完成的項目；Moodle 照舊抓全部作業。
2. Moodle 爬取時，下面任何一種情況發生，這次同步算失敗，資料庫的項目不變，照現有抓取失敗的規則記錄同步結果：
   1. 課程頁或作業頁打不開。
   2. 課程頁或作業頁被導回登入頁。
   3. 課程頁沒有課程內容區塊，或作業頁沒有主要內容區塊（不是 Moodle 版面的錯誤頁屬於這種）。
   4. 課程頁或作業頁是 Moodle 自己的錯誤頁（例如 Moodle 伺服器出錯，或讀完課程頁後作業剛好被隱藏、刪除）。
   5. 讀不到某個課程連結或作業連結。

   課程頁上的作業沒有連結、但有 Moodle 的開放條件說明（老師設了限制存取、還沒開放）時，跳過這一份作業，不算 2.5，其他作業照常同步。
3. 抓清單失敗時，不做逐筆查詢，資料庫的項目不變（現有規則）。

### 判斷不在清單裡的項目

4. GitHub、Jira：資料庫裡平台狀態未完成、但不在這次清單裡的項目，系統逐筆向平台查詢，照順序判斷，符合就停：
   1. 平台回 404、410：刪除。404 也包括使用者已經沒有權限看。
   2. GitHub 回 301：照需求 5。
   3. 平台回 200，內容讀得出完成狀態，以及判斷是不是使用者要用的欄位（負責人可以是空的）：
      1. GitHub：查到的 issue id 和資料庫的不同（issue 被轉到別的 repo，或 repo 刪掉後用同一個名字重建）：刪除，不管平台狀態。
      2. 平台回報完成：照清單裡已完成的項目更新（現有規則，包括 #242 的「平台上已完成」），不管指派給誰。
      3. Jira：負責人不是使用者（指派給別人或沒有負責人）：刪除。
      4. GitHub：作者與負責人都不是使用者：刪除。
      5. 其他：照平台的資料更新（包括 #242 的「截止日期在平台上變了」）。
   4. 其他任何結果（連不上、5xx、限流、401、403、上面沒列的狀態碼、回應讀不出來、項目網址解析不出要查的 issue，或取目前使用者的身分失敗）：這一筆不變，記 warning（不含 token），下次同步再查。
5. GitHub 回 301 時，照順序判斷，符合就停：
   1. 轉址目標不是 `https://api.github.com`：照需求 4.4，這一筆不變。
   2. 跟隨一次。轉址後又回 301：照需求 4.4，這一筆不變。
   3. 其他：轉址後的結果照需求 4 判斷（issue 被轉到別的 repo 時照 4.3.1 刪除，未完成的會以新 id 出現在清單裡）。
6. 比對「是不是使用者」用平台上不會變的使用者 id（GitHub 的數字 `id`、Jira 的 `accountId`），不用名稱：使用者在 GitHub 改名後，作者是本人的項目不會被刪。
7. 資料庫裡平台狀態已完成的項目，不在清單裡時不查詢、不更新、不刪除。平台上重新打開時，項目會出現在清單裡，照清單的資料更新。
8. Moodle：完整爬完時，資料庫裡沒爬到的作業刪除（現有規則），包括需求 2 跳過的限制存取作業。
9. 清單裡已在資料庫的項目照平台的資料更新；清單裡不在資料庫的項目加進來（現有規則，資料庫沒有、平台上已完成的不寫入）。

### 刪除已排程的項目

10. 要刪除的項目，照順序判斷，符合就停：
    1. 沒有事件編號（`calendar_event_id`）、`scheduled_start` 不晚於現在（已經開始、已經過去，或沒有這個值），或使用者沒有連接 Google 日曆：不呼叫 Google，項目直接從資料庫刪掉，不記通知；日曆上的事件留著。
    2. 其他：系統在交易之前刪掉它的 Google 事件，每個項目分開處理，照需求 11。
11. 刪 Google 事件的結果：
    1. 刪除成功（包括事件已不存在）：項目從資料庫刪掉。
    2. 刪除時發生任何錯誤（授權失效、Google 回其他錯誤、自動重試後仍暫時失敗）：項目留在資料庫，事件編號與排程時段不變，記一筆鈴鐺通知「〈標題〉在平台上已刪除，但 Google 日曆沒有更新，請自己刪除日曆上的事件」。其他項目照常處理，同步照常算成功，不記成平台帳號的錯誤（立即同步不回 `X-Auth-Error`）。
12. 需求 11.2 留下的項目，之後每次同步都照需求 4、8 再判斷一次；還是要刪除時，再照需求 10、11 處理（包括再記一次通知）。使用者自己在系統裡移除這個項目的 Google 事件後，下一次同步直接刪掉項目。
13. 交易寫入時，要刪除的項目的事件編號和同步判斷時讀到的不同（被清掉、新寫入，或換成另一個，例如使用者剛好同時確認排程、移除或重新排程）：這個項目這次不刪、不記通知，下一次同步再判斷。
14. 同步刪掉 Google 事件後沒有寫入資料庫（被比較晚開始的同步取代、帳號已變更、資料庫寫入失敗）：已刪掉的事件不復原，項目還留著事件編號；下一次同步照需求 4、8、10、11 再判斷，事件已不存在當作刪除成功。判斷結果不再需要刪除時（例如 Jira 又指派回使用者），未完成的項目會出現在排程精靈的「處理已刪除的事件」，和 issue-242-sync-bell 需求 6 相同。

### 同時操作與寫入

15. 逐筆查詢、取目前使用者的身分、刪 Google 事件都在交易之前完成；交易重跑時不再呼叫平台或 Google。
16. 需求 4～11 的資料庫寫入（更新、新增、刪除、記通知）和同步結果放在同步原本的同一個交易裡：比較早開始的同步被取代時不寫入；帳號刪除或換成另一次連結時整次放棄；任何一步失敗全部不寫入（sync-transactions 的規則照舊）。
17. 立即同步成功時，回應資料庫寫入後這個帳號的全部項目，包括這次沒在清單裡、資料庫裡已完成的項目。

## 不做

- 墓碑（項目標成已刪除、畫面上過濾、背景重試刪 Google 事件）：改用需求 11.2 保留項目並記鈴鐺通知，不用改所有讀取項目的地方，使用者也知道日曆上還留著事件。
- 已經開始或已經過去的 Google 事件不刪：是做過的紀錄，也不佔未來的空檔；和 #242「平台上已完成」的規則一致。Moodle 換學期時，上學期作業的事件也因此留在日曆上。
- GitHub issue 被轉到別的 repo 而且已經關閉：舊的項目被刪除，新的 id 因為「資料庫沒有、平台上已完成的不寫入」不會加進來，完成紀錄消失。轉移後還沒關閉的，會以新 id 出現在清單裡。
- 使用者沒有連接 Google 日曆時，平台上已刪除的已排程項目直接刪掉，事件留在日曆上：系統已經沒有可以同步的日曆，保留項目只會每次同步都再通知；之後重新連接 Google，這些事件也不會被清掉。
- Google 事件刪除成功、項目刪掉時，不記鈴鐺通知：通知存在項目上，項目刪掉後通知會跟著消失（issue-242-sync-bell 需求 13）；要通知得另外建存放通知的地方。
- 資料庫裡已完成的項目，之後在平台上被刪除或改派：系統不會知道，項目一直留著（issue 已決定接受）。
- 兩次同步之間重新打開又關閉的項目，`platform_completed_at` 停在舊的值（issue 已決定接受）。
- 未完成的項目超過 1000 筆時，被擠出清單的項目每次同步都逐筆查詢；GitHub 只是留言或被提及、作者與負責人都不是使用者的 issue 被擠出清單時會被刪，回到清單時當成新項目加入（issue 已決定接受）。
- 同步刪掉項目後，使用者才在舊畫面按「確認排程」：新事件寫不回去，留在日曆上（issue 已決定接受；確認排程寫回時項目已不存在，現有行為）。
- Moodle 上已經同步過的作業，之後被老師改成限制存取：同步時被刪除，開放後以新項目加回來，使用者設的優先度、截止日與排程不保留。
- Moodle 的儀表板上有一門課一直打不開時，之後每次 Moodle 同步都算失敗，作業不再更新，直到那門課恢復或從儀表板移除；畫面上顯示的是現有的抓取失敗訊息，不指出是哪一門課（issue 已決定「有頁面出錯就算失敗」）。
- GitHub 平台頁看不到連結帳號前就已關閉的 issue；生產力統計不收錄第一次同步前就完成的項目：只抓未完成的清單後一樣，和「資料庫沒有、平台上已完成的不寫入」一致。
- 刪除使用者帳號：只刪資料庫內容，不動外部平台與 Google（現有行為）。

## 假設

- Moodle 的課程頁有課程內容區塊、作業頁有主要內容區塊，可以用來判斷頁面是不是預期的頁面。依據：Moodle 標準版面的課程頁有 `.course-content`，所有頁面有 `#region-main`，Moodle 自己的錯誤頁有錯誤訊息框（`.errorbox`），限制存取的作業在課程頁上有開放條件說明（`.availabilityinfo`）；現有爬蟲已經用 `div.modtype_assign`、`div.activity-dates` 這類 Moodle 標準 class。不成立時（政大的版面不同）：每次 Moodle 同步都會算失敗，作業不再更新。不成立時（錯誤頁沒有錯誤訊息框）：Moodle 自己的錯誤頁會被當成正常的作業頁，截止日期被清成空的。實作後要用真實帳號手動同步一次，並打開一個不存在的作業網址（例如 `mod/assign/view.php?id=999999999`）確認錯誤頁有錯誤訊息框。
- 每個帳號每次同步要逐筆查詢的項目通常是個位數到幾十筆：只有上次同步後離開未完成清單的項目（完成、刪除、改派）要查。依據：逐筆查詢不重試，一筆最多等 10 秒（`HTTP_TIMEOUT`）。不成立時（例如未完成的項目超過 1000 筆、平台很慢）：定時同步可能超過 GitHub Actions 的 `--max-time 900`（ADR 0003），後面的帳號這次沒同步到；#177 改用 cron 後時間上限照新的做法。

## 驗收條件

### 只抓未完成的清單

| # | 需求 | 條件 |
|---|---|---|
| AC1 | 1 | GitHub 抓清單時，issue 與 PR 的查詢都只要求未完成的項目；Jira 抓清單時，JQL 只要求狀態分類不是完成的 issue，排序照舊 |
| AC2 | 7、9 | 資料庫裡有平台狀態已完成的 GitHub 或 Jira 項目，這次清單裡沒有它：同步後項目還在、內容不變，不逐筆查詢 |
| AC3 | 7、9 | 資料庫裡平台狀態已完成的項目，在平台上重新打開、出現在清單裡：同步後項目照清單的資料更新成未完成，`platform_completed_at`（平台完成時間）是空的 |

### 不在清單裡的項目分清楚刪除、完成或改派

下面 AC4～AC9 的前提都是：資料庫裡平台狀態未完成的 GitHub 或 Jira 項目，不在這次清單裡，同步時逐筆向平台查詢。

| # | 需求 | 條件 |
|---|---|---|
| AC4 | 4.1、4.3.1、5 | 資料庫裡平台狀態未完成、不在清單裡的項目，逐筆查詢回 404 或 410；或 GitHub 查到的 issue id 和資料庫的不同（不管有沒有經過 301）：同步後項目被刪除 |
| AC5 | 4.3.2 | 資料庫裡平台狀態未完成、不在清單裡的項目，逐筆查詢回平台已完成（GitHub issue 關閉、PR 合併；Jira 完成後改派給別人）：同步後項目還在，平台狀態是完成，平台完成時間是平台給的值，使用者設定的優先度、截止日不變 |
| AC6 | 4.3.3、4.3.4 | 資料庫裡平台狀態未完成、不在清單裡的項目，逐筆查詢回：Jira 未完成而且負責人是別人或沒有負責人；GitHub 未完成而且作者與負責人都不是使用者：同步後項目被刪除 |
| AC7 | 4.3.5、5、6 | 資料庫裡平台狀態未完成、不在清單裡的項目，逐筆查詢回：GitHub 未完成，作者或負責人之一是使用者（包括使用者在 GitHub 改名後，平台回的名稱和資料庫存的不同）；Jira 未完成而且負責人是使用者；GitHub repo 改名後回 301、跟隨後查到同一個 issue：同步後項目還在，照查詢到的資料更新 |
| AC8 | 4.4、5.1、5.2 | 資料庫裡平台狀態未完成、不在清單裡的項目，逐筆查詢失敗（401、403、429、5xx、400 這類其他狀態碼、連不上、回 200 但缺少欄位、項目網址解析不出、GitHub 301 轉到其他網域），或取目前使用者的身分失敗：那一筆不變，其他項目照常同步，同步結果是成功；log 有 warning，不含 token |
| AC9 | 4.3.2、4.3.5 | 資料庫裡平台狀態未完成、不在清單裡、已排程、`scheduled_start` 在未來的項目：逐筆查詢回平台已完成時，照 #242 的「平台上已完成」處理（刪 Google 事件、清事件編號、鈴鐺記「在平台上已完成，已從 Google 日曆移除」）；逐筆查詢回未完成、Jira 截止日期改了時，照 #242 的「截止日期在平台上變了」改回未排程並記通知 |

### Moodle 有頁面打不開時不動資料庫

| # | 需求 | 條件 |
|---|---|---|
| AC10 | 2 | Moodle 爬取時，有一個課程頁或作業頁打不開、被導回登入頁、課程頁沒有課程內容區塊、作業頁沒有主要內容區塊、課程頁或作業頁是 Moodle 自己的錯誤頁，或讀不到課程連結、作業連結：這次同步算失敗，資料庫的作業全部不變（包括沒爬到的作業、作業的截止日期），立即同步有舊資料時退回舊資料 |
| AC11 | 8 | Moodle 全部頁面都正常爬完，資料庫裡有一筆這次沒爬到的作業：同步後那一筆被刪除 |
| AC23 | 2、8 | Moodle 課程頁上有一份作業沒有連結、但有開放條件說明：這次同步成功，其他作業照常寫入；資料庫裡原本有這份作業的話，同步後被刪除 |

### 刪除已排程的項目時一起刪 Google 事件

| # | 需求 | 條件 |
|---|---|---|
| AC12 | 10.2、11.1 | 要刪除的項目（GitHub、Jira 逐筆查詢判斷要刪，或 Moodle 沒爬到）有事件編號、`scheduled_start` 在未來：Google 事件被刪除，項目從資料庫刪掉，鈴鐺沒有新通知 |
| AC13 | 10.1 | 要刪除的項目有事件編號，但 `scheduled_start` 已經過了或沒有這個值；沒有事件編號；或有事件編號、`scheduled_start` 在未來，但使用者沒有連接 Google 日曆：不呼叫 Google 刪除事件，項目從資料庫刪掉，鈴鐺沒有新通知 |
| AC14 | 11.2 | 要刪除的項目有事件編號、`scheduled_start` 在未來、使用者有連接 Google 日曆，刪 Google 事件時發生任何錯誤（授權失效、Google 拒絕、自動重試後仍暫時失敗）：項目還在，事件編號與排程時段不變；鈴鐺多一筆「〈標題〉在平台上已刪除，但 Google 日曆沒有更新，請自己刪除日曆上的事件」；同步結果是成功，立即同步沒有 `X-Auth-Error` |
| AC15 | 11.2 | 同一次同步有兩個項目要刪 Google 事件，第一個刪除失敗：第二個照常刪事件、刪項目 |
| AC16 | 12 | 前一次同步刪 Google 事件失敗而留下的項目，下一次同步時 Google 恢復正常：Google 事件被刪除，項目從資料庫刪掉 |

### 技術保證

| # | 需求 | 條件 |
|---|---|---|
| AC17 | 13 | 同步判斷要刪除項目 X 之後、交易寫入之前，X 的事件編號變了：原本有編號、被清掉或換成另一個；原本沒有編號、被確認排程寫入編號。X 還在，事件編號維持另一個操作寫入的值，沒有通知；其他項目照常寫入 |
| AC18 | 14、16 | 逐筆查詢或刪 Google 事件之後，有比較晚開始的同步先寫入，或帳號被刪除、換成另一次連結：這次同步不刪除、不更新、不新增任何項目，不記通知 |
| AC19 | 14 | 同步刪掉項目的 Google 事件後被比較晚開始的同步取代、沒有寫入：下一次同步時（事件已不存在），項目從資料庫刪掉 |
| AC20 | 15 | 同步的交易重跑時，逐筆查詢、取目前使用者的身分、刪 Google 事件都不再呼叫一次 |
| AC21 | 16 | 交易裡寫入途中資料庫出錯：項目的刪除、更新、新增、通知與同步結果全部不寫入 |
| AC22 | 17 | 立即同步成功時，回應包括資料庫裡這次不在清單裡、平台狀態已完成的項目，不包括這次刪掉的項目 |

### 回歸保證

| # | 既有行為 | 保護它的測試 |
|---|---|---|
| R1 | 清單裡已在資料庫的項目只更新平台欄位，使用者設定的欄位不變；資料庫沒有、平台上已完成的不寫入 | `tests/unit/test_linked_account_sync_items.py` 的 `test_upsert_items_*` |
| R2 | sync-transactions 的同時同步、帳號變更、交易重跑規則；同步只刪自己的項目 | `tests/unit/test_linked_account_sync.py` 的 `test_sync_transactions_ac*`；`tests/unit/test_linked_account_sync_items.py` 的 `test_delete_missing_items_*`、`tests/integration/test_notifications_api.py` 的 `test_issue_242_sync_bell_ac17_*` 直接呼叫 `delete_missing_items`，函式改掉時改呼叫新的刪除函式，驗證要求不變（刪掉的項目與通知消失、不影響其他使用者） |
| R3 | #242：清單裡的已排程項目平台回報完成、截止日期變了時的處理與通知 | `tests/integration/test_platform_sync_api.py` 的 `test_issue_242_sync_bell_*` |
| R4 | 抓清單失敗時項目不動，立即同步有舊資料時退回舊資料 | `tests/unit/test_platform_router.py` 的 `test_failure_with_old_data_returns_stale_items`、`tests/unit/test_linked_account_sync.py` 的 `test_fetch_failure_records_error_code_and_keeps_items` |
| R5 | 立即同步和比較早開始的同步同時寫入時，等對方提交後寫入、不回 503 | `tests/unit/test_platform_router.py` 的 `test_sync_transactions_ac8_*`：預期回應改成資料庫寫入後的全部項目（需求 17），其他驗證不變 |

## 實作計畫

### 設計

1. **判斷放在平台 adapter**：`PlatformAdapter` 加一個查單一項目的方法，回傳「刪除」「失敗」或更新後的項目（需求 4～6）。同步流程只依結果分類，不知道各平台的 HTTP 細節；Moodle 沒有逐筆查詢，不實作。
2. **同步流程**（`platforms/linked_account_sync.py`）沿用 #242 的「交易前呼叫外部服務、交易裡只寫資料庫」：
   1. 交易前：逐筆查詢不在清單裡的未完成項目；查到要更新的併進清單，一起走 #242 的判斷與現有的寫入；要刪除的照需求 10 分類，需要的逐筆刪 Google 事件。
   2. 交易裡：刪除只刪上面決定要刪的項目，取代現在「刪掉清單以外的全部」；刪除與失敗通知的寫入都帶「事件編號等於判斷時讀到的值」的條件（需求 13）。
3. **立即同步的回應**（`platforms/router.py`）：成功時回資料庫寫入後的全部項目，因為只抓未完成後，已完成的項目不在這次寫入的結果裡。
4. **新的通知代碼** `platform_deleted_failed`：後端通知代碼、回應 schema 與前端的型別、通知文字一起加。

### 重要的技術決策

- 目前使用者的 id 不存進 `linkedAccounts`：有項目要逐筆查詢時才向平台取一次。舊帳號不用補欄位；代價是那次同步多一個請求。
- 逐筆查詢失敗不重試，下次同步再查：重試會拉長定時同步（ADR 0003 的時間上限），而且失敗只影響那一筆。log 只記狀態碼或例外類別，不記回應原文與 token。
- GitHub 301 只在轉址目標是 `https://api.github.com` 時跟隨一次：不把 token 送到別的網域，也不用明文送出。
- 刪 Google 事件前先判斷有沒有連接：`delete_calendar_events` 對「沒有連接」和「授權失效」丟同一種錯誤，分不出需求 10.1 與需求 11.2。
- Moodle 用頁面上的內容區塊判斷是不是預期的頁面（見「假設」）。現有測試裡「頁面打不開時跳過」的那幾個，改成驗證同步失敗。

### 文件

- `docs/architecture.md`：同步只抓未完成的清單、逐筆查詢平台、刪除已排程項目的 Google 事件。
- `docs/api.md`：立即同步的回應改成資料庫的全部項目。
- 舊規格的狀態：`sync-transactions.md` 標「部分被取代（AC8）」；`issue-13-scheduled-sync.md` 的「空資料」那一列（平台回傳 0 筆時刪掉舊項目）被需求 4 改掉，照 `docs/specs/README.md` 標出被取代的部分。

### 放棄的做法

- 墓碑（issue 原本的設計）：見「不做」。
- Google batch request：每次同步要刪的事件通常只有幾筆；batch 要另外處理部分失敗怎麼對應到每一筆。
- 連結帳號時存使用者 id：要替已連結的舊帳號補欄位，或要求重新連結。
- 逐筆查詢失敗時重試：拉長定時同步，失敗的那一筆下次同步會再查。
- GitHub 301 一律刪除（issue 原本的寫法）：repo 改名後才關閉的 issue 會被刪，完成紀錄消失。

## 測試對應

同步流程的情境放在 #242 的同一個檔案 `tests/integration/test_platform_sync_api.py`，平台的逐筆查詢與 Google 用假的服務，另有一個情境經過真的平台介接程式、平台回應用假的 HTTP 回應；交易與同時操作的情境放在 `tests/unit/test_linked_account_sync.py`。平台回應怎麼判斷成刪除、失敗或更新，由各平台的 unit 測試負責。「Google 回 404、410 當作刪除成功」由既有的 `tests/unit/test_google_calendar_service.py` 負責。

### 只抓未完成的清單

| AC / R | 測試位置 | 情境 | 預期 |
|---|---|---|---|
| AC1 | `tests/unit/test_github_platform.py` | 抓清單 | 兩個查詢都有 `is:open` |
| AC1 | `tests/unit/test_jira_platform.py` | 抓清單 | JQL 是 `assignee=currentUser() AND statusCategory != Done ORDER BY updated DESC` |
| AC2 | `tests/integration/test_platform_sync_api.py` | 資料庫有平台已完成的項目，清單沒有它 | 項目不變；沒有對那一筆發逐筆查詢 |
| AC3 | `tests/integration/test_platform_sync_api.py` | 資料庫有平台已完成的項目，清單裡有它且未完成 | 項目平台狀態未完成，`platform_completed_at` 是 None |

### 逐筆查詢的判斷：平台 unit 測試

| AC / R | 測試位置 | 情境 | 預期 |
|---|---|---|---|
| AC4 | `tests/unit/test_github_platform.py`、`tests/unit/test_jira_platform.py` | 查詢回 404、410 | 結果是「刪除」 |
| AC4 | `tests/unit/test_github_platform.py` | 301 轉到 `https://api.github.com`，轉址後查到的 issue id 不同，未完成；同樣但已關閉；沒有轉址、直接回 200 但 issue id 不同 | 三種結果都是「刪除」 |
| AC4 | `tests/unit/test_github_platform.py` | issue 與 PR 的 `platform_url` | 查詢的路徑是 `/repos/<owner>/<repo>/issues/<number>` |
| AC5 | `tests/unit/test_github_platform.py` | 回 closed 的 issue；回合併的 PR | 結果是項目，平台狀態 closed，平台完成時間是 `closed_at` |
| AC5 | `tests/unit/test_jira_platform.py` | 回 done、負責人是別人 | 結果是項目，狀態分類 done |
| AC6 | `tests/unit/test_jira_platform.py` | 未完成、負責人 accountId 是別人；未完成、沒有負責人 | 結果是「刪除」 |
| AC6 | `tests/unit/test_github_platform.py` | 未完成、作者與負責人的 id 都不是使用者 | 結果是「刪除」 |
| AC7 | `tests/unit/test_github_platform.py` | 未完成、作者 id 是使用者但 login 和資料庫的不同；未完成、作者是別人但負責人之一是使用者；301 轉到 `api.github.com`，轉址後是同一個 issue id | 結果是項目 |
| AC7 | `tests/unit/test_jira_platform.py` | 未完成、負責人 accountId 是使用者 | 結果是項目 |
| AC8 | `tests/unit/test_github_platform.py`、`tests/unit/test_jira_platform.py` | 401、403、429、500、400、連不上、200 但缺欄位（參數化）；GitHub 另外：網址解析不出、301 轉到其他網域、301 轉到 `http://api.github.com`、301 轉址後又 301 | 結果是「失敗」；log 有 warning，不含 token；GitHub 沒有對其他網域發請求 |
| AC8 | `tests/unit/test_github_platform.py`、`tests/unit/test_jira_platform.py` | 取目前使用者的身分回 401、500、連不上 | 丟出可辨識的失敗，log 不含 token |

### 不在清單裡的項目：同步流程

| AC / R | 測試位置 | 情境 | 預期 |
|---|---|---|---|
| AC4 | `tests/integration/test_platform_sync_api.py` | GitHub、Jira 各一筆不在清單的項目，逐筆查詢回 404 | 兩筆都被刪除 |
| AC4 | `tests/integration/test_platform_sync_api.py` | 不替換平台的逐筆查詢，假的 HTTP 回應：取目前使用者回 200、項目回 404 | 項目被刪除 |
| AC5 | `tests/integration/test_platform_sync_api.py` | 不在清單的 Jira 項目（使用者設了 priority、due_date），逐筆查詢回 done、負責人是別人 | 項目還在，平台狀態完成，平台完成時間是平台給的值，priority、due_date 不變 |
| AC6 | `tests/integration/test_platform_sync_api.py` | 不在清單的 Jira 項目，逐筆查詢回未完成、負責人是別人 | 項目被刪除 |
| AC7 | `tests/integration/test_platform_sync_api.py` | 不在清單的 GitHub 項目，逐筆查詢回未完成、作者 id 是使用者、標題改了 | 項目還在，標題是新的 |
| AC8 | `tests/integration/test_platform_sync_api.py` | 兩筆不在清單的項目，第一筆查詢回 500，第二筆回 404 | 第一筆不變，第二筆被刪除，同步結果成功 |
| AC8 | `tests/integration/test_platform_sync_api.py` | 取目前使用者的身分回 500 | 不在清單的項目都不變，清單裡的照常寫入，同步結果成功 |
| AC9 | `tests/integration/test_platform_sync_api.py` | 已排程、`scheduled_start` 在未來、不在清單的項目，逐筆查詢回完成 | Google 事件被刪除，事件編號清掉，通知是 `platform_done_removed` |
| AC9 | `tests/integration/test_platform_sync_api.py` | 已排程、沒有自訂截止日期、不在清單的 Jira 項目，逐筆查詢回未完成、負責人是使用者、截止日期改了 | Google 事件被刪除，事件編號清掉，通知是 `due_changed_released` |

### Moodle

| AC / R | 測試位置 | 情境 | 預期 |
|---|---|---|---|
| AC10 | `tests/unit/test_moodle_platform.py` | 課程頁打不開；作業頁打不開；課程頁導回 SSO 登入頁；作業頁導回 Moodle 登入頁；課程頁沒有課程內容區塊；作業頁沒有主要內容區塊；課程頁是 Moodle 錯誤頁；作業頁是 Moodle 錯誤頁；讀不到課程連結；讀不到作業連結 | 都丟 `UpstreamError`，driver 有 quit |
| AC10 | `tests/unit/test_moodle_platform.py` | 課程有內容區塊但沒有作業；作業頁有主要內容區塊但沒有截止日區塊 | 正常回傳，不丟錯 |
| AC10 | `tests/integration/test_platform_sync_api.py` | Moodle 抓取丟 `UpstreamError`，資料庫有作業 | 作業全部不變，立即同步回舊資料、`X-Data-Stale` 是 true |
| AC11 | `tests/integration/test_platform_sync_api.py` | Moodle 正常爬完，資料庫多一筆沒爬到的作業 | 那一筆被刪除 |
| AC23 | `tests/unit/test_moodle_platform.py` | 課程頁有兩份作業：一份正常，一份沒有連結但有開放條件說明 | 正常回傳那一份，不丟錯 |

### 刪除已排程的項目

| AC / R | 測試位置 | 情境 | 預期 |
|---|---|---|---|
| AC12 | `tests/integration/test_platform_sync_api.py` | GitHub 逐筆查詢回 404、Moodle 沒爬到（參數化），項目有事件編號、`scheduled_start` 在未來 | Google 刪除被呼叫一次、帶這個事件編號，項目被刪除，沒有通知 |
| AC13 | `tests/integration/test_platform_sync_api.py` | 要刪除的項目：`scheduled_start` 已過；沒有 `scheduled_start`；沒有事件編號；`scheduled_start` 在未來但沒有連接 Google | Google 刪除沒被呼叫，項目被刪除，沒有通知 |
| AC14 | `tests/integration/test_platform_sync_api.py` | 項目有事件編號、`scheduled_start` 在未來，Google 刪除丟 `ReauthRequiredError`、`ExternalServiceError`、其他 `AppError`（參數化） | 項目還在，事件編號與排程時段不變，通知是 `platform_deleted_failed`；立即同步 200、沒有 `X-Auth-Error`，`last_sync_error_code` 是 None |
| AC14 | `frontend/tests/components/NotificationBell.test.ts` | 通知代碼 `platform_deleted_failed` | 顯示「〈標題〉在平台上已刪除，但 Google 日曆沒有更新，請自己刪除日曆上的事件」 |
| AC15 | `tests/integration/test_platform_sync_api.py` | 兩個要刪的已排程項目，第一個 Google 刪除失敗 | 第一個留著有通知，第二個被刪除 |
| AC16 | `tests/integration/test_platform_sync_api.py` | 第一次同步 Google 失敗，第二次同步 Google 成功 | 第二次後項目被刪除 |

### 技術保證

| AC / R | 測試位置 | 情境 | 預期 |
|---|---|---|---|
| AC17 | `tests/unit/test_linked_account_sync.py` | 判斷要刪除後、交易前：有編號的項目被清成 None；有編號的項目換成另一個；沒有編號的項目被寫入編號（確認排程）；`scheduled_start` 已過的項目被重新排程、換成新編號；Google 刪除失敗後，事件編號被清掉（參數化） | 項目還在，事件編號是改過的值，沒有通知；清單裡的其他項目照常寫入 |
| AC18 | `tests/unit/test_linked_account_sync.py` | 逐筆查詢後，比較晚開始的同步先寫入；帳號被刪除；換成另一次連結（參數化） | 結果是 `SUPERSEDED` 或 `ACCOUNT_CHANGED`；項目全部不變，沒有通知 |
| AC19 | `tests/unit/test_linked_account_sync.py` | 刪掉 Google 事件後被取代；再同步一次 | 第二次同步刪 Google 事件時當作成功，項目被刪除 |
| AC20 | `tests/unit/test_linked_account_sync.py` | 讓交易第一次寫帳號文件時衝突重跑 | 逐筆查詢、取使用者身分、Google 刪除各只被呼叫一次 |
| AC21 | `tests/unit/test_linked_account_sync.py` | 交易裡刪除項目時資料庫丟錯 | 要刪、要更新的項目都不變，沒有通知，同步結果不變 |
| AC22 | `tests/unit/test_platform_router.py` | 資料庫有一筆平台已完成、不在清單的項目，一筆逐筆查詢回 404 的項目 | 回應有已完成的那筆，沒有被刪的那筆 |
