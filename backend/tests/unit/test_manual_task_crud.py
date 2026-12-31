"""crud/manual_task.py 的邊界情境：查無資料、沒有變更、刪不到等。"""
from datetime import datetime, timezone
import pytest
from core.errors import InvalidRequestError, NotFoundError

import crud.manual_task as manual_task_crud
from pymongo.errors import DuplicateKeyError


# ---------- 只能查自己的任務，回傳的任務用 id 表示（用測試資料庫，不 mock 查詢）----------

@pytest.mark.asyncio
async def test_get_manual_task_by_id_returns_own_task_with_id():
    """查自己的任務 → 回傳任務內容，任務 id 放在 id 欄位（跟 API 回傳的格式一致），不是 _id。"""
    await manual_task_crud.database.db.manual_tasks.insert_one({"_id": "crud-t1", "user_id": "alice", "title": "Alice 的任務"})
    task = await manual_task_crud.get_manual_task_by_id("crud-t1", "alice")
    assert task["title"] == "Alice 的任務"
    assert task["id"] == "crud-t1"
    assert "_id" not in task


@pytest.mark.asyncio
async def test_get_manual_task_by_id_hides_other_users_task():
    """使用者 bob 查 alice 的任務 → 404，不能讓他看到。"""
    await manual_task_crud.database.db.manual_tasks.insert_one({"_id": "crud-t2", "user_id": "alice", "title": "Alice 的任務"})
    with pytest.raises(NotFoundError) as exc_info:
        await manual_task_crud.get_manual_task_by_id("crud-t2", "bob")


@pytest.mark.asyncio
async def test_get_manual_tasks_by_user_id_returns_only_own_tasks():
    """列出任務只會回傳自己的（不含別人的），每筆的任務 id 都放在 id 欄位。"""
    collection = manual_task_crud.database.db.manual_tasks
    await collection.insert_many([
        {"_id": "crud-t3", "user_id": "alice", "title": "Alice 的任務一"},
        {"_id": "crud-t4", "user_id": "alice", "title": "Alice 的任務二"},
        {"_id": "crud-t5", "user_id": "bob", "title": "Bob 的任務"},
    ])
    tasks = await manual_task_crud.get_manual_tasks_by_user_id("alice")
    assert sorted(t["id"] for t in tasks) == ["crud-t3", "crud-t4"]
    assert all("_id" not in t for t in tasks)


# ---------- get_manual_task_by_id ----------

@pytest.mark.asyncio
async def test_get_manual_task_by_id_raises_404_when_not_found():
    """查無此任務 → 404。"""
    with pytest.raises(NotFoundError):
        await manual_task_crud.get_manual_task_by_id("task1", "uid123")


# ---------- get_manual_tasks_by_user_id ----------

@pytest.mark.asyncio
async def test_get_manual_tasks_by_user_id_returns_empty_list_when_no_tasks():
    """使用者沒有任何任務 → 回傳空清單，不是 None，呼叫端不用再特別處理。"""
    assert await manual_task_crud.get_manual_tasks_by_user_id("uid123") == []


# ---------- set_calendar_event_id ----------

_T = datetime(2026, 9, 10, 9, 0, tzinfo=timezone.utc)

@pytest.mark.asyncio
async def test_set_calendar_event_id_writes_id_and_does_not_touch_other_tasks():
    """確認排程成功後把 calendar_event_id 寫回去，且只會動到指定的那筆任務。"""
    collection = manual_task_crud.database.db.manual_tasks
    await collection.insert_many([
        {"_id": "confirm-t1", "user_id": "alice", "title": "任務一"},
        {"_id": "confirm-t2", "user_id": "alice", "title": "任務二"},
    ])
    await manual_task_crud.set_calendar_event_id("confirm-t1", "alice", "event-abc", _T, _T)

    task1 = await collection.find_one({"_id": "confirm-t1"})
    task2 = await collection.find_one({"_id": "confirm-t2"})
    assert task1["calendar_event_id"] == "event-abc"
    assert task2.get("calendar_event_id") is None


@pytest.mark.asyncio
async def test_set_calendar_event_id_writes_scheduled_times_in_same_update():
    """排程成功寫回事件編號時，同一次更新也存開始、結束時間（AC7：今日卡片用它判斷今天與已逾期）。"""
    collection = manual_task_crud.database.db.manual_tasks
    await collection.insert_one({"_id": "confirm-times", "user_id": "alice", "title": "任務"})
    start = datetime(2026, 9, 10, 9, 0, tzinfo=timezone.utc)
    end = datetime(2026, 9, 10, 10, 0, tzinfo=timezone.utc)
    await manual_task_crud.set_calendar_event_id("confirm-times", "alice", "event-abc", start, end)

    task = await collection.find_one({"_id": "confirm-times"})
    assert task["calendar_event_id"] == "event-abc"
    assert task["scheduled_start"].replace(tzinfo=timezone.utc) == start
    assert task["scheduled_end"].replace(tzinfo=timezone.utc) == end


