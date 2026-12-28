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
from platforms.base import ItemLookup
from platforms.platform_fetch_retry import NonRetryableError, UpstreamError
from tests.integration.platform_http_fakes import (
    USER_ID,
    link_account,
    reset_items,
    skip_retry_delay,
)
from tests.unit.sync_fakes import FakeLookup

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


@pytest.fixture(autouse=True)
def lookup(monkeypatch) -> FakeLookup:
    """不在清單裡的項目預設逐筆查詢的結果是「刪除」；不能真的連平台。"""
    return FakeLookup().install(monkeypatch, GITHUB, JIRA)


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


# ---------- issue-242-sync-bell：同步時更新已排程的項目 ----------

DUE_A = datetime(2030, 3, 1, 15, 59, tzinfo=timezone.utc)
DUE_B = datetime(2030, 3, 5, 15, 59, tzinfo=timezone.utc)
TOMORROW = datetime.now(timezone.utc) + timedelta(days=1)


class _SyncGoogle:
    """同步時刪 Google 事件的假函式：記錄要求刪的事件；errors 依事件編號指定要丟的例外；before_return 在刪除成功後執行。"""

    def __init__(self):
        self.deleted: list[list[str]] = []
        self.errors: dict[str, Exception] = {}
        self.default_error: Exception | None = None
        self.before_return = None
        self.connected = True

    async def delete(self, user_id, event_ids):
        self.deleted.append(list(event_ids))
        error = self.default_error or next((self.errors[e] for e in event_ids if e in self.errors), None)
        if error is not None:
            raise error
        if self.before_return is not None:
            await self.before_return()


@pytest.fixture
def sync_google(monkeypatch):
    import platforms.linked_account_sync as sync_module

    fake = _SyncGoogle()
    monkeypatch.setattr(sync_module, "delete_calendar_events", fake.delete)

    async def connected(user_id):
        return fake.connected

    monkeypatch.setattr(sync_module, "is_google_calendar_connected", connected)
    return fake


async def _seed_scheduled(platform, item_id, *, event_id="ev-1", due=DUE_A, start=TOMORROW, end=None, **extra):
    doc = {
        **_fetched(platform, item_id), "user_id": USER_ID, "platform_title": "標題", "platform_status": "open",
        "platform_due_date": due, "calendar_event_id": event_id, "scheduled_start": start,
        "scheduled_end": end if end is not None else (start + timedelta(hours=1) if start else None), **extra,
    }
    await platform.collection.insert_one(doc)


def _fetched(platform, item_id, *, due=DUE_B, done=False):
    if platform is GITHUB:
        item = _github_item(item_id, "標題")
        item["platform_status"] = "closed" if done else "open"
        return item
    if platform is JIRA:
        item = _jira_item(item_id, "標題")
        item.update(platform_due_date=due, status_category="done" if done else "indeterminate")
        return item
    return {**_moodle_item(item_id, "標題"), "platform_due_date": due}


async def _item(platform, item_id):
    return await platform.collection.find_one({"id": item_id, "user_id": USER_ID})


