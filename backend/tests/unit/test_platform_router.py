# platforms/router.py：GET 讀資料庫的 header，以及立即同步的每種結果對應到什麼回應；sync_account 多數換成假的
import asyncio
from datetime import datetime, timezone

import logging

import httpx
import pytest
from fastapi import Response
from pymongo.errors import OperationFailure, ServerSelectionTimeoutError

import platforms.linked_account_sync as linked_account_sync
import platforms.router as platform_router
from core.database import db
from core.errors import AppError
from platforms import PLATFORMS
from platforms.linked_account_sync import SyncOutcome, SyncResult
from platforms.github import GITHUB
from platforms.platform_fetch_retry import InvalidResponseError, NonRetryableError, UpstreamError
from tests.unit.sync_fakes import (
    ACCOUNT_ID,
    USER,
    ControlledFetch,
    FakeLookup,
    PausingCollection,
    item,
    link_github,
)

SYNCED_AT = datetime(2026, 9, 1, tzinfo=timezone.utc)
ITEM = {"id": "item-1", "platform_title": "項目"}


def _sync_returning(result: SyncResult, calls: list | None = None):
    async def fake_sync(platform, user_id):
        if calls is not None:
            calls.append((platform, user_id))
        return result
    return fake_sync


def _sync_raising(error: Exception):
    async def fake_sync(platform, user_id):
        raise error
    return fake_sync


def _failed(error: Exception, error_code: str) -> SyncResult:
    return SyncResult(SyncOutcome.FAILED, error=error, error_code=error_code)


# ---------- 成功 ----------

@pytest.mark.asyncio
@pytest.mark.parametrize("platform", list(PLATFORMS.values()), ids=lambda p: p.name)
async def test_sync_success_returns_fetched_items_and_headers(monkeypatch, platform):
    """AC24：立即同步成功 → 回傳這次抓到的項目，X-Data-Stale 為 false，X-Synced-At 是這次的時間。"""
    calls = []
    monkeypatch.setattr(platform_router, "sync_account", _sync_returning(
        SyncResult(SyncOutcome.SUCCEEDED, items=[ITEM], synced_at=SYNCED_AT), calls,
    ))

    response = Response()
    result = await platform_router.sync_platform_items_now(platform, USER, response)

    assert result == [ITEM]
    assert calls == [(platform, USER)]
    assert response.headers["X-Data-Stale"] == "false"
    assert response.headers["X-Synced-At"] == SYNCED_AT.isoformat()
    assert "X-Auth-Error" not in response.headers


# ---------- 抓取失敗、沒有舊資料：照原因回錯誤（AC28） ----------

@pytest.mark.asyncio
@pytest.mark.parametrize("platform", list(PLATFORMS.values()), ids=lambda p: p.name)
async def test_reauth_failure_without_old_data(monkeypatch, platform):
    """AC28：平台拒絕憑證而且沒有舊資料 → REAUTH_REQUIRED 和該平台「請重新連結」的說明。"""
    await link_github()
    monkeypatch.setattr(platform_router, "sync_account", _sync_returning(_failed(NonRetryableError("401"), "REAUTH_REQUIRED")))

    with pytest.raises(AppError) as exc_info:
        await platform_router.sync_platform_items_now(platform, USER, Response())

    assert exc_info.value.error_code == "REAUTH_REQUIRED"
    assert exc_info.value.detail == platform.auth_failed_detail


@pytest.mark.asyncio
@pytest.mark.parametrize("error_code", ["RATE_LIMITED", "INTERNAL_ERROR", "UPSTREAM_ERROR"])
async def test_non_retryable_errors_other_than_reauth_keep_their_error_code(monkeypatch, error_code):
    """AC28：不重試的限流、400、404 沒有舊資料時 error_code 照原因，detail 不說授權已失效、不帶平台原文。"""
    await link_github()
    error = NonRetryableError("GitHub API failed: 403 secret-upstream-text", error_code=error_code)
    monkeypatch.setattr(platform_router, "sync_account", _sync_returning(_failed(error, error_code)))

    with pytest.raises(AppError) as exc_info:
        await platform_router.sync_platform_items_now(GITHUB, USER, Response())

    assert exc_info.value.error_code == error_code
    assert "授權已失效" not in exc_info.value.detail
    assert "secret-upstream-text" not in exc_info.value.detail


