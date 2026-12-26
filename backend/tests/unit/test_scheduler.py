from datetime import date, datetime, timedelta, timezone

import pytest

from services.scheduler import (
    AffectedTasks,
    build_schedule_suggestion,
    apply_blocked_periods,
    mark_previous_stage_writes,
    extract_task_snapshot_values,
    find_affected_tasks,
    replan_suggestion,
    _sortable_due_date,
)


def _task(id, title, priority, status="To Do", due_date=None, duration=None, sort_order=None, calendar_event_id=None):
    return {
        "id": id, "title": title, "priority": priority, "status": status,
        "due_date": due_date, "duration": duration, "sort_order": sort_order,
        "calendar_event_id": calendar_event_id,
    }


def _slot(start_iso, end_iso):
    return {"start": start_iso, "end": end_iso}


# 固定的基準時間，早於所有截止日，避免被判斷為緊急任務
NOW = datetime(2026, 8, 1, tzinfo=timezone.utc)


def test_high_priority_scheduled_before_low_when_only_one_slot_fits_one_task():
    """優先度高的先排：只有一個空檔、只夠排一個任務時，High 排進去，Low 進 unscheduled 並附上原因。"""
    tasks = [
        _task("t1", "低優先", "Low"),
        _task("t2", "高優先", "High"),
    ]
    # 一個 60 分鐘的空檔，只夠排一個任務
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T10:00:00Z")]

    result = build_schedule_suggestion(tasks, free_slots)

    assert len(result["scheduled"]) == 1
    assert result["scheduled"][0]["task_id"] == "t2"
    assert len(result["unscheduled"]) == 1
    assert result["unscheduled"][0]["task_id"] == "t1"
    assert result["unscheduled"][0]["reason"]


def test_priority_still_wins_over_sort_order_across_different_priorities():
    """priority 優先於 sort_order：Low 任務即使 sort_order 最小也排在 High 後面。"""
    tasks = [
        _task("t1", "High，沒特別排過序", "High"),
        _task("t2", "Low，但 sort_order=0", "Low", sort_order=0),
    ]
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T10:00:00Z")]

    result = build_schedule_suggestion(tasks, free_slots)

    assert result["scheduled"][0]["task_id"] == "t1"  # priority 較高，即使沒有 sort_order 也先排
    assert result["unscheduled"][0]["task_id"] == "t2"


def test_sort_order_breaks_ties_within_the_same_priority():
    """同一個 priority 內，sort_order 小的先排。"""
    tasks = [
        _task("t1", "同為 High，排序在後面", "High", sort_order=1),
        _task("t2", "同為 High，排序在前面", "High", sort_order=0),
    ]
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T10:00:00Z")]

    result = build_schedule_suggestion(tasks, free_slots)

    assert result["scheduled"][0]["task_id"] == "t2"
    assert result["unscheduled"][0]["task_id"] == "t1"


def test_tasks_without_sort_order_fall_back_to_due_date_and_are_sorted_after_ones_with_sort_order():
    """同 priority 內沒有 sort_order 的任務依 due_date 排，且排在有 sort_order 的後面。"""
    tasks = [
        _task("t1", "同為 Low，沒排過序", "Low", sort_order=None, due_date=datetime(2026, 9, 15)),
        _task("t2", "同為 Low，排過序 sort_order=0", "Low", sort_order=0, due_date=datetime(2026, 12, 1)),
    ]
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T10:00:00Z")]

    result = build_schedule_suggestion(tasks, free_slots, now=NOW)

    assert result["scheduled"][0]["task_id"] == "t2"
    assert result["unscheduled"][0]["task_id"] == "t1"


def test_tasks_already_confirmed_and_locked_are_excluded_from_scheduling():
    """有 calendar_event_id 的任務不出現在 scheduled 或 unscheduled。"""
    tasks = [
        _task("t1", "已鎖定的任務", "High", calendar_event_id="event-123"),
        _task("t2", "還沒排程的任務", "High"),
    ]
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T10:00:00Z")]

    result = build_schedule_suggestion(tasks, free_slots)

    all_task_ids = [t["task_id"] for t in result["scheduled"]] + [t["task_id"] for t in result["unscheduled"]]
    assert "t1" not in all_task_ids
    assert result["scheduled"][0]["task_id"] == "t2"


def test_same_priority_sorted_by_due_date_earliest_first():
    """同優先度時，截止日早的先排。"""
    tasks = [
        _task("t1", "晚一點的deadline", "High", due_date=datetime(2026, 9, 20)),
        _task("t2", "早一點的deadline", "High", due_date=datetime(2026, 9, 12)),
    ]
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T10:00:00Z")]

    result = build_schedule_suggestion(tasks, free_slots, now=NOW)

    assert len(result["scheduled"]) == 1
    assert result["scheduled"][0]["task_id"] == "t2"


def test_task_without_due_date_sorted_after_ones_with_due_date_in_same_priority():
    """同優先度下，沒有截止日的排在有截止日的後面。"""
    tasks = [
        _task("t1", "沒有deadline", "High", due_date=None),
        _task("t2", "有deadline", "High", due_date=datetime(2026, 9, 12)),
    ]
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T10:00:00Z")]

    result = build_schedule_suggestion(tasks, free_slots, now=NOW)

    assert result["scheduled"][0]["task_id"] == "t2"
    assert result["unscheduled"][0]["task_id"] == "t1"


def test_done_tasks_are_excluded():
    """已完成（Done）的任務不排進行程。"""
    tasks = [
        _task("t1", "已完成", "High", status="Done"),
        _task("t2", "還沒做", "Low"),
    ]
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T10:00:00Z")]

    result = build_schedule_suggestion(tasks, free_slots)

    assert len(result["scheduled"]) == 1
    assert result["scheduled"][0]["task_id"] == "t2"


def test_multiple_tasks_fill_sequentially_within_one_long_slot():
    """一個長空檔可以依序塞多個任務，第二個接在第一個結束時間之後開始，不能重疊。"""
    tasks = [
        _task("t1", "任務一", "High"),
        _task("t2", "任務二", "High"),
    ]
    # 一個 2 小時的空檔，足夠塞兩個 60 分鐘任務
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T11:00:00Z")]

    result = build_schedule_suggestion(tasks, free_slots)

    assert len(result["scheduled"]) == 2
    assert result["unscheduled"] == []

    first, second = result["scheduled"]
    assert first["start"] == datetime(2026, 9, 10, 9, 0, tzinfo=timezone.utc)
    assert first["end"] == datetime(2026, 9, 10, 10, 0, tzinfo=timezone.utc)
    # 第二個任務接續在第一個任務結束的時間點開始，不能重疊
    assert second["start"] == first["end"]
    assert second["end"] == datetime(2026, 9, 10, 11, 0, tzinfo=timezone.utc)


def test_task_that_does_not_fit_any_slot_is_unscheduled_with_reason():
    """塞不進任何空檔的任務 → 放進 unscheduled，並附上包含「空檔」的原因。"""
    tasks = [_task("t1", "太大的任務", "High")]
    # 空檔只有 30 分鐘，塞不下預設 60 分鐘的任務
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T09:30:00Z")]

    result = build_schedule_suggestion(tasks, free_slots)

    assert result["scheduled"] == []
    assert len(result["unscheduled"]) == 1
    assert result["unscheduled"][0]["task_id"] == "t1"
    assert "空檔" in result["unscheduled"][0]["reason"]


def test_free_slots_out_of_order_are_still_used_earliest_first():
    """空檔沒照時間排序也要能用：永遠先用最早的空檔。"""
    tasks = [_task("t1", "任務", "High")]
    free_slots = [
        _slot("2026-09-11T09:00:00Z", "2026-09-11T10:00:00Z"),
        _slot("2026-09-10T09:00:00Z", "2026-09-10T10:00:00Z"),  # 比上面早，但排在後面
    ]

    result = build_schedule_suggestion(tasks, free_slots)

    assert result["scheduled"][0]["start"] == datetime(2026, 9, 10, 9, 0, tzinfo=timezone.utc)


def test_custom_task_duration_minutes():
    """指定每個任務的預設時長為 20 分鐘 → 一個 60 分鐘的空檔可以塞下 3 個任務。"""
    tasks = [
        _task("t1", "任務一", "High"),
        _task("t2", "任務二", "High"),
        _task("t3", "任務三", "High"),
    ]
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T10:00:00Z")]

    # 每個任務只佔 20 分鐘，一個 60 分鐘的空檔應該可以塞下 3 個
    result = build_schedule_suggestion(tasks, free_slots, task_duration_minutes=20)

    assert len(result["scheduled"]) == 3
    assert result["unscheduled"] == []


def test_each_task_uses_its_own_duration_field():
    """每個任務用自己的 duration 欄位（90 分鐘、30 分鐘）排，不是全部用同一個預設時長。"""
    tasks = [
        _task("t1", "任務一", "High", duration=90),
        _task("t2", "任務二", "Medium", duration=30),
    ]
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T11:00:00Z")]  # 2 小時

    result = build_schedule_suggestion(tasks, free_slots)

    assert len(result["scheduled"]) == 2
    first, second = result["scheduled"]
    assert first["end"] - first["start"] == timedelta(minutes=90)
    assert second["end"] - second["start"] == timedelta(minutes=30)


def test_small_task_can_still_use_a_slot_too_small_for_an_earlier_big_task():
    """大任務放不下的空檔要保留給後面較小的任務。"""
    tasks = [
        # 兩個都是 High，用 due_date 確保「大任務」先被處理（早 deadline 先排）
        _task("big", "大任務", "High", duration=90, due_date=datetime(2026, 9, 15)),
        _task("small", "小任務", "High", duration=15, due_date=datetime(2026, 9, 20)),
    ]
    free_slots = [
        _slot("2026-09-10T09:00:00Z", "2026-09-10T09:20:00Z"),  # 20 分鐘
        _slot("2026-09-10T10:00:00Z", "2026-09-10T11:30:00Z"),  # 90 分鐘
    ]

    result = build_schedule_suggestion(tasks, free_slots, now=NOW)

    assert result["unscheduled"] == []
    by_id = {s["task_id"]: s for s in result["scheduled"]}
    assert by_id["big"]["start"] == datetime(2026, 9, 10, 10, 0, tzinfo=timezone.utc)
    assert by_id["small"]["start"] == datetime(2026, 9, 10, 9, 0, tzinfo=timezone.utc)


def test_task_without_duration_falls_back_to_default():
    """任務沒填時長 → 退回預設的 60 分鐘。"""
    tasks = [_task("t1", "沒填時長的任務", "High", duration=None)]
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T10:00:00Z")]

    result = build_schedule_suggestion(tasks, free_slots)

    assert result["scheduled"][0]["end"] - result["scheduled"][0]["start"] == timedelta(minutes=60)