async def _sync(platform, monkeypatch, items):
    await link_account(platform.name, {"apiKey": "k", "domain": "t.atlassian.net"} if platform is JIRA else (
        {"username": "u", "password": "p"} if platform is MOODLE else {"apiKey": "k"}))
    _fetch_returns(monkeypatch, platform, items)
    return await _request("POST", platform.sync_route_path)


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", [JIRA, MOODLE], ids=["jira", "moodle"])
async def test_issue_242_sync_bell_ac1_due_changed_releases_scheduled_item(monkeypatch, logged_in_user, sync_google, platform):
    """issue-242-sync-bell AC1：已排程、沒有自訂截止日期的項目，平台截止日期改成另一個時間點 → 事件刪除、編號與時段清掉、截止日期更新、記通知。"""
    await _seed_scheduled(platform, "i1")

    res = await _sync(platform, monkeypatch, [_fetched(platform, "i1")])

    assert res.status_code == 200
    assert sync_google.deleted == [["ev-1"]]
    doc = await _item(platform, "i1")
    assert doc["calendar_event_id"] is None and doc["scheduled_start"] is None and doc["scheduled_end"] is None
    assert doc["platform_due_date"] == DUE_B
    assert doc["notice"]["kind"] == "due_changed_released" and doc["notice"]["with_released_stages"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("end", [DUE_B + timedelta(hours=1), "none"], ids=["end-after-due", "no-end"])
async def test_issue_242_sync_bell_ac1_new_due_before_scheduled_end_releases(monkeypatch, logged_in_user, sync_google, end):
    """issue-242-sync-bell AC1：原本沒有平台截止日期、這次有了，排程結束時間晚於新截止日期或沒有結束時間 → 改回未排程。"""
    await _seed_scheduled(JIRA, "i1", due=None, end=end if end != "none" else None)
    if end == "none":
        await JIRA.collection.update_one({"id": "i1"}, {"$set": {"scheduled_end": None}})

    res = await _sync(JIRA, monkeypatch, [_fetched(JIRA, "i1")])

    assert res.status_code == 200 and sync_google.deleted == [["ev-1"]]
    doc = await _item(JIRA, "i1")
    assert doc["calendar_event_id"] is None and doc["notice"]["kind"] == "due_changed_released"


@pytest.mark.asyncio
async def test_issue_242_sync_bell_ac1_scheduled_sync_also_releases(monkeypatch, sync_google):
    """issue-242-sync-bell AC1：定時同步（POST /internal/scheduled-sync）也一樣。"""
    import routers.scheduled_sync as scheduled_sync_router

    monkeypatch.setattr(scheduled_sync_router, "SCHEDULED_SYNC_SECRET", "s3cret")
    await _seed_scheduled(JIRA, "i1")
    await link_account("jira", {"apiKey": "k", "domain": "t.atlassian.net"})
    _fetch_returns(monkeypatch, JIRA, [_fetched(JIRA, "i1")])

    res = await _request("POST", "/internal/scheduled-sync", headers={"Authorization": "Bearer s3cret"})

    assert res.status_code == 200 and res.json()["succeeded"] == 1
    doc = await _item(JIRA, "i1")
    assert sync_google.deleted == [["ev-1"]] and doc["calendar_event_id"] is None
    assert doc["notice"]["kind"] == "due_changed_released"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["cleared", "user-due", "same", "new-after-end", "new-equals-end"])
async def test_issue_242_sync_bell_ac2_other_cases_leave_event_alone(monkeypatch, logged_in_user, sync_google, case):
    """issue-242-sync-bell AC2：平台截止日期被清掉、使用者自訂過、沒變、新加的截止日期不早於排程結束 → 不呼叫 Google、不動編號、不記通知。"""
    start = TOMORROW
    end = start + timedelta(hours=1)
    extra = {}
    due, new_due = DUE_A, DUE_B
    if case == "cleared":
        new_due = None
    elif case == "user-due":
        extra = {"due_date": DUE_A}
    elif case == "same":
        new_due = DUE_A
    elif case == "new-after-end":
        due, new_due = None, end + timedelta(days=1)
    elif case == "new-equals-end":
        due, new_due = None, end
    await _seed_scheduled(JIRA, "i1", due=due, start=start, end=end, **extra)

    res = await _sync(JIRA, monkeypatch, [_fetched(JIRA, "i1", due=new_due)])

    assert res.status_code == 200 and sync_google.deleted == []
    doc = await _item(JIRA, "i1")
    assert doc["calendar_event_id"] == "ev-1" and doc["scheduled_end"] is not None and "notice" not in doc


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["no-event", "done"])
async def test_issue_242_sync_bell_ac3_no_event_or_done_is_untouched(monkeypatch, logged_in_user, sync_google, case):
    """issue-242-sync-bell AC3：截止日期改了，但項目沒有事件編號、或使用者標記完成 → 不呼叫 Google、不記通知。"""
    await _seed_scheduled(
        JIRA, "i1", event_id=None if case == "no-event" else "ev-1", **({"done": True} if case == "done" else {}),
    )

    res = await _sync(JIRA, monkeypatch, [_fetched(JIRA, "i1")])

    assert res.status_code == 200 and sync_google.deleted == []
    assert "notice" not in await _item(JIRA, "i1")


