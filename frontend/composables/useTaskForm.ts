import type { FormError, FormSubmitEvent } from '@nuxt/ui';
import {
  DateFormatter,
  getLocalTimeZone,
  fromDate,
  toZoned,
  type DateValue,
} from '@internationalized/date';
import { ref, computed, reactive, shallowRef } from 'vue';
import { createSharedComposable } from '@vueuse/core';
import { useAuth, useUser } from '@clerk/vue';
import type {
  PriorityAdjustment,
  ReleasedStage,
  Task,
  TaskUpdated,
  TaskWithSubtasks,
} from '~/types/manualTask';
import {
  getErrorDetail,
  getFriendlyErrorTitle,
  isAuthError,
  isRateLimitedError,
  logApiError,
} from '@/utils/errorMessages';
import { useGoogleCalendarAuth } from '@/composables/useGoogleCalendarAuth';
import { priorityLabel } from '@/utils/labels';
import {
  changedSchedule,
  releasedStagesToast,
  savedWithReleasedStagesToast,
  scheduledChangeToast,
} from '@/utils/rescheduleToasts';
import { useGoogleCalendar } from '@/composables/useGoogleCalendar';
import { useSchedulableTasks } from '@/composables/useSchedulableTasks';
import { useNotifications } from '@/composables/useNotifications';

// 和後端 MAX_SUBTASKS 一致
const MAX_SUBTASKS = 10;

// toast 的說明文字預設不分行，'\n' 會被當成空白
const MULTILINE_TOAST_UI = { description: 'whitespace-pre-line' };

// 優先序下拉選單代表「交給 AI 判斷」的值（選單的選項值不能是空字串），送出時轉成 null
export const AI_PRIORITY = 'AI';
const isAiPriority = (value: string | null | undefined) => !value || value === AI_PRIORITY;
const priorityPayload = (value: string) => (isAiPriority(value) ? null : value);

// 子任務的截止日用日期輸入（YYYY-MM-DD），空字串代表無期限
interface SubtaskDraft {
  title: string;
  priority: string;
  duration: string | number;
  due_date: string;
}

const emptySubtaskDraft = (): SubtaskDraft => ({
  title: '',
  priority: AI_PRIORITY,
  duration: '',
  due_date: '',
});

