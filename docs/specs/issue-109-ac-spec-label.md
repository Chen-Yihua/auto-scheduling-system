# 測試裡的 AC 編號標出所屬規格

- 狀態：已核准
- 等級：一般（只改流程規則與文件，不改程式行為，不碰高風險範圍）
- 規格審查：沒有（需求問答已決定所有規則，只新增寫法規定、不改既有測試或程式行為；照字面寫不出兩種不同的結果，由 acceptance-reviewer 在實作審查時補做規格的檢查）
- issue：#109
- PR：#206

## 簡短說明
訂一條整個 repo 共用的規則：測試裡的每個 AC 編號前面都寫出所屬規格的名稱，並寫進文件。

## 背景
issue：[#109](https://github.com/Chen-Yihua/auto-scheduling-system/issues/109)

開發者看到測試名稱裡的 AC 編號時，要找出它對應哪一份規格的哪條驗收條件。現在大部分編號沒寫規格名，一個測試檔又常用到好幾份規格，所以看編號分不出是哪一份規格。

- 實際案例：`frontend/tests/composables/useSchedule.test.ts` 裡，沒標規格名的 `AC5`、`AC7`、`AC1` 分別出自 `google-calendar-reauth.md`、`issue-82-status-codes-phase2.md`、`issue-77-error-codes.md`。
- 規模：`backend/tests`、`frontend/tests` 有 92 個檔案出現 AC 編號，約 800 處沒寫規格名，約 220 處有寫。
- 有寫規格名的寫法不一致：`issue-178 AC3`、`fit-viewport-layout AC2`，以及 PR #106 在 `useGoogleCalendar.test.ts` 用的簡稱 `reauth AC4`（檔案開頭用註解對照簡稱）。
- 現有規則：`.claude/agents/feature-implementer.md` 步驟 2 只要求「測試名稱或 docstring 要看得出對應哪條 AC」。`backend/tests/README.md`、`frontend/README.md`、`docs/specs/README.md` 都沒寫 AC 編號怎麼標。
- 快速路徑的短版規格放在 PR 描述，不存進 `docs/specs/`，所以規格名不一定對得到 `docs/specs/` 裡的檔案。

## 需求
1. 測試名稱、docstring、測試檔裡的註解寫到 AC 編號時，每個編號前面都寫所屬規格的名稱（簡稱「規格名」）。
2. 規格名的寫法：
   1. 有規格檔的（`/issue` 或 `/feature`）：寫規格檔名去掉 `.md`，例如 `issue-47-prettier-check AC1`、`fit-viewport-layout AC2`。同一個 issue 可能有好幾份規格（例如 issue #47 有 `issue-47-prettier-semi.md` 與 `issue-47-prettier-check.md`），所以 `/issue` 也寫完整檔名。
   2. 沒有規格檔、由 `/issue` 走快速路徑的：寫 `issue-<N>`，例如 issue #210 走快速路徑時寫 `issue-210 AC1`（#210 是假設的編號）。
   3. 沒有規格檔、由 `/feature` 走快速路徑的：寫分支名稱。
3. 同一份規格的編號連續出現時，規格名只寫一次，例如 `issue-77-error-codes AC20、AC5`；換到另一份規格時再寫一次規格名，例如 `google-calendar-reauth AC5、issue-104-calendar-card-states AC16`。
4. 規則只套用在之後新寫或修改的測試；既有測試的 AC 編號不追改。
5. 文件寫出怎麼查沒寫規格名的舊編號：找到加入那個 AC 編號的 commit，再找那個 commit 所屬的 PR，看 PR 的規格。
6. 完整規則寫在 `docs/specs/README.md`。
7. `backend/tests/README.md`「每個測試的說明寫法」與 `frontend/README.md`「測試」各加一句，連到 `docs/specs/README.md` 的規則。
8. `.claude/agents/feature-implementer.md` 步驟 2 改成：測試名稱或 docstring 要寫出規格名與 AC 編號，連到 `docs/specs/README.md` 的規則。

## 不做
- 不改既有測試的 AC 編號，包括 `useSchedule.test.ts` 與 PR #106 在 `useGoogleCalendar.test.ts` 用的簡稱寫法（需求 4）。
- 不加自動檢查（lint、CI）：規則只靠文件與 agent 指示。

## 假設
1. 規則放在 `docs/specs/README.md`「測試對應」之後，新開一節，例如「測試裡的 AC 編號」，因為 AC 編號是這份文件定義的。
2. `/feature` 快速路徑寫分支名稱，是因為短版規格只在 PR 描述裡，用 `gh pr list --head <分支> --state all --json number` 找得到 PR。
3. 查舊編號的方法：用 `git log -L <行號>,<行號>:<測試檔>` 列出改過那一行的 commit，取最早出現那個 AC 編號的 commit（不用 `git blame`：它給的是最後改那一行的 commit，測試名稱後來被別的 PR 改過時會查到錯的規格）；再用 `gh pr list --search <commit> --state merged` 找到 PR，再用 `gh pr view <號碼> --json files` 看 PR 改了哪個 `docs/specs/` 的檔案；沒有規格檔時看 PR 描述。不靠分支名稱對檔名，因為分支名稱和規格檔名常對不上（例如 PR #22 分支 `fix/google-calendar-reauth`、規格 `google-calendar-reauth.md`）。不寫腳本。

## 驗收條件
| # | 需求 | 條件 |
|---|---|---|
| AC1 | 1、6 | `docs/specs/README.md` 寫明：測試名稱、docstring、測試檔註解裡的每個 AC 編號前面都寫規格名 |
| AC2 | 2、6 | `docs/specs/README.md` 寫明有規格檔、`/issue` 快速路徑、`/feature` 快速路徑三種情況的規格名寫法，各附一個例子；有規格檔的例子包含一個 `/issue` 開發的完整檔名 |
| AC3 | 3、6 | `docs/specs/README.md` 寫明同一份規格連續出現與換規格時的寫法，附一個混用兩份規格的例子 |
| AC4 | 4、6 | `docs/specs/README.md` 寫明規則只套用在新寫或修改的測試，既有的不追改 |
| AC5 | 5、6 | `docs/specs/README.md` 寫出查舊編號的步驟，照著做能從 `useSchedule.test.ts` 的 `AC7`（`failed 裡有一筆 REAUTH_REQUIRED`）找到 `issue-82-status-codes-phase2.md` |
| AC6 | 7 | `backend/tests/README.md`「每個測試的說明寫法」與 `frontend/README.md`「測試」各有一句連到 `docs/specs/README.md` 的規則，連結點得開、指到那一節 |
| AC7 | 8 | `.claude/agents/feature-implementer.md` 步驟 2 要求寫出規格名與 AC 編號，並連到 `docs/specs/README.md` 的規則 |
| AC8 | 4 | 這個 PR 沒有改到 `backend/tests/`、`frontend/tests/` 底下的檔案 |

## 實作計畫
1. `docs/specs/README.md`：在「測試對應」相關說明之後新增一節（假設 1），寫需求 1～5。照 CLAUDE.md「寫作規則」，規格名的三種情況寫成編號清單。
2. `backend/tests/README.md`「每個測試的說明寫法」：加一句「寫到 AC 編號時，照 `docs/specs/README.md`「<節名>」標出規格名」並附連結。
3. `frontend/README.md`「測試」：加同樣的一句與連結。
4. `.claude/agents/feature-implementer.md` 步驟 2：把「測試名稱或 docstring 要看得出對應哪條 AC」改成要寫出規格名與 AC 編號，附連結。照 CLAUDE.md「寫作規則」第 6 條，只寫一句、說明原因（一個測試檔常用到好幾份規格）。
5. 只改文件，不用跑前後端檢查；開 PR 後等 CI。

## 測試對應
| AC | 測試或驗證步驟 | 預期結果 |
|---|---|---|
| AC1～AC4 | 讀 `docs/specs/README.md` 新增的那一節 | 每條需求都寫到，三種規格名各有例子，有混用兩份規格的例子 |
| AC5 | 照新增那一節的步驟，查 `frontend/tests/composables/useSchedule.test.ts` 的 `AC7：failed 裡有一筆 REAUTH_REQUIRED` | 找到的 PR 用的規格是 `issue-82-status-codes-phase2.md` |
| AC6 | 讀兩份測試文件的對應段落，點連結 | 連到 `docs/specs/README.md` 新增的那一節 |
| AC7 | 讀 `feature-implementer.md` 步驟 2 | 要求規格名與 AC 編號，有連結 |
| AC8 | `git diff --name-only origin/main...HEAD` | 不含 `backend/tests/`、`frontend/tests/` 底下的檔案 |

## 修改紀錄
| 日期 | 修改 | 原因 | 確認者 |
|---|---|---|---|
| 2026-12-03 | AC2：有規格檔時一律寫檔名去掉 `.md`（`/issue` 也是），只有快速路徑寫 `issue-<N>` 或分支名稱 | 實作審查第 1 輪 #2：同一個 issue 有多份規格時 `issue-<N>` 分不出是哪一份，開發者選 B → 需求 2、3（例子）、AC2；檢查過 AC1、AC3～AC8 不用改，AC3 的例子跟著需求 3 換 | 開發者 |
| 2026-12-03 | 需求 2 第 2 點的例子 `issue-178 AC3` 改成假設的 `issue-210 AC1`；需求 5 不再指定 `git blame` | 實作審查第 2 輪：#2 issue #178 有規格檔，例子和第 1 點矛盾，開發者確認改成寫明是假設的編號；#1 `git blame` 會查到最後改那一行的 PR，改用 `git log -L`（假設 3），需求 5 的意思不變 → 需求 2、5、假設 3；檢查過 AC1～AC8 的條件不用改 | 開發者 |

## 請你決定
無