@pytest.mark.asyncio
async def test_clear_calendar_event_id_clears_scheduled_times_in_same_update():
    """清掉事件編號時，開始、結束時間同一次更新清成 None（AC10、AC38）；編號已被換掉時三個欄位都不動（AC42）。"""
    collection = manual_task_crud.database.db.manual_tasks
    start = datetime(2026, 9, 10, 9, 0, tzinfo=timezone.utc)
    await collection.insert_one({
        "_id": "clear-times", "user_id": "alice", "title": "任務",
        "calendar_event_id": "ev-1", "scheduled_start": start, "scheduled_end": start,
    })
    assert await manual_task_crud.clear_calendar_event_id("clear-times", "alice", "ev-other") is False
    kept = await collection.find_one({"_id": "clear-times"})
    assert kept["calendar_event_id"] == "ev-1" and kept["scheduled_start"] is not None

    assert await manual_task_crud.clear_calendar_event_id("clear-times", "alice", "ev-1") is True
    cleared = await collection.find_one({"_id": "clear-times"})
    assert cleared["calendar_event_id"] is None
    assert cleared["scheduled_start"] is None and cleared["scheduled_end"] is None


# ---------- write_manual_task_order ----------

def _reorder_item(task_id, priority, sort_order):
    return {"task_id": task_id, "priority": priority, "sort_order": sort_order}


async def _sort_orders(user_id):
    return {t["id"]: (t["sort_order"], t["priority"]) for t in await manual_task_crud.get_manual_tasks_by_user_id(user_id)}


@pytest.mark.asyncio
async def test_write_manual_task_order_writes_sort_order_from_each_item():
    """依每筆傳入的 sort_order 寫回（呼叫端依跨來源的完整清單指定，不是這裡自己算的）。"""
    collection = manual_task_crud.database.db.manual_tasks
    await collection.insert_many([
        {"_id": "reorder-t1", "user_id": "alice", "title": "任務一", "priority": "Medium"},
        {"_id": "reorder-t2", "user_id": "alice", "title": "任務二", "priority": "Medium"},
        {"_id": "reorder-t3", "user_id": "alice", "title": "任務三", "priority": "Medium"},
    ])
    await manual_task_crud.write_manual_task_order("alice", [
        _reorder_item("reorder-t3", "Medium", 0),
        _reorder_item("reorder-t1", "Medium", 1),
        _reorder_item("reorder-t2", "Medium", 2),
    ])

    by_id = {task_id: order for task_id, (order, _) in (await _sort_orders("alice")).items()}
    assert by_id == {"reorder-t3": 0, "reorder-t1": 1, "reorder-t2": 2}


@pytest.mark.asyncio
async def test_write_manual_task_order_writes_priority_from_which_column_task_was_dropped_in():
    """拖到不同欄（priority）要跟著寫回去——這是三欄式拖拉排序畫面「拖去別欄＝改優先權」的核心行為。"""
    collection = manual_task_crud.database.db.manual_tasks
    await collection.insert_many([
        {"_id": "reorder-t8", "user_id": "alice", "title": "任務", "priority": "Low"},
    ])
    await manual_task_crud.write_manual_task_order("alice", [
        _reorder_item("reorder-t8", "High", 0),  # 使用者把它從 Low 欄拖到 High 欄
    ])

    assert (await _sort_orders("alice"))["reorder-t8"] == (0, "High")


@pytest.mark.asyncio
async def test_write_manual_task_order_does_not_touch_another_users_task():
    """寫入時也帶 user_id 條件：就算呼叫端漏檢查，別人的任務也不會被改。"""
    collection = manual_task_crud.database.db.manual_tasks
    await collection.insert_many([
        {"_id": "reorder-t5", "user_id": "bob", "title": "Bob 的任務", "priority": "Medium", "sort_order": 9},
    ])
    await manual_task_crud.write_manual_task_order("alice", [_reorder_item("reorder-t5", "High", 0)])

    assert (await _sort_orders("bob"))["reorder-t5"] == (9, "Medium")


@pytest.mark.asyncio
async def test_write_manual_task_order_same_order_again_does_not_raise():
    """重新提交跟現在一模一樣的順序（sort_order 沒有真的變動）→ 不能因此噴錯。"""
    collection = manual_task_crud.database.db.manual_tasks
    await collection.insert_many([
        {"_id": "reorder-t6", "user_id": "alice", "title": "任務一", "priority": "Medium", "sort_order": 0},
        {"_id": "reorder-t7", "user_id": "alice", "title": "任務二", "priority": "Medium", "sort_order": 1},
    ])
    await manual_task_crud.write_manual_task_order("alice", [
        _reorder_item("reorder-t6", "Medium", 0),
        _reorder_item("reorder-t7", "Medium", 1),
    ])
    by_id = {task_id: order for task_id, (order, _) in (await _sort_orders("alice")).items()}
    assert by_id == {"reorder-t6": 0, "reorder-t7": 1}


# ---------- update_manual_task_by_id ----------

@pytest.mark.asyncio
async def test_update_manual_task_by_id_raises_400_when_nothing_modified():
    """更新後沒有任何欄位真的變動 → 400。"""
    await manual_task_crud.database.db.manual_tasks.insert_one({"_id": "task1", "title": "沒變"})

    with pytest.raises(InvalidRequestError):
        await manual_task_crud.update_manual_task_by_id("task1", {"title": "沒變"})


