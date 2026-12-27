import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const authoredPlugins = vi.fn()
const authoredPlugin = vi.fn()
const loadedPlugins = vi.fn()
const tools = vi.fn()
const submitAuthoredPlugin = vi.fn()
const deleteAuthoredPlugin = vi.fn()
const setToolEnabled = vi.fn()
const toastShow = vi.fn()
const confirmMock = vi.fn()

vi.mock('@/api.js', () => ({
  endpoints: {
    authoredPlugins: (...a) => authoredPlugins(...a),
    authoredPlugin: (...a) => authoredPlugin(...a),
    loadedPlugins: (...a) => loadedPlugins(...a),
    tools: (...a) => tools(...a),
    submitAuthoredPlugin: (...a) => submitAuthoredPlugin(...a),
    deleteAuthoredPlugin: (...a) => deleteAuthoredPlugin(...a),
    setToolEnabled: (...a) => setToolEnabled(...a),
  },
  formatApiError: (err, fallback = '') => {
    if (!err) return fallback
    if (typeof err === 'string') return err
    return err?.body?.error?.message || err?.body?.message || err?.message || (err?.status ? `HTTP ${err.status}` : fallback)
  },
  createController: () => {
    const controller = new AbortController()
    return { signal: controller.signal, abort: (r) => controller.abort(r) }
  },
}))

vi.mock('@/stores/toast.js', () => ({
  useToastStore: () => ({ show: toastShow }),
}))

vi.mock('@/composables/useDialog.js', () => ({
  useConfirm: () => confirmMock,
}))

vi.mock('@/utils/markdown.js', () => ({
  copyCodeBlock: vi.fn(async () => {}),
}))

import Plugins from './Plugins.vue'

function samplePlugins() {
  return {
    success: true,
    data: {
      plugins: [
        {
          name: 'audit_query',
          source: 'def apply(ctx):\n    ctx.provide_port("audit.redactor", lambda: str)\n',
          status: 'ok',
          error: '',
          created: '2026-12-25T05:58:50+00:00',
          updated: '2026-12-25T06:03:11+00:00',
          mounted: true,
          tools: ['audit_query_events'],
          capabilities: [],
          ports: ['audit.redactor'],
        },
        {
          name: 'broken_plugin',
          source: 'def apply(ctx):\n    raise RuntimeError("boom")\n',
          status: 'failed',
          error: 'RuntimeError: boom',
          created: '2026-12-25T07:00:00+00:00',
          updated: '2026-12-25T07:05:00+00:00',
          mounted: false,
          tools: [],
          capabilities: [],
          ports: [],
        },
        {
          name: 'paused_plugin',
          source: 'def apply(ctx):\n    pass\n',
          status: 'ok',
          error: '',
          created: '2026-12-25T08:00:00+00:00',
          updated: '2026-12-25T08:05:00+00:00',
          mounted: false,
          tools: [],
          capabilities: [],
          ports: [],
        },
      ],
    },
  }
}

function sampleToolIndex() {
  return {
    success: true,
    data: {
      tools: {
        audit_query_events: {
          description: 'Query audit events',
          risk_level: 'LOW',
          category: 'query',
          tags: [],
          enabled: true,
          plugin_name: 'root/audit_query#1',
          params: {},
        },
      },
      count: 1,
      by_source: { plugin: ['audit_query_events'] },
    },
  }
}

async function mountPage() {
  const w = mount(Plugins, { global: { plugins: [createPinia()] } })
  await flushPromises()
  return w
}

