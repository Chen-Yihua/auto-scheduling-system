"""
把手動任務和外部平台項目統一成可排程項目。

id 加上來源前綴（例如 "github:42"）：不同平台的 id 可能重複，前綴也用來決定要寫回哪個 collection。
"""
from collections import Counter
from datetime import datetime, timezone
from dataclasses import dataclass
from enum import Enum
from pymongo.asynchronous.client_session import AsyncClientSession
from core import database
from core.errors import InvalidRequestError, NotFoundError
from crud.manual_task import (
    TASK_NOT_FOUND_DETAIL,
    bump_stage_version,
    clear_calendar_event_id,
    completed_at_after_status_change,
    get_manual_task_by_id,
    get_manual_tasks_by_user_id,
    set_calendar_event_id,
    update_manual_task_by_id,
    update_stage_task,
    validate_reordered_stages,
    validate_task_change,
    write_manual_task_order,
)
from platforms import PLATFORMS
from schemas.manual_task import StatusEnum

SOURCE_MANUAL = "manual"
INVALID_TASK_ID_DETAIL = "任務 id 格式錯誤"

# 項目上的通知（notice 欄位）的情況代碼；通知文字由前端依代碼組出
NOTICE_RELEASED = "released"  # 使用者修改、取消完成，任務改回未排程
NOTICE_STAGES_RELEASED = "stages_released"  # 後面的階段改回未排程，這個項目自己沒有改回
NOTICE_DUE_CHANGED_RELEASED = "due_changed_released"
NOTICE_DUE_CHANGED_FAILED = "due_changed_failed"
NOTICE_PLATFORM_DONE_REMOVED = "platform_done_removed"
NOTICE_PLATFORM_DONE_FAILED = "platform_done_failed"
NOTICE_PLATFORM_DELETED_FAILED = "platform_deleted_failed"


class EventIdWrite(Enum):
    """確認排程寫回事件編號的結果。"""
    WRITTEN = "written"
    ALREADY_SCHEDULED = "already_scheduled"
    TASK_MISSING = "task_missing"


@dataclass(frozen=True)
class TaskDone:
    """確認排程寫回時任務已經完成。帶出讀到的事件編號與排程開始時間，給呼叫端判斷要不要清掉已有的事件。"""
    calendar_event_id: str | None
    scheduled_start: datetime | None


def make_composite_id(source: str, item_id) -> str:
    return f"{source}:{item_id}"


def parse_composite_id(composite_id: str) -> tuple[str, str]:
    source, _, item_id = composite_id.partition(":")
    return source, item_id


def _external_id(platform, raw_id: str):
    try:
        return platform.id_type(raw_id)
    except ValueError:
        raise InvalidRequestError(INVALID_TASK_ID_DETAIL)


def _external_platform(source: str):
    """不認得的來源前綴（包括沒有冒號）是組合 id 格式錯誤。"""
    platform = PLATFORMS.get(source)
    if platform is None:
        raise InvalidRequestError(INVALID_TASK_ID_DETAIL)
    return platform


async def _find_own_external(source: str, raw_id: str, user_id: str, session: AsyncClientSession | None = None) -> dict:
    """外部項目不存在或不屬於自己時和手動任務一樣回 404，不透露資料是否存在。"""
    platform = _external_platform(source)
    doc = await platform.collection.find_one({"id": _external_id(platform, raw_id), "user_id": user_id}, session=session)
    if doc is None:
        raise NotFoundError(TASK_NOT_FOUND_DETAIL)
    return doc


async def _update_external(
    source: str, raw_id: str, user_id: str, fields: dict, session: AsyncClientSession | None = None,
) -> None:
    """
    更新外部平台項目的排程欄位；不認得的來源、項目不存在都忽略。
    """
    platform = PLATFORMS.get(source)
    if platform is None:
        return
    await platform.collection.update_one(
        {"id": _external_id(platform, raw_id), "user_id": user_id},
        {"$set": fields},
        session=session,
    )


def _normalize_external(source: str, doc: dict) -> dict:
    platform = PLATFORMS[source]
    platform_done = platform.is_done(doc)
    # 平台回報完成或使用者手動標記完成，任一成立即視為完成
    done = bool(doc.get("done")) or platform_done
    completed_at = None
    if done:
        # 平台的關閉時間比使用者事後補標記的時間準
        completed_at = (platform.completed_at(doc) if platform_done else None) or doc.get("completed_at")
    return {
        "id": make_composite_id(source, doc["id"]),
        "source": source,
        "title": doc.get("platform_title") or "",
        "status": "Done" if done else "To Do",
        # 使用者設定的值優先，沒設才用平台的值（ADR 0006）
        "priority": doc.get("priority") or doc.get("platform_priority"),
        "platform_priority": doc.get("platform_priority"),
        "duration": doc.get("duration"),
        "due_date": doc.get("due_date") or doc.get("platform_due_date"),
        "platform_due_date": doc.get("platform_due_date"),
        "sort_order": doc.get("sort_order"),
        "calendar_event_id": doc.get("calendar_event_id"),
        "scheduled_start": doc.get("scheduled_start"),
        "scheduled_end": doc.get("scheduled_end"),
        "url": doc.get("platform_url"),
        "completed_at": completed_at,
    }


