import asyncio
import logging

import pytest
from core.errors import AppError, ExternalServiceError
import pytest_asyncio
from pymongo.errors import PyMongoError
from unittest.mock import MagicMock
from datetime import datetime, timezone
from pydantic import ValidationError

import routers.schedule as schedule_router
from crud.schedulable_items import EventIdWrite
from core.cache import cache_get, cache_set, cache_delete, cache_set_if_absent
import core.cache as cache_module
from core.errors import ConflictError
from schemas.schedule import (
    ScheduleConfirmInput,
    ScheduleReorderInput,
    ScheduleTaskFieldsUpdate,
    ScheduleTaskDoneUpdate,
    SchedulePreferences,
    ScheduleSuggestInput,
    BlockedRecurringRule,
)

mock_user = {"sub": "test_user_123"}


@pytest.mark.asyncio
async def test_suggest_schedule_combines_tasks_and_free_slots(monkeypatch):
    """把使用者的任務和 Google Calendar 空檔組合成排程建議：高優先度的排進唯一的空檔，其餘進 unscheduled。"""
    async def mock_get_tasks(user_id):
        return [
            {"id": "t1", "title": "任務一", "priority": "High", "status": "To Do", "due_date": None},
            {"id": "t2", "title": "任務二", "priority": "Low", "status": "To Do", "due_date": None},
        ]

    async def mock_get_free_slots(user_id):
        return [{"start": "2026-09-10T09:00:00Z", "end": "2026-09-10T10:00:00Z"}]

    monkeypatch.setattr(schedule_router, "get_all_schedulable_items", mock_get_tasks)
    monkeypatch.setattr(schedule_router, "get_free_slots_for_user", mock_get_free_slots)

    result = await schedule_router.suggest_schedule(request=MagicMock(), clerk_user=mock_user)

    assert len(result["scheduled"]) == 1
    assert result["scheduled"][0]["task_id"] == "t1"  # 高優先權先排
    assert len(result["unscheduled"]) == 1
    assert result["unscheduled"][0]["task_id"] == "t2"


@pytest.mark.asyncio
async def test_suggest_schedule_handles_no_tasks(monkeypatch):
    """使用者沒有任務（crud 回傳空清單）→ scheduled 和 unscheduled 都是空清單，不能出錯。"""
    async def mock_get_tasks(user_id):
        return []  # get_all_schedulable_items 沒有任何項目時回傳空清單

    async def mock_get_free_slots(user_id):
        return [{"start": "2026-09-10T09:00:00Z", "end": "2026-09-10T10:00:00Z"}]

    monkeypatch.setattr(schedule_router, "get_all_schedulable_items", mock_get_tasks)
    monkeypatch.setattr(schedule_router, "get_free_slots_for_user", mock_get_free_slots)

    result = await schedule_router.suggest_schedule(request=MagicMock(), clerk_user=mock_user)

    assert result["scheduled"] == []
    assert result["unscheduled"] == []


@pytest.mark.asyncio
async def test_suggest_schedule_returns_clean_500_when_build_suggestion_fails(monkeypatch, caplog):
    """AC4：排程計算意外出錯 → 500 INTERNAL_ERROR 和固定的中文訊息（不含例外內容），並記下例外的 log。"""
    # 模擬 build_schedule_suggestion 出意外（例如未來資料格式跟假設的不一樣）
    async def mock_get_tasks(user_id):
        return [{"id": "t1", "title": "任務一", "priority": "High", "status": "To Do", "due_date": None}]

    async def mock_get_free_slots(user_id):
        return [{"start": "2026-09-10T09:00:00Z", "end": "2026-09-10T10:00:00Z"}]

    def mock_build_schedule_suggestion(tasks, free_slots, **kwargs):
        raise KeyError("unexpected")

    monkeypatch.setattr(schedule_router, "get_all_schedulable_items", mock_get_tasks)
    monkeypatch.setattr(schedule_router, "get_free_slots_for_user", mock_get_free_slots)
    monkeypatch.setattr(schedule_router, "build_schedule_suggestion", mock_build_schedule_suggestion)

    with caplog.at_level(logging.ERROR, logger="routers.schedule"):
        with pytest.raises(AppError) as exc_info:
            await schedule_router.suggest_schedule(request=MagicMock(), clerk_user=mock_user)

    assert exc_info.value.error_code == "INTERNAL_ERROR"
    assert exc_info.value.detail == "產生排程建議失敗，請稍後再試"
    assert "unexpected" not in exc_info.value.detail
    assert any(r.levelno == logging.ERROR and r.exc_info for r in caplog.records)


@pytest.mark.asyncio
async def test_suggest_schedule_returns_clean_500_when_apply_blocked_periods_fails(monkeypatch):
    """AC4：套用不工作時段出錯 → 500 INTERNAL_ERROR 和固定的說明。"""
    async def mock_get_tasks(user_id):
        return [{"id": "t1", "title": "任務一", "priority": "High", "status": "To Do", "due_date": None}]

    async def mock_get_free_slots(user_id):
        return [{"start": "2026-09-10T09:00:00Z", "end": "2026-09-10T10:00:00Z"}]

    def mock_apply_blocked_periods(free_slots, blocked_recurring, blocked_exceptions):
        raise AttributeError("unexpected")

    monkeypatch.setattr(schedule_router, "get_all_schedulable_items", mock_get_tasks)
    monkeypatch.setattr(schedule_router, "get_free_slots_for_user", mock_get_free_slots)
    monkeypatch.setattr(schedule_router, "apply_blocked_periods", mock_apply_blocked_periods)

    with pytest.raises(AppError) as exc_info:
        await schedule_router.suggest_schedule(request=MagicMock(), clerk_user=mock_user)

    assert exc_info.value.error_code == "INTERNAL_ERROR"
    assert exc_info.value.detail == "產生排程建議失敗，請稍後再試"


@pytest.mark.asyncio
async def test_suggest_schedule_passes_preferences_through_to_blocking_and_build(monkeypatch):
    """preferences 的各欄位和時區要正確傳給 apply_blocked_periods 和 build_schedule_suggestion。"""
    async def mock_get_tasks(user_id):
        return [{"id": "t1", "title": "任務一", "priority": "High", "status": "To Do", "due_date": None}]

    async def mock_get_free_slots(user_id):
        return [{"start": "2026-09-10T09:00:00Z", "end": "2026-09-10T10:00:00Z"}]

    captured = {}

    def mock_apply_blocked_periods(free_slots, blocked_recurring, blocked_exceptions, tz_name):
        captured["blocked_recurring"] = blocked_recurring
        captured["blocked_exceptions"] = blocked_exceptions
        captured["blocking_tz"] = tz_name
        return free_slots

    def mock_build_schedule_suggestion(tasks, free_slots, **kwargs):
        captured["buffer_minutes"] = kwargs.get("buffer_minutes")
        captured["daily_max_minutes"] = kwargs.get("daily_max_minutes")
        captured["build_tz"] = kwargs.get("tz_name")
        return {"scheduled": [], "unscheduled": []}

    monkeypatch.setattr(schedule_router, "get_all_schedulable_items", mock_get_tasks)
    monkeypatch.setattr(schedule_router, "get_free_slots_for_user", mock_get_free_slots)
    monkeypatch.setattr(schedule_router, "apply_blocked_periods", mock_apply_blocked_periods)
    monkeypatch.setattr(schedule_router, "build_schedule_suggestion", mock_build_schedule_suggestion)

    preferences = ScheduleSuggestInput(
        blocked_recurring=[BlockedRecurringRule(days_of_week=[5, 6], all_day=True)],
        buffer_minutes=15,
        daily_max_minutes=240,
        timezone="Asia/Taipei",
    )
    await schedule_router.suggest_schedule(request=MagicMock(), preferences=preferences, clerk_user=mock_user)

    assert captured["blocked_recurring"] == [{"days_of_week": [5, 6], "all_day": True, "start_time": None, "end_time": None}]
    assert captured["blocked_exceptions"] == []
    assert captured["buffer_minutes"] == 15
    assert captured["daily_max_minutes"] == 240
    assert captured["blocking_tz"] == "Asia/Taipei"
    assert captured["build_tz"] == "Asia/Taipei"


def test_schedule_preferences_rejects_unknown_timezone():
    """前端送來不認得的時區名稱 → 驗證時就擋下（422），不能等到排程計算時才噴 500。"""
    with pytest.raises(ValidationError):
        SchedulePreferences(timezone="Mars/Olympus_Mons")

    assert SchedulePreferences().timezone == "UTC"  # 舊版前端沒帶時區時，維持原本的行為

# ---------- confirm_schedule ----------

def _snapshot_item(task_id, title, start, end):
    return {"task_id": task_id, "title": title, "priority": "High", "start": start, "end": end}


def _task_values(parent_id=None, stage=None):
    """對應只有 id、title、status、calendar_event_id（和階段欄位）的假任務，extract_task_snapshot_values 取出的值。"""
    return {"duration": None, "due_date": None, "priority": None, "sort_order": None, "parent_id": parent_id, "stage": stage}


def _snapshot(scheduled, suggestion_id="s1", task_values=None):
    """帶比對用資料的快照：每一筆的任務值預設是沒有任何排程欄位的任務。"""
    if task_values is None:
        task_values = {item["task_id"]: _task_values() for item in scheduled}
    return {"suggestion_id": suggestion_id, "scheduled": scheduled, "unscheduled": [], "task_values": task_values, "buffer_minutes": 0}


_CONFIRM_BODY = ScheduleConfirmInput(suggestion_id="s1")


@pytest_asyncio.fixture
async def clean_snapshot():
    """每個確認排程的測試都從「沒有快照」開始，不受其他測試留下的快取影響。"""
    await cache_delete(schedule_router._suggestion_snapshot_key(mock_user["sub"]))
    yield
    await cache_delete(schedule_router._suggestion_snapshot_key(mock_user["sub"]))


@pytest.mark.asyncio
async def test_suggest_schedule_saves_what_the_user_sees_as_a_snapshot(monkeypatch, clean_snapshot):
    """產生排程建議時，把回傳給使用者的那份 scheduled 存起來，確認時才能照這份寫入。"""
    async def mock_get_tasks(user_id):
        return [{"id": "t1", "title": "任務一", "priority": "High", "status": "To Do", "due_date": None}]

    async def mock_get_free_slots(user_id):
        return [{"start": "2030-01-01T09:00:00Z", "end": "2030-01-01T10:00:00Z"}]

    monkeypatch.setattr(schedule_router, "get_all_schedulable_items", mock_get_tasks)
    monkeypatch.setattr(schedule_router, "get_free_slots_for_user", mock_get_free_slots)

    result = await schedule_router.suggest_schedule(request=MagicMock(), preferences=ScheduleSuggestInput(), clerk_user=mock_user)

    snapshot = await cache_get(schedule_router._suggestion_snapshot_key(mock_user["sub"]))
    assert snapshot["suggestion_id"] == result["suggestion_id"]
    assert [item["task_id"] for item in snapshot["scheduled"]] == ["t1"]
    assert snapshot["scheduled"][0]["start"] == "2030-01-01T09:00:00+00:00"


