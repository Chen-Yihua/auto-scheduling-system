from pydantic import BaseModel, field_validator
from typing import Optional
from datetime import datetime
from core.datetimes import to_utc_datetime

# 不放排程欄位：同步成功時回的是剛抓的資料，沒有這些欄位；排程欄位由 /schedule/tasks 提供
class JiraIssue(BaseModel):
    id: str
    key: str
    title: str
    status: str
    # 判斷完成要用 status_category（new/indeterminate/done），status 是各專案自訂的字串
    status_category: str = ""
    updated_at: Optional[datetime] = None
    resolved_at: Optional[datetime] = None
    assignee: str
    avatar: str
    type: str
    iconUrl: str

    # 資料庫裡還沒重新同步的舊資料：時間是 +0800 字串，缺值是空字串
    @field_validator("updated_at", "resolved_at", mode="before")
    @classmethod
    def _accept_old_string_times(cls, value):
        return to_utc_datetime(value)
