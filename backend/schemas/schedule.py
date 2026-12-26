from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import re
from pydantic import BaseModel, Field, field_validator
from typing import Literal, Optional
from datetime import datetime
from schemas.manual_task import PriorityEnum


class ScheduledTask(BaseModel):
    task_id: str
    title: str
    priority: PriorityEnum
    start: datetime
    end: datetime
    # 局部重排的結果才有：adjusted 是時段被移動，added 是新加入；固定在原時段的是 None
    change: Optional[Literal["adjusted", "added"]] = None
    # change 是 adjusted 時，原建議的時段；其他時候是 None
    previous_start: Optional[datetime] = None
    previous_end: Optional[datetime] = None


class UnscheduledTask(BaseModel):
    task_id: str
    title: str
    priority: PriorityEnum
    reason: str


class RemovedTask(BaseModel):
    """局部重排時被拿掉的建議任務（已刪除、已完成或已排入）。"""
    task_id: str
    title: str


class DroppedTask(BaseModel):
    """局部重排時，原本在建議裡、這次放不下的任務。"""
    task_id: str
    title: str
    reason: str


class ScheduleSuggestion(BaseModel):
    suggestion_id: str
    scheduled: list[ScheduledTask]
    unscheduled: list[UnscheduledTask]
    # 以下三項只有帶 base_suggestion_id 要求調整後的建議時才有意義，其他情況是預設值
    removed: list[RemovedTask] = []
    dropped: list[DroppedTask] = []
    # 原建議已過期或已被取代，這份是整份重新產生的
    rebuilt: bool = False


class ScheduleConfirmInput(BaseModel):
    suggestion_id: str = Field(min_length=1, max_length=64)


class ConfirmedTask(BaseModel):
    task_id: str
    title: str
    calendar_event_id: str


class FailedConfirmation(BaseModel):
    task_id: str
    title: str
    reason: str
    # 寫入 Google 失敗時的原因（ADR 0002）；寫入前檢查不通過、前一個階段寫入失敗是 None
    error_code: Optional[str] = None


class ScheduleConfirmResult(BaseModel):
    confirmed: list[ConfirmedTask]
    failed: list[FailedConfirmation]


class SchedulableTaskOut(BaseModel):
    """手動任務和外部平台項目統一後的格式。id 是帶來源前綴的組合 id，例如 "github:42"。"""
    id: str
    source: str
    title: str
    # 只有手動任務有值
    description: Optional[str] = None
    status: str
    # 外部平台項目：使用者設定的值，沒設時用平台的值；手動任務只有使用者的值
    priority: Optional[PriorityEnum] = None
    # 外部平台項目才有；手動任務是 None
    platform_priority: Optional[PriorityEnum] = None
    duration: Optional[int] = None
    due_date: Optional[datetime] = None
    platform_due_date: Optional[datetime] = None
    sort_order: Optional[int] = None
    calendar_event_id: Optional[str] = None
    # 確認排程時存下的事件時段；使用者在 Google 上拖動事件不會更新
    scheduled_start: Optional[datetime] = None
    scheduled_end: Optional[datetime] = None
    url: Optional[str] = None
    # 階段任務：parent_id 是主任務的組合 id；stage_count 是主任務的子任務總數
    is_parent: bool = False
    parent_id: Optional[str] = None
    parent_title: Optional[str] = None
    stage: Optional[int] = None
    stage_count: Optional[int] = None


class LaterStage(BaseModel):
    """勾選重新排程時，會從 Google 日曆一起移除、重新排程的後面階段。"""
    task_id: str  # 組合 id
    stage: int


class RemovedCalendarEventOut(SchedulableTaskOut):
    """Google 日曆上的事件已被刪除的項目。later_stages 依階段順序，用的是查詢當下的資料。"""
    later_stages: list[LaterStage] = []


class ResolveRemovedEventsInput(BaseModel):
    """使用者在「處理已刪除的事件」步驟的選擇；兩份都是組合 id。"""
    reschedule: list[str] = []
    delete: list[str] = []


class ResolveRemovedEventsFailure(BaseModel):
    task_id: str
    reason: str
    # 處理時編號已被換掉是 None；其他照 ADR 0002
    error_code: Optional[str] = None


