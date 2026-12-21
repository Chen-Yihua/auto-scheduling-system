"""三個平台共用的 GET（只讀資料庫）與 POST /{platform}/sync（立即同步）：header、限流、跨網域，以及同步的特殊結果。"""
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient
from httpx._transports.asgi import ASGITransport

from core.database import db
from main import app
from platforms import PLATFORMS
from platforms.github import GITHUB, transform_github_item
from platforms.jira import JIRA, transform_jira_item
from platforms.moodle import MOODLE
from platforms.platform_fetch_retry import NonRetryableError
from tests.integration.platform_http_fakes import (
    USER_ID,
    link_account,
    reset_items,
)

SYNCED_AT = datetime(2026, 11, 1, 4, 0, tzinfo=timezone.utc)

def _github_item(item_id: int, title: str) -> dict:
    return transform_github_item({
        "id": item_id, "number": item_id, "title": title, "state": "open", "created_at": "2026-01-01T00:00:00Z",
        "html_url": f"https://github.com/o/r/issues/{item_id}", "user": {"login": "u", "avatar_url": ""},
    })


def _jira_item(item_id: str, title: str) -> dict:
    return transform_jira_item({"id": item_id, "key": f"P-{item_id}", "fields": {"summary": title}})


def _moodle_item(item_id: str, title: str) -> dict:
    return {"id": item_id, "course_name": "課", "platform_title": title, "platform_url": item_id, "platform_due_date": None}


# (平台, 帳號欄位, 資料庫裡的舊項目, 這次抓到的項目)
PLATFORM_CASES = [
    pytest.param(GITHUB, {"apiKey": "gh-token"}, _github_item(1, "資料庫"), _github_item(2, "這次抓到"), id="github"),
    pytest.param(JIRA, {"apiKey": "jira-key", "domain": "team.atlassian.net"},
                 _jira_item("1", "資料庫"), _jira_item("2", "這次抓到"), id="jira"),
    pytest.param(MOODLE, {"username": "stu001", "password": "pw"},
                 _moodle_item("https://m/1", "資料庫"), _moodle_item("https://m/2", "這次抓到"), id="moodle"),
]


async def _set_account(platform, fields: dict) -> None:
    await db.linkedAccounts.update_one({"_id": f"{USER_ID}_{platform.name}"}, {"$set": fields})


async def _account(platform) -> dict | None:
    return await db.linkedAccounts.find_one({"_id": f"{USER_ID}_{platform.name}"})


async def _request(method: str, path: str, **kwargs):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        return await ac.request(method, path, **kwargs)


def _fetch_must_not_be_called(monkeypatch, platform):
    async def fail(credentials):
        raise AssertionError("不能向平台抓資料")

    monkeypatch.setattr(platform, "fetch_items", fail)


def _fetch_fails(monkeypatch, platform):
    async def fetch(credentials):
        raise NonRetryableError("fetch failed", error_code="UPSTREAM_ERROR")

    monkeypatch.setattr(platform, "fetch_items", fetch)


def _fetch_returns(monkeypatch, platform, items, *, during=None):
    async def fetch(credentials):
        if during is not None:
            await during()
        return [dict(i) for i in items]

    monkeypatch.setattr(platform, "fetch_items", fetch)


# ---------- GET：只讀資料庫 ----------

@pytest.mark.asyncio
@pytest.mark.parametrize("platform, fields, _, __", PLATFORM_CASES)
async def test_undecryptable_credentials_keep_sync_result(monkeypatch, logged_in_user, platform, fields, _, __):
    """AC60：POST 解不開憑證時回 REAUTH_REQUIRED，不改這個帳號的同步結果與 sync_started_at。"""
    await link_account(platform.name, fields)
    started_at = datetime(2026, 10, 1, tzinfo=timezone.utc)
    await _set_account(platform, {
        platform.secret_field: "encrypted-with-another-key", "last_sync_error_code": "UPSTREAM_ERROR",
        "sync_started_at": started_at,
    })
    _fetch_must_not_be_called(monkeypatch, platform)

    res = await _request("POST", platform.sync_route_path)

    assert res.status_code == 409
    assert res.json()["error_code"] == "REAUTH_REQUIRED"
    doc = await _account(platform)
    assert doc is not None
    assert doc["last_sync_error_code"] == "UPSTREAM_ERROR"
    assert doc["sync_started_at"] == started_at


