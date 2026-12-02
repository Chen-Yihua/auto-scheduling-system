# 外部平台的值與使用者的值分開存，同步時拉進優先度、截止日與完成狀態

- 狀態：已核准
- 等級：高風險（改資料庫欄位的名稱與意義、同步寫入的內容改變；屬於重大架構決策，見 ADR 草稿）
- 規格審查：有（第 1、2 輪審這份規格；第 3、4 輪審的同步流程改寫移到 #203）
- issue：#53
- PR：#200

## 簡短說明

外部平台項目的資料庫文件裡，平台來的值一律存在 `platform_` 開頭的欄位，使用者設定的值存在和系統相同名稱的欄位。同步時把 Jira 的優先度、Jira 與 Moodle 的截止日、平台的完成狀態拉進來；使用者沒設定時，排程用平台的值。

## 背景

issue：https://github.com/Chen-Yihua/auto-scheduling-system/issues/53

這份規格從 issue #53 的短版規格擴大而來，原本的問題與修正都保留。

1. **平台 API 回應的排程欄位不一致（原 issue #53）**：`GET /<平台>/...` 與 `POST /<平台>/sync` 的 `response_model` 是 `GitHubIssue`／`JiraIssue`／`MoodleAssignment`，`main` 上這三個 schema 帶 `priority`、`duration`、`scheduling_due_date`、`sort_order`、`calendar_event_id`、`done`。同步成功時回剛抓的資料，這些欄位補成預設值；退回舊資料或 `GET` 時回資料庫文件，帶使用者設定的值。PR #200 第一個 commit（`bd58454`）已從 schema 刪掉這 6 個欄位。
2. **使用者在排程精靈設的截止日不會生效（既有 bug）**：
   - **重現步驟**：
     1. 使用者已連結 Jira，資料庫有一筆 Jira 項目。
     2. 在排程精靈把它的截止日設成 12/10，按「完成」。
     3. 重新打開排程頁。每次都會發生。
   - **實際**：截止日是空的，排程不考慮它。Moodle 項目則是截止日欄位被蓋成時間，下次同步又變回爬到的文字。
   - **預期**：截止日是 12/10，排程以它為截止時間。
   - **原因**：
     - 排程精靈按「完成」時呼叫 `PATCH /schedule/tasks/fields`，外部平台項目把 `due_date` 原樣寫進平台 collection（`backend/crud/schedulable_items.py:175-177`、`:60-71`）。
     - `/schedule/tasks` 讀的是 `scheduling_due_date`（`backend/crud/schedulable_items.py:90`），全部程式碼沒有地方寫入 `scheduling_due_date`。
     - Moodle 爬到的截止日文字也存在 `due_date`（`backend/platforms/moodle.py:152-158`），和使用者的截止日共用一個欄位。
     - 既有測試 `backend/tests/integration/test_schedule_scenario.py:57-77` 預先塞了 `scheduling_due_date` 才通過，所以沒抓到。
3. **平台上已有的優先度與截止日沒有用到**：Jira 抓資料只要了 `summary,status,updated,assignee,issuetype,resolutiondate`（`backend/platforms/jira.py:24`）；Moodle 的截止日只存成文字（`backend/platforms/moodle.py:144-157`），排程用不到。使用者要在排程精靈再設一次。
4. **欄位名稱分不出資料來源**：平台的 `title`、`status`、`url`、`closed_at`／`resolved_at` 和使用者設的 `done`、`completed_at`、`priority` 存在同一份文件，名稱看不出哪個是平台來的。
5. **平台完成時間可能沒有**：完成狀態目前在讀取時判斷（`backend/crud/schedulable_items.py:74-97`），完成時間優先用平台的 `closed_at`／`resolved_at`。Jira 狀態是完成但沒填 resolution 時，`resolved_at` 是空的，只有使用者手動標記過才有完成時間。

目前沒有使用者匯入過外部平台資料（開發者確認），所以直接改欄位名稱，不轉換既有資料。

## 需求

**平台 API 回應**

1. 平台 API（`GET /<平台>/...`、`POST /<平台>/sync`）的回應只含平台來的欄位，不含使用者設定的欄位：`priority`、`duration`、`due_date`、`sort_order`、`calendar_event_id`、`done`、`completed_at`、`scheduled_start`、`scheduled_end`。
2. 立即同步成功時，回應每筆項目的每個欄位，值和那次同步寫入資料庫後的值相同。

**欄位命名（資料庫、平台 API 回應、`frontend/types/` 一致）**

3. 平台欄位的意思和系統欄位重複時，命名為 `platform_` 加系統欄位名稱：

   | 平台 | 平台原始欄位 | 新名稱 |
   |---|---|---|
   | GitHub、Jira、Moodle | 標題 | `platform_title` |
   | GitHub、Jira | 狀態（GitHub `open`／`closed`；Jira 各專案自訂） | `platform_status` |
   | GitHub、Jira、Moodle | 網址 | `platform_url` |
   | GitHub `closed_at`、Jira `resolutiondate` | 完成時間 | `platform_completed_at` |
   | Jira | `priority` | `platform_priority` |
   | Jira `duedate`、Moodle 截止日 | 截止日 | `platform_due_date` |