class ResolveRemovedEventsResult(BaseModel):
    succeeded: list[str]
    failed: list[ResolveRemovedEventsFailure]


class RescheduleTasksInput(BaseModel):
    """要放回排程清單的任務，組合 id。"""
    task_ids: list[str] = Field(min_length=1)


class RescheduleTasksResult(ResolveRemovedEventsResult):
    """succeeded、failed 的意義同 ResolveRemovedEventsResult。"""


class ScheduleReorderItem(BaseModel):
    task_id: str  # 組合 id
    # 沒送時只寫 sort_order，不動使用者的優先度
    priority: Optional[PriorityEnum] = None


class ScheduleReorderInput(BaseModel):
    # 拖拉排序後的結果，索引即 sort_order；sort_order 只在同 priority 內比較
    items: list[ScheduleReorderItem]


class ScheduleTaskFieldsUpdate(BaseModel):
    """
    排程精靈中可調整的欄位，留空則保留原值。
    task_id 放 body 而不是路徑：Moodle 的 id 是含斜線和問號的網址。
    """
    task_id: str
    due_date: Optional[datetime] = None
    duration: Optional[int] = None


class ScheduleTaskDoneUpdate(BaseModel):
    """task_id 放 body 的原因同 ScheduleTaskFieldsUpdate。"""
    task_id: str
    done: bool


class BlockedRecurringRule(BaseModel):
    """
    每週固定的不工作時段。days_of_week 是 weekday() 編號（0=週一）。
    all_day 時忽略起訖時間；end_time <= start_time 視為跨午夜。
    """
    days_of_week: list[int]
    all_day: bool = False
    start_time: Optional[str] = None
    end_time: Optional[str] = None


class BlockedException(BaseModel):
    """一次性的不工作時段。"""
    start: datetime
    end: datetime


_HH_MM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class SavedBlockedRecurringRule(BlockedRecurringRule):
    """儲存偏好用的每週規律：比 BlockedRecurringRule 多驗證星期與時間格式。"""

    @field_validator("days_of_week")
    @classmethod
    def _valid_days(cls, value: list[int]) -> list[int]:
        if len(value) > 7 or any(d < 0 or d > 6 for d in value):
            raise ValueError("days_of_week 最多 7 個，每個是 0 到 6")
        return value

    @field_validator("start_time", "end_time")
    @classmethod
    def _valid_time(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and not _HH_MM.match(value):
            raise ValueError("時間要是 null 或 HH:MM（00:00 到 23:59）")
        return value


class SavedSchedulePreferences(BaseModel):
    """
    存在 users 文件上、下次打開排程頁帶入的偏好，不含時區（每次用瀏覽器當時的時區）。
    上限只加在這裡：POST /schedule/suggest 的 SchedulePreferences 驗證不變。
    """
    blocked_recurring: list[SavedBlockedRecurringRule] = Field(default_factory=list, max_length=50)
    blocked_exceptions: list[BlockedException] = Field(default_factory=list, max_length=50)
    buffer_minutes: int = Field(default=0, ge=0, le=1440)
    daily_max_minutes: Optional[int] = Field(default=None, ge=1, le=1440)


class SchedulePreferences(BaseModel):
    """排程精靈中填的偏好，每次產生排程建議都要帶。要記住的部分見 SavedSchedulePreferences。"""
    blocked_recurring: list[BlockedRecurringRule] = []
    blocked_exceptions: list[BlockedException] = []
    buffer_minutes: int = 0
    daily_max_minutes: Optional[int] = None
    # 瀏覽器提供的 IANA 時區；不工作時段和每日上限都以當地時間計算
    timezone: str = "UTC"

    @field_validator("timezone")
    @classmethod
    def _must_be_valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"不認得的時區：{value}")
        return value


class ScheduleSuggestInput(SchedulePreferences):
    """產生排程建議的 request：偏好加上選填的原建議編號。"""
    # 帶了就是要求調整後的建議；格式同 ScheduleConfirmInput.suggestion_id
    base_suggestion_id: Optional[str] = Field(default=None, min_length=1, max_length=64)