def test_task_without_priority_is_scheduled_as_medium():
    """AC26：沒有優先度的任務當成 Medium 排程，建議裡它的 priority 是 Medium，不跳過。"""
    tasks = [
        {"id": "t1", "title": "沒有優先度", "priority": None, "status": "To Do"},
        {"id": "t2", "title": "沒有 priority 欄位", "status": "To Do"},
    ]
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T10:00:00Z")]

    result = build_schedule_suggestion(tasks, free_slots, task_duration_minutes=30)

    assert [(t["task_id"], t["priority"]) for t in result["scheduled"]] == [("t1", "Medium"), ("t2", "Medium")]


def test_task_without_priority_is_unscheduled_with_medium_priority_when_no_slot_fits():
    """AC26：沒有優先度的任務放不進空檔時，列在 unscheduled，priority 也是 Medium。"""
    tasks = [{"id": "t1", "title": "沒有優先度", "priority": None, "status": "To Do"}]

    result = build_schedule_suggestion(tasks, [])

    assert [(t["task_id"], t["priority"]) for t in result["unscheduled"]] == [("t1", "Medium")]


def test_task_without_priority_ranks_equal_to_medium():
    """AC26a：沒有優先度的任務排序時和 Medium 同等級（依 sort_order），在 High 之後、Low 之前。"""
    tasks = [
        _task("low", "低", "Low", sort_order=0),
        {**_task("none", "沒有優先度", "Medium", sort_order=2), "priority": None},
        _task("medium", "中", "Medium", sort_order=1),
        _task("high", "高", "High", sort_order=3),
    ]
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T18:00:00Z")]

    result = build_schedule_suggestion(tasks, free_slots, task_duration_minutes=30)

    assert [t["task_id"] for t in result["scheduled"]] == ["high", "medium", "none", "low"]


def test_task_missing_other_required_field_is_still_skipped():
    """缺 id 或標題的壞資料仍然跳過，不讓整個請求失敗。"""
    tasks = [
        {"id": "t1", "title": "", "priority": "High", "status": "To Do"},
        _task("t2", "正常任務", "High"),
    ]
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T10:00:00Z")]

    result = build_schedule_suggestion(tasks, free_slots)

    assert [t["task_id"] for t in result["scheduled"]] == ["t2"]
    assert result["unscheduled"] == []


def test_deadline_set_by_user_is_used_as_deadline():
    """AC19：任務的 due_date（使用者在排程精靈設的截止日）就是排程的截止時間，來不及時列入 unscheduled。"""
    due = datetime(2026, 9, 10, 9, 30, tzinfo=timezone.utc)
    tasks = [_task("t1", "任務", "High", due_date=due, duration=60)]
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T18:00:00Z")]

    result = build_schedule_suggestion(tasks, free_slots, now=datetime(2026, 9, 1, tzinfo=timezone.utc))

    assert result["scheduled"] == []
    assert result["unscheduled"][0]["task_id"] == "t1"


def test_sortable_due_date_puts_missing_due_date_last():
    """排序用的截止日帶 UTC 時區，沒有截止日的排在任何截止日之後。"""
    aware = datetime(2026, 9, 10, 9, 0, tzinfo=timezone.utc)

    assert _sortable_due_date(aware) == aware
    assert _sortable_due_date(None) > _sortable_due_date(aware)


def test_slot_missing_start_or_end_is_skipped_not_crashed():
    """空檔缺 start 或 end（壞資料）→ 跳過那個空檔，用下一個正常的空檔排。"""
    tasks = [_task("t1", "任務", "High")]
    free_slots = [
        {"start": "2026-09-10T09:00:00Z", "end": None},  # 壞資料，跳過
        _slot("2026-09-10T10:00:00Z", "2026-09-10T11:00:00Z"),
    ]

    result = build_schedule_suggestion(tasks, free_slots)

    assert len(result["scheduled"]) == 1
    assert result["scheduled"][0]["start"] == datetime(2026, 9, 10, 10, 0, tzinfo=timezone.utc)


# ---------- buffer_minutes ----------

def test_buffer_minutes_zero_keeps_tasks_back_to_back():
    """buffer_minutes 預設 0：兩個任務加起來剛好塞滿空檔，完全貼著排。"""
    tasks = [
        _task("t1", "T1", "High", sort_order=0, duration=60),
        _task("t2", "T2", "High", sort_order=1, duration=30),
    ]
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T10:30:00Z")]

    result = build_schedule_suggestion(tasks, free_slots)

    assert [t["task_id"] for t in result["scheduled"]] == ["t1", "t2"]
    assert result["unscheduled"] == []


def test_buffer_minutes_leaves_gap_that_can_push_next_task_to_unscheduled():
    """buffer_minutes>0：任務之間留緩衝時間，同一個空檔可能因此塞不下原本剛好塞得下的任務。"""
    tasks = [
        _task("t1", "T1", "High", sort_order=0, duration=60),
        _task("t2", "T2", "High", sort_order=1, duration=30),
    ]
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T10:30:00Z")]

    result = build_schedule_suggestion(tasks, free_slots, buffer_minutes=15)

    assert [t["task_id"] for t in result["scheduled"]] == ["t1"]
    assert [t["task_id"] for t in result["unscheduled"]] == ["t2"]


# ---------- daily_max_minutes ----------

def test_daily_max_minutes_spills_task_over_to_a_later_day_slot():
    """同一天已經排到上限 → 該天剩下的空檔先跳過，改用別天的空檔，不會整段消耗掉。"""
    tasks = [
        _task("t1", "T1", "High", sort_order=0, duration=60),
        _task("t2", "T2", "High", sort_order=1, duration=60),
    ]
    free_slots = [
        _slot("2026-09-10T09:00:00Z", "2026-09-10T12:00:00Z"),
        _slot("2026-09-11T09:00:00Z", "2026-09-11T12:00:00Z"),
    ]

    result = build_schedule_suggestion(tasks, free_slots, daily_max_minutes=60)

    assert result["unscheduled"] == []
    scheduled_by_id = {t["task_id"]: t for t in result["scheduled"]}
    assert scheduled_by_id["t1"]["start"] == datetime(2026, 9, 10, 9, 0, tzinfo=timezone.utc)
    assert scheduled_by_id["t2"]["start"] == datetime(2026, 9, 11, 9, 0, tzinfo=timezone.utc)


def test_daily_max_minutes_none_means_no_cap():
    """daily_max_minutes 沒帶（None）→ 不做任何每日上限限制，維持原本行為。"""
    tasks = [
        _task("t1", "T1", "High", sort_order=0, duration=60),
        _task("t2", "T2", "High", sort_order=1, duration=60),
    ]
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T12:00:00Z")]

    result = build_schedule_suggestion(tasks, free_slots)

    assert [t["task_id"] for t in result["scheduled"]] == ["t1", "t2"]


# ---------- apply_blocked_periods ----------


# ---------- 緊急任務（24 小時內到期）與截止日檢查 ----------

def test_urgent_low_priority_task_is_scheduled_before_non_urgent_high_priority_task():
    """24 小時內到期的 Low 任務排在下週到期的 High 任務前面。"""
    now = datetime(2026, 9, 10, 18, 0, tzinfo=timezone.utc)
    tasks = [
        _task("report", "下週要交的報告", "High", duration=120, due_date=datetime(2026, 9, 17, tzinfo=timezone.utc)),
        _task("homework", "今晚要交的作業", "Low", duration=60, due_date=datetime(2026, 9, 10, 23, 59, tzinfo=timezone.utc)),
    ]
    free_slots = [
        _slot("2026-09-10T19:00:00Z", "2026-09-10T21:00:00Z"),  # 今晚只剩這段
        _slot("2026-09-11T09:00:00Z", "2026-09-11T12:00:00Z"),
    ]

    result = build_schedule_suggestion(tasks, free_slots, now=now)

    by_id = {s["task_id"]: s for s in result["scheduled"]}
    assert by_id["homework"]["start"] == datetime(2026, 9, 10, 19, 0, tzinfo=timezone.utc)
    assert by_id["report"]["start"] == datetime(2026, 9, 11, 9, 0, tzinfo=timezone.utc)
    assert result["unscheduled"] == []


def test_multiple_urgent_tasks_are_ordered_by_due_date_regardless_of_priority():
    """緊急任務之間依截止日早到晚（EDF），priority 不影響——都快到期了，先到期的先做。"""
    now = datetime(2026, 9, 10, 8, 0, tzinfo=timezone.utc)
    tasks = [
        _task("high_later", "High，晚上到期", "High", due_date=datetime(2026, 9, 10, 22, 0, tzinfo=timezone.utc)),
        _task("low_sooner", "Low，中午到期", "Low", due_date=datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc)),
    ]
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T11:00:00Z")]

    result = build_schedule_suggestion(tasks, free_slots, now=now)

    assert [s["task_id"] for s in result["scheduled"]] == ["low_sooner", "high_later"]


def test_task_is_not_placed_after_its_deadline():
    """唯一放得下的空檔在截止日之後 → 列入 unscheduled 並說明原因。"""
    now = datetime(2026, 9, 1, tzinfo=timezone.utc)
    tasks = [_task("t1", "9/10 中午前要交", "High", duration=60, due_date=datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc))]
    free_slots = [_slot("2026-09-10T13:00:00Z", "2026-09-10T15:00:00Z")]

    result = build_schedule_suggestion(tasks, free_slots, now=now)

    assert result["scheduled"] == []
    assert result["unscheduled"][0]["reason"] == "截止日前沒有足夠的空檔"


def test_task_skips_too_small_early_slot_but_still_fits_before_deadline():
    """第一個空檔太小但下一個仍在截止日前 → 照樣排入。"""
    now = datetime(2026, 9, 1, tzinfo=timezone.utc)
    tasks = [_task("t1", "任務", "High", duration=60, due_date=datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc))]
    free_slots = [
        _slot("2026-09-10T08:00:00Z", "2026-09-10T08:30:00Z"),  # 30 分鐘，太小
        _slot("2026-09-10T10:00:00Z", "2026-09-10T11:30:00Z"),
    ]

    result = build_schedule_suggestion(tasks, free_slots, now=now)

    assert result["scheduled"][0]["start"] == datetime(2026, 9, 10, 10, 0, tzinfo=timezone.utc)


def test_overdue_task_is_still_scheduled_as_soon_as_possible():
    """已過期的任務不套用截止日檢查，當成緊急任務盡早排入。"""
    now = datetime(2026, 9, 10, 8, 0, tzinfo=timezone.utc)
    tasks = [
        _task("high", "一般 High", "High"),
        _task("overdue", "昨天就該交了", "Low", due_date=datetime(2026, 9, 9, tzinfo=timezone.utc)),
    ]
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T10:00:00Z")]

    result = build_schedule_suggestion(tasks, free_slots, now=now)

    assert result["scheduled"][0]["task_id"] == "overdue"
    assert result["unscheduled"][0]["task_id"] == "high"


def test_deadline_with_non_utc_timezone_is_compared_at_the_same_instant():
    """截止日帶 +08:00 時要換算成 UTC 再和空檔比較。"""
    now = datetime(2026, 9, 1, tzinfo=timezone.utc)
    taipei = timezone(timedelta(hours=8))
    tasks = [_task("t1", "台灣時間 18:00 截止", "High", duration=60, due_date=datetime(2026, 9, 10, 18, 0, tzinfo=taipei))]
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T10:00:00Z")]

    result = build_schedule_suggestion(tasks, free_slots, now=now)

    assert result["scheduled"][0]["task_id"] == "t1"