4. 系統沒有對應欄位的平台欄位維持原名：GitHub 的 `number`、`isPR`、`author`、`labels`、`comments`；Jira 的 `key`、`status_category`、`assignee`、`avatar`、`type`、`iconUrl`；Moodle 的 `course_name`；三個平台的 `id`。
5. 不再抓 GitHub 的 `created_at`、`updated_at` 與 Jira 的 `updated_at`：系統沒有對應欄位。
6. 使用者設定的截止日欄位在資料庫統一叫 `due_date`，不再使用 `scheduling_due_date`。

**同步時拉進來的值**

7. Jira 的優先度對應：Highest、High → `High`；Medium → `Medium`；Low、Lowest → `Low`。沒有優先度或是其他名稱時，`platform_priority` 是 `null`。
8. Jira 的 `duedate`（只有日期）存成那天 23:59（台灣時間）的時間；沒有時是 `null`。
9. Moodle 在作業的截止日區塊裡找「到期」開頭的那一行（例如 `到期： 2025年 09月 22日(週一) 23:59`），轉成台灣時間存成 `platform_due_date`，不另存原文。
10. Moodle 作業沒有截止日區塊時，`platform_due_date` 是 `null`，不記 log。
11. Moodle 截止日區塊裡沒有「到期」開頭的行，或那一行轉不出時間時，`platform_due_date` 是 `null`，並記一筆 warning log（含作業網址，不含帳號資訊）。
12. GitHub 不拉優先度與截止日。
13. 同步時資料庫裡沒有這筆、而且平台上已經是完成時，不寫進資料庫，也不出現在平台 API 的回應。
14. 同步只寫 `platform_` 欄位與其他平台欄位，不寫需求 1 列的使用者欄位。

**使用者的值與平台的值**

15. `/schedule/tasks` 回傳的外部平台項目：`priority` 是使用者設定的優先度，沒設時用 `platform_priority`；`due_date` 是使用者設定的截止日，沒設時用 `platform_due_date`。
16. `/schedule/tasks` 另外回傳 `platform_priority`、`platform_due_date`（手動任務是 `null`）。
17. 排程演算法與生產力統計用的優先度與截止日，和需求 15 相同。今日卡片與任務管理頁讀 `/schedule/tasks`，由需求 15 涵蓋。
18. 排程演算法把沒有優先度的任務當成 `Medium`，和排程精靈把它放在 Medium 欄一致；排程建議回應裡，這些任務的 `priority` 是 `Medium`。
19. 排程精靈第 2 步的截止日輸入框下方，在平台有截止日、而且和目前顯示的截止日不同時，顯示一行小字「<平台名稱>：<平台的截止日>」。
20. 排程精靈第 2 步的優先度標籤旁，在平台有優先度、而且和目前的優先度不同時，顯示一行小字「<平台名稱>：<平台的優先度>」，優先度用畫面上的中文（高、中、低）。
21. 平台的值和目前顯示的值相同、或平台沒有值時，不顯示需求 19、20 的小字。
22. 排程精靈按「完成」時，只對截止日被使用者改過的任務送 `due_date`。
22a. 首頁「今日任務」卡片的外部平台項目編輯表單，只在截止日被使用者改過時送 `due_date`（比時間點，同假設 2）。
23. 排程精靈的拖曳排序，只有換欄的任務送 `priority`；同一欄內調整順序的任務只送順序。
24. 排序 API（`PUT /schedule/reorder`）的 `priority` 改成選填；有送才寫入使用者的優先度，`sort_order` 照常寫入。
25. 排序 API 檢查階段任務的優先序時，沒送 `priority` 的項目用資料庫裡的優先度。

**完成狀態（平台 → 系統）**

同步寫入一筆平台項目時，照下面的順序判斷，符合就停：

1. 資料庫裡沒有這筆、平台回報完成：照需求 13 不寫入。
2. 平台回報完成、有完成時間：照需求 27。
3. 平台回報完成、沒有完成時間、資料庫這筆已有 `platform_completed_at`：照需求 28。
4. 平台回報完成、沒有完成時間、資料庫這筆沒有 `platform_completed_at`：照需求 29。
5. 平台未完成：照需求 30。

26. 平台回報完成（GitHub `closed`；Jira `status_category` 是 `done`）時，系統的任務是完成。
27. 平台回報完成而且有完成時間時，`platform_completed_at` 是平台的完成時間。
28. 平台回報完成但沒有完成時間，而且資料庫裡這筆項目已經有 `platform_completed_at` 時，保留原本的值。
29. 平台回報完成但沒有完成時間，而且資料庫裡這筆項目沒有 `platform_completed_at` 時，記下這次同步的時間。
30. 平台未完成時，`platform_completed_at` 是 `null`。
31. 平台未完成、使用者沒有手動標記完成時，系統的任務是未完成。
32. 平台未完成、使用者手動標記過完成時，系統的任務維持完成。
33. 任務的完成時間：平台回報完成時用 `platform_completed_at`；只有使用者手動標記完成時，用手動標記的時間（`completed_at`）。

