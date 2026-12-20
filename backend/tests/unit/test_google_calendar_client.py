"""services/google/calendar_client.py 送給 Google 的請求與回應處理，不實際連線。"""
import json

import pytest
import httpx

import services.google.calendar_client as gcal
from tests.http_mock import mock_http


# ---------- fetch_google_calendar_list ----------

@pytest.mark.asyncio
async def test_fetch_google_calendar_list_returns_items_with_bearer_auth(monkeypatch):
    """取得行事曆清單：帶 Bearer token 呼叫 calendarList，回傳 items。"""
    captured = {}

    def handler(request):
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"items": [{"id": "cal1"}]})

    mock_http(monkeypatch, handler)

    result = await gcal.fetch_google_calendar_list("my-token")

    assert result == [{"id": "cal1"}]
    assert captured["auth"] == "Bearer my-token"
    assert "calendarList" in captured["url"]


@pytest.mark.asyncio
async def test_fetch_google_calendar_list_returns_empty_list_when_no_items_key(monkeypatch):
    """Google 回應沒有 items 欄位 → 回傳空清單，不是 KeyError。"""
    mock_http(monkeypatch, lambda request: httpx.Response(200, json={}))

    result = await gcal.fetch_google_calendar_list("token")

    assert result == []


@pytest.mark.asyncio
async def test_fetch_google_calendar_list_raises_http_status_error_on_failure(monkeypatch):
    """Google 回 401（授權失效）→ 丟出帶狀態碼的錯誤，呼叫端才能判斷要不要 refresh token。"""
    mock_http(monkeypatch, lambda request: httpx.Response(401, json={"error": "invalid_token"}))

    with pytest.raises(httpx.HTTPStatusError):
        await gcal.fetch_google_calendar_list("bad-token")


# ---------- fetch_freebusy ----------

@pytest.mark.asyncio
async def test_fetch_freebusy_returns_json_body(monkeypatch):
    """查詢忙碌時段：請求內容要帶指定的行事曆 ID，並回傳 Google 的 JSON。"""
    captured = {}

    def handler(request):
        captured["body"] = request.content
        return httpx.Response(200, json={"calendars": {"cal1": {"busy": []}}})

    mock_http(monkeypatch, handler)

    result = await gcal.fetch_freebusy("token", "cal1")

    assert result == {"calendars": {"cal1": {"busy": []}}}
    assert b"cal1" in captured["body"]


@pytest.mark.asyncio
async def test_fetch_freebusy_raises_http_status_error_on_failure(monkeypatch):
    """Google 回 500 → 丟出錯誤，不能回傳空結果假裝成功。"""
    mock_http(monkeypatch, lambda request: httpx.Response(500))

    with pytest.raises(httpx.HTTPStatusError):
        await gcal.fetch_freebusy("token", "cal1")


# ---------- create_calendar_event ----------

@pytest.mark.asyncio
async def test_create_calendar_event_posts_summary_and_start_end_with_bearer_auth(monkeypatch):
    """建立事件：呼叫 events 端點，body 帶 summary/start/end，回傳建立的事件。"""
    captured = {}

    def handler(request):
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = request.content
        return httpx.Response(200, json={"id": "event-abc", "summary": "寫報告"})

    mock_http(monkeypatch, handler)

    result = await gcal.create_calendar_event(
        "my-token", "primary-cal-id", "寫報告", "2026-09-10T09:00:00Z", "2026-09-10T10:00:00Z"
    )

    assert result == {"id": "event-abc", "summary": "寫報告"}
    assert captured["auth"] == "Bearer my-token"
    assert "primary-cal-id" in captured["url"]
    assert b"2026-09-10T09:00:00Z" in captured["body"]
    assert b"2026-09-10T10:00:00Z" in captured["body"]


@pytest.mark.asyncio
async def test_create_calendar_event_raises_http_status_error_on_failure(monkeypatch):
    """Google 回 400（例如時間格式不對）→ 丟出錯誤，不能假裝建立成功。"""
    mock_http(monkeypatch, lambda request: httpx.Response(400, json={"error": "invalid time"}))

    with pytest.raises(httpx.HTTPStatusError):
        await gcal.create_calendar_event("token", "cal1", "任務", "2026-09-10T09:00:00Z", "2026-09-10T10:00:00Z")


# ---------- compute_free_times ----------