@pytest.mark.asyncio
async def test_confirm_schedule_writes_the_snapshot_without_recomputing(monkeypatch, clean_snapshot):
    """
    確認時寫入快照，不重新計算；確認後刪除快照，同一份建議不能確認兩次。
    """
    await cache_set(
        schedule_router._suggestion_snapshot_key(mock_user["sub"]),
        _snapshot([_snapshot_item("manual:t1", "任務一", "2030-01-01T09:00:00+00:00", "2030-01-01T10:00:00+00:00")]),
        60,
    )

    async def mock_get_tasks(user_id):
        return [
            {"id": "manual:t1", "title": "任務一", "status": "To Do", "calendar_event_id": None},
        ]

    free_slots_calls = []

    async def mock_get_free_slots(user_id):
        free_slots_calls.append(user_id)
        return [{"start": "2030-01-01T08:00:00Z", "end": "2030-01-01T12:00:00Z"}]

    def fail_if_recomputed(*args, **kwargs):
        raise AssertionError("確認排程不該重新計算")

    captured = {}

    async def mock_create_events(user_id, scheduled):
        captured["scheduled"] = scheduled
        return {"confirmed": [{"task_id": "manual:t1", "title": "任務一", "calendar_event_id": "event-1"}], "failed": []}

    monkeypatch.setattr(schedule_router, "get_all_schedulable_items", mock_get_tasks)
    monkeypatch.setattr(schedule_router, "get_free_slots_for_user", mock_get_free_slots)
    monkeypatch.setattr(schedule_router, "build_schedule_suggestion", fail_if_recomputed)
    monkeypatch.setattr(schedule_router, "create_calendar_events_for_scheduled_tasks", mock_create_events)

    result = await schedule_router.confirm_schedule(request=MagicMock(), body=_CONFIRM_BODY, clerk_user=mock_user)

    assert [item["task_id"] for item in captured["scheduled"]] == ["manual:t1"]
    assert captured["scheduled"][0]["start"] == datetime(2030, 1, 1, 9, 0, tzinfo=timezone.utc)
    assert free_slots_calls == [mock_user["sub"]]
    assert result == {"confirmed": [{"task_id": "manual:t1", "title": "任務一", "calendar_event_id": "event-1"}], "failed": []}
    assert await cache_get(schedule_router._suggestion_snapshot_key(mock_user["sub"])) is None


@pytest.mark.asyncio
async def test_issue_238_confirm_with_affected_task_writes_nothing_and_puts_snapshot_back(monkeypatch, clean_snapshot):
    """
    issue-238-task-fields-changed AC13、AC4：建議裡一筆的時段被占用 → 一筆都不建立 Google 事件，丟 SUGGESTION_OUTDATED；
    原快照放回；放回前已有新快照時不蓋掉；鎖已釋放，接著可以產生建議。
    """
    snapshot = _snapshot([
        _snapshot_item("manual:ok", "還空著", "2030-01-01T09:00:00+00:00", "2030-01-01T10:00:00+00:00"),
        _snapshot_item("manual:busy", "被占用了", "2030-01-01T14:00:00+00:00", "2030-01-01T15:00:00+00:00"),
    ])
    key = schedule_router._suggestion_snapshot_key(mock_user["sub"])
    await cache_set(key, snapshot, 60)

    async def mock_get_tasks(user_id):
        return [
            {"id": "manual:ok", "title": "還空著", "status": "To Do", "calendar_event_id": None},
            {"id": "manual:busy", "title": "被占用了", "status": "To Do", "calendar_event_id": None},
        ]

    async def mock_get_free_slots(user_id):
        return [{"start": "2030-01-01T08:00:00Z", "end": "2030-01-01T12:00:00Z"}]  # 下午被新行程占掉了

    async def fail_create_events(user_id, scheduled):
        raise AssertionError("有受影響的任務時不能建立任何事件")

    monkeypatch.setattr(schedule_router, "get_all_schedulable_items", mock_get_tasks)
    monkeypatch.setattr(schedule_router, "get_free_slots_for_user", mock_get_free_slots)
    monkeypatch.setattr(schedule_router, "create_calendar_events_for_scheduled_tasks", fail_create_events)

    with pytest.raises(ConflictError) as exc_info:
        await schedule_router.confirm_schedule(request=MagicMock(), body=_CONFIRM_BODY, clerk_user=mock_user)

    assert exc_info.value.error_code == "SUGGESTION_OUTDATED"
    assert await cache_get(key) == snapshot
    assert await cache_set_if_absent(_lock_key(), "probe", 300)  # 鎖已釋放
    await cache_delete(_lock_key())

    newer = _snapshot([], suggestion_id="s2")

    async def free_slots_then_newer_snapshot(user_id):
        await cache_set(key, newer, 60)
        return [{"start": "2030-01-01T08:00:00Z", "end": "2030-01-01T12:00:00Z"}]

    monkeypatch.setattr(schedule_router, "get_free_slots_for_user", free_slots_then_newer_snapshot)
    with pytest.raises(ConflictError):
        await schedule_router.confirm_schedule(request=MagicMock(), body=_CONFIRM_BODY, clerk_user=mock_user)
    assert await cache_get(key) == newer


@pytest.mark.asyncio
async def test_issue_238_confirm_put_back_failure_keeps_the_outdated_error(monkeypatch, clean_snapshot):
    """issue-238-task-fields-changed AC13：判斷有變化、放回快照也失敗 → 丟出的仍是 SUGGESTION_OUTDATED。"""
    from redis.exceptions import ConnectionError as RedisConnectionError

    await cache_set(
        schedule_router._suggestion_snapshot_key(mock_user["sub"]),
        _snapshot([_snapshot_item("manual:t1", "任務一", "2030-01-01T09:00:00+00:00", "2030-01-01T10:00:00+00:00")]),
        60,
    )

    async def busy_free_slots(user_id):
        return []

    async def failing_put_back(key, value, ttl_seconds):
        if key.startswith("schedule_lock:"):
            return await cache_set_if_absent(key, value, ttl_seconds)
        raise RedisConnectionError("redis 連不上")

    _stub_tasks_and_slots(monkeypatch, busy_free_slots)
    monkeypatch.setattr(schedule_router, "cache_set_if_absent", failing_put_back)

    with pytest.raises(ConflictError) as exc_info:
        await schedule_router.confirm_schedule(request=MagicMock(), body=_CONFIRM_BODY, clerk_user=mock_user)

    assert exc_info.value.error_code == "SUGGESTION_OUTDATED"


@pytest.mark.asyncio
async def test_issue_238_confirm_old_snapshot_without_compare_data_is_expired(monkeypatch, clean_snapshot):
    """issue-238-task-fields-changed AC11：沒有比對用資料的快照 → SUGGESTION_EXPIRED，沒有呼叫建立事件。"""
    await cache_set(
        schedule_router._suggestion_snapshot_key(mock_user["sub"]),
        {"suggestion_id": "s1", "scheduled": list(_RACE_SNAPSHOT)},
        60,
    )

    async def fail(*args, **kwargs):
        raise AssertionError("舊快照不該往下做")

    monkeypatch.setattr(schedule_router, "create_calendar_events_for_scheduled_tasks", fail)

    with pytest.raises(AppError) as exc_info:
        await schedule_router.confirm_schedule(request=MagicMock(), body=_CONFIRM_BODY, clerk_user=mock_user)

    assert exc_info.value.error_code == "SUGGESTION_EXPIRED"


@pytest.mark.asyncio
async def test_issue_238_snapshot_records_the_tasks_read_for_the_suggestion(monkeypatch, clean_snapshot):
    """
    issue-238-task-fields-changed AC12：產生建議時只讀一次任務；快照記的是那次讀到的值（60 分），
    讀取之後資料改成 180 分，確認時就被當成變化。
    """
    reads = []

    async def mock_get_tasks(user_id):
        reads.append(1)
        duration = 60 if len(reads) == 1 else 180
        return [{"id": "manual:t1", "title": "任務一", "priority": "High", "status": "To Do", "duration": duration, "due_date": None}]

    async def mock_get_free_slots(user_id):
        return [{"start": "2030-01-01T09:00:00Z", "end": "2030-01-01T12:00:00Z"}]

    monkeypatch.setattr(schedule_router, "get_all_schedulable_items", mock_get_tasks)
    monkeypatch.setattr(schedule_router, "get_free_slots_for_user", mock_get_free_slots)

    suggestion = await schedule_router.suggest_schedule(request=MagicMock(), preferences=ScheduleSuggestInput(), clerk_user=mock_user)

    assert len(reads) == 1
    snapshot = await cache_get(schedule_router._suggestion_snapshot_key(mock_user["sub"]))
    assert snapshot["task_values"]["manual:t1"]["duration"] == 60
    with pytest.raises(ConflictError) as exc_info:
        await schedule_router.confirm_schedule(
            request=MagicMock(), body=ScheduleConfirmInput(suggestion_id=suggestion["suggestion_id"]), clerk_user=mock_user,
        )
    assert exc_info.value.error_code == "SUGGESTION_OUTDATED"


@pytest.mark.asyncio
async def test_issue_238_confirm_previous_stage_event_ends_failure_puts_snapshot_back(monkeypatch, clean_snapshot):
    """issue-238-task-fields-changed AC15：查前一個階段事件的結束時間失敗 → 快照放回、沒有建立事件、例外照原樣丟出。"""
    snapshot = _snapshot(
        [_snapshot_item("manual:s2", "階段2", "2030-01-01T09:00:00+00:00", "2030-01-01T10:00:00+00:00")],
        task_values={"manual:s2": _task_values("manual:p", 2)},
    )
    key = schedule_router._suggestion_snapshot_key(mock_user["sub"])
    await cache_set(key, snapshot, 60)
    error = ExternalServiceError("Google 暫時連不上")

    async def mock_get_tasks(user_id):
        return [
            {"id": "manual:s1", "title": "階段1", "status": "To Do", "calendar_event_id": "ev-1", "parent_id": "manual:p", "stage": 1},
            {"id": "manual:s2", "title": "階段2", "status": "To Do", "calendar_event_id": None, "parent_id": "manual:p", "stage": 2},
        ]

    async def failing_event_ends(user_id, event_ids):
        raise error

    async def fail_create_events(user_id, scheduled):
        raise AssertionError("不該建立事件")

    monkeypatch.setattr(schedule_router, "get_all_schedulable_items", mock_get_tasks)
    monkeypatch.setattr(schedule_router, "get_free_slots_for_user", _ok_free_slots)
    monkeypatch.setattr(schedule_router, "get_calendar_event_ends", failing_event_ends)
    monkeypatch.setattr(schedule_router, "create_calendar_events_for_scheduled_tasks", fail_create_events)

    with pytest.raises(ExternalServiceError) as exc_info:
        await schedule_router.confirm_schedule(request=MagicMock(), body=_CONFIRM_BODY, clerk_user=mock_user)

    assert exc_info.value is error
    assert await cache_get(key) == snapshot


_RACE_SNAPSHOT = [_snapshot_item("manual:t1", "任務一", "2030-01-01T09:00:00+00:00", "2030-01-01T10:00:00+00:00")]


async def _store_race_snapshot():
    await cache_set(schedule_router._suggestion_snapshot_key(mock_user["sub"]), _snapshot(_RACE_SNAPSHOT), 60)


def _stub_tasks_and_slots(monkeypatch, free_slots):
    async def mock_get_tasks(user_id):
        return [{"id": "manual:t1", "title": "任務一", "status": "To Do", "calendar_event_id": None}]

    monkeypatch.setattr(schedule_router, "get_all_schedulable_items", mock_get_tasks)
    monkeypatch.setattr(schedule_router, "get_free_slots_for_user", free_slots)


async def _ok_free_slots(user_id):
    return [{"start": "2030-01-01T08:00:00Z", "end": "2030-01-01T12:00:00Z"}]


@pytest.mark.asyncio
async def test_issue_218_confirm_race_ac7_free_slots_failure_puts_snapshot_back(monkeypatch, clean_snapshot):
    """issue-218-confirm-race AC7：查空檔失敗 → 丟出該錯誤、快照放回；再確認一次照原本的快照寫入。"""
    await _store_race_snapshot()
    error = ExternalServiceError("Google 暫時連不上")

    async def failing_free_slots(user_id):
        raise error

    _stub_tasks_and_slots(monkeypatch, failing_free_slots)

    with pytest.raises(ExternalServiceError) as exc_info:
        await schedule_router.confirm_schedule(request=MagicMock(), body=_CONFIRM_BODY, clerk_user=mock_user)

    assert exc_info.value is error
    assert await cache_get(schedule_router._suggestion_snapshot_key(mock_user["sub"])) == _snapshot(_RACE_SNAPSHOT)

    captured = {}

    async def mock_create_events(user_id, scheduled):
        captured["scheduled"] = scheduled
        return {"confirmed": [], "failed": []}

    monkeypatch.setattr(schedule_router, "get_free_slots_for_user", _ok_free_slots)
    monkeypatch.setattr(schedule_router, "create_calendar_events_for_scheduled_tasks", mock_create_events)

    await schedule_router.confirm_schedule(request=MagicMock(), body=_CONFIRM_BODY, clerk_user=mock_user)

    assert [(i["task_id"], i["start"].isoformat()) for i in captured["scheduled"]] == \
        [(i["task_id"], i["start"]) for i in _RACE_SNAPSHOT]


