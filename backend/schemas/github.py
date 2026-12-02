from pydantic import BaseModel
from typing import Optional, List
from datetime import datetime

class GitHubAuthor(BaseModel):
    username: Optional[str]
    avatar: Optional[str]

# 只放平台來的欄位（ADR 0006）；使用者設定的排程欄位由 /schedule/tasks 提供
class GitHubIssue(BaseModel):
    id: int  # 全域唯一
    number: int  # repo 內的編號，顯示用
    platform_title: str
    platform_status: str
    platform_completed_at: Optional[datetime] = None
    platform_url: str
    isPR: bool
    author: Optional[GitHubAuthor]
    labels: Optional[List[str]]
    comments: Optional[int]
