import logging
from fastapi import APIRouter, Depends, Header, Request
from pymongo.asynchronous.client_session import AsyncClientSession
from pymongo.errors import DuplicateKeyError
from core import database
from crud import manual_task as manual_task_crud
from core.errors import ConflictError, InvalidRequestError
from services.google.calendar_service import delete_calendar_events
from services.scheduled_edit import apply_change
from services.stage_release import run_with_release
from crud.schedulable_items import NOTICE_STAGES_RELEASED, SOURCE_MANUAL, make_composite_id, set_notice_for_composite
from services.task_inference import infer_missing_subtask_fields, infer_missing_task_fields
from schemas.manual_task import (
    MAX_SUBTASKS,
    ManualTaskInput,
    ManualTaskOut,
    ManualTaskUpdate,
    ManualTaskUpdatedOut,
    ManualTaskWithSubtasksOut,
    StatusEnum,
    SubtaskAddedOut,
    SubtaskCreate,
    SubtaskInput,
)
from core.user_login import get_current_clerk_user
from datetime import datetime, timezone
from uuid import uuid4
from core.rate_limit import consume_hourly_quota, limiter

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/manual-tasks", tags=["manual-tasks"])

# 建立任務與新增階段共用的 Gemini 次數（每小時）
GEMINI_QUOTA_SCOPE = "gemini-task"
GEMINI_REQUESTS_PER_HOUR = 10
KEY_REUSED_MESSAGE = "這個 Idempotency-Key 已經用在其他請求"


def _adjustments_with_ids(adjustments: list[dict], stage_ids: list[str]) -> list[dict]:
    """把 adjust_inferred_priorities 回傳的階段位置換成子任務 id；stage_ids 依階段順序排列。"""
    return [
        {
            "subtask_id": stage_ids[a["index"]],
            "from_priority": a["from_priority"],
            "to_priority": a["to_priority"],
            "compared_subtask_id": stage_ids[a["compared_index"]],
        }
        for a in adjustments
    ]


def _subtask_doc(subtask: dict, user_id: str, now: datetime) -> dict:
    return {
        **subtask,
        "_id": str(uuid4()),
        "user_id": user_id,
        "created": now,
        "updated": now,
        "completed_at": now if subtask.get("status") == StatusEnum.done else None,
    }


def _consume_gemini_quota(user_id: str) -> None:
    """會呼叫 Gemini 的請求每個使用者每小時 10 次，建立任務與新增階段共用；在呼叫前計算，之後失敗也不退回。"""
    consume_hourly_quota(GEMINI_QUOTA_SCOPE, f"user:{user_id}", GEMINI_REQUESTS_PER_HOUR)


async def _fill_inferred_fields(
    parent_title: str, parent_description: str, subtasks: list[dict], user_id: str, only: set[int] | None = None,
) -> set[int]:
    """
    subtasks 是整條階段。缺 priority 或 duration 的階段一起問一次 LLM（算一次 Gemini 的次數），直接填回 subtasks；
    only 有值時只推斷這些位置。
    回傳 priority 是推斷出來的子任務索引，交給 adjust_inferred_priorities。
    """
    indexes = [i for i, s in enumerate(subtasks) if (only is None or i in only) and (s.get("priority") is None or s.get("duration") is None)]
    if not indexes:
        return set()
    _consume_gemini_quota(user_id)
    inferences = await infer_missing_subtask_fields(parent_title, parent_description, subtasks, indexes)
    inferred_priority = set()
    for index, inference in zip(indexes, inferences):
        subtask = subtasks[index]
        inferred_fields = []
        if subtask.get("priority") is None:
            subtask["priority"] = inference["priority"]
            inferred_fields.append("priority")
            inferred_priority.add(index)
        if subtask.get("duration") is None:
            subtask["duration"] = inference["duration"]
            inferred_fields.append("duration")
        subtask["inferred_fields"] = inferred_fields
        subtask["inference_reason"] = inference["reason"]
    return inferred_priority


