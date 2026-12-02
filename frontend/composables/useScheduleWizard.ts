import { ref, reactive, computed } from 'vue';
import { useAuth } from '@clerk/vue';
import { createSharedComposable } from '@vueuse/core';
import type { SchedulableTask } from '@/types/schedulableTask';
import type {
  SchedulePreferences,
  SavedSchedulePreferences,
  BlockedRecurringRule,
} from '@/types/schedule';
import { defaultSchedulePreferences } from '@/types/schedule';
import { getErrorDetail, getFriendlyErrorTitle, isRateLimitedError } from '@/utils/errorMessages';

export const PRIORITIES = ['Low', 'Medium', 'High'] as const;
export type PriorityKey = (typeof PRIORITIES)[number];

// 欄內順序：有 sort_order 的在前，其餘依 due_date，和後端排程規則一致
function defaultOrderWithinColumn(a: SchedulableTask, b: SchedulableTask): number {
  const aOrder = a.sort_order ?? null;
  const bOrder = b.sort_order ?? null;
  if (aOrder !== null && bOrder !== null) return aOrder - bOrder;
  if (aOrder !== null) return -1;
  if (bOrder !== null) return 1;

  const aDue = a.due_date ? new Date(a.due_date).getTime() : Number.POSITIVE_INFINITY;
  const bDue = b.due_date ? new Date(b.due_date).getTime() : Number.POSITIVE_INFINITY;
  return aDue - bDue;
}

// 限流時標題已說明原因與要等多久，不再附加說明
function failureDescription(err: unknown): string | undefined {
  if (isRateLimitedError(err)) return undefined;
  return getErrorDetail(err) ?? '伺服器暫時發生錯誤，請稍後再試一次';
}

