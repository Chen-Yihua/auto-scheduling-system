import pytest
from datetime import datetime, timezone

import crud.schedulable_items as schedulable_items
from core.database import db


# ---------- make_composite_id / parse_composite_id ----------

def test_composite_id_round_trip():
    composite = schedulable_items.make_composite_id("github", 42)
    assert composite == "github:42"
    assert schedulable_items.parse_composite_id(composite) == ("github", "42")


def test_parse_composite_id_handles_ids_that_themselves_contain_colons():
    """Moodle 的 id 是完整 URL，可能自己就帶冒號（https://...）——只切第一個冒號。"""
    composite = "moodle:https://moodle.nccu.edu.tw/mod/assign/view.php?id=1"
    source, raw_id = schedulable_items.parse_composite_id(composite)
    assert source == "moodle"
    assert raw_id == "https://moodle.nccu.edu.tw/mod/assign/view.php?id=1"


# ---------- get_all_schedulable_items ----------

@pytest.mark.asyncio
async def test_get_all_schedulable_items_combines_all_four_sources():
    await db.manual_tasks.insert_one({
        "_id": "t1", "user_id": "sched-user", "title": "手動任務", "status": "To Do",
        "priority": "High", "duration": 30, "due_date": None, "sort_order": None, "calendar_event_id": None,
    })
    await db.github_issues.insert_one({
        "id": 1, "user_id": "sched-user", "platform_title": "GitHub Issue", "platform_status": "open",
    })
    await db.jira_issues.insert_one({
        "id": "100", "user_id": "sched-user", "platform_title": "Jira Issue", "platform_status": "To Do", "status_category": "new",
    })
    await db.moodle_assignments.insert_one({
        "id": "https://moodle/1", "user_id": "sched-user", "platform_title": "Moodle 作業", "platform_url": "https://moodle/1",
    })

    items = await schedulable_items.get_all_schedulable_items("sched-user")

    ids = {item["id"] for item in items}
    assert ids == {"manual:t1", "github:1", "jira:100", "moodle:https://moodle/1"}
    sources = {item["id"]: item["source"] for item in items}
    assert sources == {
        "manual:t1": "manual", "github:1": "github", "jira:100": "jira", "moodle:https://moodle/1": "moodle",
    }


@pytest.mark.asyncio
async def test_get_all_schedulable_items_github_closed_issue_is_done():
    await db.github_issues.insert_one({
        "id": 1, "user_id": "sched-user", "platform_title": "已關閉的 issue", "platform_status": "closed",
    })

    items = await schedulable_items.get_all_schedulable_items("sched-user")

    assert items[0]["status"] == "Done"


@pytest.mark.asyncio
async def test_get_all_schedulable_items_jira_done_category_is_done():
    await db.jira_issues.insert_one({
        "id": "100", "user_id": "sched-user", "platform_title": "已完成", "platform_status": "已完成", "status_category": "done",
    })

    items = await schedulable_items.get_all_schedulable_items("sched-user")

    assert items[0]["status"] == "Done"


@pytest.mark.asyncio
async def test_get_all_schedulable_items_jira_indeterminate_category_is_not_done():
    """status.name 可能長得很像完成（"處理中"之類），但只有 statusCategory 是 done 才算數。"""
    await db.jira_issues.insert_one({
        "id": "100", "user_id": "sched-user", "platform_title": "進行中", "platform_status": "In Progress", "status_category": "indeterminate",
    })

    items = await schedulable_items.get_all_schedulable_items("sched-user")

    assert items[0]["status"] == "To Do"


@pytest.mark.asyncio
async def test_get_all_schedulable_items_moodle_never_auto_done():
    """Moodle 爬蟲沒有任何完成訊號可用，不管其他欄位長怎樣都不會自動判斷完成。"""
    await db.moodle_assignments.insert_one({
        "id": "https://moodle/1", "user_id": "sched-user", "platform_title": "作業", "platform_url": "https://moodle/1",
    })

    items = await schedulable_items.get_all_schedulable_items("sched-user")

    assert items[0]["status"] == "To Do"


@pytest.mark.asyncio
async def test_get_all_schedulable_items_manual_done_flag_overrides_platform_status():
    """使用者在 App 內手動標記完成的外部項目，即使平台狀態還是 open/未完成，也視為已完成。"""
    await db.github_issues.insert_one({
        "id": 1, "user_id": "sched-user", "platform_title": "還開著但使用者手動標完成", "platform_status": "open", "done": True,
    })

    items = await schedulable_items.get_all_schedulable_items("sched-user")

    assert items[0]["status"] == "Done"


