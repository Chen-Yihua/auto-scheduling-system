import pytest

from core import cache


@pytest.mark.asyncio
async def test_cache_get_returns_none_when_missing():
    """沒存過的 key → 回傳 None，不是丟例外。"""
    result = await cache.cache_get("does-not-exist")
    assert result is None


@pytest.mark.asyncio
async def test_cache_set_then_get_returns_same_value():
    """存進去的值（含巢狀的 dict 和 list）取出來要跟原本一樣。"""
    await cache.cache_set("key1", {"a": 1, "b": [1, 2, 3]}, ttl_seconds=60)
    result = await cache.cache_get("key1")

    assert result == {"a": 1, "b": [1, 2, 3]}


@pytest.mark.asyncio
async def test_cache_expires_after_ttl(monkeypatch):
    """超過 TTL 的快取要失效：30 秒時還在、61 秒時回傳 None。"""
    fake_now = {"t": 1000.0}
    monkeypatch.setattr(cache.time, "time", lambda: fake_now["t"])

    await cache.cache_set("key1", "value", ttl_seconds=60)

    fake_now["t"] += 30
    assert await cache.cache_get("key1") == "value"  # 還沒過期

    fake_now["t"] += 31  # 總共過了 61 秒
    assert await cache.cache_get("key1") is None  # 過期了，該回傳 None


@pytest.mark.asyncio
async def test_cache_get_uses_redis_when_configured(monkeypatch):
    """有設定 Redis 時，cache_get 要從 Redis 讀取，而不是記憶體。"""
    # 測試環境沒設 REDIS_URL、平常走記憶體，這裡換上假的 Redis client 才測得到 Redis 這條路
    class FakeRedis:
        async def get(self, key):
            return '{"a": 1}'

    monkeypatch.setattr(cache, "_redis_client", FakeRedis())

    result = await cache.cache_get("key1")

    assert result == {"a": 1}


@pytest.mark.asyncio
async def test_cache_get_returns_none_when_redis_has_no_value(monkeypatch):
    """Redis 裡沒有這個 key → 回傳 None。"""
    class FakeRedis:
        async def get(self, key):
            return None

    monkeypatch.setattr(cache, "_redis_client", FakeRedis())

    result = await cache.cache_get("key1")

    assert result is None


@pytest.mark.asyncio
async def test_cache_set_uses_redis_when_configured(monkeypatch):
    """有設定 Redis 時，cache_set 要把值（轉成 JSON）連同 TTL 一起寫進 Redis。"""
    captured = {}

    class FakeRedis:
        async def set(self, key, value, ex=None):
            captured["key"] = key
            captured["value"] = value
            captured["ex"] = ex

    monkeypatch.setattr(cache, "_redis_client", FakeRedis())

    await cache.cache_set("key1", {"a": 1}, ttl_seconds=60)

    import json
    assert captured["key"] == "key1"
    assert captured["ex"] == 60
    assert json.loads(captured["value"]) == {"a": 1}


@pytest.mark.asyncio
async def test_expired_entry_is_removed_from_memory_store(monkeypatch):
    """記憶體快取裡過期的項目，被讀到時要順便刪掉，不能一直佔著記憶體。"""
    fake_now = {"t": 1000.0}
    monkeypatch.setattr(cache.time, "time", lambda: fake_now["t"])

    await cache.cache_set("key1", "value", ttl_seconds=10)
    fake_now["t"] += 11
    await cache.cache_get("key1")

    assert "key1" not in cache._memory_store


@pytest.mark.asyncio
async def test_issue_218_confirm_race_ac4_cache_pop_returns_value_once_in_memory():
    """issue-218-confirm-race AC4：沒設 Redis，cache_pop 拿走值後，快取裡不再有，再拿一次得到 None。"""
    await cache.cache_set("key1", {"a": 1}, ttl_seconds=60)

    assert await cache.cache_pop("key1") == {"a": 1}
    assert await cache.cache_pop("key1") is None
    assert await cache.cache_get("key1") is None


