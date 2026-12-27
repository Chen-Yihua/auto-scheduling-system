<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue';
import { onClickOutside } from '@vueuse/core';
import { useNotifications } from '~/composables/useNotifications';
import { formatDateTime } from '~/utils/format';
import { notificationText } from '~/utils/notificationText';

const { notifications, refresh, dismiss } = useNotifications();
const route = useRoute();

const open = ref(false);
const root = ref<HTMLElement | null>(null);
onClickOutside(root, () => (open.value = false));

const sorted = computed(() =>
  [...notifications.value].sort((a, b) => b.created_at.localeCompare(a.created_at)),
);

function toggle() {
  open.value = !open.value;
}

onMounted(refresh);
// 換頁時重新讀取：定時同步在使用者不在畫面上時記的通知，也能在下一次操作時看到
watch(() => route.path, refresh);
</script>

<template>
  <div ref="root" class="relative">
    <UButton
      icon="i-lucide-bell"
      color="neutral"
      variant="ghost"
      aria-label="通知"
      @click="toggle"
    />
    <span
      v-if="notifications.length"
      data-testid="notification-count"
      class="absolute -top-1 -right-1 min-w-4 h-4 px-1 rounded-full bg-red-600 text-white text-[10px] leading-4 text-center pointer-events-none"
    >
      {{ notifications.length }}
    </span>

    <div
      v-if="open"
      data-testid="notification-list"
      class="absolute right-0 mt-2 w-80 max-h-96 overflow-y-auto rounded-lg bg-default shadow-lg ring ring-default z-50"
    >
      <p v-if="!sorted.length" class="p-4 text-sm text-toned">沒有通知</p>
      <ul v-else class="divide-y divide-default">
        <li
          v-for="n in sorted"
          :key="n.item_id"
          data-testid="notification-item"
          class="flex items-start gap-2 p-3"
        >
          <div class="flex-1 min-w-0">
            <p class="text-sm text-highlighted break-words">{{ notificationText(n) }}</p>
            <p class="text-xs text-toned mt-1">{{ formatDateTime(n.created_at) }}</p>
          </div>
          <UButton
            icon="i-lucide-x"
            color="neutral"
            variant="ghost"
            size="xs"
            aria-label="關閉通知"
            @click="dismiss(n)"
          />
        </li>
      </ul>
    </div>
  </div>
</template>