describe('Plugins.vue', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    confirmMock.mockResolvedValue(true)
    authoredPlugins.mockResolvedValue(samplePlugins())
    authoredPlugin.mockResolvedValue({ success: true, data: null })
    loadedPlugins.mockResolvedValue({
      success: true,
      data: { plugins: ['root/audit_query#1'], count: 1 },
    })
    tools.mockResolvedValue(sampleToolIndex())
  })

  it('完整管理模式：展示插件列表、统计、工具、横切端口与源码', async () => {
    const w = await mountPage()

    expect(w.text()).toContain('audit_query')
    expect(w.text()).toContain('broken_plugin')
    expect(w.text()).toContain('paused_plugin')
    expect(w.text()).toContain('audit.redactor')
    expect(w.text()).toContain('audit_query_events')
    expect(w.text()).toContain('root/audit_query#1')
    expect(w.findAll('.stat-value').map((n) => n.text())).toEqual(['3', '1', '2', '2'])
  })

  it('搜索与状态筛选能准确过滤插件列表', async () => {
    const w = await mountPage()

    await w.findAll('.filter-seg button')[3].trigger('click')
    expect(w.findAll('.plugin-item')).toHaveLength(1)
    expect(w.text()).toContain('broken_plugin')

    await w.findAll('.filter-seg button')[0].trigger('click')
    await w.find('.list-search input').setValue('audit.redactor')
    expect(w.findAll('.plugin-item')).toHaveLength(1)
    expect(w.find('.plugin-item-name').text()).toBe('audit_query')
  })

  it('只读降级：/plugins/authored 返回 404 时展示提示与已加载插件（非假报错）', async () => {
    authoredPlugins.mockRejectedValue({ status: 404, body: { detail: 'Not Found' } })
    const w = await mountPage()

    expect(w.text()).toContain('PLUGIN_AUTHORING_HTTP_ENABLED')
    expect(w.find('.alert-error').exists()).toBe(false)
    expect(w.find('.header-actions .btn-primary').attributes('disabled')).toBeDefined()
    expect(w.findAll('.plugin-item')).toHaveLength(1)
    expect(w.find('.plugin-item-name').text()).toBe('audit_query')
    expect(w.text()).toContain('audit_query_events')
  })

  it('404 降级且 /tools/plugins/loaded 与 /tools/ 同时失败时显式报错，不伪装为空列表', async () => {
    authoredPlugins.mockRejectedValue({ status: 404 })
    loadedPlugins.mockRejectedValue({ status: 500, body: { message: 'loaded failed' } })
    tools.mockRejectedValue({ status: 500, body: { message: 'tools failed' } })
    const w = await mountPage()

    expect(w.find('.alert-error').exists()).toBe(true)
    expect(w.text()).toContain('tools failed')
  })

  it('401/500 等真实错误不得伪装为功能未开启', async () => {
    authoredPlugins.mockRejectedValue({ status: 401, body: { error: { message: 'Unauthorized' } } })
    const w = await mountPage()

    expect(w.find('.alert-info').exists()).toBe(false)
    expect(w.find('.alert-error').exists()).toBe(true)
    expect(w.text()).toContain('Unauthorized')
  })

  it('内存临时插件（在 loaded 中但不在盘上列表）会通过详情接口补齐并标记仅内存', async () => {
    loadedPlugins.mockResolvedValue({
      success: true,
      data: { plugins: ['root/audit_query#1', 'root/ephemeral#2'], count: 2 },
    })
    authoredPlugin.mockResolvedValue({
      success: true,
      data: {
        row: null,
        mounted: true,
        tools: ['ghost_tool'],
        capabilities: ['cap.ghost'],
        ports: ['ghost.port'],
      },
    })
    const w = await mountPage()

    expect(authoredPlugin).toHaveBeenCalledWith('ephemeral', expect.anything())
    const item = w.findAll('.plugin-item').find((n) => n.text().includes('ephemeral'))
    expect(item).toBeTruthy()
    expect(item.text()).toContain('仅内存')
  })

  it('新建插件时校验名称与 trial JSON，提交后透传完整参数', async () => {
    submitAuthoredPlugin.mockResolvedValue({
      success: true,
      data: { name: 'greeter', status: 'mounted', tools: ['greet'], capabilities: [], ports: [], trial_ran: true },
    })
    const w = await mountPage()

    await w.find('.header-actions .btn-primary').trigger('click')
    await w.find('#plugin-name-input').setValue('bad name!')
    await w.find('#plugin-source-input').setValue('def apply(ctx): pass')
    await w.find('.form-actions .btn-primary').trigger('click')
    expect(submitAuthoredPlugin).not.toHaveBeenCalled()
    expect(w.find('.plugin-error-pre').text()).toContain('格式无效')

    await w.find('#plugin-name-input').setValue('greeter')
    await w.find('.form-options input[type="checkbox"]').setValue(true)
    expect(w.find('.trial-box textarea').attributes('placeholder')).toContain('{"name": "world"}')
    await w.find('.trial-box input').setValue('greet')
    await w.find('.trial-box textarea').setValue('[1, 2, 3]')
    await w.find('.form-actions .btn-primary').trigger('click')
    expect(submitAuthoredPlugin).not.toHaveBeenCalled()
    expect(w.find('.plugin-error-pre').text()).toContain('JSON 对象')

    await w.find('.trial-box textarea').setValue('{"name": "world"}')
    await w.find('.form-actions .btn-primary').trigger('click')
    await flushPromises()

    expect(submitAuthoredPlugin).toHaveBeenCalledWith({
      name: 'greeter',
      source: 'def apply(ctx): pass',
      replace: false,
      trial: { tool: 'greet', args: { name: 'world' } },
    })
    expect(toastShow).toHaveBeenCalledWith(expect.stringContaining('试运行'), 'success')
  })

  it('后端挂载失败（422/400）时保留表单并原样展示完整 traceback', async () => {
    const tb = 'PluginSourceError: syntax error\nTraceback (most recent call last):\n  File "<plugin:broken>", line 3'
    submitAuthoredPlugin.mockRejectedValue({
      status: 422,
      body: { error: { code: 'VALIDATION_ERROR', message: tb } },
    })
    const w = await mountPage()

    await w.find('.header-actions .btn-primary').trigger('click')
    await w.find('#plugin-name-input').setValue('broken')
    await w.find('#plugin-source-input').setValue('def (')
    await w.find('.form-actions .btn-primary').trigger('click')
    await flushPromises()

    expect(w.find('#plugin-source-input').exists()).toBe(true)
    expect(w.find('.plugin-error-pre').text()).toBe(tb)
  })

  it('卸载保留源码传 forget=false，删除传 forget=true 且受确认保护', async () => {
    deleteAuthoredPlugin.mockResolvedValue({ success: true, data: { unmounted: true, removed_from_store: false } })
    const w = await mountPage()

    const unmountBtn = w.findAll('.detail-actions .btn').find((b) => b.text().includes('卸载'))
    await unmountBtn.trigger('click')
    await flushPromises()
    expect(deleteAuthoredPlugin).toHaveBeenCalledWith('audit_query', false)

    confirmMock.mockResolvedValueOnce(false)
    const delBtn = w.find('.detail-actions .btn-danger')
    await delBtn.trigger('click')
    await flushPromises()
    expect(deleteAuthoredPlugin).toHaveBeenCalledTimes(1)

    confirmMock.mockResolvedValueOnce(true)
    await delBtn.trigger('click')
    await flushPromises()
    expect(deleteAuthoredPlugin).toHaveBeenCalledWith('audit_query', true)
  })

  it('重新挂载失败（冲突）时显示错误并提供 replace 接管入口', async () => {
    submitAuthoredPlugin.mockRejectedValue({
      status: 400,
      body: { error: { code: 'BAD_REQUEST', message: '由 audit_query 应答' } },
    })
    const w = await mountPage()

    const paused = w.findAll('.plugin-item').find((n) => n.text().includes('paused_plugin'))
    await paused.trigger('click')
    const remountBtn = w.find('.detail-actions .btn-primary')
    await remountBtn.trigger('click')
    await flushPromises()

    expect(w.find('.plugin-error-pre').text()).toContain('由 audit_query 应答')
    const replaceBtn = w.findAll('.error-box-header button').find((b) => b.text().includes('接管'))
    await replaceBtn.trigger('click')
    expect(w.find('#plugin-name-input').element.value).toBe('paused_plugin')
    expect(w.findAll('.form-options input[type="checkbox"]')[1].element.checked).toBe(true)
  })

  it('切换单个插件工具开关：后端返回 success=false 时回滚复选框状态', async () => {
    setToolEnabled.mockResolvedValueOnce({
      success: false,
      error: { code: 'TOOL_STATE_ERROR', message: '安全工具不可禁用' },
    })
    const w = await mountPage()

    const checkbox = w.find('.tool-row input[type="checkbox"]')
    expect(checkbox.element.checked).toBe(true)
    await checkbox.trigger('change')
    await flushPromises()

    expect(setToolEnabled).toHaveBeenCalledWith('audit_query_events', false)
    expect(checkbox.element.checked).toBe(true)
    expect(toastShow).toHaveBeenCalledWith('安全工具不可禁用', 'error')
  })

  it('临时内存插件 race 404 时静默忽略，不产生幽灵条目', async () => {
    loadedPlugins.mockResolvedValue({
      success: true,
      data: { plugins: ['root/audit_query#1', 'root/vanished#9'], count: 2 },
    })
    authoredPlugin.mockRejectedValue({ status: 404 })
    const w = await mountPage()

    expect(w.text()).not.toContain('vanished')
  })
})
