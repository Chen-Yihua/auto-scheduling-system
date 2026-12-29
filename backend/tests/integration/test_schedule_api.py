# 透過 HTTP 確認路由、登入驗證、回應格式和錯誤狀態碼；細部邏輯由 unit 測試負責
from datetime import timedelta

import pytest
from fastapi import status
from httpx import AsyncClient
from httpx._transports.asgi import ASGITransport

from main import app
from core.datetimes import to_utc_datetime
from core.errors import InvalidRequestError
from services.scheduler import extract_task_snapshot_values
import routers.schedule as schedule_router


@pytest.mark.asyncio
async def test_get_schedule_suggestion(monkeypatch, logged_in_user):
    """POST /schedule/suggest 不帶 preferences → 200，回傳 scheduled 和 unscheduled。"""
    async def mock_get_tasks(user_id):
        return [{"id": "t1", "title": "任務一", "priority": "High", "status": "To Do", "due_date": None}]

    async def mock_get_free_slots(user_id):
        return [{"start": "2026-09-10T09:00:00Z", "end": "2026-09-10T10:00:00Z"}]

    monkeypatch.setattr(schedule_router, "get_all_schedulable_items", mock_get_tasks)
    monkeypatch.setattr(schedule_router, "get_free_slots_for_user", mock_get_free_slots)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.post("/schedule/suggest", json={})

    assert res.status_code == status.HTTP_200_OK
    body = res.json()
    assert body["scheduled"][0]["task_id"] == "t1"
    assert body["scheduled"][0]["start"].startswith("2026-09-10T09:00:00")  # datetime 被轉成字串送出
    assert body["unscheduled"] == []


@pytest.mark.asyncio
async def test_get_schedule_suggestion_with_preferences(monkeypatch, logged_in_user):
    """帶 preferences → 先扣掉不工作時段，放不下的任務列入 unscheduled。"""
    async def mock_get_tasks(user_id):
        return [{"id": "t1", "title": "任務一", "priority": "High", "status": "To Do", "due_date": None, "duration": 60}]

    async def mock_get_free_slots(user_id):
        # 整段空檔剛好都被「每天 09:00-10:00」的固定規律擋住，應該排不進去
        return [{"start": "2026-09-10T09:00:00Z", "end": "2026-09-10T10:00:00Z"}]

    monkeypatch.setattr(schedule_router, "get_all_schedulable_items", mock_get_tasks)
    monkeypatch.setattr(schedule_router, "get_free_slots_for_user", mock_get_free_slots)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.post(
            "/schedule/suggest",
            json={"blocked_recurring": [{"days_of_week": [0, 1, 2, 3, 4, 5, 6], "all_day": True}]},
        )

    assert res.status_code == status.HTTP_200_OK
    body = res.json()
    assert body["scheduled"] == []
    assert body["unscheduled"][0]["task_id"] == "t1"


@pytest.mark.asyncio
async def test_get_schedule_suggestion_with_preferences_keeps_scheduled_time_in_utc(monkeypatch, logged_in_user):
    """套用不工作時段後，回傳的 start/end 仍要帶 UTC 時區，否則前端會當成本地時間。"""
    async def mock_get_tasks(user_id):
        return [{"id": "t1", "title": "任務一", "priority": "High", "status": "To Do", "due_date": None, "duration": 60}]

    async def mock_get_free_slots(user_id):
        return [{"start": "2026-09-10T09:00:00Z", "end": "2026-09-10T17:00:00Z"}]

    monkeypatch.setattr(schedule_router, "get_all_schedulable_items", mock_get_tasks)
    monkeypatch.setattr(schedule_router, "get_free_slots_for_user", mock_get_free_slots)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.post(
            "/schedule/suggest",
            json={"blocked_recurring": [{"days_of_week": [3], "all_day": False, "start_time": "12:00", "end_time": "13:00"}]},
        )

    assert res.status_code == status.HTTP_200_OK
    body = res.json()
    assert len(body["scheduled"]) == 1
    start = body["scheduled"][0]["start"]
    assert start.endswith("Z") or "+00:00" in start, f"回傳的時間沒有時區標記，會被前端誤判成本地時間: {start}"


@pytest.mark.asyncio
async def test_get_schedule_suggestion_when_calendar_not_connected(monkeypatch, logged_in_user):
    """使用者還沒連接 Google Calendar → 409 NOT_LINKED，HTTP 回應要帶著中文說明，前端才能顯示。"""
    async def mock_get_tasks(user_id):
        return []

    async def mock_get_free_slots(user_id):
        raise InvalidRequestError("尚未連接 Google Calendar", error_code="NOT_LINKED")

    monkeypatch.setattr(schedule_router, "get_all_schedulable_items", mock_get_tasks)
    monkeypatch.setattr(schedule_router, "get_free_slots_for_user", mock_get_free_slots)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.post("/schedule/suggest", json={})

    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.json() == {"detail": "尚未連接 Google Calendar", "error_code": "NOT_LINKED"}


@pytest.mark.asyncio
async def test_get_schedule_suggestion_requires_login():
    """沒帶登入 token → 被擋在門外（401），不能進到函式裡。"""
    # 這個測試刻意不用 logged_in_user，所以請求是沒登入的
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.post("/schedule/suggest", json={})

    assert res.status_code == status.HTTP_401_UNAUTHORIZED


@pytest.mark.asyncio
async def test_suggest_then_confirm_writes_exactly_what_the_user_saw(monkeypatch, logged_in_user):
    """
    產生建議後確認 → 寫入的就是看到的那幾筆和時間；
    同一份建議再確認一次 → 409，不會重複建立事件。
    """
    async def mock_get_tasks(user_id):
        return [{"id": "manual:t1", "title": "任務一", "priority": "High", "status": "To Do",
                 "due_date": None, "calendar_event_id": None}]

    async def mock_get_free_slots(user_id):
        return [{"start": "2030-01-01T09:00:00Z", "end": "2030-01-01T10:00:00Z"}]

    written = []

    async def mock_create_events(user_id, scheduled):
        written.extend(scheduled)
        return {"confirmed": [{"task_id": "manual:t1", "title": "任務一", "calendar_event_id": "event-1"}], "failed": []}

    monkeypatch.setattr(schedule_router, "get_all_schedulable_items", mock_get_tasks)
    monkeypatch.setattr(schedule_router, "get_free_slots_for_user", mock_get_free_slots)
    monkeypatch.setattr(schedule_router, "create_calendar_events_for_scheduled_tasks", mock_create_events)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        suggest_res = await ac.post("/schedule/suggest", json={})
        body = {"suggestion_id": suggest_res.json()["suggestion_id"]}
        confirm_res = await ac.post("/schedule/confirm", json=body)
        confirm_again_res = await ac.post("/schedule/confirm", json=body)

    assert suggest_res.status_code == status.HTTP_200_OK
    shown = suggest_res.json()["scheduled"]

    assert confirm_res.status_code == status.HTTP_200_OK
    assert confirm_res.json() == {"confirmed": [{"task_id": "manual:t1", "title": "任務一", "calendar_event_id": "event-1"}], "failed": []}
    assert [(w["task_id"], w["start"].isoformat().replace("+00:00", "Z")) for w in written] == \
        [(s["task_id"], s["start"]) for s in shown]

    assert confirm_again_res.status_code == status.HTTP_409_CONFLICT