async def _create_with_subtasks(task_input: ManualTaskInput, user_id: str, idempotency_key: str | None) -> dict:
    """先完成所有驗證與 AI 推斷，再一次寫入；任何一步失敗都不留下資料。"""
    if any(getattr(task_input, field) is not None for field in manual_task_crud.PARENT_ONLY_FROM_SUBTASKS):
        raise InvalidRequestError(manual_task_crud.PARENT_FIELDS_REJECTED)

    subtasks = [s.model_dump() for s in task_input.subtasks or []]
    # 截止日不需要 AI 結果就能檢查，先擋下，不浪費一次 LLM 呼叫
    manual_task_crud.validate_stage_due_dates(task_input.due_date, subtasks)
    inferred_priority = await _fill_inferred_fields(task_input.title, task_input.description, subtasks, user_id)
    adjusted = manual_task_crud.adjust_inferred_priorities(subtasks, inferred_priority)
    manual_task_crud.validate_stage_priorities(subtasks)

    now = datetime.now(timezone.utc)
    parent_id = str(uuid4())
    parent = {
        "_id": parent_id,
        "user_id": user_id,
        "title": task_input.title,
        "description": task_input.description,
        "due_date": task_input.due_date,
        "created": now,
        "updated": now,
        "is_parent": True,
        "inferred_fields": [],
    }
    subtask_docs = [{**_subtask_doc(s, user_id, now), "parent_id": parent_id} for s in subtasks]
    parent["priority_adjustments"] = _adjustments_with_ids(adjusted, [doc["_id"] for doc in subtask_docs])
    # 撞上同一個 key 時 crud 回傳的是先寫入的那筆，清單也是那筆存的，不能用這次算的蓋掉
    return _reject_stage_result(
        await manual_task_crud.create_manual_task_with_subtasks(parent, subtask_docs, idempotency_key)
    )


def _reject_stage_result(task: dict) -> dict:
    """用 key 找到的文件有 parent_id，代表這個 key 是新增階段用的，不是建立任務。"""
    if task.get("parent_id"):
        raise ConflictError(KEY_REUSED_MESSAGE, error_code="IDEMPOTENCY_KEY_REUSED")
    return task


async def _with_subtasks(task: dict, session: AsyncClientSession | None = None) -> dict:
    if not task.get("is_parent"):
        return task
    return {**task, "subtasks": await manual_task_crud.get_subtasks(task["id"], task["user_id"], session)}


# 沒填 priority/duration 時會呼叫 Gemini，限流避免 LLM 額度被燒光；帶子任務時一樣只算一次
@router.post("/", response_model=ManualTaskWithSubtasksOut, status_code=201)
@limiter.limit("20/minute")
async def create_manual_task(
    request: Request,
    taskInput: ManualTaskInput,
    clerk_user: dict = Depends(get_current_clerk_user),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=100),
):
    """
    建立任務。沒填 priority/duration 時用 LLM 從 title/description 推斷。
    帶 subtasks 時建立主任務和依序編號的子任務，回應附上子任務。
    帶相同 Idempotency-Key 的重送請求會回傳第一次建立的任務，不會重複建立。
    """
    if idempotency_key:
        existing = await manual_task_crud.get_manual_task_by_idempotency_key(clerk_user["sub"], idempotency_key)
        if existing:
            return await _with_subtasks(_reject_stage_result(existing))

    if taskInput.subtasks is not None:
        return await _create_with_subtasks(taskInput, clerk_user["sub"], idempotency_key)

    task_data = taskInput.model_dump(exclude={"subtasks"})
    inferred_fields = []
    inference_reason = None

    if taskInput.priority is None or taskInput.duration is None:
        _consume_gemini_quota(clerk_user["sub"])
        inference = await infer_missing_task_fields(
            taskInput.title, taskInput.description, taskInput.inference_hint
        )
        if taskInput.priority is None:
            task_data["priority"] = inference["priority"]
            inferred_fields.append("priority")
        if taskInput.duration is None:
            task_data["duration"] = inference["duration"]
            inferred_fields.append("duration")
        inference_reason = inference["reason"]

    now = datetime.now(timezone.utc)
    task = ManualTaskOut(
        **task_data,
        id=str(uuid4()),
        user_id=clerk_user["sub"],  # 不接受 client 指定
        created=now,
        updated=now,
        inferred_fields=inferred_fields,
        inference_reason=inference_reason,
        completed_at=now if taskInput.status == StatusEnum.done else None,
    )

    logger.debug("Creating manual task: %s (inferred_fields=%s)", task.title, inferred_fields)
    return _reject_stage_result(await manual_task_crud.create_manual_task(task, idempotency_key))


