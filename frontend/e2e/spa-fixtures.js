/**
 * 完整 SPA Playwright E2E 公共 mock 夹具：
 * 通过 page.route() 拦截 /api/** 与 /backend-port，并注入轻量可控 WebSocket，
 * 无需启动真实后端即可在真实 Chromium + 真实 CSS 引擎下运行完整 Vue SPA。
 */

export const DEFAULT_SESSIONS = [
  {
    session_id: 'sess-alpha',
    title: '架构评审讨论',
    created_at: '2026-12-20T10:00:00Z',
    last_active: '2026-12-26T10:00:00Z',
    message_count: 2,
    is_main: true,
  },
  {
    session_id: 'sess-beta',
    title: '前端性能优化',
    created_at: '2026-12-21T11:00:00Z',
    last_active: '2026-12-25T11:00:00Z',
    message_count: 1,
    is_main: false,
  },
]

export const DEFAULT_MESSAGES = {
  'sess-alpha': [
    {
      role: 'user',
      content: '看看这张架构截图',
      timestamp: '2026-12-26T09:59:00Z',
      images: [
        'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==',
      ],
    },
    {
      role: 'assistant',
      content: '已收到架构截图，分层结构清晰。',
      timestamp: '2026-12-26T10:00:00Z',
    },
  ],
  'sess-beta': [
    {
      role: 'user',
      content: '如何优化首屏渲染？',
      timestamp: '2026-12-25T11:00:00Z',
    },
  ],
}

export const DEFAULT_GRAPH = {
  nodes: [
    { id: 'user', label: '用户', tier: 'user', count: 2 },
    { id: 'large', label: '总指挥', tier: 'large', count: 3 },
    { id: 'sup-1', label: '前端主管', tier: 'supervisor', count: 2 },
    { id: 'exp-1', label: 'Vue 专家', tier: 'expert', count: 4 },
  ],
  edges: [
    { from: 'user', to: 'large', type: '呼唤' },
    { from: 'large', to: 'sup-1', type: '呼唤' },
    { from: 'sup-1', to: 'exp-1', type: '呼唤' },
    { from: 'exp-1', to: 'sup-1', type: '回复' },
  ],
}

export const DEFAULT_TOOLS = {
  tools: {
    read_file: { description: '读取本地文件' },
    run_shell: { description: '执行命令' },
  },
  by_source: { builtin: ['read_file', 'run_shell'] },
}

export const DEFAULT_TOOL_INFOS = {
  read_file: {
    name: 'read_file',
    description: '读取本地文件内容',
    source: 'builtin',
    params: {
      path: { type: 'string', required: true, description: '目标文件路径' },
      limit: { type: 'number', required: false, description: '最大行数' },
    },
  },
  run_shell: {
    name: 'run_shell',
    description: '执行命令',
    source: 'builtin',
    params: {
      command: { type: 'string', required: true, description: '要执行的命令' },
    },
  },
}