@pytest.mark.asyncio
async def test_confirm_schedule_requires_login():
    """沒帶登入 token → 被擋在門外（401）。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.post("/schedule/confirm", json={})

    assert res.status_code == status.HTTP_401_UNAUTHORIZED


@pytest.mark.asyncio
async def test_list_schedulable_tasks_success(monkeypatch, logged_in_user):
    """GET /schedule/tasks：回傳手動任務 + 外部平台項目的統一清單。"""
    async def mock_get_items(user_id):
        return [{
            "id": "github:42", "source": "github", "title": "GitHub Issue", "status": "To Do",
            "priority": None, "duration": None, "due_date": None, "sort_order": None,
            "calendar_event_id": None, "url": "https://github.com/x/y/issues/42",
        }]

    monkeypatch.setattr(schedule_router, "get_all_schedulable_items", mock_get_items)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.get("/schedule/tasks")

    assert res.status_code == status.HTTP_200_OK
    body = res.json()
    assert body[0]["id"] == "github:42"
    assert body[0]["source"] == "github"
    assert body[0]["url"] == "https://github.com/x/y/issues/42"


@pytest.mark.asyncio
async def test_list_schedulable_tasks_requires_login():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.get("/schedule/tasks")

    assert res.status_code == status.HTTP_401_UNAUTHORIZED


@pytest.mark.asyncio
async def test_reorder_schedule_tasks_success(monkeypatch, logged_in_user):
    """PUT /schedule/reorder：接受混著手動任務／外部平台項目的組合 id 清單。"""
    async def mock_reorder(user_id, items):
        pass

    async def mock_get_items(user_id):
        return [{
            "id": "manual:t1", "source": "manual", "title": "任務", "status": "To Do",
            "priority": "High", "duration": None, "due_date": None, "sort_order": 0,
            "calendar_event_id": None, "url": None,
        }]

    monkeypatch.setattr(schedule_router, "reorder_schedulable_items", mock_reorder)
    monkeypatch.setattr(schedule_router, "get_all_schedulable_items", mock_get_items)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.put(
            "/schedule/reorder",
            json={"items": [{"task_id": "manual:t1", "priority": "High"}]},
        )

    assert res.status_code == status.HTTP_200_OK
    assert res.json()[0]["id"] == "manual:t1"


@pytest.mark.asyncio
async def test_update_schedule_task_fields_success(logged_in_user):
    """PATCH /schedule/tasks/fields：含斜線和問號的 Moodle id 放在 body 也能正確處理；項目還沒排程時 released 是 false（issue-242-edit-scheduled R7）。"""
    moodle_id = "https://moodle.nccu.edu.tw/mod/assign/view.php?id=1"
    await db.moodle_assignments.insert_one({"id": moodle_id, "user_id": USER, "platform_title": "作業"})

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.patch("/schedule/tasks/fields", json={"task_id": f"moodle:{moodle_id}", "duration": 60})

    assert res.status_code == status.HTTP_200_OK
    assert res.json()["task_id"] == f"moodle:{moodle_id}" and res.json()["released"] is False
    assert (await db.moodle_assignments.find_one({"id": moodle_id}))["duration"] == 60


@pytest.mark.asyncio
async def test_update_schedule_task_done_success(logged_in_user):
    """PATCH /schedule/tasks/done：使用者手動標記完成／取消完成；項目沒有事件編號時 released、event_removed 都是 false（issue-242-edit-scheduled R5）。"""
    await db.github_issues.insert_one({"id": 42, "user_id": USER, "platform_title": "G", "platform_status": "open"})

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.patch("/schedule/tasks/done", json={"task_id": "github:42", "done": True})

    assert res.status_code == status.HTTP_200_OK
    assert res.json() == {
        "task_id": "github:42", "done": True, "released": False, "event_removed": False, "released_stages": [],
    }
    assert (await db.github_issues.find_one({"id": 42}))["done"] is True


# ---------- 外部 id 不存在、格式錯誤（AC8）----------
# 走真的 crud 與測試資料庫，才看得出資料庫有沒有被改

from datetime import datetime, timezone

import httpx

from core import cache
from core.database import db

USER = "test_user_123"


async def _seed_reorder_data():
    await db.manual_tasks.insert_many([
        {"_id": "t1", "user_id": USER, "title": "手動", "status": "To Do", "priority": "Low", "sort_order": 5},
        {"_id": "p1", "user_id": USER, "title": "主任務", "is_parent": True, "subtask_ids": ["s1", "s2"]},
        {"_id": "s1", "user_id": USER, "title": "階段一", "parent_id": "p1", "status": "To Do", "priority": "Medium", "sort_order": 6},
        {"_id": "s2", "user_id": USER, "title": "階段二", "parent_id": "p1", "status": "To Do", "priority": "Low", "sort_order": 7},
        {"_id": "other", "user_id": "someone-else", "title": "別人的", "status": "To Do", "priority": "Low", "sort_order": 8},
    ])
    await db.github_issues.insert_one({"id": 1, "user_id": USER, "platform_title": "G", "platform_status": "open", "priority": "Low", "sort_order": 9})
    await db.jira_issues.insert_one({"id": "100", "user_id": USER, "platform_title": "J", "platform_status": "To Do", "priority": "Low", "sort_order": 10})
    await db.github_issues.insert_one({"id": 2, "user_id": "someone-else", "platform_title": "別人的 G", "platform_status": "open", "sort_order": 11})


async def _snapshot_order():
    snapshot = {}
    for collection in (db.manual_tasks, db.github_issues, db.jira_issues):
        async for doc in collection.find({}):
            snapshot[(collection.name, str(doc.get("_id") if collection is db.manual_tasks else doc["id"]))] = (
                doc.get("sort_order"), doc.get("priority"), doc.get("updated"),
            )
    return snapshot


@pytest.mark.parametrize("bad_item", [
    {"task_id": "github:999", "priority": "High"},
    {"task_id": "github:2", "priority": "High"},
    {"task_id": "manual:missing", "priority": "High"},
    {"task_id": "manual:other", "priority": "High"},
    {"task_id": "github:not-a-number", "priority": "High"},
    {"task_id": "foo:1", "priority": "High"},
    {"task_id": "no-colon", "priority": "High"},
    {"task_id": "manual:p1", "priority": "High"},
    {"task_id": "manual:s2", "priority": "High"},
], ids=[
    "external-missing", "external-other-user", "manual-missing", "manual-other-user", "external-bad-format",
    "unknown-prefix", "no-colon", "parent-task", "stage-priority-rule",
])
@pytest.mark.asyncio
async def test_reorder_rejects_whole_batch_without_writing_anything(logged_in_user, bad_item):
    """AC8：reorder 任何一項會回 400 時，整批 400 INVALID_REQUEST，資料庫的順序完全沒變（合法的項目也不寫）。"""
    await _seed_reorder_data()
    before = await _snapshot_order()
    items = [
        {"task_id": "github:1", "priority": "High"},
        {"task_id": "jira:100", "priority": "High"},
        {"task_id": "manual:t1", "priority": "High"},
        bad_item,
    ]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.put("/schedule/reorder", json={"items": items})

    assert res.status_code == status.HTTP_400_BAD_REQUEST
    assert res.json()["error_code"] == "INVALID_REQUEST"
    assert await _snapshot_order() == before


@pytest.mark.parametrize("missing_id", ["github:999", "github:2", "manual:missing", "manual:other"])
@pytest.mark.asyncio
async def test_reorder_unknown_id_uses_same_message_as_manual_task(logged_in_user, missing_id):
    """AC8、AC10：外部與手動的 id 不存在或屬於別人，都是同一個訊息，列出送出的組合 id，不透露資料是否存在。"""
    await _seed_reorder_data()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.put("/schedule/reorder", json={"items": [{"task_id": missing_id, "priority": "High"}]})

    assert res.status_code == status.HTTP_400_BAD_REQUEST
    assert res.json() == {"detail": f"包含不屬於你的任務 id: ['{missing_id}']", "error_code": "INVALID_REQUEST"}


@pytest.mark.asyncio
async def test_reorder_valid_batch_still_writes_all_sources(logged_in_user):
    """AC8：全部合法時照常寫入各來源，sort_order 是整份清單的索引。"""
    await _seed_reorder_data()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.put("/schedule/reorder", json={"items": [
            {"task_id": "jira:100", "priority": "High"},
            {"task_id": "manual:t1", "priority": "Medium"},
            {"task_id": "github:1", "priority": "Low"},
        ]})

    assert res.status_code == status.HTTP_200_OK
    assert (await db.jira_issues.find_one({"id": "100"}))["sort_order"] == 0
    manual = await db.manual_tasks.find_one({"_id": "t1"})
    assert (manual["sort_order"], manual["priority"]) == (1, "Medium")
    assert (await db.github_issues.find_one({"id": 1}))["sort_order"] == 2


@pytest.mark.parametrize("path, body", [
    ("/schedule/tasks/fields", {"duration": 30}),
    ("/schedule/tasks/done", {"done": True}),
])
@pytest.mark.parametrize("task_id", ["github:999", "github:2", "jira:missing"])
@pytest.mark.asyncio
async def test_fields_and_done_with_missing_external_id_is_404(logged_in_user, path, body, task_id):
    """AC8、AC10：fields、done 的外部 id 不存在或屬於別人 → 404 NOT_FOUND，訊息和手動任務不存在時相同，別人的資料也沒被改。"""
    await _seed_reorder_data()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.patch(path, json={"task_id": task_id, **body})
        manual_res = await ac.patch(path, json={"task_id": "manual:missing", **body})

    assert res.status_code == status.HTTP_404_NOT_FOUND
    assert res.json() == {"detail": "Task not found", "error_code": "NOT_FOUND"}
    assert res.json() == manual_res.json()
    other = await db.github_issues.find_one({"id": 2})
    assert "duration" not in other and "done" not in other


@pytest.mark.parametrize("method, path, body", [
    ("PATCH", "/schedule/tasks/fields", {"task_id": "foo:1", "duration": 30}),
    ("PATCH", "/schedule/tasks/done", {"task_id": "foo:1", "done": True}),
    ("PATCH", "/schedule/tasks/done", {"task_id": "no-colon", "done": True}),
    ("PUT", "/schedule/reorder", {"items": [{"task_id": "foo:1", "priority": "High"}]}),
])
@pytest.mark.asyncio
async def test_unknown_source_prefix_is_400_on_all_three_endpoints(logged_in_user, method, path, body):
    """AC8：來源前綴不認得（或沒有冒號）是組合 id 格式錯誤 → 三個 endpoint 都 400 INVALID_REQUEST。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.request(method, path, json=body)

    assert res.status_code == status.HTTP_400_BAD_REQUEST
    assert res.json()["error_code"] == "INVALID_REQUEST"


@pytest.mark.asyncio
async def test_fields_and_done_existing_external_item_still_updates(logged_in_user):
    """AC8：外部項目存在時 fields、done 照常寫入。"""
    await _seed_reorder_data()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        fields_res = await ac.patch("/schedule/tasks/fields", json={"task_id": "github:1", "duration": 30})
        done_res = await ac.patch("/schedule/tasks/done", json={"task_id": "jira:100", "done": True})

    assert fields_res.status_code == status.HTTP_200_OK
    assert done_res.status_code == status.HTTP_200_OK
    assert (await db.github_issues.find_one({"id": 1}))["duration"] == 30
    assert (await db.jira_issues.find_one({"id": "100"}))["done"] is True


# ---------- 確認排程（AC7、AC8）----------

GOOGLE_EVENTS_URL = "https://www.googleapis.com/calendar/v3/calendars/primary-cal/events"


def _google_error_response(status_code: int, reason: str | None = None) -> httpx.Response:
    body = {"error": {"code": status_code, "errors": [{"reason": reason}] if reason else []}}
    return httpx.Response(status_code, json=body, request=httpx.Request("POST", GOOGLE_EVENTS_URL))


async def _confirm_with_google_write_result(monkeypatch, write_result, tasks=None, scheduled=None):
    """建議快照裡有 manual:t1；寫入 Google 時照 write_result（回傳值或要丟的例外）。"""
    import services.google.calendar_service as google_calendar_service

    tasks = tasks or [{"id": "manual:t1", "title": "任務一", "priority": "High", "status": "To Do",
                       "due_date": None, "calendar_event_id": None}]
    scheduled = scheduled or [{"task_id": "manual:t1", "title": "任務一", "priority": "High",
                               "start": "2030-01-01T09:00:00+00:00", "end": "2030-01-01T10:00:00+00:00"}]
    snapshot = {
        "suggestion_id": "s1", "scheduled": scheduled, "unscheduled": [],
        "task_values": extract_task_snapshot_values(tasks), "buffer_minutes": 0,
    }
    await cache.cache_set(schedule_router._suggestion_snapshot_key(USER), snapshot, 600)

    async def mock_get_tasks(user_id):
        return tasks

    async def mock_get_free_slots(user_id):
        return [{"start": "2030-01-01T00:00:00Z", "end": "2030-01-02T00:00:00Z"}]

    async def mock_token_and_calendar(clerk_id):
        return "access-token", "primary-cal"

    async def mock_create_event(*args, **kwargs):
        if isinstance(write_result, BaseException):
            raise write_result
        return write_result

    monkeypatch.setattr(schedule_router, "get_all_schedulable_items", mock_get_tasks)
    monkeypatch.setattr(schedule_router, "get_free_slots_for_user", mock_get_free_slots)
    monkeypatch.setattr(google_calendar_service, "_get_access_token_and_primary_calendar_id", mock_token_and_calendar)
    monkeypatch.setattr(google_calendar_service, "create_calendar_event", mock_create_event)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        return await ac.post("/schedule/confirm", json={"suggestion_id": "s1"})


def _status_error(status_code: int, reason: str | None = None) -> httpx.HTTPStatusError:
    response = _google_error_response(status_code, reason)
    return httpx.HTTPStatusError("error", request=response.request, response=response)


@pytest.mark.parametrize("error, error_code, reason", [
    (_status_error(401), "REAUTH_REQUIRED", "Google 授權已失效，請重新連接 Google Calendar"),
    (_status_error(403, "insufficientPermissions"), "REAUTH_REQUIRED", "Google 授權的權限不足，請重新連接 Google Calendar"),
    (_status_error(400), "INTERNAL_ERROR", "伺服器處理 Google 請求時發生錯誤，請稍後再試"),
    (_status_error(429), "RATE_LIMITED", "Google 請求太頻繁，請稍後再試"),
    (_status_error(403, "rateLimitExceeded"), "RATE_LIMITED", "Google 請求太頻繁，請稍後再試"),
    (_status_error(503), "UPSTREAM_ERROR", "Google 暫時無法處理請求，請稍後再試"),
    (httpx.ReadTimeout("timeout"), "UPSTREAM_TIMEOUT", "Google 回應逾時，請稍後再試"),
    (httpx.ConnectError("refused"), "UPSTREAM_ERROR", "Google 暫時無法處理請求，請稍後再試"),
], ids=["401", "403-permission", "400", "429", "403-rate-limit", "503", "timeout", "unreachable"])
@pytest.mark.asyncio
async def test_confirm_google_write_failure_carries_error_code_and_matching_reason(
    monkeypatch, logged_in_user, error, error_code, reason,
):
    """AC7：寫入 Google 失敗的 failed 項目帶依原因的 error_code，reason 是和原因一致的固定文字。"""
    res = await _confirm_with_google_write_result(monkeypatch, error)

    assert res.status_code == status.HTTP_200_OK
    assert res.json()["failed"] == [{"task_id": "manual:t1", "title": "任務一", "reason": reason, "error_code": error_code}]