@pytest.mark.asyncio
async def test_issue_218_confirm_race_ac8_get_tasks_failure_puts_snapshot_back(monkeypatch, clean_snapshot):
    """issue-218-confirm-race AC8：讀任務失敗 → 丟出該錯誤、快照放回。"""
    await _store_race_snapshot()
    error = PyMongoError("連不上")

    async def failing_get_tasks(user_id):
        raise error

    monkeypatch.setattr(schedule_router, "get_all_schedulable_items", failing_get_tasks)

    with pytest.raises(PyMongoError) as exc_info:
        await schedule_router.confirm_schedule(request=MagicMock(), body=_CONFIRM_BODY, clerk_user=mock_user)

    assert exc_info.value is error
    assert await cache_get(schedule_router._suggestion_snapshot_key(mock_user["sub"])) == _snapshot(_RACE_SNAPSHOT)


@pytest.mark.asyncio
async def test_issue_218_confirm_race_ac9_newer_snapshot_is_not_overwritten(monkeypatch, clean_snapshot):
    """issue-218-confirm-race AC9：查空檔失敗期間使用者產生了新建議 → 快取保留新的快照。"""
    await _store_race_snapshot()
    newer = [_snapshot_item("manual:t2", "任務二", "2030-01-02T09:00:00+00:00", "2030-01-02T10:00:00+00:00")]

    async def failing_free_slots(user_id):
        await cache_set(schedule_router._suggestion_snapshot_key(mock_user["sub"]), _snapshot(newer), 60)
        raise ExternalServiceError("Google 暫時連不上")

    _stub_tasks_and_slots(monkeypatch, failing_free_slots)

    with pytest.raises(ExternalServiceError):
        await schedule_router.confirm_schedule(request=MagicMock(), body=_CONFIRM_BODY, clerk_user=mock_user)

    assert await cache_get(schedule_router._suggestion_snapshot_key(mock_user["sub"])) == _snapshot(newer)


@pytest.mark.asyncio
async def test_issue_218_confirm_race_ac11_failure_after_create_events_does_not_put_snapshot_back(monkeypatch, clean_snapshot):
    """issue-218-confirm-race AC11：開始建立 Google 事件後失敗 → 快照不放回，再確認回 SUGGESTION_EXPIRED。"""
    await _store_race_snapshot()
    _stub_tasks_and_slots(monkeypatch, _ok_free_slots)

    async def failing_create_events(user_id, scheduled):
        raise PyMongoError("寫回資料庫失敗")

    monkeypatch.setattr(schedule_router, "create_calendar_events_for_scheduled_tasks", failing_create_events)

    with pytest.raises(PyMongoError):
        await schedule_router.confirm_schedule(request=MagicMock(), body=_CONFIRM_BODY, clerk_user=mock_user)

    assert await cache_get(schedule_router._suggestion_snapshot_key(mock_user["sub"])) is None
    with pytest.raises(AppError) as exc_info:
        await schedule_router.confirm_schedule(request=MagicMock(), body=_CONFIRM_BODY, clerk_user=mock_user)
    assert exc_info.value.error_code == "SUGGESTION_EXPIRED"


@pytest.mark.asyncio
async def test_issue_218_confirm_race_ac13_put_back_failure_keeps_the_original_error(monkeypatch, clean_snapshot):
    """issue-218-confirm-race AC13：查空檔失敗、放回快照也失敗 → 丟出的是查空檔的錯誤，不是快取的錯誤。"""
    from redis.exceptions import ConnectionError as RedisConnectionError

    await _store_race_snapshot()
    error = ExternalServiceError("Google 暫時連不上")

    async def failing_free_slots(user_id):
        raise error

    async def failing_put_back(key, value, ttl_seconds):
        if key.startswith("schedule_lock:"):
            return await cache_set_if_absent(key, value, ttl_seconds)
        raise RedisConnectionError("redis 連不上")

    _stub_tasks_and_slots(monkeypatch, failing_free_slots)
    monkeypatch.setattr(schedule_router, "cache_set_if_absent", failing_put_back)

    with pytest.raises(ExternalServiceError) as exc_info:
        await schedule_router.confirm_schedule(request=MagicMock(), body=_CONFIRM_BODY, clerk_user=mock_user)

    assert exc_info.value is error


@pytest.mark.asyncio
async def test_confirm_schedule_returns_409_when_suggestion_expired(monkeypatch, clean_snapshot):
    """沒有快照（已過期或已確認）→ SUGGESTION_EXPIRED（409）。"""
    async def fail(*args, **kwargs):
        raise AssertionError("沒有快照就不該往下做")

    monkeypatch.setattr(schedule_router, "create_calendar_events_for_scheduled_tasks", fail)

    with pytest.raises(AppError) as exc_info:
        await schedule_router.confirm_schedule(request=MagicMock(), body=_CONFIRM_BODY, clerk_user=mock_user)

    assert exc_info.value.error_code == "SUGGESTION_EXPIRED"
    assert exc_info.value.detail == "排程建議已過期，請重新產生"


# ---------- list_schedulable_tasks ----------

@pytest.mark.asyncio
async def test_list_schedulable_tasks_delegates_to_crud_with_logged_in_user(monkeypatch):
    async def mock_get_items(user_id):
        assert user_id == "test_user_123"
        return [{"id": "manual:t1", "source": "manual", "title": "任務"}]

    monkeypatch.setattr(schedule_router, "get_all_schedulable_items", mock_get_items)

    result = await schedule_router.list_schedulable_tasks(clerk_user=mock_user)

    assert result == [{"id": "manual:t1", "source": "manual", "title": "任務"}]


# ---------- reorder_schedule_tasks ----------

@pytest.mark.asyncio
async def test_reorder_schedule_tasks_reorders_then_returns_fresh_list(monkeypatch):
    captured = {}

    async def mock_reorder(user_id, items):
        captured["user_id"] = user_id
        captured["items"] = items

    async def mock_get_items(user_id):
        return [{"id": "manual:t1", "source": "manual", "title": "任務", "priority": "High"}]

    monkeypatch.setattr(schedule_router, "reorder_schedulable_items", mock_reorder)
    monkeypatch.setattr(schedule_router, "get_all_schedulable_items", mock_get_items)

    result = await schedule_router.reorder_schedule_tasks(
        ScheduleReorderInput(items=[{"task_id": "manual:t1", "priority": "High"}]),
        clerk_user=mock_user,
    )

    assert captured == {
        "user_id": "test_user_123",
        "items": [{"task_id": "manual:t1", "priority": "High"}],
    }
    assert result[0]["priority"] == "High"


# ---------- update_schedule_task_fields ----------

@pytest.mark.asyncio
async def test_update_schedule_task_fields_only_sends_non_none_fields():
    """只寫送了值的欄位：due_date 留空，不該被寫成 None；項目沒排程時 released 是 false。"""
    from core.database import db
    await db.github_issues.insert_one({"id": 42, "user_id": "test_user_123", "platform_title": "G", "duration": 30})

    result = await schedule_router.update_schedule_task_fields(
        ScheduleTaskFieldsUpdate(task_id="github:42", duration=90),
        clerk_user=mock_user,
    )

    doc = await db.github_issues.find_one({"id": 42})
    assert doc["duration"] == 90 and "due_date" not in doc
    assert result == {
        "task_id": "github:42", "updated": True, "released": False, "released_stages": [], "calendar_title_updated": None,
    }


@pytest.mark.asyncio
async def test_update_schedule_task_fields_without_fields_still_goes_through_crud(monkeypatch):
    """AC8：兩個欄位都沒帶也交給 crud，由 crud 檢查 id（不存在 404、格式錯 400），不寫入任何欄位。"""
    captured = {}

    async def mock_update(user_id, task_id, data):
        captured.update(task_id=task_id, data=data)

    monkeypatch.setattr(schedule_router, "update_scheduling_fields", mock_update)

    result = await schedule_router.update_schedule_task_fields(
        ScheduleTaskFieldsUpdate(task_id="github:42"),
        clerk_user=mock_user,
    )

    assert captured == {"task_id": "github:42", "data": {}}
    assert result["task_id"] == "github:42" and result["updated"] is True


# ---------- update_schedule_task_done ----------

@pytest.mark.asyncio
async def test_update_schedule_task_done_delegates_to_crud():
    """標記完成寫進外部項目的 done 欄位；項目沒有事件編號時不處理 Google。"""
    from core.database import db
    await db.moodle_assignments.insert_one({"id": "https://m/1", "user_id": "test_user_123", "platform_title": "作業"})

    result = await schedule_router.update_schedule_task_done(
        ScheduleTaskDoneUpdate(task_id="moodle:https://m/1", done=True),
        clerk_user=mock_user,
    )

    assert (await db.moodle_assignments.find_one({"id": "https://m/1"}))["done"] is True
    assert result == {
        "task_id": "moodle:https://m/1", "done": True, "released": False, "event_removed": False, "released_stages": [],
    }


# ---------- 階段任務（用測試資料庫，測 router 與 crud 的串接）----------

from core.database import db
from core.errors import InvalidRequestError
import services.google.calendar_service as calendar_service
from core import schedule_lock as schedule_lock_module

STAGE_USER = {"sub": "schedule_stage_user"}


async def _insert_stage_tasks(parent_due=None, stages=(("High", None), ("Medium", None))):
    await db.manual_tasks.insert_one({
        "_id": "sp", "user_id": STAGE_USER["sub"], "title": "主任務", "description": "",
        "is_parent": True, "due_date": parent_due, "inferred_fields": [],
        "subtask_ids": [f"ss{index}" for index in range(1, len(stages) + 1)],
    })
    for index, (priority, due) in enumerate(stages, start=1):
        await db.manual_tasks.insert_one({
            "_id": f"ss{index}", "user_id": STAGE_USER["sub"], "title": f"階段{index}", "description": "",
            "parent_id": "sp", "status": "To Do", "priority": priority,
            "duration": 60, "due_date": due,
        })


@pytest_asyncio.fixture
async def stage_tasks():
    yield _insert_stage_tasks


@pytest.mark.asyncio
async def test_ac17_marking_parent_done_via_schedule_api_is_rejected(stage_tasks):
    """AC17：主任務的狀態依子任務計算，對主任務呼叫 PATCH /schedule/tasks/done 回 400。"""
    await stage_tasks()

    with pytest.raises(InvalidRequestError):
        await schedule_router.update_schedule_task_done(
            ScheduleTaskDoneUpdate(task_id="manual:sp", done=True), clerk_user=STAGE_USER,
        )


@pytest.mark.asyncio
async def test_ac18_later_stage_can_be_marked_done_before_earlier_stage(stage_tasks):
    """AC18：第 1 階段還沒完成，也可以先把第 2 階段標成完成。"""
    await stage_tasks()

    await schedule_router.update_schedule_task_done(
        ScheduleTaskDoneUpdate(task_id="manual:ss2", done=True), clerk_user=STAGE_USER,
    )

    assert (await db.manual_tasks.find_one({"_id": "ss2"}))["status"] == "Done"


