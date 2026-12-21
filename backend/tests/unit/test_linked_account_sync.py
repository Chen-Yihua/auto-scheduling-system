"""platforms/linked_account_sync.py：一個帳號一次同步的結果種類，以及同一帳號同時有兩次同步時以誰為準。"""
import asyncio
from datetime import datetime, timezone

import pytest
from pymongo.errors import PyMongoError

import platforms.linked_account_sync as linked_account_sync
from core import database
from core.database import db
from crud.schedulable_items import set_done, update_scheduling_fields
from platforms.linked_account_sync import SyncOutcome, sync_account
from platforms.github import GITHUB
from platforms.platform_fetch_retry import NonRetryableError
from tests.unit.sync_fakes import (
    ACCOUNT_ID,
    PAST,
    USER,
    ControlledFetch,
    PausingCollection,
    account,
    item,
    items_by_id,
    link_github,
    start_after,
)


@pytest.fixture
def fetch(monkeypatch) -> ControlledFetch:
    controlled = ControlledFetch()
    monkeypatch.setattr(GITHUB, "fetch_items", controlled)
    return controlled


@pytest.fixture
def pausing_items(monkeypatch) -> PausingCollection:
    collection = PausingCollection(db.github_issues)
    monkeypatch.setattr(db, "github_issues", collection)
    return collection


@pytest.fixture
def pausing_accounts(monkeypatch) -> PausingCollection:
    collection = PausingCollection(db.linkedAccounts)
    monkeypatch.setattr(db, "linkedAccounts", collection)
    return collection


async def _run_alone(fetch: ControlledFetch, result):
    _, gate = fetch.plan(result)
    gate.set()
    return await sync_account(GITHUB, USER)


# ---------- 單次同步 ----------

@pytest.mark.asyncio
async def test_success_writes_items_and_sync_result(fetch):
    """抓取成功 → 寫入項目、記下成功時間、清掉之前的錯誤。"""
    await link_github(last_sync_error_code="REAUTH_REQUIRED")
    await db.github_issues.insert_one({"id": 9, "platform_title": "平台上已刪除", "user_id": USER})

    result = await _run_alone(fetch, [item(1, "a")])

    assert result.outcome is SyncOutcome.SUCCEEDED
    assert [i["platform_title"] for i in result.items] == ["a"]
    assert await items_by_id() == {1: "a"}
    doc = await account()
    assert doc is not None
    assert doc["last_synced_at"] == result.synced_at
    assert doc["last_sync_error_code"] is None
    assert "sync_lock_owner" not in doc and "sync_lock_until" not in doc


@pytest.mark.asyncio
async def test_fetch_failure_records_error_code_and_keeps_items(fetch):
    """AC9：重試後仍失敗 → 項目維持原樣，只記下 error_code，last_synced_at 不變。"""
    await link_github(last_synced_at=PAST)
    await db.github_issues.insert_one({"id": 9, "platform_title": "舊資料", "user_id": USER})

    result = await _run_alone(fetch, NonRetryableError("401", error_code="REAUTH_REQUIRED"))

    assert result.outcome is SyncOutcome.FAILED
    assert result.error_code == "REAUTH_REQUIRED"
    assert await items_by_id() == {9: "舊資料"}
    doc = await account()
    assert doc is not None
    assert doc["last_sync_error_code"] == "REAUTH_REQUIRED"
    assert doc["last_synced_at"] == PAST


@pytest.mark.asyncio
async def test_undecryptable_credentials_write_nothing(fetch):
    """需求 27a：憑證解不開 → 不抓資料、不寫任何同步欄位。"""
    await link_github(apiKey="not-actually-encrypted", last_sync_error_code="UPSTREAM_ERROR")
    before = await account()

    result = await sync_account(GITHUB, USER)

    assert result.outcome is SyncOutcome.UNDECRYPTABLE
    assert await account() == before


@pytest.mark.asyncio
async def test_incomplete_credentials_write_nothing():
    """憑證資料不完整（沒有 apiKey）→ 回傳「憑證資料不完整」，不寫任何同步欄位。"""
    await link_github(apiKey="")
    before = await account()

    result = await sync_account(GITHUB, USER)

    assert result.outcome is SyncOutcome.INCOMPLETE_CREDENTIALS
    assert await account() == before


# ---------- 兩次同步：比較晚開始的為準 ----------