def test_apply_blocked_periods_returns_input_unchanged_when_no_rules():
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T17:00:00Z")]

    result = apply_blocked_periods(free_slots)

    assert result is free_slots


def test_apply_blocked_periods_recurring_all_day_removes_whole_day_slot():
    """「週六、週日全天」這種規則：全天都不工作，那一天的空檔整個被挖掉。"""
    day = date(2026, 9, 12)
    free_slots = [_slot(f"{day}T09:00:00Z", f"{day}T17:00:00Z")]
    rule = {"days_of_week": [day.weekday()], "all_day": True}

    result = apply_blocked_periods(free_slots, blocked_recurring=[rule])

    assert result == []


def test_apply_blocked_periods_output_keeps_utc_marker_so_frontend_does_not_misread_it_as_local_time():
    """輸出的時間要帶 Z，否則前端會當成本地時間。"""
    day = date(2026, 9, 10)
    free_slots = [_slot(f"{day}T09:00:00Z", f"{day}T17:00:00Z")]
    rule = {"days_of_week": [day.weekday()], "all_day": False, "start_time": "12:00", "end_time": "13:00"}

    result = apply_blocked_periods(free_slots, blocked_recurring=[rule])

    for slot in result:
        assert slot["start"].endswith("Z")
        assert slot["end"].endswith("Z")


def test_apply_blocked_periods_recurring_time_range_splits_slot_into_two():
    """「每天中午 12:00-13:00」這種規則：把一個空檔從中間挖掉一段，變成前後兩段。"""
    day = date(2026, 9, 10)
    free_slots = [_slot(f"{day}T09:00:00Z", f"{day}T17:00:00Z")]
    rule = {"days_of_week": [day.weekday()], "all_day": False, "start_time": "12:00", "end_time": "13:00"}

    result = apply_blocked_periods(free_slots, blocked_recurring=[rule])

    assert result == [
        {"start": "2026-09-10T09:00:00Z", "end": "2026-09-10T12:00:00Z"},
        {"start": "2026-09-10T13:00:00Z", "end": "2026-09-10T17:00:00Z"},
    ]


def test_apply_blocked_periods_recurring_overnight_wrap_blocks_across_midnight():
    """跨過午夜的規律（例如「每天 22:00-08:00」）：拆成當天晚上跟隔天一早兩段一起挖掉。"""
    day = date(2026, 9, 10)
    next_day = day + timedelta(days=1)
    free_slots = [_slot(f"{day}T20:00:00Z", f"{next_day}T10:00:00Z")]
    rule = {
        "days_of_week": [day.weekday(), next_day.weekday()],
        "all_day": False, "start_time": "22:00", "end_time": "08:00",
    }

    result = apply_blocked_periods(free_slots, blocked_recurring=[rule])

    assert result == [
        {"start": "2026-09-10T20:00:00Z", "end": "2026-09-10T22:00:00Z"},
        {"start": "2026-09-11T08:00:00Z", "end": "2026-09-11T10:00:00Z"},
    ]


def test_apply_blocked_periods_exception_cuts_specific_range_out_of_slot():
    """這次排程期間內額外加的一次性例外時段，只挖掉那一段，不影響其他規律。"""
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T17:00:00Z")]
    exceptions = [{"start": "2026-09-10T14:00:00Z", "end": "2026-09-10T15:00:00Z"}]

    result = apply_blocked_periods(free_slots, blocked_exceptions=exceptions)

    assert result == [
        {"start": "2026-09-10T09:00:00Z", "end": "2026-09-10T14:00:00Z"},
        {"start": "2026-09-10T15:00:00Z", "end": "2026-09-10T17:00:00Z"},
    ]


def test_apply_blocked_periods_skips_malformed_slots_and_exceptions():
    """壞資料（缺 start/end）不該讓整個計算炸掉：壞的空檔跳過，壞的例外當沒這條規則。"""
    free_slots = [
        {"start": "2026-09-10T09:00:00Z", "end": None},
        _slot("2026-09-10T09:00:00Z", "2026-09-10T10:00:00Z"),
    ]
    exceptions = [{"start": "2026-09-10T09:30:00Z"}]  # 沒有 end，忽略這條

    result = apply_blocked_periods(free_slots, blocked_exceptions=exceptions)

    assert result == [{"start": "2026-09-10T09:00:00Z", "end": "2026-09-10T10:00:00Z"}]


def test_apply_blocked_periods_skips_recurring_rule_missing_start_or_end_time():
    """不是 all_day 又缺起訖時間的規則 → 略過，不丟例外。"""
    day = date(2026, 9, 10)
    free_slots = [_slot(f"{day}T09:00:00Z", f"{day}T17:00:00Z")]
    rule = {"days_of_week": [day.weekday()], "all_day": False, "start_time": None, "end_time": None}

    result = apply_blocked_periods(free_slots, blocked_recurring=[rule])

    assert result == [{"start": "2026-09-10T09:00:00Z", "end": "2026-09-10T17:00:00Z"}]


# ---------- 使用者時區：不工作時段、每日上限都要用當地時間算 ----------

EVERY_DAY = [0, 1, 2, 3, 4, 5, 6]


def test_apply_blocked_periods_uses_user_local_time_not_utc():
    """UTC+8 的「每天 22:00-08:00」要擋掉 UTC 14:00 到隔天 00:00。"""
    # 台灣時間 9/10 08:00 ~ 9/11 07:59
    free_slots = [_slot("2026-09-10T00:00:00Z", "2026-09-10T23:59:00Z")]
    rule = {"days_of_week": EVERY_DAY, "all_day": False, "start_time": "22:00", "end_time": "08:00"}

    result = apply_blocked_periods(free_slots, blocked_recurring=[rule], tz_name="Asia/Taipei")

    # 剩下台灣時間 08:00-22:00，換回 UTC 就是 00:00-14:00
    assert result == [_slot("2026-09-10T00:00:00Z", "2026-09-10T14:00:00Z")]


def test_apply_blocked_periods_exception_is_an_exact_instant_regardless_of_timezone():
    """一次性例外是 UTC 時刻，不受使用者時區影響。"""
    free_slots = [_slot("2026-09-10T00:00:00Z", "2026-09-10T06:00:00Z")]
    exception = {"start": "2026-09-10T02:00:00Z", "end": "2026-09-10T03:00:00Z"}

    result = apply_blocked_periods(free_slots, blocked_exceptions=[exception], tz_name="Asia/Taipei")

    assert result == [
        _slot("2026-09-10T00:00:00Z", "2026-09-10T02:00:00Z"),
        _slot("2026-09-10T03:00:00Z", "2026-09-10T06:00:00Z"),
    ]


def test_daily_max_minutes_counts_days_in_user_local_time():
    """每日上限以當地日期計算：同一個 UTC 日在台灣可能是兩天。"""
    tasks = [
        _task("t1", "任務一", "High", duration=60),
        _task("t2", "任務二", "High", duration=60),
    ]
    free_slots = [
        _slot("2026-09-10T15:00:00Z", "2026-09-10T16:00:00Z"),  # 台灣 9/10 23:00
        _slot("2026-09-10T17:00:00Z", "2026-09-10T18:00:00Z"),  # 台灣 9/11 01:00
    ]

    result = build_schedule_suggestion(tasks, free_slots, daily_max_minutes=60, now=NOW, tz_name="Asia/Taipei")

    assert len(result["scheduled"]) == 2
    assert result["unscheduled"] == []


# ---------- 確認排程的測試資料 ----------


def _scheduled_item(task_id, start_hour, end_hour):
    return {
        "task_id": task_id, "title": task_id, "priority": "High",
        "start": datetime(2026, 9, 10, start_hour, 0, tzinfo=timezone.utc),
        "end": datetime(2026, 9, 10, end_hour, 0, tzinfo=timezone.utc),
    }


def _current_task(task_id, status="To Do", calendar_event_id=None):
    return {"id": task_id, "title": task_id, "status": status, "calendar_event_id": calendar_event_id}


# ---------- 階段任務：子任務依階段先後排程 ----------

def _stage(id, parent, stage, priority="Medium", status="To Do", due_date=None, duration=60, calendar_event_id=None, sort_order=None):
    return {
        "id": id, "title": id, "priority": priority, "status": status, "due_date": due_date,
        "duration": duration, "sort_order": sort_order, "calendar_event_id": calendar_event_id,
        "parent_id": parent, "stage": stage,
    }


def _parent(id):
    return {"id": id, "title": id, "priority": None, "status": "To Do", "is_parent": True, "calendar_event_id": None}


def test_ac21_parent_task_is_never_scheduled():
    """AC21：主任務只是容器，不會出現在排程建議的 scheduled 或 unscheduled 裡。"""
    tasks = [_parent("p"), _stage("s1", "p", 1)]
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T12:00:00Z")]

    result = build_schedule_suggestion(tasks, free_slots, now=NOW)

    ids = [i["task_id"] for i in result["scheduled"] + result["unscheduled"]]
    assert ids == ["s1"]


def test_ac21_later_stage_starts_after_previous_stage_ends_plus_buffer_even_if_sorted_first():
    """AC21：後面階段的 sort_order 比較前面，仍要等前一個階段排好，從它結束加緩衝之後開始。"""
    tasks = [
        _stage("s2", "p", 2, sort_order=0),
        _stage("s1", "p", 1, sort_order=5),
    ]
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T12:00:00Z")]

    result = build_schedule_suggestion(tasks, free_slots, buffer_minutes=15, now=NOW)

    by_id = {i["task_id"]: i for i in result["scheduled"]}
    assert by_id["s1"]["start"] == datetime(2026, 9, 10, 9, 0, tzinfo=timezone.utc)
    assert by_id["s2"]["start"] == datetime(2026, 9, 10, 10, 15, tzinfo=timezone.utc)


def test_ac21_time_before_a_later_stage_stays_free_for_other_tasks():
    """AC21：後面階段被往後推時，它前面空出來的時間仍可以排其他任務。"""
    tasks = [
        _stage("s1", "p", 1, priority="High", duration=60),
        _stage("s2", "p", 2, priority="High", duration=60),
        _task("other", "其他任務", "Low", duration=30),
    ]
    # 第一段只放得下 s1；s2 必須在 s1 之後，第二段的 s2 前面留下 30 分鐘給 other
    free_slots = [
        _slot("2026-09-10T09:00:00Z", "2026-09-10T10:00:00Z"),
        _slot("2026-09-10T09:30:00Z", "2026-09-10T11:30:00Z"),
    ]

    result = build_schedule_suggestion(tasks, free_slots, now=NOW)

    by_id = {i["task_id"]: i for i in result["scheduled"]}
    assert by_id["s2"]["start"] == datetime(2026, 9, 10, 10, 0, tzinfo=timezone.utc)
    assert by_id["other"]["start"] == datetime(2026, 9, 10, 9, 30, tzinfo=timezone.utc)


