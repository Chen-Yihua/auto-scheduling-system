import logging
from collections.abc import Collection
from datetime import datetime, timezone
from pymongo.asynchronous.client_session import AsyncClientSession
from core import database
from core.datetimes import to_utc_datetime
from schemas.manual_task import MAX_SUBTASKS, ManualTaskOut, StatusEnum
from core.errors import EventIdChangedError, InvalidRequestError, NotFoundError
from pymongo.errors import BulkWriteError, DuplicateKeyError, PyMongoError

logger = logging.getLogger(__name__)

PRIORITY_RANK = {"Low": 0, "Medium": 1, "High": 2}
PRIORITY_LABEL = {"Low": "低", "Medium": "中", "High": "高"}
TASK_NOT_FOUND_DETAIL = "Task not found"
# 主任務只當容器，這些欄位由子任務決定（檢查使用者輸入用，輸入沒有 completed_at）
PARENT_ONLY_FROM_SUBTASKS = ("priority", "duration", "inference_hint", "status")
# 主任務在資料庫裡不能有的欄位；寫入時用
PARENT_FORBIDDEN_FIELDS = (*PARENT_ONLY_FROM_SUBTASKS, "completed_at")
PARENT_FIELDS_REJECTED = "主任務不能設定優先序、時長、給 AI 的提醒或狀態，這些由子任務決定"


# 資料庫用 _id 存任務 id，對外（API、其他模組）一律叫 id
def _to_task(doc: dict) -> dict:
    doc["id"] = doc.pop("_id")
    return doc


def parent_status_and_progress(subtasks: list[dict]) -> tuple[str, dict]:
    done = sum(1 for s in subtasks if s.get("status") == StatusEnum.done)
    if subtasks and done == len(subtasks):
        status = StatusEnum.done
    elif done or any(s.get("status") == StatusEnum.in_progress for s in subtasks):
        status = StatusEnum.in_progress
    else:
        status = StatusEnum.todo
    return status.value, {"done": done, "total": len(subtasks)}


def _with_parent_fields(parent: dict, subtasks: list[dict]) -> dict:
    """主任務的狀態與進度不存資料庫，讀取時才算，避免和子任務不一致。"""
    parent["status"], parent["progress"] = parent_status_and_progress(subtasks)
    # 明確給 None：ManualTaskOut 的 duration 預設 60，主任務不能套用
    parent["priority"] = None
    parent["duration"] = None
    return parent


def _ordered_subtasks(parent: dict, candidates: dict[str, dict]) -> list[dict]:
    """
    依主任務 subtask_ids 的順序取出子任務，階段編號是在陣列裡的位置（ADR 0001）。
    不在陣列裡的子任務（寫入一半失敗留下的）不算。
    """
    ordered = []
    for subtask_id in parent.get("subtask_ids") or []:
        subtask = candidates.get(subtask_id)
        if subtask is None or subtask.get("parent_id") != parent["id"]:
            continue
        subtask["stage"] = len(ordered) + 1
        ordered.append(subtask)
    return ordered


def _with_parents_computed(tasks: list[dict]) -> list[dict]:
    """主任務算出狀態與進度、子任務算出階段編號；不在任何主任務順序裡的子任務不回傳。"""
    by_id = {task["id"]: task for task in tasks}
    listed_subtask_ids = set()
    for task in tasks:
        if task.get("is_parent"):
            subtasks = _ordered_subtasks(task, by_id)
            listed_subtask_ids.update(s["id"] for s in subtasks)
            _with_parent_fields(task, subtasks)
    return [t for t in tasks if not t.get("parent_id") or t["id"] in listed_subtask_ids]


def _rank(priority) -> int:
    return PRIORITY_RANK.get(priority, PRIORITY_RANK["Medium"])


def validate_stage_due_dates(parent_due_date: datetime | None, stages: list[dict]) -> None:
    """
    stages 依階段順序排列。有填截止日時：子任務不能晚於主任務，後面的階段不能早於前面的階段。
    沒填截止日的階段不參與比對。
    """
    parent_due = to_utc_datetime(parent_due_date)
    latest_due = None
    latest_due_stage = 0
    for number, stage in enumerate(stages, start=1):
        due = to_utc_datetime(stage.get("due_date"))
        if due is None:
            continue
        if parent_due is not None and due > parent_due:
            raise InvalidRequestError(f"階段 {number} 的截止日不能晚於主任務的截止日")
        if latest_due is not None and due < latest_due:
            raise InvalidRequestError(f"階段 {number} 的截止日不能早於階段 {latest_due_stage} 的截止日")
        latest_due, latest_due_stage = due, number


