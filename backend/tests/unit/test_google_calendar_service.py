"""token 換新和錯誤處理由各功能共用，這裡透過 get_free_slots_for_user 測試。"""
import pytest
import pytest_asyncio
from core.errors import status_for_error_code
from core.errors import AppError, ExternalServiceError, InvalidRequestError, NotFoundError, ReauthRequiredError
import logging

import httpx
from datetime import datetime, timezone
from cryptography.fernet import Fernet

from core.credential_crypto import encrypt_secret
from core.database import db
import services.google.calendar_service as calendar_service
from crud.schedulable_items import EventIdWrite


# ========== get_free_slots_for_user ==========

@pytest.mark.asyncio
async def test_get_free_slots_happy_path(monkeypatch):
    """成功流程：找到 primary 行事曆並回傳忙碌時段以外的空檔。"""
    await db.googleCalendarTokens.insert_one({"_id": "uid123", "access_token": encrypt_secret("valid-token")})

    async def mock_fetch_calendar_list(token):
        assert token == "valid-token"
        return [{"id": "primary-cal-id", "primary": True}]

    async def mock_fetch_freebusy(token, calendar_id):
        assert calendar_id == "primary-cal-id"
        return {
            "timeMin": "2026-09-10T00:00:00Z",
            "timeMax": "2026-09-17T00:00:00Z",
            "calendars": {"primary-cal-id": {"busy": [{"start": "2026-09-10T09:00:00Z", "end": "2026-09-10T10:00:00Z"}]}},
        }

    monkeypatch.setattr(calendar_service, "fetch_google_calendar_list", mock_fetch_calendar_list)
    monkeypatch.setattr(calendar_service, "fetch_freebusy", mock_fetch_freebusy)

    result = await calendar_service.get_free_slots_for_user("uid123")

    assert isinstance(result, list)
    assert result[0]["start"] == "2026-09-10T00:00:00Z"
    assert result[0]["end"] == "2026-09-10T09:00:00Z"


@pytest.mark.asyncio
async def test_get_free_slots_refreshes_token_on_401(monkeypatch):
    """token 過期（401）→ 換新後重試，之後的請求用新 token。"""
    await db.googleCalendarTokens.insert_one({"_id": "uid123", "access_token": encrypt_secret("expired-token"), "refresh_token": encrypt_secret("rt")})
    calls = {"n": 0}

    async def mock_fetch_calendar_list(token):
        calls["n"] += 1
        if token == "expired-token":
            request = httpx.Request("GET", "https://example.com")
            response = httpx.Response(401, request=request)
            raise httpx.HTTPStatusError("Unauthorized", request=request, response=response)
        return [{"id": "primary-cal-id", "primary": True}]

    async def mock_refresh(clerk_id):
        return "new-token"

    async def mock_fetch_freebusy(token, calendar_id):
        assert token == "new-token"
        return {
            "timeMin": "2026-09-10T00:00:00Z",
            "timeMax": "2026-09-17T00:00:00Z",
            "calendars": {"primary-cal-id": {"busy": []}},
        }

    monkeypatch.setattr(calendar_service, "fetch_google_calendar_list", mock_fetch_calendar_list)
    monkeypatch.setattr(calendar_service, "refresh_google_calendar_token", mock_refresh)
    monkeypatch.setattr(calendar_service, "fetch_freebusy", mock_fetch_freebusy)

    result = await calendar_service.get_free_slots_for_user("uid123")

    assert calls["n"] == 2  # 第一次拿到 401，refresh 後重打一次
    assert result[0]["start"] == "2026-09-10T00:00:00Z"
    assert result[0]["end"] == "2026-09-17T00:00:00Z"


@pytest.mark.asyncio
async def test_get_free_slots_raises_400_when_not_connected(monkeypatch):
    """尚未連接 Google Calendar → 400，和憑證失效的 401 區分。"""
    with pytest.raises(InvalidRequestError):
        await calendar_service.get_free_slots_for_user("uid123")


@pytest.mark.asyncio
async def test_get_free_slots_raises_502_when_google_unreachable(monkeypatch):
    """連不上 Google（網路、DNS、逾時等）→ 502，跟「Google 有回應、但回了錯誤」的 400 分開。"""
    await db.googleCalendarTokens.insert_one({"_id": "uid123", "access_token": encrypt_secret("valid-token")})

    async def mock_fetch_calendar_list(token):
        raise httpx.ConnectError("Google 掛了")

    monkeypatch.setattr(calendar_service, "fetch_google_calendar_list", mock_fetch_calendar_list)

    with pytest.raises(ExternalServiceError):
        await calendar_service.get_free_slots_for_user("uid123")


@pytest.mark.asyncio
@pytest.mark.parametrize("google_status, expected", [
    (500, "UPSTREAM_ERROR"), (429, "RATE_LIMITED"), (403, "UPSTREAM_ERROR"),
])
async def test_get_free_slots_maps_google_calendar_list_errors(monkeypatch, google_status, expected):
    """取得行事曆清單時 Google 回 5xx、看不出原因的 403 → UPSTREAM_ERROR；429 → RATE_LIMITED。"""
    await db.googleCalendarTokens.insert_one({"_id": "uid123", "access_token": encrypt_secret("valid-token")})

    async def mock_fetch_calendar_list(token):
        request = httpx.Request("GET", "https://example.com")
        response = httpx.Response(google_status, request=request)
        raise httpx.HTTPStatusError("error", request=request, response=response)

    monkeypatch.setattr(calendar_service, "fetch_google_calendar_list", mock_fetch_calendar_list)

    with pytest.raises(AppError) as exc_info:
        await calendar_service.get_free_slots_for_user("uid123")
    assert exc_info.value.error_code == expected


def _encrypt_with_other_key(plain: str) -> str:
    """用另一把 SECRET_ENCRYPTION_KEY 加密，模擬另一個環境寫進共用 DB 的 token。"""
    return Fernet(Fernet.generate_key()).encrypt(plain.encode()).decode()


def _http_error(status):
    request = httpx.Request("GET", "https://example.com")
    return httpx.HTTPStatusError("error", request=request, response=httpx.Response(status, request=request))


def _unauthorized_error() -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://example.com")
    return httpx.HTTPStatusError("Unauthorized", request=request, response=httpx.Response(401, request=request))