@pytest.mark.asyncio
async def test_earlier_sync_finishing_later_is_superseded(fetch):
    """AC46、AC47、AC48：先開始的同步比較晚寫入時被取代：項目、同步結果、開始時間都是後開始那次的，後開始那次新增的項目還在。"""
    await link_github()
    a_entered, a_gate = fetch.plan([item(1, "A only"), item(2, "shared from A")])
    a = asyncio.create_task(sync_account(GITHUB, USER))
    b_entered, b_gate = fetch.plan([item(2, "shared from B"), item(3, "B only")])
    b = await start_after(a_entered, sync_account(GITHUB, USER))
    await b_entered.wait()

    b_gate.set()
    b_result = await b
    after_b = await account()
    a_gate.set()
    a_result = await a

    assert b_result.outcome is SyncOutcome.SUCCEEDED
    assert a_result.outcome is SyncOutcome.SUPERSEDED
    assert await items_by_id() == {2: "shared from B", 3: "B only"}
    doc = await account()
    assert doc is not None and after_b is not None
    assert doc["last_synced_at"] == b_result.synced_at
    assert doc["sync_started_at"] == after_b["sync_started_at"]


# ---------- 帳號連結在同步途中變更 ----------

@pytest.mark.asyncio
async def test_account_deleted_during_fetch_writes_nothing(fetch):
    """AC54：抓資料期間帳號連結被刪除 → 不寫項目、不寫同步結果，也不會重新建出帳號文件。"""
    await link_github()
    entered, gate = fetch.plan([item(1, "a")])
    task = asyncio.create_task(sync_account(GITHUB, USER))
    await entered.wait()
    await db.linkedAccounts.delete_one({"_id": ACCOUNT_ID})
    gate.set()
    result = await task

    assert result.outcome is SyncOutcome.ACCOUNT_CHANGED
    assert await items_by_id() == {}
    assert await account() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("original_link_id", ["link-1", None], ids=["with-link-id", "legacy-without-link-id"])
async def test_relinked_during_fetch_writes_nothing(fetch, original_link_id):
    """AC55：抓資料期間重新連結或更新憑證（link_id 換掉）→ 項目與同步結果都不變；上線前建立、沒有 link_id 的帳號也一樣。"""
    await link_github(link_id=original_link_id, last_synced_at=PAST)
    await db.github_issues.insert_one({"id": 9, "platform_title": "舊", "user_id": USER})
    entered, gate = fetch.plan([item(1, "新")])
    task = asyncio.create_task(sync_account(GITHUB, USER))
    await entered.wait()
    await db.linkedAccounts.update_one({"_id": ACCOUNT_ID}, {"$set": {"link_id": "link-2"}})
    gate.set()
    result = await task

    assert result.outcome is SyncOutcome.ACCOUNT_CHANGED
    assert await items_by_id() == {9: "舊"}
    doc = await account()
    assert doc is not None
    assert doc["last_synced_at"] == PAST
    assert "last_sync_error_code" not in doc


# ---------- sync-transactions：寫入一起成功或一起不寫入 ----------

SYNC_FIELDS = ("sync_started_at", "last_synced_at", "last_sync_error_code")
STARTED = datetime(2026, 1, 1, tzinfo=timezone.utc)


async def _link_with_sync_result() -> None:
    await link_github(last_synced_at=PAST, last_sync_error_code="UPSTREAM_ERROR", sync_started_at=STARTED)


async def _seed_x_and_y() -> dict:
    await db.github_issues.insert_many([
        {"id": 8, "platform_title": "X", "user_id": USER, "priority": "High"},
        {"id": 9, "platform_title": "Y", "user_id": USER, "priority": "Low"},
    ])
    return await _items_snapshot()


async def _items_snapshot() -> dict:
    return {d["id"]: d for d in await db.github_issues.find({"user_id": USER}).to_list(length=None)}


def _sync_fields(doc: dict) -> dict:
    return {name: doc.get(name, "missing") for name in SYNC_FIELDS}