**平台頁**

34. GitHub、Jira 平台頁的卡片拿掉「更新於 <日期>」。
35. Moodle 平台頁的「截止日期」顯示 `platform_due_date` 換成使用者時區的日期時間；`platform_due_date` 是 `null` 時顯示「無截止日期」。

## 不做

- 使用者在系統標記完成時寫回平台（關掉 GitHub issue、轉換 Jira 狀態）：開發者決定只寫回完成狀態、其他欄位不寫回，另開 issue 做：#202。
- 清掉使用者設定的值、改回用平台的值：現在的「完成」不送空值。開發者決定另開 issue：#201。
- 改寫同步流程（只抓未完成的清單、清單外的逐筆查詢、只刪平台上確定刪除或不再屬於使用者的項目、刪除已排程的項目時一起刪 Google 事件）：開發者決定拆到 #203。這份規格維持「抓全部項目、刪掉這次沒抓到的」既有規則，只加上需求 13。
- 轉換既有資料、讀取舊欄位名稱的相容處理：目前沒有使用者匯入過外部平台資料（開發者確認）。
- GitHub 的優先度與截止日：issue 本身沒有這兩個欄位；milestone 的到期日是很多 issue 共用的。
- Moodle 的完成狀態：爬不到提交狀態，維持只靠使用者手動標記。
- 平台的 `platform_title`、`platform_status`、`platform_url` 不顯示需求 19、20 的小字：使用者不能設定這些值。

## 假設

1. Moodle「到期」那一行用「年、月、日、時:分」的數字解析，容許數字前後的空白與「(週一)」這類括號；時間是 24 小時制。依據：開發者提供的實際格式 `到期： 2025年 09月 22日(週一) 23:59`。
2. 截止日「改過」：排程精靈裡的時間點，和打開精靈時 `/schedule/tasks` 回傳的 `due_date` 不是同一個時間點（比較時間，不比較字串）。
3. 「換欄」：任務最後所在的欄，和上一次成功送出排序後的欄不同；還沒送出過時，和打開精靈時的欄比較。
4. 需求 19、20 的「<平台名稱>」用平台頁已有的顯示名稱（GitHub、Jira、Moodle）；日期時間用專案共用的 `frontend/utils/format.ts` 的 `formatDateTime`（`YYYY/MM/DD HH:mm`，瀏覽器時區），和 Moodle 平台頁、生產力頁相同。

## 已接受的風險

開發者決定拆到 #203 時接受，#203 完成前暫時存在：

- 同步仍會刪掉這次沒抓到的項目。Jira issue 被改派給別人後又改回來、GitHub／Jira 超過 1000 筆被擠掉、GitHub 搜尋少回結果時，項目被刪；之後再出現時如果已經完成，依需求 13 不會再進來。
- GitHub 平台頁看不到連結帳號前就已關閉的 issue；生產力統計不收錄第一次同步前就完成的項目（包括有準確完成時間的）。
- Jira issue 完成時被改派給別人，會從清單消失而被刪掉，不會變成完成。
- 同步刪掉已排入 Google 日曆的項目時，日曆上的事件留著，系統不再追蹤（既有行為）。

## 驗收條件