@pytest.mark.asyncio
async def test_get_free_slots_requires_reauth_when_access_token_cannot_be_decrypted(monkeypatch):
    """AC2(b)：存的 access token 解不開 → 401 請使用者重新連接，不是沒被處理的 500；不刪 token。"""
    await db.googleCalendarTokens.insert_one({"_id": "uid123", "access_token": _encrypt_with_other_key("at"), "refresh_token": encrypt_secret("rt")})

    with pytest.raises(ReauthRequiredError, match="重新連接 Google Calendar"):
        await calendar_service.get_free_slots_for_user("uid123")

    assert await db.googleCalendarTokens.find_one({"_id": "uid123"}) is not None


@pytest.mark.asyncio
async def test_get_free_slots_requires_reauth_when_refresh_token_cannot_be_decrypted(monkeypatch):
    """AC2(b)：access token 過期、要換新時 refresh token 解不開 → 401 請使用者重新連接；不刪 token。"""
    await db.googleCalendarTokens.insert_one({"_id": "uid123", "access_token": encrypt_secret("expired-token"), "refresh_token": _encrypt_with_other_key("rt")})

    async def mock_fetch_calendar_list(token):
        raise _unauthorized_error()

    monkeypatch.setattr(calendar_service, "fetch_google_calendar_list", mock_fetch_calendar_list)

    with pytest.raises(ReauthRequiredError, match="重新連接 Google Calendar"):
        await calendar_service.get_free_slots_for_user("uid123")

    assert await db.googleCalendarTokens.find_one({"_id": "uid123"}) is not None


@pytest.mark.asyncio
async def test_get_free_slots_requires_reauth_when_calendar_list_still_401_after_refresh(monkeypatch):
    """AC2(c)：換新 token 後重試行事曆列表，Google 還是回 401 → 401 請使用者重新連接，不是沒被處理的 500。"""
    await db.googleCalendarTokens.insert_one({"_id": "uid123", "access_token": encrypt_secret("expired-token"), "refresh_token": encrypt_secret("rt")})
    calls = []

    async def mock_fetch_calendar_list(token):
        calls.append(token)
        raise _unauthorized_error()

    async def mock_refresh(clerk_id):
        return "new-token"

    monkeypatch.setattr(calendar_service, "fetch_google_calendar_list", mock_fetch_calendar_list)
    monkeypatch.setattr(calendar_service, "refresh_google_calendar_token", mock_refresh)

    with pytest.raises(ReauthRequiredError, match="重新連接 Google Calendar"):
        await calendar_service.get_free_slots_for_user("uid123")

    assert calls == ["expired-token", "new-token"]


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_error, expected", [
    (_http_error(500), "UPSTREAM_ERROR"),
    (_http_error(503), "UPSTREAM_ERROR"),
    (_http_error(429), "RATE_LIMITED"),
    (httpx.ConnectError("Google 掛了"), "UPSTREAM_ERROR"),
    (httpx.ReadTimeout("逾時"), "UPSTREAM_TIMEOUT"),
    (_http_error(403), "UPSTREAM_ERROR"),
], ids=["500", "503", "429", "connect-error", "read-timeout", "403"])
async def test_get_free_slots_maps_retry_errors_after_token_refresh(monkeypatch, retry_error, expected):
    """換新 token 後重試行事曆列表：5xx、429、連不上的處理和第一次請求一樣；
    403 依原因帶 error_code（看不出原因是 UPSTREAM_ERROR），不當成尚未連接。"""
    await db.googleCalendarTokens.insert_one({"_id": "uid123", "access_token": encrypt_secret("expired-token"), "refresh_token": encrypt_secret("rt")})
    calls = []

    async def mock_fetch_calendar_list(token):
        calls.append(token)
        if token == "expired-token":
            raise _unauthorized_error()
        raise retry_error

    async def mock_refresh(clerk_id):
        return "new-token"

    monkeypatch.setattr(calendar_service, "fetch_google_calendar_list", mock_fetch_calendar_list)
    monkeypatch.setattr(calendar_service, "refresh_google_calendar_token", mock_refresh)

    with pytest.raises(AppError) as exc_info:
        await calendar_service.get_free_slots_for_user("uid123")

    assert calls == ["expired-token", "new-token"]
    assert exc_info.value.error_code == expected


# ========== list_calendars_for_user ==========

@pytest.mark.asyncio
async def test_list_calendars_returns_all_calendars_not_only_primary(monkeypatch):
    """/oauth/calendars 用：回傳完整的行事曆列表，不是只有 primary。"""
    calendars = [{"id": "primary-cal-id", "primary": True}, {"id": "work-cal-id"}]

    await db.googleCalendarTokens.insert_one({"_id": "uid123", "access_token": encrypt_secret("valid-token")})

    async def mock_fetch_calendar_list(token):
        assert token == "valid-token"
        return calendars

    monkeypatch.setattr(calendar_service, "fetch_google_calendar_list", mock_fetch_calendar_list)

    assert await calendar_service.list_calendars_for_user("uid123") == calendars


# ========== create_calendar_events_for_scheduled_tasks ==========

def _scheduled_task(task_id, title="任務", start=None, end=None):
    return {
        "task_id": task_id,
        "title": title,
        "priority": "High",
        "start": start or datetime(2026, 9, 10, 9, 0, tzinfo=timezone.utc),
        "end": end or datetime(2026, 9, 10, 10, 0, tzinfo=timezone.utc),
    }


async def _mock_token_and_primary_calendar(monkeypatch, calendar_id="primary-cal-id"):
    await db.googleCalendarTokens.insert_one({"_id": "uid123", "access_token": encrypt_secret("valid-token")})

    async def mock_fetch_calendar_list(token):
        return [{"id": calendar_id, "primary": True}]

    monkeypatch.setattr(calendar_service, "fetch_google_calendar_list", mock_fetch_calendar_list)


@pytest.mark.asyncio
async def test_create_calendar_events_returns_empty_result_without_calling_google_when_no_scheduled_tasks(monkeypatch):
    """沒有任何「已排入時段」的任務 → 直接回空結果，完全不打 Google API。"""
    async def fail_if_called(*args, **kwargs):
        raise AssertionError("不該呼叫 Google API")

    monkeypatch.setattr(calendar_service, "fetch_google_calendar_list", fail_if_called)

    result = await calendar_service.create_calendar_events_for_scheduled_tasks("uid123", [])

    assert result == {"confirmed": [], "failed": []}


