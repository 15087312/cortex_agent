import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia } from 'pinia'
import Skydive from './Skydive.vue'
import { endpoints } from '@/api.js'

const confirmMock = vi.fn()
vi.mock('@/composables/useDialog.js', () => ({
  useConfirm: () => confirmMock,
}))

class FakeWebSocket {
  static instances = []
  constructor(url) {
    this.url = url
    this.closed = false
    this.onopen = null
    this.onmessage = null
    this.onclose = null
    this.onerror = null
    FakeWebSocket.instances.push(this)
  }
  close() {
    if (this.closed) return
    this.closed = true
    if (this.onclose) this.onclose()
  }
  emitOpen() {
    if (this.onopen) this.onopen()
  }
  emitMessage(obj) {
    if (this.onmessage) this.onmessage({ data: JSON.stringify(obj) })
  }
}

function deferred() {
  let resolve, reject
  const promise = new Promise((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

describe('Skydive 页面', () => {
  let wrapper = null
  let origWebSocket = null
  let origFetch = null

  beforeEach(() => {
    vi.useFakeTimers()
    FakeWebSocket.instances = []
    origWebSocket = globalThis.WebSocket
    globalThis.WebSocket = FakeWebSocket
    origFetch = globalThis.fetch
    globalThis.fetch = vi.fn(async (url) => {
      if (String(url).includes('/backend-port')) {
        return { ok: true, json: async () => ({ port: 8080 }) }
      }
      return { ok: true, json: async () => ({}) }
    })
    confirmMock.mockReset().mockResolvedValue(true)
    vi.spyOn(endpoints, 'sensitiveSetupStatus').mockResolvedValue({
      data: { permissions: { accessibility: { state: 'granted' } } },
    })
  })

  afterEach(() => {
    if (wrapper) {
      wrapper.unmount()
      wrapper = null
    }
    vi.restoreAllMocks()
    vi.useRealTimers()
    globalThis.WebSocket = origWebSocket
    globalThis.fetch = origFetch
  })

  function mountPage() {
    wrapper = mount(Skydive, {
      global: {
        plugins: [createPinia()],
        stubs: { Icon: true },
      },
    })
    return wrapper
  }

  it('审批卡片默认视图与展开原始详情均不泄露 token/api_key/secret，但批准仍携带真实 token', async () => {
    const approveSpy = vi.spyOn(endpoints, 'skydiveApprove').mockResolvedValue({ data: { ok: true } })
    vi.spyOn(endpoints, 'skydiveStatus').mockResolvedValue({
      data: {
        active: true,
        loop_running: true,
        session: {
          id: 's1',
          goal: '点击确认按钮',
          mode: 'drive',
          state: 'executing',
          pending_approval: {
            action: 'click',
            target: 'Safari',
            reason: '高风险点击确认',
            token: 'SECRET_APPROVAL_TOKEN_999',
            api_key: 'sk-live-do-not-leak',
            client_secret: 'top-secret-value',
            safe_param: 'visible-ok',
          },
        },
        audit: [],
      },
    })

    const w = mountPage()
    await flushPromises()

    // 默认视图不泄露敏感字段
    expect(w.text()).toContain('高风险点击确认')
    expect(w.text()).not.toContain('SECRET_APPROVAL_TOKEN_999')
    expect(w.text()).not.toContain('sk-live-do-not-leak')
    expect(w.text()).not.toContain('top-secret-value')

    // 点击展开原始参数（已脱敏）
    const toggleBtn = w.findAll('button').find((b) => b.text().includes('查看原始参数'))
    expect(toggleBtn).toBeTruthy()
    await toggleBtn.trigger('click')
    const pre = w.find('.skydive-pre')
    expect(pre.exists()).toBe(true)
    const preText = pre.text()
    expect(preText).toContain('visible-ok')
    expect(preText).not.toContain('SECRET_APPROVAL_TOKEN_999')
    expect(preText).not.toContain('sk-live-do-not-leak')
    expect(preText).not.toContain('top-secret-value')
    expect(preText).not.toContain('"token"')
    expect(preText).not.toContain('"api_key"')
    expect(preText).not.toContain('"client_secret"')

    // 点击批准执行时仍把真实 token 传给后端
    const approveBtn = w.findAll('button').find((b) => b.text().includes('批准执行'))
    await approveBtn.trigger('click')
    await flushPromises()
    expect(approveSpy).toHaveBeenCalledWith('SECRET_APPROVAL_TOKEN_999', true)
  })

  it('并发乱序保护：旧 task_plan.revision 不覆盖新 revision，卸载后迟到响应不报错', async () => {
    const d1 = deferred()
    const d2 = deferred()
    const statusSpy = vi.spyOn(endpoints, 'skydiveStatus')
      .mockResolvedValueOnce({
        data: {
          active: true,
          session: { id: 'sess-1', goal: '任务A', mode: 'drive' },
          task_plan: { revision: 5, plan_summary: '最新计划', items: [{ id: 1, title: '新步骤', status: 'in_progress' }] },
          audit: [],
        },
      })
      .mockReturnValueOnce(d1.promise)
      .mockReturnValueOnce(d2.promise)

    const w = mountPage()
    await flushPromises()
    expect(w.text()).toContain('执行待办 (rev 5)')
    expect(w.text()).toContain('新步骤')

    // 触发第 2 次和第 3 次 refresh（并发）
    await vi.advanceTimersByTimeAsync(2000)
    await vi.advanceTimersByTimeAsync(2000)
    expect(statusSpy).toHaveBeenCalledTimes(3)

    // 第 3 次先返回：返回了更旧的 revision=2（模拟后端快照滞后）
    d2.resolve({
      data: {
        active: true,
        session: { id: 'sess-1', goal: '任务A', mode: 'drive' },
        task_plan: { revision: 2, plan_summary: '滞后计划', items: [{ id: 1, title: '旧步骤', status: 'pending' }] },
        audit: [],
      },
    })
    await flushPromises()
    // 仍应保留 revision 5
    expect(w.text()).toContain('执行待办 (rev 5)')
    expect(w.text()).not.toContain('旧步骤')

    // 卸载后第 2 次迟到返回，不应抛错
    w.unmount()
    wrapper = null
    d1.resolve({
      data: {
        active: true,
        session: { id: 'sess-1', goal: '迟到', mode: 'drive' },
        task_plan: { revision: 9, items: [] },
        audit: [],
      },
    })
    await flushPromises()
  })

  it('停止与重置上下文前必须经过 confirm()，取消时不发请求', async () => {
    vi.spyOn(endpoints, 'skydiveStatus').mockResolvedValue({
      data: {
        active: true,
        loop_running: true,
        session: { id: 's2', goal: '运行中任务', mode: 'drive', state: 'running' },
        audit: [],
      },
    })
    const stopSpy = vi.spyOn(endpoints, 'skydiveStop').mockResolvedValue({ data: { ok: true } })
    const resetSpy = vi.spyOn(endpoints, 'skydiveResetContext').mockResolvedValue({ data: { ok: true } })

    const w = mountPage()
    await flushPromises()

    const stopBtn = w.findAll('button').find((b) => b.text().includes('停止'))
    const resetBtn = w.findAll('button').find((b) => b.text().includes('重置上下文'))

    // 取消确认：不应发送任何破坏性请求
    confirmMock.mockResolvedValueOnce(false).mockResolvedValueOnce(false)
    await stopBtn.trigger('click')
    await flushPromises()
    await resetBtn.trigger('click')
    await flushPromises()
    expect(stopSpy).not.toHaveBeenCalled()
    expect(resetSpy).not.toHaveBeenCalled()

    // 确认后正常调用
    confirmMock.mockResolvedValueOnce(true).mockResolvedValueOnce(true)
    await stopBtn.trigger('click')
    await flushPromises()
    expect(stopSpy).toHaveBeenCalledWith('manual_stop')

    await resetBtn.trigger('click')
    await flushPromises()
    expect(resetSpy).toHaveBeenCalledTimes(1)
  })

  it('WS 连接后轮询降频至 16s，断线后恢复 2s 快轮询', async () => {
    const statusSpy = vi.spyOn(endpoints, 'skydiveStatus').mockResolvedValue({
      data: { active: false, session: null, audit: [] },
    })

    const w = mountPage()
    await flushPromises()
    const baseCalls = statusSpy.mock.calls.length
    expect(FakeWebSocket.instances.length).toBe(1)

    // WS 打开 → 标记为实时，轮询降频（每 8 个 2s tick = 16s 触发 1 次）
    const ws = FakeWebSocket.instances[0]
    ws.emitOpen()
    await w.vm.$nextTick()
    expect(w.text()).toContain('WS 实时')

    await vi.advanceTimersByTimeAsync(14000) // 7 ticks: 都不触发
    await flushPromises()
    expect(statusSpy.mock.calls.length).toBe(baseCalls)

    await vi.advanceTimersByTimeAsync(2000) // 第 8 tick (16s): 触发 1 次
    await flushPromises()
    expect(statusSpy.mock.calls.length).toBe(baseCalls + 1)

    // WS 断线 → 恢复 2s 快轮询
    ws.close()
    await w.vm.$nextTick()
    expect(w.text()).toContain('轮询')

    const afterCloseCalls = statusSpy.mock.calls.length
    await vi.advanceTimersByTimeAsync(2000)
    await flushPromises()
    expect(statusSpy.mock.calls.length).toBe(afterCloseCalls + 1)
  })

  it('缺少辅助功能权限时展示权限横幅并可触发系统设置与授权提示', async () => {
    vi.spyOn(endpoints, 'skydiveStatus').mockResolvedValue({
      data: { active: false, session: null, audit: [] },
    })
    vi.spyOn(endpoints, 'sensitiveSetupStatus').mockResolvedValue({
      data: { permissions: { accessibility: { state: 'denied', message: '请开启辅助功能' } } },
    })
    const openSpy = vi.spyOn(endpoints, 'openSystemSettings').mockResolvedValue({ data: { ok: true } })
    const reqSpy = vi.spyOn(endpoints, 'requestSystemPermissions').mockResolvedValue({ data: { ok: true } })

    const w = mountPage()
    await flushPromises()
    expect(w.find('.skydive-perm-banner').exists()).toBe(true)
    expect(w.text()).toContain('请开启辅助功能')

    const openBtn = w.findAll('button').find((b) => b.text().includes('一键打开辅助功能设置'))
    await openBtn.trigger('click')
    await flushPromises()
    expect(openSpy).toHaveBeenCalledWith('accessibility')

    const promptBtn = w.findAll('button').find((b) => b.text().includes('弹出系统授权'))
    await promptBtn.trigger('click')
    await flushPromises()
    expect(reqSpy).toHaveBeenCalledWith(['accessibility'])
  })
})