@pytest.mark.asyncio
async def test_ac20_reorder_that_makes_later_stage_higher_priority_is_rejected_and_nothing_changes(stage_tasks):
    """AC20：拖拉排序讓第 2 階段（中）變成比第 1 階段（高）更高 → 400，所有任務的優先序和順序都不變。"""
    await stage_tasks(stages=(("Medium", None), ("Medium", None)))

    with pytest.raises(InvalidRequestError) as exc_info:
        await schedule_router.reorder_schedule_tasks(
            ScheduleReorderInput(items=[
                {"task_id": "manual:ss2", "priority": "High"},
                {"task_id": "manual:ss1", "priority": "Medium"},
            ]),
            clerk_user=STAGE_USER,
        )

    assert "階段 2" in exc_info.value.detail
    docs = {d["_id"]: d for d in await db.manual_tasks.find({"user_id": STAGE_USER["sub"], "parent_id": "sp"}).to_list(length=None)}
    assert docs["ss2"]["priority"] == "Medium"
    assert docs["ss2"].get("sort_order") is None


@pytest.mark.asyncio
async def test_ac20_fields_update_that_puts_stage_due_date_before_previous_stage_is_rejected(stage_tasks):
    """AC20：排程精靈把第 2 階段的截止日改到第 1 階段之前 → 400，截止日不變。"""
    stage1_due = datetime(2030, 1, 10, tzinfo=timezone.utc)
    await stage_tasks(stages=(("High", stage1_due), ("High", None)))

    with pytest.raises(InvalidRequestError) as exc_info:
        await schedule_router.update_schedule_task_fields(
            ScheduleTaskFieldsUpdate(task_id="manual:ss2", due_date=datetime(2030, 1, 5, tzinfo=timezone.utc)),
            clerk_user=STAGE_USER,
        )

    assert "階段 2" in exc_info.value.detail
    assert (await db.manual_tasks.find_one({"_id": "ss2"}))["due_date"] is None


@pytest.mark.asyncio
async def test_ac20_fields_update_that_puts_stage_after_parent_due_date_is_rejected(stage_tasks):
    """AC20 / AC8：排程精靈把子任務的截止日改到晚於主任務 → 400。"""
    await stage_tasks(parent_due=datetime(2030, 1, 10, tzinfo=timezone.utc))

    with pytest.raises(InvalidRequestError):
        await schedule_router.update_schedule_task_fields(
            ScheduleTaskFieldsUpdate(task_id="manual:ss1", due_date=datetime(2030, 2, 1, tzinfo=timezone.utc)),
            clerk_user=STAGE_USER,
        )


