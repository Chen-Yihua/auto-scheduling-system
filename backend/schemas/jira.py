from pydantic import BaseModel
from typing import Literal, Optional
from datetime import datetime

# 只放平台來的欄位（ADR 0006）；使用者設定的排程欄位由 /schedule/tasks 提供
class JiraIssue(BaseModel):
    id: str
    key: str
    platform_title: str
    platform_status: str
    # 判斷完成要用 status_category（new/indeterminate/done），platform_status 是各專案自訂的字串
    status_category: str = ""
    platform_completed_at: Optional[datetime] = None
    platform_priority: Optional[Literal["High", "Medium", "Low"]] = None
    platform_due_date: Optional[datetime] = None
    assignee: str
    avatar: str
    type: str
    iconUrl: str
