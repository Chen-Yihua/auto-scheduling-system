"""POST /webhook 的限流（issue-100 需求 15～17）：每個來源 IP 每分鐘 30 次，`opened` 事件另外全部來源合計每小時 10 次。"""
import json

import pytest
from httpx import AsyncClient
from httpx._transports.asgi import ASGITransport

import routers.pr_review_webhook as webhook_router
from main import app
from tests.unit.test_pr_review_webhook import FakeGithubAndDiscord, _patch_gemini, _pr_payload, _sign

SECRET = "test-secret"
FAILED_COMMENT = "⚠️ 自動摘要產生失敗，請人工確認此次變更內容。"


@pytest.fixture
def pr_bot(monkeypatch, enabled_rate_limit):
    """PR 摘要機器人的假環境：兩個 Discord webhook 都設定、Gemini 與 GitHub、Discord 都是假的；回傳記錄。"""
    monkeypatch.setattr(webhook_router, "GITHUB_WEBHOOK_SECRET", SECRET)
    monkeypatch.setattr(webhook_router, "DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/test/mr")
    monkeypatch.setattr(webhook_router, "MAIN_WEBHOOK_URL", "https://discord.com/api/webhooks/test/main")
    monkeypatch.setenv("GITHUB_BOT_TOKEN", "dummy")

    http = FakeGithubAndDiscord(monkeypatch)
    gemini_calls = []

    def fake_generate_content(**kwargs):
        gemini_calls.append(kwargs)
        from unittest.mock import MagicMock
        return MagicMock(text=json.dumps({"summary": "摘要", "frontend": None, "backend": None, "refactor": None}))

    _patch_gemini(monkeypatch, fake_generate_content)
    return {"http": http, "gemini_calls": gemini_calls}


def _opened(pr_number: int) -> dict:
    payload = _pr_payload("opened")
    payload["pull_request"]["number"] = pr_number
    return payload


async def _send(payload, event="pull_request", ip="1.1.1.1"):
    raw = json.dumps(payload).encode()
    headers = {"X-Hub-Signature-256": _sign(SECRET, raw), "X-GitHub-Event": event, "Content-Type": "application/json"}
    transport = ASGITransport(app=app, client=(ip, 1234))
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        return await ac.post("/webhook", content=raw, headers=headers)


@pytest.mark.asyncio
async def test_ac30_ac31_ac32_eleventh_opened_event_in_an_hour_fails_the_summary(pr_bot):
    """AC30、AC31、AC32：一小時內第 11 個 opened 事件不呼叫 Gemini、不送 Discord，PR 留言是摘要失敗的文字。"""
    for number in range(1, 11):
        assert (await _send(_opened(number))).status_code == 200
    assert len(pr_bot["gemini_calls"]) == 10 and len(pr_bot["http"].discord_posts) == 10

    res = await _send(_opened(11))

    assert res.status_code == 200
    assert len(pr_bot["gemini_calls"]) == 10
    assert len(pr_bot["http"].discord_posts) == 10
    assert pr_bot["http"].comments[-1] == FAILED_COMMENT
    assert FAILED_COMMENT not in pr_bot["http"].comments[:-1]


@pytest.mark.asyncio
async def test_ac33_merge_notification_is_not_limited_by_opened_events(pr_bot):
    """AC33：已收到 10 個 opened 事件後，合併到 main 的 closed 事件仍送出 Discord 合併通知。"""
    for _ in range(10):
        await _send(_pr_payload("opened"))
    posts_before = len(pr_bot["http"].discord_posts)

    res = await _send(_pr_payload("closed", merged=True, base_ref="main"))

    assert res.status_code == 200
    assert [url for url, _ in pr_bot["http"].discord_posts[posts_before:]] == ["https://discord.com/api/webhooks/test/main"]


@pytest.mark.asyncio
async def test_ac34_opened_events_from_different_ips_share_the_hourly_limit(pr_bot):
    """AC34：opened 事件來自不同的 PR、不同的來源 IP 時仍一起算：第 11 個不呼叫 Gemini。"""
    for i in range(10):
        await _send(_opened(i + 1), ip=f"10.0.0.{i}")

    res = await _send(_opened(11), ip="10.0.0.99")

    assert res.status_code == 200
    assert len(pr_bot["gemini_calls"]) == 10
    assert pr_bot["http"].comments[-1] == FAILED_COMMENT


@pytest.mark.asyncio
async def test_ac35_webhook_is_limited_to_30_per_minute_per_ip(pr_bot):
    """AC35：同一個來源 IP 一分鐘內第 31 次呼叫 POST /webhook 回 429（簽章正確、不是 pull_request 事件）。"""
    statuses = [(await _send({}, event="ping")).status_code for _ in range(31)]

    assert statuses == [200] * 30 + [429]


@pytest.mark.asyncio
async def test_ac30_limit_is_per_hour_not_per_minute(monkeypatch, pr_bot):
    """AC30：超過後過了 61 秒（一分鐘的上限會重新計算）仍不呼叫 Gemini，確認上限是每小時。"""
    import time
    for number in range(1, 11):
        await _send(_opened(number))

    real_time = time.time
    monkeypatch.setattr(time, "time", lambda: real_time() + 61)
    await _send(_opened(11))

    assert len(pr_bot["gemini_calls"]) == 10
    assert pr_bot["http"].comments[-1] == FAILED_COMMENT


@pytest.mark.asyncio
async def test_opened_events_are_not_counted_when_rate_limit_is_disabled(monkeypatch, pr_bot):
    """DISABLE_RATE_LIMIT=true 時不計算每小時 10 次：第 11 個 opened 事件仍呼叫 Gemini。"""
    from core.rate_limit import limiter
    limiter.enabled = False

    for _ in range(11):
        await _send(_pr_payload("opened"))

    assert len(pr_bot["gemini_calls"]) == 11
