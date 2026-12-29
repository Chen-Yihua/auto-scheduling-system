// 新增、編輯任務的視窗：接真的 useTaskForm，只假造網路請求；元件怎麼呼叫 composable 見 TaskEditModal.actions.test.ts
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { mount, shallowMount, flushPromises, enableAutoUnmount } from '@vue/test-utils';
import { ref, defineComponent, h } from 'vue';
import type { Component } from 'vue';

import TaskEditModal from '~/components/tasks/TaskEditModal.vue';
import TodayTasks from '~/components/dashboard/TodayTasks.vue';
import { fromDate, getLocalTimeZone } from '@internationalized/date';
import { AI_PRIORITY, useTaskForm } from '~/composables/useTaskForm';

enableAutoUnmount(afterEach);

const tokenSpy = vi.fn().mockResolvedValue('dummy-token');
let fetchSpy = vi.fn();
const userRef = ref<{ id: string } | null>({ id: 'u1' });

vi.stubGlobal('useToast', () => ({ add: vi.fn() }));
vi.stubGlobal('useRuntimeConfig', () => ({ public: { apiBaseUrl: 'http://localhost:8000' } }));
vi.stubGlobal('$fetch', (...args: unknown[]) => fetchSpy(...args));
vi.stubGlobal('useState', (_key: string, init: () => unknown) => ref(init()));

vi.mock('@clerk/vue', () => ({
  useAuth: () => ({ getToken: { value: tokenSpy } }),
  useUser: () => ({ user: userRef }),
}));
vi.mock('@/composables/useGoogleCalendar', () => ({
  useGoogleCalendar: () => ({ triggerCalendarReload: vi.fn() }),
}));

// 反映 open prop 的 UModal，同時把 content slot 畫出來
const StubModal = defineComponent({
  name: 'UModal',
  props: { open: { type: Boolean, default: false } },
  setup(props, { slots }) {
    return () =>
      h('div', { class: 'u-modal-stub', 'data-open': props.open ? 'true' : 'false' }, [
        slots.default?.(),
        slots.content?.(),
      ]);
  },
});
const StubButton = defineComponent({
  name: 'UButton',
  emits: ['click'],
  setup(_, { emit, slots }) {
    return () => h('button', { onClick: (e: Event) => emit('click', e) }, slots.default?.());
  },
});

const uiStubs: Record<string, boolean | Component> = {
  UButton: StubButton,
  UModal: StubModal,
  UForm: defineComponent({
    name: 'UForm',
    setup:
      (_, { slots }) =>
      () =>
        h('form', slots.default?.()),
  }),
  UInput: true,
  UTextarea: true,
  UFormField: true,
  USelect: true,
  UPopover: true,
  UCalendar: true,
  USkeleton: true,
  UBadge: true,
  UIcon: true,
};

const fullTask = (eventId: string | null = null) => ({
  id: 't0',
  user_id: 'u1',
  title: '任務0',
  description: '',
  priority: 'Low' as const,
  status: 'To Do',
  due_date: null,
  calendar_event_id: eventId,
});

function mockFetchByUrl(responses: Record<string, unknown>) {
  fetchSpy.mockImplementation(async (url: string) => {
    const match = Object.keys(responses).find((key) => url.includes(key));
    return match ? responses[match] : [];
  });
}