// 共用狀態：排程精靈頁面和其中的元件要用同一份資料
function useScheduleWizardImpl() {
  const toast = useToast();
  const config = useRuntimeConfig();
  const { getToken } = useAuth();
  const BASE_URL = config.public.apiBaseUrl;

  const step = ref<1 | 2 | 3>(1);
  const saving = ref(false);
  // 打開精靈時每個任務的截止日，「完成」時用來判斷使用者有沒有改過
  let initialDueDates = new Map<string, string | null>();
  // 每個任務上一次成功送出排序後所在的欄；還沒送出過時是打開精靈時的欄。只有換欄的任務才送 priority
  let sentColumns = new Map<string, PriorityKey>();
  // 依 priority 分三欄，拖到別欄即改變 priority
  const columns = reactive<Record<PriorityKey, SchedulableTask[]>>({
    Low: [],
    Medium: [],
    High: [],
  });

  // 打開排程頁時由 loadSavedPreferences 帶入上次存的；initWizard 不重設，精靈回到第 1 步時保留畫面上填的內容
  const preferences = ref<SchedulePreferences>(defaultSchedulePreferences());

  function addBlockedRecurringRule() {
    preferences.value.blocked_recurring.push({
      days_of_week: [],
      all_day: false,
      start_time: null,
      end_time: null,
    });
  }

  function removeBlockedRecurringRule(index: number) {
    preferences.value.blocked_recurring.splice(index, 1);
  }

  function addBlockedException() {
    preferences.value.blocked_exceptions.push({ start: '', end: '' });
  }

  function removeBlockedException(index: number) {
    preferences.value.blocked_exceptions.splice(index, 1);
  }

  function toggleAllDay(rule: BlockedRecurringRule, checked: boolean) {
    rule.all_day = checked;
    rule.start_time = checked ? '00:00' : null;
    rule.end_time = checked ? '23:59' : null;
  }

  // 濾掉還沒填完的時段，否則後端驗證會讓整個請求失敗；
  // 整天的規律一律送 00:00、23:59，儲存偏好的 endpoint 不收空字串（舊資料可能不是這個值）
  const sanitizedPreferences = computed<SchedulePreferences>(() => ({
    ...preferences.value,
    blocked_recurring: preferences.value.blocked_recurring
      .filter(
        (rule) =>
          rule.days_of_week.length > 0 && (rule.all_day || (!!rule.start_time && !!rule.end_time)),
      )
      .map((rule) => (rule.all_day ? { ...rule, start_time: '00:00', end_time: '23:59' } : rule)),
    blocked_exceptions: preferences.value.blocked_exceptions.filter((e) => !!e.start && !!e.end),
  }));

  const hasTasks = computed(() => PRIORITIES.some((p) => columns[p].length > 0));

  function allTasks(): SchedulableTask[] {
    return PRIORITIES.flatMap((p) => columns[p]);
  }

  // 只排未完成、還沒寫入行事曆的項目；主任務只是容器，不排
  // 沒有 priority 的項目當成 Medium，否則不屬於任何一欄，會從畫面上消失
  function initWizard(currentTasks: SchedulableTask[]) {
    const pending = currentTasks.filter(
      (t) => !t.is_parent && t.status !== 'Done' && !t.calendar_event_id,
    );
    const withDefaultPriority = pending.map((t) => ({ ...t, priority: t.priority ?? 'Medium' }));
    for (const p of PRIORITIES) {
      columns[p] = withDefaultPriority
        .filter((t) => t.priority === p)
        .sort(defaultOrderWithinColumn);
    }
    initialDueDates = new Map(pending.map((t) => [t.id, t.due_date ?? null]));
    sentColumns = new Map(withDefaultPriority.map((t) => [t.id, t.priority]));
    step.value = 1;
  }

  async function loadSavedPreferences() {
    try {
      const token = await getToken.value();
      if (!token) throw new Error('找不到 JWT');
      const saved = await $fetch<SavedSchedulePreferences>(
        `${BASE_URL}/users/me/schedule-preferences`,
        {
          headers: { Authorization: `Bearer ${token}` },
        },
      );
      const now = Date.now();
      preferences.value = {
        ...defaultSchedulePreferences(),
        ...saved,
        blocked_exceptions: saved.blocked_exceptions.filter((e) => new Date(e.end).getTime() > now),
      };
    } catch {
      preferences.value = defaultSchedulePreferences();
      toast.add({
        title: '讀不到上次的排程偏好，請重新填寫',
        color: 'warning',
        icon: 'i-lucide-alert-triangle',
      });
    }
  }

  // 存失敗不擋住排程建議，只提醒使用者下次要重新填
  async function savePreferences() {
    try {
      const token = await getToken.value();
      if (!token) throw new Error('找不到 JWT');
      const { timezone: _timezone, ...body } = sanitizedPreferences.value;
      await $fetch(`${BASE_URL}/users/me/schedule-preferences`, {
        method: 'PUT',
        body,
        headers: { Authorization: `Bearer ${token}` },
      });
    } catch {
      toast.add({
        title: '排程偏好沒有存成功，下次要重新填',
        color: 'warning',
        icon: 'i-lucide-alert-triangle',
      });
    }
  }

  function moveTask(
    fromColumn: PriorityKey,
    fromIndex: number,
    toColumn: PriorityKey,
    toIndex: number,
  ) {
    const source = columns[fromColumn];
    if (fromIndex < 0 || fromIndex >= source.length) return;
    const [moved] = source.splice(fromIndex, 1) as [SchedulableTask];
    moved.priority = toColumn;
    const target = columns[toColumn];
    const clampedIndex = Math.max(0, Math.min(toIndex, target.length));
    target.splice(clampedIndex, 0, moved);
  }

  // 三欄直接串接送出即可：sort_order 只在同 priority 內比較。
  // 只有換欄的任務送 priority：沒換欄卻送出，會把平台的優先度變成使用者設的，之後不再跟著平台更新
  async function confirmOrder() {
    saving.value = true;
    try {
      const token = await getToken.value();
      if (!token) throw new Error('找不到 JWT');

      const items = PRIORITIES.flatMap((p) =>
        columns[p].map((t) =>
          sentColumns.get(t.id) === p ? { task_id: t.id } : { task_id: t.id, priority: p },
        ),
      );
      await $fetch(`${BASE_URL}/schedule/reorder`, {
        method: 'PUT',
        body: { items },
        headers: { Authorization: `Bearer ${token}` },
      });
      sentColumns = new Map(PRIORITIES.flatMap((p) => columns[p].map((t) => [t.id, p] as const)));
      step.value = 2;
    } catch (err) {
      toast.add({
        title: getFriendlyErrorTitle(err, '儲存排序失敗'),
        description: failureDescription(err),
        color: 'error',
        icon: 'i-lucide-x',
      });
    } finally {
      saving.value = false;
    }
  }

  function backToStep1() {
    step.value = 1;
  }

  function updateDueDate(taskId: string, dueDate: string | null) {
    const task = allTasks().find((t) => t.id === taskId);
    if (task) task.due_date = dueDate;
  }

  function updateDuration(taskId: string, duration: number | null) {
    const task = allTasks().find((t) => t.id === taskId);
    if (task) task.duration = duration;
  }

  // 使用者有沒有改過截止日：比時間點，不比字串（輸入框把 ...:00Z 寫成 ...:00.000Z 不算改過）
  function dueDateChanged(task: SchedulableTask): boolean {
    if (!task.due_date) return false;
    const initial = initialDueDates.get(task.id);
    return !initial || new Date(initial).getTime() !== new Date(task.due_date).getTime();
  }

  // task_id 放 body：Moodle 的 id 是網址，放路徑會被誤判。
  // 只送改過的 due_date：送沒改過的平台截止日，會把它變成使用者設的，之後不再跟著平台更新
  async function finish(onDone: () => void | Promise<void>) {
    saving.value = true;
    try {
      const token = await getToken.value();
      if (!token) throw new Error('找不到 JWT');

      await Promise.all(
        allTasks().map((task) => {
          const body: Record<string, unknown> = { task_id: task.id };
          if (dueDateChanged(task)) body.due_date = task.due_date;
          if (task.duration != null) body.duration = task.duration;
          return $fetch(`${BASE_URL}/schedule/tasks/fields`, {
            method: 'PATCH',
            body,
            headers: { Authorization: `Bearer ${token}` },
          });
        }),
      );

      await onDone();
    } catch (err) {
      toast.add({
        title: getFriendlyErrorTitle(err, '更新任務失敗'),
        description: failureDescription(err),
        color: 'error',
        icon: 'i-lucide-x',
      });
    } finally {
      saving.value = false;
    }
  }

  return {
    step,
    saving,
    columns,
    hasTasks,
    preferences,
    sanitizedPreferences,
    initWizard,
    loadSavedPreferences,
    savePreferences,
    toggleAllDay,
    moveTask,
    confirmOrder,
    backToStep1,
    updateDueDate,
    updateDuration,
    finish,
    addBlockedRecurringRule,
    removeBlockedRecurringRule,
    addBlockedException,
    removeBlockedException,
  };
}

export const useScheduleWizard = createSharedComposable(useScheduleWizardImpl);