@pytest.mark.asyncio
async def test_update_manual_task_by_id_returns_updated_doc():
    """更新成功 → 回傳更新後的完整任務；傳進來的 id 不會被當成要更新的欄位。"""
    await manual_task_crud.database.db.manual_tasks.insert_one({"_id": "task1", "title": "舊標題", "priority": "Low"})

    result = await manual_task_crud.update_manual_task_by_id("task1", {"id": "task1", "title": "新標題"})

    assert result == {"id": "task1", "title": "新標題", "priority": "Low"}


PARENT_FIELD_VALUES = {
    "status": "In Progress",
    "completed_at": datetime(2026, 10, 1, tzinfo=timezone.utc),
    "priority": "High",
    "duration": 90,
    "inference_hint": "新提醒",
}


async def _insert_parent(task_id="parent1"):
    doc = {
        "_id": task_id, "user_id": "alice", "title": "主任務", "description": "舊描述",
        "is_parent": True, "subtask_ids": ["child1"], "updated": datetime(2026, 9, 1, tzinfo=timezone.utc),
    }
    await manual_task_crud.database.db.manual_tasks.insert_one(dict(doc))
    return doc


@pytest.mark.asyncio
@pytest.mark.parametrize("field", list(PARENT_FIELD_VALUES))
async def test_issue125_ac1_ac2_parent_rejects_each_forbidden_field(field):
    """issue-125 AC1、AC2：主任務帶 status／completed_at／priority／duration／inference_hint 任一個 → 400（PARENT_FIELDS_REJECTED），資料庫裡的主任務完全沒變。"""
    original = await _insert_parent()

    with pytest.raises(InvalidRequestError) as exc_info:
        await manual_task_crud.update_manual_task_by_id("parent1", {field: PARENT_FIELD_VALUES[field]})

    assert exc_info.value.detail == manual_task_crud.PARENT_FIELDS_REJECTED
    assert await manual_task_crud.database.db.manual_tasks.find_one({"_id": "parent1"}) == original


@pytest.mark.asyncio
async def test_issue125_ac3_parent_rejection_writes_nothing_even_for_allowed_fields():
    """issue-125 AC3：主任務帶 title 與 status → 400，title 也沒有寫入。"""
    await _insert_parent()

    with pytest.raises(InvalidRequestError) as exc_info:
        await manual_task_crud.update_manual_task_by_id("parent1", {"title": "新標題", "status": "Done"})

    assert exc_info.value.detail == manual_task_crud.PARENT_FIELDS_REJECTED

    doc = await manual_task_crud.database.db.manual_tasks.find_one({"_id": "parent1"})
    assert doc is not None
    assert doc["title"] == "主任務"


@pytest.mark.asyncio
async def test_issue125_ac4_parent_accepts_title_description_due_date():
    """issue-125 AC4：主任務帶 title、description、due_date → 三個都寫入並回傳。"""
    await _insert_parent()
    due = datetime(2026, 12, 31, tzinfo=timezone.utc)

    result = await manual_task_crud.update_manual_task_by_id(
        "parent1", {"title": "新標題", "description": "新描述", "due_date": due},
    )

    assert (result["title"], result["description"], result["due_date"]) == ("新標題", "新描述", due)
    doc = await manual_task_crud.database.db.manual_tasks.find_one({"_id": "parent1"})
    assert doc is not None
    assert (doc["title"], doc["description"], doc["due_date"]) == ("新標題", "新描述", due)


@pytest.mark.asyncio
@pytest.mark.parametrize("is_parent_flag", [{"is_parent": False}, {}], ids=["is_parent_false", "no_is_parent_key"])
async def test_issue125_ac5_regular_task_accepts_all_five_fields(is_parent_flag):
    """issue-125 AC5：一般任務（單筆建立的有 is_parent: False，舊資料或子任務沒有這個 key）帶五個欄位 → 全部寫入。"""
    await manual_task_crud.database.db.manual_tasks.insert_one(
        {"_id": "task1", "title": "一般", "status": "To Do", **is_parent_flag},
    )

    await manual_task_crud.update_manual_task_by_id("task1", dict(PARENT_FIELD_VALUES))

    doc = await manual_task_crud.database.db.manual_tasks.find_one({"_id": "task1"})
    assert doc is not None
    for field, value in PARENT_FIELD_VALUES.items():
        assert doc[field] == value


@pytest.mark.asyncio
async def test_issue125_ac6_missing_task_with_forbidden_field_raises_404():
    """issue-125 AC6：任務不存在、帶 status → 404（不是 400）。"""
    with pytest.raises(NotFoundError):
        await manual_task_crud.update_manual_task_by_id("missing", {"status": "Done"})


@pytest.mark.asyncio
async def test_issue125_ac9_missing_task_with_title_only_raises_404():
    """issue-125 AC9：任務不存在、只帶 title → 404（不是 400）。"""
    with pytest.raises(NotFoundError):
        await manual_task_crud.update_manual_task_by_id("missing", {"title": "新標題"})


# ---------- delete_manual_task_by_id ----------

@pytest.mark.asyncio
async def test_delete_manual_task_by_id_raises_404_when_nothing_deleted():
    """要刪除的任務不存在 → 404。"""
    with pytest.raises(NotFoundError):
        await manual_task_crud.delete_manual_task_by_id("task1", "alice")