def validate_stage_priorities(stages: list[dict]) -> None:
    for number in range(2, len(stages) + 1):
        current, previous = stages[number - 1]["priority"], stages[number - 2]["priority"]
        if _rank(current) > _rank(previous):
            raise InvalidRequestError(
                f"階段 {number} 的優先序（{PRIORITY_LABEL.get(current, current)}）"
                f"不能高於階段 {number - 1}（{PRIORITY_LABEL.get(previous, previous)}），優先序為高 > 中 > 低"
            )


def validate_stage_chain(parent_due_date: datetime | None, stages: list[dict]) -> None:
    """新增、修改子任務和主任務截止日、排程頁拖拉、排程精靈都用這個檢查階段之間的限制。"""
    validate_stage_priorities(stages)
    validate_stage_due_dates(parent_due_date, stages)


def adjust_inferred_priorities(stages: list[dict], inferred_indexes: set[int]) -> list[dict]:
    """
    AI 推斷的優先序要落在前後兩個階段之間：比前一個階段高就調成前一個，比後面不是推斷的最高值低就調成那個值。
    不是推斷的不動，彼此衝突時交給 validate_stage_priorities。依序處理，前一個被調整時後面的會比對調整後的值。

    回傳每個被調整的階段一筆：index、from_priority（推斷的值）、to_priority、compared_index（比較的階段）。
    """
    adjusted = []
    for index in sorted(inferred_indexes):
        original = stages[index]["priority"]
        # 後面推斷的階段之後只會被調到不高於這個階段，所以下限只看不是推斷的
        later_fixed = [i for i in range(index + 1, len(stages)) if i not in inferred_indexes]
        # max 遇到同樣高時取第一個，就是最前面的階段
        floor_index = max(later_fixed, key=lambda i: _rank(stages[i]["priority"])) if later_fixed else None
        compared_index = None
        if index > 0 and _rank(original) > _rank(stages[index - 1]["priority"]):
            compared_index = index - 1
        elif floor_index is not None and _rank(original) < _rank(stages[floor_index]["priority"]):
            compared_index = floor_index
        if compared_index is None:
            continue
        stages[index]["priority"] = stages[compared_index]["priority"]
        adjusted.append({
            "index": index, "from_priority": original,
            "to_priority": stages[index]["priority"], "compared_index": compared_index,
        })
    return adjusted


def stages_after(stages: list[dict], task_id: str) -> list[dict]:
    """依階段順序排列的 stages 裡，task_id 後面的階段；task_id 不在清單裡時回空清單。"""
    index = next((i for i, s in enumerate(stages) if s["id"] == task_id), None)
    return [] if index is None else stages[index + 1:]


def completed_at_after_status_change(previous_status, previous_completed_at, new_status, now: datetime):
    """本來就是 Done 要保留原值，否則每次編輯已完成的任務都會把它算成這週完成。"""
    if new_status != StatusEnum.done:
        return None
    if previous_status == StatusEnum.done:
        return previous_completed_at
    return now


async def get_manual_task_by_idempotency_key(
    user_id: str, idempotency_key: str, session: AsyncClientSession | None = None,
) -> dict | None:
    doc = await database.get_db().manual_tasks.find_one(
        {"user_id": user_id, "idempotency_key": idempotency_key}, session=session,
    )
    if not doc:
        return None
    task = _to_task(doc)
    if task.get("is_parent"):
        _with_parent_fields(task, await get_subtasks(task["id"], user_id, session))
    return task


def _is_duplicate_key_error(error: PyMongoError) -> bool:
    # insert_many 遇到重複的 key 丟的是 BulkWriteError，不是 DuplicateKeyError
    if isinstance(error, DuplicateKeyError):
        return True
    if isinstance(error, BulkWriteError):
        return any(e.get("code") == 11000 for e in error.details.get("writeErrors", []))
    return False