async def get_all_schedulable_items(user_id: str) -> list[dict]:
    """取得使用者所有可排程項目（手動任務和外部平台項目）。"""
    manual_tasks = await get_manual_tasks_by_user_id(user_id)
    titles = {t["id"]: t.get("title") for t in manual_tasks}
    stage_counts = Counter(t["parent_id"] for t in manual_tasks if t.get("parent_id"))
    items = []
    for t in manual_tasks:
        item = {
            **t, "source": SOURCE_MANUAL, "id": make_composite_id(SOURCE_MANUAL, t["id"]), "url": None,
            "platform_priority": None, "platform_due_date": None,
        }
        if t.get("parent_id"):
            item["parent_id"] = make_composite_id(SOURCE_MANUAL, t["parent_id"])
            item["parent_title"] = titles.get(t["parent_id"])
            item["stage_count"] = stage_counts[t["parent_id"]]
        items.append(item)

    for source, platform in PLATFORMS.items():
        docs = await platform.collection.find({"user_id": user_id}).to_list(length=None)
        items.extend(_normalize_external(source, doc) for doc in docs)

    return items


async def reorder_schedulable_items(user_id: str, items: list[dict]):
    """
    處理使用者拖拉任務後的排序結果，將排序資訊寫入對應的項目。
    items 是拖拉排序後的完整順序，可混合不同來源；priority 沒送的項目只寫順序，不動優先度。
    sort_order 用整份清單的索引，不分來源各自編號，否則同一欄內交錯的順序會被打散。

    檢查與所有項目的寫入在同一個交易裡：任何一項不合法（400）或寫入失敗時整批都不寫；
    同時有別的拖拉排序時，後提交的交易重跑，結果是它送出的完整順序（ADR 0008）。
    """
    manual_items = []
    external_items = []
    for index, item in enumerate(items):
        source, raw_id = parse_composite_id(item["task_id"])
        if source == SOURCE_MANUAL:
            manual_items.append({"task_id": raw_id, "priority": item.get("priority"), "sort_order": index, "composite_id": item["task_id"]})
        else:
            platform = _external_platform(source)
            external_items.append({
                "platform": platform, "id": _external_id(platform, raw_id), "priority": item.get("priority"),
                "sort_order": index, "composite_id": item["task_id"],
            })

    async def reorder(session: AsyncClientSession) -> None:
        own_manual_tasks = (
            {task["id"]: task for task in await get_manual_tasks_by_user_id(user_id, session)} if manual_items else {}
        )
        unknown = {item["composite_id"] for item in manual_items if item["task_id"] not in own_manual_tasks}
        for item in external_items:
            if await item["platform"].collection.find_one({"id": item["id"], "user_id": user_id}, session=session) is None:
                unknown.add(item["composite_id"])
        if unknown:
            # 列出使用者送出的組合 id，外部和手動同一個訊息，不透露資料是否存在
            unknown_ids = [item["task_id"] for item in items if item["task_id"] in unknown]
            raise InvalidRequestError(f"包含不屬於你的任務 id: {unknown_ids}")

        validate_reordered_stages(own_manual_tasks, manual_items)

        for item in external_items:
            # 沒送 priority 的只寫順序：寫入 None 會把使用者沒設的優先度變成「使用者設了空值」，之後不再跟著平台
            fields = {"sort_order": item["sort_order"]}
            if item["priority"] is not None:
                fields["priority"] = item["priority"]
            await item["platform"].collection.update_one(
                {"id": item["id"], "user_id": user_id}, {"$set": fields}, session=session,
            )
        await write_manual_task_order(user_id, manual_items, session)
        # 每個受影響的主任務都加 1：同時拖拉同一條階段的交易才會互相衝突
        affected_parents = {own_manual_tasks[item["task_id"]]["parent_id"] for item in manual_items if own_manual_tasks[item["task_id"]].get("parent_id")}
        for parent_id in affected_parents:
            await bump_stage_version({"id": parent_id, "is_parent": True, "user_id": user_id}, session)

    await database.run_transaction(reorder)


async def check_scheduling_fields(task: dict, data: dict, session: AsyncClientSession | None = None) -> None:
    """手動任務改排程欄位前的檢查：主任務沒有時長、階段之間的截止日限制。"""
    if task.get("is_parent") and "duration" in data:
        raise InvalidRequestError("主任務沒有時長，請修改子任務")
    await validate_task_change(task, data, session)