@pytest.mark.asyncio
async def test_delete_manual_task_by_id_only_deletes_own_task():
    """issue-30 AC18：刪除時同時以 user_id 篩選 → 別人的任務刪不到（404），仍在資料庫裡。"""
    collection = manual_task_crud.database.db.manual_tasks
    await collection.insert_one({"_id": "issue30-own", "user_id": "alice", "title": "Alice 的任務"})
    with pytest.raises(NotFoundError):
        await manual_task_crud.delete_manual_task_by_id("issue30-own", "bob")
    assert await collection.find_one({"_id": "issue30-own"}) is not None

    await manual_task_crud.delete_manual_task_by_id("issue30-own", "alice")
    assert await collection.find_one({"_id": "issue30-own"}) is None


# ---------- 建立任務：Idempotency-Key ----------

def _task(user_id="idem_user"):
    from datetime import datetime, timezone
    from schemas.manual_task import ManualTaskOut
    now = datetime.now(timezone.utc)
    return ManualTaskOut(
        id="new-task", user_id=user_id, title="期末報告", description="", status="To Do",
        priority="Low", duration=30, created=now, updated=now,
    )


@pytest.mark.asyncio
async def test_create_manual_task_stores_idempotency_key():
    """帶 key 建立 → key 一起存進資料庫，之後才查得到。"""
    await manual_task_crud.create_manual_task(_task(), "key-1")

    assert (await manual_task_crud.database.db.manual_tasks.find_one({"_id": "new-task"}))["idempotency_key"] == "key-1"


@pytest.mark.asyncio
async def test_create_manual_task_returns_existing_when_same_key_inserted_concurrently(monkeypatch):
    """同一個 key 的兩個請求同時送達，另一個先寫入 → 回傳已建立的那筆，不丟錯誤。"""
    await manual_task_crud.database.db.manual_tasks.insert_one({"_id": "first-task", "user_id": "idem_user", "title": "期末報告", "idempotency_key": "key-1"})

    async def insert_loses_race(doc):
        raise DuplicateKeyError("duplicate")

    # 要撞在另一個請求剛寫入的時間點，只能讓 insert_one 直接丟 DuplicateKeyError
    monkeypatch.setattr(manual_task_crud.database.db.manual_tasks, "insert_one", insert_loses_race)

    result = await manual_task_crud.create_manual_task(_task(), "key-1")

    assert result["id"] == "first-task"


# ---------- 狀態改變後的完成時間 ----------

def test_completed_at_after_status_change_rules():
    """變成 Done 記下當下；本來就是 Done 保留原值（包括沒記錄的舊任務）；離開 Done 清空。"""
    from datetime import datetime, timezone

    now = datetime(2026, 11, 4, tzinfo=timezone.utc)
    earlier = datetime(2026, 11, 1, tzinfo=timezone.utc)
    rule = manual_task_crud.completed_at_after_status_change

    assert rule("To Do", None, "Done", now) == now
    assert rule("In Progress", None, "Done", now) == now
    assert rule("Done", earlier, "Done", now) == earlier
    assert rule("Done", None, "Done", now) is None
    assert rule("Done", earlier, "To Do", now) is None
    assert rule("To Do", None, "In Progress", now) is None


# ---------- 階段任務：主任務的狀態與進度（AC16）----------

@pytest.mark.parametrize("statuses, expected", [
    (["Done", "Done"], "Done"),
    (["Done", "To Do"], "In Progress"),
    (["To Do", "In Progress"], "In Progress"),
    (["To Do", "To Do"], "To Do"),
])
def test_ac16_parent_status_is_computed_from_subtasks(statuses, expected):
    """AC16：全部完成 → Done；有任何一個已完成或進行中 → In Progress；其他 → To Do；進度是已完成數 / 總數。"""
    status, progress = manual_task_crud.parent_status_and_progress([{"status": s} for s in statuses])

    assert status == expected
    assert progress == {"done": statuses.count("Done"), "total": len(statuses)}


@pytest.mark.asyncio
async def test_ac16_reading_parent_returns_computed_status_and_progress_not_stored_values():
    """AC16 / 假設 1：讀取主任務時才依子任務計算狀態與進度；主任務沒有優先序和時長。"""
    collection = manual_task_crud.database.db.manual_tasks
    await collection.insert_many([
        {"_id": "ac16-p", "user_id": "alice", "title": "報告", "is_parent": True, "subtask_ids": ["ac16-s1", "ac16-s2"]},
        {"_id": "ac16-s1", "user_id": "alice", "title": "一", "parent_id": "ac16-p", "status": "Done", "priority": "High", "duration": 30},
        {"_id": "ac16-s2", "user_id": "alice", "title": "二", "parent_id": "ac16-p", "status": "To Do", "priority": "High", "duration": 30},
    ])
    one = await manual_task_crud.get_manual_task_by_id("ac16-p", "alice")
    listed = {t["id"]: t for t in await manual_task_crud.get_manual_tasks_by_user_id("alice")}

    for parent in (one, listed["ac16-p"]):
        assert parent["status"] == "In Progress"
        assert parent["progress"] == {"done": 1, "total": 2}
        assert parent["priority"] is None
        assert parent["duration"] is None
    assert "status" not in await collection.find_one({"_id": "ac16-p"})