export async function setupSpaMocks(page, options = {}) {
  const {
    legalAccepted = true,
    sensitiveDismissed = true,
    requiresSetup = false,
    sessions = DEFAULT_SESSIONS,
    messagesBySession = DEFAULT_MESSAGES,
    graphData = DEFAULT_GRAPH,
    toolsData = DEFAULT_TOOLS,
    toolInfos = DEFAULT_TOOL_INFOS,
    onToolCall = null,
    onSendChat = null,
  } = options

  // 初始化 localStorage 与轻量 WebSocket 桩（避免连接不存在的 8080 WS 报错）
  await page.addInitScript(({ legalAccepted, sensitiveDismissed }) => {
    try {
      if (legalAccepted) {
        localStorage.setItem('cortex_legal_accepted_v1', '1')
      } else {
        localStorage.removeItem('cortex_legal_accepted_v1')
      }
      if (sensitiveDismissed) {
        localStorage.setItem('cortex_sensitive_setup_prompted_v1', '1')
      } else {
        localStorage.removeItem('cortex_sensitive_setup_prompted_v1')
      }
      localStorage.setItem('cortex_locale', 'zh')
    } catch {}

    window.__spaMockWs = []
    class MockWebSocket {
      static CONNECTING = 0
      static OPEN = 1
      static CLOSING = 2
      static CLOSED = 3
      constructor(url) {
        this.url = url
        this.readyState = 1
        this.sent = []
        this.onopen = null
        this.onmessage = null
        this.onclose = null
        this.onerror = null
        window.__spaMockWs.push(this)
        setTimeout(() => {
          if (typeof this.onopen === 'function') this.onopen(new Event('open'))
        }, 10)
      }
      send(data) {
        this.sent.push(data)
      }
      close() {
        this.readyState = 3
        if (typeof this.onclose === 'function') this.onclose(new Event('close'))
      }
    }
    window.WebSocket = MockWebSocket
  }, { legalAccepted, sensitiveDismissed })

  await page.route('**/backend-port', (route) => {
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ port: 8080 }),
    })
  })

  await page.route('**/api/**', async (route) => {
    const req = route.request()
    const url = new URL(req.url())
    const path = url.pathname.replace(/^\/api/, '') || '/'
    const method = req.method()

    const ok = (data, status = 200) =>
      route.fulfill({
        status,
        contentType: 'application/json',
        body: JSON.stringify({ success: status < 400, data }),
      })

    if (path === '/health') {
      return ok({ status: 'healthy', version: '0.2.4', checks: { api: 'ok', db: 'ok' } })
    }
    if (path === '/' || path === '') {
      return ok({ name: 'CortexAgent', version: '0.2.4' })
    }
    if (path === '/legal') {
      return ok({ content: '# 法律声明\n\n本软件为纯本地开源工具，仅在本地运行。' })
    }
    if (path === '/config/client-session') {
      return ok({ token: 'mock-session-token' })
    }
    if (path === '/config' && method === 'GET') {
      return ok({
        EXECUTION_MODE: 'edit',
        APP_ENV: 'dev',
        LOG_LEVEL: 'INFO',
        LARGE_MODEL_NAME: 'mock-large',
        DESKTOP_PET_ENABLED: false,
      })
    }
    if (path === '/config' && (method === 'PUT' || method === 'POST' || method === 'PATCH')) {
      return ok({ updated: true })
    }
    if (path === '/setup/sensitive/status') {
      return ok({
        requires_setup: requiresSetup,
        credentials: { large_model_configured: !requiresSetup },
        voice: { owner_configured: false, always_on_allowed: false, effective_mode: 'manual' },
        permissions: { accessibility: { state: 'granted' }, microphone: { state: 'granted' } },
      })
    }
    if (path === '/stream/sessions' && method === 'GET') {
      return ok(sessions)
    }
    if (path === '/stream/sessions' && method === 'POST') {
      const created = {
        session_id: 'sess-new-' + Date.now(),
        title: '新会话',
        created_at: new Date().toISOString(),
        last_active: new Date().toISOString(),
        message_count: 0,
      }
      return ok(created)
    }
    const msgMatch = path.match(/^\/stream\/session\/([^/]+)\/messages$/)
    if (msgMatch) {
      const sid = decodeURIComponent(msgMatch[1])
      return ok({ messages: messagesBySession[sid] || [] })
    }
    const graphMatch = path.match(/^\/stream\/session\/([^/]+)\/graph$/)
    if (graphMatch) {
      return ok({ graph: graphData })
    }
    if (path === '/stream/chat' || path === '/stream/send') {
      if (onSendChat) {
        const res = await onSendChat(req)
        return route.fulfill({
          status: res.status || 200,
          contentType: 'application/json',
          body: JSON.stringify(res.body || { success: true, data: {} }),
        })
      }
      return ok({ reply: '收到' })
    }
    if (path === '/tools' || path === '/management/tools') {
      return ok(toolsData)
    }
    if (path === '/tools/events' || path === '/management/tools/events') {
      return ok({ events: [] })
    }
    const toolInfoMatch = path.match(/^\/(?:management\/)?tools\/([^/]+)$/)
    if (toolInfoMatch && method === 'GET') {
      const name = decodeURIComponent(toolInfoMatch[1])
      return ok(toolInfos[name] || { name, description: name, params: {} })
    }
    if (path.endsWith('/call') && path.includes('/tools')) {
      if (onToolCall) onToolCall(req)
      return ok({ result: 'executed' })
    }
    if (path.startsWith('/stream/pet/skydive/status') || path === '/skydive/status') {
      return ok({ active: false, loop_running: false, session: null, task_plan: null, audit: [] })
    }
    if (path.includes('/security')) {
      return ok({ rules: [], events: [], policy: {}, pending: [], stats: {} })
    }
    if (path.includes('/memory')) {
      return ok({ events: [], items: [], total: 0, stats: { event_count: 0, faiss_vectors: 0 } })
    }
    if (path.includes('/tasks') || path.includes('/scheduled')) {
      return ok({ tasks: [] })
    }
    if (path.includes('/skills')) {
      return ok({ skills: [] })
    }
    if (path.includes('/modules')) {
      return ok({ modules: [], total: 0 })
    }
    if (path.includes('/attention')) {
      return ok({ status: 'healthy' })
    }
    if (path.includes('/management/')) {
      return ok({ status: 'healthy', items: [], records: [], sessions })
    }
    return ok({})
  })
}
