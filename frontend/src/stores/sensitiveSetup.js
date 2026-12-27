import { defineStore } from 'pinia'
import { ref, computed } from 'vue'
import { endpoints } from '@/api.js'

const FIRST_RUN_DISMISSED_KEY = 'cortex_sensitive_setup_prompted_v1'

export const SENSITIVE_CONFIG_KEYS = new Set([
  'LARGE_MODEL_API_KEY',
  'MEDIUM_MODEL_API_KEY',
  'SMALL_MODEL_API_KEY',
  'MEMORY_MODEL_API_KEY',
  'MENTAL_MODEL_API_KEY',
  'VISION_API_KEY',
  'OUTPUT_TTS_API_KEY',
  'PERCEPTION_VOICE_API_KEY',
  'SIMPLE_API_KEY',
])

export const useSensitiveSetupStore = defineStore('sensitiveSetup', () => {
  const status = ref(null)
  const loading = ref(false)
  const applying = ref(false)
  const error = ref('')
  const wizardOpen = ref(false)
  const initialStep = ref('credentials')
  const lastApplyResult = ref(null)

  const ownerConfigured = computed(() => Boolean(status.value?.voice?.owner_configured))
  const alwaysOnAllowed = computed(() => Boolean(status.value?.voice?.always_on_allowed ?? true))
  const ownerOnly = computed(() => Boolean(
    status.value?.voice?.owner_only
    ?? (status.value?.voice?.owner_configured && status.value?.voice?.voiceprint_enabled),
  ))
  const effectiveMode = computed(() => status.value?.voice?.effective_mode || 'manual')
  const blockedReason = computed(() => status.value?.voice?.blocked_reason || '')
  const requiresSetup = computed(() => Boolean(status.value?.requires_setup))

  async function fetchStatus() {
    loading.value = true
    error.value = ''
    try {
      const r = await endpoints.sensitiveSetupStatus()
      status.value = r?.data || null
      return status.value
    } catch (e) {
      error.value = e?.body?.message || e?.message || '获取敏感配置状态失败'
      return null
    } finally {
      loading.value = false
    }
  }

  function openWizard(step = 'credentials') {
    initialStep.value = step || 'credentials'
    wizardOpen.value = true
    fetchStatus()
  }

  function closeWizard() {
    wizardOpen.value = false
    try {
      if (typeof localStorage !== 'undefined') {
        localStorage.setItem(FIRST_RUN_DISMISSED_KEY, '1')
      }
    } catch {}
  }

  async function applyAll(payload, ownerSamples = [], idempotencyKey = '') {
    applying.value = true
    error.value = ''
    try {
      const key = idempotencyKey || ('setup_' + Date.now() + '_' + Math.random().toString(36).slice(2, 8))
      const res = await endpoints.applySensitiveSetup(payload, ownerSamples, key)
      lastApplyResult.value = res
      await fetchStatus()
      return res
    } catch (e) {
      const msg = e?.body?.message || e?.body?.error?.message || e?.message || '保存失败'
      error.value = msg
      throw e
    } finally {
      applying.value = false
    }
  }

  async function testOwnerVoice(blob) {
    return await endpoints.testOwnerVoice(blob)
  }

  async function openSystemSettings(permission) {
    return await endpoints.openSystemSettings(permission)
  }

  async function requestSystemPermissions(permissions) {
    const list = Array.isArray(permissions) ? permissions : [permissions]
    const res = await endpoints.requestSystemPermissions(list)
    if (res?.data?.permissions) {
      status.value = {
        ...(status.value || {}),
        permissions: res.data.permissions,
      }
    } else {
      await fetchStatus()
    }
    return res?.data || res
  }

  async function checkFirstRunSetup() {
    if (import.meta.env?.MODE === 'test') return
    try {
      if (typeof localStorage !== 'undefined' && localStorage.getItem(FIRST_RUN_DISMISSED_KEY) === '1') {
        await fetchStatus()
        return
      }
    } catch {}
    let st = null
    for (let i = 0; i < 5; i++) {
      st = await fetchStatus()
      if (st !== null) break
      await new Promise(r => setTimeout(r, Math.min(500 * (i + 1), 2000)))
    }
    if (st?.requires_setup) {
      openWizard('credentials')
    }
  }

  return {
    status,
    loading,
    applying,
    error,
    wizardOpen,
    initialStep,
    lastApplyResult,
    ownerConfigured,
    alwaysOnAllowed,
    ownerOnly,
    effectiveMode,
    blockedReason,
    requiresSetup,
    fetchStatus,
    openWizard,
    closeWizard,
    applyAll,
    testOwnerVoice,
    openSystemSettings,
    requestSystemPermissions,
    checkFirstRunSetup,
  }
})