async def get_subtasks(parent_id: str, user_id: str, session: AsyncClientSession | None = None) -> list[dict]:
    """依主任務 subtask_ids 排序的子任務，附上階段編號。"""
    parent = await database.get_db().manual_tasks.find_one({"_id": parent_id, "user_id": user_id}, session=session)
    if not parent:
        return []
    docs = await database.get_db().manual_tasks.find(
        {"user_id": user_id, "_id": {"$in": parent.get("subtask_ids") or []}}, session=session,
    ).to_list(length=None)
    return _ordered_subtasks(_to_task(parent), {doc["_id"]: _to_task(doc) for doc in docs})


async def create_manual_task_with_subtasks(parent: dict, subtasks: list[dict], idempotency_key: str | None = None) -> dict:
    """
    用一個交易寫入主任務和子任務（文件用 _id）。回傳主任務，subtasks 欄位放依階段排序的子任務。
    任何一筆寫入失敗，全部不寫入（ADR 0008）。
    """
    parent = {**parent, "subtask_ids": [doc["_id"] for doc in subtasks]}
    if idempotency_key:
        parent["idempotency_key"] = idempotency_key
    docs = [*subtasks, parent]

    async def write(session: AsyncClientSession) -> None:
        await database.get_db().manual_tasks.insert_many(docs, session=session)

    try:
        await database.run_transaction(write)
    except PyMongoError as e:
        # 同一個 key 的請求同時送達，另一個已經建立成功；交易已經撤銷，回傳那一筆
        existing = (
            await get_manual_task_by_idempotency_key(parent["user_id"], idempotency_key)
            if idempotency_key and _is_duplicate_key_error(e) else None
        )
        if existing is None:
            raise
        return {**existing, "subtasks": await get_subtasks(existing["id"], existing["user_id"])}

    created_subtasks = [{**_to_task(dict(doc)), "stage": stage} for stage, doc in enumerate(subtasks, start=1)]
    created_parent = _with_parent_fields(_to_task(dict(parent)), created_subtasks)
    created_parent.pop("idempotency_key", None)
    return {**created_parent, "subtasks": created_subtasks}


async def insert_subtask(
    parent_id: str, user_id: str, subtask: dict, position: int,
    convert: bool = False, session: AsyncClientSession | None = None,
) -> None:
    """
    在 position（從 1 開始）插入子任務（文件用 _id）。convert=True 時同時把一般任務轉成主任務。

    要在交易裡呼叫（session 是那個交易的）：子任務寫入後，更新主任務失敗或條件不成立時，由交易撤銷子任務。
    更新主任務的 filter 帶著數量上限、插入位置、可以轉換的條件，呼叫端用交易內讀到的資料檢查之外多一層保護；
    條件不成立丟 400。帶 Idempotency-Key 的子任務撞到唯一索引時丟 DuplicateKeyError。
    主任務的 stage_version 加 1，讓同時改同一條階段的交易互相衝突（ADR 0008）。
    """
    doc = {**subtask, "user_id": user_id, "parent_id": parent_id}
    doc.pop("stage", None)
    await database.get_db().manual_tasks.insert_one(doc, session=session)

    now = datetime.now(timezone.utc)
    if convert:
        condition = {
            "is_parent": {"$ne": True},
            "parent_id": None,
            "status": {"$ne": StatusEnum.done.value},
            "calendar_event_id": None,
        }
        update = {
            "$set": {"is_parent": True, "subtask_ids": [doc["_id"]], "inferred_fields": [], "updated": now},
            "$inc": {"stage_version": 1},
            # 主任務的優先序、時長、狀態與 AI 推斷結果都交給子任務
            "$unset": {
                "priority": "", "duration": "", "inference_reason": "", "inference_hint": "",
                "status": "", "completed_at": "",
            },
        }
        rejected = "這個任務的狀態已經改變（已完成、已排入行事曆或已拆成階段），請重新整理後再試"
    else:
        # 用 $and：position 是 MAX_SUBTASKS + 1 時兩個條件是同一個欄位，寫成 dict 的 key 會互相蓋掉
        array_conditions: list[dict] = [{f"subtask_ids.{MAX_SUBTASKS - 1}": {"$exists": False}}]
        if position > 1:
            array_conditions.append({f"subtask_ids.{position - 2}": {"$exists": True}})
        condition = {"is_parent": True, "$and": array_conditions}
        update = {
            "$push": {"subtask_ids": {"$each": [doc["_id"]], "$position": position - 1}},
            "$set": {"updated": now},
            "$inc": {"stage_version": 1},
        }
        rejected = f"子任務已達 {MAX_SUBTASKS} 個上限，或插入位置已經不存在，請重新整理後再試"

    result = await database.get_db().manual_tasks.update_one(
        {"_id": parent_id, "user_id": user_id, **condition}, update, session=session,
    )
    if result.matched_count == 0:
        raise InvalidRequestError(rejected)


