"""三個平台共用的 GET（只讀資料庫）與 POST /{platform}/sync（立即同步）：header、限流、跨網域，以及同步的特殊結果。"""
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient
from httpx._transports.asgi import ASGITransport

import platforms.linked_account_sync as linked_account_sync
from core.database import db
from main import app
from platforms import PLATFORMS
from platforms.github import GITHUB, transform_github_item
from platforms.jira import JIRA, transform_jira_item
from platforms.moodle import MOODLE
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


def _fetch_returns(monkeypatch, platform, items, *, during=None):
    async def fetch(credentials):
        if during is not None:
            await during()
        return [dict(i) for i in items]

    monkeypatch.setattr(platform, "fetch_items", fetch)


# ---------- GET：只讀資料庫 ----------

@pytest.mark.asyncio
@pytest.mark.parametrize("platform, fields, db_item, _", PLATFORM_CASES)
async def test_get_returns_db_items_without_fetching(monkeypatch, logged_in_user, platform, fields, db_item, _):
    """AC16：GET 回資料庫裡的項目，不向平台抓資料。"""
    await link_account(platform.name, fields)
    await reset_items(platform.collection, db_item)
    _fetch_must_not_be_called(monkeypatch, platform)

    res = await _request("GET", platform.route_path)

    assert res.status_code == 200
    assert [i["platform_title"] for i in res.json()] == ["資料庫"]


@pytest.mark.asyncio
@pytest.mark.parametrize("platform, fields, db_item, _", PLATFORM_CASES)
async def test_get_sets_synced_at_from_last_successful_sync(monkeypatch, logged_in_user, platform, fields, db_item, _):
    """AC17：帳號有成功同步過時，GET 帶 X-Synced-At，值是最近一次成功同步的時間。"""
    await link_account(platform.name, fields)
    await _set_account(platform, {"last_synced_at": SYNCED_AT})
    await reset_items(platform.collection, db_item)

    res = await _request("GET", platform.route_path)

    assert res.headers["X-Synced-At"] == SYNCED_AT.isoformat()


@pytest.mark.asyncio
@pytest.mark.parametrize("platform, fields, db_item, _", PLATFORM_CASES)
async def test_get_without_sync_record_has_no_synced_at(monkeypatch, logged_in_user, platform, fields, db_item, _):
    """AC18：帳號從來沒有成功同步過時，GET 不帶 X-Synced-At（項目上的舊時間也不算）。"""
    await link_account(platform.name, fields)
    await reset_items(platform.collection, {**db_item, "synced_at": SYNCED_AT})

    res = await _request("GET", platform.route_path)

    assert "X-Synced-At" not in res.headers


@pytest.mark.asyncio
@pytest.mark.parametrize("platform, fields, db_item, _", PLATFORM_CASES)
@pytest.mark.parametrize("error_code, auth_error", [
    ("REAUTH_REQUIRED", True), ("UPSTREAM_ERROR", False), (None, False),
], ids=["reauth", "temporary-failure", "success"])
async def test_get_auth_error_follows_last_sync_result(
    monkeypatch, logged_in_user, platform, fields, db_item, _, error_code, auth_error,
):
    """AC19、AC20：最近一次同步因 REAUTH_REQUIRED 失敗時 GET 帶 X-Auth-Error: true；暫時性失敗或成功時不帶。"""
    await link_account(platform.name, fields)
    await _set_account(platform, {"last_sync_error_code": error_code})
    await reset_items(platform.collection, db_item)

    res = await _request("GET", platform.route_path)

    assert res.status_code == 200
    assert (res.headers.get("X-Auth-Error") == "true") is auth_error
    assert ("X-Auth-Error" in res.headers) is auth_error


# ---------- POST：限流 ----------

async def _stub_sync_now(monkeypatch):
    async def fake_sync_now(platform_arg, user_id, response):
        return []

    import platforms.router as platform_router
    monkeypatch.setattr(platform_router, "sync_platform_items_now", fake_sync_now)


