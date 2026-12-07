import logging
from datetime import datetime, timezone
from core import database
from core.datetimes import to_utc_datetime
from schemas.manual_task import MAX_SUBTASKS, ManualTaskOut, StatusEnum
from core.errors import InvalidRequestError, NotFoundError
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


def completed_at_after_status_change(previous_status, previous_completed_at, new_status, now: datetime):
    """本來就是 Done 要保留原值，否則每次編輯已完成的任務都會把它算成這週完成。"""
    if new_status != StatusEnum.done:
        return None
    if previous_status == StatusEnum.done:
        return previous_completed_at
    return now


async def get_manual_task_by_idempotency_key(user_id: str, idempotency_key: str) -> dict | None:
    doc = await database.get_db().manual_tasks.find_one({"user_id": user_id, "idempotency_key": idempotency_key})
    if not doc:
        return None
    task = _to_task(doc)
    if task.get("is_parent"):
        _with_parent_fields(task, await get_subtasks(task["id"], user_id))
    return task


def _is_duplicate_key_error(error: PyMongoError) -> bool:
    # insert_many 遇到重複的 key 丟的是 BulkWriteError，不是 DuplicateKeyError
    if isinstance(error, DuplicateKeyError):
        return True
    if isinstance(error, BulkWriteError):
        return any(e.get("code") == 11000 for e in error.details.get("writeErrors", []))
    return False


async def get_subtasks(parent_id: str, user_id: str) -> list[dict]:
    """依主任務 subtask_ids 排序的子任務，附上階段編號。"""
    parent = await database.get_db().manual_tasks.find_one({"_id": parent_id, "user_id": user_id})
    if not parent:
        return []
    docs = await database.get_db().manual_tasks.find(
        {"user_id": user_id, "_id": {"$in": parent.get("subtask_ids") or []}}
    ).to_list(length=None)
    return _ordered_subtasks(_to_task(parent), {doc["_id"]: _to_task(doc) for doc in docs})


async def create_manual_task_with_subtasks(parent: dict, subtasks: list[dict], idempotency_key: str | None = None) -> dict:
    """
    一次寫入主任務和子任務（文件用 _id）。回傳主任務，subtasks 欄位放依階段排序的子任務。

    測試用的 mongomock 不支援交易，所以寫入失敗時刪掉這次已寫入的文件，不留下只有一半的主任務。
    """
    parent = {**parent, "subtask_ids": [doc["_id"] for doc in subtasks]}
    if idempotency_key:
        parent["idempotency_key"] = idempotency_key
    # 主任務放最後：中途失敗時，已寫入的子任務不在任何主任務的順序裡，讀取時不會出現
    docs = [*subtasks, parent]
    try:
        await database.get_db().manual_tasks.insert_many(docs)
    except PyMongoError as e:
        await database.get_db().manual_tasks.delete_many({"_id": {"$in": [doc["_id"] for doc in docs]}})
        # 同一個 key 的請求同時送達，另一個已經建立成功，回傳那一筆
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
    idempotency_key: str | None = None, convert: bool = False,
) -> bool:
    """
    在 position（從 1 開始）插入子任務（文件用 _id）。convert=True 時同時把一般任務轉成主任務。

    先寫入子任務，再用一次主任務的更新放進 subtask_ids；數量上限、插入位置、可以轉換的條件都寫在
    那次更新的 filter 裡，同時送出的請求也不會超過上限或產生空號（ADR 0001）。條件不成立時刪掉剛寫入的
    子任務並丟 400。同一個 Idempotency-Key 已經用過時什麼都不改，回傳 False。
    """
    doc = {**subtask, "user_id": user_id, "parent_id": parent_id}
    doc.pop("stage", None)
    if idempotency_key:
        doc["idempotency_key"] = idempotency_key
    # 重複的 key 在第一步就被唯一索引擋下，不會動到主任務
    try:
        await database.get_db().manual_tasks.insert_one(doc)
    except DuplicateKeyError:
        if idempotency_key:
            return False
        raise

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
        }
        rejected = f"子任務已達 {MAX_SUBTASKS} 個上限，或插入位置已經不存在，請重新整理後再試"

    try:
        result = await database.get_db().manual_tasks.update_one({"_id": parent_id, "user_id": user_id, **condition}, update)
    except PyMongoError:
        await database.get_db().manual_tasks.delete_one({"_id": doc["_id"]})
        raise
    if result.matched_count == 0:
        await database.get_db().manual_tasks.delete_one({"_id": doc["_id"]})
        raise InvalidRequestError(rejected)
    return True