async def delete_manual_task_document(task_id: str, user_id: str, session: AsyncClientSession | None = None) -> bool:
    """只刪這一份文件，不動主任務的 subtask_ids；回傳有沒有刪到。"""
    result = await database.get_db().manual_tasks.delete_one({"_id": task_id, "user_id": user_id}, session=session)
    return result.deleted_count > 0


def _check_event_unchanged(doc: dict | None, deleted_event_ids: Collection[str]) -> None:
    """文件的事件編號不是空的、也不是這次已從 Google 刪掉的，表示刪事件之後被寫入了新的事件，丟 409。"""
    event_id = doc.get("calendar_event_id") if doc else None
    if event_id and event_id not in deleted_event_ids:
        raise EventIdChangedError()


async def delete_subtask(subtask: dict, deleted_event_ids: Collection[str] = ()) -> None:
    """
    用一個交易刪掉子任務；它是主任務唯一的子任務時，連主任務與所有子任務文件一起刪。

    參數：
    - subtask：要刪的子任務，至少要有 id、parent_id、user_id。
    - deleted_event_ids：這次已經從 Google 刪掉的事件 id。

    交易內讀到子任務的事件編號不是空的、也不在 deleted_event_ids 時，丟 EventIdChangedError（409），什麼都不寫入。
    交易內讀主任務的 subtask_ids，依讀到的狀態決定（同時有別的請求改同一個主任務時，交易會重跑，重新判斷）：
    1. 清單有它、而且至少 2 個 → 移出清單、刪它的文件。
    2. 清單只有它 → 刪主任務與所有子任務文件。
    3. 主任務不在、或它不在清單裡 → 刪它的文件。
    任何一次寫入失敗，全部不寫入。
    """
    parent_id, user_id, subtask_id = subtask["parent_id"], subtask["user_id"], subtask["id"]

    async def delete(session: AsyncClientSession) -> None:
        collection = database.get_db().manual_tasks
        current = await collection.find_one({"_id": subtask_id, "user_id": user_id}, {"calendar_event_id": 1}, session=session)
        _check_event_unchanged(current, deleted_event_ids)
        parent = await collection.find_one({"_id": parent_id, "user_id": user_id}, {"subtask_ids": 1}, session=session)
        listed = (parent.get("subtask_ids") or []) if parent else []
        if subtask_id in listed and len(listed) >= 2:
            await collection.update_one(
                {"_id": parent_id, "user_id": user_id},
                {"$pull": {"subtask_ids": subtask_id}, "$set": {"updated": datetime.now(timezone.utc)}, "$inc": {"stage_version": 1}},
                session=session,
            )
            await collection.delete_one({"_id": subtask_id, "user_id": user_id}, session=session)
        elif subtask_id in listed:
            await collection.delete_one({"_id": parent_id, "user_id": user_id}, session=session)
            await collection.delete_many({"user_id": user_id, "parent_id": parent_id}, session=session)
        else:
            await collection.delete_one({"_id": subtask_id, "user_id": user_id}, session=session)

    await database.run_transaction(delete)