@pytest.mark.asyncio
async def test_sync_transactions_ac1_relinked_while_writing_items_leaves_items_and_result_unchanged(fetch, pausing_items):
    """sync-transactions AC1：寫入項目期間重新連結 → 回帳號已變更；項目與三個同步欄位都和同步前相同，重新連結不用等同步結束。"""
    await _link_with_sync_result()
    before_items = await _seed_x_and_y()
    before = await account()
    assert before is not None
    reached, release = pausing_items.pause_after_bulk_write()
    _, gate = fetch.plan([item(9, "Y 新標題"), item(10, "Z")])
    gate.set()
    task = asyncio.create_task(sync_account(GITHUB, USER))
    await reached.wait()
    await asyncio.wait_for(db.linkedAccounts.update_one({"_id": ACCOUNT_ID}, {"$set": {"link_id": "link-2"}}), timeout=2)
    release.set()
    result = await task

    assert result.outcome is SyncOutcome.ACCOUNT_CHANGED
    assert await _items_snapshot() == before_items
    doc = await account()
    assert doc is not None
    assert _sync_fields(doc) == _sync_fields(before)
    assert doc["link_id"] == "link-2"


@pytest.mark.asyncio
async def test_sync_transactions_ac2_account_deleted_while_writing_items_leaves_items_unchanged(fetch, pausing_items):
    """sync-transactions AC2：寫入項目期間帳號被刪除 → 回帳號已變更；項目仍是 X、Y，Z 不存在，也不會重新建出帳號文件。"""
    await _link_with_sync_result()
    before_items = await _seed_x_and_y()
    reached, release = pausing_items.pause_after_bulk_write()
    _, gate = fetch.plan([item(9, "Y 新標題"), item(10, "Z")])
    gate.set()
    task = asyncio.create_task(sync_account(GITHUB, USER))
    await reached.wait()
    await asyncio.wait_for(db.linkedAccounts.delete_one({"_id": ACCOUNT_ID}), timeout=2)
    release.set()
    result = await task

    assert result.outcome is SyncOutcome.ACCOUNT_CHANGED
    assert await _items_snapshot() == before_items
    assert 10 not in await items_by_id()
    assert await account() is None


@pytest.mark.asyncio
async def test_sync_transactions_ac3_database_error_while_deleting_leaves_items_and_result_unchanged(fetch, monkeypatch):
    """sync-transactions AC3：刪除已不存在的項目時資料庫出錯 → 丟 PyMongoError；項目、同步欄位都和同步前相同，Z 不存在。"""
    await _link_with_sync_result()
    before_items = await _seed_x_and_y()
    before = await account()
    assert before is not None

    async def failing_delete(*args, **kwargs):
        raise PyMongoError("delete failed")

    monkeypatch.setattr(linked_account_sync, "delete_missing_items", failing_delete)

    with pytest.raises(PyMongoError):
        await _run_alone(fetch, [item(9, "Y 新標題"), item(10, "Z")])

    assert await _items_snapshot() == before_items
    assert 10 not in await items_by_id()
    doc = await account()
    assert doc is not None
    assert _sync_fields(doc) == _sync_fields(before)


@pytest.mark.asyncio
async def test_sync_transactions_ac4_fetch_failure_then_relinked_writes_no_error_code(fetch, pausing_accounts):
    """sync-transactions AC4：抓取失敗、交易寫帳號前帳號被重新連結 → 回帳號已變更；last_sync_error_code 與 sync_started_at 不變。"""
    await _link_with_sync_result()
    before = await account()
    assert before is not None
    reached, release = pausing_accounts.pause_before_sync_write()
    _, gate = fetch.plan(NonRetryableError("401", error_code="REAUTH_REQUIRED"))
    gate.set()
    task = asyncio.create_task(sync_account(GITHUB, USER))
    await reached.wait()
    await asyncio.wait_for(db.linkedAccounts.update_one({"_id": ACCOUNT_ID}, {"$set": {"link_id": "link-2"}}), timeout=2)
    release.set()
    result = await task

    assert result.outcome is SyncOutcome.ACCOUNT_CHANGED
    doc = await account()
    assert doc is not None
    assert _sync_fields(doc) == _sync_fields(before)


@pytest.mark.asyncio
async def test_sync_transactions_ac5_relink_arriving_after_account_write_waits_for_commit(fetch, pausing_accounts):
    """sync-transactions AC5：同步已寫入帳號文件、還沒提交時才到的重新連結等同步提交後才寫入；同步的項目與結果保留，最後 link_id 是新的值。"""
    await link_github()
    reached, release = pausing_accounts.pause_after_sync_write()
    _, gate = fetch.plan([item(1, "a")])
    gate.set()
    sync = asyncio.create_task(sync_account(GITHUB, USER))
    await reached.wait()
    relink = asyncio.create_task(db.linkedAccounts.update_one({"_id": ACCOUNT_ID}, {"$set": {"link_id": "link-2"}}))
    await asyncio.sleep(0.3)

    assert not relink.done()

    release.set()
    result = await sync
    await asyncio.wait_for(relink, timeout=10)

    assert result.outcome is SyncOutcome.SUCCEEDED
    assert await items_by_id() == {1: "a"}
    doc = await account()
    assert doc is not None
    assert doc["link_id"] == "link-2"
    assert doc["last_synced_at"] == result.synced_at


