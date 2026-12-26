"""同一個使用者的排程鎖：產生建議、確認排程，以及會讓階段改回未排程的操作共用。"""
import logging
import secrets
from contextlib import asynccontextmanager

from core.cache import cache_delete_if_equals, cache_set_if_absent
from core.errors import ConflictError

logger = logging.getLogger(__name__)

# 和 Cloud Run 的請求時間上限相同：正常的請求在鎖過期前就結束；程式沒走到釋放時，過期後別的請求可以再拿
SCHEDULE_LOCK_TTL_SECONDS = 300


@asynccontextmanager
async def schedule_lock(user_id: str):
    """同一個使用者的產生建議與確認同一時間只有一個在進行；拿不到鎖回 409 REQUEST_IN_PROGRESS。"""
    key = f"schedule_lock:{user_id}"
    token = secrets.token_hex(16)
    if not await cache_set_if_absent(key, token, SCHEDULE_LOCK_TTL_SECONDS):
        raise ConflictError("排程正在產生或寫入中，請稍後再試", error_code="REQUEST_IN_PROGRESS")
    try:
        yield
    finally:
        # 只刪自己的鎖：鎖過期後可能已被別的請求拿走
        # 釋放失敗不往外丟：否則會蓋掉原本的回應或例外；鎖過期後會自己消失
        try:
            await cache_delete_if_equals(key, token)
        except Exception:
            logger.exception("釋放排程的鎖失敗 user_id=%s", user_id)
