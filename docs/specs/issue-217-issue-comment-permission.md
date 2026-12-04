# 縮小 `gh issue comment`、`gh issue create`、`gh pr create` 的放行範圍

- 狀態：已核准
- 等級：一般（只改 Claude Code 權限設定，不碰產品程式與資料）
- 規格審查：有（2 次）
- issue：#217
- PR：#219

## 簡短說明

比照 `gh pr comment`（[issue-160-pr-comment-permission](issue-160-pr-comment-permission.md)），讓 Claude 在別的 repo 留言、開 issue、開 PR 時先問開發者，修改或刪除 issue 留言一律擋下。

## 背景

[#217](https://github.com/Chen-Yihua/auto-scheduling-system/issues/217)

`.claude/settings.json` 對下面三個指令全部放行，Claude 可以不經確認在別的 repo 留言、開 issue、開 PR，或修改、刪除 issue 留言。

主 session 會用下面三個指令寫入 GitHub：

- `gh issue comment`：開 issue 前查到重複時，在既有 issue 補充（`.claude/skills/implement-and-review/SKILL.md` 第 101 行）。
- `gh issue create`：開 issue 追蹤（`.claude/skills/implement-and-review/SKILL.md` 第 82 行、`CLAUDE.md`「做這類任務前先讀」）。
- `gh pr create --body-file .drafts/<功能>-pr-body.md`：開 PR（`CLAUDE.md`「開發流程」第 3 步）。Claude Code 的 Bash 不是互動式終端機，實際執行時還會帶 `--title`。

`.claude/settings.json` 的 allow 有 `Bash(gh issue comment *)`、`Bash(gh issue create *)`、`Bash(gh pr create *)`，ask、deny 都沒有這三個指令的規則。所以下面的用法都不用確認：

- `gh issue comment`：
  - 加 `-R`／`--repo`，或用 issue 網址指定 issue（參數可以是編號或網址），在別的 repo 的 issue 留言。
  - 用 `--edit-last` 修改自己最後一則留言。
  - 用 `--delete-last` 刪除自己最後一則留言，搭配 `--yes` 不再確認。gh 官方手冊已列出這兩個參數；本機 gh 2.45 還沒有。
- `gh issue create`、`gh pr create`：加 `-R`／`--repo`，在別的 repo 開 issue、開 PR。

Claude Code 權限規則的比對方式（[官方文件](https://code.claude.com/docs/en/permissions)）：

- `*` 會跨空格比對任何文字。
- 判斷順序是 deny → ask → allow，先符合的決定。

## 需求

1. Claude 在別的 repo 的 issue 留言時，Claude Code 先問開發者。
2. Claude 用 `gh issue comment` 修改或刪除 issue 留言時，Claude Code 直接擋下。
3. Claude 在別的 repo 開 issue 或開 PR 時，Claude Code 先問開發者。
4. Claude 在這個 repo 的 issue 留言、開 issue、開 PR，照常不用確認。

## 不做

- 把 `-R` 寫在子指令前面（例如 `gh -R o/r issue comment`）、用環境變數 `GH_REPO` 指定 repo：這兩種寫法本來就不符合 allow 規則，會照常跳出確認。
- 用 `gh api` 修改、刪除留言：`gh api` 不在 allow，會照常跳出確認。
- `gh issue create`、`gh pr create` 不加網址的規則：這兩個指令沒有用網址指定 repo 的參數，內文常含網址，加了只會多跳確認。

## 假設

1. 主 session 在 issue 留言時用 issue 編號，不用網址。
2. 比對用寬的寫法（`*-R*`、`*://*`），和 `gh pr comment` 一致。代價是誤判時多跳一次確認，不會放行：
   - 用 `-b`／`--body` 直接寫內文、內文含網址時，`gh issue comment` 會跳確認。用 `--body-file <檔案路徑>` 不會，因為檔案內容不在指令裡；`-F -` 搭配 heredoc 時內文在指令裡，一樣會比對。
   - 用 `-t`／`--title`、`-b` 寫的文字含 `-R`（大寫），例如 `Code-Review`，會跳確認。比對有分大小寫：主 session 在 2026-12-05 執行 `gh pr comment 999999 --body-file .claude/skills/implement-and-review/SKILL.md`（路徑含小寫 `-r`），既有的 `Bash(gh pr comment *-R*)` 沒有跳確認。

## 驗收條件

| # | 需求 | 條件 |
|---|---|---|
| AC1 | 1 | Claude 執行 `gh issue comment` 時帶 `-R` 或 `--repo`，Claude Code 會先跳出權限確認 |
| AC2 | 1 | Claude 執行 `gh issue comment` 時用 issue 網址指定 issue，Claude Code 會先跳出權限確認 |
| AC3 | 2 | Claude 執行 `gh issue comment` 時帶 `--edit-last`，Claude Code 直接擋下 |
| AC4 | 2 | Claude 執行 `gh issue comment` 時帶 `--delete-last`，Claude Code 直接擋下 |
| AC5 | 3 | Claude 執行 `gh issue create` 時帶 `-R` 或 `--repo`，Claude Code 會先跳出權限確認 |
| AC6 | 3 | Claude 執行 `gh pr create` 時帶 `-R` 或 `--repo`，Claude Code 會先跳出權限確認 |
| AC7 | 4 | Claude 執行 `gh issue comment <issue 編號> --body-file <檔案>`，照常不用確認 |
| AC8 | 4 | Claude 執行 `gh issue create --title <標題> --label <標籤> --body-file <檔案>`（標題不含 `-R`），照常不用確認 |
| AC9 | 4 | Claude 執行 `gh pr create --title <標題> --body-file <檔案>`（標題不含 `-R`），照常不用確認 |

## 實作計畫

改 `.claude/settings.json`：

1. `ask` 新增：
   - `Bash(gh issue comment *-R*)`、`Bash(gh issue comment *--repo*)`、`Bash(gh issue comment *://*)`
   - `Bash(gh issue create *-R*)`、`Bash(gh issue create *--repo*)`
   - `Bash(gh pr create *-R*)`、`Bash(gh pr create *--repo*)`
2. `deny` 新增 `Bash(gh issue comment *--edit-last*)`、`Bash(gh issue comment *--delete-last*)`。擋下而不是先確認：留言寫錯時改貼一則新留言更正，因為編輯不會通知已讀過的人，新留言會。
3. allow 不變。

不縮小 allow 規則：`*` 會跨空格比對，例如 `Bash(gh issue comment * --body-file *)` 仍符合 `gh issue comment 1 --body-file x -R o/r`，擋不到 `-R`。

已知限制：Claude Code 文件說明，權限規則只比對 Claude 常用的寫法，不是完整的防線。

## 測試對應

`.claude/settings.json` 沒有自動化測試能驗證，改由主 session 在 Claude Code 裡實際執行。會被放行或跳確認的指令，都指向不存在的 repo `example-invalid/none`；這個 repo 的 issue 編號用不存在的 `999999`。

| AC | 驗證步驟 | 預期結果 |
|---|---|---|
| AC1 | 執行 `gh issue comment 1 -R example-invalid/none -b x`、`gh issue comment 1 --repo example-invalid/none -b x` | 都跳出權限確認（開發者按拒絕） |
| AC2 | 執行 `gh issue comment https://github.com/example-invalid/none/issues/1 -b x` | 跳出權限確認（開發者按拒絕） |
| AC3 | 執行 `gh issue comment 999999 --edit-last -b x` | 被 deny 擋下，沒有執行 |
| AC4 | 執行 `gh issue comment 999999 --delete-last --yes` | 被 deny 擋下，沒有執行 |
| AC5 | 執行 `gh issue create -R example-invalid/none -t x -b x`、`gh issue create --repo example-invalid/none -t x -b x` | 都跳出權限確認（開發者按拒絕） |
| AC6 | 執行 `gh pr create -R example-invalid/none -t x -b x`、`gh pr create --repo example-invalid/none -t x -b x` | 都跳出權限確認（開發者按拒絕） |
| AC7 | 執行 `gh issue comment 999999 --body-file .claude/skills/implement-and-review/SKILL.md`（路徑含小寫 `-r`） | 不跳確認，gh 回報找不到 issue |
| AC8 | 不實際執行（會真的開 issue）。主 session 讀 `.claude/settings.json`，對照 `gh issue create --title x --label enhancement --body-file docs/api.md` | 只有 allow 的 `Bash(gh issue create *)` 比對得到，沒有 ask、deny 規則比對得到 |
| AC9 | 不實際執行（會真的開 PR）。主 session 讀 `.claude/settings.json`，對照 `gh pr create --title x --body-file docs/api.md` | 只有 allow 的 `Bash(gh pr create *)` 比對得到，沒有 ask、deny 規則比對得到 |

## 修改紀錄

| 日期 | 修改 | 原因 | 確認者 |
|---|---|---|---|

## 請你決定

無
