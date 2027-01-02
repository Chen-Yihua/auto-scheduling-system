"""services/google/oauth.py：用 refresh_token 向 Google 換新 access_token。"""
import asyncio
import json
import logging

import httpx
import pytest
from pymongo.errors import PyMongoError

import services.google.oauth as google_oauth
from core.credential_crypto import decrypt_secret, encrypt_secret
from core.database import db
from crud.google_tokens import save_google_calendar_token
from core.errors import status_for_error_code
from core.errors import AppError, ConfigurationError, ExternalServiceError, ReauthRequiredError
from tests.http_mock import mock_http

USER = "uid123"


async def _store_tokens(refresh_token: str | None = "valid-rt", access_token: str = "old-access") -> dict:
    doc = {"_id": USER, "access_token": encrypt_secret(access_token)}
    if refresh_token is not None:
        doc["refresh_token"] = encrypt_secret(refresh_token)
    await db.googleCalendarTokens.insert_one(doc)
    return doc


async def _stored() -> dict | None:
    return await db.googleCalendarTokens.find_one({"_id": USER})


@pytest.mark.asyncio
async def test_refresh_google_token_logs_info_on_success(monkeypatch, caplog):
    """換新 token 成功 → 回傳新 token、加密寫回資料庫，並用 logging 記下 info 訊息。"""
    await _store_tokens(refresh_token="old-refresh-token")
    requests = mock_http(monkeypatch, httpx.Response(200, json={"access_token": "new-token"}))

    with caplog.at_level(logging.INFO, logger="services.google.oauth"):
        token = await google_oauth.refresh_google_calendar_token(USER)

    assert token == "new-token"
    sent = dict(httpx.QueryParams(requests[0].content.decode()))
    assert sent["refresh_token"] == "old-refresh-token"  # 送給 Google 的是解密後的明文
    assert sent["grant_type"] == "refresh_token"
    stored = await _stored()
    assert stored is not None
    assert decrypt_secret(stored["access_token"]) == "new-token"
    # Google 沒回新的 refresh_token 時沿用舊的
    assert decrypt_secret(stored["refresh_token"]) == "old-refresh-token"
    assert any(
        "Refreshed Google Calendar token for clerk_id=uid123" in record.message
        for record in caplog.records
    )


@pytest.mark.asyncio
async def test_refresh_google_token_raises_401_and_clears_doc_when_google_rejects_it(monkeypatch):
    """Google 回 invalid_grant → 刪除失效的 token 並回 401。"""
    await _store_tokens(refresh_token="revoked-refresh-token")
    mock_http(monkeypatch, httpx.Response(400, json={"error": "invalid_grant"}))

    with pytest.raises(ReauthRequiredError):
        await google_oauth.refresh_google_calendar_token(USER)

    assert await _stored() is None


@pytest.mark.asyncio
async def test_refresh_google_calendar_token_raises_401_when_no_refresh_token_stored():
    """資料庫裡沒有 refresh_token → 401，請使用者重新授權。"""
    await _store_tokens(refresh_token=None)

    with pytest.raises(ReauthRequiredError):
        await google_oauth.refresh_google_calendar_token(USER)


@pytest.mark.asyncio
async def test_refresh_google_calendar_token_raises_502_when_google_unreachable(monkeypatch):
    """refresh 時連不上 Google → 502。"""
    await _store_tokens()
    mock_http(monkeypatch, httpx.ConnectError("Google 掛了"))

    with pytest.raises(ExternalServiceError) as exc_info:
        await google_oauth.refresh_google_calendar_token(USER)

    assert exc_info.value.error_code == "UPSTREAM_ERROR"


@pytest.mark.asyncio
async def test_refresh_google_calendar_token_still_401s_when_cleanup_delete_fails(monkeypatch):
    """刪除失效 token 時 DB 也失敗 → 仍回 401，不被清理失敗蓋掉。"""
    await _store_tokens(refresh_token="revoked-rt")

    async def mock_delete_one(query):
        raise PyMongoError("connection lost")

    # 測試資料庫不會自己失敗，只能換掉 delete_one 讓它丟例外
    monkeypatch.setattr(db.googleCalendarTokens, "delete_one", mock_delete_one)
    mock_http(monkeypatch, httpx.Response(400, json={"error": "invalid_grant"}))

    with pytest.raises(ReauthRequiredError):
        await google_oauth.refresh_google_calendar_token(USER)


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code, body, error", [
    (503, "Service Unavailable", ExternalServiceError),
    (401, '{"error": "invalid_client"}', ConfigurationError),
], ids=["5xx", "invalid_client"])
async def test_refresh_google_calendar_token_keeps_token_when_failure_is_not_the_token(monkeypatch, status_code, body, error):
    """Google 自己暫時故障（5xx）或伺服器的 client 設定錯誤（invalid_client）→ 使用者的 token 沒壞，不能刪。"""
    original = await _store_tokens()
    mock_http(monkeypatch, httpx.Response(status_code, text=body))

    with pytest.raises(error):
        await google_oauth.refresh_google_calendar_token(USER)

    assert await _stored() == original