@pytest.mark.asyncio
async def test_confirm_previous_stage_write_failure_has_null_error_code(monkeypatch, logged_in_user):
    """AC7：前一個階段寫入失敗而跳過的項目，error_code 是 null，reason 不變。"""
    tasks = [
        {"id": "manual:s1", "title": "階段一", "priority": "High", "status": "To Do", "calendar_event_id": None,
         "parent_id": "manual:p1", "stage": 1},
        {"id": "manual:s2", "title": "階段二", "priority": "High", "status": "To Do", "calendar_event_id": None,
         "parent_id": "manual:p1", "stage": 2},
    ]
    scheduled = [
        {"task_id": "manual:s1", "title": "階段一", "priority": "High", "parent_id": "manual:p1",
         "start": "2030-01-01T09:00:00+00:00", "end": "2030-01-01T10:00:00+00:00"},
        {"task_id": "manual:s2", "title": "階段二", "priority": "High", "parent_id": "manual:p1",
         "start": "2030-01-01T10:00:00+00:00", "end": "2030-01-01T11:00:00+00:00"},
    ]

    res = await _confirm_with_google_write_result(monkeypatch, _status_error(503), tasks=tasks, scheduled=scheduled)

    failed = {f["task_id"]: f for f in res.json()["failed"]}
    assert failed["manual:s1"]["error_code"] == "UPSTREAM_ERROR"
    assert failed["manual:s2"] == {"task_id": "manual:s2", "title": "階段二", "reason": "前一個階段寫入失敗", "error_code": None}


@pytest.mark.asyncio
async def test_confirm_reports_external_item_deleted_meanwhile_as_failed_and_deletes_the_new_event(monkeypatch, logged_in_user):
    """
    確認排程期間外部項目被刪除，寫回事件 id 時找不到 → 確認仍回 200，這一項列在 failed（任務已不存在）、剛建立的事件被刪掉。
    issue-221-overlap-confirm AC16 取代原本「找不到也算成功」的行為：那會在 Google 上留下沒有任務記錄的事件。
    """
    import services.google.calendar_service as google_calendar_service

    deleted = []

    async def mock_delete_event(access_token, calendar_id, event_id, **_kwargs):
        deleted.append(event_id)

    monkeypatch.setattr(google_calendar_service, "delete_calendar_event", mock_delete_event)
    tasks = [{"id": "github:777", "title": "已刪除的 issue", "priority": "High", "status": "To Do", "calendar_event_id": None}]
    scheduled = [{"task_id": "github:777", "title": "已刪除的 issue", "priority": "High",
                  "start": "2030-01-01T09:00:00+00:00", "end": "2030-01-01T10:00:00+00:00"}]

    res = await _confirm_with_google_write_result(monkeypatch, {"id": "event-1"}, tasks=tasks, scheduled=scheduled)

    assert res.status_code == status.HTTP_200_OK
    assert res.json() == {
        "confirmed": [],
        "failed": [{"task_id": "github:777", "title": "已刪除的 issue", "reason": "任務已不存在", "error_code": None}],
    }
    assert deleted == ["event-1"]


@pytest.mark.parametrize("task_id, status_code, error_code", [
    ("github:999", 404, "NOT_FOUND"),
    ("github:2", 404, "NOT_FOUND"),
    ("manual:missing", 404, "NOT_FOUND"),
    ("manual:other", 404, "NOT_FOUND"),
    ("foo:1", 400, "INVALID_REQUEST"),
    ("github:not-a-number", 400, "INVALID_REQUEST"),
], ids=["external-missing", "external-other-user", "manual-missing", "manual-other-user", "unknown-prefix", "external-bad-format"])
@pytest.mark.asyncio
async def test_fields_without_any_field_still_checks_task_id(logged_in_user, task_id, status_code, error_code):
    """AC8：fields 沒帶任何要更新的欄位時也先檢查 id，不存在 404、前綴或格式錯 400，訊息和有欄位時相同。"""
    await _seed_reorder_data()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.patch("/schedule/tasks/fields", json={"task_id": task_id})
        with_field = await ac.patch("/schedule/tasks/fields", json={"task_id": task_id, "duration": 30})

    assert res.status_code == status_code
    assert res.json()["error_code"] == error_code
    assert res.json() == with_field.json()


@pytest.mark.parametrize("task_id", ["github:1", "jira:100", "manual:t1"])
@pytest.mark.asyncio
async def test_fields_without_any_field_on_valid_id_returns_200_without_writing(logged_in_user, task_id):
    """AC8：fields 沒帶欄位、id 合法 → 200，資料沒有任何改變。"""
    await _seed_reorder_data()
    before = await _snapshot_all()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.patch("/schedule/tasks/fields", json={"task_id": task_id})

    assert res.status_code == status.HTTP_200_OK
    assert await _snapshot_all() == before


async def _snapshot_all():
    snapshot = {}
    for collection in (db.manual_tasks, db.github_issues, db.jira_issues):
        snapshot[collection.name] = sorted(
            (str(doc) for doc in await collection.find({}).to_list(length=None)),
        )
    return snapshot


# ---------- issue-42：Google 日曆上被刪除的事件 ----------

from core.errors import ExternalServiceError, ReauthRequiredError


@pytest.mark.asyncio
async def test_issue42_removed_events_returns_items_with_later_stages(monkeypatch, logged_in_user):
    """GET /schedule/removed-events → 200，回傳事件已被刪除的項目，每一項帶 later_stages。"""
    async def mock_get_tasks(user_id):
        return [
            {"id": "manual:s1", "source": "manual", "title": "階段1", "status": "To Do", "calendar_event_id": "ev-1",
             "parent_id": "manual:p", "parent_title": "主任務", "stage": 1, "stage_count": 2},
            {"id": "manual:s2", "source": "manual", "title": "階段2", "status": "To Do", "calendar_event_id": "ev-2",
             "parent_id": "manual:p", "parent_title": "主任務", "stage": 2, "stage_count": 2},
        ]

    async def mock_find_removed(user_id, event_ids):
        return {"ev-1"}

    monkeypatch.setattr(schedule_router, "get_all_schedulable_items", mock_get_tasks)
    monkeypatch.setattr(schedule_router, "find_removed_calendar_events", mock_find_removed)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.get("/schedule/removed-events")

    assert res.status_code == status.HTTP_200_OK
    body = res.json()
    assert [item["id"] for item in body] == ["manual:s1"]
    assert body[0]["later_stages"] == [{"task_id": "manual:s2", "stage": 2}]


@pytest.mark.asyncio
async def test_issue42_removed_events_reauth_is_409(monkeypatch, logged_in_user):
    """GET /schedule/removed-events 查詢遇到授權失效 → 409 REAUTH_REQUIRED。"""
    async def mock_get_tasks(user_id):
        return [{"id": "manual:t", "source": "manual", "title": "任務", "status": "To Do", "calendar_event_id": "ev-1"}]

    async def mock_find_removed(user_id, event_ids):
        raise ReauthRequiredError("Google 授權已失效，請重新連接 Google Calendar")

    monkeypatch.setattr(schedule_router, "get_all_schedulable_items", mock_get_tasks)
    monkeypatch.setattr(schedule_router, "find_removed_calendar_events", mock_find_removed)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.get("/schedule/removed-events")

    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.json()["error_code"] == "REAUTH_REQUIRED"


@pytest.mark.asyncio
async def test_issue42_resolve_returns_succeeded_and_failed(logged_in_user):
    """POST /schedule/removed-events/resolve → 200，回傳成功與失敗的項目；失敗帶原因與 error_code。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.post("/schedule/removed-events/resolve", json={"reschedule": ["bad-id"], "delete": ["github:1"]})

    assert res.status_code == status.HTTP_200_OK
    body = res.json()
    assert body["succeeded"] == []
    assert {f["task_id"] for f in body["failed"]} == {"bad-id", "github:1"}
    assert all(f["reason"] and f["error_code"] for f in body["failed"])


@pytest.mark.asyncio
async def test_issue42_resolve_google_rate_limited_is_429(monkeypatch, logged_in_user):
    """POST /schedule/removed-events/resolve 處理中 Google 限流 → 429 RATE_LIMITED。"""
    async def mock_find_removed(user_id, event_ids):
        raise ExternalServiceError("Google 請求太頻繁，請稍後再試", error_code="RATE_LIMITED")

    monkeypatch.setattr(schedule_router, "find_removed_calendar_events", mock_find_removed)
    await db.manual_tasks.insert_one({
        "_id": "issue42-api", "user_id": logged_in_user["sub"], "title": "任務", "status": "To Do",
        "calendar_event_id": "ev-1",
    })
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.post("/schedule/removed-events/resolve", json={"reschedule": ["manual:issue42-api"]})

    assert res.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert res.json()["error_code"] == "RATE_LIMITED"


@pytest.mark.asyncio
@pytest.mark.parametrize("method, path", [
    ("GET", "/schedule/removed-events"),
    ("POST", "/schedule/removed-events/resolve"),
])
async def test_issue42_removed_events_endpoints_require_login(method, path):
    """沒帶登入 token → 被擋在門外（401）。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.request(method, path, json={"reschedule": [], "delete": []} if method == "POST" else None)

    assert res.status_code == status.HTTP_401_UNAUTHORIZED


# ---------- 排程時段與重新排程 ----------

@pytest.mark.asyncio
async def test_list_schedulable_tasks_includes_scheduled_times(monkeypatch, logged_in_user):
    """AC11：GET /schedule/tasks 每筆都有 scheduled_start、scheduled_end；沒存的是 null。"""
    async def mock_get_items(user_id):
        base = {"source": "manual", "title": "t", "status": "To Do"}
        return [
            {**base, "id": "manual:a", "scheduled_start": "2026-11-20T09:00:00Z", "scheduled_end": "2026-11-20T10:00:00Z"},
            {**base, "id": "manual:b"},
        ]

    monkeypatch.setattr(schedule_router, "get_all_schedulable_items", mock_get_items)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        body = (await ac.get("/schedule/tasks")).json()

    assert body[0]["scheduled_start"].startswith("2026-11-20T09:00:00")
    assert body[0]["scheduled_end"].startswith("2026-11-20T10:00:00")
    assert body[1]["scheduled_start"] is None and body[1]["scheduled_end"] is None


@pytest.mark.asyncio
async def test_reschedule_tasks_returns_succeeded_and_failed(logged_in_user):
    """POST /schedule/tasks/reschedule → 200，回傳 succeeded 與 failed；task_ids 是空的 → 422。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.post("/schedule/tasks/reschedule", json={"task_ids": ["bad-id"]})
        empty = await ac.post("/schedule/tasks/reschedule", json={"task_ids": []})

    assert res.status_code == status.HTTP_200_OK
    assert res.json()["succeeded"] == []
    assert res.json()["failed"][0]["task_id"] == "bad-id"
    assert empty.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY


@pytest.mark.asyncio
async def test_reschedule_tasks_requires_login():
    """AC48：沒登入呼叫 POST /schedule/tasks/reschedule → 401。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.post("/schedule/tasks/reschedule", json={"task_ids": ["manual:x"]})

    assert res.status_code == status.HTTP_401_UNAUTHORIZED


