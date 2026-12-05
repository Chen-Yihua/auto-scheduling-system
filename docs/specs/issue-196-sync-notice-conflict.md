# 外部平台立即同步在尚未綁定與授權已失效之間切換時，只顯示最近一次結果的提示

- 狀態：已核准
- 等級：一般（只改前端顯示狀態，不碰認證、資料一致性或外部同步的保證）
- 規格審查：沒有（需求沒有歧義、沒有待決定的事；由實作審查補做規格的檢查）
- issue：#196
- PR：#220

## 簡短說明

外部平台頁按「立即同步」的結果改變時，清掉前一次結果留下的提示，畫面只顯示最近一次結果對應的提示。

## 背景

issue：[#196](https://github.com/Chen-Yihua/auto-scheduling-system/issues/196)

使用者在 GitHub／Jira／Moodle 頁按「立即同步」，結果在「尚未綁定」和「授權已失效」之間切換時，舊的提示沒有清掉，畫面同時出現兩種互相矛盾的提示。

重現步驟（一）：

1. 按立即同步得到授權已失效（`REAUTH_REQUIRED`，沒有舊資料），畫面出現紅色的授權已失效橫幅。
2. 使用者在別的分頁移除這個平台的帳號，回來再按立即同步，得到 `NOT_LINKED`。
3. 實際：授權已失效的橫幅還在，清單區又顯示「尚未綁定」。預期：只顯示「尚未綁定」。

反過來（先 `NOT_LINKED`，連結一組無效的憑證後得到 `REAUTH_REQUIRED`）也一樣：清單區還顯示「尚未綁定」，同時出現授權已失效的橫幅。

重現步驟（二），有舊資料時：

1. 按立即同步，平台抓取失敗，後端退回舊資料（回 2xx、帶 `X-Data-Stale: true`），畫面出現黃色的「資料可能非即時」橫幅。
2. 使用者在別的分頁移除這個平台的帳號，回來再按立即同步，得到 `NOT_LINKED`。
3. 實際：「資料可能非即時」的橫幅還在，清單區又顯示「尚未綁定」。預期：只顯示「尚未綁定」。

原因：`frontend/composables/usePlatformItems.ts:113` 的 `handleRequestError`

- `NOT_LINKED` 分支（:115-120）只把 `notLinked` 設成 true，沒有把 `authError`、`needsReauth`、`isStale` 設回 false，也沒有清掉 `items`。
- 授權已失效的分支（:121-125）沒有把 `notLinked`、`needsReauth` 設回 false。

清單元件（`frontend/components/platforms/GithubIssuesList.vue`，Jira、Moodle 相同）的 `StaleDataBanner` 依 `isStale` 或 `authError` 顯示橫幅，清單區依序看 `needsReauth`、`notLinked`，所以舊的狀態沒清掉就會和新的狀態同時顯示；`needsReauth` 沒清掉時，「尚未綁定」還會被「憑證無法讀取」蓋掉。

## 需求

1. 立即同步得到 `NOT_LINKED` 時，只顯示「尚未綁定」：清掉授權已失效、憑證無法讀取、資料可能非即時的狀態，清單清空。
2. 立即同步得到授權已失效（沒有舊資料）時，只顯示授權已失效：清掉尚未綁定、憑證無法讀取的狀態。

## 不做

- 其他錯誤（例如 500）維持現狀，不清掉原本的提示：這類錯誤不代表帳號狀態改變。
- `NOT_LINKED` 時不清掉上次同步時間（`syncedAt`）：打開頁面時發現尚未綁定的做法也不清。

## 驗收條件

| # | 需求 | 條件 |
|---|---|---|
| AC1 | 1 | 立即同步先得到 `REAUTH_REQUIRED`，再得到 `NOT_LINKED`：`authError` 為 false、`notLinked` 為 true |
| AC2 | 2 | 立即同步先得到 `NOT_LINKED`，再得到 `REAUTH_REQUIRED`：`notLinked` 為 false、`authError` 為 true |
| AC3 | 1 | 打開頁面時帳號的憑證無法讀取（`needsReauth` 為 true），之後立即同步得到 `NOT_LINKED`：`needsReauth` 為 false、`notLinked` 為 true |
| AC4 | 1 | 立即同步先回 2xx 並帶 `X-Data-Stale: true`（有舊資料），再得到 `NOT_LINKED`：`isStale` 為 false、`items` 為空、`notLinked` 為 true |

## 實作計畫

在 `handleRequestError`：

1. `NOT_LINKED` 分支把 `authError`、`needsReauth`、`isStale` 設成 false，`items` 設成空陣列。清空 `items` 和 `fetchItems` 發現尚未綁定時的做法一致。
2. 授權已失效的分支把 `notLinked`、`needsReauth` 設成 false。

AC1–AC3 與第 2 步已在 PR #220 完成；這次補第 1 步的 `isStale`、`items` 與 AC4 的測試。

## 測試對應

測試在 `frontend/tests/composables/usePlatformItems.test.ts`。AC1–AC3 的測試名稱以 `issue-196` 開頭（快速路徑時寫的，不改）；AC4 以 `issue-196-sync-notice-conflict` 開頭。

| AC | 測試或驗證步驟 | 預期結果 | 改程式前是否失敗 |
|---|---|---|---|
| AC1 | vitest：`syncNow` 依序回 `REAUTH_REQUIRED`、`NOT_LINKED` | `authError` false、`notLinked` true | 是 |
| AC2 | vitest：`syncNow` 依序回 `NOT_LINKED`、`REAUTH_REQUIRED` | `notLinked` false、`authError` true | 是 |
| AC3 | vitest：帳號 `needsReauth` 時 `fetchItems`，再 `syncNow` 回 `NOT_LINKED` | `needsReauth` false、`notLinked` true | 是 |
| AC4 | vitest：`syncNow` 先回 2xx 帶 `X-Data-Stale: true` 與一筆項目，再回 `NOT_LINKED` | `isStale` false、`items` 為空、`notLinked` true | 是 |

## 修改紀錄

| 日期 | 修改 | 原因 | 確認者 |
|---|---|---|---|
| 2026-12-05 | 從短版規格（PR 描述）改成規格檔；需求 1 加上「清掉資料可能非即時的狀態、清單清空」，新增 AC4 | 實作審查第 1 輪 #1：有舊資料時得到 `NOT_LINKED`，「資料可能非即時」橫幅和「尚未綁定」同時出現 | 開發者 |

## 請你決定

無