@pytest.mark.asyncio
async def test_refresh_google_calendar_token_requires_reauth_without_deleting_when_unauthorized_client(monkeypatch):
    """AC2(a)：Google 回 unauthorized_client（refresh token 是別的 OAuth client 發的）→ 401 請使用者重新連接；
    不刪 token，因為共用 DB 的另一個環境可能還能用它。"""
    original = await _store_tokens()
    mock_http(monkeypatch, httpx.Response(401, text='{"error": "unauthorized_client"}'))

    with pytest.raises(ReauthRequiredError, match="重新連接 Google Calendar"):
        await google_oauth.refresh_google_calendar_token(USER)

    assert await _stored() == original


# ---------- 需求 4：換新 token 時的 error_code ----------

@pytest.mark.asyncio
@pytest.mark.parametrize("status_code, text, http_status, error_code", [
    (429, '{"error": "rate_limit_exceeded"}', 429, "RATE_LIMITED"),
    (503, "Service Unavailable", 502, "UPSTREAM_ERROR"),
    (401, '{"error": "invalid_client"}', 500, "INTERNAL_ERROR"),
    (400, '{"error": "invalid_grant"}', 409, "REAUTH_REQUIRED"),
    (200, "{}", 502, "UPSTREAM_ERROR"),
], ids=["429", "5xx", "invalid_client", "invalid_grant", "no-access-token"])
async def test_refresh_error_codes(monkeypatch, status_code, text, http_status, error_code):
    """需求 4：換新 token 時 429 是 RATE_LIMITED、5xx 與拿不到 access token 是 UPSTREAM_ERROR、
    invalid_client 是 INTERNAL_ERROR；狀態碼照 error_code 查表。"""
    await _store_tokens()
    mock_http(monkeypatch, httpx.Response(status_code, text=text))

    with pytest.raises(AppError) as exc_info:
        await google_oauth.refresh_google_calendar_token(USER)

    assert exc_info.value.error_code == error_code
    assert status_for_error_code(exc_info.value.error_code) == http_status


@pytest.mark.asyncio
@pytest.mark.parametrize("response_body", ["<html>google-oauth-raw-5d1e</html>", [1], '"text"', "null", "{}"])
async def test_refresh_invalid_200_token_payload_is_fixed_upstream_error_and_keeps_tokens(
    monkeypatch, response_body
):
    """AC2、AC3、AC4、AC5、AC6：Google 200 token payload 無效 → 固定 502 detail，且不異動 token。"""
    original = await _store_tokens()

    def handler(request):
        if isinstance(response_body, str) and response_body.startswith("<"):
            return httpx.Response(200, text=response_body, headers={"content-type": "text/plain"})
        return httpx.Response(200, content=json.dumps(response_body).encode())

    mock_http(monkeypatch, handler)

    with pytest.raises(ExternalServiceError) as exc_info:
        await google_oauth.refresh_google_calendar_token(USER)

    assert exc_info.value.error_code == "UPSTREAM_ERROR"
    assert status_for_error_code(exc_info.value.error_code) == 502
    assert exc_info.value.detail == google_oauth.UPSTREAM_DETAIL
    assert "google-oauth-raw-5d1e" not in exc_info.value.detail
    assert await _stored() == original


@pytest.mark.asyncio
async def test_refresh_timeout_is_upstream_timeout(monkeypatch):
    """換新 token 逾時 → UPSTREAM_TIMEOUT（504）。"""
    await _store_tokens()
    mock_http(monkeypatch, httpx.ReadTimeout("slow"))

    with pytest.raises(AppError) as exc_info:
        await google_oauth.refresh_google_calendar_token(USER)

    assert exc_info.value.error_code == "UPSTREAM_TIMEOUT"


# ========== 換新期間 token 被換掉（規格 issue-249-refresh-during-reconnect） ==========

def _mock_http_async(monkeypatch, handler) -> None:
    """handler 是 async 函式，讓測試能在 Google 回應前 await 資料庫操作（模擬同時發生的請求）。"""
    transport = httpx.MockTransport(handler)
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: real(*a, **{"transport": transport, **kw}))


def _reconnecting_google(monkeypatch, response: httpx.Response) -> None:
    """Google 回應前，使用者重新連接存 new-access / new-refresh。"""
    async def handle(request: httpx.Request) -> httpx.Response:
        await save_google_calendar_token(USER, "new-access", "new-refresh")
        return response

    _mock_http_async(monkeypatch, handle)


async def _stored_plain() -> tuple[str, str]:
    doc = await _stored()
    assert doc is not None
    return decrypt_secret(doc["access_token"]), decrypt_secret(doc["refresh_token"])