@pytest.mark.asyncio
async def test_create_calendar_events_success_writes_calendar_event_id(monkeypatch):
    """成功建立事件 → 回傳 confirmed 清單，並把 calendar_event_id 存回對應任務。"""
    await _mock_token_and_primary_calendar(monkeypatch)

    captured_calls = []

    async def mock_create_event(access_token, calendar_id, summary, start, end, **_kwargs):
        captured_calls.append((access_token, calendar_id, summary, start, end))
        return {"id": f"event-{summary}"}

    saved = {}

    async def mock_set_calendar_event_id_for_composite(user_id, task_id, calendar_event_id, start, end):
        saved[task_id] = (user_id, calendar_event_id, start, end)
        return EventIdWrite.WRITTEN

    monkeypatch.setattr(calendar_service, "create_calendar_event", mock_create_event)
    monkeypatch.setattr(calendar_service, "set_calendar_event_id_for_composite", mock_set_calendar_event_id_for_composite)

    scheduled = [_scheduled_task("t1", title="寫報告")]
    result = await calendar_service.create_calendar_events_for_scheduled_tasks("uid123", scheduled)

    assert result == {
        "confirmed": [{"task_id": "t1", "title": "寫報告", "calendar_event_id": "event-寫報告"}],
        "failed": [],
    }
    # AC7：事件時間和事件編號一起寫回
    assert saved["t1"] == (
        "uid123", "event-寫報告",
        datetime(2026, 9, 10, 9, 0, tzinfo=timezone.utc), datetime(2026, 9, 10, 10, 0, tzinfo=timezone.utc),
    )
    # start/end 要轉成 Google API 要的 ISO 字串（帶 Z），不是原本的 datetime 物件
    assert captured_calls[0][3] == "2026-09-10T09:00:00Z"
    assert captured_calls[0][4] == "2026-09-10T10:00:00Z"


@pytest.mark.asyncio
async def test_create_calendar_events_partial_failure_keeps_successful_ones(monkeypatch):
    """一批裡有成功有失敗 → 各自進對應的清單，不會因為一筆失敗就整批放棄。"""
    await _mock_token_and_primary_calendar(monkeypatch)

    async def mock_create_event(access_token, calendar_id, summary, start, end, **_kwargs):
        if summary == "會失敗的任務":
            request = httpx.Request("POST", "https://example.com")
            response = httpx.Response(500, request=request)
            raise httpx.HTTPStatusError("error", request=request, response=response)
        return {"id": "event-ok"}

    async def mock_set_calendar_event_id_for_composite(user_id, task_id, calendar_event_id, start, end):
        return EventIdWrite.WRITTEN

    monkeypatch.setattr(calendar_service, "create_calendar_event", mock_create_event)
    monkeypatch.setattr(calendar_service, "set_calendar_event_id_for_composite", mock_set_calendar_event_id_for_composite)

    scheduled = [
        _scheduled_task("t1", title="會成功的任務"),
        _scheduled_task("t2", title="會失敗的任務"),
    ]
    result = await calendar_service.create_calendar_events_for_scheduled_tasks("uid123", scheduled)

    assert len(result["confirmed"]) == 1
    assert result["confirmed"][0]["task_id"] == "t1"
    assert len(result["failed"]) == 1
    assert result["failed"][0]["task_id"] == "t2"
    assert result["failed"][0]["reason"]


@pytest.mark.asyncio
async def test_create_calendar_events_network_error_marks_task_as_failed(monkeypatch):
    """連不上 Google（網路問題）→ 該筆進 failed，不會讓整個請求噴例外。"""
    await _mock_token_and_primary_calendar(monkeypatch)

    async def mock_create_event(access_token, calendar_id, summary, start, end, **_kwargs):
        raise httpx.ConnectError("Google 掛了")

    monkeypatch.setattr(calendar_service, "create_calendar_event", mock_create_event)

    result = await calendar_service.create_calendar_events_for_scheduled_tasks("uid123", [_scheduled_task("t1")])

    assert result["confirmed"] == []
    assert result["failed"][0]["task_id"] == "t1"


@pytest.mark.asyncio
async def test_create_calendar_events_failure_writes_nothing_to_task(monkeypatch):
    """寫入 Google 失敗 → 不動任務的 calendar_event_id、scheduled_start、scheduled_end（AC8）。"""
    await _mock_token_and_primary_calendar(monkeypatch)

    async def mock_create_event(*args, **_kwargs):
        raise httpx.ConnectError("Google 掛了")

    async def fail_if_called(*args):
        raise AssertionError("寫入失敗時不該寫回任務")

    monkeypatch.setattr(calendar_service, "create_calendar_event", mock_create_event)
    monkeypatch.setattr(calendar_service, "set_calendar_event_id_for_composite", fail_if_called)

    result = await calendar_service.create_calendar_events_for_scheduled_tasks("uid123", [_scheduled_task("t1")])

    assert [f["task_id"] for f in result["failed"]] == ["t1"]


# ---------- issue-221-overlap-confirm：寫回事件編號寫不進去 ----------

ALREADY_SCHEDULED_REASON = "任務已經排入行事曆"
MISSING_REASON = "任務已不存在"
MANUAL_DELETE_NOTE = "；多建立的 Google 日曆事件沒有刪掉，請到 Google 日曆手動刪除"


def _http_status_error(status):
    request = httpx.Request("DELETE", "https://example.com")
    return httpx.HTTPStatusError("error", request=request, response=httpx.Response(status, request=request))


@pytest_asyncio.fixture
async def write_back_google(monkeypatch):
    """
    假的 Google：created 記錄建立的事件（編號 new-1、new-2…），deleted 記錄刪除的事件；
    delete_error 是刪除時要丟的例外；on_create 在事件建立後、回傳前執行（模擬寫回前的其他變動）。
    """
    await _mock_token_and_primary_calendar(monkeypatch)
    state = {"created": [], "deleted": [], "delete_error": None, "on_create": None}

    async def fake_create(access_token, calendar_id, summary, start, end, **_kwargs):
        state["created"].append(summary)
        event_id = f"new-{len(state['created'])}"
        if state["on_create"]:
            await state["on_create"](summary)
        return {"id": event_id}

    async def fake_delete(access_token, calendar_id, event_id, **_kwargs):
        state["deleted"].append(event_id)
        if state["delete_error"]:
            raise state["delete_error"]

    monkeypatch.setattr(calendar_service, "create_calendar_event", fake_create)
    monkeypatch.setattr(calendar_service, "delete_calendar_event", fake_delete)
    return state


async def _insert_manual(task_id, **fields):
    await db.manual_tasks.insert_one({"_id": task_id, "user_id": "uid123", "title": "任務", **fields})


