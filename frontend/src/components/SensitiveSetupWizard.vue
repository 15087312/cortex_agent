<script setup>
import { ref, computed, watch, onBeforeUnmount } from 'vue'
import { endpoints } from '@/api.js'
import { useSensitiveSetupStore } from '@/stores/sensitiveSetup.js'
import { useToastStore } from '@/stores/toast.js'
import OwnerVoiceSetup from '@/components/OwnerVoiceSetup.vue'

const store = useSensitiveSetupStore()
const toast = useToastStore()

const STEPS = [
  { id: 'credentials', label: '1. 模型与桌宠凭据' },
  { id: 'owner', label: '2. 主人声音记忆' },
  { id: 'voice', label: '3. 语音模式' },
  { id: 'permissions', label: '4. 系统权限' },
  { id: 'confirm', label: '5. 确认并应用' },
]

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
const PERM_META = {
  microphone: {
    label: '麦克风',
    purpose: '用于实时语音对话、主人声纹录入与语音指令控制',
    guide: '系统设置 → 隐私与安全性 → 麦克风',
    actionText: '立即申请 / 检测',
  },
  notifications: {
    label: '系统通知',
    purpose: '用于桌宠盯屏提醒、定时任务与异常告警横幅推送',
    guide: '系统设置 → 通知',
    actionText: '申请 / 发送测试通知',
  },
  screen_recording: {
    label: '屏幕录制',
    purpose: '用于屏幕理解与 Skydive 桌面辅助观察',
    guide: '系统设置 → 隐私与安全性 → 屏幕录制（授权后需重启）',
    actionText: '立即申请',
  },
  accessibility: {
    label: '辅助功能',
    purpose: '用于后台控件定位与键鼠辅助执行',
    guide: '系统设置 → 隐私与安全性 → 辅助功能（授权后可能需重启）',
    actionText: '立即申请',
  },
}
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
    meta: PERM_META[key] || { label: key, purpose: '', guide: '', actionText: '立即申请' },
    info: perms[key],
  }))
})

const micNeedsAttention = computed(() => {
  const osState = store.status?.permissions?.microphone?.state
  const webState = browserPerms.value.microphone
  return (osState && osState !== 'granted') || webState === 'denied'
})

