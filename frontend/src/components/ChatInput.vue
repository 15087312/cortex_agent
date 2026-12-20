<script setup>
import { ref, computed, onMounted, onUnmounted, getCurrentInstance } from 'vue'
import { getActivePinia } from 'pinia'
import Icon from '@/components/Icon.vue'
import { useI18n } from 'vue-i18n'
import { endpoints } from '@/api.js'
import { useConfigStore } from '@/stores/config.js'
import { usePrompt } from '@/composables/useDialog.js'
import { pickAudioMimeType, ensureMicAvailable, formatMicError } from '@/utils/audio.js'

const props = defineProps({
  processing: { type: Boolean, default: false },
  // 有待审批/待回答请求时输入区被接管（Phase 4.b）：先处理上方横幅，不能直接发新消息
  blocked: { type: Boolean, default: false },
  hint: { type: String, default: '' },
})

const emit = defineEmits(['send', 'toast'])
const { t } = useI18n()
const promptDialog = usePrompt()

function _resolveConfigStore() {
  const provides = getCurrentInstance()?.appContext?.provides
  if (provides && Object.getOwnPropertySymbols(provides).some(s => String(s) === 'Symbol(pinia)')) {
    return useConfigStore()
  }
  const active = getActivePinia()
  return active ? useConfigStore(active) : null
}

const configStore = _resolveConfigStore()
const fallbackConfig = ref({ WORKSPACE_DIR: '', EXECUTION_MODE: 'edit' })

const input = ref('')
const attachments = ref([])
const dragging = ref(false)
const fieldRef = ref(null)
// 联网搜索开关：纯对话模式可据此让后端先搜索互联网再回答
const webSearch = ref(false)
// 技能选择（用户手动注入）：仅在用户显式选择时全文注入该技能，默认空 = 不注入
const skillId = ref('')
const skillList = ref([])
const skillOpen = ref(false)
const skillLabel = computed(() => {
  if (!skillId.value) return t('chatInput.skillNone')
  const s = skillList.value.find(x => x.id === skillId.value)
  return s ? s.name : skillId.value
})

// ── 工作区设置 & 对话框权限模式（共享全局配置，实时生效） ──
const workspaceOpen = ref(false)
const workspacePicking = ref(false)
const permOpen = ref(false)

const PERM_MODES = [
  { value: 'plan', labelKey: 'chatInput.permPlan', descKey: 'chatInput.permPlanDesc', tone: 'safe' },
  { value: 'edit', labelKey: 'chatInput.permEdit', descKey: 'chatInput.permEditDesc', tone: 'normal' },
  { value: 'control', labelKey: 'chatInput.permControl', descKey: 'chatInput.permControlDesc', tone: 'strict' },
  { value: 'yolo', labelKey: 'chatInput.permYolo', descKey: 'chatInput.permYoloDesc', tone: 'warn' },
  { value: 'nocheck', labelKey: 'chatInput.permNocheck', descKey: 'chatInput.permNocheckDesc', tone: 'danger' },
]

const workspaceDir = computed(() => {
  const raw = configStore ? configStore.config?.WORKSPACE_DIR : fallbackConfig.value.WORKSPACE_DIR
  return raw ? String(raw).trim() : ''
})

const workspaceLabel = computed(() => {
  const p = workspaceDir.value
  if (!p) return t('chatInput.workspaceUnlimitedShort')
  const cleaned = p.replace(/[\\/]+$/, '')
  const parts = cleaned.split(/[\\/]/).filter(Boolean)
  return parts.length > 0 ? parts[parts.length - 1] : cleaned
})

const workspaceTitle = computed(() => {
  if (workspaceDir.value) return `${t('chatInput.workspaceCurrent')}: ${workspaceDir.value}`
  return t('chatInput.workspaceTitle')
})

const executionMode = computed(() => {
  const raw = configStore ? configStore.config?.EXECUTION_MODE : fallbackConfig.value.EXECUTION_MODE
  return raw ? String(raw) : 'edit'
})

