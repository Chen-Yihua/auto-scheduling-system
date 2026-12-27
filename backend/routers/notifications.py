"""頁首鈴鐺的通知：讀取與關閉。通知存在項目文件的 notice 欄位，見 docs/specs/issue-242-sync-bell.md。"""
from datetime import datetime

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel

from core.user_login import get_current_clerk_user
from crud.schedulable_items import dismiss_notice, list_notices
from schemas.notification import NotificationOut

router = APIRouter(prefix="/notifications", tags=["notifications"])


class NotificationDismiss(BaseModel):
    item_id: str
    created_at: datetime


@router.get("", response_model=list[NotificationOut])
async def get_notifications(clerk_user: dict = Depends(get_current_clerk_user)):
    """使用者所有項目上的通知，新的在前面；沒有時回空陣列。"""
    return await list_notices(clerk_user["sub"])


@router.post("/dismiss", status_code=204)
async def dismiss_notification(body: NotificationDismiss, clerk_user: dict = Depends(get_current_clerk_user)):
    """
    關閉一筆通知。item_id 放 body：Moodle 的 id 是網址，放不進路徑。
    項目不存在、不屬於自己、通知時間不同（已有新的通知）都回 204、什麼都不改，不透露項目是否存在。
    """
    await dismiss_notice(clerk_user["sub"], body.item_id, body.created_at)
    return Response(status_code=204)