async def update_scheduling_fields(user_id: str, composite_id: str, data: dict, session: AsyncClientSession | None = None):
    """
    設定單一項目的排程欄位（due_date、duration）。data 是空的時只檢查 id（格式錯 400、不存在 404），不寫入。
    手動任務在交易裡讀取與寫入；呼叫端已經在交易裡時帶 session。
    """
    source, raw_id = parse_composite_id(composite_id)
    if source == SOURCE_MANUAL:
        async def update(tx_session: AsyncClientSession) -> None:
            task = await get_manual_task_by_id(raw_id, user_id, tx_session)
            if not data:
                return
            await check_scheduling_fields(task, data, tx_session)
            await update_stage_task(task, {**data, "updated": datetime.now(timezone.utc)}, tx_session)

        if session is not None:
            await update(session)
        else:
            await database.run_transaction(update)
        return

    await _find_own_external(source, raw_id, user_id, session)
    if data:
        await _update_external(source, raw_id, user_id, data, session)


async def set_done(user_id: str, composite_id: str, done: bool, session: AsyncClientSession | None = None):
    """
    手動標記完成或取消完成。外部平台項目存在獨立的 done 欄位，
    不影響平台本身的狀態，也不會被下次同步覆蓋。
    手動任務在交易裡讀取與寫入；呼叫端已經在交易裡時帶 session。
    """
    source, raw_id = parse_composite_id(composite_id)
    if source == SOURCE_MANUAL:
        async def mark(tx_session: AsyncClientSession) -> None:
            task = await get_manual_task_by_id(raw_id, user_id, tx_session)
            if task.get("is_parent"):
                raise InvalidRequestError("主任務的狀態依子任務自動計算，不能手動標記完成")
            now = datetime.now(timezone.utc)
            status = "Done" if done else "To Do"
            completed_at = completed_at_after_status_change(task.get("status"), task.get("completed_at"), status, now)
            await update_stage_task(task, {"status": status, "completed_at": completed_at, "updated": now}, tx_session)

        if session is not None:
            await mark(session)
        else:
            await database.run_transaction(mark)
        return

    doc = await _find_own_external(source, raw_id, user_id, session)
    completed_at = None
    if done:
        completed_at = doc.get("completed_at") if doc.get("done") else datetime.now(timezone.utc)
    await _update_external(source, raw_id, user_id, {"done": done, "completed_at": completed_at}, session)


async def get_external_item(user_id: str, composite_id: str) -> dict:
    """外部項目目前的內容（格式同 get_all_schedulable_items）。來源不認得是 400；不存在或不屬於自己是 404，訊息同手動任務。"""
    source, raw_id = parse_composite_id(composite_id)
    return _normalize_external(source, await _find_own_external(source, raw_id, user_id))


async def get_external_item_with_platform_done(
    user_id: str, composite_id: str, session: AsyncClientSession | None = None,
) -> tuple[dict, bool]:
    """外部項目目前的內容（同 get_external_item），以及平台是否回報完成（和使用者標記的完成分開）。"""
    source, raw_id = parse_composite_id(composite_id)
    doc = await _find_own_external(source, raw_id, user_id, session)
    return _normalize_external(source, doc), bool(PLATFORMS[source].is_done(doc))


async def get_external_calendar_event_id(user_id: str, composite_id: str) -> str | None:
    """外部項目目前的 Google 日曆事件編號。錯誤同 get_external_item。"""
    return (await get_external_item(user_id, composite_id))["calendar_event_id"]


async def clear_calendar_event_id_for_composite(
    user_id: str, composite_id: str, calendar_event_id: str, session: AsyncClientSession | None = None,
) -> bool:
    """
    項目的 Google 日曆事件編號還是 calendar_event_id 時，把編號和排程時段一起清成 None，條件寫在同一次寫入的 filter 裡。
    編號已被換掉、項目不存在或不屬於自己時什麼都不改，回傳 False。
    """
    source, raw_id = parse_composite_id(composite_id)
    if source == SOURCE_MANUAL:
        return await clear_calendar_event_id(raw_id, user_id, calendar_event_id, session)
    platform = _external_platform(source)
    result = await platform.collection.update_one(
        {"id": _external_id(platform, raw_id), "user_id": user_id, "calendar_event_id": calendar_event_id},
        {"$set": {"calendar_event_id": None, "scheduled_start": None, "scheduled_end": None}},
        session=session,
    )
    return result.matched_count == 1