@pytest.mark.asyncio
async def test_get_all_schedulable_items_exposes_scheduling_fields_and_url():
    await db.jira_issues.insert_one({
        "id": "100", "user_id": "sched-user", "platform_title": "任務", "platform_status": "To Do", "status_category": "new",
        "priority": "High", "duration": 45, "due_date": "2026-10-01T00:00:00Z",
        "sort_order": 2, "calendar_event_id": "event-1",
    })

    items = await schedulable_items.get_all_schedulable_items("sched-user")

    item = items[0]
    assert item["priority"] == "High"
    assert item["duration"] == 45
    assert item["due_date"] == "2026-10-01T00:00:00Z"
    assert item["sort_order"] == 2
    assert item["calendar_event_id"] == "event-1"


@pytest.mark.asyncio
async def test_get_all_schedulable_items_only_returns_the_given_users_items():
    await db.github_issues.insert_many([
        {"id": 1, "user_id": "sched-user", "platform_title": "我的", "platform_status": "open"},
        {"id": 2, "user_id": "someone-else", "platform_title": "別人的", "platform_status": "open"},
    ])

    items = await schedulable_items.get_all_schedulable_items("sched-user")

    assert [item["id"] for item in items] == ["github:1"]


# ---------- reorder_schedulable_items ----------

@pytest.mark.asyncio
async def test_reorder_schedulable_items_preserves_global_index_across_sources():
    """混合來源時，sort_order 是整份清單的索引，不分來源各自編號。"""
    await db.manual_tasks.insert_one({"_id": "t1", "user_id": "sched-user", "title": "手動任務", "priority": "Low"})
    await db.github_issues.insert_one({"id": 1, "user_id": "sched-user", "platform_title": "GitHub", "platform_status": "open"})

    await schedulable_items.reorder_schedulable_items("sched-user", [
        {"task_id": "manual:t1", "priority": "High"},
        {"task_id": "github:1", "priority": "High"},
    ])

    manual_task = await db.manual_tasks.find_one({"_id": "t1"})
    github_issue = await db.github_issues.find_one({"id": 1})
    assert manual_task["sort_order"] == 0
    assert manual_task["priority"] == "High"
    assert github_issue["sort_order"] == 1
    assert github_issue["priority"] == "High"


@pytest.mark.asyncio
async def test_reorder_schedulable_items_dispatches_each_source_to_its_own_collection():
    await db.github_issues.insert_one({"id": 1, "user_id": "sched-user", "platform_title": "G", "platform_status": "open"})
    await db.jira_issues.insert_one({"id": "100", "user_id": "sched-user", "platform_title": "J", "platform_status": "To Do"})
    await db.moodle_assignments.insert_one({"id": "https://m/1", "user_id": "sched-user", "platform_title": "M", "platform_url": "https://m/1"})

    await schedulable_items.reorder_schedulable_items("sched-user", [
        {"task_id": "github:1", "priority": "Low"},
        {"task_id": "jira:100", "priority": "Medium"},
        {"task_id": "moodle:https://m/1", "priority": "High"},
    ])

    github_issue = await db.github_issues.find_one({"id": 1})
    jira_issue = await db.jira_issues.find_one({"id": "100"})
    moodle_assignment = await db.moodle_assignments.find_one({"id": "https://m/1"})
    assert (github_issue["priority"], github_issue["sort_order"]) == ("Low", 0)
    assert (jira_issue["priority"], jira_issue["sort_order"]) == ("Medium", 1)
    assert (moodle_assignment["priority"], moodle_assignment["sort_order"]) == ("High", 2)


# ---------- update_scheduling_fields ----------

@pytest.mark.asyncio
async def test_update_scheduling_fields_manual_task_goes_through_manual_task_update():
    await db.manual_tasks.insert_one({
        "_id": "t1", "user_id": "sched-user", "title": "任務", "description": "d",
        "status": "To Do", "priority": "Low", "duration": 60,
    })

    await schedulable_items.update_scheduling_fields("sched-user", "manual:t1", {"duration": 90})

    updated = await db.manual_tasks.find_one({"_id": "t1"})
    assert updated["duration"] == 90
    assert updated["title"] == "任務"  # 其他欄位不受影響


@pytest.mark.asyncio
async def test_update_scheduling_fields_external_item_sets_fields_directly():
    await db.jira_issues.insert_one({"id": "100", "user_id": "sched-user", "platform_title": "任務", "platform_status": "To Do"})

    await schedulable_items.update_scheduling_fields(
        "sched-user", "jira:100", {"duration": 45, "due_date": "2026-10-01T00:00:00Z"}
    )

    updated = await db.jira_issues.find_one({"id": "100"})
    assert updated["duration"] == 45
    assert updated["due_date"] == "2026-10-01T00:00:00Z"


# ---------- set_done ----------