// 共用狀態：任務列表的「新增任務」、今日卡片的「修改」要能打開 TaskEditModal 的視窗
function useTaskFormImpl() {
  const showEditModal = ref(false);

  const { getToken } = useAuth();
  const { user } = useUser();
  const currentUserId = computed(() => user.value?.id ?? '');
  const toast = useToast();
  const { reauthToast } = useGoogleCalendarAuth();
  const { fetchSchedulableTasks } = useSchedulableTasks();
  const { refresh: refreshNotifications } = useNotifications();
  const { triggerCalendarReload } = useGoogleCalendar();

  const config = useRuntimeConfig();
  const BASE_URL = config.public.apiBaseUrl;

  const priorityItems = ref([
    { label: '交給 AI 判斷', value: AI_PRIORITY },
    { label: '高', value: 'High' },
    { label: '中', value: 'Medium' },
    { label: '低', value: 'Low' },
  ]);

  const df = new DateFormatter('zh-TW', { dateStyle: 'medium' });
  const timeZone = getLocalTimeZone();
  const today = fromDate(new Date(), timeZone);
  // null 代表「無期限」
  // UCalendar 可能給三種 DateValue，轉 Date 前要先用 toZoned 統一
  const modelValue = shallowRef<DateValue | null>(today);
  const minDate = today;
  const toJsDate = (value: DateValue) => toZoned(value, timeZone).toDate();
  const displayDate = computed(() =>
    modelValue.value ? df.format(toJsDate(modelValue.value)) : '無期限',
  );
  function clearDueDate() {
    modelValue.value = null;
  }

  // 和「沒有任務」分開判斷，否則沒有任務時會一直顯示 Skeleton
  const loading = ref(true);
  const all_tasks = ref<Task[]>([]);
  const editing_task = ref<Task | null>(null);
  const isEditMode = computed(() => editing_task.value !== null);

  // 表單上方的提示（docs/specs/issue-242-edit-scheduled.md 需求 15）：拿表單現在的值和打開時的值比
  const hasEvent = computed(() => !!editing_task.value?.calendar_event_id);
  const wasDone = computed(() => editing_task.value?.status === 'Done');
  const scheduleFieldsChanged = computed(() => {
    const task = editing_task.value;
    if (!task) return false;
    // 交給 AI 的所需時長、優先序要等推斷後才知道有沒有改，另外由 willReinfer 提示；截止日期清空（送 null）算改了
    const duration = parseDuration(state.duration);
    const durationChanged = duration !== null && duration !== (task.duration ?? null);
    const priorityChanged =
      !isAiPriority(state.priority) && state.priority !== (task.priority ?? '');
    const newDue = modelValue.value ? toJsDate(modelValue.value).getTime() : null;
    const oldDue = task.due_date ? new Date(task.due_date).getTime() : null;
    const dueChanged = newDue !== oldDue;
    const statusChanged =
      state.status !== 'Done' && state.status !== task.status && task.status !== 'Done';
    return durationChanged || priorityChanged || dueChanged || statusChanged;
  });
  // 已完成的任務改成未完成，或未完成的任務改了排程欄位：儲存後會改回未排程
  const willReschedule = computed(
    () =>
      hasEvent.value &&
      ((wasDone.value && state.status !== 'Done') ||
        (!wasDone.value && state.status !== 'Done' && scheduleFieldsChanged.value)),
  );
  // 已排程的任務把所需時長或優先序交給 AI，又沒有其他會改回未排程的修改：推斷的值和原本不同時才會改回未排程
  const willReinfer = computed(
    () =>
      hasEvent.value &&
      !wasDone.value &&
      !isEditingParent.value &&
      state.status !== 'Done' &&
      !willReschedule.value &&
      (isAiPriority(state.priority) || parseDuration(state.duration) === null),
  );
  // 未完成的任務改成完成，而且時段還沒開始：儲存後會移除 Google 事件
  const willRemoveEvent = computed(() => {
    const start = editing_task.value?.scheduled_start;
    return (
      hasEvent.value &&
      !wasDone.value &&
      state.status === 'Done' &&
      !!start &&
      new Date(start).getTime() > Date.now()
    );
  });

  // 擋重複送出，避免連點建出重複任務
  const submitting = ref(false);

  const state = reactive({
    user_id: currentUserId.value,
    title: '',
    description: '',
    status: 'To Do',
    priority: AI_PRIORITY,
    duration: '' as string | number, // 留空由後端用 AI 推斷
    inference_hint: '',
    // 新增任務時拆成的階段，依順序成為階段 1～N
    subtasks: [] as SubtaskDraft[],
  });

  // 只有標題必填，其他欄位留空由 AI 推斷
  const validate = (s: typeof state): FormError[] => {
    const errors: FormError[] = [];
    if (!s.title) errors.push({ name: 'title', message: 'Required' });
    return errors;
  };

  // 同一個表單重送時帶相同的 key，後端才不會重複建立；換新任務時才重新產生
  let idempotencyKey = crypto.randomUUID();

  function resetForm() {
    idempotencyKey = crypto.randomUUID();
    state.title = '';
    state.description = '';
    state.priority = AI_PRIORITY;
    state.duration = '';
    state.inference_hint = '';
    state.subtasks = [];
    modelValue.value = today;
    editing_task.value = null;
    cancelAddSubtask();
  }

  function addSubtaskRow() {
    if (state.subtasks.length >= MAX_SUBTASKS) return;
    state.subtasks.push(emptySubtaskDraft());
  }

  function removeSubtaskRow(index: number) {
    state.subtasks.splice(index, 1);
  }

  const isEditingParent = computed(() => !!editing_task.value?.is_parent);
  const isEditingSubtask = computed(() => !!editing_task.value?.parent_id);
  const editingSubtasks = computed(() =>
    editing_task.value?.is_parent
      ? all_tasks.value
          .filter((t) => t.parent_id === editing_task.value?.id)
          .sort((a, b) => (a.stage ?? 0) - (b.stage ?? 0))
      : [],
  );

  // 後面已改回未排程的階段：通知，並重新載入任務清單與首頁日曆（後端已刪掉它們的 Google 事件）
  async function afterStagesReleased(released: ReleasedStage[] | undefined) {
    if (!released?.length) return;
    toast.add(releasedStagesToast(released));
    await fetchSchedulableTasks();
    triggerCalendarReload();
  }

  // 插入的位置後面有已排程、還沒完成的階段：新增後它們會改回未排程
  const insertReleasesLaterStages = computed(() =>
    editingSubtasks.value
      .slice(subtaskDraft.position - 1)
      .some((s) => !!s.calendar_event_id && s.status !== 'Done'),
  );

  // 一般任務不能拆成階段的原因；null 代表可以
  const splitBlockedReason = computed(() => {
    const task = editing_task.value;
    if (!task || task.is_parent || task.parent_id) return null;
    if (task.status === 'Done') return '已完成的任務不能拆成階段';
    if (task.calendar_event_id) return '已寫入行事曆的任務不能拆成階段';
    return null;
  });

  // 編輯中的任務要插入的子任務
  const showSubtaskDraft = ref(false);
  const subtaskDraft = reactive({ ...emptySubtaskDraft(), position: 1 });

  // 和建立任務的 idempotencyKey 分開：兩個入口共用同一個 key，後端會回 409 IDEMPOTENCY_KEY_REUSED
  let addSubtaskKey = crypto.randomUUID();

  function startAddSubtask(position?: number) {
    const task = editing_task.value;
    if (!task) return;
    addSubtaskKey = crypto.randomUUID();
    Object.assign(subtaskDraft, emptySubtaskDraft());
    subtaskDraft.position = position ?? editingSubtasks.value.length + 1;
    // 一般任務拆成階段時，原本的優先序和時長會被清空，先帶到第 1 個階段
    if (!task.is_parent) {
      subtaskDraft.priority = task.priority ?? AI_PRIORITY;
      subtaskDraft.duration = task.duration ?? '';
    }
    showSubtaskDraft.value = true;
  }

  function cancelAddSubtask() {
    showSubtaskDraft.value = false;
    Object.assign(subtaskDraft, emptySubtaskDraft(), { position: 1 });
  }

  // 日期輸入是當地日期，轉成當地午夜，和主任務 UCalendar 選的日期一致
  function dateInputToIso(value: string): string | null {
    if (!value) return null;
    return new Date(`${value}T00:00`).toISOString();
  }

  function subtaskPayload(draft: SubtaskDraft) {
    return {
      title: draft.title,
      priority: priorityPayload(draft.priority),
      duration: parseDuration(draft.duration),
      due_date: dateInputToIso(draft.due_date),
    };
  }

  const FILL_YOURSELF_HINT = '也可以自己填寫優先度與所需時間後再送出';

  // 限流時標題已說明原因與要等多久，不附加後端的 detail；
  // hint 是限流時的建議，只有送出的內容有欄位交給 AI 推估（會用到 Gemini 的次數）時才給
  function showError(err: unknown, fallbackTitle: string, rateLimitedHint?: string) {
    logApiError(fallbackTitle, err);
    toast.add({
      title: getFriendlyErrorTitle(err, fallbackTitle),
      description: isRateLimitedError(err) ? rateLimitedHint : getErrorDetail(err),
      color: 'error',
      icon: 'i-lucide-x',
    });
  }

  // 會動到 Google 日曆的操作失敗時，授權失效要給重新連接的按鈕
  function showSaveError(err: unknown, fallbackTitle: string, rateLimitedHint?: string) {
    if (isAuthError(err)) {
      logApiError(fallbackTitle, err);
      toast.add(reauthToast());
      return;
    }
    showError(err, fallbackTitle, rateLimitedHint);
  }

  function showDeleteError(err: unknown) {
    showSaveError(err, '刪除失敗');
  }

  // 留空要送 null，後端的 Optional[int] 收到 "" 會驗證失敗
  function parseDuration(value: string | number): number | null {
    if (value === '' || value === null || value === undefined) return null;
    const n = Number(value);
    return Number.isFinite(n) ? n : null;
  }

  /**
   * 列出的每個階段寫一段：第一行是 AI 補的欄位，第二行是 AI 的理由；沒有階段時回傳 undefined。
   * 優先序被後端自動調整過的階段，在「優先權」後面寫出調整說明，讓值、說明和理由對得上。
   * 段落用 '\n' 分隔，toast 要搭配 MULTILINE_TOAST_UI 才會分行。
   * @param subtasks 回應裡的全部階段，用來依 id 找比較的階段、依索引判斷前後。
   * @param listed 要列出的階段。
   * @param adjustments 回應的 priority_adjustments。
   */
  function inferredStagesText(
    subtasks: Task[],
    listed: Task[],
    adjustments: PriorityAdjustment[],
  ): string | undefined {
    const lines = listed.flatMap((stage) => {
      const parts = (stage.inferred_fields ?? []).map((field) => {
        if (field === 'duration') return `預估時長：${stage.duration} 分鐘`;
        if (field !== 'priority') return field;
        const text = `優先權：${priorityLabel(stage.priority)}`;
        const adj = adjustments.find((a) => a.subtask_id === stage.id);
        // 重送前在別的分頁改過優先權時，調整說明已經和目前的值對不上
        if (!adj || adj.to_priority !== stage.priority) return text;
        const from = priorityLabel(adj.from_priority);
        const to = priorityLabel(adj.to_priority);
        const comparedIndex = subtasks.findIndex((s) => s.id === adj.compared_subtask_id);
        if (comparedIndex < 0) return `${text}（AI 判斷為「${from}」，已自動調整為「${to}」）`;
        const position = comparedIndex < subtasks.indexOf(stage) ? '前一個階段' : '後面的階段';
        // 調整就是改成比較的階段當時的值，所以用 to_priority，不讀比較的階段目前的值
        return `${text}（AI 判斷為「${from}」，但${position}「${subtasks[comparedIndex]!.title}」是「${to}」，已改成「${to}」）`;
      });
      const head = `「${stage.title}」：${parts.join('、')}`;
      return stage.inference_reason ? [head, `AI 的理由：${stage.inference_reason}`] : [head];
    });
    return lines.length ? lines.join('\n') : undefined;
  }

  function buildStagedSummary(result: TaskWithSubtasks): {
    title: string;
    description?: string;
    listed: boolean;
  } {
    const subtasks = result.subtasks ?? [];
    const listed = subtasks.filter((s) => (s.inferred_fields ?? []).length > 0);
    const base = `已建立主任務和 ${subtasks.length} 個階段`;
    if (!listed.length) return { title: base, listed: false };
    return {
      title: `${base}，AI 幫 ${listed.length} 個階段補上欄位`,
      description: inferredStagesText(subtasks, listed, result.priority_adjustments ?? []),
      listed: true,
    };
  }

  /**
   * 新增單一階段的回應帶全部階段，沒有標出哪個是新的：
   * 先看被調整的階段，再看送出前沒載入的階段（剛好一個才算）；都不符合回傳 undefined。
   * @param knownIds 送出前已載入的這個主任務的階段 id。
   */
  function findAddedStage(result: TaskWithSubtasks, knownIds: Set<string>): Task | undefined {
    const subtasks = result.subtasks ?? [];
    for (const a of result.priority_adjustments ?? []) {
      const adjusted = subtasks.find((s) => s.id === a.subtask_id);
      if (adjusted) return adjusted;
    }
    const unknown = subtasks.filter((s) => !knownIds.has(s.id));
    return unknown.length === 1 ? unknown[0] : undefined;
  }

  function buildInferenceSummary(result: Task): { title: string; description?: string } | null {
    const inferredFields: string[] = result?.inferred_fields ?? [];
    if (!inferredFields.length) return null;

    const labelMap: Record<string, string> = {
      priority: `優先權：${priorityLabel(result.priority)}`,
      duration: `預估時長：${result.duration} 分鐘`,
    };
    const parts = inferredFields.map((f) => labelMap[f] ?? f);

    return {
      title: `已建立，AI 幫你補上 ${parts.join('、')}`,
      description: result?.inference_reason ?? undefined,
    };
  }

  /**
   * 編輯時有欄位交給 AI，儲存後列出 AI 補上的值與理由；回應沒有 inferred_fields 時回傳 null。
   * 子任務的優先序被自動調整時，說明調整的原因（沿用 inferredStagesText）。
   */
  function buildEditInferenceToast(updated: TaskUpdated | undefined) {
    const fields = updated?.inferred_fields ?? [];
    if (!updated || !fields.length) return null;
    const summary = buildInferenceSummary(updated);
    const siblings = updated.parent_id
      ? all_tasks.value
          .filter((t) => t.parent_id === updated.parent_id)
          .sort((a, b) => (a.stage ?? 0) - (b.stage ?? 0))
          .map((t) => (t.id === updated.id ? updated : t))
      : [];
    const adjustment = (updated.priority_adjustments ?? []).some(
      (a) => a.subtask_id === updated.id,
    );
    return {
      title: summary!.title.replace('已建立，', '已儲存，'),
      description: adjustment
        ? inferredStagesText(siblings, [updated], updated.priority_adjustments ?? [])
        : summary!.description,
      color: 'info' as const,
      icon: 'i-lucide-sparkles',
      duration: 10000,
      ui: MULTILINE_TOAST_UI,
    };
  }

  function resetAndClose() {
    resetForm();
    showEditModal.value = false;
  }

  async function fetchTasks() {
    loading.value = true;
    try {
      const token = await getToken.value();
      if (!token) {
        throw new Error('JWT token is missing or invalid');
      }
      const res = await $fetch<Task[]>(`${BASE_URL}/manual-tasks/me`, {
        method: 'GET',
        headers: { Authorization: `Bearer ${token}` },
      });
      all_tasks.value = res;
    } catch (err) {
      logApiError('任務列表載入失敗', err);
    } finally {
      loading.value = false;
    }
  }

  function startEditTask(task: Task | null) {
    if (task) {
      editing_task.value = task;
      state.user_id = task.user_id;
      state.title = task.title;
      state.description = task.description;
      state.priority = task.priority ?? AI_PRIORITY;
      state.status = task.status;
      state.duration = task.duration ?? '';
      state.inference_hint = task.inference_hint ?? '';
      state.subtasks = [];
      modelValue.value = task.due_date ? fromDate(new Date(task.due_date), timeZone) : null;
      cancelAddSubtask();
    } else {
      // 如果沒有傳入任務，則重置表單
      editing_task.value = null;
      resetForm();
    }
    showEditModal.value = true;
  }

  function delay(ms: number) {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  async function onSubmit(_e: FormSubmitEvent<typeof state>) {
    if (submitting.value) return;
    submitting.value = true;
    try {
      const token = await getToken.value();
      const dueDate = modelValue.value ? toJsDate(modelValue.value).toISOString() : null;
      const staged = state.subtasks.length > 0;
      // 主任務的優先序、時長、狀態由子任務決定，帶了後端會回 400
      const payload = staged
        ? {
            title: state.title,
            description: state.description,
            due_date: dueDate,
            subtasks: state.subtasks.map(subtaskPayload),
          }
        : {
            user_id: state.user_id,
            title: state.title,
            description: state.description,
            priority: priorityPayload(state.priority),
            due_date: dueDate,
            status: state.status,
            duration: parseDuration(state.duration),
            inference_hint: state.inference_hint || null,
          };
      const result = await $fetch<TaskWithSubtasks>(`${BASE_URL}/manual-tasks/`, {
        method: 'POST',
        body: payload,
        headers: { Authorization: `Bearer ${token}`, 'Idempotency-Key': idempotencyKey },
      });

      if (staged) {
        const summary = buildStagedSummary(result);
        toast.add({
          title: summary.title,
          description: summary.description,
          ...(summary.listed
            ? { color: 'info', icon: 'i-lucide-sparkles', duration: 10000 }
            : { color: 'success', icon: 'i-lucide-check' }),
          ui: MULTILINE_TOAST_UI,
        });
      } else {
        const inferenceSummary = buildInferenceSummary(result);
        if (inferenceSummary) {
          toast.add({
            title: inferenceSummary.title,
            description: inferenceSummary.description,
            color: 'info',
            icon: 'i-lucide-sparkles',
          });
        } else {
          toast.add({ title: '儲存成功', color: 'success', icon: 'i-lucide-check' });
        }
      }

      // 讓使用者看到 toast 再關閉 Modal，這段時間按鈕仍不能按
      await delay(300);
      await fetchTasks();
      resetAndClose();
    } catch (err) {
      const staged = state.subtasks.length > 0;
      const leftToAi = staged
        ? state.subtasks.some((s) => isAiPriority(s.priority) || parseDuration(s.duration) === null)
        : isAiPriority(state.priority) || parseDuration(state.duration) === null;
      showError(err, '儲存失敗', leftToAi ? FILL_YOURSELF_HINT : undefined);
    } finally {
      submitting.value = false;
    }
  }

  async function onEdit(_e: FormSubmitEvent<typeof state>) {
    if (!editing_task.value) return;
    if (submitting.value) return;
    submitting.value = true;
    // 主任務沒有這兩個欄位，也不會送
    const leftToAi =
      !isEditingParent.value &&
      (isAiPriority(state.priority) || parseDuration(state.duration) === null);
    try {
      const token = await getToken.value();
      const dueDate = modelValue.value ? toJsDate(modelValue.value).toISOString() : null;
      // 主任務只能改標題、描述、截止日
      const payload = isEditingParent.value
        ? { title: state.title, description: state.description, due_date: dueDate }
        : {
            user_id: state.user_id,
            title: state.title,
            description: state.description,
            priority: priorityPayload(state.priority),
            due_date: dueDate,
            status: state.status,
            duration: parseDuration(state.duration),
            inference_hint: state.inference_hint || null,
          };
      const updated = await $fetch<TaskUpdated>(
        `${BASE_URL}/manual-tasks/${editing_task.value?.id}`,
        {
          method: 'PUT',
          body: payload,
          headers: { Authorization: `Bearer ${token}` },
        },
      );
      const aiToast = leftToAi ? buildEditInferenceToast(updated) : null;
      if (aiToast) toast.add(aiToast);
      const changeToast = updated && scheduledChangeToast(updated.title ?? state.title, updated);
      if (changeToast) {
        toast.add(changeToast);
        if (changedSchedule(updated)) {
          await fetchSchedulableTasks();
          triggerCalendarReload();
        }
      } else {
        const stages = updated?.released_stages;
        if (stages?.length) toast.add(savedWithReleasedStagesToast(stages));
        else if (!aiToast)
          toast.add({ title: '儲存成功', color: 'success', icon: 'i-lucide-check' });
        if (stages?.length) {
          await fetchSchedulableTasks();
          triggerCalendarReload();
        }
      }
      await refreshNotifications();
      await delay(300);
      await fetchTasks();
      resetAndClose();
    } catch (err) {
      showSaveError(err, '儲存失敗', leftToAi ? FILL_YOURSELF_HINT : undefined);
    } finally {
      submitting.value = false;
    }
  }

  async function onAddSubtask() {
    const task = editing_task.value;
    if (!task || submitting.value) return;
    submitting.value = true;
    const knownIds = new Set(editingSubtasks.value.map((s) => s.id));
    try {
      const token = await getToken.value();
      const result = await $fetch<TaskWithSubtasks>(
        `${BASE_URL}/manual-tasks/${task.id}/subtasks`,
        {
          method: 'POST',
          body: { ...subtaskPayload(subtaskDraft), position: subtaskDraft.position },
          headers: { Authorization: `Bearer ${token}`, 'Idempotency-Key': addSubtaskKey },
        },
      );
      const added = findAddedStage(result, knownIds);
      const listed = !!added && (added.inferred_fields ?? []).length > 0;
      toast.add({
        title: listed ? '已新增階段，AI 幫你補上欄位' : '已新增階段',
        description: listed
          ? inferredStagesText(result.subtasks ?? [], [added], result.priority_adjustments ?? [])
          : undefined,
        ...(listed
          ? { color: 'info', icon: 'i-lucide-sparkles', duration: 10000 }
          : { color: 'success', icon: 'i-lucide-check' }),
        ui: MULTILINE_TOAST_UI,
      });
      await afterStagesReleased(result.released_stages);
      await refreshNotifications();
      cancelAddSubtask();
      await fetchTasks();
      // 一般任務新增第 1 個子任務後變成主任務，表單要換成主任務的樣子
      editing_task.value = all_tasks.value.find((t) => t.id === task.id) ?? result;
    } catch (err) {
      const leftToAi =
        isAiPriority(subtaskDraft.priority) || parseDuration(subtaskDraft.duration) === null;
      showError(err, '新增階段失敗', leftToAi ? FILL_YOURSELF_HINT : undefined);
    } finally {
      submitting.value = false;
    }
  }

  // 一次只送一個刪除，避免連點重複送出；任務本身與每個階段的「刪除」共用
  const deleting = ref(false);

  /**
   * 判斷子任務是不是所屬主任務唯一的子任務。
   * 用前端已載入的任務清單判斷；另一個分頁剛改過子任務時，結果可能和後端不同。
   * @param subtask 要判斷的子任務；用它的 parent_id 找同一個主任務的子任務。
   */
  function isOnlySubtask(subtask: Task): boolean {
    return all_tasks.value.filter((t) => t.parent_id === subtask.parent_id).length <= 1;
  }

  /**
   * 刪除子任務時的確認文字。從主任務的階段列表、從子任務自己的編輯視窗刪除都用這個。
   * @param subtask 要刪的子任務；同一個主任務的其他子任務與主任務名稱從已載入的任務清單找。
   */
  function subtaskDeleteConfirmMessage(subtask: Task): string {
    const question = `你確定要刪除「${subtask.title}」這個階段嗎？`;
    if (!isOnlySubtask(subtask)) return question;
    const parent = all_tasks.value.find((t) => t.id === subtask.parent_id);
    return `${question}\n這是最後一個階段，刪除後「${parent?.title ?? ''}」整個任務都會刪除。`;
  }

  /**
   * 刪除主任務時的確認文字，依階段順序列出會一起刪除的子任務。
   * @param subtasks 這個主任務的子任務，已依階段排序。
   */
  function parentDeleteConfirmMessage(subtasks: Task[]): string {
    return [
      `這個主任務和底下 ${subtasks.length} 個子任務會一起刪除：`,
      ...subtasks.map((s, index) => `${index + 1}. ${s.title}`),
      '確定嗎？',
    ].join('\n');
  }

  /**
   * 使用者確認後送出 DELETE，成功後重抓任務清單。另一個刪除送出中時直接回傳，不送出。
   * 成功後 closeAfterDelete 為 true，或編輯中的任務已經不在重抓的清單裡時，關閉編輯視窗。
   * 失敗時顯示錯誤（授權失效時顯示重新連接 Google Calendar 的提示），編輯視窗保持開著。
   * @param task 要刪的任務（主任務、子任務或一般任務）。
   * @param confirmMessage 確認對話框的文字；使用者按取消就不刪。
   * @param closeAfterDelete 刪除成功後是否一定關閉編輯視窗；用送出前已載入的清單判斷編輯中的任務會不會一起刪掉。
   */
  async function deleteTask(task: Task, confirmMessage: string, closeAfterDelete: boolean) {
    if (deleting.value) return;
    if (!window.confirm(confirmMessage)) return;
    deleting.value = true;
    try {
      const token = await getToken.value();
      await $fetch(`${BASE_URL}/manual-tasks/${task.id}`, {
        method: 'DELETE',
        headers: { Authorization: `Bearer ${token}` },
      });
      toast.add({ title: '刪除成功', color: 'success', icon: 'i-lucide-trash-2' });
      const editingId = editing_task.value?.id;
      await fetchTasks();
      const editingGone = !!editingId && !all_tasks.value.some((t) => t.id === editingId);
      if (closeAfterDelete || editingGone) resetAndClose();
    } catch (err) {
      showDeleteError(err);
    } finally {
      deleting.value = false;
    }
  }

  /**
   * 從主任務的階段列表刪除一個子任務。
   * 刪的是唯一的子任務時，主任務也一起刪掉，成功後關閉編輯視窗；
   * 已載入的清單過期（例如另一個分頁已刪掉其他階段）、重抓後主任務已經不在時也關閉；否則編輯視窗保持開著。
   * @param subtask 要刪的子任務。
   */
  async function onDeleteSubtask(subtask: Task) {
    await deleteTask(subtask, subtaskDeleteConfirmMessage(subtask), isOnlySubtask(subtask));
  }

  /**
   * 刪除編輯視窗中的任務，成功後關閉編輯視窗。
   * 確認文字依任務種類選：主任務列出會一起刪除的子任務，子任務用子任務的確認文字，一般任務用通用的確認文字。
   */
  async function onDelete() {
    const task = editing_task.value;
    if (!task?.id) return;
    await deleteTask(task, deleteConfirmMessage(task), true);
  }

  function deleteConfirmMessage(task: Task): string {
    if (task.is_parent) {
      const subtasks = all_tasks.value
        .filter((t) => t.parent_id === task.id)
        .sort((a, b) => (a.stage ?? 0) - (b.stage ?? 0));
      return parentDeleteConfirmMessage(subtasks);
    }
    if (task.parent_id) return subtaskDeleteConfirmMessage(task);
    return '你確定要刪除這個任務嗎？';
  }

  /**
   * 從列表（例如今日卡片）刪除任務，流程同編輯視窗的刪除：先確認，再連同 Google 日曆事件一起刪除。
   * 編輯視窗開著、而且編輯的任務被刪掉時才會關閉。
   */
  async function onDeleteTask(task: Task) {
    await deleteTask(task, deleteConfirmMessage(task), false);
  }

  function onCancel() {
    resetAndClose();
  }

  return {
    user,
    showEditModal,
    state,
    modelValue,
    minDate,
    displayDate,
    clearDueDate,
    priorityItems,
    validate,
    loading,
    submitting,
    all_tasks,
    editing_task,
    isEditMode,
    fetchTasks,
    startEditTask,
    onSubmit,
    onEdit,
    onDelete,
    onDeleteTask,
    onCancel,
    resetForm,
    willReschedule,
    willReinfer,
    willRemoveEvent,
    maxSubtasks: MAX_SUBTASKS,
    addSubtaskRow,
    removeSubtaskRow,
    isEditingParent,
    isEditingSubtask,
    editingSubtasks,
    insertReleasesLaterStages,
    splitBlockedReason,
    subtaskDraft,
    showSubtaskDraft,
    startAddSubtask,
    cancelAddSubtask,
    onAddSubtask,
    onDeleteSubtask,
    deleting,
  };
}

export const useTaskForm = createSharedComposable(useTaskFormImpl);