async def _insert_github(number, **fields):
    await db.github_issues.insert_one({"id": number, "user_id": "uid123", "platform_title": "issue", **fields})


@pytest.mark.asyncio
async def test_issue_221_overlap_confirm_ac14_external_item_already_scheduled_keeps_event_id_and_deletes_new_event(write_back_google):
    """issue-221-overlap-confirm AC14：外部項目（GitHub）已有 calendar_event_id → 編號不變、刪掉剛建立的事件、failed 原因是任務已經排入行事曆。"""
    await _insert_github(7, calendar_event_id="old-event")

    result = await calendar_service.create_calendar_events_for_scheduled_tasks("uid123", [_scheduled_task("github:7")])

    assert (await db.github_issues.find_one({"user_id": "uid123"}))["calendar_event_id"] == "old-event"
    assert write_back_google["deleted"] == ["new-1"]
    assert result["confirmed"] == []
    assert result["failed"] == [{"task_id": "github:7", "title": "任務", "reason": ALREADY_SCHEDULED_REASON, "error_code": None}]


@pytest.mark.asyncio
async def test_issue_221_overlap_confirm_ac13_manual_task_already_scheduled_keeps_event_id_and_deletes_new_event(write_back_google):
    """issue-221-overlap-confirm AC13：手動任務已有 calendar_event_id → 編號不變、刪掉剛建立的事件、failed 原因是任務已經排入行事曆。"""
    await _insert_manual("t1", calendar_event_id="old-event")

    result = await calendar_service.create_calendar_events_for_scheduled_tasks("uid123", [_scheduled_task("manual:t1")])

    assert (await db.manual_tasks.find_one({"_id": "t1"}))["calendar_event_id"] == "old-event"
    assert write_back_google["deleted"] == ["new-1"]
    assert result["confirmed"] == []
    assert [(f["task_id"], f["reason"], f["error_code"]) for f in result["failed"]] == [("manual:t1", ALREADY_SCHEDULED_REASON, None)]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [404, 410])
async def test_issue_221_overlap_confirm_ac15_delete_gone_counts_as_deleted(write_back_google, status):
    """issue-221-overlap-confirm AC15：刪除多建立的事件時 Google 回 404 或 410 → 原因不加手動刪除的說明。"""
    await _insert_manual("t1", calendar_event_id="old-event")
    write_back_google["delete_error"] = _http_status_error(status)

    result = await calendar_service.create_calendar_events_for_scheduled_tasks("uid123", [_scheduled_task("manual:t1")])

    assert [f["reason"] for f in result["failed"]] == [ALREADY_SCHEDULED_REASON]


@pytest.mark.asyncio
@pytest.mark.parametrize("make_error", [lambda: _http_status_error(503), lambda: httpx.ConnectError("連不上")])
async def test_issue_221_overlap_confirm_ac17_delete_failure_is_logged_and_next_task_still_written(write_back_google, caplog, make_error):
    """issue-221-overlap-confirm AC17：刪除多建立的事件失敗 → 記錄含任務 id 與事件 id 的 log、原因加上手動刪除的說明、下一筆照常寫入。"""
    await _insert_manual("t1", calendar_event_id="old-event")
    await _insert_manual("t2")
    write_back_google["delete_error"] = make_error()

    with caplog.at_level(logging.ERROR):
        result = await calendar_service.create_calendar_events_for_scheduled_tasks(
            "uid123", [_scheduled_task("manual:t1", title="一"), _scheduled_task("manual:t2", title="二")],
        )

    assert [f["reason"] for f in result["failed"]] == [ALREADY_SCHEDULED_REASON + MANUAL_DELETE_NOTE]
    assert [c["task_id"] for c in result["confirmed"]] == ["manual:t2"]
    assert (await db.manual_tasks.find_one({"_id": "t2"}))["calendar_event_id"] == "new-2"
    assert any("manual:t1" in r.getMessage() and "new-1" in r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["manual", "github"])
async def test_issue_221_overlap_confirm_ac16_task_deleted_before_write_back_deletes_new_event(write_back_google, kind):
    """issue-221-overlap-confirm AC16：Google 事件建立後、寫回前任務被刪掉（手動任務、外部項目各一例）→ 刪掉剛建立的事件、failed 原因是任務已不存在。"""
    if kind == "manual":
        await _insert_manual("t1")
        task_id = "manual:t1"

        async def delete_task(summary):
            await db.manual_tasks.delete_one({"_id": "t1"})
    else:
        await _insert_github(7)
        task_id = "github:7"

        async def delete_task(summary):
            await db.github_issues.delete_one({"user_id": "uid123"})

    write_back_google["on_create"] = delete_task

    result = await calendar_service.create_calendar_events_for_scheduled_tasks("uid123", [_scheduled_task(task_id)])

    assert write_back_google["deleted"] == ["new-1"]
    assert result["confirmed"] == []
    assert [(f["task_id"], f["reason"], f["error_code"]) for f in result["failed"]] == [(task_id, MISSING_REASON, None)]


@pytest.mark.asyncio
async def test_issue_221_overlap_confirm_ac18_later_stage_is_not_written_when_previous_stage_write_back_fails(write_back_google):
    """issue-221-overlap-confirm AC18：階段 1 寫回時已被別的確認寫入 → 階段 2 不建立 Google 事件，原因是前一個階段寫入失敗。"""
    await _insert_manual("s1", calendar_event_id="other-confirm-event")
    await _insert_manual("s2")
    stage1 = _scheduled_task("manual:s1", title="階段1")
    stage2 = {**_scheduled_task("manual:s2", title="階段2"), "previous_task_id": "manual:s1"}

    result = await calendar_service.create_calendar_events_for_scheduled_tasks("uid123", [stage1, stage2])

    assert write_back_google["created"] == ["階段1"]
    assert {f["task_id"]: f["reason"] for f in result["failed"]} == {
        "manual:s1": ALREADY_SCHEDULED_REASON, "manual:s2": calendar_service.PREVIOUS_STAGE_WRITE_FAILED,
    }
    assert (await db.manual_tasks.find_one({"_id": "s2"})).get("calendar_event_id") is None


