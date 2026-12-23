import pytest
from core.errors import AppError, ConflictError, ExternalServiceError, InvalidRequestError, NotFoundError, ReauthRequiredError
import crud.linked_account as linked_mod
from core.credential_crypto import decrypt_secret, encrypt_secret
from core.database import db
import platforms.github as github_platform
import platforms.jira as jira_platform
import platforms.moodle as moodle_platform
from crud.linked_account import (
    create_linked_account,
    update_linked_account_by_clerk_id,
    get_linked_accounts_by_clerk_id,
    delete_linked_account_by_id,
)
from platforms.platform_fetch_retry import NonRetryableError
from schemas.linked_account import LinkedAccountCreate


pytestmark = pytest.mark.usefixtures("no_sync_after_link")


# ========== 建立 Linked Account ==========

@pytest.mark.asyncio
async def test_create_github_account_success(monkeypatch):
    """建立 GitHub 帳號：username、avatar 來自 GitHub，apiKey 加密後存入。"""
    async def mock_fetch_github_userinfo(token):
        return {"username": "mock_user", "avatar_url": "https://avatar"}

    monkeypatch.setattr(github_platform, "fetch_github_userinfo", mock_fetch_github_userinfo)

    account = LinkedAccountCreate(platform="github", apiKey="token123", status="", username="")
    result = await create_linked_account("uid123", account)

    stored = await db.linkedAccounts.find_one({"_id": "uid123_github"})
    assert stored["username"] == "mock_user"
    assert decrypt_secret(stored["apiKey"]) == "token123"  # 落地前一定要加密，不是明文
    assert result["id"] == "uid123_github"
    assert result["avatar_url"] == "https://avatar"
    assert result["apiKey"] == "****n123"  # 回傳的是遮罩值，不是明文也不是密文


@pytest.mark.asyncio
async def test_create_github_missing_token():
    """GitHub 沒帶 apiKey → 400。"""
    account = LinkedAccountCreate(platform="github", apiKey="", status="", username="")
    with pytest.raises(InvalidRequestError) as exc_info:
        await create_linked_account("uid123", account)


@pytest.mark.asyncio
async def test_create_jira_missing_domain():
    """Jira 沒帶 domain → 400。"""
    account = LinkedAccountCreate(platform="jira", apiKey="abc123", domain=None, status="", username="")
    with pytest.raises(InvalidRequestError) as exc_info:
        await create_linked_account("uid123", account)


@pytest.mark.asyncio
async def test_create_moodle_missing_password():
    """Moodle 沒帶密碼 → 400。"""
    account = LinkedAccountCreate(platform="moodle", username="stu001", password="", status="")
    with pytest.raises(InvalidRequestError) as exc_info:
        await create_linked_account("uid123", account)


@pytest.mark.asyncio
async def test_create_duplicate_account_returns_409(monkeypatch):
    """該平台已經綁定過（例如另一個分頁已經綁好）→ 409，不能默默覆蓋原本的資料。"""
    async def mock_fetch_github_userinfo(token):
        return {"username": "mock", "avatar_url": "mock"}

    monkeypatch.setattr(github_platform, "fetch_github_userinfo", mock_fetch_github_userinfo)

    account = LinkedAccountCreate(platform="github", apiKey="abc123", status="", username="")
    await create_linked_account("uid409", account)
    with pytest.raises(ConflictError) as exc_info:
        await create_linked_account("uid409", account)


@pytest.mark.asyncio
async def test_create_account_unsupported_platform_returns_400():
    """不支援的平台（例如 notion）→ 400。"""
    account = LinkedAccountCreate(platform="notion", apiKey="abc123", status="", username="")
    with pytest.raises(InvalidRequestError) as exc_info:
        await create_linked_account("uid123", account)


@pytest.mark.asyncio
async def test_create_jira_account_success(monkeypatch):
    """建立 Jira 綁定帳號成功：用 Jira 回傳的使用者資訊填 username / avatar。"""
    async def mock_fetch_jira_userinfo(api_key, domain):
        return {"username": "jira_user", "avatar_url": "https://avatar"}

    monkeypatch.setattr(jira_platform, "fetch_jira_userinfo", mock_fetch_jira_userinfo)

    account = LinkedAccountCreate(
        platform="jira", apiKey="abc123", domain="example.atlassian.net", status="", username=""
    )
    result = await create_linked_account("uid123", account)

    assert (await db.linkedAccounts.find_one({"_id": "uid123_jira"}))["username"] == "jira_user"
    assert result["avatar_url"] == "https://avatar"


