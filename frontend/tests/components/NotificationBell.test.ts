import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { mount, flushPromises } from '@vue/test-utils';
import { ref, h, defineComponent } from 'vue';

import NotificationBell from '~/components/header/NotificationBell.vue';
import type { AppNotification } from '~/types/notification';

vi.mock('@clerk/vue', () => ({
  useAuth: () => ({ getToken: { value: vi.fn().mockResolvedValue('jwt') } }),
}));
const toastAdd = vi.fn();
vi.stubGlobal('useToast', () => ({ add: toastAdd }));
vi.stubGlobal('useRuntimeConfig', () => ({ public: { apiBaseUrl: 'http://api' } }));
const routePath = ref('/');
vi.stubGlobal('useRoute', () => ({
  get path() {
    return routePath.value;
  },
}));

// createSharedComposable 會在多個測試間共用狀態，每次換成新的
let fetchSpy = vi.fn();
vi.stubGlobal('$fetch', (...a: unknown[]) => fetchSpy(...a));

vi.mock('@vueuse/core', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@vueuse/core')>()),
  createSharedComposable: <T extends (...a: never[]) => unknown>(fn: T) => fn,
}));

const UButtonStub = defineComponent({
  emits: ['click'],
  setup(_p, { emit, attrs }) {
    return () => h('button', { ...attrs, onClick: () => emit('click') });
  },
});

const note = (over: Partial<AppNotification>): AppNotification => ({
  item_id: 'manual:1',
  title: '任務一',
  kind: 'released',
  with_released_stages: false,
  created_at: '2030-01-01T09:00:00Z',
  ...over,
});

const THREE = [
  note({
    item_id: 'jira:1',
    title: 'Jira 項目',
    kind: 'due_changed_released',
    created_at: '2030-01-03T09:00:00Z',
  }),
  note({
    item_id: 'moodle:https://m/1',
    title: '作業',
    kind: 'platform_done_failed',
    created_at: '2030-01-02T09:00:00Z',
  }),
  note({ item_id: 'manual:1', title: '任務一', kind: 'released', with_released_stages: true }),
];

const mountBell = () => mount(NotificationBell, { global: { stubs: { UButton: UButtonStub } } });

