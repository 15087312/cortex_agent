import { describe, it, expect, vi, beforeEach } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { mount } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import zh from '@/i18n/locales/zh.js'
import en from '@/i18n/locales/en.js'
import { useChatStore } from './chat.js'
import { useSessionStore } from './session.js'
import RiskProgressCard from '@/components/RiskProgressCard.vue'

const riskRunsMock = vi.fn()
const riskConfigMock = vi.fn()

vi.mock('@/api.js', () => ({
  endpoints: {
    riskRuns: (...args) => riskRunsMock(...args),
    riskConfig: (...args) => riskConfigMock(...args),
    sessionMessages: vi.fn().mockResolvedValue({ data: [] }),
    sessionDialog: vi.fn().mockResolvedValue({ data: { dialog: [] } }),
    sessionEvents: vi.fn().mockResolvedValue({ data: { events: [] } }),
    sessionProjections: vi.fn().mockResolvedValue({ data: { projections: [] } }),
  },
}))

vi.mock('@/ws/store.js', () => ({
  useWsStore: () => ({
    reset: vi.fn(),
    wsClient: {
      connect: vi.fn().mockResolvedValue(undefined),
      disconnectAll: vi.fn(),
      isConnected: () => false,
      send: vi.fn(),
      on: vi.fn(),
      off: vi.fn(),
    },
  }),
}))

const i18n = createI18n({
  legacy: false,
  locale: 'zh',
  messages: { zh, en },
})