# ---------- 階段任務：階段鏈的驗證（AC7、AC8）----------

def _stage(priority="Medium", due_date=None):
    return {"priority": priority, "due_date": due_date}


def _d(day):
    from datetime import datetime, timezone
    return datetime(2030, 1, day, tzinfo=timezone.utc)


def test_ac7_later_stage_with_higher_priority_is_rejected_naming_the_stage():
    """AC7：後面的階段優先序比前一個高（高 > 中 > 低）→ 擋下，訊息指出是哪一個階段。"""
    with pytest.raises(InvalidRequestError) as exc_info:
        manual_task_crud.validate_stage_chain(None, [_stage("High"), _stage("Low"), _stage("Medium")])

    assert "階段 3" in exc_info.value.detail


def test_ac7_equal_or_lower_priorities_are_allowed():
    """AC7：同樣或較低的優先序可以。"""
    manual_task_crud.validate_stage_chain(None, [_stage("High"), _stage("High"), _stage("Medium"), _stage("Low")])


def test_ac8_stage_due_after_parent_due_is_rejected_naming_the_stage():
    """AC8：子任務的截止日晚於主任務 → 擋下並指出是哪一個階段。"""
    with pytest.raises(InvalidRequestError) as exc_info:
        manual_task_crud.validate_stage_chain(_d(10), [_stage(due_date=_d(5)), _stage(due_date=_d(11))])

    assert "階段 2" in exc_info.value.detail


def test_ac8_later_stage_due_before_earlier_stage_is_rejected_even_with_gaps_without_due_date():
    """AC8：後面的階段截止日早於前面的階段 → 擋下；中間沒填截止日的階段不影響比對。"""
    with pytest.raises(InvalidRequestError) as exc_info:
        manual_task_crud.validate_stage_chain(None, [_stage(due_date=_d(5)), _stage(), _stage(due_date=_d(3))])

    assert "階段 3" in exc_info.value.detail


def test_ac8_naive_parent_due_date_compares_with_aware_stage_due_dates():
    """不帶時區的主任務截止日（舊資料，或請求沒帶時區）視為 UTC，要能和帶時區的階段截止日比較，不能丟 TypeError。"""
    from datetime import datetime
    manual_task_crud.validate_stage_chain(datetime(2030, 1, 10), [_stage(due_date=_d(5)), _stage(due_date=_d(10))])


def test_ac6_inferred_priority_higher_than_previous_stage_is_lowered_to_previous():
    """AC6：AI 推斷的優先序比前一個階段高 → 調成和前一個階段一樣，回傳被調整的階段編號；使用者填的不調整。"""
    stages = [_stage("Low"), _stage("High"), _stage("High")]

    adjusted = manual_task_crud.adjust_inferred_priorities(stages, inferred_indexes={1})

    assert [s["priority"] for s in stages] == ["Low", "Low", "High"]
    assert adjusted == [{"index": 1, "from_priority": "High", "to_priority": "Low", "compared_index": 0}]


# ---------- 階段任務：一次建立（AC4）----------

# ---------- 階段任務：插入與刪除時調整階段編號（AC10、AC29）----------

async def _insert_chain(prefix, count):
    subtask_ids = [f"{prefix}-s{i}" for i in range(1, count + 1)]
    await manual_task_crud.database.db.manual_tasks.insert_many(
        [{"_id": f"{prefix}-p", "user_id": "alice", "title": "主任務", "is_parent": True, "subtask_ids": subtask_ids}]
        + [
            {"_id": f"{prefix}-s{i}", "user_id": "alice", "title": f"階段{i}", "parent_id": f"{prefix}-p",
             "status": "To Do", "priority": "Medium", "duration": 30}
            for i in range(1, count + 1)
        ]
    )


async def _insert_in_transaction(parent_id, subtask, position, convert=False):
    """insert_subtask 要在交易裡呼叫：條件不成立時，由交易撤銷已寫入的子任務。"""
    async def insert(session):
        await manual_task_crud.insert_subtask(parent_id, "alice", subtask, position, convert=convert, session=session)

    await manual_task_crud.database.run_transaction(insert)


async def _stage_titles(parent_id):
    return [s["title"] for s in await manual_task_crud.get_subtasks(parent_id, "alice")]


@pytest.mark.asyncio
async def test_ac10_inserting_shifts_later_stages_by_one():
    """AC10：在位置 2 插入 → 新的子任務成為階段 2，原本的階段 2、3 變成 3、4。"""
    await _insert_chain("ac10", 3)
    new = {"_id": "ac10-new", "user_id": "alice", "title": "插入的", "status": "To Do", "priority": "Medium", "duration": 30}
    await _insert_in_transaction("ac10-p", new, position=2)

    stages = await manual_task_crud.get_subtasks("ac10-p", "alice")
    assert [(s["title"], s["stage"]) for s in stages] == [("階段1", 1), ("插入的", 2), ("階段2", 3), ("階段3", 4)]
    assert stages[1]["parent_id"] == "ac10-p"
    # ADR 0001：階段編號是在主任務 subtask_ids 裡的位置，不存在子任務上
    assert (await manual_task_crud.database.db.manual_tasks.find_one({"_id": "ac10-p"}))["subtask_ids"][1] == "ac10-new"
    assert await manual_task_crud.database.db.manual_tasks.count_documents({"_id": {"$regex": "^ac10-"}, "stage": {"$exists": True}}) == 0