@pytest.mark.asyncio
@pytest.mark.parametrize("platform, fields, _, __", PLATFORM_CASES)
async def test_incomplete_credentials_is_not_linked(monkeypatch, logged_in_user, platform, fields, _, __):
    """AC62：帳號文件缺少憑證欄位時，POST 回 409 NOT_LINKED。"""
    await link_account(platform.name, fields)
    await db.linkedAccounts.update_one({"_id": f"{USER_ID}_{platform.name}"}, {"$unset": {platform.secret_field: ""}})
    _fetch_must_not_be_called(monkeypatch, platform)

    res = await _request("POST", platform.sync_route_path)

    assert res.status_code == 409
    assert res.json()["error_code"] == "NOT_LINKED"


@pytest.mark.asyncio
@pytest.mark.parametrize("platform, fields, _, fetched", PLATFORM_CASES)
async def test_account_deleted_during_sync_is_not_linked(monkeypatch, logged_in_user, platform, fields, _, fetched):
    """AC64：同步途中帳號連結被刪除時，POST 回 409 NOT_LINKED。"""
    await link_account(platform.name, fields)

    async def unlink():
        await db.linkedAccounts.delete_one({"_id": f"{USER_ID}_{platform.name}"})

    _fetch_returns(monkeypatch, platform, [fetched], during=unlink)

    res = await _request("POST", platform.sync_route_path)

    assert res.status_code == 409
    assert res.json()["error_code"] == "NOT_LINKED"


@pytest.mark.asyncio
@pytest.mark.parametrize("platform, fields, db_item, fetched", PLATFORM_CASES)
async def test_relinked_during_sync_returns_db_items(monkeypatch, logged_in_user, platform, fields, db_item, fetched):
    """AC65：同步途中帳號換成另一次連結時，回資料庫目前的項目與資料庫裡的 X-Synced-At。"""
    await link_account(platform.name, fields)
    await _set_account(platform, {"last_synced_at": SYNCED_AT})
    await reset_items(platform.collection, db_item)

    async def relink():
        await _set_account(platform, {"link_id": "another-link"})

    _fetch_returns(monkeypatch, platform, [fetched], during=relink)

    res = await _request("POST", platform.sync_route_path)

    assert res.status_code == 200
    assert [i["platform_title"] for i in res.json()] == ["資料庫"]
    assert res.headers["X-Synced-At"] == SYNCED_AT.isoformat()


# ---------- 回應只含平台來的欄位 ----------

