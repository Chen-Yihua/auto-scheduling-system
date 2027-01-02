import pytest

import crud.google_tokens as google_tokens
from core.credential_crypto import decrypt_secret, encrypt_secret
from core.database import db


@pytest.mark.asyncio
async def test_is_google_calendar_connected_true_when_token_stored():
    """資料庫有存 access token → 已連接（True）。"""
    await db.googleCalendarTokens.insert_one({"_id": "uid123", "access_token": "valid-token"})

    assert await google_tokens.is_google_calendar_connected("uid123") is True


@pytest.mark.asyncio
async def test_is_google_calendar_connected_false_when_no_doc():
    """資料庫沒有這筆資料 → 未連接（False）。"""
    assert await google_tokens.is_google_calendar_connected("uid123") is False


@pytest.mark.asyncio
async def test_is_google_calendar_connected_false_when_doc_has_no_access_token():
    """有這筆資料但 access_token 是空的（理論上不該發生）→ 也當作未連接。"""
    await db.googleCalendarTokens.insert_one({"_id": "uid123", "access_token": None})

    assert await google_tokens.is_google_calendar_connected("uid123") is False


# ========== save_google_calendar_token ==========

@pytest.mark.asyncio
async def test_save_google_calendar_token_stores_encrypted_tokens():
    """儲存 Google token：access token 和 refresh token 都加密後才寫進資料庫。"""
    await google_tokens.save_google_calendar_token("uid123", "access-tok", "refresh-tok")

    saved = await db.googleCalendarTokens.find_one({"_id": "uid123"})
    assert saved is not None
    assert saved["access_token"] != "access-tok"
    assert saved["refresh_token"] != "refresh-tok"
    assert decrypt_secret(saved["access_token"]) == "access-tok"
    assert decrypt_secret(saved["refresh_token"]) == "refresh-tok"


@pytest.mark.asyncio
async def test_save_google_calendar_token_without_refresh_token():
    """Google 沒給 refresh token（使用者之前已授權過）→ 存 None，不會拿 None 去加密而炸掉。"""
    await google_tokens.save_google_calendar_token("uid123", "access-tok", None)

    saved = await db.googleCalendarTokens.find_one({"_id": "uid123"})
    assert saved is not None
    assert saved["refresh_token"] is None


# ========== get_google_calendar_token ==========

@pytest.mark.asyncio
async def test_get_google_calendar_token_returns_decrypted_token():
    """資料庫存的是密文 → 回傳解密後的 access token。"""
    await db.googleCalendarTokens.insert_one({"_id": "uid123", "access_token": encrypt_secret("access-tok")})

    assert await google_tokens.get_google_calendar_token("uid123") == "access-tok"


@pytest.mark.asyncio
async def test_get_google_calendar_token_returns_none_when_not_connected():
    """還沒連接 → 回傳 None，由呼叫端決定怎麼處理。"""
    assert await google_tokens.get_google_calendar_token("uid123") is None


# ========== 有條件的換新寫入與刪除（issue-249-refresh-during-reconnect AC7） ==========

async def _store_for_refresh() -> dict:
    doc = {"_id": "uid123", "access_token": encrypt_secret("a"), "refresh_token": encrypt_secret("r")}
    await db.googleCalendarTokens.insert_one(doc)
    return doc


@pytest.mark.asyncio
async def test_issue_249_ac7_conditional_update_and_delete_skip_when_cipher_differs():
    """issue-249-refresh-during-reconnect AC7：refresh token 密文不相符時，不寫入、不刪除。"""
    doc = await _store_for_refresh()

    assert await google_tokens.update_google_calendar_token("uid123", encrypt_secret("r"), "x", None) is False
    assert await google_tokens.delete_google_calendar_token("uid123", encrypt_secret("r")) is False
    assert await db.googleCalendarTokens.find_one({"_id": "uid123"}) == doc


@pytest.mark.asyncio
async def test_issue_249_ac7_conditional_update_and_delete_apply_when_cipher_matches():
    """issue-249-refresh-during-reconnect AC7：用讀出的密文時，寫入與刪除都成功。"""
    doc = await _store_for_refresh()

    assert await google_tokens.update_google_calendar_token("uid123", doc["refresh_token"], "x", None) is True
    saved = await db.googleCalendarTokens.find_one({"_id": "uid123"})
    assert saved is not None
    assert decrypt_secret(saved["access_token"]) == "x"
    assert saved["refresh_token"] == doc["refresh_token"]
    assert await google_tokens.delete_google_calendar_token("uid123", doc["refresh_token"]) is True
    assert await db.googleCalendarTokens.find_one({"_id": "uid123"}) is None
