import hashlib
import hmac
import json
import httpx
import pytest
from core.errors import AppError
from unittest.mock import MagicMock
from tests.http_mock import mock_http

import routers.pr_review_webhook as webhook_router


class FakeRequest:
    """github_webhook 只用到 request.body()，用一個假 Request 就夠了。"""
    def __init__(self, payload: dict):
        self._raw = json.dumps(payload).encode()

    async def body(self):
        return self._raw


class FakeGithubAndDiscord:
    """假的 GitHub 與 Discord：記下貼到 Discord 的內容與 PR 留言。files、discord 是 httpx.Response 或要丟的 httpx 例外。"""

    def __init__(self, monkeypatch, files=None, discord=None):
        self.files = files or httpx.Response(200, json=[{"filename": "app.py"}])
        self.discord = discord or httpx.Response(204)
        self.discord_posts: list[tuple[str, dict]] = []
        self.comments: list[str] = []
        self.requests = mock_http(monkeypatch, self._answer)

    def _answer(self, request: httpx.Request):
        if request.method == "GET" and request.url.path.endswith("/files"):
            return self.files
        if request.method == "POST" and request.url.host == "discord.com":
            self.discord_posts.append((str(request.url), json.loads(request.content)))
            return self.discord
        if request.method == "POST" and request.url.path.endswith("/comments"):
            self.comments.append(json.loads(request.content)["body"])
            return httpx.Response(201)
        raise AssertionError(f"沒預期的請求：{request.method} {request.url}")


def _patch_gemini(monkeypatch, fake):
    """把 client.aio.models.generate_content 換成假的；fake 是同步函式，這裡包成 async。"""
    async def fake_async(**kwargs):
        return fake(**kwargs)
    monkeypatch.setattr(webhook_router.client.aio.models, "generate_content", fake_async)


