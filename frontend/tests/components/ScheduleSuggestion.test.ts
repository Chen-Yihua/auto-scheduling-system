import { describe, it, expect, vi, beforeEach } from 'vitest';
import { mount } from '@vue/test-utils';
import { ref as vueRef, h, defineComponent } from 'vue';

import ScheduleSuggestion from '~/components/tasks/ScheduleSuggestion.vue';
import type { AdjustmentNotice, ScheduledTask, UnscheduledTask } from '~/types/schedule';

vi.mock('#imports', () => ({
  useRuntimeConfig: () => ({ public: { apiBaseUrl: 'http://api' } }),
  useToast: () => ({ add: vi.fn() }),
}));

const loadingRef = vueRef(false);
const scheduledRef = vueRef<ScheduledTask[]>([]);
const unscheduledRef = vueRef<UnscheduledTask[]>([]);
const notLinkedRef = vueRef(false);
const confirmingRef = vueRef(false);
const noticeRef = vueRef<AdjustmentNotice | null>(null);
const fetchSpy = vi.fn();
const confirmSpy = vi.fn();

vi.mock('~/composables/useSchedule', () => ({
  useSchedule: () => ({
    loading: loadingRef,
    scheduled: scheduledRef,
    unscheduled: unscheduledRef,
    notLinked: notLinkedRef,
    confirming: confirmingRef,
    adjustmentNotice: noticeRef,
    fetchScheduleSuggestion: fetchSpy,
    confirmSchedule: confirmSpy,
  }),
}));

const UCardStub = defineComponent({
  name: 'UCard',
  setup(_props, { slots }) {
    return () =>
      h('div', { class: 'u-card-stub' }, [
        h('div', { 'data-testid': 'card-header' }, slots.header?.()),
        h('div', { 'data-testid': 'card-body' }, slots.default?.()),
      ]);
  },
});

// 預設 stub 不渲染 slot，要看到按鈕文字並觸發點擊，所以用假元件
const UButtonStub = defineComponent({
  name: 'UButton',
  setup(_props, { slots, attrs }) {
    return () => h('button', attrs, slots.default?.());
  },
});

const uiStubs = {
  UCard: UCardStub,
  UIcon: true,
  UBadge: { template: '<span><slot /></span>' },
  UButton: UButtonStub,
  USkeleton: true,
  // 反映 open 的提示框，內容與打叉按鈕都畫出來
  UModal: defineComponent({
    props: { open: Boolean, title: String, dismissible: { type: Boolean, default: true } },
    emits: ['update:open'],
    setup(props, { slots, emit }) {
      return () =>
        props.open
          ? h('div', { 'data-testid': 'modal', 'data-dismissible': String(props.dismissible) }, [
              h('h2', props.title),
              h('button', {
                'data-testid': 'modal-close',
                onClick: () => emit('update:open', false),
              }),
              slots.body?.(),
            ])
          : null;
    },
  }),
};

const render = () => mount(ScheduleSuggestion, { global: { stubs: uiStubs } });

const NOT_CONNECTED_TEXT = 'Google Calendar 未連接或授權已失效。點右上角的頭像，在 Key 頁連接。';

