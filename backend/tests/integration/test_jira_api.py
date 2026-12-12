# 透過 HTTP 確認路由、登入驗證、回應格式和錯誤狀態碼；細部邏輯由 unit 測試負責
import pytest
from fastapi import status
from httpx import AsyncClient
from httpx._transports.asgi import ASGITransport

from main import app
from core import database


class EmptyLinkedAccounts:
    """模擬 db.linkedAccounts.find_one：使用者還沒綁定 Jira。"""

    async def find_one(self, query):
        return None


@pytest.mark.asyncio
async def test_sync_jira_issues(monkeypatch, logged_in_user):
    """AC24：POST /jira/sync 即時抓資料、寫進資料庫並回傳；回應統一格式，時間統一成 UTC。"""
    await link_account("jira", {"apiKey": "jira-key", "domain": "fake.atlassian.net"})
    await reset_items(database.db.jira_issues, None)
    raw = {"id": "1", "key": "JIRA-1", "fields": {
        "summary": "Test Issue 1", "priority": {"name": "Highest"}, "duedate": "2026-12-10",
    }}

    async def mock_fetch(credentials):
        return [jira_platform.transform_jira_item(raw)]

    monkeypatch.setattr(jira_platform.JIRA, "fetch_items", mock_fetch)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.post("/jira/sync")

    assert res.status_code == status.HTTP_200_OK
    body = res.json()
    assert [(i["id"], i["key"], i["platform_title"]) for i in body] == [("1", "JIRA-1", "Test Issue 1")]
    assert body[0]["platform_priority"] == "High"
    assert body[0]["platform_due_date"] == "2026-12-10T15:59:00Z"
    assert res.headers["X-Data-Stale"] == "false"
    assert await database.db.jira_issues.find_one({"user_id": logged_in_user["sub"], "id": "1"}) is not None


@pytest.mark.asyncio
async def test_get_jira_issues_when_account_not_linked(monkeypatch, logged_in_user):
    """AC21：使用者還沒綁定 Jira → GET 回 409 NOT_LINKED 加說明，前端才能顯示「請先設定帳號」。"""
    monkeypatch.setattr(database.db, "linkedAccounts", EmptyLinkedAccounts())

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.get("/jira/issues")

    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.json() == {"detail": "No Jira linked account", "error_code": "NOT_LINKED"}


@pytest.mark.asyncio
@pytest.mark.parametrize("method, path", [("GET", "/jira/issues"), ("POST", "/jira/sync")])
async def test_jira_endpoints_require_login(method, path):
    """AC29：沒帶登入 token → GET 與 POST 都被擋在門外（401），不能進到函式裡。"""
    # 這個測試刻意不用 logged_in_user，所以請求是沒登入的
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.request(method, path)

    assert res.status_code == status.HTTP_401_UNAUTHORIZED
    assert res.json()["error_code"] == "UNAUTHENTICATED"


# ---------- 需求 5：Jira 每種錯誤回應的重試、狀態碼、error_code、X-Auth-Error ----------
import httpx as _httpx

import platforms.jira as jira_platform
from tests.http_mock import mock_http
from tests.integration.platform_http_fakes import (
    UPSTREAM_SECRET_TEXT,
    link_account,
    reset_items,
    response,
    skip_retry_delay,
)

OLD_JIRA_ITEM = jira_platform.transform_jira_item({"id": "10001", "key": "P-1", "fields": {"summary": "舊資料"}})

