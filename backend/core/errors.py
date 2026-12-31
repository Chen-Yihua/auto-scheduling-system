"""
API 錯誤的規則：所有層（routers、crud、services、platforms）丟的例外，以及 error_code → 狀態碼的對照表。
外部服務的錯誤回應要對應到哪個 error_code，見 core/upstream_errors.py。
例外由 core/exception_handlers.py 轉成錯誤回應；不用 HTTPException。

丟例外時只決定 error_code（照 ADR 0005 的對照表選原因），狀態碼由這裡的 STATUS_BY_ERROR_CODE 決定；
原因和類別預設不同時在建構時另外指定 error_code。
"""
from collections.abc import Mapping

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
    "SUGGESTION_OUTDATED": 409,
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


EVENT_ID_CHANGED_DETAIL = "任務的 Google 日曆事件已經變更，請重新整理後再試"


class EventIdChangedError(ConflictError):
    """寫入前發現任務的 Google 日曆事件編號被換掉了：什麼都不寫入，使用者重新整理後再試。"""

    def __init__(self):
        super().__init__(EVENT_ID_CHANGED_DETAIL, error_code="REQUEST_IN_PROGRESS")


class ConfigurationError(AppError):
    """伺服器設定錯誤，例如第三方服務的 client 設定不正確。"""
    default_error_code = "INTERNAL_ERROR"


class RateLimitedError(AppError):
    """本系統自己的限流超過上限；Retry-After 是距離可以再呼叫的秒數。"""
    default_error_code = "RATE_LIMITED"


class ExternalServiceError(AppError):
    """外部服務故障或連不上。"""
    default_error_code = "UPSTREAM_ERROR"
