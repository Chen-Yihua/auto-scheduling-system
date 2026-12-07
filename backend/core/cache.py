import json
import logging
import os
import time
from typing import Any, Optional

import redis.asyncio as redis

logger = logging.getLogger(__name__)

REDIS_URL = os.getenv("REDIS_URL")

# 連線在 app 啟動（main.py 的 lifespan）時才建立；import 時不連線
_redis_client: redis.Redis | None = None

# 沒設定 REDIS_URL 時用記憶體，多個 instance 之間不共用
_memory_store: dict[str, tuple[float, str]] = {}

if not REDIS_URL:
    logger.warning(
        "REDIS_URL 未設定，快取改用記憶體儲存"
        "（多個 Cloud Run instance 各自快取，不是全域共用，僅供本機開發/尚未接 Redis 時使用）"
    )


def open_cache() -> None:
    global _redis_client
    if REDIS_URL and _redis_client is None:
        _redis_client = redis.from_url(REDIS_URL, decode_responses=True)


async def close_cache() -> None:
    global _redis_client
    if _redis_client is not None:
        await _redis_client.aclose()
        _redis_client = None


async def cache_get(key: str) -> Optional[Any]:
    if _redis_client:
        raw = await _redis_client.get(key)
        return json.loads(raw) if raw else None

    entry = _memory_store.get(key)
    if not entry:
        return None
    expire_at, value = entry
    if time.time() > expire_at:
        _memory_store.pop(key, None)
        return None
    return json.loads(value)


async def cache_set(key: str, value: Any, ttl_seconds: int) -> None:
    payload = json.dumps(value, default=str)
    if _redis_client:
        await _redis_client.set(key, payload, ex=ttl_seconds)
        return
    _memory_store[key] = (time.time() + ttl_seconds, payload)


async def cache_delete(key: str) -> None:
    if _redis_client:
        await _redis_client.delete(key)
        return
    _memory_store.pop(key, None)


async def cache_pop(key: str) -> Optional[Any]:
    """讀出值並刪掉；沒有或已過期回 None。讀和刪是同一個不可分割的操作，同一個值只會被一個呼叫者拿到。"""
    if _redis_client:
        # 不用 GETDEL：要 Redis 6.2 以上，交易（MULTI/EXEC）所有版本都能用
        async with _redis_client.pipeline(transaction=True) as pipe:
            pipe.get(key)
            pipe.delete(key)
            raw, _ = await pipe.execute()
        return json.loads(raw) if raw else None

    entry = _memory_store.pop(key, None)
    if not entry:
        return None
    expire_at, value = entry
    if time.time() > expire_at:
        return None
    return json.loads(value)


async def cache_set_if_absent(key: str, value: Any, ttl_seconds: int) -> bool:
    """key 不存在（或已過期）才寫入；回傳有沒有寫入。"""
    payload = json.dumps(value, default=str)
    if _redis_client:
        return bool(await _redis_client.set(key, payload, ex=ttl_seconds, nx=True))

    entry = _memory_store.get(key)
    if entry and time.time() <= entry[0]:
        return False
    _memory_store[key] = (time.time() + ttl_seconds, payload)
    return True


# 比對與刪除要在 Redis 裡一次做完：GET、DEL 分開送時，中間別的請求可能已經拿到鎖
_DELETE_IF_EQUALS_SCRIPT = (
    'if redis.call("get", KEYS[1]) == ARGV[1] then return redis.call("del", KEYS[1]) else return 0 end'
)


async def cache_delete_if_equals(key: str, value: Any) -> bool:
    """快取裡的值等於 value 才刪（過期的當作不存在）；回傳有沒有刪。"""
    payload = json.dumps(value, default=str)
    if _redis_client:
        return bool(await _redis_client.eval(_DELETE_IF_EQUALS_SCRIPT, 1, key, payload))

    entry = _memory_store.get(key)
    if not entry or time.time() > entry[0] or entry[1] != payload:
        return False
    _memory_store.pop(key, None)
    return True


# 讀出、比對欄位、刪除要在 Redis 裡一次做完；GET 與 DEL 分開送時，中間別的請求可能已經拿走或換掉值
# 回傳原本的字串、不解開再編碼：cjson 會把空清單編成 {}
_POP_IF_FIELD_EQUALS_SCRIPT = """
local raw = redis.call("get", KEYS[1])
if not raw then return false end
local ok, data = pcall(cjson.decode, raw)
if ok and type(data) == "table" and data[ARGV[1]] == ARGV[2] then
  redis.call("del", KEYS[1])
  return raw
end
return false
"""


async def cache_pop_if_field_equals(key: str, field: str, value: str) -> Optional[Any]:
    """值是 JSON 物件且 field 欄位等於 value 時，讀出並刪掉；沒有、已過期或欄位不同回 None，且值與有效時間都不變。"""
    if _redis_client:
        raw = await _redis_client.eval(_POP_IF_FIELD_EQUALS_SCRIPT, 1, key, field, value)
        return json.loads(raw) if raw else None

    entry = _memory_store.get(key)
    if not entry:
        return None
    expire_at, raw = entry
    if time.time() > expire_at:
        _memory_store.pop(key, None)
        return None
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get(field) != value:
        return None
    _memory_store.pop(key, None)
    return data
