"""密碼與 apiKey 一定加密後才存進資料庫，回傳給前端時只有遮罩值。"""
import pytest
from core.database import db
from core.errors import AppError
import platforms.github as github_platform
import platforms.moodle as moodle_platform
from crud.linked_account import (
    create_linked_account,
    get_linked_accounts_by_clerk_id,
    update_linked_account_by_clerk_id,
)
from core.credential_crypto import encrypt_secret, decrypt_secret
from platforms.platform_fetch_retry import NonRetryableError
from schemas.linked_account import LinkedAccountCreate

pytestmark = pytest.mark.usefixtures("no_sync_after_link")


@pytest.mark.asyncio
async def test_create_moodle_account_rejects_wrong_credentials(monkeypatch):
    """Moodle 帳密驗證失敗 → INVALID_CREDENTIALS，而且完全不能寫進資料庫。"""
    def fake_verify(username, password):
        raise NonRetryableError("Moodle 登入失敗")

    monkeypatch.setattr(moodle_platform, "verify_moodle_login", fake_verify)

    account = LinkedAccountCreate(platform="moodle", status="", username="stu123", password="wrong-password")

    with pytest.raises(AppError) as exc_info:
        await create_linked_account("uid123", account)
    assert exc_info.value.error_code == "INVALID_CREDENTIALS"
    assert await db.linkedAccounts.count_documents({}) == 0


@pytest.mark.asyncio
async def test_create_github_account_encrypts_apikey(monkeypatch):
    """建立 GitHub 帳號時，apiKey 存進資料庫前要加密；但向 GitHub 驗證 token 時用的必須是明文。"""
    async def mock_fetch_github_userinfo(token):
        assert token == "ghp_real_token"  # 呼叫 GitHub 驗證時必須拿到明文
        return {"username": "octocat", "avatar_url": "https://avatar"}

    monkeypatch.setattr(github_platform, "fetch_github_userinfo", mock_fetch_github_userinfo)

    account = LinkedAccountCreate(platform="github", status="", username="", apiKey="ghp_real_token")
    await create_linked_account("uid123", account)

    stored = await db.linkedAccounts.find_one({"_id": "uid123_github"})
    assert stored["apiKey"] != "ghp_real_token"
    assert decrypt_secret(stored["apiKey"]) == "ghp_real_token"


@pytest.mark.asyncio
async def test_get_linked_accounts_never_returns_plaintext_or_ciphertext():
    """查詢綁定帳號時，回傳的密碼既不是明文、也不是原樣的密文，只保留最後 4 碼讓前端辨識。"""
    real_password = "super-secret-pw"
    encrypted = encrypt_secret(real_password)
    await db.linkedAccounts.insert_one(
        {"_id": "uid123_moodle", "clerk_id": "uid123", "platform": "moodle", "username": "stu123", "password": encrypted}
    )

    result = await get_linked_accounts_by_clerk_id("uid123")
    returned_password = result[0]["password"]

    assert returned_password != real_password          # 不是明文
    assert returned_password != encrypted               # 也不是密文原樣回傳
    assert returned_password.endswith(real_password[-4:])  # 但仍保留可辨識的後四碼給前端顯示


@pytest.mark.asyncio
async def test_update_jira_apikey_without_domain_still_encrypted():
    """只更新 Jira 的 apiKey、沒帶 domain 時也要加密（這個情境過去漏加密過）。"""
    # 現有資料也沒有 domain，所以不會呼叫 Jira 驗證
    await db.linkedAccounts.insert_one({"_id": "uid123_jira"})

    result = await update_linked_account_by_clerk_id("uid123", "jira", {"apiKey": "new-jira-token"})

    assert result is True
    assert decrypt_secret((await db.linkedAccounts.find_one({"_id": "uid123_jira"}))["apiKey"]) == "new-jira-token"
