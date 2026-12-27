# 0010. 外部平台同步可以呼叫 Google Calendar 服務

- 狀態：已採用
- 日期：2026-12-27

## 背景

外部平台同步（`platforms/linked_account_sync.py`）原本只讀寫 MongoDB 與平台 API，不依賴 `services/`。#242 要求同步時，已排程項目的截止日期在平台上變了、或在平台上已完成，就刪掉它的 Google 日曆事件並清掉事件編號。為了讓清事件編號和寫入平台資料一起成功或一起不寫入，清編號放在同步原本的交易裡；交易裡不能呼叫外部服務（ADR 0008），所以刪 Google 事件要在同步流程裡、交易之前完成。

同步有三個呼叫端：`platforms/router.py`（立即同步）、`routers/scheduled_sync.py`（定時同步）、`crud/linked_account.py`（連結帳號、更新憑證）。其中 `platforms/router.py` 本身就在 `platforms/`。

## 決定

`platforms/` 可以依賴 `services/google/`：`platforms/linked_account_sync.py` 直接呼叫 `services/google/calendar_service.py` 的 `delete_calendar_events`。`platforms/` 只用 `services/google/`，不用其他 services。

`services/` 原本就透過 `PLATFORMS` 註冊表與 `crud/schedulable_items.py` 用到 `platforms/`，所以兩個資料夾之後會互相 import。`platforms/__init__.py` 只載入各平台的 adapter，不載入 `linked_account_sync.py`，所以不會循環 import。

## 放棄的做法

- 由呼叫端把「刪 Google 事件」的函式傳進 `sync_account`：`platforms/router.py` 也是呼叫端，`platforms/` 還是要 import `services/`，只是多一層間接。
- 把同步流程搬到 `services/`：要搬動整個同步與平台資料讀寫，和 #242 無關，改動範圍太大。
- 同步只標記項目，等使用者打開頁面時才刪 Google 事件：使用者不打開頁面時，日曆一直停在舊的時段，鈴鐺也要等到那時才有通知。

## 影響

- `docs/architecture.md` 的後端分層寫上 `platforms/` 會呼叫 `services/google/`。
- `platforms/__init__.py` 之後也不能載入 `linked_account_sync.py`，否則會循環 import。
- 同步會呼叫 Google：Google 刷新 token 時回 `invalid_grant` 會清掉使用者的 Google 連接（`services/google/oauth.py`），背景同步也會觸發。
- Google 失敗不能讓平台同步失敗：刪除失敗只影響那個項目，平台資料照樣寫入。
- 交易可能重跑，所以交易裡不呼叫 Google，刪除在交易前完成（ADR 0008）。