def test_ac22_when_previous_stage_cannot_be_placed_all_later_stages_are_unscheduled():
    """AC22：第 1 階段排不進去，第 2、3 階段即使放得下也列進無法安排，原因寫前一個階段還沒排入。"""
    tasks = [
        _stage("s1", "p", 1, duration=240),
        _stage("s2", "p", 2, duration=30),
        _stage("s3", "p", 3, duration=30),
    ]
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T10:00:00Z")]

    result = build_schedule_suggestion(tasks, free_slots, now=NOW)

    assert result["scheduled"] == []
    reasons = {i["task_id"]: i["reason"] for i in result["unscheduled"]}
    assert reasons["s1"] == "沒有足夠的空檔可以安排"
    assert reasons["s2"] == "前一個階段還沒排入"
    assert reasons["s3"] == "前一個階段還沒排入"


def test_ac23_previous_stage_done_puts_no_ordering_constraint():
    """AC23：前一個階段已完成，後面的階段直接從最早的空檔開始排。"""
    tasks = [
        _stage("s1", "p", 1, status="Done"),
        _stage("s2", "p", 2),
    ]
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T10:00:00Z")]

    result = build_schedule_suggestion(tasks, free_slots, now=NOW)

    assert [i["task_id"] for i in result["scheduled"]] == ["s2"]
    assert result["scheduled"][0]["start"] == datetime(2026, 9, 10, 9, 0, tzinfo=timezone.utc)


def test_ac24_previous_stage_on_calendar_uses_latest_event_end_from_google():
    """AC24：前一個階段已寫入行事曆但沒完成 → 排在 Google 上那個事件（最新時間）結束加緩衝之後。"""
    tasks = [
        _stage("s1", "p", 1, calendar_event_id="ev-1"),
        _stage("s2", "p", 2),
    ]
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T18:00:00Z")]
    event_ends = {"ev-1": datetime(2026, 9, 10, 13, 0, tzinfo=timezone.utc)}

    result = build_schedule_suggestion(tasks, free_slots, buffer_minutes=10, now=NOW, previous_event_ends=event_ends)

    assert [i["task_id"] for i in result["scheduled"]] == ["s2"]
    assert result["scheduled"][0]["start"] == datetime(2026, 9, 10, 13, 10, tzinfo=timezone.utc)


def test_ac24_previous_stage_event_no_longer_exists_puts_no_constraint_and_is_not_rescheduled():
    """AC24：前一個階段的事件已經不存在 → 後面的階段不受限制，前一個階段也不重新排。"""
    tasks = [
        _stage("s1", "p", 1, calendar_event_id="ev-gone"),
        _stage("s2", "p", 2),
    ]
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T18:00:00Z")]

    result = build_schedule_suggestion(tasks, free_slots, now=NOW, previous_event_ends={"ev-gone": None})

    assert [i["task_id"] for i in result["scheduled"]] == ["s2"]
    assert result["scheduled"][0]["start"] == datetime(2026, 9, 10, 9, 0, tzinfo=timezone.utc)
    assert result["unscheduled"] == []


def test_ac25_earlier_stage_without_due_date_gets_deadline_derived_from_next_stage():
    """AC25：前面階段沒截止日、後面有 → 前面階段的期限是「下一個階段的期限 − 下一個階段的時長」。"""
    tasks = [
        _stage("s1", "p", 1, duration=60),
        _stage("s2", "p", 2, duration=120, due_date=datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc)),
    ]
    # s1 最晚要在 10:00（12:00 − 120 分鐘）前結束；09:30 開始的空檔只能 10:30 結束，放不進去
    free_slots = [_slot("2026-09-10T09:30:00Z", "2026-09-10T18:00:00Z")]

    result = build_schedule_suggestion(tasks, free_slots, now=NOW)

    reasons = {i["task_id"]: i["reason"] for i in result["unscheduled"]}
    assert reasons["s1"] == "截止日前沒有足夠的空檔"
    assert reasons["s2"] == "前一個階段還沒排入"


def test_ac25_derived_deadline_chains_back_from_last_stage_with_due_date():
    """AC25：從最後一個有截止日的階段往前遞推；放得進期限就照常排。"""
    tasks = [
        _stage("s1", "p", 1, duration=60),
        _stage("s2", "p", 2, duration=60),
        _stage("s3", "p", 3, duration=60, due_date=datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc)),
    ]
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T18:00:00Z")]

    result = build_schedule_suggestion(tasks, free_slots, now=NOW)

    assert [i["task_id"] for i in result["scheduled"]] == ["s1", "s2", "s3"]
    assert result["scheduled"][2]["end"] == datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc)


# ---------- 階段任務：確認排程 ----------

def _current_stage(task_id, parent, stage):
    return {**_current_task(task_id), "parent_id": parent, "stage": stage}


def test_ac26_valid_later_stage_carries_previous_stage_id_so_writer_can_skip_it():
    """AC26：兩個階段都還有效 → 都寫入，後面的階段標上前一個階段的 id，寫入時前一個失敗才能跳過。"""
    scheduled = [_scheduled_item("s1", 9, 10), _scheduled_item("s2", 10, 11)]
    current = [_current_stage("s1", "p", 1), _current_stage("s2", "p", 2)]

    to_write = mark_previous_stage_writes(scheduled, current)

    assert [i.get("previous_task_id") for i in to_write] == [None, "s1"]


def test_ac26_stages_are_ordered_by_start_so_previous_stage_is_written_first():
    """AC26：局部重排後固定的後面階段可能排在前面 → 依開始時間排好，前一個階段先寫入。"""
    scheduled = [_scheduled_item("s2", 10, 11), _scheduled_item("s1", 9, 10)]
    current = [_current_stage("s1", "p", 1), _current_stage("s2", "p", 2)]

    to_write = mark_previous_stage_writes(scheduled, current)

    assert [(i["task_id"], i.get("previous_task_id")) for i in to_write] == [("s1", None), ("s2", "s1")]


def test_ac25_derived_deadline_counts_as_urgent_so_earlier_stage_is_scheduled_first():
    """
    AC25：推算的期限也適用 24 小時內優先排的規則。3 小時的空檔、兩個 60 分鐘的 High 一般任務、
    一個兩階段任務（階段 1 沒截止日、Low；階段 2 Low、3 小時後到期）→ 兩個階段都排進去。
    """
    now = datetime(2026, 9, 10, 9, 0, tzinfo=timezone.utc)
    tasks = [
        _task("x1", "一般任務一", "High", duration=60),
        _task("x2", "一般任務二", "High", duration=60),
        _stage("s1", "p", 1, priority="Low", duration=60),
        _stage("s2", "p", 2, priority="Low", duration=60, due_date=now + timedelta(hours=3)),
    ]
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T12:00:00Z")]

    result = build_schedule_suggestion(tasks, free_slots, now=now)

    by_id = {i["task_id"]: i for i in result["scheduled"]}
    assert by_id["s1"]["start"] == now
    assert by_id["s2"]["start"] == now + timedelta(hours=1)
    assert [i["task_id"] for i in result["unscheduled"]] == ["x2"]


def test_ac26_scheduled_items_remember_their_parent_for_the_confirm_snapshot():
    """AC26：排程建議的每一筆帶 parent_id，局部重排排序時用它判斷同一個主任務的階段順序。"""
    tasks = [_stage("s1", "p", 1), _task("t", "一般任務", "Low")]
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T12:00:00Z")]

    result = build_schedule_suggestion(tasks, free_slots, now=NOW)

    assert {i["task_id"]: i["parent_id"] for i in result["scheduled"]} == {"s1": "p", "t": None}


# ---- issue-238-replan-algorithm：找出受影響的任務、局部重排 ----

DAY = datetime(2026, 9, 10, tzinfo=timezone.utc)
ALL_DAY_SLOTS = [_slot("2026-09-09T00:00:00Z", "2026-09-12T00:00:00Z")]


def _at(hour, minute=0, days=0):
    return DAY + timedelta(days=days, hours=hour, minutes=minute)


def _pt(id, priority="Medium", duration=60, due_date=None, sort_order=None, **extra):
    return {
        "id": id, "title": id, "priority": priority, "status": "To Do", "due_date": due_date,
        "duration": duration, "sort_order": sort_order, "calendar_event_id": None, **extra,
    }


def _sug(id, start_hour, end_hour, priority="Medium", **extra):
    return {"task_id": id, "title": id, "priority": priority, "start": _at(start_hour), "end": _at(end_hour), **extra}


def _find(old_tasks, scheduled, new_tasks, slots=None, ends=None, now=NOW, buffer=0):
    return find_affected_tasks(
        extract_task_snapshot_values(old_tasks), scheduled, new_tasks,
        ALL_DAY_SLOTS if slots is None else slots, ends or {}, now, buffer,
    )


def _three():
    old = [_pt("a", sort_order=0), _pt("b", sort_order=1), _pt("c", sort_order=2)]
    return old, [_sug("a", 9, 10), _sug("b", 10, 11), _sug("c", 11, 12)]


def _with(tasks, id, **changes):
    return [{**t, **changes} if t["id"] == id else t for t in tasks]


def test_issue_238_replan_algorithm_ac1_changed_duration_replans_only_that_task():
    """issue-238-replan-algorithm AC1：X 時長 60 → 180 分，只有 X 要重排。"""
    old, scheduled = _three()

    affected = _find(old, scheduled, _with(old, "b", duration=180))

    assert affected == AffectedTasks(removed=[], replan=["b"], added=[])


@pytest.mark.parametrize("changes", [
    {"due_date": "2026-09-01T00:00:00Z"},
    {"due_date": "2026-09-30T00:00:00Z"},
    {"due_date": None},
    {"priority": "High"},
    {"parent_id": "p2"},
    {"stage": 2},
    {"duration": 90},
], ids=["due-earlier", "due-later", "due-cleared", "priority", "parent", "stage", "duration"])
def test_issue_238_replan_algorithm_ac2_changed_schedule_fields_replan_the_task(changes):
    """issue-238-replan-algorithm AC2：截止日期（提前、延後、清空）、優先序、所屬主任務、第幾階段、時長任一改變，列為要重排。"""
    old = [_pt("a", due_date="2026-09-15T00:00:00Z", parent_id="p", stage=1)]

    assert _find(old, [_sug("a", 9, 10)], _with(old, "a", **changes)).replan == ["a"]


@pytest.mark.parametrize("field, value", [("duration", 60), ("priority", "High"), ("due_date", "2026-09-15T00:00:00Z")])
def test_issue_238_replan_algorithm_ac2_value_filled_in_where_there_was_none_replans_the_task(field, value):
    """issue-238-replan-algorithm AC2：沒填的時長、優先序（含外部平台項目的平台值被同步進來）、截止日期變成有值，列為要重排。"""
    old = [_pt("a", duration=None, priority=None)]

    assert _find(old, [_sug("a", 9, 10)], _with(old, "a", **{field: value})).replan == ["a"]


