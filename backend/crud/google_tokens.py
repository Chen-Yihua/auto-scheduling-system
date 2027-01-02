"""使用者 Google Calendar 授權 token 的存取，token 一律加密後存入。"""
from datetime import datetime, timezone

from core.credential_crypto import encrypt_secret, decrypt_secret
from core import database


async def save_google_calendar_token(clerk_id: str, access_token: str, refresh_token: str | None):
    doc = {
        "_id": clerk_id,
        "clerk_id": clerk_id,
        "access_token": encrypt_secret(access_token),
        "refresh_token": encrypt_secret(refresh_token) if refresh_token else None,
        "created_at": datetime.now(timezone.utc),
        "status": "connected",
    }
    await database.get_db().googleCalendarTokens.update_one({"_id": clerk_id}, {"$set": doc}, upsert=True)


async def update_google_calendar_token(
    clerk_id: str, expected_refresh_token: str, access_token: str, new_refresh_token: str | None
) -> bool:
    """換新後寫入。只在資料庫的 refresh token 密文還是 expected_refresh_token 時寫；回傳有沒有寫到。

    new_refresh_token 是 None 時不動 refresh token。
    不用明文重新加密來比對：同一個值每次加密的結果不同，所以傳入讀出的密文。
    """
    fields = {"access_token": encrypt_secret(access_token), "updated_at": datetime.now(timezone.utc)}
    if new_refresh_token:
        fields["refresh_token"] = encrypt_secret(new_refresh_token)
    result = await database.get_db().googleCalendarTokens.update_one(
        {"_id": clerk_id, "refresh_token": expected_refresh_token}, {"$set": fields}
    )
    return result.matched_count == 1


async def delete_google_calendar_token(clerk_id: str, expected_refresh_token: str) -> bool:
    """只在資料庫的 refresh token 密文還是 expected_refresh_token 時刪；回傳有沒有刪到。"""
    result = await database.get_db().googleCalendarTokens.delete_one(
        {"_id": clerk_id, "refresh_token": expected_refresh_token}
    )
    return result.deleted_count == 1


async def get_google_token_doc(clerk_id: str) -> dict | None:
    """未解密的 token 文件。"""
    return await database.get_db().googleCalendarTokens.find_one({"_id": clerk_id})


async def is_google_calendar_connected(clerk_id: str) -> bool:
    doc = await database.get_db().googleCalendarTokens.find_one({"_id": clerk_id})
    return bool(doc and doc.get("access_token"))


async def get_google_calendar_token(clerk_id: str) -> str | None:
    """解密後的 access_token；還沒連接時回傳 None。"""
    doc = await database.get_db().googleCalendarTokens.find_one({"_id": clerk_id})
    if not doc or not doc.get("access_token"):
        return None
    return decrypt_secret(doc["access_token"])

