"""
用 Clerk 的 JWKS 驗證 Authorization header 的 JWT。

失敗分兩步（ADR 0002）：向 Clerk 取得 signing keys 失敗是外部服務的問題（502／504），
token 本身無效是 401；兩步以外的例外是程式的 bug，照未處理的例外回 500。
"""
import http.client
import logging
import os
import time
from urllib.error import URLError

import jwt
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from fastapi import Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.encoders import jsonable_encoder
from fastapi.security.utils import get_authorization_scheme_param
from fastapi_clerk_auth import ClerkConfig, ClerkHTTPBearer, HTTPAuthorizationCredentials
from starlette.status import HTTP_403_FORBIDDEN

from core.errors import AppError, ExternalServiceError

logger = logging.getLogger(__name__)

CLERK_JWKS_URL = os.getenv("CLERK_JWKS_URL")
CLERK_ISSUER = os.getenv("CLERK_ISSUER")

if not CLERK_JWKS_URL or not CLERK_ISSUER:
    raise RuntimeError("Missing environment variable")

JWKS_UNAVAILABLE_DETAIL = "暫時無法驗證登入狀態，請稍後再試"

# 實測 PyJWT 2.14.0 取得 JWKS 時會丟的例外：PyJWKClientConnectionError（連不上、HTTP 錯誤、逾時）、
# 讀回應時原樣丟出的 http.client.HTTPException 與 OSError、回應不是 JSON 的 ValueError、
# JWKS 結構錯誤的 PyJWKSetError 與 PyJWKClientError。
# AttributeError、TypeError：keys 裡有元素不是 object、或 key 欄位型別錯誤時 PyJWK 會丟；只在取得 keys 這一個呼叫內接
_JWKS_FETCH_ERRORS = (
    jwt.PyJWKClientError,
    jwt.PyJWKSetError,
    http.client.HTTPException,
    OSError,
    ValueError,
    AttributeError,
    TypeError,
)


def _caused_by_timeout(exc: BaseException) -> bool:
    """連線逾時是 URLError(reason=TimeoutError)，讀回應逾時是 PyJWKClientConnectionError → TimeoutError。"""
    seen = set()
    pending: list[BaseException] = [exc]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, TimeoutError):
            return True
        if isinstance(current, URLError) and isinstance(current.reason, BaseException):
            pending.append(current.reason)
        pending.extend(e for e in (current.__cause__, current.__context__) if e is not None)
    return False


LAST_GOOD_KEYS_MAX_AGE = 24 * 60 * 60  # 秒
FETCH_BACKOFF = 30  # 秒