@pytest.mark.asyncio
async def test_create_moodle_account_success(monkeypatch):
    """建立 Moodle 綁定帳號成功：帳密驗證通過後 status 為 connected，密碼存進資料庫前要加密。"""
    monkeypatch.setattr(moodle_platform, "verify_moodle_login", lambda username, password: True)

    account = LinkedAccountCreate(platform="moodle", username="stu001", password="pw123", status="")
    result = await create_linked_account("uid123", account)

    stored = await db.linkedAccounts.find_one({"_id": "uid123_moodle"})
    assert stored["status"] == "connected"
    assert decrypt_secret(stored["password"]) == "pw123"  # 落地前一定要加密
    assert result["status"] == "connected"


@pytest.mark.asyncio
async def test_create_moodle_webdriver_exception_raises_502(monkeypatch):
    """Selenium 出錯（不是帳密錯誤）→ UPSTREAM_ERROR，和帳密錯誤的 INVALID_CREDENTIALS 區分。"""
    from selenium.common.exceptions import WebDriverException

    def mock_verify_raises(username, password):
        raise WebDriverException("driver crashed")

    monkeypatch.setattr(moodle_platform, "verify_moodle_login", mock_verify_raises)

    account = LinkedAccountCreate(platform="moodle", username="stu001", password="pw123", status="")
    with pytest.raises(AppError) as exc_info:
        await create_linked_account("uid123", account)
    assert exc_info.value.error_code == "UPSTREAM_ERROR"


# ========== 查詢 Linked Accounts ==========

@pytest.mark.asyncio
async def test_get_linked_accounts():
    """查詢綁定帳號 → 回傳這個使用者的清單，每筆用 id 欄位識別，不含資料庫內部的 _id。"""
    await db.linkedAccounts.insert_many([
        {"_id": "uid123_github", "clerk_id": "uid123", "platform": "github", "username": "test"},
        {"_id": "other_github", "clerk_id": "other", "platform": "github", "username": "other"},
    ])

    result = await get_linked_accounts_by_clerk_id("uid123")

    assert [a["id"] for a in result] == ["uid123_github"]
    assert "_id" not in result[0]


@pytest.mark.asyncio
async def test_update_github_account_with_token(monkeypatch):
    """更新 GitHub 的 apiKey → 用新 token 重新驗證並更新 username，apiKey 存進資料庫前要加密。"""
    await db.linkedAccounts.insert_one({"_id": "uid123_github", "apiKey": encrypt_secret("old-token")})

    async def mock_fetch_github_userinfo(token):
        return {"username": "updated_user", "avatar_url": "https://avatar"}

    monkeypatch.setattr(github_platform, "fetch_github_userinfo", mock_fetch_github_userinfo)

    result = await update_linked_account_by_clerk_id("uid123", "github", {"apiKey": "token"})

    assert result is True
    stored = await db.linkedAccounts.find_one({"_id": "uid123_github"})
    assert stored["username"] == "updated_user"
    assert decrypt_secret(stored["apiKey"]) == "token"  # 落地前加密


@pytest.mark.asyncio
async def test_update_linked_account_no_valid_fields():
    """沒有任何要更新的欄位 → INVALID_REQUEST（400），和「帳號不存在」（NOT_FOUND）分開。"""
    with pytest.raises(InvalidRequestError) as exc_info:
        await update_linked_account_by_clerk_id("uid123", "github", {})

    assert exc_info.value.error_code == "INVALID_REQUEST"


@pytest.mark.asyncio
async def test_update_github_account_basic():
    """只更新 status 這類不需要重新驗證的欄位 → 直接更新，回傳 True。"""
    await db.linkedAccounts.insert_one({"_id": "uid123_github", "status": "error"})

    result = await update_linked_account_by_clerk_id("uid123", "github", {"status": "connected"})

    assert result is True
    assert (await db.linkedAccounts.find_one({"_id": "uid123_github"}))["status"] == "connected"


