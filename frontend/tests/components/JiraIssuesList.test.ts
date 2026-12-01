import { describe, it, expect, vi } from 'vitest';
import { mount } from '@vue/test-utils';
import { defineComponent, h } from 'vue';
import JiraIssuesList from '~/components/platforms/JiraIssuesList.vue';
import StaleDataBanner from '~/components/platforms/StaleDataBanner.vue';

// UCard 預設的 stub 不渲染 slot，改用會渲染 slot 的假元件
const UCardStub = defineComponent({
  name: 'UCard',
  emits: ['click'],
  setup(_, { slots, emit }) {
    return () =>
      h('div', { class: 'u-card-stub', onClick: () => emit('click') }, [
        slots.header?.(),
        slots.default?.(),
        slots.footer?.(),
      ]);
  },
});

const uiStubs = {
  USkeleton: true,
  UBadge: true,
  UAvatar: true,
  UCard: UCardStub,
  UAlert: true,
  UIcon: true,
  NuxtLink: { template: '<a><slot /></a>' },
};

const openSpy = vi.fn();
vi.stubGlobal('open', openSpy);

const baseIssue = {
  id: '1',
  key: 'ISSUE-1',
  summary: 'a',
  status: 'Open',
  type: 'Task',
  title: 'Fix the bug',
  assignee: 'Alice',
  avatar: '',
  iconUrl: '',
  updated_at: '2025-07-01T00:00:00Z',
};

describe('JiraIssuesList.vue', () => {
  it('loading 時顯示 Skeleton，不顯示任何清單內容', () => {
    const wrapper = mount(JiraIssuesList, {
      props: { issues: [], loading: true },
      global: { stubs: uiStubs },
    });

    expect(wrapper.find('u-skeleton-stub').exists()).toBe(true);
    expect(wrapper.text()).not.toContain('尚無資料');
  });

  it('notLinked 為 true 時顯示尚未綁定提示，不顯示 Skeleton 或清單', () => {
    const wrapper = mount(JiraIssuesList, {
      props: { issues: [], loading: false, notLinked: true },
      global: { stubs: uiStubs },
    });

    expect(wrapper.text()).toContain('尚未綁定 Jira 帳號');
    expect(wrapper.find('u-skeleton-stub').exists()).toBe(false);
  });

  it('已連結但沒有 issues 時顯示尚無資料', () => {
    const wrapper = mount(JiraIssuesList, {
      props: { issues: [], loading: false, notLinked: false },
      global: { stubs: uiStubs },
    });

    expect(wrapper.text()).toContain('尚無資料');
  });

  it('有 issues 時渲染卡片，點擊會用 domain 開啟對應的 Jira 網址', async () => {
    const wrapper = mount(JiraIssuesList, {
      props: { issues: [baseIssue], loading: false, domain: 'my-team.atlassian.net' },
      global: { stubs: uiStubs },
    });

    expect(wrapper.text()).toContain('ISSUE-1');
    expect(wrapper.text()).toContain('Fix the bug');

    // index 0 是外層容器，index 1 才是這筆 issue 的卡片
    const cards = wrapper.findAll('.u-card-stub');
    expect(cards.length).toBe(2);
    await cards[1].trigger('click');

    expect(openSpy).toHaveBeenCalledWith('https://my-team.atlassian.net/browse/ISSUE-1', '_blank');
  });

  it('沒有 domain 時點擊不開任何網址，不能退回寫死的網域把使用者帶到別人的 Jira', async () => {
    openSpy.mockClear();
    const wrapper = mount(JiraIssuesList, {
      props: { issues: [baseIssue], loading: false, domain: '' },
      global: { stubs: uiStubs },
    });

    await wrapper.findAll('.u-card-stub')[1].trigger('click');

    expect(openSpy).not.toHaveBeenCalled();
  });

  it('沒帶 limit 時顯示全部 issues，不顯示「查看全部」連結', () => {
    const issues = [baseIssue, { ...baseIssue, id: '2', key: 'ISSUE-2' }];
    const wrapper = mount(JiraIssuesList, {
      props: { issues, loading: false },
      global: { stubs: uiStubs },
    });

    expect(wrapper.text()).toContain('ISSUE-1');
    expect(wrapper.text()).toContain('ISSUE-2');
    expect(wrapper.text()).not.toContain('查看全部');
  });

  it('帶 limit 且 issues 超過限制時，只顯示前 limit 筆，並顯示「查看全部」連結', () => {
    const issues = [
      baseIssue,
      { ...baseIssue, id: '2', key: 'ISSUE-2' },
      { ...baseIssue, id: '3', key: 'ISSUE-3' },
    ];
    const wrapper = mount(JiraIssuesList, {
      props: { issues, loading: false, limit: 2 },
      global: { stubs: uiStubs },
    });

    expect(wrapper.text()).toContain('ISSUE-1');
    expect(wrapper.text()).toContain('ISSUE-2');
    expect(wrapper.text()).not.toContain('ISSUE-3');
    expect(wrapper.text()).toContain('查看全部（3）');
  });

  it('AC19：updated_at 是 null（平台沒給更新時間）時不顯示「更新於」', () => {
    const issues = [baseIssue, { ...baseIssue, id: '2', key: 'ISSUE-2', updated_at: null }];
    const wrapper = mount(JiraIssuesList, {
      props: { issues, loading: false },
      global: { stubs: uiStubs },
    });

    const cards = wrapper.findAll('.u-card-stub');
    expect(cards[1].text()).toContain('更新於');
    expect(cards[2].text()).not.toContain('更新於');
    expect(cards[2].text()).not.toContain('1970');
  });

  it('AC20：帳號檢查失敗而且沒有已知的結果（unavailable）→ 顯示暫時無法載入，不顯示尚未綁定', () => {
    const wrapper = mount(JiraIssuesList, {
      props: { issues: [], loading: false, unavailable: true },
      global: { stubs: uiStubs },
    });

    expect(wrapper.text()).toContain('暫時無法載入，請稍後再試');
    expect(wrapper.text()).not.toContain('尚未綁定');
  });

  it('AC9：憑證無法讀取（needsReauth）→ 顯示要重新連結，不顯示尚未綁定', () => {
    const wrapper = mount(JiraIssuesList, {
      props: { issues: [], loading: false, needsReauth: true },
      global: { stubs: uiStubs },
    });

    expect(wrapper.text()).toContain('重新連結');
    expect(wrapper.text()).not.toContain('尚未綁定');
  });

  it('AC5：授權失效提示收到 Jira 清單是否有項目的資料狀態', () => {
    const withItem = mount(JiraIssuesList, {
      props: { issues: [baseIssue], loading: false, authError: true, syncedAt: null },
      global: { stubs: uiStubs },
    });
    const empty = mount(JiraIssuesList, {
      props: { issues: [], loading: false, authError: true, syncedAt: null },
      global: { stubs: uiStubs },
    });

    expect(withItem.findComponent(StaleDataBanner).props('hasItems')).toBe(true);
    expect(empty.findComponent(StaleDataBanner).props('hasItems')).toBe(false);
  });
});