async def delete_parent_with_subtasks(parent_id: str, user_id: str, deleted_event_ids: Collection[str] = ()) -> None:
    """
    用一個交易刪掉主任務，以及 parent_id 是這個主任務的所有子任務文件；任何一次寫入失敗，全部不寫入。

    參數：
    - parent_id：要刪的主任務 id。
    - user_id：任務擁有者，只刪這個使用者的文件。
    - deleted_event_ids：這次已經從 Google 刪掉的事件 id。

    交易內讀主任務 subtask_ids 裡的子任務，事件編號不是空的、也不在 deleted_event_ids 時丟 EventIdChangedError（409），
    什麼都不寫入。不在 subtask_ids 裡的文件不檢查（舊的殘留文件可能記著已刪的事件編號，檢查會讓主任務永遠刪不掉）。
    """
    async def delete(session: AsyncClientSession) -> None:
        collection = database.get_db().manual_tasks
        parent = await collection.find_one({"_id": parent_id, "user_id": user_id}, {"subtask_ids": 1}, session=session)
        listed = (parent.get("subtask_ids") or []) if parent else []
        if listed:
            cursor = collection.find(
                {"_id": {"$in": listed}, "user_id": user_id}, {"calendar_event_id": 1}, session=session,
            )
            async for doc in cursor:
                _check_event_unchanged(doc, deleted_event_ids)
        await collection.delete_one({"_id": parent_id, "user_id": user_id}, session=session)
        await collection.delete_many({"user_id": user_id, "parent_id": parent_id}, session=session)

    await database.run_transaction(delete)


async def create_manual_task(task: ManualTaskOut, idempotency_key: str | None = None) -> dict:
    doc = task.model_dump()
    doc["_id"] = doc.pop("id")
    if idempotency_key:
        doc["idempotency_key"] = idempotency_key
    try:
        await database.get_db().manual_tasks.insert_one(doc)
    except DuplicateKeyError:
        # 同一個 key 的請求同時送達，另一個已經建立成功，回傳那一筆
        existing = await get_manual_task_by_idempotency_key(task.user_id, idempotency_key) if idempotency_key else None
        if existing is None:
            raise
        return existing
    return {
        "id": doc["_id"],
        "user_id": doc.get("user_id"),
        "title": doc.get("title"),
        "description": doc.get("description"),
        "due_date": doc.get("due_date"),
        "created": doc.get("created"),
        "updated": doc.get("updated"),
        "status": doc.get("status"),
        "priority": doc.get("priority"),
        "duration": doc.get("duration"),
        "inferred_fields": doc.get("inferred_fields", []),
        "inference_reason": doc.get("inference_reason"),
        "inference_hint": doc.get("inference_hint"),
        "sort_order": doc.get("sort_order"),
        "calendar_event_id": doc.get("calendar_event_id"),
        "completed_at": doc.get("completed_at"),
    }

async def get_manual_task_by_id(task_id: str, user_id: str, session: AsyncClientSession | None = None):
    task = await database.get_db().manual_tasks.find_one({"_id": task_id, "user_id": user_id}, session=session)
    if not task:
        raise NotFoundError(TASK_NOT_FOUND_DETAIL)
    task = _to_task(task)
    return await _with_stage_fields(task, session)


async def _with_stage_fields(task: dict, session: AsyncClientSession | None = None) -> dict:
    """主任務算出狀態與進度；子任務算出階段編號，不在主任務順序裡的子任務當作不存在。"""
    if task.get("is_parent"):
        _with_parent_fields(task, await get_subtasks(task["id"], task["user_id"], session))
    elif task.get("parent_id"):
        stage = next((s["stage"] for s in await get_subtasks(task["parent_id"], task["user_id"], session) if s["id"] == task["id"]), None)
        if stage is None:
            raise NotFoundError(TASK_NOT_FOUND_DETAIL)
        task["stage"] = stage
    return task

async def get_manual_tasks_by_user_id(user_id: str, session: AsyncClientSession | None = None):
    tasks = await database.get_db().manual_tasks.find({"user_id": user_id}, session=session).to_list()
    return _with_parents_computed([_to_task(task) for task in tasks])

