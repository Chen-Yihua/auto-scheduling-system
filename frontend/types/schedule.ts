import type { SchedulableTask } from './schedulableTask';

export interface ScheduledTask {
  task_id: string;
  title: string;
  priority: 'Low' | 'Medium' | 'High';
  start: string;
  end: string;
  // 調整後的建議才有：adjusted 是時段被移動，added 是新加入；固定在原時段的是 null
  change?: 'adjusted' | 'added' | null;
  // change 是 adjusted 時，原建議的時段
  previous_start?: string | null;
  previous_end?: string | null;
}

export interface UnscheduledTask {
  task_id: string;
  title: string;
  priority: 'Low' | 'Medium' | 'High';
  reason: string;
}

export interface ScheduleSuggestion {
  // 確認時要帶回去，後端只寫入這個使用者最新的那份建議
  suggestion_id: string;
  scheduled: ScheduledTask[];
  unscheduled: UnscheduledTask[];
  // 以下三項只有帶原建議編號要求調整後的建議時才有意義
  removed: { task_id: string; title: string }[];
  // 原本在建議裡、重排後放不下的任務
  dropped: { task_id: string; title: string; reason: string }[];
  // 原建議已過期或已被取代，這份是整份重新產生的
  rebuilt: boolean;
}

export interface ConfirmedTask {
  task_id: string;
  title: string;
  calendar_event_id: string;
}

// 對應後端 FailedConfirmation
export interface FailedConfirmation {
  task_id: string;
  title: string;
  reason: string;
  // 寫入 Google 失敗的原因；寫入前檢查不通過、寫回時任務已經完成、前一個階段寫入失敗是 null
  error_code: string | null;
}

export interface ScheduleConfirmResult {
  confirmed: ConfirmedTask[];
  failed: FailedConfirmation[];
}

// 對應後端 LaterStage：勾選重新排程時會一起從 Google 日曆移除的後面階段
export interface LaterStage {
  task_id: string;
  stage: number;
}

// 對應後端 RemovedCalendarEventOut：Google 日曆上的事件已被刪除的項目
export interface RemovedCalendarEvent extends SchedulableTask {
  later_stages: LaterStage[];
}

// 對應後端 ResolveRemovedEventsFailure
export interface ResolveRemovedEventsFailure {
  task_id: string;
  reason: string;
  // 處理時編號已被換掉是 null
  error_code: string | null;
}

export interface ResolveRemovedEventsResult {
  succeeded: string[];
  failed: ResolveRemovedEventsFailure[];
}

// days_of_week：0=週一 ... 6=週日，和後端 weekday() 一致
export interface BlockedRecurringRule {
  days_of_week: number[];
  all_day: boolean;
  start_time: string | null; // "HH:MM"
  end_time: string | null;
}

export interface BlockedException {
  start: string; // ISO
  end: string;
}

// 對應後端 SavedSchedulePreferences：存在使用者帳號上、下次打開排程頁帶入的部分
export interface SavedSchedulePreferences {
  blocked_recurring: BlockedRecurringRule[];
  blocked_exceptions: BlockedException[];
  buffer_minutes: number;
  daily_max_minutes: number | null;
}

// 每次產生排程建議都要帶
export interface SchedulePreferences extends SavedSchedulePreferences {
  // IANA 時區，後端用來把當地時間換算成 UTC；不存，每次用瀏覽器當時的
  timezone: string;
}

export function defaultSchedulePreferences(): SchedulePreferences {
  return {
    blocked_recurring: [],
    blocked_exceptions: [],
    buffer_minutes: 0,
    daily_max_minutes: null,
    timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
  };
}

// 對應後端 RescheduleTasksResult
export interface RescheduleTasksResult {
  succeeded: string[];
  failed: ResolveRemovedEventsFailure[];
}

// 調整後的建議給使用者看的提示框內容：系統做了哪些調整
export interface AdjustmentNotice {
  moved: {
    task_id: string;
    title: string;
    previousStart: string;
    previousEnd: string;
    start: string;
    end: string;
  }[];
  added: { task_id: string; title: string; start: string; end: string }[];
  removed: { task_id: string; title: string }[];
  dropped: { task_id: string; title: string; reason: string }[];
}

// 對應 PATCH /schedule/tasks/fields、PATCH /schedule/tasks/done 的回應中，和 Google 日曆有關的欄位
export interface ScheduledChangeResult {
  // 這個項目的 Google 事件已刪除、改回未排程
  released?: boolean;
  // 標記完成時移除了 Google 事件（只有 done 的回應有）
  event_removed?: boolean;
  // 後面一起改回未排程的階段（task_id 是組合 id）
  released_stages?: { task_id: string; stage: number; title: string }[];
  calendar_title_updated?: boolean | null;
}