PLATFORM_ROUTES = pytest.param(GITHUB, id="github"), pytest.param(JIRA, id="jira"), pytest.param(MOODLE, id="moodle")


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", PLATFORM_ROUTES)
async def test_ac8_ac9_sync_allows_10_per_hour_then_429(monkeypatch, logged_in_user, enabled_rate_limit, platform):
    """AC8、AC9：同一個使用者一小時內 POST /{platform}/sync 前 10 次回 200，第 11 次回 429 RATE_LIMITED。"""
    await _stub_sync_now(monkeypatch)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        responses = [await ac.post(platform.sync_route_path) for _ in range(11)]

    assert [r.status_code for r in responses[:10]] == [200] * 10
    assert responses[10].status_code == 429
    assert responses[10].json()["error_code"] == "RATE_LIMITED"
    # 每小時的上限：剛被擋時 Retry-After 接近 3600；若誤設成每分鐘不會超過 60
    assert int(responses[10].headers["Retry-After"]) > 60


@pytest.mark.asyncio
async def test_ac36_hourly_limit_429_has_retry_after_within_an_hour(monkeypatch, logged_in_user, enabled_rate_limit):
    """AC36：每小時的限流回 429 時，Retry-After 是 1 到 3600 之間的整數。"""
    await _stub_sync_now(monkeypatch)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        responses = [await ac.post(GITHUB.sync_route_path) for _ in range(11)]

    retry_after = responses[10].headers["Retry-After"]
    assert retry_after.isdigit() and 60 < int(retry_after) <= 3600


@pytest.mark.asyncio
async def test_ac10_each_platform_has_its_own_count(monkeypatch, logged_in_user, enabled_rate_limit):
    """AC10：用完 POST /github/sync 的 10 次後，POST /jira/sync 仍回 200。"""
    await _stub_sync_now(monkeypatch)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        for _ in range(10):
            await ac.post(GITHUB.sync_route_path)
        github_after = await ac.post(GITHUB.sync_route_path)
        jira = await ac.post(JIRA.sync_route_path)

    assert github_after.status_code == 429
    assert jira.status_code == 200


@pytest.mark.asyncio
async def test_ac1_one_user_with_changing_tokens_shares_one_count(monkeypatch, logged_in_user, enabled_rate_limit):
    """AC1：同一個使用者交替用兩個不同的 token（Authorization）呼叫 11 次，第 11 次回 429。"""
    await _stub_sync_now(monkeypatch)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        statuses = [
            (await ac.post(GITHUB.sync_route_path, headers={"Authorization": f"Bearer token-{i % 2}"})).status_code
            for i in range(11)
        ]

    assert statuses == [200] * 10 + [429]


@pytest.mark.asyncio
async def test_ac2_different_users_have_separate_counts(monkeypatch, logged_in_user, login_as, enabled_rate_limit):
    """AC2：兩個不同的使用者各呼叫 POST /github/sync 10 次，每一次都回 200。"""
    await _stub_sync_now(monkeypatch)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        statuses = []
        for sub in ("rate-user-a", "rate-user-b"):
            login_as(sub)
            statuses += [(await ac.post(GITHUB.sync_route_path)).status_code for _ in range(10)]

    assert statuses == [200] * 20


@pytest.mark.asyncio
@pytest.mark.parametrize("platform, path", [
    (GITHUB, "/github/issues"), (JIRA, "/jira/issues"), (MOODLE, "/moodle/assignments"),
], ids=["github", "jira", "moodle"])
async def test_ac4_get_is_not_rate_limited(logged_in_user, enabled_rate_limit, platform, path):
    """AC4：GET 只讀資料庫，同一個使用者一分鐘內呼叫 11 次，每一次都回 200（三個平台各自測）。"""
    await link_account(platform.name, {"apiKey": "gh-token", "domain": "team.atlassian.net", "username": "stu001", "password": "pw"})

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        statuses = [(await ac.get(path)).status_code for _ in range(11)]

    assert statuses == [200] * 11


# ---------- 跨網域 ----------

@pytest.mark.asyncio
@pytest.mark.parametrize("method, path", [("GET", "/github/issues"), ("POST", "/github/sync")])
async def test_cross_origin_response_exposes_sync_headers(monkeypatch, logged_in_user, method, path):
    """AC56：帶 Origin 呼叫平台 GET 與 POST 時，Access-Control-Expose-Headers 包含三個同步狀態的 header。"""
    await link_account("github", {"apiKey": "gh-token"})
    _fetch_returns(monkeypatch, GITHUB, [])

    res = await _request(method, path, headers={"Origin": "http://localhost:3000"})

    exposed = {h.strip().lower() for h in res.headers["Access-Control-Expose-Headers"].split(",")}
    assert {"x-synced-at", "x-auth-error", "x-data-stale"} <= exposed


