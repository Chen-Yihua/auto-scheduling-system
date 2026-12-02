// 對應後端 JiraIssue；平台來的值一律用 platform_ 開頭或平台原名（ADR 0006）
export interface JiraIssue {
  id: string;
  key: string;
  platform_title: string;
  platform_status: string;
  status_category: string;
  // ISO 8601（UTC）；還沒完成的 issue 是 null
  platform_completed_at?: string | null;
  platform_priority?: 'Low' | 'Medium' | 'High' | null;
  // ISO 8601（UTC）；Jira 沒設截止日是 null
  platform_due_date?: string | null;
  assignee: string;
  avatar: string;
  type: string;
  iconUrl: string;
}
