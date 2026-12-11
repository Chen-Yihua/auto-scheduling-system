# 透過 HTTP 確認路由、登入驗證、回應格式和錯誤狀態碼；細部邏輯由 unit 測試負責
import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi import status
from httpx import AsyncClient
from httpx._transports.asgi import ASGITransport

from main import app
from core.credential_crypto import encrypt_secret
from core.database import db
from tests.http_mock import mock_http


@pytest.mark.asyncio
async def test_get_google_calendar_status(logged_in_user):
    """GET /oauth/status：回報是否已連接 Google Calendar，只查資料庫。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        before = await ac.get("/oauth/status")
        await _connect_google()
        after = await ac.get("/oauth/status")

    assert before.status_code == status.HTTP_200_OK
    assert before.json() == {"connected": False}
    assert after.json() == {"connected": True}


@pytest.mark.asyncio
async def test_get_calendars_when_not_connected(logged_in_user):
    """使用者還沒授權 Google Calendar（資料庫沒有 token）→ 409 NOT_LINKED 加中文說明。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.get("/oauth/calendars")

    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.json() == {"detail": "尚未連接 Google Calendar", "error_code": "NOT_LINKED"}


@pytest.mark.asyncio
async def test_oauth_callback_requires_code(logged_in_user):
    """POST /oauth/callback 沒帶 code → 回 422，請求根本不會進到處理函式。"""
    # 這是 FastAPI 在進函式前做的請求驗證，得走 HTTP 才測得到；直接呼叫函式不會經過這一層
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.post("/oauth/callback", json={})

    assert res.status_code == 422  # Starlette 新舊版常數名不同（ENTITY / CONTENT），直接用數字


@pytest.mark.asyncio
async def test_get_google_calendar_status_requires_login():
    """沒帶登入 token → 被擋在門外（401），不能進到函式裡。"""
    # 這個測試刻意不用 logged_in_user，所以請求是沒登入的
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.get("/oauth/status")

    assert res.status_code == status.HTTP_401_UNAUTHORIZED


USER = "test_user_123"
UPSTREAM_SECRET_TEXT = "google-raw-text-91c2"


async def _connect_google(access_token: str | None = None) -> None:
    """在記憶體資料庫放這個使用者的 Google token；access_token 給密文時直接存（例如別的金鑰加密的）。"""
    await db.googleCalendarTokens.insert_one({
        "_id": USER,
        "access_token": access_token or encrypt_secret("at"),
        "refresh_token": encrypt_secret("rt"),
    })


def _fake_google(monkeypatch, calendar_list, token=None) -> None:
    """calendar_list、token：Google 這兩個網址的回應（httpx.Response）或要丟的 httpx 例外。"""
    def answer(request: httpx.Request):
        if request.url.path.endswith("/calendarList"):
            return calendar_list
        if request.url.path == "/token" and token is not None:
            return token
        raise AssertionError(f"沒預期的 Google 請求：{request.method} {request.url}")

    mock_http(monkeypatch, answer)


async def _token_unusable(monkeypatch, case: str) -> None:
    """讓資料庫裡的 Google token 照 case 的方式不能用。"""
    if case == "decrypt_failed":
        await _connect_google(access_token=Fernet(Fernet.generate_key()).encrypt(b"at").decode())
        return
    await _connect_google()
    token = (httpx.Response(401, json={"error": "unauthorized_client"}) if case == "unauthorized_client"
             else httpx.Response(200, json={"access_token": "new-token"}))
    # 兩種情況 calendarList 都一直回 401：still_401_after_refresh 換新成功後再查一次仍是 401
    _fake_google(monkeypatch, httpx.Response(401), token)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["unauthorized_client", "decrypt_failed", "still_401_after_refresh"])
async def test_get_calendars_requires_reauth_when_token_unusable(monkeypatch, logged_in_user, case):
    """GET /oauth/calendars 在 token 不能用時（unauthorized_client／解密失敗／換新後仍 401）回 409 REAUTH_REQUIRED，
    detail 請使用者重新連接 Google Calendar，而且不刪 DB 裡的 token。"""
    await _token_unusable(monkeypatch, case)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.get("/oauth/calendars")

    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.json()["error_code"] == "REAUTH_REQUIRED"
    assert "重新連接 Google Calendar" in res.json()["detail"]
    assert await db.googleCalendarTokens.find_one({"_id": USER}) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["unauthorized_client", "decrypt_failed", "still_401_after_refresh"])
async def test_schedule_suggest_requires_reauth_when_token_unusable(monkeypatch, logged_in_user, case):
    """POST /schedule/suggest 在 token 不能用時也回 409 REAUTH_REQUIRED 請使用者重新連接，不刪 token。"""
    await _token_unusable(monkeypatch, case)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.post("/schedule/suggest", json={})

    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.json()["error_code"] == "REAUTH_REQUIRED"
    assert "重新連接 Google Calendar" in res.json()["detail"]
    assert await db.googleCalendarTokens.find_one({"_id": USER}) is not None


# ---------- Google 錯誤依原因給 error_code，狀態碼照對照表 ----------

def _google_error(status_code: int, reason: str | None = None) -> httpx.Response:
    errors = [{"domain": "global", "reason": reason, "message": UPSTREAM_SECRET_TEXT}] if reason else []
    return httpx.Response(status_code, json={"error": {"code": status_code, "message": UPSTREAM_SECRET_TEXT, "errors": errors}})