const currentPerm = computed(() => PERM_MODES.find(m => m.value === executionMode.value) || PERM_MODES[1])

async function loadRuntimeConfig() {
  if (configStore) {
    if (!configStore.config || Object.keys(configStore.config).length === 0) {
      await configStore.loadConfig().catch(() => {})
    }
    return
  }
  try {
    const r = await endpoints.config()
    const d = r?.data || r || {}
    if (d && typeof d === 'object') {
      fallbackConfig.value = { ...fallbackConfig.value, ...d }
    }
  } catch {}
}

async function persistConfig(key, value) {
  if (configStore) {
    await configStore.updateConfig(key, value)
  } else {
    await endpoints.updateConfig(key, value)
    fallbackConfig.value = { ...fallbackConfig.value, [key]: value }
  }
}

function toggleSkillMenu() {
  skillOpen.value = !skillOpen.value
  if (skillOpen.value) { workspaceOpen.value = false; permOpen.value = false }
}

function toggleWorkspaceMenu() {
  workspaceOpen.value = !workspaceOpen.value
  if (workspaceOpen.value) { permOpen.value = false; skillOpen.value = false }
}

function togglePermMenu() {
  permOpen.value = !permOpen.value
  if (permOpen.value) { workspaceOpen.value = false; skillOpen.value = false }
}

async function pickWorkspaceFolder() {
  workspaceOpen.value = false
  if (workspacePicking.value) return
  workspacePicking.value = true
  try {
    const r = await endpoints.pickFolder(workspaceDir.value, t('chatInput.workspaceTitle'))
    if (r?.data?.cancelled) return
    const selected = (r?.data?.path || '').trim()
    if (!selected) return
    await persistConfig('WORKSPACE_DIR', selected)
    emit('toast', { message: t('chatInput.workspaceUpdated', { path: selected }), type: 'success' })
  } catch (e) {
    const detail = e?.body?.error?.message || e?.message || ''
    emit('toast', { message: detail ? `${t('chatInput.workspacePickFailed')}: ${detail}` : t('chatInput.workspacePickFailed'), type: 'error' })
  } finally {
    workspacePicking.value = false
  }
}

async function inputWorkspacePath() {
  workspaceOpen.value = false
  const nv = await promptDialog(t('chatInput.workspacePrompt'), workspaceDir.value)
  if (nv === null) return
  const trimmed = String(nv).trim()
  try {
    await persistConfig('WORKSPACE_DIR', trimmed)
    emit('toast', {
      message: trimmed ? t('chatInput.workspaceUpdated', { path: trimmed }) : t('chatInput.workspaceUnlimitedMsg'),
      type: 'success',
    })
  } catch (e) {
    const detail = e?.body?.error?.message || e?.message || ''
    emit('toast', { message: detail ? `${t('chatInput.workspacePickFailed')}: ${detail}` : t('chatInput.workspacePickFailed'), type: 'error' })
  }
}

async function clearWorkspace() {
  workspaceOpen.value = false
  try {
    await persistConfig('WORKSPACE_DIR', '')
    emit('toast', { message: t('chatInput.workspaceUnlimitedMsg'), type: 'success' })
  } catch (e) {
    const detail = e?.body?.error?.message || e?.message || ''
    emit('toast', { message: detail ? `${t('chatInput.workspacePickFailed')}: ${detail}` : t('chatInput.workspacePickFailed'), type: 'error' })
  }
}

async function selectPermMode(mode) {
  permOpen.value = false
  if (mode === executionMode.value) return
  const item = PERM_MODES.find(m => m.value === mode)
  try {
    await persistConfig('EXECUTION_MODE', mode)
    emit('toast', {
      message: t('chatInput.permUpdated', { mode: item ? t(item.labelKey) : mode }),
      type: 'success',
    })
  } catch (e) {
    const detail = e?.body?.error?.message || e?.message || ''
    emit('toast', { message: detail ? `${t('chatInput.permUpdateFailed')}: ${detail}` : t('chatInput.permUpdateFailed'), type: 'error' })
  }
}