# 需求 1：平台 API 的回應不含這 9 個使用者設定的欄位
USER_FIELDS = {
    "priority", "duration", "due_date", "sort_order", "calendar_event_id", "done", "completed_at",
    "scheduled_start", "scheduled_end",
}
USER_SET_VALUES = {
    "priority": "High", "duration": 30, "due_date": datetime(2026, 12, 1, tzinfo=timezone.utc), "sort_order": 3,
    "calendar_event_id": "evt-1", "done": True, "completed_at": datetime(2026, 12, 2, tzinfo=timezone.utc),
    "scheduled_start": datetime(2026, 12, 3, 9, 0, tzinfo=timezone.utc),
    "scheduled_end": datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("platform, fields, db_item, fetched", PLATFORM_CASES)
async def test_ac1_ac2_sync_response_has_no_user_fields(monkeypatch, logged_in_user, platform, fields, db_item, fetched):
    """AC1、AC2：立即同步成功或退回舊資料，回應的項目都不含使用者設定的欄位，兩種情況的欄位集合相同。"""
    await link_account(platform.name, fields)
    await reset_items(platform.collection, {**db_item, **USER_SET_VALUES})
    # 抓到同一筆：id 不同的話 delete_missing_items 會刪掉帶使用者欄位的資料庫項目
    _fetch_returns(monkeypatch, platform, [db_item])
    success = await _request("POST", platform.sync_route_path)
    assert (await platform.collection.find_one({"platform_title": db_item["platform_title"]}))["priority"] == "High"

    # 抓取失敗時退回資料庫的舊資料
    _fetch_fails(monkeypatch, platform)
    stale = await _request("POST", platform.sync_route_path)

    assert success.headers["X-Data-Stale"] == "false"
    assert stale.headers["X-Data-Stale"] == "true"
    success_items, stale_items = success.json(), stale.json()
    assert success_items and stale_items
    for item in success_items + stale_items:
        assert not USER_FIELDS & item.keys()
    assert {frozenset(i) for i in success_items} == {frozenset(i) for i in stale_items}


@pytest.mark.asyncio
@pytest.mark.parametrize("platform, fields, db_item, _", PLATFORM_CASES)
async def test_ac3_get_response_has_no_user_fields(monkeypatch, logged_in_user, platform, fields, db_item, _):
    """AC3：GET 回應的項目不含使用者設定的欄位，即使資料庫項目有使用者設定的值。"""
    await link_account(platform.name, fields)
    await reset_items(platform.collection, {**db_item, **USER_SET_VALUES})

    res = await _request("GET", platform.route_path)

    assert res.status_code == 200 and res.json()
    for item in res.json():
        assert not USER_FIELDS & item.keys()


@pytest.mark.asyncio
async def test_ac4_sync_response_and_get_agree_on_platform_completed_at(monkeypatch, logged_in_user):
    """AC4：資料庫已有未完成的 Jira 項目，平台改成完成、沒有 resolution，立即同步的回應和緊接著 GET 的回應，platform_completed_at 相同而且有值。"""
    await link_account("jira", {"apiKey": "jira-key", "domain": "team.atlassian.net"})
    await reset_items(JIRA.collection, _jira_item("1", "舊"))
    done = transform_jira_item({
        "id": "1", "key": "P-1",
        "fields": {"summary": "舊", "status": {"name": "完成", "statusCategory": {"key": "done"}}, "resolutiondate": None},
    })
    _fetch_returns(monkeypatch, JIRA, [done])

    synced = await _request("POST", JIRA.sync_route_path)
    listed = await _request("GET", JIRA.route_path)

    [synced_item], [listed_item] = synced.json(), listed.json()
    assert synced_item["platform_completed_at"] is not None
    assert synced_item["platform_completed_at"] == listed_item["platform_completed_at"]


# ---------- 資料庫文件的欄位（需求 3、4、5） ----------

@pytest.mark.asyncio
@pytest.mark.parametrize("platform, fields, expected", [
    pytest.param(GITHUB, {"apiKey": "gh-token"}, {
        "id", "number", "platform_title", "platform_status", "platform_completed_at", "platform_url", "isPR", "author",
        "labels", "comments",
    }, id="github"),
    pytest.param(JIRA, {"apiKey": "jira-key", "domain": "team.atlassian.net"}, {
        "id", "key", "platform_title", "platform_status", "status_category", "platform_completed_at", "platform_priority",
        "platform_due_date", "assignee", "avatar", "type", "iconUrl",
    }, id="jira"),
    pytest.param(MOODLE, {"username": "stu001", "password": "pw"}, {
        "id", "course_name", "platform_title", "platform_url", "platform_due_date",
    }, id="moodle"),
])
async def test_ac5_ac6_ac7_synced_document_has_exactly_the_platform_fields(monkeypatch, logged_in_user, platform, fields, expected):
    """AC5、AC6、AC7：同步後資料庫文件除了 user_id、synced_at 以外，剛好是需求 3、4 列的平台欄位；用各平台真實的原始資料經轉換函式。"""
    await link_account(platform.name, fields)
    if platform is GITHUB:
        item = transform_github_item({
            "id": 1, "number": 1, "title": "t", "state": "open", "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-02T00:00:00Z", "html_url": "https://github.com/o/r/issues/1",
            "user": {"login": "u", "avatar_url": ""}, "labels": [], "comments": 0,
        })
    elif platform is JIRA:
        item = transform_jira_item({"id": "1", "key": "P-1", "fields": {
            "summary": "t", "status": {"name": "待辦", "statusCategory": {"key": "new"}}, "updated": "2026-01-02T00:00:00.000+0000",
            "priority": {"name": "High"}, "duedate": "2026-12-10",
        }})
    else:
        item = _moodle_item("https://m/1", "t")
    _fetch_returns(monkeypatch, platform, [item])

    res = await _request("POST", platform.sync_route_path)

    assert res.status_code == 200
    doc = await platform.collection.find_one({"id": item["id"]})
    assert set(doc) - {"_id", "user_id", "synced_at"} == expected


def test_platform_cases_cover_every_registered_platform():
    """PLATFORMS 裡的每個平台都要列進 PLATFORM_CASES，否則新平台不會跑到這裡的共用流程測試。"""
    assert {case.values[0].name for case in PLATFORM_CASES} == set(PLATFORMS)
