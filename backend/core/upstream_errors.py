"""
外部服務（GitHub、Jira、Moodle、Google）的錯誤要對應到哪個 error_code、給使用者看什麼說明，各服務共用這裡的規則。
每個服務的錯誤回應怎麼看出「限流」「憑證被拒」由各自的檔案判斷（platforms/platform_api_errors.py、services/google/api_errors.py、platforms/moodle.py）。
"""
from collections.abc import Mapping

import httpx

# 限流時最多等這麼久再重送；要等更久就不重送，回 429 讓使用者稍後再試，不讓使用者一直等
MAX_RATE_LIMIT_WAIT_SECONDS = 10


def retry_after_seconds(upstream_headers: Mapping[str, str]) -> int | None:
    """
    外部回應的 Retry-After 是非負整數秒數時回傳秒數；沒有、日期格式或其他值回 None。
    不從 x-ratelimit-reset 等 header 換算：要依賴伺服器時鐘，換算錯了反而誤導呼叫者。
    upstream_headers 要能不分大小寫查詢（例如 httpx.Headers）。
    """
    value = (upstream_headers.get("retry-after") or "").strip()
    return int(value) if value.isascii() and value.isdigit() else None


def retry_after_header(upstream_headers: Mapping[str, str]) -> dict[str, str]:
    """外部回應的 Retry-After 是非負整數秒數時原樣轉送給呼叫者；其他值不帶。"""
    seconds = retry_after_seconds(upstream_headers)
    return {} if seconds is None else {"Retry-After": str(seconds)}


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