async function loadSkills() {
  try {
    const r = await fetch('/api/management/skills', { headers: { Accept: 'application/json' } })
    const d = await r.json()
    if (d.success) skillList.value = (d.data?.skills || []).filter(s => s.enabled !== false)
  } catch {}
}

function pickSkill(id) {
  skillId.value = id
  skillOpen.value = false
}

function _onDocClick(e) {
  if (skillOpen.value && !e.target.closest?.('.chat-skill-picker')) skillOpen.value = false
  if (workspaceOpen.value && !e.target.closest?.('.chat-workspace-picker')) workspaceOpen.value = false
  if (permOpen.value && !e.target.closest?.('.chat-perm-picker')) permOpen.value = false
}

// ── 语音录制 ──
const recording = ref(false)
let mediaRecorder = null
let audioChunks = []

async function toggleRecording() {
  if (recording.value) {
    stopRecording()
  } else {
    await startRecording()
  }
}

let activeStream = null

async function startRecording() {
  let stream = null
  try {
    ensureMicAvailable()
    stream = await navigator.mediaDevices.getUserMedia({ audio: true })
    activeStream = stream
    const mime = pickAudioMimeType()
    mediaRecorder = mime ? new MediaRecorder(stream, { mimeType: mime }) : new MediaRecorder(stream)
    audioChunks = []

    mediaRecorder.ondataavailable = (e) => {
      if (e.data.size > 0) audioChunks.push(e.data)
    }

    mediaRecorder.onstop = async () => {
      try { stream.getTracks().forEach(t => t.stop()) } catch {}
      if (activeStream === stream) activeStream = null
      const blob = new Blob(audioChunks, { type: mediaRecorder?.mimeType || mime || 'audio/webm' })
      audioChunks = []
      await transcribeAudio(blob)
    }

    mediaRecorder.start()
    recording.value = true
  } catch (e) {
    if (stream) {
      try { stream.getTracks().forEach(t => t.stop()) } catch {}
      if (activeStream === stream) activeStream = null
    }
    emit('toast', { message: formatMicError(e) || t('chatInput.micError'), type: 'error' })
  }
}

function stopRecording() {
  if (mediaRecorder && mediaRecorder.state !== 'inactive') {
    mediaRecorder.stop()
    recording.value = false
  }
}

async function transcribeAudio(blob) {
  try {
    const r = await endpoints.recognizeSpeech(blob)
    if (r?.success && r.data?.text) {
      input.value += (input.value ? ' ' : '') + r.data.text
      autoResize()
    } else {
      emit('toast', { message: t('chatInput.transcribeFailed'), type: 'error' })
    }
  } catch {
    emit('toast', { message: t('chatInput.transcribeFailed'), type: 'error' })
  }
}

// 输入框最大高度（超出滚动），自动随输入文字增长/收缩
const MAX_INPUT_H = 160

function autoResize() {
  const el = fieldRef.value
  if (!el) return
  el.style.height = 'auto'
  el.style.height = Math.min(el.scrollHeight, MAX_INPUT_H) + 'px'
  el.style.overflowY = el.scrollHeight > MAX_INPUT_H ? 'auto' : 'hidden'
}

function _focusField() {
  if (fieldRef.value) { fieldRef.value.focus(); fieldRef.value.setSelectionRange?.(fieldRef.value.value.length, fieldRef.value.value.length) }
}
function _onFocusRequest() { _focusField() }

onMounted(() => {
  window.addEventListener('cortex-focus-input', _onFocusRequest)
  document.addEventListener('click', _onDocClick)
  loadSkills()
  loadRuntimeConfig()
  autoResize()
})
onUnmounted(() => {
  window.removeEventListener('cortex-focus-input', _onFocusRequest)
  document.removeEventListener('click', _onDocClick)
  if (mediaRecorder && mediaRecorder.state !== 'inactive') {
    try { mediaRecorder.stop() } catch {}
  }
  if (activeStream) {
    try { activeStream.getTracks().forEach(t => t.stop()) } catch {}
    activeStream = null
  }
})

