// 換使用者時通知清單的處理；顯示與關閉的行為由 NotificationBell.test.ts 負責
import { describe, it, expect, vi } from 'vitest';
import { nextTick, type Ref } from 'vue';

import { useNotifications } from '~/composables/useNotifications';
import type { AppNotification } from '~/types/notification';

const clerk = vi.hoisted(() => ({ userId: null as unknown as Ref<string | null> }));
vi.mock('@clerk/vue', async () => {
  const { ref } = await import('vue');
  clerk.userId = ref<string | null>('user_a');
  return {
    useAuth: () => ({
      getToken: { value: vi.fn().mockResolvedValue('jwt') },
      userId: clerk.userId,
    }),
  };
});
vi.stubGlobal('useToast', () => ({ add: vi.fn() }));
vi.stubGlobal('useRuntimeConfig', () => ({ public: { apiBaseUrl: 'http://api' } }));

const fetchSpy = vi.fn();
vi.stubGlobal('$fetch', (...a: unknown[]) => fetchSpy(...a));

const note = (item_id: string): AppNotification => ({
  item_id,
  title: item_id,
  kind: 'released',
  with_released_stages: false,
  created_at: '2030-01-01T09:00:00Z',
});

describe('useNotifications 換使用者', () => {
  it('issue-242-sync-bell 需求 14：換成另一個使用者或登出後，清空前一個使用者的通知', async () => {
    fetchSpy.mockResolvedValueOnce([note('manual:a')]);
    const { notifications, refresh } = useNotifications();
    await refresh();
    expect(notifications.value).toHaveLength(1);

    clerk.userId.value = 'user_b';
    await nextTick();
    expect(notifications.value).toEqual([]);

    clerk.userId.value = 'user_a';
    await refresh();
    clerk.userId.value = null;
    await nextTick();
    expect(notifications.value).toEqual([]);
  });

  it('issue-242-sync-bell 需求 14：A 的讀取比換人還晚回來時，丟掉結果，不蓋掉 B 的清單', async () => {
    clerk.userId.value = 'user_a';
    await nextTick();
    let resolveA!: (v: AppNotification[]) => void;
    fetchSpy.mockReturnValueOnce(new Promise<AppNotification[]>((r) => (resolveA = r)));
    const { notifications, refresh } = useNotifications();
    const pending = refresh();
    await vi.waitFor(() => expect(fetchSpy).toHaveBeenCalled());

    clerk.userId.value = 'user_b';
    await nextTick();
    resolveA([note('manual:a')]);
    await pending;

    expect(notifications.value).toEqual([]);
  });
});
