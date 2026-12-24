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
