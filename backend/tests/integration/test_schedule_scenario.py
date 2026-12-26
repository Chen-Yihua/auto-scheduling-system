"""
情境測試：透過 HTTP 讀出可排程項目、再把排程精靈的修改送回，用測試資料庫確認截止日的時區與資料一致性。
clerk_id 用這個檔案獨有的值，避免和其他測試共用的資料庫互相影響。
"""
from datetime import datetime, timezone

import pytest
from fastapi import status
from httpx import AsyncClient
from httpx._transports.asgi import ASGITransport

from main import app
from core.database import db
from core.datetimes import to_utc_datetime
from platforms.jira import JIRA, transform_jira_item
from platforms.moodle import MOODLE
import routers.schedule as schedule_router
from tests.integration.platform_http_fakes import link_account

USER_ID = "test_user_123"  # conftest 的 logged_in_user
pytestmark = pytest.mark.usefixtures("logged_in_user")
MANUAL_DUE = datetime(2030, 1, 9, 16, 0, tzinfo=timezone.utc)
GITHUB_DUE = datetime(2030, 1, 10, 20, 0, tzinfo=timezone.utc)


def _assert_utc_string(value, expected: datetime):
    """回應的時間字串要明確標示 UTC（Z 或 +00:00），而且和資料庫存的是同一個時間點。"""
    assert isinstance(value, str)
    assert value.endswith("Z") or value.endswith("+00:00"), value
    assert to_utc_datetime(value) == expected


async def _seed(ac: AsyncClient) -> str:
    create_res = await ac.post("/manual-tasks/", json={
        "title": "情境測試：排程截止日", "description": "", "status": "To Do",
        "priority": "Medium", "duration": 30, "due_date": "2030-01-09T16:00:00Z",
    })
    assert create_res.status_code == status.HTTP_201_CREATED, create_res.text
    await db.github_issues.insert_one({
        "id": 77, "user_id": USER_ID, "platform_title": "GitHub issue", "platform_status": "open",
        "due_date": GITHUB_DUE,
    })
    return create_res.json()["id"]


@pytest.mark.asyncio
async def test_schedulable_tasks_due_dates_read_from_db_are_utc():
    """AC4：GET /schedule/tasks（SchedulableTaskOut）的 due_date 從資料庫讀出後帶 UTC 時區，手動任務和外部平台項目都是，時間值和存的相同。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        task_id = await _seed(ac)
        res = await ac.get("/schedule/tasks")
    assert res.status_code == status.HTTP_200_OK, res.text

    items = {item["id"]: item for item in res.json()}
    _assert_utc_string(items[f"manual:{task_id}"]["due_date"], MANUAL_DUE)
    _assert_utc_string(items["github:77"]["due_date"], GITHUB_DUE)


@pytest.mark.asyncio
async def test_schedule_wizard_sending_due_date_back_unchanged_keeps_due_date():
    """AC8：排程精靈把 GET /schedule/tasks 回應的 due_date 原樣 PATCH 回去 → 資料庫裡的截止日不變。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        task_id = await _seed(ac)
        items = {item["id"]: item for item in (await ac.get("/schedule/tasks")).json()}

        for composite_id, expected in ((f"manual:{task_id}", MANUAL_DUE), ("github:77", GITHUB_DUE)):
            due = items[composite_id]["due_date"]
            _assert_utc_string(due, expected)
            patch_res = await ac.patch("/schedule/tasks/fields", json={
                "task_id": composite_id, "due_date": due, "duration": 45,
            })
            assert patch_res.status_code == status.HTTP_200_OK, patch_res.text

    manual = await db.manual_tasks.find_one({"_id": task_id})
    github = await db.github_issues.find_one({"user_id": USER_ID, "id": 77})
    assert manual is not None and github is not None
    assert to_utc_datetime(manual["due_date"]) == MANUAL_DUE
    assert to_utc_datetime(github["due_date"]) == GITHUB_DUE


# ---------- issue-53：使用者的值與平台的值分開存 ----------

PLATFORM_DUE = datetime(2030, 3, 1, 15, 59, tzinfo=timezone.utc)
NEW_PLATFORM_DUE = datetime(2030, 3, 8, 15, 59, tzinfo=timezone.utc)
USER_DUE = datetime(2030, 2, 1, 4, 0, tzinfo=timezone.utc)
MOODLE_ID = "https://moodle.nccu.edu.tw/mod/assign/view.php?id=7"


