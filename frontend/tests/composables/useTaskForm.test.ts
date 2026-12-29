import { describe, it, expect, vi, beforeEach } from 'vitest';
import { ref } from 'vue';
import { fromDate, getLocalTimeZone } from '@internationalized/date';

// ======== 被測 hook ========
import { AI_PRIORITY, useTaskForm } from '~/composables/useTaskForm';
import type { Task } from '~/types/manualTask';
import { apiError } from '~/tests/support/fetchError';

// ======== Nuxt auto-import 的 global mock ========
const tokenSpy = vi.fn().mockResolvedValue('dummy-token');
const toastSpy = { add: vi.fn() };
const fetchSpy = vi.fn().mockResolvedValue([]);

vi.mock('@clerk/vue', async () => {
  const { ref } = await import('vue');
  const user = ref({ id: 'u1' });
  return {
    useAuth: () => ({ getToken: { value: tokenSpy } }),
    useUser: () => ({ user }),
  };
});
vi.stubGlobal('useToast', () => toastSpy);
vi.stubGlobal('useRuntimeConfig', () => ({ public: { apiBaseUrl: 'http://localhost:8000' } }));
vi.stubGlobal('$fetch', fetchSpy);
// useGoogleCalendarAuth 用到 Nuxt 的 useState
vi.stubGlobal('useState', (_key: string, init: () => unknown) => ref(init()));

const refreshNotificationsSpy = vi.hoisted(() => vi.fn());
vi.mock('@/composables/useNotifications', () => ({
  useNotifications: () => ({ refresh: refreshNotificationsSpy }),
}));

const fetchSchedulableTasksSpy = vi.fn();
vi.mock('~/composables/useSchedulableTasks', () => ({
  useSchedulableTasks: () => ({ fetchSchedulableTasks: fetchSchedulableTasksSpy }),
}));
vi.mock('@/composables/useSchedulableTasks', () => ({
  useSchedulableTasks: () => ({ fetchSchedulableTasks: fetchSchedulableTasksSpy }),
}));
const triggerCalendarReloadSpy = vi.fn();
vi.mock('@/composables/useGoogleCalendar', () => ({
  useGoogleCalendar: () => ({ triggerCalendarReload: triggerCalendarReloadSpy }),
}));

// ======== 共用工具 ========
function fakeTask(id = 't1'): Task {
  return {
    id,
    user_id: 'u1',
    title: '標題',
    description: '敘述',
    priority: 'High',
    status: 'To Do',
    due_date: new Date('2025-06-01T00:00:00Z').toISOString(),
  };
}

// 送出表單的事件，測試只需要 data 這個欄位；型別直接跟著 onSubmit / onEdit 的參數走
type SubmitEvent = Parameters<ReturnType<typeof useTaskForm>['onSubmit']>[0];
const submitEvent = (state: unknown) => ({ data: state }) as unknown as SubmitEvent;

