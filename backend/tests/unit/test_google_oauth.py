"""services/google/oauth.py：用 refresh_token 向 Google 換新 access_token。"""
import json
import logging

import httpx
import pytest
from pymongo.errors import PyMongoError

import services.google.oauth as google_oauth
from core.credential_crypto import decrypt_secret, encrypt_secret
from core.database import db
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

    # 記憶體資料庫不會自己失敗，只能換掉 delete_one 讓它丟例外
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