# ---------- sync-transactions：同時有兩次同步 ----------

@pytest.mark.asyncio
async def test_sync_transactions_ac6_earlier_sync_resuming_after_later_one_committed_is_superseded(fetch, pausing_items):
    """sync-transactions AC6：S1 讀完帳號、寫入前停住，S2 寫入並提交，S1 再繼續 → S1 被取代；項目與同步結果都是 S2 的，沒有 S1 獨有的項目。"""
    await link_github()
    reached, release = pausing_items.pause_before_bulk_write()
    s1_entered, s1_gate = fetch.plan([item(1, "S1 only"), item(2, "shared from S1")])
    s1 = asyncio.create_task(sync_account(GITHUB, USER))
    s2_entered, s2_gate = fetch.plan([item(2, "shared from S2"), item(3, "S2 only")])
    s2 = await start_after(s1_entered, sync_account(GITHUB, USER))
    await s2_entered.wait()

    s1_gate.set()
    await reached.wait()
    s2_gate.set()
    s2_result = await s2
    release.set()
    s1_result = await s1

    assert s2_result.outcome is SyncOutcome.SUCCEEDED
    assert s1_result.outcome is SyncOutcome.SUPERSEDED
    assert await items_by_id() == {2: "shared from S2", 3: "S2 only"}
    doc = await account()
    assert doc is not None
    assert doc["last_synced_at"] == s2_result.synced_at


@pytest.mark.asyncio
async def test_sync_transactions_ac7_earlier_sync_retries_after_conflict_and_is_superseded(fetch, pausing_accounts):
    """sync-transactions AC7：S2 寫完項目、寫帳號前停住；S1 寫入時衝突重跑，重跑時等 S2 提交 → S1 被取代；項目與同步結果是 S2 的完整結果。"""
    await link_github()
    s2_reached, s2_release = pausing_accounts.pause_before_sync_write()
    s1_entered, s1_gate = fetch.plan([item(1, "S1 only"), item(2, "shared from S1")])
    s1 = asyncio.create_task(sync_account(GITHUB, USER))
    s2_entered, s2_gate = fetch.plan([item(2, "shared from S2"), item(3, "S2 only")])
    s2 = await start_after(s1_entered, sync_account(GITHUB, USER))
    s2_done, s1_retried = asyncio.Event(), asyncio.Event()
    s2.add_done_callback(lambda _: s2_done.set())
    await s2_entered.wait()
    s2_gate.set()
    await s2_reached.wait()

    async def wait_for_s2_on_retry():
        s1_retried.set()
        await asyncio.wait_for(s2_done.wait(), timeout=10)

    # 這個之後第 1 次讀帳號是 S1 的第一次嘗試，第 2 次是 S1 因衝突重跑
    pausing_accounts.on_transaction_read(2, wait_for_s2_on_retry)
    s1_gate.set()
    await asyncio.wait_for(s1_retried.wait(), timeout=10)
    s2_release.set()
    s2_result, s1_result = await asyncio.gather(s2, s1)

    assert s2_result.outcome is SyncOutcome.SUCCEEDED
    assert s1_result.outcome is SyncOutcome.SUPERSEDED
    assert await items_by_id() == {2: "shared from S2", 3: "S2 only"}
    doc = await account()
    assert doc is not None
    assert doc["last_synced_at"] == s2_result.synced_at


# ---------- sync-transactions：技術保證 ----------

@pytest.mark.asyncio
async def test_sync_transactions_ac10_legacy_lock_fields_do_not_block_and_are_removed(fetch):
    """sync-transactions AC10：帳號上有別人的、還沒過期的舊鎖欄位 → 同步照常寫入，寫完後兩個欄位不存在。"""
    await link_github(sync_lock_owner="someone-else", sync_lock_until=datetime(2099, 1, 1, tzinfo=timezone.utc))

    result = await _run_alone(fetch, [item(1, "a")])

    assert result.outcome is SyncOutcome.SUCCEEDED
    assert await items_by_id() == {1: "a"}
    doc = await account()
    assert doc is not None
    assert "sync_lock_owner" not in doc and "sync_lock_until" not in doc