def _errors():
    from core.errors import AppError, ExternalServiceError, ReauthRequiredError

    return [
        pytest.param(ReauthRequiredError("沒有連接"), id="not-connected"),
        pytest.param(ReauthRequiredError("授權失效"), id="401"),
        pytest.param(AppError("Google 拒絕", error_code="UPSTREAM_ERROR"), id="403"),
        pytest.param(ExternalServiceError("暫時失敗", error_code="UPSTREAM_ERROR"), id="503"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", _errors())
async def test_issue_242_sync_bell_ac4_delete_failure_still_syncs_and_notifies(monkeypatch, logged_in_user, sync_google, error):
    """issue-242-sync-bell AC4：刪 Google 事件發生任何錯誤 → 同步成功、截止日期已更新、編號與時段不變、記「Google 日曆沒有更新」的通知。"""
    await _seed_scheduled(JIRA, "i1")
    sync_google.default_error = error

    res = await _sync(JIRA, monkeypatch, [_fetched(JIRA, "i1")])

    assert res.status_code == 200
    doc = await _item(JIRA, "i1")
    assert doc["platform_due_date"] == DUE_B
    assert doc["calendar_event_id"] == "ev-1" and doc["scheduled_start"] is not None
    assert doc["notice"]["kind"] == "due_changed_failed"


@pytest.mark.asyncio
async def test_issue_242_sync_bell_ac5_one_failure_does_not_stop_the_other(monkeypatch, logged_in_user, sync_google):
    """issue-242-sync-bell AC5：兩個項目要改回未排程，第一個刪除失敗 → 第二個照常改回，各有自己的通知。"""
    from core.errors import ReauthRequiredError

    await _seed_scheduled(JIRA, "i1", event_id="ev-1")
    await _seed_scheduled(JIRA, "i2", event_id="ev-2")
    sync_google.errors["ev-1"] = ReauthRequiredError("授權失效")

    res = await _sync(JIRA, monkeypatch, [_fetched(JIRA, "i1"), _fetched(JIRA, "i2")])

    assert res.status_code == 200
    first, second = await _item(JIRA, "i1"), await _item(JIRA, "i2")
    assert first["calendar_event_id"] == "ev-1" and first["notice"]["kind"] == "due_changed_failed"
    assert second["calendar_event_id"] is None and second["notice"]["kind"] == "due_changed_released"


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", [GITHUB, JIRA], ids=["github", "jira"])
async def test_issue_242_sync_bell_ac6_platform_done_removes_future_event(monkeypatch, logged_in_user, sync_google, platform):
    """issue-242-sync-bell AC6：已排程、時段在未來的項目，平台回報完成 → 事件刪除、編號與時段清掉、項目是已完成、記「已從 Google 日曆移除」。"""
    iid = 1 if platform is GITHUB else "i1"
    await _seed_scheduled(platform, iid)

    res = await _sync(platform, monkeypatch, [_fetched(platform, iid, done=True)])

    assert res.status_code == 200 and sync_google.deleted == [["ev-1"]]
    doc = await _item(platform, iid)
    assert doc["calendar_event_id"] is None and doc["scheduled_start"] is None and doc["scheduled_end"] is None
    assert platform.is_done(doc)
    assert doc["notice"]["kind"] == "platform_done_removed"


@pytest.mark.asyncio
@pytest.mark.parametrize("start", [datetime.now(timezone.utc) - timedelta(hours=1), None], ids=["past", "none"])
async def test_issue_242_sync_bell_ac7_started_or_unknown_start_is_untouched(monkeypatch, logged_in_user, sync_google, start):
    """issue-242-sync-bell AC7：平台回報完成，但時段已經開始或沒有開始時間 → 不呼叫 Google、項目是已完成、編號不變、不記通知。"""
    iid = 1
    await _seed_scheduled(GITHUB, iid, start=start, end=start)
    if start is None:
        await GITHUB.collection.update_one({"id": iid}, {"$set": {"scheduled_start": None}})

    res = await _sync(GITHUB, monkeypatch, [_fetched(GITHUB, iid, done=True)])

    assert res.status_code == 200 and sync_google.deleted == []
    doc = await _item(GITHUB, iid)
    assert GITHUB.is_done(doc) and doc["calendar_event_id"] == "ev-1" and "notice" not in doc


@pytest.mark.asyncio
async def test_issue_242_sync_bell_ac8_done_wins_over_due_change(monkeypatch, logged_in_user, sync_google):
    """issue-242-sync-bell AC8：平台同時回報完成、也改了截止日期 → 照完成處理，通知是「在平台上已完成」。"""
    await _seed_scheduled(JIRA, "i1")

    await _sync(JIRA, monkeypatch, [_fetched(JIRA, "i1", done=True)])

    assert sync_google.deleted == [["ev-1"]]
    assert (await _item(JIRA, "i1"))["notice"]["kind"] == "platform_done_removed"


@pytest.mark.asyncio
async def test_issue_242_sync_bell_ac9_platform_done_delete_failure(monkeypatch, logged_in_user, sync_google):
    """issue-242-sync-bell AC9：平台回報完成但刪 Google 事件失敗 → 項目是已完成、編號與時段不變、記「Google 日曆沒有更新」。"""
    from core.errors import ReauthRequiredError

    await _seed_scheduled(JIRA, "i1")
    sync_google.default_error = ReauthRequiredError("授權失效")

    await _sync(JIRA, monkeypatch, [_fetched(JIRA, "i1", done=True)])

    doc = await _item(JIRA, "i1")
    assert JIRA.is_done(doc) and doc["calendar_event_id"] == "ev-1" and doc["scheduled_start"] is not None
    assert doc["notice"]["kind"] == "platform_done_failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", [None, "ev-other"], ids=["cleared", "replaced"])
async def test_issue_242_sync_bell_ac19_event_id_changed_after_delete_is_kept(monkeypatch, logged_in_user, sync_google, replacement):
    """issue-242-sync-bell AC19：刪 Google 之後、交易之前，項目的事件編號被清掉或換成另一個 → 平台資料照樣寫入，編號維持另一個操作寫的值，不記通知。"""
    await _seed_scheduled(JIRA, "i1")

    async def change_event_id():
        await JIRA.collection.update_one({"id": "i1"}, {"$set": {"calendar_event_id": replacement}})

    sync_google.before_return = change_event_id

    res = await _sync(JIRA, monkeypatch, [_fetched(JIRA, "i1")])

    assert res.status_code == 200
    doc = await _item(JIRA, "i1")
    assert doc["platform_due_date"] == DUE_B and doc["calendar_event_id"] == replacement and "notice" not in doc


@pytest.mark.asyncio
async def test_issue_242_sync_bell_ac20_superseded_sync_is_redone_next_time(monkeypatch, logged_in_user, sync_google):
    """issue-242-sync-bell AC20：刪 Google 之後同步被取代、沒有寫入 → 下一次同步（事件已不存在）改回未排程並記通知。"""
    await _seed_scheduled(JIRA, "i1")

    async def newer_sync_started():
        await db.linkedAccounts.update_one(
            {"_id": f"{USER_ID}_jira"}, {"$set": {"sync_started_at": datetime.now(timezone.utc) + timedelta(hours=1)}},
        )

    sync_google.before_return = newer_sync_started
    await _sync(JIRA, monkeypatch, [_fetched(JIRA, "i1")])

    assert (await _item(JIRA, "i1"))["calendar_event_id"] == "ev-1"

    sync_google.before_return = None
    await db.linkedAccounts.update_one({"_id": f"{USER_ID}_jira"}, {"$unset": {"sync_started_at": ""}})
    res = await _request("POST", JIRA.sync_route_path)

    assert res.status_code == 200
    doc = await _item(JIRA, "i1")
    assert sync_google.deleted == [["ev-1"], ["ev-1"]]
    assert doc["calendar_event_id"] is None and doc["notice"]["kind"] == "due_changed_released"


# ---------- issue-203-sync-deletion：分清楚刪除、完成與改派 ----------

PAST_START = datetime.now(timezone.utc) - timedelta(hours=2)


def _open_gh(item_id, **extra):
    return {**_github_item(item_id, "資料庫"), **extra}


@pytest.mark.asyncio
@pytest.mark.parametrize("platform, db_item", [
    (GITHUB, {**_github_item(1, "已完成"), "platform_status": "closed"}),
    (JIRA, {**_jira_item("1", "已完成"), "status_category": "done"}),
], ids=["github", "jira"])
async def test_issue_203_sync_deletion_ac2_completed_item_missing_from_list_is_left_alone(
    monkeypatch, logged_in_user, lookup, platform, db_item,
):
    """issue-203-sync-deletion AC2：資料庫裡平台狀態已完成的項目，這次清單裡沒有它 → 項目還在、內容不變，不逐筆查詢。"""
    await reset_items(platform.collection, db_item)

    res = await _sync(platform, monkeypatch, [_fetched(platform, 2 if platform is GITHUB else "2")])

    assert res.status_code == 200
    doc = await _item(platform, db_item["id"])
    assert doc["platform_title"] == "已完成" and platform.is_done(doc)
    assert lookup.item_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("platform, item_id, db_item", [
    (GITHUB, 1, {**_github_item(1, "已完成"), "platform_status": "closed", "platform_completed_at": SYNCED_AT}),
    (JIRA, "1", {**_jira_item("1", "已完成"), "status_category": "done", "platform_completed_at": SYNCED_AT}),
], ids=["github", "jira"])
async def test_issue_203_sync_deletion_ac3_reopened_item_in_list_becomes_open_again(
    monkeypatch, logged_in_user, platform, item_id, db_item,
):
    """issue-203-sync-deletion AC3：資料庫裡已完成的項目在平台上重新打開、出現在清單裡 → 項目更新成未完成，platform_completed_at 是 None。"""
    await reset_items(platform.collection, db_item)

    res = await _sync(platform, monkeypatch, [_fetched(platform, item_id)])

    assert res.status_code == 200
    doc = await _item(platform, item_id)
    assert not platform.is_done(doc) and doc["platform_completed_at"] is None


@pytest.mark.asyncio
async def test_issue_203_sync_deletion_ac4_ac6_items_the_lookup_says_deleted_are_removed(monkeypatch, logged_in_user, lookup):
    """issue-203-sync-deletion AC4、AC6：GitHub、Jira 各一筆不在清單裡的未完成項目，逐筆查詢的結果是刪除（404、410、轉到別的 repo、改派給別人）→ 都被刪除。"""
    await reset_items(GITHUB.collection, _github_item(1, "舊"))
    await reset_items(JIRA.collection, _jira_item("1", "舊"))
    await link_account("jira", {"apiKey": "k", "domain": "t.atlassian.net"})
    _fetch_returns(monkeypatch, JIRA, [])
    jira_res = await _request("POST", JIRA.sync_route_path)
    github_res = await _sync(GITHUB, monkeypatch, [])

    assert jira_res.status_code == 200 and github_res.status_code == 200
    assert await _item(JIRA, "1") is None and await _item(GITHUB, 1) is None
    assert lookup.item_calls == ["1", 1]


@pytest.mark.asyncio
async def test_issue_203_sync_deletion_ac4_real_platform_adapter_deletes_item_on_404(monkeypatch, logged_in_user):
    """issue-203-sync-deletion AC4：不替換平台的逐筆查詢，經過 GithubPlatform 的 fetch_current_user_ref 與 lookup_item，假的 HTTP 回應：取目前使用者回 200、項目回 404 → 項目被刪除。"""
    from tests.http_mock import mock_http
    import httpx

    # 拿掉 autouse 的假逐筆查詢，改走類別上真的方法
    monkeypatch.delattr(GITHUB, "fetch_current_user_ref")
    monkeypatch.delattr(GITHUB, "lookup_item")
    requests = mock_http(monkeypatch, lambda r: httpx.Response(200, json={"id": 1}) if r.url.path == "/user" else httpx.Response(404))
    await reset_items(GITHUB.collection, _github_item(1, "舊"))
    await link_account("github", {"apiKey": "k"})
    _fetch_returns(monkeypatch, GITHUB, [])

    res = await _request("POST", GITHUB.sync_route_path)

    assert res.status_code == 200
    assert await _item(GITHUB, 1) is None
    assert [r.url.path for r in requests] == ["/user", "/repos/o/r/issues/1"]


@pytest.mark.asyncio
async def test_issue_203_sync_deletion_ac5_item_completed_or_reassigned_is_kept_with_user_settings(monkeypatch, logged_in_user, lookup):
    """issue-203-sync-deletion AC5：不在清單的 Jira 項目（使用者設了 priority、due_date），逐筆查詢回完成（改派給別人）→ 項目還在，完成、完成時間是平台給的值，priority、due_date 不變。"""
    due = datetime(2031, 1, 1, tzinfo=timezone.utc)
    await reset_items(JIRA.collection, {**_jira_item("1", "舊"), "priority": "High", "due_date": due})
    done = {**_jira_item("1", "舊"), "status_category": "done", "platform_completed_at": SYNCED_AT}
    lookup.results["1"] = done

    res = await _sync(JIRA, monkeypatch, [])

    assert res.status_code == 200
    doc = await _item(JIRA, "1")
    assert JIRA.is_done(doc) and doc["platform_completed_at"] == SYNCED_AT
    assert doc["priority"] == "High" and doc["due_date"] == due


@pytest.mark.asyncio
async def test_issue_203_sync_deletion_ac7_item_still_the_users_is_updated(monkeypatch, logged_in_user, lookup):
    """issue-203-sync-deletion AC7：不在清單的 GitHub 項目，逐筆查詢回未完成、仍是使用者的、標題改了 → 項目還在，標題是新的。"""
    await reset_items(GITHUB.collection, _github_item(1, "舊標題"))
    lookup.results[1] = _github_item(1, "新標題")

    await _sync(GITHUB, monkeypatch, [])

    assert (await _item(GITHUB, 1))["platform_title"] == "新標題"


@pytest.mark.asyncio
async def test_issue_203_sync_deletion_ac8_one_failed_lookup_does_not_stop_the_others(monkeypatch, logged_in_user, lookup, caplog):
    """issue-203-sync-deletion AC8：兩筆不在清單的項目，第一筆查詢失敗、第二筆回 404 → 第一筆不變，第二筆被刪除，同步結果成功。"""
    await reset_items(GITHUB.collection, _github_item(1, "第一筆"))
    await reset_items(GITHUB.collection, _github_item(2, "第二筆"))
    lookup.results[1] = ItemLookup.FAILED

    res = await _sync(GITHUB, monkeypatch, [_github_item(3, "清單裡")])

    assert res.status_code == 200 and (await _account(GITHUB))["last_sync_error_code"] is None
    assert (await _item(GITHUB, 1))["platform_title"] == "第一筆"
    assert await _item(GITHUB, 2) is None


@pytest.mark.asyncio
async def test_issue_203_sync_deletion_ac8_unknown_current_user_leaves_missing_items_alone(monkeypatch, logged_in_user, lookup):
    """issue-203-sync-deletion AC8：取目前使用者的身分失敗 → 不在清單的項目都不變，清單裡的照常寫入，同步結果成功。"""
    await reset_items(GITHUB.collection, _github_item(1, "不在清單"))
    lookup.user_fails = True

    res = await _sync(GITHUB, monkeypatch, [_github_item(3, "清單裡")])

    assert res.status_code == 200 and (await _account(GITHUB))["last_sync_error_code"] is None
    assert (await _item(GITHUB, 1))["platform_title"] == "不在清單"
    assert (await _item(GITHUB, 3))["platform_title"] == "清單裡"
    assert lookup.item_calls == []


@pytest.mark.asyncio
async def test_issue_203_sync_deletion_ac9_missing_item_completed_on_platform_removes_future_event(monkeypatch, logged_in_user, sync_google, lookup):
    """issue-203-sync-deletion AC9：已排程、時段在未來、不在清單的項目，逐筆查詢回完成 → 刪 Google 事件、清編號、通知是 platform_done_removed。"""
    await _seed_scheduled(GITHUB, 1)
    lookup.results[1] = _fetched(GITHUB, 1, done=True)

    await _sync(GITHUB, monkeypatch, [])

    doc = await _item(GITHUB, 1)
    assert sync_google.deleted == [["ev-1"]] and doc["calendar_event_id"] is None
    assert GITHUB.is_done(doc) and doc["notice"]["kind"] == "platform_done_removed"


@pytest.mark.asyncio
async def test_issue_203_sync_deletion_ac9_missing_item_with_changed_due_is_released(monkeypatch, logged_in_user, sync_google, lookup):
    """issue-203-sync-deletion AC9：已排程、沒有自訂截止日期、不在清單的 Jira 項目，逐筆查詢回未完成、截止日期改了 → 刪 Google 事件、改回未排程、通知是 due_changed_released。"""
    await _seed_scheduled(JIRA, "i1")
    lookup.results["i1"] = _fetched(JIRA, "i1")

    await _sync(JIRA, monkeypatch, [])

    doc = await _item(JIRA, "i1")
    assert sync_google.deleted == [["ev-1"]] and doc["calendar_event_id"] is None
    assert doc["platform_due_date"] == DUE_B and doc["notice"]["kind"] == "due_changed_released"


# ---------- Moodle ----------

@pytest.mark.asyncio
async def test_issue_203_sync_deletion_ac10_incomplete_moodle_crawl_changes_nothing(monkeypatch, logged_in_user):
    """issue-203-sync-deletion AC10：Moodle 爬取丟 UpstreamError（有頁面出錯）→ 資料庫的作業全部不變，立即同步回舊資料、X-Data-Stale 是 true。"""
    skip_retry_delay(monkeypatch)
    due = datetime(2030, 1, 1, tzinfo=timezone.utc)
    await reset_items(MOODLE.collection, {**_moodle_item("https://m/1", "舊作業"), "platform_due_date": due})
    await reset_items(MOODLE.collection, _moodle_item("https://m/2", "沒爬到的作業"))

    async def fetch(credentials):
        raise UpstreamError("Moodle 頁面打不開")

    monkeypatch.setattr(MOODLE, "fetch_items", fetch)
    await link_account("moodle", {"username": "u", "password": "p"})

    res = await _request("POST", MOODLE.sync_route_path)

    assert res.status_code == 200 and res.headers["X-Data-Stale"] == "true"
    assert sorted(i["platform_title"] for i in res.json()) == ["沒爬到的作業", "舊作業"]
    assert (await _item(MOODLE, "https://m/1"))["platform_due_date"] == due
    assert (await _account(MOODLE))["last_sync_error_code"] == "UPSTREAM_ERROR"


@pytest.mark.asyncio
async def test_issue_203_sync_deletion_ac11_complete_moodle_crawl_deletes_missing_assignment(monkeypatch, logged_in_user):
    """issue-203-sync-deletion AC11：Moodle 全部頁面都正常爬完，資料庫裡有一筆這次沒爬到的作業 → 那一筆被刪除。"""
    await reset_items(MOODLE.collection, _moodle_item("https://m/1", "沒爬到"))

    await _sync(MOODLE, monkeypatch, [_moodle_item("https://m/2", "爬到")])

    assert await _item(MOODLE, "https://m/1") is None
    assert await _item(MOODLE, "https://m/2") is not None


# ---------- 刪除已排程的項目時一起刪 Google 事件 ----------

@pytest.mark.asyncio
@pytest.mark.parametrize("platform, item_id", [(GITHUB, 1), (MOODLE, "i1")], ids=["github-lookup-deleted", "moodle-not-crawled"])
async def test_issue_203_sync_deletion_ac12_deleting_future_scheduled_item_deletes_google_event(
    monkeypatch, logged_in_user, sync_google, platform, item_id,
):
    """issue-203-sync-deletion AC12：要刪除的項目有事件編號、時段在未來 → Google 刪除被呼叫一次、帶這個事件編號，項目被刪除，沒有通知。"""
    await _seed_scheduled(platform, item_id)

    res = await _sync(platform, monkeypatch, [])

    assert res.status_code == 200
    assert sync_google.deleted == [["ev-1"]]
    assert await _item(platform, item_id) is None
    assert (await _request("GET", "/notifications")).json() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["started", "no-start", "no-event", "google-not-connected"])
