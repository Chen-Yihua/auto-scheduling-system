// 對應後端 schemas/notification.py
export type NotificationKind =
  | 'released'
  | 'stages_released'
  | 'due_changed_released'
  | 'due_changed_failed'
  | 'platform_done_removed'
  | 'platform_done_failed'
  | 'platform_deleted_failed';

export interface AppNotification {
  // 組合 id，例如 "manual:abc"、"jira:10001"
  item_id: string;
  title: string;
  kind: NotificationKind;
  with_released_stages: boolean;
  created_at: string;
}