async def delete_subtask(subtask: dict) -> bool:
    """
    主任務還有其他子任務時，把這個子任務移出主任務的 subtask_ids，再刪掉它的文件。

    參數：
    - subtask：要刪的子任務，至少要有 id、parent_id、user_id。

    「清單裡有它、而且至少 2 個」寫在同一次更新的 filter 裡（ADR 0001），同時送出的刪除也不會刪到一個都不剩。
    條件不成立（它是唯一的子任務，或已經不在清單裡）時什麼都不改，回傳 False；成功回傳 True。
    移出清單後刪文件失敗時，只寫 warning log、當作成功（見 _delete_leftover_subtask_documents）。
    """
    result = await database.get_db().manual_tasks.update_one(
        {
            "_id": subtask["parent_id"], "user_id": subtask["user_id"],
            "subtask_ids": subtask["id"], "subtask_ids.1": {"$exists": True},
        },
        {"$pull": {"subtask_ids": subtask["id"]}, "$set": {"updated": datetime.now(timezone.utc)}},
    )
    if result.matched_count == 0:
        return False
    await delete_subtask_document(subtask)
    return True


async def delete_parent_if_only_subtask(subtask: dict) -> bool:
    """
    主任務的 subtask_ids 正好只有這個子任務時，刪掉主任務和它底下所有子任務的文件。

    參數：
    - subtask：要刪的子任務，至少要有 id、parent_id、user_id。

    「正好只有它」寫在刪除主任務的 filter 裡，用的是當下清單的內容，不是另外讀到的數量。
    條件不成立時什麼都不改，回傳 False；成功回傳 True。
    主任務文件刪掉後刪子任務文件失敗時，只寫 warning log、當作成功（見 _delete_leftover_subtask_documents）。
    """
    result = await database.get_db().manual_tasks.delete_one({
        "_id": subtask["parent_id"], "user_id": subtask["user_id"],
        "subtask_ids": subtask["id"], "subtask_ids.1": {"$exists": False},
    })
    if result.deleted_count == 0:
        return False
    await _delete_leftover_subtask_documents(
        {"user_id": subtask["user_id"], "parent_id": subtask["parent_id"]}, subtask["parent_id"],
    )
    return True


async def is_subtask_listed(subtask: dict) -> bool:
    """
    主任務還在、而且它的 subtask_ids 還有這個子任務時回傳 True。

    參數：
    - subtask：要查的子任務，至少要有 id、parent_id、user_id。
    """
    parent = await database.get_db().manual_tasks.find_one(
        {"_id": subtask["parent_id"], "user_id": subtask["user_id"], "subtask_ids": subtask["id"]},
        {"_id": 1},
    )
    return parent is not None


async def _delete_leftover_subtask_documents(
    query: dict, parent_id: str, subtask_id: str | None = None,
) -> None:
    """
    子任務已經讀不到之後（已移出 subtask_ids 或主任務已刪），刪掉剩下的子任務文件。
    有 subtask_id 時只刪 query 對到的那一筆，否則依 query 刪全部。

    不用 MongoDB 交易、也不把第一次寫入改回去（issue-110）：子任務已經讀不到，
    所以這裡的資料庫錯誤只寫 warning log、當作刪除成功；其他例外照舊往外丟。
    """
    collection = database.get_db().manual_tasks
    try:
        if subtask_id is None:
            await collection.delete_many(query)
        else:
            await collection.delete_one(query)
    except PyMongoError:
        detail = f"parent_id={parent_id}" + (f" subtask_id={subtask_id}" if subtask_id else "")
        logger.warning("刪除任務時刪子任務文件失敗，可能留下子任務文件 %s", detail, exc_info=True)


async def delete_subtask_document(subtask: dict) -> None:
    """
    只刪子任務本身的文件，不動主任務的 subtask_ids；給已經不在清單裡的子任務用。

    參數：
    - subtask：要刪的子任務，至少要有 id、parent_id、user_id。

    子任務已經不在清單裡，讀取時看不到它；刪文件失敗時只寫 warning log、當作成功。
    """
    await _delete_leftover_subtask_documents(
        {"_id": subtask["id"], "user_id": subtask["user_id"]}, subtask["parent_id"], subtask["id"],
    )


async def delete_stale_subtask_document(subtask: dict) -> bool:
    """
    刪掉帶著 Idempotency-Key 的殘留子任務文件（不在主任務 subtask_ids 裡）；回傳有沒有刪到。

    參數：
    - subtask：當初讀到的文件，至少要有 id、user_id、idempotency_key、created。

    每筆子任務文件的 _id 都是新的 uuid，所以文件被同一個 key 的另一筆新文件換掉時，用舊的 _id 刪不到新的；idempotency_key 與 created 是額外的確認。
    """
    result = await database.get_db().manual_tasks.delete_one({
        "_id": subtask["id"], "user_id": subtask["user_id"],
        "idempotency_key": subtask["idempotency_key"], "created": subtask["created"],
    })
    return result.deleted_count > 0


