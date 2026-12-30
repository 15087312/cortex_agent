// ── 统一 API 封装 ──
// 合并自 api/client.js + api/endpoints.js + api/cortex.js

import { useToastStore } from '@/stores/toast.js'

const BASE = '/api'

let _memKey = null
let _initialized = false

// 链路追踪：每次请求附带 X-Trace-Id / X-Request-Seq（与 js/api.js 对齐）
let _traceId = (typeof crypto !== 'undefined' && crypto.randomUUID)
  ? crypto.randomUUID()
  : ('t' + Date.now() + Math.random().toString(36).slice(2))
let _traceSeq = 0

function _init() {
  if (_initialized) return
  _initialized = true
  // API Key 仅存内存，不落 localStorage/sessionStorage（安全：避免 XSS 窃取持久化密钥）。
  // 刷新/重启后由 autoDetectApiKey() 从 /config/client-session 自动拉取短期本机会话。
  // 注意：不重置 _memKey——若调用方已通过 setApiKey 设置过 key（如启动时），
  // 首次惰性初始化不得覆盖它。
}

function _headers() {
  _init()
  _traceSeq++
  const h = {
    'Content-Type': 'application/json',
    'X-Trace-Id': _traceId,
    'X-Request-Seq': String(_traceSeq),
  }
  if (_memKey) h['X-API-Key'] = _memKey
  return h
}

// ═══════════════════════════════════════════
// API key 自动检测 — 从后端 /config/client-session 拉取，免手动录入
// ═══════════════════════════════════════════

let _autoDetectPromise = null

/**
 * 启动时调用：若本地无 key，则从后端自动拉取（仅本机同源代理可换取短期凭证）。
 * 幂等：并发调用共享同一个 Promise。返回最终生效的 key（可能为空串）。
 */
export async function autoDetectApiKey() {
  _init()
  if (_memKey) return _memKey
  if (!_autoDetectPromise) {
    _autoDetectPromise = (async () => {
      try {
        const r = await fetch(BASE + '/config/client-session', { method: 'POST', cache: 'no-store' })
        if (!r.ok) throw new Error('HTTP ' + r.status)
        const j = await r.json()
        const k = (j?.data?.session_token) || ''
        if (k) {
          setApiKey(k)
          if (j.data.expires_in) {
            setTimeout(() => {
              if (_memKey !== k) return
              _memKey = _autoDetectPromise = null
              watchApiKey()
            }, Math.max(1, j.data.expires_in - 60) * 1000)
          }
        } else {
          // 返回空 token 时不缓存，允许后续重试拉取
          _autoDetectPromise = null
        }
        return k
      } catch (err) {
        // 失败不缓存（后端启动慢时首次可能失败），下次调用自动重试
        _autoDetectPromise = null
        return ''
      }
    })()
  }
  return _autoDetectPromise
}

// ═══════════════════════════════════════════
// 全局请求（统一后端 :8080，经 vite /api 代理剥前缀 → /stream/*）
// ═══════════════════════════════════════════

let _lastAuthToastAt = 0

export async function request(method, path, body, signal) {
  // 启动竞态防护：若 main.js 已触发 autoDetectApiKey() 且尚未拿到 key，先等待其完成再发首屏请求
  if (!_memKey && _autoDetectPromise) {
    try { await _autoDetectPromise } catch {}
  }

  const _doFetch = () => {
    const opts = { method, headers: _headers() }
    if (body !== undefined) opts.body = JSON.stringify(body)
    if (signal) opts.signal = signal
    return fetch(BASE + path, opts)
  }

  let r = await _doFetch()
  // 若首屏/过期会话撞上 401，尝试重新向本机 /config/client-session 换取一次短期凭证并自动重试
  if (r.status === 401 && !(signal && signal.aborted)) {
    const prevKey = _memKey
    _memKey = null
    _autoDetectPromise = null
    const freshKey = await autoDetectApiKey()
    if (freshKey && freshKey !== prevKey) {
      r = await _doFetch()
    }
  }

  if (!r.ok) {
    const e = { status: r.status }
    try { e.body = await r.json() } catch { e.body = await r.text() }
    if (r.status === 401 || r.status === 403) {
      const now = Date.now()
      if (now - _lastAuthToastAt >= 3000) {
        _lastAuthToastAt = now
        try {
          const { useToastStore } = await import('@/stores/toast.js')
          const { useI18n } = await import('@/i18n/init.js')
          useToastStore().show(useI18n().global.t('app.needApiKey'), 'error')
        } catch {}
      }
    }
    throw e
  }
  return await r.json()
}

