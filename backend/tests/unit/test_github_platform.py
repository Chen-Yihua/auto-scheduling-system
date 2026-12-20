import httpx
import pytest
from datetime import datetime, timezone
import platforms.github as github_mod
from platforms.platform_fetch_retry import InvalidResponseError, NonRetryableError, UpstreamError
from core.errors import AppError
from tests.http_mock import mock_http


def _search_page(items):
    return httpx.Response(200, json={"items": items})


@pytest.mark.asyncio
async def test_fetch_github_user_issues(monkeypatch):
    """使用者同時有 issue 和 PR → 回傳的清單兩種都要包含，每個請求都帶 token 與 X-GitHub-Api-Version。"""
    def handler(request):
        if "is:issue" in request.url.params["q"]:
            return _search_page([{"number": 1, "title": "Issue 1"}])
        return _search_page([{"number": 2, "title": "PR 2", "pull_request": {}}])

    requests = mock_http(monkeypatch, handler)

    result = await github_mod.fetch_github_user_issues("fake_token")

    assert [item["title"] for item in result] == ["Issue 1", "PR 2"]
    assert [r.url.params["q"] for r in requests] == ["involves:@me is:issue", "involves:@me is:pull-request"]
    assert all(r.url.host == "api.github.com" for r in requests)
    assert all(r.headers["Authorization"] == "Bearer fake_token" for r in requests)
    assert all(r.headers["X-GitHub-Api-Version"] == github_mod.GITHUB_API_VERSION for r in requests)


@pytest.mark.asyncio
async def test_fetch_github_user_issues_paginates_full_pages(monkeypatch):
    """一頁抓滿代表可能還有下一頁，要繼續抓，不能只抓第一頁。"""
    # 第 1 頁回滿 2 筆（等於這次測試用的 per_page=2），第 2 頁只回 1 筆代表抓到底了
    def handler(request):
        if request.url.params["page"] == "1":
            return _search_page([{"number": 1}, {"number": 2}])
        return _search_page([{"number": 3}])

    requests = mock_http(monkeypatch, handler)

    result = await github_mod.fetch_github_user_issues("fake_token", per_page=2)

    assert [(r.url.params["q"], r.url.params["page"]) for r in requests] == [
        ("involves:@me is:issue", "1"),
        ("involves:@me is:issue", "2"),
        ("involves:@me is:pull-request", "1"),
        ("involves:@me is:pull-request", "2"),
    ]
    assert len(result) == 6  # 每個 query 3 筆 x 2 個 query


@pytest.mark.asyncio
async def test_fetch_github_user_issues_stops_at_max_pages_safety_cap(monkeypatch):
    """就算 GitHub 一直回滿頁（理論上不該發生），也要在 GITHUB_MAX_PAGES 停下來，不能無限翻頁。"""
    requests = mock_http(monkeypatch, lambda request: _search_page([{"number": 1}]))

    await github_mod.fetch_github_user_issues("fake_token", per_page=1)

    assert len(requests) == 2 * github_mod.GITHUB_MAX_PAGES


def test_transform_github_item_issue():
    """一般 issue 的欄位對應正確，id 用全域 id 而不是 number，isPR 為 False。"""
    raw = {
        "id": 9000123,
        "number": 123,
        "title": "Test issue",
        "state": "open",
        "created_at": "2024-01-01T00:00:00Z",
        "updated_at": "2024-01-02T00:00:00Z",
        "html_url": "https://github.com/example/repo/issues/123",
        "user": {"login": "alice", "avatar_url": "https://avatar"},
        "labels": [{"name": "bug"}],
        "comments": 3
    }

    result = github_mod.transform_github_item(raw)

    assert result["id"] == 9000123
    assert result["number"] == 123
    assert result["platform_title"] == "Test issue"
    assert result["platform_status"] == "open"
    assert result["platform_url"] == "https://github.com/example/repo/issues/123"
    assert result["isPR"] is False
    assert result["author"]["username"] == "alice"
    assert result["author"]["avatar"] == "https://avatar"
    assert result["labels"] == ["bug"]
    assert result["comments"] == 3


def test_transform_github_item_pr():
    """有 pull_request 欄位代表是 PR → isPR 為 True；沒有任何 label 時要是空清單。"""
    raw = {
        "id": 9000456,
        "number": 456,
        "title": "Add feature",
        "state": "open",
        "created_at": "2024-01-03T00:00:00Z",
        "updated_at": "2024-01-04T00:00:00Z",
        "html_url": "https://github.com/example/repo/pull/456",
        "user": {"login": "bob", "avatar_url": "https://avatar2"},
        "labels": [],
        "comments": 1,
        "pull_request": {} 
    }

    result = github_mod.transform_github_item(raw)

    assert result["id"] == 9000456
    assert result["number"] == 456
    assert result["isPR"] is True
    assert result["labels"] == []  # 沒有任何 label 是正常狀態，該回空清單，不是 None 或例外


