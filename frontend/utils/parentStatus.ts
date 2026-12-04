// 主任務的完成狀態由階段計算
// 對應後端 parent_status_and_progress（backend/crud/manual_task.py）
export function parentStatusFromStages(stageStatuses: string[]): string {
  if (stageStatuses.length > 0 && stageStatuses.every((s) => s === 'Done')) return 'Done';
  if (stageStatuses.some((s) => s === 'Done' || s === 'In Progress')) return 'In Progress';
  return 'To Do';
}
