import httpx
import pytest
from datetime import datetime, timezone
from platforms import jira
from platforms.sync import InvalidResponseError, NonRetryableError, UpstreamError
from core.errors import AppError
from tests.http_mock import mock_http


def _page(issues, **extra):
    return httpx.Response(200, json={"issues": issues, **extra})


@pytest.mark.asyncio
async def test_fetch_jira_user_issues_uses_enhanced_search_endpoint_with_explicit_fields(monkeypatch):
    """呼叫 /rest/api/3/search/jql、帶 API key 並明確指定 fields，回傳 Jira 的 issue 清單。"""
    requests = mock_http(monkeypatch, httpx.Response(200, json={"issues": [{"id": "123", "key": "JIRA-1"}], "isLast": True}))

    issues = await jira.fetch_jira_user_issues("key", "https://fake.atlassian.net")

    assert issues == [{"id": "123", "key": "JIRA-1"}]
    request = requests[0]
    assert str(request.url.copy_with(query=None)) == "https://fake.atlassian.net/rest/api/3/search/jql"
    assert request.headers["Authorization"] == "Basic key"
    assert request.url.params["fields"] == jira.JIRA_ISSUE_FIELDS
    # 第一頁不能帶 nextPageToken，也不該再出現舊端點的 startAt
    assert "nextPageToken" not in request.url.params
    assert "startAt" not in request.url.params


@pytest.mark.asyncio
async def test_fetch_jira_user_issues_paginates_across_multiple_pages(monkeypatch):
    """有 nextPageToken 時帶著它抓下一頁，收齊所有 issue。"""
    pages = iter([
        _page([{"id": "1"}, {"id": "2"}], nextPageToken="tok-2", isLast=False),
        _page([{"id": "3"}], isLast=True),
    ])
    requests = mock_http(monkeypatch, lambda request: next(pages))

    issues = await jira.fetch_jira_user_issues("key", "domain", max_results=2)

    assert [i["id"] for i in issues] == ["1", "2", "3"]
    assert len(requests) == 2
    # 第二次呼叫要帶第一頁給的 nextPageToken，不能每次都從第一頁重抓
    assert requests[1].url.params["nextPageToken"] == "tok-2"


@pytest.mark.asyncio
async def test_fetch_jira_user_issues_stops_when_no_next_page_token(monkeypatch):
    """回應裡沒有 nextPageToken 就要停止翻頁：就算 isLast 欄位缺漏，也不能繼續翻下去。"""
    requests = mock_http(monkeypatch, httpx.Response(200, json={"issues": [{"id": "1"}]}))

    issues = await jira.fetch_jira_user_issues("key", "domain")

    assert [i["id"] for i in issues] == ["1"]
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_fetch_jira_user_issues_stops_when_is_last_even_with_token(monkeypatch):
    """isLast=True 就是最後一頁，就算回應裡還附了 nextPageToken 也要停。"""
    requests = mock_http(monkeypatch, httpx.Response(200, json={"issues": [{"id": "1"}], "nextPageToken": "tok", "isLast": True}))

    await jira.fetch_jira_user_issues("key", "domain")

    assert len(requests) == 1


@pytest.mark.asyncio
async def test_fetch_jira_user_issues_stops_at_max_pages_safety_cap(monkeypatch):
    """Jira 一直回傳 nextPageToken 時，在 JIRA_MAX_PAGES 停止。"""
    requests = mock_http(monkeypatch, httpx.Response(200, json={"issues": [{"id": "x"}], "nextPageToken": "again", "isLast": False}))

    await jira.fetch_jira_user_issues("key", "domain", max_results=1)

    assert len(requests) == jira.JIRA_MAX_PAGES


# ---------- transform_jira_item ----------

def test_transform_jira_item_captures_status_category():
    """statusCategory.key 和自訂的 status.name 分開存，完成判斷用前者。"""
    raw = {
        "id": "1",
        "key": "JIRA-1",
        "fields": {
            "summary": "已完成的任務",
            "status": {"name": "已完成", "statusCategory": {"key": "done"}},
        },
    }

    result = jira.transform_jira_item(raw)

    assert result["status"] == "已完成"
    assert result["status_category"] == "done"


