"""外部平台抓資料失敗時丟的例外、重試規則與失敗原因的分類。平台 adapter 丟這裡的例外；同步流程在 platforms/linked_account_sync.py。"""
import asyncio
import logging
from typing import Awaitable, Callable, Optional

import httpx

from core.upstream_errors import request_error_code

logger = logging.getLogger(__name__)


# 測試換掉這個函式就不用真的等；直接換 asyncio.sleep 會換到所有模組共用的那一個，MongoDB 驅動程式也會跟著卡住
async def _sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


class NonRetryableError(Exception):
    """
    馬上重試也沒用的失敗（憑證被拒、限流、5xx 以外的錯誤回應），不重試直接退回舊資料；沒有舊資料時 router 依 error_code 回錯誤。

    重試和原因分開判斷：error_code 是原因（ADR 0002），只有 REAUTH_REQUIRED 算憑證失效
    （有舊資料時設 X-Auth-Error）。message 可能帶第三方回應原文，只記 log；detail 會回給前端。
    headers 是要轉送給呼叫者的 header（例如限流的 Retry-After）。
    """

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "REAUTH_REQUIRED",
        detail: str | None = None,
        headers: dict[str, str] | None = None,
    ):
        super().__init__(message)
        self.error_code = error_code
        self.detail = detail
        self.headers = headers or {}

    @property
    def auth_error(self) -> bool:
        return self.error_code == "REAUTH_REQUIRED"


class UpstreamError(Exception):
    """
    外部平台暫時性的失敗（5xx、Moodle 爬取失敗、要等的時間不長的限流），會重試；沒有舊資料時 router 依 error_code 回錯誤。
    message 只記 log。retry_after 是對方要求至少等幾秒才重送。
    """

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "UPSTREAM_ERROR",
        headers: dict[str, str] | None = None,
        retry_after: float | None = None,
    ):
        super().__init__(message)
        self.error_code = error_code
        self.headers = headers or {}
        self.retry_after = retry_after


class InvalidResponseError(Exception):
    """外部平台的回應無法解析（不是 JSON、少欄位），不重試；沒有舊資料時 router 回 UPSTREAM_ERROR。"""


async def fetch_with_retry(
    user_id: str,
    fetch_fn: Callable[[], Awaitable[list[dict]]],
    max_attempts: int = 2,
    retry_delay_seconds: float = 1.0,
) -> list[dict]:
    """
    即時抓資料，暫時性的失敗以指數退避重試：UpstreamError，以及連不上、逾時（httpx 的 TransportError）。
    UpstreamError 帶 retry_after 時，至少等那麼久。
    其他例外（NonRetryableError、回應無法解析、程式本身的錯誤）重試也一樣，直接往外拋；
    最後仍失敗就把最後一次的例外往外拋，由呼叫端決定要不要退回舊資料。
    """
    last_exc: Optional[Exception] = None

    for attempt in range(max_attempts):
        try:
            return await fetch_fn()
        except Exception as exc:
            last_exc = exc
            if not isinstance(exc, (UpstreamError, httpx.TransportError)):
                logger.info("Non-retryable error for user_id=%s, skipping retry: %r", user_id, exc)
                break

            # 最後一次失敗不用再等
            if attempt < max_attempts - 1:
                delay = retry_delay_seconds * (2 ** attempt)
                if isinstance(exc, UpstreamError) and exc.retry_after is not None:
                    delay = max(delay, exc.retry_after)
                logger.warning(
                    "Live fetch failed for user_id=%s (attempt %d/%d), retrying in %.1fs",
                    user_id, attempt + 1, max_attempts, delay,
                    exc_info=True,
                )
                await _sleep(delay)

    assert last_exc is not None  # 沒有成功回傳代表至少失敗過一次
    logger.warning("Live fetch failed for user_id=%s after %d attempt(s)", user_id, max_attempts, exc_info=last_exc)
    raise last_exc


def fetch_error_code(exc: Exception) -> str:
    """抓取失敗的原因（ADR 0002 的 error_code），記成同步結果，也決定沒有舊資料時回哪種錯誤。"""
    if isinstance(exc, (NonRetryableError, UpstreamError)):
        return exc.error_code
    if isinstance(exc, httpx.RequestError):
        return request_error_code(exc)
    if isinstance(exc, (httpx.HTTPError, InvalidResponseError)):
        return "UPSTREAM_ERROR"
    return "INTERNAL_ERROR"
