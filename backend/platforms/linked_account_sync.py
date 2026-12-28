"""
同步一個使用者在一個連結帳號（GitHub、Jira、Moodle）的項目，並記下同步結果；也負責平台項目在資料庫的讀寫。
定時同步、立即同步、連結帳號後的同步都呼叫 sync_account。

已排程的項目在平台上改了截止日期、或在平台上已完成時，同步會刪掉它的 Google 事件並清掉事件編號，並記通知
（docs/specs/issue-242-sync-bell.md、ADR 0010）。刪 Google 事件在交易之前完成：交易可能重跑（ADR 0008）。

GitHub、Jira 只抓未完成的清單；資料庫裡未完成、卻不在清單裡的項目，交易之前逐筆向平台查詢，分出刪除、完成或改派
（docs/specs/issue-203-sync-deletion.md）。要刪除的已排程項目，交易之前先刪 Google 事件。

抓完資料後，寫入項目、刪除平台上已不存在的項目、寫入開始時間與同步結果在同一個交易裡完成（ADR 0008）。
同一個帳號同時有兩次同步時，以比較晚開始抓資料的那次為準：交易裡先比對已存的開始時間，
比較早開始的那次放棄；兩次交易最後都寫同一份帳號文件，一定會互相衝突，由驅動程式重跑。
帳號在同步途中被刪除或換成另一次連結（link_id 不同）時，整次放棄、什麼都不寫入。
"""
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Optional

from pymongo import UpdateOne
from pymongo.asynchronous.client_session import AsyncClientSession

from core.credential_crypto import SecretDecryptError, decrypt_secret
from core import database
from core.datetimes import to_utc_datetime
from crud.google_tokens import is_google_calendar_connected
from crud.schedulable_items import (
    NOTICE_DUE_CHANGED_FAILED,
    NOTICE_DUE_CHANGED_RELEASED,
    NOTICE_PLATFORM_DELETED_FAILED,
    NOTICE_PLATFORM_DONE_FAILED,
    NOTICE_PLATFORM_DONE_REMOVED,
    make_notice,
)
from services.google.calendar_service import delete_calendar_events
from platforms.base import ItemLookup, LookupFailed, PlatformAdapter
from platforms.platform_fetch_retry import fetch_error_code, fetch_with_retry

logger = logging.getLogger(__name__)

ID_FIELD = "id"