@router.post("/{task_id}/subtasks", response_model=SubtaskAddedOut, status_code=201)
@limiter.limit("20/minute")
async def add_subtask(
    request: Request,
    task_id: str,
    subtaskInput: SubtaskCreate,
    clerk_user: dict = Depends(get_current_clerk_user),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=100),
):
    """
    在主任務的 position 插入子任務（預設放最後），後面的階段編號加 1。
    對一般任務新增第 1 個子任務時，它會變成主任務。回應是主任務並附上所有子任務。
    帶相同 Idempotency-Key 的重送請求回傳第一次新增後的主任務，不會重複新增。
    """
    user_id = clerk_user["sub"]
    task = await manual_task_crud.get_manual_task_by_id(task_id, user_id)
    if idempotency_key:
        existing = await _subtask_result_for_key(task_id, user_id, idempotency_key)
        if existing:
            return existing
    stages = await _stages_to_add_to(task, user_id)
    position = _insert_position(subtaskInput.position, stages)

    new_subtask = SubtaskInput(**subtaskInput.model_dump(exclude={"position"})).model_dump()
    chain = [*stages[: position - 1], new_subtask, *stages[position - 1:]]
    manual_task_crud.validate_stage_due_dates(task.get("due_date"), chain)
    # Gemini 在交易之前呼叫：交易重跑時不會重複呼叫、多扣次數（ADR 0008）
    inferred_priority = await _fill_inferred_fields(task["title"], task.get("description") or "", chain, user_id, only={position - 1})
    # 優先序的限制也要在刪 Google 事件前先檢查；用複本，不改到之後交易裡要寫入的值
    precheck = [dict(stage) for stage in chain]
    manual_task_crud.adjust_inferred_priorities(precheck, {position - 1} if inferred_priority else set())
    manual_task_crud.validate_stage_priorities(precheck)

    new_stage_id: dict[str, str] = {}

    async def add(session: AsyncClientSession) -> dict:
        if idempotency_key:
            existing = await _subtask_result_for_key(task_id, user_id, idempotency_key, session, delete_residue=True)
            if existing:
                return existing
        # 重新讀任務與整條階段：交易外讀到之後，別的請求可能已經改過
        current = await manual_task_crud.get_manual_task_by_id(task_id, user_id, session)
        current_stages = await _stages_to_add_to(current, user_id, session)
        current_position = _insert_position(subtaskInput.position, current_stages)
        candidate = dict(new_subtask)
        current_chain = [*current_stages[: current_position - 1], candidate, *current_stages[current_position - 1:]]
        manual_task_crud.validate_stage_due_dates(current.get("due_date"), current_chain)
        adjusted = manual_task_crud.adjust_inferred_priorities(
            current_chain, {current_position - 1} if inferred_priority else set(),
        )
        manual_task_crud.validate_stage_priorities(current_chain)

        subtask_doc = _subtask_doc(candidate, user_id, datetime.now(timezone.utc))
        new_stage_id["value"] = subtask_doc["_id"]
        if idempotency_key:
            subtask_doc["idempotency_key"] = idempotency_key
        adjustments = _adjustments_with_ids(
            adjusted, [s.get("id") or subtask_doc["_id"] for s in current_chain],
        )
        subtask_doc["priority_adjustments"] = adjustments
        await manual_task_crud.insert_subtask(
            task_id, user_id, subtask_doc, current_position, convert=not current.get("is_parent"), session=session,
        )
        parent = await manual_task_crud.get_manual_task_by_id(task_id, user_id, session)
        # 主任務文件上存的是一次建立時的清單，這次的回應只帶這次新增的
        return {**await _with_subtasks(parent, session), "priority_adjustments": adjustments}

    def stages_after_insert_position(current_stages: list[dict]) -> list[dict]:
        return current_stages[_insert_position(subtaskInput.position, current_stages) - 1:]

    async def notice(with_released_stages: bool, session: AsyncClientSession) -> None:
        # 這次交易沒有新增階段（同一個 key 的請求已經完成）時沒有 value
        if with_released_stages and "value" in new_stage_id:
            await set_notice_for_composite(
                user_id, make_composite_id(SOURCE_MANUAL, new_stage_id["value"]), NOTICE_STAGES_RELEASED, False, session,
            )

    async def result_for_key() -> dict | None:
        return await _subtask_result_for_key(task_id, user_id, idempotency_key) if idempotency_key else None

    try:
        result, released = await run_with_release(
            user_id, task_id if task.get("is_parent") else None, stages_after_insert_position, add,
            release=new_subtask.get("status") != StatusEnum.done, stage_shift=1, already_done=result_for_key,
            notice=notice,
        )
        return {**result, "released_stages": released}
    except DuplicateKeyError:
        # 同一個 key 的另一個請求已經提交；這個交易已經撤銷，回傳它存的結果
        existing = await _subtask_result_for_key(task_id, user_id, idempotency_key) if idempotency_key else None
        if existing is None:
            raise
        return existing