@pytest.mark.asyncio
async def test_set_done_manual_task_sets_status():
    await db.manual_tasks.insert_one({
        "_id": "t1", "user_id": "sched-user", "title": "任務", "description": "d",
        "status": "To Do", "priority": "Low", "duration": 60,
    })

    await schedulable_items.set_done("sched-user", "manual:t1", True)

    updated = await db.manual_tasks.find_one({"_id": "t1"})
    assert updated["status"] == "Done"


@pytest.mark.asyncio
async def test_set_done_external_item_sets_done_flag():
    await db.github_issues.insert_one({"id": 1, "user_id": "sched-user", "platform_title": "任務", "platform_status": "open"})

    await schedulable_items.set_done("sched-user", "github:1", True)
    updated = await db.github_issues.find_one({"id": 1})
    assert updated["done"] is True

    await schedulable_items.set_done("sched-user", "github:1", False)
    updated = await db.github_issues.find_one({"id": 1})
    assert updated["done"] is False


# ---------- issue-42：同時修改任務不會寫回讀取當時的舊值 ----------

def _other_tab_changes_task_after_read(monkeypatch):
    """讀出任務之後、寫回之前，另一個分頁清掉 Google 日曆事件編號並改了標題。"""
    original = schedulable_items.get_manual_task_by_id
    changed = []

    async def read_then_changed(task_id, user_id, session=None):
        task = await original(task_id, user_id, session)
        # 交易因為這次改動衝突而重跑時不再改，否則每一輪都會衝突
        if not changed:
            changed.append(True)
            await db.manual_tasks.update_one(
                {"_id": task_id}, {"$set": {"calendar_event_id": None, "title": "另一個分頁改的標題"}},
            )
        return task

    monkeypatch.setattr(schedulable_items, "get_manual_task_by_id", read_then_changed)


async def _insert_scheduled_task():
    await db.manual_tasks.insert_one({
        "_id": "t1", "user_id": "sched-user", "title": "任務", "description": "d",
        "status": "To Do", "priority": "Low", "duration": 60, "calendar_event_id": "ev-old",
    })


@pytest.mark.asyncio
async def test_issue42_ac32_ac33_fields_update_does_not_write_back_stale_fields(monkeypatch):
    """AC32、AC33：調整截止日與時長時，另一邊剛清掉事件編號、改了標題 → 只寫入時長，編號仍是 None、標題不被舊值蓋掉。"""
    await _insert_scheduled_task()
    _other_tab_changes_task_after_read(monkeypatch)

    await schedulable_items.update_scheduling_fields("sched-user", "manual:t1", {"duration": 90})

    updated = await db.manual_tasks.find_one({"_id": "t1"})
    assert updated["duration"] == 90
    assert updated["calendar_event_id"] is None
    assert updated["title"] == "另一個分頁改的標題"


@pytest.mark.asyncio
async def test_issue42_ac32_ac33_marking_done_does_not_write_back_stale_fields(monkeypatch):
    """AC32、AC33：標記完成時，另一邊剛清掉事件編號、改了標題 → 只寫入狀態相關欄位，編號仍是 None、標題不被舊值蓋掉。"""
    await _insert_scheduled_task()
    _other_tab_changes_task_after_read(monkeypatch)

    await schedulable_items.set_done("sched-user", "manual:t1", True)

    updated = await db.manual_tasks.find_one({"_id": "t1"})
    assert updated["status"] == "Done"
    assert updated["completed_at"] is not None
    assert updated["calendar_event_id"] is None
    assert updated["title"] == "另一個分頁改的標題"


# ---------- set_calendar_event_id_for_composite ----------

_T = datetime(2026, 9, 10, 9, 0, tzinfo=timezone.utc)

@pytest.mark.asyncio
async def test_set_calendar_event_id_for_composite_manual_task():
    await db.manual_tasks.insert_one({"_id": "t1", "user_id": "sched-user", "title": "任務"})

    await schedulable_items.set_calendar_event_id_for_composite("sched-user", "manual:t1", "event-1", _T, _T)

    updated = await db.manual_tasks.find_one({"_id": "t1"})
    assert updated["calendar_event_id"] == "event-1"


@pytest.mark.asyncio
async def test_set_calendar_event_id_for_composite_external_item():
    await db.moodle_assignments.insert_one({"id": "https://m/1", "user_id": "sched-user", "platform_title": "作業", "platform_url": "https://m/1"})

    await schedulable_items.set_calendar_event_id_for_composite("sched-user", "moodle:https://m/1", "event-2", _T, _T)

    updated = await db.moodle_assignments.find_one({"id": "https://m/1"})
    assert updated["calendar_event_id"] == "event-2"