// ======== 測試 ========
describe('useTaskForm', () => {
  beforeEach(() => {
    fetchSpy.mockClear();
    toastSpy.add.mockClear();
    tokenSpy.mockClear();
    fetchSchedulableTasksSpy.mockClear();
    triggerCalendarReloadSpy.mockClear();
  });

  it('預設狀態正確', () => {
    const ctx = useTaskForm();
    expect(ctx.showEditModal.value).toBe(false);
    expect(ctx.editing_task.value).toBe(null);
    expect(ctx.isEditMode.value).toBe(false);
    // 一開始還沒抓過資料，loading 應該是 true，不能跟「抓完發現沒有任務」混在一起判斷
    expect(ctx.loading.value).toBe(true);
  });

  it('startEditTask 能切換為編輯模式', () => {
    const ctx = useTaskForm();
    const t = fakeTask();
    ctx.startEditTask(t);
    expect(ctx.editing_task.value).toEqual(t);
    expect(ctx.isEditMode.value).toBe(true);
    expect(ctx.showEditModal.value).toBe(true);
  });

  it('validate 只要求 title——description/priority 都留給 AI 評估也能送出', () => {
    const ctx = useTaskForm();
    ctx.resetForm();
    ctx.state.title = '標題';

    expect(ctx.validate(ctx.state)).toEqual([]);
  });

  it('validate 標題沒填時擋下來', () => {
    const ctx = useTaskForm();
    ctx.state.title = '';

    expect(ctx.validate(ctx.state)).toEqual([{ name: 'title', message: 'Required' }]);
  });

  it('clearDueDate 把 modelValue 設成 null，displayDate 顯示「無期限」', () => {
    const ctx = useTaskForm();
    ctx.modelValue.value = fromDate(new Date('2025-07-01T00:00:00Z'), getLocalTimeZone());

    ctx.clearDueDate();

    expect(ctx.modelValue.value).toBe(null);
    expect(ctx.displayDate.value).toBe('無期限');
  });

  it('startEditTask 遇到 due_date 是 null 的任務時，modelValue 設成 null 而不是噴例外', () => {
    const ctx = useTaskForm();
    const t = { ...fakeTask(), due_date: null };

    expect(() => ctx.startEditTask(t)).not.toThrow();
    expect(ctx.modelValue.value).toBe(null);
  });

  it('startEditTask 會把既有的 duration/inference_hint 帶進表單', () => {
    const ctx = useTaskForm();
    const t = fakeTask();
    t.duration = 120;
    t.inference_hint = '之前留給 AI 的提醒';
    ctx.startEditTask(t);

    expect(ctx.state.duration).toBe(120);
    expect(ctx.state.inference_hint).toBe('之前留給 AI 的提醒');
  });

  it('fetchTasks 會帶 token 呼叫正確路徑，並在結束後把 loading 設回 false', async () => {
    const ctx = useTaskForm();
    await ctx.fetchTasks();
    expect(fetchSpy).toHaveBeenCalledWith(
      'http://localhost:8000/manual-tasks/me',
      expect.objectContaining({
        method: 'GET',
        headers: { Authorization: 'Bearer dummy-token' },
      }),
    );
    expect(ctx.loading.value).toBe(false);
  });

  // onSubmit/onEdit 內部會等 300ms，要先呼叫、推進 fake timer，最後才 await
  async function submitAndFlushTimers(promiseFactory: () => Promise<unknown>) {
    vi.useFakeTimers();
    const promise = promiseFactory();
    await vi.runAllTimersAsync();
    await promise;
    vi.useRealTimers();
  }

  // ---------- 新增任務 ----------
  it('onSubmit 會 POST 任務並刷新列表', async () => {
    const ctx = useTaskForm();
    ctx.state.title = '新任務';
    ctx.state.description = '內容';
    ctx.state.priority = 'Medium';
    ctx.modelValue.value = fromDate(new Date('2025-07-01T00:00:00Z'), getLocalTimeZone());

    await submitAndFlushTimers(() => ctx.onSubmit(submitEvent(ctx.state)));

    // 第一次呼叫：POST
    expect(fetchSpy).toHaveBeenNthCalledWith(
      1,
      'http://localhost:8000/manual-tasks/',
      expect.objectContaining({ method: 'POST' }),
    );
    // 第二次呼叫：GET (由 fetchTasks)
    expect(fetchSpy).toHaveBeenNthCalledWith(
      2,
      'http://localhost:8000/manual-tasks/me',
      expect.objectContaining({ method: 'GET' }),
    );
    // Toast 成功訊息
    expect(toastSpy.add).toHaveBeenCalledWith(
      expect.objectContaining({ title: '儲存成功', color: 'success' }),
    );
    // 送出流程結束後，按鈕要恢復成可以再按一次的狀態
    expect(ctx.submitting.value).toBe(false);
  });

  it('送出期間重複呼叫 onSubmit 會被擋下來，不會送出第二次請求', async () => {
    const ctx = useTaskForm();
    ctx.state.title = '新任務';
    ctx.state.description = '內容';
    ctx.state.priority = 'Medium';
    ctx.modelValue.value = fromDate(new Date('2025-07-01T00:00:00Z'), getLocalTimeZone());

    vi.useFakeTimers();
    const first = ctx.onSubmit(submitEvent(ctx.state));
    const second = ctx.onSubmit(submitEvent(ctx.state)); // 在第一次還沒結束前手速很快地再按一次
    await vi.runAllTimersAsync();
    await Promise.all([first, second]);
    vi.useRealTimers();

    // POST 只會被打一次，不會因為連點兩下就建出兩筆任務
    const postCalls = fetchSpy.mock.calls.filter(([, options]) => options?.method === 'POST');
    expect(postCalls).toHaveLength(1);
  });

  it('onSubmit 沒填 priority 時，送給後端的是 null（不是空字串）——留給 AI 評估', async () => {
    const ctx = useTaskForm();
    ctx.resetForm();
    ctx.state.title = '新任務';
    ctx.state.description = '內容';
    ctx.modelValue.value = fromDate(new Date('2025-07-01T00:00:00Z'), getLocalTimeZone());

    await submitAndFlushTimers(() => ctx.onSubmit(submitEvent(ctx.state)));

    expect(fetchSpy).toHaveBeenNthCalledWith(
      1,
      'http://localhost:8000/manual-tasks/',
      expect.objectContaining({ body: expect.objectContaining({ priority: null }) }),
    );
  });

  it('onSubmit 沒填 duration 時，送給後端的是 null（不是空字串）', async () => {
    const ctx = useTaskForm();
    ctx.state.title = '新任務';
    ctx.state.description = '內容';
    ctx.state.priority = 'Medium';
    ctx.state.duration = '';
    ctx.modelValue.value = fromDate(new Date('2025-07-01T00:00:00Z'), getLocalTimeZone());

    await submitAndFlushTimers(() => ctx.onSubmit(submitEvent(ctx.state)));

    expect(fetchSpy).toHaveBeenNthCalledWith(
      1,
      'http://localhost:8000/manual-tasks/',
      expect.objectContaining({ body: expect.objectContaining({ duration: null }) }),
    );
  });

  it('onSubmit 選了「無期限」時，送給後端的 due_date 是 null', async () => {
    const ctx = useTaskForm();
    ctx.state.title = '新任務';
    ctx.state.description = '';
    ctx.state.priority = 'Medium';
    ctx.clearDueDate();

    await submitAndFlushTimers(() => ctx.onSubmit(submitEvent(ctx.state)));

    expect(fetchSpy).toHaveBeenNthCalledWith(
      1,
      'http://localhost:8000/manual-tasks/',
      expect.objectContaining({ body: expect.objectContaining({ due_date: null }) }),
    );
  });

  it('onSubmit 有填 inference_hint 時，會一起送給後端', async () => {
    const ctx = useTaskForm();
    ctx.state.title = '新任務';
    ctx.state.description = '內容';
    ctx.state.priority = 'Medium';
    ctx.state.duration = '';
    ctx.state.inference_hint = '這比想像中難，可能要抓長一點';
    ctx.modelValue.value = fromDate(new Date('2025-07-01T00:00:00Z'), getLocalTimeZone());

    await submitAndFlushTimers(() => ctx.onSubmit(submitEvent(ctx.state)));

    expect(fetchSpy).toHaveBeenNthCalledWith(
      1,
      'http://localhost:8000/manual-tasks/',
      expect.objectContaining({
        body: expect.objectContaining({ inference_hint: '這比想像中難，可能要抓長一點' }),
      }),
    );
  });

  it('onSubmit 沒填 inference_hint 時，送給後端的是 null', async () => {
    const ctx = useTaskForm();
    ctx.state.title = '新任務';
    ctx.state.description = '內容';
    ctx.state.priority = 'Medium';
    ctx.state.duration = '';
    ctx.state.inference_hint = '';
    ctx.modelValue.value = fromDate(new Date('2025-07-01T00:00:00Z'), getLocalTimeZone());

    await submitAndFlushTimers(() => ctx.onSubmit(submitEvent(ctx.state)));

    expect(fetchSpy).toHaveBeenNthCalledWith(
      1,
      'http://localhost:8000/manual-tasks/',
      expect.objectContaining({ body: expect.objectContaining({ inference_hint: null }) }),
    );
  });

  it('onSubmit 有填 duration 時，送給後端的是數字', async () => {
    const ctx = useTaskForm();
    ctx.state.title = '新任務';
    ctx.state.description = '內容';
    ctx.state.priority = 'Medium';
    ctx.state.duration = '90';
    ctx.modelValue.value = fromDate(new Date('2025-07-01T00:00:00Z'), getLocalTimeZone());

    await submitAndFlushTimers(() => ctx.onSubmit(submitEvent(ctx.state)));

    expect(fetchSpy).toHaveBeenNthCalledWith(
      1,
      'http://localhost:8000/manual-tasks/',
      expect.objectContaining({ body: expect.objectContaining({ duration: 90 }) }),
    );
  });

  it('後端回傳 inferred_fields 時，顯示 AI 補值提示而不是「儲存成功」', async () => {
    const ctx = useTaskForm();
    ctx.state.title = '新任務';
    ctx.state.description = '內容';
    ctx.state.priority = 'Medium';
    ctx.state.duration = '';
    ctx.modelValue.value = fromDate(new Date('2025-07-01T00:00:00Z'), getLocalTimeZone());

    fetchSpy.mockResolvedValueOnce({
      id: 't1',
      priority: 'Medium',
      duration: 180,
      inferred_fields: ['duration'],
      inference_reason: '報告類任務通常需要較長時間準備',
    });

    await submitAndFlushTimers(() => ctx.onSubmit(submitEvent(ctx.state)));

    expect(toastSpy.add).toHaveBeenCalledWith(
      expect.objectContaining({
        title: '已建立，AI 幫你補上 預估時長：180 分鐘',
        description: '報告類任務通常需要較長時間準備',
        color: 'info',
      }),
    );
    expect(toastSpy.add).not.toHaveBeenCalledWith(expect.objectContaining({ title: '儲存成功' }));
  });

  it('issue-117 AC19：一般任務 AI 補了優先權時，標題的優先權用中文', async () => {
    const ctx = useTaskForm();
    ctx.state.title = '新任務';
    ctx.modelValue.value = fromDate(new Date('2025-07-01T00:00:00Z'), getLocalTimeZone());
    fetchSpy.mockResolvedValueOnce({
      id: 't1',
      priority: 'High',
      duration: 60,
      inferred_fields: ['priority'],
      inference_reason: '期限很近',
    });

    await submitAndFlushTimers(() => ctx.onSubmit(submitEvent(ctx.state)));

    expect(toastSpy.add.mock.calls[0]![0].title).toBe('已建立，AI 幫你補上 優先權：高');
  });

  it('後端沒有推斷任何欄位時，維持顯示「儲存成功」', async () => {
    const ctx = useTaskForm();
    ctx.state.title = '新任務';
    ctx.state.description = '內容';
    ctx.state.priority = 'Medium';
    ctx.state.duration = '60';
    ctx.modelValue.value = fromDate(new Date('2025-07-01T00:00:00Z'), getLocalTimeZone());

    fetchSpy.mockResolvedValueOnce({
      id: 't1',
      priority: 'Medium',
      duration: 60,
      inferred_fields: [],
      inference_reason: null,
    });

    await submitAndFlushTimers(() => ctx.onSubmit(submitEvent(ctx.state)));

    expect(toastSpy.add).toHaveBeenCalledWith(
      expect.objectContaining({ title: '儲存成功', color: 'success' }),
    );
  });

  // ---------- 編輯任務 ----------
  it('issue-242-sync-bell AC16：onEdit 成功後重新讀取鈴鐺，失敗時不讀', async () => {
    refreshNotificationsSpy.mockClear();
    const ctx = useTaskForm();
    ctx.startEditTask(fakeTask('t2'));
    await submitAndFlushTimers(() => ctx.onEdit(submitEvent(ctx.state)));
    expect(refreshNotificationsSpy).toHaveBeenCalledTimes(1);

    ctx.startEditTask(fakeTask('t3'));
    fetchSpy.mockRejectedValueOnce(new Error('boom'));
    await submitAndFlushTimers(() => ctx.onEdit(submitEvent(ctx.state)));
    expect(refreshNotificationsSpy).toHaveBeenCalledTimes(1);
  });

  it('onEdit 會 PUT 任務並刷新列表', async () => {
    const ctx = useTaskForm();
    const t = fakeTask('t2');
    ctx.startEditTask(t);
    ctx.state.title = '更新後標題';

    await submitAndFlushTimers(() => ctx.onEdit(submitEvent(ctx.state)));

    expect(fetchSpy).toHaveBeenNthCalledWith(
      1,
      `http://localhost:8000/manual-tasks/${t.id}`,
      expect.objectContaining({ method: 'PUT' }),
    );
    expect(fetchSpy).toHaveBeenNthCalledWith(
      2,
      'http://localhost:8000/manual-tasks/me',
      expect.objectContaining({ method: 'GET' }),
    );
    expect(toastSpy.add).toHaveBeenCalledWith(
      expect.objectContaining({ title: '儲存成功', color: 'success' }),
    );
  });

  it('AC7：收到帶 Z 的截止日、不改截止日直接儲存，PUT 送出的是同一個時間點（台北時區不會早 8 小時）', async () => {
    const ctx = useTaskForm();
    ctx.startEditTask({ ...fakeTask('t3'), due_date: '2030-01-09T16:00:00Z' });
    ctx.state.title = '只改標題';

    await submitAndFlushTimers(() => ctx.onEdit(submitEvent(ctx.state)));

    const [, options] = fetchSpy.mock.calls[0];
    expect(options.method).toBe('PUT');
    expect(options.body.due_date).toBe('2030-01-09T16:00:00.000Z');
  });

  // ---------- 刪除任務 ----------
  it('onDelete 會 DELETE 任務並刷新列表', async () => {
    const ctx = useTaskForm();
    const t = fakeTask('t3');
    ctx.startEditTask(t);

    // 讓 confirm 一定回 true
    vi.stubGlobal(
      'window',
      Object.assign({}, globalThis.window, {
        confirm: () => true,
      }),
    );

    vi.useFakeTimers();
    await ctx.onDelete();

    expect(fetchSpy).toHaveBeenNthCalledWith(
      1,
      `http://localhost:8000/manual-tasks/${t.id}`,
      expect.objectContaining({ method: 'DELETE' }),
    );
    await vi.runAllTimersAsync();
    expect(fetchSpy).toHaveBeenNthCalledWith(
      2,
      'http://localhost:8000/manual-tasks/me',
      expect.objectContaining({ method: 'GET' }),
    );
    expect(toastSpy.add).toHaveBeenCalledWith(
      expect.objectContaining({ title: '刪除成功', color: 'success' }),
    );
    vi.useRealTimers();
  });
  // ---------- 顯示、表單開關 ----------
  it('startEditTask(null) 切換成新增模式並清空表單，但一樣打開 Modal', () => {
    const ctx = useTaskForm();
    ctx.startEditTask(fakeTask());
    ctx.state.title = '舊的標題';

    ctx.startEditTask(null);

    expect(ctx.editing_task.value).toBe(null);
    expect(ctx.isEditMode.value).toBe(false);
    expect(ctx.state.title).toBe('');
    expect(ctx.showEditModal.value).toBe(true);
  });

  it('onCancel 清空表單、離開編輯模式並關閉 Modal', () => {
    const ctx = useTaskForm();
    ctx.startEditTask(fakeTask());

    ctx.onCancel();

    expect(ctx.showEditModal.value).toBe(false);
    expect(ctx.editing_task.value).toBe(null);
    expect(ctx.state.title).toBe('');
  });

  // ---------- 載入任務失敗 ----------
  it('fetchTasks API 失敗時保留原本的清單，loading 一樣會結束', async () => {
    const ctx = useTaskForm();
    ctx.all_tasks.value = [fakeTask('keep')];
    fetchSpy.mockRejectedValueOnce(new Error('boom'));
    vi.spyOn(console, 'error').mockImplementationOnce(() => {});

    await ctx.fetchTasks();

    expect(ctx.all_tasks.value.map((t) => t.id)).toEqual(['keep']);
    expect(ctx.loading.value).toBe(false);
  });

  // ---------- 新增任務：邊界情況 ----------
  it('onSubmit：duration 不是數字時送 null，不能送 NaN 給後端', async () => {
    const ctx = useTaskForm();
    ctx.startEditTask(null);
    ctx.state.title = '任務';
    ctx.state.duration = 'abc';
    fetchSpy.mockResolvedValueOnce({ id: 't1' });

    await submitAndFlushTimers(() => ctx.onSubmit(submitEvent(ctx.state)));

    expect(fetchSpy.mock.calls[0][1].body.duration).toBe(null);
  });

  it('onSubmit 失敗時顯示錯誤、Modal 保持開著讓使用者重試，送出狀態要恢復', async () => {
    const ctx = useTaskForm();
    ctx.startEditTask(null);
    ctx.state.title = '任務';
    fetchSpy.mockRejectedValueOnce(new Error('boom'));
    vi.spyOn(console, 'error').mockImplementationOnce(() => {});

    await ctx.onSubmit(submitEvent(ctx.state));

    expect(toastSpy.add).toHaveBeenCalledWith(
      expect.objectContaining({ title: '儲存失敗', color: 'error' }),
    );
    expect(ctx.showEditModal.value).toBe(true);
    expect(ctx.state.title).toBe('任務'); // 使用者填的內容不能被清掉
    expect(ctx.submitting.value).toBe(false);
  });

  it('onSubmit 失敗後重試，兩次請求帶相同的 Idempotency-Key，後端才不會重複建立', async () => {
    const ctx = useTaskForm();
    ctx.startEditTask(null);
    ctx.state.title = '任務';
    fetchSpy.mockRejectedValueOnce(new Error('timeout'));
    vi.spyOn(console, 'error').mockImplementationOnce(() => {});

    await ctx.onSubmit(submitEvent(ctx.state));
    await submitAndFlushTimers(() => ctx.onSubmit(submitEvent(ctx.state)));

    const keys = fetchSpy.mock.calls
      .filter(([, options]) => options?.method === 'POST')
      .map(([, options]) => options.headers['Idempotency-Key']);
    expect(keys).toHaveLength(2);
    expect(keys[0]).toBeTruthy();
    expect(keys[1]).toBe(keys[0]);
  });

  it('建立成功後再新增下一個任務，會換一個新的 Idempotency-Key', async () => {
    const ctx = useTaskForm();
    ctx.startEditTask(null);
    ctx.state.title = '第一個';
    await submitAndFlushTimers(() => ctx.onSubmit(submitEvent(ctx.state)));
    ctx.state.title = '第二個';
    await submitAndFlushTimers(() => ctx.onSubmit(submitEvent(ctx.state)));

    const keys = fetchSpy.mock.calls
      .filter(([, options]) => options?.method === 'POST')
      .map(([, options]) => options.headers['Idempotency-Key']);
    expect(keys).toHaveLength(2);
    expect(keys[1]).not.toBe(keys[0]);
  });

  describe('新增階段的 Idempotency-Key（issue-38）', () => {
    const subtaskKeys = () =>
      fetchSpy.mock.calls
        .filter(([url, options]) => options?.method === 'POST' && String(url).endsWith('/subtasks'))
        .map(([, options]) => options.headers['Idempotency-Key']);

    function openDraft(ctx: ReturnType<typeof useTaskForm>) {
      ctx.startAddSubtask();
      ctx.subtaskDraft.title = '新階段';
      ctx.subtaskDraft.priority = 'High';
      ctx.subtaskDraft.duration = '30';
    }

    it('issue-38 AC1：新增階段失敗後在同一個草稿重送，兩次請求帶同一個 Idempotency-Key', async () => {
      const ctx = useTaskForm();
      ctx.startEditTask(parentTask(2));
      openDraft(ctx);
      fetchSpy.mockRejectedValueOnce(new Error('timeout'));
      vi.spyOn(console, 'error').mockImplementationOnce(() => {});

      await ctx.onAddSubtask();
      await ctx.onAddSubtask();

      const keys = subtaskKeys();
      expect(keys).toHaveLength(2);
      expect(keys[0]).toBeTruthy();
      expect(keys[1]).toBe(keys[0]);
    });

    it('issue-38 AC2：新增階段成功後再打開草稿新增下一個，Idempotency-Key 不同', async () => {
      const ctx = useTaskForm();
      ctx.startEditTask(parentTask(2));
      const mockAddSuccess = () => {
        fetchSpy.mockResolvedValueOnce({
          id: parentTask(2).id,
          is_parent: true,
          subtasks: [],
          priority_adjustments: [],
        });
        fetchSpy.mockResolvedValueOnce([parentTask(3)]);
      };
      mockAddSuccess();
      openDraft(ctx);
      await ctx.onAddSubtask();
      mockAddSuccess();
      openDraft(ctx);
      await ctx.onAddSubtask();

      const keys = subtaskKeys();
      expect(keys).toHaveLength(2);
      expect(keys[0]).toBeTruthy();
      expect(keys[1]).not.toBe(keys[0]);
    });

    it('issue-38 AC3：取消草稿後重新打開再送出，Idempotency-Key 和取消前的不同', async () => {
      const ctx = useTaskForm();
      ctx.startEditTask(parentTask(2));
      openDraft(ctx);
      fetchSpy.mockRejectedValueOnce(new Error('timeout'));
      vi.spyOn(console, 'error').mockImplementationOnce(() => {});
      await ctx.onAddSubtask();
      ctx.cancelAddSubtask();
      openDraft(ctx);
      await ctx.onAddSubtask();

      const keys = subtaskKeys();
      expect(keys).toHaveLength(2);
      expect(keys[0]).toBeTruthy();
      expect(keys[1]).not.toBe(keys[0]);
    });
  });

  // ---------- 編輯任務：邊界情況 ----------
  it('送出期間重複呼叫 onEdit 會被擋下來，不會送出第二次請求', async () => {
    const ctx = useTaskForm();
    ctx.startEditTask(fakeTask('t2'));

    await submitAndFlushTimers(async () => {
      const first = ctx.onEdit(submitEvent(ctx.state));
      const second = ctx.onEdit(submitEvent(ctx.state));
      await Promise.all([first, second]);
    });

    const putCalls = fetchSpy.mock.calls.filter(([, opts]) => opts?.method === 'PUT');
    expect(putCalls).toHaveLength(1);
  });

  it('onEdit 改成「無期限」時，送給後端的 due_date 是 null', async () => {
    const ctx = useTaskForm();
    ctx.startEditTask(fakeTask('t2'));
    ctx.clearDueDate();

    await submitAndFlushTimers(() => ctx.onEdit(submitEvent(ctx.state)));

    expect(fetchSpy.mock.calls[0][1].body.due_date).toBe(null);
  });

  it('onEdit 失敗時顯示錯誤，Modal 保持開著', async () => {
    const ctx = useTaskForm();
    ctx.startEditTask(fakeTask('t2'));
    fetchSpy.mockRejectedValueOnce(new Error('boom'));
    vi.spyOn(console, 'error').mockImplementationOnce(() => {});

    await ctx.onEdit(submitEvent(ctx.state));

    expect(toastSpy.add).toHaveBeenCalledWith(
      expect.objectContaining({ title: '儲存失敗', color: 'error' }),
    );
    expect(ctx.showEditModal.value).toBe(true);
    expect(ctx.submitting.value).toBe(false);
  });

  // ---------- 刪除任務：邊界情況 ----------
  it('onDelete 使用者在確認框按取消時不刪除', async () => {
    const ctx = useTaskForm();
    ctx.startEditTask(fakeTask('t3'));
    vi.stubGlobal('window', Object.assign({}, globalThis.window, { confirm: () => false }));

    await ctx.onDelete();

    expect(fetchSpy).not.toHaveBeenCalled();
    expect(ctx.showEditModal.value).toBe(true);
  });

  it('onDelete 失敗時顯示錯誤，Modal 保持開著', async () => {
    const ctx = useTaskForm();
    ctx.startEditTask(fakeTask('t3'));
    vi.stubGlobal('window', Object.assign({}, globalThis.window, { confirm: () => true }));
    fetchSpy.mockRejectedValueOnce(new Error('boom'));
    vi.spyOn(console, 'error').mockImplementationOnce(() => {});

    await ctx.onDelete();

    expect(toastSpy.add).toHaveBeenCalledWith(
      expect.objectContaining({ title: '刪除失敗', color: 'error' }),
    );
    expect(ctx.showEditModal.value).toBe(true);
  });

  // ---------- 階段任務 ----------

  // FetchError 的形狀：狀態碼和後端的 detail

  function fillStagedForm(ctx: ReturnType<typeof useTaskForm>) {
    ctx.resetForm();
    ctx.state.title = '期末報告';
    ctx.state.description = '資料結構';
    ctx.addSubtaskRow();
    ctx.addSubtaskRow();
    ctx.state.subtasks[0]!.title = '蒐集資料';
    ctx.state.subtasks[0]!.priority = 'High';
    ctx.state.subtasks[0]!.duration = '30';
    ctx.state.subtasks[0]!.due_date = '2030-01-05';
    ctx.state.subtasks[1]!.title = '寫初稿';
  }

  const parentTask = (subtaskCount = 2): Task => ({
    ...fakeTask('p1'),
    priority: null,
    duration: null,
    is_parent: true,
    progress: { done: 0, total: subtaskCount },
  });
  const subtaskOf = (parentId: string, stage: number): Task => ({
    ...fakeTask(`${parentId}-s${stage}`),
    parent_id: parentId,
    stage,
    title: `階段${stage}`,
  });

  it('AC2：不加子任務時，送出的內容和現在一樣（帶 status，沒有 subtasks）', async () => {
    const ctx = useTaskForm();
    ctx.resetForm();
    ctx.state.title = '一般任務';
    ctx.state.priority = 'Low';

    await submitAndFlushTimers(() => ctx.onSubmit(submitEvent(ctx.state)));

    const body = fetchSpy.mock.calls[0]![1].body;
    expect(body).toMatchObject({ title: '一般任務', status: 'To Do', priority: 'Low' });
    expect(body).not.toHaveProperty('subtasks');
  });

  it('AC1：加了子任務時，送出主任務的標題、描述、截止日和依順序排列的子任務；主任務不帶優先序、時長、提醒、狀態', async () => {
    const ctx = useTaskForm();
    fillStagedForm(ctx);
    fetchSpy.mockResolvedValueOnce({
      id: 'p1',
      is_parent: true,
      subtasks: [],
      priority_adjustments: [],
    });

    await submitAndFlushTimers(() => ctx.onSubmit(submitEvent(ctx.state)));

    const body = fetchSpy.mock.calls[0]![1].body;
    expect(Object.keys(body).sort()).toEqual(['description', 'due_date', 'subtasks', 'title']);
    expect(body.subtasks).toEqual([
      {
        title: '蒐集資料',
        priority: 'High',
        duration: 30,
        due_date: new Date(2030, 0, 5).toISOString(),
      },
      { title: '寫初稿', priority: null, duration: null, due_date: null },
    ]);
  });

  it('最多只能加 10 個子任務列', () => {
    const ctx = useTaskForm();
    ctx.resetForm();
    for (let i = 0; i < 12; i++) ctx.addSubtaskRow();

    expect(ctx.state.subtasks).toHaveLength(10);
  });

  const stage = (id: string, title: string, extra: Partial<Task> = {}): Task => ({
    ...fakeTask(id),
    title,
    priority: 'Medium',
    duration: 60,
    inferred_fields: [],
    ...extra,
  });
  // 共用的建立階段任務回應 R1（issue-117）
  const r1Subtasks = () => [
    stage('s1', '蒐集資料', {
      priority: 'High',
      duration: 60,
      inferred_fields: ['priority', 'duration'],
      inference_reason: '資料量大',
    }),
    stage('s2', '寫初稿', { duration: 120 }),
    stage('s3', '排版', {
      duration: 30,
      inferred_fields: ['duration'],
      inference_reason: '排版通常很快',
    }),
  ];
  const createStaged = async (
    ctx: ReturnType<typeof useTaskForm>,
    subtasks: Task[],
    priority_adjustments: object[] = [],
  ) => {
    fillStagedForm(ctx);
    fetchSpy.mockResolvedValueOnce({ id: 'p1', is_parent: true, subtasks, priority_adjustments });
    await submitAndFlushTimers(() => ctx.onSubmit(submitEvent(ctx.state)));
    return toastSpy.add.mock.calls[0]![0];
  };
  const adj = (subtask_id: string, from: string, to: string, compared: string) => ({
    subtask_id,
    from_priority: from,
    to_priority: to,
    compared_subtask_id: compared,
  });
  const HEADER_OLD = '因後面階段比前面優先序高，已自動調整優先序：';

  it('issue-117 AC1、AC2、AC5、AC4：建立階段任務時標題寫補值的階段數，說明文字依序列出有補值的階段，用 AI 樣式顯示 10 秒', async () => {
    const toast = await createStaged(useTaskForm(), r1Subtasks());

    expect(toast.title).toBe('已建立主任務和 3 個階段，AI 幫 2 個階段補上欄位');
    expect(toast.description.split('\n')).toEqual([
      '「蒐集資料」：優先權：高、預估時長：60 分鐘',
      'AI 的理由：資料量大',
      '「排版」：預估時長：30 分鐘',
      'AI 的理由：排版通常很快',
    ]);
    expect(toast).toMatchObject({
      color: 'info',
      icon: 'i-lucide-sparkles',
      duration: 10000,
    });
    expect(toast.ui?.description).toContain('whitespace-pre-line');
  });

  it('issue-117 AC3：所有階段都是使用者填齊時，標題沒有 AI 字樣、沒有說明文字，用成功樣式、不指定顯示時間', async () => {
    const subtasks = r1Subtasks().map((s) => ({ ...s, inferred_fields: [] }));
    const toast = await createStaged(useTaskForm(), subtasks);

    expect(toast.title).toBe('已建立主任務和 3 個階段');
    expect(toast.description).toBeUndefined();
    expect(toast).toMatchObject({ color: 'success', icon: 'i-lucide-check' });
    expect(toast.duration).toBeUndefined();
  });

  it('issue-117 AC6：inference_reason 是空字串或 null 時，那一段只有第一行', async () => {
    const subtasks = r1Subtasks();
    subtasks[0]!.inference_reason = '';
    subtasks[2]!.inference_reason = null;
    const toast = await createStaged(useTaskForm(), subtasks);

    expect(toast.description.split('\n')).toEqual([
      '「蒐集資料」：優先權：高、預估時長：60 分鐘',
      '「排版」：預估時長：30 分鐘',
    ]);
  });

  const adjustedPair = () => [
    stage('s1', '蒐集資料'),
    stage('s2', '寫初稿', {
      duration: 120,
      inferred_fields: ['priority', 'duration'],
      inference_reason: '期限很近',
    }),
  ];

  it('issue-117 AC7、AC9：比較的階段在前面時括號寫「前一個階段」，也不再出現舊的調整標題', async () => {
    const toast = await createStaged(useTaskForm(), adjustedPair(), [
      adj('s2', 'High', 'Medium', 's1'),
    ]);

    expect(toast.description.split('\n')).toEqual([
      '「寫初稿」：優先權：中（AI 判斷為「高」，但前一個階段「蒐集資料」是「中」，已改成「中」）、預估時長：120 分鐘',
      'AI 的理由：期限很近',
    ]);
    expect(toast.description).not.toContain(HEADER_OLD);
  });

  it('issue-117 AC7：比較的階段目前的優先權被改過時，括號裡仍寫 to_priority', async () => {
    const subtasks = adjustedPair();
    subtasks[0]!.priority = 'High';
    const toast = await createStaged(useTaskForm(), subtasks, [adj('s2', 'High', 'Medium', 's1')]);

    expect(toast.description.split('\n')[0]).toBe(
      '「寫初稿」：優先權：中（AI 判斷為「高」，但前一個階段「蒐集資料」是「中」，已改成「中」）、預估時長：120 分鐘',
    );
  });

  it('issue-117 AC8：比較的階段在後面時括號寫「後面的階段」', async () => {
    const subtasks = [
      stage('s1', '蒐集資料', {
        inferred_fields: ['priority'],
        inference_reason: '可以慢慢來',
      }),
      stage('s2', '寫初稿'),
    ];
    const toast = await createStaged(useTaskForm(), subtasks, [adj('s1', 'Low', 'Medium', 's2')]);

    expect(toast.description.split('\n')).toEqual([
      '「蒐集資料」：優先權：中（AI 判斷為「低」，但後面的階段「寫初稿」是「中」，已改成「中」）',
      'AI 的理由：可以慢慢來',
    ]);
  });

  it('issue-117 AC10：比較的階段不在回應的 subtasks 裡時，括號只寫自動調整', async () => {
    const toast = await createStaged(useTaskForm(), adjustedPair(), [
      adj('s2', 'High', 'Medium', 'gone'),
    ]);

    expect(toast.description.split('\n')[0]).toBe(
      '「寫初稿」：優先權：中（AI 判斷為「高」，已自動調整為「中」）、預估時長：120 分鐘',
    );
  });

  it('issue-117 AC11：階段目前的優先權不等於 to_priority 時，不寫括號', async () => {
    const subtasks = adjustedPair();
    subtasks[1]!.priority = 'High';
    const toast = await createStaged(useTaskForm(), subtasks, [adj('s2', 'High', 'Medium', 's1')]);

    expect(toast.description.split('\n')[0]).toBe('「寫初稿」：優先權：高、預估時長：120 分鐘');
  });

  // 編輯主任務 p1（已載入階段 a、b），在位置 2 新增
  const addStageAt2 = async (response: { subtasks: Task[]; adjustments?: object[] }) => {
    const ctx = useTaskForm();
    ctx.all_tasks.value = [
      parentTask(),
      { ...subtaskOf('p1', 1), id: 'a' },
      { ...subtaskOf('p1', 2), id: 'b' },
    ];
    ctx.startEditTask(ctx.all_tasks.value[0]!);
    ctx.startAddSubtask(2);
    ctx.subtaskDraft.title = '插入的階段';
    fetchSpy.mockResolvedValueOnce({
      id: 'p1',
      is_parent: true,
      subtasks: response.subtasks,
      priority_adjustments: response.adjustments ?? [],
    });
    fetchSpy.mockResolvedValueOnce([parentTask(3)]);
    await ctx.onAddSubtask();
    return toastSpy.add.mock.calls[0]![0];
  };
  const addedSubtasks = (newExtra: Partial<Task> = {}, aExtra: Partial<Task> = {}) => [
    stage('a', '階段一', {
      inferred_fields: ['priority'],
      inference_reason: '舊理由',
      ...aExtra,
    }),
    stage('new', '插入的階段', {
      duration: 45,
      inferred_fields: ['duration'],
      inference_reason: '中等份量',
      ...newExtra,
    }),
    stage('b', '階段二'),
  ];

  it('issue-242-sync-bell AC16：插入新階段成功後重新讀取鈴鐺', async () => {
    refreshNotificationsSpy.mockClear();
    await addStageAt2({ subtasks: [stage('a', '階段一'), stage('new', '插入的階段')] });
    expect(refreshNotificationsSpy).toHaveBeenCalledTimes(1);
  });

  it('issue-117 AC12、AC13：新增單一階段、新階段有補值時，只列新階段，用 AI 樣式顯示 10 秒', async () => {
    const toast = await addStageAt2({ subtasks: addedSubtasks() });

    expect(toast.title).toBe('已新增階段，AI 幫你補上欄位');
    expect(toast.description.split('\n')).toEqual([
      '「插入的階段」：預估時長：45 分鐘',
      'AI 的理由：中等份量',
    ]);
    expect(toast).toMatchObject({ color: 'info', icon: 'i-lucide-sparkles', duration: 10000 });
  });

  it('issue-117 AC14：新增單一階段、新階段是使用者填齊時，標題是「已新增階段」，沒有說明文字，用成功樣式', async () => {
    const toast = await addStageAt2({ subtasks: addedSubtasks({ inferred_fields: [] }) });

    expect(toast.title).toBe('已新增階段');
    expect(toast.description).toBeUndefined();
    expect(toast).toMatchObject({ color: 'success', icon: 'i-lucide-check' });
    expect(toast.duration).toBeUndefined();
  });

  const adjustedNew = { inferred_fields: ['priority', 'duration'] };

  it('issue-117 AC15：新增單一階段、新階段的優先序被調整時，調整說明在新階段那一段', async () => {
    const toast = await addStageAt2({
      subtasks: addedSubtasks(adjustedNew, { priority: 'Medium' }),
      adjustments: [adj('new', 'High', 'Medium', 'a')],
    });

    expect(toast.description.split('\n')[0]).toBe(
      '「插入的階段」：優先權：中（AI 判斷為「高」，但前一個階段「階段一」是「中」，已改成「中」）、預估時長：45 分鐘',
    );
  });

  it('issue-117 AC16：一般任務新增第 1 個階段時，列出新階段', async () => {
    const ctx = useTaskForm();
    ctx.all_tasks.value = [fakeTask('t1')];
    ctx.startEditTask(ctx.all_tasks.value[0]!);
    ctx.startAddSubtask();
    ctx.subtaskDraft.title = '第一步';
    fetchSpy.mockResolvedValueOnce({
      id: 't1',
      is_parent: true,
      subtasks: [
        stage('new', '第一步', {
          priority: 'Low',
          inferred_fields: ['priority'],
          inference_reason: '不急',
        }),
      ],
      priority_adjustments: [],
    });
    fetchSpy.mockResolvedValueOnce([parentTask(1)]);

    await ctx.onAddSubtask();

    const toast = toastSpy.add.mock.calls[0]![0];
    expect(toast.title).toBe('已新增階段，AI 幫你補上欄位');
    expect(toast.description.split('\n')).toEqual(['「第一步」：優先權：低', 'AI 的理由：不急']);
  });

  it('issue-117 AC17：回應裡有 2 個送出前沒有的階段、沒有調整時，找不到新階段，不說明 AI 補了什麼', async () => {
    const toast = await addStageAt2({
      subtasks: [
        ...addedSubtasks(),
        stage('other', '別的分頁新增', { inferred_fields: ['duration'] }),
      ],
    });

    expect(toast.title).toBe('已新增階段');
    expect(toast.description).toBeUndefined();
    expect(toast).toMatchObject({ color: 'success', icon: 'i-lucide-check' });
    expect(toast.duration).toBeUndefined();
  });

  it('issue-117 AC18：回應裡有 2 個送出前沒有的階段、調整指向其中一個時，列出那一個', async () => {
    const toast = await addStageAt2({
      subtasks: [
        ...addedSubtasks(adjustedNew, { priority: 'Medium' }),
        stage('other', '別的分頁新增', { inferred_fields: ['duration'] }),
      ],
      adjustments: [adj('new', 'High', 'Medium', 'a')],
    });

    expect(toast.description.split('\n')).toEqual([
      '「插入的階段」：優先權：中（AI 判斷為「高」，但前一個階段「階段一」是「中」，已改成「中」）、預估時長：45 分鐘',
      'AI 的理由：中等份量',
    ]);
  });

  it('AC4：一次建立失敗時保留整份表單（含子任務），並顯示後端說明的原因', async () => {
    const ctx = useTaskForm();
    fillStagedForm(ctx);
    fetchSpy.mockRejectedValueOnce(
      apiError('INVALID_REQUEST', '階段 2 的截止日不能晚於主任務的截止日'),
    );
    vi.spyOn(console, 'error').mockImplementationOnce(() => {});

    await ctx.onSubmit(submitEvent(ctx.state));

    expect(ctx.state.title).toBe('期末報告');
    expect(ctx.state.subtasks.map((s) => s.title)).toEqual(['蒐集資料', '寫初稿']);
    expect(toastSpy.add).toHaveBeenCalledWith(
      expect.objectContaining({
        color: 'error',
        description: '階段 2 的截止日不能晚於主任務的截止日',
      }),
    );
  });

  // ---------- issue-100：被限流時的說明 ----------
  const RATE_LIMIT_HINT = '也可以自己填寫優先度與所需時間後再送出';
  const lastErrorToast = () =>
    toastSpy.add.mock.calls
      .map((c) => c[0] as { color?: string; description?: string })
      .filter((t) => t.color === 'error')
      .at(-1);

  // priority 不給時維持表單的預設值（交給 AI 判斷）
  function fillPlainForm(
    ctx: ReturnType<typeof useTaskForm>,
    priority: string | undefined,
    duration: string,
  ) {
    ctx.resetForm();
    ctx.state.title = '新任務';
    ctx.state.description = '內容';
    if (priority !== undefined) ctx.state.priority = priority;
    ctx.state.duration = duration;
  }

  it('AC43、AC45：建立任務沒填優先度被限流 → 說明不含後端 detail，改提示自己填寫', async () => {
    const ctx = useTaskForm();
    fillPlainForm(ctx, undefined, '60');
    fetchSpy.mockRejectedValueOnce(apiError('RATE_LIMITED', '後端限流說明'));
    vi.spyOn(console, 'error').mockImplementationOnce(() => {});

    await ctx.onSubmit(submitEvent(ctx.state));

    expect(lastErrorToast()?.description).toBe(RATE_LIMIT_HINT);
    expect(JSON.stringify(toastSpy.add.mock.calls)).not.toContain('後端限流說明');
  });

  it('AC47：建立任務兩個欄位都填了被限流 → toast 沒有說明', async () => {
    const ctx = useTaskForm();
    fillPlainForm(ctx, 'High', '60');
    fetchSpy.mockRejectedValueOnce(apiError('RATE_LIMITED', '後端限流說明'));
    vi.spyOn(console, 'error').mockImplementationOnce(() => {});

    await ctx.onSubmit(submitEvent(ctx.state));

    expect(lastErrorToast()?.description).toBeUndefined();
  });

  it('AC45：帶階段建立時，有階段沒填優先度或所需時間被限流 → 提示自己填寫', async () => {
    const ctx = useTaskForm();
    fillStagedForm(ctx);
    fetchSpy.mockRejectedValueOnce(apiError('RATE_LIMITED', '後端限流說明'));
    vi.spyOn(console, 'error').mockImplementationOnce(() => {});

    await ctx.onSubmit(submitEvent(ctx.state));

    expect(lastErrorToast()?.description).toBe(RATE_LIMIT_HINT);
  });

  it('AC45：帶階段建立時，所有階段的時長都有填、優先序維持交給 AI 被限流 → 提示自己填寫', async () => {
    const ctx = useTaskForm();
    fillStagedForm(ctx);
    ctx.state.subtasks[1]!.duration = '30';
    fetchSpy.mockRejectedValueOnce(apiError('RATE_LIMITED', '後端限流說明'));
    vi.spyOn(console, 'error').mockImplementationOnce(() => {});

    await ctx.onSubmit(submitEvent(ctx.state));

    expect(lastErrorToast()?.description).toBe(RATE_LIMIT_HINT);
  });

  it('AC46：新增階段時長有填、優先序維持交給 AI 被限流 → 提示自己填寫', async () => {
    const ctx = useTaskForm();
    ctx.startEditTask(parentTask(2));
    ctx.startAddSubtask();
    ctx.subtaskDraft.title = '新階段';
    ctx.subtaskDraft.duration = '30';
    fetchSpy.mockRejectedValueOnce(apiError('RATE_LIMITED', '後端限流說明'));
    vi.spyOn(console, 'error').mockImplementationOnce(() => {});

    await ctx.onAddSubtask();

    expect(lastErrorToast()?.description).toBe(RATE_LIMIT_HINT);
  });

  it('AC46、AC51：新增階段被限流 → 沒填所需時間時提示自己填寫，兩個欄位都填了就沒有說明', async () => {
    const ctx = useTaskForm();
    ctx.startEditTask(parentTask(2));
    ctx.startAddSubtask();
    ctx.subtaskDraft.title = '新階段';
    ctx.subtaskDraft.priority = 'High';
    ctx.subtaskDraft.duration = '';
    fetchSpy.mockRejectedValueOnce(apiError('RATE_LIMITED', '後端限流說明'));
    vi.spyOn(console, 'error').mockImplementationOnce(() => {});

    await ctx.onAddSubtask();
    expect(lastErrorToast()?.description).toBe(RATE_LIMIT_HINT);

    toastSpy.add.mockClear();
    ctx.subtaskDraft.duration = '30';
    fetchSpy.mockRejectedValueOnce(apiError('RATE_LIMITED', '後端限流說明'));
    vi.spyOn(console, 'error').mockImplementationOnce(() => {});

    await ctx.onAddSubtask();
    expect(lastErrorToast()?.description).toBeUndefined();
  });

  it('AC43：編輯任務被限流 → 說明不含後端 detail', async () => {
    const ctx = useTaskForm();
    ctx.startEditTask({ ...fakeTask(), duration: 60 });
    fetchSpy.mockRejectedValueOnce(apiError('RATE_LIMITED', '後端限流說明'));
    vi.spyOn(console, 'error').mockImplementationOnce(() => {});

    await ctx.onEdit(submitEvent(ctx.state));

    expect(lastErrorToast()?.description).toBeUndefined();
  });

  // ---------- issue-260-reinfer-on-edit ----------
  const REINFER = 'issue-260-reinfer-on-edit';

  it(`${REINFER} AC1：新增任務、新增階段不改優先序就送出 null；編輯時選「交給 AI 判斷」送出 null，選別的送出那個值`, async () => {
    const ctx = useTaskForm();
    ctx.resetForm();
    expect(ctx.state.priority).toBe(AI_PRIORITY);
    ctx.addSubtaskRow();
    expect(ctx.state.subtasks[0]!.priority).toBe(AI_PRIORITY);
    expect(ctx.priorityItems.value[0]).toEqual({ label: '交給 AI 判斷', value: AI_PRIORITY });

    ctx.startEditTask({ ...fakeTask('t9'), duration: 60 });
    expect(ctx.state.priority).toBe('High');
    ctx.state.priority = AI_PRIORITY;
    await submitAndFlushTimers(() => ctx.onEdit(submitEvent(ctx.state)));
    expect(fetchSpy.mock.calls[0]![1].body.priority).toBeNull();

    fetchSpy.mockClear();
    ctx.startEditTask({ ...fakeTask('t9'), duration: 60 });
    ctx.state.priority = 'Low';
    await submitAndFlushTimers(() => ctx.onEdit(submitEvent(ctx.state)));
    expect(fetchSpy.mock.calls[0]![1].body.priority).toBe('Low');

    ctx.startEditTask(parentTask());
    ctx.startAddSubtask();
    expect(ctx.subtaskDraft.priority).toBe(AI_PRIORITY);
    ctx.startEditTask({ ...fakeTask('plain'), priority: null });
    ctx.startAddSubtask();
    expect(ctx.subtaskDraft.priority).toBe(AI_PRIORITY);
  });

  it(`${REINFER} AC2：清空所需時長後儲存，通知是「已儲存，AI 幫你補上 …」附理由，沒有「儲存成功」`, async () => {
    const ctx = useTaskForm();
    ctx.startEditTask({ ...fakeTask('t9'), duration: 60 });
    ctx.state.duration = '';
    fetchSpy.mockResolvedValueOnce({
      ...fakeTask('t9'),
      duration: 90,
      inferred_fields: ['duration'],
      inference_reason: '工作量中等',
    });

    await submitAndFlushTimers(() => ctx.onEdit(submitEvent(ctx.state)));

    expect(fetchSpy.mock.calls[0]![1].body.duration).toBeNull();
    const toasts = toastSpy.add.mock.calls.map((c) => c[0]);
    expect(toasts).toHaveLength(1);
    expect(toasts[0]).toMatchObject({
      title: '已儲存，AI 幫你補上 預估時長：90 分鐘',
      description: '工作量中等',
    });
  });

  it(`${REINFER} AC4：子任務的優先序被調整時，通知說明調整的原因`, async () => {
    const ctx = useTaskForm();
    const first = { ...subtaskOf('p1', 1), priority: 'Medium' as const, duration: 30 };
    const second = { ...subtaskOf('p1', 2), priority: 'Low' as const, duration: 30 };
    ctx.all_tasks.value = [parentTask(), first, second];
    ctx.startEditTask(second);
    ctx.state.priority = AI_PRIORITY;
    fetchSpy.mockResolvedValueOnce({
      ...second,
      priority: 'Medium',
      inferred_fields: ['priority'],
      inference_reason: '很重要',
      priority_adjustments: [
        {
          subtask_id: second.id,
          from_priority: 'High',
          to_priority: 'Medium',
          compared_subtask_id: first.id,
        },
      ],
    });
    fetchSpy.mockResolvedValueOnce([]);

    await submitAndFlushTimers(() => ctx.onEdit(submitEvent(ctx.state)));

    const toasts = toastSpy.add.mock.calls.map((c) => c[0]);
    expect(toasts[0].title).toContain('已儲存，AI 幫你補上 優先權：中');
    expect(toasts[0].description).toContain(
      'AI 判斷為「高」，但前一個階段「階段1」是「中」，已改成「中」',
    );
    ctx.onCancel();
  });

  it(`${REINFER} AC5：只改標題時，即使任務存著建立時 AI 補上的欄位，也只顯示「儲存成功」`, async () => {
    const ctx = useTaskForm();
    const task = { ...fakeTask('t9'), duration: 60, inferred_fields: ['duration'] };
    ctx.startEditTask(task);
    ctx.state.title = '新標題';
    fetchSpy.mockResolvedValueOnce({ ...task, title: '新標題', inference_reason: '舊理由' });

    await submitAndFlushTimers(() => ctx.onEdit(submitEvent(ctx.state)));

    const toasts = toastSpy.add.mock.calls.map((c) => c[0]);
    expect(toasts).toHaveLength(1);
    expect(toasts[0]).toMatchObject({ title: '儲存成功' });
  });

  it(`${REINFER} AC7：清空所需時長後被限流 → 提示自己填寫，Modal 保持開著`, async () => {
    const ctx = useTaskForm();
    ctx.startEditTask({ ...fakeTask('t9'), duration: 60 });
    ctx.state.duration = '';
    fetchSpy.mockRejectedValueOnce(apiError('RATE_LIMITED', '後端限流說明'));
    vi.spyOn(console, 'error').mockImplementationOnce(() => {});

    await ctx.onEdit(submitEvent(ctx.state));

    expect(lastErrorToast()?.description).toBe(RATE_LIMIT_HINT);
    expect(ctx.showEditModal.value).toBe(true);
    ctx.onCancel();
  });

  it(`${REINFER} AC13：已排程的任務清空所需時長、改回未排程時，AI 補上的通知與「已改回未排程」的通知都顯示`, async () => {
    const ctx = useTaskForm();
    const task = { ...fakeTask('t9'), duration: 60, calendar_event_id: 'ev-1' };
    ctx.startEditTask(task);
    ctx.state.duration = '';
    fetchSpy.mockResolvedValueOnce({
      ...task,
      duration: 90,
      inferred_fields: ['duration'],
      inference_reason: '理由',
      released: true,
    });

    await submitAndFlushTimers(() => ctx.onEdit(submitEvent(ctx.state)));

    const titles = toastSpy.add.mock.calls.map((c) => c[0].title as string);
    expect(titles).toEqual([
      '已儲存，AI 幫你補上 預估時長：90 分鐘',
      '「標題」已改回未排程，請重新產生排程建議',
    ]);
  });

  it('AC50：刪除任務被限流 → 說明不含後端 detail', async () => {
    const ctx = useTaskForm();
    confirmWith(true);
    ctx.all_tasks.value = [fakeTask('plain')];
    ctx.startEditTask(ctx.all_tasks.value[0]!);
    fetchSpy.mockRejectedValueOnce(apiError('RATE_LIMITED', '後端限流說明'));
    vi.spyOn(console, 'error').mockImplementationOnce(() => {});

    await ctx.onDelete();

    expect(lastErrorToast()?.description).toBeUndefined();
  });

  it('限流以外的錯誤仍顯示後端的 detail', async () => {
    const ctx = useTaskForm();
    fillPlainForm(ctx, undefined, '');
    fetchSpy.mockRejectedValueOnce(apiError('INVALID_REQUEST', '後端的原因'));
    vi.spyOn(console, 'error').mockImplementationOnce(() => {});

    await ctx.onSubmit(submitEvent(ctx.state));

    expect(lastErrorToast()?.description).toBe('後端的原因');
  });

  it('AC12：對一般任務新增第 1 個子任務時，表單預先填入原本的優先序和時長', () => {
    const ctx = useTaskForm();
    ctx.startEditTask({ ...fakeTask('plain'), priority: 'High', duration: 90 });

    ctx.startAddSubtask();

    expect(ctx.subtaskDraft.priority).toBe('High');
    expect(ctx.subtaskDraft.duration).toBe(90);
    expect(ctx.subtaskDraft.position).toBe(1);
  });

  it('AC13：已完成或已寫入行事曆的一般任務不能拆成階段，並說明原因', () => {
    const ctx = useTaskForm();
    ctx.startEditTask({ ...fakeTask('done'), status: 'Done' });
    expect(ctx.splitBlockedReason.value).toContain('已完成');

    ctx.startEditTask({ ...fakeTask('scheduled'), calendar_event_id: 'ev-1' });
    expect(ctx.splitBlockedReason.value).toContain('行事曆');
  });

  it('AC10：在主任務指定的位置插入子任務，送到 POST /manual-tasks/{id}/subtasks', async () => {
    const ctx = useTaskForm();
    ctx.all_tasks.value = [parentTask(), subtaskOf('p1', 1), subtaskOf('p1', 2)];
    ctx.startEditTask(ctx.all_tasks.value[0]!);
    ctx.startAddSubtask(2);
    ctx.subtaskDraft.title = '插入的階段';
    ctx.subtaskDraft.priority = 'Medium';
    fetchSpy.mockResolvedValueOnce({
      id: 'p1',
      is_parent: true,
      subtasks: [],
      priority_adjustments: [],
    });
    fetchSpy.mockResolvedValueOnce([parentTask(3)]);

    await ctx.onAddSubtask();

    expect(fetchSpy).toHaveBeenNthCalledWith(
      1,
      'http://localhost:8000/manual-tasks/p1/subtasks',
      expect.objectContaining({
        method: 'POST',
        body: {
          title: '插入的階段',
          priority: 'Medium',
          duration: null,
          due_date: null,
          position: 2,
        },
      }),
    );
  });

  it('AC19：編輯主任務只送出標題、描述、截止日', async () => {
    const ctx = useTaskForm();
    ctx.startEditTask(parentTask());
    ctx.state.title = '新標題';

    await submitAndFlushTimers(() => ctx.onEdit(submitEvent(ctx.state)));

    const body = fetchSpy.mock.calls[0]![1].body;
    expect(Object.keys(body).sort()).toEqual(['description', 'due_date', 'title']);
  });

  // ---------- issue-242-edit-scheduled：編輯已排程的任務 ----------
  const scheduledTask = (id = 'sched1') => ({ ...fakeTask(id), calendar_event_id: 'ev-1' });
  const toastsOf = () =>
    toastSpy.add.mock.calls.map(
      (c) => c[0] as { title: string; description?: string; color?: string; actions?: unknown[] },
    );
  // 第一個請求是 PUT；它回傳 response，之後的請求（重新載入清單）回空清單
  const putReturns = (response: unknown) => fetchSpy.mockResolvedValueOnce(response);

  it('issue-242-edit-scheduled AC1：已排程的任務 PUT 回 released: true → 只有一個通知「〈標題〉已改回未排程」；只送一次 PUT，沒有呼叫重新排程；重新載入清單與日曆', async () => {
    const ctx = useTaskForm();
    ctx.startEditTask(scheduledTask());
    putReturns({ ...scheduledTask(), title: '標題', released: true, released_stages: [] });

    await submitAndFlushTimers(() => ctx.onEdit(submitEvent(ctx.state)));

    expect(fetchSpy.mock.calls[0]![0]).toBe('http://localhost:8000/manual-tasks/sched1');
    expect(fetchSpy.mock.calls.filter((c) => c[1]?.method === 'PUT')).toHaveLength(1);
    expect(fetchSpy.mock.calls.map((c) => c[0])).not.toContain(
      'http://localhost:8000/schedule/tasks/reschedule',
    );
    expect(toastsOf().map((t) => t.title)).toEqual(['「標題」已改回未排程，請重新產生排程建議']);
    expect(fetchSchedulableTasksSpy).toHaveBeenCalled();
    expect(triggerCalendarReloadSpy).toHaveBeenCalledTimes(1);
  });

  it('issue-242-edit-scheduled AC2：PUT 回 released: false、calendar_title_updated: null → 只跳「儲存成功」，不重新載入日曆', async () => {
    const ctx = useTaskForm();
    ctx.startEditTask(scheduledTask());
    putReturns({
      ...scheduledTask(),
      released: false,
      event_removed: false,
      calendar_title_updated: null,
      released_stages: [],
    });

    await submitAndFlushTimers(() => ctx.onEdit(submitEvent(ctx.state)));

    expect(toastsOf().map((t) => t.title)).toEqual(['儲存成功']);
    expect(triggerCalendarReloadSpy).not.toHaveBeenCalled();
  });

  it('issue-242-edit-scheduled AC3：PUT 回 released: true 與一個 released_stages → 只有一個通知，內容含「後面的階段也已改回未排程」與階段 3 的編號與標題', async () => {
    const ctx = useTaskForm();
    ctx.startEditTask(scheduledTask());
    putReturns({
      ...scheduledTask(),
      released: true,
      released_stages: [{ task_id: 's3', stage: 3, title: '階段三' }],
    });

    await submitAndFlushTimers(() => ctx.onEdit(submitEvent(ctx.state)));

    const toasts = toastsOf();
    expect(toasts).toHaveLength(1);
    expect(toasts[0]!.title).toBe('「標題」已改回未排程，請重新產生排程建議');
    expect(toasts[0]!.description).toContain('後面的階段也已改回未排程');
    expect(toasts[0]!.description).toContain('階段 3：階段三');
  });

  it('issue-242-edit-scheduled AC5：PUT 回 calendar_title_updated: false → 只有一個警告通知「已儲存，但 Google 日曆上的標題沒有更新成功」', async () => {
    const ctx = useTaskForm();
    ctx.startEditTask(scheduledTask());
    putReturns({ ...scheduledTask(), calendar_title_updated: false });

    await submitAndFlushTimers(() => ctx.onEdit(submitEvent(ctx.state)));

    const toasts = toastsOf();
    expect(toasts).toHaveLength(1);
    expect(toasts[0]).toMatchObject({
      title: '已儲存，但 Google 日曆上的標題沒有更新成功',
      color: 'warning',
    });
  });

  it('issue-242-edit-scheduled AC8：PUT 回 event_removed: true → 通知「〈標題〉已完成，已從 Google 日曆移除」；重新載入清單與日曆', async () => {
    const ctx = useTaskForm();
    ctx.startEditTask(scheduledTask());
    putReturns({ ...scheduledTask(), status: 'Done', event_removed: true });

    await submitAndFlushTimers(() => ctx.onEdit(submitEvent(ctx.state)));

    expect(toastsOf().map((t) => t.title)).toEqual(['「標題」已完成，已從 Google 日曆移除']);
    expect(fetchSchedulableTasksSpy).toHaveBeenCalled();
    expect(triggerCalendarReloadSpy).toHaveBeenCalledTimes(1);
  });

  it('issue-242-edit-scheduled AC15：PUT 回 409 REAUTH_REQUIRED → 跳附「重新連接」按鈕的通知；表單不關閉', async () => {
    const ctx = useTaskForm();
    ctx.startEditTask(scheduledTask());
    vi.spyOn(console, 'error').mockImplementation(() => {});
    fetchSpy.mockRejectedValueOnce(apiError('REAUTH_REQUIRED', '請重新連接'));

    await submitAndFlushTimers(() => ctx.onEdit(submitEvent(ctx.state)));

    const toasts = toastsOf();
    expect(toasts).toHaveLength(1);
    expect(toasts[0]!.actions).toHaveLength(1);
    expect(ctx.showEditModal.value).toBe(true);
    vi.mocked(console.error).mockRestore();
  });

  it('issue-242-edit-scheduled AC16：PUT 回 502 UPSTREAM_ERROR → 錯誤通知，沒有「重新連接」按鈕；表單不關閉', async () => {
    const ctx = useTaskForm();
    ctx.startEditTask(scheduledTask());
    vi.spyOn(console, 'error').mockImplementation(() => {});
    fetchSpy.mockRejectedValueOnce(apiError('UPSTREAM_ERROR', 'Google 暫時失敗'));

    await submitAndFlushTimers(() => ctx.onEdit(submitEvent(ctx.state)));

    const toasts = toastsOf();
    expect(toasts).toHaveLength(1);
    expect(toasts[0]!.color).toBe('error');
    expect(toasts[0]!.actions).toBeUndefined();
    expect(ctx.showEditModal.value).toBe(true);
    vi.mocked(console.error).mockRestore();
  });

  it('issue-242-edit-scheduled R1：沒有排程的任務 PUT 回沒有 Google 欄位 → 只跳「儲存成功」', async () => {
    const ctx = useTaskForm();
    ctx.startEditTask(fakeTask('plain'));

    await submitAndFlushTimers(() => ctx.onEdit(submitEvent(ctx.state)));

    expect(toastsOf().map((t) => t.title)).toEqual(['儲存成功']);
  });

  it('AC34：從列表刪除任務時先確認；取消不送出 DELETE，確認後送出', async () => {
    const ctx = useTaskForm();
    const confirmSpy = confirmWith(false);
    const task = fakeTask('del1');

    await ctx.onDeleteTask(task);
    expect(confirmSpy).toHaveBeenCalledWith('你確定要刪除這個任務嗎？');
    expect(fetchSpy).not.toHaveBeenCalled();

    confirmWith(true);
    await ctx.onDeleteTask(task);
    expect(fetchSpy.mock.calls[0]![0]).toBe('http://localhost:8000/manual-tasks/del1');
    expect(fetchSpy.mock.calls[0]![1]).toMatchObject({ method: 'DELETE' });
  });

  // ---------- 刪除任務（#30）----------
  const confirmWith = (answer: boolean) => {
    const confirmSpy = vi.fn((_message: string) => answer);
    vi.stubGlobal('window', Object.assign({}, globalThis.window, { confirm: confirmSpy }));
    return confirmSpy;
  };
  const reauthError = () =>
    apiError('REAUTH_REQUIRED', 'Google 授權已失效，請重新連接 Google Calendar');
  const subtaskOnlyOf = (parentId: string) => [
    { ...parentTask(1), id: parentId, title: '期末報告' },
    subtaskOf(parentId, 1),
  ];
  const twoSubtasksOf = (parentId: string) => [
    { ...parentTask(2), id: parentId, title: '期末報告' },
    subtaskOf(parentId, 1),
    subtaskOf(parentId, 2),
  ];
  const lastStageMessage =
    '你確定要刪除「階段1」這個階段嗎？\n這是最後一個階段，刪除後「期末報告」整個任務都會刪除。';

  it('#30 AC19：刪除主任務的確認文字依階段順序列出子任務名稱', async () => {
    const ctx = useTaskForm();
    const confirmSpy = confirmWith(false);
    // 故意打亂順序，確認文字要照階段排
    ctx.all_tasks.value = [
      parentTask(3),
      subtaskOf('p1', 3),
      subtaskOf('p1', 1),
      subtaskOf('p1', 2),
    ];
    ctx.startEditTask(ctx.all_tasks.value[0]!);

    await ctx.onDelete();

    expect(confirmSpy.mock.calls[0]![0]).toBe(
      '這個主任務和底下 3 個子任務會一起刪除：\n1. 階段1\n2. 階段2\n3. 階段3\n確定嗎？',
    );
  });

  it('#30 AC20：從主任務的階段列表刪唯一的子任務，確認文字說明整個任務都會刪除，成功後關閉編輯視窗', async () => {
    const ctx = useTaskForm();
    const confirmSpy = confirmWith(true);
    ctx.all_tasks.value = subtaskOnlyOf('p1');
    ctx.startEditTask(ctx.all_tasks.value[0]!);
    fetchSpy.mockResolvedValueOnce({ deleted: true });

    await ctx.onDeleteSubtask(ctx.all_tasks.value[1]!);

    expect(confirmSpy.mock.calls[0]![0]).toBe(lastStageMessage);
    expect(fetchSpy).toHaveBeenCalledWith(
      'http://localhost:8000/manual-tasks/p1-s1',
      expect.objectContaining({ method: 'DELETE' }),
    );
    expect(ctx.showEditModal.value).toBe(false);
  });

  it('#30 AC20：從子任務自己的編輯視窗刪唯一的子任務，確認文字和從階段列表刪一樣，成功後關閉編輯視窗', async () => {
    const ctx = useTaskForm();
    const confirmSpy = confirmWith(true);
    ctx.all_tasks.value = subtaskOnlyOf('p1');
    ctx.startEditTask(ctx.all_tasks.value[1]!);
    fetchSpy.mockResolvedValueOnce({ deleted: true });

    await ctx.onDelete();

    expect(confirmSpy.mock.calls[0]![0]).toBe(lastStageMessage);
    expect(ctx.showEditModal.value).toBe(false);
  });

  it('#30 AC26：畫面上顯示兩個階段，從階段列表刪除成功後重新載入，主任務已經不在清單裡 → 關閉編輯視窗', async () => {
    const ctx = useTaskForm();
    confirmWith(true);
    ctx.all_tasks.value = twoSubtasksOf('p1');
    ctx.startEditTask(ctx.all_tasks.value[0]!);
    fetchSpy.mockResolvedValueOnce({ deleted: true }).mockResolvedValueOnce([fakeTask('other')]);

    await ctx.onDeleteSubtask(ctx.all_tasks.value[1]!);

    expect(ctx.all_tasks.value.map((t) => t.id)).toEqual(['other']);
    expect(ctx.showEditModal.value).toBe(false);
  });

  it('#30 AC26：從階段列表刪除成功後重新載入，主任務還在清單裡 → 編輯視窗保持開著', async () => {
    const ctx = useTaskForm();
    confirmWith(true);
    ctx.all_tasks.value = twoSubtasksOf('p1');
    ctx.startEditTask(ctx.all_tasks.value[0]!);
    fetchSpy.mockResolvedValueOnce({ deleted: true }).mockResolvedValueOnce(subtaskOnlyOf('p1'));

    await ctx.onDeleteSubtask(ctx.all_tasks.value[1]!);

    expect(ctx.showEditModal.value).toBe(true);
  });

  it('#30 AC21：刪除一般任務的確認文字維持原樣', async () => {
    const ctx = useTaskForm();
    const confirmSpy = confirmWith(false);
    ctx.all_tasks.value = [fakeTask('plain')];
    ctx.startEditTask(ctx.all_tasks.value[0]!);

    await ctx.onDelete();

    expect(confirmSpy.mock.calls[0]![0]).toBe('你確定要刪除這個任務嗎？');
  });

  it('#30 AC22：主任務有兩個以上子任務時，從階段列表或子任務自己的編輯視窗刪除，確認文字都是「你確定要刪除「名稱」這個階段嗎？」', async () => {
    const ctx = useTaskForm();
    const confirmSpy = confirmWith(false);
    ctx.all_tasks.value = twoSubtasksOf('p1');

    ctx.startEditTask(ctx.all_tasks.value[0]!);
    await ctx.onDeleteSubtask(ctx.all_tasks.value[1]!);
    ctx.startEditTask(ctx.all_tasks.value[1]!);
    await ctx.onDelete();

    expect(confirmSpy.mock.calls.map((c) => c[0])).toEqual([
      '你確定要刪除「階段1」這個階段嗎？',
      '你確定要刪除「階段1」這個階段嗎？',
    ]);
  });

  it.each(['plain', 'parent'])(
    '#30 AC12：刪除%s任務收到 REAUTH_REQUIRED → 沿用重新連接 Google Calendar 的提示',
    async (kind) => {
      const ctx = useTaskForm();
      confirmWith(true);
      ctx.all_tasks.value = kind === 'plain' ? [fakeTask('plain')] : twoSubtasksOf('p1');
      ctx.startEditTask(ctx.all_tasks.value[0]!);
      fetchSpy.mockRejectedValueOnce(reauthError());
      vi.spyOn(console, 'error').mockImplementationOnce(() => {});

      await ctx.onDelete();

      expect(toastSpy.add).toHaveBeenCalledWith(
        expect.objectContaining({
          title: 'Google Calendar 授權已失效',
          actions: [expect.objectContaining({ label: '重新連接 Google Calendar' })],
        }),
      );
      expect(ctx.showEditModal.value).toBe(true);
    },
  );

  it('#30 AC13：刪除子任務時 Google 暫時失敗，顯示後端說明的原因（請重試）', async () => {
    const ctx = useTaskForm();
    confirmWith(true);
    ctx.all_tasks.value = twoSubtasksOf('p1');
    fetchSpy.mockRejectedValueOnce(
      apiError('UPSTREAM_ERROR', '刪除 Google Calendar 事件失敗，請稍後重試'),
    );
    vi.spyOn(console, 'error').mockImplementationOnce(() => {});

    await ctx.onDeleteSubtask(ctx.all_tasks.value[1]!);

    expect(fetchSpy).toHaveBeenCalledWith(
      'http://localhost:8000/manual-tasks/p1-s1',
      expect.objectContaining({ method: 'DELETE' }),
    );
    expect(toastSpy.add).toHaveBeenCalledWith(
      expect.objectContaining({
        color: 'error',
        description: '刪除 Google Calendar 事件失敗，請稍後重試',
      }),
    );
  });

  it.each([
    [
      '成功',
      (finish: { resolve: (v: unknown) => void; reject: (e: Error) => void }) =>
        finish.resolve({ deleted: true }),
    ],
    [
      '失敗',
      (finish: { resolve: (v: unknown) => void; reject: (e: Error) => void }) =>
        finish.reject(new Error('刪除失敗')),
    ],
  ])(
    '#30 AC23：一個刪除送出中時 deleting 為 true，任務本身與階段的刪除都不會再送出；刪除%s後恢復',
    async (_, settle) => {
      const ctx = useTaskForm();
      confirmWith(true);
      vi.spyOn(console, 'error').mockImplementation(() => {});
      ctx.all_tasks.value = twoSubtasksOf('p1');
      ctx.startEditTask(ctx.all_tasks.value[0]!);
      let finish!: { resolve: (v: unknown) => void; reject: (e: Error) => void };
      fetchSpy.mockImplementationOnce(
        () =>
          new Promise((resolve, reject) => {
            finish = { resolve, reject };
          }),
      );

      const pending = ctx.onDeleteSubtask(ctx.all_tasks.value[1]!);
      await vi.waitFor(() => expect(fetchSpy).toHaveBeenCalledTimes(1));
      expect(ctx.deleting.value).toBe(true);

      await ctx.onDeleteSubtask(ctx.all_tasks.value[2]!);
      await ctx.onDelete();
      expect(fetchSpy).toHaveBeenCalledTimes(1);

      settle(finish);
      await pending;

      expect(ctx.deleting.value).toBe(false);
      vi.mocked(console.error).mockRestore();
    },
  );
});

