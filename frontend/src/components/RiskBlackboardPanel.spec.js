import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import zh from '@/i18n/locales/zh.js'
import en from '@/i18n/locales/en.js'
import RiskBlackboardPanel from './RiskBlackboardPanel.vue'

const riskRunsMock = vi.fn()
const riskBoardMock = vi.fn()

vi.mock('@/api.js', () => ({
  endpoints: {
    riskRuns: (...args) => riskRunsMock(...args),
    riskBoard: (...args) => riskBoardMock(...args),
  },
}))

const i18n = createI18n({
  legacy: false,
  locale: 'zh',
  messages: { zh, en },
})

const sampleRuns = [
  { run_id: 'run_latest', state: 'discussing', target_rounds: 3, completed_rounds: 1 },
  { run_id: 'run_older', state: 'completed', target_rounds: 2, completed_rounds: 2 },
]

const samplePosts = [
  {
    post_id: 'p1',
    run_id: 'run_latest',
    public_seq: 1,
    round_no: 0,
    sender_id: 'user',
    sender_name: '用户',
    sender_tier: 'user',
    kind: 'goal',
    body: '请评估方案风险',
    evidence_refs: [],
    created_at: '2026-12-24T10:00:00',
  },
  {
    post_id: 'p2',
    run_id: 'run_latest',
    public_seq: 2,
    round_no: 1,
    sender_id: 'sup_code',
    sender_name: '代码主管',
    sender_tier: 'supervisor',
    kind: 'report',
    body: '发现两个边界条件风险',
    evidence_refs: ['engine.py:42'],
    created_at: '2026-12-24T10:01:00',
  },
  {
    post_id: 'p3',
    run_id: 'run_latest',
    public_seq: 3,
    round_no: 1,
    sender_id: 'orchestrator',
    sender_name: '总指挥',
    sender_tier: 'large',
    kind: 'review',
    body: '确认补充测试后进入下一轮',
    evidence_refs: [],
    created_at: '2026-12-24T10:02:00',
  },
]

function mountPanel(props = {}) {
  return mount(RiskBlackboardPanel, {
    props: {
      sessionId: 's1',
      runId: 'run_latest',
      liveRuns: [],
      refreshTick: 0,
      ...props,
    },
    global: {
      plugins: [i18n],
      stubs: {
        Icon: { template: '<span class="icon-stub" />' },
      },
    },
  })
}

describe('RiskBlackboardPanel', () => {
  beforeEach(() => {
    riskRunsMock.mockReset()
    riskBoardMock.mockReset()
    riskRunsMock.mockResolvedValue({ success: true, data: { items: sampleRuns } })
    riskBoardMock.mockResolvedValue({
      success: true,
      data: { items: samplePosts, has_more: false, next_cursor: null },
    })
  })

  it('loads posts and groups them by round with report/review distinctions', async () => {
    const wrapper = mountPanel()
    await flushPromises()

    expect(wrapper.find('[data-testid="rb-round-0"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="rb-round-1"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="rb-post-p2"]').classes()).toContain('kind-report')
    expect(wrapper.find('[data-testid="rb-post-p3"]').classes()).toContain('kind-review')
    expect(wrapper.text()).toContain('代码主管')
    expect(wrapper.text()).toContain('engine.py:42')
    expect(wrapper.text()).toContain('总指挥')
  })

  it('filters posts by sender tier', async () => {
    const wrapper = mountPanel()
    await flushPromises()

    await wrapper.find('[data-testid="rb-filter-supervisor"]').trigger('click')
    expect(wrapper.find('[data-testid="rb-post-p2"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="rb-post-p1"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="rb-post-p3"]').exists()).toBe(false)

    await wrapper.find('[data-testid="rb-filter-large"]').trigger('click')
    expect(wrapper.find('[data-testid="rb-post-p3"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="rb-post-p2"]').exists()).toBe(false)

    await wrapper.find('[data-testid="rb-filter-all"]').trigger('click')
    expect(wrapper.findAll('article.rb-post')).toHaveLength(3)
  })

  it('fetches incrementally on refreshTick and deduplicates by post_id', async () => {
    const wrapper = mountPanel()
    await flushPromises()

    riskBoardMock.mockResolvedValueOnce({
      success: true,
      data: {
        items: [
          samplePosts[2],
          {
            post_id: 'p4',
            run_id: 'run_latest',
            public_seq: 4,
            round_no: 2,
            sender_id: 'sup_code',
            sender_name: '代码主管',
            sender_tier: 'supervisor',
            kind: 'report',
            body: '第 2 轮复核完成',
            evidence_refs: [],
            created_at: '2026-12-24T10:03:00',
          },
        ],
        has_more: false,
        next_cursor: null,
      },
    })

    await wrapper.setProps({ refreshTick: 1 })
    await flushPromises()

    expect(riskBoardMock).toHaveBeenLastCalledWith('s1', 'run_latest', { afterSeq: 3, limit: 200 })
    expect(wrapper.findAll('article.rb-post')).toHaveLength(4)
    expect(wrapper.find('[data-testid="rb-round-2"]').exists()).toBe(true)
  })

  it('switches historical runs and replays their posts', async () => {
    const wrapper = mountPanel()
    await flushPromises()

    riskBoardMock.mockResolvedValueOnce({
      success: true,
      data: {
        items: [
          {
            post_id: 'old1',
            run_id: 'run_older',
            public_seq: 1,
            round_no: 0,
            sender_id: 'user',
            sender_name: '用户',
            sender_tier: 'user',
            kind: 'goal',
            body: '历史任务目标',
            evidence_refs: [],
            created_at: '2026-12-23T09:00:00',
          },
        ],
        has_more: false,
        next_cursor: null,
      },
    })

    const select = wrapper.find('[data-testid="risk-board-run-select"]')
    await select.setValue('run_older')
    await flushPromises()

    expect(wrapper.emitted('select-run')?.[0]).toEqual(['run_older'])
    expect(riskBoardMock).toHaveBeenLastCalledWith('s1', 'run_older', { afterSeq: 0, limit: 200 })
    expect(wrapper.text()).toContain('历史任务目标')
  })

  it('emits close when clicking the close button', async () => {
    const wrapper = mountPanel()
    await flushPromises()

    const buttons = wrapper.findAll('.rb-head-actions button')
    await buttons[1].trigger('click')
    expect(wrapper.emitted('close')).toHaveLength(1)
  })
})