export function formatApiError(err, fallback = '') {
  if (!err) return fallback
  if (typeof err === 'string') return err
  const bodyMsg =
    err?.body?.error?.message ||
    err?.body?.message ||
    err?.body?.detail ||
    (typeof err?.body === 'string' && err.body.trim() ? err.body.trim() : '')
  if (bodyMsg) return String(bodyMsg)
  if (err?.message && err.message !== '[object Object]') return String(err.message)
  if (err?.status) return `HTTP ${err.status}`
  return fallback
}

export function createController() {
  const controller = new AbortController()
  return {
    signal: controller.signal,
    abort: (reason) => controller.abort(reason || 'component unmounted'),
  }
}

export function getApiKey() {
  _init()
  return _memKey || ''
}

export function setApiKey(k) {
  // 仅内存持有；刷新页面后由 autoDetectApiKey() 自动恢复，无需持久化
  _memKey = k || null
}

/**
 * 后台持续探测 API key，直到拿到或达到最大次数。
 *
 * 快速启动（--qt）下窗口先于后端就绪打开，main.js 首次 autoDetectApiKey() 可能在
 * 后端 /config/client-session 还没起来时失败。此函数用退避重试，确保后端就绪后 key 最终
 * 落到内存（getApiKey() 可见），让后续 WS 连接带上正确 key。不阻塞页面渲染。
 */
export function watchApiKey(maxAttempts = 12) {
  let attempt = 0
  const tick = async () => {
    if (_memKey) return
    try {
      const k = await autoDetectApiKey()
      if (k) return
    } catch {}
    if (attempt++ >= maxAttempts) return
    setTimeout(tick, 1000)  // 每秒重试，累计约 12s，覆盖后端启动窗口
  }
  tick()
}

// ═══════════════════════════════════════════
// Cortex 会话 API → chat_gateway /stream/* 端点（统一后端 :8080）
// ═══════════════════════════════════════════

// ═══════════════════════════════════════════
// 端点
// ═══════════════════════════════════════════

