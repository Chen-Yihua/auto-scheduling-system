"""run_transaction：多筆寫入一起成功或一起不寫入，遇到衝突重跑有時間上限（用測試資料庫）。"""
import pytest
from pymongo.errors import PyMongoError

from core import database


def _transient_error():
    error = PyMongoError("write conflict")
    error._add_error_label("TransientTransactionError")
    return error


@pytest.mark.asyncio
async def test_stage_transactions_ac25_conflicts_that_never_end_time_out_and_leave_nothing_written(monkeypatch):
    """stage-transactions AC25：交易寫入一筆後一直遇到暫時性的錯誤 → 超過時間上限丟 PyMongoError，寫入的那一筆沒有留下。"""
    monkeypatch.setattr(database, "TRANSACTION_TIMEOUT_SECONDS", 0.5)
    attempts = []

    async def write_then_conflict(session):
        attempts.append(True)
        await database.get_db().manual_tasks.insert_one({"_id": "ac25-doc", "user_id": "u"}, session=session)
        raise _transient_error()

    with pytest.raises(PyMongoError):
        await database.run_transaction(write_then_conflict)

    assert len(attempts) > 1  # 有重跑，不是第一次就放棄
    assert await database.get_db().manual_tasks.find_one({"_id": "ac25-doc"}) is None


@pytest.mark.asyncio
async def test_stage_transactions_run_transaction_commits_all_writes_and_returns_result():
    """stage-transactions 需求 1～6：callback 裡的寫入一起提交，回傳 callback 的結果。"""
    async def write_two(session):
        collection = database.get_db().manual_tasks
        await collection.insert_one({"_id": "tx-a", "user_id": "u"}, session=session)
        await collection.insert_one({"_id": "tx-b", "user_id": "u"}, session=session)
        return "done"

    assert await database.run_transaction(write_two) == "done"
    assert await database.get_db().manual_tasks.count_documents({"_id": {"$in": ["tx-a", "tx-b"]}}) == 2


@pytest.mark.asyncio
async def test_stage_transactions_run_transaction_retries_transient_error_then_succeeds():
    """stage-transactions 需求 9：暫時性的錯誤（例如寫入衝突）整個 callback 重跑；第一次寫入的資料不會留下重複。"""
    attempts = []

    async def conflict_once(session):
        attempts.append(True)
        await database.get_db().manual_tasks.insert_one({"_id": "retry-doc", "user_id": "u"}, session=session)
        if len(attempts) == 1:
            raise _transient_error()

    await database.run_transaction(conflict_once)

    assert len(attempts) == 2
    assert await database.get_db().manual_tasks.count_documents({"_id": "retry-doc"}) == 1