@pytest.mark.asyncio
async def test_ac29_deleting_a_stage_moves_later_stages_forward():
    """AC29：刪除階段 2 → 原本的階段 3 變成階段 2。"""
    await _insert_chain("ac29", 3)
    stage2 = await manual_task_crud.get_manual_task_by_id("ac29-s2", "alice")
    await manual_task_crud.delete_subtask(stage2)

    stages = await manual_task_crud.get_subtasks("ac29-p", "alice")
    assert [(s["title"], s["stage"]) for s in stages] == [("階段1", 1), ("階段3", 2)]


@pytest.mark.asyncio
async def test_ac28_deleting_parent_removes_all_its_subtasks_only():
    """AC28：刪除主任務 → 主任務和它的子任務都刪掉，別的任務不受影響。"""
    await _insert_chain("ac28", 2)
    await manual_task_crud.database.db.manual_tasks.insert_one({"_id": "ac28-other", "user_id": "alice", "title": "別的"})
    await manual_task_crud.delete_parent_with_subtasks("ac28-p", "alice")

    remaining = await manual_task_crud.database.db.manual_tasks.find({"_id": {"$regex": "^ac28-"}}).to_list(length=None)
    assert [d["_id"] for d in remaining] == ["ac28-other"]


@pytest.mark.asyncio
async def test_stage_transactions_delete_subtask_decides_by_parents_current_list():
    """stage-transactions 需求 3：清單有它且至少 2 個 → 只刪它；清單只有它 → 連主任務一起刪；已不在清單裡 → 只刪它的文件。"""
    await _insert_chain("dst2", 2)
    await _insert_chain("dst1", 1)
    await _insert_chain("dst0", 2)
    collection = manual_task_crud.database.db.manual_tasks
    await collection.update_one({"_id": "dst0-p"}, {"$pull": {"subtask_ids": "dst0-s1"}})

    for subtask_id in ("dst2-s1", "dst1-s1", "dst0-s1"):
        await manual_task_crud.delete_subtask(await _subtask_for_delete(subtask_id))

    assert await _visible_titles("dst2-p") == ["階段2"]
    assert await collection.count_documents({"_id": {"$regex": "^dst1-"}}) == 0
    assert await collection.find_one({"_id": "dst0-s1"}) is None
    assert await _visible_titles("dst0-p") == ["階段2"]


async def _subtask_for_delete(subtask_id):
    doc = await manual_task_crud.database.db.manual_tasks.find_one({"_id": subtask_id})
    return {"id": doc["_id"], "parent_id": doc["parent_id"], "user_id": doc["user_id"]}


def test_ac6_inferred_priority_lower_than_next_stage_is_raised_to_next():
    """AC6：AI 推斷的優先序比後一個階段（使用者填的）低 → 調成和後一個階段一樣，不讓建立失敗。"""
    stages = [_stage("Low"), _stage("High")]

    adjusted = manual_task_crud.adjust_inferred_priorities(stages, inferred_indexes={0})

    assert [s["priority"] for s in stages] == ["High", "High"]
    assert adjusted == [{"index": 0, "from_priority": "Low", "to_priority": "High", "compared_index": 1}]


def test_ac6_inferred_priority_is_kept_between_previous_and_next_stage():
    """AC6 / AC10：插在中間的階段，推斷值要落在前後兩個階段之間（前 ≥ 自己 ≥ 後）。"""
    too_low = [_stage("High"), _stage("Low"), _stage("Medium")]
    too_high = [_stage("Medium"), _stage("High"), _stage("Low")]

    assert manual_task_crud.adjust_inferred_priorities(too_low, inferred_indexes={1}) == [
        {"index": 1, "from_priority": "Low", "to_priority": "Medium", "compared_index": 2},
    ]
    assert manual_task_crud.adjust_inferred_priorities(too_high, inferred_indexes={1}) == [
        {"index": 1, "from_priority": "High", "to_priority": "Medium", "compared_index": 0},
    ]
    assert [s["priority"] for s in too_low] == ["High", "Medium", "Medium"]
    assert [s["priority"] for s in too_high] == ["Medium", "Medium", "Low"]


def test_issue32_ac2_lowered_stage_is_compared_with_previous_stage_even_if_it_was_adjusted():
    """issue-32 AC2：被調低時比較的是前一個階段；前一個階段也是 AI 推斷、先被調整過時，比的是它調整後的值。"""
    stages = [_stage("Medium"), _stage("High"), _stage("High")]

    adjusted = manual_task_crud.adjust_inferred_priorities(stages, inferred_indexes={1, 2})

    assert adjusted == [
        {"index": 1, "from_priority": "High", "to_priority": "Medium", "compared_index": 0},
        {"index": 2, "from_priority": "High", "to_priority": "Medium", "compared_index": 1},
    ]


