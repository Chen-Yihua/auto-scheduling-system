import { ref } from 'vue';
import { useAuth } from '@clerk/vue';
import { createSharedComposable } from '@vueuse/core';
import type {
  ScheduleSuggestion,
  AdjustmentNotice,
  ScheduledTask,
  UnscheduledTask,
  ScheduleConfirmResult,
  SchedulePreferences,
} from '@/types/schedule';
import { defaultSchedulePreferences } from '@/types/schedule';
import {
  describeError,
  getErrorDetail,
  getFriendlyErrorTitle,
  isAuthError,
  isNotLinkedError,
  isRequestInProgressError,
  isSuggestionExpiredError,
  isSuggestionOutdatedError,
  logApiError,
} from '@/utils/errorMessages';
import { useGoogleCalendar } from '@/composables/useGoogleCalendar';
import { useGoogleCalendarAuth } from '@/composables/useGoogleCalendarAuth';

// 另一個產生建議或確認還在進行：不重試，讓使用者稍後再按
function requestInProgressToast(error: unknown) {
  return {
    title: '排程正在進行中',
    description: getErrorDetail(error),
    color: 'warning' as const,
    icon: 'i-lucide-clock',
  };
}

const expiredToast = () => ({
  title: '排程建議已失效',
  description:
    '這份建議已過期，或已在其他分頁重新產生。正在重新產生排程建議，完成後請確認內容再按確認排程',
  color: 'warning' as const,
  icon: 'i-lucide-refresh-cw',
});

function buildAdjustmentNotice(res: ScheduleSuggestion): AdjustmentNotice {
  return {
    moved: res.scheduled
      .filter((item) => item.change === 'adjusted' && item.previous_start && item.previous_end)
      .map((item) => ({
        task_id: item.task_id,
        title: item.title,
        previousStart: item.previous_start as string,
        previousEnd: item.previous_end as string,
        start: item.start,
        end: item.end,
      })),
    added: res.scheduled
      .filter((item) => item.change === 'added')
      .map((item) => ({
        task_id: item.task_id,
        title: item.title,
        start: item.start,
        end: item.end,
      })),
    removed: res.removed.map((item) => ({ task_id: item.task_id, title: item.title })),
    dropped: res.dropped.map((item) => ({
      task_id: item.task_id,
      title: item.title,
      reason: item.reason,
    })),
  };
}