export const endpoints = {
  get: (path, signal) => request('GET', path, undefined, signal),

  health: (signal) => request('GET', '/health', undefined, signal),
  latestVersion: (signal) => request('GET', '/system/latest-version', undefined, signal),
  doctor: (signal) => request('GET', '/system/doctor', undefined, signal),
  licenses: (signal) => request('GET', '/system/licenses', undefined, signal),
  legal: (signal) => request('GET', '/system/legal', undefined, signal),
  clearTodos: (sessionId) => request('DELETE', '/management/todos?session_id=' + encodeURIComponent(sessionId || '')),
  dashboard: (signal) => request('GET', '/management/dashboard', undefined, signal),
  modules: (signal) => request('GET', '/management/modules', undefined, signal),
  moduleCount: (signal) => request('GET', '/management/modules?count_only=true', undefined, signal),
  refreshModule: (n, signal) => request('POST', '/management/modules/' + encodeURIComponent(n) + '/refresh', undefined, signal),

  memoryEvents: (limit, type, keyword, signal) => {
    let p = '/management/memory/events?limit=' + (limit || 50)
    if (type) p += '&type=' + encodeURIComponent(type)
    if (keyword) p += '&keyword=' + encodeURIComponent(keyword)
    return request('GET', p, undefined, signal)
  },
  memoryEvent: (id, signal) => request('GET', '/management/memory/events/' + encodeURIComponent(id), undefined, signal),
  createMemoryEvent: (d, signal) => {
    const p = new URLSearchParams()
    if (d.fact) p.set('fact', d.fact)
    if (d.keywords) p.set('keywords', d.keywords)
    if (d.importance != null) p.set('importance', d.importance)
    if (d.event_type) p.set('event_type', d.event_type)
    if (d.thought) p.set('thought', d.thought)
    if (d.lesson) p.set('lesson', d.lesson)
    return request('POST', '/management/memory/events?' + p.toString(), undefined, signal)
  },
  deleteMemoryEvent: (id, signal) => request('DELETE', '/management/memory/events/' + encodeURIComponent(id), undefined, signal),
  installVoiceDeps: () => request('POST', '/management/install-voice-deps'),
  startInstallTask: (components) => request('POST', '/management/install-tasks', { components }),
  listInstallTasks: (signal) => request('GET', '/management/install-tasks', undefined, signal),
  getInstallTask: (taskId, signal) => request('GET', '/management/install-tasks/' + encodeURIComponent(taskId), undefined, signal),
  cancelInstallTask: (taskId) => request('POST', '/management/install-tasks/' + encodeURIComponent(taskId) + '/cancel', {}),
  streamInstallTask: async (taskId, onProgress, signal) => {
    const r = await fetch(BASE + '/management/install-tasks/' + encodeURIComponent(taskId) + '/stream', {
      method: 'GET',
      headers: {
        Accept: 'text/event-stream',
        ...(_memKey ? { 'X-API-Key': _memKey } : {}),
      },
      signal,
    })
    if (!r.ok || !r.body) throw new Error('HTTP ' + r.status)
    const reader = r.body.getReader()
    const decoder = new TextDecoder()
    let buf = ''
    while (true) {
      const { value, done } = await reader.read()
      if (done) break
      buf += decoder.decode(value, { stream: true })
      const frames = buf.split('\n\n')
      buf = frames.pop() || ''
      for (const frame of frames) {
        for (const line of frame.split('\n')) {
          if (line.startsWith('data:')) {
            const payload = line.slice(5).trim()
            if (!payload) continue
            try { onProgress(JSON.parse(payload)) } catch {}
          }
        }
      }
    }
  },
  visionModels: (signal) => request('GET', '/management/vision-models', undefined, signal),
  pickFolder: (initialDir = '', prompt = '', signal) => request('POST', '/management/pick-folder', { initial_dir: initialDir, prompt }, signal),
  clearMemory: (signal) => request('POST', '/management/memory/clear', undefined, signal),

  causalGraph: (t, signal) => request('GET', '/management/causal-graph' + (t ? '?time_window=' + encodeURIComponent(t) : ''), undefined, signal),
  causalNode: (id, signal) => request('GET', '/management/causal-graph/' + encodeURIComponent(id), undefined, signal),
  causalTree: (id, d, signal) => request('GET', '/management/causal-graph/tree/' + encodeURIComponent(id) + '?depth=' + (d || 3), undefined, signal),

  tools: (s, signal) => request('GET', '/tools/' + (s ? '?source=' + encodeURIComponent(s) : ''), undefined, signal),
  toolInfo: (n, signal) => request('GET', '/tools/info/' + encodeURIComponent(n), undefined, signal),
  callTool: (n, p, signal) => request('POST', '/tools/call', { tool_name: n, params: p || {} }, signal),
  toolEvents: (l, signal) => request('GET', '/tools/events?limit=' + (l || 50), undefined, signal),
  setToolEnabled: (n, enabled, signal) => request('PUT', '/tools/enabled/' + encodeURIComponent(n), { enabled: !!enabled }, signal),

  // ── 插件管理（自制插件 HTTP 门面默认关闭，由 PLUGIN_AUTHORING_HTTP_ENABLED 控制）──
  loadedPlugins: (signal) => request('GET', '/tools/plugins/loaded', undefined, signal),
  authoredPlugins: (signal) => request('GET', '/plugins/authored', undefined, signal),
  authoredPlugin: (name, signal) => request('GET', '/plugins/authored/' + encodeURIComponent(name), undefined, signal),
  submitAuthoredPlugin: (payload, signal) => request('POST', '/plugins/authored', payload, signal),
  deleteAuthoredPlugin: (name, forget = true, signal) => request('DELETE', '/plugins/authored/' + encodeURIComponent(name) + '?forget=' + (forget ? 'true' : 'false'), undefined, signal),

  securityStatus: (signal) => request('GET', '/security/status', undefined, signal),
  reportGrants: (signal) => request('GET', '/security/report-grants', undefined, signal),
  issueReportGrant: (scope, signal) => request('POST', '/security/report-grants', scope, signal),
  revokeReportGrant: (id, signal) => request('DELETE', '/security/report-grants/' + encodeURIComponent(id), undefined, signal),
  securityAudit: (l, signal) => request('GET', '/security/audit?limit=' + (l || 50), undefined, signal),
  setSecuritySwitch: (l, e, signal) => request('POST', '/security/switch?level=' + encodeURIComponent(l) + '&enable=' + e, undefined, signal),

  config: (signal) => request('GET', '/config', undefined, signal),
  updateConfig: (k, v, signal) => request('PUT', '/config/' + encodeURIComponent(k), { value: v }, signal),

  // ── Risk 多轮讨论模式 ──
  riskConfig: (signal) => request('GET', '/config/risk', undefined, signal),
  updateRiskConfig: (settings, expectedVersion, signal) =>
    request('PUT', '/config/risk', { expected_version: expectedVersion, settings }, signal),
  riskRuns: (sessionId, limit = 50, signal) =>
    request('GET', '/stream/risk/' + encodeURIComponent(sessionId) + '/runs?limit=' + (limit || 50), undefined, signal),
  riskRunDetail: (sessionId, runId, signal) =>
    request('GET', '/stream/risk/' + encodeURIComponent(sessionId) + '/runs/' + encodeURIComponent(runId), undefined, signal),
  riskBoard: (sessionId, runId, { afterSeq = 0, beforeSeq = null, limit = 50 } = {}, signal) => {
    let p = '/stream/risk/' + encodeURIComponent(sessionId) + '/runs/' + encodeURIComponent(runId)
      + '/board?after_seq=' + (afterSeq || 0) + '&limit=' + (limit || 50)
    if (beforeSeq != null) p += '&before_seq=' + encodeURIComponent(beforeSeq)
    return request('GET', p, undefined, signal)
  },
  // ── Risk 双人私聊只读观察窗（短期内存凭证 + no-store，严禁持久化 token） ──
  riskViewGrant: async (sessionId, runId, windowId, signal) => {
    const r = await fetch(BASE + '/risk-view/' + encodeURIComponent(sessionId) + '/' + encodeURIComponent(runId) + '/grant', {
      method: 'POST',
      cache: 'no-store',
      headers: { ..._headers(), 'X-Risk-Window-Id': String(windowId || 'default') },
      signal,
    })
    const body = await r.json().catch(() => ({}))
    if (!r.ok) { const e = { status: r.status, body }; throw e }
    return body
  },
  riskViewRevoke: (sessionId, runId, token, windowId) =>
    fetch(BASE + '/risk-view/' + encodeURIComponent(sessionId) + '/' + encodeURIComponent(runId) + '/revoke', {
      method: 'POST', cache: 'no-store', keepalive: true,
      headers: { ..._headers(), 'X-Risk-View-Token': token, 'X-Risk-Window-Id': windowId },
    }),
  riskViewThreads: async (sessionId, runId, token, windowId, signal) => {
    const r = await fetch(BASE + '/risk-view/' + encodeURIComponent(sessionId) + '/' + encodeURIComponent(runId) + '/threads', {
      method: 'GET',
      cache: 'no-store',
      headers: {
        ..._headers(),
        'X-Risk-View-Token': String(token || ''),
        'X-Risk-Window-Id': String(windowId || 'default'),
      },
      signal,
    })
    const body = await r.json().catch(() => ({}))
    if (!r.ok) { const e = { status: r.status, body }; throw e }
    return body
  },
  riskViewMessages: async (sessionId, runId, threadId, token, windowId, { afterSeq = 0, limit = 100 } = {}, signal) => {
    const r = await fetch(BASE + '/risk-view/' + encodeURIComponent(sessionId) + '/' + encodeURIComponent(runId) + '/threads/' + encodeURIComponent(threadId) + '/messages?after_seq=' + (afterSeq || 0) + '&limit=' + (limit || 100), {
      method: 'GET',
      cache: 'no-store',
      headers: {
        ..._headers(),
        'X-Risk-View-Token': String(token || ''),
        'X-Risk-Window-Id': String(windowId || 'default'),
      },
      signal,
    })
    const body = await r.json().catch(() => ({}))
    if (!r.ok) { const e = { status: r.status, body }; throw e }
    return body
  },
  riskViewDeleteThread: async (sessionId, runId, threadId, signal) => {
    // 后端拒绝携带只读凭证 X-Risk-View-Token 的删除请求；仅传独立确认头
    const r = await fetch(BASE + '/risk-view/' + encodeURIComponent(sessionId) + '/' + encodeURIComponent(runId) + '/threads/' + encodeURIComponent(threadId), {
      method: 'DELETE',
      cache: 'no-store',
      headers: {
        ..._headers(),
        'X-Risk-Delete-Confirm': 'confirmed',
      },
      signal,
    })
    const body = await r.json().catch(() => ({}))
    if (!r.ok) { const e = { status: r.status, body }; throw e }
    return body
  },

  memoryLibs: (signal) => request('GET', '/config/memory-libs', undefined, signal),
  createMemoryLib: (name) => request('POST', '/config/memory-libs', { name }),
  switchMemoryLib: (name) => request('PUT', '/config/memory-libs/current', { name }),
  renameMemoryLib: (oldName, newName) => request('PUT', '/config/memory-libs/rename', { old_name: oldName, new_name: newName }),
  deleteMemoryLib: (name) => request('DELETE', '/config/memory-libs/' + encodeURIComponent(name)),

  sessions: (signal) => request('GET', '/stream/sessions', undefined, signal),
  deleteSession: (id, signal) => request('DELETE', '/stream/session/' + encodeURIComponent(id), undefined, signal),
  batchDeleteSessions: (ids, signal) => request('POST', '/stream/sessions/batch-delete', { session_ids: ids }, signal),
  updateSessionTitle: (id, title, signal) => request('PUT', '/stream/session/' + encodeURIComponent(id) + '/title', { title }, signal),
  deleteMessage: (sid, mid, signal) => request('DELETE', '/stream/sessions/' + encodeURIComponent(sid) + '/messages/' + encodeURIComponent(mid), undefined, signal),
  updateMessage: (sid, mid, content, signal) => request('PUT', '/stream/sessions/' + encodeURIComponent(sid) + '/messages/' + encodeURIComponent(mid), { content }, signal),
  sessionMessages: (id, limit, beforeId, signal) => request('GET', '/stream/sessions/' + encodeURIComponent(id) + '/messages?limit=' + (limit || 100) + (beforeId ? '&before_id=' + encodeURIComponent(beforeId) : ''), undefined, signal),
  // 会话事件日志（Phase 1）：与 WS 帧同构，用于刷新/重开会话时重建过程视图
  sessionEvents: (id, afterSeq, limit, signal) => request('GET', '/stream/sessions/' + encodeURIComponent(id) + '/events?after_seq=' + (afterSeq || 0) + '&limit=' + (limit || 500), undefined, signal),
  // 会话投影（Phase 4）：{key, value, seq} 整值快照，刷新/切换会话时一次读回
  sessionProjections: (id, signal) => request('GET', '/stream/sessions/' + encodeURIComponent(id) + '/projections', undefined, signal),
  // 下一轮上下文预览：只读重建将发给模型的 messages，供容量检查与内容查看
  sessionContextPreview: (id, signal) => request('GET', '/stream/sessions/' + encodeURIComponent(id) + '/context-preview', undefined, signal),
  sessionDialog: (id, limit, signal) => request('GET', '/management/sessions/' + encodeURIComponent(id) + '/dialog?limit=' + (limit || 100), undefined, signal),

  thinkingStatus: (signal) => request('GET', '/management/thinking', undefined, signal),
  database: (signal) => request('GET', '/management/database', undefined, signal),
  systemInfo: (signal) => request('GET', '/', undefined, signal),
  createSession: (signal) => request('POST', '/stream/session', undefined, signal),

  // ── 桌宠页（独立页面形态：人设/API/记忆/历史独立）──
  petConfig: (signal) => request('GET', '/stream/pet/config', undefined, signal),
  updatePetConfig: (patch, signal) => request('PUT', '/stream/pet/config', patch, signal),
  petPersonas: (signal) => request('GET', '/stream/pet/personas', undefined, signal),
  createPetPersona: (name, prompt, signal) => request('POST', '/stream/pet/personas', { name, prompt }, signal),
  updatePetPersona: (pid, patch, signal) => request('PUT', '/stream/pet/personas/' + encodeURIComponent(pid), patch, signal),
  deletePetPersona: (pid, signal) => request('DELETE', '/stream/pet/personas/' + encodeURIComponent(pid), undefined, signal),
  activatePetPersona: (pid, signal) => request('POST', '/stream/pet/personas/' + encodeURIComponent(pid) + '/activate', undefined, signal),
  petHistory: (limit, signal) => request('GET', '/stream/pet/history?limit=' + (limit || 50), undefined, signal),
  deletePetHistoryMessage: (mid, signal) => request('DELETE', '/stream/pet/history/' + encodeURIComponent(mid), undefined, signal),
  clearPetHistory: (signal) => request('DELETE', '/stream/pet/history', undefined, signal),
  petMemory: (limit, signal) => request('GET', '/stream/pet/memory?limit=' + (limit || 50), undefined, signal),
  addPetMemory: (kind, text, signal) => request('POST', '/stream/pet/memory', { kind, text }, signal),
  deletePetMemory: (mid, signal) => request('DELETE', '/stream/pet/memory/' + encodeURIComponent(mid), undefined, signal),
  petWindowStatus: (signal) => request('GET', '/stream/pet/window', undefined, signal),
  petWindowStart: (signal) => request('POST', '/stream/pet/window/start', {}, signal),
  petWindowStop: (signal) => request('POST', '/stream/pet/window/stop', {}, signal),
  petVoiceStatus: (signal) => request('GET', '/stream/pet/voice/status', undefined, signal),

  // ── 桌面操作页（Skydive 独立页面，与桌宠对话分离）──
  skydiveStatus: (signal) => request('GET', '/stream/pet/skydive/v2/session/status', undefined, signal),
  skydiveStart: (payload, signal) => request('POST', '/stream/pet/skydive/v2/session/start', payload, signal),
  skydiveInstruction: (payload, signal) => request('POST', '/stream/pet/skydive/v2/session/instruction', payload, signal),
  skydiveMode: (mode, signal) => request('POST', '/stream/pet/skydive/v2/session/mode', { mode }, signal),
  skydivePause: (reason = 'manual_pause', signal) => request('POST', '/stream/pet/skydive/v2/session/pause', { reason }, signal),
  skydiveResume: (signal) => request('POST', '/stream/pet/skydive/v2/session/resume', {}, signal),
  skydiveApprove: (token, continueLoop = true, signal) => request('POST', '/stream/pet/skydive/v2/session/approve', { token, continue_loop: continueLoop }, signal),
  skydiveStop: (reason = 'manual_stop', signal) => request('POST', '/stream/pet/skydive/v2/session/stop', { reason }, signal),
  skydiveResetContext: (signal) => request('POST', '/stream/pet/skydive/v2/session/reset-context', {}, signal),
  petManualTranscribe: async (audioBlob, language = 'zh') => {
    const formData = new FormData()
    const _type = String(audioBlob?.type || 'audio/webm')
    const _ext = _type.includes('ogg') ? 'ogg' : (_type.includes('mp4') ? 'm4a' : (_type.includes('wav') ? 'wav' : 'webm'))
    formData.append('file', audioBlob, 'recording.' + _ext)
    formData.append('language', language || 'zh')
    const r = await fetch(BASE + '/stream/pet/voice/transcribe', {
      method: 'POST',
      headers: _memKey ? { 'X-API-Key': _memKey } : {},
      body: formData,
    })
    if (!r.ok) {
      const e = { status: r.status }
      try { e.body = await r.json() } catch { e.body = await r.text() }
      throw e
    }
    return await r.json()
  },

  // ── 统一敏感配置与系统权限出口 ──
  sensitiveSetupStatus: (signal) => request('GET', '/setup/sensitive/status', undefined, signal),
  credentialTicket: (entry = false) => request('POST', '/setup/sensitive/ticket' + (entry ? '?entry=1' : '')),
  applySensitiveSetup: async (payload, ownerSamples = [], idempotencyKey = '') => {
    const formData = new FormData()
    formData.append('payload', JSON.stringify(payload || {}))
    if (idempotencyKey) formData.append('idempotency_key', idempotencyKey)
    for (let i = 0; i < (ownerSamples || []).length; i++) {
      const blob = ownerSamples[i]
      if (!blob) continue
      const _type = String(blob?.type || 'audio/webm')
      const _ext = _type.includes('wav') ? 'wav' : (_type.includes('ogg') ? 'ogg' : (_type.includes('mp4') ? 'm4a' : 'webm'))
      formData.append('owner_samples', blob, `owner_sample_${i + 1}.${_ext}`)
    }
    const { ticket } = await endpoints.credentialTicket()
    const r = await fetch(BASE + '/setup/sensitive/apply', {
      method: 'POST',
      redirect: 'error',
      headers: { ...(_memKey ? { 'X-API-Key': _memKey } : {}), 'X-Cortex-Ticket': ticket },
      body: formData,
    })
    if (!r.ok) {
      const e = { status: r.status }
      try { e.body = await r.json() } catch { e.body = await r.text() }
      throw e
    }
    return await r.json()
  },
  testOwnerVoice: async (audioBlob) => {
    const formData = new FormData()
    const _type = String(audioBlob?.type || 'audio/webm')
    const _ext = _type.includes('wav') ? 'wav' : (_type.includes('ogg') ? 'ogg' : (_type.includes('mp4') ? 'm4a' : 'webm'))
    formData.append('file', audioBlob, 'owner_test.' + _ext)
    const r = await fetch(BASE + '/setup/sensitive/test-owner', {
      method: 'POST',
      headers: _memKey ? { 'X-API-Key': _memKey } : {},
      body: formData,
    })
    if (!r.ok) {
      const e = { status: r.status }
      try { e.body = await r.json() } catch { e.body = await r.text() }
      throw e
    }
    return await r.json()
  },
  openSystemSettings: (permission) => request('POST', '/setup/sensitive/open-settings', { permission }),
  requestSystemPermissions: (permissions) => request('POST', '/setup/sensitive/request-permission', { permissions }),

  // ── 语音识别 ──
  recognizeSpeech: async (audioBlob) => {
    const formData = new FormData()
    const _type = String(audioBlob?.type || 'audio/webm')
    const _ext = _type.includes('wav') ? 'wav' : (_type.includes('ogg') ? 'ogg' : (_type.includes('mp4') ? 'm4a' : 'webm'))
    formData.append('audio_file', audioBlob, 'recording.' + _ext)
    const r = await fetch(BASE + '/data-process/speech/recognize', {
      method: 'POST',
      headers: _memKey ? { 'X-API-Key': _memKey } : {},
      body: formData,
    })
    if (!r.ok) throw new Error('HTTP ' + r.status)
    return await r.json()
  },

  // ── 声纹识别 / 说话人分类 ──
  identifySpeaker: async (audioBlob, threshold = 0.75, autoRegister = '') => {
    const formData = new FormData()
    const _type = String(audioBlob?.type || 'audio/webm')
    const _ext = _type.includes('wav') ? 'wav' : (_type.includes('ogg') ? 'ogg' : (_type.includes('mp4') ? 'm4a' : 'webm'))
    formData.append('audio_file', audioBlob, 'recording.' + _ext)
    formData.append('threshold', String(threshold))
    if (autoRegister) formData.append('register_unknown', autoRegister)
    const r = await fetch(BASE + '/data-process/speaker/identify', {
      method: 'POST',
      headers: _memKey ? { 'X-API-Key': _memKey } : {},
      body: formData,
    })
    if (!r.ok) throw new Error('HTTP ' + r.status)
    return await r.json()
  },

  recognizeWithSpeaker: async (audioBlob, opts = {}) => {
    const formData = new FormData()
    const _type = String(audioBlob?.type || 'audio/webm')
    const _ext = _type.includes('wav') ? 'wav' : (_type.includes('ogg') ? 'ogg' : (_type.includes('mp4') ? 'm4a' : 'webm'))
    formData.append('audio_file', audioBlob, 'recording.' + _ext)
    if (opts.language) formData.append('language', opts.language)
    if (opts.threshold) formData.append('speaker_threshold', String(opts.threshold))
    if (opts.autoRegister) formData.append('auto_register', opts.autoRegister)
    const r = await fetch(BASE + '/data-process/speech/recognize-with-speaker', {
      method: 'POST',
      headers: _memKey ? { 'X-API-Key': _memKey } : {},
      body: formData,
    })
    if (!r.ok) throw new Error('HTTP ' + r.status)
    return await r.json()
  },

  registerSpeaker: async (audioBlob, name) => {
    const formData = new FormData()
    const _type = String(audioBlob?.type || 'audio/webm')
    const _ext = _type.includes('wav') ? 'wav' : (_type.includes('ogg') ? 'ogg' : (_type.includes('mp4') ? 'm4a' : 'webm'))
    formData.append('audio_file', audioBlob, 'recording.' + _ext)
    formData.append('name', name)
    const r = await fetch(BASE + '/data-process/speaker/register', {
      method: 'POST',
      headers: _memKey ? { 'X-API-Key': _memKey } : {},
      body: formData,
    })
    if (!r.ok) throw new Error('HTTP ' + r.status)
    return await r.json()
  },

  listSpeakers: async () => {
    const r = await fetch(BASE + '/data-process/speaker/list', {
      headers: _memKey ? { 'X-API-Key': _memKey } : {},
    })
    if (!r.ok) throw new Error('HTTP ' + r.status)
    return await r.json()
  },

  deleteSpeaker: async (name) => {
    const r = await fetch(BASE + '/data-process/speaker/' + encodeURIComponent(name), {
      method: 'DELETE',
      headers: _memKey ? { 'X-API-Key': _memKey } : {},
    })
    if (!r.ok) throw new Error('HTTP ' + r.status)
    return await r.json()
  },
}
