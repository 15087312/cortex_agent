import { defineStore } from 'pinia'
import { ref } from 'vue'
import { autoDetectApiKey, endpoints } from '@/api.js'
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
      sessions.value = Array.isArray(r?.data) ? r.data : []
      _stopRetry()  // 成功后停止重试
    } catch {
      // 网络抖动时保留已有列表，避免瞬间清空闪烁
    }
  }

  // Qt 窗口可能比后端先就绪。只有请求失败才重试，空列表也算成功。
  async function loadSessionsWithRetry(maxAttempts = 20) {
    if (_loading) return
    _loading = true
    let attempt = 0
    const tick = async () => {
      await autoDetectApiKey()
      if (!_loading) return
      await loadSessions()
      if (!_loading) return
      if (attempt >= maxAttempts) {
        _stopRetry()
        return
      }
      _retryTimer = setTimeout(tick, Math.min(250 * 2 ** attempt, 1000))
      attempt++
    }
    await tick()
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
    await endpoints.deleteSession(sid)
    sessions.value = sessions.value.filter(s => s.session_id !== sid)
  }

  return {
    sessionId, sessions, currentTitle,
    loadSessions, loadSessionsWithRetry, createSession, switchSession, loadDialog, deleteSession,
  }
})