@pytest.mark.asyncio
async def test_ac24_suggest_asks_google_for_latest_time_of_previous_stage_event(monkeypatch):
    """AC24：前一個階段已排入行事曆 → 產生建議時向 Google 查事件最新的結束時間，後面的階段排在它之後。"""
    async def mock_get_tasks(user_id):
        return [
            {"id": "manual:s1", "title": "階段1", "priority": "High", "status": "To Do",
             "calendar_event_id": "ev-1", "parent_id": "manual:p", "stage": 1, "duration": 60},
            {"id": "manual:s2", "title": "階段2", "priority": "High", "status": "To Do",
             "calendar_event_id": None, "parent_id": "manual:p", "stage": 2, "duration": 60},
        ]

    async def mock_get_free_slots(user_id):
        return [{"start": "2030-01-01T09:00:00Z", "end": "2030-01-01T18:00:00Z"}]

    asked = []

    async def mock_event_ends(user_id, event_ids):
        asked.append(event_ids)
        return {"ev-1": datetime(2030, 1, 1, 15, 0, tzinfo=timezone.utc)}

    monkeypatch.setattr(schedule_router, "get_all_schedulable_items", mock_get_tasks)
    monkeypatch.setattr(schedule_router, "get_free_slots_for_user", mock_get_free_slots)
    monkeypatch.setattr(schedule_router, "get_calendar_event_ends", mock_event_ends)

    result = await schedule_router.suggest_schedule(request=MagicMock(), preferences=ScheduleSuggestInput(), clerk_user=mock_user)

    assert asked == [["ev-1"]]
    assert result["scheduled"][0]["task_id"] == "manual:s2"
    assert result["scheduled"][0]["start"] == datetime(2030, 1, 1, 15, 0, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_issue_256_stage_order_ac14_suggest_asks_google_only_for_the_open_stage_before_a_done_stage(monkeypatch):
    """issue-256-stage-order AC14：階段 1 已排程（ev-1）、階段 2 已完成且有事件（ev-2）、階段 3 未排程 → 只向 Google 查 ev-1 的結束時間，階段 3 排在它之後。"""
    async def mock_get_tasks(user_id):
        return [
            {"id": "manual:s1", "title": "階段1", "priority": "High", "status": "To Do",
             "calendar_event_id": "ev-1", "parent_id": "manual:p", "stage": 1, "duration": 60},
            {"id": "manual:s2", "title": "階段2", "priority": "High", "status": "Done",
             "calendar_event_id": "ev-2", "parent_id": "manual:p", "stage": 2, "duration": 60},
            {"id": "manual:s3", "title": "階段3", "priority": "High", "status": "To Do",
             "calendar_event_id": None, "parent_id": "manual:p", "stage": 3, "duration": 60},
        ]

    async def mock_get_free_slots(user_id):
        return [{"start": "2030-01-01T09:00:00Z", "end": "2030-01-01T18:00:00Z"}]

    asked = []

    async def mock_event_ends(user_id, event_ids):
        asked.append(event_ids)
        return {"ev-1": datetime(2030, 1, 1, 15, 0, tzinfo=timezone.utc)}

    monkeypatch.setattr(schedule_router, "get_all_schedulable_items", mock_get_tasks)
    monkeypatch.setattr(schedule_router, "get_free_slots_for_user", mock_get_free_slots)
    monkeypatch.setattr(schedule_router, "get_calendar_event_ends", mock_event_ends)

    result = await schedule_router.suggest_schedule(request=MagicMock(), preferences=ScheduleSuggestInput(), clerk_user=mock_user)

    assert asked == [["ev-1"]]
    assert result["scheduled"][0]["task_id"] == "manual:s3"
    assert result["scheduled"][0]["start"] == datetime(2030, 1, 1, 15, 0, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_suggest_does_not_call_google_events_when_no_stage_waits_on_a_calendar_event(monkeypatch):
    """沒有子任務在等已排入行事曆的前一個階段 → 不多打 Google 的 events.get。"""
    async def mock_get_tasks(user_id):
        return [{"id": "t1", "title": "任務", "priority": "High", "status": "To Do", "due_date": None}]

    async def mock_get_free_slots(user_id):
        return [{"start": "2030-01-01T09:00:00Z", "end": "2030-01-01T10:00:00Z"}]

    async def fail_if_called(*args, **kwargs):
        raise AssertionError("不該查事件")

    monkeypatch.setattr(schedule_router, "get_all_schedulable_items", mock_get_tasks)
    monkeypatch.setattr(schedule_router, "get_free_slots_for_user", mock_get_free_slots)
    monkeypatch.setattr(schedule_router, "get_calendar_event_ends", fail_if_called)

    result = await schedule_router.suggest_schedule(request=MagicMock(), preferences=ScheduleSuggestInput(), clerk_user=mock_user)

    assert [i["task_id"] for i in result["scheduled"]] == ["t1"]


@pytest.mark.asyncio
async def test_ac26_confirm_skips_later_stage_when_previous_stage_write_fails(monkeypatch, clean_snapshot):
    """AC26：確認排程時第 1 階段寫入 Google 失敗 → 第 2 階段不寫入，原因寫前一個階段寫入失敗；其他任務照寫。"""
    import httpx

    await cache_set(
        schedule_router._suggestion_snapshot_key(mock_user["sub"]),
        _snapshot([
            _snapshot_item("manual:s1", "階段1", "2030-01-01T09:00:00+00:00", "2030-01-01T10:00:00+00:00"),
            _snapshot_item("manual:s2", "階段2", "2030-01-01T10:00:00+00:00", "2030-01-01T11:00:00+00:00"),
            _snapshot_item("manual:other", "其他", "2030-01-01T11:00:00+00:00", "2030-01-01T12:00:00+00:00"),
        ], task_values={
            "manual:s1": _task_values("manual:p", 1),
            "manual:s2": _task_values("manual:p", 2),
            "manual:other": _task_values(),
        }),
        60,
    )

    async def mock_get_tasks(user_id):
        return [
            {"id": "manual:s1", "title": "階段1", "status": "To Do", "calendar_event_id": None, "parent_id": "manual:p", "stage": 1},
            {"id": "manual:s2", "title": "階段2", "status": "To Do", "calendar_event_id": None, "parent_id": "manual:p", "stage": 2},
            {"id": "manual:other", "title": "其他", "status": "To Do", "calendar_event_id": None},
        ]

    async def mock_get_free_slots(user_id):
        return [{"start": "2030-01-01T08:00:00Z", "end": "2030-01-01T18:00:00Z"}]

    async def mock_token(user_id):
        return "token", "primary"

    written = []

    async def mock_create_event(access_token, calendar_id, summary, start, end, **_kwargs):
        if summary == "階段1":
            request = httpx.Request("POST", "https://example.com")
            raise httpx.HTTPStatusError("error", request=request, response=httpx.Response(500, request=request))
        written.append(summary)
        return {"id": f"ev-{summary}"}

    async def mock_set_event_id(user_id, task_id, event_id, start, end):
        return EventIdWrite.WRITTEN

    monkeypatch.setattr(schedule_router, "get_all_schedulable_items", mock_get_tasks)
    monkeypatch.setattr(schedule_router, "get_free_slots_for_user", mock_get_free_slots)
    monkeypatch.setattr(calendar_service, "_get_access_token_and_primary_calendar_id", mock_token)
    monkeypatch.setattr(calendar_service, "create_calendar_event", mock_create_event)
    monkeypatch.setattr(calendar_service, "set_calendar_event_id_for_composite", mock_set_event_id)

    result = await schedule_router.confirm_schedule(request=MagicMock(), body=_CONFIRM_BODY, clerk_user=mock_user)

    assert written == ["其他"]
    reasons = {f["task_id"]: f["reason"] for f in result["failed"]}
    assert reasons["manual:s2"] == "前一個階段寫入失敗"
    assert "manual:s1" in reasons


# ---------- issue-221-overlap-confirm：每個使用者一把排程的鎖 ----------

def _lock_key(user_id=mock_user["sub"]):
    return f"schedule_lock:{user_id}"


async def _hold_lock(user_id=mock_user["sub"], token="someone-else"):
    assert await cache_set_if_absent(_lock_key(user_id), token, 300)
    return token


def _stub_suggest_inputs(monkeypatch, free_slots_calls=None):
    async def mock_get_tasks(user_id):
        return [{"id": "t1", "title": "任務一", "priority": "High", "status": "To Do", "due_date": None}]

    async def mock_get_free_slots(user_id):
        if free_slots_calls is not None:
            free_slots_calls.append(user_id)
        return [{"start": "2030-01-01T09:00:00Z", "end": "2030-01-01T10:00:00Z"}]

    monkeypatch.setattr(schedule_router, "get_all_schedulable_items", mock_get_tasks)
    monkeypatch.setattr(schedule_router, "get_free_slots_for_user", mock_get_free_slots)


def _suggest(user=mock_user):
    return schedule_router.suggest_schedule(request=MagicMock(), preferences=ScheduleSuggestInput(), clerk_user=user)


def _stub_confirm_inputs(monkeypatch, created=None):
    async def mock_get_tasks(user_id):
        return [{"id": "manual:t1", "title": "任務一", "status": "To Do", "calendar_event_id": None}]

    async def mock_get_free_slots(user_id):
        return [{"start": "2030-01-01T08:00:00Z", "end": "2030-01-01T12:00:00Z"}]

    async def mock_create_events(user_id, scheduled):
        if created is not None:
            created.append(scheduled)
        return {"confirmed": [{"task_id": "manual:t1", "title": "任務一", "calendar_event_id": "event-1"}], "failed": []}

    monkeypatch.setattr(schedule_router, "get_all_schedulable_items", mock_get_tasks)
    monkeypatch.setattr(schedule_router, "get_free_slots_for_user", mock_get_free_slots)
    monkeypatch.setattr(schedule_router, "create_calendar_events_for_scheduled_tasks", mock_create_events)


@pytest_asyncio.fixture
async def clean_lock(clean_snapshot):
    await cache_delete(_lock_key())
    await cache_delete(_lock_key("other_user"))
    yield
    await cache_delete(_lock_key())
    await cache_delete(_lock_key("other_user"))


@pytest.mark.asyncio
async def test_issue_221_overlap_confirm_ac2_suggest_gets_409_when_lock_is_held(monkeypatch, clean_lock):
    """issue-221-overlap-confirm AC2：鎖被別的請求拿著時，產生建議回 REQUEST_IN_PROGRESS，不查空檔、不存快照，原本的快照不變。"""
    original = [_snapshot_item("manual:t1", "原本的", "2030-01-01T09:00:00+00:00", "2030-01-01T10:00:00+00:00")]
    await cache_set(schedule_router._suggestion_snapshot_key(mock_user["sub"]), _snapshot(original), 60)
    await _hold_lock()
    free_slots_calls = []
    _stub_suggest_inputs(monkeypatch, free_slots_calls)

    with pytest.raises(ConflictError) as exc_info:
        await _suggest()

    assert exc_info.value.error_code == "REQUEST_IN_PROGRESS"
    assert exc_info.value.detail == "排程正在產生或寫入中，請稍後再試"
    assert free_slots_calls == []
    assert await cache_get(schedule_router._suggestion_snapshot_key(mock_user["sub"])) == _snapshot(original)


@pytest.mark.asyncio
async def test_issue_221_overlap_confirm_ac3_confirm_gets_409_when_lock_is_held_and_keeps_snapshot(monkeypatch, clean_lock):
    """issue-221-overlap-confirm AC3：鎖被別的請求拿著時，確認回 REQUEST_IN_PROGRESS，不建立 Google 事件，快照還在快取裡。"""
    snapshot = [_snapshot_item("manual:t1", "任務一", "2030-01-01T09:00:00+00:00", "2030-01-01T10:00:00+00:00")]
    await cache_set(schedule_router._suggestion_snapshot_key(mock_user["sub"]), _snapshot(snapshot), 60)
    await _hold_lock()
    created = []
    _stub_confirm_inputs(monkeypatch, created)

    with pytest.raises(ConflictError) as exc_info:
        await schedule_router.confirm_schedule(request=MagicMock(), body=_CONFIRM_BODY, clerk_user=mock_user)

    assert exc_info.value.error_code == "REQUEST_IN_PROGRESS"
    assert created == []
    assert await cache_get(schedule_router._suggestion_snapshot_key(mock_user["sub"])) == _snapshot(snapshot)


@pytest.mark.asyncio
async def test_issue_221_overlap_confirm_ac4_confirm_after_lock_release_writes_the_original_snapshot(monkeypatch, clean_lock):
    """issue-221-overlap-confirm AC4：鎖被拿著時確認回 409，鎖釋放後再確認一次，照原本的快照寫入。"""
    await cache_set(
        schedule_router._suggestion_snapshot_key(mock_user["sub"]),
        _snapshot([_snapshot_item("manual:t1", "任務一", "2030-01-01T09:00:00+00:00", "2030-01-01T10:00:00+00:00")]), 60,
    )
    token = await _hold_lock()
    created = []
    _stub_confirm_inputs(monkeypatch, created)

    with pytest.raises(ConflictError):
        await schedule_router.confirm_schedule(request=MagicMock(), body=_CONFIRM_BODY, clerk_user=mock_user)
    assert await cache_module.cache_delete_if_equals(_lock_key(), token)
    await schedule_router.confirm_schedule(request=MagicMock(), body=_CONFIRM_BODY, clerk_user=mock_user)

    assert [t["task_id"] for t in created[0]] == ["manual:t1"]
    assert created[0][0]["start"] == datetime(2030, 1, 1, 9, 0, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_issue_221_overlap_confirm_ac5_lock_is_released_after_suggest_succeeds_or_fails(monkeypatch, clean_lock):
    """issue-221-overlap-confirm AC5：產生建議成功、或計算建議時丟出錯誤之後，同一個使用者再產生建議可以拿到鎖。"""
    _stub_suggest_inputs(monkeypatch)
    await _suggest()
    await _suggest()

    async def failing_tasks(user_id):
        raise RuntimeError("讀不到任務")

    monkeypatch.setattr(schedule_router, "get_all_schedulable_items", failing_tasks)
    with pytest.raises(RuntimeError):
        await _suggest()

    _stub_suggest_inputs(monkeypatch)
    await _suggest()


@pytest.mark.asyncio
async def test_issue_221_overlap_confirm_ac6_lock_is_released_after_confirm_succeeds_or_fails(monkeypatch, clean_lock):
    """issue-221-overlap-confirm AC6：確認成功、或建立 Google 事件時丟出錯誤之後，同一個使用者再產生建議可以拿到鎖。"""
    snapshot = [_snapshot_item("manual:t1", "任務一", "2030-01-01T09:00:00+00:00", "2030-01-01T10:00:00+00:00")]
    await cache_set(schedule_router._suggestion_snapshot_key(mock_user["sub"]), _snapshot(snapshot), 60)
    _stub_confirm_inputs(monkeypatch)
    await schedule_router.confirm_schedule(request=MagicMock(), body=_CONFIRM_BODY, clerk_user=mock_user)
    _stub_suggest_inputs(monkeypatch)
    await _suggest()

    await cache_set(schedule_router._suggestion_snapshot_key(mock_user["sub"]), _snapshot(snapshot), 60)
    _stub_confirm_inputs(monkeypatch)

    async def failing_create(user_id, scheduled):
        raise RuntimeError("Google 掛了")

    monkeypatch.setattr(schedule_router, "create_calendar_events_for_scheduled_tasks", failing_create)
    with pytest.raises(RuntimeError):
        await schedule_router.confirm_schedule(request=MagicMock(), body=_CONFIRM_BODY, clerk_user=mock_user)

    _stub_suggest_inputs(monkeypatch)
    await _suggest()


@pytest.mark.asyncio
async def test_issue_221_overlap_confirm_ac7_lock_is_released_when_snapshot_is_missing(monkeypatch, clean_lock):
    """issue-221-overlap-confirm AC7：確認回 SUGGESTION_EXPIRED（沒有快照）之後，同一個使用者再產生建議可以拿到鎖。"""
    with pytest.raises(ConflictError) as exc_info:
        await schedule_router.confirm_schedule(request=MagicMock(), body=_CONFIRM_BODY, clerk_user=mock_user)
    assert exc_info.value.error_code == "SUGGESTION_EXPIRED"

    _stub_suggest_inputs(monkeypatch)
    await _suggest()


@pytest.mark.asyncio
async def test_issue_221_overlap_confirm_ac8_other_users_lock_does_not_block_this_user(monkeypatch, clean_lock):
    """issue-221-overlap-confirm AC8：不同使用者各自拿鎖，一個使用者拿著鎖時，另一個使用者照常產生建議。"""
    await _hold_lock("other_user")
    _stub_suggest_inputs(monkeypatch)

    result = await _suggest()

    assert result["scheduled"][0]["task_id"] == "t1"


@pytest.mark.asyncio
async def test_issue_221_overlap_confirm_ac11_lock_key_and_ttl(monkeypatch, clean_lock):
    """issue-221-overlap-confirm AC11：拿鎖的 key 是 schedule_lock:<使用者 id>、有效時間 300 秒。"""
    _stub_suggest_inputs(monkeypatch)
    captured = []

    async def spy(key, value, ttl_seconds):
        captured.append((key, ttl_seconds))
        return await cache_set_if_absent(key, value, ttl_seconds)

    monkeypatch.setattr(schedule_lock_module, "cache_set_if_absent", spy)

    await _suggest()

    assert captured == [("schedule_lock:test_user_123", 300)]


@pytest.mark.asyncio
async def test_issue_221_overlap_confirm_ac9_release_does_not_delete_a_lock_taken_over_after_expiry(monkeypatch, clean_lock):
    """issue-221-overlap-confirm AC9：請求跑到一半鎖過期、被別的請求拿走後，這個請求結束時不刪別人的鎖。"""
    _stub_suggest_inputs(monkeypatch)

    async def take_over_lock_while_computing(user_id):
        await cache_delete(_lock_key())
        await _hold_lock(token="new-owner")
        return [{"start": "2030-01-01T09:00:00Z", "end": "2030-01-01T10:00:00Z"}]

    monkeypatch.setattr(schedule_router, "get_free_slots_for_user", take_over_lock_while_computing)

    await _suggest()

    assert await cache_get(_lock_key()) == "new-owner"


@pytest.mark.asyncio
@pytest.mark.parametrize("confirm_fails", [False, True])
async def test_issue_221_overlap_confirm_review_round1_2_release_failure_does_not_replace_the_outcome(
    monkeypatch, clean_lock, caplog, confirm_fails,
):
    """issue-221-overlap-confirm 實作審查第 1 輪 #2：釋放鎖時 Redis 連不上 → 確認成功仍回傳結果；確認丟出例外時丟的是原本的例外；都記錄錯誤 log。"""
    from redis.exceptions import ConnectionError as RedisConnectionError

    await cache_set(
        schedule_router._suggestion_snapshot_key(mock_user["sub"]),
        _snapshot([_snapshot_item("manual:t1", "任務一", "2030-01-01T09:00:00+00:00", "2030-01-01T10:00:00+00:00")]), 60,
    )
    _stub_confirm_inputs(monkeypatch)
    original = RuntimeError("Google 掛了")

    async def failing_create(user_id, scheduled):
        raise original

    async def failing_release(key, value):
        raise RedisConnectionError("redis 連不上")

    if confirm_fails:
        monkeypatch.setattr(schedule_router, "create_calendar_events_for_scheduled_tasks", failing_create)
    monkeypatch.setattr(schedule_lock_module, "cache_delete_if_equals", failing_release)

    with caplog.at_level(logging.ERROR):
        if confirm_fails:
            with pytest.raises(RuntimeError) as exc_info:
                await schedule_router.confirm_schedule(request=MagicMock(), body=_CONFIRM_BODY, clerk_user=mock_user)
            assert exc_info.value is original
        else:
            result = await schedule_router.confirm_schedule(request=MagicMock(), body=_CONFIRM_BODY, clerk_user=mock_user)
            assert result["confirmed"][0]["task_id"] == "manual:t1"

    assert any("釋放排程的鎖失敗" in r.getMessage() and mock_user["sub"] in r.getMessage() for r in caplog.records)


# ---------- issue-42：處理在 Google 日曆上被刪除的事件（用測試資料庫）----------

from core.errors import ExternalServiceError, ReauthRequiredError
from schemas.schedule import ResolveRemovedEventsInput

REMOVED_USER = {"sub": "removed_events_user"}
OTHER_USER = "removed_events_other_user"


@pytest_asyncio.fixture
async def removed_google(monkeypatch):
    """
    假的 Google 日曆：gone 是已被刪除的事件 id；queried、deleted 記錄查過、刪過哪些事件。
    query_errors 是查到那個事件時要丟的例外；on_query、on_delete 在查詢、刪除時執行，模擬另一個分頁同時改資料。
    """
    state = {"gone": set(), "queried": [], "deleted": [], "query_errors": {}, "on_query": None, "on_delete": None}

    async def fake_find_removed(user_id, event_ids):
        assert user_id == REMOVED_USER["sub"]
        for event_id in event_ids:
            state["queried"].append(event_id)
            if event_id in state["query_errors"]:
                raise state["query_errors"][event_id]
        if state["on_query"]:
            await state["on_query"](event_ids)
        return {event_id for event_id in event_ids if event_id in state["gone"]}

    async def fake_delete(user_id, event_ids):
        if state["on_delete"]:
            await state["on_delete"](event_ids)
        state["deleted"].extend(event_ids)

    monkeypatch.setattr(schedule_router, "find_removed_calendar_events", fake_find_removed)
    monkeypatch.setattr(schedule_router, "delete_calendar_events", fake_delete)
    yield state
    for user_id in (REMOVED_USER["sub"], OTHER_USER):
        await db.manual_tasks.delete_many({"user_id": user_id})
        await db.github_issues.delete_many({"user_id": user_id})


async def _manual(task_id, event_id=None, status="To Do", user_id=REMOVED_USER["sub"], **extra):
    await db.manual_tasks.insert_one({
        "_id": task_id, "user_id": user_id, "title": f"任務{task_id}", "description": "", "status": status,
        "priority": "Medium", "duration": 60, "due_date": None, "calendar_event_id": event_id, **extra,
    })


async def _staged(parent_id, stages):
    """stages 依階段順序，每一項是 (事件 id, 狀態)；子任務 id 是 <parent_id>-<階段>。"""
    await db.manual_tasks.insert_one({
        "_id": parent_id, "user_id": REMOVED_USER["sub"], "title": f"主任務{parent_id}", "description": "",
        "is_parent": True, "due_date": None, "inferred_fields": [],
        "subtask_ids": [f"{parent_id}-{n}" for n in range(1, len(stages) + 1)],
    })
    for n, (event_id, status) in enumerate(stages, start=1):
        await _manual(f"{parent_id}-{n}", event_id, status, parent_id=parent_id)


async def _event_id(task_id):
    doc = await db.manual_tasks.find_one({"_id": task_id})
    return doc["calendar_event_id"] if doc else "<deleted>"


async def _resolve(reschedule=(), delete=()):
    return await schedule_router.resolve_removed_events(
        MagicMock(),
        ResolveRemovedEventsInput(reschedule=list(reschedule), delete=list(delete)), clerk_user=REMOVED_USER,
    )


def _failed_ids(result):
    return [f["task_id"] for f in result["failed"]]


@pytest.mark.asyncio
async def test_issue42_ac1_ac2_removed_events_lists_items_whose_event_was_deleted_on_google(removed_google):
    """AC1、AC2：任務的事件在 Google 上已被刪除 → 出現在 removed-events；事件還在的已排入任務不列出。外部項目也查。"""
    await _manual("gone", "ev-gone")
    await _manual("alive", "ev-alive")
    await db.github_issues.insert_one({
        "id": 4201, "user_id": REMOVED_USER["sub"], "platform_title": "外部項目", "platform_status": "open", "calendar_event_id": "ev-gh",
    })
    removed_google["gone"] = {"ev-gone", "ev-gh"}

    result = await schedule_router.list_removed_events(request=MagicMock(), clerk_user=REMOVED_USER)

    assert sorted(item["id"] for item in result) == ["github:4201", "manual:gone"]


@pytest.mark.asyncio
async def test_issue42_ac3_done_parent_and_unscheduled_items_are_not_asked_to_google(removed_google):
    """AC3：已完成的項目、主任務、沒有事件編號的項目不送去 Google 查，也不列出。"""
    await _manual("done", "ev-done", status="Done")
    await _manual("unscheduled", None)
    await _manual("scheduled", "ev-scheduled")
    await _manual("parent-with-id", "ev-parent", is_parent=True, subtask_ids=[])
    removed_google["gone"] = {"ev-done", "ev-parent", "ev-scheduled"}

    result = await schedule_router.list_removed_events(request=MagicMock(), clerk_user=REMOVED_USER)

    assert removed_google["queried"] == ["ev-scheduled"]
    assert [item["id"] for item in result] == ["manual:scheduled"]


@pytest.mark.asyncio
async def test_issue42_ac7_removed_stage_lists_later_scheduled_stages_not_already_listed(removed_google):
    """AC7：列出的階段帶上後面「已排入、還沒完成、沒有列在這一步」的階段；已完成、沒排入、也列在這一步的不算。"""
    await _staged("p", [
        ("ev-1", "To Do"), ("ev-2", "To Do"), ("ev-3", "To Do"), ("ev-4", "Done"), (None, "To Do"), ("ev-6", "To Do"),
    ])
    removed_google["gone"] = {"ev-1", "ev-3"}

    result = {item["id"]: item for item in await schedule_router.list_removed_events(request=MagicMock(), clerk_user=REMOVED_USER)}

    assert [s["stage"] for s in result["manual:p-1"]["later_stages"]] == [2, 6]
    assert [s["task_id"] for s in result["manual:p-1"]["later_stages"]] == ["manual:p-2", "manual:p-6"]
    assert [s["stage"] for s in result["manual:p-3"]["later_stages"]] == [6]


@pytest.mark.asyncio
async def test_issue42_ac10_rescheduled_items_lose_their_calendar_event_id(removed_google):
    """AC10：勾選重新排程 → 手動任務和外部項目的 Google 日曆事件編號都清掉。"""
    await _manual("t", "ev-t")
    await db.github_issues.insert_one({
        "id": 4202, "user_id": REMOVED_USER["sub"], "platform_title": "外部項目", "platform_status": "open", "calendar_event_id": "ev-gh",
    })
    removed_google["gone"] = {"ev-t", "ev-gh"}

    result = await _resolve(reschedule=["manual:t", "github:4202"])

    assert result["failed"] == []
    assert await _event_id("t") is None
    github = await db.github_issues.find_one({"user_id": REMOVED_USER["sub"], "id": 4202})
    assert github is not None and github["calendar_event_id"] is None


@pytest.mark.asyncio
async def test_issue42_ac11_later_scheduled_stages_are_removed_from_google_and_cleared(removed_google):
    """AC11：勾選的階段後面已排入、還沒完成的階段 → 事件從 Google 刪掉、編號清掉；已完成的後面階段不變。"""
    await _staged("p", [("ev-1", "To Do"), ("ev-2", "To Do"), ("ev-3", "Done")])
    removed_google["gone"] = {"ev-1"}

    result = await _resolve(reschedule=["manual:p-1"])

    assert result["failed"] == []
    assert removed_google["deleted"] == ["ev-2"]
    assert [await _event_id(t) for t in ("p-1", "p-2", "p-3")] == [None, None, "ev-3"]


@pytest.mark.asyncio
async def test_issue42_ac12_each_listed_stage_follows_its_own_checkbox(removed_google):
    """AC12：同一個主任務兩個階段都列出，勾前面、不勾後面 → 後面的被刪除，前面的重新排程。"""
    await _staged("p", [("ev-1", "To Do"), ("ev-2", "To Do"), ("ev-3", "To Do")])
    removed_google["gone"] = {"ev-1", "ev-2"}

    result = await _resolve(reschedule=["manual:p-1"], delete=["manual:p-2"])

    assert result["failed"] == []
    assert await _event_id("p-1") is None
    assert await _event_id("p-2") == "<deleted>"
    # 階段 3 不在請求裡，照「後面的階段一起移除」處理
    assert await _event_id("p-3") is None
    items = await schedule_router.get_all_schedulable_items(REMOVED_USER["sub"])
    assert {t["id"]: t.get("stage") for t in items if t.get("parent_id")} == {"manual:p-1": 1, "manual:p-3": 2}


@pytest.mark.asyncio
async def test_issue42_ac13_unchecked_task_and_stage_are_deleted_and_later_stages_renumbered(removed_google):
    """AC13：沒勾的一般任務、子任務從系統刪除；同一個主任務其他階段的資料與事件不變，後面的階段編號往前遞補。"""
    await _manual("plain", "ev-plain")
    await _staged("p", [("ev-1", "To Do"), ("ev-2", "To Do"), (None, "To Do")])
    removed_google["gone"] = {"ev-plain", "ev-2"}

    result = await _resolve(delete=["manual:plain", "manual:p-2"])

    assert result["failed"] == []
    assert await _event_id("plain") == "<deleted>"
    assert await _event_id("p-2") == "<deleted>"
    assert [await _event_id(t) for t in ("p-1", "p-3")] == ["ev-1", None]
    items = {t["id"]: t for t in await schedule_router.get_all_schedulable_items(REMOVED_USER["sub"])}
    assert items["manual:p-3"]["stage"] == 2
    assert "ev-1" not in removed_google["deleted"]


@pytest.mark.asyncio
async def test_issue42_ac14_deleting_every_stage_deletes_the_parent(removed_google):
    """AC14：沒勾的階段是主任務目前所有的階段 → 主任務一起刪除。"""
    await _staged("p", [("ev-1", "To Do"), ("ev-2", "To Do")])
    removed_google["gone"] = {"ev-1", "ev-2"}

    result = await _resolve(delete=["manual:p-1", "manual:p-2"])

    assert result["failed"] == []
    assert await db.manual_tasks.count_documents({"user_id": REMOVED_USER["sub"]}) == 0


@pytest.mark.asyncio
async def test_issue42_ac15_event_still_on_google_or_no_event_id_changes_nothing(removed_google):
    """AC15：處理時事件仍在 Google 上、或任務已經沒有編號 → 編號不清、任務不刪，算成功。"""
    await _manual("restored", "ev-restored")
    await _manual("restored-delete", "ev-restored-delete")
    await _manual("cleared", None)
    removed_google["gone"] = set()

    result = await _resolve(reschedule=["manual:restored", "manual:cleared"], delete=["manual:restored-delete"])

    assert result["failed"] == []
    assert sorted(result["succeeded"]) == ["manual:cleared", "manual:restored", "manual:restored-delete"]
    assert await _event_id("restored") == "ev-restored"
    assert await _event_id("restored-delete") == "ev-restored-delete"
    assert await _event_id("cleared") is None
    assert removed_google["deleted"] == []


@pytest.mark.asyncio
async def test_issue42_ac16_later_stage_event_id_replaced_meanwhile_fails_and_keeps_own_id(removed_google):
    """AC16：清後面階段的編號時，那個編號已被換成別的（另一個分頁剛排入）→ 不清它；這一項失敗，自己的編號也不清。"""
    await _staged("p", [("ev-1", "To Do"), ("ev-2", "To Do")])
    removed_google["gone"] = {"ev-1"}

    async def rescheduled_in_other_tab(event_ids):
        await db.manual_tasks.update_one({"_id": "p-2"}, {"$set": {"calendar_event_id": "ev-2-new"}})

    removed_google["on_delete"] = rescheduled_in_other_tab

    result = await _resolve(reschedule=["manual:p-1"])

    assert _failed_ids(result) == ["manual:p-1"]
    assert await _event_id("p-2") == "ev-2-new"
    assert await _event_id("p-1") == "ev-1"


@pytest.mark.asyncio
async def test_issue42_ac16_own_event_id_replaced_meanwhile_fails_and_is_not_cleared(removed_google):
    """AC16：確認事件不存在之後，這一項的編號被換成別的 → 不清除，這一項失敗。"""
    await _manual("t", "ev-t")
    removed_google["gone"] = {"ev-t"}

    async def rescheduled_in_other_tab(event_ids):
        await db.manual_tasks.update_one({"_id": "t"}, {"$set": {"calendar_event_id": "ev-t-new"}})

    removed_google["on_query"] = rescheduled_in_other_tab

    result = await _resolve(reschedule=["manual:t"])

    assert _failed_ids(result) == ["manual:t"]
    assert await _event_id("t") == "ev-t-new"


@pytest.mark.asyncio
async def test_issue42_ac16_external_event_id_replaced_meanwhile_fails_and_is_not_cleared(removed_google):
    """AC16：外部項目確認事件不存在之後，編號被換成別的（另一個分頁剛排入）→ 不清除，這一項失敗。"""
    await db.github_issues.insert_one({
        "id": 4204, "user_id": REMOVED_USER["sub"], "platform_title": "外部項目", "platform_status": "open", "calendar_event_id": "ev-gh",
    })
    removed_google["gone"] = {"ev-gh"}

    async def rescheduled_in_other_tab(event_ids):
        await db.github_issues.update_one(
            {"user_id": REMOVED_USER["sub"], "id": 4204}, {"$set": {"calendar_event_id": "ev-gh-new"}},
        )

    removed_google["on_query"] = rescheduled_in_other_tab

    result = await _resolve(reschedule=["github:4204"])

    assert _failed_ids(result) == ["github:4204"]
    github = await db.github_issues.find_one({"user_id": REMOVED_USER["sub"], "id": 4204})
    assert github is not None and github["calendar_event_id"] == "ev-gh-new"


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    ExternalServiceError("Google 暫時無法處理請求", error_code="UPSTREAM_ERROR"),
    ReauthRequiredError("請重新連接"),
], ids=["google-5xx", "reauth"])
async def test_issue42_ac17_google_error_stops_and_keeps_items_already_done(removed_google, error):
    """AC17：處理到一半遇到 Google 錯誤或授權失效 → 丟出錯誤、停止；前面成功的維持結果，後面的編號不清、任務不刪。"""
    await _manual("first-delete", "ev-a")
    await _manual("second-delete", "ev-b")
    await _manual("reschedule", "ev-c")
    removed_google["gone"] = {"ev-a", "ev-b", "ev-c"}
    removed_google["query_errors"] = {"ev-b": error}

    with pytest.raises(AppError) as exc_info:
        await _resolve(reschedule=["manual:reschedule"], delete=["manual:first-delete", "manual:second-delete"])

    assert exc_info.value.error_code == error.error_code
    assert await _event_id("first-delete") == "<deleted>"
    assert await _event_id("second-delete") == "ev-b"
    assert await _event_id("reschedule") == "ev-c"


@pytest.mark.asyncio
async def test_issue42_ac18_deleting_external_item_is_rejected_and_other_items_continue(removed_google):
    """AC18：要求刪除外部項目 → 這一項失敗、外部項目不變；其他項目照常處理。"""
    await db.github_issues.insert_one({
        "id": 4203, "user_id": REMOVED_USER["sub"], "platform_title": "外部項目", "platform_status": "open", "calendar_event_id": "ev-gh",
    })
    await _manual("t", "ev-t")
    removed_google["gone"] = {"ev-gh", "ev-t"}

    result = await _resolve(delete=["github:4203", "manual:t"])

    assert _failed_ids(result) == ["github:4203"]
    github = await db.github_issues.find_one({"user_id": REMOVED_USER["sub"], "id": 4203})
    assert github is not None and github["calendar_event_id"] == "ev-gh"
    assert await _event_id("t") == "<deleted>"


@pytest.mark.asyncio
async def test_issue42_ac19_other_users_missing_and_malformed_ids_fail_without_revealing_existence(removed_google):
    """AC19：別人的、不存在的、格式錯的 id 都失敗，別人的和不存在的訊息相同；別人的任務不變，自己的照常處理。"""
    await _manual("others", "ev-others", user_id=OTHER_USER)
    await _manual("mine", "ev-mine")
    removed_google["gone"] = {"ev-others", "ev-mine"}

    result = await _resolve(
        reschedule=["manual:others", "manual:missing", "no-prefix", "manual:mine"],
        delete=["manual:others"],
    )

    reasons = {f["task_id"]: f["reason"] for f in result["failed"]}
    assert set(reasons) == {"manual:others", "manual:missing", "no-prefix"}
    assert reasons["manual:others"] == reasons["manual:missing"]
    assert result["succeeded"] == ["manual:mine"]
    assert await _event_id("others") == "ev-others"
    assert await _event_id("mine") is None


# ---------- 重新排程（POST /schedule/tasks/reschedule）----------

from schemas.schedule import RescheduleTasksInput

SCHEDULED_AT = datetime(2026, 11, 20, 9, 0, tzinfo=timezone.utc)


async def _scheduled(task_id, event_id, **extra):
    await _manual(task_id, event_id, scheduled_start=SCHEDULED_AT, scheduled_end=SCHEDULED_AT, **extra)


async def _reschedule(*task_ids):
    return await schedule_router.reschedule_tasks(MagicMock(), RescheduleTasksInput(task_ids=list(task_ids)), clerk_user=REMOVED_USER)


@pytest.mark.asyncio
async def test_resolve_removed_events_reschedule_clears_scheduled_times(removed_google):
    """AC10：「處理已刪除的事件」把任務重新排程後，事件編號和開始、結束時間都是 None。"""
    await _scheduled("t", "ev-t")
    removed_google["gone"] = {"ev-t"}

    await _resolve(reschedule=["manual:t"])

    doc = await db.manual_tasks.find_one({"_id": "t"})
    assert doc["calendar_event_id"] is None and doc["scheduled_start"] is None and doc["scheduled_end"] is None


@pytest.mark.asyncio
async def test_reschedule_deletes_event_and_clears_event_id_and_times(removed_google):
    """AC38：已排程的任務 → 刪除 Google 事件，事件編號和開始、結束時間都清成 None。"""
    await _scheduled("t", "ev-t")

    result = await _reschedule("manual:t")

    assert result == {"succeeded": ["manual:t"], "failed": []}
    assert removed_google["deleted"] == ["ev-t"]
    doc = await db.manual_tasks.find_one({"_id": "t"})
    assert doc["calendar_event_id"] is None and doc["scheduled_start"] is None and doc["scheduled_end"] is None


@pytest.mark.asyncio
async def test_reschedule_external_item_clears_event_id_and_times(removed_google):
    """AC38：外部平台任務同樣刪除事件並清掉三個欄位。"""
    await db.github_issues.insert_one({
        "id": 4301, "user_id": REMOVED_USER["sub"], "platform_title": "外部", "platform_status": "open",
        "calendar_event_id": "ev-gh", "scheduled_start": SCHEDULED_AT, "scheduled_end": SCHEDULED_AT,
    })

    result = await _reschedule("github:4301")

    assert result["failed"] == []
    assert removed_google["deleted"] == ["ev-gh"]
    doc = await db.github_issues.find_one({"user_id": REMOVED_USER["sub"], "id": 4301})
    assert doc["calendar_event_id"] is None and doc["scheduled_start"] is None


@pytest.mark.asyncio
async def test_reschedule_stage_removes_later_scheduled_stages_and_leaves_unrelated_tasks(removed_google):
    """AC36a、AC36c、AC39：重新排程階段 1 → 後面已排程、沒完成的階段事件也刪、編號也清；不相關的任務不變。"""
    await _staged("p", [("ev-1", "To Do"), ("ev-2", "To Do"), ("ev-3", "To Do")])
    await _scheduled("other", "ev-other")

    result = await _reschedule("manual:p-1")

    assert result["failed"] == []
    assert sorted(removed_google["deleted"]) == ["ev-1", "ev-2", "ev-3"]
    assert [await _event_id(t) for t in ("p-1", "p-2", "p-3")] == [None, None, None]
    assert await _event_id("other") == "ev-other"


@pytest.mark.asyncio
async def test_reschedule_stage_leaves_earlier_and_done_stages(removed_google):
    """AC40：重新排程階段 2 → 前面的階段、已完成的後面階段不變。"""
    await _staged("p", [("ev-1", "To Do"), ("ev-2", "To Do"), ("ev-3", "Done")])

    result = await _reschedule("manual:p-2")

    assert result["failed"] == []
    assert [await _event_id(t) for t in ("p-1", "p-2", "p-3")] == ["ev-1", None, "ev-3"]
    assert removed_google["deleted"] == ["ev-2"]


@pytest.mark.asyncio
async def test_reschedule_stage_in_same_request_is_not_removed_twice(removed_google):
    """AC39：後面的階段也在這次請求裡 → 由它自己處理，不重複刪除。"""
    await _staged("p", [("ev-1", "To Do"), ("ev-2", "To Do")])

    result = await _reschedule("manual:p-1", "manual:p-2")

    assert result["failed"] == []
    assert sorted(removed_google["deleted"]) == ["ev-1", "ev-2"]


@pytest.mark.asyncio
async def test_reschedule_event_already_gone_on_google_still_clears_event_id():
    """AC41：Google 刪除回 404 → 當作成功，編號照樣清掉（走真正的 delete_calendar_events）。"""
    import httpx
    import services.google.calendar_service as calendar_service
    await _scheduled("t", "ev-t")
    request = httpx.Request("DELETE", "https://example.com")

    async def mock_connected(user_id):
        return True

    async def mock_token(user_id):
        return "token", "primary"

    async def mock_delete(access_token, calendar_id, event_id, **_kwargs):
        raise httpx.HTTPStatusError("gone", request=request, response=httpx.Response(404, request=request))

    patches = pytest.MonkeyPatch()
    try:
        patches.setattr(calendar_service, "is_google_calendar_connected", mock_connected)
        patches.setattr(calendar_service, "_get_access_token_and_primary_calendar_id", mock_token)
        patches.setattr(calendar_service, "delete_calendar_event", mock_delete)

        result = await _reschedule("manual:t")
        assert await _event_id("t") is None
    finally:
        patches.undo()
        await db.manual_tasks.delete_many({"user_id": REMOVED_USER["sub"]})

    assert result == {"succeeded": ["manual:t"], "failed": []}


@pytest.mark.asyncio
async def test_reschedule_event_id_replaced_meanwhile_fails_and_keeps_new_value(removed_google):
    """AC42：處理期間編號被換成別的值 → 這一項失敗，新的值不被清掉。"""
    await _scheduled("t", "ev-t")

    async def rescheduled_in_other_tab(event_ids):
        await db.manual_tasks.update_one({"_id": "t"}, {"$set": {"calendar_event_id": "ev-t-new"}})

    removed_google["on_delete"] = rescheduled_in_other_tab

    result = await _reschedule("manual:t")

    assert _failed_ids(result) == ["manual:t"]
    assert await _event_id("t") == "ev-t-new"


@pytest.mark.asyncio
async def test_reschedule_other_users_and_missing_ids_fail_with_same_reason_and_others_continue(removed_google):
    """AC43：別人的、不存在的任務 id → 這一項失敗、原因相同；別人的任務不變，自己的照常處理。"""
    await _scheduled("others", "ev-others", user_id=OTHER_USER)
    await _scheduled("mine", "ev-mine")

    result = await _reschedule("manual:others", "manual:missing", "manual:mine")

    reasons = {f["task_id"]: f["reason"] for f in result["failed"]}
    assert set(reasons) == {"manual:others", "manual:missing"}
    assert reasons["manual:others"] == reasons["manual:missing"]
    assert result["succeeded"] == ["manual:mine"]
    assert await _event_id("others") == "ev-others"
    assert removed_google["deleted"] == ["ev-mine"]


@pytest.mark.asyncio
async def test_reschedule_parent_and_done_tasks_fail_and_change_nothing(removed_google):
    """AC44：主任務、已完成的任務 → 列為失敗，不呼叫 Google，資料不變。"""
    await _staged("p", [("ev-1", "To Do")])
    await _scheduled("done", "ev-done", status="Done")

    result = await _reschedule("manual:p", "manual:done")

    assert _failed_ids(result) == ["manual:p", "manual:done"]
    assert removed_google["deleted"] == []
    assert await _event_id("done") == "ev-done"
    assert await _event_id("p-1") == "ev-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    ExternalServiceError("Google 暫時無法處理請求", error_code="UPSTREAM_ERROR"),
    ReauthRequiredError("請重新連接"),
], ids=["google-5xx", "reauth"])
async def test_reschedule_google_error_stops_request_and_keeps_later_tasks(removed_google, error):
    """AC45、AC46：呼叫 Google 失敗（包括授權失效）→ 丟出錯誤；前面成功的不復原，後面還沒處理的編號與事件不變。"""
    await _scheduled("a", "ev-a")
    await _scheduled("b", "ev-b")
    await _scheduled("c", "ev-c")

    async def fail_on_b(event_ids):
        if "ev-b" in event_ids:
            raise error

    removed_google["on_delete"] = fail_on_b

    with pytest.raises(AppError) as exc_info:
        await _reschedule("manual:a", "manual:b", "manual:c")

    assert exc_info.value.error_code == error.error_code
    assert [await _event_id(t) for t in ("a", "b", "c")] == [None, "ev-b", "ev-c"]
    assert removed_google["deleted"] == ["ev-a"]