const native = /QtWebEngine/i.test(navigator.userAgent)
const https = location.protocol === 'https:'
const unlocked = ref(false)
const extra = ref({})
const tiers = {
  medium: '中模型', small: '小模型', memory: '记忆模型', mental: '心智模型',
  vision: '视觉模型', asr: '语音识别', tts: '语音合成',
}
let timer
let countdownTimer
const unlockRemainingSec = ref(0)
let entryId = 0
function lockInputs() {
  entryId++
  clearTimeout(timer)
  clearInterval(countdownTimer)
  unlockRemainingSec.value = 0
  unlocked.value = false
  largeKey.value = petKey.value = ''
  for (const item of Object.values(extra.value)) item.key = ''
}
onBeforeUnmount(lockInputs)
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
    unlockRemainingSec.value = 55
    clearTimeout(timer)
    clearInterval(countdownTimer)
    countdownTimer = setInterval(() => {
      if (unlockRemainingSec.value > 0) unlockRemainingSec.value--
      else clearInterval(countdownTimer)
    }, 1000)
    timer = setTimeout(() => {
      lockInputs()
      toast.show('录入已超时，未提交的密钥已清空', 'warning')
    }, 55000)
  } catch {
    toast.show('无法启用安全录入，请检查本机服务', 'error')
  }
}
async function nativeSave(tier, url) {
  if (window.prompt('cortex:credential', JSON.stringify({ tier, url })) === 'saved') {
    await store.fetchStatus()
    toast.show('已保存到系统凭据库', 'success')
  }
}
function resetExtra(st) {
  extra.value = Object.fromEntries(Object.keys(tiers).map(tier => [tier, {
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
    const idx = STEPS.findIndex((s) => s.id === store.initialStep)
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
const canEnableAlwaysOn = computed(() => willHaveOwner.value && voiceprintEnabled.value)

watch(canEnableAlwaysOn, (allowed) => {
  if (!allowed && requestedMode.value === 'always_on') {
    requestedMode.value = 'manual'
  }
})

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
    requested_mode: canEnableAlwaysOn.value ? requestedMode.value : 'manual',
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
    if (item.clear || item.key.trim()) lines.push(tiers[tier] + (item.clear ? '：清除密钥' : '：替换密钥'))
  }
  if (largeKeyClear.value) lines.push('主模型 API Key：清除')
  else if (largeKey.value.trim()) lines.push('主模型 API Key：更新为新密钥（不显示明文）')
  if (petKeyClear.value) lines.push('桌宠 API Key：清除')
  else if (petKey.value.trim()) lines.push('桌宠 API Key：更新为新密钥（不显示明文）')
  if (deleteOwnerFlag.value) lines.push('主人声纹：删除现有主人声纹（常开麦克风将停用）')
  else if (hasReadySamples.value) lines.push(`主人声纹：提交 3 段语音样本（称呼：${ownerName.value || '主人'}）`)
  lines.push(`语音模式：${(canEnableAlwaysOn.value && requestedMode.value === 'always_on') ? '常开（仅主人）' : '手动录音'}`)
  lines.push(`声纹识别开关：${voiceprintEnabled.value ? '开启' : '关闭'}`)
  if (requestPerms.value.length) {
    const labels = requestPerms.value.map(k => PERM_META[k]?.label || k)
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
      toast.show(`${PERM_META[key]?.label || key}：${st.message || '已授权'}`, 'success')
    } else if (st?.message) {
      toast.show(`${PERM_META[key]?.label || key}：${st.message}`, 'warning')
    }
  } catch (e) {
    toast.show(e?.body?.message || e?.message || `申请 ${PERM_META[key]?.label || key} 权限失败`, 'error')
  } finally {
    permBusy.value = { ...permBusy.value, [key]: false }
  }
}

async function recheckPermissions() {
  await Promise.all([store.fetchStatus(), detectBrowserPermissions()])
  toast.show('已重新检测系统与页面权限状态', 'info')
}

async function openSettings(perm) {
  try {
    await store.openSystemSettings(perm)
  } catch {}
}

function markDeleteOwner() {
  deleteOwnerFlag.value = true
  ownerSamples.value = [null, null, null]
  requestedMode.value = 'manual'
}

async function submitApply() {
  submitError.value = ''
  submitSuccess.value = null
  const samples = hasReadySamples.value ? ownerSamples.value.filter(Boolean) : []
  try {
    const payload = buildPayload()
    const res = await store.applyAll(payload, samples)
    lockInputs()
    submitSuccess.value = res
    toast.show('敏感配置已统一应用', 'success')
  } catch (e) {
    submitError.value = e?.body?.message || e?.body?.error?.message || e?.message || '应用失败'
  }
}

function permLabel(state) {
  const map = {
    granted: '已授权',
    denied: '已拒绝',
    not_determined: '未申请',
    restricted: '受限制',
    unknown: '未知（需手动确认）',
  }
  return map[state] || state || '未知'
}
</script>

<template>
  <div v-if="store.wizardOpen" class="modal-overlay" data-test="sensitive-setup-wizard">
    <div class="modal ssw-modal">
      <div class="modal-header ssw-header">
        <span>敏感配置与系统权限向导</span>
        <button type="button" class="btn btn-sm" data-test="wizard-close-btn" @click="store.closeWizard()">关闭</button>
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
          <p v-if="native">在系统窗口输入密钥并立即保存对应服务地址。录入将停止 Skydive，暂停截屏和工具调用 65 秒。其他设置请单独应用。</p>
          <p v-else-if="!https">录入密钥请使用桌面客户端或本机 HTTPS 页面。普通 HTTP 页面无法输入新密钥。</p>
          <div v-else>
            <button type="button" class="btn" data-test="unlock" @click="unlock">开启 55 秒安全录入</button>
            <span v-if="unlocked && unlockRemainingSec > 0" style="margin-left:10px;font-size:12px;color:var(--warning);font-weight:600">
              剩余 {{ unlockRemainingSec }} 秒（超时自动清空）
            </span>
            <p>开启后将停止 Skydive，暂停截屏和工具调用 65 秒。超时会清空未提交的密钥。</p>
          </div>
          <div class="ssw-card">
            <div class="ssw-card-title">主模型凭据 (Large Model)</div>
            <div class="ssw-status-line">
              状态：{{ store.status?.models?.large?.configured ? `已配置（尾号 ${store.status.models.large.key_last4}）` : '未配置' }}
            </div>
            <div class="ssw-field">
              <label>API Key（留空保持不变）</label>
              <div class="ssw-inline">
                <button v-if="native" class="btn" type="button" @click="nativeSave('large', largeUrl)">安全输入并保存</button>
                <input v-else autocomplete="new-password"
                  type="password"
                  class="input"
                  data-test="large-api-key-input"
                  v-model="largeKey"
                  :disabled="!unlocked || largeKeyClear"
                  placeholder="输入新 API Key（不回显旧值）"
                />
                <button type="button" class="btn btn-sm" @click="largeKeyClear = !largeKeyClear; if (largeKeyClear) largeKey = ''">
                  {{ largeKeyClear ? '取消清除' : '清除' }}
                </button>
              </div>
            </div>
            <div class="ssw-field">
              <label>API URL</label>
              <input class="input" v-model="largeUrl" placeholder="https://..." />
            </div>
            <div class="ssw-field">
              <label>模型名称</label>
              <input class="input" v-model="largeModel" placeholder="例如 gemini-2.5-flash / deepseek-chat" />
            </div>
          </div>

          <div class="ssw-card">
            <div class="ssw-card-title">桌宠独立凭据</div>
            <div class="ssw-status-line">
              状态：{{ store.status?.pet?.configured ? `已配置（尾号 ${store.status.pet.key_last4}）` : '未配置（回退主模型）' }}
            </div>
            <div class="ssw-field">
              <label>桌宠 API Key（留空保持不变）</label>
              <div class="ssw-inline">
                <button v-if="native" class="btn" type="button" @click="nativeSave('pet', petUrl)">安全输入并保存</button>
                <input v-else autocomplete="new-password"
                  type="password"
                  class="input"
                  data-test="pet-api-key-input"
                  v-model="petKey"
                  :disabled="!unlocked || petKeyClear"
                  placeholder="输入新桌宠 API Key"
                />
                <button type="button" class="btn btn-sm" @click="petKeyClear = !petKeyClear; if (petKeyClear) petKey = ''">
                  {{ petKeyClear ? '取消清除' : '清除' }}
                </button>
              </div>
            </div>
            <div class="ssw-field">
              <label>桌宠 API URL</label>
              <input class="input" v-model="petUrl" placeholder="https://..." />
            </div>
            <div class="ssw-field">
              <label>桌宠模型名称</label>
              <input class="input" v-model="petModel" placeholder="例如 deepseek-chat" />
            </div>
          </div>
          <div v-for="(title, tier) in tiers" :key="tier" class="ssw-card">
            <div class="ssw-card-title">{{ title }}</div>
            <div class="ssw-status-line">{{ store.status?.models?.[tier]?.configured ? '已配置 · 尾号 ' + store.status.models[tier].key_last4 : '未配置' }}</div>
            <label class="ssw-field">API URL<input class="input" v-model="extra[tier].url" placeholder="https://…" /></label>
            <div class="ssw-inline">
              <button v-if="native" type="button" class="btn" @click="nativeSave(tier, extra[tier].url)">安全输入并保存</button>
              <input v-else class="input" type="password" autocomplete="new-password" :aria-label="title + ' API Key'"
                     :data-test="tier + '-api-key-input'" v-model="extra[tier].key" placeholder="新 API Key（留空保持不变）"
                     :disabled="!unlocked || extra[tier].clear" />
              <button type="button" class="btn btn-sm" @click="extra[tier].clear = !extra[tier].clear; extra[tier].key = ''">{{ extra[tier].clear ? '取消清除' : '清除' }}</button>
            </div>
          </div>
        </div>

        <!-- Step 2: 主人声音记忆 -->
        <div v-else-if="stepIdx === 1" class="ssw-section" data-test="wizard-step-owner">
          <div v-if="micNeedsAttention" class="ssw-warn ssw-inline-guide" data-test="owner-mic-permission-guide">
            <div>
              <strong>麦克风权限尚未就绪：</strong>
              系统状态「{{ permLabel(store.status?.permissions?.microphone?.state) }}」
              <span v-if="browserPerms.microphone !== 'unknown'"> · 页面状态「{{ permLabel(browserPerms.microphone) }}」</span>。
              录入主人声音前请先完成麦克风授权（{{ PERM_META.microphone.guide }}）。
            </div>
            <div class="ssw-perm-actions">
              <button
                type="button"
                class="btn btn-sm btn-primary"
                data-test="owner-guide-request-mic"
                :disabled="permBusy.microphone"
                @click="requestSinglePermission('microphone')"
              >
                {{ permBusy.microphone ? '检测中...' : '立即检测并授权麦克风' }}
              </button>
              <button type="button" class="btn btn-sm" @click="openSettings('microphone')">打开系统设置</button>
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
            已标记删除现有主人声纹，点击最后一步「确认并应用」后立即生效并停用常开麦克风。
          </div>
        </div>

        <!-- Step 3: 语音模式 -->
        <div v-else-if="stepIdx === 2" class="ssw-section" data-test="wizard-step-voice">
          <div class="ssw-card">
            <label class="ssw-check-row">
              <input type="checkbox" v-model="voiceprintEnabled" data-test="wizard-voiceprint-enabled" />
              <span>启用声纹识别验证（开启常开麦克风的必要条件）</span>
            </label>

            <div class="ssw-radio-group">
              <label class="ssw-radio">
                <input type="radio" value="manual" v-model="requestedMode" data-test="wizard-mode-manual" />
                <span>手动录音（点击录音，录完即停）</span>
              </label>
              <label class="ssw-radio" :class="{ disabled: !canEnableAlwaysOn }">
                <input
                  type="radio"
                  value="always_on"
                  v-model="requestedMode"
                  :disabled="!canEnableAlwaysOn"
                  data-test="wizard-mode-always-on"
                />
                <span>常开麦克风（仅主人声音进入上下文）</span>
              </label>
            </div>
            <div v-if="!canEnableAlwaysOn" class="ssw-warn" data-test="wizard-always-on-blocked">
              {{ !willHaveOwner ? '先录入主人声音记忆，才能开启常开麦克风。' : '请先开启声纹识别开关，才能开启常开麦克风。' }}
            </div>

            <label class="ssw-check-row">
              <input type="checkbox" v-model="voiceEnabled" />
              <span>启用桌宠语音回复播报</span>
            </label>
            <label class="ssw-check-row">
              <input type="checkbox" v-model="autoSpeak" />
              <span>自动朗读桌宠文本输出</span>
            </label>
          </div>
        </div>

        <!-- Step 4: 系统权限 -->
        <div v-else-if="stepIdx === 3" class="ssw-section" data-test="wizard-step-permissions">
          <div class="ssw-perm-toolbar">
            <button type="button" class="btn btn-primary btn-sm" data-test="request-all-perms-btn" @click="toggleRequestAllPerms">
              {{ requestPerms.length === ALL_PERMS.length ? '已加入提交：全部 4 项权限（含麦克风与通知）' : '一键加入全部权限（麦克风/通知/录屏/辅助）' }}
            </button>
            <button type="button" class="btn btn-sm" data-test="recheck-perms-btn" @click="recheckPermissions">
              重新检测（不弹窗）
            </button>
          </div>
          <div class="ssw-status-line">
            可点击每项右侧「立即申请 / 检测」当场完成授权测试，也可勾选后随最后一步统一申请。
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
                    页面：{{ permLabel(browserPerms[item.key]) }}
                  </span>
                  <span v-if="item.info.restart_required && item.info.state !== 'granted'" class="ssw-perm-restart">需重启生效</span>
                </div>
                <div v-if="item.meta.purpose" class="ssw-perm-purpose">{{ item.meta.purpose }}</div>
                <div class="ssw-perm-msg">{{ item.info.message }}</div>
                <div v-if="item.info.guide || item.meta.guide" class="ssw-perm-guide">
                  引导路径：{{ item.info.guide || item.meta.guide }}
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
                  {{ permBusy[item.key] ? '检测中...' : item.meta.actionText }}
                </button>
                <button
                  v-if="(item.info.state !== 'granted' || item.key === 'notifications') && item.info.settings_url"
                  type="button"
                  class="btn btn-sm"
                  :data-test="`open-settings-${item.key}`"
                  @click="openSettings(item.key)"
                >
                  打开系统设置
                </button>
              </div>
            </div>
          </div>
        </div>

        <!-- Step 5: 确认并应用 -->
        <div v-else class="ssw-section" data-test="wizard-step-confirm">
          <div class="ssw-card">
            <div class="ssw-card-title">变更摘要（不展示任何密钥明文）</div>
            <ul class="ssw-summary-list">
              <li v-for="(line, i) in summaryLines" :key="i">{{ line }}</li>
            </ul>
          </div>

          <div v-if="submitError" class="ssw-error" data-test="wizard-submit-error">{{ submitError }}</div>
          <div v-if="submitSuccess" class="ssw-success" data-test="wizard-submit-success">
            <div>已成功应用配置！</div>
            <div v-if="submitSuccess.requires_restart" class="ssw-warn" data-test="wizard-restart-notice">
              部分系统权限（如屏幕录制/辅助功能）需要重启应用后生效。
            </div>
          </div>
        </div>
      </div>

      <div class="modal-footer ssw-footer">
        <button type="button" class="btn" :disabled="stepIdx === 0" @click="stepIdx--">上一步</button>
        <div style="flex:1"></div>
        <button
          v-if="stepIdx < STEPS.length - 1"
          type="button"
          class="btn btn-primary"
          data-test="wizard-next-btn"
          @click="stepIdx++"
        >
          下一步
        </button>
        <button
          v-else-if="!submitSuccess"
          type="button"
          class="btn btn-primary"
          data-test="wizard-apply-btn"
          :disabled="store.applying"
          @click="submitApply"
        >
          {{ store.applying ? '应用中...' : '确认并一次性应用' }}
        </button>
        <button
          v-else
          type="button"
          class="btn btn-primary"
          data-test="wizard-done-btn"
          @click="store.closeWizard()"
        >
          完成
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
