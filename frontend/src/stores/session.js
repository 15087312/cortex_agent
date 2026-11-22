import { defineStore } from 'pinia'
import { ref } from 'vue'
import { endpoints } from '@/api.js'
import { useI18n } from '@/i18n/init.js'

export const useSessionStore = defineStore('session', () => {
  const sessionId = ref(null)
  const sessions = ref([])
  const currentTitle = ref(useI18n().global.t('chat.newSession'))

  // 记录正在进行的重试，避免 onMounted + onActivated 首屏双发重复轮询
  let _retryTimer = null
  let _loading = false

  async function loadSessions() {
    try {
      const r = await endpoints.sessions()
      sessions.value = r.data || []
      _stopRetry()  // 成功后停止重试
    } catch {
      sessions.value = []
    }
  }

  /**
   * 带退避重试的会话列表加载 —— 快速启动（--qt）下窗口比后端早约 5~7s 打开，
   * 首屏 GET /stream/sessions 会被 Qt 代理 502 拒绝，普通 loadSessions 静默置空后
   * 再无重试，列表永久空白。此方法在失败后每秒重试，直到后端就绪拿到列表。
   */
  async function loadSessionsWithRetry(maxAttempts = 20) {
    await loadSessions()
    if (sessions.value.length || _loading) return
    _loading = true
    let attempt = 0
    const tick = async () => {
      if (!_loading) return
      try {
        const r = await endpoints.sessions()
        const list = r.data || []
        if (list.length || attempt >= maxAttempts) {
          sessions.value = list
          _stopRetry()
          return
        }
      } catch { /* 后端尚未就绪，继续重试 */ }
      attempt++
      _retryTimer = setTimeout(tick, 1000)
    }
    _retryTimer = setTimeout(tick, 1000)
  }

  function _stopRetry() {
    _loading = false
    if (_retryTimer) { clearTimeout(_retryTimer); _retryTimer = null }
  }

  async function createSession() {
    try {
      const r = await endpoints.createSession()
      sessionId.value = r.data.session_id
    } catch {
      sessionId.value = 'session_' + Date.now() + '_' + Math.random().toString(36).slice(2, 8)
    }
    currentTitle.value = useI18n().global.t('chat.newSession')
    await loadSessions()
    return sessionId.value
  }

  async function switchSession(sid) {
    sessionId.value = sid
  }

  async function loadDialog(sid) {
    try {
      const r = await endpoints.sessionDialog(sid, 100)
      return r.data?.dialog || []
    } catch { return [] }
  }

  async function deleteSession(sid) {
    try { await endpoints.deleteSession(sid) } catch {}
    sessions.value = sessions.value.filter(s => s.session_id !== sid)
  }

  return {
    sessionId, sessions, currentTitle,
    loadSessions, loadSessionsWithRetry, createSession, switchSession, loadDialog, deleteSession,
  }
})