DONE_REASON = "任務已經完成"
_FUTURE = datetime(2099, 1, 1, 9, 0, tzinfo=timezone.utc)
_PAST = datetime(2020, 1, 1, 9, 0, tzinfo=timezone.utc)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["github_done", "github_closed", "jira_done", "moodle_done"])
async def test_issue_246_done_during_confirm_ac2_external_item_done_before_write_back_deletes_new_event(write_back_google, kind):
    """issue-246-done-during-confirm AC2：寫回前外部項目已完成（使用者標記、GitHub 關閉、Jira done、Moodle 標記）→ 沒有事件編號與時段、剛建立的事件被刪掉、failed 是任務已經完成。"""
    if kind == "github_done":
        await _insert_github(7, done=True)
        task_id, collection, key = "github:7", db.github_issues, {"id": 7}
    elif kind == "github_closed":
        await _insert_github(7, platform_status="closed")
        task_id, collection, key = "github:7", db.github_issues, {"id": 7}
    elif kind == "jira_done":
        await db.jira_issues.insert_one({"id": "J1", "user_id": "uid123", "platform_title": "i", "status_category": "done"})
        task_id, collection, key = "jira:J1", db.jira_issues, {"id": "J1"}
    else:
        await db.moodle_assignments.insert_one({"id": "https://m/1", "user_id": "uid123", "platform_title": "i", "done": True})
        task_id, collection, key = "moodle:https://m/1", db.moodle_assignments, {"id": "https://m/1"}

    result = await calendar_service.create_calendar_events_for_scheduled_tasks("uid123", [_scheduled_task(task_id)])

    doc = await collection.find_one(key)
    assert doc.get("calendar_event_id") is None and doc.get("scheduled_start") is None
    assert write_back_google["deleted"] == ["new-1"]
    assert result["confirmed"] == []
    assert [(f["task_id"], f["reason"], f["error_code"]) for f in result["failed"]] == [(task_id, DONE_REASON, None)]


@pytest.mark.asyncio
async def test_issue_246_done_during_confirm_ac3_delete_failure_appends_leftover_note(write_back_google):
    """issue-246-done-during-confirm AC3：手動任務寫回前已完成，刪除剛建立的事件回 500 → 原因是任務已經完成接上手動刪除的說明。"""
    await _insert_manual("t1", status="Done")
    write_back_google["delete_error"] = _http_status_error(500)

    result = await calendar_service.create_calendar_events_for_scheduled_tasks("uid123", [_scheduled_task("manual:t1")])

    assert [f["reason"] for f in result["failed"]] == [DONE_REASON + MANUAL_DELETE_NOTE]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["manual", "github"])
async def test_issue_246_done_during_confirm_ac4_done_with_future_existing_event_clears_and_deletes_both(write_back_google, kind):
    """issue-246-done-during-confirm AC4：寫回時任務已完成、已有還沒開始的事件（手動任務、外部項目各一例）→ 沒有事件編號與時段、兩個事件都被刪掉、failed 是任務已經完成。"""
    if kind == "manual":
        await _insert_manual("t1", status="Done", calendar_event_id="other-event", scheduled_start=_FUTURE, scheduled_end=_FUTURE)
        task_id, collection, key = "manual:t1", db.manual_tasks, {"_id": "t1"}
    else:
        await _insert_github(7, done=True, calendar_event_id="other-event", scheduled_start=_FUTURE, scheduled_end=_FUTURE)
        task_id, collection, key = "github:7", db.github_issues, {"id": 7}

    result = await calendar_service.create_calendar_events_for_scheduled_tasks("uid123", [_scheduled_task(task_id)])

    doc = await collection.find_one(key)
    assert doc["calendar_event_id"] is None and doc["scheduled_start"] is None
    assert sorted(write_back_google["deleted"]) == ["new-1", "other-event"]
    assert [(f["task_id"], f["reason"], f["error_code"]) for f in result["failed"]] == [(task_id, DONE_REASON, None)]


@pytest.mark.asyncio
async def test_issue_246_done_during_confirm_ac5_started_existing_event_is_kept(write_back_google):
    """issue-246-done-during-confirm AC5：寫回時手動任務已完成、已有的事件已經開始 → 事件編號與時段不變、只刪剛建立的事件、failed 是任務已經完成。"""
    await _insert_manual("t1", status="Done", calendar_event_id="other-event", scheduled_start=_PAST, scheduled_end=_PAST)

    result = await calendar_service.create_calendar_events_for_scheduled_tasks("uid123", [_scheduled_task("manual:t1")])

    task = await db.manual_tasks.find_one({"_id": "t1"})
    assert task["calendar_event_id"] == "other-event"
    assert task["scheduled_start"].replace(tzinfo=timezone.utc) == _PAST
    assert write_back_google["deleted"] == ["new-1"]
    assert [f["reason"] for f in result["failed"]] == [DONE_REASON]


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", [["other-event"], ["other-event", "new-1"]])
async def test_issue_246_done_during_confirm_ac6_delete_failures_add_leftover_note_once(write_back_google, monkeypatch, failing):
    """issue-246-done-during-confirm AC6：已有的事件刪不掉，或兩個事件都刪不掉 → 任務沒有事件編號與時段、原因是任務已經完成接上一次手動刪除的說明。"""
    await _insert_manual("t1", status="Done", calendar_event_id="other-event", scheduled_start=_FUTURE, scheduled_end=_FUTURE)

    async def failing_delete(access_token, calendar_id, event_id, **_kwargs):
        write_back_google["deleted"].append(event_id)
        if event_id in failing:
            raise _http_status_error(500)

    monkeypatch.setattr(calendar_service, "delete_calendar_event", failing_delete)
    result = await calendar_service.create_calendar_events_for_scheduled_tasks("uid123", [_scheduled_task("manual:t1")])

    task = await db.manual_tasks.find_one({"_id": "t1"})
    assert task["calendar_event_id"] is None and task["scheduled_start"] is None
    assert sorted(write_back_google["deleted"]) == ["new-1", "other-event"]
    assert [f["reason"] for f in result["failed"]] == [DONE_REASON + MANUAL_DELETE_NOTE]


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [False, True])
async def test_issue_246_done_during_confirm_ac7_done_stage_does_not_block_next_stage(write_back_google, existing):
    """issue-246-done-during-confirm AC7：階段 1 寫回時已完成（沒有事件，或已有還沒開始的事件）→ 階段 1 在 failed，階段 2 照常建立事件並寫回、在 confirmed。"""
    extra = {"calendar_event_id": "other-event", "scheduled_start": _FUTURE, "scheduled_end": _FUTURE} if existing else {}
    await _insert_manual("s1", status="Done", **extra)
    await _insert_manual("s2")
    stage1 = _scheduled_task("manual:s1", title="階段1")
    stage2 = {**_scheduled_task("manual:s2", title="階段2"), "previous_task_id": "manual:s1"}

    result = await calendar_service.create_calendar_events_for_scheduled_tasks("uid123", [stage1, stage2])

    assert [(f["task_id"], f["reason"]) for f in result["failed"]] == [("manual:s1", DONE_REASON)]
    assert [c["task_id"] for c in result["confirmed"]] == ["manual:s2"]
    assert (await db.manual_tasks.find_one({"_id": "s2"}))["calendar_event_id"] == "new-2"
    assert (await db.manual_tasks.find_one({"_id": "s1"})).get("calendar_event_id") is None


