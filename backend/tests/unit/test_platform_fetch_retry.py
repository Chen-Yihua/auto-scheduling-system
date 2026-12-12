"""platforms/platform_fetch_retry.py 的抓取重試規則。"""
import httpx
import pytest

from platforms.platform_fetch_retry import InvalidResponseError, NonRetryableError, UpstreamError, fetch_with_retry


@pytest.mark.asyncio
async def test_fetch_with_retry_retries_and_recovers_on_second_attempt():
    """第一次抓失敗、第二次就成功 → 回傳重試後拿到的資料。"""
    call_count = {"n": 0}

    async def fetch():
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise UpstreamError("暫時性失敗")
        return [{"id": 1, "title": "recovered"}]

    items = await fetch_with_retry("u1", fetch, retry_delay_seconds=0)

    assert call_count["n"] == 2
    assert items[0]["title"] == "recovered"


@pytest.mark.asyncio
async def test_fetch_with_retry_raises_last_error_after_max_attempts():
    """max_attempts=3 時剛好嘗試 3 次都失敗，才把最後的例外往外丟——不多試也不少試。"""
    call_count = {"n": 0}

    async def fetch():
        call_count["n"] += 1
        raise UpstreamError(f"失敗 {call_count['n']}")

    with pytest.raises(UpstreamError, match="失敗 3"):
        await fetch_with_retry("u1", fetch, max_attempts=3, retry_delay_seconds=0)

    assert call_count["n"] == 3


@pytest.mark.asyncio
async def test_fetch_with_retry_backs_off_exponentially_between_retries(monkeypatch):
    """重試之間的等待時間要指數成長（1 秒、2 秒、4 秒…），不是每次都等一樣久。"""
    sleep_calls = []

    async def fake_sleep(seconds):
        sleep_calls.append(seconds)

    monkeypatch.setattr("platforms.platform_fetch_retry.asyncio.sleep", fake_sleep)

    async def fetch():
        raise UpstreamError("一直失敗")

    with pytest.raises(UpstreamError):
        await fetch_with_retry("u1", fetch, max_attempts=4, retry_delay_seconds=1.0)

    assert sleep_calls == [1.0, 2.0, 4.0]


@pytest.mark.asyncio
async def test_fetch_with_retry_does_not_retry_non_retryable_error(monkeypatch):
    """NonRetryableError（例如帳密/token 錯誤）不重試、不等待，抓一次失敗就直接放棄。"""
    sleep_calls = []

    async def fake_sleep(seconds):
        sleep_calls.append(seconds)

    monkeypatch.setattr("platforms.platform_fetch_retry.asyncio.sleep", fake_sleep)
    call_count = {"n": 0}

    async def fetch():
        call_count["n"] += 1
        raise NonRetryableError("401 Unauthorized")

    with pytest.raises(NonRetryableError):
        await fetch_with_retry("u1", fetch, max_attempts=5, retry_delay_seconds=1.0)

    assert call_count["n"] == 1
    assert sleep_calls == []


@pytest.mark.asyncio
async def test_fetch_with_retry_retries_when_platform_unreachable():
    """連不上外部平台（httpx 的 TransportError）是暫時性的 → 重試。"""
    call_count = {"n": 0}

    async def fetch():
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise httpx.ConnectError("connection refused")
        return []

    assert await fetch_with_retry("u1", fetch, retry_delay_seconds=0) == []
    assert call_count["n"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [InvalidResponseError("不是 JSON"), KeyError("程式錯誤")], ids=["invalid-response", "program-error"])
async def test_fetch_with_retry_does_not_retry_errors_that_would_fail_again(error):
    """回應無法解析、程式本身的錯誤，重試也一樣 → 只抓一次就往外拋。"""
    call_count = {"n": 0}

    async def fetch():
        call_count["n"] += 1
        raise error

    with pytest.raises(type(error)):
        await fetch_with_retry("u1", fetch, retry_delay_seconds=0)

    assert call_count["n"] == 1


@pytest.mark.asyncio
async def test_fetch_with_retry_waits_at_least_retry_after(monkeypatch):
    """UpstreamError 帶 retry_after（限流）→ 重試前至少等那麼久，不是只等 1 秒。"""
    sleep_calls = []

    async def fake_sleep(seconds):
        sleep_calls.append(seconds)

    monkeypatch.setattr("platforms.platform_fetch_retry.asyncio.sleep", fake_sleep)

    async def fetch():
        raise UpstreamError("限流", error_code="RATE_LIMITED", retry_after=5)

    with pytest.raises(UpstreamError):
        await fetch_with_retry("u1", fetch, retry_delay_seconds=1.0)

    assert sleep_calls == [5]