@pytest.mark.asyncio
async def test_update_jira_account_with_domain_reverifies(monkeypatch):
    """同時更新 Jira 的 apiKey 和 domain → 用新值重新驗證，apiKey 存進資料庫前要加密。"""
    await db.linkedAccounts.insert_one({"_id": "uid123_jira", "apiKey": encrypt_secret("oldkey"), "domain": "old.atlassian.net"})

    async def mock_fetch_jira_userinfo(api_key, domain):
        return {"username": "jira_user", "avatar_url": "https://avatar"}

    monkeypatch.setattr(jira_platform, "fetch_jira_userinfo", mock_fetch_jira_userinfo)

    result = await update_linked_account_by_clerk_id(
        "uid123", "jira", {"apiKey": "newkey", "domain": "foo.atlassian.net"}
    )
    assert result is True
    stored = await db.linkedAccounts.find_one({"_id": "uid123_jira"})
    assert stored["username"] == "jira_user"
    assert decrypt_secret(stored["apiKey"]) == "newkey"  # 落地前加密


@pytest.mark.asyncio
async def test_update_account_that_does_not_exist_returns_false_without_calling_platform(monkeypatch):
    """要更新憑證的帳號不存在 → 回傳 False（router 轉成 404），不呼叫平台驗證。"""
    async def fail_if_called(*a, **k):
        raise AssertionError("不該呼叫平台驗證")

    monkeypatch.setattr(jira_platform, "fetch_jira_userinfo", fail_if_called)

    result = await update_linked_account_by_clerk_id(
        "uid123", "jira", {"apiKey": "newkey", "domain": "foo.atlassian.net"}
    )
    assert result is False


@pytest.mark.asyncio
async def test_update_jira_apikey_only_reverifies_with_existing_domain(monkeypatch):
    """只改 apiKey、沒帶 domain → 要去查現有的 domain，一起驗證新 token。"""
    await db.linkedAccounts.insert_one({"_id": "uid123_jira", "domain": "existing.atlassian.net"})
    verify_calls = []

    async def mock_fetch_jira_userinfo(api_key, domain):
        verify_calls.append((api_key, domain))
        return {"username": "jira_user", "avatar_url": "https://avatar"}

    monkeypatch.setattr(jira_platform, "fetch_jira_userinfo", mock_fetch_jira_userinfo)

    result = await update_linked_account_by_clerk_id("uid123", "jira", {"apiKey": "newkey"})

    assert result is True
    assert verify_calls == [("newkey", "existing.atlassian.net")]
    assert decrypt_secret((await db.linkedAccounts.find_one({"_id": "uid123_jira"}))["apiKey"]) == "newkey"


@pytest.mark.asyncio
async def test_update_jira_domain_only_reverifies_with_existing_apikey(monkeypatch):
    """只改 domain → 用現有的 apiKey 驗證新 domain，已存的 apiKey 不變。"""
    stored_key = encrypt_secret("existingkey")
    await db.linkedAccounts.insert_one({"_id": "uid123_jira", "apiKey": stored_key, "domain": "old.atlassian.net"})
    verify_calls = []

    async def mock_fetch_jira_userinfo(api_key, domain):
        verify_calls.append((api_key, domain))
        return {"username": "jira_user", "avatar_url": "https://avatar"}

    monkeypatch.setattr(jira_platform, "fetch_jira_userinfo", mock_fetch_jira_userinfo)

    result = await update_linked_account_by_clerk_id("uid123", "jira", {"domain": "new-instance.atlassian.net"})

    assert result is True
    assert verify_calls == [("existingkey", "new-instance.atlassian.net")]
    stored = await db.linkedAccounts.find_one({"_id": "uid123_jira"})
    assert stored["apiKey"] == stored_key
    assert stored["domain"] == "new-instance.atlassian.net"