async def write_manual_task_order(user_id: str, items: list[dict], session: AsyncClientSession | None = None) -> None:
    """
    寫回拖拉排序後的 priority 和 sort_order。sort_order 由呼叫端依跨來源的完整清單指定。

    呼叫端要先確認每個 id 都屬於這個使用者，並用 validate_reordered_stages 檢查過。
    不用 update_manual_task_by_id：順序沒變（modified_count 為 0）在這裡是正常情況，不該丟 400。
    """
    now = datetime.now(timezone.utc)
    for item in items:
        fields = {"sort_order": item["sort_order"], "updated": now}
        if item["priority"] is not None:  # 沒送 priority 的只寫順序
            fields["priority"] = item["priority"]
        await database.get_db().manual_tasks.update_one(
            {"_id": item["task_id"], "user_id": user_id}, {"$set": fields}, session=session,
        )


def validate_reordered_stages(own_tasks: dict[str, dict], items: list[dict]) -> None:
    """套用拖拉後的優先序再檢查每個受影響的主任務；items 的 id 都要在 own_tasks 裡。"""
    # 沒送 priority 的項目用資料庫裡的值
    new_priority = {item["task_id"]: item["priority"] for item in items if item["priority"] is not None}
    task_ids = [item["task_id"] for item in items]
    if any(own_tasks[task_id].get("is_parent") for task_id in task_ids):
        raise InvalidRequestError("主任務沒有優先序，不能排序")

    affected_parents = {own_tasks[task_id]["parent_id"] for task_id in task_ids if own_tasks[task_id].get("parent_id")}
    for parent_id in affected_parents:
        stages = sorted(
            (t for t in own_tasks.values() if t.get("parent_id") == parent_id),
            key=lambda t: t.get("stage") or 0,
        )
        validate_stage_priorities([{**t, "priority": new_priority.get(t["id"], t.get("priority"))} for t in stages])


async def validate_task_change(task: dict, changes: dict, session: AsyncClientSession | None = None) -> None:
    """
    修改主任務或子任務前檢查階段之間的限制；一般任務不檢查。
    task 是目前的內容，changes 是要寫入的欄位。在交易裡呼叫時帶交易的 session，檢查用的是交易內讀到的資料。
    """
    if task.get("is_parent"):
        if "due_date" in changes:
            validate_stage_due_dates(changes["due_date"], await get_subtasks(task["id"], task["user_id"], session))
        return
    if not task.get("parent_id"):
        return
    parent = await get_manual_task_by_id(task["parent_id"], task["user_id"], session)
    stages = [
        {**s, **changes} if s["id"] == task["id"] else s
        for s in await get_subtasks(task["parent_id"], task["user_id"], session)
    ]
    validate_stage_chain(parent.get("due_date"), stages)


async def set_calendar_event_id(
    task_id: str, user_id: str, calendar_event_id: str, scheduled_start: datetime, scheduled_end: datetime,
) -> bool:
    """
    確認排程建立行事曆事件後呼叫，事件編號與時段在同一次更新寫入。calendar_event_id 不開放透過一般更新 API 寫入，
    否則 client 可以假裝任務已排入行事曆。
    只在任務還沒有事件編號、也還沒完成時寫入，條件放在同一次寫入的 filter；
    沒寫入（已有編號、已完成、不存在或不屬於 user_id）回傳 False。
    """
    result = await database.get_db().manual_tasks.update_one(
        {"_id": task_id, "user_id": user_id, "calendar_event_id": None, "status": {"$ne": StatusEnum.done.value}},
        {"$set": {
            "calendar_event_id": calendar_event_id,
            "scheduled_start": scheduled_start,
            "scheduled_end": scheduled_end,
            "updated": datetime.now(timezone.utc),
        }},
    )
    return result.matched_count == 1

async def clear_calendar_event_id(
    task_id: str, user_id: str, calendar_event_id: str, session: AsyncClientSession | None = None,
) -> bool:
    """
    任務的 Google 日曆事件編號還是 calendar_event_id 時，把編號和排程時段一起清成 None；條件寫在同一次寫入的 filter 裡。
    編號已被換掉、任務不存在或不屬於 user_id 時什麼都不改，回傳 False。
    """
    result = await database.get_db().manual_tasks.update_one(
        {"_id": task_id, "user_id": user_id, "calendar_event_id": calendar_event_id},
        {"$set": {
            "calendar_event_id": None, "scheduled_start": None, "scheduled_end": None,
            "updated": datetime.now(timezone.utc),
        }},
        session=session,
    )
    return result.matched_count == 1