@pytest.mark.asyncio
@pytest.mark.parametrize("error, error_code", [
    (UpstreamError("503 Service Unavailable"), "UPSTREAM_ERROR"),
    (UpstreamError("429", error_code="RATE_LIMITED"), "RATE_LIMITED"),
    (httpx.ConnectError("連不上"), "UPSTREAM_ERROR"),
    (httpx.ReadTimeout("逾時"), "UPSTREAM_TIMEOUT"),
    (InvalidResponseError("not json"), "UPSTREAM_ERROR"),
    (RuntimeError("unexpected bug"), "INTERNAL_ERROR"),
], ids=["5xx", "429", "connect-error", "timeout", "unparsable", "unexpected"])
async def test_temporary_failure_without_old_data(monkeypatch, error, error_code):
    """AC28：平台故障、限流、連不上、逾時或我們自己的 bug，而且沒有舊資料 → error_code 照原因；未預期的錯誤只回固定訊息。"""
    await link_github()
    monkeypatch.setattr(platform_router, "sync_account", _sync_returning(_failed(error, error_code)))

    with pytest.raises(AppError) as exc_info:
        await platform_router.sync_platform_items_now(GITHUB, USER, Response())

    assert exc_info.value.error_code == error_code
    if error_code == "INTERNAL_ERROR":
        assert exc_info.value.detail == GITHUB.fetch_failed_detail


# ---------- 抓取失敗、有舊資料：退回舊資料（AC27） ----------

@pytest.mark.asyncio
@pytest.mark.parametrize("error_code, auth_error", [("REAUTH_REQUIRED", True), ("UPSTREAM_ERROR", False)])
async def test_failure_with_old_data_returns_stale_items(monkeypatch, error_code, auth_error):
    """AC27：抓取失敗但有舊資料 → 回舊資料，帶 X-Data-Stale: true；只有憑證失效另外帶 X-Auth-Error。"""
    # 真實流程在回傳失敗前已把 error_code 寫進資料庫，這裡的假 sync_account 不寫，所以預先放好
    await link_github(last_synced_at=SYNCED_AT, last_sync_error_code=error_code)
    await db.github_issues.insert_one({"id": 1, "platform_title": "舊資料", "user_id": USER})
    monkeypatch.setattr(platform_router, "sync_account", _sync_returning(_failed(NonRetryableError("x", error_code=error_code), error_code)))

    response = Response()
    result = await platform_router.sync_platform_items_now(GITHUB, USER, response)

    assert [i["platform_title"] for i in result] == ["舊資料"]
    assert response.headers["X-Data-Stale"] == "true"
    assert response.headers["X-Synced-At"] == SYNCED_AT.isoformat()
    assert ("X-Auth-Error" in response.headers) is auth_error


# ---------- 憑證、帳號、鎖 ----------

@pytest.mark.asyncio
async def test_undecryptable_credentials_is_reauth_required(monkeypatch, caplog):
    """AC60：憑證解不開 → REAUTH_REQUIRED，記 warning。"""
    monkeypatch.setattr(platform_router, "sync_account", _sync_returning(SyncResult(SyncOutcome.UNDECRYPTABLE)))

    with caplog.at_level(logging.WARNING), pytest.raises(AppError) as exc_info:
        await platform_router.sync_platform_items_now(GITHUB, USER, Response())

    assert exc_info.value.error_code == "REAUTH_REQUIRED"
    assert any(r.levelno == logging.WARNING for r in caplog.records)


