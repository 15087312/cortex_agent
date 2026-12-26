import { defineStore } from 'pinia'
import { ref } from 'vue'

const DEFAULT_DURATIONS = {
  error: 5500,
  warning: 4500,
  info: 3500,
  success: 3500,
}
const MAX_TOASTS = 5

export const useToastStore = defineStore('toast', () => {
  const toasts = ref([])
  let _id = 0
  const _timers = new Map()
  const _remaining = new Map()
  const _startedAt = new Map()

  function _clearTimer(id) {
    const t = _timers.get(id)
    if (t) {
      clearTimeout(t)
      _timers.delete(id)
    }
  }

  function _schedule(id, ms) {
    _clearTimer(id)
    _remaining.set(id, ms)
    _startedAt.set(id, Date.now())
    _timers.set(id, setTimeout(() => dismiss(id), ms))
  }

  function show(msg, type = 'info') {
    const text = String(msg ?? '')
    const dup = toasts.value.find(t => t.msg === text && t.type === type)
    if (dup) {
      _schedule(dup.id, DEFAULT_DURATIONS[type] || 3500)
      return dup.id
    }
    const id = ++_id
    if (toasts.value.length >= MAX_TOASTS) {
      const oldest = toasts.value.shift()
      if (oldest) _clearTimer(oldest.id)
    }
    toasts.value.push({ id, msg: text, type })
    _schedule(id, DEFAULT_DURATIONS[type] || 3500)
    return id
  }

  function pause(id) {
    if (!_timers.has(id)) return
    const elapsed = Date.now() - (_startedAt.get(id) || Date.now())
    const rem = Math.max(800, (_remaining.get(id) || 3500) - elapsed)
    _clearTimer(id)
    _remaining.set(id, rem)
  }

  function resume(id) {
    if (_timers.has(id) || !toasts.value.some(t => t.id === id)) return
    _schedule(id, _remaining.get(id) || 2000)
  }

  function dismiss(id) {
    _clearTimer(id)
    _remaining.delete(id)
    _startedAt.delete(id)
    toasts.value = toasts.value.filter(t => t.id !== id)
  }

  return { toasts, show, dismiss, pause, resume }
})