async def bump_stage_version(task: dict, session: AsyncClientSession | None = None) -> None:
    """
    task 是主任務或子任務時，把它所屬主任務的 stage_version 加 1；一般任務什麼都不做。

    這個內部欄位只用來讓同時改同一條階段的交易寫到同一份文件而衝突，由驅動程式重跑後提交的那個（ADR 0008）。
    """
    parent_id = task["id"] if task.get("is_parent") else task.get("parent_id")
    if parent_id:
        await database.get_db().manual_tasks.update_one(
            {"_id": parent_id, "user_id": task["user_id"]}, {"$inc": {"stage_version": 1}}, session=session,
        )


async def update_stage_task(task: dict, data: dict, session: AsyncClientSession | None = None):
    """在交易裡修改一個任務（內容見 update_manual_task_by_id）；主任務或子任務同時把主任務的 stage_version 加 1。"""
    updated = await update_manual_task_by_id(task["id"], data, session=session)
    await bump_stage_version(task, session)
    return updated


async def update_manual_task_by_id(task_id: str, data: dict, session: AsyncClientSession | None = None):
    """
    只寫入 data 裡的欄位。呼叫端只傳這次操作改到的欄位，不傳整筆讀到的任務：
    讀取後別的請求可能改了其他欄位（例如清掉 calendar_event_id），寫回舊值會蓋掉。

    data 含主任務不能有的欄位（PARENT_FORBIDDEN_FIELDS）時，只在寫入當下不是主任務才寫入，
    條件放在同一次 update_one 的 filter，不依賴呼叫端先檢查：
    讀取後任務可能被同時進行的「新增階段」轉成主任務。
    擋下時整筆都不寫，丟 InvalidRequestError（400）；任務不存在丟 NotFoundError（404）。
    """
    logger.debug("Updating manual task %s with data=%s", task_id, data)
    # id 對應 _id，不能更新；進度、階段編號是讀取時算的；
    # 階段關係只由插入、刪除子任務的流程改，這裡寫回讀到的舊值會蓋掉同時進行的插入或刪除
    computed = {"id", "progress", "stage", "subtask_ids", "parent_id", "is_parent"}
    fields = {key: value for key, value in data.items() if key not in computed}
    query: dict = {"_id": task_id}
    if any(field in fields for field in PARENT_FORBIDDEN_FIELDS):
        query["is_parent"] = {"$ne": True}
    result = await database.get_db().manual_tasks.update_one(query, {"$set": fields}, session=session)
    if result.matched_count == 0:
        existing = await database.get_db().manual_tasks.find_one({"_id": task_id}, {"_id": 1}, session=session)
        if existing is None:
            raise NotFoundError(TASK_NOT_FOUND_DETAIL)
        raise InvalidRequestError(PARENT_FIELDS_REJECTED)
    if result.modified_count == 0:
        raise InvalidRequestError("No valid fields to update")
    doc = await database.get_db().manual_tasks.find_one({"_id": task_id}, session=session)
    if doc is None:
        raise NotFoundError(TASK_NOT_FOUND_DETAIL)
    task = _to_task(doc)
    if task.get("is_parent") or task.get("parent_id"):
        return await _with_stage_fields(task, session)
    return task

async def delete_manual_task_by_id(task_id: str, user_id: str, deleted_event_ids: Collection[str] = ()) -> None:
    """
    刪掉一個任務的文件（一般任務用）。

    參數：
    - task_id：要刪的任務 id。
    - user_id：任務擁有者；不是這個使用者的任務刪不到。
    - deleted_event_ids：這次已經從 Google 刪掉的事件 id。

    只在事件編號是空的、或在 deleted_event_ids 裡時才刪（條件寫在同一次 delete_one 的 filter）。
    沒有刪到時再讀一次挑原因：任務不存在丟 NotFoundError（404），還在丟 EventIdChangedError（409）。
    """
    result = await database.get_db().manual_tasks.delete_one({
        "_id": task_id, "user_id": user_id,
        "calendar_event_id": {"$in": [None, "", *deleted_event_ids]},
    })
    if result.deleted_count == 0:
        await get_manual_task_by_id(task_id, user_id)  # 不存在會 404
        raise EventIdChangedError()
