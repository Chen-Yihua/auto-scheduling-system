# 0007. 排程的鎖存在快取，後端只跑一個 instance

- 狀態：已採用
- 日期：2026-12-07

## 背景

同一個使用者的「產生排程建議」與「確認排程」同時進行時，會讀到寫到一半的 Google 日曆與任務資料：確認還在逐筆建立 Google 事件時，另一個分頁產生的建議會把同一個任務、或已被占用的時段再排一次（#221）。

要讓同一個使用者同一時間只有一個產生建議或確認在進行，需要一把跨請求的鎖。正式環境的後端在 Cloud Run 上，沒有設定 `REDIS_URL`，快取存在每個 instance（Cloud Run 上跑後端的一份程式）自己的記憶體裡，instance 之間不共用。

## 決定

- 鎖存在 `core/cache.py` 的快取裡：有設 `REDIS_URL` 時在 Redis，沒設時在記憶體。
- 後端在 Cloud Run 最多只跑一個 instance（`.github/workflows/deploy.yml` 的 `--max-instances=1`），記憶體裡的鎖才對所有請求有效。
- 拿不到鎖時回 409 `REQUEST_IN_PROGRESS`。這擴大了 [ADR 0005](0005-merge-api-error-codes.md) 對它的定義：除了「同一個請求還在處理中」，也用在「同一個使用者的產生建議或確認正在進行」。前端的處理方式相同（顯示說明、讓使用者稍後再試），所以不另外新增 `error_code`。

## 放棄的做法

- **鎖存在 MongoDB**：跨 instance 有效，不用新服務。但要新增 collection，並自己處理過期清除（TTL 索引最慢約 60 秒才刪），只為一把鎖不划算。
- **現在就加 Redis**：跨 instance 有效。但要新增付費服務；目前流量一個 instance 就夠，排程建議的快照與限流也還在用記憶體。
- **開 Cloud Run 的 session affinity（盡量把同一個使用者送到同一個 instance）**：Cloud Run 只盡量做到，不保證，鎖仍可能失效。

## 影響

- 要把 `--max-instances` 調高前，先設定 `REDIS_URL`：否則鎖、排程建議的快照、限流計數都只在各自的 instance 有效。
- 只跑一個 instance 時鎖也可能失效：請求跑超過鎖的有效時間（300 秒），或部署切換版本時新舊版本短暫同時接請求。
- 鎖失效時（例如 instance 數被調高），寫回事件編號的條件寫入仍會擋下同一個任務的第二個事件，但兩個不同的任務仍可能排進同一個時段。
