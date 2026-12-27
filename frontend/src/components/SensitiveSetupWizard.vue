<script setup>
import { ref, computed, watch, onBeforeUnmount } from 'vue'
import { useI18n } from 'vue-i18n'
import { endpoints } from '@/api.js'
import { useSensitiveSetupStore } from '@/stores/sensitiveSetup.js'
import { useToastStore } from '@/stores/toast.js'
import OwnerVoiceSetup from '@/components/OwnerVoiceSetup.vue'

const { t } = useI18n()
const store = useSensitiveSetupStore()
const toast = useToastStore()

const STEPS = computed(() => [
  { id: 'credentials', label: t('sensitiveWizard.steps.credentials') },
  { id: 'owner', label: t('sensitiveWizard.steps.owner') },
  { id: 'voice', label: t('sensitiveWizard.steps.voice') },
  { id: 'permissions', label: t('sensitiveWizard.steps.permissions') },
  { id: 'confirm', label: t('sensitiveWizard.steps.confirm') },
])

const stepIdx = ref(0)
const submitError = ref('')
const submitSuccess = ref(null)

// 草稿字段（Key 永不回显明文；留空表示保持不变，clearFlag=true 表示清除）
const largeKey = ref('')
const largeKeyClear = ref(false)
const largeUrl = ref('')
const largeModel = ref('')

const petKey = ref('')
const petKeyClear = ref(false)
const petUrl = ref('')
const petModel = ref('')

// 主人声纹草稿
const ownerName = ref('主人')
const replaceExistingOwner = ref(false)
const oldOwnerAction = ref('demote')
const deleteOwnerFlag = ref(false)
const ownerSamples = ref([null, null, null])

// 语音模式草稿
const voiceprintEnabled = ref(true)
const requestedMode = ref('manual')
const voiceEnabled = ref(false)
const autoSpeak = ref(false)

// 权限草稿与实时检测状态
const ALL_PERMS = ['microphone', 'notifications', 'screen_recording', 'accessibility']
const PERM_META = computed(() => ({
  microphone: {
    label: t('sensitiveWizard.permMeta.microphone.label'),
    purpose: t('sensitiveWizard.permMeta.microphone.purpose'),
    guide: t('sensitiveWizard.permMeta.microphone.guide'),
    actionText: t('sensitiveWizard.permMeta.microphone.actionText'),
  },
  notifications: {
    label: t('sensitiveWizard.permMeta.notifications.label'),
    purpose: t('sensitiveWizard.permMeta.notifications.purpose'),
    guide: t('sensitiveWizard.permMeta.notifications.guide'),
    actionText: t('sensitiveWizard.permMeta.notifications.actionText'),
  },
  screen_recording: {
    label: t('sensitiveWizard.permMeta.screen_recording.label'),
    purpose: t('sensitiveWizard.permMeta.screen_recording.purpose'),
    guide: t('sensitiveWizard.permMeta.screen_recording.guide'),
    actionText: t('sensitiveWizard.permMeta.screen_recording.actionText'),
  },
  accessibility: {
    label: t('sensitiveWizard.permMeta.accessibility.label'),
    purpose: t('sensitiveWizard.permMeta.accessibility.purpose'),
    guide: t('sensitiveWizard.permMeta.accessibility.guide'),
    actionText: t('sensitiveWizard.permMeta.accessibility.actionText'),
  },
}))
const requestPerms = ref([])
const permBusy = ref({})
const browserPerms = ref({ microphone: 'unknown', notifications: 'unknown' })

async function detectBrowserPermissions() {
  // 1) 前端/桌面 WebView 通知权限检测
  try {
    if (typeof Notification !== 'undefined' && Notification.permission) {
      const p = Notification.permission
      browserPerms.value.notifications = p === 'default' ? 'not_determined' : p
    } else {
      browserPerms.value.notifications = 'unknown'
    }
  } catch {
    browserPerms.value.notifications = 'unknown'
  }

  // 2) 前端/桌面 WebView 麦克风权限检测（不主动弹窗）
  try {
    if (navigator?.permissions?.query) {
      const q = await navigator.permissions.query({ name: 'microphone' })
      browserPerms.value.microphone = q.state === 'prompt' ? 'not_determined' : q.state
    } else if (navigator?.mediaDevices?.getUserMedia) {
      browserPerms.value.microphone = 'not_determined'
    } else {
      browserPerms.value.microphone = 'unknown'
    }
  } catch {
    browserPerms.value.microphone = navigator?.mediaDevices?.getUserMedia ? 'not_determined' : 'unknown'
  }
}

const orderedPermissions = computed(() => {
  const perms = store.status?.permissions || {}
  const keys = ALL_PERMS.filter(k => k in perms)
  for (const k of Object.keys(perms)) {
    if (!keys.includes(k)) keys.push(k)
  }
  return keys.map(key => ({
    key,
    meta: PERM_META.value[key] || { label: key, purpose: '', guide: '', actionText: t('sensitiveWizard.permMeta.accessibility.actionText') },
    info: perms[key],
  }))
})

