import { defineStore } from 'pinia'
import { ref } from 'vue'
import { autoDetectApiKey, endpoints } from '@/api.js'

export const useHealthStore = defineStore('health', () => {
  const status = ref('checking')
  const moduleCount = ref('-')
  const backendText = ref('')
  let timer = null
  let generation = 0

  async function check() {
    try {
      const r = await endpoints.health()
      const d = r.data
      status.value = d.status === 'healthy' ? 'healthy' : 'degraded'
      backendText.value = 'API: ' + (d.status || '-')
      // Qt 可能比后端先就绪。首次连通后复用本机会话，再请求受保护的模块数。
      try {
        if (moduleCount.value === '-') await autoDetectApiKey()
        const m = await endpoints.moduleCount()
        moduleCount.value = String(m.data.total)
      } catch {
        moduleCount.value = String(Object.keys(d.checks || {}).length)
      }
    } catch {
      status.value = 'offline'
      backendText.value = ''
    }
  }

  function startPolling() {
    stop()
    const current = generation
    let delay = 250
    async function poll() {
      await check()
      if (current !== generation) return
      // 仅首次连接时快速重试。连通后恢复 15 秒周期，避免慢请求堆积。
      if (status.value !== 'offline') delay = 15000
      timer = setTimeout(poll, delay)
      delay = Math.min(delay * 2, 15000)
    }
    poll()
  }

  function stop() {
    generation++
    clearTimeout(timer)
    timer = null
  }

  return { status, moduleCount, backendText, check, startPolling, stop }
})
