from pydantic import BaseModel
from typing import Optional, List
from datetime import datetime

class GitHubAuthor(BaseModel):
    username: Optional[str]
    avatar: Optional[str]

# 不放排程欄位：同步成功時回的是剛抓的資料，沒有這些欄位；排程欄位由 /schedule/tasks 提供
class GitHubIssue(BaseModel):
    id: int  # 全域唯一
    number: int  # repo 內的編號，顯示用
    title: str
    status: str
    created_at: datetime
    updated_at: Optional[datetime]
    closed_at: Optional[datetime] = None
    url: str
    isPR: bool
    author: Optional[GitHubAuthor]
    labels: Optional[List[str]]
    comments: Optional[int]