def _jira_raw(priority: str | None, due: str | None) -> dict:
    return {"id": "100", "key": "P-1", "fields": {
        "summary": "Jira 項目", "status": {"name": "待辦", "statusCategory": {"key": "new"}},
        "priority": {"name": priority} if priority else None, "duedate": due,
    }}


def _fetch_returns(monkeypatch, platform, items):
    async def fetch(credentials):
        return [dict(i) for i in items]

    monkeypatch.setattr(platform, "fetch_items", fetch)


async def _tasks(ac: AsyncClient) -> dict:
    res = await ac.get("/schedule/tasks")
    assert res.status_code == status.HTTP_200_OK, res.text
    return {item["id"]: item for item in res.json()}


async def _seed_synced_jira(ac: AsyncClient, monkeypatch, priority: str | None, due: str | None):
    """連結 Jira 並同步一筆項目（走真的同步流程）。"""
    await link_account("jira", {"apiKey": "key", "domain": "team.atlassian.net"})
    _fetch_returns(monkeypatch, JIRA, [transform_jira_item(_jira_raw(priority, due))])
    res = await ac.post("/jira/sync")
    assert res.status_code == status.HTTP_200_OK, res.text


@pytest.mark.asyncio
async def test_issue53_ac18_due_date_set_in_wizard_takes_effect_for_all_platforms():
    """AC18：重現步驟——在排程精靈為 GitHub、Jira、Moodle 項目設截止日並按「完成」後，/schedule/tasks 回傳的 due_date 是設定的值。"""
    await db.github_issues.insert_one({"id": 1, "user_id": USER_ID, "platform_title": "G", "platform_status": "open"})
    await db.jira_issues.insert_one({"id": "100", "user_id": USER_ID, "platform_title": "J", "platform_status": "待辦"})
    await db.moodle_assignments.insert_one({"id": MOODLE_ID, "user_id": USER_ID, "platform_title": "M", "platform_url": MOODLE_ID})
    ids = ["github:1", "jira:100", f"moodle:{MOODLE_ID}"]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        for task_id in ids:
            res = await ac.patch("/schedule/tasks/fields", json={"task_id": task_id, "due_date": "2030-12-10T04:00:00Z"})
            assert res.status_code == status.HTTP_200_OK, res.text
        items = await _tasks(ac)

    for task_id in ids:
        _assert_utc_string(items[task_id]["due_date"], datetime(2030, 12, 10, 4, 0, tzinfo=timezone.utc))


@pytest.mark.asyncio
async def test_issue53_ac20_moodle_due_date_set_by_user_survives_sync(monkeypatch):
    """AC20：Moodle 項目設了截止日後再同步一次，/schedule/tasks 回傳的 due_date 仍是使用者設定的值，平台截止日另外存。"""
    await link_account("moodle", {"username": "stu001", "password": "pw"})
    item = {"id": MOODLE_ID, "course_name": "課", "platform_title": "M", "platform_url": MOODLE_ID,
            "platform_due_date": PLATFORM_DUE}
    _fetch_returns(monkeypatch, MOODLE, [item])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        assert (await ac.post("/moodle/sync")).status_code == status.HTTP_200_OK
        task_id = f"moodle:{MOODLE_ID}"
        _assert_utc_string((await _tasks(ac))[task_id]["due_date"], PLATFORM_DUE)
        await ac.patch("/schedule/tasks/fields", json={"task_id": task_id, "due_date": "2030-02-01T04:00:00Z"})
        assert (await ac.post("/moodle/sync")).status_code == status.HTTP_200_OK
        task = (await _tasks(ac))[task_id]

    _assert_utc_string(task["due_date"], USER_DUE)
    _assert_utc_string(task["platform_due_date"], PLATFORM_DUE)


