from datetime import datetime
from typing import Literal

from pydantic import BaseModel

NoticeKind = Literal[
    "released",
    "stages_released",
    "due_changed_released",
    "due_changed_failed",
    "platform_done_removed",
    "platform_done_failed",
    "platform_deleted_failed",
]


class NotificationOut(BaseModel):
    item_id: str
    title: str
    kind: NoticeKind
    with_released_stages: bool
    created_at: datetime