@pytest.mark.asyncio
async def test_issue182_ac25_suggest_accepts_more_than_50_recurring_rules(monkeypatch, logged_in_user):
    """AC25：POST /schedule/suggest 收到 51 條每週規律照舊產生建議（50 條上限只加在儲存偏好的 endpoint）。"""
    async def mock_get_tasks(user_id):
        return []

    async def mock_get_free_slots(user_id):
        return []

    monkeypatch.setattr(schedule_router, "get_all_schedulable_items", mock_get_tasks)
    monkeypatch.setattr(schedule_router, "get_free_slots_for_user", mock_get_free_slots)
    rules = [{"days_of_week": [0], "start_time": "09:00", "end_time": "10:00"} for _ in range(51)]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.post("/schedule/suggest", json={"blocked_recurring": rules})

    assert res.status_code == status.HTTP_200_OK


# ---------- issue-53：外部平台項目的優先度可以空著 ----------

@pytest.mark.asyncio
async def test_issue53_ac26_suggest_includes_external_item_without_priority_as_medium(monkeypatch, logged_in_user):
    """AC26：使用者和平台都沒有優先度的 GitHub 項目，POST /schedule/suggest 回 200，它出現在 scheduled，priority 是 Medium。"""
    await db.github_issues.insert_one({
        "id": 1, "user_id": USER, "platform_title": "沒有優先度", "platform_status": "open",
    })

    async def mock_get_free_slots(user_id):
        return [{"start": "2026-09-10T09:00:00Z", "end": "2026-09-10T10:00:00Z"}]

    monkeypatch.setattr(schedule_router, "get_free_slots_for_user", mock_get_free_slots)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.post("/schedule/suggest", json={})

    assert res.status_code == status.HTTP_200_OK
    body = res.json()
    placed = [t for t in body["scheduled"] + body["unscheduled"] if t["task_id"] == "github:1"]
    assert [t["priority"] for t in placed] == ["Medium"]


@pytest.mark.asyncio
async def test_issue53_ac34_reorder_without_priority_only_updates_sort_order(logged_in_user):
    """AC34：排序 API 收到沒有 priority 的項目時，只更新 sort_order，使用者的優先度不變（外部平台與手動任務都一樣）。"""
    await _seed_reorder_data()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.put("/schedule/reorder", json={"items": [{"task_id": "jira:100"}, {"task_id": "manual:t1"}]})

    assert res.status_code == status.HTTP_200_OK, res.text
    jira = await db.jira_issues.find_one({"id": "100"})
    manual = await db.manual_tasks.find_one({"_id": "t1"})
    assert (jira["sort_order"], jira["priority"]) == (0, "Low")
    assert (manual["sort_order"], manual["priority"]) == (1, "Low")


@pytest.mark.asyncio
async def test_issue53_ac34_reorder_without_priority_does_not_create_user_priority(logged_in_user):
    """AC34：資料庫項目本來沒有使用者的優先度時，沒送 priority 也不會寫入 priority 欄位。"""
    await db.jira_issues.insert_one({"id": "100", "user_id": USER, "platform_title": "J", "platform_priority": "High"})

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.put("/schedule/reorder", json={"items": [{"task_id": "jira:100"}]})

    assert res.status_code == status.HTTP_200_OK, res.text
    jira = await db.jira_issues.find_one({"id": "100"})
    assert jira["sort_order"] == 0
    assert "priority" not in jira


@pytest.mark.asyncio
async def test_issue53_ac35_reorder_with_priority_updates_priority_and_sort_order(logged_in_user):
    """AC35：排序 API 收到有 priority 的項目時，更新使用者的優先度與 sort_order。"""
    await _seed_reorder_data()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.put("/schedule/reorder", json={"items": [{"task_id": "jira:100", "priority": "High"}]})

    assert res.status_code == status.HTTP_200_OK, res.text
    jira = await db.jira_issues.find_one({"id": "100"})
    assert (jira["sort_order"], jira["priority"]) == (0, "High")


@pytest.mark.asyncio
async def test_issue53_ac37_stage_check_uses_database_priority_for_stage_without_priority(logged_in_user):
    """AC37：階段 1 送 Low，沒送 priority 的階段 2 在資料庫是 Low 時，排序 API 回 200。"""
    await _seed_reorder_data()  # s1 是 Medium、s2 是 Low
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.put("/schedule/reorder", json={"items": [
            {"task_id": "manual:s1", "priority": "Low"}, {"task_id": "manual:s2"},
        ]})

    assert res.status_code == status.HTTP_200_OK, res.text
    assert (await db.manual_tasks.find_one({"_id": "s1"}))["priority"] == "Low"


@pytest.mark.asyncio
async def test_issue53_ac38_stage_check_rejects_and_writes_nothing(logged_in_user):
    """AC38：沒送 priority 的階段 1 在資料庫是 Low，階段 2 送 Medium → 400，什麼都不寫入。"""
    await _seed_reorder_data()
    await db.manual_tasks.update_one({"_id": "s1"}, {"$set": {"priority": "Low"}})
    before = await _snapshot_order()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.put("/schedule/reorder", json={"items": [
            {"task_id": "github:1", "priority": "High"}, {"task_id": "manual:s1"}, {"task_id": "manual:s2", "priority": "Medium"},
        ]})

    assert res.status_code == status.HTTP_400_BAD_REQUEST
    assert res.json()["error_code"] == "INVALID_REQUEST"
    assert await _snapshot_order() == before


async def _confirm_twice_while_first_is_checking_free_slots(ac, monkeypatch, slots):
    """
    產生建議後才換上假的查空檔：第一個確認查空檔時，在裡面送第二個確認。
    不先換上：產生建議也會查空檔，第二個確認會在快照存好前送出，改程式前也會通過。
    """
    suggest_res = await ac.post("/schedule/suggest", json={})
    assert suggest_res.status_code == status.HTTP_200_OK
    body = {"suggestion_id": suggest_res.json()["suggestion_id"]}

    second = {}

    async def free_slots_during_confirm(user_id):
        if "res" not in second:
            second["res"] = None
            second["res"] = await ac.post("/schedule/confirm", json=body)
        return slots

    monkeypatch.setattr(schedule_router, "get_free_slots_for_user", free_slots_during_confirm)
    first_res = await ac.post("/schedule/confirm", json=body)
    return suggest_res, first_res, second["res"]


@pytest.mark.asyncio
async def test_issue_218_confirm_race_ac1_ac2_second_confirm_gets_409_and_writes_nothing(monkeypatch, logged_in_user):
    """
    issue-218-confirm-race AC1：第一個確認還在查空檔時送到第二個確認 →
    只建立一次事件、寫入的就是建議；第一個回 200。
    issue-218-confirm-race AC2 已被 issue-221-overlap-confirm（需求 21）取代：第二個回 409 REQUEST_IN_PROGRESS。
    """
    slots = [{"start": "2030-01-01T09:00:00Z", "end": "2030-01-01T10:00:00Z"}]

    async def mock_get_tasks(user_id):
        return [{"id": "manual:t1", "title": "任務一", "priority": "High", "status": "To Do",
                 "due_date": None, "calendar_event_id": None}]

    async def suggest_free_slots(user_id):
        return slots

    created = []

    async def mock_create_events(user_id, scheduled):
        created.append(scheduled)
        return {"confirmed": [{"task_id": "manual:t1", "title": "任務一", "calendar_event_id": "event-1"}], "failed": []}

    monkeypatch.setattr(schedule_router, "get_all_schedulable_items", mock_get_tasks)
    monkeypatch.setattr(schedule_router, "get_free_slots_for_user", suggest_free_slots)
    monkeypatch.setattr(schedule_router, "create_calendar_events_for_scheduled_tasks", mock_create_events)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        suggest_res, first_res, second_res = await _confirm_twice_while_first_is_checking_free_slots(ac, monkeypatch, slots)

    assert len(created) == 1
    assert [t["task_id"] for t in created[0]] == [s["task_id"] for s in suggest_res.json()["scheduled"]]
    assert first_res.status_code == status.HTTP_200_OK
    assert second_res.status_code == status.HTTP_409_CONFLICT
    assert second_res.json()["error_code"] == "REQUEST_IN_PROGRESS"


@pytest.mark.asyncio
async def test_issue_218_confirm_race_ac3_calendar_event_id_is_the_only_google_event(monkeypatch, logged_in_user):
    """
    issue-218-confirm-race AC3：兩個確認幾乎同時送到 → Google 只建立一個事件，
    資料庫裡任務的 calendar_event_id 就是那個事件的編號。
    """
    from core.database import db
    import services.google.calendar_service as google_calendar

    slots = [{"start": "2030-01-01T09:00:00Z", "end": "2030-01-01T10:00:00Z"}]
    await db.manual_tasks.insert_one({
        "_id": "t1", "user_id": "test_user_123", "title": "任務一", "status": "To Do",
        "priority": "High", "duration": 30, "due_date": None, "sort_order": None, "calendar_event_id": None,
    })

    async def suggest_free_slots(user_id):
        return slots

    google_calls = []

    async def fake_token(clerk_id):
        return "token", "primary"

    async def fake_create_event(access_token, calendar_id, title, start, end, **_kwargs):
        google_calls.append(title)
        return {"id": f"event-{len(google_calls)}"}

    monkeypatch.setattr(schedule_router, "get_free_slots_for_user", suggest_free_slots)
    monkeypatch.setattr(google_calendar, "_get_access_token_and_primary_calendar_id", fake_token)
    monkeypatch.setattr(google_calendar, "create_calendar_event", fake_create_event)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        await _confirm_twice_while_first_is_checking_free_slots(ac, monkeypatch, slots)

    assert len(google_calls) == 1
    doc = await db.manual_tasks.find_one({"_id": "t1"})
    assert doc["calendar_event_id"] == "event-1"


async def _seed_two_manual_tasks():
    from core.database import db
    for task_id in ("t1", "t2"):
        await db.manual_tasks.insert_one({
            "_id": task_id, "user_id": "test_user_123", "title": f"任務{task_id}", "status": "To Do",
            "priority": "High", "duration": 30, "due_date": None, "sort_order": None, "calendar_event_id": None,
        })


def _fake_google(monkeypatch, on_first_create=None):
    """假的 Google：記下每次建立（標題與時段）與刪除（事件編號）；建立的事件編號依序是 event-1、event-2…。"""
    import services.google.calendar_service as google_calendar

    slots = [{"start": "2030-01-01T09:00:00Z", "end": "2030-01-01T12:00:00Z"}]
    state = {"created": [], "times": [], "deleted": []}

    async def fake_slots(user_id):
        return slots

    async def fake_token(clerk_id):
        return "token", "primary"

    async def fake_create_event(access_token, calendar_id, title, start, end, **_kwargs):
        state["created"].append(title)
        state["times"].append((title, start, end))
        event_id = f"event-{len(state['created'])}"
        if len(state["created"]) == 1 and on_first_create:
            await on_first_create()
        return {"id": event_id}

    async def fake_delete_event(access_token, calendar_id, event_id, **_kwargs):
        state["deleted"].append(event_id)

    monkeypatch.setattr(schedule_router, "get_free_slots_for_user", fake_slots)
    monkeypatch.setattr(google_calendar, "_get_access_token_and_primary_calendar_id", fake_token)
    monkeypatch.setattr(google_calendar, "create_calendar_event", fake_create_event)
    monkeypatch.setattr(google_calendar, "delete_calendar_event", fake_delete_event)
    return state


