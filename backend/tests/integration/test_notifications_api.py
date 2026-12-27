"""GET /notifications、POST /notifications/dismiss：頁首鈴鐺的通知讀取與關閉（issue-242-sync-bell）。"""
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient
from httpx._transports.asgi import ASGITransport

from core.database import db
from crud.schedulable_items import make_notice, set_notice_for_composite
from main import app

USER = "test_user_123"
T0 = datetime(2030, 1, 1, 9, 0, tzinfo=timezone.utc)


async def _request(method, path, **kwargs):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        return await ac.request(method, path, **kwargs)


async def _manual(task_id, user_id=USER, title="手動任務", notice=None):
    await db.manual_tasks.insert_one({"_id": task_id, "user_id": user_id, "title": title, **({"notice": notice} if notice else {})})


async def _jira(item_id, user_id=USER, notice=None):
    await db.jira_issues.insert_one({"id": item_id, "user_id": user_id, "platform_title": "Jira 項目", **({"notice": notice} if notice else {})})


async def _moodle(item_id, user_id=USER, notice=None):
    await db.moodle_assignments.insert_one({"id": item_id, "user_id": user_id, "platform_title": "Moodle 項目", **({"notice": notice} if notice else {})})


@pytest.mark.asyncio
async def test_issue_242_sync_bell_ac15_lists_all_notices_newest_first_and_dismiss_removes_one(logged_in_user):
    """issue-242-sync-bell AC15：手動任務、Jira、Moodle 各一筆通知 → GET 回 3 筆，新的在前面，各有標題、情況、時間；關閉 Moodle 那筆回 204，再 GET 剩 2 筆。"""
    await _manual("m1", notice=make_notice("released", True, T0))
    await _jira("j1", notice=make_notice("due_changed_released", False, T0 + timedelta(hours=2)))
    await _moodle("https://m/1", notice=make_notice("platform_done_removed", False, T0 + timedelta(hours=1)))

    res = await _request("GET", "/notifications")

    assert res.status_code == 200
    body = res.json()
    assert [n["item_id"] for n in body] == ["jira:j1", "moodle:https://m/1", "manual:m1"]
    assert [n["title"] for n in body] == ["Jira 項目", "Moodle 項目", "手動任務"]
    assert [n["kind"] for n in body] == ["due_changed_released", "platform_done_removed", "released"]
    assert body[2]["with_released_stages"] is True
    assert body[1]["created_at"].startswith("2030-01-01T10:00:00")

    dismissed = await _request("POST", "/notifications/dismiss", json={"item_id": "moodle:https://m/1", "created_at": body[1]["created_at"]})

    assert dismissed.status_code == 204
    after = await _request("GET", "/notifications")
    assert [n["item_id"] for n in after.json()] == ["jira:j1", "manual:m1"]


@pytest.mark.asyncio
async def test_issue_242_sync_bell_ac15_no_notices_returns_empty_list(logged_in_user):
    """issue-242-sync-bell AC15：沒有通知時 GET 回空陣列。"""
    await _manual("m1")

    res = await _request("GET", "/notifications")

    assert res.status_code == 200 and res.json() == []


@pytest.mark.asyncio
async def test_issue_242_sync_bell_ac14_an_item_keeps_only_the_latest_notice(logged_in_user):
    """issue-242-sync-bell AC14：同一個項目先後記兩筆通知 → GET 每個項目只有一筆，時間是後面那次。"""
    await _manual("m1")
    await _jira("j1")
    await set_notice_for_composite(USER, "manual:m1", "released")
    await set_notice_for_composite(USER, "manual:m1", "stages_released")
    await db.jira_issues.update_one({"id": "j1"}, {"$set": {"notice": make_notice("due_changed_failed", False, T0)}})
    await db.jira_issues.update_one({"id": "j1"}, {"$set": {"notice": make_notice("due_changed_released", False, T0 + timedelta(days=1))}})

    body = (await _request("GET", "/notifications")).json()

    assert sorted((n["item_id"], n["kind"]) for n in body) == [
        ("jira:j1", "due_changed_released"), ("manual:m1", "stages_released"),
    ]


@pytest.mark.asyncio
async def test_issue_242_sync_bell_ac17_deleting_an_item_removes_its_notice(logged_in_user):
    """issue-242-sync-bell AC17：有通知的手動任務被刪掉、有通知的平台項目在同步時平台上已不存在 → GET 不再有這兩筆。"""
    from platforms.jira import JIRA
    from platforms.linked_account_sync import delete_missing_items

    await _manual("m1", notice=make_notice("released", False, T0))
    await _jira("j1", notice=make_notice("due_changed_released", False, T0))

    deleted = await _request("DELETE", "/manual-tasks/m1")
    await delete_missing_items(JIRA.collection, USER, "id", [])

    assert deleted.status_code in (200, 204)
    assert (await _request("GET", "/notifications")).json() == []


@pytest.mark.asyncio
async def test_issue_242_sync_bell_ac21_only_own_items_are_listed_and_dismissing_others_changes_nothing(logged_in_user):
    """issue-242-sync-bell AC21：使用者 B 有通知 → A 看不到；A 關閉 B 的項目、不存在的 id 都回 204，B 的通知還在。"""
    await _manual("other", user_id="user-b", notice=make_notice("released", False, T0))

    mine = await _request("GET", "/notifications")
    others = await _request("POST", "/notifications/dismiss", json={"item_id": "manual:other", "created_at": T0.isoformat()})
    missing = await _request("POST", "/notifications/dismiss", json={"item_id": "manual:nope", "created_at": T0.isoformat()})

    assert mine.json() == []
    assert others.status_code == 204 and missing.status_code == 204
    assert "notice" in await db.manual_tasks.find_one({"_id": "other"})


@pytest.mark.asyncio
@pytest.mark.parametrize("item_id", ["no-prefix", "unknown:1", "github:not-a-number"])
async def test_issue_242_sync_bell_ac21_malformed_item_id_is_400(logged_in_user, item_id):
    """issue-242-sync-bell AC21：關閉時 item_id 沒有前綴、前綴不認得、id 型別不對 → 400 INVALID_REQUEST。"""
    res = await _request("POST", "/notifications/dismiss", json={"item_id": item_id, "created_at": T0.isoformat()})

    assert res.status_code == 400 and res.json()["error_code"] == "INVALID_REQUEST"


@pytest.mark.asyncio
async def test_issue_242_sync_bell_ac21_requires_login():
    """issue-242-sync-bell AC21：沒有登入時讀取、關閉都回 401。"""
    got = await _request("GET", "/notifications")
    dismissed = await _request("POST", "/notifications/dismiss", json={"item_id": "manual:x", "created_at": T0.isoformat()})

    assert got.status_code == 401 and dismissed.status_code == 401


@pytest.mark.asyncio
async def test_issue_242_sync_bell_ac23_dismissing_an_old_notice_keeps_the_newer_one(logged_in_user):
    """issue-242-sync-bell AC23：GET 拿到項目 X 的通知時間 t1，之後 X 記了新通知，用 t1 關閉 → 回 204，X 的新通知還在。"""
    await _manual("x", notice=make_notice("released", False, T0))
    t1 = (await _request("GET", "/notifications")).json()[0]["created_at"]
    await db.manual_tasks.update_one({"_id": "x"}, {"$set": {"notice": make_notice("stages_released", False, T0 + timedelta(minutes=5))}})

    res = await _request("POST", "/notifications/dismiss", json={"item_id": "manual:x", "created_at": t1})

    assert res.status_code == 204
    body = (await _request("GET", "/notifications")).json()
    assert [n["kind"] for n in body] == ["stages_released"]