| # | 需求 | 條件 |
|---|---|---|
| AC1 | 1 | 資料庫項目有使用者設定的欄位時，三個平台的立即同步不論成功或退回舊資料，回應的每筆項目都不含需求 1 列的欄位 |
| AC2 | 1 | 同一個情況下，立即同步成功與退回舊資料的回應，每筆項目的欄位集合相同 |
| AC3 | 1 | 資料庫項目有使用者設定的欄位時，三個平台的 `GET` 回應的每筆項目都不含需求 1 列的欄位 |
| AC4 | 2 | 資料庫已有一筆未完成的 Jira 項目，平台改成完成、沒有 resolution 時，立即同步成功的回應和緊接著 `GET` 的回應，這筆的 `platform_completed_at` 相同而且有值 |
| AC5 | 3、4、5 | GitHub 同步後，資料庫文件除了 `user_id`、`synced_at` 以外的平台欄位，剛好是 `id`、`number`、`platform_title`、`platform_status`、`platform_completed_at`、`platform_url`、`isPR`、`author`、`labels`、`comments` |
| AC6 | 3、4、5、7、8 | Jira 同步後，資料庫文件除了 `user_id`、`synced_at` 以外的平台欄位，剛好是 `id`、`key`、`platform_title`、`platform_status`、`status_category`、`platform_completed_at`、`platform_priority`、`platform_due_date`、`assignee`、`avatar`、`type`、`iconUrl` |
| AC7 | 3、4、9 | Moodle 同步後，資料庫文件除了 `user_id`、`synced_at` 以外的平台欄位，剛好是 `id`、`course_name`、`platform_title`、`platform_url`、`platform_due_date` |
| AC8 | 7 | Jira 優先度 Highest、High、Medium、Low、Lowest、沒有優先度、其他名稱，分別存成 `High`、`High`、`Medium`、`Low`、`Low`、`null`、`null` |
| AC9 | 8 | Jira `duedate` 是 `2026-12-10` 時，`platform_due_date` 是 `2026-12-10T15:59:00Z`；沒有 `duedate` 時是 `null` |
| AC10 | 9 | Moodle 截止日區塊是 `到期： 2025年 09月 22日(週一) 23:59` 時，`platform_due_date` 是 `2025-09-22T15:59:00Z` |
| AC11 | 9 | Moodle 截止日區塊第一行是「開放：…」、第二行是 `到期： 2025年 09月 22日(週一) 23:59` 時，`platform_due_date` 是 `2025-09-22T15:59:00Z` |
| AC12 | 10 | Moodle 作業沒有截止日區塊時，`platform_due_date` 是 `null`，沒有 warning log |
| AC13 | 11 | Moodle 截止日區塊只有「開放：…」時，`platform_due_date` 是 `null`，有一筆 warning log，同步照常完成 |
| AC14 | 11 | Moodle「到期」那一行轉不出時間時，`platform_due_date` 是 `null`，有一筆含作業網址、不含帳號的 warning log，同步照常完成 |
| AC15 | 13 | 資料庫裡沒有、平台上已完成的 GitHub、Jira 項目，同步後不在資料庫，也不在立即同步的回應 |
| AC16 | 13、26 | 已在資料庫的未完成項目，平台改成完成後同步，項目仍在資料庫，任務是完成 |
| AC17 | 14 | 使用者已設需求 1 列的 9 個欄位的項目，同步後這 9 個欄位的值不變 |
| AC18 | 6 | 在排程精靈為 GitHub、Jira、Moodle 項目設截止日並按「完成」後，`/schedule/tasks` 回傳的 `due_date` 是設定的值 |
| AC19 | 6、17 | AC18 的任務，排程演算法以設定的截止日為截止時間 |
| AC20 | 6、9 | Moodle 項目設了截止日後再同步一次，`/schedule/tasks` 回傳的 `due_date` 仍是使用者設定的值 |
| AC21 | 15、16 | 使用者沒設、平台有值時，`/schedule/tasks` 的 `priority`、`due_date` 等於 `platform_priority`、`platform_due_date` |
| AC22 | 15、16 | 使用者有設、平台也有值時，`/schedule/tasks` 的 `priority`、`due_date` 是使用者的值，`platform_priority`、`platform_due_date` 是平台的值 |
| AC23 | 15 | 平台的值在同步後改變、使用者沒設時，`/schedule/tasks` 回傳新的平台值 |
| AC24 | 17 | 使用者沒設截止日、平台有截止日的任務，排程演算法以平台的截止日為截止時間 |
| AC25 | 17 | 使用者沒設截止日、平台截止日已過的未完成 Jira 項目，`GET /analytics/productivity` 的 `overdue` 包含它 |
| AC26 | 18 | 使用者和平台都沒有優先度的 GitHub 項目，`POST /schedule/suggest` 回 200，它出現在 `scheduled` 或 `unscheduled`，`priority` 是 `Medium` |
| AC26a | 18 | 同上的任務，排程演算法排序時和 `Medium` 的任務同等級 |
| AC27 | 19、21 | 精靈第 2 步：平台截止日和顯示的截止日不同時顯示「<平台名稱>：<平台的截止日>」；相同或平台沒有截止日時不顯示 |
| AC28 | 20、21 | 精靈第 2 步：Jira 任務的優先度和平台優先度不同時，顯示「Jira：<高／中／低>」；相同時不顯示 |
| AC29 | 22 | 精靈按「完成」：沒改截止日的任務送出的內容不含 `due_date`；改過的任務含新的 `due_date` |
| AC30 | 22 | 打開精靈時截止日是 `...:00Z`、輸入框沒改，按「完成」時不送 `due_date` |
| AC30a | 22a | 使用者沒設截止日、平台有截止日的 Jira 項目，在今日任務卡片只改所需時長後儲存，送出的內容不含 `due_date` |
| AC30b | 22a、15 | AC30a 之後平台改了截止日並同步，`/schedule/tasks` 回傳新的平台截止日 |
| AC31 | 22、15 | 沒改截止日、按過「完成」的任務，平台之後改了截止日並同步，`/schedule/tasks` 回傳新的平台截止日 |
| AC32 | 23 | 拖曳排序：換欄的任務送出 `priority`；同欄內調整順序的任務不送 `priority` |
| AC33 | 23 | 任務換欄後按「下一步」，再按「上一步」拖回原欄，按「下一步」時送出原欄的 `priority` |
| AC34 | 24 | 排序 API 收到沒有 `priority` 的項目時，只更新 `sort_order`，使用者的優先度不變 |
| AC35 | 24 | 排序 API 收到有 `priority` 的項目時，更新使用者的優先度與 `sort_order` |
| AC36 | 23、24 | 只在同欄內調整順序的 Jira 任務，平台之後改了優先度並同步，`/schedule/tasks` 回傳新的平台優先度 |
| AC37 | 25 | 階段 1 送 `Low`，沒送 `priority` 的階段 2 在資料庫是 `Low` 時，排序 API 回 200 |
| AC38 | 25 | 沒送 `priority` 的階段 1 在資料庫是 `Low`，階段 2 送 `Medium` 時，排序 API 回 400，什麼都不寫入 |
| AC39 | 26 | 資料庫裡未完成的 GitHub issue，在平台上關閉後同步，任務是完成 |
| AC40 | 27、33 | AC39 的任務，完成時間是 GitHub 的關閉時間 |
| AC41 | 26、29 | 資料庫裡未完成的 Jira 項目，平台改成 `status_category` 是 `done` 但沒有 resolution，同步後任務是完成，`platform_completed_at` 是那次同步的時間 |
| AC42 | 28 | AC41 之後再同步一次（平台仍是完成、仍沒有 resolution），`platform_completed_at` 不變 |
| AC43 | 27 | AC41 之後平台補上 resolution 再同步，`platform_completed_at` 改成平台的完成時間 |
| AC44 | 28 | 已有平台完成時間的 Jira 項目，resolution 被清掉、狀態仍是完成時同步，`platform_completed_at` 不變 |
| AC45 | 26、30 | 不變條件：同步後資料庫裡的每一筆項目，平台回報完成的 `platform_completed_at` 一定有值，未完成的一定是 `null` |
| AC46 | 30、31 | 已完成的 GitHub issue 被重新打開後同步，使用者沒手動標記過完成時，`platform_completed_at` 是 `null`，任務是未完成 |
| AC47 | 30、32 | 已完成的 Jira issue 被重新打開後同步，使用者手動標記過完成時，任務仍是完成，完成時間是手動標記的時間 |
| AC48 | 33 | 平台完成而且使用者也手動標記過完成時，完成時間是 `platform_completed_at` |
| AC49 | 33 | Moodle 作業使用者手動標記完成時，完成時間是手動標記的時間 |
| AC50 | 34 | GitHub、Jira 平台頁的卡片沒有「更新於」 |
| AC51 | 35 | Moodle 平台頁：有 `platform_due_date` 的作業顯示使用者時區的日期時間；`null` 的顯示「無截止日期」 |
| AC52 | 3、4 | `frontend/types/github.ts`、`jira.ts`、`moodle.ts` 定義的每個欄位，都在對應平台 API 回應的欄位裡，名稱相同；三個平台頁的標題、狀態、連結照常顯示 |

