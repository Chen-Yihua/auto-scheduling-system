# 換使用者時不沿用前一個使用者還沒回來的行事曆查詢

- 狀態：已核准
- 等級：高風險（換使用者後，畫面上的行事曆狀態只能來自新使用者的查詢；屬於「誰看得到哪些資料」）
- 規格審查：有
- issue：[#105](https://github.com/Chen-Yihua/auto-scheduling-system/issues/105)
- PR：#211

## 簡短說明
前一個使用者的行事曆查詢還沒回來就換人登入時，新使用者會共用那次查詢，並把前一個使用者的結果寫進自己的畫面。這份規格讓每次查詢只屬於發出時的使用者：換人後，新使用者發出自己的查詢，舊查詢的結果丟掉。

## 背景
issue：[#105](https://github.com/Chen-Yihua/auto-scheduling-system/issues/105)

同一個瀏覽器換人登入時，前一個使用者還沒回來的行事曆查詢結果，會寫進新使用者的首頁卡片與帳號設定。

**重現步驟**
1. A 登入，打開首頁。首頁卡片發出 A 的行事曆查詢（先查 `/oauth/status`，已連接再查 `/oauth/calendars`）。
2. A 的查詢還沒回來時，A 登出。
3. B 在同一個瀏覽器登入。首頁（`frontend/components/dashboard/Dashboard.vue:26-35`，`isSignedIn` 變成已登入時查詢）和帳號設定（`frontend/components/header/AccountSettings.vue:12`，包在 `AppHeader.vue:59-61` 的 `<SignedIn>` 裡，B 登入時重新掛載）都呼叫 `fetchGoogleCalendars`。
4. A 的查詢回來。

**預期**：B 的首頁和帳號設定發出 B 自己的查詢。A 的結果不寫進畫面，B 的畫面只顯示 B 的結果。

**實際**：B 的兩次呼叫沒有發出請求，拿到的是 A 那次查詢的 promise。A 的結果回來後寫進畫面：卡片嵌入 A 的行事曆（`calendars`、`primaryCalendarId`），帳號設定顯示「已連接」（`isConnected`），直到下一次查詢才換掉。排程頁（`frontend/pages/schedule.vue:75`）在這時呼叫的話，也會拿到 A 的連接結果，用來決定要不要讓 B 進排程精靈。

**根本原因**（`frontend/composables/useGoogleCalendar.ts`）
- 第 44-49 行：`switchOwner` 在 `userId` 改變時清掉畫面上的狀態，但進行中的查詢不會作廢。
- 第 149 行：同時進行的呼叫要不要共用請求，只比連接次數（`connectedCount`），不比使用者，所以 B 拿到 A 的請求。
- 第 153 行：結果回來時判斷「是不是最新」（`isCurrent`）也只比連接次數，所以 A 的結果被當成最新、寫進畫面。

這是 main 上原本就有的問題，不是 #104 造成的。[issue-104-calendar-card-states.md](issue-104-calendar-card-states.md) 的 AC8 只在「前一個使用者的查詢已經結束」時成立，這份規格補上查詢還沒結束的情況。

**Clerk 多帳號**：Clerk 後台沒有開多帳號（multi-session：同一個瀏覽器同時登入多個帳號，不登出就能切換），開發者 2026-12-04 確認。所以換使用者只會是「登出後換人登入」，過程中 `isSignedIn` 一定會先變成未登入再變回已登入，首頁和帳號設定現有的觸發時機會讓 B 重新呼叫查詢。之後開了多帳號時，`isSignedIn` 會一直是已登入，首頁不會重新查詢，要另外處理（見「不做」）。

## 需求
1. 每次行事曆查詢只屬於發出時的使用者。
2. 換成另一個使用者後，前一個使用者還沒回來的查詢結果不寫進畫面上的行事曆狀態（卡片、帳號設定的連接狀態）。
3. 換成另一個使用者後，新使用者呼叫查詢時發出自己的請求，不共用前一個使用者的請求。
4. 同一個使用者同時呼叫查詢時，仍共用同一個請求（[google-calendar-reauth.md](google-calendar-reauth.md) AC4 不變）。

## 不做
- 不處理：Clerk 多帳號直接切換帳號（不登出）時首頁不重新查詢。依據：Clerk 後台沒有開多帳號，開發者 2026-12-04 確認。
- 不改首頁、帳號設定、排程頁呼叫查詢的時機。
- 不取消（abort）前一個使用者還在進行的 HTTP 請求，只丟掉它的結果。理由見「實作計畫」考慮過的做法。
- 其他頁面與 composable（任務、平台清單等）換使用者時的行為不在這次範圍。

## 假設
1. A 登出後又以 A 自己登入時，A 登出前發出、還沒回來的查詢，結果可以寫回畫面：那是 A 自己的資料，不違反需求 1。
2. 被丟掉的查詢（發出後使用者已經換掉），原本等這個結果的呼叫端拿到 `'unknown'`。和現在「結果不是最新」時的回傳值一樣（AC5）。首頁卡片和帳號設定不看這個回傳值。排程頁（`frontend/pages/schedule.vue:74-93`）拿到 `'unknown'` 會繼續載入任務、已刪除的事件與偏好設定：這時沒有人登入的話，可能跳出「任務列表載入失敗」與「讀不到上次的排程偏好」的提示；B 已經登入的話，載入的是 B 自己的任務。兩種都不會顯示別人的資料，可以接受。

## 驗收條件
| # | 需求 | 條件 |
|---|---|---|
| AC1 | 2 | A 的查詢還在進行時，A 登出、B 登入，A 的查詢回來後，B 的行事曆狀態不變：仍是還沒有結果（`awaitingFirstResult` 為 true），行事曆清單是空的，`primaryCalendarId` 是空字串，`isConnected` 為 false，`unavailable` 為 false |
| AC2 | 2 | AC1 對 A 的查詢停在任何一步都成立：等 Clerk 的 token、`/oauth/status` 還沒回來、`/oauth/calendars` 還沒回來；A 的查詢最後是成功、未連接（`/oauth/status` 回未連接，或 `/oauth/calendars` 回 `NOT_LINKED`）、授權失效、暫時性錯誤、授權狀態檢查失敗、token 是空值 |
| AC3 | 3 | A 的查詢還在進行時換成 B，B 呼叫查詢會發出自己的 `/oauth/status` 請求 |
| AC4 | 1、2 | A 的查詢還在進行時換成 B，A 的結果在 B 的結果之後才回來，B 的畫面狀態與 B 拿到的回傳值仍是 B 的請求的結果 |
| AC5 | 1 | A 的查詢還在進行時換成 B，A 的呼叫端拿到 `'unknown'` |
| AC6 | 4 | 同一個使用者同時呼叫兩次查詢，`/oauth/status`、`/oauth/calendars` 各只打一次（既有行為不變） |
| AC7 | 4 | 同一個使用者重新連接（連接次數改變）前發出的查詢晚回來時，不蓋掉重新連接後的結果（既有行為不變） |

## 實作計畫
1. `frontend/composables/useGoogleCalendar.ts` 的 `fetchGoogleCalendars`：
   - 呼叫時記下當下的使用者（`userId?.value ?? null`），和連接次數一起存進 `inFlight`。
   - 共用請求的條件改成連接次數相同、而且使用者相同。
   - 傳給 `loadCalendars` 的 `isCurrent` 改成：連接次數仍是發出時的值、而且目前的使用者仍是發出時的使用者。`loadCalendars` 在每個 `await` 之後（包括 `catch`）都已經先檢查 `isCurrent` 才寫狀態，所以不用改 `loadCalendars`。
   - 更新第 70、144-145 行的註解，說明「是不是最新」與「共用請求」都要同時看連接次數與使用者。
2. 為什麼這樣做：問題發生在「共用請求」與「結果寫回」這兩步，現有的 `isCurrent` 就是處理「舊請求晚回來」的機制，只是少比對使用者。在同一個機制上補上使用者，就同時修好需求 2 與需求 3。
3. 考慮過、沒有選的做法：
   - **換使用者時用 `AbortController` 取消舊請求**：仍要在結果寫回時檢查，因為取消可能晚於回應；多了取消的處理，卻沒有減少檢查。兩支 API 都是 GET，不取消也不會改到資料。
   - **用版本號，每次 `switchOwner` 換使用者就加 1，比對版本號而不是 `userId`**：比對結果的差別只在 A 登出又以 A 登入時（假設 1），對需求沒有差別；比對 `userId` 不用多一個狀態，和 `ownerUserId` 的用法一致。
   - **只在 `switchOwner` 把 `inFlight` 清成 null**：解決了需求 3，但 A 的結果回來時 `isCurrent` 仍然成立，還是會寫進 B 的畫面，不滿足需求 2。
4. 測試：`frontend/tests/composables/useGoogleCalendar.test.ts`，見「測試對應」。測試名稱的 AC 編號寫 `issue-105-calendar-owner-switch AC…`。用延遲回應的 promise 控制 A 的請求停在哪一步。`getToken` 的 mock 要和 `userId` 一樣放進 `clerk` 物件，測試才能延遲它的回應。換使用者照實際的登出再登入：`clerk.userId` 先設成 null、等 `nextTick`，再設成 `user_b`、等 `nextTick`，最後才讓 A 的請求回來。

## 測試對應
| AC | 測試或驗證步驟 | 預期結果 | 改程式前是否失敗 |
|---|---|---|---|
| AC1 | `useGoogleCalendar.test.ts`：A 的 `/oauth/calendars` 還沒回來時，照實作計畫 4 換成 `user_b`，再讓 A 的請求回傳含 `primary` 的行事曆清單 | `awaitingFirstResult` 為 true、`calendarIds` 為 `[]`、`primaryCalendarId` 為 `''`、`isConnected` 為 false、`unavailable` 為 false | 是 |
| AC2 | 同上檔案，`it.each`，換人的方式同 AC1：A 停在 `getToken`（之後回空值；或回 token，接著 `/oauth/status` 回 connected 並回傳清單）、停在 `/oauth/status`（之後回 connected 並回傳清單、回 not connected、或失敗）、停在 `/oauth/calendars`（之後回成功、`NOT_LINKED`、`REAUTH_REQUIRED`、5xx） | 每一種都和 AC1 的預期結果相同，A 的呼叫拿到 `'unknown'`（AC5） | 是（改程式前每一種都會把 `awaitingFirstResult` 改成 false） |
| AC3 | 同上檔案：A 停在 `/oauth/calendars` 時，照實作計畫 4 換成 `user_b`，B 呼叫 `fetchGoogleCalendars`，先不 await，等 B 的 `/oauth/status` 回 not connected 之後（例如 `flushPromises`）就斷言；改程式前 B 的呼叫要等 A 回來才會結束，先 await 會卡到逾時 | `/oauth/status` 被呼叫兩次 | 是 |
| AC4 | AC3 的同一個測試：接著 await B 的呼叫，才讓 A 的 `/oauth/calendars` 回傳含 `primary` 的行事曆清單 | B 拿到 `'not_linked'`；`isConnected` 為 false、`calendarIds` 為 `[]`、`primaryCalendarId` 為 `''`、`awaitingFirstResult` 為 false | 是 |
| AC5 | AC1、AC2、AC4 的測試同時斷言 A 的呼叫拿到的值 | `'unknown'` | 是 |
| AC6 | 既有測試「reauth AC4、AC10：前一次還沒結束時再呼叫，共用同一個請求…」維持通過 | 通過 | 不適用（既有行為） |
| AC7 | 既有測試「reauth AC6：重新連接前發出的請求還沒回來就重新連接成功…」維持通過 | 通過 | 不適用（既有行為） |

## 修改紀錄
| 日期 | 修改 | 原因 | 確認者 |
|---|---|---|---|

## 請你決定
無