# ---------- POST：同步的特殊結果 ----------

@pytest.mark.asyncio
@pytest.mark.parametrize("platform, fields, db_item, fetched", PLATFORM_CASES)
async def test_superseded_sync_returns_db_items(monkeypatch, logged_in_user, platform, fields, db_item, fetched):
    """AC57：這次同步被比較晚開始的同步取代時，回資料庫目前的項目與資料庫裡的 X-Synced-At，不是這次抓到的。"""
    await link_account(platform.name, fields)
    await _set_account(platform, {
        "sync_started_at": datetime.now(timezone.utc) + timedelta(hours=1), "last_synced_at": SYNCED_AT,
    })
    await reset_items(platform.collection, db_item)
    _fetch_returns(monkeypatch, platform, [fetched])

    res = await _request("POST", platform.sync_route_path)

    assert res.status_code == 200
    assert [i["platform_title"] for i in res.json()] == ["資料庫"]
    assert res.headers["X-Synced-At"] == SYNCED_AT.isoformat()


@pytest.mark.asyncio
@pytest.mark.parametrize("has_old_data", [True, False], ids=["with-old-data", "without-old-data"])
async def test_lock_wait_timeout(monkeypatch, logged_in_user, has_old_data):
    """AC58、AC59：等不到寫入鎖時，有舊資料回舊資料並帶 X-Data-Stale: true；沒有舊資料回 503 SERVICE_UNAVAILABLE。"""
    case = PLATFORM_CASES[0].values
    platform, fields, db_item, fetched = case[0], case[1], case[2], case[3]
    monkeypatch.setattr(linked_account_sync, "LOCK_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(linked_account_sync, "LOCK_POLL_SECONDS", 0.01)
    await link_account(platform.name, fields)
    await _set_account(platform, {
        "sync_lock_owner": "someone-else", "sync_lock_until": datetime.now(timezone.utc) + timedelta(minutes=5),
    })
    await reset_items(platform.collection, db_item if has_old_data else None)
    _fetch_returns(monkeypatch, platform, [fetched])

    res = await _request("POST", platform.sync_route_path)

    if has_old_data:
        assert res.status_code == 200
        assert res.headers["X-Data-Stale"] == "true"
        assert [i["platform_title"] for i in res.json()] == ["資料庫"]
    else:
        assert res.status_code == 503
        assert res.json()["error_code"] == "SERVICE_UNAVAILABLE"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "last_error_code, expect_auth_error",
    [("REAUTH_REQUIRED", True), (None, False)],
    ids=["ac1-reauth-required", "ac2-no-reauth"],
)
async def test_issue_101_lock_timeout_auth_error_follows_db(monkeypatch, logged_in_user, last_error_code, expect_auth_error):
    """issue-101 AC1、AC2：等不到寫入鎖而退回舊資料時，X-Auth-Error 照資料庫記的最近一次同步結果：REAUTH_REQUIRED 才帶。"""
    platform, fields, db_item, fetched = PLATFORM_CASES[0].values
    monkeypatch.setattr(linked_account_sync, "LOCK_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(linked_account_sync, "LOCK_POLL_SECONDS", 0.01)
    await link_account(platform.name, fields)
    await _set_account(platform, {
        "sync_lock_owner": "someone-else", "sync_lock_until": datetime.now(timezone.utc) + timedelta(minutes=5),
        "last_sync_error_code": last_error_code, "last_synced_at": SYNCED_AT,
    })
    await reset_items(platform.collection, db_item)
    _fetch_returns(monkeypatch, platform, [fetched])

    res = await _request("POST", platform.sync_route_path)

    assert res.status_code == 200
    assert res.headers["X-Data-Stale"] == "true"
    assert res.headers["X-Synced-At"] == SYNCED_AT.isoformat()
    assert [i["platform_title"] for i in res.json()] == ["資料庫"]
    if expect_auth_error:
        assert res.headers["X-Auth-Error"] == "true"
    else:
        assert "X-Auth-Error" not in res.headers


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

    monkeypatch.setattr(linked_account_sync, "LOCK_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(linked_account_sync, "LOCK_POLL_SECONDS", 0.01)
    await _set_account(platform, {
        "sync_lock_owner": "someone-else", "sync_lock_until": datetime.now(timezone.utc) + timedelta(minutes=5),
    })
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
