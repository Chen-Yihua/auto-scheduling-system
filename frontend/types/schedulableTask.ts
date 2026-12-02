// 對應後端 SchedulableTaskOut。id 是帶來源前綴的組合 id，例如 "github:42"
export type SchedulableSource = 'manual' | 'github' | 'jira' | 'moodle';

export interface SchedulableTask {
  id: string;
  source: SchedulableSource;
  title: string;
  // 只有手動任務有值
  description?: string | null;
  status: string;
  // 外部平台項目：使用者設定的值，沒設時用平台的值（platform_*）
  priority?: 'Low' | 'Medium' | 'High' | null;
  // 只有外部平台項目有值（Jira 有優先度，Jira 與 Moodle 有截止日）
  platform_priority?: 'Low' | 'Medium' | 'High' | null;
  duration?: number | null;
  due_date?: string | null;
  platform_due_date?: string | null;
  sort_order?: number | null;
  calendar_event_id?: string | null;
  // 確認排程時存下的事件時段；使用者在 Google 上拖動事件不會更新
  scheduled_start?: string | null;
  scheduled_end?: string | null;
  url?: string | null;
  // 階段任務：parent_id 是主任務的組合 id；stage_count 是主任務的子任務總數
  is_parent?: boolean;
  parent_id?: string | null;
  parent_title?: string | null;
  stage?: number | null;
  stage_count?: number | null;
}