@pytest.mark.asyncio
async def test_issue_218_confirm_race_ac5_cache_pop_uses_one_redis_transaction(monkeypatch):
    """issue-218-confirm-race AC5：有設 Redis 時，用同一個交易送出 GET 與 DEL，回傳 GET 的內容。"""
    sent = {}

    class FakePipeline:
        def __init__(self):
            sent["commands"] = []

        def get(self, key):
            sent["commands"].append(("get", key))
            return self

        def delete(self, key):
            sent["commands"].append(("delete", key))
            return self

        async def execute(self):
            return ['{"a": 1}', 1]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakeRedis:
        def pipeline(self, transaction=True):
            sent["transaction"] = transaction
            return FakePipeline()

    monkeypatch.setattr(cache, "_redis_client", FakeRedis())

    assert await cache.cache_pop("key1") == {"a": 1}
    assert sent["transaction"] is True
    assert sent["commands"] == [("get", "key1"), ("delete", "key1")]


@pytest.mark.asyncio
async def test_issue_218_confirm_race_ac6_cache_pop_returns_none_when_missing_or_expired(monkeypatch):
    """issue-218-confirm-race AC6：記憶體快取過期、Redis 沒有值時，cache_pop 都回 None。"""
    fake_now = {"t": 1000.0}
    monkeypatch.setattr(cache.time, "time", lambda: fake_now["t"])
    await cache.cache_set("key1", "value", ttl_seconds=60)
    fake_now["t"] += 61
    assert await cache.cache_pop("key1") is None

    class FakePipeline:
        def get(self, key):
            return self

        def delete(self, key):
            return self

        async def execute(self):
            return [None, 0]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakeRedis:
        def pipeline(self, transaction=True):
            return FakePipeline()

    monkeypatch.setattr(cache, "_redis_client", FakeRedis())
    assert await cache.cache_pop("key1") is None


@pytest.mark.asyncio
async def test_issue_218_confirm_race_ac10_cache_set_if_absent_in_memory(monkeypatch):
    """issue-218-confirm-race AC10：記憶體版本已有值時不覆寫，沒有或已過期時寫入。"""
    fake_now = {"t": 1000.0}
    monkeypatch.setattr(cache.time, "time", lambda: fake_now["t"])

    assert await cache.cache_set_if_absent("key1", "old", ttl_seconds=60) is True
    assert await cache.cache_set_if_absent("key1", "new", ttl_seconds=60) is False
    assert await cache.cache_get("key1") == "old"

    fake_now["t"] += 61
    assert await cache.cache_set_if_absent("key1", "new", ttl_seconds=60) is True
    assert await cache.cache_get("key1") == "new"


@pytest.mark.asyncio
async def test_issue_218_confirm_race_ac10_cache_set_if_absent_uses_set_nx_with_ttl(monkeypatch):
    """issue-218-confirm-race AC10：有設 Redis 時，用 SET NX 並帶有效時間。"""
    captured = {}

    class FakeRedis:
        async def set(self, key, value, ex=None, nx=False):
            captured.update(key=key, value=value, ex=ex, nx=nx)
            return True

    monkeypatch.setattr(cache, "_redis_client", FakeRedis())

    await cache.cache_set_if_absent("key1", {"a": 1}, ttl_seconds=1800)

    assert captured == {"key": "key1", "value": '{"a": 1}', "ex": 1800, "nx": True}


@pytest.mark.asyncio
async def test_issue_221_overlap_confirm_ac9_delete_if_equals_keeps_a_lock_taken_by_someone_else(monkeypatch):
    """issue-221-overlap-confirm AC9：沒設 Redis，自己的鎖過期、被另一個值拿走後，用自己的值釋放，另一個值的鎖還在。"""
    fake_now = {"t": 1000.0}
    monkeypatch.setattr(cache.time, "time", lambda: fake_now["t"])

    assert await cache.cache_set_if_absent("lock", "v1", ttl_seconds=60) is True
    fake_now["t"] += 61
    assert await cache.cache_set_if_absent("lock", "v2", ttl_seconds=60) is True

    assert await cache.cache_delete_if_equals("lock", "v1") is False
    assert await cache.cache_get("lock") == "v2"
    assert await cache.cache_delete_if_equals("lock", "v2") is True
    assert await cache.cache_get("lock") is None


@pytest.mark.asyncio
async def test_issue_221_overlap_confirm_ac9_delete_if_equals_does_not_delete_expired_entry(monkeypatch):
    """issue-221-overlap-confirm AC9：值相同但已過期的鎖，視為不存在，回 False。"""
    fake_now = {"t": 1000.0}
    monkeypatch.setattr(cache.time, "time", lambda: fake_now["t"])

    await cache.cache_set_if_absent("lock", "v1", ttl_seconds=60)
    fake_now["t"] += 61

    assert await cache.cache_delete_if_equals("lock", "v1") is False