describe('ScheduleSuggestion.vue', () => {
  beforeEach(() => {
    loadingRef.value = false;
    scheduledRef.value = [];
    unscheduledRef.value = [];
    notLinkedRef.value = false;
    confirmingRef.value = false;
    noticeRef.value = null;
    fetchSpy.mockClear();
    confirmSpy.mockClear();
  });

  it('掛載時不會自己抓排程建議，由精靈完成時產生', () => {
    render();
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it('issue-178 AC35：按「重新產生」通知精靈回到第 1 步，卡片自己不呼叫產生建議', async () => {
    const wrapper = render();

    await wrapper
      .findAll('button')
      .find((b) => b.text() === '重新產生')!
      .trigger('click');

    expect(wrapper.emitted('regenerate')).toHaveLength(1);
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it('AC14：從沒連接過 Google Calendar 時，提示前往帳號設定連接，不再指向右側卡片', () => {
    notLinkedRef.value = true;
    const wrapper = render();
    // issue-42 需求 3 改了這段文字
    expect(wrapper.text()).toContain(NOT_CONNECTED_TEXT);
    expect(wrapper.find('strong').text()).toBe('Key');
    expect(wrapper.text()).not.toContain('右側卡片');
  });

  it('沒有任何排程建議時顯示空狀態', () => {
    const wrapper = render();
    expect(wrapper.text()).toContain('目前沒有可排程的任務或空檔');
  });

  it('顯示已排入時段與排不進去的任務', () => {
    scheduledRef.value = [
      {
        task_id: 't1',
        title: '已排任務',
        priority: 'High',
        start: '2026-09-10T09:00:00Z',
        end: '2026-09-10T10:00:00Z',
      },
    ];
    unscheduledRef.value = [
      { task_id: 't2', title: '排不進去的任務', priority: 'Low', reason: '沒有足夠的空檔可以安排' },
    ];

    const wrapper = render();

    expect(wrapper.text()).toContain('已排任務');
    expect(wrapper.text()).toContain('排不進去的任務');
    expect(wrapper.text()).toContain('沒有足夠的空檔可以安排');
  });

  it('issue-238-task-fields-changed AC8：change 是 adjusted、added 的任務分別標「已調整」「新加入」，是 null 的不標', () => {
    const base = {
      priority: 'High' as const,
      start: '2026-09-10T09:00:00Z',
      end: '2026-09-10T10:00:00Z',
    };
    scheduledRef.value = [
      { ...base, task_id: 't1', title: '移動的任務', change: 'adjusted' },
      { ...base, task_id: 't2', title: '新的任務', change: 'added' },
      { ...base, task_id: 't3', title: '固定的任務', change: null },
    ];

    const rows = render().findAll('.rounded-lg');

    expect(rows[0].text()).toContain('已調整');
    expect(rows[1].text()).toContain('新加入');
    expect(rows[2].text()).not.toMatch(/已調整|新加入/);
  });

  it('issue-238-task-fields-changed AC8：有調整內容時跳出提示框，四類各自列出；按打叉後關閉', async () => {
    noticeRef.value = {
      moved: [
        {
          task_id: 't1',
          title: '移動的任務',
          previousStart: '2026-09-10T09:00:00Z',
          previousEnd: '2026-09-10T10:00:00Z',
          start: '2026-09-10T11:00:00Z',
          end: '2026-09-10T12:00:00Z',
        },
      ],
      added: [
        {
          task_id: 't2',
          title: '新的任務',
          start: '2026-09-10T13:00:00Z',
          end: '2026-09-10T14:00:00Z',
        },
      ],
      removed: [{ task_id: 't3', title: '被刪的任務' }],
      dropped: [{ task_id: 't4', title: '放不下的任務', reason: '沒有足夠的空檔可以安排' }],
    };
    const wrapper = render();

    const text = wrapper.find('[data-testid="modal"]').text();
    expect(text).toContain('部分任務或日曆有變更');
    for (const expected of [
      '移動的任務',
      '新的任務',
      '被刪的任務',
      '放不下的任務',
      '沒有足夠的空檔可以安排',
    ]) {
      expect(text).toContain(expected);
    }

    const range = (start: string, end: string) => {
      const a = new Date(start);
      const b = new Date(end);
      return `${a.toLocaleString()} - ${b.toLocaleTimeString()}`;
    };
    const movedRow = wrapper.findAll('li').find((li) => li.text().includes('移動的任務'))!;
    expect(movedRow.text()).toContain(range('2026-09-10T09:00:00Z', '2026-09-10T10:00:00Z'));
    expect(movedRow.text()).toContain(range('2026-09-10T11:00:00Z', '2026-09-10T12:00:00Z'));

    await wrapper.find('[data-testid="modal-close"]').trigger('click');

    expect(noticeRef.value).toBeNull();
    expect(wrapper.find('[data-testid="modal"]').exists()).toBe(false);
  });

  it('issue-238-task-fields-changed AC8：提示框點外面或按 Esc 不會關閉，只有打叉能關', () => {
    noticeRef.value = { moved: [], added: [], removed: [], dropped: [] };

    expect(render().find('[data-testid="modal"]').attributes('data-dismissible')).toBe('false');
  });

  it('issue-238-task-fields-changed AC8：只有移動、沒有排不進去時，提示框沒有「排不進去」分類', () => {
    noticeRef.value = {
      moved: [
        {
          task_id: 't1',
          title: '移動的任務',
          previousStart: '2026-09-10T09:00:00Z',
          previousEnd: '2026-09-10T10:00:00Z',
          start: '2026-09-10T11:00:00Z',
          end: '2026-09-10T12:00:00Z',
        },
      ],
      added: [],
      removed: [],
      dropped: [],
    };

    const text = render().find('[data-testid="modal"]').text();
    expect(text).toContain('移動時段');
    expect(text).not.toContain('排不進去');
    expect(text).not.toContain('新加入');
    expect(text).not.toContain('被拿掉');
  });

  it('issue-238-task-fields-changed AC8：四類都沒有時寫「部分任務欄位被修改，建議的時段沒有改變，請再按確認排程」', () => {
    noticeRef.value = { moved: [], added: [], removed: [], dropped: [] };

    expect(render().find('[data-testid="modal"]').text()).toContain(
      '部分任務欄位被修改，建議的時段沒有改變，請再按確認排程',
    );
  });

  const CONFIRM = '確認排程並寫入 Calendar';
  const confirmIn = (wrapper: ReturnType<typeof render>, area: 'card-header' | 'card-body') =>
    wrapper
      .find(`[data-testid="${area}"]`)
      .findAll('button')
      .find((b) => b.text().includes(CONFIRM));

  it('fit-viewport-layout AC20：有已排入時段的任務時，確認按鈕在標題列、排在「重新產生」後面，內容區沒有；按下去呼叫 confirmSchedule', async () => {
    scheduledRef.value = [
      {
        task_id: 't1',
        title: '已排任務',
        priority: 'High',
        start: '2026-09-10T09:00:00Z',
        end: '2026-09-10T10:00:00Z',
      },
    ];

    const wrapper = render();
    const headerTexts = wrapper
      .find('[data-testid="card-header"]')
      .findAll('button')
      .map((b) => b.text());
    expect(headerTexts).toEqual(['重新產生', CONFIRM]);
    expect(confirmIn(wrapper, 'card-body')).toBeUndefined();

    await confirmIn(wrapper, 'card-header')!.trigger('click');
    expect(confirmSpy).toHaveBeenCalledTimes(1);
  });

  describe('fit-viewport-layout AC21：標題列沒有確認按鈕的情況', () => {
    const scheduledItem: ScheduledTask = {
      task_id: 't1',
      title: '已排任務',
      priority: 'High',
      start: '2026-09-10T09:00:00Z',
      end: '2026-09-10T10:00:00Z',
    };

    it('載入中', () => {
      scheduledRef.value = [scheduledItem];
      loadingRef.value = true;
      expect(confirmIn(render(), 'card-header')).toBeUndefined();
    });

    it('Google Calendar 未連接', () => {
      scheduledRef.value = [scheduledItem];
      notLinkedRef.value = true;
      expect(confirmIn(render(), 'card-header')).toBeUndefined();
    });

    it('沒有可排程的任務', () => {
      expect(confirmIn(render(), 'card-header')).toBeUndefined();
    });

    it('只有排不進去的任務', () => {
      unscheduledRef.value = [
        {
          task_id: 't2',
          title: '排不進去的任務',
          priority: 'Low',
          reason: '沒有足夠的空檔可以安排',
        },
      ];
      expect(confirmIn(render(), 'card-header')).toBeUndefined();
    });
  });
});