@pytest.mark.asyncio
async def test_issue_221_overlap_confirm_ac1_second_tab_cannot_suggest_or_confirm_while_first_confirm_is_writing(monkeypatch, logged_in_user):
    """
    issue-221-overlap-confirm AC1：分頁 A 確認還在建立 Google 事件時，分頁 B 產生建議並確認 →
    每個任務在 Google 只建立一個事件，任務的 calendar_event_id 是那個事件的編號；分頁 B 的兩個請求都回 409 REQUEST_IN_PROGRESS。
    """
    from core.database import db

    await _seed_two_manual_tasks()
    tab_b = {}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        async def tab_b_suggests_and_confirms():
            tab_b["suggest"] = await ac.post("/schedule/suggest", json={})
            tab_b["confirm"] = await ac.post("/schedule/confirm", json={"suggestion_id": "tab-b-id"})

        google = _fake_google(monkeypatch, on_first_create=tab_b_suggests_and_confirms)
        tab_a_suggest = await ac.post("/schedule/suggest", json={})
        assert tab_a_suggest.status_code == status.HTTP_200_OK
        tab_a_res = await ac.post("/schedule/confirm", json={"suggestion_id": tab_a_suggest.json()["suggestion_id"]})

    assert tab_a_res.status_code == status.HTTP_200_OK
    assert sorted(google["created"]) == ["任務t1", "任務t2"]
    assert tab_b["suggest"].status_code == status.HTTP_409_CONFLICT
    assert tab_b["suggest"].json()["error_code"] == "REQUEST_IN_PROGRESS"
    assert tab_b["confirm"].status_code == status.HTTP_409_CONFLICT
    assert tab_b["confirm"].json()["error_code"] == "REQUEST_IN_PROGRESS"
    event_ids = {t["_id"]: t["calendar_event_id"] async for t in db.manual_tasks.find({})}
    assert sorted(event_ids.values()) == ["event-1", "event-2"]
    assert google["deleted"] == []


@pytest.mark.asyncio
async def test_issue_221_overlap_confirm_ac13_when_lock_fails_second_write_back_is_rejected_and_its_event_deleted(monkeypatch, logged_in_user):
    """
    issue-221-overlap-confirm AC13：鎖失效（兩個確認都拿得到鎖）、兩個確認寫回同一個手動任務 →
    calendar_event_id 是先寫回的事件編號；後寫回的 Google 事件被刪掉；後寫回的確認把這個任務列在 failed，原因是任務已經排入行事曆。
    """
    from contextlib import asynccontextmanager
    from core.database import db

    await db.manual_tasks.insert_one({
        "_id": "t1", "user_id": "test_user_123", "title": "任務t1", "status": "To Do",
        "priority": "High", "duration": 30, "due_date": None, "sort_order": None, "calendar_event_id": None,
    })

    @asynccontextmanager
    async def no_lock(user_id):
        yield

    monkeypatch.setattr(schedule_router, "_schedule_lock", no_lock)
    tab_b = {}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        async def tab_b_suggests_and_confirms():
            # 分頁 B 的事件是 event-2，先寫回
            tab_b_suggest = await ac.post("/schedule/suggest", json={})
            assert tab_b_suggest.status_code == status.HTTP_200_OK
            tab_b["confirm"] = await ac.post("/schedule/confirm", json={"suggestion_id": tab_b_suggest.json()["suggestion_id"]})

        google = _fake_google(monkeypatch, on_first_create=tab_b_suggests_and_confirms)
        tab_a_suggest = await ac.post("/schedule/suggest", json={})
        assert tab_a_suggest.status_code == status.HTTP_200_OK
        tab_a_res = await ac.post("/schedule/confirm", json={"suggestion_id": tab_a_suggest.json()["suggestion_id"]})

    assert tab_b["confirm"].json()["confirmed"][0]["calendar_event_id"] == "event-2"
    assert (await db.manual_tasks.find_one({"_id": "t1"}))["calendar_event_id"] == "event-2"
    assert google["deleted"] == ["event-1"]
    body = tab_a_res.json()
    assert body["confirmed"] == []
    assert [(f["task_id"], f["reason"], f["error_code"]) for f in body["failed"]] == [("manual:t1", "任務已經排入行事曆", None)]


@pytest.mark.asyncio
async def test_issue_246_done_during_confirm_ac1_task_marked_done_mid_confirm_is_not_left_on_calendar(monkeypatch, logged_in_user):
    """
    issue-246-done-during-confirm AC1：確認排程寫入途中、還沒寫到手動任務 X 時，使用者把 X 標記完成 →
    X 沒有事件編號與排程時段、Google 建立的事件被刪掉、failed 是任務已經完成（error_code 是 null）、confirmed 是空的。
    """
    from core.database import db

    await db.manual_tasks.insert_one({
        "_id": "x", "user_id": "test_user_123", "title": "任務x", "status": "To Do",
        "priority": "High", "duration": 30, "due_date": None, "sort_order": None, "calendar_event_id": None,
    })

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        async def tab_b_marks_done():
            res = await ac.patch("/schedule/tasks/done", json={"task_id": "manual:x", "done": True})
            assert res.status_code == status.HTTP_200_OK

        google = _fake_google(monkeypatch, on_first_create=tab_b_marks_done)
        suggestion = await ac.post("/schedule/suggest", json={})
        assert suggestion.status_code == status.HTTP_200_OK
        res = await ac.post("/schedule/confirm", json={"suggestion_id": suggestion.json()["suggestion_id"]})

    task = await db.manual_tasks.find_one({"_id": "x"})
    assert task["status"] == "Done"
    assert task["calendar_event_id"] is None and task.get("scheduled_start") is None
    assert google["deleted"] == ["event-1"]
    body = res.json()
    assert body["confirmed"] == []
    assert [(f["task_id"], f["reason"], f["error_code"]) for f in body["failed"]] == [("manual:x", "任務已經完成", None)]


# ---------- issue-223-tab-suggestion：確認只寫入帶來的那份建議 ----------

async def _suggest(ac, preferences=None):
    res = await ac.post("/schedule/suggest", json=preferences or {})
    assert res.status_code == status.HTTP_200_OK
    return res.json()


async def _seed_task(task_id):
    await db.manual_tasks.insert_one({
        "_id": task_id, "user_id": USER, "title": f"任務{task_id}", "status": "To Do",
        "priority": "High", "duration": 30, "due_date": None, "sort_order": None, "calendar_event_id": None,
    })


def _shown_times(suggestion):
    """建議畫面上的 (標題, 開始, 結束)，格式和寫入 Google 時相同。"""
    return sorted((t["title"], t["start"], t["end"]) for t in suggestion["scheduled"])


@pytest.mark.asyncio
async def test_issue_223_tab_suggestion_ac1_confirming_the_older_suggestion_does_not_write_the_newer_one(monkeypatch, logged_in_user):
    """
    issue-223-tab-suggestion AC1（重現 bug）：產生建議 X、再產生建議 Y 後，帶 X 的編號確認 → 409 SUGGESTION_EXPIRED、不建立事件；
    接著帶 Y 的編號確認，建立的事件就是 Y 的 scheduled。
    """
    await _seed_task("t1")
    google = _fake_google(monkeypatch)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        suggestion_x = await _suggest(ac)
        await _seed_task("t2")
        suggestion_y = await _suggest(ac)
        assert [s["task_id"] for s in suggestion_x["scheduled"]] != [s["task_id"] for s in suggestion_y["scheduled"]]

        confirm_x = await ac.post("/schedule/confirm", json={"suggestion_id": suggestion_x.get("suggestion_id", "x")})
        created_after_x = list(google["created"])
        confirm_y = await ac.post("/schedule/confirm", json={"suggestion_id": suggestion_y.get("suggestion_id", "y")})

    assert confirm_x.status_code == status.HTTP_409_CONFLICT
    assert confirm_x.json()["error_code"] == "SUGGESTION_EXPIRED"
    assert created_after_x == []
    assert confirm_y.status_code == status.HTTP_200_OK
    assert sorted(google["times"]) == _shown_times(suggestion_y)


@pytest.mark.asyncio
async def test_issue_223_tab_suggestion_ac2_confirm_with_latest_id_writes_that_suggestion(monkeypatch, logged_in_user):
    """issue-223-tab-suggestion AC2：帶最新那份快照的編號確認 → 200，建立的事件就是那份建議的 scheduled。"""
    await _seed_task("t1")
    google = _fake_google(monkeypatch)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        suggestion = await _suggest(ac)
        res = await ac.post("/schedule/confirm", json={"suggestion_id": suggestion["suggestion_id"]})

    assert res.status_code == status.HTTP_200_OK
    assert [c["task_id"] for c in res.json()["confirmed"]] == [s["task_id"] for s in suggestion["scheduled"]]
    assert google["times"] == _shown_times(suggestion)


@pytest.mark.asyncio
async def test_issue_223_tab_suggestion_ac3_no_snapshot_or_unknown_id_is_409(monkeypatch, logged_in_user):
    """issue-223-tab-suggestion AC3：沒產生過建議、建議已過期 → 409 SUGGESTION_EXPIRED、原本的 detail，不建立事件。"""
    await _seed_task("t1")
    google = _fake_google(monkeypatch)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        never_suggested = await ac.post("/schedule/confirm", json={"suggestion_id": "never"})
        suggestion = await _suggest(ac)
        await cache.cache_delete(schedule_router._suggestion_snapshot_key(USER))  # 等同快照過期
        expired = await ac.post("/schedule/confirm", json={"suggestion_id": suggestion["suggestion_id"]})

    for res in (never_suggested, expired):
        assert res.status_code == status.HTTP_409_CONFLICT
        assert res.json() == {"detail": "排程建議已過期，請重新產生", "error_code": "SUGGESTION_EXPIRED"}
    assert google["created"] == []


@pytest.mark.asyncio
async def test_issue_223_tab_suggestion_ac3_confirming_the_same_id_twice_second_is_409(monkeypatch, logged_in_user):
    """issue-223-tab-suggestion AC3：同一個編號確認第二次 → 409，只建立一次事件。"""
    await _seed_task("t1")
    google = _fake_google(monkeypatch)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        suggestion = await _suggest(ac)
        body = {"suggestion_id": suggestion["suggestion_id"]}
        first = await ac.post("/schedule/confirm", json=body)
        second = await ac.post("/schedule/confirm", json=body)

    assert first.status_code == status.HTTP_200_OK
    assert second.status_code == status.HTTP_409_CONFLICT
    assert second.json()["error_code"] == "SUGGESTION_EXPIRED"
    assert google["created"] == ["任務t1"]


