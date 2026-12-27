import { describe, it, expect, vi, beforeEach } from 'vitest';
import { ref } from 'vue';

import { useSchedulableTasks } from '~/composables/useSchedulableTasks';
import type { SchedulableTask } from '~/types/schedulableTask';
import { apiError } from '~/tests/support/fetchError';

vi.mock('@clerk/vue', () => ({
  useAuth: () => ({
    getToken: { value: vi.fn().mockResolvedValue('jwt-token') },
  }),
}));

const triggerCalendarReloadSpy = vi.fn();
vi.mock('@/composables/useGoogleCalendar', () => ({
  useGoogleCalendar: () => ({ triggerCalendarReload: triggerCalendarReloadSpy }),
}));

const refreshNotificationsSpy = vi.hoisted(() => vi.fn());
vi.mock('@/composables/useNotifications', () => ({
  useNotifications: () => ({ refresh: refreshNotificationsSpy }),
}));

const toastSpy = { add: vi.fn() };
vi.stubGlobal('useToast', () => toastSpy);
vi.stubGlobal('useRuntimeConfig', () => ({
  public: { apiBaseUrl: 'http://api' },
}));

// useGoogleCalendarAuth 用到 Nuxt 的 useState
vi.stubGlobal('useState', (_key: string, init: () => unknown) => ref(init()));

let fetchSpy = vi.fn();
vi.stubGlobal('$fetch', (...args: unknown[]) => fetchSpy(...args));

function fakeTask(overrides: Partial<SchedulableTask> = {}): SchedulableTask {
  return {
    id: 'manual:t1',
    source: 'manual',
    title: '任務',
    status: 'To Do',
    priority: 'Medium',
    duration: 30,
    due_date: null,
    sort_order: null,
    calendar_event_id: null,
    url: null,
    ...overrides,
  };
}

