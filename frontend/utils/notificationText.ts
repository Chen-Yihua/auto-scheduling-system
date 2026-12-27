import type { AppNotification } from '~/types/notification';

// 鈴鐺每一筆通知的文字；標題是讀取當下項目的標題
export function notificationText(
  n: Pick<AppNotification, 'kind' | 'title' | 'with_released_stages'>,
): string {
  const t = n.title;
  switch (n.kind) {
    case 'released':
      return `${t}已改回未排程，請重新產生排程建議${n.with_released_stages ? '；後面的階段也已改回未排程' : ''}`;
    case 'stages_released':
      return `${t}後面的階段已改回未排程，請重新產生排程建議`;
    case 'due_changed_released':
      return `${t}的截止日期在平台上變了，已改回未排程，請重新產生排程建議`;
    case 'due_changed_failed':
      return `${t}的截止日期在平台上變了，但 Google 日曆沒有更新，請自己重新排程`;
    case 'platform_done_removed':
      return `${t}在平台上已完成，已從 Google 日曆移除`;
    case 'platform_done_failed':
      return `${t}在平台上已完成，但 Google 日曆沒有更新，請自己刪除日曆上的事件`;
    case 'platform_deleted_failed':
      return `${t}在平台上已刪除，但 Google 日曆沒有更新，請自己刪除日曆上的事件`;
  }
}
