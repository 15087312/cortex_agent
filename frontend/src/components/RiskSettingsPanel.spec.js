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
        round_policy: 'adaptive',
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
        board_tokens: 50000,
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
        max_total_tokens: 1000000,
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
    expect(w.find('[data-test="risk-min-rounds-input"]').exists()).toBe(true)
    expect(w.find('[data-test="risk-max-rounds-input"]').exists()).toBe(true)
    expect(w.text()).not.toContain('轮次策略')
    expect(w.text()).not.toContain('停滞判定轮次')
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
    expect(sentSettings.min_rounds).toBe(2)
    expect(sentSettings.round_policy).toBe('adaptive')
    expect(w.find('[data-test="risk-config-version"]').text()).toBe('v4')

    // 最小轮次等于最大轮次时自动按固定轮次保存
    await w.find('[data-test="risk-min-rounds-input"]').setValue(4)
    await w.find('[data-test="risk-save-btn"]').trigger('click')
    await flushPromises()
    expect(mockUpdateRiskConfig.mock.calls[1][0].round_policy).toBe('fixed')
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

  it('保留策略支持结束即清/自定义/永久保存三模式、输入上下限与后端契约对齐并支持恢复默认', async () => {
    const w = mountPanel()
    await flushPromises()

    // 默认值 7 天应处于自定义模式并显示输入框
    expect(w.find('[data-test="risk-retention-seg"]').exists()).toBe(true)
    expect(w.find('[data-test="risk-retention-custom"]').classes()).toContain('on')
    expect(w.find('[data-test="risk-retention-custom-input"]').exists()).toBe(true)

    // 切换结束即清 -> 隐藏输入框并提交 0
    await w.find('[data-test="risk-retention-immediate"]').trigger('click')
    expect(w.find('[data-test="risk-retention-custom-input"]').exists()).toBe(false)
    await w.find('[data-test="risk-save-btn"]').trigger('click')
    await flushPromises()
    expect(mockUpdateRiskConfig.mock.calls[0][0].private_retention_days).toBe(0)

    // 切换永久保存 -> 隐藏输入框并提交 -1
    await w.find('[data-test="risk-retention-permanent"]').trigger('click')
    expect(w.find('[data-test="risk-retention-custom-input"]').exists()).toBe(false)
    await w.find('[data-test="risk-save-btn"]').trigger('click')
    await flushPromises()
    expect(mockUpdateRiskConfig.mock.calls[1][0].private_retention_days).toBe(-1)

    // 切回自定义并输入 45 天 -> 提交 45
    await w.find('[data-test="risk-retention-custom"]').trigger('click')
    await w.find('[data-test="risk-retention-custom-input"]').setValue(45)
    await w.find('[data-test="risk-save-btn"]').trigger('click')
    await flushPromises()
    expect(mockUpdateRiskConfig.mock.calls[2][0].private_retention_days).toBe(45)

    // 核对 board_tokens 上限为 500000，关键上限与后端契约对齐
    expect(Number(w.find('[data-test="risk-board-tokens-input"]').attributes('max'))).toBe(500000)
    const inputs = w.findAll('input[type="number"]')
    const maxAttrs = inputs.map((el) => Number(el.attributes('max')))
    expect(maxAttrs).toContain(20)
    expect(maxAttrs).toContain(4)
    expect(maxAttrs).toContain(200)
    expect(maxAttrs).toContain(200000)
    expect(maxAttrs).toContain(20000000)
    expect(maxAttrs).toContain(3650)

    // 点击恢复默认将 board_tokens 还原为 50000、private_retention_days 还原为 7（自定义）
    await w.find('[data-test="risk-reset-btn"]').trigger('click')
    expect(Number(w.find('[data-test="risk-board-tokens-input"]').element.value)).toBe(50000)
    expect(w.find('[data-test="risk-retention-custom"]').classes()).toContain('on')
    expect(Number(w.find('[data-test="risk-retention-custom-input"]').element.value)).toBe(7)
  })

  it('遇到 422 校验失败时展示字段级 details 错误详情', async () => {
    mockUpdateRiskConfig.mockRejectedValueOnce({
      status: 422,
      body: {
        error: {
          code: 'VALIDATION_ERROR',
          message: 'Risk 配置校验失败',
          details: [{ loc: ['board_tokens'], msg: 'Input should be less than or equal to 500000' }],
        },
      },
    })
    const w = mountPanel()
    await flushPromises()

    await w.find('[data-test="risk-save-btn"]').trigger('click')
    await flushPromises()

    const errText = w.find('[data-test="risk-save-error"]').text()
    expect(errText).toContain('Risk 配置校验失败')
    expect(errText).toContain('board_tokens')
    expect(errText).toContain('Input should be less than or equal to 500000')
  })
})