function handleSend() {
  if (props.processing || props.blocked) return
  const text = input.value.trim()
  const atts = attachments.value
  if (!text && atts.length === 0) return
  emit('send', { text, attachments: atts.map(a => ({ type: a.type, name: a.name, data: a.data })), webSearch: webSearch.value, skillId: skillId.value })
  input.value = ''
  attachments.value = []
  autoResize()
}

function handleKeydown(e) {
  if (e.key === 'Enter' && !e.shiftKey) {
    e.preventDefault()
    handleSend()
  }
}

function handleFiles(fileList) {
  const files = fileList || []
  for (const file of files) {
    const isImage = file.type.startsWith('image/')
    const isVideo = file.type.startsWith('video/')
    // 图片 >1MB、文本/pdf >1MB 拒收；视频放行到 50MB（后端 VIDEO_MAX_SIZE_MB 同值守卫）
    const tooLarge = isVideo ? file.size >= 1024 * 1024 * 50 : (!isImage && file.size >= 1024 * 1024)
    if (tooLarge) {
      emit('toast', { message: t('chatInput.fileTooLarge'), type: 'error' })
      continue
    }
    const reader = new FileReader()
    reader.onload = (e) => {
      attachments.value.push({ type: file.type || (isImage ? 'image/*' : isVideo ? 'video/*' : 'application/octet-stream'), data: e.target.result, name: file.name })
    }
    reader.readAsDataURL(file)
  }
}

function handlePaste(e) {
  const items = e.clipboardData?.items
  if (!items) return
  for (const item of items) {
    if (item.type.startsWith('image/')) {
      e.preventDefault()
      handleFiles([item.getAsFile()])
      return
    }
  }
}

function handleDragOver(e) {
  if (e.dataTransfer?.types?.includes('Files')) {
    e.preventDefault()
    dragging.value = true
  }
}

function handleDragLeave() {
  dragging.value = false
}

function handleDrop(e) {
  dragging.value = false
  const files = e.dataTransfer?.files
  if (files && files.length > 0) {
    e.preventDefault()
    handleFiles(files)
  }
}

function removeAttachment(i) {
  attachments.value.splice(i, 1)
}
</script>