@pytest.mark.asyncio
async def test_issue_246_done_during_confirm_ac8_other_tasks_are_written(write_back_google):
    """issue-246-done-during-confirm AC8：A、X、B 依序寫入，X 寫回前已完成 → A、B 在 confirmed 且有事件編號，failed 只有 X。"""
    await _insert_manual("a")
    await _insert_manual("x", status="Done")
    await _insert_manual("b")

    result = await calendar_service.create_calendar_events_for_scheduled_tasks(
        "uid123", [_scheduled_task("manual:a"), _scheduled_task("manual:x"), _scheduled_task("manual:b")],
    )

    assert [c["task_id"] for c in result["confirmed"]] == ["manual:a", "manual:b"]
    assert [f["task_id"] for f in result["failed"]] == ["manual:x"]
    assert (await db.manual_tasks.find_one({"_id": "a"}))["calendar_event_id"] == "new-1"
    assert (await db.manual_tasks.find_one({"_id": "b"}))["calendar_event_id"] == "new-3"


@pytest.mark.asyncio
async def test_issue_246_done_during_confirm_ac11_replaced_event_id_is_not_cleared_nor_deleted(write_back_google, monkeypatch):
    """issue-246-done-during-confirm AC11：清事件編號前，事件編號已被換成 newer-event → 不清、不刪 other-event 與 newer-event，只刪剛建立的事件。"""
    await _insert_manual("t1", status="Done", calendar_event_id="other-event", scheduled_start=_FUTURE, scheduled_end=_FUTURE)
    real_clear = calendar_service.clear_calendar_event_id_for_composite

    async def swap_then_clear(*args, **kwargs):
        await db.manual_tasks.update_one({"_id": "t1"}, {"$set": {"calendar_event_id": "newer-event"}})
        return await real_clear(*args, **kwargs)

    monkeypatch.setattr(calendar_service, "clear_calendar_event_id_for_composite", swap_then_clear)

    result = await calendar_service.create_calendar_events_for_scheduled_tasks("uid123", [_scheduled_task("manual:t1")])

    assert (await db.manual_tasks.find_one({"_id": "t1"}))["calendar_event_id"] == "newer-event"
    assert write_back_google["deleted"] == ["new-1"]
    assert [f["reason"] for f in result["failed"]] == [DONE_REASON]


@pytest.mark.asyncio
async def test_issue_246_done_during_confirm_r2_later_stage_is_not_written_when_previous_stage_is_deleted(write_back_google):
    """issue-246-done-during-confirm R2：階段 1 寫回時已被刪掉 → 階段 2 不建立 Google 事件，原因是前一個階段寫入失敗。"""
    await _insert_manual("s1")
    await _insert_manual("s2")

    async def delete_stage1(summary):
        await db.manual_tasks.delete_one({"_id": "s1"})

    write_back_google["on_create"] = delete_stage1
    stage1 = _scheduled_task("manual:s1", title="階段1")
    stage2 = {**_scheduled_task("manual:s2", title="階段2"), "previous_task_id": "manual:s1"}

    result = await calendar_service.create_calendar_events_for_scheduled_tasks("uid123", [stage1, stage2])

    assert write_back_google["created"] == ["階段1"]
    assert {f["task_id"]: f["reason"] for f in result["failed"]} == {
        "manual:s1": MISSING_REASON, "manual:s2": calendar_service.PREVIOUS_STAGE_WRITE_FAILED,
    }


# ---------- issue-221-overlap-confirm AC22：查空檔不用快取 ----------

@pytest.mark.asyncio
async def test_issue_221_overlap_confirm_ac22_free_slots_are_fetched_from_google_every_time(monkeypatch):
    """issue-221-overlap-confirm AC22：同一個使用者連續查兩次空檔 → 每次都向 Google 查，第二次的空檔不含剛被占用的時段。"""
    await _mock_token_and_primary_calendar(monkeypatch)
    busy_per_call = [[], [{"start": "2030-01-01T09:00:00Z", "end": "2030-01-01T10:00:00Z"}]]
    calls = []

    async def mock_fetch_freebusy(token, calendar_id):
        busy = busy_per_call[len(calls)]
        calls.append(calendar_id)
        return {
            "timeMin": "2030-01-01T00:00:00Z", "timeMax": "2030-01-02T00:00:00Z",
            "calendars": {calendar_id: {"busy": busy}},
        }

    monkeypatch.setattr(calendar_service, "fetch_freebusy", mock_fetch_freebusy)

    first = await calendar_service.get_free_slots_for_user("uid123")
    second = await calendar_service.get_free_slots_for_user("uid123")

    assert len(calls) == 2
    assert first == [{"start": "2030-01-01T00:00:00Z", "end": "2030-01-02T00:00:00Z"}]
    assert all(not (s["start"] < "2030-01-01T10:00:00Z" and s["end"] > "2030-01-01T09:00:00Z") for s in second)


# ========== 刪除任務時一起刪除行事曆事件 ==========

@pytest_asyncio.fixture
async def google_events(monkeypatch):
    """假的 Google 事件：events 是 event_id → 事件或要丟的例外；delete_errors 是刪除時要丟的例外；記錄實際刪掉哪些。"""
    state = {"events": {}, "delete_errors": {}, "deleted": []}
    await _mock_token_and_primary_calendar(monkeypatch)

    async def mock_get_event(access_token, calendar_id, event_id):
        value = state["events"][event_id]
        if isinstance(value, Exception):
            raise value
        return value

    async def mock_delete_event(access_token, calendar_id, event_id, **_kwargs):
        error = state["delete_errors"].get(event_id)
        if error:
            raise error
        state["deleted"].append(event_id)

    monkeypatch.setattr(calendar_service, "get_calendar_event", mock_get_event)
    monkeypatch.setattr(calendar_service, "delete_calendar_event", mock_delete_event)
    return state


