// 對應後端 GET /moodle/assignments 回傳的單筆作業
export interface MoodleAssignment {
  course_name: string;
  platform_title: string;
  // ISO 8601（UTC）；作業沒有截止日是 null
  platform_due_date: string | null;
  platform_url: string;
}
