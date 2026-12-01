"""直接呼叫 routers/google_calendar.py 的函式，測試各錯誤分支的 error_code（狀態碼由對照表決定）。"""
import logging

import pytest
import httpx
import json

import routers.google_calendar as google_calendar_router
from core.error_codes import status_for_error_code
from core.errors import AppError
from services.google_oauth import UPSTREAM_DETAIL
from tests.http_mock import mock_http
from unittest.mock import MagicMock

mock_user = {"sub": "uid123"}


# ---------- /calendars ----------
# token 換新和錯誤分支在 test_google_calendar_service.py

@pytest.mark.asyncio
async def test_get_calendars_returns_items(monkeypatch):
    """/oauth/calendars：把使用者的行事曆列表用 items 回傳。"""
    async def mock_list_calendars(clerk_id):
        assert clerk_id == "uid123"
        return [{"id": "cal1", "primary": True}]

    monkeypatch.setattr(google_calendar_router, "list_calendars_for_user", mock_list_calendars)

    result = await google_calendar_router.get_google_calendars(request=MagicMock(), clerk_user=mock_user)

    assert result == {"items": [{"id": "cal1", "primary": True}]}


# ---------- /callback ----------

@pytest.mark.asyncio
async def test_oauth_callback_happy_path_saves_token(monkeypatch):
    """/oauth/callback 用授權碼換 token 成功 → 存入 token，回「授權成功」。"""
    saved = {}

    async def mock_save(clerk_id, access_token, refresh_token):
        saved.update(clerk_id=clerk_id, access_token=access_token, refresh_token=refresh_token)

    requests = mock_http(monkeypatch, httpx.Response(200, json={"access_token": "new-access-token", "refresh_token": "new-refresh-token"}))
    monkeypatch.setattr(google_calendar_router, "save_google_calendar_token", mock_save)

    payload = google_calendar_router.OAuthCallbackPayload(code="auth-code")
    result = await google_calendar_router.oauth_callback(request=MagicMock(), payload=payload, clerk_user=mock_user)

    assert saved == {
        "clerk_id": "uid123",
        "access_token": "new-access-token",
        "refresh_token": "new-refresh-token",
    }
    sent = dict(httpx.QueryParams(requests[0].content.decode()))
    assert sent["code"] == "auth-code"
    assert sent["grant_type"] == "authorization_code"
    assert json.loads(bytes(result.body)) == {"message": "Google Calendar 授權成功"}


@pytest.mark.asyncio
async def test_oauth_callback_logs_error_when_google_unreachable(monkeypatch, caplog):
    """連不上 Google → 記錄 error log，事後才查得到原因。"""
    mock_http(monkeypatch, httpx.ConnectError("Google 掛了"))

    payload = google_calendar_router.OAuthCallbackPayload(code="fake-code")

    with caplog.at_level(logging.ERROR, logger="routers.google_calendar"):
        with pytest.raises(AppError):
            await google_calendar_router.oauth_callback(request=MagicMock(), payload=payload, clerk_user=mock_user)

    assert any("連線 Google Token Endpoint 失敗" in record.message for record in caplog.records)


# ---------- 需求 4：OAuth 換 token 的 error_code（AC11） ----------
GOOGLE_RAW_TEXT = "google-oauth-raw-5d1e"


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code, body, http_status, error_code", [
    (400, {"error": "invalid_grant", "error_description": GOOGLE_RAW_TEXT}, 400, "INVALID_REQUEST"),
    (401, {"error": "invalid_client"}, 500, "INTERNAL_ERROR"),
    (400, {"error": "invalid_request"}, 500, "INTERNAL_ERROR"),
    (400, {"error": "unauthorized_client"}, 500, "INTERNAL_ERROR"),
    (400, {"error": "redirect_uri_mismatch"}, 500, "INTERNAL_ERROR"),
    (400, {"error": "something_new"}, 502, "UPSTREAM_ERROR"),
    (400, {}, 502, "UPSTREAM_ERROR"),
    (503, {"error": "backend_error", "error_description": GOOGLE_RAW_TEXT}, 502, "UPSTREAM_ERROR"),
    (429, {"error": "rate_limit_exceeded"}, 429, "RATE_LIMITED"),
], ids=["invalid_grant", "invalid_client", "invalid_request", "unauthorized_client", "redirect_uri_mismatch",
        "other-error-code", "no-error-field", "5xx", "429"])