@pytest.mark.asyncio
async def test_issue53_ac23_platform_value_change_shows_up_after_sync_when_user_has_not_set(monkeypatch):
    """AC23：平台的值在同步後改變、使用者沒設時，/schedule/tasks 回傳新的平台值。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        await _seed_synced_jira(ac, monkeypatch, "High", "2030-03-01")
        first = (await _tasks(ac))["jira:100"]
        _fetch_returns(monkeypatch, JIRA, [transform_jira_item(_jira_raw("Low", "2030-03-08"))])
        assert (await ac.post("/jira/sync")).status_code == status.HTTP_200_OK
        second = (await _tasks(ac))["jira:100"]

    assert (first["priority"], second["priority"]) == ("High", "Low")
    _assert_utc_string(first["due_date"], PLATFORM_DUE)
    _assert_utc_string(second["due_date"], NEW_PLATFORM_DUE)


@pytest.mark.asyncio
async def test_issue53_ac31_wizard_finish_without_due_date_change_keeps_following_platform(monkeypatch):
    """AC31：沒改截止日、按過「完成」（PATCH 不帶 due_date）的任務，平台之後改了截止日並同步，回傳新的平台截止日。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        await _seed_synced_jira(ac, monkeypatch, "High", "2030-03-01")
        res = await ac.patch("/schedule/tasks/fields", json={"task_id": "jira:100", "duration": 45})
        assert res.status_code == status.HTTP_200_OK, res.text
        _fetch_returns(monkeypatch, JIRA, [transform_jira_item(_jira_raw("High", "2030-03-08"))])
        assert (await ac.post("/jira/sync")).status_code == status.HTTP_200_OK
        task = (await _tasks(ac))["jira:100"]

    _assert_utc_string(task["due_date"], NEW_PLATFORM_DUE)
    assert task["duration"] == 45


@pytest.mark.asyncio
async def test_issue53_ac36_reorder_within_column_keeps_following_platform_priority(monkeypatch):
    """AC36：只在同欄內調整順序（排序 API 不帶 priority）的 Jira 任務，平台之後改了優先度並同步，回傳新的平台優先度。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        await _seed_synced_jira(ac, monkeypatch, "High", None)
        res = await ac.put("/schedule/reorder", json={"items": [{"task_id": "jira:100"}]})
        assert res.status_code == status.HTTP_200_OK, res.text
        _fetch_returns(monkeypatch, JIRA, [transform_jira_item(_jira_raw("Low", None))])
        assert (await ac.post("/jira/sync")).status_code == status.HTTP_200_OK
        task = (await _tasks(ac))["jira:100"]

    assert task["priority"] == "Low"
    assert task["sort_order"] == 0


# ---------- issue-42：處理在 Google 日曆上被刪除的事件，再產生排程 ----------

FREE_DAY = [{"start": "2030-01-01T09:00:00Z", "end": "2030-01-01T18:00:00Z"}]


@pytest.fixture
def fake_google(monkeypatch):
    """假的 Google 日曆：gone 是已被刪除的事件 id；deleted 記錄被刪掉的事件。"""
    state = {"gone": set(), "deleted": []}

    async def find_removed(user_id, event_ids):
        return {event_id for event_id in event_ids if event_id in state["gone"]}

    async def delete_events(user_id, event_ids):
        state["deleted"].extend(event_ids)

    async def free_slots(user_id):
        return FREE_DAY

    async def event_ends(user_id, event_ids):
        raise AssertionError("處理後不該還有在等前一個階段事件的子任務")

    monkeypatch.setattr(schedule_router, "find_removed_calendar_events", find_removed)
    monkeypatch.setattr(schedule_router, "delete_calendar_events", delete_events)
    monkeypatch.setattr(schedule_router, "get_free_slots_for_user", free_slots)
    monkeypatch.setattr(schedule_router, "get_calendar_event_ends", event_ends)
    return state


async def _create_staged(ac: AsyncClient, event_ids: list[str | None]) -> list[str]:
    """建立一個主任務與階段，依序寫入事件 id；回傳子任務 id（依階段順序）。"""
    res = await ac.post("/manual-tasks/", json={
        "title": "期末報告", "description": "",
        "subtasks": [
            {"title": f"階段{n}", "description": "", "status": "To Do", "priority": "High", "duration": 60}
            for n in range(1, len(event_ids) + 1)
        ],
    })
    assert res.status_code == status.HTTP_201_CREATED, res.text
    subtask_ids = [s["id"] for s in res.json()["subtasks"]]
    for subtask_id, event_id in zip(subtask_ids, event_ids):
        await db.manual_tasks.update_one({"_id": subtask_id}, {"$set": {"calendar_event_id": event_id}})
    return subtask_ids


@pytest.mark.asyncio
async def test_issue42_ac1_ac10_task_with_deleted_event_can_be_rescheduled(fake_google):
    """AC1、AC10：重現步驟——任務的事件在 Google 上被刪掉 → 列在 removed-events；勾選重新排程後沒有事件編號，出現在待排清單，產生排程時照常排入。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        task_id = await _seed(ac)
        await db.manual_tasks.update_one({"_id": task_id}, {"$set": {"calendar_event_id": "ev-gone"}})
        fake_google["gone"] = {"ev-gone"}
        composite_id = f"manual:{task_id}"

        removed = (await ac.get("/schedule/removed-events")).json()
        assert [item["id"] for item in removed] == [composite_id]

        res = await ac.post("/schedule/removed-events/resolve", json={"reschedule": [composite_id], "delete": []})
        assert res.status_code == status.HTTP_200_OK, res.text
        assert res.json()["succeeded"] == [composite_id]

        items = {item["id"]: item for item in (await ac.get("/schedule/tasks")).json()}
        assert items[composite_id]["calendar_event_id"] is None

        suggestion = (await ac.post("/schedule/suggest", json={})).json()
        assert composite_id in [item["task_id"] for item in suggestion["scheduled"]]