@pytest.mark.asyncio
async def test_reschedule_task_without_event_id_succeeds_without_calling_google(removed_google):
    """AC47：沒有事件編號的任務 → 不呼叫 Google，算成功。"""
    await _manual("t", None)

    result = await _reschedule("manual:t")

    assert result == {"succeeded": ["manual:t"], "failed": []}
    assert removed_google["deleted"] == []


@pytest.mark.asyncio
async def test_reschedule_duplicate_ids_are_processed_once(removed_google):
    """AC49：同一個任務在一個請求裡出現兩次 → 只刪一次事件，結果列一次成功。"""
    await _scheduled("t", "ev-t")

    result = await _reschedule("manual:t", "manual:t")

    assert result == {"succeeded": ["manual:t"], "failed": []}
    assert removed_google["deleted"] == ["ev-t"]


# ---------- stage-transactions：拖拉排序與 resolve 刪除任務的資料庫寫入用交易（ADR 0008）----------

async def _race(blocked, paused, resume, other):
    """先送出 blocked，等它停在 paused；執行 other 到完成；再讓 blocked 繼續。回傳 (blocked 的結果或例外, other 的結果或例外)。"""
    blocked_task = asyncio.ensure_future(blocked)
    waiter = asyncio.ensure_future(paused.wait())
    await asyncio.wait({blocked_task, waiter}, timeout=5, return_when=asyncio.FIRST_COMPLETED)
    assert paused.is_set(), f"請求沒有停在預期的位置：{blocked_task.exception() if blocked_task.done() else '逾時'}"
    try:
        other_result = await other
    except Exception as e:
        other_result = e
    resume.set()
    blocked_results = await asyncio.gather(blocked_task, return_exceptions=True)
    return blocked_results[0], other_result