def test_compute_free_times_no_busy_returns_whole_window():
    """完全沒有忙碌時段 → 整段時間都是空檔。"""
    result = gcal.compute_free_times([], "2026-09-10T00:00:00Z", "2026-09-10T08:00:00Z")

    assert result == [{"start": "2026-09-10T00:00:00Z", "end": "2026-09-10T08:00:00Z"}]


def test_compute_free_times_single_busy_block_splits_window():
    """中間有一段忙碌時段 → 空檔被切成前後兩段。"""
    busy = [{"start": "2026-09-10T02:00:00Z", "end": "2026-09-10T03:00:00Z"}]

    result = gcal.compute_free_times(busy, "2026-09-10T00:00:00Z", "2026-09-10T08:00:00Z")

    assert result == [
        {"start": "2026-09-10T00:00:00Z", "end": "2026-09-10T02:00:00Z"},
        {"start": "2026-09-10T03:00:00Z", "end": "2026-09-10T08:00:00Z"},
    ]


def test_compute_free_times_busy_covering_entire_window_returns_no_free_slots():
    """忙碌時段涵蓋整個時間窗 → 沒有任何空檔。"""
    busy = [{"start": "2026-09-10T00:00:00Z", "end": "2026-09-10T08:00:00Z"}]

    result = gcal.compute_free_times(busy, "2026-09-10T00:00:00Z", "2026-09-10T08:00:00Z")

    assert result == []


def test_compute_free_times_overlapping_busy_blocks_are_merged():
    """兩個重疊的忙碌時段（02:00-04:00 和 03:00-05:00）要當成一個連續時段處理，不能因為重疊產生時間倒著走的假空檔。"""
    busy = [
        {"start": "2026-09-10T02:00:00Z", "end": "2026-09-10T04:00:00Z"},
        {"start": "2026-09-10T03:00:00Z", "end": "2026-09-10T05:00:00Z"},
    ]

    result = gcal.compute_free_times(busy, "2026-09-10T00:00:00Z", "2026-09-10T08:00:00Z")

    assert result == [
        {"start": "2026-09-10T00:00:00Z", "end": "2026-09-10T02:00:00Z"},
        {"start": "2026-09-10T05:00:00Z", "end": "2026-09-10T08:00:00Z"},
    ]


def test_compute_free_times_unsorted_busy_blocks_are_handled():
    """忙碌時段沒照時間排序也要能正確算出空檔。"""
    busy = [
        {"start": "2026-09-10T05:00:00Z", "end": "2026-09-10T06:00:00Z"},
        {"start": "2026-09-10T02:00:00Z", "end": "2026-09-10T03:00:00Z"},
    ]

    result = gcal.compute_free_times(busy, "2026-09-10T00:00:00Z", "2026-09-10T08:00:00Z")

    assert result == [
        {"start": "2026-09-10T00:00:00Z", "end": "2026-09-10T02:00:00Z"},
        {"start": "2026-09-10T03:00:00Z", "end": "2026-09-10T05:00:00Z"},
        {"start": "2026-09-10T06:00:00Z", "end": "2026-09-10T08:00:00Z"},
    ]


@pytest.mark.parametrize(
    ("busy", "window_start", "window_end"),
    [
        ([], "", "2026-09-10T08:00:00Z"),
        ([], "2026-09-10T00:00:00Z", ""),
        ([{"start": "", "end": "2026-09-10T03:00:00Z"}], "2026-09-10T00:00:00Z", "2026-09-10T08:00:00Z"),
        ([{"start": "2026-09-10T02:00:00Z", "end": ""}], "2026-09-10T00:00:00Z", "2026-09-10T08:00:00Z"),
    ],
)
def test_compute_free_times_rejects_empty_required_time_fields(busy, window_start, window_end):
    """AC4：視窗或 busy 時段的必要時間欄位是空字串時立即丟 ValueError，避免後續比較產生間接錯誤。"""
    with pytest.raises(ValueError, match="required time field"):
        gcal.compute_free_times(busy, window_start, window_end)


# ---------- 重試 ----------

def _sequence(*outcomes):
    """依序回傳 outcomes，給 mock_http 用。"""
    remaining = list(outcomes)
    return lambda request: remaining.pop(0)


def _rate_limit(reason):
    return httpx.Response(403, json={"error": {"errors": [{"reason": reason}]}})


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    httpx.Response(503),
    httpx.Response(429),
    _rate_limit("rateLimitExceeded"),
    httpx.ConnectError("connection refused"),
], ids=["5xx", "429", "403-rateLimitExceeded", "connect-error"])
async def test_google_request_retries_transient_errors(monkeypatch, failure):
    """Google 回 5xx、限流或連不上 → 延後重試，重試成功就回傳結果。"""
    requests = mock_http(monkeypatch, _sequence(failure, httpx.Response(200, json={"items": [{"id": "cal1"}]})))

    assert await gcal.fetch_google_calendar_list("token") == [{"id": "cal1"}]
    assert len(requests) == 2