def test_issue_238_replan_algorithm_ac3_task_dragged_to_front_is_the_only_moved_one():
    """issue-238-replan-algorithm AC3：D 拖到同優先序最前面（排序值全變），只有 D 要重排。"""
    old = [_pt(i, sort_order=n) for n, i in enumerate("abcd")]
    new = [_pt("d", sort_order=0), _pt("a", sort_order=1), _pt("b", sort_order=2), _pt("c", sort_order=3)]
    scheduled = [_sug(i, 9 + n, 10 + n) for n, i in enumerate("abcd")]

    assert _find(old, scheduled, new).replan == ["d"]


def test_issue_238_replan_algorithm_ac3_shifted_sort_orders_with_same_relative_order_are_unaffected():
    """issue-238-replan-algorithm AC3：排序值都加 1、相對順序不變，不受影響。"""
    old, scheduled = _three()
    new = [{**t, "sort_order": t["sort_order"] + 1} for t in old]

    assert not _find(old, scheduled, new)


def test_issue_238_replan_algorithm_ac3_swapped_tasks_replan_the_one_that_is_later_in_new_order():
    """issue-238-replan-algorithm AC3：A、B 互換，新順序裡較後面的 A 要重排。"""
    old = [_pt("a", sort_order=0), _pt("b", sort_order=1)]
    new = [_pt("a", sort_order=1), _pt("b", sort_order=0)]

    assert _find(old, [_sug("a", 9, 10), _sug("b", 10, 11)], new).replan == ["a"]


def test_issue_238_replan_algorithm_ac3_cross_priority_drag_only_replans_the_dragged_task():
    """issue-238-replan-algorithm AC3：C 從 Medium 拖到 High 最前面，只有 C 要重排，其他不受影響。"""
    old = [_pt("h1", "High", sort_order=0), _pt("h2", "High", sort_order=1), _pt("m1", "Medium", sort_order=2), _pt("c", "Medium", sort_order=3)]
    new = [_pt("c", "High", sort_order=0), _pt("h1", "High", sort_order=1), _pt("h2", "High", sort_order=2), _pt("m1", "Medium", sort_order=3)]
    scheduled = [_sug("h1", 9, 10, "High"), _sug("h2", 10, 11, "High"), _sug("m1", 11, 12), _sug("c", 12, 13)]

    assert _find(old, scheduled, new).replan == ["c"]


def test_issue_238_replan_algorithm_ac3_urgent_tasks_are_not_compared_by_order():
    """issue-238-replan-algorithm AC3：24 小時內到期的任務排序值改了，不受影響。"""
    due = "2026-09-01T12:00:00Z"
    old = [_pt("a", due_date=due, sort_order=0), _pt("b", due_date=due, sort_order=1)]
    new = [_pt("a", due_date=due, sort_order=1), _pt("b", due_date=due, sort_order=0)]

    scheduled = [_sug("a", 9, 10), _sug("b", 10, 11)]

    assert _find(old, scheduled, new).replan == ["a"]  # 對照：不緊急時互換會要重排
    urgent = _find(old, scheduled, new, now=datetime(2026, 8, 31, 20, tzinfo=timezone.utc))
    assert urgent.replan == []


def test_issue_238_replan_algorithm_ac3_urgent_check_includes_derived_deadline():
    """issue-238-replan-algorithm AC3：沒有截止日期的階段 1，推算期限在 24 小時內，排序值改了，不受影響。"""
    def tasks(s2_due, s1_order, x_order):
        return [
            _pt("s1", parent_id="p", stage=1, sort_order=s1_order),
            _pt("s2", parent_id="p", stage=2, due_date=s2_due, sort_order=5),
            _pt("x", sort_order=x_order),
        ]

    scheduled = [_sug("s1", 9, 10, parent_id="p"), _sug("x", 10, 11), _sug("s2", 11, 12, parent_id="p")]
    now = datetime(2026, 8, 31, 20, tzinfo=timezone.utc)
    soon, later = "2026-09-01T12:00:00Z", "2026-09-20T12:00:00Z"

    old = tasks(later, 0, 1)
    assert "s1" in _find(old, scheduled, tasks(later, 1, 0), now=now).replan  # 對照：推算期限不緊急時要重排
    old = tasks(soon, 0, 1)
    assert "s1" not in _find(old, scheduled, tasks(soon, 1, 0), now=now).replan


@pytest.mark.parametrize("changes, expected", [
    (None, "removed"),
    ({"status": "Done"}, "removed"),
    ({"calendar_event_id": "ev1"}, "removed"),
    ({"is_parent": True}, "removed"),
], ids=["deleted", "done", "scheduled", "became-parent"])
def test_issue_238_replan_algorithm_ac4_deleted_done_scheduled_or_split_tasks_are_removed(changes, expected):
    """issue-238-replan-algorithm AC4：被刪除、完成、已排程、變成主任務的建議任務，列為要拿掉。"""
    old, scheduled = _three()
    new = [t for t in old if t["id"] != "b"] if changes is None else _with(old, "b", **changes)

    affected = _find(old, scheduled, new)

    assert affected == AffectedTasks(removed=["b"], replan=[], added=[])


@pytest.mark.parametrize("slots, now, buffer, expected", [
    (ALL_DAY_SLOTS, _at(9, 30), 0, ["a"]),
    ([_slot("2026-09-10T09:30:00Z", "2026-09-10T12:00:00Z")], NOW, 0, ["a"]),
    ([_slot("2026-09-10T08:00:00Z", "2026-09-10T10:00:00Z"), _slot("2026-09-10T10:15:00Z", "2026-09-10T12:00:00Z")], NOW, 15, []),
    ([_slot("2026-09-10T09:00:00Z", "2026-09-10T12:00:00Z")], NOW, 15, []),
], ids=["start-passed", "slot-taken", "event-only-in-buffer", "event-ended-exactly-at-start"])
def test_issue_238_replan_algorithm_ac5_passed_or_occupied_slot_is_replanned(slots, now, buffer, expected):
    """issue-238-replan-algorithm AC5：開始時間已過、時段被新行程占用要重排；新行程只占到緩衝、剛好接在時段邊上不算。"""
    old = [_pt("a")]

    assert _find(old, [_sug("a", 9, 10)], old, slots=slots, now=now, buffer=buffer).replan == expected


@pytest.mark.parametrize("event_end, expected", [
    (_at(8, 50), ["s2"]),  # 延後並壓到：8:50 + 15 > 9:00
    (_at(8, 45), []),  # 加緩衝剛好等於開始時間
    (_at(8, 30), []),  # 延後但沒壓到
    (_at(7, 0), []),  # 提前
    (None, []),  # 事件不存在
], ids=["overlap", "exactly-equal", "delayed-no-overlap", "earlier", "event-gone"])
def test_issue_238_replan_algorithm_ac6_previous_stage_event_pushed_past_the_start_replans_the_stage(event_end, expected):
    """issue-238-replan-algorithm AC6：前一個階段事件的結束時間加緩衝晚於開始時間才要重排。"""
    old = [
        _pt("s1", parent_id="p", stage=1, calendar_event_id="ev1"),
        _pt("s2", parent_id="p", stage=2),
    ]
    new_snapshot_source = [{**old[0], "calendar_event_id": None}, old[1]]

    affected = find_affected_tasks(
        extract_task_snapshot_values(new_snapshot_source), [_sug("s1", 7, 8, parent_id="p"), _sug("s2", 9, 10, parent_id="p")],
        old, ALL_DAY_SLOTS, {"ev1": event_end}, NOW, 15,
    )

    assert [t for t in affected.replan if t == "s2"] == expected


def test_issue_238_replan_algorithm_ac7_new_tasks_stages_and_reopened_tasks_are_added():
    """issue-238-replan-algorithm AC7：新增任務、新增階段、從 Done 改回未完成，列為要新加入。"""
    old = [_pt("a"), _pt("done", status="Done"), _pt("s1", parent_id="p", stage=1)]
    new = old[:1] + [_pt("done"), old[2], _pt("new"), _pt("s2", parent_id="p", stage=2)]

    affected = _find(old, [_sug("a", 9, 10), _sug("s1", 10, 11)], new)

    assert affected == AffectedTasks(removed=[], replan=[], added=["done", "new", "s2"])


def test_issue_238_replan_algorithm_ac8_changes_only_to_unscheduled_tasks_affect_nothing():
    """issue-238-replan-algorithm AC8：無法排入的任務時長改了或被刪除，沒有任何任務受影響。"""
    old = [_pt("a"), _pt("u1"), _pt("u2")]
    unscheduled = [{"task_id": "u1", "title": "u1", "priority": "Medium", "reason": "沒有足夠的空檔可以安排"},
                   {"task_id": "u2", "title": "u2", "priority": "Medium", "reason": "沒有足夠的空檔可以安排"}]
    new = [old[0], _pt("u1", duration=999)]

    assert not _find(old, [_sug("a", 9, 10)], new)


def test_issue_238_replan_algorithm_ac8_replan_keeps_changed_unscheduled_and_drops_deleted_ones():
    """issue-238-replan-algorithm AC8：局部重排時，改了時長的無法排入留著、原因不變；被刪除的從清單拿掉。"""
    old = [_pt("a"), _pt("u1"), _pt("u2")]
    unscheduled = [{"task_id": "u1", "title": "u1", "priority": "Medium", "reason": "原因一"},
                   {"task_id": "u2", "title": "u2", "priority": "Medium", "reason": "原因二"}]
    new = [_pt("a", duration=120), _pt("u1", duration=999)]
    scheduled = [_sug("a", 9, 10)]
    affected = _find(old, scheduled, new)

    result = replan_suggestion(scheduled, unscheduled, affected, new, [_slot("2026-09-10T09:00:00Z", "2026-09-10T18:00:00Z")], now=NOW)

    assert affected.removed == []
    assert result["unscheduled"] == [{"task_id": "u1", "title": "u1", "priority": "Medium", "reason": "原因一"}]


@pytest.mark.parametrize("change", [
    "wider-slots", "unrelated-event", "title", "in-progress", "platform-due-date-only",
])
def test_issue_238_replan_algorithm_ac9_irrelevant_changes_affect_nothing(change):
    """issue-238-replan-algorithm AC9：空檔變多、新行程不重疊、改標題、To Do → In Progress、使用者有截止日時只有平台截止日變，都不受影響。"""
    old = [_pt("a", due_date="2026-09-20T00:00:00Z", platform_due_date="2026-09-25T00:00:00Z")]
    new = old
    slots = [_slot("2026-09-10T08:00:00Z", "2026-09-10T12:00:00Z")]
    if change == "wider-slots":
        slots = [_slot("2026-09-10T00:00:00Z", "2026-09-11T00:00:00Z")]
    elif change == "unrelated-event":
        slots = [_slot("2026-09-10T08:00:00Z", "2026-09-10T10:30:00Z"), _slot("2026-09-10T11:00:00Z", "2026-09-10T12:00:00Z")]
    elif change == "title":
        new = _with(old, "a", title="新標題", description="新描述")
    elif change == "in-progress":
        new = _with(old, "a", status="In Progress")
    else:
        new = _with(old, "a", platform_due_date="2026-09-30T00:00:00Z")

    assert not _find(old, [_sug("a", 9, 10)], new, slots=slots)