describe('Risk history replay & recovery (P4.5)', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    riskRunsMock.mockReset()
    riskConfigMock.mockReset()
    riskConfigMock.mockResolvedValue({
      success: true,
      data: { capabilities: { private_isolation_ready: false } },
    })
  })

  it('restores historical runs and refreshes private_isolation_ready from config', async () => {
    const session = useSessionStore()
    session.sessionId = 's1'
    const chat = useChatStore()

    riskConfigMock.mockResolvedValueOnce({
      success: true,
      data: { capabilities: { private_isolation_ready: true } },
    })
    riskRunsMock.mockResolvedValueOnce({
      success: true,
      data: {
        items: [
          {
            run_id: 'r_done',
            session_id: 's1',
            state: 'interrupted',
            target_rounds: 4,
            completed_rounds: 2,
            round_policy: 'fixed',
            stop_reason: 'process_restarted',
            final_message_id: 'm_fin',
            usage: { calls_used: 9, max_model_calls: 48, tokens_used: 4200, max_total_tokens: 120000 },
            recall_stats: { total_injected: 5 },
          },
        ],
      },
    })

    await chat.loadRiskRuns('s1')

    expect(chat.riskPrivateIsolationReady).toBe(true)
    expect(chat.riskRuns).toHaveLength(1)
    expect(chat.riskRuns[0]).toMatchObject({
      runId: 'r_done',
      state: 'interrupted',
      stopReason: 'process_restarted',
      completedRounds: 2,
      targetRounds: 4,
      callsUsed: 9,
      maxModelCalls: 48,
      recallCount: 5,
      fromHistory: true,
    })
  })

  it('fails closed on riskConfig error and preserves live active run state', async () => {
    const session = useSessionStore()
    session.sessionId = 's1'
    const chat = useChatStore()

    chat.applyRiskEvent({
      event: 'run.started',
      event_id: 'ev1',
      session_id: 's1',
      run_id: 'r_live',
      data: { target_rounds: 3, round_policy: 'fixed', supervisors: ['代码主管'] },
    })
    chat.applyRiskEvent({
      event: 'budget.updated',
      event_id: 'ev2',
      session_id: 's1',
      run_id: 'r_live',
      data: { calls_used: 7, max_model_calls: 48 },
    })

    riskConfigMock.mockRejectedValueOnce(new Error('network'))
    riskRunsMock.mockResolvedValueOnce({
      success: true,
      data: {
        items: [
          {
            run_id: 'r_live',
            session_id: 's1',
            state: 'discussing',
            target_rounds: 3,
            completed_rounds: 0,
            usage: { calls_used: 1, max_model_calls: 48 },
          },
        ],
      },
    })

    await chat.loadRiskRuns('s1')

    expect(chat.riskPrivateIsolationReady).toBe(false)
    expect(chat.riskRuns[0].callsUsed).toBe(7)
    expect(chat.riskRuns[0].members).toHaveLength(1)
  })

  it('maps real backend budget/recall fields, deduplicates per-pair private exchanges, and updates finished runs on reconnect', async () => {
    const session = useSessionStore()
    session.sessionId = 's1'
    const chat = useChatStore()

    chat.applyRiskEvent({
      event: 'run.started',
      event_id: 'ev_start',
      session_id: 's1',
      run_id: 'r_real',
      data: { target_rounds: 4, round_policy: 'fixed', supervisors: ['主管A', '主管B'] },
    })
    // 同一线程两次推送：按成员对累计最大计数，不重复相加
    chat.applyRiskEvent({
      event: 'private.exchanged',
      event_id: 'ev_dm1',
      session_id: 's1',
      run_id: 'r_real',
      data: { thread_id: 'th_ab', exchanges_completed: 2 },
    })
    chat.applyRiskEvent({
      event: 'private.exchanged',
      event_id: 'ev_dm2',
      session_id: 's1',
      run_id: 'r_real',
      data: { thread_id: 'th_ab', exchanges_completed: 3 },
    })
    chat.applyRiskEvent({
      event: 'private.exchanged',
      event_id: 'ev_dm3',
      session_id: 's1',
      run_id: 'r_real',
      data: { thread_id: 'th_ac', exchanges_completed: 1 },
    })
    expect(chat.riskRuns[0].privateExchanges).toBe(4)

    // 断线期间后端已完成，重连后必须用后端真实字段覆盖内存中活跃态
    riskRunsMock.mockResolvedValueOnce({
      success: true,
      data: {
        items: [
          {
            run_id: 'r_real',
            session_id: 's1',
            state: 'completed',
            target_rounds: 4,
            completed_rounds: 4,
            round_policy: 'fixed',
            stop_reason: 'fixed_completed',
            final_message_id: 'm_final_real',
            usage: {
              used_calls: 9,
              max_model_calls: 48,
              used_tokens: 4200,
              max_total_tokens: 320000,
            },
            recall_stats: {
              totals: { items_returned: 5, private_filtered: 2 },
            },
          },
        ],
      },
    })

    await chat.loadRiskRuns('s1')
    expect(chat.riskRuns[0]).toMatchObject({
      runId: 'r_real',
      state: 'completed',
      callsUsed: 9,
      maxModelCalls: 48,
      tokensUsed: 4200,
      maxTotalTokens: 320000,
      recallCount: 5,
      finalMessageId: 'm_final_real',
    })
  })

  it('waits for server confirmation before marking stopRiskRun as cancelled', () => {
    const session = useSessionStore()
    session.sessionId = 's1'
    const chat = useChatStore()
    chat.applyRiskEvent({
      event: 'run.started',
      event_id: 'ev_s',
      session_id: 's1',
      run_id: 'r_stop',
      data: { target_rounds: 2, round_policy: 'fixed', supervisors: ['主管A'] },
    })
    chat.stopRiskRun('r_stop')
    expect(chat.riskRuns[0].state).toBe('discussing')
    expect(chat.riskRuns[0].stopping).toBe(true)

    chat.applyRiskEvent({
      event: 'run.finished',
      event_id: 'ev_f',
      session_id: 's1',
      run_id: 'r_stop',
      data: { state: 'cancelled', stop_reason: 'user_cancelled', completed_rounds: 0 },
    })
    expect(chat.riskRuns[0].state).toBe('cancelled')
    expect(chat.riskRuns[0].stopReason).toBe('user_cancelled')
  })

  it('renders stopReason and recovery notice for interrupted historical card collapsed by default', async () => {
    const wrapper = mount(RiskProgressCard, {
      props: {
        run: {
          runId: 'r_int',
          state: 'interrupted',
          stopReason: 'process_restarted',
          completedRounds: 2,
          targetRounds: 4,
          fromHistory: true,
        },
        privateIsolationReady: false,
      },
      global: {
        plugins: [i18n],
        stubs: { Icon: { template: '<span class="icon-stub" />' } },
      },
    })

    expect(wrapper.find('[data-test="risk-card-body"]').exists()).toBe(false)
    await wrapper.find('[data-test="risk-card-toggle"]').trigger('click')
    expect(wrapper.find('[data-test="risk-card-body"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="risk-card-recovery"]').exists()).toBe(true)
    expect(wrapper.text()).toContain(zh.riskCard.stopReason.process_restarted)
  })
})