@pytest.mark.asyncio
async def test_issue42_ac29_rescheduled_previous_stage_and_later_stage_are_scheduled_in_order(fake_google):
    """AC29：前一個階段的事件被刪除、勾選重新排程 → 後面已排入的階段一起回到待排；產生排程時依序排入，後面的在前一個之後。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        first, second = await _create_staged(ac, ["ev-1", "ev-2"])
        fake_google["gone"] = {"ev-1"}

        res = await ac.post("/schedule/removed-events/resolve", json={"reschedule": [f"manual:{first}"], "delete": []})
        assert res.status_code == status.HTTP_200_OK, res.text
        assert fake_google["deleted"] == ["ev-2"]

        scheduled = {item["task_id"]: item for item in (await ac.post("/schedule/suggest", json={})).json()["scheduled"]}
        assert to_utc_datetime(scheduled[f"manual:{second}"]["start"]) >= to_utc_datetime(scheduled[f"manual:{first}"]["end"])


@pytest.mark.asyncio
async def test_issue42_ac30_deleted_previous_stage_renumbers_later_stages_and_schedule_follows(fake_google):
    """AC30：前一個階段沒勾（被刪除）→ 後面的階段編號往前遞補，產生排程時照遞補後的順序。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        first, second, third = await _create_staged(ac, ["ev-1", None, None])
        fake_google["gone"] = {"ev-1"}

        res = await ac.post("/schedule/removed-events/resolve", json={"reschedule": [], "delete": [f"manual:{first}"]})
        assert res.status_code == status.HTTP_200_OK, res.text

        items = {item["id"]: item for item in (await ac.get("/schedule/tasks")).json()}
        assert f"manual:{first}" not in items
        assert (items[f"manual:{second}"]["stage"], items[f"manual:{third}"]["stage"]) == (1, 2)

        scheduled = {item["task_id"]: item for item in (await ac.post("/schedule/suggest", json={})).json()["scheduled"]}
        assert to_utc_datetime(scheduled[f"manual:{third}"]["start"]) >= to_utc_datetime(scheduled[f"manual:{second}"]["end"])