@pytest.mark.asyncio
async def test_issue_223_tab_suggestion_ac3_another_users_id_is_409_and_both_can_still_confirm_their_own(monkeypatch, logged_in_user, login_as):
    """issue-223-tab-suggestion AC3：P 帶 Q 的編號 → 409，不建立事件；之後 P、Q 各自帶自己的編號都回 200。"""
    for task_id, owner in (("p1", "user_p"), ("q1", "user_q")):
        await db.manual_tasks.insert_one({
            "_id": task_id, "user_id": owner, "title": f"任務{task_id}", "status": "To Do",
            "priority": "High", "duration": 30, "due_date": None, "sort_order": None, "calendar_event_id": None,
        })
    google = _fake_google(monkeypatch)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        login_as("user_p")
        suggestion_p = await _suggest(ac)
        login_as("user_q")
        suggestion_q = await _suggest(ac)

        login_as("user_p")
        crossed = await ac.post("/schedule/confirm", json={"suggestion_id": suggestion_q["suggestion_id"]})
        created_after_crossed = list(google["created"])
        p_res = await ac.post("/schedule/confirm", json={"suggestion_id": suggestion_p["suggestion_id"]})
        login_as("user_q")
        q_res = await ac.post("/schedule/confirm", json={"suggestion_id": suggestion_q["suggestion_id"]})

    assert crossed.status_code == status.HTTP_409_CONFLICT
    assert crossed.json()["error_code"] == "SUGGESTION_EXPIRED"
    assert created_after_crossed == []
    assert p_res.status_code == status.HTTP_200_OK
    assert q_res.status_code == status.HTTP_200_OK
    assert sorted(google["created"]) == ["任務p1", "任務q1"]


@pytest.mark.asyncio
async def test_issue_223_tab_suggestion_ac3_wrong_id_leaves_the_latest_snapshot_untouched(monkeypatch, logged_in_user):
    """issue-223-tab-suggestion AC3：帶 64 個字元、和快照不同的編號 → 409，快照內容與有效時間不變，之後帶正確編號回 200、建立的事件和快照相同。"""
    await _seed_task("t1")
    google = _fake_google(monkeypatch)
    key = schedule_router._suggestion_snapshot_key(USER)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        suggestion = await _suggest(ac)
        before = (await cache.cache_get(key), cache._memory_store[key][0])
        wrong = await ac.post("/schedule/confirm", json={"suggestion_id": "z" * 64})
        after = (await cache.cache_get(key), cache._memory_store[key][0])
        right = await ac.post("/schedule/confirm", json={"suggestion_id": suggestion["suggestion_id"]})

    assert wrong.status_code == status.HTTP_409_CONFLICT
    assert wrong.json()["error_code"] == "SUGGESTION_EXPIRED"
    assert after == before
    assert right.status_code == status.HTTP_200_OK
    assert google["created"] == ["任務t1"]


@pytest.mark.parametrize("body", [None, {}, {"suggestion_id": ""}, {"suggestion_id": "a" * 65}, {"suggestion_id": 123}],
                         ids=["no-body", "no-id", "empty", "65-chars", "number"])
@pytest.mark.asyncio
async def test_issue_223_tab_suggestion_ac4_malformed_request_is_422_and_writes_nothing(monkeypatch, logged_in_user, body):
    """issue-223-tab-suggestion AC4：沒帶 body、沒帶編號或編號不是 1 到 64 個字元的字串 → 422 VALIDATION_ERROR、不建立事件；之後帶正確編號回 200。"""
    await _seed_task("t1")
    google = _fake_google(monkeypatch)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        suggestion = await _suggest(ac)
        bad = await (ac.post("/schedule/confirm") if body is None else ac.post("/schedule/confirm", json=body))
        created_after_bad = list(google["created"])
        good = await ac.post("/schedule/confirm", json={"suggestion_id": suggestion["suggestion_id"]})

    assert bad.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert bad.json()["error_code"] == "VALIDATION_ERROR"
    assert created_after_bad == []
    assert good.status_code == status.HTTP_200_OK


@pytest.mark.asyncio
async def test_issue_223_tab_suggestion_ac4_one_character_id_passes_format_check(monkeypatch, logged_in_user):
    """issue-223-tab-suggestion AC4：1 個字元的編號通過格式檢查，回 409 SUGGESTION_EXPIRED 而不是 422。"""
    google = _fake_google(monkeypatch)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.post("/schedule/confirm", json={"suggestion_id": "a"})

    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.json()["error_code"] == "SUGGESTION_EXPIRED"
    assert google["created"] == []


@pytest.mark.asyncio
async def test_issue_223_tab_suggestion_ac7_every_suggestion_has_a_different_id(monkeypatch, logged_in_user):
    """issue-223-tab-suggestion AC7：同一個使用者連續產生兩次建議，suggestion_id 不同。"""
    _fake_google(monkeypatch)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        first = await _suggest(ac)
        second = await _suggest(ac)

    assert first["suggestion_id"] and second["suggestion_id"]
    assert first["suggestion_id"] != second["suggestion_id"]


@pytest.mark.asyncio
async def test_issue_223_tab_suggestion_ac10_when_lock_fails_two_confirms_with_same_id_create_one_event(monkeypatch, logged_in_user):
    """issue-223-tab-suggestion AC10：鎖失效，兩個帶同一個編號的確認同時送到 → 只有一個建立事件，另一個回 409 SUGGESTION_EXPIRED。"""
    from contextlib import asynccontextmanager

    await _seed_task("t1")

    @asynccontextmanager
    async def no_lock(user_id):
        yield

    monkeypatch.setattr(schedule_router, "_schedule_lock", no_lock)
    second = {}
    google = _fake_google(monkeypatch)
    slots = [{"start": "2030-01-01T09:00:00Z", "end": "2030-01-01T12:00:00Z"}]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        suggestion = await _suggest(ac)
        body = {"suggestion_id": suggestion["suggestion_id"]}

        async def free_slots_during_first_confirm(user_id):
            if "res" not in second:
                second["res"] = None
                second["res"] = await ac.post("/schedule/confirm", json=body)
            return slots

        monkeypatch.setattr(schedule_router, "get_free_slots_for_user", free_slots_during_first_confirm)
        first = await ac.post("/schedule/confirm", json=body)

    assert first.status_code == status.HTTP_200_OK
    assert second["res"].status_code == status.HTTP_409_CONFLICT
    assert second["res"].json()["error_code"] == "SUGGESTION_EXPIRED"
    assert google["created"] == ["任務t1"]


# ---------- issue-238-task-fields-changed：確認時有變化就不寫入，再拿到調整後的建議 ----------

class _Calendar:
    """假的 Google 日曆：slots 可以在測試中途改；written 記下寫入的建議項目。"""

    def __init__(self):
        self.slots = [{"start": "2030-01-01T09:00:00Z", "end": "2030-01-01T18:00:00Z"}]
        self.written = []


@pytest.fixture
def calendar(monkeypatch):
    fake = _Calendar()

    async def free_slots(user_id):
        return list(fake.slots)

    async def create_events(user_id, scheduled):
        fake.written.extend(scheduled)
        return {
            "confirmed": [{"task_id": i["task_id"], "title": i["title"], "calendar_event_id": f"ev-{n}"} for n, i in enumerate(scheduled)],
            "failed": [],
        }

    monkeypatch.setattr(schedule_router, "get_free_slots_for_user", free_slots)
    monkeypatch.setattr(schedule_router, "create_calendar_events_for_scheduled_tasks", create_events)
    return fake


async def _seed_ordered_task(task_id, duration=60, sort_order=0):
    """同優先序、依 sort_order 排：數字小的先排。"""
    await db.manual_tasks.insert_one({
        "_id": task_id, "user_id": USER, "title": f"任務{task_id}", "status": "To Do",
        "priority": "High", "duration": duration, "due_date": None, "sort_order": sort_order, "calendar_event_id": None,
    })


def _by_id(suggestion):
    return {item["task_id"]: item for item in suggestion["scheduled"]}


def _span(item):
    return (item["start"], item["end"])


async def _confirm(ac, suggestion):
    return await ac.post("/schedule/confirm", json={"suggestion_id": suggestion["suggestion_id"]})


async def _adjusted(ac, suggestion):
    res = await ac.post("/schedule/suggest", json={"base_suggestion_id": suggestion["suggestion_id"]})
    assert res.status_code == status.HTTP_200_OK
    return res.json()


@pytest.mark.asyncio
async def test_issue_238_ac1_changed_duration_writes_nothing_and_adjusted_suggestion_moves_only_that_task(calendar, logged_in_user):
    """
    issue-238-task-fields-changed AC1（重現 bug）：X 的時長在別的分頁改成 180 分 → 確認回 409 SUGGESTION_OUTDATED、沒有建立事件；
    帶原編號產生的建議裡 X 是 180 分、標 adjusted，B 的時段和原建議相同、不標記。
    """
    await _seed_ordered_task("x", 60, 0)
    await _seed_ordered_task("b", 60, 1)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        original = await _suggest(ac)
        patch = await ac.patch("/schedule/tasks/fields", json={"task_id": "manual:x", "duration": 180})
        assert patch.status_code == status.HTTP_200_OK
        confirm = await _confirm(ac, original)
        adjusted = await _adjusted(ac, original)

    assert confirm.status_code == status.HTTP_409_CONFLICT
    assert confirm.json()["error_code"] == "SUGGESTION_OUTDATED"
    assert calendar.written == []
    shown = _by_id(adjusted)
    assert to_utc_datetime(shown["manual:x"]["end"]) - to_utc_datetime(shown["manual:x"]["start"]) == timedelta(minutes=180)
    assert shown["manual:x"]["change"] == "adjusted"
    original_x = _by_id(original)["manual:x"]
    assert (shown["manual:x"]["previous_start"], shown["manual:x"]["previous_end"]) == _span(original_x)
    assert shown["manual:b"]["previous_start"] is None and shown["manual:b"]["previous_end"] is None
    assert _span(shown["manual:b"]) == _span(_by_id(original)["manual:b"])
    assert shown["manual:b"]["change"] is None
    assert adjusted["removed"] == []
    assert adjusted["dropped"] == []
    assert adjusted["rebuilt"] is False


@pytest.mark.asyncio
async def test_issue_238_ac2_new_task_is_added_and_existing_tasks_stay(calendar, logged_in_user):
    """issue-238-task-fields-changed AC2：建議產生後新增一個任務 → 確認回 409、不寫入；調整後的建議加入新任務標 added，原本的任務時段不變。"""
    await _seed_ordered_task("a", 60, 0)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        original = await _suggest(ac)
        await _seed_ordered_task("new", 60, 1)
        confirm = await _confirm(ac, original)
        adjusted = await _adjusted(ac, original)

    assert confirm.status_code == status.HTTP_409_CONFLICT
    assert calendar.written == []
    shown = _by_id(adjusted)
    assert shown["manual:new"]["change"] == "added"
    assert _span(shown["manual:a"]) == _span(_by_id(original)["manual:a"])
    assert shown["manual:a"]["change"] is None


@pytest.mark.asyncio
async def test_issue_238_ac3_deleted_task_is_listed_as_removed(calendar, logged_in_user):
    """issue-238-task-fields-changed AC3：建議裡的任務被刪除 → 409、不寫入；調整後的建議沒有它，removed 列出它的名稱。"""
    await _seed_ordered_task("a", 60, 0)
    await _seed_ordered_task("gone", 60, 1)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        original = await _suggest(ac)
        await db.manual_tasks.delete_one({"_id": "gone"})
        confirm = await _confirm(ac, original)
        adjusted = await _adjusted(ac, original)

    assert confirm.status_code == status.HTTP_409_CONFLICT
    assert calendar.written == []
    assert adjusted["removed"] == [{"task_id": "manual:gone", "title": "任務gone"}]
    assert "manual:gone" not in _by_id(adjusted)