class ClerkJWTBearer(ClerkHTTPBearer):
    """
    覆寫 ClerkHTTPBearer 的解碼：原本用 except Exception 吞掉所有例外，分不出 Clerk 故障和 token 無效。

    Clerk 故障時沿用最後一次取得的 signing keys（24 小時內），抓取失敗後 30 秒內不再向 Clerk 抓。
    解碼在 thread pool 執行：PyJWKClient 用同步的 urllib 抓 JWKS，直接在 event loop 上跑會卡住整個後端。

    依賴 fastapi-clerk-auth 0.0.9 的 __call__、_decode_token，以及 PyJWT 2.14.0 PyJWKClient 的 _client_lock、
    _last_successful_fetch、jwk_set_cache.get()、_get_signing_keys_from_jwk_set（requirements.txt 鎖定版本）；升級時要重新確認例外形式與這些私有成員。
    回 None 時 ClerkHTTPBearer 丟 403，由 core/exception_handlers.py 補成 UNAUTHENTICATED（401）。
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._last_good_keys: list[jwt.PyJWK] | None = None
        self._last_good_at: float | None = None
        self._last_failure_at: float | None = None

    async def __call__(self, request: Request) -> HTTPAuthorizationCredentials | None:
        authorization = request.headers.get("Authorization")
        scheme, credentials = get_authorization_scheme_param(authorization)
        if not (authorization and scheme and credentials) or scheme.lower() != "bearer":
            if self.auto_error:
                raise HTTPException(status_code=HTTP_403_FORBIDDEN, detail="Forbidden")
            return None

        decoded_token = await run_in_threadpool(self._decode_token, credentials)

        if not decoded_token and self.auto_error:
            raise HTTPException(status_code=HTTP_403_FORBIDDEN, detail="Forbidden")
        response = HTTPAuthorizationCredentials(scheme=scheme, credentials=credentials, decoded=decoded_token)
        if self.add_state:
            request.state.clerk_auth = response
        return response

    def _in_backoff(self) -> bool:
        return self._last_failure_at is not None and time.monotonic() - self._last_failure_at < FETCH_BACKOFF

    def _usable_last_good_keys(self) -> list[jwt.PyJWK] | None:
        if self._last_good_keys is None or self._last_good_at is None:
            return None
        if time.monotonic() - self._last_good_at >= LAST_GOOD_KEYS_MAX_AGE:
            return None
        return self._last_good_keys

    def _cached_signing_keys(self) -> list[jwt.PyJWK] | None:
        """JWKS 快取沒過期、而且解析得出 signing keys 時回傳；否則回 None，不會向 Clerk 抓。"""
        cache = self.jwks_client.jwk_set_cache
        data = cache.get() if cache is not None else None
        if not isinstance(data, dict):
            return None
        # 不呼叫 get_signing_keys()：它會再讀一次快取，剛好過期時會自己向 Clerk 抓，繞過 _fetch_signing_keys 的 log 與退避
        try:
            return self.jwks_client._get_signing_keys_from_jwk_set(jwt.PyJWKSet.from_dict(data))
        except _JWKS_FETCH_ERRORS:
            return None

    def _fetch_signing_keys(self) -> list[jwt.PyJWK]:
        try:
            keys = self.jwks_client.get_signing_keys(refresh=True)
        except _JWKS_FETCH_ERRORS as e:
            self._last_failure_at = time.monotonic()
            error_code = "UPSTREAM_TIMEOUT" if _caused_by_timeout(e) else "UPSTREAM_ERROR"
            logger.error("取得 Clerk JWKS 失敗 error_code=%s", error_code, exc_info=True)
            raise ExternalServiceError(JWKS_UNAVAILABLE_DETAIL, error_code=error_code) from e
        self._last_failure_at = None
        self._last_good_keys = keys
        self._last_good_at = time.monotonic()
        return keys

    @staticmethod
    def _backoff_error() -> ExternalServiceError:
        return ExternalServiceError(JWKS_UNAVAILABLE_DETAIL, error_code="UPSTREAM_ERROR")

    def _find_signing_key(self, kid) -> jwt.PyJWK | None:
        client = self.jwks_client
        with client._client_lock:
            cached = self._cached_signing_keys()
            if cached is None:
                return self._find_without_cache(kid)
            signing_key = client.match_kid(cached, kid)
            if signing_key is not None:
                return signing_key
            # 保留 cooldown：否則帶任意 kid 的請求每次都會向 Clerk 同步抓一次 JWKS
            cooling_down = (
                client._last_successful_fetch is not None
                and time.monotonic() - client._last_successful_fetch < client.cooldown_duration
            )
            if cooling_down:
                return None
            if self._in_backoff():
                raise self._backoff_error()
            return client.match_kid(self._fetch_signing_keys(), kid)

    def _find_without_cache(self, kid) -> jwt.PyJWK | None:
        client = self.jwks_client
        if self._in_backoff():
            last_good = self._usable_last_good_keys()
            signing_key = client.match_kid(last_good, kid) if last_good is not None else None
            if signing_key is None:
                raise self._backoff_error()
            return signing_key
        try:
            return client.match_kid(self._fetch_signing_keys(), kid)
        except ExternalServiceError:
            last_good = self._usable_last_good_keys()
            signing_key = client.match_kid(last_good, kid) if last_good is not None else None
            if signing_key is None:
                raise
            return signing_key

    def _decode_token(self, token: str) -> dict | None:
        # 先解析 header 再抓 keys：Clerk 故障時，格式錯誤的 token 仍是 401
        try:
            header = jwt.get_unverified_header(token)
        except jwt.InvalidTokenError:
            return None

        signing_key = self._find_signing_key(header.get("kid"))
        if signing_key is None:
            return None

        # 不改成接 TypeError：同一個 TypeError 也可能是程式的 bug，應該回 500
        if not isinstance(signing_key.key, RSAPublicKey):
            logger.warning("JWKS 的 key 不是 RSA，拒絕 kid=%s key_type=%s", signing_key.key_id, signing_key.key_type)
            return None

        try:
            decoded_token = jwt.decode(
                token,
                key=signing_key.key,
                audience=self.audience,
                issuer=self.issuer,
                algorithms=["RS256"],
                options={
                    "verify_exp": self.config.verify_exp,
                    "verify_aud": self.config.verify_aud,
                    "verify_iss": self.config.verify_iss,
                    "verify_iat": self.config.verify_iat,
                },
                leeway=self.config.leeway,
            )
        except jwt.PyJWTError:
            return None
        return dict(jsonable_encoder(decoded_token))


clerk_config = ClerkConfig(
    jwks_url=CLERK_JWKS_URL,
    issuer=CLERK_ISSUER,
    verify_iss=True,
    jwks_client_timeout=5,  # 秒；Clerk 的 JWKS 是靜態 JSON，正常不到 1 秒
    leeway=10,  # 容許的時鐘誤差（秒）
)

clerk_auth = ClerkJWTBearer(config=clerk_config, auto_error=True)


async def get_current_clerk_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials = Depends(clerk_auth),
):
    """回傳解碼後的 JWT payload，"sub" 是 Clerk 使用者 id；同時存進 request.state，限流依它計算次數。"""
    if not credentials or not credentials.decoded :
        raise AppError(
            "Invalid authentication credentials",
            error_code="UNAUTHENTICATED",
            headers={"WWW-Authenticate": "Bearer"},
        )
    request.state.clerk_user_id = credentials.decoded.get("sub")
    return credentials.decoded
