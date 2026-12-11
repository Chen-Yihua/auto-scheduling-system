"""每個呼叫 Google 的地方都要用放寬後的逾時，而不是 httpx 預設的 5 秒。"""
import json

import httpx
import pytest

import services.google_oauth as google_oauth
from core.credential_crypto import encrypt_secret
from core.database import db
import routers.google_calendar as google_calendar_router
import services.google_calendar_client as gcal
from tests.http_mock import mock_http
from unittest.mock import MagicMock

# httpx 預設 5 秒；DNS 卡住的時間剛好也是 5 秒，要明顯大於它才夠
MIN_CONNECT_TIMEOUT_SECONDS = 10


def _record_timeouts(monkeypatch, handler):
    """回傳收到的請求；httpx 把建立 client 時給的 timeout 放在每個請求的 extensions["timeout"]。"""
    return mock_http(monkeypatch, handler)


def _assert_relaxed(requests):
    assert len(requests) == 1
    assert requests[0].extensions["timeout"]["connect"] >= MIN_CONNECT_TIMEOUT_SECONDS


@pytest.mark.asyncio
async def test_fetch_google_calendar_list_uses_relaxed_timeout(monkeypatch):
    """取得行事曆清單：呼叫 Google 時的逾時要比 httpx 預設的 5 秒長。"""
    timeouts = _record_timeouts(monkeypatch, lambda req: httpx.Response(200, json={"items": []}))
    await gcal.fetch_google_calendar_list("token")
    _assert_relaxed(timeouts)


@pytest.mark.asyncio
async def test_fetch_freebusy_uses_relaxed_timeout(monkeypatch):
    """查詢忙碌時段：呼叫 Google 時的逾時要比 httpx 預設的 5 秒長。"""
    timeouts = _record_timeouts(monkeypatch, lambda req: httpx.Response(200, json={"calendars": {}}))
    await gcal.fetch_freebusy("token", "primary")
    _assert_relaxed(timeouts)


@pytest.mark.asyncio
async def test_oauth_callback_uses_relaxed_timeout(monkeypatch):
    """授權完成後用授權碼換 token（使用者實際遇到失敗的那一步）：逾時要比 httpx 預設的 5 秒長。"""
    timeouts = _record_timeouts(monkeypatch, lambda req: httpx.Response(200, json={"access_token": "a", "refresh_token": "r"}))

    async def mock_save(clerk_id, access_token, refresh_token):
        pass

    monkeypatch.setattr(google_calendar_router, "save_google_calendar_token", mock_save)

    result = await google_calendar_router.oauth_callback(
        request=MagicMock(),
        payload=google_calendar_router.OAuthCallbackPayload(code="auth-code"),
        clerk_user={"sub": "uid123"},
    )

    assert json.loads(bytes(result.body)) == {"message": "Google Calendar 授權成功"}
    _assert_relaxed(timeouts)


@pytest.mark.asyncio
async def test_refresh_google_calendar_token_uses_relaxed_timeout(monkeypatch):
    """用 refresh token 換新的 access token：逾時要比 httpx 預設的 5 秒長。"""
    timeouts = _record_timeouts(monkeypatch, lambda req: httpx.Response(200, json={"access_token": "new-access"}))

    await db.googleCalendarTokens.insert_one({"_id": "uid123", "refresh_token": encrypt_secret("rt")})

    assert await google_oauth.refresh_google_calendar_token("uid123") == "new-access"
    _assert_relaxed(timeouts)
