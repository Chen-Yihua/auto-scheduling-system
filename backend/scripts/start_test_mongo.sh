#!/usr/bin/env bash
# 啟動後端測試用的 MongoDB（單節點 replica set：交易需要），本機與 CI 共用；已經在跑就沿用。
# 只綁 127.0.0.1:27019，和 e2e 測試的 27018、本機開發常用的 27017 錯開。
set -euo pipefail

NAME=auto-scheduling-test-mongo
PORT=27019

if [ -z "$(docker ps -q -f "name=^${NAME}$")" ]; then
  if [ -n "$(docker ps -aq -f "name=^${NAME}$")" ]; then
    docker start "$NAME" > /dev/null
  else
    # --log-driver none：CI log 是公開的，不印出 MongoDB 的 log
    docker run -d --name "$NAME" --log-driver none -p "127.0.0.1:${PORT}:27017" mongo:7 --replSet rs0 > /dev/null
  fi
fi

timeout 60 bash -c "until docker exec $NAME mongosh --quiet --eval 'db.runCommand({ping: 1})' > /dev/null 2>&1; do sleep 1; done"
# 第一次啟動時才 initiate；容器內的 host 用 localhost:27017，測試用 directConnection 連，不需要從外面解析這個名稱
docker exec "$NAME" mongosh --quiet --eval \
  'try { rs.status() } catch (e) { rs.initiate({_id: "rs0", members: [{_id: 0, host: "localhost:27017"}]}) }' > /dev/null
timeout 60 bash -c "until docker exec $NAME mongosh --quiet --eval 'db.hello().isWritablePrimary' 2>/dev/null | grep -q true; do sleep 1; done"
echo "測試用的 MongoDB 已啟動：mongodb://127.0.0.1:${PORT}/?directConnection=true"