# (Google 的回應, 狀態碼, error_code)
GOOGLE_LIST_CASES = [
    pytest.param(_google_error(403, "rateLimitExceeded"), 429, "RATE_LIMITED", id="403-rateLimitExceeded"),
    pytest.param(_google_error(403, "userRateLimitExceeded"), 429, "RATE_LIMITED", id="403-userRateLimitExceeded"),
    pytest.param(_google_error(403, "quotaExceeded"), 429, "RATE_LIMITED", id="403-quotaExceeded"),
    pytest.param(_google_error(403, "dailyLimitExceeded"), 429, "RATE_LIMITED", id="403-dailyLimitExceeded"),
    pytest.param(_google_error(429, "rateLimitExceeded"), 429, "RATE_LIMITED", id="429"),
    pytest.param(_google_error(403, "insufficientPermissions"), 409, "REAUTH_REQUIRED", id="403-insufficientPermissions"),
    pytest.param(_google_error(403, "forbidden"), 409, "REAUTH_REQUIRED", id="403-forbidden"),
    pytest.param(_google_error(403), 502, "UPSTREAM_ERROR", id="403-unknown-reason"),
    pytest.param(_google_error(404, "notFound"), 502, "UPSTREAM_ERROR", id="other-4xx"),
    pytest.param(_google_error(400, "badRequest"), 500, "INTERNAL_ERROR", id="400"),
    pytest.param(_google_error(503), 502, "UPSTREAM_ERROR", id="5xx"),
    pytest.param(httpx.ConnectError("down"), 502, "UPSTREAM_ERROR", id="connect-error"),
    pytest.param(httpx.ReadTimeout("slow"), 504, "UPSTREAM_TIMEOUT", id="timeout"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("google_response, status_code, error_code", GOOGLE_LIST_CASES)
async def test_get_calendars_google_error_codes(monkeypatch, logged_in_user, google_response, status_code, error_code):
    """AC1、AC10：已連接時 Google 回錯誤，GET /oauth/calendars 依原因給 error_code（不是 NOT_LINKED），狀態碼照 error_code 查表；detail 不帶 Google 原文。"""
    await _connect_google()
    _fake_google(monkeypatch, google_response)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.get("/oauth/calendars")

    body = res.json()
    assert res.status_code == status_code
    assert body["error_code"] == error_code
    assert UPSTREAM_SECRET_TEXT not in res.text
    if error_code != "REAUTH_REQUIRED":
        assert "授權已失效" not in body["detail"]
        assert "權限不足" not in body["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("google_response, status_code, error_code", GOOGLE_LIST_CASES)
async def test_schedule_suggest_google_error_codes(monkeypatch, logged_in_user, google_response, status_code, error_code):
    """AC1：產生排程建議時 Google 回錯誤，error_code 照原因、不是 NOT_LINKED，狀態碼照 error_code 查表。"""
    await _connect_google()
    _fake_google(monkeypatch, google_response)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.post("/schedule/suggest", json={})

    assert res.status_code == status_code
    assert res.json()["error_code"] == error_code


# ---------- 外部限流帶 Retry-After（AC5）----------

def _google_rate_limited(status_code: int, reason: str | None, retry_after: str | None) -> httpx.Response:
    errors = [{"domain": "usageLimits", "reason": reason}] if reason else []
    headers = {"Retry-After": retry_after} if retry_after is not None else {}
    return httpx.Response(status_code, json={"error": {"code": status_code, "errors": errors}}, headers=headers)


@pytest.mark.asyncio
@pytest.mark.parametrize("google_response, retry_after", [
    pytest.param(_google_rate_limited(429, "rateLimitExceeded", "30"), "30", id="429-seconds"),
    pytest.param(_google_rate_limited(403, "userRateLimitExceeded", "8"), "8", id="403-seconds"),
    pytest.param(_google_rate_limited(429, "rateLimitExceeded", None), None, id="429-without"),
    pytest.param(_google_rate_limited(429, "rateLimitExceeded", "Wed, 21 Oct 2026 07:28:00 GMT"), None, id="429-http-date"),
])
async def test_get_calendars_rate_limited_forwards_retry_after_seconds(monkeypatch, logged_in_user, google_response, retry_after):
    """AC5：Google 限流 → 429 RATE_LIMITED；帶秒數的 Retry-After 原樣帶上，沒帶或日期格式不帶。"""
    await _connect_google()
    _fake_google(monkeypatch, google_response)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.get("/oauth/calendars")

    assert res.status_code == 429
    assert res.json()["error_code"] == "RATE_LIMITED"
    assert res.headers.get("Retry-After") == retry_after


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_after", ["45", None])
async def test_token_refresh_rate_limited_forwards_retry_after_seconds(monkeypatch, logged_in_user, retry_after):
    """AC5：換新 token 時 Google 限流 → 429 RATE_LIMITED，帶秒數的 Retry-After 原樣帶上。"""
    await _connect_google()
    headers = {"Retry-After": retry_after} if retry_after else {}
    _fake_google(monkeypatch, httpx.Response(401), httpx.Response(429, json={"error": "rate_limited"}, headers=headers))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.get("/oauth/calendars")

    assert res.status_code == 429
    assert res.json()["error_code"] == "RATE_LIMITED"
    assert res.headers.get("Retry-After") == retry_after


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_after", ["90", None])
async def test_oauth_callback_rate_limited_forwards_retry_after_seconds(monkeypatch, logged_in_user, retry_after):
    """AC5：OAuth 換 token 時 Google 限流 → 429 RATE_LIMITED，帶秒數的 Retry-After 原樣帶上。"""
    headers = {"Retry-After": retry_after} if retry_after else {}
    mock_http(monkeypatch, httpx.Response(429, json={"error": "rate_limited"}, headers=headers))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.post("/oauth/callback", json={"code": "auth-code"})

    assert res.status_code == 429
    assert res.json()["error_code"] == "RATE_LIMITED"
    assert res.headers.get("Retry-After") == retry_after