## 實作計畫

ADR：`docs/decisions/0006-platform-field-prefix.md`（草稿：`.drafts/issue-53-platform-response-fields-adr-platform-field-prefix.md`）。

**已完成（PR #200 前兩個 commit）**：三個平台 schema 刪掉排程欄位；AC1–AC3 的測試。這次改名後跟著更新。

**後端**

1. `backend/platforms/github.py`、`jira.py`、`moodle.py` 的轉換函式改成需求 3–5、7–9 的欄位；Jira 的 `JIRA_ISSUE_FIELDS` 加上 `priority,duedate`，拿掉 `updated`。
2. `backend/schemas/github.py`、`jira.py`、`moodle.py` 跟著改名；`JiraIssue` 讀舊字串時間的 validator 與 `completed_at()` 裡「可能還是舊字串」的處理一併移除（沒有舊資料）。
3. Moodle：抓截止日區塊的全部文字，找「到期」開頭的那一行，用獨立函式解析；需求 10、11 的情況回 `None`。
4. `PlatformAdapter.is_done`／`completed_at` 改讀 `platform_status`／`status_category`、`platform_completed_at`。
5. `backend/platforms/sync.py` 的 `upsert_items`：
   - 寫入前讀這個使用者在這個平台的既有文件。
   - 照「完成狀態」那一節的順序判斷：需求 13 的項目跳過；需求 27–30 決定 `platform_completed_at`。
   - 回傳寫入後的文件內容（去掉 `_id`），讓立即同步的回應符合需求 2。
   - 只寫平台欄位，維持不覆蓋使用者欄位。
