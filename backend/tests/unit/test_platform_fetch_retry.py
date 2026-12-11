"""platforms/platform_fetch_retry.py 的抓取重試規則。"""
import pytest

from platforms.platform_fetch_retry import NonRetryableError, fetch_with_retry


@pytest.mark.asyncio
async def test_fetch_with_retry_retries_and_recovers_on_second_attempt():
    """第一次抓失敗、第二次就成功 → 回傳重試後拿到的資料。"""
    call_count = {"n": 0}

    async def fetch():
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise Exception("暫時性失敗")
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
        raise Exception(f"失敗 {call_count['n']}")

    with pytest.raises(Exception, match="失敗 3"):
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
        raise Exception("一直失敗")

    with pytest.raises(Exception):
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