@pytest.mark.asyncio
@pytest.mark.parametrize("script_result, expected", [(0, False), (1, True)])
async def test_issue_221_overlap_confirm_ac10_delete_if_equals_compares_and_deletes_in_one_lua_script(monkeypatch, script_result, expected):
    """issue-221-overlap-confirm AC10：有設 Redis 時，用一個 Lua script 比對值並刪除；script 回 0 不刪、回 1 有刪。"""
    captured = {}

    class FakeRedis:
        async def eval(self, script, numkeys, *keys_and_args):
            captured.update(script=script, numkeys=numkeys, keys_and_args=keys_and_args)
            return script_result

    monkeypatch.setattr(cache, "_redis_client", FakeRedis())

    assert await cache.cache_delete_if_equals("lock", "token-1") is expected
    assert 'redis.call("get", KEYS[1]) == ARGV[1]' in captured["script"]
    assert 'redis.call("del", KEYS[1])' in captured["script"]
    assert captured["numkeys"] == 1
    assert captured["keys_and_args"] == ("lock", '"token-1"')


@pytest.mark.asyncio
async def test_issue_223_tab_suggestion_ac8_pop_if_field_equals_takes_the_value_in_memory():
    """issue-223-tab-suggestion AC8：沒設 Redis，欄位相同時拿到值（空清單保持原樣），之後快取裡沒有這份值。"""
    await cache.cache_set("key1", {"suggestion_id": "s1", "scheduled": []}, ttl_seconds=60)

    assert await cache.cache_pop_if_field_equals("key1", "suggestion_id", "s1") == {"suggestion_id": "s1", "scheduled": []}
    assert await cache.cache_get("key1") is None
    assert await cache.cache_pop_if_field_equals("key1", "suggestion_id", "s1") is None


@pytest.mark.asyncio
async def test_issue_223_tab_suggestion_ac8_pop_if_field_equals_compares_and_deletes_in_one_redis_script(monkeypatch):
    """issue-223-tab-suggestion AC8：有設 Redis 時，比對與刪除在同一次 script 呼叫裡，不另外送其他指令；回傳 script 回的原本字串解開後的值。"""
    calls = []

    class FakeRedis:
        # 只有 eval：呼叫其他方法會 AttributeError
        async def eval(self, script, numkeys, *args):
            calls.append((script, numkeys, args))
            return '{"suggestion_id": "s1", "scheduled": []}'

    monkeypatch.setattr(cache, "_redis_client", FakeRedis())

    assert await cache.cache_pop_if_field_equals("key1", "suggestion_id", "s1") == {"suggestion_id": "s1", "scheduled": []}
    assert len(calls) == 1
    script, numkeys, args = calls[0]
    assert numkeys == 1
    assert args == ("key1", "suggestion_id", "s1")
    assert 'redis.call("get"' in script and 'redis.call("del"' in script


@pytest.mark.asyncio
async def test_issue_223_tab_suggestion_ac9_pop_if_field_equals_leaves_the_value_when_it_does_not_match_in_memory(monkeypatch):
    """issue-223-tab-suggestion AC9：沒設 Redis，編號不同、沒有值、已過期都拿不到；編號不同時值與有效時間都不變。"""
    fake_now = {"t": 1000.0}
    monkeypatch.setattr(cache.time, "time", lambda: fake_now["t"])
    await cache.cache_set("key1", {"suggestion_id": "s1", "scheduled": []}, ttl_seconds=60)
    before = cache._memory_store["key1"]

    assert await cache.cache_pop_if_field_equals("key1", "suggestion_id", "other") is None
    assert cache._memory_store["key1"] == before
    assert await cache.cache_pop_if_field_equals("missing", "suggestion_id", "s1") is None

    fake_now["t"] += 61
    assert await cache.cache_pop_if_field_equals("key1", "suggestion_id", "s1") is None


@pytest.mark.asyncio
async def test_issue_223_tab_suggestion_ac9_pop_if_field_equals_returns_none_when_redis_script_returns_nothing(monkeypatch):
    """issue-223-tab-suggestion AC9：有設 Redis 時，script 回傳沒有值（編號不同、沒有或已過期），回 None。"""
    class FakeRedis:
        async def eval(self, script, numkeys, *args):
            return None

    monkeypatch.setattr(cache, "_redis_client", FakeRedis())

    assert await cache.cache_pop_if_field_equals("key1", "suggestion_id", "s1") is None