@pytest.mark.asyncio
async def test_set_calendar_event_id_for_composite_writes_scheduled_times():
    """確認排程時，手動任務和外部平台項目都和事件編號一起存開始、結束時間（AC7、AC9）。"""
    start = datetime(2026, 9, 10, 9, 0, tzinfo=timezone.utc)
    end = datetime(2026, 9, 10, 10, 0, tzinfo=timezone.utc)
    await db.manual_tasks.insert_one({"_id": "t1", "user_id": "sched-user", "title": "任務"})
    await db.moodle_assignments.insert_one({"id": "https://m/1", "user_id": "sched-user", "platform_title": "作業", "platform_url": "https://m/1"})

    await schedulable_items.set_calendar_event_id_for_composite("sched-user", "manual:t1", "event-1", start, end)
    await schedulable_items.set_calendar_event_id_for_composite("sched-user", "moodle:https://m/1", "event-2", start, end)

    items = {i["id"]: i for i in await schedulable_items.get_all_schedulable_items("sched-user")}
    for item_id in ("manual:t1", "moodle:https://m/1"):
        assert items[item_id]["scheduled_start"].replace(tzinfo=timezone.utc) == start
        assert items[item_id]["scheduled_end"].replace(tzinfo=timezone.utc) == end


@pytest.mark.asyncio
async def test_clear_calendar_event_id_for_composite_external_clears_scheduled_times():
    """外部平台項目清掉事件編號時，開始、結束時間同一次清成 None；沒存過的項目讀出來是 None（AC10、AC11）。"""
    start = datetime(2026, 9, 10, 9, 0, tzinfo=timezone.utc)
    await db.moodle_assignments.insert_one({
        "id": "https://m/1", "user_id": "sched-user", "platform_title": "作業", "platform_url": "https://m/1",
        "calendar_event_id": "ev", "scheduled_start": start, "scheduled_end": start,
    })
    await db.github_issues.insert_one({"id": 5, "user_id": "sched-user", "platform_title": "issue"})

    assert await schedulable_items.clear_calendar_event_id_for_composite("sched-user", "moodle:https://m/1", "ev") is True

    items = {i["id"]: i for i in await schedulable_items.get_all_schedulable_items("sched-user")}
    assert items["moodle:https://m/1"]["scheduled_start"] is None
    assert items["moodle:https://m/1"]["scheduled_end"] is None
    assert items["github:5"]["scheduled_start"] is None and items["github:5"]["scheduled_end"] is None


# ---------- 完成時間 completed_at ----------

@pytest.mark.asyncio
async def test_set_done_manual_task_records_and_clears_completed_at():
    """標記完成寫入當下時間；已完成的再標一次保留原本的時間；取消完成清空。"""
    done_at = datetime(2026, 10, 1, tzinfo=timezone.utc)
    await db.manual_tasks.insert_one({
        "_id": "t1", "user_id": "sched-user", "title": "任務", "description": "d",
        "status": "To Do", "priority": "Low", "duration": 60,
    })
    await db.manual_tasks.insert_one({
        "_id": "t2", "user_id": "sched-user", "title": "已完成", "description": "d",
        "status": "Done", "priority": "Low", "duration": 60, "completed_at": done_at,
    })

    before = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    await schedulable_items.set_done("sched-user", "manual:t1", True)
    completed_at = (await db.manual_tasks.find_one({"_id": "t1"}))["completed_at"]
    assert before <= completed_at.replace(tzinfo=None) <= datetime.now(timezone.utc).replace(tzinfo=None)

    await schedulable_items.set_done("sched-user", "manual:t2", True)
    assert (await db.manual_tasks.find_one({"_id": "t2"}))["completed_at"] == done_at

    await schedulable_items.set_done("sched-user", "manual:t2", False)
    assert (await db.manual_tasks.find_one({"_id": "t2"}))["completed_at"] is None


@pytest.mark.asyncio
async def test_set_done_external_item_records_and_clears_completed_at():
    await db.moodle_assignments.insert_one({"id": "https://m/1", "user_id": "sched-user", "platform_title": "作業"})

    before = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    await schedulable_items.set_done("sched-user", "moodle:https://m/1", True)
    first = (await db.moodle_assignments.find_one({"id": "https://m/1"}))["completed_at"]
    assert before <= first.replace(tzinfo=None) <= datetime.now(timezone.utc).replace(tzinfo=None)

    await schedulable_items.set_done("sched-user", "moodle:https://m/1", True)
    assert (await db.moodle_assignments.find_one({"id": "https://m/1"}))["completed_at"] == first

    await schedulable_items.set_done("sched-user", "moodle:https://m/1", False)
    assert (await db.moodle_assignments.find_one({"id": "https://m/1"}))["completed_at"] is None


