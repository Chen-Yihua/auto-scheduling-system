import httpx
import pytest
from datetime import datetime, timezone
from platforms import jira
from platforms.platform_fetch_retry import InvalidResponseError, NonRetryableError, UpstreamError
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

    assert result["platform_status"] == "已完成"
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
    assert items[0]["platform_title"] == "任務"


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [("duedate", "not-a-date"), ("resolutiondate", "not-a-date")])
async def test_jira_fetch_items_invalid_date_is_invalid_response(monkeypatch, field, value):
    """duedate、resolutiondate 格式不合法 → InvalidResponseError（UPSTREAM_ERROR），不是未處理的 ValueError。"""
    async def fake_fetch(api_key, domain):
        return [{"id": "1", "key": "JIRA-1", "fields": {"summary": "任務", "status": {"name": "To Do"}, field: value}}]

    monkeypatch.setattr(jira, "fetch_jira_user_issues", fake_fetch)

    with pytest.raises(InvalidResponseError):
        await jira.JIRA.fetch_items({"api_key": "k", "domain": "d.atlassian.net"})


def test_jira_requests_resolutiondate_priority_and_duedate_but_not_updated():
    """AC6、AC8、AC9：沒指定 resolutiondate、priority、duedate，Jira 不會回傳；updated 系統用不到，不抓。"""
    fields = jira.JIRA_ISSUE_FIELDS.split(",")

    assert {"resolutiondate", "priority", "duedate"} <= set(fields)
    assert "updated" not in fields


def test_transform_jira_item_keeps_resolution_date_as_platform_completed_at():
    """Jira 的時區格式是 +0800（沒有冒號）；缺值存 None 而不是空字串。"""
    raw = {
        "id": "1", "key": "JIRA-1",
        "fields": {"status": {"name": "完成", "statusCategory": {"key": "done"}},
                   "resolutiondate": "2026-10-02T09:00:00.000+0800"},
    }
    unresolved = {"id": "2", "key": "JIRA-2", "fields": {"status": {"name": "To Do"}, "resolutiondate": None}}

    result = jira.transform_jira_item(raw)

    assert result["platform_completed_at"] == datetime(2026, 10, 2, 1, 0, tzinfo=timezone.utc)
    assert jira.JIRA.completed_at(result) == datetime(2026, 10, 2, 1, 0, tzinfo=timezone.utc)
    assert jira.transform_jira_item(unresolved)["platform_completed_at"] is None
    assert "updated_at" not in result and "resolved_at" not in result


def test_jira_completed_at_treats_naive_datetime_as_utc():
    """資料庫讀出的 platform_completed_at 不帶時區（MongoDB 只存 UTC），視為 UTC。"""
    expected = datetime(2026, 10, 2, 2, 0, tzinfo=timezone.utc)

    assert jira.JIRA.completed_at({"platform_completed_at": datetime(2026, 10, 2, 2, 0)}) == expected


def test_jira_is_done_reads_status_category():
    """AC41：用 status_category 判斷完成，不看自訂的 platform_status。"""
    assert jira.JIRA.is_done({"status_category": "done", "platform_status": "進行中"}) is True
    assert jira.JIRA.is_done({"status_category": "indeterminate", "platform_status": "已完成"}) is False


@pytest.mark.parametrize("priority, expected", [
    ({"name": "Highest"}, "High"),
    ({"name": "High"}, "High"),
    ({"name": "Medium"}, "Medium"),
    ({"name": "Low"}, "Low"),
    ({"name": "Lowest"}, "Low"),
    (None, None),
    ({"name": "Blocker"}, None),
])
def test_transform_jira_item_maps_priority(priority, expected):
    """AC8：Highest、High → High；Medium → Medium；Low、Lowest → Low；沒有優先度或是其他名稱 → None。"""
    raw = {"id": "1", "key": "JIRA-1", "fields": {"priority": priority}}

    assert jira.transform_jira_item(raw)["platform_priority"] == expected


def test_transform_jira_item_due_date_is_end_of_day_in_taiwan_time():
    """AC9：duedate 只有日期，存成那天 23:59（台灣時間）；沒有時是 None。"""
    with_due = {"id": "1", "key": "JIRA-1", "fields": {"duedate": "2026-12-10"}}
    without = {"id": "2", "key": "JIRA-2", "fields": {"duedate": None}}

    assert jira.transform_jira_item(with_due)["platform_due_date"] == datetime(2026, 12, 10, 15, 59, tzinfo=timezone.utc)
    assert jira.transform_jira_item(without)["platform_due_date"] is None


def test_transform_jira_item_fields_are_the_documented_set():
    """AC6：轉換後的欄位剛好是需求 3、4 列的欄位。"""
    result = jira.transform_jira_item({"id": "1", "key": "JIRA-1", "fields": {}})

    assert set(result) == {
        "id", "key", "platform_title", "platform_status", "status_category", "platform_completed_at",
        "platform_priority", "platform_due_date", "assignee", "avatar", "type", "iconUrl",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code, retryable, error_code", [
    (401, False, "REAUTH_REQUIRED"),
    (403, False, "REAUTH_REQUIRED"),
    (404, False, "REAUTH_REQUIRED"),
    (400, False, "INTERNAL_ERROR"),
    (429, False, "RATE_LIMITED"),
    (500, True, "UPSTREAM_ERROR"),
    (409, False, "UPSTREAM_ERROR"),
    (301, False, "UPSTREAM_ERROR"),
])
async def test_fetch_jira_classifies_error_responses(monkeypatch, status_code, retryable, error_code):
    """AC6：Jira 的錯誤回應依需求 5 分類；404 算憑證失效，detail 請使用者確認網域；限流帶 10 秒內的 Retry-After 才重試。"""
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


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_after, retried", [("5", True), ("11", False)])
async def test_fetch_jira_rate_limit_retries_only_when_wait_is_short(monkeypatch, retry_after, retried):
    """限流帶 Retry-After：10 秒內 → 可重試，帶著要等的秒數；超過 10 秒 → 不重試，直接回 429。"""
    mock_http(monkeypatch, httpx.Response(429, headers={"retry-after": retry_after}, json={"errorMessages": ["x"]}))

    with pytest.raises((NonRetryableError, UpstreamError)) as exc_info:
        await jira.fetch_jira_user_issues("fake_key", "fake.atlassian.net")

    assert isinstance(exc_info.value, UpstreamError if retried else NonRetryableError)
    assert exc_info.value.error_code == "RATE_LIMITED"
    if retried:
        assert exc_info.value.retry_after == int(retry_after)