async def _stages_to_add_to(task: dict, user_id: str, session: AsyncClientSession | None = None) -> list[dict]:
    """要新增階段的任務目前的階段；任務不能新增階段時丟 400。一般任務還沒有階段，回空清單。"""
    if task.get("parent_id"):
        raise InvalidRequestError("子任務不能再拆成子任務")
    if task.get("is_parent"):
        stages = await manual_task_crud.get_subtasks(task["id"], user_id, session)
        if len(stages) >= MAX_SUBTASKS:
            raise InvalidRequestError(f"一個主任務最多只能有 {MAX_SUBTASKS} 個子任務")
        return stages
    if task.get("status") == StatusEnum.done:
        raise InvalidRequestError("已完成的任務不能拆成階段")
    if task.get("calendar_event_id"):
        raise InvalidRequestError("已寫入行事曆的任務不能拆成階段")
    return []


def _insert_position(requested: int | None, stages: list[dict]) -> int:
    position = requested or len(stages) + 1
    if position > len(stages) + 1:
        raise InvalidRequestError(f"插入位置要在 1～{len(stages) + 1} 之間")
    return position


async def _subtask_result_for_key(
    task_id: str, user_id: str, idempotency_key: str, session: AsyncClientSession | None = None,
    delete_residue: bool = False,
) -> dict | None:
    """
    用 key 找第一次新增的結果；找不到、或找到的子任務文件不在主任務的 subtask_ids 裡時回 None，呼叫端照新請求處理。

    不在清單裡的文件是這個版本之前新增失敗留下的殘留文件（交易不會留下沒提交的文件）；
    delete_residue=True（在交易裡）時把它刪掉，和接著新增的子任務一起成功或一起不寫入。
    """
    existing = await manual_task_crud.get_manual_task_by_idempotency_key(user_id, idempotency_key, session)
    if existing is None:
        return None
    if existing.get("parent_id") != task_id:
        raise ConflictError(KEY_REUSED_MESSAGE, error_code="IDEMPOTENCY_KEY_REUSED")
    parent = await manual_task_crud.get_manual_task_by_id(task_id, user_id, session)
    result = await _with_subtasks(parent, session)
    if existing["id"] not in {s["id"] for s in result.get("subtasks", [])}:
        if delete_residue:
            await manual_task_crud.delete_manual_task_document(existing["id"], user_id, session)
        return None
    # 用這個階段存的清單，蓋掉主任務文件上一次建立時存的
    return {**result, "priority_adjustments": existing.get("priority_adjustments") or []}


@router.get("/me", response_model=list[ManualTaskOut])
async def get_user_tasks(
    clerk_user: dict = Depends(get_current_clerk_user)
):
    """取得目前登入者的所有任務（主任務和子任務各一筆）。沒有任務時回空陣列，不是 404。"""
    tasks = await manual_task_crud.get_manual_tasks_by_user_id(clerk_user["sub"])
    return tasks

@router.get("/{task_id}", response_model=ManualTaskOut)
async def get_manual_task(
    task_id: str,
    clerk_user: dict = Depends(get_current_clerk_user)
):
    """取得指定的任務，只能查自己的。"""
    return await manual_task_crud.get_manual_task_by_id(task_id, clerk_user["sub"])

