import { describe, it, expect, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createTestPinia, routeFetch } from '@/test/helpers.js'
import ContextPanel from './ContextPanel.vue'

const previewData = {
  session_id: 's1',
  mode: 'ratio',
  ratio: 0.8,
  window: 10000,
  system_source: 'captured',
  estimated_tokens: 4200,
  tools_tokens: 300,
  history_total: 12,
  history_included: 6,
  history_dropped: 6,
  summary_used: true,
  tool_names: ['read_file'],
  messages: [
    { role: 'system', name: '', content: 'SYSTEM PROMPT', tokens: 2000, source: 'system' },
    { role: 'system', name: '', content: '更早摘要', tokens: 300, source: 'summary' },
    { role: 'user', name: '', content: '旧问题', tokens: 100, source: 'history' },
    { role: 'user', name: '', content: '下一轮占位', tokens: 50, source: 'next_input' },
  ],
}

function mountPanel(props = {}) {
  return mount(ContextPanel, {
    props: { sessionId: 's1', open: true, ...props },
    global: { plugins: [createTestPinia()] },
  })
}

describe('ContextPanel 上下文预览', () => {
  it('加载并展示容量、来源与消息列表', async () => {
    routeFetch([{ match: '/context-preview', data: { success: true, data: previewData } }])
    const w = mountPanel({ contextTokens: 4200, contextWindowSize: 10000 })
    await flushPromises()

    expect(w.find('.ctx-title').text()).toContain('上下文预览')
    expect(w.find('.ctx-cap-row b').text()).toBe('42%')
    expect(w.text()).toContain('注入历史 6 / 共 12 条')
    expect(w.text()).toContain('system 提示词取自上一轮真实请求')
    expect(w.findAll('.ctx-msg').length).toBe(4)
    expect(w.findAll('.ctx-source-tag')[1].text()).toBe('历史摘要')
    expect(w.find('.ctx-msg-body').exists()).toBe(false)

    await w.findAll('.ctx-msg-head')[0].trigger('click')
    expect(w.find('.ctx-msg-body').text()).toBe('SYSTEM PROMPT')
  })

  it('容量达到 90% 标红，并用实时占用优先于预览估算', async () => {
    routeFetch([{ match: '/context-preview', data: { success: true, data: previewData } }])
    const w = mountPanel({ contextTokens: 9500, contextWindowSize: 10000 })
    await flushPromises()

    expect(w.find('.ctx-cap-row b').classes()).toContain('danger')
    expect(w.find('.ctx-fill').classes()).toContain('danger')
    expect(w.text()).toContain('9,500')
  })

  it('刷新按钮重新拉取预览', async () => {
    routeFetch([{ match: '/context-preview', data: { success: true, data: previewData } }])
    const fetchSpy = vi.spyOn(globalThis, 'fetch')
    const w = mountPanel()
    await flushPromises()
    const before = fetchSpy.mock.calls.length
    await w.find('.ctx-head-actions button').trigger('click')
    await flushPromises()
    expect(fetchSpy.mock.calls.length).toBe(before + 1)
  })

  it('有用量但不足 0.5% 时显示 <1% 而不是 0%', async () => {
    routeFetch([{ match: '/context-preview', data: { success: true, data: previewData } }])
    const w = mountPanel({ contextTokens: 771, contextWindowSize: 1048576 })
    await flushPromises()
    expect(w.find('.ctx-cap-row b').text()).toBe('<1%')
    expect(w.find('.ctx-fill').attributes('style')).toContain('width: 1%')
  })

  it('接口失败时展示错误而不崩溃', async () => {
    routeFetch([{ match: '/context-preview', data: { success: false, error: { message: 'boom' } } }])
    const w = mountPanel()
    await flushPromises()
    expect(w.find('.ctx-error').exists()).toBe(true)
    expect(w.find('.ctx-error').text()).toContain('boom')
  })

  it('无 sessionId 时不发请求', async () => {
    routeFetch([])
    const fetchSpy = vi.spyOn(globalThis, 'fetch')
    mountPanel({ sessionId: '' })
    await flushPromises()
    expect(fetchSpy.mock.calls.length).toBe(0)
  })

  it('后端预览窗口与传入旧窗口不一致时发出 sync-window 事件同步最新配置', async () => {
    routeFetch([{ match: '/context-preview', data: { success: true, data: { ...previewData, window: 1048576 } } }])
    const w = mountPanel({ contextTokens: 1000, contextWindowSize: 128000 })
    await flushPromises()
    expect(w.emitted('sync-window')).toEqual([[1048576]])
  })

  it('contextWindowSize prop 变更时自动重新拉取预览', async () => {
    routeFetch([{ match: '/context-preview', data: { success: true, data: previewData } }])
    const fetchSpy = vi.spyOn(globalThis, 'fetch')
    const w = mountPanel({ contextTokens: 1000, contextWindowSize: 128000 })
    await flushPromises()
    const before = fetchSpy.mock.calls.length
    await w.setProps({ contextWindowSize: 1048576 })
    await flushPromises()
    expect(fetchSpy.mock.calls.length).toBe(before + 1)
  })

  it('有 last_request 时默认展示最近实际发送给 API 的消息，并可切换到下一轮预估', async () => {
    const withActual = {
      ...previewData,
      last_request: {
        captured_at: 1700000000,
        capture_mode: 'agent',
        turn: 1,
        estimated_tokens: 4500,
        tools_tokens: 900,
        total_tokens: 5400,
        tool_names: ['read_file', 'write_file'],
        messages: [
          { role: 'system', name: '', content: 'REAL API SYSTEM', tokens: 2000, source: 'system' },
          { role: 'tool', name: '', content: 'tool result body', tokens: 200, source: 'tool_result' },
        ],
      },
    }
    routeFetch([{ match: '/context-preview', data: { success: true, data: withActual } }])
    const w = mountPanel({ contextTokens: 5400, contextWindowSize: 10000 })
    await flushPromises()

    expect(w.findAll('.ctx-tab').length).toBe(2)
    expect(w.findAll('.ctx-msg').length).toBe(2)
    expect(w.findAll('.ctx-source-tag')[1].text()).toBe('工具结果')

    await w.findAll('.ctx-tab')[1].trigger('click')
    expect(w.findAll('.ctx-msg').length).toBe(4)
    expect(w.findAll('.ctx-source-tag')[3].text()).toBe('下一轮输入')
  })
})
