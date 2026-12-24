import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import { createTestPinia } from '@/test/helpers.js'
import { useChatStore } from '@/stores/chat.js'
import RiskProgressCard from './RiskProgressCard.vue'

function sampleRun(overrides = {}) {
  return {
    runId: 'run_1',
    sessionId: 's1',
    state: 'discussing',
    targetRounds: 4,
    completedRounds: 1,
    currentRound: 2,
    roundPolicy: 'fixed',
    currentQuestion: '核查并发风险',
    members: [
      { id: 'sup_0', name: '代码主管', status: 'working' },
      { id: 'sup_1', name: '数据库主管', status: 'reporting' },
    ],
    recallCount: 5,
    completedTasks: 3,
    pendingTasks: 1,
    callsUsed: 8,
    maxModelCalls: 48,
    tokensUsed: 12500,
    maxTotalTokens: 320000,
    ...overrides,
  }
}

describe('RiskProgressCard', () => {
  it('展示轮次、召回数、任务数、预算消耗及参与 Agent 状态', () => {
    const w = mount(RiskProgressCard, {
      props: { run: sampleRun(), privateIsolationReady: false },
      global: { plugins: [createTestPinia()] },
    })

    expect(w.find('[data-test="risk-card-rounds"]').text()).toContain('2/4')
    expect(w.find('[data-test="risk-stat-recall"]').text()).toContain('5')
    expect(w.find('[data-test="risk-stat-tasks"]').text()).toContain('3 / 4')
    expect(w.find('[data-test="risk-stat-calls"]').text()).toContain('8 / 48')
    expect(w.find('[data-test="risk-stat-tokens"]').text()).toContain('12.5k / 320.0k')
    expect(w.find('[data-test="risk-card-members"]').text()).toContain('代码主管')
    expect(w.find('[data-test="risk-card-members"]').text()).toContain('数据库主管')
  })

  it('支持折叠与展开卡片主体', async () => {
    const w = mount(RiskProgressCard, {
      props: { run: sampleRun() },
      global: { plugins: [createTestPinia()] },
    })

    expect(w.find('[data-test="risk-card-body"]').exists()).toBe(true)
    await w.find('[data-test="risk-card-toggle"]').trigger('click')
    expect(w.find('[data-test="risk-card-body"]').exists()).toBe(false)
    await w.find('[data-test="risk-card-toggle"]').trigger('click')
    expect(w.find('[data-test="risk-card-body"]').exists()).toBe(true)
  })

  it('私聊隔离未就绪时禁用私聊观察窗按钮，点击停止发出 runId', async () => {
    const w = mount(RiskProgressCard, {
      props: { run: sampleRun(), privateIsolationReady: false },
      global: { plugins: [createTestPinia()] },
    })

    const privBtn = w.find('[data-test="risk-open-private"]')
    expect(privBtn.attributes('disabled')).toBeDefined()
    expect(w.find('[data-test="risk-private-tip"]').exists()).toBe(true)

    await w.find('[data-test="risk-card-stop"]').trigger('click')
    expect(w.emitted('stop')).toEqual([['run_1']])

    await w.find('[data-test="risk-open-board"]').trigger('click')
    expect(w.emitted('open-board')).toEqual([['run_1']])
  })

  it('运行完成后隐藏停止按钮，私聊隔离就绪时允许触发 open-private', async () => {
    const w = mount(RiskProgressCard, {
      props: { run: sampleRun({ state: 'completed' }), privateIsolationReady: true },
      global: { plugins: [createTestPinia()] },
    })

    expect(w.find('[data-test="risk-card-stop"]').exists()).toBe(false)
    await w.find('[data-test="risk-open-private"]').trigger('click')
    expect(w.emitted('open-private')).toEqual([['run_1']])
  })

  it('chatStore.applyRiskEvent 正确推进状态并按 event_id 去重', () => {
    const pinia = createTestPinia()
    const chat = useChatStore(pinia)

    expect(chat.applyRiskEvent({
      type: 'risk', event: 'run.started', event_id: 'e1', run_id: 'r1', session_id: 's1', round_no: 0,
      data: { target_rounds: 2, round_policy: 'fixed', supervisors: ['主管A', '主管B'], recall_count: 3 },
    })).toBe(true)
    // 重复事件应被忽略
    expect(chat.applyRiskEvent({
      type: 'risk', event: 'run.started', event_id: 'e1', run_id: 'r1', session_id: 's1', round_no: 0,
      data: { target_rounds: 9 },
    })).toBe(false)

    chat.applyRiskEvent({
      type: 'risk', event: 'round.opened', event_id: 'e2', run_id: 'r1', session_id: 's1', round_no: 1,
      data: { question: '第一轮问题' },
    })
    chat.applyRiskEvent({
      type: 'risk', event: 'board.posted', event_id: 'e3', run_id: 'r1', session_id: 's1', round_no: 1,
      data: { sender_name: '主管A', kind: 'report' },
    })
    chat.applyRiskEvent({
      type: 'risk', event: 'budget.updated', event_id: 'e4', run_id: 'r1', session_id: 's1', round_no: 1,
      data: { calls_used: 4, max_model_calls: 20, tokens_used: 2000, max_total_tokens: 100000 },
    })
    chat.applyRiskEvent({
      type: 'risk', event: 'run.finished', event_id: 'e5', run_id: 'r1', session_id: 's1', round_no: 2,
      data: { state: 'completed', stop_reason: 'fixed_completed', completed_rounds: 2, final_message_id: 'msg_99' },
    })

    expect(chat.riskRuns).toHaveLength(1)
    const r = chat.riskRuns[0]
    expect(r.targetRounds).toBe(2)
    expect(r.recallCount).toBe(3)
    expect(r.completedTasks).toBe(1)
    expect(r.callsUsed).toBe(4)
    expect(r.state).toBe('completed')
    expect(r.finalMessageId).toBe('msg_99')
  })
})