@pytest.mark.asyncio
async def test_completed_at_of_external_item_survives_next_platform_sync():
    """AC49：同步只 $set 平台回傳的欄位，使用者標記的完成時間不能被洗掉。"""
    from platforms.moodle import MOODLE
    from platforms.linked_account_sync import upsert_items

    await db.moodle_assignments.insert_one({"id": "https://m/1", "user_id": "sched-user", "platform_title": "作業"})
    await schedulable_items.set_done("sched-user", "moodle:https://m/1", True)

    await upsert_items(
        db.moodle_assignments, "sched-user", "id", [{"id": "https://m/1", "platform_title": "作業（改名）"}],
        datetime.now(timezone.utc), MOODLE,
    )

    items = await schedulable_items.get_all_schedulable_items("sched-user")
    assert items[0]["title"] == "作業（改名）"
    assert items[0]["completed_at"] is not None


@pytest.mark.asyncio
async def test_completed_at_of_platform_closed_item_uses_platform_time():
    """AC40、AC48：平台判定完成（GitHub closed、Jira done）→ 用 platform_completed_at，不用使用者標記的時間。"""
    await db.github_issues.insert_one({
        "id": 1, "user_id": "sched-user", "platform_title": "已關閉", "platform_status": "closed",
        "platform_completed_at": datetime(2026, 10, 1, 8, 0, tzinfo=timezone.utc),
        "done": True, "completed_at": datetime(2026, 10, 5, tzinfo=timezone.utc),
    })
    await db.jira_issues.insert_one({
        "id": "100", "user_id": "sched-user", "platform_title": "已解決", "platform_status": "完成",
        "status_category": "done", "platform_completed_at": datetime(2026, 10, 2, 2, 0, tzinfo=timezone.utc),
    })

    items = {item["id"]: item for item in await schedulable_items.get_all_schedulable_items("sched-user")}

    assert items["github:1"]["status"] == "Done"
    assert items["github:1"]["completed_at"] == datetime(2026, 10, 1, 8, 0, tzinfo=timezone.utc)
    assert items["jira:100"]["completed_at"] == datetime(2026, 10, 2, 2, 0, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_completed_at_of_reopened_item_marked_done_by_user_uses_user_time():
    """GitHub 還開著、使用者手動標記完成 → 用標記的時間；之前的 closed_at 不算數。"""
    marked_at = datetime(2026, 10, 5, tzinfo=timezone.utc)
    await db.github_issues.insert_one({
        "id": 1, "user_id": "sched-user", "platform_title": "重開的 issue", "platform_status": "open",
        "platform_completed_at": None, "done": True, "completed_at": marked_at,
    })
    await db.github_issues.insert_one({
        "id": 2, "user_id": "sched-user", "platform_title": "未完成", "platform_status": "open",
        "platform_completed_at": None, "completed_at": None,
    })

    items = {item["id"]: item for item in await schedulable_items.get_all_schedulable_items("sched-user")}

    assert items["github:1"]["completed_at"] == marked_at
    assert items["github:2"]["completed_at"] is None


@pytest.mark.asyncio
async def test_completed_at_of_moodle_item_marked_done_by_user_uses_user_time():
    """AC49：Moodle 作業沒有平台完成狀態，使用者手動標記完成時，完成時間是手動標記的時間。"""
    marked_at = datetime(2026, 10, 5, tzinfo=timezone.utc)
    await db.moodle_assignments.insert_one({
        "id": "https://m/1", "user_id": "sched-user", "platform_title": "作業", "done": True, "completed_at": marked_at,
    })

    items = await schedulable_items.get_all_schedulable_items("sched-user")

    assert items[0]["status"] == "Done"
    assert items[0]["completed_at"] == marked_at


@pytest.mark.asyncio
async def test_reopened_jira_item_marked_done_by_user_stays_done_with_user_time():
    """AC47：Jira issue 被重新打開、使用者手動標記過完成 → 任務仍是完成，完成時間是手動標記的時間。"""
    marked_at = datetime(2026, 10, 5, tzinfo=timezone.utc)
    await db.jira_issues.insert_one({
        "id": "100", "user_id": "sched-user", "platform_title": "重開", "platform_status": "待辦", "status_category": "new",
        "platform_completed_at": None, "done": True, "completed_at": marked_at,
    })

    items = await schedulable_items.get_all_schedulable_items("sched-user")

    assert items[0]["status"] == "Done"
    assert items[0]["completed_at"] == marked_at


@pytest.mark.asyncio
async def test_reopened_github_item_without_manual_mark_is_not_done():
    """AC46：已完成的 GitHub issue 被重新打開後同步，使用者沒手動標記 → 任務是未完成，沒有完成時間。"""
    from platforms.github import GITHUB
    from platforms.linked_account_sync import upsert_items

    closed_at = datetime(2026, 10, 1, 8, 0, tzinfo=timezone.utc)
    await db.github_issues.insert_one({
        "id": 1, "user_id": "sched-user", "platform_title": "t", "platform_status": "closed", "platform_completed_at": closed_at,
    })
    reopened = {"id": 1, "number": 1, "platform_title": "t", "platform_status": "open", "platform_completed_at": None,
                "platform_url": "u"}

    await upsert_items(db.github_issues, "sched-user", "id", [reopened], datetime.now(timezone.utc), GITHUB)

    item = (await schedulable_items.get_all_schedulable_items("sched-user"))[0]
    assert item["status"] == "To Do"
    assert item["completed_at"] is None


@pytest.mark.asyncio
async def test_external_item_that_closed_on_platform_is_done_after_sync():
    """AC39、AC16：資料庫裡未完成的 GitHub issue，在平台上關閉後同步 → 任務是完成，完成時間是 GitHub 的關閉時間。"""
    from platforms.github import GITHUB
    from platforms.linked_account_sync import upsert_items

    closed_at = datetime(2026, 10, 1, 8, 0, tzinfo=timezone.utc)
    await db.github_issues.insert_one({
        "id": 1, "user_id": "sched-user", "platform_title": "t", "platform_status": "open", "platform_completed_at": None,
    })
    closed = {"id": 1, "number": 1, "platform_title": "t", "platform_status": "closed", "platform_completed_at": closed_at,
              "platform_url": "u"}

    await upsert_items(db.github_issues, "sched-user", "id", [closed], datetime.now(timezone.utc), GITHUB)

    item = (await schedulable_items.get_all_schedulable_items("sched-user"))[0]
    assert item["status"] == "Done"
    assert item["completed_at"] == closed_at


# ---------- 使用者的值與平台的值（需求 15、16） ----------

PLATFORM_DUE = datetime(2026, 12, 20, 15, 59, tzinfo=timezone.utc)
USER_DUE = datetime(2026, 12, 10, 4, 0, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_external_item_without_user_values_uses_platform_priority_and_due_date():
    """AC21：使用者沒設、平台有值時，priority、due_date 等於 platform_priority、platform_due_date。"""
    await db.jira_issues.insert_one({
        "id": "100", "user_id": "sched-user", "platform_title": "t", "platform_status": "待辦", "status_category": "new",
        "platform_priority": "High", "platform_due_date": PLATFORM_DUE,
    })

    item = (await schedulable_items.get_all_schedulable_items("sched-user"))[0]

    assert (item["priority"], item["due_date"]) == ("High", PLATFORM_DUE)
    assert (item["platform_priority"], item["platform_due_date"]) == ("High", PLATFORM_DUE)


@pytest.mark.asyncio
async def test_external_item_with_user_values_keeps_platform_values_separate():
    """AC22：使用者有設、平台也有值時，priority、due_date 是使用者的值，platform_* 是平台的值。"""
    await db.jira_issues.insert_one({
        "id": "100", "user_id": "sched-user", "platform_title": "t", "platform_status": "待辦", "status_category": "new",
        "priority": "Low", "due_date": USER_DUE, "platform_priority": "High", "platform_due_date": PLATFORM_DUE,
    })

    item = (await schedulable_items.get_all_schedulable_items("sched-user"))[0]

    assert (item["priority"], item["due_date"]) == ("Low", USER_DUE)
    assert (item["platform_priority"], item["platform_due_date"]) == ("High", PLATFORM_DUE)


@pytest.mark.asyncio
async def test_external_item_without_any_priority_or_due_date_is_none_and_manual_task_has_no_platform_values():
    """需求 15、16：使用者和平台都沒有值時是 None；手動任務的 platform_priority、platform_due_date 是 None。"""
    await db.github_issues.insert_one({"id": 1, "user_id": "sched-user", "platform_title": "t", "platform_status": "open"})
    await db.manual_tasks.insert_one({
        "_id": "t1", "user_id": "sched-user", "title": "手動", "status": "To Do", "priority": "High", "duration": 30,
    })

    items = {i["id"]: i for i in await schedulable_items.get_all_schedulable_items("sched-user")}

    assert (items["github:1"]["priority"], items["github:1"]["due_date"]) == (None, None)
    assert items["manual:t1"]["platform_priority"] is None and items["manual:t1"]["platform_due_date"] is None


@pytest.mark.asyncio
async def test_external_item_reads_new_platform_value_after_sync_when_user_has_not_set():
    """AC23：平台的值在同步後改變、使用者沒設時，回傳新的平台值。"""
    from platforms.jira import JIRA
    from platforms.linked_account_sync import upsert_items

    await db.jira_issues.insert_one({
        "id": "100", "user_id": "sched-user", "platform_title": "t", "platform_status": "待辦", "status_category": "new",
        "platform_priority": "High", "platform_due_date": PLATFORM_DUE,
    })
    changed = {"id": "100", "key": "P-1", "platform_title": "t", "platform_status": "待辦", "status_category": "new",
               "platform_completed_at": None, "platform_priority": "Low", "platform_due_date": USER_DUE}

    await upsert_items(db.jira_issues, "sched-user", "id", [changed], datetime.now(timezone.utc), JIRA)

    item = (await schedulable_items.get_all_schedulable_items("sched-user"))[0]
    assert (item["priority"], item["due_date"]) == ("Low", USER_DUE)


@pytest.mark.asyncio
async def test_scheduler_uses_platform_due_date_when_user_has_none():
    """AC24：使用者沒設截止日、平台有截止日的任務，due_date 是平台的截止日（排程與統計用這個值）。"""
    from services.scheduler import build_schedule_suggestion

    await db.jira_issues.insert_one({
        "id": "100", "user_id": "sched-user", "platform_title": "t", "platform_status": "待辦", "status_category": "new",
        "priority": "High", "duration": 60, "platform_due_date": datetime(2030, 1, 1, 10, 0, tzinfo=timezone.utc),
    })
    tasks = await schedulable_items.get_all_schedulable_items("sched-user")
    slots = [{"start": "2030-01-01T09:00:00Z", "end": "2030-01-01T18:00:00Z"}]

    suggestion = build_schedule_suggestion(tasks, slots, now=datetime(2029, 12, 1, tzinfo=timezone.utc))

    # 平台截止日是 10:00，任務 60 分鐘，只有 09:00 開始才來得及；10:00 以後的空檔不在期限內
    assert [t["task_id"] for t in suggestion["scheduled"]] == ["jira:100"]
    slots = [{"start": "2030-01-01T09:30:00Z", "end": "2030-01-01T18:00:00Z"}]
    suggestion = build_schedule_suggestion(tasks, slots, now=datetime(2029, 12, 1, tzinfo=timezone.utc))
    assert [t["task_id"] for t in suggestion["unscheduled"]] == ["jira:100"]


@pytest.mark.asyncio
async def test_get_all_schedulable_items_exposes_stage_relationship():
    """AC27 / AC35：子任務帶主任務的組合 id、主任務名稱、階段 k 與總階段數 N；主任務標成 is_parent，狀態依子任務計算。"""
    await db.manual_tasks.insert_many([
        # 順序以 subtask_ids 為準：s2 雖然先寫入，仍是階段 2
        {"_id": "s2", "user_id": "sched-user", "title": "二", "parent_id": "p1", "status": "To Do", "priority": "High"},
        {"_id": "p1", "user_id": "sched-user", "title": "期末報告", "is_parent": True, "subtask_ids": ["s1", "s2"]},
        {"_id": "s1", "user_id": "sched-user", "title": "一", "parent_id": "p1", "status": "Done", "priority": "High"},
    ])

    items = {item["id"]: item for item in await schedulable_items.get_all_schedulable_items("sched-user")}

    assert items["manual:p1"]["is_parent"] is True
    assert items["manual:p1"]["status"] == "In Progress"
    assert {k: items["manual:s2"][k] for k in ("parent_id", "parent_title", "stage", "stage_count")} == {
        "parent_id": "manual:p1", "parent_title": "期末報告", "stage": 2, "stage_count": 2,
    }


@pytest.mark.asyncio
async def test_issue_221_overlap_confirm_ac19_external_item_with_null_event_id_is_written():
    """issue-221-overlap-confirm AC19：外部項目的 calendar_event_id 是 None 時照常寫入事件編號與時段，回傳寫入。"""
    await db.moodle_assignments.insert_one({
        "id": "https://m/1", "user_id": "sched-user", "platform_title": "作業", "platform_url": "https://m/1",
        "calendar_event_id": None,
    })

    result = await schedulable_items.set_calendar_event_id_for_composite("sched-user", "moodle:https://m/1", "event-2", _T, _T)

    assert result == schedulable_items.EventIdWrite.WRITTEN
    updated = await db.moodle_assignments.find_one({"id": "https://m/1"})
    assert updated["calendar_event_id"] == "event-2"
    assert updated["scheduled_start"].replace(tzinfo=timezone.utc) == _T


@pytest.mark.asyncio
async def test_issue_221_overlap_confirm_ac13_composite_write_keeps_existing_event_id_and_tells_why_not_written():
    """issue-221-overlap-confirm AC13、AC14、AC16：已有事件編號時不覆寫並回傳已排入；項目不存在或不屬於自己回傳不存在（手動任務與外部項目）。"""
    await db.manual_tasks.insert_one({"_id": "t1", "user_id": "sched-user", "title": "任務", "calendar_event_id": "event-1"})
    await db.moodle_assignments.insert_one({
        "id": "https://m/1", "user_id": "sched-user", "platform_title": "作業", "platform_url": "https://m/1",
        "calendar_event_id": "event-1",
    })
    write = schedulable_items.set_calendar_event_id_for_composite

    assert await write("sched-user", "manual:t1", "event-2", _T, _T) == schedulable_items.EventIdWrite.ALREADY_SCHEDULED
    assert await write("sched-user", "moodle:https://m/1", "event-2", _T, _T) == schedulable_items.EventIdWrite.ALREADY_SCHEDULED
    assert (await db.manual_tasks.find_one({"_id": "t1"}))["calendar_event_id"] == "event-1"
    assert (await db.moodle_assignments.find_one({"id": "https://m/1"}))["calendar_event_id"] == "event-1"

    assert await write("sched-user", "manual:gone", "event-2", _T, _T) == schedulable_items.EventIdWrite.TASK_MISSING
    assert await write("someone-else", "manual:t1", "event-2", _T, _T) == schedulable_items.EventIdWrite.TASK_MISSING
    assert await write("sched-user", "moodle:https://m/none", "event-2", _T, _T) == schedulable_items.EventIdWrite.TASK_MISSING


@pytest.mark.asyncio
async def test_issue_246_done_during_confirm_ac9_done_manual_task_is_not_written():
    """issue-246-done-during-confirm AC9：手動任務已完成、沒有事件編號 → 回傳已完成，任務沒有事件編號與排程時段。"""
    await db.manual_tasks.insert_one({"_id": "t1", "user_id": "sched-user", "title": "任務", "status": "Done", "calendar_event_id": None})

    result = await schedulable_items.set_calendar_event_id_for_composite("sched-user", "manual:t1", "event-2", _T, _T)

    assert isinstance(result, schedulable_items.TaskDone)
    task = await db.manual_tasks.find_one({"_id": "t1"})
    assert task["calendar_event_id"] is None
    assert task.get("scheduled_start") is None


@pytest.mark.asyncio
async def test_issue_246_done_during_confirm_ac9_done_manual_task_with_event_id_keeps_it_and_reports_it():
    """issue-246-done-during-confirm AC9：手動任務已完成而且已有事件編號 → 回傳已完成並帶出事件編號與開始時間，事件編號不變。"""
    await db.manual_tasks.insert_one({
        "_id": "t1", "user_id": "sched-user", "title": "任務", "status": "Done",
        "calendar_event_id": "event-1", "scheduled_start": _T,
    })

    result = await schedulable_items.set_calendar_event_id_for_composite("sched-user", "manual:t1", "event-2", _T, _T)

    assert isinstance(result, schedulable_items.TaskDone)
    assert result.calendar_event_id == "event-1"
    assert result.scheduled_start.replace(tzinfo=timezone.utc) == _T
    assert (await db.manual_tasks.find_one({"_id": "t1"}))["calendar_event_id"] == "event-1"


@pytest.mark.asyncio
async def test_issue_246_done_during_confirm_ac10_write_condition_agrees_with_platform_is_done():
    """
    issue-246-done-during-confirm AC10：GitHub、Jira、Moodle 的項目各取「平台回報完成」與「沒回報」的欄位組合 →
    寫入條件擋下的，正好是 platform.is_done 為 true 的。
    """
    from platforms import PLATFORMS

    cases = [
        ("github", db.github_issues, 1, {"platform_status": "closed"}),
        ("github", db.github_issues, 2, {"platform_status": "open"}),
        ("github", db.github_issues, 3, {}),
        ("jira", db.jira_issues, "J1", {"status_category": "done"}),
        ("jira", db.jira_issues, "J2", {"status_category": "new"}),
        ("jira", db.jira_issues, "J3", {}),
        ("moodle", db.moodle_assignments, "https://m/1", {}),
    ]
    for source, collection, item_id, fields in cases:
        doc = {"id": item_id, "user_id": "sched-user", "platform_title": "項目", "calendar_event_id": None, **fields}
        await collection.insert_one(dict(doc))

        result = await schedulable_items.set_calendar_event_id_for_composite("sched-user", f"{source}:{item_id}", "event-2", _T, _T)

        if PLATFORMS[source].is_done(doc):
            assert isinstance(result, schedulable_items.TaskDone), (source, fields)
            assert (await collection.find_one({"id": item_id}))["calendar_event_id"] is None
        else:
            assert result == schedulable_items.EventIdWrite.WRITTEN, (source, fields)
            assert (await collection.find_one({"id": item_id}))["calendar_event_id"] == "event-2"