6. `backend/crud/schedulable_items.py` 的 `_normalize_external`：`priority`、`due_date` 依需求 15；新增 `platform_priority`、`platform_due_date`；`title`、`url` 改讀 `platform_title`、`platform_url`；完成狀態與完成時間依需求 26、31–33。
7. `backend/services/scheduler.py`：沒有優先度的任務當成 `Medium`（需求 18），排序和排程建議回應的 `priority` 都用 `Medium`，不再跳過。既有測試 `backend/tests/unit/test_scheduler.py` 的 `test_task_missing_required_field_is_skipped_not_crashed` 測的是被需求 18 取代的「跳過」行為：缺 `priority` 的情況改成驗證當成 `Medium`；缺其他必要欄位仍跳過的部分保留。
8. `backend/schemas/schedule.py`：`SchedulableTaskOut` 加 `platform_priority`、`platform_due_date`；`ScheduleReorderItem.priority` 改選填。
9. `backend/crud/schedulable_items.py` 的 `reorder` 與 `backend/crud/manual_task.py` 的 `write_manual_task_order`、`validate_reordered_stages`：只在有 `priority` 時寫入；階段檢查時沒送的用資料庫的值（需求 25）。外部平台與手動任務都一樣。
10. `docs/architecture.md`（平台 collection 的欄位說明、同步規則、完成狀態）、`docs/api.md`（排序 API 的 `priority` 選填；`/schedule/tasks` 的 `priority`、`due_date` 來源與 `platform_*` 欄位）跟著更新。

**前端**

11. `frontend/types/github.ts`、`jira.ts`、`moodle.ts`、`schedulableTask.ts` 跟著改。
12. 三個平台頁的元件改用新欄位名稱；GitHub、Jira 拿掉「更新於」；Moodle 顯示轉換後的截止日。
13. `frontend/composables/useScheduleWizard.ts`：記下打開精靈時每個任務的 `due_date`，以及每次成功送出排序後每個任務的欄；「完成」只送改過的 `due_date`（假設 2）；排序只對換欄的任務送 `priority`（假設 3）。
14. `frontend/components/dashboard/TodayTasks.vue` 的外部平台項目表單：記下打開時的截止日，只送改過的 `due_date`（需求 22a）。
15. `frontend/pages/schedule.vue`：第 2 步需求 19–21 的小字，優先度用 `frontend/utils/labels.ts` 的 `priorityLabel`。

**舊規格的狀態**

16. `docs/specs/issue-16-utc-datetimes-in-responses.md` 改成「部分被取代（AC1、AC2、AC8）」：AC1、AC2 的平台回應時間欄位被需求 3、5 改名或移除；AC8 的前提「精靈把回應的 `due_date` 原樣送回」被需求 22 改掉。
17. `docs/specs/productivity-analytics.md` 改成「部分被取代（AC19）」：AC19 的時間欄位與舊字串相容被需求 3、5 與實作計畫 2 改掉。它的假設 3「平台沒給完成時間時用標記當下的時間」被這份規格的需求 29 取代：平台完成但沒給時間時，用同步第一次看到完成的時間。它的假設 14（前端遇到 `updated_at` 是 null 時不顯示「更新於」）被需求 34 取代：「更新於」整個拿掉。另外，同步時資料庫裡沒有、平台上已完成的項目不會匯入（需求 13），所以不會進入統計。
18. `docs/specs/issue-13-scheduled-sync.md` 的 AC49、`docs/specs/staged-tasks.md` 的 AC20 仍然成立，不改。

**合併前**

19. 請開發者用查詢確認 `github_issues`、`jira_issues`、`moodle_assignments` 三個 collection 沒有文件（沒有舊欄位名稱的資料）。

**考慮過、沒選的做法**

- 平台的值直接寫進 `priority`、`due_date`，每次同步覆蓋：使用者改的值下次同步就不見。開發者選分開存。
- 只在使用者沒設時填入平台的值，之後不再更新：平台延期時這邊不會跟著改。
- 用一個旗標記錄「使用者改過」，值仍存在同一個欄位：要在每個寫入點維護旗標，平台的原值也會遺失，提示文字無從顯示。
- 只對使用者也會設定的欄位加前綴：開發者決定所有和系統欄位意思重複的平台欄位都加，讓開發者一看就分得出資料來源。
- 讀取時才用「當下時間」當平台完成時間：每次讀到的時間不同，生產力統計會跳動。
- 資料庫裡沒有、平台上已完成的項目也匯入：開發者決定已完成的不用拉進來。如果匯入，沒有平台完成時間的項目會被記成同步當下完成，統計當週完成數暴增。
- `/schedule/tasks` 在使用者與平台都沒有優先度時回 `Medium`：`priority` 的來源變成三層，ADR 也要改。開發者選在排程演算法當成 Medium。
- 精靈對沒有優先度的任務照樣送 `Medium`：Jira 之後補上優先度時不會跟著更新。

## 測試對應