@pytest.mark.parametrize("current_due", [
    "2026-09-20T00:00:00.000+00:00", "2026-09-20T00:00:00", datetime(2026, 9, 20), datetime(2026, 9, 20, tzinfo=timezone.utc),
])
def test_issue_238_replan_algorithm_ac16_same_instant_in_different_formats_is_not_a_change(current_due):
    """issue-238-replan-algorithm AC16：同一個時間點的不同寫法（Z、+00:00、不帶時區、datetime）不算變化。"""
    old = [_pt("a", due_date="2026-09-20T00:00:00Z")]

    assert not _find(old, [_sug("a", 9, 10)], _with(old, "a", due_date=current_due))


def _replan(old, scheduled, new, slots, unscheduled=None, ends=None, buffer=0, daily_max=None, **kw):
    affected = find_affected_tasks(
        extract_task_snapshot_values(old), scheduled, new, ALL_DAY_SLOTS, ends or {}, NOW, buffer,
    )
    return replan_suggestion(
        scheduled, unscheduled or [], affected, new, slots, buffer_minutes=buffer, daily_max_minutes=daily_max,
        now=NOW, previous_event_ends=ends, **kw,
    )


WORK_SLOTS = [_slot("2026-09-10T08:00:00Z", "2026-09-10T18:00:00Z"), _slot("2026-09-11T08:00:00Z", "2026-09-11T18:00:00Z")]


def test_issue_238_replan_algorithm_ac10_fixed_tasks_keep_their_slots_and_replanned_task_fits_around_them():
    """issue-238-replan-algorithm AC10：固定 B、C，重排 X（改 3 小時）：B、C 不變無標記，X 不重疊、留緩衝、標 adjusted，每天不超過上限。"""
    old = [_pt("x", sort_order=0), _pt("b", sort_order=1), _pt("c", sort_order=2)]
    scheduled = [_sug("x", 8, 9), _sug("b", 9, 10), _sug("c", 13, 14)]
    new = _with(old, "x", duration=180)

    result = _replan(old, scheduled, new, WORK_SLOTS, buffer=15, daily_max=360)

    by_id = {i["task_id"]: i for i in result["scheduled"]}
    assert by_id["b"] == scheduled[1] and by_id["c"] == scheduled[2]
    assert "change" not in by_id["b"] and "change" not in by_id["c"]
    x = by_id["x"]
    assert x["change"] == "adjusted" and x["end"] - x["start"] == timedelta(hours=3)
    for fixed in (by_id["b"], by_id["c"]):
        assert x["end"] + timedelta(minutes=15) <= fixed["start"] or fixed["end"] + timedelta(minutes=15) <= x["start"]
    minutes_per_day: dict = {}
    for i in result["scheduled"]:
        minutes_per_day[i["start"].date()] = minutes_per_day.get(i["start"].date(), 0) + (i["end"] - i["start"]).seconds // 60
    assert max(minutes_per_day.values()) <= 360


def test_issue_238_replan_algorithm_ac10_replanned_task_keeps_buffer_before_a_fixed_task():
    """issue-238-replan-algorithm AC10：固定的 B 在 11–12 點、緩衝 15 分：X（3 小時）不能排在 8–11 點，要留緩衝，排到 B 之後。"""
    old = [_pt("x"), _pt("b")]
    scheduled = [_sug("x", 8, 9), _sug("b", 11, 12)]

    result = _replan(old, scheduled, _with(old, "x", duration=180), WORK_SLOTS, buffer=15)

    x = next(i for i in result["scheduled"] if i["task_id"] == "x")
    assert x["start"] >= _at(12, 15)


def test_issue_238_replan_algorithm_ac10_fixed_tasks_use_up_the_daily_cap_so_replanned_task_goes_to_next_day():
    """issue-238-replan-algorithm AC10：固定的任務已用掉當天大部分每日上限，X 排到隔天。"""
    old = [_pt("x"), _pt("b", duration=240)]
    scheduled = [_sug("x", 8, 9), _sug("b", 10, 14)]

    result = _replan(old, scheduled, _with(old, "x", duration=120), WORK_SLOTS, daily_max=300)

    x = next(i for i in result["scheduled"] if i["task_id"] == "x")
    assert x["start"] >= _at(8, days=1)


def test_issue_238_replan_algorithm_ac11_new_task_is_placed_in_remaining_slots_marked_added():
    """issue-238-replan-algorithm AC11：新加入的任務排進剩下的空檔，標 added；固定的不變。"""
    old = [_pt("a")]
    scheduled = [_sug("a", 8, 9)]

    result = _replan(old, scheduled, old + [_pt("n")], WORK_SLOTS)

    assert result["scheduled"][0] == scheduled[0]
    new = result["scheduled"][1]
    assert new["task_id"] == "n" and new["change"] == "added" and new["start"] >= _at(9)


def _stages(n=3):
    return [_pt(f"s{i}", parent_id="p", stage=i, sort_order=i) for i in range(1, n + 1)]


def test_issue_238_replan_algorithm_ac12_later_fixed_stage_is_replanned_when_pushed_past():
    """issue-238-replan-algorithm AC12：階段 1 重排後結束加緩衝晚於固定的階段 2 的開始，階段 2 也重排（adjusted）、排在階段 1 之後。"""
    old = _stages(2)
    scheduled = [_sug("s1", 8, 9, parent_id="p"), _sug("s2", 10, 11, parent_id="p")]
    new = _with(old, "s1", duration=180)

    result = _replan(old, scheduled, new, WORK_SLOTS, buffer=15)

    by_id = {i["task_id"]: i for i in result["scheduled"]}
    assert by_id["s1"]["change"] == by_id["s2"]["change"] == "adjusted"
    assert by_id["s2"]["start"] >= by_id["s1"]["end"] + timedelta(minutes=15)


def test_issue_238_replan_algorithm_ac12_later_stage_stays_when_end_plus_buffer_equals_its_start():
    """issue-238-replan-algorithm AC12：階段 1 新時段結束加緩衝剛好等於階段 2 的開始，階段 2 不動。"""
    old = _stages(2)
    scheduled = [_sug("s1", 8, 9, parent_id="p"), _sug("s2", 10, 11, parent_id="p")]
    new = _with(old, "s1", duration=105)  # 8:00 + 105 分 = 9:45，加 15 分緩衝 = 10:00

    result = _replan(old, scheduled, new, WORK_SLOTS, buffer=15)

    by_id = {i["task_id"]: i for i in result["scheduled"]}
    assert by_id["s2"] == scheduled[1]


def test_issue_238_replan_algorithm_ac12_chain_continues_to_the_third_stage():
    """issue-238-replan-algorithm AC12：三個階段時階段 1 壓到 2、2 重排後壓到 3，階段 2、3 都重排。"""
    old = _stages(3)
    scheduled = [_sug("s1", 8, 9, parent_id="p"), _sug("s2", 10, 11, parent_id="p"), _sug("s3", 11, 12, parent_id="p")]
    new = _with(old, "s1", duration=180)

    result = _replan(old, scheduled, new, WORK_SLOTS)

    by_id = {i["task_id"]: i for i in result["scheduled"]}
    assert [by_id[k]["change"] for k in ("s1", "s2", "s3")] == ["adjusted"] * 3
    assert by_id["s1"]["end"] <= by_id["s2"]["start"] and by_id["s2"]["end"] <= by_id["s3"]["start"]


def test_issue_238_replan_algorithm_ac13_fixed_later_stages_go_unscheduled_when_first_stage_does_not_fit():
    """issue-238-replan-algorithm AC13：階段 1 重排後放不下，固定的階段 2、3 也列在無法排入（原因：前一個階段還沒排入），不留在建議裡。"""
    old = _stages(3)
    scheduled = [_sug("s1", 8, 9, parent_id="p"), _sug("s2", 10, 11, parent_id="p"), _sug("s3", 11, 12, parent_id="p")]
    new = _with(old, "s1", duration=3000)

    result = _replan(old, scheduled, new, WORK_SLOTS)

    assert result["scheduled"] == []
    assert {u["task_id"]: u["reason"] for u in result["unscheduled"]} == {
        "s1": "沒有足夠的空檔可以安排", "s2": "前一個階段還沒排入", "s3": "前一個階段還沒排入",
    }


def test_issue_238_replan_algorithm_ac13_third_stage_goes_unscheduled_when_replanned_second_stage_does_not_fit():
    """issue-238-replan-algorithm AC13：階段 1、2 重排、階段 2 放不下，固定的階段 3 列在無法排入（前一個階段還沒排入）。"""
    old = _stages(3)
    scheduled = [_sug("s1", 8, 9, parent_id="p"), _sug("s2", 10, 11, parent_id="p"), _sug("s3", 16, 17, parent_id="p")]
    new = _with(_with(old, "s1", duration=180), "s2", duration=3000)

    result = _replan(old, scheduled, new, WORK_SLOTS)

    assert [i["task_id"] for i in result["scheduled"]] == ["s1"]
    assert {u["task_id"]: u["reason"] for u in result["unscheduled"]} == {
        "s2": "沒有足夠的空檔可以安排", "s3": "前一個階段還沒排入",
    }


def test_issue_238_replan_algorithm_ac13_fixed_stage_after_unplaced_replanned_stage_frees_its_slot_for_later_stage():
    """issue-238-replan-algorithm AC13：階段 1 重排後放不下、階段 2 固定、階段 3 重排：階段 2、3 都列無法排入（前一個階段還沒排入）。"""
    old = _stages(3)
    scheduled = [_sug("s1", 8, 9, parent_id="p"), _sug("s2", 10, 11, parent_id="p"), _sug("s3", 12, 13, parent_id="p")]
    new = _with(_with(old, "s1", duration=3000), "s3", duration=90)

    result = _replan(old, scheduled, new, WORK_SLOTS)

    assert result["scheduled"] == []
    assert {u["task_id"]: u["reason"] for u in result["unscheduled"]} == {
        "s1": "沒有足夠的空檔可以安排", "s2": "前一個階段還沒排入", "s3": "前一個階段還沒排入",
    }


def test_issue_238_replan_algorithm_ac13_added_stage_after_unplaced_replanned_stage_is_unscheduled():
    """issue-238-replan-algorithm AC13：階段 1 重排後放不下、階段 2 固定、新增階段 3：階段 2、3 都列無法排入（前一個階段還沒排入）。"""
    old = _stages(2)
    scheduled = [_sug("s1", 8, 9, parent_id="p"), _sug("s2", 10, 11, parent_id="p")]
    new = _with(old, "s1", duration=3000) + [_pt("s3", parent_id="p", stage=3, sort_order=3)]

    result = _replan(old, scheduled, new, WORK_SLOTS)

    assert result["scheduled"] == []
    assert {u["task_id"]: u["reason"] for u in result["unscheduled"]} == {
        "s1": "沒有足夠的空檔可以安排", "s2": "前一個階段還沒排入", "s3": "前一個階段還沒排入",
    }