@pytest.mark.asyncio
async def test_schedule_wizard_empty_ac28_scheduled_task_rescheduled_returns_to_wizard_filter(fake_google):
    """AC28：確認排程後的任務經 POST /schedule/tasks/reschedule → 事件已刪、三個欄位都是 null，符合排程精靈的篩選（不是主任務、沒完成、沒有事件編號）。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        task_id = await _seed(ac)
        composite_id = f"manual:{task_id}"
        scheduled_at = datetime(2030, 1, 1, 9, 0, tzinfo=timezone.utc)
        await db.manual_tasks.update_one({"_id": task_id}, {"$set": {
            "calendar_event_id": "ev-1", "scheduled_start": scheduled_at, "scheduled_end": scheduled_at,
        }})

        before = {item["id"]: item for item in (await ac.get("/schedule/tasks")).json()}
        assert before[composite_id]["scheduled_start"] is not None

        res = await ac.post("/schedule/tasks/reschedule", json={"task_ids": [composite_id]})
        assert res.status_code == status.HTTP_200_OK, res.text
        assert res.json() == {"succeeded": [composite_id], "failed": []}

        item = {i["id"]: i for i in (await ac.get("/schedule/tasks")).json()}[composite_id]
        assert fake_google["deleted"] == ["ev-1"]
        assert item["calendar_event_id"] is None
        assert item["scheduled_start"] is None and item["scheduled_end"] is None
        assert not item["is_parent"] and item["status"] != "Done"


# ---------- issue-256-stage-order：前面的階段變成未排程時，後面的階段一起改回未排程 ----------

SCHEDULED_AT = datetime(2030, 1, 1, 9, 0, tzinfo=timezone.utc)


@pytest.fixture
def release_google(fake_google, monkeypatch):
    """階段改回未排程時刪的 Google 事件，和確認排程時寫入的項目，都記在 fake_google。"""
    import services.stage_release as stage_release

    async def delete_events(user_id, event_ids):
        fake_google["deleted"].extend(event_ids)

    async def confirm(user_id, scheduled):
        fake_google["written"] = scheduled
        return {
            "confirmed": [{"task_id": i["task_id"], "title": i["title"], "calendar_event_id": "new"} for i in scheduled],
            "failed": [],
        }

    monkeypatch.setattr(stage_release, "delete_calendar_events", delete_events)
    monkeypatch.setattr(schedule_router, "create_calendar_events_for_scheduled_tasks", confirm)
    return fake_google


async def _mark_scheduled(task_id, event_id):
    await db.manual_tasks.update_one({"_id": task_id}, {"$set": {
        "calendar_event_id": event_id, "scheduled_start": SCHEDULED_AT, "scheduled_end": SCHEDULED_AT,
    }})


@pytest.mark.asyncio
async def test_issue_256_stage_order_ac1_stage_inserted_before_scheduled_stages_is_scheduled_before_them(release_google):
    """issue-256-stage-order AC1：階段 1、2 確認排程後，在位置 1 插入新階段，再產生建議並確認 → 新階段的開始時間早於原階段 1、2，三個階段依階段順序排入。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        first, second = await _create_staged(ac, ["ev-1", "ev-2"])
        for task_id, event_id in ((first, "ev-1"), (second, "ev-2")):
            await _mark_scheduled(task_id, event_id)

        inserted = await ac.post(f"/manual-tasks/{(await db.manual_tasks.find_one({'_id': first}))['parent_id']}/subtasks", json={
            "title": "新階段", "priority": "High", "duration": 60, "position": 1,
        })
        assert inserted.status_code == status.HTTP_201_CREATED, inserted.text
        new_id = inserted.json()["subtasks"][0]["id"]
        assert release_google["deleted"] == ["ev-1", "ev-2"]

        suggestion = (await ac.post("/schedule/suggest", json={})).json()
        confirm = await ac.post("/schedule/confirm", json={"suggestion_id": suggestion["suggestion_id"]})
        assert confirm.status_code == status.HTTP_200_OK, confirm.text

    starts = {item["task_id"]: to_utc_datetime(item["start"]) for item in release_google["written"]}
    assert starts[f"manual:{new_id}"] < starts[f"manual:{first}"] < starts[f"manual:{second}"]


@pytest.mark.asyncio
async def test_issue_256_stage_order_ac19_stage_after_a_done_stage_is_scheduled_after_the_stage_that_was_unmarked(release_google):
    """issue-256-stage-order AC19：階段 1、2 已完成，階段 3 已確認排程；把階段 1 取消完成 → 階段 3 改回未排程；之後產生建議並確認，階段 3 排在階段 1 之後。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        first, second, third = await _create_staged(ac, [None, None, "ev-3"])
        await _mark_scheduled(third, "ev-3")
        for task_id in (first, second):
            res = await ac.patch("/schedule/tasks/done", json={"task_id": f"manual:{task_id}", "done": True})
            assert res.status_code == status.HTTP_200_OK, res.text

        undone = await ac.patch("/schedule/tasks/done", json={"task_id": f"manual:{first}", "done": False})
        assert undone.status_code == status.HTTP_200_OK, undone.text
        assert [r["task_id"] for r in undone.json()["released_stages"]] == [f"manual:{third}"]
        assert (await db.manual_tasks.find_one({"_id": third}))["calendar_event_id"] is None

        suggestion = (await ac.post("/schedule/suggest", json={})).json()
        confirm = await ac.post("/schedule/confirm", json={"suggestion_id": suggestion["suggestion_id"]})
        assert confirm.status_code == status.HTTP_200_OK, confirm.text

    ends_and_starts = {item["task_id"]: item for item in release_google["written"]}
    assert to_utc_datetime(ends_and_starts[f"manual:{third}"]["start"]) >= to_utc_datetime(ends_and_starts[f"manual:{first}"]["end"])
