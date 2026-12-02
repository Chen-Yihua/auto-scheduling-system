from pydantic import BaseModel
from typing import Optional
from datetime import datetime

# 只放平台來的欄位（ADR 0006）；使用者設定的排程欄位由 /schedule/tasks 提供
class MoodleAssignment(BaseModel):
    id: str  # 作業網址
    course_name: str
    platform_title: str
    platform_url: str
    platform_due_date: Optional[datetime] = None