@pytest.mark.asyncio
async def test_incomplete_credentials_is_not_linked(monkeypatch):
    """AC62：憑證資料不完整 → NOT_LINKED 和該平台的說明。"""
    monkeypatch.setattr(platform_router, "sync_account", _sync_returning(SyncResult(SyncOutcome.INCOMPLETE_CREDENTIALS)))

    with pytest.raises(AppError) as exc_info:
        await platform_router.sync_platform_items_now(GITHUB, USER, Response())

    assert exc_info.value.error_code == "NOT_LINKED"
    assert exc_info.value.detail == GITHUB.not_linked_detail


@pytest.mark.asyncio
async def test_other_credential_errors_are_internal_error_not_reauth(monkeypatch):
    """解密以外的例外（例如伺服器沒設加密金鑰）→ INTERNAL_ERROR，不標成要重新連結。"""
    await link_github()
    monkeypatch.delenv("SECRET_ENCRYPTION_KEY")

    with pytest.raises(AppError) as exc_info:
        await platform_router.sync_platform_items_now(GITHUB, USER, Response())

    assert exc_info.value.error_code == "INTERNAL_ERROR"


@pytest.mark.asyncio
@pytest.mark.parametrize("error, error_code", [
    (ServerSelectionTimeoutError("down"), "SERVICE_UNAVAILABLE"),
    (OperationFailure("bad"), "INTERNAL_ERROR"),
], ids=["db-unavailable", "db-error"])
async def test_database_error_during_sync(monkeypatch, error, error_code):
    """同步途中資料庫出錯：連不上是 SERVICE_UNAVAILABLE，其他 INTERNAL_ERROR。"""
    monkeypatch.setattr(platform_router, "sync_account", _sync_raising(error))

    with pytest.raises(AppError) as exc_info:
        await platform_router.sync_platform_items_now(GITHUB, USER, Response())

    assert exc_info.value.error_code == error_code


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [SyncOutcome.SUPERSEDED, SyncOutcome.ACCOUNT_CHANGED])
async def test_results_replaced_by_another_sync_return_db_items(monkeypatch, outcome):
    """AC57、AC65：被取代、換成另一次連結 → 回資料庫目前的項目與資料庫裡的同步時間、授權狀態。"""
    await link_github(last_synced_at=SYNCED_AT, last_sync_error_code="REAUTH_REQUIRED")
    await db.github_issues.insert_one({"id": 1, "platform_title": "資料庫", "user_id": USER})
    monkeypatch.setattr(platform_router, "sync_account", _sync_returning(SyncResult(outcome)))

    response = Response()
    result = await platform_router.sync_platform_items_now(GITHUB, USER, response)

    assert [i["platform_title"] for i in result] == ["資料庫"]
    assert response.headers["X-Synced-At"] == SYNCED_AT.isoformat()
    assert response.headers["X-Auth-Error"] == "true"


@pytest.mark.asyncio
async def test_account_changed_and_removed_is_not_linked(monkeypatch):
    """AC64：帳號已變更而且已經不存在 → NOT_LINKED。"""
    monkeypatch.setattr(platform_router, "sync_account", _sync_returning(SyncResult(SyncOutcome.ACCOUNT_CHANGED)))

    with pytest.raises(AppError) as exc_info:
        await platform_router.sync_platform_items_now(GITHUB, USER, Response())

    assert exc_info.value.error_code == "NOT_LINKED"


# ---------- 寫入途中被打斷（真的同步流程） ----------

@pytest.fixture
def paused_write(monkeypatch):
    """抓到的項目「這次抓到」寫入時暫停；回傳 (reached, release)。"""
    fetch = ControlledFetch()
    monkeypatch.setattr(GITHUB, "fetch_items", fetch)
    _, gate = fetch.plan([item(1, "這次抓到")])
    gate.set()
    items = PausingCollection(db.github_issues)
    monkeypatch.setattr(db, "github_issues", items)
    return items.pause_after_bulk_write()