def test_issue_238_replan_algorithm_ac13_ac17_stage_forced_unscheduled_is_replanned_when_previous_stage_fits_in_a_later_round():
    """issue-238-replan-algorithm AC13、AC17：階段 1 改 3 小時，原空檔被固定的階段 2 占住而放不下；階段 2 的時段釋出後階段 1 排得進去，用到了階段 2 的時段，階段 2 要跟著重排，不能留在「前一個階段還沒排入」。"""
    old = _with(_stages(2), "s2", duration=420)
    scheduled = [_sug("s1", 8, 9, parent_id="p"), _sug("s2", 9, 16, parent_id="p")]
    new = _with(old, "s1", duration=180)

    result = _replan(old, scheduled, new, WORK_SLOTS[:1])

    by_id = {i["task_id"]: i for i in result["scheduled"]}
    assert by_id["s1"]["change"] == "adjusted" and by_id["s1"]["end"] <= _at(11)
    assert result["unscheduled"] == []
    assert by_id["s2"]["change"] == "adjusted" and by_id["s1"]["end"] <= by_id["s2"]["start"]


def test_issue_238_replan_algorithm_ac13_three_stage_chain_all_replanned_in_order():
    """issue-238-replan-algorithm AC13：三個階段（s1 8–9、s2 9–13、s3 13–17），s1 改 3 小時：要連續釋出兩層，三個都排進建議、照順序、都標 adjusted，無法排入是空的。"""
    old = _with(_with(_stages(3), "s2", duration=240), "s3", duration=180)
    scheduled = [_sug("s1", 8, 9, parent_id="p"), _sug("s2", 9, 13, parent_id="p"), _sug("s3", 13, 17, parent_id="p")]
    new = _with(old, "s1", duration=180)

    result = _replan(old, scheduled, new, WORK_SLOTS[:1])

    by_id = {i["task_id"]: i for i in result["scheduled"]}
    assert result["unscheduled"] == []
    assert [by_id[i]["change"] for i in ("s1", "s2", "s3")] == ["adjusted"] * 3
    assert by_id["s1"]["end"] <= by_id["s2"]["start"] and by_id["s2"]["end"] <= by_id["s3"]["start"]


def test_issue_238_replan_algorithm_ac17_released_stage_returns_to_original_slot_when_unused():
    """issue-238-replan-algorithm AC17：P1、Q1 都改成 2 小時、第一次都放不下；P1 最後排進 Q2 空出的時段，P2 的原時段沒被用到：P2 回到原時段、沒有標記。"""
    old = [
        _pt("p1", parent_id="p", stage=1, sort_order=0), _pt("p2", parent_id="p", stage=2, sort_order=1),
        _pt("q1", parent_id="q", stage=1, sort_order=2), _pt("q2", parent_id="q", stage=2, sort_order=3),
        _pt("f1", duration=240, sort_order=4), _pt("f2", sort_order=5),
    ]
    scheduled = [
        _sug("p1", 8, 9, parent_id="p"), _sug("p2", 15, 16, parent_id="p"),
        _sug("q1", 17, 18, parent_id="q"), _sug("q2", 9, 11, parent_id="q"),
        _sug("f1", 11, 15), _sug("f2", 16, 17),
    ]
    new = _with(_with(old, "p1", duration=120), "q1", duration=120)

    result = _replan(old, scheduled, new, WORK_SLOTS[:1])

    by_id = {i["task_id"]: i for i in result["scheduled"]}
    assert by_id["p1"]["change"] == "adjusted"
    assert by_id["p2"] == scheduled[1]
    assert {u["task_id"]: u["reason"] for u in result["unscheduled"]} == {
        "q1": "沒有足夠的空檔可以安排", "q2": "前一個階段還沒排入",
    }


def test_issue_238_replan_algorithm_ac17_third_stage_keeps_original_slot_when_second_stage_slot_is_used_by_first():
    """issue-238-replan-algorithm AC17：三個階段（s1 8–9、s2 9–10、s3 16–17），固定任務 X 10–12、Y 13–15，s1 改 2 小時要用到 s2 的時段：s3 的原時段沒被用到，同一輪不能被改成重排，維持原建議項目、沒有 change。"""
    old = _stages(3) + [_pt("x", sort_order=4), _pt("y", sort_order=5)]
    scheduled = [
        _sug("s1", 8, 9, parent_id="p"), _sug("s2", 9, 10, parent_id="p"), _sug("s3", 16, 17, parent_id="p"),
        _sug("x", 10, 12), _sug("y", 13, 15),
    ]
    new = _with(old, "s1", duration=120)

    result = _replan(old, scheduled, new, WORK_SLOTS[:1])

    by_id = {i["task_id"]: i for i in result["scheduled"]}
    assert by_id["s1"]["change"] == "adjusted"
    assert by_id["s3"] == scheduled[2]
    assert result["unscheduled"] == []


def test_issue_238_replan_algorithm_ac17_released_stage_is_replanned_when_gap_to_first_stage_is_shorter_than_buffer():
    """issue-238-replan-algorithm AC17：緩衝 30 分，階段 1 改 105 分後結束在 9:45（原本放不下，要用到階段 2 的時段），離階段 2 原時段（10:00 起）不到緩衝：階段 2 不能放回原時段，標 adjusted、排在階段 1 結束加緩衝之後，階段 1 仍在建議裡。"""
    old = _stages(2)
    scheduled = [_sug("s1", 8, 9, parent_id="p"), _sug("s2", 10, 11, parent_id="p")]
    new = _with(old, "s1", duration=105)

    result = _replan(old, scheduled, new, WORK_SLOTS[:1], buffer=30)

    by_id = {i["task_id"]: i for i in result["scheduled"]}
    assert by_id["s1"]["change"] == "adjusted"
    assert by_id["s2"]["change"] == "adjusted"
    assert by_id["s2"]["start"] >= by_id["s1"]["end"] + timedelta(minutes=30)
    assert result["unscheduled"] == []


def _sug_at(id, day, start, end, **extra):
    return {**_sug(id, 0, 1, **extra), "start": _at(*start, days=day), "end": _at(*end, days=day)}


def _ac17_two_parents_setup():
    old = [
        _pt("p1", parent_id="p", stage=1, sort_order=0), _pt("p2", parent_id="p", stage=2, sort_order=1),
        _pt("q1", parent_id="q", stage=1, sort_order=2), _pt("q2", parent_id="q", stage=2, sort_order=3, duration=240),
        _pt("r1", parent_id="r", stage=1, sort_order=4, duration=120), _pt("r2", parent_id="r", stage=2, sort_order=5),
    ]
    scheduled = [
        _sug_at("p1", 0, (8,), (9,), parent_id="p"), _sug_at("p2", 0, (9, 15), (10, 15), parent_id="p"),
        _sug_at("q1", 0, (10, 30), (11, 30), parent_id="q"), _sug_at("q2", 1, (8,), (12,), parent_id="q"),
        _sug_at("r1", 0, (11, 45), (13, 45), parent_id="r"), _sug_at("r2", 0, (14,), (15,), parent_id="r"),
    ]
    new = _with(_with(old, "q1", duration=240), "r1", duration=360)
    return old, scheduled, new


def test_issue_238_replan_algorithm_ac17_stage_replanned_back_to_same_time_is_not_marked():
    """issue-238-replan-algorithm AC17、需求 9：q1、r1 改長；q2 原時段被別的重排任務暫時占住而改成重排，最後排回和原建議相同的時間：q2 沒有標記，q1 照舊標 adjusted。"""
    old, scheduled, new = _ac17_two_parents_setup()

    result = _replan(old, scheduled, new, WORK_SLOTS, buffer=15, daily_max=360)

    by_id = {i["task_id"]: i for i in result["scheduled"]}
    assert by_id["q1"]["change"] == "adjusted"
    assert by_id["q2"] == scheduled[3]


@pytest.mark.parametrize("changes", [
    {"priority": "High"},
    {"priority": "High", "title": "new title"},
    {"due_date": "2026-09-20T00:00:00Z"},
    {"sort_order": -1},
])
def test_issue_238_replan_algorithm_ac17_user_changed_task_back_at_same_time_is_not_marked(changes):
    """issue-238-replan-algorithm AC17：只改優先序、標題、截止日期或排序的任務被重排，排回和原建議相同的時間：沒有標記，內容是現在的值。"""
    old = [_pt("x", sort_order=0), _pt("b", sort_order=1), _pt("c", sort_order=2)]
    scheduled = [_sug("x", 8, 9), _sug("b", 9, 10), _sug("c", 10, 11)]

    result = _replan(old, scheduled, _with(old, "b", **changes), WORK_SLOTS)

    b = next(i for i in result["scheduled"] if i["task_id"] == "b")
    assert (b["start"], b["end"]) == (scheduled[1]["start"], scheduled[1]["end"])
    assert "change" not in b
    for key in ("priority", "title"):
        if key in changes:
            assert b[key] == changes[key]


def test_issue_238_replan_algorithm_ac17_second_replan_does_not_carry_previous_adjusted_mark():
    """issue-238-replan-algorithm AC17：第一次局部重排 x 標 adjusted；以該結果為原建議再重排別的任務，固定的 x 沒有標記。"""
    old = [_pt("x", sort_order=0), _pt("b", sort_order=1), _pt("c", sort_order=2)]
    scheduled = [_sug("x", 8, 9), _sug("b", 9, 10), _sug("c", 10, 11)]
    first_tasks = _with(old, "x", duration=120)
    first = _replan(old, scheduled, first_tasks, WORK_SLOTS)
    assert {i["task_id"]: i for i in first["scheduled"]}["x"]["change"] == "adjusted"

    second = _replan(first_tasks, first["scheduled"], _with(first_tasks, "c", duration=90), WORK_SLOTS)

    by_id = {i["task_id"]: i for i in second["scheduled"]}
    assert "change" not in by_id["x"]


def test_issue_238_replan_algorithm_ac17_released_stage_is_replanned_when_daily_max_is_used_up():
    """issue-238-replan-algorithm AC17：每日上限 180 分，階段 1 改成 90 分用掉階段 2（120 分）當天的分鐘數：階段 2 不能放回原時段，重新排，放不下列在無法排入，原因照現有排程規則。"""
    old = _with(_stages(2), "s2", duration=120)
    scheduled = [_sug("s1", 8, 9, parent_id="p"), _sug("s2", 14, 16, parent_id="p")]
    new = _with(old, "s1", duration=90)

    result = _replan(old, scheduled, new, WORK_SLOTS[:1], daily_max=180)

    assert [(i["task_id"], i["change"]) for i in result["scheduled"]] == [("s1", "adjusted")]
    assert [(u["task_id"], u["reason"]) for u in result["unscheduled"]] == [("s2", "沒有足夠的空檔可以安排")]


def test_issue_238_replan_algorithm_ac14_replanned_task_without_room_is_unscheduled_and_fixed_stay():
    """issue-238-replan-algorithm AC14：重排的任務沒有放得下的空檔，列在無法排入；固定的任務不變。"""
    old = [_pt("x"), _pt("b")]
    scheduled = [_sug("x", 8, 9), _sug("b", 9, 10)]

    result = _replan(old, scheduled, _with(old, "x", duration=3000), WORK_SLOTS)

    assert result["scheduled"] == [scheduled[1]]
    assert [(u["task_id"], u["reason"]) for u in result["unscheduled"]] == [("x", "沒有足夠的空檔可以安排")]