@pytest.mark.asyncio
async def test_sync_transactions_ac11_user_change_before_batch_write_is_kept_after_retry(fetch, pausing_items, pausing_accounts):
    """sync-transactions AC11：同步讀完帳號、批次寫入前，使用者把 Y 的 priority 改成 High、platform_completed_at 設成某時間 → 同步重跑；Y 的 priority 是 High，platform_completed_at 是使用者寫的值（需求 9：依資料庫既有值決定的欄位用交易內讀到的），其他平台欄位是這次抓到的值。"""
    await link_github()
    await db.github_issues.insert_one({
        "id": 9, "platform_title": "Y 舊標題", "user_id": USER, "priority": "Low", "platform_completed_at": None,
    })
    reached, release = pausing_items.pause_before_bulk_write()
    retried = asyncio.Event()
    # 第 1 次讀帳號是第一次嘗試，第 2 次是重跑
    pausing_accounts.on_transaction_read(2, _set_event(retried))
    # 平台已完成、沒給完成時間：完成時間保留資料庫已有的值
    _, gate = fetch.plan([{**item(9, "Y 新標題"), "platform_status": "closed", "platform_completed_at": None}])
    gate.set()
    task = asyncio.create_task(sync_account(GITHUB, USER))
    await reached.wait()
    completed_at = datetime(2026, 6, 1, tzinfo=timezone.utc)
    await asyncio.wait_for(
        update_scheduling_fields(USER, "github:9", {"priority": "High", "platform_completed_at": completed_at}),
        timeout=2,
    )
    release.set()
    result = await task

    assert result.outcome is SyncOutcome.SUCCEEDED
    assert retried.is_set()
    doc = await db.github_issues.find_one({"id": 9, "user_id": USER})
    assert doc is not None
    assert doc["priority"] == "High"
    assert doc["platform_completed_at"] == completed_at
    assert doc["platform_title"] == "Y 新標題"


def _set_event(event: asyncio.Event):
    async def action():
        event.set()
    return action


@pytest.mark.asyncio
async def test_sync_transactions_ac12_endless_conflicts_time_out_and_write_nothing(fetch, monkeypatch):
    """sync-transactions AC12：交易一直遇到暫時性錯誤、超過時間上限 → 丟 PyMongoError；項目與同步欄位都不變。"""
    monkeypatch.setattr(database, "TRANSACTION_TIMEOUT_SECONDS", 0.5)
    await _link_with_sync_result()
    before_items = await _seed_x_and_y()
    before = await account()
    assert before is not None

    async def endless_conflict(*args, **kwargs):
        error = PyMongoError("write conflict")
        error._add_error_label("TransientTransactionError")
        raise error

    monkeypatch.setattr(linked_account_sync, "delete_missing_items", endless_conflict)

    with pytest.raises(PyMongoError):
        await _run_alone(fetch, [item(9, "Y 新標題"), item(10, "Z")])

    assert await _items_snapshot() == before_items
    doc = await account()
    assert doc is not None
    assert _sync_fields(doc) == _sync_fields(before)


@pytest.mark.asyncio
async def test_sync_transactions_ac14_user_marking_done_waits_for_sync_commit(fetch, pausing_items):
    """sync-transactions AC14：同步寫入 Y 之後、提交前，使用者把 Y 標記完成 → 等同步提交後才寫入；Y 是已完成，平台欄位是同步抓到的值。"""
    await link_github()
    await db.github_issues.insert_one({"id": 9, "platform_title": "Y 舊標題", "user_id": USER})
    reached, release = pausing_items.pause_after_bulk_write()
    _, gate = fetch.plan([item(9, "Y 新標題")])
    gate.set()
    sync = asyncio.create_task(sync_account(GITHUB, USER))
    await reached.wait()
    mark_done = asyncio.create_task(set_done(USER, "github:9", True))
    await asyncio.sleep(0.3)

    assert not mark_done.done()

    release.set()
    result = await sync
    await asyncio.wait_for(mark_done, timeout=10)

    assert result.outcome is SyncOutcome.SUCCEEDED
    doc = await db.github_issues.find_one({"id": 9, "user_id": USER})
    assert doc is not None
    assert doc["done"] is True
    assert doc["platform_title"] == "Y 新標題"
