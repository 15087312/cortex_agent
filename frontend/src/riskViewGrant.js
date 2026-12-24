import { endpoints } from '@/api.js'

// 每个视图独享一份内存凭证。切换路由后仍按原始会话撤销，迟到的签发结果也要清理。
export function createRiskViewGrant() {
  const windowId = globalThis.crypto?.randomUUID?.() ||
    ('rw_' + Date.now() + '_' + Math.random().toString(36).slice(2, 10))
  let current = null
  let generation = 0

  function release(grant) {
    if (!grant) return
    // 进程退出或离线时由服务端 TTL 兜底。
    return endpoints.riskViewRevoke(grant.sid, grant.rid, grant.token, windowId).catch(() => {})
  }

  async function acquire(sid, rid) {
    if (current?.sid === sid && current.rid === rid) return current.token
    const seq = ++generation
    const response = await endpoints.riskViewGrant(sid, rid, windowId)
    const token = response?.data?.view_token
    if (!token) return ''
    if (seq !== generation) {
      release({ sid, rid, token })
      return ''
    }
    current = { sid, rid, token }
    return token
  }

  function clear() {
    generation++
    const grant = current
    current = null
    return release(grant)
  }

  return { windowId, acquire, clear, get token() { return current?.token || '' } }
}