@router.put("/{task_id}", response_model=ManualTaskUpdatedOut)
async def update_manual_task(
    task_id: str,
    taskInput: ManualTaskUpdate,
    clerk_user: dict = Depends(get_current_clerk_user)
):
    """
    更新指定的任務，只能改自己的。主任務只能改標題、描述、截止日；
    主任務和子任務的修改都要符合階段之間的優先序與截止日限制。
    一般任務與子任務的所需時長、優先序送 null 時，由 Gemini 重新推斷（計入每小時的 Gemini 次數），
    已排程的任務用推斷完的值判斷要不要改回未排程；主任務送 null 當成沒送。
    已排程的任務改了所需時長、截止日期、優先序、To Do 與 In Progress 之間的狀態，或從已完成改成未完成時，
    改回未排程（刪 Google 事件、清編號），階段的話後面已排程、還沒完成的階段一起改回未排程，
    回應的 released_stages 列出它們；改成完成而且時段還沒開始時移除事件；只改標題時更新事件的標題。
    規則與順序見 services/scheduled_edit.py、services/stage_release.py。
    """
    user_id = clerk_user["sub"]
    # exclude_unset：沒帶的欄位保留原值；帶了 null 的欄位（截止日期、提示文字）會清空
    changes = taskInput.model_dump(exclude_unset=True)
    task = await manual_task_crud.get_manual_task_by_id(task_id, user_id)
    to_infer = [f for f in ("priority", "duration") if f in changes and changes[f] is None]
    adjustments: list[dict] = []
    if task.get("is_parent"):
        # 主任務沒有所需時長與優先序：null 當成沒送；要在檢查與判斷改回未排程之前拿掉，否則會被當成改了
        for field in to_infer:
            changes.pop(field)
    elif to_infer:
        adjustments = await _infer_for_edit(task, changes, user_id)

    def effective_changes(task: dict) -> dict:
        # 主任務不能有提示文字，null 當成沒送；改回未排程的判斷不看提示文字，apply_change 收原本的 changes 即可
        if task.get("is_parent") and changes.get("inference_hint", "") is None:
            return {k: v for k, v in changes.items() if k != "inference_hint"}
        return changes

    # 檢查刪 Google 事件前先做完；交易裡讀到新的內容時會再檢查一次
    async def check(task: dict, session: AsyncClientSession | None) -> None:
        task_changes = effective_changes(task)
        if task.get("is_parent") and any(field in task_changes for field in manual_task_crud.PARENT_ONLY_FROM_SUBTASKS):
            raise InvalidRequestError(manual_task_crud.PARENT_FIELDS_REJECTED)
        await manual_task_crud.validate_task_change(task, task_changes, session)

    async def update(task: dict, session: AsyncClientSession):
        now = datetime.now(timezone.utc)
        fields = {**effective_changes(task), "updated": now}
        if taskInput.status is not None:
            fields["completed_at"] = manual_task_crud.completed_at_after_status_change(
                task.get("status"), task.get("completed_at"), taskInput.status, now
            )
        return await manual_task_crud.update_stage_task(task, fields, session)

    outcome = await apply_change(user_id, make_composite_id(SOURCE_MANUAL, task_id), changes, update, check)
    return {
        **outcome.result,
        "released_stages": outcome.released_stages,
        "released": outcome.released,
        "event_removed": outcome.event_removed,
        "calendar_title_updated": outcome.calendar_title_updated,
        "priority_adjustments": adjustments,
    }


async def _infer_for_edit(task: dict, changes: dict, user_id: str) -> list[dict]:
    """
    把 changes 裡值是 None 的 priority、duration 換成 Gemini 推斷的值，並寫入 inferred_fields、inference_reason；
    回傳子任務優先序被自動調整的清單。在交易之前呼叫：交易重跑時不會重複呼叫、多扣次數（ADR 0008）。
    """
    if not task.get("parent_id"):
        _consume_gemini_quota(user_id)
        inference = await infer_missing_task_fields(
            changes.get("title", task["title"]),
            changes.get("description", task.get("description") or ""),
            changes["inference_hint"] if "inference_hint" in changes else task.get("inference_hint"),
        )
        inferred_fields = []
        for field in ("priority", "duration"):
            if field in changes and changes[field] is None:
                changes[field] = inference[field]
                inferred_fields.append(field)
        changes["inferred_fields"] = inferred_fields
        changes["inference_reason"] = inference["reason"]
        return []

    parent = await manual_task_crud.get_manual_task_by_id(task["parent_id"], user_id)
    chain = [{**s, **changes} if s["id"] == task["id"] else dict(s) for s in await manual_task_crud.get_subtasks(task["parent_id"], user_id)]
    # 截止日不需要 AI 結果就能檢查，先擋下，不浪費一次 Gemini 呼叫
    manual_task_crud.validate_stage_due_dates(parent.get("due_date"), chain)
    index = next(i for i, s in enumerate(chain) if s["id"] == task["id"])
    inferred_priority = await _fill_inferred_fields(
        parent["title"], parent.get("description") or "", chain, user_id, only={index},
    )
    adjusted = manual_task_crud.adjust_inferred_priorities(chain, inferred_priority)
    stage = chain[index]
    for field in ("priority", "duration", "inferred_fields", "inference_reason"):
        changes[field] = stage[field]
    return _adjustments_with_ids(adjusted, [s["id"] for s in chain])