@pytest.mark.asyncio
async def test_update_moodle_password_reverifies_with_existing_username(monkeypatch):
    """更新 Moodle 密碼時沒帶 username → 要去查現有帳號的 username，一起驗證新密碼。"""
    await db.linkedAccounts.insert_one({"_id": "uid123_moodle", "username": "stu001"})
    verify_calls = []
    monkeypatch.setattr(moodle_platform, "verify_moodle_login", lambda username, password: verify_calls.append((username, password)))

    result = await update_linked_account_by_clerk_id("uid123", "moodle", {"password": "newpass"})

    assert result is True
    assert verify_calls == [("stu001", "newpass")]
    assert decrypt_secret((await db.linkedAccounts.find_one({"_id": "uid123_moodle"}))["password"]) == "newpass"


@pytest.mark.asyncio
async def test_update_moodle_username_only_reverifies_with_existing_password(monkeypatch):
    """只改 Moodle 帳號、沒帶新密碼 → 要去查現有密碼（解密後）一起驗證新帳號，已存的密碼不變。"""
    stored_password = encrypt_secret("oldpass")
    await db.linkedAccounts.insert_one({"_id": "uid123_moodle", "username": "stu001", "password": stored_password})
    verify_calls = []
    monkeypatch.setattr(moodle_platform, "verify_moodle_login", lambda username, password: verify_calls.append((username, password)))

    result = await update_linked_account_by_clerk_id("uid123", "moodle", {"username": "stu002"})

    assert result is True
    assert verify_calls == [("stu002", "oldpass")]
    stored = await db.linkedAccounts.find_one({"_id": "uid123_moodle"})
    assert stored["password"] == stored_password
    assert stored["username"] == "stu002"
    assert stored["status"] == "connected"


@pytest.mark.asyncio
async def test_update_moodle_wrong_password_raises_401(monkeypatch):
    """更新 Moodle 密碼但驗證失敗 → INVALID_CREDENTIALS。"""
    await db.linkedAccounts.insert_one({"_id": "uid123_moodle", "username": "stu001"})

    def mock_verify_fails(username, password):
        raise NonRetryableError("wrong password")

    monkeypatch.setattr(moodle_platform, "verify_moodle_login", mock_verify_fails)

    with pytest.raises(AppError) as exc_info:
        await update_linked_account_by_clerk_id("uid123", "moodle", {"password": "wrong"})
    assert exc_info.value.error_code == "INVALID_CREDENTIALS"


@pytest.mark.asyncio
@pytest.mark.parametrize(("changes", "expected_verify"), [
    ({"apiKey": ""}, ("", "existing.atlassian.net")),
    ({"domain": ""}, ("existingkey", "")),
], ids=["empty-apikey", "empty-domain"])
async def test_update_jira_with_empty_credential_is_rejected_and_keeps_stored_account(monkeypatch, changes, expected_verify):
    """帶了空的憑證欄位 → 拿空值去驗證，平台拒絕；不能改用已存的值驗證通過後存進空值，已存的帳號不變。"""
    stored_key = encrypt_secret("existingkey")
    await db.linkedAccounts.insert_one({"_id": "uid123_jira", "apiKey": stored_key, "domain": "existing.atlassian.net"})
    verify_calls = []

    async def mock_fetch_jira_userinfo(api_key, domain):
        verify_calls.append((api_key, domain))
        if not api_key or not domain:
            raise AppError("Jira 驗證失敗", error_code="INVALID_CREDENTIALS")
        return {"username": "jira_user", "avatar_url": "https://avatar"}

    monkeypatch.setattr(jira_platform, "fetch_jira_userinfo", mock_fetch_jira_userinfo)

    with pytest.raises(AppError) as exc_info:
        await update_linked_account_by_clerk_id("uid123", "jira", changes)

    assert exc_info.value.error_code == "INVALID_CREDENTIALS"
    assert verify_calls == [expected_verify]
    stored = await db.linkedAccounts.find_one({"_id": "uid123_jira"})
    assert stored["apiKey"] == stored_key
    assert stored["domain"] == "existing.atlassian.net"