def test_transform_github_item_tolerates_missing_optional_fields():
    """只帶必要欄位時也不能出錯：選填欄位（user、labels、comments）缺了就退回 None 或空清單。"""
    raw = {
        "id": 9000789,
        "number": 789,
        "title": "Minimal item",
        "state": "closed",
        "created_at": "2024-01-05T00:00:00Z",
        "html_url": "https://github.com/example/repo/issues/789",
    }

    result = github_mod.transform_github_item(raw)

    assert result["id"] == 9000789
    assert result["number"] == 789
    assert result["author"] == {"username": None, "avatar": None}
    assert result["labels"] == []
    assert result["comments"] is None
    assert result["isPR"] is False


@pytest.mark.asyncio
async def test_github_fetch_items_uses_token_and_returns_transformed_items(monkeypatch):
    """adapter 的 fetch_items：用解密後的 token 抓資料，回傳已經轉成前端格式的項目。"""
    calls = []

    async def fake_fetch(token):
        calls.append(token)
        return [{
            "id": 9000001, "number": 1, "title": "Fix bug", "state": "open",
            "created_at": "2024-01-01T00:00:00Z", "html_url": "https://github.com/a/repo/issues/1",
        }]

    monkeypatch.setattr(github_mod, "fetch_github_user_issues", fake_fetch)

    items = await github_mod.GITHUB.fetch_items({"token": "gh-token"})

    assert calls == ["gh-token"]
    assert items[0]["id"] == 9000001
    assert items[0]["platform_url"] == "https://github.com/a/repo/issues/1"


def test_transform_github_item_keeps_closed_at_as_platform_completed_at():
    """closed_at 存成 platform_completed_at，是統計完成時間的依據；還開著的 issue 是 None。"""
    base = {"id": 1, "number": 1, "title": "t", "created_at": "2024-01-01T00:00:00Z", "html_url": "u"}

    closed = github_mod.transform_github_item({**base, "state": "closed", "closed_at": "2024-01-03T00:00:00Z"})
    still_open = github_mod.transform_github_item({**base, "state": "open", "closed_at": None})

    assert github_mod.GITHUB.completed_at(closed) == datetime(2024, 1, 3, tzinfo=timezone.utc)
    assert github_mod.GITHUB.completed_at(still_open) is None


def test_transform_github_item_converts_closed_at_to_utc_datetime_and_drops_other_times():
    """AC5：closed_at 轉成 UTC datetime 存成 platform_completed_at，缺值存 None；不再抓 created_at、updated_at。"""
    base = {"id": 1, "number": 1, "title": "t", "state": "closed", "html_url": "u", "created_at": "2026-10-01T08:00:00Z"}

    full = github_mod.transform_github_item({
        **base, "updated_at": "2026-10-02T10:00:00+08:00", "closed_at": "2026-10-03T08:30:00+08:00",
    })
    missing = github_mod.transform_github_item(base)

    assert full["platform_completed_at"] == datetime(2026, 10, 3, 0, 30, tzinfo=timezone.utc)
    assert missing["platform_completed_at"] is None
    assert not {"created_at", "updated_at", "closed_at"} & full.keys()


def test_github_completed_at_reads_platform_completed_at_and_treats_naive_datetime_as_utc():
    """資料庫讀出的 platform_completed_at 不帶時區（MongoDB 只存 UTC），視為 UTC。"""
    expected = datetime(2026, 10, 3, 0, 30, tzinfo=timezone.utc)

    assert github_mod.GITHUB.completed_at({"platform_completed_at": datetime(2026, 10, 3, 0, 30)}) == expected


def test_github_is_done_reads_platform_status():
    """AC39：平台狀態是 closed 才算完成。"""
    assert github_mod.GITHUB.is_done({"platform_status": "closed"}) is True
    assert github_mod.GITHUB.is_done({"platform_status": "open"}) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code, headers, body, retryable, error_code", [
    (403, {"x-ratelimit-remaining": "0"}, {"message": "API rate limit exceeded"}, False, "RATE_LIMITED"),
    (403, {"retry-after": "60"}, {"message": "slow down"}, False, "RATE_LIMITED"),
    (403, {}, {"message": "You have exceeded a secondary rate limit. Please wait."}, False, "RATE_LIMITED"),
    (429, {}, {"message": "too many"}, False, "RATE_LIMITED"),
    (401, {}, {"message": "Bad credentials"}, False, "REAUTH_REQUIRED"),
    (403, {"x-ratelimit-remaining": "42"}, {"message": "Resource not accessible by personal access token"}, False, "REAUTH_REQUIRED"),
    (400, {}, {"message": "bad"}, False, "INTERNAL_ERROR"),
    (404, {}, {"message": "Not Found"}, False, "UPSTREAM_ERROR"),
    (500, {}, {"message": "oops"}, True, "UPSTREAM_ERROR"),
    (422, {}, {"message": "Validation Failed"}, False, "UPSTREAM_ERROR"),
    (302, {}, {}, False, "UPSTREAM_ERROR"),
], ids=["403-remaining-0", "403-retry-after", "403-secondary", "429", "401", "403-no-rate-limit",
        "400", "404", "500", "other-4xx", "3xx"])
