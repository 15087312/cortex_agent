import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { JSDOM } from 'jsdom'
import { describe, expect, it } from 'vitest'

const HTML_PATH = resolve(__dirname, '../../pet/index.html')

async function waitFor(check, timeoutMs = 1500) {
  const deadline = Date.now() + timeoutMs
  while (!check()) {
    if (Date.now() > deadline) throw new Error('waitFor timeout')
    await new Promise(resolve => setTimeout(resolve, 5))
  }
}

function createDockDom() {
  const html = readFileSync(HTML_PATH, 'utf-8')
  const calls = []
  const sockets = []
  let active = false
  let pending = null

  const jsonResponse = (data, status = 200) => ({
    ok: status >= 200 && status < 300,
    status,
    json: async () => data,
  })

  const dom = new JSDOM(html, {
    url: 'http://localhost:8000/',
    runScripts: 'dangerously',
    pretendToBeVisual: true,
    beforeParse(window) {
      window.localStorage.setItem('pet_display_mode', 'both')
      window.fetch = async (url, init = {}) => {
        const method = init.method || 'GET'
        const body = init.body ? JSON.parse(init.body) : null
        const headers = init.headers || {}
        calls.push({ url: String(url), method, body, headers })

        if (url === '/config/client-session') {
          return jsonResponse({ data: { session_token: 'dock-key' } })
        }
        if (url === '/stream/pet/voice/status') {
          return jsonResponse({ data: { running: false } })
        }
        if (url === '/stream/pet/last-reply') {
          return jsonResponse({ data: {} })
        }
        if (url === '/stream/pet/window/layout') {
          return jsonResponse({ success: true })
        }
        if (url === '/setup/sensitive/status') {
          return jsonResponse({
            success: true,
            data: {
              permissions: {
                screen_recording: { state: 'granted' },
                accessibility: { state: 'not_determined' },
              },
            },
          })
        }
        if (url === '/setup/sensitive/open-settings') {
          return jsonResponse({ success: true, data: { opened: true } })
        }
        if (url === '/stream/pet/skydive/v2/session/mode') {
          return jsonResponse({ success: true, data: { mode: body?.mode || 'drive' } })
        }
        if (url === '/stream/pet/skydive/v2/session/status') {
          return jsonResponse({
            success: true,
            data: active
              ? {
                  active: true,
                  session: {
                    session_id: 's-dock',
                    mode: 'drive',
                    state: pending ? 'waiting_approval' : 'observing',
                    step_count: 0,
                    pending_approval: pending,
                  },
                }
              : { active: false, session: null },
          })
        }
        if (url === '/stream/pet/skydive/v2/session/start') {
          active = true
          pending = {
            token: 'dock-token-123',
            decision: { action: 'click', reason: '点击运行按钮' },
            risk_reason: '需要确认',
          }
          return jsonResponse({ success: true, data: { status: 'started' } })
        }
        if (url === '/stream/pet/skydive/v2/session/approve') {
          pending = null
          return jsonResponse({ success: true, data: { status: 'executed', reason: '已执行' } })
        }
        if (url === '/stream/pet/skydive/v2/session/stop') {
          active = false
          pending = null
          return jsonResponse({ success: true })
        }
        return jsonResponse({ error: { message: `unexpected url ${url}` } }, 404)
      }

      window.WebSocket = class FakeWebSocket {
        constructor(url) {
          this.url = url
          sockets.push(this)
        }
        close() {}
      }
      window.PIXI = {
        Application: class FakeApplication {
          constructor() {
            this.stage = { addChild() {} }
            this.renderer = { resize() {} }
          }
          start() {}
          stop() {}
        },
      }
      window.live2d = {
        Live2DModel: {
          from: async () => ({
            destroy() {},
            internalModel: { originalWidth: 100, originalHeight: 100 },
            anchor: { set() {} },
            position: { set() {} },
            scale: { set() {} },
            width: 100,
            height: 100,
          }),
        },
      }
    },
  })

  return { dom, calls, sockets }
}