async def delete_parent_with_subtasks(parent_id: str, user_id: str) -> None:
    """
    刪掉主任務，以及 parent_id 是這個主任務的所有子任務文件。

    參數：
    - parent_id：要刪的主任務 id。
    - user_id：任務擁有者，只刪這個使用者的文件。

    主任務文件刪掉後刪子任務文件失敗時，只寫 warning log、當作成功（見 _delete_leftover_subtask_documents）。
    """
    await database.get_db().manual_tasks.delete_one({"_id": parent_id, "user_id": user_id})
    await _delete_leftover_subtask_documents({"user_id": user_id, "parent_id": parent_id}, parent_id)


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

async def get_manual_task_by_id(task_id: str, user_id: str):
    task = await database.get_db().manual_tasks.find_one({"_id": task_id, "user_id": user_id})
    if not task:
        raise NotFoundError(TASK_NOT_FOUND_DETAIL)
    task = _to_task(task)
    return await _with_stage_fields(task)


async def _with_stage_fields(task: dict) -> dict:
    """主任務算出狀態與進度；子任務算出階段編號，不在主任務順序裡的子任務當作不存在。"""
    if task.get("is_parent"):
        _with_parent_fields(task, await get_subtasks(task["id"], task["user_id"]))
    elif task.get("parent_id"):
        stage = next((s["stage"] for s in await get_subtasks(task["parent_id"], task["user_id"]) if s["id"] == task["id"]), None)
        if stage is None:
            raise NotFoundError(TASK_NOT_FOUND_DETAIL)
        task["stage"] = stage
    return task

async def get_manual_tasks_by_user_id(user_id: str):
    tasks = await database.get_db().manual_tasks.find({"user_id": user_id}).to_list()
    return _with_parents_computed([_to_task(task) for task in tasks])

async def write_manual_task_order(user_id: str, items: list[dict]) -> None:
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
        await database.get_db().manual_tasks.update_one({"_id": item["task_id"], "user_id": user_id}, {"$set": fields})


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


async def validate_task_change(task: dict, changes: dict) -> None:
    """
    修改主任務或子任務前檢查階段之間的限制；一般任務不檢查。
    task 是目前的內容，changes 是要寫入的欄位。
    """
    if task.get("is_parent"):
        if "due_date" in changes:
            validate_stage_due_dates(changes["due_date"], await get_subtasks(task["id"], task["user_id"]))
        return
    if not task.get("parent_id"):
        return
    parent = await get_manual_task_by_id(task["parent_id"], task["user_id"])
    stages = [{**s, **changes} if s["id"] == task["id"] else s for s in await get_subtasks(task["parent_id"], task["user_id"])]
    validate_stage_chain(parent.get("due_date"), stages)


async def set_calendar_event_id(
    task_id: str, user_id: str, calendar_event_id: str, scheduled_start: datetime, scheduled_end: datetime,
) -> bool:
    """
    確認排程建立行事曆事件後呼叫，事件編號與時段在同一次更新寫入。calendar_event_id 不開放透過一般更新 API 寫入，
    否則 client 可以假裝任務已排入行事曆。
    只在任務還沒有事件編號時寫入，條件放在同一次寫入的 filter；沒寫入（已有編號、不存在或不屬於 user_id）回傳 False。
    """
    result = await database.get_db().manual_tasks.update_one(
        {"_id": task_id, "user_id": user_id, "calendar_event_id": None},
        {"$set": {
            "calendar_event_id": calendar_event_id,
            "scheduled_start": scheduled_start,
            "scheduled_end": scheduled_end,
            "updated": datetime.now(timezone.utc),
        }},
    )
    return result.matched_count == 1

async def clear_calendar_event_id(task_id: str, user_id: str, calendar_event_id: str) -> bool:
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
    )
    return result.matched_count == 1


async def update_manual_task_by_id(task_id: str, data: dict):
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
    result = await database.get_db().manual_tasks.update_one(query, {"$set": fields})
    if result.matched_count == 0:
        existing = await database.get_db().manual_tasks.find_one({"_id": task_id}, {"_id": 1})
        if existing is None:
            raise NotFoundError(TASK_NOT_FOUND_DETAIL)
        raise InvalidRequestError(PARENT_FIELDS_REJECTED)
    if result.modified_count == 0:
        raise InvalidRequestError("No valid fields to update")
    doc = await database.get_db().manual_tasks.find_one({"_id": task_id})
    if doc is None:
        raise NotFoundError(TASK_NOT_FOUND_DETAIL)
    task = _to_task(doc)
    if task.get("is_parent") or task.get("parent_id"):
        return await _with_stage_fields(task)
    return task

async def delete_manual_task_by_id(task_id: str, user_id: str) -> None:
    """
    刪掉一個任務的文件（一般任務用）。

    參數：
    - task_id：要刪的任務 id。
    - user_id：任務擁有者；不是這個使用者的任務刪不到。

    沒有刪到任何文件時丟 NotFoundError（404）。
    """
    result = await database.get_db().manual_tasks.delete_one({"_id": task_id, "user_id": user_id})
    if result.deleted_count == 0:
        raise NotFoundError(TASK_NOT_FOUND_DETAIL)
