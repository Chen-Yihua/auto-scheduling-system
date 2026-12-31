import logging
import secrets
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, Request
from core.errors import EVENT_ID_CHANGED_DETAIL, AppError, ConflictError, EventIdChangedError, InvalidRequestError, NotFoundError
from core.user_login import get_current_clerk_user
from crud.manual_task import get_manual_task_by_id, get_subtasks
from platforms import PLATFORMS
from routers.manual_task import _calendar_events_to_delete, _delete_task_records
from services.scheduled_edit import apply_change
from services.google.calendar_service import (
    get_free_slots_for_user,
    create_calendar_events_for_scheduled_tasks,
    delete_calendar_events,
    find_removed_calendar_events,
    get_calendar_event_ends,
)
from services.scheduler import (
    apply_blocked_periods,
    build_schedule_suggestion,
    extract_task_snapshot_values,
    find_affected_tasks,
    mark_previous_stage_writes,
    neighbor_open_stage,
    replan_suggestion,
)
from core.datetimes import to_utc_datetime
from core.rate_limit import limiter
from core.cache import cache_get, cache_set, cache_pop_if_field_equals, cache_set_if_absent
from core.schedule_lock import schedule_lock as _schedule_lock
from crud.schedulable_items import (
    INVALID_TASK_ID_DETAIL,
    SOURCE_MANUAL,
    check_scheduling_fields,
    clear_calendar_event_id_for_composite,
    get_all_schedulable_items,
    get_external_calendar_event_id,
    get_external_item,
    make_composite_id,
    parse_composite_id,
    reorder_schedulable_items,
    update_scheduling_fields,
    set_done,
)
from schemas.schedule import (
    ScheduleSuggestion,
    ScheduleConfirmInput,
    ScheduleConfirmResult,
    SchedulableTaskOut,
    ScheduleReorderInput,
    ScheduleTaskFieldsUpdate,
    ScheduleTaskDoneUpdate,
    SchedulePreferences,
    ScheduleSuggestInput,
    RemovedCalendarEventOut,
    ResolveRemovedEventsInput,
    ResolveRemovedEventsResult,
    RescheduleTasksInput,
    RescheduleTasksResult,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/schedule", tags=["schedule"])

# 使用者看到的排程建議快照，確認時照這份寫入；過期後請使用者重新產生
SUGGESTION_SNAPSHOT_TTL_SECONDS = 30 * 60


def _suggestion_snapshot_key(user_id: str) -> str:
    return f"schedule_suggestion:{user_id}"


@router.get("/tasks", response_model=list[SchedulableTaskOut])
async def list_schedulable_tasks(clerk_user: dict = Depends(get_current_clerk_user)):
    """手動任務和外部平台項目的統一清單。"""
    return await get_all_schedulable_items(clerk_user["sub"])


@router.put("/reorder", response_model=list[SchedulableTaskOut])
async def reorder_schedule_tasks(
    body: ScheduleReorderInput,
    clerk_user: dict = Depends(get_current_clerk_user),
):
    """儲存拖拉排序的結果（priority 和同 priority 內的順序）。"""
    items = [item.model_dump() for item in body.items]
    await reorder_schedulable_items(clerk_user["sub"], items)
    return await get_all_schedulable_items(clerk_user["sub"])


@router.patch("/tasks/fields")
async def update_schedule_task_fields(
    body: ScheduleTaskFieldsUpdate,
    clerk_user: dict = Depends(get_current_clerk_user),
):
    """
    調整單一項目的截止日期和所需時長。
    項目已排程時，改了截止日期或所需時長會改回未排程（刪 Google 事件、清編號），階段的話後面已排程的階段一起改回未排程；
    順序與規則見 services/scheduled_edit.py。
    """
    user_id = clerk_user["sub"]
    data = body.model_dump(exclude={"task_id"}, exclude_none=True)
    if not data:
        await update_scheduling_fields(user_id, body.task_id, data)
        return {
            "task_id": body.task_id, "updated": True, "released": False, "released_stages": [],
            "calendar_title_updated": None,
        }

    async def check(task: dict, session):
        if parse_composite_id(body.task_id)[0] == SOURCE_MANUAL:
            await check_scheduling_fields(task, data, session)

    async def apply(task: dict, session):
        await update_scheduling_fields(user_id, body.task_id, data, session)

    outcome = await apply_change(user_id, body.task_id, data, apply, check, id_prefix=f"{SOURCE_MANUAL}:")
    return {
        "task_id": body.task_id, "updated": True, "released": outcome.released,
        "released_stages": outcome.released_stages, "calendar_title_updated": outcome.calendar_title_updated,
    }


@router.patch("/tasks/done")
async def update_schedule_task_done(
    body: ScheduleTaskDoneUpdate,
    clerk_user: dict = Depends(get_current_clerk_user),
):
    """
    手動標記完成或取消完成。已排程的項目取消完成時改回未排程（刪 Google 事件、清編號），
    階段的話後面已排程、還沒完成的階段一起改回未排程，released_stages 列出它們；
    標記完成而且時段還沒開始時移除 Google 事件（event_removed）。順序與規則見 services/scheduled_edit.py。
    """
    user_id = clerk_user["sub"]
    source, _ = parse_composite_id(body.task_id)
    if source == SOURCE_MANUAL:
        changes = {"status": "Done" if body.done else "To Do"}
    else:
        changes = {"done": body.done}

    async def apply(task: dict, session):
        await set_done(user_id, body.task_id, body.done, session)

    outcome = await apply_change(user_id, body.task_id, changes, apply, id_prefix=f"{SOURCE_MANUAL}:")
    return {
        "task_id": body.task_id, "done": body.done, "released": outcome.released,
        "event_removed": outcome.event_removed, "released_stages": outcome.released_stages,
    }


def _previous_stage_event_ids(tasks: list[dict]) -> list[str]:
    """還要排的子任務，它前面最近一個還沒完成的階段已寫入行事曆時，那個事件的 id。"""
    by_stage = {(t["parent_id"], t["stage"]): t for t in tasks if t.get("parent_id") and t.get("stage")}
    event_ids = []
    for t in tasks:
        if not t.get("parent_id") or not t.get("stage") or t.get("status") == "Done" or t.get("calendar_event_id"):
            continue
        previous = neighbor_open_stage(t, by_stage, -1)
        if previous and previous.get("calendar_event_id"):
            event_ids.append(previous["calendar_event_id"])
    return event_ids


async def _read_current_state(user_id: str) -> tuple[list[dict], list[dict], dict]:
    """目前的可排程項目、Google Calendar 空檔（不套不工作時段）、前一個階段事件的結束時間。"""
    tasks = await get_all_schedulable_items(user_id)
    free_slots = await get_free_slots_for_user(user_id)
    event_ids = _previous_stage_event_ids(tasks)
    previous_event_ends = await get_calendar_event_ends(user_id, event_ids) if event_ids else {}
    return tasks, free_slots, previous_event_ends


def _blocked_free_slots(free_slots: list[dict], preferences: SchedulePreferences) -> list[dict]:
    return apply_blocked_periods(
        free_slots,
        [r.model_dump() for r in preferences.blocked_recurring],
        [e.model_dump() for e in preferences.blocked_exceptions],
        tz_name=preferences.timezone,
    )


async def _compute_suggestion(user_id: str, preferences: SchedulePreferences, error_detail: str) -> tuple[dict, list[dict]]:
    """
    取得可排程項目和 Google Calendar 空檔，扣掉不工作時段後計算排程建議。
    一併回傳計算用的任務：比對用的值要和建議用同一次讀到的任務。
    """
    tasks, free_slots, previous_event_ends = await _read_current_state(user_id)

    # 資料格式不符預期時回明確的錯誤訊息，而不是沒有說明的 500
    try:
        suggestion = build_schedule_suggestion(
            tasks, _blocked_free_slots(free_slots, preferences),
            buffer_minutes=preferences.buffer_minutes,
            daily_max_minutes=preferences.daily_max_minutes,
            tz_name=preferences.timezone,
            previous_event_ends=previous_event_ends,
        )
    except Exception:
        logger.exception("計算排程建議失敗 user_id=%s", user_id)
        raise AppError(error_detail)
    return suggestion, tasks


async def _compute_adjusted_suggestion(
    user_id: str, preferences: SchedulePreferences, base: dict, error_detail: str,
) -> tuple[dict, list[dict], dict]:
    """原建議（快照）加上現在的資料，只重排受影響的任務。回傳 (建議, 計算用的任務, removed、dropped 與調整任務的原時段)。"""
    tasks, free_slots, previous_event_ends = await _read_current_state(user_id)
    now = datetime.now(timezone.utc)
    try:
        affected = find_affected_tasks(
            base["task_values"], base["scheduled"], tasks, free_slots, previous_event_ends, now,
            buffer_minutes=preferences.buffer_minutes,
        )
        suggestion = replan_suggestion(
            base["scheduled"], base["unscheduled"], affected, tasks, _blocked_free_slots(free_slots, preferences),
            buffer_minutes=preferences.buffer_minutes,
            daily_max_minutes=preferences.daily_max_minutes,
            now=now,
            tz_name=preferences.timezone,
            previous_event_ends=previous_event_ends,
        )
    except Exception:
        logger.exception("計算調整後的排程建議失敗 user_id=%s", user_id)
        raise AppError(error_detail)

    titles = {item["task_id"]: item["title"] for item in base["scheduled"]}
    original = {item["task_id"]: item for item in base["scheduled"]}
    placed_ids = {item["task_id"] for item in suggestion["scheduled"]}
    removed_ids = set(affected.removed)
    reasons = {u["task_id"]: u["reason"] for u in suggestion["unscheduled"]}
    extra = {
        "removed": [{"task_id": task_id, "title": titles[task_id]} for task_id in affected.removed],
        "dropped": [
            {"task_id": i, "title": titles[i], "reason": reasons.get(i, "沒有足夠的空檔可以安排")}
            for i in titles if i not in removed_ids and i not in placed_ids
        ],
        # 原時段只放在回應，不存進快照：快照只記建議本身
        "previous_times": {
            item["task_id"]: (to_utc_datetime(original[item["task_id"]]["start"]), to_utc_datetime(original[item["task_id"]]["end"]))
            for item in suggestion["scheduled"]
            if item.get("change") == "adjusted" and item["task_id"] in original
        },
    }
    return suggestion, tasks, extra


@router.post("/suggest", response_model=ScheduleSuggestion)
@limiter.limit("10/minute")
async def suggest_schedule(
    request: Request,
    preferences: ScheduleSuggestInput = ScheduleSuggestInput(),
    clerk_user: dict = Depends(get_current_clerk_user),
):
    """
    產生排程建議，不寫入 Google Calendar。建議會存成快照供確認時使用。
    帶 base_suggestion_id 且它是最新那份快照時，只重排受影響的任務；否則整份重新產生（rebuilt 標明是不是因為原建議失效）。
    """
    user_id = clerk_user["sub"]
    async with _schedule_lock(user_id):
        snapshot_key = _suggestion_snapshot_key(user_id)
        base = None
        if preferences.base_suggestion_id:
            cached = await cache_get(snapshot_key)
            if cached and cached.get("suggestion_id") == preferences.base_suggestion_id and "task_values" in cached:
                base = cached

        if base is not None:
            suggestion, tasks, extra = await _compute_adjusted_suggestion(
                user_id, preferences, base, "產生調整後的排程建議失敗，請稍後再試",
            )
        else:
            suggestion, tasks = await _compute_suggestion(user_id, preferences, "產生排程建議失敗，請稍後再試")
            extra = {"removed": [], "dropped": [], "previous_times": {}, "rebuilt": preferences.base_suggestion_id is not None}

        suggestion_id = secrets.token_hex(16)
        scheduled = [
            {**item, "start": item["start"].isoformat(), "end": item["end"].isoformat()}
            for item in suggestion["scheduled"]
        ]
        snapshot = {
            "suggestion_id": suggestion_id,
            "scheduled": scheduled,
            "unscheduled": suggestion["unscheduled"],
            "task_values": extract_task_snapshot_values(tasks),
            "buffer_minutes": preferences.buffer_minutes,
        }
        await cache_set(snapshot_key, snapshot, SUGGESTION_SNAPSHOT_TTL_SECONDS)

    logger.debug(
        "Schedule suggestion for user_id=%s: %d scheduled, %d unscheduled",
        user_id, len(suggestion["scheduled"]), len(suggestion["unscheduled"]),
    )
    previous_times = extra.pop("previous_times")
    shown = [
        {**item, "previous_start": previous_times[item["task_id"]][0], "previous_end": previous_times[item["task_id"]][1]}
        if item["task_id"] in previous_times else item
        for item in suggestion["scheduled"]
    ]
    return {**suggestion, **extra, "scheduled": shown, "suggestion_id": suggestion_id}


async def _restore_snapshot(user_id: str, snapshot: dict) -> None:
    """還沒建立任何事件就中止：放回快照讓使用者直接再確認或要求調整；已有新建議時不蓋掉它。放回失敗只記錄，不蓋掉原本的回應。"""
    try:
        await cache_set_if_absent(_suggestion_snapshot_key(user_id), snapshot, SUGGESTION_SNAPSHOT_TTL_SECONDS)
    except Exception:
        logger.exception("確認排程中止後放回快照也失敗 user_id=%s", user_id)


@router.post("/confirm", response_model=ScheduleConfirmResult)
@limiter.limit("10/minute")
async def confirm_schedule(
    request: Request,
    body: ScheduleConfirmInput,
    clerk_user: dict = Depends(get_current_clerk_user),
):
    """
    把使用者看到的排程建議寫入 Google Calendar。

    寫入的是後端存的快照，不重新計算：否則之後新增的任務也會被寫入，時間也可能
    和畫面不同；快照存在後端也讓前端無法竄改內容。
    只有 suggestion_id 是這個使用者最新那份快照的才寫入：同一個使用者在別的分頁重新產生過建議時，
    這個分頁畫面上的建議已被取代，回 409 SUGGESTION_EXPIRED 讓前端重新產生。
    寫入前比對產生建議時與現在：有受影響的任務就一筆都不寫入，回 409 SUGGESTION_OUTDATED，
    前端再帶這份建議的編號要求調整後的建議。
    """
    user_id = clerk_user["sub"]
    async with _schedule_lock(user_id):
        # 比對編號、讀和刪合成一次：分開做時，兩個同時送到的請求會拿到同一份快照，重複建立事件，
        # 編號不符時也不能動到別人的快照
        snapshot = await cache_pop_if_field_equals(_suggestion_snapshot_key(user_id), "suggestion_id", body.suggestion_id)
        if snapshot is None or "task_values" not in snapshot:
            raise ConflictError("排程建議已過期，請重新產生", error_code="SUGGESTION_EXPIRED")

        try:
            scheduled = [{**item, "start": to_utc_datetime(item["start"]), "end": to_utc_datetime(item["end"])} for item in snapshot["scheduled"]]
            current_tasks, free_slots, previous_event_ends = await _read_current_state(user_id)
            affected = find_affected_tasks(
                snapshot["task_values"], scheduled, current_tasks, free_slots, previous_event_ends,
                datetime.now(timezone.utc), buffer_minutes=snapshot.get("buffer_minutes", 0),
            )
        except Exception:
            await _restore_snapshot(user_id, snapshot)
            raise
        if affected:
            await _restore_snapshot(user_id, snapshot)
            raise ConflictError(
                "排程建議產生後任務或行事曆有變更，請調整後再確認", error_code="SUGGESTION_OUTDATED",
            )

        result = await create_calendar_events_for_scheduled_tasks(
            user_id, mark_previous_stage_writes(scheduled, current_tasks),
        )

    logger.debug(
        "Schedule confirm for user_id=%s: %d confirmed, %d failed",
        user_id, len(result["confirmed"]), len(result["failed"]),
    )
    return result


EXTERNAL_DELETE_REJECTED = "外部平台的項目不能刪除，只能重新排程"


def _later_scheduled_stages(stages: list[dict], after_stage: int, excluded_ids: set[str]) -> list[dict]:
    """
    勾選某個階段重新排程時，要一起從 Google 日曆移除、重新排程的後面階段，依階段順序。

    stages 是同一個主任務的子任務（id 是組合 id）；只取 after_stage 之後、已排入、還沒完成、id 不在 excluded_ids 的。
    """
    later = [
        s for s in stages
        if (s.get("stage") or 0) > after_stage and s.get("calendar_event_id")
        and s.get("status") != "Done" and s["id"] not in excluded_ids
    ]
    return sorted(later, key=lambda s: s["stage"])


@router.get("/removed-events", response_model=list[RemovedCalendarEventOut])
@limiter.limit("10/minute")
async def list_removed_events(request: Request, clerk_user: dict = Depends(get_current_clerk_user)):
    """
    已排入、還沒完成、不是主任務的項目裡，Google 日曆上的事件已被刪除的。
    每個階段任務另外帶上勾選重新排程時會一起移除的後面階段（不含也列在這裡的階段）。
    查詢 Google 失敗時整個請求失敗，錯誤照 find_removed_calendar_events。
    """
    user_id = clerk_user["sub"]
    items = await get_all_schedulable_items(user_id)
    scheduled = [
        item for item in items
        if item.get("calendar_event_id") and item.get("status") != "Done" and not item.get("is_parent")
    ]
    removed_event_ids = await find_removed_calendar_events(user_id, [item["calendar_event_id"] for item in scheduled])
    removed = [item for item in scheduled if item["calendar_event_id"] in removed_event_ids]

    removed_ids = {item["id"] for item in removed}
    result = []
    for item in removed:
        later = []
        if item.get("parent_id") and item.get("stage"):
            stages = [t for t in items if t.get("parent_id") == item["parent_id"]]
            later = _later_scheduled_stages(stages, item["stage"], removed_ids)
        result.append({**item, "later_stages": [{"task_id": s["id"], "stage": s["stage"]} for s in later]})
    return result


def _failure(task_id: str, reason: str, error_code: str | None) -> dict:
    return {"task_id": task_id, "reason": reason, "error_code": error_code}


async def _event_still_removed(user_id: str, event_id: str | None) -> bool:
    """處理前再向 Google 確認一次：畫面停留期間事件可能被復原。沒有編號時不用處理。"""
    return bool(event_id) and event_id in await find_removed_calendar_events(user_id, [event_id])


async def _delete_removed_item(user_id: str, composite_id: str) -> dict | None:
    """
    沒勾的項目：事件確實已被刪除時，照刪除任務的規則刪掉它。回傳這一項的失敗；成功或不需要處理回 None。
    Google 的錯誤不在這裡接住，讓整個請求停止。
    """
    source, raw_id = parse_composite_id(composite_id)
    if source != SOURCE_MANUAL:
        reason = EXTERNAL_DELETE_REJECTED if source in PLATFORMS else INVALID_TASK_ID_DETAIL
        return _failure(composite_id, reason, "INVALID_REQUEST")
    try:
        task = await get_manual_task_by_id(raw_id, user_id)
    except NotFoundError as e:
        return _failure(composite_id, e.detail, e.error_code)

    if not await _event_still_removed(user_id, task.get("calendar_event_id")):
        return None
    event_ids = await _calendar_events_to_delete(task, user_id)
    await delete_calendar_events(user_id, event_ids)
    try:
        await _delete_task_records(task, user_id, event_ids)
    except EventIdChangedError:
        return _failure(composite_id, EVENT_ID_CHANGED_DETAIL, None)
    except NotFoundError as e:
        return _failure(composite_id, e.detail, e.error_code)
    return None


async def _release_later_stages(user_id: str, composite_id: str, task: dict | None, requested_ids: set[str]) -> dict | None:
    """
    階段任務：刪掉後面已排入、還沒完成、不在這次請求裡的階段在 Google 上的事件，再逐一清掉它們的編號。
    清除時編號已被換掉，回傳 composite_id 這一項的失敗。Google 的錯誤不在這裡接住，讓整個請求停止。
    """
    if not task or not task.get("parent_id") or not task.get("stage"):
        return None
    stages = [
        {**s, "id": make_composite_id(SOURCE_MANUAL, s["id"])}
        for s in await get_subtasks(task["parent_id"], user_id)
    ]
    later = _later_scheduled_stages(stages, task["stage"], requested_ids)
    await delete_calendar_events(user_id, [s["calendar_event_id"] for s in later])
    for stage in later:
        if not await clear_calendar_event_id_for_composite(user_id, stage["id"], stage["calendar_event_id"]):
            return _failure(composite_id, EVENT_ID_CHANGED_DETAIL, None)
    return None


async def _reschedule_removed_item(user_id: str, composite_id: str, requested_ids: set[str]) -> dict | None:
    """
    勾選的項目：事件確實已被刪除時清掉編號，讓它回到待排。回傳這一項的失敗；成功或不需要處理回 None。

    階段任務先刪掉後面已排入、還沒完成、不在這次請求裡的階段在 Google 上的事件，再逐一清掉它們的編號，
    最後才清這一項：中途失敗時只會留下「Google 上沒有事件、任務還有編號」的項目，下次查詢會再列出。
    清除時編號已被換掉，這一項失敗，自己的編號不清。Google 的錯誤不在這裡接住，讓整個請求停止。
    """
    source, raw_id = parse_composite_id(composite_id)
    task = None
    try:
        if source == SOURCE_MANUAL:
            task = await get_manual_task_by_id(raw_id, user_id)
            event_id = task.get("calendar_event_id")
        else:
            event_id = await get_external_calendar_event_id(user_id, composite_id)
    except (InvalidRequestError, NotFoundError) as e:
        return _failure(composite_id, e.detail, e.error_code)

    if not event_id or not await _event_still_removed(user_id, event_id):
        return None

    if failure := await _release_later_stages(user_id, composite_id, task, requested_ids):
        return failure
    if not await clear_calendar_event_id_for_composite(user_id, composite_id, event_id):
        return _failure(composite_id, EVENT_ID_CHANGED_DETAIL, None)
    return None


@router.post("/removed-events/resolve", response_model=ResolveRemovedEventsResult)
@limiter.limit("10/minute")
async def resolve_removed_events(
    request: Request,
    body: ResolveRemovedEventsInput,
    clerk_user: dict = Depends(get_current_clerk_user),
):
    """
    處理使用者在「處理已刪除的事件」步驟的選擇：先刪除 delete 的項目，再把 reschedule 的項目放回待排。

    依序處理，每一項都用處理當下的資料，處理前再向 Google 確認事件仍然不存在。
    單一項目的問題（id 格式錯、不存在或不屬於自己、要刪除外部項目、編號已被換掉）
    列在 failed，繼續處理下一項。Google 與資料庫的錯誤（包括授權失效）直接丟出，還沒處理的項目都不處理；
    已處理成功的不復原。刪除任務的資料庫寫入各自用交易（ADR 0008），項目之間不在同一個交易裡。
    """
    user_id = clerk_user["sub"]
    requested_ids = set(body.reschedule) | set(body.delete)
    succeeded: list[str] = []
    failed: list[dict] = []

    for composite_id in body.delete:
        failure = await _delete_removed_item(user_id, composite_id)
        if failure:
            failed.append(failure)
        else:
            succeeded.append(composite_id)
    for composite_id in body.reschedule:
        failure = await _reschedule_removed_item(user_id, composite_id, requested_ids)
        if failure:
            failed.append(failure)
        else:
            succeeded.append(composite_id)

    logger.debug("Resolve removed events for user_id=%s: %d succeeded, %d failed", user_id, len(succeeded), len(failed))
    return {"succeeded": succeeded, "failed": failed}


NOT_RESCHEDULABLE_PARENT = "主任務沒有排程時段，不能重新排程"
NOT_RESCHEDULABLE_DONE = "已完成的任務不能重新排程"


async def _reschedule_item(user_id: str, composite_id: str, requested_ids: set[str]) -> dict | None:
    """
    把一個任務放回待排：刪除它在 Google 上的事件，再清掉編號與時段。回傳這一項的失敗；成功回 None。

    和 _reschedule_removed_item 的差別：不先確認事件是否已被刪除，直接刪（事件已不存在時 delete_calendar_events 當作成功）。
    先刪事件再清編號：Google 刪除失敗時任務還有編號，可以再按一次；反過來會在 Google 上留下沒人追蹤的事件。
    沒有編號的任務不呼叫 Google。Google 的錯誤不在這裡接住，讓整個請求停止。
    """
    source, raw_id = parse_composite_id(composite_id)
    task = None
    try:
        if source == SOURCE_MANUAL:
            task = await get_manual_task_by_id(raw_id, user_id)
            item = task
        else:
            item = await get_external_item(user_id, composite_id)
    except (InvalidRequestError, NotFoundError) as e:
        return _failure(composite_id, e.detail, e.error_code)

    if item.get("is_parent"):
        return _failure(composite_id, NOT_RESCHEDULABLE_PARENT, "INVALID_REQUEST")
    if item.get("status") == "Done":
        return _failure(composite_id, NOT_RESCHEDULABLE_DONE, "INVALID_REQUEST")
    event_id = item.get("calendar_event_id")
    if not event_id:
        return None

    if failure := await _release_later_stages(user_id, composite_id, task, requested_ids):
        return failure
    await delete_calendar_events(user_id, [event_id])
    if not await clear_calendar_event_id_for_composite(user_id, composite_id, event_id):
        return _failure(composite_id, EVENT_ID_CHANGED_DETAIL, None)
    return None


@router.post("/tasks/reschedule", response_model=RescheduleTasksResult)
@limiter.limit("10/minute")
async def reschedule_tasks(
    request: Request,
    body: RescheduleTasksInput,
    clerk_user: dict = Depends(get_current_clerk_user),
):
    """
    把已排進 Google 日曆的任務放回待排。重複的 id 只處理一次。

    單一任務的問題（id 格式錯、不存在或不屬於自己、主任務、已完成、編號已被換掉）列在 failed，繼續處理下一個。
    Google 的錯誤（包括授權失效）直接丟出，還沒處理的任務都不處理；已處理成功的不復原。清編號各自寫入，不用資料庫交易。
    """
    user_id = clerk_user["sub"]
    task_ids = list(dict.fromkeys(body.task_ids))
    requested_ids = set(task_ids)
    succeeded: list[str] = []
    failed: list[dict] = []

    for composite_id in task_ids:
        failure = await _reschedule_item(user_id, composite_id, requested_ids)
        if failure:
            failed.append(failure)
        else:
            succeeded.append(composite_id)

    logger.debug("Reschedule tasks for user_id=%s: %d succeeded, %d failed", user_id, len(succeeded), len(failed))
    return {"succeeded": succeeded, "failed": failed}
