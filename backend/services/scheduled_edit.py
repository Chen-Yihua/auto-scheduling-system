"""
修改已排程的任務時，決定要刪 Google 事件、改事件標題或什麼都不做，並照順序寫入。
規則見 docs/specs/issue-242-edit-scheduled.md；刪事件與後面階段的處理見 services/stage_release.py。
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Awaitable, Callable, Generic, TypeVar

from pymongo.asynchronous.client_session import AsyncClientSession

from core.datetimes import to_utc_datetime
from core.errors import ConflictError
from crud import manual_task as manual_task_crud
from crud.schedulable_items import (
    NOTICE_RELEASED,
    NOTICE_STAGES_RELEASED,
    SOURCE_MANUAL,
    clear_calendar_event_id_for_composite,
    get_external_item_with_platform_done,
    parse_composite_id,
    set_notice_for_composite,
)
from services.google.calendar_service import update_calendar_event_title
from services.stage_release import run_with_release

T = TypeVar("T")

TASK_CHANGED_DETAIL = "任務剛被其他操作變更，請重新整理後再試"
EVENT_ID_CHANGED_DETAIL = "任務的 Google 日曆事件已經變更，請重新整理後再試"

_SCHEDULE_FIELDS = ("duration", "due_date", "priority")


class Action(str, Enum):
    RELEASE = "release"  # 改回未排程
    COMPLETE = "complete"  # 改成完成，移除還沒開始的時段
    TITLE = "title"  # 只更新 Google 事件的標題
    NONE = "none"


def _plain(value: Any) -> Any:
    return value.value if isinstance(value, Enum) else value


def _field_changed(field: str, current: dict, changes: dict) -> bool:
    """changes 沒有這個欄位不算改了；送 None 是清空，原本有值才算改了。截止日比較時間點。"""
    if field not in changes:
        return False
    new = changes[field]
    old = current.get(field)
    if new is None:
        return old is not None
    if field == "due_date":
        return old is None or to_utc_datetime(new) != to_utc_datetime(old)
    return _plain(new) != _plain(old)


def decide(current: dict, changes: dict, new_status: Any, now: datetime) -> Action:
    """
    照需求 1、3、7～9 決定這次修改要做哪件事。
    current 是存著的內容（外部項目的 due_date 是實際生效的）；new_status 是這次儲存後的狀態。
    """
    was_done = _plain(current.get("status")) == "Done"
    is_done = _plain(new_status) == "Done"
    has_event = bool(current.get("calendar_event_id"))
    title_changed = has_event and _field_changed("title", current, changes)

    if not was_done and is_done:
        start = to_utc_datetime(current.get("scheduled_start"))
        if has_event and start is not None and start > now:
            return Action.COMPLETE
        return Action.TITLE if title_changed else Action.NONE
    if was_done and not is_done:
        return Action.RELEASE
    if not was_done and has_event and (
        _plain(new_status) != _plain(current.get("status"))
        or any(_field_changed(field, current, changes) for field in _SCHEDULE_FIELDS)
    ):
        return Action.RELEASE
    return Action.TITLE if title_changed else Action.NONE


@dataclass
class ChangeOutcome(Generic[T]):
    result: T
    released_stages: list[dict]
    released: bool  # 這個任務的 Google 事件已刪除、改回未排程
    event_removed: bool  # 改成完成時移除了 Google 事件
    calendar_title_updated: bool | None  # 沒有更新標題時是 None


async def _read(user_id: str, composite_id: str, session: AsyncClientSession | None) -> tuple[dict, bool]:
    """回傳 (任務目前的內容, 平台是否回報完成)；手動任務沒有平台，一律 False。"""
    source, raw_id = parse_composite_id(composite_id)
    if source == SOURCE_MANUAL:
        return await manual_task_crud.get_manual_task_by_id(raw_id, user_id, session), False
    return await get_external_item_with_platform_done(user_id, composite_id, session)


def _new_status(source: str, current: dict, changes: dict, platform_done: bool) -> Any:
    if source == SOURCE_MANUAL:
        return changes.get("status") or current.get("status")
    if "done" in changes:
        return "Done" if changes["done"] or platform_done else "To Do"
    return current.get("status")


async def apply_change(
    user_id: str,
    composite_id: str,
    changes: dict,
    apply: Callable[[dict, AsyncClientSession], Awaitable[T]],
    check: Callable[[dict, AsyncClientSession | None], Awaitable[None]] | None = None,
    *,
    id_prefix: str = "",
) -> ChangeOutcome[T]:
    """
    修改一個手動任務或外部項目。

    參數：
    - composite_id：帶來源前綴的 id（手動任務是 "manual:<id>"）。
    - changes：這次要改的欄位，值是 None 表示清空；外部項目的完成與否放 "done"。
    - apply：在交易裡寫入這次的修改，參數是交易裡讀到的任務；清事件編號與排程時段由這裡負責，apply 不用處理。
    - check：寫入前的檢查（階段限制等）。刪 Google 事件前先不帶 session 跑一次，交易裡再帶 session 跑一次。
    - id_prefix：released_stages 的 task_id 前面加的字。

    刪事件的情況，照順序：檢查 → 刪後面階段與這個任務的事件 → 交易裡重新讀、重新判斷、寫入、清編號
    （需求 10～14）。刪 Google 失敗時什麼都不寫入。只更新標題的情況，寫入成功後才呼叫 Google。
    """
    source, raw_id = parse_composite_id(composite_id)
    before, before_platform_done = await _read(user_id, composite_id, None)
    if check is not None:
        await check(before, None)
    now = datetime.now(timezone.utc)
    action = decide(before, changes, _new_status(source, before, changes, before_platform_done), now)
    before_event_id = before.get("calendar_event_id")
    own_event_id = before_event_id if action in (Action.RELEASE, Action.COMPLETE) else None
    state: dict[str, str | None] = {"event_id": None}

    async def write(session: AsyncClientSession) -> T:
        current, platform_done = await _read(user_id, composite_id, session)
        if check is not None:
            await check(current, session)
        # 事件編號與排程時段另外比對（需求 12.2、12.3），這裡沿用刪除前讀到的，只看狀態與欄位有沒有被改
        comparable = {
            **current,
            "calendar_event_id": before_event_id,
            "scheduled_start": before.get("scheduled_start"),
        }
        if decide(comparable, changes, _new_status(source, current, changes, platform_done), now) != action:
            raise ConflictError(TASK_CHANGED_DETAIL, error_code="REQUEST_IN_PROGRESS")
        current_event_id = current.get("calendar_event_id")
        state["event_id"] = current_event_id
        if own_event_id is not None and current_event_id is not None:
            if current_event_id != own_event_id or not await clear_calendar_event_id_for_composite(
                user_id, composite_id, own_event_id, session,
            ):
                raise ConflictError(EVENT_ID_CHANGED_DETAIL, error_code="REQUEST_IN_PROGRESS")
        return await apply(current, session)

    async def notice(with_released_stages: bool, session: AsyncClientSession) -> None:
        if action != Action.RELEASE:
            return
        if own_event_id is not None:
            await set_notice_for_composite(user_id, composite_id, NOTICE_RELEASED, with_released_stages, session)
        elif with_released_stages:
            await set_notice_for_composite(user_id, composite_id, NOTICE_STAGES_RELEASED, False, session)

    parent_id = before.get("parent_id") if source == SOURCE_MANUAL else None
    result, released_stages = await run_with_release(
        user_id, parent_id, lambda stages: manual_task_crud.stages_after(stages, raw_id), write,
        release=action == Action.RELEASE, id_prefix=id_prefix, own_event_id=own_event_id,
        notice=notice,
    )

    title_updated = None
    if action == Action.TITLE and state["event_id"]:
        title_updated = await update_calendar_event_title(user_id, state["event_id"], changes["title"])
    return ChangeOutcome(
        result=result,
        released_stages=released_stages,
        released=action == Action.RELEASE and own_event_id is not None,
        event_removed=action == Action.COMPLETE,
        calendar_title_updated=title_updated,
    )
