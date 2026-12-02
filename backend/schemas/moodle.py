from pydantic import BaseModel

# 不放排程欄位：同步成功時回的是剛抓的資料，沒有這些欄位；排程欄位由 /schedule/tasks 提供
class MoodleAssignment(BaseModel):
    id: str  # 作業網址
    course_name: str
    title: str
    url: str
    due_date: str  # 爬到的原始文字，只供顯示；排程用的截止日由 /schedule/tasks 提供
