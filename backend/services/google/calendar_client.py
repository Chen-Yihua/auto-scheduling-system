import asyncio
import random
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from core.datetimes import to_utc_datetime
from core.upstream_errors import MAX_RATE_LIMIT_WAIT_SECONDS, retry_after_seconds
from services.google import api_urls
from services.google.api_errors import is_short_rate_limit
import httpx

# httpx 預設 5 秒（含 DNS 查詢），DNS 偶爾較慢時第一次呼叫會逾時，所以放寬
GOOGLE_HTTP_TIMEOUT = httpx.Timeout(15.0)

MAX_ATTEMPTS = 3


class RetryBudget:
    """
    同一個請求裡逐筆呼叫 Google 時共用：有一筆試滿 MAX_ATTEMPTS 次仍失敗，代表 Google 正在故障，之後每筆只送一次。
    不共用的話，每筆都各自重試，整個請求可能超過 Cloud Run 的請求上限。
    """

    def __init__(self) -> None:
        self.exhausted = False


def retry_delay_seconds(attempt: int) -> float:
    """第 attempt 次（從 0 起算）失敗後等幾秒：1、2 秒再加 0～1 秒隨機，避免多個請求同時重試。"""
    return 2**attempt + random.random()


def _wait_before_retry(res: httpx.Response, attempt: int) -> float | None:
    """這個回應要等幾秒再重試；不重試回 None。限流照 Retry-After，沒給時照 Google 建議指數退避，要等太久就不重試。"""
    if res.status_code >= 500:
        return retry_delay_seconds(attempt)
    if not is_short_rate_limit(res):
        return None
    wait = retry_after_seconds(res.headers)
    if wait is None:
        return retry_delay_seconds(attempt)
    return wait if wait <= MAX_RATE_LIMIT_WAIT_SECONDS else None


def _exhaust(budget: RetryBudget | None) -> None:
    if budget is not None:
        budget.exhausted = True


async def _sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


async def _send(
    method: str, url: str, access_token: str, *, json: Any = None, budget: RetryBudget | None = None
) -> tuple[httpx.Response, bool]:
    """
    送出請求，Google 回 5xx、限流或連不上時延後重試，最多 MAX_ATTEMPTS 次（等多久見 _wait_before_retry）。
    逾時不重試：一次最多等 15 秒，重試會讓使用者等太久，讀取的請求由前端重送。
    回傳最後一次的回應，以及這個回應是不是重試後拿到的。
    """
    headers = {"Authorization": f"Bearer {access_token}"}
    attempts = 1 if budget is not None and budget.exhausted else MAX_ATTEMPTS
    async with httpx.AsyncClient(timeout=GOOGLE_HTTP_TIMEOUT) as client:
        for attempt in range(attempts):
            last_attempt = attempt == attempts - 1
            try:
                res = await client.request(method, url, headers=headers, json=json)
            except httpx.TimeoutException:
                raise
            except httpx.TransportError:
                if last_attempt:
                    _exhaust(budget)
                    raise
                wait = retry_delay_seconds(attempt)
            else:
                wait = _wait_before_retry(res, attempt)
                if wait is None:
                    return res, attempt > 0
                if last_attempt:
                    _exhaust(budget)
                    return res, attempt > 0
            await _sleep(wait)
    raise AssertionError("unreachable")


async def fetch_google_calendar_list(access_token: str) -> list:
    res, _ = await _send("GET", api_urls.calendar_list_url(), access_token)
    res.raise_for_status()
    return res.json().get("items", [])

async def fetch_freebusy(access_token: str, calendar_id: str) -> dict:
    """取得該行事曆未來 7 天的忙碌時段。"""
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    next_week = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat().replace("+00:00", "Z")
    body = {
        "timeMin": now,
        "timeMax": next_week,
        "timeZone": "UTC",
        "items": [{"id": calendar_id}]
    }
    res, _ = await _send("POST", api_urls.freebusy_url(), access_token, json=body)
    res.raise_for_status()
    return res.json()


async def create_calendar_event(
    access_token: str, calendar_id: str, summary: str, start: str, end: str, *, budget: RetryBudget | None = None
) -> dict:
    """
    在指定行事曆建立事件。start/end 是 ISO 8601 UTC 字串，例如 "2026-09-10T09:00:00Z"。

    事件 id 由這裡產生：前一次其實已建立、只是回應失敗時，重試會收到 409（id 已存在），當作建立成功，不會多建一個。
    """
    # uuid4 的 hex 只有 0-9、a-f，符合 Google 對事件 id 的字元（base32hex）與長度限制
    event_id = uuid.uuid4().hex
    body = {
        "id": event_id,
        "summary": summary,
        "start": {"dateTime": start},
        "end": {"dateTime": end},
    }
    res, retried = await _send("POST", api_urls.events_url(calendar_id), access_token, json=body, budget=budget)
    if retried and res.status_code == 409:
        return {"id": event_id}
    res.raise_for_status()
    return res.json()


async def get_calendar_event(access_token: str, calendar_id: str, event_id: str) -> dict:
    res, _ = await _send("GET", api_urls.event_url(calendar_id, event_id), access_token)
    res.raise_for_status()
    return res.json()


async def patch_calendar_event_summary(
    access_token: str, calendar_id: str, event_id: str, summary: str, *, budget: RetryBudget | None = None
) -> None:
    """只更新事件的標題，時段與其他欄位不變。重試規則同其他呼叫。"""
    res, _ = await _send(
        "PATCH", api_urls.event_url(calendar_id, event_id), access_token, json={"summary": summary}, budget=budget
    )
    res.raise_for_status()


async def delete_calendar_event(
    access_token: str, calendar_id: str, event_id: str, *, budget: RetryBudget | None = None
) -> None:
    """前一次其實已刪除、只是回應失敗時，重試會收到 404 / 410，由呼叫端當作已刪除。"""
    res, _ = await _send("DELETE", api_urls.event_url(calendar_id, event_id), access_token, budget=budget)
    res.raise_for_status()


def compute_free_times(busy: list[dict], window_start: str, window_end: str) -> list[dict]:
    """從時間窗扣掉 busy 時段，回傳空檔 [{"start", "end"}]。時間都是 ISO UTC 字串。"""

    start = to_utc_datetime(window_start)
    end   = to_utc_datetime(window_end)
    if start is None or end is None:
        raise ValueError("required time field cannot be empty")

    intervals = []
    for item in busy:
        busy_start = to_utc_datetime(item["start"])
        busy_end = to_utc_datetime(item["end"])
        if busy_start is None or busy_end is None:
            raise ValueError("required time field cannot be empty")
        intervals.append((busy_start, busy_end))
    intervals.sort(key=lambda x: x[0])

    free = []
    cursor = start

    for b_start, b_end in intervals:
        if cursor < b_start:
            free.append((cursor, b_start))
        cursor = max(cursor, b_end)
    if cursor < end:
        free.append((cursor, end))

    return [
        { "start": s.isoformat().replace("+00:00", "Z"),
          "end":   e.isoformat().replace("+00:00", "Z") }
        for s, e in free
    ]