describe('header/NotificationBell.vue', () => {
  let wrapper: ReturnType<typeof mount> | null = null;

  beforeEach(() => {
    fetchSpy = vi.fn();
    toastAdd.mockClear();
    routePath.value = '/';
  });
  afterEach(() => {
    wrapper?.unmount();
    wrapper = null;
  });

  it('issue-242-sync-bell AC15：有 3 筆通知時顯示「3」，打開清單照需求 7 的文字、新的在前面，關掉清單後數量還在', async () => {
    fetchSpy.mockResolvedValueOnce([THREE[2], THREE[0], THREE[1]]);
    wrapper = mountBell();
    await flushPromises();

    expect(wrapper.find('[data-testid="notification-count"]').text()).toBe('3');
    await wrapper.find('[aria-label="通知"]').trigger('click');
    const items = wrapper.findAll('[data-testid="notification-item"]');
    expect(items.map((i) => i.find('p').text())).toEqual([
      'Jira 項目的截止日期在平台上變了，已改回未排程，請重新產生排程建議',
      '作業在平台上已完成，但 Google 日曆沒有更新，請自己刪除日曆上的事件',
      '任務一已改回未排程，請重新產生排程建議；後面的階段也已改回未排程',
    ]);

    await wrapper.find('[aria-label="通知"]').trigger('click');
    expect(wrapper.find('[data-testid="notification-list"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="notification-count"]').text()).toBe('3');
  });

  it('issue-203-sync-deletion AC14：通知代碼 platform_deleted_failed 顯示「〈標題〉在平台上已刪除，但 Google 日曆沒有更新，請自己刪除日曆上的事件」', async () => {
    fetchSpy.mockResolvedValueOnce([
      note({ item_id: 'github:1', title: '某個 issue', kind: 'platform_deleted_failed' }),
    ]);
    wrapper = mountBell();
    await flushPromises();

    await wrapper.find('[aria-label="通知"]').trigger('click');

    expect(wrapper.find('[data-testid="notification-item"] p').text()).toBe(
      '某個 issue在平台上已刪除，但 Google 日曆沒有更新，請自己刪除日曆上的事件',
    );
  });

  it('issue-242-sync-bell AC15：按關閉送 POST /notifications/dismiss（帶 item_id 與 created_at），接著重新讀取，剩 2 筆', async () => {
    fetchSpy
      .mockResolvedValueOnce(THREE)
      .mockResolvedValueOnce(undefined)
      .mockResolvedValueOnce(THREE.slice(0, 2));
    wrapper = mountBell();
    await flushPromises();
    await wrapper.find('[aria-label="通知"]').trigger('click');

    await wrapper.findAll('[aria-label="關閉通知"]')[2]!.trigger('click');
    await flushPromises();

    expect(fetchSpy).toHaveBeenNthCalledWith(
      2,
      'http://api/notifications/dismiss',
      expect.objectContaining({
        method: 'POST',
        body: { item_id: 'manual:1', created_at: '2030-01-01T09:00:00Z' },
      }),
    );
    expect(fetchSpy).toHaveBeenNthCalledWith(3, 'http://api/notifications', expect.anything());
    expect(wrapper.find('[data-testid="notification-count"]').text()).toBe('2');
  });

  it('issue-242-sync-bell AC23：關閉時同一個項目已有新通知 → 重新讀取後清單顯示新的通知，數量不變', async () => {
    const newer = note({ kind: 'stages_released', created_at: '2030-01-05T09:00:00Z' });
    fetchSpy
      .mockResolvedValueOnce([note({})])
      .mockResolvedValueOnce(undefined)
      .mockResolvedValueOnce([newer]);
    wrapper = mountBell();
    await flushPromises();
    await wrapper.find('[aria-label="通知"]').trigger('click');

    await wrapper.find('[aria-label="關閉通知"]').trigger('click');
    await flushPromises();

    expect(wrapper.find('[data-testid="notification-count"]').text()).toBe('1');
    expect(wrapper.find('[data-testid="notification-item"] p').text()).toBe(
      '任務一後面的階段已改回未排程，請重新產生排程建議',
    );
  });

  it('issue-242-sync-bell AC15：沒有通知時不顯示數量，清單寫「沒有通知」', async () => {
    fetchSpy.mockResolvedValueOnce([]);
    wrapper = mountBell();
    await flushPromises();

    expect(wrapper.find('[data-testid="notification-count"]').exists()).toBe(false);
    await wrapper.find('[aria-label="通知"]').trigger('click');
    expect(wrapper.text()).toContain('沒有通知');
  });

  it('issue-242-sync-bell 需求 12：換頁時重新讀取一次 GET /notifications', async () => {
    fetchSpy.mockResolvedValue([]);
    wrapper = mountBell();
    await flushPromises();
    expect(fetchSpy).toHaveBeenCalledTimes(1);

    routePath.value = '/tasks';
    await flushPromises();

    expect(fetchSpy).toHaveBeenCalledTimes(2);
    expect(fetchSpy).toHaveBeenLastCalledWith('http://api/notifications', expect.anything());
  });

  it('issue-242-sync-bell AC24：關閉失敗跳錯誤 toast「關閉通知失敗」，那一筆還在、數量不變；再按一次成功就清掉', async () => {
    fetchSpy
      .mockResolvedValueOnce(THREE)
      .mockRejectedValueOnce(new Error('500'))
      .mockResolvedValueOnce(undefined)
      .mockResolvedValueOnce(THREE.slice(0, 2));
    wrapper = mountBell();
    await flushPromises();
    await wrapper.find('[aria-label="通知"]').trigger('click');

    await wrapper.findAll('[aria-label="關閉通知"]')[2]!.trigger('click');
    await flushPromises();

    expect(toastAdd).toHaveBeenCalledWith(
      expect.objectContaining({ title: '關閉通知失敗', color: 'error' }),
    );
    expect(wrapper.find('[data-testid="notification-count"]').text()).toBe('3');
    expect(fetchSpy).toHaveBeenCalledTimes(2);

    await wrapper.findAll('[aria-label="關閉通知"]')[2]!.trigger('click');
    await flushPromises();
    expect(toastAdd).toHaveBeenCalledTimes(1);
    expect(wrapper.find('[data-testid="notification-count"]').text()).toBe('2');
  });
});
