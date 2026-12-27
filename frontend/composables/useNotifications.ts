import { ref } from 'vue';
import { useAuth } from '@clerk/vue';
import { createSharedComposable } from '@vueuse/core';
import type { AppNotification } from '@/types/notification';
import { logApiError } from '@/utils/errorMessages';

// 頁首鈴鐺的通知；共用同一份狀態，各處操作成功後呼叫 refresh 讓鈴鐺馬上更新
function useNotificationsImpl() {
  const config = useRuntimeConfig();
  const { getToken } = useAuth();
  const BASE_URL = config.public.apiBaseUrl;

  const notifications = ref<AppNotification[]>([]);

  async function authHeaders() {
    const token = await getToken.value();
    if (!token) throw new Error('找不到 JWT');
    return { Authorization: `Bearer ${token}` };
  }

  // 失敗時保留上一次的清單，不跳通知：鈴鐺讀不到不影響操作
  async function refresh() {
    try {
      notifications.value = await $fetch<AppNotification[]>(`${BASE_URL}/notifications`, {
        headers: await authHeaders(),
      });
    } catch (error) {
      logApiError('讀取通知失敗', error);
    }
  }

  // 帶上看到的時間：關閉前同一個項目又有新通知時，後端不會把新的一起清掉
  async function dismiss(notification: AppNotification) {
    try {
      await $fetch(`${BASE_URL}/notifications/dismiss`, {
        method: 'POST',
        body: { item_id: notification.item_id, created_at: notification.created_at },
        headers: await authHeaders(),
      });
    } catch (error) {
      logApiError('關閉通知失敗', error);
      return;
    }
    await refresh();
  }

  return { notifications, refresh, dismiss };
}

export const useNotifications = createSharedComposable(useNotificationsImpl);