@pytest.mark.asyncio
async def test_issue_249_ac1_reconnect_during_invalid_grant_keeps_new_tokens(monkeypatch):
    """issue-249-refresh-during-reconnect AC1：Google 回 invalid_grant 前重新連接 → 不刪，回傳重新連接存的 access token。"""
    await _store_tokens()
    _reconnecting_google(monkeypatch, httpx.Response(400, json={"error": "invalid_grant"}))

    assert await google_oauth.refresh_google_calendar_token(USER) == "new-access"
    assert await _stored_plain() == ("new-access", "new-refresh")


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [{}, {"refresh_token": "rotated-refresh"}])
async def test_issue_249_ac2_reconnect_during_success_is_not_overwritten(monkeypatch, extra):
    """issue-249-refresh-during-reconnect AC2：Google 換新成功前重新連接 → 不蓋掉，回傳重新連接存的 access token。"""
    await _store_tokens()
    _reconnecting_google(monkeypatch, httpx.Response(200, json={"access_token": "refreshed-access", **extra}))

    assert await google_oauth.refresh_google_calendar_token(USER) == "new-access"
    assert await _stored_plain() == ("new-access", "new-refresh")


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [
    httpx.Response(200, json={"access_token": "refreshed-access"}),
    httpx.Response(400, json={"error": "invalid_grant"}),
])
async def test_issue_249_ac3_token_deleted_during_refresh_requires_reauth(monkeypatch, response):
    """issue-249-refresh-during-reconnect AC3：換新期間 token 被刪掉 → 不重新寫入，請重新連接。"""
    await _store_tokens()

    async def handle(request: httpx.Request) -> httpx.Response:
        await db.googleCalendarTokens.delete_one({"_id": USER})
        return response

    _mock_http_async(monkeypatch, handle)

    with pytest.raises(ReauthRequiredError):
        await google_oauth.refresh_google_calendar_token(USER)
    assert await _stored() is None


@pytest.mark.asyncio
async def test_issue_249_ac4_undecryptable_current_access_token_requires_reauth_and_keeps_doc(monkeypatch):
    """issue-249-refresh-during-reconnect AC4：換新期間換上的 access token 解不開 → 請重新連接，文件不變。"""
    await _store_tokens()
    replaced = {"_id": USER, "access_token": "not-decryptable", "refresh_token": encrypt_secret("other-refresh")}

    async def handle(request: httpx.Request) -> httpx.Response:
        await db.googleCalendarTokens.replace_one({"_id": USER}, replaced)
        return httpx.Response(200, json={"access_token": "refreshed-access"})

    _mock_http_async(monkeypatch, handle)

    with pytest.raises(ReauthRequiredError):
        await google_oauth.refresh_google_calendar_token(USER)
    assert await _stored() == replaced


async def _two_concurrent_refreshes(monkeypatch, first: dict, second: dict) -> list[str]:
    """資料庫已有 token；兩個換新都讀出後，先抵達的先得到 Google 回應，後抵達的等資料庫被寫入後才得到回應。"""
    before = (await _stored() or {})["access_token"]
    arrived = 0
    both_sent = asyncio.Event()

    async def handle(request: httpx.Request) -> httpx.Response:
        nonlocal arrived
        arrived += 1
        mine = arrived
        if arrived == 2:
            both_sent.set()
        await both_sent.wait()
        if mine == 2:
            async with asyncio.timeout(5):
                while (await _stored() or {}).get("access_token") == before:
                    await asyncio.sleep(0.01)
        return httpx.Response(200, json=first if mine == 1 else second)

    _mock_http_async(monkeypatch, handle)
    return await asyncio.gather(
        google_oauth.refresh_google_calendar_token(USER),
        google_oauth.refresh_google_calendar_token(USER),
    )


@pytest.mark.asyncio
async def test_issue_249_ac5_concurrent_refresh_without_new_refresh_token_keeps_cipher(monkeypatch):
    """issue-249-refresh-during-reconnect AC5：兩個換新都成功且沒回新 refresh token → 各回自己的 access token，refresh token 密文不變。"""
    original = await _store_tokens()

    results = await _two_concurrent_refreshes(monkeypatch, {"access_token": "access-1"}, {"access_token": "access-2"})

    assert sorted(results) == ["access-1", "access-2"]
    stored = await _stored()
    assert stored is not None
    assert stored["refresh_token"] == original["refresh_token"]
    assert decrypt_secret(stored["refresh_token"]) == "valid-rt"


@pytest.mark.asyncio
async def test_issue_249_ac6_second_concurrent_refresh_uses_first_result(monkeypatch):
    """issue-249-refresh-during-reconnect AC6：先寫入的帶回新 refresh token → 後寫入的不寫，回傳先寫入的 access token。"""
    await _store_tokens()
    results = await _two_concurrent_refreshes(
        monkeypatch,
        {"access_token": "access-1", "refresh_token": "rotated-refresh"},
        {"access_token": "access-2"},
    )

    assert results == ["access-1", "access-1"]
    assert await _stored_plain() == ("access-1", "rotated-refresh")


@pytest.mark.asyncio
async def test_issue_249_r2_refresh_stores_rotated_refresh_token(monkeypatch):
    """issue-249-refresh-during-reconnect R2：Google 回新的 refresh token → 資料庫存新的。"""
    await _store_tokens()
    mock_http(monkeypatch, httpx.Response(200, json={"access_token": "new-access", "refresh_token": "rotated-refresh"}))

    assert await google_oauth.refresh_google_calendar_token(USER) == "new-access"
    assert await _stored_plain() == ("new-access", "rotated-refresh")