const micNeedsAttention = computed(() => {
  const osState = store.status?.permissions?.microphone?.state
  const webState = browserPerms.value.microphone
  return (osState && osState !== 'granted') || webState === 'denied'
})

const native = /QtWebEngine/i.test(navigator.userAgent)
// 行业规范（W3C Secure Contexts）：HTTPS 以及本机回环（localhost / 127.0.0.1 / [::1]）均视为安全上下文；
// 仅对非本机的明文 HTTP 禁止录入新密钥，防止局域网/公网明文窃听。
const isLoopbackHost = (() => {
  try {
    const h = String(location.hostname || '').toLowerCase()
    return h === 'localhost' || h === '127.0.0.1' || h === '[::1]' || h === '::1'
  } catch { return false }
})()
const secureContext = (() => {
  try {
    return location.protocol === 'https:' || isLoopbackHost || Boolean(globalThis.isSecureContext)
  } catch { return false }
})()
const https = secureContext
const unlocked = ref(false)
const ticketExpired = ref(false)
const showOptionalModels = ref(false)
const extra = ref({})
const tiers = computed(() => ({
  medium: t('sensitiveWizard.tiers.medium'),
  small: t('sensitiveWizard.tiers.small'),
  memory: t('sensitiveWizard.tiers.memory'),
  mental: t('sensitiveWizard.tiers.mental'),
  vision: t('sensitiveWizard.tiers.vision'),
  asr: t('sensitiveWizard.tiers.asr'),
  tts: t('sensitiveWizard.tiers.tts'),
}))
let timer
let countdownTimer
const unlockRemainingSec = ref(0)
let entryId = 0
function lockInputs({ clearDrafts = true } = {}) {
  entryId++
  clearTimeout(timer)
  clearInterval(countdownTimer)
  unlockRemainingSec.value = 0
  unlocked.value = false
  if (clearDrafts) {
    ticketExpired.value = false
    largeKey.value = petKey.value = ''
    for (const item of Object.values(extra.value)) item.key = ''
  }
}
onBeforeUnmount(() => lockInputs({ clearDrafts: true }))
function _onWizardKeydown(e) {
  if (e.key === 'Escape' && store.wizardOpen) {
    e.stopPropagation()
    store.closeWizard()
  }
}
watch(() => store.wizardOpen, (open) => {
  if (open) window.addEventListener('keydown', _onWizardKeydown)
  else window.removeEventListener('keydown', _onWizardKeydown)
}, { immediate: true })
onBeforeUnmount(() => window.removeEventListener('keydown', _onWizardKeydown))
async function unlock() {
  const current = ++entryId
  try {
    await endpoints.credentialTicket(true)
    if (current !== entryId || !store.wizardOpen) return
    unlocked.value = true
    ticketExpired.value = false
    unlockRemainingSec.value = 55
    clearTimeout(timer)
    clearInterval(countdownTimer)
    countdownTimer = setInterval(() => {
      if (unlockRemainingSec.value > 0) unlockRemainingSec.value--
      else clearInterval(countdownTimer)
    }, 1000)
    // 行业规范：票据到期仅提醒提交时自动续签，绝不清空用户已填写的草稿
    timer = setTimeout(() => {
      clearInterval(countdownTimer)
      unlockRemainingSec.value = 0
      ticketExpired.value = true
      toast.show(t('sensitiveWizard.ticketExpiredToast'), 'info')
    }, 55000)
  } catch {
    toast.show(t('sensitiveWizard.unlockError'), 'error')
  }
}
async function nativeSave(tier, url) {
  if (window.prompt('cortex:credential', JSON.stringify({ tier, url })) === 'saved') {
    await store.fetchStatus()
    toast.show(t('sensitiveWizard.nativeSaved'), 'success')
  }
}
function resetExtra(st) {
  extra.value = Object.fromEntries(Object.keys(tiers.value).map(tier => [tier, {
    url: st?.models?.[tier]?.api_url || '', key: '', clear: false,
  }]))
}
resetExtra(null)

function _syncFromStatus() {
  const st = store.status
  if (!st) return
  resetExtra(st)
  largeKey.value = ''
  largeKeyClear.value = false
  largeUrl.value = st.models?.large?.api_url || ''
  largeModel.value = st.models?.large?.model || ''

  petKey.value = ''
  petKeyClear.value = false
  petUrl.value = st.pet?.api_url || ''
  petModel.value = st.pet?.model || ''

  ownerName.value = st.voice?.owner_name || '主人'
  replaceExistingOwner.value = false
  deleteOwnerFlag.value = false
  ownerSamples.value = [null, null, null]

  voiceprintEnabled.value = Boolean(st.voice?.voiceprint_enabled ?? true)
  requestedMode.value = st.voice?.requested_mode || 'manual'
  voiceEnabled.value = Boolean(st.voice?.voice_enabled)
  autoSpeak.value = Boolean(st.voice?.auto_speak)
  requestPerms.value = []
  submitError.value = ''
  submitSuccess.value = null
}