def _pause_once_before(monkeypatch, target, name):
    """target.name 第一次被呼叫時在執行前停住（讀完、寫入前），等 resume 才繼續；交易重跑時不再停。"""
    real = getattr(target, name)
    paused, resume = asyncio.Event(), asyncio.Event()
    used = []

    async def wrapper(*args, **kwargs):
        if not used:
            used.append(True)
            paused.set()
            await asyncio.wait_for(resume.wait(), timeout=5)
        return await real(*args, **kwargs)

    monkeypatch.setattr(target, name, wrapper)
    return paused, resume


async def _reorder(*composite_ids):
    return await schedule_router.reorder_schedule_tasks(
        ScheduleReorderInput(items=[{"task_id": task_id} for task_id in composite_ids]), clerk_user=STAGE_USER,
    )


@pytest.mark.asyncio
async def test_stage_transactions_ac9_reorder_failing_on_last_write_changes_nothing(stage_tasks, monkeypatch):
    """stage-transactions AC9：拖拉 2 個手動任務與 1 個 GitHub 項目，前面的項目已寫入、寫入最後一個項目時資料庫出錯 → 丟 PyMongoError；3 個項目的 sort_order、priority 都和拖拉前相同。"""
    await _manual("m1", user_id=STAGE_USER["sub"])
    await _manual("m2", user_id=STAGE_USER["sub"])
    await db.github_issues.insert_one({"id": 7, "user_id": STAGE_USER["sub"], "platform_title": "issue", "sort_order": 9, "priority": "Low"})
    before = (
        [await db.manual_tasks.find_one({"_id": task_id}) for task_id in ("m1", "m2")],
        await db.github_issues.find_one({"id": 7}),
    )
    real_update_one = db.manual_tasks.update_one

    async def write_then_fail_on_last(*args, **kwargs):
        await real_update_one(*args, **kwargs)
        if args[0]["_id"] == "m2":
            raise PyMongoError("db down")

    monkeypatch.setattr(db.manual_tasks, "update_one", write_then_fail_on_last)

    with pytest.raises(PyMongoError):
        await schedule_router.reorder_schedule_tasks(
            ScheduleReorderInput(items=[
                {"task_id": "github:7", "priority": "High"}, {"task_id": "manual:m1", "priority": "High"},
                {"task_id": "manual:m2", "priority": "Medium"},
            ]),
            clerk_user=STAGE_USER,
        )

    after = (
        [await db.manual_tasks.find_one({"_id": task_id}) for task_id in ("m1", "m2")],
        await db.github_issues.find_one({"id": 7}),
    )
    assert after == before