// ---------- issue-256-stage-order：前面的階段變成未排程時，後面已排程的階段一起改回未排程 ----------
describe('useTaskForm：階段改回未排程的通知', () => {
  const RELEASED = [
    { task_id: 'a', stage: 2, title: '階段二' },
    { task_id: 'b', stage: 3, title: '階段三' },
  ];
  const RELEASED_TITLE = '後面的階段已改回未排程，請重新產生排程建議';

  const releasedToast = () =>
    toastSpy.add.mock.calls.map((c) => c[0]).find((t) => t.title === RELEASED_TITLE);

  beforeEach(() => {
    fetchSpy.mockReset();
    fetchSpy.mockResolvedValue([]);
    toastSpy.add.mockClear();
    fetchSchedulableTasksSpy.mockClear();
    triggerCalendarReloadSpy.mockClear();
  });

  async function insertWith(released: unknown) {
    const ctx = useTaskForm();
    const parent = { ...fakeTask('p1'), is_parent: true, priority: null };
    ctx.all_tasks.value = [parent, { ...fakeTask('a'), parent_id: 'p1', stage: 1 }];
    ctx.startEditTask(parent);
    ctx.startAddSubtask(1);
    ctx.subtaskDraft.title = '新階段';
    fetchSpy.mockResolvedValueOnce({ ...parent, subtasks: [], released_stages: released });
    await ctx.onAddSubtask();
  }

  it('issue-256-stage-order AC21、AC22：插入成功、released_stages 有兩個階段 → 另外跳一則通知列出編號與標題，並重新載入清單與首頁日曆', async () => {
    await insertWith(RELEASED);

    expect(releasedToast()).toEqual(
      expect.objectContaining({ description: '階段 2：階段二\n階段 3：階段三', color: 'warning' }),
    );
    expect(toastSpy.add).toHaveBeenCalledWith(expect.objectContaining({ title: '已新增階段' }));
    expect(fetchSchedulableTasksSpy).toHaveBeenCalledTimes(1);
    expect(triggerCalendarReloadSpy).toHaveBeenCalledTimes(1);
  });

  it('issue-256-stage-order AC21、AC22：released_stages 是空陣列 → 不跳這則通知、不重新載入日曆', async () => {
    await insertWith([]);

    expect(releasedToast()).toBeUndefined();
    expect(triggerCalendarReloadSpy).not.toHaveBeenCalled();
  });

  it('issue-256-stage-order AC21、AC22：修改任務成功、released_stages 有一個階段 → 跳同樣的通知並重新載入首頁日曆', async () => {
    const ctx = useTaskForm();
    ctx.startEditTask(fakeTask('s1'));
    ctx.state.status = 'To Do';
    fetchSpy.mockResolvedValueOnce({ ...fakeTask('s1'), released_stages: [RELEASED[0]] });

    await submitAndFlushTimers(() => ctx.onEdit(submitEvent(ctx.state)));

    const toasts = toastSpy.add.mock.calls.map((c) => c[0]);
    expect(toasts).toHaveLength(1);
    expect(toasts[0].description).toContain(RELEASED_TITLE);
    expect(toasts[0].description).toContain('階段 2：階段二');
    expect(triggerCalendarReloadSpy).toHaveBeenCalledTimes(1);
  });

  it('issue-242-edit-scheduled AC25：PUT 回 released: false 與一個 released_stages → 只有一個通知，標題「儲存成功」，內容含後面的階段已改回未排程與階段清單', async () => {
    const ctx = useTaskForm();
    ctx.startEditTask(fakeTask('s1'));
    fetchSpy.mockResolvedValueOnce({
      ...fakeTask('s1'),
      released: false,
      released_stages: [RELEASED[0]],
    });

    await submitAndFlushTimers(() => ctx.onEdit(submitEvent(ctx.state)));

    const toasts = toastSpy.add.mock.calls.map((c) => c[0]);
    expect(toasts).toHaveLength(1);
    expect(toasts[0].title).toBe('儲存成功');
    expect(toasts[0].description).toContain(RELEASED_TITLE);
    expect(toasts[0].description).toContain('階段 2：階段二');
  });

  async function submitAndFlushTimers(promiseFactory: () => Promise<unknown>) {
    vi.useFakeTimers();
    const promise = promiseFactory();
    await vi.runAllTimersAsync();
    await promise;
    vi.useRealTimers();
  }
  type SubmitEvent = Parameters<ReturnType<typeof useTaskForm>['onEdit']>[0];
  const submitEvent = (state: unknown) => ({ data: state }) as unknown as SubmitEvent;
});
