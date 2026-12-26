import { describe, it, expect, vi, afterEach } from 'vitest'
import { mount } from '@vue/test-utils'
import { createPinia } from 'pinia'
import Pet from './Pet.vue'
import { routeFetch } from '@/test/helpers.js'

let wrapper = null
function mountPage() {
  wrapper = mount(Pet, { global: { plugins: [createPinia()] } })
  return wrapper
}

// SSE 响应 mock：帧数组（如 'data: {"token":"你"}\n\n'）→ ReadableStream
function sseMock(frames) {
  globalThis.fetch = vi.fn(async () => sseMockResponse(frames))
}

function sseMockResponse(frames) {
  const enc = new TextEncoder()
  const body = new ReadableStream({
    start(c) {
      frames.forEach((f) => c.enqueue(enc.encode(f)))
      c.close()
    },
  })
  return { ok: true, status: 200, body }
}

const BASE_ROUTES = (extra = []) => [
  { match: '/stream/pet/history', data: { data: { items: [] } } },
  { match: '/stream/pet/config', data: { data: {} } },
  { match: '/stream/pet/memory', data: { data: { items: [] } } },
  ...extra,
]

function tick() {
  return new Promise((r) => setTimeout(r, 30))
}

describe('Pet 页面', () => {
  afterEach(() => {
    if (wrapper) { wrapper.unmount(); wrapper = null }
    try { localStorage.removeItem('cortex_pet_page_state_v1') } catch {}
  })

  it('渲染三个 Tab（已移除桌面操作页），默认聊天页，并加载历史/配置/记忆', async () => {
    routeFetch([
      { match: '/stream/pet/history', data: { data: { items: [{ role: 'user', content: '嗨' }] } } },
      { match: '/stream/pet/config', data: { data: { persona: '猫娘', api_key_set: true, loop_type: 'custom', memory_enabled: true, self_exploration_enabled: true } } },
      { match: '/stream/pet/memory', data: { data: { items: [{ id: 'm1', kind: 'fact', text: '喜欢牛奶', created_at: 1700000000 }] } } },
    ])
    const w = mountPage()
    await tick()
    await w.vm.$nextTick()

    const tabs = w.findAll('.seg button').map(b => b.text())
    expect(tabs).toEqual(['聊天', '设置', '记忆'])
    expect(w.find('[data-test="dive-tab"]').exists()).toBe(false)
    expect(w.text()).not.toContain('桌面操作')
    expect(w.vm.tab).toBe('chat')
    expect(w.vm.messages.length).toBe(1)
    expect(w.vm.messages[0].content).toBe('嗨')
    expect(w.vm.cfg.persona).toBe('猫娘')
    expect(w.vm.cfg.api_key_set).toBe(true)
    expect(w.vm.cfg.loop_type).toBe('custom')
    expect(w.vm.cfg.self_exploration_enabled).toBe(true)
    expect(w.vm.memories.length).toBe(1)
    expect(w.vm.memories[0].text).toBe('喜欢牛奶')
    // 切到记忆 Tab 时列表渲染
    w.vm.tab = 'memory'
    await w.vm.$nextTick()
    expect(w.text()).toContain('喜欢牛奶')
  })

  it('聊天语音转写只追加到输入框，不会自动发送', async () => {
    const stop = vi.fn()
    const transcribe = vi.fn()
    vi.stubGlobal('navigator', { mediaDevices: { getUserMedia: async () => ({ getTracks: () => [{ stop }] }) } })
    vi.stubGlobal('MediaRecorder', class {
      static isTypeSupported() { return true }
      start() { this.state = 'recording' }
      stop() {
        this.state = 'inactive'
        this.ondataavailable({ data: new Blob(['audio']) })
        this.onstop()
      }
    })
    try {
      routeFetch(BASE_ROUTES([
        {
          match: '/stream/pet/voice/transcribe',
          data: (u, init) => {
            transcribe(init?.method)
            return { success: true, data: { text: '继续聊聊' } }
          },
        },
      ]))
      const w = mountPage()
      await tick()
      await w.find('.pet-input').setValue('你好')
      const mic = w.find('.btn-icon')
      expect(mic.exists()).toBe(true)
      await mic.trigger('click')
      await tick()
      await mic.trigger('click')
      await tick()
      await tick()
      expect(stop).toHaveBeenCalled()
      expect(transcribe).toHaveBeenCalledWith('POST')
      expect(w.vm.input).toBe('你好 继续聊聊')
      expect(w.vm.sending).toBe(false)
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('切换 Tab 渲染设置页与记忆页', async () => {
    routeFetch(BASE_ROUTES())
    const w = mountPage()
    await tick()
    w.vm.tab = 'settings'
    await w.vm.$nextTick()
    expect(w.text()).toContain('API 配置（独立）')
    expect(w.text()).toContain('ReAct 循环')
    expect(w.text()).toContain('自主探索')
    w.vm.tab = 'memory'
    await w.vm.$nextTick()
    expect(w.text()).toContain('暂无独立记忆')
  })

  it('桌宠总开关只在设置 Tab，页眉不再出现按钮', async () => {
    routeFetch(BASE_ROUTES())
    const w = mountPage()
    await tick()
    await w.vm.$nextTick()
    // 页眉不再有开启/关闭按钮，只保留运行状态徽标
    expect(w.findAll('.pet-header button').filter((b) => b.text().includes('桌面宠物')).length).toBe(0)
    // 聊天 Tab 不出现总开关
    expect(w.find('[data-test="pet-master-toggle"]').exists()).toBe(false)
    // 设置 Tab 有且仅有一个总开关
    w.vm.tab = 'settings'
    await w.vm.$nextTick()
    expect(w.find('[data-test="pet-master-toggle"]').exists()).toBe(true)
    expect(w.text()).toContain('启用桌宠')
  })

  it('总开关按上次保存的配置初始化：DESKTOP_PET_ENABLED=false → 关闭', async () => {
    routeFetch([
      ...BASE_ROUTES(),
      { match: (u) => u.endsWith('/api/config'), data: { data: { DESKTOP_PET_ENABLED: false } } },
    ])
    const w = mountPage()
    await tick()
    w.vm.tab = 'settings'
    await w.vm.$nextTick()
    expect(w.vm.masterEnabled).toBe(false)
    expect(w.find('[data-test="pet-master-toggle"]').element.checked).toBe(false)
  })

  it('发送消息：SSE 逐 token 追加到回复', async () => {
    routeFetch(BASE_ROUTES())
    const w = mountPage()
    await tick()
    sseMock(['data: {"token":"你好"}\n\n', 'data: {"token":"！"}\n\n'])
    w.vm.input = '在吗'
    await w.vm.send()
    await w.vm.$nextTick()

    expect(w.vm.messages[w.vm.messages.length - 1].role).toBe('assistant')
    expect(w.vm.messages[w.vm.messages.length - 1].content).toBe('你好！')
    expect(w.vm.sending).toBe(false)
  })

  it('发送消息：兼容 sse-starlette 的 CRLF 帧分隔（\\r\\n\\r\\n）', async () => {
    routeFetch(BASE_ROUTES())
    const w = mountPage()
    await tick()
    // sse-starlette 默认 sep="\r\n"，帧尾为 \r\n\r\n；此前前端按 \n\n 切分 → 一帧都解析不到
    sseMock([
      'event: token\r\ndata: {"token":"你好"}\r\n\r\n',
      'event: token\r\ndata: {"token":"！"}\r\n\r\n',
      'event: round_complete\r\ndata: {"round_complete":true}\r\n\r\n',
      'event: done\r\ndata: {"audio_url":""}\r\n\r\n',
    ])
    w.vm.input = '在吗'
    await w.vm.send()
    await w.vm.$nextTick()

    expect(w.vm.messages[1].content).toBe('你好！')
    expect(w.vm.sending).toBe(false)
  })

  it('发送消息：CRLF 帧中的思考过程（chunk）正常展示', async () => {
    routeFetch(BASE_ROUTES())
    const w = mountPage()
    await tick()
    sseMock([
      'event: thinking\r\ndata: {"chunk":"先想想"}\r\n\r\n',
      'event: token\r\ndata: {"token":"好了"}\r\n\r\n',
      'event: round_complete\r\ndata: {"round_complete":true}\r\n\r\n',
    ])
    w.vm.input = 'hi'
    await w.vm.send()
    await w.vm.$nextTick()
    expect(w.vm.messages[1].thinking).toBe('先想想')
    expect(w.vm.messages[1].content).toBe('好了')
  })

  it('SSE 返回错误事件且无 token 时展示错误文案', async () => {
    routeFetch(BASE_ROUTES())
    const w = mountPage()
    await tick()
    sseMock(['data: {"error":"模型超时"}\n\n'])
    w.vm.input = 'hi'
    await w.vm.send()
    await w.vm.$nextTick()
    const last = w.vm.messages[w.vm.messages.length - 1]
    expect(last.content).toContain('模型超时')
  })

  it('SSE 错误：错误气泡保留，且不再自动重拉历史覆盖', async () => {
    const { endpoints } = await import('@/api.js')
    routeFetch(BASE_ROUTES())
    const w = mountPage()
    await tick()
    const histSpy = vi.spyOn(endpoints, 'petHistory')
    sseMock([
      'event: error\ndata: {"error":"402 insufficient balance"}\n\n',
      'event: done\ndata: {}\n\n',
    ])
    w.vm.input = 'hi'
    await w.vm.send()
    await w.vm.$nextTick()
    const last = w.vm.messages[w.vm.messages.length - 1]
    expect(last.content).toContain('402')
    expect(histSpy).not.toHaveBeenCalled()
    histSpy.mockRestore()
  })

  it('切换人设：调用 activate 并重新拉取该人设会话', async () => {
    const { endpoints } = await import('@/api.js')
    routeFetch([
      { match: '/stream/pet/personas/2/activate', data: { success: true } },
      {
        match: '/stream/pet/personas',
        data: { data: { items: [
          { id: 1, name: '默认人设', prompt: 'p1' },
          { id: 2, name: '猫娘', prompt: 'p2' },
        ], active_id: 1 } },
      },
      ...BASE_ROUTES(),
    ])
    const w = mountPage()
    await tick()
    const sel = w.find('.pet-persona-select')
    expect(sel.exists()).toBe(true)
    expect(sel.findAll('option').length).toBe(2)
    const histSpy = vi.spyOn(endpoints, 'petHistory')
    await sel.setValue(2)
    await tick()
    expect(w.vm.activePersonaId).toBe(2)
    expect(histSpy).toHaveBeenCalled()
    histSpy.mockRestore()
  })

  it('一键清空：确认后清空当前人设聊天记录', async () => {
    const { dialogState, resolveDialog } = await import('@/composables/useDialog.js')
    routeFetch([
      {
        match: (u, init) => u.includes('/stream/pet/history') && init?.method === 'DELETE',
        data: { success: true },
      },
      { match: '/stream/pet/history', data: { data: { items: [
        { id: 1, role: 'user', content: '你好' },
        { id: 2, role: 'assistant', content: '喵' },
      ] } } },
      ...BASE_ROUTES(),
    ])
    const w = mountPage()
    await tick()
    expect(w.vm.messages.length).toBe(2)
    await w.find('.pet-header .chat-btn-icon').trigger('click')
    await w.vm.$nextTick()
    expect(dialogState().visible).toBe(true)
    resolveDialog(true)
    await tick()
    expect(w.vm.messages.length).toBe(0)
  })

  it('空输入不发送', async () => {
    const fetchSpy = vi.fn(async () => ({ ok: true, json: async () => ({}) }))
    globalThis.fetch = fetchSpy
    const w = mountPage()
    await tick()
    const callsBefore = fetchSpy.mock.calls.length // onMounted 3 次
    w.vm.input = '   '
    await w.vm.send()
    expect(fetchSpy.mock.calls.length).toBe(callsBefore)
    expect(w.vm.sending).toBe(false)
  })

  it('SSE 结束时清理未产出内容的空白气泡（round_complete 尾随空消息）', async () => {
    routeFetch(BASE_ROUTES())
    const w = mountPage()
    await tick()
    // direct 循环实际序列：token…→ round_complete → done；done 时尾部无内容的消息应被移除
    sseMock([
      'event: token\r\ndata: {"token":"你好"}\r\n\r\n',
      'event: round_complete\r\ndata: {"round_complete":true}\r\n\r\n',
      'event: done\r\ndata: {"state":{}}\r\n\r\n',
    ])
    w.vm.input = '在吗'
    await w.vm.send()
    await w.vm.$nextTick()
    const contents = w.vm.messages.map((m) => m.content)
    expect(contents).toEqual(['在吗', '你好']) // 没有第三条空白 assistant
  })

  it('连续思考：custom 循环 max_loop_rounds=0 时 SSE 结束后自动发起下一轮', async () => {
    vi.useFakeTimers()
    try {
      routeFetch([
        { match: '/stream/pet/history', data: { data: { items: [] } } },
        { match: '/stream/pet/config', data: { data: { loop_type: 'custom', max_loop_rounds: 0, min_think_interval: 1 } } },
        { match: '/stream/pet/memory', data: { data: { items: [] } } },
      ])
      const w = mountPage()
      await vi.advanceTimersByTimeAsync(100)
      await w.vm.$nextTick()
      // 页面加载 1.5s 后的自动首轮：改为对 /pet/chat 的 POST 建独立 spy（routeFetch
      // 覆盖了 fetch，直接给 chat 响应一个空 SSE 流）
      const chatStreams = []
      const prevFetch = globalThis.fetch
      globalThis.fetch = async (url, init) => {
        if (String(url).includes('/pet/chat')) {
          chatStreams.push(url)
          return sseMockResponse([])
        }
        return prevFetch(url, init)
      }
      // 手动触发首轮（会取消待启动的自动首轮），验证 SSE 结束后的自动续轮链路
      await w.vm.send('')
      await vi.advanceTimersByTimeAsync(100)
      expect(chatStreams.length).toBe(1)
      // SSE 已结束（空流），续轮延迟由 min_think_interval（mock 为 1s）控制 → 应自动续轮
      await vi.advanceTimersByTimeAsync(2200)
      expect(chatStreams.length).toBeGreaterThanOrEqual(2)
    } finally {
      vi.useRealTimers()
    }
  })

  it('总开关开启自动定时回复；关闭后停止且不再回复', async () => {
    const { endpoints } = await import('@/api.js')
    const updSpy = vi.spyOn(endpoints, 'updateConfig').mockResolvedValue({ success: true })
    const startSpy = vi.spyOn(endpoints, 'petWindowStart').mockResolvedValue({ success: true, data: { ok: true } })
    const stopSpy = vi.spyOn(endpoints, 'petWindowStop').mockResolvedValue({ success: true, data: { ok: true } })
    const statusSpy = vi.spyOn(endpoints, 'petWindowStatus').mockResolvedValue({ success: true, data: { running: true } })
    vi.useFakeTimers()
    try {
      routeFetch([
        { match: '/stream/pet/history', data: { data: { items: [] } } },
        { match: '/stream/pet/config', data: { data: { loop_type: 'custom', max_loop_rounds: 0, min_think_interval: 1 } } },
        { match: '/stream/pet/memory', data: { data: { items: [] } } },
        { match: (u) => u.endsWith('/api/config'), data: { data: { DESKTOP_PET_ENABLED: true } } },
      ])
      const chatStreams = []
      const prevFetch = globalThis.fetch
      globalThis.fetch = async (url, init) => {
        if (String(url).includes('/pet/chat')) {
          chatStreams.push(url)
          return sseMockResponse([])
        }
        return prevFetch(url, init)
      }
      const w = mountPage()
      // 开启：页面加载后自动发起首轮
      await vi.advanceTimersByTimeAsync(300)
      expect(chatStreams.length).toBe(1)
      // 定时续轮（min_think_interval=1s）
      await vi.advanceTimersByTimeAsync(1100)
      expect(chatStreams.length).toBeGreaterThanOrEqual(2)
      // 关闭：停止自动循环，后续不再请求
      await w.vm.setMasterEnabled(false)
      const afterOff = chatStreams.length
      await vi.advanceTimersByTimeAsync(3000)
      expect(chatStreams.length).toBe(afterOff)
      expect(w.vm.masterEnabled).toBe(false)
      expect(w.find('.pet-input').attributes('disabled')).toBeDefined()
      // 关闭时手动发送也不回复
      await w.vm.send('你好')
      await vi.advanceTimersByTimeAsync(100)
      expect(chatStreams.length).toBe(afterOff)
      // 重新开启：自动回复恢复
      await w.vm.setMasterEnabled(true)
      await vi.advanceTimersByTimeAsync(300)
      expect(chatStreams.length).toBeGreaterThan(afterOff)
    } finally {
      vi.useRealTimers()
      updSpy.mockRestore()
      startSpy.mockRestore()
      stopSpy.mockRestore()
      statusSpy.mockRestore()
    }
  })

  it('停止发送：abort 后 sending 复位', async () => {
    routeFetch(BASE_ROUTES())
    const w = mountPage()
    await tick()
    // 永不结束的流：abort 时以 AbortError 结束，模拟浏览器 fetch 行为
    let resolveAbort
    const aborted = new Promise((r) => { resolveAbort = r })
    const body = new ReadableStream({
      start(c) {
        aborted.then(() => c.error(new DOMException('Aborted', 'AbortError')))
      },
    })
    globalThis.fetch = vi.fn(async (url, init) => {
      if (init && init.signal) {
        init.signal.addEventListener('abort', () => resolveAbort())
      }
      return { ok: true, status: 200, body }
    })
    w.vm.input = 'hello'
    const p = w.vm.send()
    await new Promise((r) => setTimeout(r, 10))
    expect(w.vm.sending).toBe(true)
    w.vm.stopSend()
    await p
    expect(w.vm.sending).toBe(false)
  })

  it('保存配置：PUT 后 toast 成功并重新加载配置', async () => {
    let putCalled = false
    let putBody = null
    routeFetch([
      { match: '/stream/pet/history', data: { data: { items: [] } } },
      { match: '/stream/pet/memory', data: { data: { items: [] } } },
      {
        match: '/stream/pet/config',
        data: (u, init) => {
          if (init && init.method === 'PUT') {
            putCalled = true
            putBody = JSON.parse(init.body)
            return { success: true }
          }
          return { data: { persona: '新的人设', loop_type: 'direct', memory_enabled: true } }
        },
      },
    ])
    const w = mountPage()
    await tick()
    w.vm.cfg.persona = '新的人设'
    w.vm.cfg.self_exploration_enabled = true
    expect(w.vm.apiKeyDraft).toBeUndefined()
    await w.vm.saveConfig()

    expect(putCalled).toBe(true)
    expect(putBody.self_exploration_enabled).toBe(true)
    expect(w.vm.cfg.persona).toBe('新的人设')
    expect(w.vm.apiKeyDraft).toBeUndefined()
    expect(w.vm.savingCfg).toBe(false)
  })

  it('保存配置失败：toast 错误且 savingCfg 复位', async () => {
    routeFetch([
      { match: '/stream/pet/history', data: { data: { items: [] } } },
      { match: '/stream/pet/memory', data: { data: { items: [] } } },
      { match: '/stream/pet/config', data: (u, init) => (init && init.method === 'PUT' ? { success: false } : { data: {} }) },
    ])
    const w = mountPage()
    await tick()
    await w.vm.saveConfig()
    expect(w.vm.savingCfg).toBe(false)
  })

  it('清空历史：DELETE 后 messages 清空', async () => {
    routeFetch([
      { match: '/stream/pet/history', data: (u, init) => (init && init.method === 'DELETE' ? { success: true } : { data: { items: [{ role: 'user', content: 'x' }] } }) },
      { match: '/stream/pet/config', data: { data: {} } },
      { match: '/stream/pet/memory', data: { data: { items: [] } } },
    ])
    const w = mountPage()
    await tick()
    expect(w.vm.messages.length).toBe(1)
    await w.vm.clearHistory()
    expect(w.vm.messages.length).toBe(0)
  })

  it('删除单条消息：DELETE /stream/pet/history/{id} 后本地移除', async () => {
    const items = [
      { id: 1, role: 'user', content: '问1' },
      { id: 2, role: 'assistant', content: '答1' },
    ]
    const deleted = []
    routeFetch([
      {
        match: '/stream/pet/history',
        data: (u, init) => {
          if (init && init.method === 'DELETE') { deleted.push(String(u)); return { success: true } }
          return { data: { items } }
        },
      },
      { match: '/stream/pet/config', data: { data: {} } },
      { match: '/stream/pet/memory', data: { data: { items: [] } } },
    ])
    const w = mountPage()
    await tick()
    expect(w.vm.messages.length).toBe(2)
    // 历史消息带 id，可逐条删除
    expect(w.vm.messages[1].id).toBe(2)
    const { resolveDialog } = await import('@/composables/useDialog.js')
    const p = w.vm.delMessage(w.vm.messages[1])
    await tick()
    resolveDialog(true)
    await p
    expect(deleted[0]).toContain('/stream/pet/history/2')
    expect(w.vm.messages.length).toBe(1)
    expect(w.vm.messages[0].content).toBe('问1')
  })

  it('添加记忆：POST 后重新加载列表并清空输入', async () => {
    let memCount = 0
    routeFetch([
      { match: '/stream/pet/history', data: { data: { items: [] } } },
      { match: '/stream/pet/config', data: { data: {} } },
      {
        match: '/stream/pet/memory',
        data: (u, init) => {
          if (init && init.method === 'POST') return { success: true }
          memCount += 1
          return { data: { items: memCount > 1 ? [{ id: 'm1', kind: 'preference', text: '喜欢晒太阳' }] : [] } }
        },
      },
    ])
    const w = mountPage()
    await tick()
    w.vm.memKind = 'preference'
    w.vm.memText = '喜欢晒太阳'
    await w.vm.addMemory()
    expect(w.vm.memText).toBe('')
    expect(w.vm.memories.length).toBe(1)
    expect(w.vm.memories[0].kind).toBe('preference')
  })

  it('删除记忆：DELETE 后列表移除该项', async () => {
    let memItems = [{ id: 'm1', kind: 'fact', text: '旧记忆' }]
    routeFetch([
      { match: '/stream/pet/history', data: { data: { items: [] } } },
      { match: '/stream/pet/config', data: { data: {} } },
      {
        match: '/stream/pet/memory',
        data: (u, init) => {
          if (init && init.method === 'DELETE') { memItems = []; return { success: true } }
          if (init && init.method === 'POST') return { success: true }
          return { data: { items: memItems } }
        },
      },
    ])
    const w = mountPage()
    await tick()
    expect(w.vm.memories.length).toBe(1)
    const { resolveDialog } = await import('@/composables/useDialog.js')
    const p = w.vm.delMemory('m1')
    await tick()
    resolveDialog(true)
    await p
    expect(w.vm.memories.length).toBe(0)
  })

  it('智能滚动：流式 token 输出时不强制拽回底部（用户上翻可看历史）', async () => {
    routeFetch(BASE_ROUTES())
    const w = mountPage()
    await tick()
    // 模拟滚动容器：不在底部（scrollHeight 远大于可视区）
    const el = { scrollTop: 0, scrollHeight: 5000, clientHeight: 400 }
    w.vm.messagesWrap = el
    // 触发 scroll 事件逻辑：距底 4600px > 60px → stickToBottom = false
    w.vm.onMessagesScroll()
    const before = el.scrollTop
    sseMock(['data: {"token":"你好"}\n\n'])
    w.vm.input = '在吗'
    await w.vm.send()
    await w.vm.$nextTick()
    // 用户停在上方 → scrollTop 不被强制改写（scrollDown 直接 return）
    expect(el.scrollTop).toBe(before)
    // 回到底部后恢复跟随
    el.scrollTop = 4600
    w.vm.onMessagesScroll()
    expect(w.vm.messages[w.vm.messages.length - 1].content).toBe('你好')
  })

  it('互动动作栏已移除：不再渲染喂食/互动按钮或请求 /stream/pet/actions', async () => {
    let actionCalls = 0
    const base = routeFetchFrom(BASE_ROUTES())
    globalThis.fetch = vi.fn(async (url, init) => {
      if (String(url).includes('/stream/pet/actions')) actionCalls++
      return base(url, init)
    })
    const w = mountPage()
    await tick()
    expect(actionCalls).toBe(0)
    expect(w.find('.pet-interact').exists()).toBe(false)
  })

  it('语音播放：done 帧带 audio_url → 自动播放；无 URL 不播放；停止按钮终止', async () => {
    routeFetch(BASE_ROUTES())
    const w = mountPage()
    await tick()
    // mock 全局 Audio：记录 src、play/pause 真实调用（不是只断言"不抛异常"）
    const played = []
    const instances = []
    class FakeAudio {
      constructor(src) { this.src = src; played.push(src); this.paused = true; this.pauses = 0; instances.push(this) }
      async play() { this.paused = false }
      pause() { this.paused = true; this.pauses++ }
    }
    globalThis.Audio = FakeAudio
    // done 帧带 audio_url → 播放
    sseMock([
      'data: {"token":"你好呀"}\n\n',
      'event: done\r\ndata: {"audio_url":"/audio/tts_1.mp3"}\r\n\r\n',
    ])
    w.vm.input = '在吗'
    await w.vm.send()
    await tick()
    expect(played.some((s) => s.includes('/audio/tts_1.mp3'))).toBe(true)
    expect(w.vm.messages[w.vm.messages.length - 1].content).toBe('你好呀')
    // 停止按钮 → 当前音频必须被真实 pause（不能只断言"没报错"）
    sseMock(['data: {"token":"hi"}\n\n', 'event: done\r\ndata: {"audio_url":"/audio/tts_2.mp3"}\r\n\r\n'])
    w.vm.input = 'hi'
    await w.vm.send()
    await tick()
    const latest = instances[instances.length - 1]
    expect(latest.src).toContain('/audio/tts_2.mp3')
    expect(latest.paused).toBe(false)
    w.vm.stopSend()
    expect(latest.paused).toBe(true)
    expect(latest.pauses).toBe(1)
  })

  it('语音播放：done 帧无 audio_url（开关关闭）→ 不创建 Audio', async () => {
    routeFetch(BASE_ROUTES())
    const w = mountPage()
    await tick()
    let audioCreated = 0
    class FakeAudio2 {
      constructor() { audioCreated++ }
      async play() {}
      pause() {}
    }
    globalThis.Audio = FakeAudio2
    sseMock(['data: {"token":"喵"}\n\n', 'event: done\r\ndata: {"state":{}}\r\n\r\n'])
    w.vm.input = '在吗'
    await w.vm.send()
    await tick()
    expect(audioCreated).toBe(0)
    expect(w.vm.messages[w.vm.messages.length - 1].content).toBe('喵')
  })

  it('设置 Tab 桌宠开关：关闭调用 updateConfig(false)，再开启拉起进程', async () => {
    const { endpoints } = await import('@/api.js')
    const updSpy = vi.spyOn(endpoints, 'updateConfig').mockResolvedValue({ success: true })
    const startSpy = vi.spyOn(endpoints, 'petWindowStart').mockResolvedValue({ success: true, data: { ok: true, pid: 1234 } })
    const stopSpy = vi.spyOn(endpoints, 'petWindowStop').mockResolvedValue({ success: true, data: { ok: true } })
    const statusSpy = vi.spyOn(endpoints, 'petWindowStatus').mockResolvedValue({ success: true, data: { running: true, pid: 1234 } })
    try {
      routeFetch(BASE_ROUTES())
      const w = mountPage()
      await tick()
      await w.vm.$nextTick()
      w.vm.tab = 'settings'
      await w.vm.$nextTick()
      let toggle = w.find('[data-test="pet-master-toggle"]')
      expect(w.vm.masterEnabled).toBe(true)
      expect(toggle.element.checked).toBe(true)
      // 关闭：先停窗口进程，再关引擎开关
      await toggle.setValue(false)
      await tick()
      expect(stopSpy).toHaveBeenCalled()
      expect(updSpy).toHaveBeenCalledWith('DESKTOP_PET_ENABLED', false)
      expect(w.vm.masterEnabled).toBe(false)
      await w.vm.$nextTick()
      toggle = w.find('[data-test="pet-master-toggle"]')
      expect(toggle.element.checked).toBe(false)
      // 开启：拉起进程 + 开引擎
      await toggle.setValue(true)
      await tick()
      expect(updSpy).toHaveBeenCalledWith('DESKTOP_PET_ENABLED', true)
      expect(startSpy).toHaveBeenCalled()
      expect(w.vm.masterEnabled).toBe(true)
      expect(statusSpy).toHaveBeenCalled()
    } finally {
      updSpy.mockRestore()
      startSpy.mockRestore()
      stopSpy.mockRestore()
      statusSpy.mockRestore()
    }
  })

  // ── 人设管理（列表 + 独立编辑器） ──

  const PERSONAS = {
    data: { items: [
      { id: 1, name: '默认人设', prompt: '默认提示词' },
      { id: 2, name: '猫娘', prompt: '喵喵喵' },
    ], active_id: 1 },
  }

  it('人设列表：渲染全部人设并标出「使用中」', async () => {
    routeFetch([{ match: '/stream/pet/personas', data: PERSONAS }, ...BASE_ROUTES()])
    const w = mountPage()
    await tick()
    w.vm.tab = 'settings'
    await w.vm.$nextTick()
    const items = w.findAll('[data-test="persona-item"]')
    expect(items.length).toBe(2)
    expect(items[0].text()).toContain('默认人设')
    expect(items[0].text()).toContain('使用中')
    // 编辑器默认打开当前启用的人设
    expect(w.find('[data-test="persona-name-input"]').element.value).toBe('默认人设')
    expect(w.vm.personaDirty).toBe(false)
  })

  it('点击其他人设只编辑、不改会话；「启用」才切换', async () => {
    const { endpoints } = await import('@/api.js')
    routeFetch([
      { match: '/stream/pet/personas/2/activate', data: { success: true } },
      { match: '/stream/pet/personas', data: PERSONAS },
      ...BASE_ROUTES(),
    ])
    const actSpy = vi.spyOn(endpoints, 'activatePetPersona')
    const w = mountPage()
    await tick()
    w.vm.tab = 'settings'
    await w.vm.$nextTick()

    await w.findAll('[data-test="persona-item"]')[1].trigger('click')
    await tick()
    expect(w.vm.editingPersonaId).toBe(2)
    expect(w.vm.activePersonaId).toBe(1)      // 没切会话
    expect(actSpy).not.toHaveBeenCalled()
    expect(w.find('[data-test="persona-name-input"]').element.value).toBe('猫娘')

    await w.find('[data-test="persona-activate"]').trigger('click')
    await tick()
    expect(actSpy).toHaveBeenCalledWith(2)
    expect(w.vm.activePersonaId).toBe(2)
    actSpy.mockRestore()
  })

  it('编辑后出现未保存提示，保存提交 name+prompt', async () => {
    const { endpoints } = await import('@/api.js')
    let putBody = null
    routeFetch([
      {
        match: (u, init) => u.includes('/stream/pet/personas/1') && init?.method === 'PUT',
        data: (u, init) => { putBody = JSON.parse(init.body); return { success: true } },
      },
      { match: '/stream/pet/personas', data: PERSONAS },
      ...BASE_ROUTES(),
    ])
    const updSpy = vi.spyOn(endpoints, 'updatePetPersona')
    const w = mountPage()
    await tick()
    w.vm.tab = 'settings'
    await w.vm.$nextTick()

    expect(w.find('[data-test="persona-dirty"]').exists()).toBe(false)
    await w.find('[data-test="persona-name-input"]').setValue('新名字')
    await w.find('[data-test="persona-prompt-input"]').setValue('新的提示词')
    expect(w.vm.personaDirty).toBe(true)
    expect(w.find('[data-test="persona-dirty"]').exists()).toBe(true)

    await w.find('[data-test="persona-save"]').trigger('click')
    await tick()
    expect(updSpy).toHaveBeenCalledWith(1, { name: '新名字', prompt: '新的提示词' })
    expect(putBody.name).toBe('新名字')
    updSpy.mockRestore()
  })

  it('新建人设：独立表单创建并自动启用', async () => {
    const { endpoints } = await import('@/api.js')
    routeFetch([
      { match: '/stream/pet/personas/3/activate', data: { success: true } },
      {
        match: (u, init) => u.endsWith('/stream/pet/personas') && init?.method === 'POST',
        data: { success: true, data: { id: 3, name: '新宠', prompt: '新的' } },
      },
      { match: '/stream/pet/personas', data: PERSONAS },
      ...BASE_ROUTES(),
    ])
    const createSpy = vi.spyOn(endpoints, 'createPetPersona')
    const actSpy = vi.spyOn(endpoints, 'activatePetPersona')
    const w = mountPage()
    await tick()
    w.vm.tab = 'settings'
    await w.vm.$nextTick()

    await w.find('[data-test="persona-add"]').trigger('click')
    expect(w.vm.personaCreating).toBe(true)
    // 新建模式：编辑器是空的，不复制当前人设内容
    expect(w.find('[data-test="persona-name-input"]').element.value).toBe('')
    expect(w.find('[data-test="persona-prompt-input"]').element.value).toBe('')

    await w.find('[data-test="persona-name-input"]').setValue('新宠')
    await w.find('[data-test="persona-prompt-input"]').setValue('新的')
    await w.find('[data-test="persona-save"]').trigger('click')
    await tick()
    expect(createSpy).toHaveBeenCalledWith('新宠', '新的')
    expect(actSpy).toHaveBeenCalledWith(3)
    createSpy.mockRestore()
    actSpy.mockRestore()
  })

  it('删除人设：确认后调用 DELETE，并禁止删除最后一个人设', async () => {
    const { resolveDialog } = await import('@/composables/useDialog.js')
    const { endpoints } = await import('@/api.js')
    routeFetch([
      { match: '/stream/pet/config', data: { data: {} } },
      { match: '/stream/pet/personas', data: PERSONAS },
      { match: '/stream/pet/history', data: { data: { items: [] } } },
      { match: '/stream/pet/memory', data: { data: { items: [] } } },
    ])
    const delSpy = vi.spyOn(endpoints, 'deletePetPersona').mockResolvedValue({ success: true })
    const w = mountPage()
    await tick()
    w.vm.tab = 'settings'
    await w.vm.$nextTick()

    await w.find('[data-test="persona-delete"]').trigger('click')
    await tick()
    expect(delSpy).not.toHaveBeenCalled()   // 等确认
    resolveDialog(true)
    await tick()
    expect(delSpy).toHaveBeenCalledWith(1)

    // 只剩一个时不再渲染删除按钮
    w.vm.personas = [{ id: 9, name: '唯一', prompt: 'x' }]
    await w.vm.$nextTick()
    expect(w.find('[data-test="persona-delete"]').exists()).toBe(false)
    delSpy.mockRestore()
  })

  it('保存校验：名称/提示词为空不发请求', async () => {
    const { endpoints } = await import('@/api.js')
    routeFetch([{ match: '/stream/pet/personas', data: PERSONAS }, ...BASE_ROUTES()])
    const updSpy = vi.spyOn(endpoints, 'updatePetPersona')
    const createSpy = vi.spyOn(endpoints, 'createPetPersona')
    const w = mountPage()
    await tick()
    w.vm.tab = 'settings'
    await w.vm.$nextTick()

    await w.find('[data-test="persona-name-input"]').setValue('   ')
    await w.find('[data-test="persona-save"]').trigger('click')
    await tick()
    expect(updSpy).not.toHaveBeenCalled()

    await w.find('[data-test="persona-name-input"]').setValue('有新名字')
    await w.find('[data-test="persona-prompt-input"]').setValue('  ')
    await w.find('[data-test="persona-save"]').trigger('click')
    await tick()
    expect(updSpy).not.toHaveBeenCalled()

    // 新建模式同样校验，且不会误发 create
    await w.find('[data-test="persona-add"]').trigger('click')
    await w.find('[data-test="persona-save"]').trigger('click')
    await tick()
    expect(createSpy).not.toHaveBeenCalled()
    updSpy.mockRestore()
    createSpy.mockRestore()
  })

  it('未保存修改时切换人设：取消则保留草稿，确认才切换', async () => {
    const { resolveDialog } = await import('@/composables/useDialog.js')
    routeFetch([{ match: '/stream/pet/personas', data: PERSONAS }, ...BASE_ROUTES()])
    const w = mountPage()
    await tick()
    w.vm.tab = 'settings'
    await w.vm.$nextTick()

    await w.find('[data-test="persona-name-input"]').setValue('改了一半')
    await w.findAll('[data-test="persona-item"]')[1].trigger('click')
    await tick()
    expect(w.vm.editingPersonaId).toBe(1)             // 等确认，先不切
    resolveDialog(false)
    await tick()
    expect(w.vm.editingPersonaId).toBe(1)
    expect(w.vm.personaNameDraft).toBe('改了一半')     // 草稿没丢

    await w.findAll('[data-test="persona-item"]')[1].trigger('click')
    await tick()
    resolveDialog(true)
    await tick()
    expect(w.vm.editingPersonaId).toBe(2)
    expect(w.vm.personaNameDraft).toBe('猫娘')
  })

  it('删除作用于「正在编辑」的人设，而不是当前启用的人设', async () => {
    const { resolveDialog } = await import('@/composables/useDialog.js')
    const { endpoints } = await import('@/api.js')
    routeFetch([{ match: '/stream/pet/personas', data: PERSONAS }, ...BASE_ROUTES()])
    const delSpy = vi.spyOn(endpoints, 'deletePetPersona').mockResolvedValue({ success: true })
    const w = mountPage()
    await tick()
    w.vm.tab = 'settings'
    await w.vm.$nextTick()

    await w.findAll('[data-test="persona-item"]')[1].trigger('click')
    await tick()
    await w.find('[data-test="persona-delete"]').trigger('click')
    await tick()
    resolveDialog(true)
    await tick()
    expect(delSpy).toHaveBeenCalledWith(2)
    delSpy.mockRestore()
  })

  it('气泡不展示 <say> 标记（只去掉标签，保留独白）', async () => {
    routeFetch([
      { match: '/stream/pet/history', data: { data: { items: [
        { role: 'assistant', content: '（有点困）<say>我先眯一会儿</say>' },
      ] } } },
      ...BASE_ROUTES(),
    ])
    const w = mountPage()
    await tick()
    await w.vm.$nextTick()
    expect(w.text()).toContain('我先眯一会儿')
    expect(w.text()).toContain('有点困')
    expect(w.text()).not.toContain('<say>')
  })

  it('实时监听失败：展示可读错误，而不是假装在听', async () => {
    routeFetch([
      {
        match: '/stream/pet/voice/status',
        data: { data: { running: false, state: 'idle', tts_backend: 'say', last_error: '麦克风打开失败: 无设备' } },
      },
      ...BASE_ROUTES(),
    ])
    const w = mountPage()
    await tick()
    w.vm.tab = 'settings'
    await w.vm.$nextTick()
    expect(w.find('[data-test="voice-state"]').text()).toBe('未监听')
    expect(w.text()).toContain('麦克风打开失败: 无设备')
  })

  it('实时监听状态：展示麦克风状态与 TTS 后端', async () => {
    routeFetch([
      { match: '/stream/pet/voice/status', data: { data: { running: true, state: 'listening', tts_backend: 'piper', pending: 2, cooldown: 5 } } },
      ...BASE_ROUTES(),
    ])
    const w = mountPage()
    await tick()
    w.vm.tab = 'settings'
    await w.vm.$nextTick()
    expect(w.find('[data-test="voice-state"]').text()).toBe('正在听')
    expect(w.text()).toContain('piper')
    expect(w.text()).toContain('待唤醒 2 段')
  })

  it('防多个思考中窗口：工具调用/历史空消息/并发自动思考时页面最多只出现 1 个思考中', async () => {
    routeFetch([
      {
        match: '/stream/pet/history',
        data: { data: { items: [
          { id: 1, role: 'user', content: '之前的话' },
          { id: 2, role: 'assistant', content: '' }, // 历史空助手消息也不得在 sending 时亮起“思考中”
        ] } },
      },
      ...BASE_ROUTES(),
    ])
    const w = mountPage()
    await tick()

    // 构造可控逐帧 SSE，检查每个阶段 DOM 中 .pet-waiting 的数量
    const enc = new TextEncoder()
    let ctrl
    let chatCallCount = 0
    const prevFetch = globalThis.fetch
    globalThis.fetch = async (url, init) => {
      if (String(url).includes('/stream/pet/chat')) {
        chatCallCount++
        const body = new ReadableStream({ start(c) { ctrl = c } })
        return { ok: true, status: 200, body }
      }
      return prevFetch(url, init)
    }

    w.vm.input = '帮我查一下'
    const sendPromise = w.vm.send()
    await tick()

    // 阶段 1：刚发出请求，仅当前末尾占位气泡显示 1 个“思考中…”，历史空消息不显示
    expect(w.findAll('.pet-waiting').length).toBe(1)

    // 阶段 1.5：发送中再次触发自动思考 send('')，应被防重护栏直接忽略
    await w.vm.send('')
    await tick()
    expect(chatCallCount).toBe(1)
    expect(w.findAll('.pet-waiting').length).toBe(1)

    // 阶段 2：连续发出 2 个 tool_call，旧空占位应被清理，工具卡片本身不显示“思考中…”
    ctrl.enqueue(enc.encode('event: tool\r\ndata: {"tool":{"event":"tool_call","call_id":"c1","name":"web_search","args":{"q":"a"}}}\r\n\r\n'))
    ctrl.enqueue(enc.encode('event: tool\r\ndata: {"tool":{"event":"tool_call","call_id":"c2","name":"calc","args":{"expr":"1+1"}}}\r\n\r\n'))
    await tick()
    expect(w.findAll('.pet-waiting').length).toBe(0)

    // 阶段 3：第一个工具完成、第二个仍在运行 → 仍不重复显示“思考中…”
    ctrl.enqueue(enc.encode('event: tool\r\ndata: {"tool":{"event":"tool_result","call_id":"c1","status":"ok","preview":"ok1"}}\r\n\r\n'))
    await tick()
    expect(w.findAll('.pet-waiting').length).toBe(0)

    // 阶段 4：全部工具完成、等待模型总结 → 仅底部出现 1 个“思考中…”
    ctrl.enqueue(enc.encode('event: tool\r\ndata: {"tool":{"event":"tool_result","call_id":"c2","status":"ok","preview":"2"}}\r\n\r\n'))
    await tick()
    expect(w.findAll('.pet-waiting').length).toBe(1)

    // 阶段 5：工具后收到思考片段和正文 → 落入新的独立助手气泡（不污染 ToolCard，也不出现 "undefined"）
    ctrl.enqueue(enc.encode('event: thinking\r\ndata: {"chunk":"整理结果"}\r\n\r\n'))
    await tick()
    expect(w.findAll('.pet-waiting').length).toBe(0)
    ctrl.enqueue(enc.encode('event: token\r\ndata: {"token":"查好了"}\r\n\r\n'))
    ctrl.enqueue(enc.encode('event: round_complete\r\ndata: {"round_complete":true}\r\n\r\n'))
    ctrl.enqueue(enc.encode('event: done\r\ndata: {"audio_url":""}\r\n\r\n'))
    ctrl.close()
    await sendPromise
    await tick()

    expect(w.findAll('.pet-waiting').length).toBe(0)
    expect(w.text()).not.toContain('undefined')
  })

  it('停止发送（AbortError）会清理遗留的空白思考占位气泡', async () => {
    routeFetch(BASE_ROUTES())
    const w = mountPage()
    await tick()
    let resolveAbort
    const aborted = new Promise((r) => { resolveAbort = r })
    const prevFetch = globalThis.fetch
    globalThis.fetch = async (url, init) => {
      if (String(url).includes('/stream/pet/chat')) {
        const body = new ReadableStream({
          start(c) {
            aborted.then(() => c.error(new DOMException('Aborted', 'AbortError')))
          },
        })
        init.signal.addEventListener('abort', () => resolveAbort())
        return { ok: true, status: 200, body }
      }
      return prevFetch(url, init)
    }

    w.vm.input = '测试取消'
    const p = w.vm.send()
    await tick()
    expect(w.findAll('.pet-waiting').length).toBe(1)
    w.vm.stopSend()
    await p
    await tick()

    expect(w.vm.sending).toBe(false)
    expect(w.findAll('.pet-waiting').length).toBe(0)
    // 只剩用户消息，没有空白 assistant 气泡残留
    expect(w.vm.messages.map((m) => m.role)).toEqual(['user'])
  })

  it('休眠期间（event: sleep）清理空占位气泡且不再显示“思考中…”', async () => {
    routeFetch(BASE_ROUTES())
    const w = mountPage()
    await tick()
    const enc = new TextEncoder()
    let ctrl
    const prevFetch = globalThis.fetch
    globalThis.fetch = async (url, init) => {
      if (String(url).includes('/stream/pet/chat')) {
        const body = new ReadableStream({ start(c) { ctrl = c } })
        return { ok: true, status: 200, body }
      }
      return prevFetch(url, init)
    }

    const p = w.vm.send('') // 后台主动思考流
    await tick()
    ctrl.enqueue(enc.encode('event: token\r\ndata: {"token":"我先歇会"}\r\n\r\n'))
    ctrl.enqueue(enc.encode('event: round_complete\r\ndata: {"round_complete":true}\r\n\r\n'))
    await tick()
    // round_complete 后未进休眠前会有等待占位
    expect(w.findAll('.pet-waiting').length).toBe(1)

    // 后端进入轮间休眠 → 必须隐藏“思考中…”并清理尾部空占位气泡
    ctrl.enqueue(enc.encode('event: sleep\r\ndata: {"sleeping":true,"seconds":30,"reason":"正常"}\r\n\r\n'))
    await tick()
    expect(w.findAll('.pet-waiting').length).toBe(0)

    // 唤醒并开始新一轮输出 → 恢复正常渲染
    ctrl.enqueue(enc.encode('event: sleep\r\ndata: {"sleeping":false,"seconds":0}\r\n\r\n'))
    ctrl.enqueue(enc.encode('event: token\r\ndata: {"token":"醒啦"}\r\n\r\n'))
    await tick()
    expect(w.text()).toContain('醒啦')
    ctrl.enqueue(enc.encode('event: done\r\ndata: {"audio_url":""}\r\n\r\n'))
    ctrl.close()
    await p
    await tick()
  })

  it('后台主动思考/休眠期间用户发消息会立即中断后台流并发出（不卡死在排队）', async () => {
    routeFetch(BASE_ROUTES())
    const w = mountPage()
    await tick()
    const enc = new TextEncoder()
    const chatBodies = []
    let bgCtrl
    const prevFetch = globalThis.fetch
    globalThis.fetch = async (url, init) => {
      if (String(url).includes('/stream/pet/chat')) {
        const parsed = JSON.parse(init?.body || '{}')
        chatBodies.push(parsed.text)
        if (parsed.text === '') {
          // 永不主动关闭的后台主动思考流
          const body = new ReadableStream({ start(c) { bgCtrl = c } })
          init.signal.addEventListener('abort', () => bgCtrl.error(new DOMException('Aborted', 'AbortError')))
          return { ok: true, status: 200, body }
        }
        // 用户消息流：立即回复并结束
        const body = new ReadableStream({
          start(c) {
            c.enqueue(enc.encode('event: token\r\ndata: {"token":"收到你的消息啦"}\r\n\r\n'))
            c.enqueue(enc.encode('event: done\r\ndata: {"audio_url":""}\r\n\r\n'))
            c.close()
          },
        })
        return { ok: true, status: 200, body }
      }
      if (String(url).includes('/stream/pet/history') && chatBodies.includes('你好桌宠')) {
        const data = { data: { items: [
          { id: 'u1', role: 'user', content: '你好桌宠' },
          { id: 'a1', role: 'assistant', content: '收到你的消息啦' },
        ] } }
        return { ok: true, status: 200, json: async () => data, text: async () => JSON.stringify(data) }
      }
      return prevFetch(url, init)
    }

    const bgPromise = w.vm.send('')
    await tick()
    bgCtrl.enqueue(enc.encode('event: sleep\r\ndata: {"sleeping":true,"seconds":60}\r\n\r\n'))
    await tick()

    // 此时用户发消息：不应卡在“消息正在排队”，必须立刻中断后台流并发出
    w.vm.input = '你好桌宠'
    await w.vm.send()
    await bgPromise
    await tick()

    expect(chatBodies).toEqual(['', '你好桌宠'])
    expect(w.text()).toContain('你好桌宠')
    expect(w.text()).toContain('收到你的消息啦')
  })

  it('未录主人声纹或未开实时语音时点击全双工按钮只做前置引导，不误报麦克风故障', async () => {
    routeFetch(BASE_ROUTES())
    const w = mountPage()
    await tick()
    const btn = w.find('[data-test="full-duplex-voice"]')
    await btn.trigger('click')
    await tick()
    // 应弹出引导提示而非 "麦克风不可用：[object Event]"
    expect(w.vm.voiceFullDuplex).toBe(false)
  })

  it('语音总开关关闭时自动朗读与后台主动思考发声开关置灰禁用', async () => {
    routeFetch([
      { match: '/stream/pet/history', data: { data: { items: [] } } },
      { match: '/stream/pet/config', data: { data: { voice_enabled: false, auto_speak: true, proactive_speak: true } } },
      { match: '/stream/pet/memory', data: { data: { items: [] } } },
    ])
    const w = mountPage()
    await tick()
    w.vm.tab = 'settings'
    await w.vm.$nextTick()
    expect(w.find('[data-test="auto-speak-toggle"]').attributes('disabled')).toBeDefined()
    expect(w.find('[data-test="proactive-speak-toggle"]').attributes('disabled')).toBeDefined()

    w.vm.cfg.voice_enabled = true
    await w.vm.$nextTick()
    expect(w.find('[data-test="auto-speak-toggle"]').attributes('disabled')).toBeUndefined()
    expect(w.find('[data-test="proactive-speak-toggle"]').attributes('disabled')).toBeUndefined()
  })
})

// 供拦截 chat 的测试复用的路由分发器（data 支持函数形式，参数 (url, init)）
function routeFetchFrom(routes) {
  return async (url, init) => {
    const u = String(url)
    for (const r of routes) {
      if (u.includes(r.match)) {
        const data = typeof r.data === 'function' ? await r.data(u, init) : r.data
        return { ok: true, status: 200, json: async () => data, text: async () => JSON.stringify(data) }
      }
    }
    return { ok: true, status: 200, json: async () => ({}), text: async () => '' }
  }
}