@pytest.mark.asyncio
async def test_update_moodle_without_stored_password_skips_verify_but_stays_connected(monkeypatch):
    """只改 Moodle 帳號、沒有已存的密碼 → 補不齊憑證所以不驗證，status 仍設成 connected（Moodle 的既有行為）。"""
    await db.linkedAccounts.insert_one({"_id": "uid123_moodle", "username": "stu001", "status": "error"})

    def fail_if_called(username, password):
        raise AssertionError("不該呼叫 Moodle 驗證")

    monkeypatch.setattr(moodle_platform, "verify_moodle_login", fail_if_called)

    result = await update_linked_account_by_clerk_id("uid123", "moodle", {"username": "stu002"})

    assert result is True
    assert (await db.linkedAccounts.find_one({"_id": "uid123_moodle"}))["status"] == "connected"


SPEC = "issue-248-linked-account-update-race"


def _race_old_account(platform):
    base = {"_id": f"uid123_{platform}", "clerk_id": "uid123", "link_id": "link-1"}
    if platform == "github":
        return {**base, "apiKey": encrypt_secret("old-token"), "username": "old"}
    if platform == "jira":
        return {**base, "apiKey": encrypt_secret("old-key"), "domain": "old.atlassian.net", "username": "old"}
    return {**base, "username": "stu001", "password": encrypt_secret("old-pass")}


_RACE_CHANGES = {
    "github": {"apiKey": "tab-a-token"},
    "jira": {"apiKey": "tab-a-key"},
    "moodle": {"password": "tab-a-pass"},
}


def _fake_verify(monkeypatch, platform, during_verify):
    """替換各平台的 verify_credentials，在「驗證期間」執行 during_verify。"""
    adapter = linked_mod.PLATFORMS[platform]

    async def fake(credentials):
        await during_verify()
        return {"username": "tab-a-user"}

    monkeypatch.setattr(adapter, "verify_credentials", fake)


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["github", "jira", "moodle"])
async def test_update_does_not_overwrite_relinked_account(monkeypatch, no_sync_after_link, platform):
    """issue-248-linked-account-update-race AC1：驗證期間帳號被刪除並重新連結 → 不寫入、不同步。"""
    await db.linkedAccounts.insert_one(_race_old_account(platform))
    relinked = {**_race_old_account(platform), "link_id": "link-2", "username": "tab-b"}

    async def during():
        await db.linkedAccounts.delete_one({"_id": f"uid123_{platform}"})
        await db.linkedAccounts.insert_one(dict(relinked))

    _fake_verify(monkeypatch, platform, during)

    result = await update_linked_account_by_clerk_id("uid123", platform, dict(_RACE_CHANGES[platform]))

    assert result is False
    assert await db.linkedAccounts.find_one({"_id": f"uid123_{platform}"}) == relinked
    assert no_sync_after_link == []


@pytest.mark.asyncio
async def test_update_does_not_overwrite_credentials_written_first(monkeypatch, no_sync_after_link):
    """issue-248-linked-account-update-race AC2：驗證期間另一個請求先更新了憑證 → 後寫入的不寫入、不同步。"""
    await db.linkedAccounts.insert_one(_race_old_account("github"))
    other = {"link_id": "link-2", "apiKey": encrypt_secret("tab-c-token")}

    async def during():
        await db.linkedAccounts.update_one({"_id": "uid123_github"}, {"$set": other})

    _fake_verify(monkeypatch, "github", during)

    result = await update_linked_account_by_clerk_id("uid123", "github", {"apiKey": "tab-a-token"})

    assert result is False
    stored = await db.linkedAccounts.find_one({"_id": "uid123_github"})
    assert stored == {**_race_old_account("github"), **other}
    assert no_sync_after_link == []


@pytest.mark.asyncio
async def test_update_when_account_deleted_during_verify(monkeypatch, no_sync_after_link):
    """issue-248-linked-account-update-race AC3：驗證期間帳號被刪除、沒有重新連結 → 不寫入、不同步。"""
    await db.linkedAccounts.insert_one(_race_old_account("github"))

    async def during():
        await db.linkedAccounts.delete_one({"_id": "uid123_github"})

    _fake_verify(monkeypatch, "github", during)

    result = await update_linked_account_by_clerk_id("uid123", "github", {"apiKey": "tab-a-token"})

    assert result is False
    assert await db.linkedAccounts.find_one({"_id": "uid123_github"}) is None
    assert no_sync_after_link == []


