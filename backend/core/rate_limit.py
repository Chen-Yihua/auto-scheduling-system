import hashlib
import logging
import math
import os
import time

from fastapi import Request
from fastapi.responses import JSONResponse
from limits import RateLimitItem, parse
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address

from core.errors import RateLimitedError
from core.exception_handlers import error_response

logger = logging.getLogger(__name__)


def rate_limit_key(request: Request) -> str:
    """
    1. Clerk 登入過（get_current_clerk_user 存了使用者 id）：依使用者 id。不用 token：Clerk 的 token 約每 60 秒換一次，換了就重新計算。
    2. 有 Authorization header（定時同步的密鑰）：依 header 的雜湊，避免明文存進 Redis。
    3. 其他（例如 webhook）：依來源 IP。
    """
    user_id = getattr(request.state, "clerk_user_id", None)
    if user_id:
        return f"user:{user_id}"
    auth_header = request.headers.get("Authorization")
    if auth_header:
        return "user:" + hashlib.sha256(auth_header.encode()).hexdigest()
    return "ip:" + get_remote_address(request)


REDIS_URL = os.getenv("REDIS_URL")
_storage_uri = REDIS_URL or "memory://"
if not REDIS_URL:
    logger.warning(
        "REDIS_URL 未設定，rate limit 改用記憶體儲存"
        "（多個 Cloud Run instance 各自算配額，不是全域共用，僅供本機開發/尚未接 Redis 時使用）"
    )

# 測試環境關閉，避免測試短時間內重複呼叫而被限流
_enabled = os.getenv("DISABLE_RATE_LIMIT", "false").lower() != "true"

limiter = Limiter(key_func=rate_limit_key, storage_uri=_storage_uri, enabled=_enabled)


RATE_LIMITED_DETAIL = "請求太頻繁，請稍後再試"


def _retry_after_seconds(item: RateLimitItem, *identifiers: str) -> int:
    """距離這組計數重新開始的秒數，無條件進位、至少 1。"""
    reset_time = limiter.limiter.get_window_stats(item, *identifiers).reset_time
    return max(1, math.ceil(reset_time - time.time()))


async def rate_limit_exceeded_handler(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    """回 JSON 和 error_code，讓前端能辨識是被限流；Retry-After 讓前端告訴使用者要等多久。"""
    headers = None
    # slowapi 丟出例外前把超過的限流與它的 key 存在 request.state.view_rate_limit
    exceeded = getattr(request.state, "view_rate_limit", None)
    if exceeded:
        item, identifiers = exceeded
        headers = {"Retry-After": str(_retry_after_seconds(item, *identifiers))}
    return error_response(request, RATE_LIMITED_DETAIL, "RATE_LIMITED", headers=headers)


def consume_hourly_quota(scope: str, key: str, amount: int) -> None:
    """
    計算一次「每小時 amount 次」的額度，超過時丟 RateLimitedError。
    用在只有部分請求才算次數的情況，endpoint 的 decorator 做不到；和 endpoint 的限流共用同一個儲存位置，
    所以 REDIS_URL 有設定時，多個 instance 也一起算。
    """
    if not limiter.enabled:
        return
    item = parse(f"{amount}/hour")
    if not limiter.limiter.hit(item, key, scope):
        raise RateLimitedError(RATE_LIMITED_DETAIL, headers={"Retry-After": str(_retry_after_seconds(item, key, scope))})