let _hydrated = false

watch(() => store.wizardOpen, (open) => {
  lockInputs()
  _hydrated = false
  if (open) {
    const idx = STEPS.value.findIndex((s) => s.id === store.initialStep)
    stepIdx.value = idx >= 0 ? idx : 0
    if (store.status) {
      _syncFromStatus()
      _hydrated = true
    }
    detectBrowserPermissions()
  }
}, { immediate: true })

watch(() => store.status, (st) => {
  if (store.wizardOpen && st && !_hydrated && !submitSuccess.value && !unlocked.value) {
    const preservedSamples = ownerSamples.value.some(Boolean) ? [...ownerSamples.value] : null
    const preservedReplace = replaceExistingOwner.value
    _syncFromStatus()
    if (preservedSamples) {
      ownerSamples.value = preservedSamples
      replaceExistingOwner.value = preservedReplace || Boolean(st.voice?.owner_configured)
    }
    _hydrated = true
  }
})

watch(ownerSamples, (arr) => {
  if (store.ownerConfigured && !deleteOwnerFlag.value && (arr || []).some(Boolean)) {
    replaceExistingOwner.value = true
  }
}, { deep: true })

const hasReadySamples = computed(() => ownerSamples.value.filter(Boolean).length >= 3)
const willHaveOwner = computed(() => {
  if (deleteOwnerFlag.value) return false
  return Boolean(store.ownerConfigured || hasReadySamples.value)
})
const ownerOnlyMode = computed(() => willHaveOwner.value && voiceprintEnabled.value)

function buildPayload() {
  const payload = {}
  const st = store.status || {}

  // models.large
  const large = {}
  if (largeKeyClear.value) large.api_key = { clear: true }
  else if (largeKey.value.trim()) large.api_key = { set: largeKey.value.trim() }
  if (largeUrl.value.trim() !== (st.models?.large?.api_url || '')) large.api_url = largeUrl.value.trim()
  if (largeModel.value.trim() !== (st.models?.large?.model || '')) large.model = largeModel.value.trim()
  if (Object.keys(large).length) payload.models = { large }

  for (const [tier, item] of Object.entries(extra.value)) {
    const cfg = {}
    if (item.clear) cfg.api_key = { clear: true }
    else if (item.key.trim()) cfg.api_key = { set: item.key.trim() }
    if (item.url.trim() !== (st.models?.[tier]?.api_url || '')) cfg.api_url = item.url.trim()
    if (Object.keys(cfg).length) (payload.models ||= {})[tier] = cfg
  }
  // pet
  const pet = {}
  if (petKeyClear.value) pet.api_key = { clear: true }
  else if (petKey.value.trim()) pet.api_key = { set: petKey.value.trim() }
  if (petUrl.value.trim() !== (st.pet?.api_url || '')) pet.api_url = petUrl.value.trim()
  if (petModel.value.trim() !== (st.pet?.model || '')) pet.model = petModel.value.trim()
  if (Object.keys(pet).length) payload.pet = pet

  // voice
  const voice = {
    voiceprint_enabled: voiceprintEnabled.value,
    requested_mode: requestedMode.value,
    voice_enabled: voiceEnabled.value,
    auto_speak: autoSpeak.value,
  }
  if (hasReadySamples.value) {
    voice.owner_name = ownerName.value.trim() || '主人'
    voice.replace_existing_owner = replaceExistingOwner.value
    voice.old_owner_action = oldOwnerAction.value
  }
  if (deleteOwnerFlag.value) {
    voice.delete_owner = true
  }
  payload.voice = voice

  if (requestPerms.value.length) {
    payload.permissions = { request: [...requestPerms.value] }
  }
  return payload
}

const summaryLines = computed(() => {
  const lines = []
  for (const [tier, item] of Object.entries(extra.value)) {
    if (item.clear || item.key.trim()) {
      lines.push(t(item.clear ? 'sensitiveWizard.summaryClearKey' : 'sensitiveWizard.summaryReplaceKey', { tier: tiers.value[tier] }))
    }
  }
  if (largeKeyClear.value) lines.push(t('sensitiveWizard.summaryLargeClear'))
  else if (largeKey.value.trim()) lines.push(t('sensitiveWizard.summaryLargeSet'))
  if (petKeyClear.value) lines.push(t('sensitiveWizard.summaryPetClear'))
  else if (petKey.value.trim()) lines.push(t('sensitiveWizard.summaryPetSet'))
  if (deleteOwnerFlag.value) lines.push(t('sensitiveWizard.summaryOwnerDelete'))
  else if (hasReadySamples.value) lines.push(t('sensitiveWizard.summaryOwnerSamples', { name: ownerName.value || t('ownerVoice.defaultOwner') }))
  lines.push(t('sensitiveWizard.summaryVoiceMode', {
    mode: requestedMode.value === 'always_on'
      ? t(ownerOnlyMode.value ? 'sensitiveWizard.summaryModeAlwaysOn' : 'sensitiveWizard.summaryModeAlwaysOnAll')
      : t('sensitiveWizard.summaryModeManual'),
  }))
  lines.push(t('sensitiveWizard.summaryVoiceprintSwitch', { state: voiceprintEnabled.value ? t('sensitiveWizard.switchOn') : t('sensitiveWizard.switchOff') }))
  if (requestPerms.value.length) {
    const labels = requestPerms.value.map(k => PERM_META.value[k]?.label || k)
    lines.push(`申请系统权限：${labels.join('、')}`)
  }
  return lines
})

