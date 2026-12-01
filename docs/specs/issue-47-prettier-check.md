# 前端格式統一照 Prettier，CI 檢查格式

- 狀態：已核准
- 等級：一般（只改前端程式的排版、開發工具與 CI 檢查，不改程式行為，不碰高風險範圍）
- 規格審查：沒有（範圍已在需求問答決定，沒有兩種讀法；不改既有的程式行為，出錯時 CI 與實作審查都看得出來）
- issue：[#47](https://github.com/Chen-Yihua/auto-scheduling-system/issues/47)
- PR：[#194](https://github.com/Chen-Yihua/auto-scheduling-system/pull/194)

## 簡短說明

把前端程式全部照 `frontend/.prettierrc` 格式化一次，並在 CI 檢查格式，讓之後新寫的程式不會再和設定不一致。

## 背景

[#47](https://github.com/Chen-Yihua/auto-scheduling-system/issues/47)：`frontend/.prettierrc` 設定 `semi: true`，但前端程式大多不加分號。開發者或 agent 執行 `npm run format` 後，會產生大量和功能無關的 diff。

PR #136（[issue-47-prettier-semi.md](issue-47-prettier-semi.md)）當時把前端程式統一加上分號，但 CI 沒有檢查格式，之後新加的檔案又是不加分號的寫法。2026-12-01 在 `main`（`440c1f4`）上的狀態：

- git 管理的前端 `.ts`、`.vue`、`.mjs`、`.js` 檔案中，90 個有分號，43 個完全沒有。例如 `frontend/utils/todayTasks.ts`、`frontend/utils/rescheduleToasts.ts`、`frontend/tests/composables/useSchedule.test.ts`。
- 除了分號，縮排、引號、每行長度等規則也不一致。在 git 管理的 139 個前端檔案（`.ts`、`.vue`、`.mjs`、`.js`、`.json`、`.css`、`.md`）跑 `prettier --check`，有 113 個不符合，全部格式化約改 9,900 行。
- `frontend/.prettierignore` 只排除 `node_modules`、`.output`、`.nuxt`、`dist`。e2e 的建置輸出（`.nuxt-e2e`、`.output-e2e`）和 Playwright 的登入狀態檔（`playwright/.auth/`）只寫在 repo 根目錄的 `.gitignore`。Prettier 3 只讀執行目錄（`frontend/`）的 `.gitignore`，所以在 `frontend` 執行 `prettier .` 會把這些檔案也算進去。
- CI 的 `frontend-test`（`.github/workflows/deploy.yml`）只跑 `lint`、`typecheck`、`test`，沒有格式檢查。ESLint 設定（`frontend/eslint.config.mjs`）沒有格式規則。

Prettier 官方文件建議：Prettier 負責格式、ESLint 負責程式邏輯，CI 用 `prettier --check` 檢查格式。

## 需求

1. 前端所有受 Prettier 管理的檔案，照 `frontend/.prettierrc` 格式化一次，範圍和 `npm run format` 相同（包括 Markdown、JSON、CSS）。
2. `frontend/.prettierrc` 的設定不變。
3. CI 的 `frontend-test` 檢查格式，格式不符合 `frontend/.prettierrc` 時 job 失敗。
4. 這次格式化的 commit 列進 repo 根目錄的 `.git-blame-ignore-revs`，`git blame` 和 GitHub 的 blame 畫面會跳過它。
5. `CLAUDE.md`「完成的定義」的前端檢查加上格式檢查，開發者和 agent 在本機跑得到和 CI 一樣的檢查。
6. 建置輸出、Playwright 的登入狀態檔與測試報告不列入格式化與檢查。

## 不做

- 不改 `frontend/.prettierrc` 的任何設定。
- 不在 ESLint 加格式規則，也不啟用 `eslint-plugin-prettier`：格式只由 Prettier 檢查。
- 不格式化 `backend/` 和 repo 根目錄的檔案。
- 不加 pre-commit hook：格式由 CI 擋下，本機照 `CLAUDE.md`「完成的定義」檢查。

## 假設

1. 格式化不會改變程式行為：Prettier 只改排版，`.vue` 模板照預設的 `htmlWhitespaceSensitivity: "css"` 保留有意義的空白。以 lint、typecheck、vitest、e2e 全部通過驗證。
2. PR 用「Create a merge commit」合併（`main` 最近的合併都是這種），格式化 commit 的 hash 合併後不變，`.git-blame-ignore-revs` 裡的 hash 才對得到。用 squash 或 rebase 合併時，hash 會改變，要在合併後另開 PR 更新。
3. 格式化前沒有 open 的 PR（2026-12-01 確認），一次改 113 個檔案不會造成別人的分支衝突。

## 驗收條件

| # | 需求 | 條件 |
|---|---|---|
| AC1 | 1 | 在 PR 分支的 `frontend` 執行 `npm run format:check`，結果是所有檔案都符合格式，結束碼是 0 |
| AC2 | 1 | 在 PR 分支的 `frontend` 執行 `npm run format` 後，`git status` 沒有任何變更 |
| AC3 | 2 | PR 的 diff 沒有改到 `frontend/.prettierrc` |
| AC4 | 3 | 前端檔案有不符合格式的地方時，CI 的 `frontend-test` 失敗 |
| AC5 | 3 | 前端檔案都符合格式時，CI 的 `frontend-test` 照常通過 |
| AC6 | 4 | `.git-blame-ignore-revs` 列出這次格式化 commit 的完整 hash，而且這個 commit 只有格式變更 |
| AC7 | 5 | `CLAUDE.md`「完成的定義」的前端檢查指令包含 `npm run format:check` |
| AC8 | 6 | 本機有 `.nuxt-e2e`、`.output-e2e`、`playwright/.auth/` 等建置輸出時，`npm run format:check` 不檢查這些檔案 |
| AC9 | 1 | 格式化後，`npm run lint`、`npm run typecheck`、`npm run test` 與 CI 的 `frontend-e2e-test` 都通過 |

## 實作計畫

照順序做，因為格式化 commit 的 hash 要在它 commit 之後才寫得進 `.git-blame-ignore-revs`：

1. `frontend/.prettierignore` 補上不屬於原始碼的路徑：`.nuxt-e2e`、`.output-e2e`、`.auth-e2e`、`playwright/.auth`、`test-results`、`e2e-logs`、`playwright-report`、`coverage`（和 `frontend/eslint.config.mjs` 的 ignores、`.gitignore` 對齊）。
2. `frontend/package.json` 加 `"format:check": "prettier --check ."`。
3. 步驟 1、2 和下面 5–7 的設定變更放在同一個 commit。
4. 在 `frontend` 執行 `npm run format`，只把格式化的結果放進單獨一個 commit（AC6），不混進其他修改。
5. `.github/workflows/deploy.yml` 的 `frontend-test`：在 `npm ci` 後面加一步 `npm run format:check`。格式檢查不需要 `.nuxt`，所以放在 `prepare:ci` 之前，格式錯時最快失敗。
6. `CLAUDE.md`「完成的定義」的前端指令改成 `cd frontend && npm run format:check && npm run lint && npm run typecheck && npm run test`。
7. `frontend/README.md`「其他常用指令」加上 `npm run format:check`（檢查格式，CI 也會跑）。
8. 新增 repo 根目錄的 `.git-blame-ignore-revs`：第一行註解說明這個檔案的用途，下一行是步驟 4 的完整 commit hash。這一步在步驟 4 commit 之後另外 commit。
9. 跑 `npm run lint`、`npm run typecheck`、`npm run test`，確認格式化沒有弄壞任何東西。

## 測試對應

| AC | 測試或驗證步驟 | 預期結果 |
|---|---|---|
| AC1 | PR 分支的 `frontend` 執行 `npm run format:check` | 印出 `All matched files use Prettier code style!`，結束碼 0 |
| AC2 | PR 分支的 `frontend` 執行 `npm run format`，再 `git status --short` | 沒有輸出 |
| AC3 | `git diff origin/main...HEAD --stat -- frontend/.prettierrc` | 沒有輸出 |
| AC4 | 本機在任一前端檔案刪掉一個分號後執行 `npm run format:check`（不 commit），再看 `deploy.yml` 的 `frontend-test` 有這一步 | 本機結束碼非 0，並列出那個檔案；`frontend-test` 的步驟包含 `npm run format:check` |
| AC5 | PR 的 CI | `frontend-test` 通過，`npm run format:check` 那一步成功 |
| AC6 | `git show --stat <hash>` 對照 `.git-blame-ignore-revs` 的 hash；`git show <hash> -- frontend/.prettierrc frontend/package.json .github CLAUDE.md` | hash 對得到格式化 commit；這個 commit 沒有改到設定檔、workflow、`CLAUDE.md` |
| AC7 | 讀 `CLAUDE.md`「完成的定義」 | 前端指令包含 `npm run format:check` |
| AC8 | 本機有 `.nuxt-e2e`、`.output-e2e`、`playwright/.auth/user.json` 時執行 `npx prettier --list-different .` | 輸出不含這些路徑 |
| AC9 | 本機 `npm run lint && npm run typecheck && npm run test`；PR 的 CI | 都通過 |

## 修改紀錄

| 日期 | 修改 | 原因 | 確認者 |
|---|---|---|---|

## 請你決定

無