def test_transform_jira_item_falls_back_to_empty_status_category_when_missing():
    """Jira 回應裡沒有 statusCategory（理論上不該發生，但資料格式不保證）→ 空字串，不噴例外。"""
    raw = {"id": "1", "key": "JIRA-1", "fields": {"status": {"name": "To Do"}}}

    result = jira.transform_jira_item(raw)

    assert result["status_category"] == ""


@pytest.mark.asyncio
async def test_jira_fetch_items_uses_api_key_and_domain_and_returns_transformed_items(monkeypatch):
    """adapter 的 fetch_items：用解密後的 API key 加上網域抓資料，回傳已經拉平成前端格式的 issue。"""
    calls = []

    async def fake_fetch(api_key, domain):
        calls.append((api_key, domain))
        return [{"id": "1", "key": "JIRA-1", "fields": {"summary": "任務", "status": {"name": "To Do"}}}]

    monkeypatch.setattr(jira, "fetch_jira_user_issues", fake_fetch)

    items = await jira.JIRA.fetch_items({"api_key": "jira-key", "domain": "team.atlassian.net"})

    assert calls == [("jira-key", "team.atlassian.net")]
    assert items[0]["key"] == "JIRA-1"
    assert items[0]["title"] == "任務"


def test_jira_requests_resolutiondate_field():
    """沒指定 resolutiondate，Jira 不會回傳解決時間，完成時間就統計不到。"""
    assert "resolutiondate" in jira.JIRA_ISSUE_FIELDS.split(",")


def test_transform_jira_item_keeps_resolution_date_for_completion_time():
    """Jira 的時區格式是 +0800（沒有冒號）。"""
    raw = {
        "id": "1", "key": "JIRA-1",
        "fields": {"status": {"name": "完成", "statusCategory": {"key": "done"}},
                   "resolutiondate": "2026-10-02T10:00:00.000+0800"},
    }
    unresolved = {"id": "2", "key": "JIRA-2", "fields": {"status": {"name": "To Do"}, "resolutiondate": None}}

    assert jira.JIRA.completed_at(jira.transform_jira_item(raw)) == datetime(2026, 10, 2, 2, 0, tzinfo=timezone.utc)
    assert jira.JIRA.completed_at(jira.transform_jira_item(unresolved)) is None


def test_transform_jira_item_converts_times_to_utc_datetime():
    """AC19：updated、resolutiondate 轉成 UTC datetime（Jira 的時區是 +0800 這種沒有冒號的格式），缺值存 None 而不是空字串。"""
    raw = {
        "id": "1", "key": "JIRA-1",
        "fields": {"status": {"name": "完成", "statusCategory": {"key": "done"}},
                   "updated": "2026-10-02T10:00:00.000+0800",
                   "resolutiondate": "2026-10-02T09:00:00.000+0800"},
    }
    missing = {"id": "2", "key": "JIRA-2", "fields": {"status": {"name": "To Do"}}}

    result = jira.transform_jira_item(raw)
    empty = jira.transform_jira_item(missing)

    assert result["updated_at"] == datetime(2026, 10, 2, 2, 0, tzinfo=timezone.utc)
    assert result["resolved_at"] == datetime(2026, 10, 2, 1, 0, tzinfo=timezone.utc)
    assert result["updated_at"].utcoffset().total_seconds() == 0
    assert empty["updated_at"] is None
    assert empty["resolved_at"] is None


def test_jira_completed_at_accepts_stored_datetime_and_old_string():
    """AC19：資料庫讀出的 resolved_at 可能是新格式（datetime）或舊的 +0800 字串；不帶時區的 datetime 視為 UTC。"""
    expected = datetime(2026, 10, 2, 2, 0, tzinfo=timezone.utc)

    assert jira.JIRA.completed_at({"resolved_at": datetime(2026, 10, 2, 2, 0)}) == expected
    assert jira.JIRA.completed_at({"resolved_at": "2026-10-02T10:00:00.000+0800"}) == expected