@pytest.mark.asyncio
async def test_issue30_ac7_started_and_past_events_are_deleted_too(google_events, monkeypatch):
    """issue-30 AC7：不管事件已經開始、已經過去，全部都刪；不用先向 Google 讀取事件時間。"""
    async def fail_if_read(*args, **kwargs):
        raise AssertionError("不該讀取事件")

    monkeypatch.setattr(calendar_service, "get_calendar_event", fail_if_read)

    await calendar_service.delete_calendar_events("uid123", ["future", "started", "past"])

    assert google_events["deleted"] == ["future", "started", "past"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [404, 410])
async def test_issue30_ac9_event_already_gone_counts_as_deleted(google_events, status):
    """issue-30 AC9：刪除時 Google 回 404 / 410（事件已經不存在）→ 當作刪除成功，繼續刪下一個，不丟錯誤。"""
    google_events["delete_errors"] = {"gone": _http_error(status)}

    await calendar_service.delete_calendar_events("uid123", ["gone", "next"])

    assert google_events["deleted"] == ["next"]


@pytest.mark.asyncio
async def test_issue30_ac10_not_connected_requires_reconnect():
    """issue-30 AC10：需要刪事件但沒有連接 Google → ReauthRequiredError，要求重新連接。"""
    with pytest.raises(ReauthRequiredError):
        await calendar_service.delete_calendar_events("uid123", ["ev-1"])


@pytest.mark.asyncio
async def test_issue30_ac10_revoked_authorization_requires_reconnect(google_events):
    """issue-30 AC10：Google 授權失效（刪事件時回 401）→ ReauthRequiredError。"""
    google_events["delete_errors"] = {"ev-1": _http_error(401)}

    with pytest.raises(ReauthRequiredError):
        await calendar_service.delete_calendar_events("uid123", ["ev-1"])


@pytest.mark.asyncio
async def test_issue30_ac11_authorization_revoked_midway_keeps_already_deleted_events_deleted(google_events):
    """issue-30 AC11：刪到第二個事件時授權才失效（401）→ ReauthRequiredError；第一個事件已經刪掉，不復原。"""
    google_events["delete_errors"] = {"b": _http_error(401)}

    with pytest.raises(ReauthRequiredError):
        await calendar_service.delete_calendar_events("uid123", ["a", "b"])

    assert google_events["deleted"] == ["a"]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [_http_error(500), _http_error(429), httpx.ConnectError("連不上")])
async def test_issue30_ac13_ac14_failure_midway_asks_to_retry_and_keeps_already_deleted_events_deleted(google_events, error):
    """issue-30 AC13、AC14：刪到一半 Google 5xx / 429 / 網路錯誤 → 丟 ExternalServiceError 提示重試；已經刪掉的事件不復原。"""
    google_events["delete_errors"] = {"b": error}

    with pytest.raises(ExternalServiceError) as exc_info:
        await calendar_service.delete_calendar_events("uid123", ["a", "b"])

    assert "重試" in exc_info.value.detail
    assert google_events["deleted"] == ["a"]


@pytest.mark.asyncio
async def test_issue30_ac8_no_events_to_delete_does_not_call_google(monkeypatch):
    """issue-30 AC8：要刪的任務都沒有行事曆事件 → 完全不呼叫 Google，沒連接也能刪。"""
    async def fail_if_called(*args, **kwargs):
        raise AssertionError("不該呼叫 Google")

    monkeypatch.setattr(db.googleCalendarTokens, "find_one", fail_if_called)
    monkeypatch.setattr(calendar_service, "is_google_calendar_connected", fail_if_called)
    monkeypatch.setattr(calendar_service, "fetch_google_calendar_list", fail_if_called)

    await calendar_service.delete_calendar_events("uid123", [])


# ========== 階段任務：前一個階段事件的最新時間 ==========

@pytest.mark.asyncio
async def test_ac24_event_ends_come_from_google_and_missing_events_map_to_none(google_events):
    """AC24：事件的結束時間以 Google 上最新的為準；已不存在（404 / 410 / 已取消）的事件回 None。"""
    google_events["events"] = {
        "moved": {"status": "confirmed", "start": {"dateTime": "2030-01-02T13:00:00Z"}, "end": {"dateTime": "2030-01-02T14:30:00+08:00"}},
        "gone": _http_error(404),
        "cancelled": {"status": "cancelled"},
    }

    ends = await calendar_service.get_calendar_event_ends("uid123", ["moved", "gone", "cancelled"])

    assert ends == {
        "moved": datetime(2030, 1, 2, 6, 30, tzinfo=timezone.utc),
        "gone": None,
        "cancelled": None,
    }


# ========== 需求 4：error_code ==========

def _google_status_error(status_code: int, reason: str | None = None) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://example.com")
    errors = [{"reason": reason}] if reason else []
    response = httpx.Response(status_code, json={"error": {"code": status_code, "errors": errors}}, request=request)
    return httpx.HTTPStatusError("error", request=request, response=response)


async def _connected(monkeypatch, calendar_list=None):
    await db.googleCalendarTokens.insert_one({"_id": "uid123", "access_token": encrypt_secret("expired-token"), "refresh_token": encrypt_secret("rt")})
    if calendar_list is not None:
        async def mock_fetch_calendar_list(token):
            return calendar_list
        monkeypatch.setattr(calendar_service, "fetch_google_calendar_list", mock_fetch_calendar_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_error, error_code", [
    (_google_status_error(403, "rateLimitExceeded"), "RATE_LIMITED"),
    (_google_status_error(403, "insufficientPermissions"), "REAUTH_REQUIRED"),
    (_google_status_error(400), "INTERNAL_ERROR"),
    (_google_status_error(404), "UPSTREAM_ERROR"),
], ids=["403-rate-limit", "403-permission", "400", "other-4xx"])
async def test_calendar_list_4xx_after_refresh_has_error_code(monkeypatch, retry_error, error_code):
    """換新 token 後再抓行事曆清單遇到 401 以外的 4xx，依 Google 的原因給 error_code（狀態碼照對照表）。"""
    await _connected(monkeypatch)

    async def mock_fetch_calendar_list(token):
        if token == "expired-token":
            raise _unauthorized_error()
        raise retry_error

    async def mock_refresh(clerk_id):
        return "new-token"

    monkeypatch.setattr(calendar_service, "fetch_google_calendar_list", mock_fetch_calendar_list)
    monkeypatch.setattr(calendar_service, "refresh_google_calendar_token", mock_refresh)

    with pytest.raises(AppError) as exc_info:
        await calendar_service.get_free_slots_for_user("uid123")

    assert exc_info.value.error_code == error_code


