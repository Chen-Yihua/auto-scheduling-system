<script setup lang="ts">
import { computed } from 'vue';
import NoticeBox from '~/components/NoticeBox.vue';
import CardTitle from '~/components/CardTitle.vue';
import PriorityBadge from '~/components/PriorityBadge.vue';
import { useSchedule } from '~/composables/useSchedule';

// 排程精靈的第 3 步；「重新產生」交給精靈回到第 1 步
const emit = defineEmits<{ regenerate: [] }>();

const {
  loading,
  scheduled,
  unscheduled,
  notLinked,
  confirming,
  adjustmentNotice,
  confirmSchedule,
} = useSchedule();

// 提示框開著；只有按打叉會關閉並清掉內容
const noticeOpen = computed({
  get: () => adjustmentNotice.value !== null,
  set: (open: boolean) => {
    if (!open) adjustmentNotice.value = null;
  },
});

const noticeIsEmpty = computed(() => {
  const n = adjustmentNotice.value;
  return !n || (!n.moved.length && !n.added.length && !n.removed.length && !n.dropped.length);
});

// 跨日時才重複顯示日期
const formatRange = (start: string, end: string) => {
  const startDate = new Date(start);
  const endDate = new Date(end);
  const sameDay = startDate.toDateString() === endDate.toDateString();
  const startText = startDate.toLocaleString();
  const endText = sameDay ? endDate.toLocaleTimeString() : endDate.toLocaleString();
  return `${startText} - ${endText}`;
};
</script>

<template>
  <UCard
    :ui="{
      root: 'lg:min-h-0 lg:flex lg:flex-col',
      body: 'lg:flex-1 lg:min-h-0 lg:overflow-y-auto',
    }"
  >
    <template #header>
      <div class="flex flex-wrap items-center justify-between gap-2">
        <CardTitle icon="i-lucide-calendar-clock" title="排程建議" />
        <div class="flex items-center gap-2">
          <UButton
            icon="i-lucide-refresh-cw"
            size="xs"
            color="neutral"
            variant="ghost"
            @click="emit('regenerate')"
          >
            重新產生
          </UButton>
          <UButton
            v-if="!loading && !notLinked && scheduled.length > 0"
            size="xs"
            icon="i-lucide-calendar-check"
            loading-auto
            :loading="confirming"
            @click="confirmSchedule"
          >
            確認排程並寫入 Calendar
          </UButton>
        </div>
      </div>
    </template>

    <div v-if="loading">
      <USkeleton v-for="i in 2" :key="i" class="h-16 mb-4" />
    </div>

    <NoticeBox v-else-if="notLinked" icon="i-lucide-calendar-x">
      Google Calendar 未連接或授權已失效。點右上角的頭像，在 <strong>Key</strong> 頁連接。
    </NoticeBox>

    <div
      v-else-if="scheduled.length === 0 && unscheduled.length === 0"
      class="text-center text-sm text-muted py-6"
    >
      目前沒有可排程的任務或空檔
    </div>

    <div v-else class="space-y-4">
      <div v-if="scheduled.length > 0">
        <div class="text-sm font-semibold text-toned mb-2">已排入時段</div>
        <div class="grid grid-cols-1 gap-2">
          <div
            v-for="item in scheduled"
            :key="item.task_id"
            class="flex items-center justify-between rounded-lg border border-default px-3 py-2"
          >
            <div class="flex items-center gap-2 min-w-0">
              <PriorityBadge :priority="item.priority" />
              <span class="text-sm line-clamp-2 break-words text-balance min-w-0">{{
                item.title
              }}</span>
              <UBadge
                v-if="item.change"
                size="sm"
                variant="subtle"
                :color="item.change === 'added' ? 'success' : 'warning'"
              >
                {{ item.change === 'added' ? '新加入' : '已調整' }}
              </UBadge>
            </div>
            <span class="text-xs text-muted whitespace-nowrap ml-2">{{
              formatRange(item.start, item.end)
            }}</span>
          </div>
        </div>
      </div>

      <div v-if="unscheduled.length > 0">
        <div class="text-sm font-semibold text-toned mb-2">排不進去</div>
        <div class="grid grid-cols-1 gap-2">
          <div
            v-for="item in unscheduled"
            :key="item.task_id"
            class="rounded-lg border border-default px-3 py-2"
          >
            <div class="flex items-center gap-2 min-w-0">
              <PriorityBadge :priority="item.priority" />
              <span class="text-sm line-clamp-2 break-words text-balance min-w-0">{{
                item.title
              }}</span>
            </div>
            <div class="text-xs text-muted mt-1">{{ item.reason }}</div>
          </div>
        </div>
      </div>
    </div>

    <UModal v-model:open="noticeOpen" title="部分任務或日曆有變更" :dismissible="false">
      <!-- Nuxt UI 3.1.0 的 slot 型別和新版 Vue 不相容（誤報）；升級後不再報錯時 vue-tsc 會提示移除 -->
      <!-- @vue-expect-error -->
      <template #body>
        <p v-if="noticeIsEmpty" class="text-sm">
          部分任務欄位被修改，建議的時段沒有改變，請再按確認排程
        </p>
        <div v-else-if="adjustmentNotice" class="space-y-4 text-sm">
          <div v-if="adjustmentNotice.moved.length > 0">
            <div class="font-semibold mb-1">移動時段</div>
            <ul class="space-y-1">
              <li v-for="item in adjustmentNotice.moved" :key="`moved-${item.task_id}`">
                {{ item.title }}：{{ formatRange(item.previousStart, item.previousEnd) }} →
                {{ formatRange(item.start, item.end) }}
              </li>
            </ul>
          </div>
          <div v-if="adjustmentNotice.added.length > 0">
            <div class="font-semibold mb-1">新加入</div>
            <ul class="space-y-1">
              <li v-for="item in adjustmentNotice.added" :key="`added-${item.task_id}`">
                {{ item.title }}：{{ formatRange(item.start, item.end) }}
              </li>
            </ul>
          </div>
          <div v-if="adjustmentNotice.removed.length > 0">
            <div class="font-semibold mb-1">被拿掉（已刪除、已完成或已排程）</div>
            <ul class="space-y-1">
              <li v-for="item in adjustmentNotice.removed" :key="`removed-${item.task_id}`">
                {{ item.title }}
              </li>
            </ul>
          </div>
          <div v-if="adjustmentNotice.dropped.length > 0">
            <div class="font-semibold mb-1">排不進去</div>
            <ul class="space-y-1">
              <li v-for="item in adjustmentNotice.dropped" :key="`dropped-${item.task_id}`">
                {{ item.title }}：{{ item.reason }}
              </li>
            </ul>
          </div>
        </div>
      </template>
    </UModal>
  </UCard>
</template>
