"""
在階段前面插入、或把前面的階段取消完成時，讓後面已排程、還沒完成的階段一起改回未排程；
要刪這個任務自己的 Google 事件時（docs/specs/issue-242-edit-scheduled.md）也走同一個順序。
順序見 docs/specs/issue-256-stage-order.md 需求 4～9。
"""
from typing import Awaitable, Callable, TypeVar

from pymongo.asynchronous.client_session import AsyncClientSession

from core import database
from core.errors import ConflictError
from core.schedule_lock import schedule_lock
from crud import manual_task as manual_task_crud
from services.google.calendar_service import delete_calendar_events

T = TypeVar("T")

STAGE_CHANGED_DETAIL = "階段的排程剛被其他操作變更，請重新整理後再試"


def _is_open(stage: dict) -> bool:
    return stage.get("status") != "Done"


def _stages_to_clear(before: list[dict], current: list[dict]) -> list[dict]:
    """
    比對刪 Google 事件前讀到的、和交易裡現在的後面階段，回傳要清掉編號的階段（以刪除前讀到的為準）。
    編號已被清掉、階段已被刪除或已標成完成的不清；編號被換掉、或多出新的已排程階段時丟 409。
    """
    now_by_id = {s["id"]: s for s in current}
    to_clear = []
    for stage in before:
        now = now_by_id.get(stage["id"])
        if now is None or not _is_open(now) or not now.get("calendar_event_id"):
            continue
        if now["calendar_event_id"] != stage["calendar_event_id"]:
            raise ConflictError(STAGE_CHANGED_DETAIL, error_code="REQUEST_IN_PROGRESS")
        to_clear.append(stage)
    known = {s["id"] for s in before}
    if any(s["id"] not in known and _is_open(s) and s.get("calendar_event_id") for s in current):
        raise ConflictError(STAGE_CHANGED_DETAIL, error_code="REQUEST_IN_PROGRESS")
    return to_clear


async def run_with_release(
    user_id: str,
    parent_id: str | None,
    later_of: Callable[[list[dict]], list[dict]],
    write: Callable[[AsyncClientSession], Awaitable[T]],
    *,
    release: bool = True,
    stage_shift: int = 0,
    id_prefix: str = "",
    already_done: Callable[[], Awaitable[T | None]] | None = None,
    own_event_id: str | None = None,
    notice: Callable[[bool, AsyncClientSession], Awaitable[None]] | None = None,
) -> tuple[T, list[dict]]:
    """
    執行 write（在資料庫交易裡），並把後面已排程、還沒完成的階段改回未排程。回傳 (write 的結果, 改回未排程的階段)。

    參數：
    - parent_id：階段所屬的主任務；None 表示沒有階段，直接寫入。
    - later_of：從依階段順序排列的階段清單挑出「後面的階段」；每次讀到新的清單都重新挑。
    - write：要一起成功或一起不寫入的操作，檢查也放在這裡面。
    - release：False 時不處理後面的階段（插入已完成的階段、改成完成、只改標題或沒有要改的：不會讓順序反過來），直接寫入。
    - stage_shift：write 寫入後後面階段的編號會加上的值（插入階段是 1）。
    - id_prefix：回傳的 task_id 前面加的字（組合 id 的來源前綴）。
    - already_done：拿到鎖之後先呼叫；回傳有值時直接當結果（重送的請求），不處理後面的階段。
    - own_event_id：這個任務自己要一起刪的 Google 事件；刪在後面階段的事件之後。清掉自己的編號由 write 負責。
    - notice：在同一個交易裡、寫入與清編號之後呼叫，參數是「有沒有後面的階段一起改回未排程」；記通知用，和修改一起成功或一起不寫入。

    後面沒有還沒完成的階段時，不拿鎖，只刪自己的事件（有的話）。否則照順序：拿排程鎖 → 重新讀、決定要改的階段
    → 刪 Google 事件 → 交易裡比對、寫入、清編號。刪 Google 失敗時不寫入資料庫。
    """
    if not release or parent_id is None or not any(
        _is_open(s) for s in later_of(await manual_task_crud.get_subtasks(parent_id, user_id))
    ):
        if own_event_id:
            await delete_calendar_events(user_id, [own_event_id])

        async def write_and_notice(session: AsyncClientSession) -> T:
            result = await write(session)
            if notice is not None:
                await notice(False, session)
            return result

        return await database.run_transaction(write_and_notice), []

    async with schedule_lock(user_id):
        if already_done is not None and (existing := await already_done()) is not None:
            return existing, []
        before = [
            s for s in later_of(await manual_task_crud.get_subtasks(parent_id, user_id))
            if _is_open(s) and s.get("calendar_event_id")
        ]
        to_delete = [s["calendar_event_id"] for s in before] + ([own_event_id] if own_event_id else [])
        if to_delete:
            await delete_calendar_events(user_id, to_delete)

        async def write_and_clear(session: AsyncClientSession) -> tuple[T, list[dict]]:
            current = later_of(await manual_task_crud.get_subtasks(parent_id, user_id, session))
            to_clear = _stages_to_clear(before, current)
            result = await write(session)
            for stage in to_clear:
                if not await manual_task_crud.clear_calendar_event_id(
                    stage["id"], user_id, stage["calendar_event_id"], session,
                ):
                    raise ConflictError(STAGE_CHANGED_DETAIL, error_code="REQUEST_IN_PROGRESS")
            released = [
                {"task_id": f"{id_prefix}{s['id']}", "stage": s["stage"] + stage_shift, "title": s["title"]}
                for s in to_clear
            ]
            if notice is not None:
                await notice(bool(to_clear), session)
            return result, released

        return await database.run_transaction(write_and_clear)

