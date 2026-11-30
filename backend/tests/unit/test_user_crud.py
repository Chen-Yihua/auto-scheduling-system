"""crud/user.py 的函式。"""
import pytest
from core.database import db
from core.errors import ConflictError, InvalidRequestError, NotFoundError

import crud.user as user_crud
from schemas.user import UserCreate, UserUpdate


def _user_create():
    return UserCreate(clerk_id="uid123", name="Alice", email="alice@example.com")


# ---------- create_user ----------

@pytest.mark.asyncio
async def test_create_user_returns_created_user():
    """建立成功 → 回傳新使用者資料（id 用 clerk_id，含 name 和 email）。"""
    result = await user_crud.create_user(_user_create())

    assert result == {"id": "uid123", "name": "Alice", "email": "alice@example.com"}


@pytest.mark.asyncio
async def test_create_user_raises_409_when_already_exists():
    """使用者已經存在 → 409。"""
    await user_crud.create_user(_user_create())

    with pytest.raises(ConflictError):
        await user_crud.create_user(_user_create())


# ---------- get_user_by_clerk_id ----------

@pytest.mark.asyncio
async def test_get_user_by_clerk_id_returns_user_with_id_field():
    """查到使用者 → 回傳的資料用 id 欄位識別，不含資料庫內部的 _id。"""
    await db.users.insert_one({"_id": "uid123", "name": "Alice", "email": "alice@example.com"})

    result = await user_crud.get_user_by_clerk_id("uid123")

    assert result == {"id": "uid123", "name": "Alice", "email": "alice@example.com"}


@pytest.mark.asyncio
async def test_get_user_by_clerk_id_returns_none_when_not_found():
    """查不到使用者 → 回傳 None（要不要回 404 由呼叫端決定）。"""
    assert await user_crud.get_user_by_clerk_id("uid123") is None


# ---------- update_user_by_clerk_id ----------

@pytest.mark.asyncio
async def test_update_user_by_clerk_id_rejects_no_fields_to_update():
    """沒有任何要更新的欄位 → INVALID_REQUEST（400）。"""
    with pytest.raises(InvalidRequestError) as exc_info:
        await user_crud.update_user_by_clerk_id("uid123", UserUpdate())

    assert exc_info.value.error_code == "INVALID_REQUEST"


@pytest.mark.asyncio
async def test_update_user_by_clerk_id_succeeds_when_user_matched():
    """更新成功：就算新值跟舊值一樣（沒有實際變動），只要使用者存在，就不該被當成 404。"""
    await db.users.insert_one({"_id": "uid123", "name": "Alice", "email": "alice@example.com"})

    await user_crud.update_user_by_clerk_id("uid123", UserUpdate(name="Alice"))


@pytest.mark.asyncio
async def test_update_user_by_clerk_id_raises_404_when_user_not_matched():
    """找不到這個使用者 → 404。"""
    with pytest.raises(NotFoundError):
        await user_crud.update_user_by_clerk_id("uid123", UserUpdate(name="Alice"))


# ---------- delete_user_by_clerk_id ----------

@pytest.mark.asyncio
async def test_delete_user_by_clerk_id_returns_false_when_nothing_deleted():
    """沒有任何使用者被刪除 → 回傳 False（由 router 轉成 404）。"""
    assert await user_crud.delete_user_by_clerk_id("uid123") is False


@pytest.mark.asyncio
async def test_delete_user_by_clerk_id_removes_all_data_of_that_user_only():
    """刪除使用者 → 他的任務、綁定帳號、Google token、平台項目都要刪掉，其他使用者的資料不受影響。"""
    collections = {
        "manual_tasks": "user_id",
        "linkedAccounts": "clerk_id",
        "github_issues": "user_id",
        "jira_issues": "user_id",
        "moodle_assignments": "user_id",
    }
    for owner in ("del_alice", "del_bob"):
        await db.users.insert_one({"_id": owner, "email": f"{owner}@example.com", "name": owner})
        await db.googleCalendarTokens.insert_one({"_id": owner, "access_token": "x"})
        for name, owner_field in collections.items():
            await getattr(db, name).insert_one({"_id": f"{owner}_{name}", owner_field: owner})

    assert await user_crud.delete_user_by_clerk_id("del_alice") is True

    assert await db.users.find_one({"_id": "del_alice"}) is None
    assert await db.googleCalendarTokens.find_one({"_id": "del_alice"}) is None
    assert await db.googleCalendarTokens.find_one({"_id": "del_bob"}) is not None
    for name, owner_field in collections.items():
        assert await getattr(db, name).count_documents({owner_field: "del_alice"}) == 0
        assert await getattr(db, name).count_documents({owner_field: "del_bob"}) == 1


# ---------- 排程偏好（issue-182） ----------

@pytest.mark.asyncio
async def test_issue182_ac3_get_schedule_preferences_defaults_when_field_missing():
    """AC3：users 文件沒有 schedule_preferences 欄位（舊文件）→ 回傳預設值。"""
    await db.users.insert_one({"_id": "uid_prefs", "name": "A", "email": "a@example.com"})

    result = await user_crud.get_schedule_preferences("uid_prefs")

    assert result.model_dump() == {
        "blocked_recurring": [], "blocked_exceptions": [], "buffer_minutes": 0, "daily_max_minutes": None,
    }


@pytest.mark.asyncio
async def test_issue182_get_schedule_preferences_raises_404_when_user_missing():
    """使用者不存在 → 404。"""

    with pytest.raises(NotFoundError):
        await user_crud.get_schedule_preferences("nobody")


@pytest.mark.asyncio
async def test_issue182_save_schedule_preferences_replaces_whole_value_and_raises_404_when_missing():
    """儲存是整份換掉（只留最近一次）；使用者不存在 → 404。"""
    from schemas.schedule import SavedSchedulePreferences

    await db.users.insert_one({"_id": "uid_prefs", "name": "A", "email": "a@example.com"})

    await user_crud.save_schedule_preferences("uid_prefs", SavedSchedulePreferences(buffer_minutes=30, daily_max_minutes=60))
    await user_crud.save_schedule_preferences("uid_prefs", SavedSchedulePreferences(buffer_minutes=5))

    result = await user_crud.get_schedule_preferences("uid_prefs")
    assert result.buffer_minutes == 5
    assert result.daily_max_minutes is None
    with pytest.raises(NotFoundError):
        await user_crud.save_schedule_preferences("nobody", SavedSchedulePreferences())


@pytest.mark.asyncio
async def test_issue182_ac26_deleting_user_removes_saved_preferences():
    """AC26：刪除帳號後，users 文件（含偏好）整份不見。"""
    from schemas.schedule import SavedSchedulePreferences

    await db.users.insert_one({"_id": "uid_prefs", "name": "A", "email": "a@example.com"})
    await user_crud.save_schedule_preferences("uid_prefs", SavedSchedulePreferences(buffer_minutes=30))

    await user_crud.delete_user_by_clerk_id("uid_prefs")

    assert await db.users.find_one({"_id": "uid_prefs"}) is None