@pytest.mark.asyncio
async def test_account_deleted_while_writing_is_not_linked(paused_write):
    """AC64、sync-transactions AC2：寫入項目期間帳號連結被刪除 → NOT_LINKED。"""
    reached, release = paused_write
    await link_github()

    task = asyncio.create_task(platform_router.sync_platform_items_now(GITHUB, USER, Response()))
    await reached.wait()
    await db.linkedAccounts.delete_one({"_id": ACCOUNT_ID})
    release.set()

    with pytest.raises(AppError) as exc_info:
        await task
    assert exc_info.value.error_code == "NOT_LINKED"


@pytest.fixture
def two_syncs(monkeypatch):
    """帳號上有兩次同步：先開始的 first、後開始的 second 各自抓不同標題的同一筆項目；回傳 (fetch, accounts 的暫停攔截)。"""
    monkeypatch.setattr(GITHUB, "fetch_items", fetch := ControlledFetch())
    accounts = PausingCollection(db.linkedAccounts)
    monkeypatch.setattr(db, "linkedAccounts", accounts)
    return fetch, accounts


async def _immediate_sync_conflicts_with_paused_sync(fetch, accounts, immediate_first: bool):
    """
    兩次同步抓到同一筆項目：一次是 sync_account（寫完項目、寫帳號前停住），一次是立即同步。
    立即同步因衝突重跑時，才放行停住的那次，並讓立即同步的第二次嘗試等對方提交後才繼續。
    immediate_first 為 True 時立即同步比較早開始。回傳 (立即同步的項目與回應 header, sync_account 的結果)。
    """
    paused_reached, paused_release = accounts.pause_before_sync_write()
    first_entered, first_gate = fetch.plan([item(1, "immediate" if immediate_first else "paused")])
    second_entered, second_gate = fetch.plan([item(1, "paused" if immediate_first else "immediate")])
    immediate_coro = platform_router.sync_platform_items_now(GITHUB, USER, response := Response())
    paused_coro = linked_account_sync.sync_account(GITHUB, USER)
    first = asyncio.create_task(immediate_coro if immediate_first else paused_coro)
    await first_entered.wait()
    await asyncio.sleep(0.005)  # 讓兩次的開始時間一定不同
    second = asyncio.create_task(paused_coro if immediate_first else immediate_coro)
    await second_entered.wait()
    paused_task, immediate_task = (second, first) if immediate_first else (first, second)
    paused_gate, immediate_gate = (second_gate, first_gate) if immediate_first else (first_gate, second_gate)

    paused_done, retried = asyncio.Event(), asyncio.Event()
    paused_task.add_done_callback(lambda _: paused_done.set())

    async def wait_for_paused_sync_on_retry():
        retried.set()
        await asyncio.wait_for(paused_done.wait(), timeout=10)

    paused_gate.set()
    await paused_reached.wait()
    # 這個之後第 1 次讀帳號是立即同步的第一次嘗試，第 2 次是它因衝突重跑
    accounts.on_transaction_read(2, wait_for_paused_sync_on_retry)
    immediate_gate.set()
    await asyncio.wait_for(retried.wait(), timeout=10)
    paused_release.set()
    return await immediate_task, await paused_task, response


@pytest.mark.asyncio
async def test_sync_transactions_ac8_immediate_sync_waits_for_earlier_sync_and_returns_all_db_items_after_writing(two_syncs):
    """sync-transactions AC8：沒有舊資料，比較早開始的同步寫完項目、還沒提交時按立即同步 → 不回 503；衝突重跑，等對方提交後寫入，回資料庫寫入後的全部項目（issue-203-sync-deletion 需求 17）。"""
    fetch, accounts = two_syncs
    await link_github()

    items, paused_result, response = await _immediate_sync_conflicts_with_paused_sync(fetch, accounts, immediate_first=False)

    assert [i["platform_title"] for i in items] == ["immediate"]
    assert paused_result.outcome is SyncOutcome.SUCCEEDED
    assert response.headers["X-Data-Stale"] == "false"
    stored = await db.github_issues.find_one({"id": 1, "user_id": USER})
    assert stored is not None and stored["platform_title"] == "immediate"