@pytest.mark.asyncio
async def test_issue_238_ac4_slot_taken_by_new_calendar_event_writes_nothing(calendar, logged_in_user):
    """issue-238-task-fields-changed AC4：建議裡一筆的時段被 Google 日曆上的新行程占用 → 409、沒有建立事件。"""
    await _seed_ordered_task("a", 60, 0)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        original = await _suggest(ac)
        calendar.slots = [{"start": "2030-01-01T10:00:00Z", "end": "2030-01-01T18:00:00Z"}]
        confirm = await _confirm(ac, original)

    assert confirm.status_code == status.HTTP_409_CONFLICT
    assert confirm.json()["error_code"] == "SUGGESTION_OUTDATED"
    assert calendar.written == []


@pytest.mark.asyncio
async def test_issue_238_ac5_adjusted_suggestion_confirms_when_nothing_changed_and_outdates_again_when_changed(calendar, logged_in_user):
    """
    issue-238-task-fields-changed AC5：調整後的建議再確認，沒有新的變化就照調整後的時段全部寫入；
    又有新的變化時再回 409，再拿到一次調整後的建議。
    """
    await _seed_ordered_task("x", 60, 0)
    await _seed_ordered_task("b", 60, 1)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        original = await _suggest(ac)
        await ac.patch("/schedule/tasks/fields", json={"task_id": "manual:x", "duration": 180})
        await _confirm(ac, original)
        adjusted = await _adjusted(ac, original)

        await db.manual_tasks.update_one({"_id": "b"}, {"$set": {"duration": 120}})
        outdated_again = await _confirm(ac, adjusted)
        adjusted_again = await _adjusted(ac, adjusted)
        assert calendar.written == []

        confirmed = await _confirm(ac, adjusted_again)

    assert outdated_again.status_code == status.HTTP_409_CONFLICT
    assert _by_id(adjusted_again)["manual:b"]["change"] == "adjusted"
    assert confirmed.status_code == status.HTTP_200_OK
    written = {w["task_id"]: (w["start"], w["end"]) for w in calendar.written}
    assert written == {i["task_id"]: (to_utc_datetime(i["start"]), to_utc_datetime(i["end"])) for i in adjusted_again["scheduled"]}


@pytest.mark.asyncio
async def test_issue_238_ac6_replaced_suggestion_is_rebuilt_in_full(calendar, logged_in_user):
    """issue-238-task-fields-changed AC6：確認回 409 後，別的分頁產生了新建議 → 帶原編號要求調整，拿到整份重新產生的建議（rebuilt 是 true，沒有標記）。"""
    await _seed_ordered_task("x", 60, 0)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        original = await _suggest(ac)
        await ac.patch("/schedule/tasks/fields", json={"task_id": "manual:x", "duration": 120})
        await _confirm(ac, original)
        other_tab = await _suggest(ac)
        rebuilt = await _adjusted(ac, original)

    assert rebuilt["rebuilt"] is True
    assert rebuilt["suggestion_id"] not in (original["suggestion_id"], other_tab["suggestion_id"])
    assert all(item["change"] is None for item in rebuilt["scheduled"])
    assert rebuilt["removed"] == []


@pytest.mark.asyncio
async def test_issue_238_ac7_unrelated_calendar_changes_still_write_everything(calendar, logged_in_user):
    """issue-238-task-fields-changed AC7：Google 日曆多出一段沒和建議重疊的空檔 → 確認不回 409，每一筆照原時段建立。"""
    await _seed_ordered_task("a", 60, 0)
    await _seed_ordered_task("b", 60, 1)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        original = await _suggest(ac)
        calendar.slots.append({"start": "2030-01-02T09:00:00Z", "end": "2030-01-02T12:00:00Z"})
        confirm = await _confirm(ac, original)

    assert confirm.status_code == status.HTTP_200_OK
    assert sorted(w["task_id"] for w in calendar.written) == ["manual:a", "manual:b"]
    assert {w["task_id"]: (w["start"], w["end"]) for w in calendar.written} == \
        {i["task_id"]: (to_utc_datetime(i["start"]), to_utc_datetime(i["end"])) for i in original["scheduled"]}


@pytest.mark.asyncio
async def test_issue_238_ac7_deleting_an_unscheduled_task_still_writes_everything(calendar, logged_in_user):
    """issue-238-task-fields-changed AC7：「無法排入」清單裡的任務被刪除 → 確認不回 409，建議裡每一筆照原時段建立。"""
    calendar.slots = [{"start": "2030-01-01T09:00:00Z", "end": "2030-01-01T10:00:00Z"}]
    await _seed_ordered_task("a", 60, 0)
    await _seed_ordered_task("nofit", 60, 1)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        original = await _suggest(ac)
        assert [u["task_id"] for u in original["unscheduled"]] == ["manual:nofit"]
        await db.manual_tasks.delete_one({"_id": "nofit"})
        confirm = await _confirm(ac, original)

    assert confirm.status_code == status.HTTP_200_OK
    assert [w["task_id"] for w in calendar.written] == ["manual:a"]


@pytest.mark.asyncio
async def test_issue_238_ac13_adjusted_suggestion_reads_changes_made_after_the_409(calendar, logged_in_user):
    """issue-238-task-fields-changed AC13：確認回 409 之後、要求調整後的建議之前又新增一個任務 → 調整後的建議也包含它。"""
    await _seed_ordered_task("x", 60, 0)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        original = await _suggest(ac)
        await ac.patch("/schedule/tasks/fields", json={"task_id": "manual:x", "duration": 120})
        await _confirm(ac, original)
        await _seed_ordered_task("later", 60, 1)
        adjusted = await _adjusted(ac, original)

    assert _by_id(adjusted)["manual:later"]["change"] == "added"