function toggleRequestAllPerms() {
  if (requestPerms.value.length === ALL_PERMS.length) {
    requestPerms.value = []
  } else {
    requestPerms.value = [...ALL_PERMS]
  }
}

function toggleSinglePerm(key) {
  const idx = requestPerms.value.indexOf(key)
  if (idx >= 0) requestPerms.value.splice(idx, 1)
  else requestPerms.value.push(key)
}

async function requestSinglePermission(key) {
  if (permBusy.value[key]) return
  permBusy.value = { ...permBusy.value, [key]: true }
  try {
    // 1) 麦克风：同步触发页面/桌面 WebView 麦克风探测并立即释放音轨，避免录音时无权限卡死
    if (key === 'microphone' && navigator?.mediaDevices?.getUserMedia) {
      try {
        const stream = await navigator.mediaDevices.getUserMedia({ audio: true })
        stream.getTracks().forEach(t => t.stop())
        browserPerms.value.microphone = 'granted'
      } catch (e) {
        browserPerms.value.microphone = (e?.name === 'NotAllowedError' || e?.name === 'PermissionDeniedError') ? 'denied' : 'unknown'
      }
    }
    // 2) 系统通知：同步触发页面/桌面 WebView Notification 权限请求
    if (key === 'notifications' && typeof Notification !== 'undefined' && typeof Notification.requestPermission === 'function') {
      try {
        const res = await Notification.requestPermission()
        browserPerms.value.notifications = res === 'default' ? 'not_determined' : res
      } catch { /* 静默 */ }
    }
    // 3) 后端触发操作系统级 TCC / 系统通知测试与状态刷新
    const data = await store.requestSystemPermissions([key])
    await detectBrowserPermissions()
    const st = data?.results?.[key] || store.status?.permissions?.[key]
    if (st?.state === 'granted') {
      toast.show(`${PERM_META.value[key]?.label || key}：${st.message || t('sensitiveWizard.permState.granted')}`, 'success')
    } else if (st?.message) {
      toast.show(`${PERM_META.value[key]?.label || key}：${st.message}`, 'warning')
    }
  } catch (e) {
    toast.show(e?.body?.message || e?.message || t('sensitiveWizard.permRequestFailed', { label: PERM_META.value[key]?.label || key }), 'error')
  } finally {
    permBusy.value = { ...permBusy.value, [key]: false }
  }
}

async function recheckPermissions() {
  await Promise.all([store.fetchStatus(), detectBrowserPermissions()])
  toast.show(t('sensitiveWizard.recheckedToast'), 'info')
}

async function openSettings(perm) {
  try {
    await store.openSystemSettings(perm)
  } catch {}
}

function markDeleteOwner() {
  deleteOwnerFlag.value = true
  ownerSamples.value = [null, null, null]
}

async function submitApply() {
  submitError.value = ''
  submitSuccess.value = null
  const samples = hasReadySamples.value ? ownerSamples.value.filter(Boolean) : []
  try {
    const hasNewKey = Boolean(
      (!native && https && (largeKey.value.trim() || petKey.value.trim() || Object.values(extra.value).some(x => x.key?.trim())))
    )
    if (hasNewKey && ticketExpired.value) {
      await endpoints.credentialTicket(true)
      ticketExpired.value = false
    }
    const payload = buildPayload()
    const res = await store.applyAll(payload, samples)
    lockInputs({ clearDrafts: true })
    submitSuccess.value = res
    toast.show(t('sensitiveWizard.applyToast'), 'success')
  } catch (e) {
    submitError.value = e?.body?.message || e?.body?.error?.message || e?.message || t('sensitiveWizard.applyFailed')
  }
}

function permLabel(state) {
  const key = `sensitiveWizard.permState.${state}`
  const val = t(key)
  return val !== key ? val : (state || t('sensitiveWizard.permState.unknown'))
}
</script>

