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
  // 刷新/重启后由 autoDetectApiKey() 从 /config/api-key 自动拉取（开发环境明文、生产仅回环）。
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
// API key 自动检测 — 从后端 /config/api-key 拉取，免手动录入
// ═══════════════════════════════════════════

let _autoDetectPromise = null

/**
 * 启动时调用：若本地无 key，则从后端自动拉取（开发/测试环境后端返回 key）。
 * 幂等：并发调用共享同一个 Promise。返回最终生效的 key（可能为空串）。
 */
export async function autoDetectApiKey() {
  _init()
  if (_memKey) return _memKey
  if (!_autoDetectPromise) {
    _autoDetectPromise = (async () => {
      try {
        const r = await fetch(BASE + '/config/api-key')
        if (!r.ok) throw new Error('HTTP ' + r.status)
        const j = await r.json()
        const k = (j?.data?.api_key) || ''
        if (k) setApiKey(k)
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

export async function request(method, path, body, signal) {
  const opts = { method, headers: _headers() }
  if (body !== undefined) opts.body = JSON.stringify(body)
  if (signal) opts.signal = signal
  const r = await fetch(BASE + path, opts)
  if (!r.ok) {
    const e = { status: r.status }
    try { e.body = await r.json() } catch { e.body = await r.text() }
    if (r.status === 401 || r.status === 403) {
      try {
        const { useToastStore } = await import('@/stores/toast.js')
        const { useI18n } = await import('@/i18n/init.js')
        useToastStore().show(useI18n().global.t('app.needApiKey'), 'error')
      } catch {}
    }
    throw e
  }
  return await r.json()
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
 * 后端 /config/api-key 还没起来时失败。此函数用退避重试，确保后端就绪后 key 最终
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
  dashboard: (signal) => request('GET', '/management/dashboard', undefined, signal),
  modules: (signal) => request('GET', '/management/modules', undefined, signal),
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
  installComponent: (component) => request('POST', '/management/install-component', { component }),
  installAllComponents: () => request('POST', '/management/install-all-components'),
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

  securityStatus: (signal) => request('GET', '/security/status', undefined, signal),
  securityAudit: (l, signal) => request('GET', '/security/audit?limit=' + (l || 50), undefined, signal),
  setSecuritySwitch: (l, e, signal) => request('POST', '/security/switch?level=' + encodeURIComponent(l) + '&enable=' + e, undefined, signal),

  perceptionStatus: (signal) => request('GET', '/management/perception', undefined, signal),
  startPerception: (signal) => request('POST', '/management/perception/start', undefined, signal),
  stopPerception: (signal) => request('POST', '/management/perception/stop', undefined, signal),

  config: (signal) => request('GET', '/config', undefined, signal),
  updateConfig: (k, v, signal) => request('PUT', '/config/' + encodeURIComponent(k), { value: v }, signal),

  personas: (signal) => request('GET', '/config/personas', undefined, signal),
  updatePersona: (role, prompt, systemOverride, signal) => request('PUT', '/config/persona/' + encodeURIComponent(role), { value: prompt, system_override: systemOverride ?? null }, signal),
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
  managementSessions: (signal) => request('GET', '/management/sessions', undefined, signal),
  sessionDialog: (id, limit, signal) => request('GET', '/management/sessions/' + encodeURIComponent(id) + '/dialog?limit=' + (limit || 100), undefined, signal),

  thinkingStatus: (signal) => request('GET', '/management/thinking', undefined, signal),
  database: (signal) => request('GET', '/management/database', undefined, signal),
  systemInfo: (signal) => request('GET', '/', undefined, signal),
  infoProcess: (signal) => request('GET', '/management/info-process', undefined, signal),
  models: (signal) => request('GET', '/management/models', undefined, signal),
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
  petMemoryStats: (signal) => request('GET', '/stream/pet/memory/stats', undefined, signal),
  petMemoryEvents: (limit, signal) => request('GET', '/stream/pet/memory/events?limit=' + (limit || 50), undefined, signal),
  addPetMemory: (kind, text, signal) => request('POST', '/stream/pet/memory', { kind, text }, signal),
  deletePetMemory: (mid, signal) => request('DELETE', '/stream/pet/memory/' + encodeURIComponent(mid), undefined, signal),
  petWindowStatus: (signal) => request('GET', '/stream/pet/window', undefined, signal),
  petWindowStart: (signal) => request('POST', '/stream/pet/window/start', {}, signal),
  petWindowStop: (signal) => request('POST', '/stream/pet/window/stop', {}, signal),

  // ── 语音识别 ──
  recognizeSpeech: async (audioBlob) => {
    const formData = new FormData()
    const _type = String(audioBlob?.type || 'audio/webm')
    const _ext = _type.includes('ogg') ? 'ogg' : (_type.includes('mp4') ? 'm4a' : 'webm')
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
    const _ext = _type.includes('ogg') ? 'ogg' : (_type.includes('mp4') ? 'm4a' : 'webm')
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
    const _ext = _type.includes('ogg') ? 'ogg' : (_type.includes('mp4') ? 'm4a' : 'webm')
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
    const _ext = _type.includes('ogg') ? 'ogg' : (_type.includes('mp4') ? 'm4a' : 'webm')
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