// 共用狀態：排程精靈的完成流程和第 3 步的 ScheduleSuggestion 要看到同一份結果
function useScheduleImpl() {
  const toast = useToast();
  const config = useRuntimeConfig();
  const { getToken } = useAuth();
  const { triggerCalendarReload } = useGoogleCalendar();
  const { reauthToast } = useGoogleCalendarAuth();

  const BASE_URL = config.public.apiBaseUrl;

  // 排程建議由使用者觸發，不會自動抓取，所以預設 false
  const loading = ref(false);
  const scheduled = ref<ScheduledTask[]>([]);
  const unscheduled = ref<UnscheduledTask[]>([]);
  // 還沒連接 Google Calendar 是正常狀態，顯示提示而不是錯誤
  const notLinked = ref(false);
  const confirming = ref(false);
  // 最近一次成功產生的建議的編號；失敗時清掉，畫面上沒有建議就沒有可確認的東西
  const suggestionId = ref<string | null>(null);
  // 調整後的建議的提示框內容；使用者按打叉關閉時清掉
  const adjustmentNotice = ref<AdjustmentNotice | null>(null);

  // 記下最近一次送出的 preferences，供確認後或過期時重新產生使用
  const lastPreferences = ref<SchedulePreferences>(defaultSchedulePreferences());

  // 回傳產生的建議；失敗（包括尚未連接 Google Calendar）回 null。
  // baseSuggestionId 只用在這一次要求，不存進 lastPreferences：之後的重新產生是整份重新產生
  const requestSuggestion = async (
    baseSuggestionId?: string,
  ): Promise<ScheduleSuggestion | null> => {
    loading.value = true;
    notLinked.value = false;
    adjustmentNotice.value = null;
    try {
      const token = await getToken.value();
      if (!token) throw new Error('找不到 JWT');

      const res = await $fetch<ScheduleSuggestion>(`${BASE_URL}/schedule/suggest`, {
        method: 'POST',
        body: baseSuggestionId
          ? { ...lastPreferences.value, base_suggestion_id: baseSuggestionId }
          : lastPreferences.value,
        headers: { Authorization: `Bearer ${token}` },
      });

      scheduled.value = res.scheduled;
      suggestionId.value = res.suggestion_id;
      unscheduled.value = res.unscheduled;
      return res;
    } catch (error) {
      scheduled.value = [];
      unscheduled.value = [];
      suggestionId.value = null;
      logApiError('排程建議產生失敗', error);

      if (isNotLinkedError(error)) {
        notLinked.value = true;
        return null;
      }

      if (isAuthError(error)) {
        toast.add(reauthToast());
        return null;
      }
      if (isRequestInProgressError(error)) {
        toast.add(requestInProgressToast(error));
        return null;
      }
      toast.add({
        title: getFriendlyErrorTitle(error, '排程建議產生失敗'),
        description: describeError(error, '伺服器暫時發生錯誤，請稍後再試一次'),
        color: 'error',
        icon: 'i-lucide-x',
      });
      return null;
    } finally {
      loading.value = false;
    }
  };

  // 回傳是否成功產生建議；尚未連接 Google Calendar 不算成功
  const fetchScheduleSuggestion = async (preferences?: SchedulePreferences): Promise<boolean> => {
    if (preferences) lastPreferences.value = preferences;
    return (await requestSuggestion()) !== null;
  };

  // 後端寫入它存的快照，所以只送建議編號、不送內容。結束後重新產生建議以反映最新狀態；
  // 建議過期時直接重新產生，讓使用者看過再確認；尚未連接在這裡是一般錯誤（這個畫面沒有「尚未連接」狀態）
  // 四個分類都沒有時自動確認一次；autoConfirm 是 false 表示這次已經是自動確認，不再往下自動
  const runConfirm = async (autoConfirm: boolean) => {
    confirming.value = true;
    const baseSuggestionId = suggestionId.value ?? undefined;
    try {
      const token = await getToken.value();
      if (!token) throw new Error('找不到 JWT');

      const res = await $fetch<ScheduleConfirmResult>(`${BASE_URL}/schedule/confirm`, {
        method: 'POST',
        body: { suggestion_id: suggestionId.value },
        headers: { Authorization: `Bearer ${token}` },
      });

      if (res.failed.length > 0) {
        toast.add({
          title: `${res.confirmed.length} 筆已確認，${res.failed.length} 筆寫入失敗`,
          description: res.failed.map((f) => `${f.title}：${f.reason}`).join('\n'),
          color: res.confirmed.length > 0 ? 'warning' : 'error',
          icon: 'i-lucide-alert-triangle',
        });
        if (res.failed.some((f) => f.error_code === 'REAUTH_REQUIRED')) {
          toast.add(reauthToast());
        }
      } else if (res.confirmed.length > 0) {
        toast.add({
          title: `已確認 ${res.confirmed.length} 筆排程，寫入 Google Calendar`,
          description: '之後如果要調整時間，請直接到 Google Calendar 修改',
          color: 'success',
          icon: 'i-lucide-calendar-check',
        });
      }

      // 有寫入才需要重新整理嵌入的行事曆
      if (res.confirmed.length > 0) {
        triggerCalendarReload();
      }

      await fetchScheduleSuggestion();
    } catch (error) {
      logApiError('確認排程失敗', error);
      if (isSuggestionExpiredError(error)) {
        toast.add(expiredToast());
        await fetchScheduleSuggestion();
        return;
      }
      if (isSuggestionOutdatedError(error)) {
        const res = await requestSuggestion(baseSuggestionId);
        if (res?.rebuilt) {
          toast.add(expiredToast());
        } else if (res) {
          const notice = buildAdjustmentNotice(res);
          const isEmpty =
            !notice.moved.length &&
            !notice.added.length &&
            !notice.removed.length &&
            !notice.dropped.length;
          // 有內容要使用者看過，不自動確認；沒有內容才自動確認一次
          if (!isEmpty) adjustmentNotice.value = notice;
          else if (autoConfirm) await runConfirm(false);
        }
        return;
      }
      if (isAuthError(error)) {
        toast.add(reauthToast());
        return;
      }
      if (isRequestInProgressError(error)) {
        toast.add(requestInProgressToast(error));
        return;
      }
      toast.add({
        title: getFriendlyErrorTitle(error, '確認排程失敗'),
        description: describeError(error, '伺服器暫時發生錯誤，請稍後再試一次'),
        color: 'error',
        icon: 'i-lucide-x',
      });
    } finally {
      confirming.value = false;
    }
  };

  const confirmSchedule = () => runConfirm(true);

  return {
    loading,
    scheduled,
    unscheduled,
    notLinked,
    confirming,
    adjustmentNotice,
    lastPreferences,
    fetchScheduleSuggestion,
    confirmSchedule,
  };
}

export const useSchedule = createSharedComposable(useScheduleImpl);