describe('frontend/pet/index.html Skydive 悬浮窗', () => {
  it('真实执行内联脚本：默认全桌面 Drive + 连续自动开关 + 权限提示条 + 审批与停止完整联通', async () => {
    const { dom, calls, sockets } = createDockDom()
    const { window } = dom
    const { document } = window

    try {
      await waitFor(() => sockets.length === 1)
      expect(sockets[0].url).toBe('ws://localhost:8000/stream/pet/skydive/ws?api_key=dock-key')

      // 缺少辅助功能权限时自动弹出权限引导条，可一键打开系统设置
      await waitFor(() => document.getElementById('perm-banner').classList.contains('visible'))
      expect(document.getElementById('perm-banner-text').textContent).toContain('辅助功能')
      document.getElementById('perm-open-btn').click()
      await waitFor(() => calls.some(c => c.url === '/setup/sensitive/open-settings'))

      const modeSelect = document.getElementById('channel-select')
      expect(Array.from(modeSelect.options).map(o => o.value)).toEqual(['drive', 'guide', 'chat'])
      expect(modeSelect.value).toBe('drive')
      expect(document.getElementById('auto-exec-btn').textContent).toContain('连续·开')
      // 启动时自动把当前通道与连续执行开关同步给后端语音路由
      await waitFor(() =>
        calls.some(
          c => c.url === '/stream/pet/voice/route' && c.body?.voice_channel === 'drive' && c.body?.auto_execute === true,
        ),
      )

      const input = document.getElementById('cmd-input')
      input.value = '打开浏览器查天气'
      document.getElementById('send-btn').click()

      await waitFor(() => calls.some(c => c.url === '/stream/pet/skydive/v2/session/start'))
      await waitFor(() => document.getElementById('approval-card').classList.contains('visible'))

      const start = calls.find(c => c.url === '/stream/pet/skydive/v2/session/start')
      expect(start.method).toBe('POST')
      expect(start.headers['X-API-Key']).toBe('dock-key')
      expect(start.body).toEqual({
        goal: '打开浏览器查天气',
        mode: 'drive',
        allowed_apps: [],
        allowed_region: null,
        allowed_region_ratio: null,
        auto_execute: true,
        auto_run_goal: true,
      })

      document.getElementById('approve-btn').click()
      await waitFor(() => calls.some(c => c.url === '/stream/pet/skydive/v2/session/approve'))
      const approve = calls.find(c => c.url === '/stream/pet/skydive/v2/session/approve')
      expect(approve.method).toBe('POST')
      expect(approve.headers['X-API-Key']).toBe('dock-key')
      expect(approve.body).toEqual({ token: 'dock-token-123', continue_loop: true })

      document.getElementById('stop-btn').click()
      await waitFor(() => calls.some(c => c.url === '/stream/pet/skydive/v2/session/stop'))
      const stop = calls.find(c => c.url === '/stream/pet/skydive/v2/session/stop')
      expect(stop.method).toBe('POST')
      expect(stop.headers['X-API-Key']).toBe('dock-key')
      expect(stop.body).toEqual({ reason: 'floating_dock_stop' })

      sockets[0].onmessage({
        data: JSON.stringify({ event: 'watch_alert', data: { goal: '构建完成提醒我' } }),
      })
      expect(document.getElementById('dock-reply-text').textContent).toContain('构建完成提醒我')

      // 回归：step_failed 事件必须弹出错误提示并触发状态刷新
      const statusBefore = calls.filter(c => c.url === '/stream/pet/skydive/v2/session/status').length
      sockets[0].onmessage({
        data: JSON.stringify({ event: 'step_failed', data: { reason: '视觉模型超时，已停止' } }),
      })
      expect(document.getElementById('dock-reply-text').textContent).toContain('视觉模型超时，已停止')
      expect(document.getElementById('dock-reply').classList.contains('error')).toBe(true)
      await waitFor(() => calls.filter(c => c.url === '/stream/pet/skydive/v2/session/status').length > statusBefore)

      expect(calls.filter(c => c.url.includes('unexpected'))).toEqual([])
    } finally {
      dom.window.close()
    }
  })
})