async def test_oauth_callback_error_codes(monkeypatch, status_code, body, http_status, error_code):
    """只有 invalid_grant 是 INVALID_REQUEST 並說授權碼無效；Google 暫時故障、限流不說授權碼無效；
    狀態碼照 error_code 查表；detail 不帶 Google 回應原文。"""
    mock_http(monkeypatch, httpx.Response(status_code, json=body))

    with pytest.raises(AppError) as exc_info:
        await google_calendar_router.oauth_callback(
            request=MagicMock(),
            payload=google_calendar_router.OAuthCallbackPayload(code="c"), clerk_user=mock_user)

    assert exc_info.value.error_code == error_code
    assert status_for_error_code(exc_info.value.error_code) == http_status
    assert GOOGLE_RAW_TEXT not in exc_info.value.detail
    assert ("授權碼無效" in exc_info.value.detail) is (error_code == "INVALID_REQUEST")


@pytest.mark.asyncio
@pytest.mark.parametrize("error, error_code", [
    (httpx.ConnectError("down"), "UPSTREAM_ERROR"),
    (httpx.ReadTimeout("slow"), "UPSTREAM_TIMEOUT"),
])
async def test_oauth_callback_connection_errors(monkeypatch, error, error_code):
    """連不上是 UPSTREAM_ERROR（502）、逾時是 UPSTREAM_TIMEOUT（504）。"""
    mock_http(monkeypatch, error)

    with pytest.raises(AppError) as exc_info:
        await google_calendar_router.oauth_callback(
            request=MagicMock(),
            payload=google_calendar_router.OAuthCallbackPayload(code="c"), clerk_user=mock_user)

    assert exc_info.value.error_code == error_code


@pytest.mark.asyncio
async def test_oauth_callback_without_access_token_is_upstream_error(monkeypatch):
    """Google 回 200 但沒有 access token → UPSTREAM_ERROR（502）。"""
    mock_http(monkeypatch, httpx.Response(200, json={}))

    with pytest.raises(AppError) as exc_info:
        await google_calendar_router.oauth_callback(
            request=MagicMock(),
            payload=google_calendar_router.OAuthCallbackPayload(code="c"), clerk_user=mock_user)

    assert exc_info.value.error_code == "UPSTREAM_ERROR"
    assert exc_info.value.detail == UPSTREAM_DETAIL


@pytest.mark.asyncio
@pytest.mark.parametrize("response_body", ["<html>google-oauth-raw-5d1e</html>", [1], '"text"', "null", "{}"])
async def test_oauth_callback_invalid_200_token_payload_is_fixed_upstream_error(
    monkeypatch, response_body
):
    """AC1、AC3、AC4、AC5、AC6：Google 200 token payload 無效 → 固定 502 detail，且不儲存 token。"""
    saved = False

    async def mock_save(*args):
        nonlocal saved
        saved = True

    def handler(request):
        if isinstance(response_body, str) and response_body.startswith("<"):
            return httpx.Response(200, text=response_body, headers={"content-type": "text/plain"})
        return httpx.Response(200, content=json.dumps(response_body).encode())

    mock_http(monkeypatch, handler)
    monkeypatch.setattr(google_calendar_router, "save_google_calendar_token", mock_save)

    with pytest.raises(AppError) as exc_info:
        await google_calendar_router.oauth_callback(
            request=MagicMock(),
            payload=google_calendar_router.OAuthCallbackPayload(code="c"), clerk_user=mock_user
        )

    assert exc_info.value.error_code == "UPSTREAM_ERROR"
    assert status_for_error_code(exc_info.value.error_code) == 502
    assert exc_info.value.detail == UPSTREAM_DETAIL
    assert "google-oauth-raw-5d1e" not in exc_info.value.detail
    assert saved is False
