"""
修改已排程任務的 API 測試共用：準備任務資料、假的 Google 更新事件標題回應。
用在 issue-242-edit-scheduled 的 test_manual_task_api.py 與 test_schedule_api.py；刪事件的假 Google 見 stage_release_fakes.py。
"""
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from core.database import db
import services.google.calendar_service as calendar_service
from tests.http_mock import mock_http
from tests.integration.stage_release_fakes import USER


def future(days=1):
    return datetime.now(timezone.utc) + timedelta(days=days)


async def seed_task(
    task_id="t1", *, status="To Do", event_id="ev-1", start="future", duration=60, priority="High", due_date=None,
    title="任務",
):
    """一般任務。start：'future'（明天）、None（沒有排程時段）或 datetime。"""
    if start == "future":
        start = future()
    scheduled = event_id is not None and start is not None
    await db.manual_tasks.insert_one({
        "_id": task_id, "user_id": USER, "title": title, "description": "原本的描述", "status": status,
        "priority": priority, "duration": duration, "due_date": due_date, "inferred_fields": [],
        "completed_at": datetime(2030, 1, 1, tzinfo=timezone.utc) if status == "Done" else None,
        "created": future(-5), "updated": future(-5),
        "calendar_event_id": event_id, "scheduled_start": start,
        "scheduled_end": start + timedelta(hours=1) if scheduled else None,
    })


async def doc(task_id="t1"):
    return await db.manual_tasks.find_one({"_id": task_id})


async def seed_external(source_collection, item_id, *, event_id="ev-1", start="future", done=False, platform_status="open",
                        platform_due_date=None, due_date=None, duration=60):
    if start == "future":
        start = future()
    await source_collection.insert_one({
        "id": item_id, "user_id": USER, "platform_title": "外部項目", "platform_status": platform_status,
        "platform_due_date": platform_due_date, "due_date": due_date, "duration": duration, "done": done,
        "calendar_event_id": event_id, "scheduled_start": start,
        "scheduled_end": start + timedelta(hours=1) if event_id and start else None,
    })


@pytest.fixture
def google_title_http(monkeypatch):
    """走真的 update_calendar_event_title，Google 的回應由 answer 決定；回傳 (設定回應的函式, 收到的請求)。"""
    async def token_and_calendar(clerk_id):
        return "token", "primary"

    monkeypatch.setattr(calendar_service, "_get_access_token_and_primary_calendar_id", token_and_calendar)
    holder = {"outcome": httpx.Response(200, json={})}
    requests = mock_http(monkeypatch, lambda request: holder["outcome"])

    def answer_with(outcome):
        holder["outcome"] = outcome

    return answer_with, requests