@pytest.mark.asyncio
async def test_no_primary_calendar_is_upstream_error(monkeypatch):
    """沒有 primary calendar → 502 UPSTREAM_ERROR：Google 的回應缺少必要內容。"""
    await _connected(monkeypatch, calendar_list=[{"id": "other"}])

    with pytest.raises(AppError) as exc_info:
        await calendar_service.get_free_slots_for_user("uid123")

    assert exc_info.value.error_code == "UPSTREAM_ERROR"
    assert status_for_error_code(exc_info.value.error_code) == 502


@pytest.mark.asyncio
@pytest.mark.parametrize("error, status_code, error_code", [
    (_google_status_error(429), 429, "RATE_LIMITED"),
    (_google_status_error(403, "quotaExceeded"), 429, "RATE_LIMITED"),
    (_google_status_error(500), 502, "UPSTREAM_ERROR"),
    (httpx.ReadTimeout("slow"), 504, "UPSTREAM_TIMEOUT"),
    (httpx.ConnectError("down"), 502, "UPSTREAM_ERROR"),
], ids=["429", "403-quota", "5xx", "timeout", "connect-error"])
async def test_freebusy_errors_have_error_codes(monkeypatch, error, status_code, error_code):
    """查忙碌時段時的 Google 錯誤也依原因給 error_code，狀態碼照對照表。"""
    await _connected(monkeypatch, calendar_list=[{"id": "primary-cal-id", "primary": True}])

    async def mock_fetch_freebusy(token, calendar_id):
        raise error

    monkeypatch.setattr(calendar_service, "fetch_freebusy", mock_fetch_freebusy)

    with pytest.raises(AppError) as exc_info:
        await calendar_service.get_free_slots_for_user("uid123")

    assert exc_info.value.error_code == error_code
    assert status_for_error_code(exc_info.value.error_code) == status_code


@pytest.mark.asyncio
async def test_delete_events_without_connection_is_reauth_required():
    """issue-30 AC10：任務帶著行事曆事件但尚未連接 → REAUTH_REQUIRED（用 NOT_LINKED 前端不會顯示錯誤，刪除會悄悄失敗）。"""
    with pytest.raises(AppError) as exc_info:
        await calendar_service.delete_calendar_events("uid123", ["evt1"])

    assert exc_info.value.error_code == "REAUTH_REQUIRED"


# ========== issue-42：查哪些事件在 Google 上已被刪除 ==========

@pytest.mark.asyncio
async def test_issue42_ac2_only_404_410_and_cancelled_count_as_deleted(google_events):
    """AC2：Google 對事件回 404、410，或事件狀態是 cancelled，才算已被刪除；事件存在（200）不算。"""
    google_events["events"] = {
        "gone-404": _http_error(404),
        "gone-410": _http_error(410),
        "cancelled": {"status": "cancelled"},
        "alive": {"status": "confirmed", "end": {"dateTime": "2030-01-02T14:30:00Z"}},
    }

    removed = await calendar_service.find_removed_calendar_events("uid123", ["gone-404", "gone-410", "cancelled", "alive"])

    assert removed == {"gone-404", "gone-410", "cancelled"}


@pytest.mark.asyncio
async def test_issue42_ac3_no_event_ids_does_not_call_google(monkeypatch):
    """AC3：沒有要查的事件 → 不呼叫 Google，沒連接也不丟錯。"""
    async def fail_if_called(*args, **kwargs):
        raise AssertionError("不該呼叫 Google")

    monkeypatch.setattr(db.googleCalendarTokens, "find_one", fail_if_called)
    monkeypatch.setattr(calendar_service, "fetch_google_calendar_list", fail_if_called)

    assert await calendar_service.find_removed_calendar_events("uid123", []) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [_http_error(401), _google_status_error(403, "insufficientPermissions")], ids=["401", "403-permission"],
)
async def test_issue42_ac24_event_lookup_auth_failure_requires_reauth(google_events, error):
    """AC24：查事件時 Google 回 401 或權限不足 → REAUTH_REQUIRED（409）。"""
    google_events["events"] = {"ev-1": error}

    with pytest.raises(ReauthRequiredError) as exc_info:
        await calendar_service.find_removed_calendar_events("uid123", ["ev-1"])

    assert status_for_error_code(exc_info.value.error_code) == 409


@pytest.mark.asyncio
async def test_issue42_ac24_not_connected_requires_reauth(monkeypatch):
    """AC24：已經沒有連接 Google → REAUTH_REQUIRED，不是 NOT_LINKED。"""
    with pytest.raises(ReauthRequiredError):
        await calendar_service.find_removed_calendar_events("uid123", ["ev-1"])


@pytest.mark.asyncio
@pytest.mark.parametrize("error, status_code, error_code", [
    (_google_status_error(429), 429, "RATE_LIMITED"),
    (httpx.ReadTimeout("slow"), 504, "UPSTREAM_TIMEOUT"),
    (_google_status_error(500), 502, "UPSTREAM_ERROR"),
    (httpx.ConnectError("連不上"), 502, "UPSTREAM_ERROR"),
    (_google_status_error(400), 500, "INTERNAL_ERROR"),
], ids=["429", "timeout", "5xx", "unreachable", "400"])
async def test_issue42_ac25_event_lookup_errors_follow_adr_0011(google_events, error, status_code, error_code):
    """AC25：查事件時的其他 Google 錯誤照 ADR 0002 給 error_code 與狀態碼。"""
    google_events["events"] = {"ev-1": error}

    with pytest.raises(AppError) as exc_info:
        await calendar_service.find_removed_calendar_events("uid123", ["ev-1"])

    assert exc_info.value.error_code == error_code
    assert status_for_error_code(exc_info.value.error_code) == status_code


@pytest.mark.asyncio
async def test_issue42_ac25_no_primary_calendar_is_upstream_error(monkeypatch):
    """AC25：找不到主要行事曆 → 502 UPSTREAM_ERROR。"""
    await _connected(monkeypatch, calendar_list=[{"id": "other"}])

    with pytest.raises(AppError) as exc_info:
        await calendar_service.find_removed_calendar_events("uid123", ["ev-1"])

    assert exc_info.value.error_code == "UPSTREAM_ERROR"
    assert status_for_error_code(exc_info.value.error_code) == 502
