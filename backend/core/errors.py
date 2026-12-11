"""
API 錯誤的規則：所有層（routers、crud、services、platforms）丟的例外，以及 error_code → 狀態碼的對照表。
例外由 core/exception_handlers.py 轉成錯誤回應；不用 HTTPException。

丟例外時只決定 error_code（照 ADR 0005 的對照表選原因），狀態碼由這裡的 STATUS_BY_ERROR_CODE 決定；
原因和類別預設不同時在建構時另外指定 error_code。
"""
from collections.abc import Mapping

import httpx

# 程式裡唯一決定錯誤狀態碼的地方。內容和 ADR 0005（docs/decisions/0005-merge-api-error-codes.md）的「對照表」相同；
# 新增錯誤原因時兩邊一起改
STATUS_BY_ERROR_CODE: dict[str, int] = {
    "INVALID_REQUEST": 400,
    "INVALID_CREDENTIALS": 400,
    "UNAUTHENTICATED": 401,
    "NOT_FOUND": 404,
    "METHOD_NOT_ALLOWED": 405,
    "NOT_LINKED": 409,
    "REAUTH_REQUIRED": 409,
    "ALREADY_EXISTS": 409,
    "SUGGESTION_EXPIRED": 409,
    "IDEMPOTENCY_KEY_REUSED": 409,
    "REQUEST_IN_PROGRESS": 409,
    "VALIDATION_ERROR": 422,
    "RATE_LIMITED": 429,
    "INTERNAL_ERROR": 500,
    "UPSTREAM_ERROR": 502,
    "SERVICE_UNAVAILABLE": 503,
    "UPSTREAM_TIMEOUT": 504,
}


def status_for_error_code(error_code: str) -> int | None:
    """查不到時回 None，由 core/exception_handlers.py 改回固定的 500。"""
    return STATUS_BY_ERROR_CODE.get(error_code)


class AppError(Exception):
    default_error_code = "INTERNAL_ERROR"

    def __init__(self, detail: str, *, error_code: str | None = None, headers: Mapping[str, str] | None = None):
        super().__init__(detail)
        # 只能是固定的文字或使用者自己送出、非機密的值：會原樣回給前端
        self.detail = detail
        self.error_code = error_code or self.default_error_code
        self.headers = dict(headers) if headers else None


class InvalidRequestError(AppError):
    """請求的內容不合法，或前置條件還沒完成（例如還沒連接帳號）。"""
    default_error_code = "INVALID_REQUEST"


class ReauthRequiredError(AppError):
    """使用者綁定的第三方憑證失效，需要重新連結。"""
    default_error_code = "REAUTH_REQUIRED"


class NotFoundError(AppError):
    """要操作的資料不存在，或不屬於目前的使用者。"""
    default_error_code = "NOT_FOUND"


class ConflictError(AppError):
    """和現有的資料衝突，例如重複建立。"""
    default_error_code = "ALREADY_EXISTS"


class ConfigurationError(AppError):
    """伺服器設定錯誤，例如第三方服務的 client 設定不正確。"""
    default_error_code = "INTERNAL_ERROR"


class RateLimitedError(AppError):
    """本系統自己的限流超過上限；Retry-After 是距離可以再呼叫的秒數。"""
    default_error_code = "RATE_LIMITED"


class ExternalServiceError(AppError):
    """外部服務故障或連不上。"""
    default_error_code = "UPSTREAM_ERROR"


def retry_after_header(upstream_headers: Mapping[str, str]) -> dict[str, str]:
    """
    外部回應的 Retry-After 是非負整數秒數時原樣轉送；日期格式或其他值不帶。
    不從 x-ratelimit-reset 等 header 換算：要依賴伺服器時鐘，換算錯了反而誤導呼叫者。
    upstream_headers 要能不分大小寫查詢（例如 httpx.Headers）。
    """
    value = (upstream_headers.get("retry-after") or "").strip()
    return {"Retry-After": value} if value.isascii() and value.isdigit() else {}


def upstream_error_code(status: int, *, rate_limited: bool, credentials_rejected: bool, stored_credentials: bool) -> str:
    """
    外部服務錯誤回應對外的 error_code，GitHub、Jira、Moodle、Google 共用。
    各平台只判斷「是不是限流」「是不是憑證被拒」（判斷方式各平台不同），其他依狀態碼。
    stored_credentials：用已存的憑證抓資料時被拒要重新連結；連結時驗證被拒，使用者直接修正表單。
    """
    if rate_limited:
        return "RATE_LIMITED"
    if credentials_rejected:
        return "REAUTH_REQUIRED" if stored_credentials else "INVALID_CREDENTIALS"
    if status == 400:
        # 我們送錯了請求
        return "INTERNAL_ERROR"
    return "UPSTREAM_ERROR"


def request_error_code(exc: httpx.RequestError) -> str:
    """連不上或逾時的 error_code。"""
    return "UPSTREAM_TIMEOUT" if isinstance(exc, httpx.TimeoutException) else "UPSTREAM_ERROR"


def upstream_detail(label: str, error_code: str) -> str:
    """外部服務失敗時給使用者看的說明；憑證被拒的說明各平台不同，由呼叫端給。"""
    if error_code == "RATE_LIMITED":
        return f"{label} 請求太頻繁，請稍後再試"
    if error_code == "UPSTREAM_TIMEOUT":
        return f"{label} 回應逾時，請稍後再試"
    if error_code == "INTERNAL_ERROR":
        return f"伺服器處理 {label} 請求時發生錯誤，請稍後再試"
    return f"{label} 暫時無法處理請求，請稍後再試"
