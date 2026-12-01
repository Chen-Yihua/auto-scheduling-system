# 外部平台列表得到授權已失效時記成已知的結果

- 狀態：已核准
- 等級：一般（只改前端 `usePlatformItems` 的畫面狀態，不改後端、認證或資料）
- 規格審查：沒有（只把已核准的短版規格改寫成完整格式，並改正 AC1 的情境；實作審查第 1 輪已補查過規格裡的事實）
- issue：#80
- PR：#195

## 簡短說明

外部平台列表（GitHub、Jira、Moodle）收到「授權已失效」或「尚未綁定」的錯誤時，要記成已知的結果，並且不再顯示「暫時無法載入」。

## 背景

issue：[#80](https://github.com/Chen-Yihua/auto-scheduling-system/issues/80)

外部平台列表在「前置檢查」（先讀帳號列表，確認有沒有連結帳號）失敗時，有已知的結果就維持原畫面，沒有就顯示「暫時無法載入，請稍後再試」（`docs/specs/issue-77-error-codes.md` AC20）。

後端讀清單的 API（`fetchItems` 呼叫的 GET）只讀資料庫：沒有連結帳號時回 `NOT_LINKED`；憑證已失效時仍回 2xx，用 `X-Auth-Error` header 表示（`backend/platforms/router.py:62-80`）。只有立即同步（`syncNow` 呼叫的 POST）在沒有舊資料時會回 `REAUTH_REQUIRED` 錯誤（`backend/platforms/router.py:89`、`:119`）。

重現步驟 A（目前走不到：`fetchItems` 只在登入時呼叫一次）：

1. 使用者在外部平台頁按立即同步，`syncNow` 收到 `REAUTH_REQUIRED`（沒有舊資料），畫面顯示授權已失效。
2. 同一個使用者之後再呼叫一次 `fetchItems`，這次帳號列表失敗。
3. 實際：畫面變成「暫時無法載入」。預期：維持授權已失效。

重現步驟 B（目前就走得到）：

1. 使用者打開外部平台頁，帳號列表失敗，畫面顯示「暫時無法載入」。
2. 使用者按立即同步，`syncNow` 收到 `REAUTH_REQUIRED` 或 `NOT_LINKED`。
3. 實際：清單區仍顯示「暫時無法載入」，因為元件優先顯示 `unavailable`。預期：顯示授權已失效的提示，或「尚未綁定」。

原因：`frontend/composables/usePlatformItems.ts:113-120`（`origin/main`），`handleRequestError` 的授權已失效分支沒有設 `hasKnownResult`；`NOT_LINKED` 與授權已失效兩個分支都沒有把 `unavailable` 設回 false。

## 需求

1. 收到授權已失效的錯誤時，記成已知的結果，之後前置檢查失敗時維持授權已失效的畫面。
2. 收到授權已失效或 `NOT_LINKED` 的錯誤時，不再顯示「暫時無法載入」。
3. 其他錯誤（例如 500）不算已知的結果。

## 不做

- 「尚未綁定」與「授權已失效」之間切換時，舊的狀態沒有清掉（畫面同時出現兩種提示）：main 原本就有，和這次的需求無關，由 [#196](https://github.com/Chen-Yihua/auto-scheduling-system/issues/196) 追蹤。

## 驗收條件

| # | 需求 | 條件 |
|---|---|---|
| AC1 | 1 | 同一個使用者先由立即同步得到 `REAUTH_REQUIRED`（沒有舊資料），之後呼叫 `fetchItems` 時帳號列表失敗：`authError` 維持 true，`unavailable` 為 false |
| AC2 | 2 | 帳號列表失敗、顯示「暫時無法載入」後，按立即同步得到 `REAUTH_REQUIRED`：`unavailable` 變成 false、`authError` 為 true；得到 `NOT_LINKED`：`unavailable` 變成 false、`notLinked` 為 true |
| AC3 | 3 | 第一次 `fetchItems` 得到 500，再呼叫時帳號列表失敗：`unavailable` 為 true |

## 實作計畫

1. `frontend/composables/usePlatformItems.ts` 的 `handleRequestError`：`NOT_LINKED` 與授權已失效兩個分支都設 `hasKnownResult = true`、`unavailable.value = false`；其他錯誤不變。（PR #195 已完成）
2. `frontend/tests/composables/usePlatformItems.test.ts`：AC1 的測試改成先 `syncNow`（POST 回 `REAUTH_REQUIRED`），再 `fetchItems`（帳號列表失敗）。不再模擬 GET 回 `REAUTH_REQUIRED`，因為後端讀清單的 API 不會回這個錯誤。
3. 規格存進 `docs/specs/issue-80-reauth-known-result.md`；PR 描述的短版規格換成這份規格的連結。

## 測試對應

| AC | 測試或驗證步驟 | 預期結果 | 改程式前是否失敗 |
|---|---|---|---|
| AC1 | `frontend/tests/composables/usePlatformItems.test.ts`：先 `syncNow` 得到 `REAUTH_REQUIRED`，再 `fetchItems` 帳號列表失敗 | `authError` true、`unavailable` false | 是 |
| AC2 | 同檔：`fetchItems` 帳號列表失敗後 `syncNow` 收到 `REAUTH_REQUIRED`、`NOT_LINKED` 各一個 | 見 AC2 | 是 |
| AC3 | 同檔：第一次 `fetchItems` 得到 500、第二次帳號列表失敗 | `unavailable` true | 否（保護既有行為） |

## 修改紀錄

| 日期 | 修改 | 原因 | 確認者 |
|---|---|---|---|
| 2026-12-01 | 從快速路徑的短版規格改寫成完整規格；AC1 的情境從「`fetchItems` 得到 `REAUTH_REQUIRED`」改成「立即同步得到 `REAUTH_REQUIRED`」，重現步驟 A 同步修改 | 實作審查第 1 輪 #1：後端讀清單的 API 不回 `REAUTH_REQUIRED`，開發者決定在這個 PR 改 → AC1；檢查過 AC2、AC3 與實作計畫步驟 1 不用改 | 開發者 |

## 請你決定

無。