def test_jira_issue_schema_reads_old_string_times_from_database():
    """AC19：下次同步前，資料庫裡還有舊格式（+0800 字串、缺值存的空字串），回應時不能驗證失敗。"""
    from schemas.jira import JiraIssue

    base = {"id": "1", "key": "JIRA-1", "title": "t", "status": "s", "assignee": "", "avatar": "", "type": "", "iconUrl": ""}

    old = JiraIssue(**base, updated_at="2026-10-02T10:00:00.000+0800", resolved_at="2026-10-02T10:00:00.000+0800")
    old_empty = JiraIssue(**base, updated_at="")
    new = JiraIssue(**base, updated_at=None)

    assert old.updated_at == datetime(2026, 10, 2, 2, 0, tzinfo=timezone.utc)
    assert old.resolved_at == datetime(2026, 10, 2, 2, 0, tzinfo=timezone.utc)
    assert old_empty.updated_at is None
    assert new.updated_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code, retryable, error_code", [
    (401, False, "REAUTH_REQUIRED"),
    (403, False, "REAUTH_REQUIRED"),
    (404, False, "REAUTH_REQUIRED"),
    (400, False, "INTERNAL_ERROR"),
    (429, True, "RATE_LIMITED"),
    (500, True, "UPSTREAM_ERROR"),
    (409, True, "UPSTREAM_ERROR"),
    (301, True, "UPSTREAM_ERROR"),
])
async def test_fetch_jira_classifies_error_responses(monkeypatch, status_code, retryable, error_code):
    """AC6：Jira 的錯誤回應依需求 5 分類；404 算憑證失效，detail 請使用者確認網域。"""
    mock_http(monkeypatch, httpx.Response(status_code, json={"errorMessages": ["x"]}))

    with pytest.raises((NonRetryableError, UpstreamError)) as exc_info:
        await jira.fetch_jira_user_issues("fake_key", "fake.atlassian.net")

    assert isinstance(exc_info.value, UpstreamError if retryable else NonRetryableError)
    assert exc_info.value.error_code == error_code
    if status_code == 404:
        assert exc_info.value.detail == "Jira 網域可能已失效，請到設定確認或重新連結"


@pytest.mark.asyncio
async def test_fetch_jira_unparsable_response_is_invalid_response(monkeypatch):
    """AC6：Jira 回應不是 JSON → 可重試的 InvalidResponseError。"""
    mock_http(monkeypatch, httpx.Response(200, content=b"<html>"))

    with pytest.raises(InvalidResponseError):
        await jira.fetch_jira_user_issues("fake_key", "fake.atlassian.net")


# ---------- 連結帳號時驗證 API key 與網域（fetch_jira_userinfo） ----------

@pytest.mark.asyncio
async def test_fetch_jira_userinfo_success(monkeypatch):
    """Jira 回 200 → 呼叫該網域的 /myself，回傳統一格式的使用者資訊（username 來自 displayName）。"""
    requests = mock_http(monkeypatch, httpx.Response(200, json={"displayName": "Jira Tester", "avatarUrls": {"48x48": "https://avatar.com"}}))

    result = await jira.fetch_jira_userinfo("base64key", "example.atlassian.net")

    assert result == {"username": "Jira Tester", "avatar_url": "https://avatar.com"}
    assert str(requests[0].url) == "https://example.atlassian.net/rest/api/3/myself"
    assert requests[0].headers["Authorization"] == "Basic base64key"


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code, error_code", [(401, "INVALID_CREDENTIALS"), (404, "INVALID_CREDENTIALS"), (500, "UPSTREAM_ERROR")])
async def test_fetch_jira_userinfo_error_status(monkeypatch, status_code, error_code):
    """API key 無效（401）或網域不存在（404）要請使用者重填；其他錯誤是 Jira 的問題。"""
    mock_http(monkeypatch, httpx.Response(status_code))

    with pytest.raises(AppError) as exc_info:
        await jira.fetch_jira_userinfo("bad_key", "example.atlassian.net")
    assert exc_info.value.error_code == error_code


@pytest.mark.asyncio
async def test_fetch_jira_userinfo_connection_error(monkeypatch):
    """連不上 Jira → UPSTREAM_ERROR。"""
    mock_http(monkeypatch, httpx.ConnectError("Jira 掛了"))

    with pytest.raises(AppError) as exc_info:
        await jira.fetch_jira_userinfo("base64key", "example.atlassian.net")
    assert exc_info.value.error_code == "UPSTREAM_ERROR"
