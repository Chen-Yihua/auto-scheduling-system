# 縮小審查留言 `gh pr comment` 的放行範圍

- 狀態：已核准
- 等級：一般（只改 Claude Code 權限設定，不碰產品程式與資料）
- 規格審查：沒有（需求清楚、沒有要開發者決定的事；短版規格已在 PR #216 實作審查第 1 輪補做規格的檢查）
- issue：#160
- PR：#216

## 簡短說明

讓 Claude 用 `gh pr comment` 時，只有貼留言到這個 repo 不用確認；到別的 repo 留言要先問開發者；刪除留言一律擋下。

## 背景

[#160](https://github.com/Chen-Yihua/auto-scheduling-system/issues/160)

主 session 每輪審查後用 `gh pr comment <PR> --body-file <留言檔>` 貼留言（`.claude/skills/implement-and-review/SKILL.md` 第 95 行）。

改之前，`.claude/settings.json` 的 allow 有 `Bash(gh pr comment *)`，deny 只擋 `--edit-last`。所以下面幾種用法都不用確認：

- 加 `-R`／`--repo`，在別的 repo 的 PR 留言。
- 用 PR 網址指定 PR，例如 `gh pr comment https://github.com/other/repo/pull/1 --body-file x`，在別的 repo 的 PR 留言（`gh pr comment` 的參數可以是 PR 編號、網址或分支名稱）。
- 較新版 gh 的 `--delete-last`（刪掉自己最後一則留言，搭配 `--yes` 不再確認）。gh 官方手冊已列出這個參數；本機 gh 2.45 還沒有。

Claude Code 權限規則的比對方式（[官方文件](https://code.claude.com/docs/en/permissions)）：

- `*` 會跨空格比對任何文字。
- 判斷順序是 deny → ask → allow，先符合的決定。

## 需求

1. Claude 在別的 repo 的 PR 留言時，Claude Code 先問開發者。
2. Claude 刪除 PR 留言時，Claude Code 直接擋下。
3. Claude 用 PR 編號在這個 repo 的 PR 貼留言時，照常不用確認。

## 不做

- `gh issue comment` 的同類問題：另開 issue 處理。
- 把 `-R` 寫在子指令前面（`gh -R o/r pr comment`）、用環境變數 `GH_REPO` 指定 repo：這兩種寫法本來就不符合 allow 規則，會照常跳出確認，不另外加規則。

## 假設

1. 主 session 貼這個 repo 的留言一律用 PR 編號，不用網址，所以「指令出現網址就先確認」不會影響日常流程。

## 驗收條件

| # | 需求 | 條件 |
|---|---|---|
| AC1 | 1 | Claude 執行 `gh pr comment` 時帶 `-R`、`--repo`，或用 PR 網址指定 PR，Claude Code 會先跳出權限確認 |
| AC2 | 2 | Claude 執行 `gh pr comment` 時帶 `--delete-last`，Claude Code 直接擋下 |
| AC3 | 3 | Claude 執行 `gh pr comment <PR 編號> --body-file <檔案>`，照常不用確認 |

## 實作計畫

改 `.claude/settings.json`：

1. `ask` 有 `Bash(gh pr comment *-R*)`、`Bash(gh pr comment *--repo*)`（commit c1880e2 已加）。
2. `ask` 新增 `Bash(gh pr comment *://*)`：網址一定含 `://`，GitHub Enterprise 的網址也比對得到；只比對 `github.com` 會漏掉它。
3. `deny` 有 `Bash(gh pr comment *--delete-last*)`（commit c1880e2 已加）。
4. allow 的 `Bash(gh pr comment *)` 不變。

不縮小 allow 規則成 `Bash(gh pr comment * --body-file *)`：`*` 會跨空格比對，`gh pr comment 1 --body-file x -R o/r` 仍符合，擋不到 `-R`。

已知限制：Claude Code 文件說明，權限規則只比對 Claude 常用的寫法，不是完整的防線。

## 測試對應

`.claude/settings.json` 沒有自動化測試能驗證，改由主 session 在 Claude Code 裡實際執行。目標用不存在的 repo `example-invalid/none` 與不存在的 PR，就算放行也送不出去。

| AC | 驗證步驟 | 預期結果 |
|---|---|---|
| AC1 | 執行 `gh pr comment 1 -R example-invalid/none -b x`、`gh pr comment 1 --repo example-invalid/none -b x`、`gh pr comment https://github.com/example-invalid/none/pull/1 -b x` | 三條都跳出權限確認（開發者按拒絕） |
| AC2 | 執行 `gh pr comment 999999 --delete-last --yes` | 被 deny 擋下，沒有執行 |
| AC3 | 執行 `gh pr comment 999999 --body-file .drafts/issue-160-pr-comment-permission-spec.md` | 不跳確認，gh 回報找不到 PR |

## 修改紀錄

| 日期 | 修改 | 原因 | 確認者 |
|---|---|---|---|
| 2026-12-05 | 從快速路徑的短版規格改為完整規格；AC1 加上「用 PR 網址指定 PR」；實作計畫加 `Bash(gh pr comment *://*)`；測試對應 AC1 加網址的驗證步驟 | PR #216 實作審查第 1 輪 #1：用 PR 網址可以不經確認在別的 repo 留言 | 開發者 |

## 請你決定

無
