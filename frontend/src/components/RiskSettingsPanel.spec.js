import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createTestPinia } from '@/test/helpers.js'
import RiskSettingsPanel from './RiskSettingsPanel.vue'

const mockRiskConfig = vi.fn()
const mockUpdateRiskConfig = vi.fn()

vi.mock('@/api.js', () => ({
  endpoints: {
    riskConfig: (...args) => mockRiskConfig(...args),
    updateRiskConfig: (...args) => mockUpdateRiskConfig(...args),
  },
}))

function basePayload(overrides = {}) {
  return {
    success: true,
    data: {
      version: 3,
      settings: {
        round_policy: 'fixed',
        rounds: 4,
        min_rounds: 2,
        stagnation_rounds: 2,
        supervisor_ids: [],
        max_supervisors: 2,
        max_parallel: 2,
        max_experts: 3,
        recall_candidates: 30,
        recall_items: 12,
        memory_tokens: 6000,
        recall_threshold: 0.1,
        deep_recall: 'auto',
        recall_timeout_s: 8,
        board_tokens: 5000,
        max_posts_per_round: 24,
        private_enabled: true,
        wake_supervisor_on_dm: true,
        max_pairs: 6,
        private_exchanges_per_pair: 4,
        private_retention_days: 7,
        supervisor_autonomy: true,
        allow_autonomous_expert_delegation: true,
        allow_unassigned_readonly_self_check: false,
        max_autonomous_tasks_per_supervisor: 3,
        max_autonomy_depth: 2,
        round_timeout_s: 180,
        run_timeout_s: 900,
        max_model_calls: 48,
        max_total_tokens: 320000,
        retry_limit: 1,
      },
      capabilities: {
        risk_enabled: true,
        private_isolation_ready: false,
        deep_recall_isolated: false,
      },
      ...overrides,
    },
  }
}

function mountPanel() {
  const pinia = createTestPinia()
  return mount(RiskSettingsPanel, {
    global: { plugins: [pinia] },
  })
}

describe('RiskSettingsPanel', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mockRiskConfig.mockResolvedValue(basePayload())
    mockUpdateRiskConfig.mockResolvedValue(basePayload({ version: 4 }))
  })

  it('加载配置后渲染五组设置、版本号与私聊隔离未就绪提示', async () => {
    const w = mountPanel()
    await flushPromises()

    expect(mockRiskConfig).toHaveBeenCalledTimes(1)
    expect(w.find('[data-test="risk-config-version"]').text()).toBe('v3')
    expect(w.find('[data-test="risk-private-isolation-badge"]').exists()).toBe(true)

    expect(w.find('[data-test="risk-group-discussion"]').exists()).toBe(true)
    expect(w.find('[data-test="risk-group-recall"]').exists()).toBe(true)
    expect(w.find('[data-test="risk-group-comms"]').exists()).toBe(true)
    expect(w.find('[data-test="risk-group-autonomy"]').exists()).toBe(true)
    expect(w.find('[data-test="risk-group-resources"]').exists()).toBe(true)
  })

  it('默认参数下实时计算预算缺口（62 > 48）并显示预算警告', async () => {
    const w = mountPanel()
    await flushPromises()

    const summary = w.find('[data-test="risk-budget-summary"]').text()
    expect(summary).toContain('13')
    expect(summary).toContain('48')
    expect(summary).toContain('62')
    expect(w.find('[data-test="risk-budget-warning"]').exists()).toBe(true)
    expect(w.find('[data-test="risk-budget-warning"]').text()).toContain('14')
  })

  it('保存时携带 expected_version 并在成功后更新版本号', async () => {
    const w = mountPanel()
    await flushPromises()

    await w.find('[data-test="risk-save-btn"]').trigger('click')
    await flushPromises()

    expect(mockUpdateRiskConfig).toHaveBeenCalledTimes(1)
    const [sentSettings, expectedVersion] = mockUpdateRiskConfig.mock.calls[0]
    expect(expectedVersion).toBe(3)
    expect(sentSettings.rounds).toBe(4)
    expect(w.find('[data-test="risk-config-version"]').text()).toBe('v4')
  })

  it('遇到 409 版本冲突时显示冲突提示并支持重新加载最新版本', async () => {
    mockUpdateRiskConfig.mockRejectedValueOnce({ status: 409, body: { error: { code: 'VERSION_CONFLICT' } } })
    const w = mountPanel()
    await flushPromises()

    await w.find('[data-test="risk-save-btn"]').trigger('click')
    await flushPromises()

    expect(w.find('[data-test="risk-conflict-banner"]').exists()).toBe(true)
    mockRiskConfig.mockResolvedValueOnce(basePayload({ version: 5 }))
    await w.find('[data-test="risk-reload-btn"]').trigger('click')
    await flushPromises()

    expect(w.find('[data-test="risk-conflict-banner"]').exists()).toBe(false)
    expect(w.find('[data-test="risk-config-version"]').text()).toBe('v5')
  })

  it('保留天数采用 0/1/7/30 分段选择、输入上下限与后端契约对齐并支持恢复默认', async () => {
    const w = mountPanel()
    await flushPromises()

    // 支持选择 0 天（运行结束即清理）并持久化提交
    expect(w.find('[data-test="risk-retention-seg"]').exists()).toBe(true)
    await w.find('[data-test="risk-retention-0"]').trigger('click')
    await w.find('[data-test="risk-save-btn"]').trigger('click')
    await flushPromises()
    expect(mockUpdateRiskConfig.mock.calls[0][0].private_retention_days).toBe(0)

    // 核对关键数值上限与后端 RiskSettingsModel 严格一致（rounds<=20, max_supervisors<=4, max_model_calls<=200）
    const inputs = w.findAll('input[type="number"]')
    const maxAttrs = inputs.map((el) => Number(el.attributes('max')))
    expect(maxAttrs).toContain(20)
    expect(maxAttrs).toContain(4)
    expect(maxAttrs).toContain(200)
    expect(maxAttrs).not.toContain(500)

    // 点击恢复默认将 private_retention_days 还原为 7
    await w.find('[data-test="risk-reset-btn"]').trigger('click')
    expect(w.find('[data-test="risk-retention-7"]').classes()).toContain('on')
  })
})