describe('useSchedulableTasks composable', () => {
  beforeEach(() => {
    fetchSpy = vi.fn();
    toastSpy.add.mockClear();
    triggerCalendarReloadSpy.mockClear();
  });

  it('AC23b：fetchSchedulableTasks 失敗時 loadFailed 是 true，下一次成功後回到 false', async () => {
    const ctx = useSchedulableTasks();
    fetchSpy.mockRejectedValueOnce(new Error('boom'));
    await ctx.fetchSchedulableTasks();
    expect(ctx.loadFailed.value).toBe(true);

    fetchSpy.mockResolvedValueOnce([]);
    await ctx.fetchSchedulableTasks();
    expect(ctx.loadFailed.value).toBe(false);
  });

  it('AC50：rescheduleTasks 呼叫 POST /schedule/tasks/reschedule，完成後重新抓清單並重新載入首頁日曆，不跳通知', async () => {
    fetchSpy
      .mockResolvedValueOnce({
        succeeded: ['manual:a'],
        failed: [{ task_id: 'manual:b', reason: '原因', error_code: null }],
      })
      .mockResolvedValueOnce([fakeTask()]);
    const ctx = useSchedulableTasks();

    const outcome = await ctx.rescheduleTasks(['manual:a', 'manual:b']);

    expect(fetchSpy).toHaveBeenNthCalledWith(
      1,
      'http://api/schedule/tasks/reschedule',
      expect.objectContaining({ method: 'POST', body: { task_ids: ['manual:a', 'manual:b'] } }),
    );
    expect(fetchSpy).toHaveBeenNthCalledWith(
      2,
      'http://api/schedule/tasks',
      expect.objectContaining({ method: 'GET' }),
    );
    expect(triggerCalendarReloadSpy).toHaveBeenCalledTimes(1);
    expect(outcome).toEqual({
      kind: 'success',
      failed: [{ task_id: 'manual:b', reason: '原因', error_code: null }],
    });
    expect(toastSpy.add).not.toHaveBeenCalled();
  });

  it('AC50a：rescheduleTasks API 回錯誤時，仍重新抓清單並重新載入首頁日曆，回傳錯誤訊息', async () => {
    fetchSpy
      .mockRejectedValueOnce(apiError('UPSTREAM_ERROR', 'Google 暫時無法處理請求'))
      .mockResolvedValueOnce([]);
    const ctx = useSchedulableTasks();

    const outcome = await ctx.rescheduleTasks(['manual:a']);

    expect(fetchSpy).toHaveBeenCalledTimes(2);
    expect(triggerCalendarReloadSpy).toHaveBeenCalledTimes(1);
    expect(outcome).toEqual({ kind: 'error', message: 'Google 暫時無法處理請求', failed: [] });
    expect(toastSpy.add).not.toHaveBeenCalled();
  });

  it('AC46：rescheduleTasks 遇到授權失效（REAUTH_REQUIRED）時，回傳的種類是 reauth', async () => {
    fetchSpy
      .mockRejectedValueOnce(apiError('REAUTH_REQUIRED', '請重新連接'))
      .mockResolvedValueOnce([]);
    const ctx = useSchedulableTasks();

    const outcome = await ctx.rescheduleTasks(['manual:a']);

    expect(outcome.kind).toBe('reauth');
  });

  it('saveTaskFields 呼叫 PATCH /schedule/tasks/fields；成功跳「儲存成功」並重新抓清單，失敗時跳通知並回傳 false', async () => {
    const ctx = useSchedulableTasks();
    fetchSpy.mockResolvedValueOnce({ task_id: 'github:1', updated: true, released: false });
    fetchSpy.mockResolvedValueOnce([]);
    expect(
      await ctx.saveTaskFields('github:1', '外部項目', {
        due_date: '2026-11-30T00:00:00Z',
        duration: 45,
      }),
    ).toBe(true);
    expect(fetchSpy).toHaveBeenNthCalledWith(
      1,
      'http://api/schedule/tasks/fields',
      expect.objectContaining({
        method: 'PATCH',
        body: { task_id: 'github:1', due_date: '2026-11-30T00:00:00Z', duration: 45 },
      }),
    );
    expect(toastSpy.add).toHaveBeenCalledWith(expect.objectContaining({ title: '儲存成功' }));
    expect(fetchSpy).toHaveBeenCalledTimes(2);

    fetchSpy.mockRejectedValueOnce(new Error('boom'));
    expect(await ctx.saveTaskFields('github:1', '外部項目', { due_date: null, duration: 45 })).toBe(
      false,
    );
    expect(toastSpy.add).toHaveBeenCalledWith(
      expect.objectContaining({ title: '儲存失敗', color: 'error' }),
    );
  });

  it('issue-242-edit-scheduled AC1：saveTaskFields 回 released: true → 只跳「〈標題〉已改回未排程」一個通知，只送一次儲存請求，重新抓清單並重新載入首頁日曆', async () => {
    fetchSpy
      .mockResolvedValueOnce({ task_id: 'github:1', updated: true, released: true })
      .mockResolvedValueOnce([]);
    const ctx = useSchedulableTasks();

    expect(await ctx.saveTaskFields('github:1', '外部項目', { duration: 90 })).toBe(true);

    expect(toastSpy.add).toHaveBeenCalledTimes(1);
    expect(toastSpy.add).toHaveBeenCalledWith(
      expect.objectContaining({ title: '「外部項目」已改回未排程，請重新產生排程建議' }),
    );
    expect(fetchSpy).toHaveBeenCalledTimes(2);
    expect(fetchSpy.mock.calls.map((c) => c[0])).not.toContain(
      'http://api/schedule/tasks/reschedule',
    );
    expect(triggerCalendarReloadSpy).toHaveBeenCalledTimes(1);
  });

  it('issue-242-edit-scheduled AC15：saveTaskFields 回 409 REAUTH_REQUIRED → 跳附重新連接按鈕的通知，回傳 false（表單不關閉）', async () => {
    fetchSpy.mockRejectedValueOnce(apiError('REAUTH_REQUIRED', '請重新連接'));
    const ctx = useSchedulableTasks();

    expect(await ctx.saveTaskFields('github:1', '外部項目', { duration: 90 })).toBe(false);

    expect(toastSpy.add).toHaveBeenCalledTimes(1);
    expect(toastSpy.add.mock.calls[0]![0].actions).toHaveLength(1);
  });

  it('fetchSchedulableTasks 呼叫 GET /schedule/tasks 並存進 state', async () => {
    const tasks = [fakeTask()];
    fetchSpy.mockResolvedValueOnce(tasks);

    const ctx = useSchedulableTasks();
    await ctx.fetchSchedulableTasks();

    expect(fetchSpy).toHaveBeenCalledWith(
      'http://api/schedule/tasks',
      expect.objectContaining({ method: 'GET', headers: { Authorization: 'Bearer jwt-token' } }),
    );
    expect(ctx.tasks.value).toEqual(tasks);
    expect(ctx.loading.value).toBe(false);
  });

  it('fetchSchedulableTasks 失敗時跳出錯誤 toast', async () => {
    fetchSpy.mockRejectedValueOnce(new Error('boom'));

    const ctx = useSchedulableTasks();
    await ctx.fetchSchedulableTasks();

    expect(toastSpy.add).toHaveBeenCalledWith(
      expect.objectContaining({ title: '任務列表載入失敗', color: 'error' }),
    );
  });

  it('issue-242-sync-bell AC16：toggleDone、saveTaskFields 成功後重新讀取鈴鐺，失敗時不讀', async () => {
    refreshNotificationsSpy.mockClear();
    const ctx = useSchedulableTasks();
    fetchSpy.mockResolvedValueOnce({ task_id: 'manual:1', done: true });
    await ctx.toggleDone(fakeTask());
    expect(refreshNotificationsSpy).toHaveBeenCalledTimes(1);

    fetchSpy.mockResolvedValueOnce({ task_id: 'github:1', updated: true, released: false });
    fetchSpy.mockResolvedValueOnce([]);
    await ctx.saveTaskFields('github:1', '外部項目', { duration: 45 });
    expect(refreshNotificationsSpy).toHaveBeenCalledTimes(2);

    fetchSpy.mockRejectedValueOnce(new Error('boom'));
    await ctx.saveTaskFields('github:1', '外部項目', { duration: 45 });
    expect(refreshNotificationsSpy).toHaveBeenCalledTimes(2);
  });

  it('toggleDone 成功：樂觀更新狀態，並呼叫 PATCH /schedule/tasks/done', async () => {
    fetchSpy.mockResolvedValueOnce(undefined);
    const ctx = useSchedulableTasks();
    const task = fakeTask({ id: 'github:42', status: 'To Do' });

    await ctx.toggleDone(task);

    expect(task.status).toBe('Done');
    expect(fetchSpy).toHaveBeenCalledWith(
      'http://api/schedule/tasks/done',
      expect.objectContaining({
        method: 'PATCH',
        body: { task_id: 'github:42', done: true },
        headers: { Authorization: 'Bearer jwt-token' },
      }),
    );
  });

  it('toggleDone 對已完成的任務會取消完成（done: false）', async () => {
    fetchSpy.mockResolvedValueOnce(undefined);
    const ctx = useSchedulableTasks();
    const task = fakeTask({ id: 'github:42', status: 'Done' });

    await ctx.toggleDone(task);

    expect(task.status).toBe('To Do');
    expect(fetchSpy).toHaveBeenCalledWith(
      'http://api/schedule/tasks/done',
      expect.objectContaining({ body: { task_id: 'github:42', done: false } }),
    );
  });

  // issue-242-edit-scheduled AC25：標題「儲存成功」，內容是說明加階段清單
  const RELEASED_TOAST = {
    title: '儲存成功',
    description: '後面的階段已改回未排程，請重新產生排程建議\n階段 2：階段二',
  };

  it('issue-256-stage-order AC21、AC22：取消完成後 released_stages 有階段 → 跳通知、重新載入任務清單與首頁日曆', async () => {
    fetchSpy
      .mockResolvedValueOnce({
        task_id: 'manual:s1',
        done: false,
        released_stages: [{ task_id: 'manual:s2', stage: 2, title: '階段二' }],
      })
      .mockResolvedValueOnce([fakeTask({ id: 'manual:s2' })]);
    const ctx = useSchedulableTasks();

    await ctx.toggleDone(fakeTask({ id: 'manual:s1', status: 'Done' }));

    expect(toastSpy.add).toHaveBeenCalledTimes(1);
    expect(toastSpy.add).toHaveBeenCalledWith(expect.objectContaining(RELEASED_TOAST));
    expect(fetchSpy).toHaveBeenNthCalledWith(
      2,
      'http://api/schedule/tasks',
      expect.objectContaining({ method: 'GET' }),
    );
    expect(triggerCalendarReloadSpy).toHaveBeenCalledTimes(1);
  });

  it('issue-256-stage-order AC21、AC22：released_stages 是空陣列 → 不跳通知、不重新載入', async () => {
    fetchSpy.mockResolvedValueOnce({ task_id: 'manual:s1', done: false, released_stages: [] });
    const ctx = useSchedulableTasks();

    await ctx.toggleDone(fakeTask({ id: 'manual:s1', status: 'Done' }));

    expect(toastSpy.add).not.toHaveBeenCalled();
    expect(fetchSpy).toHaveBeenCalledTimes(1);
    expect(triggerCalendarReloadSpy).not.toHaveBeenCalled();
  });

  it('issue-242-edit-scheduled AC8：toggleDone 標成完成，回應 event_removed: true → 通知「〈標題〉已完成，已從 Google 日曆移除」，重新載入清單與日曆', async () => {
    fetchSpy
      .mockResolvedValueOnce({ task_id: 'manual:t1', done: true, event_removed: true })
      .mockResolvedValueOnce([]);
    const ctx = useSchedulableTasks();

    await ctx.toggleDone(fakeTask({ id: 'manual:t1', title: '寫報告', status: 'To Do' }));

    expect(toastSpy.add).toHaveBeenCalledTimes(1);
    expect(toastSpy.add).toHaveBeenCalledWith(
      expect.objectContaining({ title: '「寫報告」已完成，已從 Google 日曆移除' }),
    );
    expect(fetchSpy).toHaveBeenNthCalledWith(
      2,
      'http://api/schedule/tasks',
      expect.objectContaining({ method: 'GET' }),
    );
    expect(triggerCalendarReloadSpy).toHaveBeenCalledTimes(1);
  });

  it('issue-242-edit-scheduled AC12：toggleDone 取消完成，回應 released: true → 通知「〈標題〉已改回未排程，請重新產生排程建議」，重新載入清單與日曆', async () => {
    fetchSpy
      .mockResolvedValueOnce({ task_id: 'manual:t1', done: false, released: true })
      .mockResolvedValueOnce([]);
    const ctx = useSchedulableTasks();

    await ctx.toggleDone(fakeTask({ id: 'manual:t1', title: '寫報告', status: 'Done' }));

    expect(toastSpy.add).toHaveBeenCalledTimes(1);
    expect(toastSpy.add).toHaveBeenCalledWith(
      expect.objectContaining({ title: '「寫報告」已改回未排程，請重新產生排程建議' }),
    );
    expect(triggerCalendarReloadSpy).toHaveBeenCalledTimes(1);
  });

  it('issue-242-edit-scheduled AC25：toggleDone 取消完成，回應 released: false 與一個 released_stages → 只有一個通知，標題「儲存成功」，內容含階段清單；重新載入清單與日曆', async () => {
    fetchSpy
      .mockResolvedValueOnce({
        task_id: 'manual:s1',
        done: false,
        released: false,
        released_stages: [{ task_id: 'manual:s2', stage: 2, title: '階段二' }],
      })
      .mockResolvedValueOnce([]);
    const ctx = useSchedulableTasks();

    await ctx.toggleDone(fakeTask({ id: 'manual:s1', status: 'Done' }));

    expect(toastSpy.add).toHaveBeenCalledTimes(1);
    expect(toastSpy.add.mock.calls[0]![0].title).toBe('儲存成功');
    expect(toastSpy.add.mock.calls[0]![0].description).toContain('階段 2：階段二');
    expect(triggerCalendarReloadSpy).toHaveBeenCalledTimes(1);
  });

  it('issue-242-edit-scheduled AC15：toggleDone 回 409 REAUTH_REQUIRED → 狀態還原，跳附重新連接按鈕的通知', async () => {
    fetchSpy.mockRejectedValueOnce(apiError('REAUTH_REQUIRED', '請重新連接'));
    const ctx = useSchedulableTasks();
    const task = fakeTask({ id: 'manual:t1', status: 'To Do' });

    await ctx.toggleDone(task);

    expect(task.status).toBe('To Do');
    expect(toastSpy.add).toHaveBeenCalledTimes(1);
    expect(toastSpy.add.mock.calls[0]![0].actions).toHaveLength(1);
  });

  it('toggleDone 失敗時復原本地狀態並跳出錯誤 toast', async () => {
    fetchSpy.mockRejectedValueOnce(new Error('boom'));
    const ctx = useSchedulableTasks();
    const task = fakeTask({ id: 'github:42', status: 'To Do' });

    await ctx.toggleDone(task);

    expect(task.status).toBe('To Do'); // 失敗要復原，不能停在樂觀更新的錯誤狀態
    expect(toastSpy.add).toHaveBeenCalledWith(
      expect.objectContaining({ title: '更新完成狀態失敗', color: 'error' }),
    );
  });

  it('toggleDone 對已完成的任務會取消完成（done: false）', async () => {
    fetchSpy.mockResolvedValueOnce(undefined);
    const ctx = useSchedulableTasks();
    const task = fakeTask({ status: 'Done' });

    await ctx.toggleDone(task);

    expect(fetchSpy.mock.calls[0][1].body).toEqual({ task_id: task.id, done: false });
    expect(task.status).toBe('To Do');
  });
});