@pytest.mark.parametrize("base_suggestion_id", ["", "x" * 65, 123])
@pytest.mark.asyncio
async def test_issue_238_ac14_invalid_base_suggestion_id_is_422(calendar, logged_in_user, base_suggestion_id):
    """issue-238-task-fields-changed AC14：base_suggestion_id 是空字串、65 個字元、數字 → 422。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.post("/schedule/suggest", json={"base_suggestion_id": base_suggestion_id})

    assert res.status_code == 422


@pytest.mark.asyncio
async def test_issue_238_ac8_task_that_no_longer_fits_is_listed_as_dropped_with_reason(calendar, logged_in_user):
    """issue-238-task-fields-changed AC8：原本在建議裡、重排後放不下的任務 → dropped 列出 task_id、title、原因，scheduled 沒有它。"""
    calendar.slots = [{"start": "2030-01-01T09:00:00Z", "end": "2030-01-01T11:00:00Z"}]
    await _seed_ordered_task("x", 60, 0)
    await _seed_ordered_task("b", 60, 1)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        original = await _suggest(ac)
        await ac.patch("/schedule/tasks/fields", json={"task_id": "manual:x", "duration": 120})
        adjusted = await _adjusted(ac, original)

    assert adjusted["dropped"] == [{"task_id": "manual:x", "title": "任務x", "reason": "沒有足夠的空檔可以安排"}]
    assert "manual:x" not in _by_id(adjusted)


# ---------- issue-256-stage-order：完成按鈕取消完成時，後面已排程的階段一起改回未排程 ----------

from tests.integration import stage_release_fakes as stage_fakes
from tests.integration.stage_release_fakes import google, google_http_503  # noqa: F401  (fixture)


async def _patch_done(task_id, done):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        return await ac.patch("/schedule/tasks/done", json={"task_id": f"manual:{task_id}", "done": done})


@pytest.mark.asyncio
async def test_issue_256_stage_order_ac2_unmarking_done_releases_the_scheduled_stages_after_it(google, logged_in_user):
    """issue-256-stage-order AC2：階段 1 已完成、沒有事件編號，階段 2、3 已排程，PATCH /schedule/tasks/done 把階段 1 改成未完成 → 成功，階段 2、3 的事件刪除、編號與時段清掉，released_stages 列出它們。"""
    await stage_fakes.seed_stages(("done", None), ("todo", "ev-2"), ("todo", "ev-3"))

    res = await _patch_done("s1", False)

    assert res.status_code == status.HTTP_200_OK, res.text
    assert res.json()["done"] is False
    assert google.deleted == [["ev-2", "ev-3"]]
    assert await stage_fakes.event_ids("s2", "s3") == [None, None]
    assert (await stage_fakes.stage_doc("s1"))["status"] == "To Do"
    assert [(r["task_id"], r["stage"], r["title"]) for r in res.json()["released_stages"]] == [
        ("manual:s2", 2, "階段 s2"), ("manual:s3", 3, "階段 s3"),
    ]


@pytest.mark.asyncio
async def test_issue_256_stage_order_ac4_unmarking_done_leaves_done_and_unscheduled_later_stages_alone(google, logged_in_user):
    """issue-256-stage-order AC4：取消完成的階段後面有已排程未完成、已排程已完成、未排程的階段各一個 → 只有已排程未完成的被清掉，其他兩個的狀態、編號、時段不變。"""
    await stage_fakes.seed_stages(("done", None), ("todo", "ev-2"), ("done", "ev-3"), ("todo", None))

    res = await _patch_done("s1", False)

    assert res.status_code == status.HTTP_200_OK, res.text
    assert google.deleted == [["ev-2"]]
    assert await stage_fakes.event_ids("s2", "s3", "s4") == [None, "ev-3", None]
    assert (await stage_fakes.stage_doc("s3"))["status"] == "Done"


@pytest.mark.asyncio
async def test_issue_256_stage_order_ac7_unmarking_done_fails_without_writing_when_google_keeps_returning_503(google_http_503, logged_in_user):
    """issue-256-stage-order AC7：Google 刪除每次都回 503（含自動重試）→ PATCH 回 Google 的錯誤（502），階段仍是 Done，後面的階段保留事件編號。"""
    await stage_fakes.seed_stages(("done", None), ("todo", "ev-2"))

    res = await _patch_done("s1", False)

    assert res.status_code == 502
    assert len(google_http_503) == 3
    assert (await stage_fakes.stage_doc("s1"))["status"] == "Done"
    assert await stage_fakes.event_ids("s2") == ["ev-2"]


@pytest.mark.asyncio
async def test_issue_256_stage_order_ac8_unmarking_done_is_rejected_while_the_schedule_lock_is_taken(google, logged_in_user):
    """issue-256-stage-order AC8：排程鎖被拿走時，取消完成之後還有未完成階段的階段 → 409 REQUEST_IN_PROGRESS，不呼叫 Google，階段還是已完成；之後只有已完成的階段時照常成功。"""
    await stage_fakes.seed_stages(("done", None), ("todo", None), ("done", None))
    await stage_fakes.hold_schedule_lock()

    rejected = await _patch_done("s1", False)
    only_done_after = await _patch_done("s3", False)

    assert rejected.status_code == status.HTTP_409_CONFLICT and rejected.json()["error_code"] == "REQUEST_IN_PROGRESS"
    assert (await stage_fakes.stage_doc("s1"))["status"] == "Done"
    assert only_done_after.status_code == status.HTTP_200_OK
    assert google.deleted == []


# ---------- issue-242-edit-scheduled：用 fields、done 修改已排程的項目，Google 日曆與排程跟著更新 ----------

from core.errors import ReauthRequiredError
from crud.schedulable_items import get_all_schedulable_items
from tests.integration import scheduled_edit_fakes as edit


async def _patch_fields(task_id, **fields):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        return await ac.patch("/schedule/tasks/fields", json={"task_id": task_id, **fields})


def _unscheduled(doc):
    return doc["calendar_event_id"] is None and doc["scheduled_start"] is None and doc["scheduled_end"] is None


@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_ac1_fields_on_a_scheduled_external_item_due_date_unschedules_it(google, logged_in_user):
    """issue-242-edit-scheduled AC1：已排程的外部項目，PATCH /schedule/tasks/fields 改 due_date → 200，released 是 true；事件刪除；欄位更新；事件編號與排程時段是 null。"""
    await edit.seed_external(db.github_issues, 1)

    res = await _patch_fields("github:1", due_date="2031-01-01T00:00:00Z")

    assert res.status_code == status.HTTP_200_OK, res.text
    assert res.json()["released"] is True
    assert google.deleted == [["ev-1"]]
    doc = await db.github_issues.find_one({"id": 1})
    assert doc["due_date"] is not None and _unscheduled(doc)


@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_ac1_fields_on_a_scheduled_external_item_duration_unschedules_it(google, logged_in_user):
    """issue-242-edit-scheduled AC1：已排程的外部項目，PATCH /schedule/tasks/fields 改 duration → 200，released 是 true；事件刪除；時長更新；事件編號是 null。"""
    await edit.seed_external(db.jira_issues, "100")

    res = await _patch_fields("jira:100", duration=120)

    assert res.status_code == status.HTTP_200_OK and res.json()["released"] is True
    assert google.deleted == [["ev-1"]]
    doc = await db.jira_issues.find_one({"id": "100"})
    assert doc["duration"] == 120 and _unscheduled(doc)


@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_ac1_fields_on_a_scheduled_manual_task_unschedules_it(google, logged_in_user):
    """issue-242-edit-scheduled AC1：已排程的手動任務，PATCH /schedule/tasks/fields 改 duration → 200，released 是 true；事件刪除；事件編號與排程時段是 null。"""
    await edit.seed_task("x")

    res = await _patch_fields("manual:x", duration=180)

    assert res.status_code == status.HTTP_200_OK and res.json()["released"] is True
    assert google.deleted == [["ev-1"]]
    doc = await edit.doc("x")
    assert doc["duration"] == 180 and _unscheduled(doc)


@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_ac2_fields_with_the_platform_due_date_do_not_count_as_a_change(google, logged_in_user):
    """issue-242-edit-scheduled AC2：外部項目沒有 due_date，送和 platform_due_date 同一個時間點的 due_date → released 是 false；沒有呼叫 Google；事件編號不變。"""
    platform_due = datetime(2031, 1, 1, 8, 0, tzinfo=timezone.utc)
    await edit.seed_external(db.github_issues, 1, platform_due_date=platform_due)

    res = await _patch_fields("github:1", due_date="2031-01-01T16:00:00+08:00")

    assert res.status_code == status.HTTP_200_OK, res.text
    assert res.json()["released"] is False
    assert google.deleted == []
    assert (await db.github_issues.find_one({"id": 1}))["calendar_event_id"] == "ev-1"


@pytest.mark.parametrize("collection, item_id, composite", [
    ("manual", "x", "manual:x"), ("github", 1, "github:1"),
], ids=["manual", "external"])
@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_ac8_marking_done_before_the_event_starts_removes_the_event(google, logged_in_user, collection, item_id, composite):
    """issue-242-edit-scheduled AC8：已排程、scheduled_start 在明天的手動任務與外部項目，PATCH /schedule/tasks/done 標成完成 → 事件刪除；event_removed 是 true；事件編號是 null。"""
    if collection == "manual":
        await edit.seed_task(item_id)
    else:
        await edit.seed_external(db.github_issues, item_id)

    res = await _patch_done_composite(composite, True)

    assert res.status_code == status.HTTP_200_OK, res.text
    assert res.json()["event_removed"] is True and res.json()["released"] is False
    assert google.deleted == [["ev-1"]]
    doc = await edit.doc(item_id) if collection == "manual" else await db.github_issues.find_one({"id": item_id})
    assert _unscheduled(doc)


async def _patch_done_composite(composite_id, done):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        return await ac.patch("/schedule/tasks/done", json={"task_id": composite_id, "done": done})


@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_ac9_marking_done_after_the_event_started_keeps_the_event(google, logged_in_user):
    """issue-242-edit-scheduled AC9：scheduled_start 在昨天的手動任務，PATCH /schedule/tasks/done 標成完成 → 不呼叫 Google；event_removed 是 false；事件編號不變。"""
    await edit.seed_task("x", start=datetime.now(timezone.utc) - timedelta(days=1))

    res = await _patch_done_composite("manual:x", True)

    assert res.status_code == status.HTTP_200_OK and res.json()["event_removed"] is False
    assert google.deleted == []
    doc = await edit.doc("x")
    assert doc["status"] == "Done" and doc["calendar_event_id"] == "ev-1"


@pytest.mark.parametrize("collection, item_id, composite", [
    ("manual", "x", "manual:x"), ("github", 1, "github:1"),
], ids=["manual", "external-user-marked"])
@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_ac12_unmarking_done_on_an_item_that_still_has_an_event_unschedules_it(google, logged_in_user, collection, item_id, composite):
    """issue-242-edit-scheduled AC12：已完成、有事件編號的手動任務與外部項目（只有使用者標記完成），各自取消完成 → 事件刪除；released 是 true；事件編號是 null；項目是未完成。"""
    if collection == "manual":
        await edit.seed_task(item_id, status="Done")
    else:
        await edit.seed_external(db.github_issues, item_id, done=True)

    res = await _patch_done_composite(composite, False)

    assert res.status_code == status.HTTP_200_OK, res.text
    assert res.json()["released"] is True
    assert google.deleted == [["ev-1"]]
    if collection == "manual":
        doc = await edit.doc(item_id)
        assert doc["status"] == "To Do"
    else:
        doc = await db.github_issues.find_one({"id": item_id})
        assert doc["done"] is False
    assert _unscheduled(doc)


@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_ac13_unmarking_done_while_the_platform_reports_done_keeps_everything(google, logged_in_user):
    """issue-242-edit-scheduled AC13：外部項目平台回報完成、使用者也標記完成、有事件編號，取消完成 → 200；不呼叫 Google；released 是 false；事件編號不變；項目仍是已完成。"""
    await edit.seed_external(db.github_issues, 1, done=True, platform_status="closed")

    res = await _patch_done_composite("github:1", False)

    assert res.status_code == status.HTTP_200_OK, res.text
    assert res.json()["released"] is False
    assert google.deleted == []
    assert (await db.github_issues.find_one({"id": 1}))["calendar_event_id"] == "ev-1"
    items = {item["id"]: item for item in await get_all_schedulable_items(USER)}
    assert items["github:1"]["status"] == "Done"


@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_ac15_marking_done_with_google_reauth_required_leaves_the_item_unchanged(google, logged_in_user):
    """issue-242-edit-scheduled AC15：PATCH /schedule/tasks/done 標成完成（scheduled_start 在明天），Google 刪除回 401 → 409 REAUTH_REQUIRED；項目仍未完成，事件編號不變。"""
    google.error = ReauthRequiredError("請重新連接")
    await edit.seed_task("x")

    res = await _patch_done_composite("manual:x", True)

    assert res.status_code == 409 and res.json()["error_code"] == "REAUTH_REQUIRED"
    doc = await edit.doc("x")
    assert doc["status"] == "To Do" and doc["calendar_event_id"] == "ev-1"


@pytest.mark.parametrize("collection, item_id, composite", [
    ("manual", "x", "manual:x"), ("github", 1, "github:1"),
], ids=["manual", "external"])
@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_r5_done_and_undone_without_an_event_never_call_google(google, logged_in_user, collection, item_id, composite):
    """issue-242-edit-scheduled R5：沒有事件編號的手動任務與外部項目，PATCH /schedule/tasks/done 標記完成、再取消完成 → 都回 200；沒有呼叫 Google；released、event_removed 都是 false。"""
    if collection == "manual":
        await edit.seed_task(item_id, event_id=None)
    else:
        await edit.seed_external(db.github_issues, item_id, event_id=None)

    marked = await _patch_done_composite(composite, True)
    unmarked = await _patch_done_composite(composite, False)

    for res in (marked, unmarked):
        assert res.status_code == status.HTTP_200_OK, res.text
        assert res.json()["released"] is False and res.json()["event_removed"] is False
    assert google.deleted == []


@pytest.mark.parametrize("composite, item_id", [("manual:x", "x"), ("github:1", 1)], ids=["manual", "external"])
@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_r7_fields_without_an_event_never_call_google(google, logged_in_user, composite, item_id):
    """issue-242-edit-scheduled R7：沒有事件編號的手動任務與外部項目，PATCH /schedule/tasks/fields 改時長與截止日期 → 200；欄位已更新；沒有呼叫 Google；released 是 false。"""
    if composite.startswith("manual"):
        await edit.seed_task(item_id, event_id=None)
    else:
        await edit.seed_external(db.github_issues, item_id, event_id=None)

    res = await _patch_fields(composite, duration=120, due_date="2031-01-01T00:00:00Z")

    assert res.status_code == status.HTTP_200_OK, res.text
    assert res.json()["released"] is False
    assert google.deleted == []
    doc = await edit.doc(item_id) if composite.startswith("manual") else await db.github_issues.find_one({"id": item_id})
    assert doc["duration"] == 120 and doc["due_date"] is not None


# ---------- issue-242-sync-bell：使用者的操作也記進鈴鐺 ----------

@pytest.mark.asyncio
async def test_issue_242_sync_bell_ac10_fields_on_a_scheduled_external_item_records_a_released_notice(google, logged_in_user):
    """issue-242-sync-bell AC10：已排程的外部項目 PATCH /schedule/tasks/fields 改截止日期 → 項目的通知是改回未排程。"""
    await edit.seed_external(db.github_issues, 1)

    res = await _patch_fields("github:1", due_date="2031-01-01T00:00:00Z")

    assert res.status_code == status.HTTP_200_OK, res.text
    notice = (await db.github_issues.find_one({"id": 1}))["notice"]
    assert notice["kind"] == "released" and notice["with_released_stages"] is False


@pytest.mark.asyncio
async def test_issue_242_sync_bell_ac10_unmarking_done_on_a_manual_task_with_an_event_records_a_released_notice(google, logged_in_user):
    """issue-242-sync-bell AC10：有事件編號、已完成的手動任務 PATCH /schedule/tasks/done 取消完成 → 任務的通知是改回未排程。"""
    await edit.seed_task("x", status="Done")

    res = await _patch_done_composite("manual:x", False)

    assert res.status_code == status.HTTP_200_OK, res.text
    assert (await edit.doc("x"))["notice"]["kind"] == "released"


@pytest.mark.asyncio
async def test_issue_242_sync_bell_ac12_marking_done_before_the_event_starts_records_nothing(google, logged_in_user):
    """issue-242-sync-bell AC12：scheduled_start 在明天的任務 PATCH /schedule/tasks/done 標成完成 → 沒有通知。"""
    await edit.seed_task("x")

    res = await _patch_done_composite("manual:x", True)

    assert res.status_code == status.HTTP_200_OK, res.text
    assert "notice" not in await edit.doc("x")