def test_issue32_ac2_raised_stage_is_compared_with_highest_later_user_filled_stage_first_on_tie():
    """issue-32 AC2 / 需求 4：被調高時比較的是後面「不是 AI 推斷」的階段裡最高的那個；同樣高取最前面，AI 推斷的階段不算。"""
    stages = [_stage("Low"), _stage("High"), _stage("Medium"), _stage("High"), _stage("High")]

    adjusted = manual_task_crud.adjust_inferred_priorities(stages, inferred_indexes={0, 1})

    assert adjusted == [{"index": 0, "from_priority": "Low", "to_priority": "High", "compared_index": 3}]


def test_issue32_ac2_inserted_stage_is_compared_with_all_existing_later_stages():
    """issue-32 AC2 / 需求 4：新增單一階段時，後面的既有階段都算在比較範圍，取最高、同樣高取最前面。"""
    stages = [_stage("High"), _stage("Low"), _stage("Medium"), _stage("Medium"), _stage("Low")]

    adjusted = manual_task_crud.adjust_inferred_priorities(stages, inferred_indexes={1})

    assert adjusted == [{"index": 1, "from_priority": "Low", "to_priority": "Medium", "compared_index": 2}]


# ---------- 階段任務：插入、刪除、轉換的原子性（AC39，ADR 0001）----------

async def _visible_titles(parent_id):
    return [s["title"] for s in await manual_task_crud.get_subtasks(parent_id, "alice")]


def _new_subtask(task_id):
    return {"_id": task_id, "user_id": "alice", "title": "新的", "status": "To Do", "priority": "Medium", "duration": 30}


@pytest.mark.asyncio
async def test_ac39_insert_into_full_parent_is_rejected_and_leaves_no_trace():
    """AC39：主任務在寫入當下已經有 10 個子任務（例如另一個請求先放進去）→ 400，數量不超過 10，也不留下新的子任務。"""
    await _insert_chain("ac39a", 10)
    with pytest.raises(InvalidRequestError):
        await _insert_in_transaction("ac39a-p", _new_subtask("ac39a-new"), position=11)

    assert len(await _visible_titles("ac39a-p")) == 10
    assert await manual_task_crud.database.db.manual_tasks.find_one({"_id": "ac39a-new"}) is None


@pytest.mark.asyncio
async def test_ac39_insert_position_beyond_current_count_is_rejected():
    """AC39：插入位置在寫入當下已經不存在（例如另一個請求刪掉了階段）→ 400，不產生空號。"""
    await _insert_chain("ac39b", 2)
    with pytest.raises(InvalidRequestError):
        await _insert_in_transaction("ac39b-p", _new_subtask("ac39b-new"), position=4)

    assert await _visible_titles("ac39b-p") == ["階段1", "階段2"]


@pytest.mark.asyncio
async def test_ac39_converting_task_that_changed_meanwhile_is_rejected_and_unchanged():
    """AC39：一般任務在轉換當下已經完成（另一個請求改的）→ 400，任務維持一般任務，不留下子任務。"""
    collection = manual_task_crud.database.db.manual_tasks
    await collection.insert_one({"_id": "ac39d-t", "user_id": "alice", "title": "一般", "status": "Done", "priority": "Low"})
    with pytest.raises(InvalidRequestError):
        await _insert_in_transaction("ac39d-t", _new_subtask("ac39d-new"), position=1, convert=True)

    stored = await collection.find_one({"_id": "ac39d-t"})
    assert stored.get("is_parent") is None and stored["priority"] == "Low"
    assert await collection.find_one({"_id": "ac39d-new"}) is None


@pytest.mark.asyncio
async def test_ac39_conversion_sets_parent_fields_and_first_subtask_in_one_update():
    """AC39 / AC12：轉換成主任務時，is_parent、清空的欄位和第一個子任務在同一次更新完成。"""
    collection = manual_task_crud.database.db.manual_tasks
    await collection.insert_one({
        "_id": "ac39e-t", "user_id": "alice", "title": "一般", "status": "In Progress", "priority": "Low",
        "duration": 30, "inference_hint": "提醒",
    })
    await _insert_in_transaction("ac39e-t", _new_subtask("ac39e-new"), position=1, convert=True)

    stored = await collection.find_one({"_id": "ac39e-t"})
    assert stored["is_parent"] is True and stored["subtask_ids"] == ["ac39e-new"]
    assert all(field not in stored for field in ("priority", "duration", "inference_hint", "status"))


@pytest.mark.asyncio
async def test_ac39_subtask_not_in_parent_order_is_hidden_everywhere():
    """AC39：不在主任務 subtask_ids 裡的子任務（寫入失敗留下的、主任務已不存在的）不出現在列表、排程清單和查詢。"""
    import crud.schedulable_items as schedulable_items

    await _insert_chain("ac39g", 1)
    collection = manual_task_crud.database.db.manual_tasks
    await collection.insert_many([
        {**_new_subtask("ac39g-stray"), "parent_id": "ac39g-p"},
        {**_new_subtask("ac39g-orphan"), "parent_id": "ac39g-gone"},
    ])
    listed = {t["id"] for t in await manual_task_crud.get_manual_tasks_by_user_id("alice")}
    schedulable = {t["id"] for t in await schedulable_items.get_all_schedulable_items("alice")}

    assert "ac39g-s1" in listed
    assert not {"ac39g-stray", "ac39g-orphan"} & listed
    assert not {"manual:ac39g-stray", "manual:ac39g-orphan"} & schedulable
    assert (await manual_task_crud.get_manual_task_by_id("ac39g-p", "alice"))["progress"] == {"done": 0, "total": 1}
    with pytest.raises(NotFoundError):
        await manual_task_crud.get_manual_task_by_id("ac39g-stray", "alice")


