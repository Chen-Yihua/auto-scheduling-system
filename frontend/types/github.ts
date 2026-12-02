export interface GitHubAuthor {
  username?: string;
  avatar?: string;
}

// 對應後端 GitHubIssue；平台來的值一律用 platform_ 開頭或平台原名（ADR 0006）
export interface GitHubIssue {
  id: number; // GitHub 全域唯一 id（列表 key 用）
  number: number; // repo 內的編號，顯示用的 "#123"
  platform_title: string;
  platform_status: string;
  platform_completed_at?: string | null;
  platform_url: string;
  isPR: boolean;
  author?: GitHubAuthor;
  labels?: string[];
  comments?: number;
}