async def test_issue_203_sync_deletion_ac13_deleting_without_a_future_event_skips_google(monkeypatch, logged_in_user, sync_google, case):
    """issue-203-sync-deletion AC13：時段已經開始、沒有開始時間、沒有事件編號、或沒有連接 Google 日曆 → 不呼叫 Google，項目被刪除，沒有通知。"""
    kwargs = {
        "started": {"start": PAST_START, "end": PAST_START},
        "no-start": {"start": None},
        "no-event": {"event_id": None},
        "google-not-connected": {},
    }[case]
    await _seed_scheduled(GITHUB, 1, **kwargs)
    if case == "no-start":
        await GITHUB.collection.update_one({"id": 1}, {"$set": {"scheduled_start": None}})
    sync_google.connected = case != "google-not-connected"

    await _sync(GITHUB, monkeypatch, [])

    assert sync_google.deleted == []
    assert await _item(GITHUB, 1) is None
    assert (await _request("GET", "/notifications")).json() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("error", _errors())
async def test_issue_203_sync_deletion_ac14_google_failure_keeps_item_and_notifies(monkeypatch, logged_in_user, sync_google, error):
    """issue-203-sync-deletion AC14：刪 Google 事件發生任何錯誤 → 項目還在，事件編號與排程時段不變，通知是 platform_deleted_failed；同步 200、沒有 X-Auth-Error，last_sync_error_code 是 None。"""
    await _seed_scheduled(GITHUB, 1)
    sync_google.default_error = error

    res = await _sync(GITHUB, monkeypatch, [])

    assert res.status_code == 200 and "X-Auth-Error" not in res.headers
    doc = await _item(GITHUB, 1)
    assert doc["calendar_event_id"] == "ev-1" and doc["scheduled_start"] is not None
    assert doc["notice"]["kind"] == "platform_deleted_failed"
    assert (await _account(GITHUB))["last_sync_error_code"] is None
    assert [n["kind"] for n in (await _request("GET", "/notifications")).json()] == ["platform_deleted_failed"]