async def test_fetch_github_classifies_error_responses(monkeypatch, status_code, headers, body, retryable, error_code):
    """AC5、AC6：GitHub 的錯誤回應依需求 5 分成可否重試與 error_code；只有 REAUTH_REQUIRED 算憑證失效；限流帶 10 秒內的 Retry-After 才重試，見 test_fetch_github_rate_limit_retries_only_when_wait_is_short。"""
    mock_http(monkeypatch, httpx.Response(status_code, headers=headers, json=body))

    with pytest.raises((NonRetryableError, UpstreamError)) as exc_info:
        await github_mod.fetch_github_user_issues("fake_token")

    assert isinstance(exc_info.value, UpstreamError if retryable else NonRetryableError)
    assert exc_info.value.error_code == error_code
    if isinstance(exc_info.value, NonRetryableError):
        assert exc_info.value.auth_error is (error_code == "REAUTH_REQUIRED")


@pytest.mark.asyncio
async def test_fetch_github_unparsable_response_is_retryable_invalid_response(monkeypatch):
    """AC6：回應不是 JSON → 可重試的 InvalidResponseError（沒有舊資料時 500 UPSTREAM_ERROR）。"""
    mock_http(monkeypatch, httpx.Response(200, content=b"<html>"))

    with pytest.raises(InvalidResponseError):
        await github_mod.fetch_github_user_issues("fake_token")


@pytest.mark.asyncio
async def test_github_fetch_items_missing_field_is_invalid_response(monkeypatch):
    """AC6：回應少欄位（轉換時 KeyError）→ InvalidResponseError，不是程式錯誤。"""

    async def fake_fetch(token):
        return [{"id": 1}]

    monkeypatch.setattr(github_mod, "fetch_github_user_issues", fake_fetch)

    with pytest.raises(InvalidResponseError):
        await github_mod.GITHUB.fetch_items({"token": "t"})


# ---------- 連結帳號時驗證 token（fetch_github_userinfo） ----------

@pytest.mark.asyncio
async def test_fetch_github_userinfo_success(monkeypatch):
    """GitHub 回 200 → 用 token 呼叫 /user，回傳統一格式的使用者資訊（username 來自 login）。"""
    requests = mock_http(monkeypatch, httpx.Response(200, json={"login": "tester", "avatar_url": "https://avatar.com"}))

    result = await github_mod.fetch_github_userinfo("token123")

    assert result == {"username": "tester", "avatar_url": "https://avatar.com"}
    assert str(requests[0].url) == "https://api.github.com/user"
    assert requests[0].headers["Authorization"] == "Bearer token123"


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code, error_code", [(401, "INVALID_CREDENTIALS"), (404, "UPSTREAM_ERROR")])
async def test_fetch_github_userinfo_error_status(monkeypatch, status_code, error_code):
    """token 無效（401）要請使用者重填；其他錯誤（例如 404）是 GitHub 的問題。"""
    mock_http(monkeypatch, httpx.Response(status_code))

    with pytest.raises(AppError) as exc_info:
        await github_mod.fetch_github_userinfo("bad_token")
    assert exc_info.value.error_code == error_code


@pytest.mark.asyncio
async def test_fetch_github_userinfo_connection_error(monkeypatch):
    """連不上 GitHub → UPSTREAM_ERROR。"""
    mock_http(monkeypatch, httpx.ConnectError("GitHub 掛了"))

    with pytest.raises(AppError) as exc_info:
        await github_mod.fetch_github_userinfo("token123")
    assert exc_info.value.error_code == "UPSTREAM_ERROR"


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_after, retried", [("5", True), ("10", True), ("11", False)])
async def test_fetch_github_rate_limit_retries_only_when_wait_is_short(monkeypatch, retry_after, retried):
    """限流帶 Retry-After：10 秒內 → 可重試，帶著要等的秒數；超過 10 秒 → 不重試，直接回 429。"""
    mock_http(monkeypatch, httpx.Response(429, headers={"retry-after": retry_after}, json={"message": "too many"}))

    with pytest.raises((NonRetryableError, UpstreamError)) as exc_info:
        await github_mod.fetch_github_user_issues("fake_token")

    assert isinstance(exc_info.value, UpstreamError if retried else NonRetryableError)
    assert exc_info.value.error_code == "RATE_LIMITED"
    if retried:
        assert exc_info.value.retry_after == int(retry_after)
