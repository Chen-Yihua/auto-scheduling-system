import os
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

import pymongo
from pymongo import AsyncMongoClient
from pymongo.asynchronous.client_session import AsyncClientSession
from pymongo.asynchronous.database import AsyncDatabase

MONGO_URI = os.getenv("MONGO_URI", "mongodb://localhost:27017")
DB_NAME   = os.getenv("MONGO_DB",  "auto_scheduling_db")

# 連線在 app 啟動（main.py 的 lifespan）時才建立、關閉時釋放；import 時不連線，測試才不會連到真的 MongoDB
client: AsyncMongoClient | None = None
db: Any = None
_owns_client = False


def get_db() -> AsyncDatabase:
    """目前的資料庫。測試會把 db 換成記憶體資料庫，所以每次呼叫都重新讀 db，不能在 import 時存起來。"""
    if db is None:
        raise RuntimeError("資料庫還沒連線：要在 app 啟動後才能使用")
    return db


# 交易遇到衝突時整個重跑的時間上限（秒）；不用 pymongo 預設的 120 秒，HTTP 請求不該等那麼久（ADR 0008）
TRANSACTION_TIMEOUT_SECONDS = 10

T = TypeVar("T")


async def run_transaction(callback: Callable[[AsyncClientSession], Awaitable[T]]) -> T:
    """
    在一個交易裡執行 callback，回傳它的結果；callback 丟例外時交易撤銷，例外照舊往外丟。

    遇到暫時性的錯誤（例如寫入衝突）時整個 callback 會重跑，所以裡面只放資料庫讀寫與檢查，
    不能呼叫 Gemini、Google 這類外部服務（ADR 0008）。callback 裡每一次讀寫都要帶它收到的 session。
    重跑超過 TRANSACTION_TIMEOUT_SECONDS 時丟逾時的 PyMongoError，什麼都不寫入。
    """
    async with get_db().client.start_session() as session:
        with pymongo.timeout(TRANSACTION_TIMEOUT_SECONDS):
            return await session.with_transaction(callback)


async def open_database() -> None:
    global client, db, _owns_client
    # 測試已經換成記憶體資料庫時保留它，不另外連線
    if db is not None:
        return
    # MongoDB 的日期只存 UTC、不存時區；不設 tz_aware 讀出的 datetime 不帶時區，回應序列化時就沒有 Z
    client = AsyncMongoClient(MONGO_URI, tz_aware=True)
    db = client[DB_NAME]
    _owns_client = True


async def close_database() -> None:
    """只關自己建立的連線；測試換進來的記憶體資料庫由測試自己關。"""
    global client, db, _owns_client
    if client is not None and _owns_client:
        await client.close()
        client = None
        db = None
        _owns_client = False


async def ensure_indexes() -> None:
    """替常用查詢欄位建立索引，避免資料量變大後全表掃描。"""
    database = get_db()
    # 查單筆帳號用 _id（"{clerk_id}_{platform}"），這個索引給「列出使用者所有帳號」用
    await database.linkedAccounts.create_index("clerk_id")

    await database.manual_tasks.create_index("user_id")
    # 防止同一次建立請求重送時產生重複任務；沒帶 key 的任務不受限制
    await database.manual_tasks.create_index(
        [("user_id", 1), ("idempotency_key", 1)],
        unique=True,
        partialFilterExpression={"idempotency_key": {"$type": "string"}},
    )
    # 查主任務底下的子任務
    await database.manual_tasks.create_index([("user_id", 1), ("parent_id", 1)])

    # unique：同一使用者同時同步兩次時，資料庫才會擋下重複的項目
    # 在函式內 import 以避免循環 import
    from platforms import PLATFORMS
    for platform in PLATFORMS.values():
        await platform.collection.create_index([("user_id", 1), ("id", 1)], unique=True)