<template>
  <div
    class="chat-input-area"
    :class="{ 'drag-over': dragging }"
    @dragover="handleDragOver"
    @dragleave="handleDragLeave"
    @drop="handleDrop"
  >
    <div v-if="attachments.length > 0" class="chat-attachments">
      <div v-for="(att, i) in attachments" :key="i" class="chat-attachment-item">
        <img v-if="att.type && att.type.startsWith('image/')" :src="att.data" class="chat-attachment-thumb" />
        <span v-else class="chat-attachment-file"><Icon name="file" :size="12" /> {{ att.name }}</span>
        <button class="chat-attachment-remove" @click="removeAttachment(i)">✕</button>
      </div>
    </div>
    <div class="chat-input-wrapper">
      <div class="chat-input-toolbar">
        <button class="chat-btn-icon" @click="$refs.fileInput.click()" :title="$t('chatInput.uploadFile')"><Icon name="paperclip" :size="16" /></button>
        <button class="chat-btn-icon" :class="{ 'chat-btn-recording': recording }" @click="toggleRecording" :title="recording ? $t('chatInput.stopRecording') : $t('chatInput.startRecording')"><Icon name="mic" :size="16" /></button>
        <button class="chat-btn-icon" :class="{ 'chat-btn-active': webSearch }" @click="webSearch = !webSearch" :title="$t('chatInput.webSearch')"><Icon name="globe" :size="16" /></button>
        <div class="chat-skill-picker">
          <button class="chat-btn-icon" :class="{ 'chat-btn-active': !!skillId }" @click.stop="toggleSkillMenu" :title="$t('chatInput.skillPick')"><Icon name="sparkles" :size="16" /></button>
          <div v-if="skillOpen" class="chat-skill-menu">
            <button class="chat-skill-item" :class="{ 'is-active': !skillId }" @click="pickSkill('')">{{ $t('chatInput.skillNone') }}</button>
            <button
              v-for="s in skillList"
              :key="s.id"
              class="chat-skill-item"
              :class="{ 'is-active': skillId === s.id }"
              :title="s.description"
              @click="pickSkill(s.id)"
            >{{ s.name }}</button>
            <div v-if="skillList.length === 0" class="chat-skill-empty">{{ $t('chatInput.skillEmpty') }}</div>
          </div>
        </div>
        <input ref="fileInput" type="file" multiple accept="image/*,.pdf,.txt,video/*" hidden @change="handleFiles($event.target.files)" />
      </div>
      <textarea
        ref="fieldRef"
        class="chat-input-field"
        v-model="input"
        :placeholder="blocked ? $t('chatInput.pendingPlaceholder') : (processing ? $t('chatInput.thinkingPlaceholder') : $t('chatInput.inputPlaceholder'))"
        rows="1"
        style="resize: none; overflow-y: hidden; line-height: 1.5; box-sizing: border-box;"
        @input="autoResize"
        @keydown="handleKeydown"
        @paste="handlePaste"
      ></textarea>
      <div class="chat-input-actions">
        <span v-if="hint" class="chat-input-hint">{{ hint }}</span>
        <slot name="actions" />
        <button class="chat-send-btn" :disabled="processing || blocked" @click="handleSend"><Icon name="send" :size="16" /></button>
      </div>
    </div>
    <div class="chat-context-bar">
      <!-- 工作区目录快捷选择 -->
      <div class="chat-workspace-picker">
        <button
          type="button"
          class="chat-context-chip"
          :class="{ 'is-bound': !!workspaceDir }"
          :disabled="workspacePicking"
          :title="workspaceTitle"
          @click.stop="toggleWorkspaceMenu"
        >
          <Icon name="folder" :size="13" />
          <span class="chat-context-chip-label">{{ workspaceLabel }}</span>
        </button>
        <div v-if="workspaceOpen" class="chat-popover-menu chat-workspace-menu">
          <div v-if="workspaceDir" class="chat-popover-path" :title="workspaceDir">{{ workspaceDir }}</div>
          <button type="button" class="chat-popover-item" @click="pickWorkspaceFolder">
            <span class="chat-popover-item-title">{{ $t('chatInput.workspacePickFolder') }}</span>
          </button>
          <button type="button" class="chat-popover-item" @click="inputWorkspacePath">
            <span class="chat-popover-item-title">{{ $t('chatInput.workspaceManualInput') }}</span>
          </button>
          <button
            type="button"
            class="chat-popover-item"
            :class="{ 'is-active': !workspaceDir }"
            @click="clearWorkspace"
          >
            <span class="chat-popover-item-title">{{ $t('chatInput.workspaceClear') }}</span>
          </button>
        </div>
      </div>

      <!-- 对话框工具权限模式快捷切换 -->
      <div class="chat-perm-picker">
        <button
          type="button"
          class="chat-context-chip"
          :class="'tone-' + currentPerm.tone"
          :title="$t('chatInput.permTitle') + ' · ' + $t(currentPerm.descKey)"
          @click.stop="togglePermMenu"
        >
          <Icon name="shield" :size="13" />
          <span class="chat-context-chip-label">{{ $t(currentPerm.labelKey) }}</span>
        </button>
        <div v-if="permOpen" class="chat-popover-menu chat-perm-menu">
          <div class="chat-popover-header">{{ $t('chatInput.permTitle') }}</div>
          <button
            v-for="m in PERM_MODES"
            :key="m.value"
            type="button"
            class="chat-popover-item"
            :class="[{ 'is-active': executionMode === m.value }, 'tone-' + m.tone]"
            @click="selectPermMode(m.value)"
          >
            <span class="chat-popover-item-title">{{ $t(m.labelKey) }}</span>
            <span class="chat-popover-item-desc">{{ $t(m.descKey) }}</span>
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
