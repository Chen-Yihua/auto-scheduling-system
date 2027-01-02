"""向 Google 換新 access_token。"""
import logging
import os
from typing import cast

import httpx
from core.errors import AppError, ConfigurationError, ExternalServiceError, ReauthRequiredError
from core.upstream_errors import request_error_code
from pymongo.errors import PyMongoError

from core.credential_crypto import SecretDecryptError
from core.credential_crypto import decrypt_secret
from crud.google_tokens import (
    delete_google_calendar_token,
    get_google_calendar_token,
    get_google_token_doc,
    update_google_calendar_token,
)
from services.google import api_urls
from services.google.calendar_client import GOOGLE_HTTP_TIMEOUT
from services.google.api_errors import google_detail, is_rate_limited, rate_limit_headers

logger = logging.getLogger(__name__)

GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET")
GOOGLE_REAUTH_DETAIL = "Google 授權已失效，請重新連接 Google Calendar"
UPSTREAM_DETAIL = google_detail("UPSTREAM_ERROR")


def google_oauth_error(res: httpx.Response) -> str | None:
    """取出 Google OAuth 錯誤回應裡的 error 欄位，例如 invalid_grant。"""
    try:
        body = res.json()
    except ValueError:
        return None
    return body.get("error") if isinstance(body, dict) else None


def google_token_payload(res: httpx.Response) -> dict:
    """驗證成功 HTTP 回應是可用的 OAuth token JSON object。"""
    try:
        body = res.json()
    except ValueError:
        raise ExternalServiceError(UPSTREAM_DETAIL)
    if not isinstance(body, dict) or not isinstance(body.get("access_token"), str) or not body["access_token"]:
        raise ExternalServiceError(UPSTREAM_DETAIL)
    return body


async def _current_access_token(clerk_id: str) -> str:
    """換新期間 token 已被換掉：改用資料庫現在的 access_token，沒有或解不開就請重新連接。"""
    logger.info("Google Calendar token 在換新期間已被換掉，改用資料庫現在的 token clerk_id=%s", clerk_id)
    try:
        token = await get_google_calendar_token(clerk_id)
    except SecretDecryptError:
        logger.warning("Google access token 解密失敗 clerk_id=%s", clerk_id)
        raise ReauthRequiredError(GOOGLE_REAUTH_DETAIL)
    if not token:
        raise ReauthRequiredError(GOOGLE_REAUTH_DETAIL)
    return token


async def refresh_google_calendar_token(clerk_id: str) -> str:
    """用 refresh_token 向 Google 換新的 access_token，寫回 DB 後回傳。

    換新途中使用者重新連接或另一個請求已換新時，不刪也不寫，回傳資料庫現在的 access_token。
    """
    doc = await get_google_token_doc(clerk_id)
    stored_refresh_token = doc.get("refresh_token") if doc else None
    try:
        refresh_token = decrypt_secret(stored_refresh_token) if stored_refresh_token else None
    except SecretDecryptError:
        # 不刪 token：正式和開發環境共用 DB，可能是另一個環境用它自己的金鑰加密的
        logger.warning("Google refresh token 解密失敗 clerk_id=%s", clerk_id)
        raise ReauthRequiredError(GOOGLE_REAUTH_DETAIL)
    if not refresh_token:
        raise ReauthRequiredError("沒有可用的 Refresh Token，請重新授權")
    stored_refresh_token = cast(str, stored_refresh_token)

    payload = {
        "client_id": GOOGLE_CLIENT_ID,
        "client_secret": GOOGLE_CLIENT_SECRET,
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
    }
    try:
        async with httpx.AsyncClient(timeout=GOOGLE_HTTP_TIMEOUT) as client:
            res = await client.post(api_urls.token_url(), data=payload)
            logger.debug("Google token refresh response status=%s", res.status_code)
            if res.status_code != 200:
                logger.warning("Google token refresh failed: %s", res.text)
            res.raise_for_status()
            token_data = google_token_payload(res)
    except httpx.RequestError as e:
        logger.error("連線 Google Token Endpoint 失敗: %s", e)
        code = request_error_code(e)
        raise ExternalServiceError(google_detail(code), error_code=code)
    except httpx.HTTPStatusError as e:
        error_code = google_oauth_error(e.response)
        if error_code == "invalid_grant":
            # refresh_token 已失效，清掉讓使用者重新連接
            logger.warning("Google refresh token 已失效: %s", e.response.text)
            try:
                deleted = await delete_google_calendar_token(clerk_id, stored_refresh_token)
            except PyMongoError:
                logger.exception("清除失效的 Google Calendar token 失敗")
                raise ReauthRequiredError(GOOGLE_REAUTH_DETAIL)
            if not deleted:
                return await _current_access_token(clerk_id)
            raise ReauthRequiredError(GOOGLE_REAUTH_DETAIL)
        if error_code == "unauthorized_client":
            # refresh_token 是別的 OAuth client 發的；不刪，共用 DB 的另一個環境可能還能用
            logger.warning("Google refresh token 不屬於這個 OAuth client: %s", e.response.text)
            raise ReauthRequiredError(GOOGLE_REAUTH_DETAIL)
        if error_code == "invalid_client":
            # 伺服器的 client 設定錯誤，使用者的 token 沒壞，不能刪
            logger.error("Google 拒絕 OAuth client 設定: %s", e.response.text)
            raise ConfigurationError("伺服器設定錯誤，請聯絡管理員")
        # 429、5xx 等暫時性錯誤，token 可能還有效，不能刪
        if is_rate_limited(e.response):
            raise AppError(google_detail("RATE_LIMITED"), error_code="RATE_LIMITED", headers=rate_limit_headers(e.response))
        raise ExternalServiceError(UPSTREAM_DETAIL)

    # Google 不一定會回新的 refresh_token
    access_token = cast(str, token_data["access_token"])
    written = await update_google_calendar_token(
        clerk_id, stored_refresh_token, access_token, token_data.get("refresh_token")
    )
    if not written:
        return await _current_access_token(clerk_id)
    logger.info("Refreshed Google Calendar token for clerk_id=%s", clerk_id)
    return access_token