@pytest.mark.asyncio
async def test_issue_203_sync_deletion_ac15_one_google_failure_does_not_stop_the_other_item(monkeypatch, logged_in_user, sync_google):
    """issue-203-sync-deletion AC15：兩個要刪的已排程項目，第一個刪 Google 事件失敗 → 第一個留著有通知，第二個照常刪事件、刪項目。"""
    from core.errors import ReauthRequiredError

    await _seed_scheduled(GITHUB, 1, event_id="ev-1")
    await _seed_scheduled(GITHUB, 2, event_id="ev-2")
    sync_google.errors["ev-1"] = ReauthRequiredError("授權失效")

    await _sync(GITHUB, monkeypatch, [])

    assert (await _item(GITHUB, 1))["notice"]["kind"] == "platform_deleted_failed"
    assert await _item(GITHUB, 2) is None
    assert sync_google.deleted == [["ev-1"], ["ev-2"]]


@pytest.mark.asyncio
async def test_issue_203_sync_deletion_ac16_next_sync_deletes_item_once_google_recovers(monkeypatch, logged_in_user, sync_google):
    """issue-203-sync-deletion AC16：前一次同步刪 Google 事件失敗而留下的項目，下一次同步 Google 恢復 → Google 事件被刪除，項目被刪除。"""
    from core.errors import ReauthRequiredError

    await _seed_scheduled(GITHUB, 1)
    sync_google.default_error = ReauthRequiredError("授權失效")
    await _sync(GITHUB, monkeypatch, [])
    assert await _item(GITHUB, 1) is not None

    sync_google.default_error = None
    res = await _request("POST", GITHUB.sync_route_path)

    assert res.status_code == 200
    assert await _item(GITHUB, 1) is None
    assert sync_google.deleted == [["ev-1"], ["ev-1"]]


@pytest.mark.asyncio
async def test_issue_203_sync_deletion_ac19_event_deleted_but_sync_superseded_is_finished_next_time(monkeypatch, logged_in_user, sync_google):
    """issue-203-sync-deletion AC19：同步刪掉 Google 事件後被比較晚開始的同步取代、沒有寫入 → 項目還留著事件編號；下一次同步（事件已不存在，當作成功）項目被刪除。"""
    await _seed_scheduled(GITHUB, 1)

    async def newer_sync_started():
        await db.linkedAccounts.update_one(
            {"_id": f"{USER_ID}_github"}, {"$set": {"sync_started_at": datetime.now(timezone.utc) + timedelta(hours=1)}},
        )

    sync_google.before_return = newer_sync_started
    await _sync(GITHUB, monkeypatch, [])
    assert (await _item(GITHUB, 1))["calendar_event_id"] == "ev-1"

    sync_google.before_return = None
    await db.linkedAccounts.update_one({"_id": f"{USER_ID}_github"}, {"$unset": {"sync_started_at": ""}})
    res = await _request("POST", GITHUB.sync_route_path)

    assert res.status_code == 200 and await _item(GITHUB, 1) is None
    assert sync_google.deleted == [["ev-1"], ["ev-1"]]