describe('TaskEditModal.vue', () => {
  beforeEach(() => {
    fetchSpy = vi.fn();
    userRef.value = { id: 'u1' };
    mockFetchByUrl({ '/manual-tasks/me': [], '/schedule/tasks': [] });
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('跟任務列表的新增任務按鈕共用同一份 showEditModal：設成 true 視窗就打開', async () => {
    const wrapper = shallowMount(TaskEditModal, { global: { stubs: uiStubs } });
    await flushPromises();
    expect(wrapper.find('.u-modal-stub').attributes('data-open')).toBe('false');

    const { showEditModal } = useTaskForm();
    showEditModal.value = true;
    await flushPromises();

    expect(wrapper.find('.u-modal-stub').attributes('data-open')).toBe('true');
    showEditModal.value = false;
  });

  it('issue-178 AC19：startEditTask 帶入完整的任務資料後，視窗打開並進入編輯模式', async () => {
    const wrapper = shallowMount(TaskEditModal, { global: { stubs: uiStubs } });
    await flushPromises();
    const { startEditTask, state, isEditMode, onCancel } = useTaskForm();

    startEditTask({ ...fullTask(), title: '要編輯的任務' });
    await flushPromises();

    expect(wrapper.find('.u-modal-stub').attributes('data-open')).toBe('true');
    expect(isEditMode.value).toBe(true);
    expect(state.title).toBe('要編輯的任務');
    onCancel();
  });

  // ---------- issue-242-edit-scheduled 需求 15：表單上方的提示 ----------
  const NOTE = '[data-testid="reschedule-note"]';
  const RELEASE_NOTE = '任務回到排程清單';
  const REMOVE_NOTE = '儲存後會從 Google 日曆移除這個任務的時段';
  const scheduled = (extra: Record<string, unknown> = {}) => ({
    ...fullTask('ev-1'),
    duration: 60,
    due_date: '2030-01-10T04:00:00Z',
    scheduled_start: new Date(Date.now() + 86_400_000).toISOString(),
    ...extra,
  });

  async function openEdit(task: Record<string, unknown>) {
    const wrapper = shallowMount(TaskEditModal, { global: { stubs: uiStubs } });
    await flushPromises();
    const ctx = useTaskForm();
    ctx.startEditTask(task as never);
    await flushPromises();
    return { wrapper, ctx };
  }

  it('issue-242-edit-scheduled AC17：打開未完成、已排程的任務，一開始沒有提示；改了時長、截止日期、優先序、To Do → In Progress 任一個才出現，改回原值消失；只改標題或描述時沒有', async () => {
    const { wrapper, ctx } = await openEdit(scheduled());
    const noteText = () => (wrapper.find(NOTE).exists() ? wrapper.find(NOTE).text() : null);
    expect(noteText()).toBeNull();

    ctx.state.duration = 90;
    await flushPromises();
    expect(noteText()).toContain(RELEASE_NOTE);
    ctx.state.duration = 60;
    await flushPromises();
    expect(noteText()).toBeNull();

    ctx.modelValue.value = fromDate(new Date('2030-02-01T04:00:00Z'), getLocalTimeZone());
    await flushPromises();
    expect(noteText()).toContain(RELEASE_NOTE);
    ctx.modelValue.value = fromDate(new Date('2030-01-10T04:00:00Z'), getLocalTimeZone());
    await flushPromises();
    expect(noteText()).toBeNull();

    ctx.state.priority = 'High';
    await flushPromises();
    expect(noteText()).toContain(RELEASE_NOTE);
    ctx.state.priority = 'Low';
    await flushPromises();
    expect(noteText()).toBeNull();

    ctx.state.status = 'In Progress';
    await flushPromises();
    expect(noteText()).toContain(RELEASE_NOTE);
    ctx.state.status = 'To Do';
    await flushPromises();
    expect(noteText()).toBeNull();

    ctx.state.title = '新標題';
    ctx.state.description = '新描述';
    await flushPromises();
    expect(noteText()).toBeNull();
    ctx.onCancel();
  });

  it('issue-260-clear-due-date AC6：打開已排程、To Do、有截止日期的任務，清除截止日期出現「任務回到排程清單。」的提示；選回原本的日期後消失', async () => {
    const { wrapper, ctx } = await openEdit(scheduled());

    ctx.modelValue.value = null;
    await flushPromises();
    expect(wrapper.find(NOTE).text()).toContain(RELEASE_NOTE);

    ctx.modelValue.value = fromDate(new Date('2030-01-10T04:00:00Z'), getLocalTimeZone());
    await flushPromises();
    expect(wrapper.find(NOTE).exists()).toBe(false);
    ctx.onCancel();
  });

  it('issue-242-edit-scheduled AC18：未完成、已排程的任務把狀態改成 Done：scheduled_start 在明天時顯示「儲存後會從 Google 日曆移除這個任務的時段」；已經過了、沒有這個值時不顯示，同時改了時長也一樣不顯示', async () => {
    const cases = [
      { start: new Date(Date.now() + 86_400_000).toISOString(), shows: true },
      { start: new Date(Date.now() - 3_600_000).toISOString(), shows: false },
      { start: null, shows: false },
    ];
    for (const { start, shows } of cases) {
      const { wrapper, ctx } = await openEdit(scheduled({ scheduled_start: start }));
      ctx.state.status = 'Done';
      await flushPromises();
      if (shows) expect(wrapper.find(NOTE).text()).toBe(REMOVE_NOTE);
      else expect(wrapper.find(NOTE).exists()).toBe(false);
      ctx.onCancel();
    }

    const { wrapper, ctx } = await openEdit(
      scheduled({ scheduled_start: new Date(Date.now() - 3_600_000).toISOString() }),
    );
    ctx.state.status = 'Done';
    ctx.state.duration = 90;
    await flushPromises();
    expect(wrapper.find(NOTE).exists()).toBe(false);
    ctx.onCancel();
  });

  it('issue-242-edit-scheduled AC19：打開已完成、還有事件編號的任務：只改標題不顯示；把狀態改成 To Do 顯示「…任務回到排程清單。」', async () => {
    const { wrapper, ctx } = await openEdit(scheduled({ status: 'Done' }));

    ctx.state.title = '新標題';
    await flushPromises();
    expect(wrapper.find(NOTE).exists()).toBe(false);

    ctx.state.status = 'To Do';
    await flushPromises();
    expect(wrapper.find(NOTE).text()).toContain(RELEASE_NOTE);
    ctx.onCancel();
  });

  it('issue-242-edit-scheduled AC17：沒有事件編號的任務改了時長也不顯示提示', async () => {
    const { wrapper, ctx } = await openEdit(scheduled({ calendar_event_id: null }));

    ctx.state.duration = 90;
    await flushPromises();

    expect(wrapper.find(NOTE).exists()).toBe(false);
    ctx.onCancel();
  });

  const AI_NOTE = 'AI 重新推斷的值和原本不同時';

  it('issue-260-reinfer-on-edit AC12：已排程、To Do 的任務清空時長或優先序選「交給 AI 判斷」出現 AI 提示；填回原值消失；同時改截止日期換成「任務回到排程清單。」；狀態改成 Done 時照原本的規則', async () => {
    const { wrapper, ctx } = await openEdit(scheduled());
    const noteText = () => (wrapper.find(NOTE).exists() ? wrapper.find(NOTE).text() : null);

    ctx.state.duration = '';
    await flushPromises();
    expect(noteText()).toContain(AI_NOTE);
    ctx.state.duration = 60;
    await flushPromises();
    expect(noteText()).toBeNull();

    ctx.state.priority = AI_PRIORITY;
    await flushPromises();
    expect(noteText()).toContain(AI_NOTE);
    ctx.state.priority = 'Low';
    await flushPromises();
    expect(noteText()).toBeNull();

    ctx.state.duration = '';
    ctx.modelValue.value = null;
    await flushPromises();
    expect(noteText()).toContain(RELEASE_NOTE);
    expect(noteText()).not.toContain(AI_NOTE);
    ctx.modelValue.value = fromDate(new Date('2030-01-10T04:00:00Z'), getLocalTimeZone());

    ctx.state.status = 'Done';
    await flushPromises();
    expect(noteText()).toBe(REMOVE_NOTE);
    ctx.onCancel();
  });

  it('issue-260-reinfer-on-edit AC1：優先序選單的第一個選項是「交給 AI 判斷」，新增任務時預設選它；任務本身、建立時的階段列、新增階段的三個選單都有這個選項', async () => {
    const SelectStub = defineComponent({
      name: 'USelect',
      props: {
        items: { type: Array, default: () => [] },
        modelValue: { type: String, default: '' },
      },
      setup: () => () => h('div', { 'data-testid': 'select' }),
    });
    const wrapper = mount(TaskEditModal, {
      global: { stubs: { ...uiStubs, USelect: SelectStub } },
    });
    await flushPromises();
    const ctx = useTaskForm();
    ctx.resetForm();
    ctx.addSubtaskRow();
    await flushPromises();
    const createSelects = wrapper.findAllComponents(SelectStub);
    expect(createSelects.length).toBeGreaterThan(0);

    ctx.startEditTask({ ...fullTask(), is_parent: true, priority: null });
    ctx.startAddSubtask();
    await flushPromises();
    const draftSelects = wrapper.findAllComponents(SelectStub);

    for (const select of [...createSelects, ...draftSelects]) {
      expect((select.props('items') as unknown[])[0]).toEqual({
        label: '交給 AI 判斷',
        value: AI_PRIORITY,
      });
    }
    expect(createSelects[0]!.props('modelValue')).toBe(AI_PRIORITY);
    expect(draftSelects.length).toBeGreaterThan(0);
    ctx.onCancel();
  });

  it('issue-178 AC8：視窗掛載後讀取 all_tasks，今日卡片按手動任務的「修改」，視窗打開並帶入那筆任務的資料', async () => {
    // 固定「現在」，今日卡片才一定列出今天 14:00 的任務；只假造 Date，不影響 promise
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(new Date('2026-11-21T10:00:00+08:00'));
    const slot = {
      scheduled_start: '2026-11-21T14:00:00+08:00',
      scheduled_end: '2026-11-21T15:00:00+08:00',
    };
    mockFetchByUrl({
      '/manual-tasks/me': [{ ...fullTask('ev-1'), title: '今天要做的任務' }],
      '/schedule/tasks': [
        {
          id: 'manual:t0',
          source: 'manual',
          title: '今天要做的任務',
          status: 'To Do',
          priority: 'Low',
          calendar_event_id: 'ev-1',
          due_date: null,
          url: null,
          ...slot,
        },
      ],
    });
    // 只掛載視窗與今日卡片，不掛載任務列表：視窗負責讀 all_tasks
    const Page = defineComponent({
      setup: () => () => h('div', [h(TaskEditModal), h(TodayTasks)]),
    });
    const wrapper = mount(Page, { global: { stubs: uiStubs } });
    await flushPromises();

    await wrapper.find('[data-testid="today-edit"]').trigger('click');
    await flushPromises();

    const { state, showEditModal } = useTaskForm();
    expect(showEditModal.value).toBe(true);
    expect(state.title).toBe('今天要做的任務');
    showEditModal.value = false;
  });

  // ---------- issue-256-stage-order AC20：插入階段的提示 ----------

  const RELEASE_NOTICE = '後面已排程的階段會改回未排程';
  const stageOf = (n: number, extra: Record<string, unknown> = {}) => ({
    ...fullTask(),
    id: `s${n}`,
    title: `階段${n}`,
    parent_id: 'p1',
    stage: n,
    ...extra,
  });

  async function openInsertForm(stages: Record<string, unknown>[], position: number) {
    const wrapper = mount(TaskEditModal, { global: { stubs: uiStubs } });
    await flushPromises();
    const ctx = useTaskForm();
    const parent = { ...fullTask(), id: 'p1', title: '主任務', is_parent: true, priority: null };
    ctx.all_tasks.value = [parent, ...stages] as never;
    ctx.startEditTask(parent as never);
    ctx.startAddSubtask(position);
    await flushPromises();
    return { wrapper, ctx };
  }

  it('issue-256-stage-order AC20：選的位置後面有已排程、未完成的階段 → 表單上方顯示提示', async () => {
    const stages = [stageOf(1), stageOf(2, { calendar_event_id: 'ev-2' })];
    for (const position of [1, 2]) {
      const { wrapper, ctx } = await openInsertForm(stages, position);
      expect(wrapper.text()).toContain(RELEASE_NOTICE);
      ctx.cancelAddSubtask();
      ctx.showEditModal.value = false;
    }
  });

  it('issue-256-stage-order AC20：選最後的位置，或後面的階段都是未排程、已完成 → 不顯示提示', async () => {
    const lastPosition = await openInsertForm(
      [stageOf(1), stageOf(2, { calendar_event_id: 'ev-2' })],
      3,
    );
    expect(lastPosition.wrapper.text()).not.toContain(RELEASE_NOTICE);
    lastPosition.ctx.cancelAddSubtask();
    lastPosition.ctx.showEditModal.value = false;

    const onlyDoneOrUnscheduled = await openInsertForm(
      [stageOf(1, { status: 'Done', calendar_event_id: 'ev-1' }), stageOf(2)],
      1,
    );
    expect(onlyDoneOrUnscheduled.wrapper.text()).not.toContain(RELEASE_NOTICE);
    onlyDoneOrUnscheduled.ctx.cancelAddSubtask();
    onlyDoneOrUnscheduled.ctx.showEditModal.value = false;
  });
});
