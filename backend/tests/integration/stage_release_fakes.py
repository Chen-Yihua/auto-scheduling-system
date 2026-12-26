"""
階段改回未排程的 API 測試共用：準備階段資料、假的 Google 刪除事件。
用在 issue-256-stage-order 的 test_manual_task_api.py 與 test_schedule_api.py。
"""
from datetime import datetime, timezone

import httpx

import pytest

from core.cache import cache_set_if_absent
from core.database import db
import services.google.calendar_service as calendar_service
import services.stage_release as stage_release
from tests.http_mock import mock_http

USER = "test_user_123"  # conftest 的 logged_in_user
PARENT_ID = "p"
SCHEDULED_AT = datetime(2030, 1, 1, 9, 0, tzinfo=timezone.utc)


async def seed_stages(*specs, parent_due=None, priority="High"):
    """
    建立主任務 p 與依序的階段 s1、s2…；回傳階段 id 清單。
    每個 spec 是 (狀態, 事件編號)：狀態 "todo"、"done"；事件編號是 None 或字串（有編號的階段算已排程）。
    """
    ids = [f"s{n}" for n in range(1, len(specs) + 1)]
    await db.manual_tasks.insert_one({
        "_id": PARENT_ID, "user_id": USER, "title": "主任務", "description": "", "is_parent": True,
        "due_date": parent_due, "inferred_fields": [], "subtask_ids": ids,
        "created": SCHEDULED_AT, "updated": SCHEDULED_AT,
    })
    for stage_id, (state, event_id) in zip(ids, specs):
        await insert_stage(stage_id, state, event_id, priority=priority)
    return ids


async def insert_stage(stage_id, state="todo", event_id=None, priority="High"):
    done = state == "done"
    await db.manual_tasks.insert_one({
        "_id": stage_id, "user_id": USER, "parent_id": PARENT_ID, "title": f"階段 {stage_id}", "description": "",
        "status": "Done" if done else "To Do", "priority": priority, "duration": 30, "due_date": None,
        "completed_at": SCHEDULED_AT if done else None, "created": SCHEDULED_AT, "updated": SCHEDULED_AT,
        "calendar_event_id": event_id,
        "scheduled_start": SCHEDULED_AT if event_id else None,
        "scheduled_end": SCHEDULED_AT if event_id else None,
    })


async def stage_doc(stage_id):
    return await db.manual_tasks.find_one({"_id": stage_id})


async def event_ids(*stage_ids):
    return [(await stage_doc(i)).get("calendar_event_id") for i in stage_ids]


async def hold_schedule_lock():
    """假裝同一個使用者正在產生建議或確認排程。"""
    assert await cache_set_if_absent(f"schedule_lock:{USER}", "someone-else", 300)


class FakeGoogle:
    """記錄要求刪除的事件；error 有值時丟出；after_delete 在刪除成功後、資料庫寫入前執行。"""

    def __init__(self):
        self.deleted: list[list[str]] = []
        self.error: Exception | None = None
        self.after_delete = None

    async def delete(self, user_id, event_ids_to_delete):
        self.deleted.append(list(event_ids_to_delete))
        if self.error is not None:
            raise self.error
        if self.after_delete is not None:
            await self.after_delete()


@pytest.fixture
def google(monkeypatch):
    fake = FakeGoogle()
    monkeypatch.setattr(stage_release, "delete_calendar_events", fake.delete)
    return fake


@pytest.fixture
def google_http_503(monkeypatch):
    """走真的 delete_calendar_events，Google 的每一次請求（含自動重試）都回 503；回傳收到的請求。"""
    async def connected(clerk_id):
        return True

    async def token_and_calendar(clerk_id):
        return "token", "primary"

    monkeypatch.setattr(calendar_service, "is_google_calendar_connected", connected)
    monkeypatch.setattr(calendar_service, "_get_access_token_and_primary_calendar_id", token_and_calendar)
    return mock_http(monkeypatch, httpx.Response(503))