@pytest.mark.asyncio
async def test_update_succeeds_when_sync_wrote_result_during_verify(monkeypatch, no_sync_after_link):
    """issue-248-linked-account-update-race AC4：驗證期間只有同步寫了結果（link_id 不動）→ 照常更新並同步。"""
    await db.linkedAccounts.insert_one(_race_old_account("github"))

    async def during():
        await db.linkedAccounts.update_one(
            {"_id": "uid123_github"},
            {"$set": {"last_sync_error_code": "UPSTREAM_ERROR", "sync_started_at": "2026-01-01"}},
        )

    _fake_verify(monkeypatch, "github", during)

    result = await update_linked_account_by_clerk_id("uid123", "github", {"apiKey": "tab-a-token"})

    assert result is True
    stored = await db.linkedAccounts.find_one({"_id": "uid123_github"})
    assert decrypt_secret(stored["apiKey"]) == "tab-a-token"
    assert stored["link_id"] not in (None, "link-1")
    assert no_sync_after_link == [("github", "uid123")]


def _legacy_github():
    doc = _race_old_account("github")
    del doc["link_id"]
    return doc


@pytest.mark.asyncio
async def test_update_legacy_account_without_link_id_succeeds(monkeypatch, no_sync_after_link):
    """issue-248-linked-account-update-race AC5：沒有 link_id 的舊帳號、驗證期間沒有變更 → 照常更新並同步。"""
    await db.linkedAccounts.insert_one(_legacy_github())

    async def during():
        pass

    _fake_verify(monkeypatch, "github", during)

    result = await update_linked_account_by_clerk_id("uid123", "github", {"apiKey": "tab-a-token"})

    assert result is True
    stored = await db.linkedAccounts.find_one({"_id": "uid123_github"})
    assert decrypt_secret(stored["apiKey"]) == "tab-a-token"
    assert stored["link_id"]
    assert no_sync_after_link == [("github", "uid123")]


@pytest.mark.asyncio
async def test_update_legacy_account_relinked_during_verify_is_rejected(monkeypatch, no_sync_after_link):
    """issue-248-linked-account-update-race AC5：沒有 link_id 的舊帳號，驗證期間被刪除並重新連結 → 不寫入、不同步。"""
    await db.linkedAccounts.insert_one(_legacy_github())
    relinked = {**_race_old_account("github"), "link_id": "link-2", "username": "tab-b"}

    async def during():
        await db.linkedAccounts.delete_one({"_id": "uid123_github"})
        await db.linkedAccounts.insert_one(dict(relinked))

    _fake_verify(monkeypatch, "github", during)

    result = await update_linked_account_by_clerk_id("uid123", "github", {"apiKey": "tab-a-token"})

    assert result is False
    assert await db.linkedAccounts.find_one({"_id": "uid123_github"}) == relinked
    assert no_sync_after_link == []


@pytest.mark.asyncio
async def test_update_legacy_account_written_first_is_rejected(monkeypatch, no_sync_after_link):
    """issue-248-linked-account-update-race AC5：沒有 link_id 的舊帳號，驗證期間另一個請求先寫入 → 不寫入、不同步。"""
    await db.linkedAccounts.insert_one(_legacy_github())
    other = {"link_id": "link-2", "apiKey": encrypt_secret("tab-c-token")}

    async def during():
        await db.linkedAccounts.update_one({"_id": "uid123_github"}, {"$set": other})

    _fake_verify(monkeypatch, "github", during)

    result = await update_linked_account_by_clerk_id("uid123", "github", {"apiKey": "tab-a-token"})

    assert result is False
    assert await db.linkedAccounts.find_one({"_id": "uid123_github"}) == {**_legacy_github(), **other}
    assert no_sync_after_link == []


@pytest.mark.asyncio
async def test_delete_linked_account_success():
    """刪除綁定帳號成功 → 資料庫裡沒有這筆。"""
    await db.linkedAccounts.insert_one({"_id": "uid123_github"})

    await delete_linked_account_by_id("uid123_github")

    assert await db.linkedAccounts.find_one({"_id": "uid123_github"}) is None


@pytest.mark.asyncio
async def test_delete_linked_account_not_found():
    """要刪除的綁定帳號不存在 → 404。"""
    with pytest.raises(NotFoundError):
        await delete_linked_account_by_id("uid123_github")