@pytest.mark.asyncio
async def test_stage_transactions_ac10_resolve_delete_failing_on_subtask_document_stops_the_request(removed_google, monkeypatch):
    """
    stage-transactions AC10：resolve 的 delete 依序有子任務 S 與一般任務 T，刪 S 的子任務文件時資料庫出錯
    → 整個請求丟 PyMongoError；S 與它的主任務都還在；T 沒有被刪。
    """
    await _staged("p", [("ev-1", "To Do"), ("ev-2", "To Do")])
    await _manual("plain", "ev-plain")
    removed_google["gone"] = {"ev-1", "ev-plain"}
    docs_before = [await db.manual_tasks.find_one({"_id": task_id}) for task_id in ("p", "p-1", "p-2", "plain")]
    monkeypatch.setattr(db.manual_tasks, "delete_one", lambda *args, **kwargs: _raise_db_down())

    with pytest.raises(PyMongoError):
        await _resolve(delete=["manual:p-1", "manual:plain"])

    assert [await db.manual_tasks.find_one({"_id": task_id}) for task_id in ("p", "p-1", "p-2", "plain")] == docs_before


async def _raise_db_down():
    raise PyMongoError("db down")


@pytest.mark.asyncio
async def test_stage_transactions_ac12_concurrent_due_date_changes_that_swap_the_order_are_rejected(stage_tasks, monkeypatch):
    """
    stage-transactions AC12：階段 1、2 的截止日是 D1 < D2。B（階段 2 改成 X）讀完後停住，A 把階段 1 改成 Y（D1 < X < Y < D2）並提交，B 再繼續
    → A 成功；B 丟 InvalidRequestError；階段 1 是 Y、階段 2 是 D2。
    """
    import crud.schedulable_items as schedulable_items
    day = lambda d: datetime(2030, 1, d, tzinfo=timezone.utc)
    await stage_tasks(stages=(("High", day(10)), ("High", day(30))))
    paused, resume = _pause_once_before(monkeypatch, schedulable_items, "update_stage_task")

    b, a = await _race(
        schedule_router.update_schedule_task_fields(
            ScheduleTaskFieldsUpdate(task_id="manual:ss2", due_date=day(15)), clerk_user=STAGE_USER),
        paused, resume,
        schedule_router.update_schedule_task_fields(
            ScheduleTaskFieldsUpdate(task_id="manual:ss1", due_date=day(20)), clerk_user=STAGE_USER),
    )

    assert a["task_id"] == "manual:ss1" and a["updated"] is True
    assert isinstance(b, InvalidRequestError), b
    assert (await db.manual_tasks.find_one({"_id": "ss1"}))["due_date"] == day(20)
    assert (await db.manual_tasks.find_one({"_id": "ss2"}))["due_date"] == day(30)


@pytest.mark.asyncio
async def test_stage_transactions_ac16_two_reorders_at_the_same_time_keep_the_later_commit_whole(stage_tasks, monkeypatch):
    """stage-transactions AC16：3 個任務，請求 A 送出 [1,2,3]、請求 B 送出 [3,2,1]；B 讀完後停住，A 提交，B 再繼續 → 兩個都成功；3 個任務的 sort_order 都等於 B 送出的順序。"""
    import crud.schedulable_items as schedulable_items
    for task_id in ("o1", "o2", "o3"):
        await _manual(task_id, user_id=STAGE_USER["sub"])
    paused, resume = _pause_once_before(monkeypatch, schedulable_items, "write_manual_task_order")

    b, a = await _race(
        _reorder("manual:o3", "manual:o2", "manual:o1"), paused, resume, _reorder("manual:o1", "manual:o2", "manual:o3"),
    )

    assert isinstance(a, list) and isinstance(b, list), (a, b)
    orders = {task_id: (await db.manual_tasks.find_one({"_id": task_id}))["sort_order"] for task_id in ("o1", "o2", "o3")}
    assert orders == {"o3": 0, "o2": 1, "o1": 2}


@pytest.mark.asyncio
async def test_stage_transactions_ac16_reorders_writing_at_the_same_time_never_mix_their_orders(stage_tasks, monkeypatch):
    """
    stage-transactions AC16、需求 11：3 個任務；B（[3,2,1]）寫完第一筆後停住，A（[1,2,3]）開始寫入，
    確認 A 因寫入衝突至少重跑一次後才放行 B → 兩個都成功；3 個任務的 sort_order 都等於 A 的順序，不是兩份混合。
    """
    import crud.schedulable_items as schedulable_items
    for task_id in ("o1", "o2", "o3"):
        await _manual(task_id, user_id=STAGE_USER["sub"])
    reads = []
    a_retried, b_paused, b_done = asyncio.Event(), asyncio.Event(), asyncio.Event()
    real_read = schedulable_items.get_manual_tasks_by_user_id
    real_update = db.manual_tasks.update_one
    b_wrote_first = []

    async def counting_read(*args, **kwargs):
        # 每次交易（含重跑）都會讀一次：B 一次、A 第一次一次，第三次起就是 A 重跑
        reads.append(True)
        if len(reads) == 3:
            # A 重跑的第一個動作：放行 B，等 B 提交完才讀，A 重跑時才會讀到 B 的結果
            a_retried.set()
            await asyncio.wait_for(b_done.wait(), timeout=5)
        return await real_read(*args, **kwargs)

    async def pause_after_first_write(*args, **kwargs):
        result = await real_update(*args, **kwargs)
        if not b_wrote_first:
            b_wrote_first.append(True)
            b_paused.set()
            await asyncio.wait_for(a_retried.wait(), timeout=5)
        return result

    monkeypatch.setattr(schedulable_items, "get_manual_tasks_by_user_id", counting_read)
    monkeypatch.setattr(db.manual_tasks, "update_one", pause_after_first_write)

    b_task = asyncio.ensure_future(_reorder("manual:o3", "manual:o2", "manual:o1"))
    b_task.add_done_callback(lambda _: b_done.set())
    await asyncio.wait_for(b_paused.wait(), timeout=5)
    a_task = asyncio.ensure_future(_reorder("manual:o1", "manual:o2", "manual:o3"))
    b, a = await asyncio.wait_for(asyncio.gather(b_task, a_task, return_exceptions=True), timeout=20)

    assert isinstance(a, list) and isinstance(b, list), (a, b)
    assert len(reads) >= 3
    orders = {task_id: (await db.manual_tasks.find_one({"_id": task_id}))["sort_order"] for task_id in ("o1", "o2", "o3")}
    assert orders == {"o1": 0, "o2": 1, "o3": 2}


@pytest.mark.asyncio
async def test_issue241_ac8_resolve_delete_lists_task_written_during_delete_in_failed_and_continues(removed_google):
    """issue-241-delete-during-confirm AC8：刪 A 時舊編號先被清掉、確認排程又寫回新編號 → A 保留並列進 failed（error_code 為 null），B 照常刪除。"""
    from crud.schedulable_items import clear_calendar_event_id_for_composite, set_calendar_event_id_for_composite
    from datetime import timedelta

    await _manual("a241", "ev-a")
    await _manual("b241", "ev-b")
    removed_google["gone"] = {"ev-a", "ev-b"}

    async def another_tab_and_confirm(event_ids):
        if event_ids == ["ev-a"]:
            await clear_calendar_event_id_for_composite(REMOVED_USER["sub"], "manual:a241", "ev-a")
            start = datetime(2030, 1, 1, 9, 0, tzinfo=timezone.utc)
            await set_calendar_event_id_for_composite(
                REMOVED_USER["sub"], "manual:a241", "new-event", start, start + timedelta(hours=1),
            )

    removed_google["on_delete"] = another_tab_and_confirm

    result = await _resolve(delete=["manual:a241", "manual:b241"])

    assert result["failed"] == [
        {"task_id": "manual:a241", "reason": "任務的 Google 日曆事件已經變更，請重新整理後再試", "error_code": None},
    ]
    assert await _event_id("a241") == "new-event"
    assert await _event_id("b241") == "<deleted>"