@pytest.mark.asyncio
async def test_sync_transactions_ac9_immediate_sync_superseded_by_later_sync_returns_db_items(two_syncs):
    """sync-transactions AC9：比較晚開始的同步寫完項目、還沒提交時按立即同步 → 衝突重跑，等對方提交後回資料庫目前的項目（對方的）。"""
    fetch, accounts = two_syncs
    await link_github()

    items, paused_result, response = await _immediate_sync_conflicts_with_paused_sync(fetch, accounts, immediate_first=True)

    assert [i["platform_title"] for i in items] == ["paused"]
    assert paused_result.outcome is SyncOutcome.SUCCEEDED
    stored = await db.github_issues.find_one({"id": 1, "user_id": USER})
    assert stored is not None and stored["platform_title"] == "paused"


@pytest.mark.asyncio
async def test_issue_203_sync_deletion_ac22_response_has_every_item_in_the_database_after_writing(monkeypatch):
    """issue-203-sync-deletion AC22：立即同步成功 → 回應包括資料庫裡不在清單、平台狀態已完成的項目，不包括這次被刪掉的項目。"""
    FakeLookup().install(monkeypatch, GITHUB)  # 沒有指定結果的項目查詢回「刪除」
    await link_github()
    await db.github_issues.insert_one({"id": 1, "platform_title": "已完成", "platform_status": "closed", "user_id": USER})
    await db.github_issues.insert_one({"id": 2, "platform_title": "平台上已刪除", "platform_status": "open", "user_id": USER})
    fetch = ControlledFetch()
    monkeypatch.setattr(GITHUB, "fetch_items", fetch)
    _, gate = fetch.plan([item(3, "清單裡")])
    gate.set()

    items = await platform_router.sync_platform_items_now(GITHUB, USER, Response())

    assert sorted(i["platform_title"] for i in items) == ["已完成", "清單裡"]
    assert all("_id" not in i for i in items)


# ---------- GET ----------

@pytest.mark.asyncio
async def test_get_does_not_decrypt_or_fetch(monkeypatch):
    """AC16：GET 只讀資料庫：憑證壞掉也照樣回項目，不抓資料。"""
    await link_github(apiKey="not-actually-encrypted")
    await db.github_issues.insert_one({"id": 1, "platform_title": "資料庫", "user_id": USER})

    async def fail(*args, **kwargs):
        raise AssertionError("GET 不能同步")

    monkeypatch.setattr(platform_router, "sync_account", fail)

    response = Response()
    result = await platform_router.get_platform_items(GITHUB, USER, response)

    assert [i["platform_title"] for i in result] == ["資料庫"]


@pytest.mark.asyncio
async def test_get_not_linked():
    """AC21：沒有連結該平台 → NOT_LINKED 和該平台的說明。"""
    with pytest.raises(AppError) as exc_info:
        await platform_router.get_platform_items(GITHUB, USER, Response())

    assert exc_info.value.error_code == "NOT_LINKED"
    assert exc_info.value.detail == GITHUB.not_linked_detail


def test_each_platform_sync_endpoint_has_its_own_rate_limit_entry():
    """issue-100 需求 6：只有 POST 限流；各平台函式名稱不同，各自登記自己的限流規則，計數不會共用。"""
    from core.rate_limit import limiter

    registered = {name: [str(l.limit) for l in limits]
                  for name, limits in limiter._route_limits.items() if name.startswith("platforms.router.")}

    assert registered == {
        "platforms.router.sync_github_items": ["10 per 1 hour"],
        "platforms.router.sync_jira_items": ["10 per 1 hour"],
        "platforms.router.sync_moodle_items": ["10 per 1 hour"],
    }