JIRA_FETCH_CASES = [
    pytest.param(response(429), 1, 429, "RATE_LIMITED", False, id="429"),
    pytest.param(response(429, {"retry-after": "5"}), 2, 429, "RATE_LIMITED", False, id="429-short-retry-after"),
    pytest.param(response(401), 1, 409, "REAUTH_REQUIRED", True, id="401"),
    pytest.param(response(403), 1, 409, "REAUTH_REQUIRED", True, id="403"),
    pytest.param(response(404), 1, 409, "REAUTH_REQUIRED", True, id="404"),
    pytest.param(response(400), 1, 500, "INTERNAL_ERROR", False, id="400"),
    pytest.param(response(500), 2, 502, "UPSTREAM_ERROR", False, id="5xx"),
    pytest.param(response(409), 1, 502, "UPSTREAM_ERROR", False, id="other-4xx"),
    pytest.param(response(302), 1, 502, "UPSTREAM_ERROR", False, id="3xx"),
    pytest.param(response(200, content=f"<html>{UPSTREAM_SECRET_TEXT}</html>".encode()), 1, 502, "UPSTREAM_ERROR", False, id="not-json"),
    pytest.param(_httpx.ConnectError("connection refused"), 2, 502, "UPSTREAM_ERROR", False, id="connect-error"),
    pytest.param(_httpx.ReadTimeout("timed out"), 2, 504, "UPSTREAM_TIMEOUT", False, id="timeout"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome, attempts, status_code, error_code, _", JIRA_FETCH_CASES)
async def test_jira_fetch_error_without_cached_data(monkeypatch, logged_in_user, outcome, attempts, status_code, error_code, _):
    """AC28：POST /jira/sync 沒有舊資料時，每種 Jira 錯誤的嘗試次數（只有 5xx、連不上、逾時，以及限流帶 10 秒內的 Retry-After 會重試），狀態碼照 error_code 查表；detail 不帶 Jira 回應原文。"""
    await link_account("jira", {"apiKey": "jira-key", "domain": "team.atlassian.net"})
    await reset_items(database.db.jira_issues, None)
    skip_retry_delay(monkeypatch)
    requests = mock_http(monkeypatch, outcome)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.post("/jira/sync")

    assert len(requests) == attempts
    assert res.status_code == status_code
    assert res.json()["error_code"] == error_code
    assert UPSTREAM_SECRET_TEXT not in res.text


@pytest.mark.asyncio
async def test_jira_fetch_404_asks_to_check_domain(monkeypatch, logged_in_user):
    """AC28：POST 時 Jira 404 是 REAUTH_REQUIRED，detail 請使用者確認網域或重新連結。"""
    await link_account("jira", {"apiKey": "jira-key", "domain": "team.atlassian.net"})
    await reset_items(database.db.jira_issues, None)
    mock_http(monkeypatch, response(404))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.post("/jira/sync")

    assert res.json() == {"detail": "Jira 網域可能已失效，請到設定確認或重新連結", "error_code": "REAUTH_REQUIRED"}


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome, attempts, _, error_code, auth_error", JIRA_FETCH_CASES)
async def test_jira_fetch_error_with_cached_data(monkeypatch, logged_in_user, outcome, attempts, _, error_code, auth_error):
    """AC27：POST /jira/sync 失敗但有舊資料時回舊資料；只有 401、403、404 設 X-Auth-Error。"""
    await link_account("jira", {"apiKey": "jira-key", "domain": "team.atlassian.net"})
    await reset_items(database.db.jira_issues, OLD_JIRA_ITEM)
    skip_retry_delay(monkeypatch)
    requests = mock_http(monkeypatch, outcome)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.post("/jira/sync")

    assert len(requests) == attempts
    assert res.status_code == status.HTTP_200_OK
    assert res.headers["X-Data-Stale"] == "true"
    assert ("X-Auth-Error" in res.headers) is auth_error


# ---------- 外部限流帶 Retry-After（AC5）----------

@pytest.mark.asyncio
@pytest.mark.parametrize("outcome, retry_after", [
    pytest.param(response(429, {"Retry-After": "15"}), "15", id="seconds"),
    pytest.param(response(429), None, id="without"),
    pytest.param(response(429, {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}), None, id="http-date"),
])
async def test_jira_fetch_rate_limited_forwards_retry_after_seconds(monkeypatch, logged_in_user, outcome, retry_after):
    """AC28：POST 時 Jira 抓項目限流 → 429 RATE_LIMITED；帶秒數的 Retry-After 原樣帶上，沒帶或日期格式不帶。"""
    await link_account("jira", {"apiKey": "jira-key", "domain": "team.atlassian.net"})
    await reset_items(database.db.jira_issues, None)
    skip_retry_delay(monkeypatch)
    mock_http(monkeypatch, outcome)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await ac.post("/jira/sync")

    assert res.status_code == 429
    assert res.json()["error_code"] == "RATE_LIMITED"
    assert res.headers.get("Retry-After") == retry_after
