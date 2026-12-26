"""可能呼叫 Google 的 8 個 endpoint 的限流（issue-100 需求 13、14）：每個使用者每分鐘各 10 次，被限流時不呼叫 Google。"""
import httpx
import pytest
from httpx import AsyncClient
from httpx._transports.asgi import ASGITransport

import routers.google_calendar as google_calendar_router
import routers.manual_task as manual_task_router
import routers.schedule as schedule_router
from main import app
from tests.http_mock import mock_http


def _count_calls(monkeypatch, module, name, result):
    """把 module.name 換成假的：記下被呼叫的次數（等於呼叫 Google 的次數），回傳 result。"""
    calls = []

    async def fake(*args, **kwargs):
        calls.append(name)
        return result

    monkeypatch.setattr(module, name, fake)
    return calls


async def _noop(*args, **kwargs):
    return None


def _arrange_suggest(monkeypatch):
    _count_calls(monkeypatch, schedule_router, "get_all_schedulable_items", [])
    return _count_calls(monkeypatch, schedule_router, "get_free_slots_for_user", [])


def _arrange_confirm(monkeypatch):
    _count_calls(monkeypatch, schedule_router, "cache_pop_if_field_equals", {"suggestion_id": "s1", "scheduled": [], "task_values": {}})
    _count_calls(monkeypatch, schedule_router, "get_all_schedulable_items", [])
    _count_calls(monkeypatch, schedule_router, "get_free_slots_for_user", [])
    return _count_calls(monkeypatch, schedule_router, "create_calendar_events_for_scheduled_tasks",
                        {"confirmed": [], "failed": []})


def _arrange_removed_events(monkeypatch):
    _count_calls(monkeypatch, schedule_router, "get_all_schedulable_items", [])
    return _count_calls(monkeypatch, schedule_router, "find_removed_calendar_events", set())


def _arrange_resolve(monkeypatch):
    return _count_calls(monkeypatch, schedule_router, "_delete_removed_item", None)


def _arrange_reschedule(monkeypatch):
    return _count_calls(monkeypatch, schedule_router, "_reschedule_item", None)


def _arrange_delete_task(monkeypatch):
    _count_calls(monkeypatch, manual_task_router.manual_task_crud, "get_manual_task_by_id", {"id": "t1"})
    _count_calls(monkeypatch, manual_task_router, "_calendar_events_to_delete", [])
    _count_calls(monkeypatch, manual_task_router, "_delete_task_records", None)
    return _count_calls(monkeypatch, manual_task_router, "delete_calendar_events", None)


def _arrange_oauth_callback(monkeypatch):
    monkeypatch.setattr(google_calendar_router, "GOOGLE_CLIENT_ID", "id")
    _count_calls(monkeypatch, google_calendar_router, "save_google_calendar_token", None)
    return mock_http(monkeypatch, httpx.Response(200, json={"access_token": "a", "refresh_token": "r", "expires_in": 3600}))


def _arrange_oauth_calendars(monkeypatch):
    return _count_calls(monkeypatch, google_calendar_router, "list_calendars_for_user", [])


# (id, 方法, 路徑, body, 準備假的 Google 呼叫並回傳呼叫記錄)
ENDPOINTS = [
    pytest.param("POST", "/schedule/suggest", {}, _arrange_suggest, id="suggest"),
    pytest.param("POST", "/schedule/confirm", {"suggestion_id": "s1"}, _arrange_confirm, id="confirm"),
    pytest.param("GET", "/schedule/removed-events", None, _arrange_removed_events, id="removed-events"),
    pytest.param("POST", "/schedule/removed-events/resolve", {"reschedule": [], "delete": ["manual_t1"]},
                 _arrange_resolve, id="resolve"),
    pytest.param("POST", "/schedule/tasks/reschedule", {"task_ids": ["manual_t1"]}, _arrange_reschedule, id="reschedule"),
    pytest.param("DELETE", "/manual-tasks/t1", None, _arrange_delete_task, id="delete-task"),
    pytest.param("POST", "/oauth/callback", {"code": "c"}, _arrange_oauth_callback, id="oauth-callback"),
    pytest.param("GET", "/oauth/calendars", None, _arrange_oauth_calendars, id="oauth-calendars"),
]


async def _call(ac: AsyncClient, method: str, path: str, body):
    return await ac.request(method, path, json=body) if body is not None else await ac.request(method, path)


@pytest.mark.asyncio
@pytest.mark.parametrize("method, path, body, arrange", ENDPOINTS)
async def test_ac26_ac27_eleventh_call_in_a_minute_is_429_and_does_not_call_google(
    monkeypatch, logged_in_user, enabled_rate_limit, method, path, body, arrange,
):
    """AC26、AC27：同一個使用者一分鐘內第 11 次呼叫回 429 RATE_LIMITED，第 11 次不呼叫 Google。"""
    google_calls = arrange(monkeypatch)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        responses = [await _call(ac, method, path, body) for _ in range(10)]
        calls_before_limit = len(google_calls)
        eleventh = await _call(ac, method, path, body)

    assert 429 not in [r.status_code for r in responses]
    assert eleventh.status_code == 429
    assert eleventh.json()["error_code"] == "RATE_LIMITED"
    assert 1 <= int(eleventh.headers["Retry-After"]) <= 60  # 每分鐘的上限，不是每小時
    assert len(google_calls) == calls_before_limit
    assert calls_before_limit >= 10  # 前 10 次真的走到 Google 那一步，上面的比較才有意義


@pytest.mark.asyncio
async def test_ac37_per_minute_limit_429_has_retry_after_within_a_minute(monkeypatch, logged_in_user, enabled_rate_limit):
    """AC37：每分鐘的限流（POST /schedule/suggest）回 429 時，Retry-After 是 1 到 60 之間的整數。"""
    _arrange_suggest(monkeypatch)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        responses = [await ac.post("/schedule/suggest", json={}) for _ in range(11)]

    retry_after = responses[10].headers["Retry-After"]
    assert responses[10].status_code == 429
    assert retry_after.isdigit() and 1 <= int(retry_after) <= 60


@pytest.mark.asyncio
async def test_ac28_each_endpoint_has_its_own_count(monkeypatch, logged_in_user, enabled_rate_limit):
    """AC28：用完 POST /schedule/suggest 的 10 次後，GET /schedule/removed-events 不回 429。"""
    _arrange_suggest(monkeypatch)
    _arrange_removed_events(monkeypatch)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        for _ in range(10):
            await ac.post("/schedule/suggest", json={})
        suggest = await ac.post("/schedule/suggest", json={})
        removed = await ac.get("/schedule/removed-events")

    assert suggest.status_code == 429
    assert removed.status_code != 429


@pytest.mark.asyncio
async def test_ac29_opening_schedule_page_and_suggest_and_confirm_once_each_is_not_limited(
    monkeypatch, logged_in_user, enabled_rate_limit,
):
    """AC29：一分鐘內打開排程頁（calendars、removed-events）、產生建議、確認排程各一次，每一次都不回 429。"""
    _arrange_oauth_calendars(monkeypatch)
    _arrange_removed_events(monkeypatch)
    _arrange_suggest(monkeypatch)
    _arrange_confirm(monkeypatch)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        statuses = [
            (await ac.get("/oauth/calendars")).status_code,
            (await ac.get("/schedule/removed-events")).status_code,
            (await ac.post("/schedule/suggest", json={})).status_code,
            (await ac.post("/schedule/confirm", json={"suggestion_id": "s1"})).status_code,
        ]

    assert 429 not in statuses
