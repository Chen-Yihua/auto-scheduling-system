"""
同步一個使用者在一個連結帳號（GitHub、Jira、Moodle）的項目，並記下同步結果；也負責平台項目在資料庫的讀寫。
定時同步、立即同步、連結帳號後的同步都呼叫 sync_account。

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
from platforms.base import PlatformAdapter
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


class _AccountChanged(Exception):
    """寫帳號文件時帳號已變更；丟出去讓交易撤銷前面寫入的項目。"""


def _now() -> datetime:
    # MongoDB 只存到毫秒；先截掉，比對開始時間時才不會因為存進去被截斷而判斷錯
    now = datetime.now(timezone.utc)
    return now.replace(microsecond=now.microsecond // 1000 * 1000)


def _link_filter(link_id: Optional[str]) -> dict:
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
        written: list[dict] = []
        if items is not None:
            written = await upsert_items(platform.collection, user_id, ID_FIELD, items, now, platform, session)
            await delete_missing_items(
                platform.collection, user_id, ID_FIELD, [i[ID_FIELD] for i in written], session,
            )
            sync_result = {"last_sync_error_code": None, "last_synced_at": now}
        else:
            assert fetch_error is not None
            sync_result = {"last_sync_error_code": fetch_error_code(fetch_error)}

        # 帳號文件最後才寫：前面寫項目期間，交易外的重新連結、刪除帳號不會被擋住，
        # 這裡寫入時才衝突、重跑，重跑時第一步就回「帳號已變更」
        updated = await accounts.update_one(
            {"_id": account_id, **_link_filter(link_id)},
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
        return SyncResult(SyncOutcome.SUCCEEDED, items=written, synced_at=now)

    try:
        return await database.run_transaction(write)
    except _AccountChanged:
        return SyncResult(SyncOutcome.ACCOUNT_CHANGED)


async def sync_account(platform: PlatformAdapter, user_id: str) -> SyncResult:
    """
    即時抓資料並寫進資料庫，回傳這次同步的結果。抓取失敗時不動項目，只記下 error_code；
    要不要退回舊資料由呼叫端決定。資料庫的例外與憑證解密以外的例外會往外丟。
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

    return await _write_in_transaction(platform, user_id, account_id, link_id, started_at, items, fetch_error)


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


async def delete_missing_items(
    collection, user_id: str, id_field: str, current_ids: list, session: Optional[AsyncClientSession] = None,
) -> None:
    """清掉平台上已不存在的項目，否則畫面會一直顯示早就被刪掉的項目。"""
    await collection.delete_many({"user_id": user_id, id_field: {"$nin": current_ids}}, session=session)


async def read_items(collection, user_id: str) -> list[dict]:
    docs = await collection.find({"user_id": user_id}).to_list(length=None)
    # _id 是 MongoDB 的 ObjectId，不能轉成 JSON
    for doc in docs:
        doc.pop("_id", None)
    return docs