| AC | 測試或驗證步驟 | 預期結果 | 改程式前是否失敗 |
|---|---|---|---|
| AC1 | `backend/tests/integration/test_platform_sync_api.py` 既有 AC1 測試，改成新欄位名稱與 9 個使用者欄位 | 不含 9 個欄位 | 是（`main` 帶 6 個排程欄位） |
| AC2 | 同上 | 兩次欄位集合相同 | 否（`main` 兩次都補上同一組欄位） |
| AC3 | 同檔既有 AC2 測試，改成新欄位名稱 | 不含 9 個欄位 | 是 |
| AC4 | 同檔新增：資料庫先放一筆未完成的 Jira 項目，fake 回完成、沒有 resolution，`POST /jira/sync` 後 `GET /jira/issues` | 兩次這筆的 `platform_completed_at` 相同、不是 `None` | 是（新功能） |
| AC5 | 同檔：GitHub fake 抓取後讀資料庫文件 | 欄位集合等於 AC5 列的欄位加 `user_id`、`synced_at` | 是 |
| AC6 | 同上，Jira | 欄位集合等於 AC6 列的欄位加 `user_id`、`synced_at` | 是 |
| AC7 | 同上，Moodle | 欄位集合等於 AC7 列的欄位加 `user_id`、`synced_at` | 是 |
| AC8 | `backend/tests/unit/test_jira_platform.py` parametrize 7 種優先度 | 依序是 `High`、`High`、`Medium`、`Low`、`Low`、`None`、`None` | 是 |
| AC9 | `test_jira_platform.py` | `2026-12-10` → `2026-12-10T15:59:00Z`；沒有 → `None` | 是 |
| AC10 | `backend/tests/unit/test_moodle_platform.py`：解析函式 | `2025-09-22T15:59:00Z` | 是 |
| AC11 | 同上：兩行文字 | `2025-09-22T15:59:00Z` | 是 |
| AC12 | `test_moodle_platform.py`：沒有截止日區塊，`caplog` | `None`、沒有 WARNING | 是 |
| AC13 | 同上：只有「開放」 | `None`、一筆 WARNING、其他作業照常回傳 | 是 |
| AC14 | 同上：轉不出來的文字 | `None`、一筆含網址不含帳號的 WARNING、其他作業照常回傳 | 是 |
| AC15 | `backend/tests/unit/test_platform_sync.py`：空資料庫，抓到一筆完成、一筆未完成 | 資料庫只有未完成那筆；回傳值也只有它 | 是 |
| AC16 | 同上：資料庫有未完成的項目，抓到它變成完成 | 文件仍在，`platform_status` 是 `closed`；`_normalize_external` 回傳的狀態是 `Done` | 否（回歸測試） |
| AC17 | `test_platform_sync.py`：既有文件帶 9 個使用者欄位，`upsert_items` 後 | 9 個欄位的值不變 | 否（回歸測試） |
| AC18 | `backend/tests/integration/test_schedule_scenario.py`：三個平台各一筆，`PATCH /schedule/tasks/fields` 設 `due_date` 後 `GET /schedule/tasks`；既有 `:57-77` 的測試拿掉預先塞的 `scheduling_due_date` | `due_date` 等於設定的值 | 是（重現背景 2 的 bug） |
| AC19 | `backend/tests/unit/test_scheduler.py` | 以設定的截止日判斷 | 否 |
| AC20 | `test_schedule_scenario.py`：Moodle 項目設 `due_date` 後跑一次同步（fake 抓取），再 `GET /schedule/tasks` | `due_date` 仍是使用者的值 | 是（Moodle 的 `due_date` 被文字蓋回） |
| AC21 | `backend/tests/unit/test_schedulable_items.py` | `priority`、`due_date` 等於平台的值 | 是 |
| AC22 | 同上 | `priority`、`due_date` 是使用者的值；`platform_*` 是平台的值 | 是 |
| AC23 | `test_schedule_scenario.py`：同步兩次，第二次平台值改變 | 回傳第二次的平台值 | 是 |
| AC24 | `test_schedulable_items.py` 搭配 `test_scheduler.py` | 以平台截止日判斷錯過截止日 | 是 |
| AC25 | `backend/tests/integration/test_analytics_scenario.py` | `overdue` 包含該項目 | 是 |
| AC26 | `backend/tests/integration/test_schedule_api.py`：資料庫一筆沒有 `priority`、沒有 `platform_priority` 的 GitHub 項目，`POST /schedule/suggest` | 200；項目在 `scheduled` 或 `unscheduled`，`priority` 是 `Medium` | 是（`main` 跳過） |
| AC26a | `test_scheduler.py`：`priority: None` 與 `Medium` 的任務 | 排序同等級 | 是 |
| AC27 | `frontend/tests/pages/schedule.test.ts` | 不同時顯示小字；相同、沒有平台值時不顯示 | 是 |
| AC28 | 同上 | 不同時顯示「Jira：高」之類；相同時不顯示 | 是 |
| AC29 | `frontend/tests/composables/useScheduleWizard.test.ts`：`finish` 送出的 body | 沒改的不含 `due_date`；改過的含新值 | 是 |
| AC30 | 同上：`due_date` 是 `...:00Z`，沒改 | 不含 `due_date` | 是 |
| AC30a | `frontend/tests/components/TodayTasks.test.ts`：外部項目，`due_date` 等於平台值，只改時長後儲存 | 送出的 body 不含 `due_date` | 是 |
| AC30b | 和 AC31 共用 `backend/tests/integration/test_schedule_scenario.py` 的測試（`PATCH /schedule/tasks/fields` 不帶 `due_date` 後同步） | 回傳新的平台截止日 | 否（後端行為和 AC31 相同；前端由 AC30a 擋） |
| AC31 | `test_schedule_scenario.py`：`PATCH` 不帶 `due_date` 後同步，平台截止日改變 | 回傳新的平台截止日 | 是 |
| AC32 | `useScheduleWizard.test.ts`：拖曳後送出的 body | 換欄的有 `priority`；同欄的沒有 | 是 |
| AC33 | 同上：換欄 → 下一步 → 上一步 → 拖回 → 下一步 | 第二次送出原欄的 `priority` | 否（`main` 每次都送 `priority`，拖回原欄剛好送出原欄的值；這個測試擋的是「只和打開精靈時的欄比較」的寫法，「每次都送」由 AC32 擋） |
| AC34 | `backend/tests/integration/test_schedule_api.py`：`PUT /schedule/reorder` 不帶 `priority` | `sort_order` 更新、`priority` 不變 | 是（`main` 回 422） |
| AC35 | 同檔：帶 `priority` | 兩者都更新 | 否（回歸測試） |
| AC36 | `test_schedule_scenario.py`：不帶 `priority` 排序後同步，平台優先度改變 | 回傳新的平台優先度 | 是 |
| AC37 | `test_schedule_api.py`：階段任務 | 200 | 是 |
| AC38 | 同上 | 400，資料庫不變 | 是 |
| AC39 | `test_platform_sync.py`（資料庫先放未完成的項目）+ `test_schedulable_items.py` | 狀態 `Done` | 否（回歸測試） |
| AC40 | 同上 | 完成時間等於 GitHub 的 `closed_at` | 否（回歸測試） |
| AC41 | `test_platform_sync.py`：資料庫先放未完成的 Jira 項目，抓到完成、`resolutiondate` 空，固定 `now` | `platform_completed_at` 等於 `now` | 是 |
| AC42 | 同上，用不同的 `now` 再同步一次 | `platform_completed_at` 仍是第一次的 `now` | 是 |
| AC43 | 同上，第二次帶 `resolutiondate` | `platform_completed_at` 等於 `resolutiondate` | 是 |
| AC44 | 同上：第一次帶 `resolutiondate`，第二次沒有、仍完成 | `platform_completed_at` 仍是第一次的 `resolutiondate` | 是 |
| AC45 | `test_platform_sync.py`：資料庫已有文件，完成／未完成 × 平台有／沒有完成時間 × 文件有／沒有 `platform_completed_at`，逐一同步後檢查資料庫每一筆 | 完成的有值、未完成的是 `None` | 是 |
| AC46 | `test_platform_sync.py` + `test_schedulable_items.py` | `platform_completed_at` 是 `None`，狀態 `To Do` | 是 |
| AC47 | 同上，文件帶 `done: true`、`completed_at` | 狀態 `Done`，完成時間是手動時間 | 否（回歸測試） |
| AC48 | `test_schedulable_items.py` | 完成時間是 `platform_completed_at` | 否（回歸測試） |
| AC49 | `test_schedulable_items.py` | 完成時間是手動時間 | 否（回歸測試） |
| AC50 | `frontend/tests/components/GithubIssuesList.test.ts`、`JiraIssuesList.test.ts` | 沒有「更新於」文字 | 是 |
| AC51 | `frontend/tests/components/MoodleAssignmentsList.test.ts` | 有值顯示日期時間；`null` 顯示「無截止日期」 | 是 |
| AC52 | `npm run typecheck`；三個平台列表的元件測試以新欄位名稱的假資料照常通過 | 通過 | 否 |

## 修改紀錄

| 日期 | 修改 | 原因 | 確認者 |
|---|---|---|---|
| 2026-12-02 | 從快速路徑的短版規格（AC1–AC3）改寫成完整規格：原 AC1 拆成 AC1、AC2；原 AC2 改成 AC3；原 AC3（`/schedule/tasks` 的排程欄位不受影響）由 AC17–AC24 取代；其他 AC 都是新增 | 開發者決定在 PR #200 一起做：同步時拉平台的優先度、截止日與完成狀態，平台欄位加 `platform_` 前綴，截止日欄位統一叫 `due_date`；等級升為高風險 | 開發者 |
| 2026-12-03 | 新增需求 22a、AC30a、AC30b | 實作審查發現首頁今日任務卡片的編輯表單會把平台截止日存成使用者的截止日；開發者決定在這個 PR 補。檢查過 AC29–AC31 不用改 | 開發者 |
| 2026-12-03 | 假設 4 改成用 `formatDateTime` | 實作審查發現精靈第 3 步用 `toLocaleString()`，「和精靈其他地方相同」不成立；開發者同意用專案共用格式。AC27、AC28 不用改 | 開發者 |

## 請你決定

無