def test_issue_238_replan_algorithm_ac15_nothing_affected_returns_the_original_suggestion():
    """issue-238-replan-algorithm AC15：沒有受影響的任務時，結果和原建議完全相同，沒有標記。"""
    old, scheduled = _three()
    old = old + [_pt("u", "Low")]
    unscheduled = [{"task_id": "u", "title": "u", "priority": "Low", "reason": "沒有足夠的空檔可以安排"}]

    result = _replan(old, scheduled, old, WORK_SLOTS, unscheduled=unscheduled)

    assert result == {"scheduled": scheduled, "unscheduled": unscheduled}


# ---------- issue-256-stage-order：排程跳過已完成的階段 ----------

def _gap_stages(**s3):
    """階段 1、3 還沒完成，中間的階段 2 已完成。"""
    return [_stage("s1", "p", 1, sort_order=1), _stage("s2", "p", 2, status="Done"), _stage("s3", "p", 3, **s3)]


@pytest.mark.parametrize("s3_sort_order", [0, 2], ids=["stage3-sorted-first", "stage3-sorted-last"])
def test_issue_256_stage_order_ac12_stage_after_a_done_stage_still_waits_for_the_earlier_open_stage(s3_sort_order):
    """issue-256-stage-order AC12：階段 2 已完成，階段 3 仍排在階段 1 結束加緩衝之後（階段 3 排序較前時也一樣），不會被列成無法排入。"""
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T10:00:00Z"), _slot("2026-09-10T11:00:00Z", "2026-09-10T12:00:00Z")]

    result = build_schedule_suggestion(_gap_stages(sort_order=s3_sort_order), free_slots, buffer_minutes=15, now=NOW)

    by_id = {i["task_id"]: i for i in result["scheduled"]}
    assert result["unscheduled"] == []
    assert by_id["s3"]["start"] >= by_id["s1"]["end"] + timedelta(minutes=15)


def test_issue_256_stage_order_ac12_done_stage_with_a_future_event_does_not_hold_back_the_next_stage():
    """issue-256-stage-order AC12：階段 2 已完成、日曆上還有未來的事件，階段 3 不用等那個事件結束。"""
    tasks = [_stage("s1", "p", 1, sort_order=1), _stage("s2", "p", 2, status="Done", calendar_event_id="ev-2"),
             _stage("s3", "p", 3, sort_order=2)]
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T18:00:00Z")]
    ends = {"ev-2": datetime(2026, 9, 10, 17, 0, tzinfo=timezone.utc)}

    result = build_schedule_suggestion(tasks, free_slots, now=NOW, previous_event_ends=ends)

    by_id = {i["task_id"]: i for i in result["scheduled"]}
    assert by_id["s3"]["start"] == by_id["s1"]["end"]


def test_issue_256_stage_order_ac13_stage_after_a_done_stage_is_unscheduled_when_the_earlier_open_stage_does_not_fit():
    """issue-256-stage-order AC13：階段 1 排不進去，階段 3（前面隔著已完成的階段 2）也列在無法排入，原因是前一個階段還沒排入。"""
    tasks = [_stage("s1", "p", 1, duration=240), _stage("s2", "p", 2, status="Done"), _stage("s3", "p", 3, duration=30)]
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T10:00:00Z")]

    result = build_schedule_suggestion(tasks, free_slots, now=NOW)

    assert result["scheduled"] == []
    assert {u["task_id"]: u["reason"] for u in result["unscheduled"]}["s3"] == "前一個階段還沒排入"


def test_issue_256_stage_order_ac14_stage_after_a_done_stage_follows_the_scheduled_open_stage_event_end():
    """issue-256-stage-order AC14：階段 1 已排程（事件在 Google 上的結束時間 E）、階段 2 已完成，階段 3 排在 E 加緩衝之後。"""
    tasks = [_stage("s1", "p", 1, calendar_event_id="ev-1"), _stage("s2", "p", 2, status="Done"), _stage("s3", "p", 3)]
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T18:00:00Z")]
    event_end = datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc)

    result = build_schedule_suggestion(tasks, free_slots, buffer_minutes=15, now=NOW, previous_event_ends={"ev-1": event_end})

    assert result["scheduled"][0]["start"] == event_end + timedelta(minutes=15)


def test_issue_256_stage_order_ac15_write_marks_the_open_stage_before_a_done_stage_as_previous():
    """issue-256-stage-order AC15：階段 2 已完成，確認寫入時階段 3 標上階段 1 當前一個階段，階段 1 寫入失敗階段 3 才會被跳過。"""
    scheduled = [_scheduled_item("s1", 9, 10), _scheduled_item("s3", 10, 11)]
    current = [_current_stage("s1", "p", 1), {**_current_stage("s2", "p", 2), "status": "Done"}, _current_stage("s3", "p", 3)]

    to_write = mark_previous_stage_writes(scheduled, current)

    assert [i.get("previous_task_id") for i in to_write] == [None, "s1"]


def test_issue_256_stage_order_ac16_fixed_stage_after_a_done_stage_is_replanned_when_the_earlier_stage_is_pushed_past_it():
    """issue-256-stage-order AC16：階段 2 已完成，重排的階段 1 新時段結束加緩衝晚於固定的階段 3 的開始，階段 3 改成重排。"""
    old = _with(_stages(3), "s2", status="Done")
    scheduled = [_sug("s1", 8, 9, parent_id="p"), _sug("s3", 10, 11, parent_id="p")]
    new = _with(old, "s1", duration=180)

    result = _replan(old, scheduled, new, WORK_SLOTS, buffer=15)

    by_id = {i["task_id"]: i for i in result["scheduled"]}
    assert by_id["s3"]["change"] == "adjusted"
    assert by_id["s3"]["start"] >= by_id["s1"]["end"] + timedelta(minutes=15)


def test_issue_256_stage_order_ac13_replan_fixed_stage_after_a_done_stage_is_unscheduled_when_the_earlier_stage_does_not_fit():
    """issue-256-stage-order AC13：局部重排時階段 2 已完成，重排的階段 1 放不下，固定的階段 3 列在無法排入，原因是前一個階段還沒排入。"""
    old = _with(_stages(3), "s2", status="Done")
    scheduled = [_sug("s1", 8, 9, parent_id="p"), _sug("s3", 11, 12, parent_id="p")]
    new = _with(old, "s1", duration=3000)

    result = _replan(old, scheduled, new, WORK_SLOTS)

    assert result["scheduled"] == []
    assert {u["task_id"]: u["reason"] for u in result["unscheduled"]} == {
        "s1": "沒有足夠的空檔可以安排", "s3": "前一個階段還沒排入",
    }


def test_issue_256_stage_order_ac16_stage_after_a_done_stage_returns_to_original_slot_when_unused():
    """issue-256-stage-order AC16：階段 2 已完成，階段 1 第一次放不下、空出階段 3 的時段後排進去，但沒用到那個時段，階段 3 回到原時段、沒有標記。"""
    old = [
        _pt("p1", parent_id="p", stage=1, sort_order=0), _pt("pd", parent_id="p", stage=2, status="Done"),
        _pt("p3", parent_id="p", stage=3, sort_order=1),
        _pt("q1", parent_id="q", stage=1, sort_order=2), _pt("qd", parent_id="q", stage=2, status="Done"),
        _pt("q3", parent_id="q", stage=3, sort_order=3),
        _pt("f1", duration=240, sort_order=4), _pt("f2", sort_order=5),
    ]
    scheduled = [
        _sug("p1", 8, 9, parent_id="p"), _sug("p3", 15, 16, parent_id="p"),
        _sug("q1", 17, 18, parent_id="q"), _sug("q3", 9, 11, parent_id="q"),
        _sug("f1", 11, 15), _sug("f2", 16, 17),
    ]
    new = _with(_with(old, "p1", duration=120), "q1", duration=120)

    result = _replan(old, scheduled, new, WORK_SLOTS[:1])

    by_id = {i["task_id"]: i for i in result["scheduled"]}
    assert by_id["p1"]["change"] == "adjusted"
    assert by_id["p3"] == scheduled[1]


def test_issue_256_stage_order_ac16_earlier_stage_event_pushed_past_replans_the_stage_after_a_done_stage():
    """issue-256-stage-order AC16：階段 1 已排程、在 Google 上被延後而壓到階段 3 的開始時間，階段 2 已完成時階段 3 仍列為要重排。"""
    old = [
        _pt("s1", parent_id="p", stage=1, calendar_event_id="ev1"), _pt("s2", parent_id="p", stage=2, status="Done"),
        _pt("s3", parent_id="p", stage=3),
    ]
    snapshot_source = [{**old[0], "calendar_event_id": None}, old[1], old[2]]

    affected = find_affected_tasks(
        extract_task_snapshot_values(snapshot_source), [_sug("s1", 7, 8, parent_id="p"), _sug("s3", 9, 10, parent_id="p")],
        old, ALL_DAY_SLOTS, {"ev1": _at(8, 50)}, NOW, 15,
    )

    assert "s3" in affected.replan


def test_issue_256_stage_order_ac17_deadline_is_derived_from_the_next_open_stage_across_a_done_stage():
    """issue-256-stage-order AC17：階段 1 沒有截止日、階段 2 已完成、階段 3 有截止日：階段 1 的期限是階段 3 的截止日減去階段 3 的時長。"""
    tasks = [
        _stage("s1", "p", 1, duration=60), _stage("s2", "p", 2, status="Done"),
        _stage("s3", "p", 3, duration=120, due_date=datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc)),
    ]
    # 階段 1 最晚要在 10:00（12:00 − 120 分鐘）前結束；09:30 開始的空檔只能 10:30 結束，放不進去
    free_slots = [_slot("2026-09-10T09:30:00Z", "2026-09-10T18:00:00Z")]

    result = build_schedule_suggestion(tasks, free_slots, now=NOW)

    assert {u["task_id"]: u["reason"] for u in result["unscheduled"]}["s1"] == "截止日前沒有足夠的空檔"


def test_issue_256_stage_order_ac18_stage_after_only_done_stages_has_no_ordering_constraint():
    """issue-256-stage-order AC18：階段 1、2 都已完成，階段 3 排在最早的空檔；建議裡沒有階段 1、2。"""
    tasks = [
        _stage("s1", "p", 1, status="Done", calendar_event_id="ev-1"), _stage("s2", "p", 2, status="Done"), _stage("s3", "p", 3),
    ]
    free_slots = [_slot("2026-09-10T09:00:00Z", "2026-09-10T10:00:00Z")]
    ends = {"ev-1": datetime(2026, 9, 10, 20, 0, tzinfo=timezone.utc)}

    result = build_schedule_suggestion(tasks, free_slots, now=NOW, previous_event_ends=ends)

    assert [i["task_id"] for i in result["scheduled"]] == ["s3"]
    assert result["scheduled"][0]["start"] == datetime(2026, 9, 10, 9, 0, tzinfo=timezone.utc)
    assert result["unscheduled"] == []