def _sign(secret: str, raw_body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()


def _pr_payload(action, merged=False, base_ref="main"):
    return {
        "action": action,
        "pull_request": {
            "number": 42,
            "title": "Fix bug",
            "body": "desc",
            "html_url": "https://github.com/owner/repo/pull/42",
            "merged": merged,
            "merged_at": "2024-01-01T00:00:00Z",
            "commits": 3,
            "user": {"login": "alice"},
            "base": {"ref": base_ref},
        },
        "repository": {"full_name": "owner/repo"},
    }


def _mock_gemini_response(monkeypatch):
    fake_response = MagicMock()
    fake_response.text = json.dumps(
        {"summary": "摘要", "frontend": None, "backend": None, "refactor": None}
    )
    _patch_gemini(monkeypatch, lambda **kwargs: fake_response)


async def _call_webhook(monkeypatch, payload, secret="test-secret", event="pull_request"):
    monkeypatch.setattr(webhook_router, "GITHUB_WEBHOOK_SECRET", secret)
    request = FakeRequest(payload)
    raw_body = await request.body()
    signature = _sign(secret, raw_body) if secret else None
    return await webhook_router.github_webhook(
        request, x_hub_signature_256=signature, x_github_event=event
    )


# ========== open PR：貼 PR 摘要用的 Discord webhook ==========

@pytest.mark.asyncio
async def test_open_pr_posts_to_configured_mr_webhook(monkeypatch):
    """新開的 PR → 用 Gemini 產生摘要，貼到有設定的 PR 摘要 Discord webhook。"""
    monkeypatch.setattr(webhook_router, "DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/test/mr")
    monkeypatch.setattr(webhook_router, "MAIN_WEBHOOK_URL", None)
    monkeypatch.setenv("GITHUB_BOT_TOKEN", "dummy")

    http = FakeGithubAndDiscord(monkeypatch)
    _mock_gemini_response(monkeypatch)

    await _call_webhook(monkeypatch, _pr_payload("opened"))

    assert [url for url, _ in http.discord_posts] == ["https://discord.com/api/webhooks/test/mr"]


@pytest.mark.asyncio
async def test_open_pr_falls_back_when_fetching_changed_files_fails(monkeypatch):
    """抓變更檔案失敗 → 用「無法取得變更檔案」代替，繼續產生摘要。"""
    monkeypatch.setattr(webhook_router, "DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/test/mr")
    monkeypatch.setattr(webhook_router, "MAIN_WEBHOOK_URL", None)
    monkeypatch.setenv("GITHUB_BOT_TOKEN", "dummy")

    http = FakeGithubAndDiscord(monkeypatch, files=httpx.ConnectError("GitHub API 連不上"))

    captured_prompt = {}

    def fake_generate_content(**kwargs):
        captured_prompt["contents"] = kwargs.get("contents")
        fake_response = MagicMock()
        fake_response.text = json.dumps(
            {"summary": "摘要", "frontend": None, "backend": None, "refactor": None}
        )
        return fake_response

    _patch_gemini(monkeypatch, fake_generate_content)

    # 不會因為抓變更檔案出錯而讓整支處理當掉
    await _call_webhook(monkeypatch, _pr_payload("opened"))

    assert [url for url, _ in http.discord_posts] == ["https://discord.com/api/webhooks/test/mr"]
    assert "無法取得變更檔案" in captured_prompt["contents"]


@pytest.mark.asyncio
async def test_open_pr_skips_discord_when_webhook_not_configured(monkeypatch):
    """沒設定 PR 摘要的 Discord webhook 網址 → 不對任何 discord.com 網址發送。"""
    monkeypatch.setattr(webhook_router, "DISCORD_WEBHOOK_URL", None)
    monkeypatch.setattr(webhook_router, "MAIN_WEBHOOK_URL", None)
    monkeypatch.setenv("GITHUB_BOT_TOKEN", "dummy")

    http = FakeGithubAndDiscord(monkeypatch)
    _mock_gemini_response(monkeypatch)

    await _call_webhook(monkeypatch, _pr_payload("opened"))

    assert http.discord_posts == []
    assert len(http.comments) == 1


# ========== merge 到 main：合併通知用的 Discord webhook ==========

@pytest.mark.asyncio
async def test_merge_to_main_posts_to_configured_main_webhook(monkeypatch):
    """PR 合併到 main → 發合併通知到有設定的 main Discord webhook（只發一次）。"""
    monkeypatch.setattr(webhook_router, "DISCORD_WEBHOOK_URL", None)
    monkeypatch.setattr(webhook_router, "MAIN_WEBHOOK_URL", "https://discord.com/api/webhooks/test/main")

    http = FakeGithubAndDiscord(monkeypatch)

    await _call_webhook(monkeypatch, _pr_payload("closed", merged=True, base_ref="main"))

    assert [url for url, _ in http.discord_posts] == ["https://discord.com/api/webhooks/test/main"]


@pytest.mark.asyncio
async def test_merge_to_main_skips_discord_when_webhook_not_configured(monkeypatch):
    """PR 合併到 main、但沒設定 main webhook 網址 → 不發送任何通知。"""
    monkeypatch.setattr(webhook_router, "DISCORD_WEBHOOK_URL", None)
    monkeypatch.setattr(webhook_router, "MAIN_WEBHOOK_URL", None)

    http = FakeGithubAndDiscord(monkeypatch)

    await _call_webhook(monkeypatch, _pr_payload("closed", merged=True, base_ref="main"))

    assert http.requests == []


@pytest.mark.asyncio
async def test_closed_but_not_merged_does_not_post_merge_notification(monkeypatch):
    """PR 被關掉但沒有 merge → 不發合併通知。"""
    monkeypatch.setattr(webhook_router, "DISCORD_WEBHOOK_URL", None)
    monkeypatch.setattr(webhook_router, "MAIN_WEBHOOK_URL", "https://discord.com/api/webhooks/test/main")

    http = FakeGithubAndDiscord(monkeypatch)

    await _call_webhook(monkeypatch, _pr_payload("closed", merged=False, base_ref="main"))

    assert http.requests == []


@pytest.mark.asyncio
async def test_no_hardcoded_discord_url_left_in_source():
    """原始碼裡不能寫死任何 Discord webhook 網址（網址屬於機密，只能從環境變數讀）。"""
    import inspect
    source = inspect.getsource(webhook_router)
    assert "discord.com/api/webhooks/" not in source


# ========== Gemini 失敗時，例外細節不該外洩到公開的 PR 留言 ==========

@pytest.mark.asyncio
async def test_gemini_failure_does_not_leak_exception_detail_to_public_comment(monkeypatch, caplog):
    """Gemini 失敗 → PR 留言只有通用訊息，例外內容只記在 log。"""
    monkeypatch.setattr(webhook_router, "DISCORD_WEBHOOK_URL", None)
    monkeypatch.setattr(webhook_router, "MAIN_WEBHOOK_URL", None)
    monkeypatch.setenv("GITHUB_BOT_TOKEN", "dummy")

    http = FakeGithubAndDiscord(monkeypatch)
    posted_comments = http.comments

    secret_detail = "internal database connection string leaked: mongodb://user:pass@10.0.0.5"

    def fake_generate_content(**kwargs):
        raise Exception(secret_detail)

    _patch_gemini(monkeypatch, fake_generate_content)

    import logging
    with caplog.at_level(logging.ERROR, logger="routers.pr_review_webhook"):
        await _call_webhook(monkeypatch, _pr_payload("opened"))

    assert len(posted_comments) == 1
    # 公開留言絕對不能出現例外訊息的內容
    assert secret_detail not in posted_comments[0]
    assert "無法" in posted_comments[0] or "失敗" in posted_comments[0]

    # 但完整的例外細節要留在後端 log，方便事後排查
    assert any(secret_detail in record.getMessage() or record.exc_info for record in caplog.records)


# ========== /webhook 必須驗證 X-Hub-Signature-256，不是誰都能打 ==========

@pytest.mark.asyncio
async def test_webhook_rejects_missing_signature(monkeypatch):
    """/webhook 沒帶 X-Hub-Signature-256 → 401。"""
    monkeypatch.setattr(webhook_router, "GITHUB_WEBHOOK_SECRET", "correct-secret")
    request = FakeRequest(_pr_payload("opened"))

    with pytest.raises(AppError) as exc_info:
        await webhook_router.github_webhook(request, x_hub_signature_256=None, x_github_event="pull_request")

    assert exc_info.value.error_code == "UNAUTHENTICATED"


@pytest.mark.asyncio
async def test_webhook_rejects_wrong_signature(monkeypatch):
    """簽章是用錯誤的密鑰算出來的 → 401。"""
    monkeypatch.setattr(webhook_router, "GITHUB_WEBHOOK_SECRET", "correct-secret")
    request = FakeRequest(_pr_payload("opened"))
    wrong_signature = _sign("wrong-secret", await request.body())

    with pytest.raises(AppError) as exc_info:
        await webhook_router.github_webhook(
            request, x_hub_signature_256=wrong_signature, x_github_event="pull_request"
        )

    assert exc_info.value.error_code == "UNAUTHENTICATED"


@pytest.mark.asyncio
async def test_webhook_rejects_everything_when_secret_not_configured(monkeypatch):
    """沒設定 GITHUB_WEBHOOK_SECRET → 一律拒絕（401），不能因為忘記設定就變成沒有保護。"""
    monkeypatch.setattr(webhook_router, "GITHUB_WEBHOOK_SECRET", None)
    request = FakeRequest(_pr_payload("opened"))

    with pytest.raises(AppError) as exc_info:
        await webhook_router.github_webhook(request, x_hub_signature_256=None, x_github_event="pull_request")

    assert exc_info.value.error_code == "UNAUTHENTICATED"


@pytest.mark.asyncio
async def test_webhook_accepts_correct_signature(monkeypatch):
    """簽章正確 → 通過驗證，回 {"status": "ok"}。"""
    # 用不會觸發其他動作的 ping 事件，只看驗證有沒有過
    monkeypatch.setattr(webhook_router, "DISCORD_WEBHOOK_URL", None)
    monkeypatch.setattr(webhook_router, "MAIN_WEBHOOK_URL", None)

    result = await _call_webhook(monkeypatch, {"zen": "Keep it logically awesome."}, event="ping")

    assert result == {"status": "ok"}


# ========== Gemini 格式錯誤、Discord 失敗時的處理 ==========

def _setup_open_pr(monkeypatch, gemini_payload, discord=None) -> FakeGithubAndDiscord:
    """open PR 情境的共用設定。"""
    monkeypatch.setattr(webhook_router, "DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/test/mr")
    monkeypatch.setattr(webhook_router, "MAIN_WEBHOOK_URL", None)
    _patch_gemini(monkeypatch, lambda **kwargs: MagicMock(text=json.dumps(gemini_payload)))
    return FakeGithubAndDiscord(monkeypatch, discord=discord)


@pytest.mark.asyncio
async def test_open_pr_keeps_summary_comment_when_discord_fails(monkeypatch):
    """Discord 連不上 → 只影響 Discord 通知，PR 留言照樣貼出摘要，不能被換成「摘要產生失敗」。"""
    github_comments = _setup_open_pr(
        monkeypatch,
        {"summary": "修正登入 bug", "frontend": None, "backend": None, "refactor": None},
        httpx.ConnectError("Discord 連不上"),
    ).comments

    await _call_webhook(monkeypatch, _pr_payload("opened"))

    assert len(github_comments) == 1
    assert "修正登入 bug" in github_comments[0]
    assert "自動摘要產生失敗" not in github_comments[0]


@pytest.mark.asyncio
async def test_open_pr_reports_failure_when_gemini_omits_summary(monkeypatch):
    """Gemini 回傳的 JSON 少了必填的 summary → PR 留言改成「摘要產生失敗」，也不發 Discord。"""
    http = _setup_open_pr(monkeypatch, {"frontend": "改了按鈕"})

    await _call_webhook(monkeypatch, _pr_payload("opened"))

    assert "自動摘要產生失敗" in http.comments[0]
    assert http.discord_posts == []


@pytest.mark.asyncio
async def test_open_pr_truncates_long_summary_to_discord_limits(monkeypatch):
    """Gemini 回很長的內容 → 截斷到 Discord 上限，否則 Discord 會整筆拒收；PR 留言則保留完整內容。"""
    long_text = "很長的建議" * 500
    http = _setup_open_pr(monkeypatch, {"summary": long_text, "frontend": long_text, "backend": None, "refactor": None})

    await _call_webhook(monkeypatch, _pr_payload("opened"))

    embed = http.discord_posts[0][1]["embeds"][0]
    assert len(embed["description"]) <= webhook_router.DISCORD_DESCRIPTION_LIMIT
    assert all(len(f["value"]) <= webhook_router.DISCORD_FIELD_LIMIT for f in embed["fields"])
    assert long_text in http.comments[0]


@pytest.mark.asyncio
async def test_open_pr_outbound_http_calls_all_set_timeout(monkeypatch):
    """打 GitHub、Discord 都要設 timeout，對方不回應時才不會一直卡住。"""
    http = _setup_open_pr(monkeypatch, {"summary": "摘要", "frontend": None, "backend": None, "refactor": None})

    await _call_webhook(monkeypatch, _pr_payload("opened"))

    # 抓變更檔案、Discord、PR 留言；沒設的話會是 httpx 預設的 5 秒
    expected = {webhook_router.GITHUB_TIMEOUT_SECONDS, webhook_router.DISCORD_TIMEOUT_SECONDS}
    assert len(http.requests) == 3
    assert all(r.extensions["timeout"]["read"] in expected for r in http.requests)


# ========== 沒設定密鑰：啟動時記一次 error log ==========

@pytest.fixture
def reload_webhook_router(monkeypatch):
    """重新載入 routers.pr_review_webhook 模擬啟動；結束後用原本的環境變數再載入一次。"""
    import importlib

    def reload(secret):
        if secret is None:
            monkeypatch.delenv("GITHUB_WEBHOOK_SECRET", raising=False)
        else:
            monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", secret)
        importlib.reload(webhook_router)

    yield reload
    monkeypatch.undo()
    importlib.reload(webhook_router)


def test_missing_secret_logs_one_error_at_startup(reload_webhook_router, caplog):
    """AC6：沒設定 GITHUB_WEBHOOK_SECRET → 模組載入（啟動）時記一次 error log，寫明缺哪一個設定。"""
    import logging

    with caplog.at_level(logging.ERROR, logger="routers.pr_review_webhook"):
        reload_webhook_router(None)

    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1
    assert "GITHUB_WEBHOOK_SECRET" in errors[0].getMessage()


def test_configured_secret_logs_no_error_at_startup(reload_webhook_router, caplog):
    """AC6：有設定密鑰時啟動不記 error，log 也不含密鑰值。"""
    import logging

    with caplog.at_level(logging.DEBUG, logger="routers.pr_review_webhook"):
        reload_webhook_router("gh-super-secret-value")

    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert "gh-super-secret-value" not in caplog.text


@pytest.mark.asyncio
async def test_request_without_configured_secret_does_not_log_error(monkeypatch, caplog):
    """AC7：沒設定密鑰時請求回 UNAUTHENTICATED，不在每個請求重複記 error，也不記簽章或 request body。"""
    import logging

    monkeypatch.setattr(webhook_router, "GITHUB_WEBHOOK_SECRET", None)
    payload = _pr_payload("opened")
    payload["pull_request"]["body"] = "secret-request-body-value"
    request = FakeRequest(payload)

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(AppError) as exc_info:
            await webhook_router.github_webhook(request, x_hub_signature_256="sha256=secret-signature", x_github_event="pull_request")

    assert exc_info.value.error_code == "UNAUTHENTICATED"
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert "secret-signature" not in caplog.text
    assert "secret-request-body-value" not in caplog.text


@pytest.mark.asyncio
async def test_invalid_payload_is_invalid_request(monkeypatch):
    """AC1：webhook payload 不是 JSON → INVALID_REQUEST（對照表 400）。"""
    secret = "test-secret"
    monkeypatch.setattr(webhook_router, "GITHUB_WEBHOOK_SECRET", secret)
    request = FakeRequest({})
    request._raw = b"not json"  # pyright: ignore

    with pytest.raises(AppError) as exc_info:
        await webhook_router.github_webhook(request, x_hub_signature_256=_sign(secret, b"not json"), x_github_event="pull_request")

    assert exc_info.value.error_code == "INVALID_REQUEST"