async def _calendar_events_to_delete(task: dict, user_id: str) -> list[str]:
    """
    刪除這個任務時，要一起從 Google Calendar 刪掉的事件 id。

    參數：
    - task：要刪的任務（主任務、子任務或一般任務），已確認屬於 user_id。
    - user_id：任務擁有者。

    主任務 → 所有子任務的事件（主任務本身不會排入行事曆）；子任務、一般任務 → 自己的事件。
    刪子任務時就算最後是刪整個主任務，也只有它自己的事件：那時它一定是清單裡唯一的子任務，
    其他子任務的事件已經由它們各自的刪除請求在移出清單前刪掉。
    """
    if task.get("is_parent"):
        subtasks = await manual_task_crud.get_subtasks(task["id"], user_id)
        return [s["calendar_event_id"] for s in subtasks if s.get("calendar_event_id")]
    event_id = task.get("calendar_event_id")
    return [event_id] if event_id else []


async def _delete_task_records(task: dict, user_id: str, deleted_event_ids: list[str]) -> None:
    """
    從資料庫刪掉任務，呼叫前事件要已經刪掉；寫入失敗時丟資料庫的例外，任務都保留。

    參數：
    - task：要刪的任務，已確認屬於 user_id。
    - user_id：任務擁有者。
    - deleted_event_ids：這次已經從 Google 刪掉的事件 id。刪事件之後任務被寫入別的事件編號時，
      丟 EventIdChangedError（409 REQUEST_IN_PROGRESS），任務與新的事件編號都保留。

    主任務 → 主任務和所有子任務；子任務 → 見 crud 的 delete_subtask；一般任務 → 只刪它。
    """
    if task.get("is_parent"):
        await manual_task_crud.delete_parent_with_subtasks(task["id"], user_id, deleted_event_ids)
    elif task.get("parent_id"):
        await manual_task_crud.delete_subtask(task, deleted_event_ids)
    else:
        await manual_task_crud.delete_manual_task_by_id(task["id"], user_id, deleted_event_ids)


@router.delete("/{task_id}")
@limiter.limit("10/minute")
async def delete_manual_task(
    request: Request,
    task_id: str,
    clerk_user: dict = Depends(get_current_clerk_user)
):
    """
    刪除自己的任務，連同它在 Google Calendar 上的事件；不管事件的時間、也不管任務有沒有完成。

    參數：
    - task_id：要刪的任務 id，可以是主任務、子任務或一般任務。
    - clerk_user：登入的使用者，只能刪自己的任務；別人的或不存在的回 404，不刪任何東西。

    三種任務都照同一個順序：檢查擁有者 → 決定要刪的事件 → 刪事件 → 刪資料庫。
    - 主任務：刪主任務、所有子任務，以及所有子任務的事件。
    - 子任務：刪它和它的事件；它是主任務唯一的子任務時，整個主任務一起刪。
    - 一般任務：刪它和它的事件。
    刪事件失敗（要重新連接 Google 409、Google 暫時失敗 502／503／504）時任務都保留，已刪的事件不復原，
    使用者可以重試，重試時已經不存在的事件當作刪除成功。
    資料庫的寫入用交易（ADR 0008）：任何一次寫入失敗時回錯誤，任務都保留，使用者可以重試。
    刪事件之後、刪資料庫之前，確認排程替任務寫回新的事件編號時，回 409 REQUEST_IN_PROGRESS，任務與新的事件都保留；
    使用者再刪一次時會連新的事件一起刪掉。
    """
    user_id = clerk_user["sub"]
    task = await manual_task_crud.get_manual_task_by_id(task_id, user_id)  # 確認是自己的任務，不存在會 404
    event_ids = await _calendar_events_to_delete(task, user_id)
    await delete_calendar_events(user_id, event_ids)
    await _delete_task_records(task, user_id, event_ids)
    return {"task ID": task_id,"deleted": True}