<template>
  <div v-if="store.wizardOpen" class="modal-overlay" data-test="sensitive-setup-wizard">
    <div class="modal ssw-modal">
      <div class="modal-header ssw-header">
        <span>{{ $t('sensitiveWizard.title') }}</span>
        <button type="button" class="btn btn-sm" data-test="wizard-close-btn" @click="store.closeWizard()">{{ $t('sensitiveWizard.close') }}</button>
      </div>

      <div class="ssw-steps">
        <button
          v-for="(s, idx) in STEPS"
          :key="s.id"
          type="button"
          class="ssw-step-tab"
          :class="{ active: stepIdx === idx }"
          :data-test="`wizard-tab-${s.id}`"
          @click="stepIdx = idx"
        >
          {{ s.label }}
        </button>
      </div>

      <div class="modal-body ssw-body">
        <!-- Step 1: 模型与桌宠凭据 -->
        <div v-if="stepIdx === 0" class="ssw-section" data-test="wizard-step-credentials">
          <p v-if="native">{{ $t('sensitiveWizard.nativeHint') }}</p>
          <p v-else-if="!https">{{ $t('sensitiveWizard.httpBlockedHint') }}</p>
          <div v-else>
            <button type="button" class="btn" data-test="unlock" @click="unlock">{{ ticketExpired ? $t('sensitiveWizard.renewTicketBtn') : $t('sensitiveWizard.unlockBtn') }}</button>
            <span v-if="unlocked && unlockRemainingSec > 0" style="margin-left:10px;font-size:12px;color:var(--warning);font-weight:600">
              {{ $t('sensitiveWizard.ticketValidSec', { sec: unlockRemainingSec }) }}
            </span>
            <span v-else-if="ticketExpired" style="margin-left:10px;font-size:12px;color:var(--text-muted)">
              {{ $t('sensitiveWizard.ticketExpiredHint') }}
            </span>
            <p>{{ $t('sensitiveWizard.unlockDesc') }}</p>
          </div>
          <div class="ssw-card">
            <div class="ssw-card-title">{{ $t('sensitiveWizard.largeTitle') }}</div>
            <div class="ssw-status-line">
              {{ $t('sensitiveWizard.statusLabel') }}{{ store.status?.models?.large?.configured ? $t('sensitiveWizard.statusConfigured', { last4: store.status.models.large.key_last4 }) : $t('sensitiveWizard.statusMissing') }}
            </div>
            <div class="ssw-field">
              <label>{{ $t('sensitiveWizard.apiKeyKeep') }}</label>
              <div class="ssw-inline">
                <button v-if="native" class="btn" type="button" @click="nativeSave('large', largeUrl)">{{ $t('sensitiveWizard.nativeSaveBtn') }}</button>
                <input v-else autocomplete="new-password"
                  type="password"
                  class="input"
                  data-test="large-api-key-input"
                  v-model="largeKey"
                  :disabled="!unlocked || largeKeyClear"
                  :placeholder="$t('sensitiveWizard.apiKeyPlaceholder')"
                />
                <button type="button" class="btn btn-sm" @click="largeKeyClear = !largeKeyClear; if (largeKeyClear) largeKey = ''">
                  {{ largeKeyClear ? $t('sensitiveWizard.cancelClear') : $t('sensitiveWizard.clear') }}
                </button>
              </div>
            </div>
            <div class="ssw-field">
              <label>{{ $t('sensitiveWizard.apiUrl') }}</label>
              <input class="input" v-model="largeUrl" placeholder="https://..." />
            </div>
            <div class="ssw-field">
              <label>{{ $t('sensitiveWizard.modelName') }}</label>
              <input class="input" v-model="largeModel" :placeholder="$t('sensitiveWizard.largeModelPlaceholder')" />
            </div>
          </div>

          <div class="ssw-card">
            <div class="ssw-card-title">{{ $t('sensitiveWizard.petTitle') }}</div>
            <div class="ssw-status-line">
              {{ $t('sensitiveWizard.statusLabel') }}{{ store.status?.pet?.configured ? $t('sensitiveWizard.statusConfigured', { last4: store.status.pet.key_last4 }) : $t('sensitiveWizard.statusMissingPet') }}
            </div>
            <div class="ssw-field">
              <label>{{ $t('sensitiveWizard.petApiKeyKeep') }}</label>
              <div class="ssw-inline">
                <button v-if="native" class="btn" type="button" @click="nativeSave('pet', petUrl)">{{ $t('sensitiveWizard.nativeSaveBtn') }}</button>
                <input v-else autocomplete="new-password"
                  type="password"
                  class="input"
                  data-test="pet-api-key-input"
                  v-model="petKey"
                  :disabled="!unlocked || petKeyClear"
                  :placeholder="$t('sensitiveWizard.petApiKeyPlaceholder')"
                />
                <button type="button" class="btn btn-sm" @click="petKeyClear = !petKeyClear; if (petKeyClear) petKey = ''">
                  {{ petKeyClear ? $t('sensitiveWizard.cancelClear') : $t('sensitiveWizard.clear') }}
                </button>
              </div>
            </div>
            <div class="ssw-field">
              <label>{{ $t('sensitiveWizard.petApiUrl') }}</label>
              <input class="input" v-model="petUrl" placeholder="https://..." />
            </div>
            <div class="ssw-field">
              <label>{{ $t('sensitiveWizard.petModelName') }}</label>
              <input class="input" v-model="petModel" :placeholder="$t('sensitiveWizard.petModelPlaceholder')" />
            </div>
          </div>
          <button
            type="button"
            class="btn btn-sm"
            data-test="toggle-optional-models"
            @click="showOptionalModels = !showOptionalModels"
          >
            {{ showOptionalModels ? $t('sensitiveWizard.toggleOptionalHide') : $t('sensitiveWizard.toggleOptionalShow') }}
          </button>
          <div v-show="showOptionalModels" class="ssw-optional-models">
          <div v-for="(title, tier) in tiers" :key="tier" class="ssw-card">
            <div class="ssw-card-title">{{ title }}</div>
            <div class="ssw-status-line">{{ store.status?.models?.[tier]?.configured ? $t('sensitiveWizard.statusConfiguredShort', { last4: store.status.models[tier].key_last4 }) : $t('sensitiveWizard.statusMissing') }}</div>
            <label class="ssw-field">{{ $t('sensitiveWizard.apiUrl') }}<input class="input" v-model="extra[tier].url" placeholder="https://…" /></label>
            <div class="ssw-inline">
              <button v-if="native" type="button" class="btn" @click="nativeSave(tier, extra[tier].url)">{{ $t('sensitiveWizard.nativeSaveBtn') }}</button>
              <input v-else class="input" type="password" autocomplete="new-password" :aria-label="title + ' API Key'"
                     :data-test="tier + '-api-key-input'" v-model="extra[tier].key" :placeholder="$t('sensitiveWizard.extraKeyPlaceholder')"
                     :disabled="!unlocked || extra[tier].clear" />
              <button type="button" class="btn btn-sm" @click="extra[tier].clear = !extra[tier].clear; extra[tier].key = ''">{{ extra[tier].clear ? $t('sensitiveWizard.cancelClear') : $t('sensitiveWizard.clear') }}</button>
            </div>
          </div>
          </div>
        </div>

        <!-- Step 2: 主人声音记忆 -->
        <div v-else-if="stepIdx === 1" class="ssw-section" data-test="wizard-step-owner">
          <div v-if="micNeedsAttention" class="ssw-warn ssw-inline-guide" data-test="owner-mic-permission-guide">
            <div>
              <strong>{{ $t('sensitiveWizard.ownerMicNotReady') }}</strong>
              {{ $t('sensitiveWizard.sysState', { state: permLabel(store.status?.permissions?.microphone?.state) }) }}
              <span v-if="browserPerms.microphone !== 'unknown'">{{ $t('sensitiveWizard.pageState', { state: permLabel(browserPerms.microphone) }) }}</span>。
              {{ $t('sensitiveWizard.ownerMicGuidePrefix', { guide: PERM_META.microphone.guide }) }}
            </div>
            <div class="ssw-perm-actions">
              <button
                type="button"
                class="btn btn-sm btn-primary"
                data-test="owner-guide-request-mic"
                :disabled="permBusy.microphone"
                @click="requestSinglePermission('microphone')"
              >
                {{ permBusy.microphone ? $t('sensitiveWizard.checking') : $t('sensitiveWizard.detectMicNow') }}
              </button>
              <button type="button" class="btn btn-sm" @click="openSettings('microphone')">{{ $t('sensitiveWizard.openSettings') }}</button>
            </div>
          </div>
          <OwnerVoiceSetup
            :existing-owner="store.ownerConfigured && !deleteOwnerFlag"
            :existing-owner-name="store.status?.voice?.owner_name || ''"
            v-model:model-owner-name="ownerName"
            v-model:model-replace-existing="replaceExistingOwner"
            v-model:model-old-owner-action="oldOwnerAction"
            v-model:samples="ownerSamples"
            @delete-owner="markDeleteOwner"
          />
          <div v-if="deleteOwnerFlag" class="ssw-warn">
            {{ $t('sensitiveWizard.ownerDeletePending') }}
          </div>
        </div>

        <!-- Step 3: 语音模式 -->
        <div v-else-if="stepIdx === 2" class="ssw-section" data-test="wizard-step-voice">
          <div class="ssw-card">
            <label class="ssw-check-row">
              <input type="checkbox" v-model="voiceprintEnabled" data-test="wizard-voiceprint-enabled" />
              <span>{{ $t('sensitiveWizard.voiceprintEnable') }}</span>
            </label>

            <div class="ssw-radio-group">
              <label class="ssw-radio">
                <input type="radio" value="manual" v-model="requestedMode" data-test="wizard-mode-manual" />
                <span>{{ $t('sensitiveWizard.modeManual') }}</span>
              </label>
              <label class="ssw-radio">
                <input
                  type="radio"
                  value="always_on"
                  v-model="requestedMode"
                  data-test="wizard-mode-always-on"
                />
                <span>{{ ownerOnlyMode ? $t('sensitiveWizard.modeAlwaysOn') : $t('sensitiveWizard.modeAlwaysOnAll') }}</span>
              </label>
            </div>
            <div v-if="!ownerOnlyMode" class="ssw-warn" data-test="wizard-always-on-open-note">
              {{ !willHaveOwner ? $t('sensitiveWizard.needOwnerFirst') : $t('sensitiveWizard.needVoiceprintFirst') }}
            </div>

            <label class="ssw-check-row">
              <input type="checkbox" v-model="voiceEnabled" />
              <span>{{ $t('sensitiveWizard.voiceEnabled') }}</span>
            </label>
            <label class="ssw-check-row">
              <input type="checkbox" v-model="autoSpeak" />
              <span>{{ $t('sensitiveWizard.autoSpeak') }}</span>
            </label>
          </div>
        </div>

        <!-- Step 4: 系统权限 -->
        <div v-else-if="stepIdx === 3" class="ssw-section" data-test="wizard-step-permissions">
          <div class="ssw-perm-toolbar">
            <button type="button" class="btn btn-primary btn-sm" data-test="request-all-perms-btn" @click="toggleRequestAllPerms">
              {{ requestPerms.length === ALL_PERMS.length ? $t('sensitiveWizard.permsAllAdded') : $t('sensitiveWizard.permsAddAll') }}
            </button>
            <button type="button" class="btn btn-sm" data-test="recheck-perms-btn" @click="recheckPermissions">
              {{ $t('sensitiveWizard.permsRecheck') }}
            </button>
          </div>
          <div class="ssw-status-line">
            {{ $t('sensitiveWizard.permsHint') }}
          </div>

          <div class="ssw-perm-list">
            <div
              v-for="item in orderedPermissions"
              :key="item.key"
              class="ssw-perm-item"
              :data-test="`perm-row-${item.key}`"
            >
              <div class="ssw-perm-main">
                <div class="ssw-perm-name">
                  <label class="ssw-perm-check">
                    <input
                      type="checkbox"
                      :checked="requestPerms.includes(item.key)"
                      :data-test="`perm-check-${item.key}`"
                      @change="toggleSinglePerm(item.key)"
                    />
                    <span>{{ item.meta.label }}</span>
                  </label>
                  <span class="ssw-perm-badge" :class="`state-${item.info.state}`">{{ permLabel(item.info.state) }}</span>
                  <span
                    v-if="(item.key === 'microphone' || item.key === 'notifications') && browserPerms[item.key] !== 'unknown'"
                    class="ssw-perm-badge"
                    :data-test="`perm-web-badge-${item.key}`"
                  >
                    {{ $t('sensitiveWizard.pageBadge', { state: permLabel(browserPerms[item.key]) }) }}
                  </span>
                  <span v-if="item.info.restart_required && item.info.state !== 'granted'" class="ssw-perm-restart">{{ $t('sensitiveWizard.restartRequired') }}</span>
                </div>
                <div v-if="item.meta.purpose" class="ssw-perm-purpose">{{ item.meta.purpose }}</div>
                <div class="ssw-perm-msg">{{ item.info.message }}</div>
                <div v-if="item.info.guide || item.meta.guide" class="ssw-perm-guide">
                  {{ $t('sensitiveWizard.guidePath', { guide: item.info.guide || item.meta.guide }) }}
                </div>
              </div>
              <div class="ssw-perm-actions">
                <button
                  v-if="item.info.state !== 'granted' || item.key === 'notifications'"
                  type="button"
                  class="btn btn-sm btn-primary"
                  :data-test="`request-perm-${item.key}`"
                  :disabled="permBusy[item.key]"
                  @click="requestSinglePermission(item.key)"
                >
                  {{ permBusy[item.key] ? $t('sensitiveWizard.checking') : item.meta.actionText }}
                </button>
                <button
                  v-if="(item.info.state !== 'granted' || item.key === 'notifications') && item.info.settings_url"
                  type="button"
                  class="btn btn-sm"
                  :data-test="`open-settings-${item.key}`"
                  @click="openSettings(item.key)"
                >
                  {{ $t('sensitiveWizard.openSettings') }}
                </button>
              </div>
            </div>
          </div>
        </div>

        <!-- Step 5: 确认并应用 -->
        <div v-else class="ssw-section" data-test="wizard-step-confirm">
          <div class="ssw-card">
            <div class="ssw-card-title">{{ $t('sensitiveWizard.summaryTitle') }}</div>
            <ul class="ssw-summary-list">
              <li v-for="(line, i) in summaryLines" :key="i">{{ line }}</li>
            </ul>
          </div>

          <div v-if="submitError" class="ssw-error" data-test="wizard-submit-error">{{ submitError }}</div>
          <div v-if="submitSuccess" class="ssw-success" data-test="wizard-submit-success">
            <div>{{ $t('sensitiveWizard.applySuccess') }}</div>
            <div v-if="submitSuccess.requires_restart" class="ssw-warn" data-test="wizard-restart-notice">
              {{ $t('sensitiveWizard.restartNotice') }}
            </div>
          </div>
        </div>
      </div>

      <div class="modal-footer ssw-footer">
        <button type="button" class="btn" :disabled="stepIdx === 0" @click="stepIdx--">{{ $t('sensitiveWizard.prev') }}</button>
        <div style="flex:1"></div>
        <button
          v-if="stepIdx < STEPS.length - 1"
          type="button"
          class="btn btn-primary"
          data-test="wizard-next-btn"
          @click="stepIdx++"
        >
          {{ $t('sensitiveWizard.next') }}
        </button>
        <button
          v-else-if="!submitSuccess"
          type="button"
          class="btn btn-primary"
          data-test="wizard-apply-btn"
          :disabled="store.applying"
          @click="submitApply"
        >
          {{ store.applying ? $t('sensitiveWizard.applying') : $t('sensitiveWizard.confirmApply') }}
        </button>
        <button
          v-else
          type="button"
          class="btn btn-primary"
          data-test="wizard-done-btn"
          @click="store.closeWizard()"
        >
          {{ $t('sensitiveWizard.done') }}
        </button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.ssw-modal { max-width: 720px; width: 94vw; max-height: 86vh; display: flex; flex-direction: column; }
