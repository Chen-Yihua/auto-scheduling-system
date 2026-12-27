// 重新排程後的通知文字；rescheduleTasks 本身不跳通知，由呼叫端依結果選用
import type { ReleasedStage } from '~/types/manualTask';
import type { ResolveRemovedEventsFailure } from '~/types/schedule';

export type RescheduleOutcome =
  | { kind: 'success'; failed: ResolveRemovedEventsFailure[] }
  | { kind: 'reauth'; failed: [] }
  | { kind: 'error'; message?: string; failed: [] };

// 多行說明要搭配 whitespace-pre-line 才會分行
export const MULTILINE_TOAST_UI = { description: 'whitespace-pre-line' };

// 儲存、按完成按鈕後，依後端回應決定要跳的通知；回傳 undefined 代表沒有特別的事，由呼叫端用現有的通知
export function scheduledChangeToast(
  title: string,
  res: {
    released?: boolean;
    event_removed?: boolean;
    released_stages?: ReleasedStage[];
    calendar_title_updated?: boolean | null;
  },
) {
  if (res.released) {
    const stages = res.released_stages ?? [];
    return {
      title: `「${title}」已改回未排程，請重新產生排程建議`,
      description: stages.length
        ? ['後面的階段也已改回未排程', ...stages.map((s) => `階段 ${s.stage}：${s.title}`)].join(
            '\n',
          )
        : undefined,
      color: 'warning' as const,
      icon: 'i-lucide-alert-triangle',
      ui: MULTILINE_TOAST_UI,
    };
  }
  if (res.event_removed) {
    return {
      title: `「${title}」已完成，已從 Google 日曆移除`,
      color: 'success' as const,
      icon: 'i-lucide-check',
    };
  }
  if (res.calendar_title_updated === false) {
    return {
      title: '已儲存，但 Google 日曆上的標題沒有更新成功',
      color: 'warning' as const,
      icon: 'i-lucide-alert-triangle',
    };
  }
  return undefined;
}

// 改回未排程或移除了 Google 事件：清單與日曆都要重新載入
export const changedSchedule = (res: { released?: boolean; event_removed?: boolean }) =>
  !!res.released || !!res.event_removed;

// 批次重新排程結束後的通知。reauth 是既有的重新連接提示；titleOf 用任務 id 找名稱
export function batchRescheduleToast(
  outcome: RescheduleOutcome,
  sentCount: number,
  titleOf: (taskId: string) => string,
  reauth: () => object,
) {
  if (outcome.kind === 'reauth') return reauth();
  if (outcome.kind === 'error') {
    return {
      title: '重新排程沒有全部完成',
      description: [outcome.message, '已處理的任務已放回排程清單，請再按一次處理剩下的任務']
        .filter(Boolean)
        .join('\n'),
      color: 'error' as const,
      icon: 'i-lucide-x',
      ui: MULTILINE_TOAST_UI,
    };
  }
  if (outcome.failed.length > 0) {
    return {
      title: '部分任務重新排程失敗',
      description: outcome.failed.map((f) => `「${titleOf(f.task_id)}」：${f.reason}`).join('\n'),
      color: 'error' as const,
      icon: 'i-lucide-x',
      ui: MULTILINE_TOAST_UI,
    };
  }
  return {
    title: `已把 ${sentCount} 個任務放回排程清單`,
    color: 'success' as const,
    icon: 'i-lucide-check',
  };
}

// 取消完成的階段自己沒有改回未排程、但後面的階段改回未排程：表單與完成按鈕只跳這一個通知
export function savedWithReleasedStagesToast(stages: ReleasedStage[]) {
  return {
    title: '儲存成功',
    description: [
      '後面的階段已改回未排程，請重新產生排程建議',
      ...stages.map((s) => `階段 ${s.stage}：${s.title}`),
    ].join('\n'),
    color: 'success' as const,
    icon: 'i-lucide-check',
    ui: MULTILINE_TOAST_UI,
  };
}

// 前面的階段變成未排程，後面已排程的階段一起改回未排程後的通知
export function releasedStagesToast(stages: ReleasedStage[]) {
  return {
    title: '後面的階段已改回未排程，請重新產生排程建議',
    description: stages.map((s) => `階段 ${s.stage}：${s.title}`).join('\n'),
    color: 'warning' as const,
    icon: 'i-lucide-alert-triangle',
    ui: MULTILINE_TOAST_UI,
  };
}