# ---------- issue-36：刪殘留子任務文件只刪當初讀到的那一筆 ----------



# ---------- 刪除時發現新的事件編號（issue-241-delete-during-confirm）----------

from datetime import timedelta
from core.errors import EventIdChangedError


def _write_once_before_first_transaction_write(monkeypatch, hook):
    """交易讀完文件之後、第一次寫入之前，執行一次 hook（不帶 session 的寫入，模擬交易外的確認排程）。"""
    real_db = manual_task_crud.database.get_db()
    state = {"done": False}

    class Collection:
        def __getattr__(self, name):
            return getattr(real_db.manual_tasks, name)

        async def _before_write(self):
            if not state["done"]:
                state["done"] = True
                await hook()

        async def delete_one(self, *args, **kwargs):
            await self._before_write()
            return await real_db.manual_tasks.delete_one(*args, **kwargs)

        async def update_one(self, *args, **kwargs):
            await self._before_write()
            return await real_db.manual_tasks.update_one(*args, **kwargs)

    class Db:
        manual_tasks = Collection()

        def __getattr__(self, name):
            return getattr(real_db, name)

    monkeypatch.setattr(manual_task_crud.database, "get_db", lambda: Db())


async def _write_back_event(task_id):
    start = datetime(2030, 1, 1, 9, 0, tzinfo=timezone.utc)
    assert await manual_task_crud.set_calendar_event_id(task_id, "alice", "new-event", start, start + timedelta(hours=1))


@pytest.mark.asyncio
async def test_issue241_ac10_delete_subtask_reruns_and_conflicts_when_event_written_inside_transaction(monkeypatch):
    """issue-241-delete-during-confirm AC10：交易讀完子任務後、第一次寫入前，交易外寫回事件編號 → 交易重跑、丟 409，資料庫不變。"""
    await _insert_chain("i241a", 2)
    subtask = await manual_task_crud.get_manual_task_by_id("i241a-s1", "alice")
    _write_once_before_first_transaction_write(monkeypatch, lambda: _write_back_event("i241a-s1"))

    with pytest.raises(EventIdChangedError):
        await manual_task_crud.delete_subtask(subtask)

    monkeypatch.undo()
    collection = manual_task_crud.database.db.manual_tasks
    assert (await collection.find_one({"_id": "i241a-s1"}))["calendar_event_id"] == "new-event"
    assert (await collection.find_one({"_id": "i241a-p"}))["subtask_ids"] == ["i241a-s1", "i241a-s2"]
    assert await collection.count_documents({"_id": {"$regex": "^i241a-"}}) == 3


@pytest.mark.asyncio
async def test_issue241_ac10_delete_parent_reruns_and_conflicts_when_event_written_inside_transaction(monkeypatch):
    """issue-241-delete-during-confirm AC10：交易讀完子任務後、第一次寫入前，交易外替清單裡的子任務寫回事件編號 → 丟 409，主任務與子任務都還在。"""
    await _insert_chain("i241b", 2)
    _write_once_before_first_transaction_write(monkeypatch, lambda: _write_back_event("i241b-s2"))

    with pytest.raises(EventIdChangedError):
        await manual_task_crud.delete_parent_with_subtasks("i241b-p", "alice")

    monkeypatch.undo()
    collection = manual_task_crud.database.db.manual_tasks
    assert await collection.count_documents({"_id": {"$regex": "^i241b-"}}) == 3
    assert (await collection.find_one({"_id": "i241b-s2"}))["calendar_event_id"] == "new-event"


@pytest.mark.asyncio
async def test_issue241_ac11_delete_plain_task_with_unknown_event_conflicts_and_missing_task_is_404():
    """issue-241-delete-during-confirm AC11：事件編號不是空的、也不是已刪掉的那個 → 409、任務還在；任務不存在 → 404；已刪掉的編號照刪。"""
    collection = manual_task_crud.database.db.manual_tasks
    await collection.insert_many([
        {"_id": "i241c", "user_id": "alice", "title": "有新事件", "calendar_event_id": "new-event"},
        {"_id": "i241d", "user_id": "alice", "title": "事件已刪", "calendar_event_id": "old-event"},
    ])

    with pytest.raises(EventIdChangedError):
        await manual_task_crud.delete_manual_task_by_id("i241c", "alice", ["old-event"])
    assert await collection.find_one({"_id": "i241c"}) is not None
    with pytest.raises(NotFoundError):
        await manual_task_crud.delete_manual_task_by_id("i241-missing", "alice", [])

    await manual_task_crud.delete_manual_task_by_id("i241d", "alice", ["old-event"])
    assert await collection.find_one({"_id": "i241d"}) is None