@pytest.mark.asyncio
async def test_google_request_gives_up_after_max_attempts(monkeypatch):
    """一直 5xx → 送滿 MAX_ATTEMPTS 次後丟出最後一次的錯誤。"""
    requests = mock_http(monkeypatch, httpx.Response(503))

    with pytest.raises(httpx.HTTPStatusError):
        await gcal.fetch_google_calendar_list("token")

    assert len(requests) == gcal.MAX_ATTEMPTS


@pytest.mark.asyncio
@pytest.mark.parametrize("failure, raised", [
    (_rate_limit("quotaExceeded"), httpx.HTTPStatusError),
    (httpx.Response(429, headers={"Retry-After": "11"}), httpx.HTTPStatusError),
    (httpx.Response(404), httpx.HTTPStatusError),
    (httpx.ReadTimeout("timed out"), httpx.ReadTimeout),
], ids=["403-quotaExceeded", "429-wait-too-long", "404", "timeout"])
async def test_google_request_does_not_retry_other_errors(monkeypatch, failure, raised):
    """用量上限、要等超過 10 秒的限流、其他 4xx 重試也沒用；逾時已經等了 15 秒，不再讓使用者多等 → 只送一次。"""
    requests = mock_http(monkeypatch, failure)

    with pytest.raises(raised):
        await gcal.fetch_google_calendar_list("token")

    assert len(requests) == 1


@pytest.mark.asyncio
async def test_google_rate_limit_waits_for_retry_after(monkeypatch):
    """限流帶 Retry-After（10 秒內）→ 等那麼久才重送。"""
    waits = []

    async def record_wait(seconds):
        waits.append(seconds)

    monkeypatch.setattr(gcal, "_sleep", record_wait)
    mock_http(monkeypatch, _sequence(httpx.Response(429, headers={"Retry-After": "7"}), httpx.Response(200, json={"items": []})))

    await gcal.fetch_google_calendar_list("token")

    assert waits == [7]


def test_retry_delay_grows_exponentially_with_jitter():
    """重試前等 1、2 秒再加 0～1 秒隨機。"""
    first, second = gcal.retry_delay_seconds(0), gcal.retry_delay_seconds(1)

    assert 1 <= first < 2
    assert 2 <= second < 3


@pytest.mark.asyncio
async def test_create_calendar_event_retry_conflict_means_first_attempt_created_it(monkeypatch):
    """第一次其實建好了、只是回 5xx，重試收到 409（id 已存在）→ 當作建立成功，兩次送的是同一個事件 id，不會多建一個。"""
    requests = mock_http(monkeypatch, _sequence(httpx.Response(503), httpx.Response(409)))

    event = await gcal.create_calendar_event("token", "primary", "寫報告", "2026-09-10T09:00:00Z", "2026-09-10T10:00:00Z")

    sent_ids = [json.loads(r.content)["id"] for r in requests]
    assert sent_ids[0] == sent_ids[1]
    assert event == {"id": sent_ids[0]}


@pytest.mark.asyncio
async def test_create_calendar_event_conflict_on_first_attempt_is_an_error(monkeypatch):
    """第一次就回 409 不是重試造成的 → 照常丟出錯誤。"""
    mock_http(monkeypatch, httpx.Response(409))

    with pytest.raises(httpx.HTTPStatusError):
        await gcal.create_calendar_event("token", "primary", "寫報告", "2026-09-10T09:00:00Z", "2026-09-10T10:00:00Z")


@pytest.mark.asyncio
async def test_retry_budget_stops_retrying_after_one_call_exhausts_it(monkeypatch):
    """同一個請求逐筆建立事件：第一筆試滿 3 次仍 5xx 後，第二筆只送一次，整個請求才不會等太久。"""
    requests = mock_http(monkeypatch, httpx.Response(503))
    budget = gcal.RetryBudget()

    for _ in range(2):
        with pytest.raises(httpx.HTTPStatusError):
            await gcal.create_calendar_event("token", "primary", "寫報告", "2026-09-10T09:00:00Z", "2026-09-10T10:00:00Z", budget=budget)

    assert len(requests) == gcal.MAX_ATTEMPTS + 1