.ssw-header { display: flex; justify-content: space-between; align-items: center; }
.ssw-steps { display: flex; gap: 6px; padding: 8px 16px; border-bottom: 1px solid var(--border-color, #30363d); flex-wrap: wrap; }
.ssw-step-tab { padding: 4px 10px; border-radius: 6px; border: 1px solid transparent; background: transparent; color: inherit; cursor: pointer; font-size: 12px; }
.ssw-step-tab.active { background: rgba(88, 166, 255, 0.16); border-color: #58a6ff; font-weight: 600; }
.ssw-body { overflow-y: auto; padding: 14px 16px; display: flex; flex-direction: column; gap: 12px; }
.ssw-section { display: flex; flex-direction: column; gap: 12px; }
.ssw-card { padding: 12px; border: 1px solid var(--border-color, #30363d); border-radius: 8px; display: flex; flex-direction: column; gap: 8px; }
.ssw-card-title { font-weight: 600; font-size: 13px; }
.ssw-status-line { font-size: 12px; color: var(--text-muted, #8b949e); }
.ssw-field { display: flex; flex-direction: column; gap: 4px; font-size: 12px; }
.ssw-inline { display: flex; gap: 8px; }
.ssw-inline .input { flex: 1; }
.ssw-check-row { display: flex; align-items: center; gap: 8px; font-size: 13px; cursor: pointer; }
.ssw-radio-group { display: flex; flex-direction: column; gap: 6px; padding: 6px 0; }
.ssw-radio { display: flex; align-items: center; gap: 8px; font-size: 13px; cursor: pointer; }
.ssw-radio.disabled { opacity: 0.55; cursor: not-allowed; }
.ssw-perm-toolbar { display: flex; gap: 8px; flex-wrap: wrap; }
.ssw-perm-list { display: flex; flex-direction: column; gap: 8px; }
.ssw-perm-item { display: flex; justify-content: space-between; align-items: flex-start; gap: 10px; padding: 10px; border: 1px solid var(--border-color, #30363d); border-radius: 8px; }
.ssw-perm-main { flex: 1; min-width: 0; }
.ssw-perm-check { display: inline-flex; align-items: center; gap: 6px; cursor: pointer; }
.ssw-perm-name { font-weight: 600; font-size: 13px; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.ssw-perm-badge { font-size: 11px; padding: 2px 6px; border-radius: 4px; background: rgba(139, 148, 158, 0.2); }
.ssw-perm-badge.state-granted { background: rgba(63, 185, 80, 0.2); color: #3fb950; }
.ssw-perm-badge.state-denied { background: rgba(248, 81, 73, 0.2); color: #f85149; }
.ssw-perm-badge.state-not_determined { background: rgba(210, 153, 34, 0.2); color: #d29922; }
.ssw-perm-restart { font-size: 11px; color: #d29922; }
.ssw-perm-purpose { font-size: 12px; color: inherit; opacity: 0.9; margin-top: 3px; }
.ssw-perm-msg { font-size: 12px; color: var(--text-muted, #8b949e); margin-top: 2px; }
.ssw-perm-guide { font-size: 11px; color: var(--text-muted, #8b949e); margin-top: 3px; }
.ssw-perm-actions { display: flex; gap: 6px; flex-wrap: wrap; flex-shrink: 0; }
.ssw-inline-guide { display: flex; flex-direction: column; gap: 8px; }
.ssw-summary-list { margin: 0; padding-left: 18px; font-size: 13px; line-height: 1.7; }
.ssw-warn { padding: 8px 10px; border-radius: 6px; background: rgba(210, 153, 34, 0.14); color: #d29922; font-size: 12px; }
.ssw-error { padding: 8px 10px; border-radius: 6px; background: rgba(248, 81, 73, 0.14); color: #f85149; font-size: 12px; }
.ssw-success { padding: 10px; border-radius: 6px; background: rgba(63, 185, 80, 0.14); color: #3fb950; font-size: 13px; display: flex; flex-direction: column; gap: 6px; }
.ssw-footer { display: flex; align-items: center; gap: 8px; padding: 12px 16px; border-top: 1px solid var(--border-color, #30363d); }
</style>