class SyncOutcome(Enum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"                    # 抓取失敗，已記下 error_code，項目沒動
    SUPERSEDED = "superseded"            # 已經有比較晚開始的同步寫入過
    ACCOUNT_CHANGED = "account_changed"  # 帳號已刪除或換成另一次連結
    UNDECRYPTABLE = "undecryptable"      # 憑證解不開（可能是另一個環境的金鑰加密的）
    INCOMPLETE_CREDENTIALS = "incomplete_credentials"


@dataclass
class SyncResult:
    outcome: SyncOutcome
    items: list[dict] = field(default_factory=list)  # 只有 SUCCEEDED 有
    synced_at: Optional[datetime] = None             # 只有 SUCCEEDED 有
    error: Optional[Exception] = None                # FAILED 時抓取的例外
    error_code: Optional[str] = None                 # FAILED 時的原因


@dataclass
class _ReleaseCandidate:
    """同步時要改回未排程的項目。event_id 是刪除前讀到的事件編號。"""
    item_id: object
    event_id: str
    due_changed: bool  # False 表示平台回報完成
    deleted: bool = False


@dataclass
class _DeleteCandidate:
    """要從資料庫刪掉的項目。event_id 是判斷時讀到的事件編號（可能是 None）；delete_event 表示要先刪 Google 事件。"""
    item_id: object
    event_id: Optional[str]
    delete_event: bool
    event_deleted: bool = False


def _plain_due_changed(old: dict, new: dict) -> bool:
    """需求 1.2、1.3：沒有自訂截止日期時，平台截止日期改成另一個時間點，或從沒有變成有而且排程時段結束得比它晚。"""
    if old.get("due_date"):
        return False
    old_due = to_utc_datetime(old.get("platform_due_date"))
    new_due = to_utc_datetime(new.get("platform_due_date"))
    if new_due is None:
        return False
    if old_due is not None:
        return old_due != new_due
    scheduled_end = to_utc_datetime(old.get("scheduled_end"))
    return scheduled_end is None or scheduled_end > new_due


def _release_candidates(platform: PlatformAdapter, old_docs: dict, items: list[dict], now: datetime) -> list[_ReleaseCandidate]:
    candidates = []
    for item in {i[ID_FIELD]: i for i in items}.values():
        old = old_docs.get(item[ID_FIELD])
        if old is None or not old.get("calendar_event_id") or old.get("done") or platform.is_done(old):
            continue
        if platform.is_done(item):
            start = to_utc_datetime(old.get("scheduled_start"))
            if start is not None and start > now:
                candidates.append(_ReleaseCandidate(item[ID_FIELD], old["calendar_event_id"], due_changed=False))
        elif _plain_due_changed(old, item):
            candidates.append(_ReleaseCandidate(item[ID_FIELD], old["calendar_event_id"], due_changed=True))
    return candidates


async def _delete_events(user_id: str, candidates: list[_ReleaseCandidate]) -> None:
    """每個項目分開刪；任何錯誤都不往外丟：Google 失敗不能讓平台同步失敗。"""
    for candidate in candidates:
        try:
            await delete_calendar_events(user_id, [candidate.event_id])
            candidate.deleted = True
        except Exception as exc:
            logger.warning("同步時刪除 Google 日曆事件失敗：%s", type(exc).__name__)


async def _apply_release_results(
    platform: PlatformAdapter, user_id: str, candidates: list[_ReleaseCandidate], now: datetime,
    session: AsyncClientSession,
) -> None:
    """事件編號還是刪除前那一個才寫入（需求 5）；已被清掉或換掉的不清、不記通知。"""
    for c in candidates:
        if c.deleted:
            kind = NOTICE_DUE_CHANGED_RELEASED if c.due_changed else NOTICE_PLATFORM_DONE_REMOVED
            fields = {
                "calendar_event_id": None, "scheduled_start": None, "scheduled_end": None,
                "notice": make_notice(kind, False, now),
            }
        else:
            kind = NOTICE_DUE_CHANGED_FAILED if c.due_changed else NOTICE_PLATFORM_DONE_FAILED
            fields = {"notice": make_notice(kind, False, now)}
        await platform.collection.update_one(
            {"user_id": user_id, ID_FIELD: c.item_id, "calendar_event_id": c.event_id}, {"$set": fields}, session=session,
        )


async def _lookup_missing(
    platform: PlatformAdapter, credentials: dict, missing: list[dict],
) -> tuple[list[dict], list[dict]]:
    """
    逐筆查詢不在清單裡的未完成項目，回傳 (更新後的項目, 要刪除的資料庫項目)。查不出結果的項目不變。
    需求 4：取使用者身分失敗時，這次全部不查、不變。
    """
    if not missing:
        return [], []
    try:
        user_ref = await platform.fetch_current_user_ref(credentials)
    except LookupFailed as exc:
        logger.warning("取目前使用者的身分失敗，這次不逐筆查詢：%s", exc)
        return [], []
    updated, deleted = [], []
    for old in missing:
        result = await platform.lookup_item(credentials, old, user_ref)
        if result is ItemLookup.DELETED:
            deleted.append(old)
        elif result is not ItemLookup.FAILED:
            updated.append(result)
    return updated, deleted


async def _plan_deletions(user_id: str, to_delete: list[dict], now: datetime) -> list[_DeleteCandidate]:
    """需求 10：有事件編號、排程時段還沒開始、而且使用者有連接 Google 日曆的，才要先刪 Google 事件。"""
    needs_event = [
        d for d in to_delete
        if d.get("calendar_event_id") and (to_utc_datetime(d.get("scheduled_start")) or now) > now
    ]
    connected = bool(needs_event) and await is_google_calendar_connected(user_id)
    event_ids = {id(d) for d in needs_event} if connected else set()
    return [
        _DeleteCandidate(d[ID_FIELD], d.get("calendar_event_id"), delete_event=id(d) in event_ids)
        for d in to_delete
    ]


async def _delete_candidate_events(user_id: str, candidates: list[_DeleteCandidate]) -> None:
    """每個項目分開刪；任何錯誤都不往外丟：Google 失敗不能讓平台同步失敗。"""
    for candidate in candidates:
        if not candidate.delete_event:
            continue
        try:
            assert candidate.event_id is not None
            await delete_calendar_events(user_id, [candidate.event_id])
            candidate.event_deleted = True
        except Exception as exc:
            logger.warning("同步時刪除 Google 日曆事件失敗：%s", type(exc).__name__)


async def _apply_deletions(
    platform: PlatformAdapter, user_id: str, candidates: list[_DeleteCandidate], now: datetime,
    session: AsyncClientSession,
) -> None:
    """事件編號還是判斷時那一個才寫入（需求 13）；已被改掉的這次不刪、不記通知。"""
    for c in candidates:
        if c.delete_event and not c.event_deleted:
            key = {"user_id": user_id, ID_FIELD: c.item_id, "calendar_event_id": c.event_id}
            fields = {"notice": make_notice(NOTICE_PLATFORM_DELETED_FAILED, False, now)}
            await platform.collection.update_one(key, {"$set": fields}, session=session)
        else:
            await delete_item(platform.collection, user_id, ID_FIELD, c.item_id, c.event_id, session)


class _AccountChanged(Exception):
    """寫帳號文件時帳號已變更；丟出去讓交易撤銷前面寫入的項目。"""


def _now() -> datetime:
    # MongoDB 只存到毫秒；先截掉，比對開始時間時才不會因為存進去被截斷而判斷錯
    now = datetime.now(timezone.utc)
    return now.replace(microsecond=now.microsecond // 1000 * 1000)


def link_filter(link_id: Optional[str]) -> dict:
    # 上線前建立的帳號沒有 link_id，只對到同樣沒有 link_id 的帳號
    return {"link_id": link_id} if link_id is not None else {"link_id": {"$exists": False}}


def _same_link(account: Optional[dict], link_id: Optional[str]) -> bool:
    return account is not None and account.get("link_id") == link_id


async def _write_in_transaction(
    platform: PlatformAdapter,
    user_id: str,
    account_id: str,
    link_id: Optional[str],
    started_at: datetime,
    items: Optional[list[dict]],
    fetch_error: Optional[Exception],
    candidates: list[_ReleaseCandidate],
    deletions: list[_DeleteCandidate],
) -> SyncResult:
    accounts = database.get_db().linkedAccounts

    async def write(session: AsyncClientSession) -> SyncResult:
        current = await accounts.find_one({"_id": account_id}, session=session)
        if not _same_link(current, link_id):
            return SyncResult(SyncOutcome.ACCOUNT_CHANGED)
        assert current is not None
        stored_started_at = current.get("sync_started_at")
        if stored_started_at is not None and stored_started_at > started_at:
            return SyncResult(SyncOutcome.SUPERSEDED)

        now = _now()
        if items is not None:
            await upsert_items(platform.collection, user_id, ID_FIELD, items, now, platform, session)
            await _apply_deletions(platform, user_id, deletions, now, session)
            await _apply_release_results(platform, user_id, candidates, now, session)
            sync_result = {"last_sync_error_code": None, "last_synced_at": now}
        else:
            assert fetch_error is not None
            sync_result = {"last_sync_error_code": fetch_error_code(fetch_error)}

        # 帳號文件最後才寫：前面寫項目期間，交易外的重新連結、刪除帳號不會被擋住，
        # 這裡寫入時才衝突、重跑，重跑時第一步就回「帳號已變更」
        updated = await accounts.update_one(
            {"_id": account_id, **link_filter(link_id)},
            {
                "$set": {"sync_started_at": started_at, **sync_result},
                "$unset": {"sync_lock_owner": "", "sync_lock_until": ""},
            },
            session=session,
        )
        if not updated.matched_count:
            raise _AccountChanged
        if items is None:
            return SyncResult(SyncOutcome.FAILED, error=fetch_error, error_code=sync_result["last_sync_error_code"])
        # 只抓未完成的清單，已完成的項目不在這次寫入的結果裡：回應要用寫入後資料庫裡的全部項目
        return SyncResult(
            SyncOutcome.SUCCEEDED, items=await read_items(platform.collection, user_id, session), synced_at=now,
        )

    try:
        return await database.run_transaction(write)
    except _AccountChanged:
        return SyncResult(SyncOutcome.ACCOUNT_CHANGED)


async def sync_account(platform: PlatformAdapter, user_id: str) -> SyncResult:
    """
    即時抓資料並寫進資料庫，回傳這次同步的結果。抓取失敗時不動項目，只記下 error_code；
    要不要退回舊資料由呼叫端決定。資料庫的例外與憑證解密以外的例外會往外丟；刪 Google 事件的錯誤不往外丟。
    """
    started_at = _now()
    account_id = f"{user_id}_{platform.name}"
    account = await database.get_db().linkedAccounts.find_one({"_id": account_id})
    if account is None:
        return SyncResult(SyncOutcome.ACCOUNT_CHANGED)
    link_id = account.get("link_id")

    # 解不開時不寫任何欄位：開發與正式環境共用資料庫，可能是另一個環境的金鑰加密的
    try:
        credentials = platform.credentials_from_account(account, decrypt_secret)
    except SecretDecryptError:
        return SyncResult(SyncOutcome.UNDECRYPTABLE)
    if credentials is None:
        return SyncResult(SyncOutcome.INCOMPLETE_CREDENTIALS)

    items: Optional[list[dict]] = None
    fetch_error: Optional[Exception] = None
    try:
        items = await fetch_with_retry(user_id, lambda: platform.fetch_items(credentials))
    except Exception as exc:
        fetch_error = exc

    candidates: list[_ReleaseCandidate] = []
    deletions: list[_DeleteCandidate] = []
    if items is not None:
        old_docs = {
            doc[ID_FIELD]: doc for doc in await platform.collection.find({"user_id": user_id}).to_list(length=None)
        }
        fetched_ids = {i[ID_FIELD] for i in items}
        missing = [d for i, d in old_docs.items() if i not in fetched_ids and not platform.is_done(d)]
        if platform.supports_item_lookup:
            updated, to_delete = await _lookup_missing(platform, credentials, missing)
            items = [*items, *updated]
        else:
            to_delete = missing
        now = datetime.now(timezone.utc)
        candidates = _release_candidates(platform, old_docs, items, now)
        await _delete_events(user_id, candidates)
        deletions = await _plan_deletions(user_id, to_delete, now)
        await _delete_candidate_events(user_id, deletions)

    return await _write_in_transaction(
        platform, user_id, account_id, link_id, started_at, items, fetch_error, candidates, deletions,
    )


async def upsert_items(
    collection, user_id: str, id_field: str, items: list[dict], now: datetime, platform: PlatformAdapter,
    session: Optional[AsyncClientSession] = None,
) -> list[dict]:
    """
    寫入抓到的項目，回傳寫入的內容（去掉重複 id、跳過的項目）。
    只 $set 平台回傳的欄位，使用者設定的欄位（priority、done 等）才不會被覆蓋。

    完成狀態（ADR 0006）：
    - 資料庫裡沒有、平台上已經完成的項目不寫入：沒有平台完成時間的項目會被記成同步當下才完成，統計會暴增。
    - 平台完成、沒給完成時間：保留資料庫已有的 platform_completed_at，沒有就記這次同步的時間。
    - 平台未完成：platform_completed_at 一律是 None。
    """
    # 翻頁期間資料有變動時，同一個項目可能出現在兩頁；保留最後一次的內容
    unique = list({item[id_field]: item for item in items}.values())
    existing = {
        doc[id_field]: doc
        for doc in await collection.find({"user_id": user_id}, session=session).to_list(length=None)
    }

    written = []
    requests = []
    for item in unique:
        old = existing.get(item[id_field])
        done = platform.is_done(item)
        if old is None and done:
            continue
        doc = {**item, "user_id": user_id, "synced_at": now}
        # Moodle 沒有平台完成狀態，也沒有這個欄位
        if "platform_completed_at" in item:
            if not done:
                doc["platform_completed_at"] = None
            elif item["platform_completed_at"] is None:
                doc["platform_completed_at"] = (old or {}).get("platform_completed_at") or now
        requests.append(UpdateOne({"user_id": user_id, id_field: item[id_field]}, {"$set": doc}, upsert=True))
        written.append(doc)
    if requests:
        await collection.bulk_write(requests, session=session)
    return written


async def delete_item(
    collection, user_id: str, id_field: str, item_id, event_id: Optional[str], session: Optional[AsyncClientSession] = None,
) -> None:
    """刪掉平台上已不存在的項目，否則畫面會一直顯示早就被刪掉的項目。event_id 是判斷時讀到的事件編號，不同代表使用者剛好改過，這次不刪。"""
    await collection.delete_one(
        {"user_id": user_id, id_field: item_id, "calendar_event_id": event_id}, session=session,
    )


async def read_items(collection, user_id: str, session: Optional[AsyncClientSession] = None) -> list[dict]:
    docs = await collection.find({"user_id": user_id}, session=session).to_list(length=None)
    # _id 是 MongoDB 的 ObjectId，不能轉成 JSON
    for doc in docs:
        doc.pop("_id", None)
    return docs