async def set_calendar_event_id_for_composite(
    user_id: str, composite_id: str, calendar_event_id: str, scheduled_start: datetime, scheduled_end: datetime,
) -> EventIdWrite | TaskDone:
    """
    把確認排程後的 Google Calendar 事件 id 與時段寫回對應的項目，只在項目還沒有事件編號、也還沒完成時寫入。
    沒寫入時再讀一次項目挑原因：不存在（或不屬於 user_id）、已完成（TaskDone）、已有事件編號，照這個順序。
    這次讀取只用來挑原因，寫不寫入由寫入條件決定。
    不丟找不到的錯：呼叫端要在 Google 上刪掉剛建立的事件，否則會留下沒記錄的事件。
    """
    source, raw_id = parse_composite_id(composite_id)
    if source == SOURCE_MANUAL:
        if await set_calendar_event_id(raw_id, user_id, calendar_event_id, scheduled_start, scheduled_end):
            return EventIdWrite.WRITTEN
        try:
            task = await get_manual_task_by_id(raw_id, user_id)
        except NotFoundError:
            return EventIdWrite.TASK_MISSING
        if task.get("status") == StatusEnum.done:
            return TaskDone(task.get("calendar_event_id"), task.get("scheduled_start"))
        return EventIdWrite.ALREADY_SCHEDULED

    platform = _external_platform(source)
    query = {"id": _external_id(platform, raw_id), "user_id": user_id}
    result = await platform.collection.update_one(
        {**query, "calendar_event_id": None, "done": {"$ne": True}, **platform.not_done_filter()},
        {"$set": {"calendar_event_id": calendar_event_id, "scheduled_start": scheduled_start, "scheduled_end": scheduled_end}},
    )
    if result.matched_count == 1:
        return EventIdWrite.WRITTEN
    doc = await platform.collection.find_one(query)
    if doc is None:
        return EventIdWrite.TASK_MISSING
    if doc.get("done") or platform.is_done(doc):
        return TaskDone(doc.get("calendar_event_id"), doc.get("scheduled_start"))
    return EventIdWrite.ALREADY_SCHEDULED


def make_notice(kind: str, with_released_stages: bool = False, now: datetime | None = None) -> dict:
    """項目上的通知。時間截到毫秒：MongoDB 只存到毫秒，關閉通知時要拿讀出來的時間比對。"""
    now = now or datetime.now(timezone.utc)
    return {
        "kind": kind,
        "with_released_stages": with_released_stages,
        "created_at": now.replace(microsecond=now.microsecond // 1000 * 1000),
    }


async def set_notice_for_composite(
    user_id: str, composite_id: str, kind: str, with_released_stages: bool = False,
    session: AsyncClientSession | None = None,
) -> None:
    """在項目上記一筆通知，取代原本的；項目不存在或不屬於自己時什麼都不改。"""
    source, raw_id = parse_composite_id(composite_id)
    notice = make_notice(kind, with_released_stages)
    if source == SOURCE_MANUAL:
        await database.get_db().manual_tasks.update_one(
            {"_id": raw_id, "user_id": user_id}, {"$set": {"notice": notice}}, session=session,
        )
        return
    await _update_external(source, raw_id, user_id, {"notice": notice}, session)


async def list_notices(user_id: str) -> list[dict]:
    """使用者所有有通知的項目（手動任務與各平台），新的在前面。"""
    notices = []
    docs = await database.get_db().manual_tasks.find({"user_id": user_id, "notice": {"$ne": None}}).to_list(length=None)
    for doc in docs:
        notices.append((SOURCE_MANUAL, doc["_id"], doc.get("title") or "", doc["notice"]))
    for source, platform in PLATFORMS.items():
        docs = await platform.collection.find({"user_id": user_id, "notice": {"$ne": None}}).to_list(length=None)
        for doc in docs:
            notices.append((source, doc["id"], doc.get("platform_title") or "", doc["notice"]))
    result = [
        {
            "item_id": make_composite_id(source, item_id),
            "title": title,
            "kind": notice["kind"],
            "with_released_stages": bool(notice.get("with_released_stages")),
            "created_at": notice["created_at"],
        }
        for source, item_id, title, notice in notices
    ]
    return sorted(result, key=lambda n: n["created_at"], reverse=True)


async def dismiss_notice(user_id: str, composite_id: str, created_at: datetime) -> None:
    """
    清掉項目上的通知，只在通知的時間和 created_at 相同時才清：
    使用者看到通知之後同步又記了新的，新的不能被一起清掉。
    項目不存在、不屬於自己、時間不同都什麼都不改；來源前綴或 id 格式錯誤是 400。
    """
    source, raw_id = parse_composite_id(composite_id)
    if source == SOURCE_MANUAL:
        await database.get_db().manual_tasks.update_one(
            {"_id": raw_id, "user_id": user_id, "notice.created_at": created_at}, {"$unset": {"notice": ""}},
        )
        return
    platform = _external_platform(source)
    await platform.collection.update_one(
        {"id": _external_id(platform, raw_id), "user_id": user_id, "notice.created_at": created_at},
        {"$unset": {"notice": ""}},
    )
