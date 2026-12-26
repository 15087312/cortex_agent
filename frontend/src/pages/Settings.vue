<script setup>
import { ref, computed, watch, nextTick, onMounted, onUnmounted } from 'vue'
import { endpoints, request, formatApiError } from '@/api.js'
import { renderMarkdown } from '@/utils/markdown.js'
import { sanitizeHtml } from '@/utils/sanitize.js'
import { blobToWav16k } from '@/utils/audioWav.js'
import { useConfigStore } from '@/stores/config.js'
import { useSensitiveSetupStore, SENSITIVE_CONFIG_KEYS } from '@/stores/sensitiveSetup.js'
import { useToastStore } from '@/stores/toast.js'
import { useConfirm, usePrompt } from '@/composables/useDialog.js'
import Icon from '@/components/Icon.vue'
import RiskSettingsPanel from '@/components/RiskSettingsPanel.vue'
import { useI18n } from 'vue-i18n'
import { useLocaleStore } from '@/stores/locale.js'
import { locales } from '@/i18n/index.js'

const { t } = useI18n()
const localeStore = useLocaleStore()
const toast = useToastStore()
const prompt = usePrompt()
const confirm = useConfirm()
const configStore = useConfigStore()
const sensitiveSetup = useSensitiveSetupStore()
const appVersion = __APP_VERSION__

/* ── Tabs ── */
const tabGroups = [
  { labelKey: 'settings.group.user', tabs: ['chat', 'perception', 'memory'] },
  { labelKey: 'settings.group.advanced', tabs: ['system', 'advanced', 'general', 'auth', 'about'] },
]
const activeTab = ref('chat')

/* ── 记忆库 ── */
const memoryLibs = ref([])
const memoryCurrent = ref('')
const newLibName = ref('')
async function loadMemoryLibs() {
  // 失败自动重试（最多 3 次）——首次加载可能撞上后端初始化/网络抖动，
  // 不再静默置空（无兜底/无重试/无报错），最终失败给 toast 提示
  for (let attempt = 1; attempt <= 3; attempt++) {
    try {
      const r = await endpoints.memoryLibs()
      memoryLibs.value = (r.data && r.data.libs) || []
      memoryCurrent.value = (r.data && r.data.current) || ''
      return true
    } catch (e) {
      if (attempt < 3) {
        await new Promise(r => setTimeout(r, 400 * attempt))
        continue
      }
      memoryLibs.value = []
      toast.show(t('settings.memory.loadFailed') + ': ' + (e.body?.error?.message || e.status || t('settings.networkError')), 'error')
    }
  }
  return false
}

// 切到「记忆库」/「感知」/「系统」tab 时按需刷新动态列表
watch(activeTab, (v) => {
  if (v === 'memory') loadMemoryLibs()
  if (v === 'perception') loadSpeakers()
  if (v === 'system') {
    loadDoctor()
    restoreActiveInstallTask()
  }
})
async function switchLib(name) {
  try {
    await endpoints.switchMemoryLib(name)
    memoryCurrent.value = name
    toast.show(t('settings.memory.switchedTo') + ': ' + name, 'success')
    await loadMemoryLibs()
  } catch (e) { toast.show(t('settings.memory.switchFailed') + ': ' + (e.body?.error?.message || e.status), 'error') }
}
async function createLib() {
  const name = newLibName.value.trim()
  if (!name) return
  try {
    await endpoints.createMemoryLib(name)
    newLibName.value = ''
    toast.show(t('settings.memory.created') + ': ' + name, 'success')
    await loadMemoryLibs()
  } catch (e) { toast.show(t('settings.memory.createFailed') + ': ' + (e.body?.error?.message || e.status), 'error') }
}
async function renameLib(lib) {
  const newName = await prompt(t('settings.memory.renameTitle'), lib.name)
  if (newName === null || !newName.trim() || newName.trim() === lib.name) return
  try {
    await endpoints.renameMemoryLib(lib.name, newName.trim())
    toast.show(t('settings.memory.renamed'), 'success')
    await loadMemoryLibs()
  } catch (e) { toast.show(t('settings.memory.renameFailed') + ': ' + (e.body?.error?.message || e.status), 'error') }
}
async function deleteLib(lib) {
  if (!(await confirm(t('settings.memory.deleteConfirm', { name: lib.name })))) return
  const hint = lib.name === '默认' ? t('settings.memory.deleteDefaultHint') : ''
  if (!(await confirm(t('settings.memory.deleteConfirm2', { name: lib.name, hint })))) return
  try {
    await endpoints.deleteMemoryLib(lib.name)
    toast.show(t('settings.memory.physicallyDeleted') + ': ' + lib.name, 'success')
    await loadMemoryLibs()
  } catch (e) { toast.show(t('settings.memory.deleteFailed') + ': ' + (e.body?.error?.message || e.status), 'error') }
}

/* ── Config keys (persisted to backend) ── */
const CK = {
  launchAtStartup: 'launch_at_startup',
  preventSleep: 'prevent_sleep',
  allowLocation: 'allow_geolocation',
  shortcutKeys: 'shortcut_keys',
  storagePath: 'storage_path',
}

function _bool(v, fallback) {
  if (v === true || v === 'true' || v === 1 || v === '1') return true
  if (v === false || v === 'false' || v === 0 || v === '0') return false
  return fallback
}
function _str(v, fallback) { return v != null ? String(v) : fallback }

/** 保存 Cortex 配置（非敏感配置直接保存；敏感配置统一交由敏感配置向导提交；失败回滚） */
async function saveCfg(k, v) {
  if (SENSITIVE_CONFIG_KEYS.has(String(k || '').toUpperCase())) {
    toast.show('密钥类配置请在安全向导中保存', 'info')
    sensitiveSetup.openWizard('credentials')
    return
  }
  const hasPrev = Object.prototype.hasOwnProperty.call(configStore.config, k)
  const prev = configStore.config[k]
  configStore.$patch((state) => { state.config = { ...state.config, [k]: v } })
  try { await configStore.updateConfig(k, v); toast.show(k + ' ' + t('settings.updated'), 'success') }
  catch (e) {
    configStore.$patch((state) => {
      const next = { ...state.config }
      if (hasPrev) next[k] = prev
      else delete next[k]
      state.config = next
    })
    toast.show(t('settings.saveFailed') + ': ' + formatApiError(e, ''), 'error')
  }
}
function boolCfg(k, fallback) { return computed({ get: () => _bool(configStore.config[k], fallback), set: (v) => saveCfg(k, v) }) }
function numCfg(k, fallback) {
  return computed({
    get: () => { const v = configStore.config[k]; return v != null && v !== '' ? Number(v) : fallback },
    set: (v) => saveCfg(k, Number(v)),
  })
}
function txtCfg(k, fallback) { return computed({ get: () => _str(configStore.config[k], fallback), set: (v) => saveCfg(k, String(v ?? '').trim() || '') }) }
function segCfg(k, fallback) { return computed({ get: () => _str(configStore.config[k], fallback), set: (v) => saveCfg(k, v) }) }

const cortexMode = segCfg('CORTEX_MODE', 'agent')
const execMode = segCfg('EXECUTION_MODE', 'edit')
const cortexModeOptions = [
  { value: 'agent', labelKey: 'settings.chat.agentMode', tone: 'info' },
  { value: 'chatonly', labelKey: 'settings.chat.chatonlyMode', tone: 'neutral' },
  { value: 'risk', labelKey: 'settings.chat.riskMode', tone: 'purple', dataTest: 'mode-risk-btn' },
]
const execModeOptions = [
  { value: 'plan', labelKey: 'settings.chat.plan', tone: 'info' },
  { value: 'edit', labelKey: 'common.confirm', tone: 'success' },
  { value: 'yolo', labelKey: 'settings.chat.yolo', tone: 'warning' },
  { value: 'control', labelKey: 'settings.chat.control', tone: 'warning' },
  { value: 'nocheck', labelKey: 'settings.chat.nocheck', tone: 'danger' },
]
const userName = txtCfg('USER_NAME', '用户')
const searchEnginePriority = txtCfg('SEARCH_ENGINE_PRIORITY', '')
const searxngUrl = txtCfg('SEARXNG_URL', '')

/* ── 工作区目录（可选择文件夹或清空不限制） ── */
const workspaceDirInput = ref('')
const workspacePicking = ref(false)
const workspaceDirValue = computed(() => _str(configStore.config.WORKSPACE_DIR, '').trim())
watch(() => configStore.config.WORKSPACE_DIR, (v) => {
  workspaceDirInput.value = _str(v, '')
}, { immediate: true })

async function saveWorkspaceDir(rawPath) {
  const val = String(rawPath ?? '').trim()
  try {
    await configStore.updateConfig('WORKSPACE_DIR', val)
    workspaceDirInput.value = _str(configStore.config.WORKSPACE_DIR, val)
    toast.show('WORKSPACE_DIR ' + t('settings.updated'), 'success')
  } catch (e) {
    workspaceDirInput.value = workspaceDirValue.value
    toast.show(t('settings.saveFailed') + ': ' + (e.body?.error?.message || e.status || ''), 'error')
  }
}

async function pickWorkspaceFolder() {
  if (workspacePicking.value) return
  workspacePicking.value = true
  try {
    const r = await endpoints.pickFolder(workspaceDirInput.value, t('settings.chat.workspaceTitle'))
    if (r?.data?.cancelled) return
    const selected = String(r?.data?.path || '').trim()
    if (!selected) return
    await saveWorkspaceDir(selected)
  } catch (e) {
    toast.show(t('settings.chat.workspacePickFailed') + ': ' + (e.body?.error?.message || e.message || e.status || ''), 'error')
  } finally {
    workspacePicking.value = false
  }
}

async function clearWorkspaceDir() {
  await saveWorkspaceDir('')
}
const ttsEnabled = boolCfg('OUTPUT_TTS_ENABLED', false)
const mentalEnabled = boolCfg('MENTAL_ACTIVITY_ENABLED', true)
const memorySummaryEnabled = boolCfg('MEMORY_SUMMARY_ENABLED', true)
const memoryExtractThreshold = numCfg('MEMORY_EXTRACT_THRESHOLD', 30)
// DESKTOP_PET_ENABLED 开关已统一移至桌宠页面（Pet.vue）

onMounted(() => {
  loadDoctor()
})

/* ── 系统体检（doctor 自检，/api/system/doctor）── */
const doctor = ref(null)
const doctorLoading = ref(false)
const doctorError = ref('')
async function loadDoctor() {
  doctorLoading.value = true
  doctorError.value = ''
  try {
    const r = await endpoints.doctor()
    doctor.value = r?.data || null
  } catch (e) {
    doctor.value = null
    doctorError.value = formatApiError(e, t('settings.networkError'))
  }
  finally { doctorLoading.value = false }
}

/* ── 第三方许可声明（GPL ffmpeg 源码获取告知）── */
const showLicenses = ref(false)
const licensesContent = ref('')
async function showLicensesModal() {
  try {
    const r = await endpoints.licenses()
    licensesContent.value = r?.data?.content || t('settings.general.licensesMissing')
  } catch (e) {
    licensesContent.value = t('settings.general.licensesMissing')
  }
  showLicenses.value = true
}

/* ── 法律声明与免责条款（本地工具定位，不提供任何 AI 服务）── */
const defaultLegalNotice = (typeof __LEGAL_NOTICE__ === 'string' && __LEGAL_NOTICE__) ? __LEGAL_NOTICE__ : ''
const showLegal = ref(false)
const legalContent = ref(defaultLegalNotice)
const legalHtml = computed(() =>
  sanitizeHtml(renderMarkdown(legalContent.value || defaultLegalNotice || t('settings.general.legalFallback')))
)
async function showLegalModal() {
  if (defaultLegalNotice && !legalContent.value) {
    legalContent.value = defaultLegalNotice
  }
  try {
    const r = await endpoints.legal()
    legalContent.value = r?.data?.content || defaultLegalNotice || t('settings.general.legalFallback')
  } catch (e) {
    legalContent.value = defaultLegalNotice || t('settings.general.legalFallback')
  }
  showLegal.value = true
}
const doctorFailed = computed(() => (doctor.value?.checks || []).filter(c => !c.ok && c.severity === 'required' && c.name).map(c => c.name))
const doctorItemKeys = {
  ffmpeg: 'settings.doctor.items.ffmpeg',
  llm_keys: 'settings.doctor.items.llmKeys',
  vision_keys: 'settings.doctor.items.visionKeys',
  embedding_models: 'settings.doctor.items.embeddingModels',
  whisper: 'settings.doctor.items.whisper',
  pyaudio: 'settings.doctor.items.pyaudio',
  pynput: 'settings.doctor.items.pynput',
  pyautogui: 'settings.doctor.items.pyautogui',
  pyserial: 'settings.doctor.items.pyserial',
  flac: 'settings.doctor.items.flac',
  whisper_weights: 'settings.doctor.items.whisperWeights',
  resemblyzer: 'settings.doctor.items.resemblyzer',
  vision_local_deps: 'settings.doctor.items.visionLocalDeps',
}

/* ── 左侧导航搜索过滤 ── */
const settingsSearch = ref('')
const tabSearchKeywords = {
  chat: 'chat model api url provider context search workspace 对话 模型 搜索 工作区 上下文',
  perception: 'perception voice asr vision speaker screen mental 感知 语音 视觉 声纹 屏幕 心智',
  memory: 'memory summary extract library 记忆 摘要 库',
  system: 'system doctor log debug worker download ffmpeg whisper 系统 体检 日志 下载',
  advanced: 'advanced attention interrupt causal 高级 注意力 中断 因果',
  general: 'general shortcut startup sleep location storage legal license 通用 快捷键 启动 休眠 位置 存储 许可 法律',
  auth: 'auth key token secret config runtime 授权 密钥 配置',
  about: 'about version update diagnostic 关于 版本 更新 诊断',
}
const filteredTabGroups = computed(() => {
  const q = settingsSearch.value.trim().toLowerCase()
  if (!q) return tabGroups
  return tabGroups
    .map(g => ({
      ...g,
      tabs: g.tabs.filter(tab => {
        const label = String(t('settings.tabs.' + tab) || '').toLowerCase()
        const kw = String(tabSearchKeywords[tab] || '').toLowerCase()
        return tab.includes(q) || label.includes(q) || kw.includes(q)
      }),
    }))
    .filter(g => g.tabs.length > 0)
})
watch(settingsSearch, () => {
  const groups = filteredTabGroups.value
  const visibleTabs = groups.flatMap(g => g.tabs)
  if (visibleTabs.length && !visibleTabs.includes(activeTab.value)) {
    activeTab.value = visibleTabs[0]
  }
})

/* ── 依赖选择与真实进度下载（设置 → 系统）── */
const selectedComponents = ref([])
const activeInstallTask = ref(null)
const installCancelling = ref(false)
const expandedLogItems = ref({})
let _installAbort = null
let _installPollTimer = null

const isInstallRunning = computed(() => {
  const st = activeInstallTask.value?.status
  return st === 'pending' || st === 'running'
})
const missingInstallable = computed(() =>
  (doctor.value?.checks || []).filter((c) => !c.ok && c.installable)
)
const standardMissingInstallable = computed(() =>
  missingInstallable.value.filter((c) => !c.heavy_memory)
)

function isComponentSelected(name) {
  return selectedComponents.value.includes(name)
}
function toggleComponentSelection(name) {
  if (isComponentSelected(name)) {
    selectedComponents.value = selectedComponents.value.filter((x) => x !== name)
  } else {
    selectedComponents.value = [...selectedComponents.value, name]
  }
}
function selectStandardMissing() {
  selectedComponents.value = standardMissingInstallable.value.map((c) => c.name)
}
function clearComponentSelection() {
  selectedComponents.value = []
}
function toggleInstallLog(comp) {
  expandedLogItems.value = { ...expandedLogItems.value, [comp]: !expandedLogItems.value[comp] }
}
function fmtDownloadBytes(n) {
  const v = Number(n) || 0
  if (v <= 0) return ''
  if (v < 1024) return `${v} B`
  if (v < 1024 * 1024) return `${(v / 1024).toFixed(1)} KB`
  return `${(v / (1024 * 1024)).toFixed(1)} MB`
}
function installStatusText(st) {
  const map = {
    pending: 'settings.doctor.statusPending',
    running: 'settings.doctor.statusRunning',
    installed: 'settings.doctor.statusInstalled',
    already_installed: 'settings.doctor.statusAlready',
    failed: 'settings.doctor.statusFailed',
    cancelled: 'settings.doctor.statusCancelled',
  }
  return t(map[st] || st || '')
}

let _installUnmounted = false

function _stopInstallWatchers() {
  if (_installAbort) { try { _installAbort.abort() } catch {} _installAbort = null }
  if (_installPollTimer) { clearInterval(_installPollTimer); _installPollTimer = null }
}

async function _handleInstallTerminal(snap) {
  _stopInstallWatchers()
  installCancelling.value = false
  if (snap.status === 'done') toast.show(t('settings.doctor.downloadDone'), 'success')
  else if (snap.status === 'partial') toast.show(t('settings.doctor.downloadPartial'), 'warning')
  else if (snap.status === 'cancelled') toast.show(t('settings.doctor.downloadCancelled'), 'info')
  else if (snap.status === 'failed') toast.show(t('settings.doctor.downloadFailed'), 'error')
  // 移除已成功安装的勾选项并刷新系统体检状态
  const doneSet = new Set(
    (snap.items || [])
      .filter((it) => it.status === 'installed' || it.status === 'already_installed')
      .map((it) => it.component)
  )
  if (doneSet.size) {
    selectedComponents.value = selectedComponents.value.filter((c) => !doneSet.has(c))
  }
  await loadDoctor()
}

function _startPollingInstallTask(taskId) {
  if (_installPollTimer) return
  _installPollTimer = setInterval(async () => {
    try {
      const r = await endpoints.getInstallTask(taskId)
      const snap = r?.data || null
      if (!snap) { _stopInstallWatchers(); return }
      activeInstallTask.value = snap
      if (snap.status !== 'pending' && snap.status !== 'running') {
        await _handleInstallTerminal(snap)
      }
    } catch {
      _stopInstallWatchers()
    }
  }, 400)
}

function _watchInstallTask(taskId) {
  _stopInstallWatchers()
  if (typeof endpoints.streamInstallTask === 'function') {
    const ctrl = new AbortController()
    _installAbort = ctrl
    endpoints.streamInstallTask(
      taskId,
      (snap) => {
        activeInstallTask.value = snap
        if (snap.status !== 'pending' && snap.status !== 'running') {
          _handleInstallTerminal(snap)
        }
      },
      ctrl.signal,
    ).catch(() => {
      if (_installUnmounted || ctrl.signal.aborted) return
      // SSE 断开或环境不支持流式 body 时无缝退化为轮询，确保进度条始终实时更新
      if (activeInstallTask.value?.task_id === taskId && isInstallRunning.value) {
        _startPollingInstallTask(taskId)
      }
    })
  } else {
    _startPollingInstallTask(taskId)
  }
}

async function startComponentDownload(components) {
  const list = (components || []).filter(Boolean)
  if (!list.length) {
    toast.show(t('settings.doctor.selectAtLeastOne'), 'warning')
    return
  }
  if (isInstallRunning.value) return
  installCancelling.value = false
  try {
    const r = await endpoints.startInstallTask(list)
    const snap = r?.data || null
    if (!snap?.task_id) {
      toast.show(t('settings.doctor.downloadFailed'), 'error')
      return
    }
    activeInstallTask.value = snap
    if (snap.status === 'pending' || snap.status === 'running') {
      _watchInstallTask(snap.task_id)
    } else {
      await _handleInstallTerminal(snap)
    }
  } catch (e) {
    toast.show(t('settings.doctor.downloadFailed') + ': ' + (e.body?.error?.message || e.message || e.status || ''), 'error')
  }
}

async function cancelComponentDownload() {
  const tid = activeInstallTask.value?.task_id
  if (!tid || installCancelling.value) return
  installCancelling.value = true
  try {
    const r = await endpoints.cancelInstallTask(tid)
    if (r?.data) activeInstallTask.value = r.data
  } catch {}
}

async function restoreActiveInstallTask() {
  if (isInstallRunning.value) return
  if (typeof endpoints.listInstallTasks !== 'function') return
  try {
    const r = await endpoints.listInstallTasks()
    const tasks = r?.data?.tasks || []
    const running = tasks.find((tk) => tk.status === 'running' || tk.status === 'pending')
    if (running) {
      activeInstallTask.value = running
      _watchInstallTask(running.task_id)
    }
  } catch {}
}

onUnmounted(() => {
  _installUnmounted = true
  _stopInstallWatchers()
  if (_speakerRecorder && _speakerRecorder.state !== 'inactive') {
    try {
      _speakerRecorder.onstop = null
      _speakerRecorder.stop()
    } catch {}
    _speakerRecorder = null
  }
  if (_speakerStream) {
    try { _speakerStream.getTracks().forEach(tr => tr.stop()) } catch {}
    _speakerStream = null
  }
})
const debugEnabled = boolCfg('DEBUG', false)
const loggingEnabled = boolCfg('LOGGING_ENABLED', true)
const logLevel = segCfg('LOG_LEVEL', 'INFO')
const maxWorkers = numCfg('MAX_WORKERS', 4)

/* ── 感知系统模块开关 ── */
const perceptionEnabled = boolCfg('PERCEPTION_ENABLED', true)
const perceptionScreen = boolCfg('PERCEPTION_SCREEN_ENABLED', true)
const screenDiff = boolCfg('SCREEN_DIFF_ENABLED', true)
const perceptionMcp = boolCfg('PERCEPTION_MCP_ENABLED', true)
const perceptionInternal = boolCfg('PERCEPTION_INTERNAL_ENABLED', true)
const spatialEnhancement = boolCfg('SPATIAL_ENHANCEMENT_ENABLED', false)

/* ── 视频识别（ffmpeg 分段采样 → 图片视觉模型）── */
const videoAnalysisEnabled = boolCfg('VIDEO_ANALYSIS_ENABLED', true)
const videoSegmentSeconds = numCfg('VIDEO_SEGMENT_SECONDS', 30)
const videoFramesPerSegment = numCfg('VIDEO_FRAMES_PER_SEGMENT', 4)
const videoMaxDuration = numCfg('VIDEO_MAX_DURATION_SECONDS', 600)
const videoMaxTotalFrames = numCfg('VIDEO_MAX_TOTAL_FRAMES', 60)
const videoFrameWidth = numCfg('VIDEO_FRAME_WIDTH', 768)

/* ── 技能系统 ── */
const skillsEnabled = boolCfg('SKILLS_ENABLED', true)

/* ── 语音识别（Skydive 实时全双工 / Whisper） ── */
const voiceEnabled = boolCfg('PERCEPTION_VOICE_ENABLED', true)
const voiceModel = segCfg('PERCEPTION_VOICE_MODEL', 'tiny')
const voiceLanguage = txtCfg('PERCEPTION_VOICE_LANGUAGE', 'zh')
const voiceEnergy = numCfg('PERCEPTION_VOICE_ENERGY_THRESHOLD', 300)
const voiceMaxDuration = numCfg('PERCEPTION_VOICE_MAX_DURATION', 60)
const voiceBackend = segCfg('PERCEPTION_VOICE_BACKEND', 'local')
const voiceApiKey = txtCfg('PERCEPTION_VOICE_API_KEY', '')
const voiceApiUrl = txtCfg('PERCEPTION_VOICE_API_URL', '')
const voiceApiModel = txtCfg('PERCEPTION_VOICE_API_MODEL', '')
const ttsBackend = segCfg('OUTPUT_TTS_BACKEND', 'local')
const ttsApiKey = txtCfg('OUTPUT_TTS_API_KEY', '')
const ttsApiUrl = txtCfg('OUTPUT_TTS_API_URL', '')
const ttsApiModel = txtCfg('OUTPUT_TTS_API_MODEL', '')
const ttsApiVoice = txtCfg('OUTPUT_TTS_API_VOICE', '')

/* ── 声纹识别（说话人管理） ── */
const voiceprintEnabled = boolCfg('VOICEPRINT_ENABLED', false)
const voiceprintThreshold = numCfg('VOICEPRINT_THRESHOLD', 0.75)
const voiceprintAutoRegister = boolCfg('VOICEPRINT_AUTO_REGISTER', false)
const speakers = ref([])
const speakersLoading = ref(false)
const newSpeakerName = ref('')
const speakerBusy = ref(false)
const speakerRecording = ref(false)
const speakerIdentifyResult = ref(null)
let _speakerRecorder = null
let _speakerStream = null
let _speakerChunks = []

async function loadSpeakers() {
  speakersLoading.value = true
  try {
    const r = await endpoints.listSpeakers()
    speakers.value = r?.data?.speakers || r?.speakers || []
  } catch {
    speakers.value = []
  } finally {
    speakersLoading.value = false
  }
}

async function registerSpeakerBlob(blob) {
  const name = newSpeakerName.value.trim()
  if (!name) { toast.show(t('settings.voiceprint.needName'), 'warning'); return }
  speakerBusy.value = true
  try {
    const r = await endpoints.registerSpeaker(blob, name)
    if (r?.success !== false) {
      toast.show(t('settings.voiceprint.registered', { name }), 'success')
      newSpeakerName.value = ''
      await loadSpeakers()
    } else {
      toast.show(t('settings.voiceprint.registerFailed') + ': ' + (r?.message || r?.error?.message || ''), 'error')
    }
  } catch (e) {
    toast.show(t('settings.voiceprint.registerFailed') + ': ' + (e.message || ''), 'error')
  } finally {
    speakerBusy.value = false
  }
}

async function identifySpeakerBlob(blob) {
  speakerBusy.value = true
  speakerIdentifyResult.value = null
  try {
    const r = await endpoints.identifySpeaker(blob, voiceprintThreshold.value)
    const d = r?.data || r || {}
    speakerIdentifyResult.value = d
    const sim = Math.round((Number(d.similarity) || 0) * 100)
    if (d.identified && d.speaker) {
      toast.show(t('settings.voiceprint.identifiedResult', { speaker: d.speaker, sim }), 'success')
    } else {
      toast.show(t('settings.voiceprint.unidentifiedResult', { sim }), 'info')
    }
  } catch (e) {
    toast.show(t('settings.voiceprint.identifyFailed') + ': ' + (e.message || ''), 'error')
  } finally {
    speakerBusy.value = false
  }
}

async function onSpeakerFileRegister(e) {
  const file = e?.target?.files?.[0]
  if (e?.target) e.target.value = ''
  if (!file) return
  await registerSpeakerBlob(file)
}

async function onSpeakerFileIdentify(e) {
  const file = e?.target?.files?.[0]
  if (e?.target) e.target.value = ''
  if (!file) return
  await identifySpeakerBlob(file)
}

async function toggleRecordSpeaker() {
  if (speakerRecording.value && _speakerRecorder) {
    _speakerRecorder.stop()
    return
  }
  if (!newSpeakerName.value.trim()) {
    toast.show(t('settings.voiceprint.needName'), 'warning')
    return
  }
  try {
    _speakerStream = await navigator.mediaDevices.getUserMedia({ audio: true })
    _speakerChunks = []
    _speakerRecorder = new MediaRecorder(_speakerStream)
    _speakerRecorder.ondataavailable = (ev) => { if (ev.data && ev.data.size) _speakerChunks.push(ev.data) }
    _speakerRecorder.onstop = async () => {
      speakerRecording.value = false
      const rawBlob = new Blob(_speakerChunks, { type: _speakerRecorder?.mimeType || 'audio/webm' })
      if (_speakerStream) { _speakerStream.getTracks().forEach(tr => tr.stop()); _speakerStream = null }
      _speakerRecorder = null
      if (rawBlob.size > 0) {
        const wavBlob = await blobToWav16k(rawBlob)
        await registerSpeakerBlob(wavBlob)
      }
    }
    _speakerRecorder.start()
    speakerRecording.value = true
  } catch {
    speakerRecording.value = false
    toast.show(t('settings.voiceprint.micDenied'), 'error')
  }
}

async function deleteSpeakerProfile(name) {
  if (!(await confirm(t('settings.voiceprint.deleteConfirm', { name })))) return
  speakerBusy.value = true
  try {
    const r = await endpoints.deleteSpeaker(name)
    if (r?.success !== false) {
      toast.show(t('settings.voiceprint.deleted', { name }), 'success')
      await loadSpeakers()
    } else {
      toast.show(t('settings.voiceprint.deleteFailed'), 'error')
    }
  } catch (e) {
    toast.show(t('settings.voiceprint.deleteFailed') + ': ' + (e.message || ''), 'error')
  } finally {
    speakerBusy.value = false
  }
}
async function openFolder(folder) {
  try {
    const d = await request('POST', '/management/open-folder', { folder })
    if (d?.success === false) toast.show(t('settings.openFolderFailed') + ': ' + (d.error?.message || ''), 'error')
  } catch (e) { toast.show(t('settings.openFolderFailed') + ': ' + formatApiError(e, ''), 'error') }
}

const installingDeps = ref(false)
const installResult = ref(null)

async function installVoiceDeps() {
  installingDeps.value = true
  installResult.value = null
  try {
    const r = await endpoints.installVoiceDeps()
    if (r.success) {
      installResult.value = r.data
      toast.show(r.data.message, 'success')
    } else {
      installResult.value = r.data
      toast.show(t('settings.installFailed') + ': ' + (r.data?.message || ''), 'error')
    }
  } catch (e) {
    toast.show(t('settings.installFailed') + ': ' + (e.message || ''), 'error')
  } finally {
    installingDeps.value = false
  }
}

/* ── 主模型配置（大/中/小三层，持久化到 ~/.cortex/settings.json）── */
const modelTiers = [
  { key: 'LARGE', labelKey: 'settings.modelTiers.large', hintKey: 'settings.modelTiers.largeHint' },
  { key: 'MEDIUM', labelKey: 'settings.modelTiers.medium', hintKey: 'settings.modelTiers.mediumHint' },
  { key: 'SMALL', labelKey: 'settings.modelTiers.small', hintKey: 'settings.modelTiers.smallHint' },
]
const modelForm = ref({
  LARGE: { API_KEY: '', API_URL: '', NAME: '', API_FORMAT: '', PROVIDER: '', CONTEXT_LENGTH: 0, MAX_TOKENS: 0, SUPPLIER: '', ENABLE_THINKING: true, ENABLE_IMAGE: true },
  MEDIUM: { API_KEY: '', API_URL: '', NAME: '', PROVIDER: '', CONTEXT_LENGTH: 0, MAX_TOKENS: 0, SUPPLIER: '', ENABLE_THINKING: true, ENABLE_IMAGE: true },
  SMALL: { API_KEY: '', API_URL: '', NAME: '', PROVIDER: '', CONTEXT_LENGTH: 0, MAX_TOKENS: 0, SUPPLIER: '', ENABLE_THINKING: true, ENABLE_IMAGE: true },
})
const modelSaving = ref(false)
// 上下文管理：注入口径（ratio 窗口比例 / messages 条数 / tokens 数）
const contextLimitMode = segCfg('CONTEXT_LIMIT_MODE', 'ratio')
const contextMaxMessages = numCfg('CHAT_CONTEXT_MAX_MESSAGES', 20)
const contextMaxTokens = numCfg('CHAT_CONTEXT_MAX_TOKENS', 32000)
const contextCompressPercent = computed({
  get: () => Math.round(Number(configStore.config.CONTEXT_COMPRESS_RATIO ?? 0.8) * 100),
  set: (v) => {
    const pct = Math.min(95, Math.max(5, Math.round(Number(v) || 0)))
    saveCfg('CONTEXT_COMPRESS_RATIO', pct / 100)
  },
})

function loadModelForm() {
  const c = configStore.config
  for (const t of modelTiers) {
    modelForm.value[t.key].API_KEY = _str(c[t.key + '_MODEL_API_KEY'], '')
    modelForm.value[t.key].API_URL = _str(c[t.key + '_MODEL_API_URL'], '')
    modelForm.value[t.key].NAME = _str(c[t.key + '_MODEL_NAME'], '')
    modelForm.value[t.key].PROVIDER = _str(c[t.key + '_MODEL_PROVIDER'], '')
    modelForm.value[t.key].CONTEXT_LENGTH = Number(c[t.key + '_MODEL_CONTEXT_LENGTH'] ?? 0) || 0
    modelForm.value[t.key].MAX_TOKENS = Number(c[t.key + '_MODEL_MAX_TOKENS'] ?? 0) || 0
    modelForm.value[t.key].SUPPLIER = _str(c[t.key + '_MODEL_OPENROUTER_SUPPLIER'], '')
    if (t.key === 'LARGE') modelForm.value[t.key].API_FORMAT = _str(c.LARGE_MODEL_API_FORMAT, '')
    modelForm.value[t.key].ENABLE_THINKING = c[t.key + '_MODEL_ENABLE_THINKING'] !== false && c[t.key + '_MODEL_ENABLE_THINKING'] !== 'false'
    modelForm.value[t.key].ENABLE_IMAGE = c[t.key + '_MODEL_ENABLE_IMAGE'] !== false && c[t.key + '_MODEL_ENABLE_IMAGE'] !== 'false'
  }
}

/** 该层模型是否接入 OpenRouter（用于条件显示「供应商」设置项） */
function tierIsOpenRouter(tier) {
  const url = (modelForm.value[tier.key].API_URL || '').toLowerCase()
  if (url.includes('openrouter')) return true
  const formProv = (modelForm.value[tier.key].PROVIDER || '').toLowerCase()
  if (formProv.includes('openrouter')) return true
  const prov = _str(configStore.config[tier.key + '_MODEL_PROVIDER'], '').toLowerCase()
  return prov.includes('openrouter')
}

async function saveModelForm() {
  const c = configStore.config
  modelSaving.value = true
  try {
    const updates = []
    for (const t of modelTiers) {
      // [表单字段名, 配置 key 后缀]；SUPPLIER → OPENROUTER_SUPPLIER（仅 OpenRouter 生效）
      const fields = [
        ['API_KEY', 'API_KEY'],
        ['API_URL', 'API_URL'],
        ['NAME', 'NAME'],
        ['PROVIDER', 'PROVIDER'],
        ['SUPPLIER', 'OPENROUTER_SUPPLIER'],
      ]
      if (t.key === 'LARGE') fields.push(['API_FORMAT', 'API_FORMAT'])
      for (const [suffix, cfgSuffix] of fields) {
        const key = t.key + '_MODEL_' + cfgSuffix
        const val = (modelForm.value[t.key][suffix] || '').trim()
        const old = _str(c[t.key + '_MODEL_' + cfgSuffix], '')
        if (val !== old) updates.push([key, val])
      }
      // 上下文窗口：按模型层级独立配置（0 = 回退全局 CONTEXT_WINDOW_SIZE）
      const ctxKey = t.key + '_MODEL_CONTEXT_LENGTH'
      const ctxVal = Math.max(0, Math.round(Number(modelForm.value[t.key].CONTEXT_LENGTH) || 0))
      const ctxOld = Math.max(0, Math.round(Number(c[ctxKey]) || 0))
      if (ctxVal !== ctxOld) updates.push([ctxKey, ctxVal])
      // 最大输出 token：按模型层级独立配置（0 = 回退默认 40000）
      const outKey = t.key + '_MODEL_MAX_TOKENS'
      const outVal = Math.max(0, Math.round(Number(modelForm.value[t.key].MAX_TOKENS) || 0))
      const outOld = Math.max(0, Math.round(Number(c[outKey]) || 0))
      if (outVal !== outOld) updates.push([outKey, outVal])
      // 布尔字段：ENABLE_THINKING, ENABLE_IMAGE
      for (const boolField of ['ENABLE_THINKING', 'ENABLE_IMAGE']) {
        const key = t.key + '_MODEL_' + boolField
        const val = modelForm.value[t.key][boolField]
        const old = c[key]
        const oldBool = old !== false && old !== 'false'
        if (val !== oldBool) updates.push([key, val])
      }
    }
    if (updates.length === 0) { toast.show(t('settings.model.noChange'), 'info'); return }
    // 串行保存：每个 PUT 触发后端重建模型实例，并发会交错导致竞态
    for (const [k, v] of updates) {
      await configStore.updateConfig(k, v)
    }
    toast.show(t('settings.model.saved'), 'success')
    loadModelForm()
  } catch (e) { toast.show(t('settings.saveFailed') + ': ' + (e.body?.error?.message || e.status), 'error') }
  finally { modelSaving.value = false }
}

/* ── 记忆总结专用模型 API（留空则回退视觉模型/小模型）── */
const memoryModelForm = ref({
  PROVIDER: '',
  API_URL: '',
  API_KEY: '',
  NAME: '',
  API_FORMAT: '',
  SUPPLIER: '',
})
const memoryModelSaving = ref(false)
const memoryModelIsOpenRouter = computed(() => {
  const url = (memoryModelForm.value.API_URL || '').toLowerCase()
  const prov = (memoryModelForm.value.PROVIDER || '').toLowerCase()
  return url.includes('openrouter') || prov.includes('openrouter')
})

function loadMemoryModelForm() {
  const c = configStore.config
  memoryModelForm.value.PROVIDER = _str(c.MEMORY_MODEL_PROVIDER, '')
  memoryModelForm.value.API_URL = _str(c.MEMORY_MODEL_API_URL, '')
  memoryModelForm.value.API_KEY = _str(c.MEMORY_MODEL_API_KEY, '')
  memoryModelForm.value.NAME = _str(c.MEMORY_MODEL_NAME, '')
  memoryModelForm.value.API_FORMAT = _str(c.MEMORY_MODEL_API_FORMAT, '')
  memoryModelForm.value.SUPPLIER = _str(c.MEMORY_MODEL_OPENROUTER_SUPPLIER, '')
}

async function saveMemoryModelForm() {
  const c = configStore.config
  memoryModelSaving.value = true
  try {
    const fields = [
      ['PROVIDER', 'MEMORY_MODEL_PROVIDER'],
      ['API_URL', 'MEMORY_MODEL_API_URL'],
      ['API_KEY', 'MEMORY_MODEL_API_KEY'],
      ['NAME', 'MEMORY_MODEL_NAME'],
      ['API_FORMAT', 'MEMORY_MODEL_API_FORMAT'],
      ['SUPPLIER', 'MEMORY_MODEL_OPENROUTER_SUPPLIER'],
    ]
    const updates = []
    for (const [field, cfgKey] of fields) {
      const val = (memoryModelForm.value[field] || '').trim()
      const old = _str(c[cfgKey], '')
      if (val !== old) updates.push([cfgKey, val])
    }
    if (updates.length === 0) { toast.show(t('settings.model.noChange'), 'info'); return }
    for (const [k, v] of updates) {
      await configStore.updateConfig(k, v)
    }
    toast.show(t('settings.perception.memoryModelSaved'), 'success')
    loadMemoryModelForm()
  } catch (e) { toast.show(t('settings.saveFailed') + ': ' + (e.body?.error?.message || e.status), 'error') }
  finally { memoryModelSaving.value = false }
}

/* ── 心理活动专用模型 API（留空则回退小模型/expert 档）── */
const mentalModelForm = ref({
  PROVIDER: '',
  API_URL: '',
  API_KEY: '',
  NAME: '',
  API_FORMAT: '',
  SUPPLIER: '',
  MAX_TOKENS: '1500',
  TEMPERATURE: '0.7',
})
const mentalModelSaving = ref(false)
const mentalModelIsOpenRouter = computed(() => {
  const url = (mentalModelForm.value.API_URL || '').toLowerCase()
  const prov = (mentalModelForm.value.PROVIDER || '').toLowerCase()
  return url.includes('openrouter') || prov.includes('openrouter')
})

function loadMentalModelForm() {
  const c = configStore.config
  mentalModelForm.value.PROVIDER = _str(c.MENTAL_MODEL_PROVIDER, '')
  mentalModelForm.value.API_URL = _str(c.MENTAL_MODEL_API_URL, '')
  mentalModelForm.value.API_KEY = _str(c.MENTAL_MODEL_API_KEY, '')
  mentalModelForm.value.NAME = _str(c.MENTAL_MODEL_NAME, '')
  mentalModelForm.value.API_FORMAT = _str(c.MENTAL_MODEL_API_FORMAT, '')
  mentalModelForm.value.SUPPLIER = _str(c.MENTAL_MODEL_OPENROUTER_SUPPLIER, '')
  mentalModelForm.value.MAX_TOKENS = _str(c.MENTAL_MODEL_MAX_TOKENS, '1500')
  mentalModelForm.value.TEMPERATURE = _str(c.MENTAL_MODEL_TEMPERATURE, '0.7')
}

async function saveMentalModelForm() {
  const c = configStore.config
  mentalModelSaving.value = true
  try {
    const fields = [
      ['PROVIDER', 'MENTAL_MODEL_PROVIDER'],
      ['API_URL', 'MENTAL_MODEL_API_URL'],
      ['API_KEY', 'MENTAL_MODEL_API_KEY'],
      ['NAME', 'MENTAL_MODEL_NAME'],
      ['API_FORMAT', 'MENTAL_MODEL_API_FORMAT'],
      ['SUPPLIER', 'MENTAL_MODEL_OPENROUTER_SUPPLIER'],
      ['MAX_TOKENS', 'MENTAL_MODEL_MAX_TOKENS'],
      ['TEMPERATURE', 'MENTAL_MODEL_TEMPERATURE'],
    ]
    const updates = []
    for (const [field, cfgKey] of fields) {
      const raw = mentalModelForm.value[field]
      let val = raw == null ? '' : String(raw).trim()
      let old = _str(c[cfgKey], '')
      if (field === 'MAX_TOKENS' || field === 'TEMPERATURE') {
        val = val === '' ? (field === 'MAX_TOKENS' ? 1500 : 0.7) : Number(val)
        old = c[cfgKey] ?? ''
      }
      if (String(val) !== String(old)) updates.push([cfgKey, val])
    }
    if (updates.length === 0) { toast.show(t('settings.model.noChange'), 'info'); return }
    for (const [k, v] of updates) {
      await configStore.updateConfig(k, v)
    }
    toast.show(t('settings.perception.mentalModelSaved'), 'success')
    loadMentalModelForm()
  } catch (e) { toast.show(t('settings.saveFailed') + ': ' + (e.body?.error?.message || e.status), 'error') }
  finally { mentalModelSaving.value = false }
}

/* ── 云端视觉 API 与 Embedding 启动预加载策略 ── */
const embeddingPreloadOnStartup = boolCfg('EMBEDDING_PRELOAD_ON_STARTUP', true)
const visionApiUrl = txtCfg('VISION_API_URL', '')
const visionApiKey = txtCfg('VISION_API_KEY', '')
const visionApiModel = txtCfg('VISION_API_MODEL', '')
const visionApiFormat = txtCfg('VISION_API_FORMAT', '')
const chatImageMode = segCfg('CHAT_IMAGE_MODE', 'describe')

/* ── 通用设置 computed（原有） ── */
const launchAtStartup = computed({
  get: () => _bool(configStore.config[CK.launchAtStartup], true),
  set: (v) => saveCfg(CK.launchAtStartup, v),
})
const preventSleep = computed({
  get: () => _bool(configStore.config[CK.preventSleep], false),
  set: (v) => saveCfg(CK.preventSleep, v),
})
const allowLocation = computed({
  get: () => _bool(configStore.config[CK.allowLocation], false),
  set: (v) => saveCfg(CK.allowLocation, v),
})
const shortcutKeys = computed({
  get: () => _str(configStore.config[CK.shortcutKeys], '⌥ + T'),
  set: (v) => saveCfg(CK.shortcutKeys, v),
})
const editingShortcut = ref(false)
const shortcutInput = ref(null)
function startEditShortcut() {
  editingShortcut.value = true
  nextTick(() => {
    shortcutInput.value?.focus()
    shortcutInput.value?.select?.()
  })
}
function saveShortcut() { editingShortcut.value = false }

const storagePath = ref('')
function copyPath() { navigator.clipboard.writeText(storagePath.value).then(() => toast.show(t('settings.pathCopied'), 'success')) }

/* ── 诊断 modal ── */
const showDiag = ref(false)
const diagData = ref(null)
const diagLoading = ref(false)
async function openDiagnostics() {
  showDiag.value = true; diagLoading.value = true; diagData.value = null
  try {
    const [sys, health] = await Promise.all([endpoints.systemInfo().catch(() => null), endpoints.health().catch(() => null)])
    const models = await endpoints.thinkingStatus().catch(() => null)
    diagData.value = { appVersion, timestamp: new Date().toISOString(), system: sys?.data || sys || {}, health: health?.data || health || {}, models: models?.data?.models || models?.models || {}, configKeys: Object.keys(configStore.config), navigator: { userAgent: navigator.userAgent, platform: navigator.platform, language: navigator.language } }
  } catch (e) { diagData.value = { error: String(e) } }
  diagLoading.value = false
}
function copyDiag() { navigator.clipboard.writeText(JSON.stringify(diagData.value, null, 2)).then(() => toast.show(t('settings.diagCopied'), 'success')) }

/* ── 检查更新 ── */
const checkingUpdate = ref(false)
const updateInfo = ref(null)  // {current, latest, update_available, release_url}
async function checkUpdates() {
  checkingUpdate.value = true
  try {
    // 后端代理检查 GitHub 最新 release（规避浏览器 CORS 与 API 限流）
    const r = await endpoints.latestVersion()
    if (r?.success && r.data) {
      const d = r.data
      updateInfo.value = d
      if (d.update_available) {
        toast.show(t('settings.update.found', { latest: d.latest, current: d.current }), 'info')
        if (d.release_url) window.open(d.release_url, '_blank')
      } else {
        toast.show(t('settings.update.latest', { current: d.current }), 'success')
      }
    } else {
      toast.show(t('settings.update.failed', { current: r?.data?.current || appVersion }), 'warning')
    }
  } catch (e) {
    const cur = e?.body?.data?.current || appVersion
    toast.show(t('settings.update.failed', { current: cur }), 'warning')
  }
  checkingUpdate.value = false
}
function openLink(url) { window.open(url, '_blank') }

/* ── 高级参数表 ── */
const advancedKeys = computed(() => Object.keys(configStore.config).filter(k => /^(ATTENTION|INTERRUPT|CAUSAL)/.test(k)))
const SECRET_KEY_PAT = /(^|_)(API_KEY|KEY|TOKEN|SECRET|PASSWORD|PASSWD)(_|$)/
function isSecretKey(k) { return SECRET_KEY_PAT.test(String(k)) }
async function editConfig(k, v) {
  if (SENSITIVE_CONFIG_KEYS.has(String(k || '').toUpperCase()) || isSecretKey(k)) {
    toast.show('密钥类配置请在安全向导中保存', 'info')
    sensitiveSetup.openWizard('credentials')
    return
  }
  const isObj = v !== null && typeof v === 'object'
  const vs = isObj ? JSON.stringify(v) : String(v)
  const nv = await prompt(t('settings.editKey', { key: k }), vs)
  if (nv === null) return
  let val = nv
  if (isObj) {
    try { val = JSON.parse(nv) }
    catch {
      toast.show(t('settings.saveFailed') + ': JSON', 'error')
      return
    }
  } else if (val === 'true') val = true
  else if (val === 'false') val = false
  else if (!isNaN(val) && val.trim() !== '') val = Number(val)
  try { await configStore.updateConfig(k, val); toast.show(k + ' ' + t('settings.updated'), 'success') } catch (e) { toast.show(t('settings.updateFailed') + ': ' + formatApiError(e, ''), 'error') }
}

/* ── 人设 ── */
/* ── Init ── */
onMounted(async () => {
  loadMemoryLibs()
  await configStore.loadConfig()
  await configStore.loadModelStatus()
  loadModelForm()
  loadMemoryModelForm()
  loadMentalModelForm()
  const cfgPath = _str(configStore.config[CK.storagePath], '')
  if (cfgPath) { storagePath.value = cfgPath; return }
  try { const info = await endpoints.systemInfo(); storagePath.value = info?.data?.storage_path || info?.storage_path || '' } catch {}
  if (!storagePath.value) {
    const p = navigator.platform || ''
    storagePath.value = p.includes('Mac') ? '~/Library/Application Support/com.cortexagent' : p.includes('Win') ? '%APPDATA%\\CortexAgent' : '~/.cortexagent'
  }
})
</script>

<template>
  <div class="settings-layout">
    <div class="settings-sidebar">
      <div class="settings-title">{{ $t('nav.settings') }}</div>
      <div style="padding:0 10px 8px;display:flex;align-items:center;gap:4px">
        <input
          v-model="settingsSearch"
          class="input"
          style="width:100%;font-size:12px;padding:5px 8px"
          :placeholder="$t('settings.searchPlaceholder')"
        />
      </div>
      <template v-for="g in filteredTabGroups" :key="g.labelKey">
        <div class="settings-group-label">{{ $t(g.labelKey) }}</div>
        <div
          v-for="tab in g.tabs"
          :key="tab"
          class="settings-tab"
          :class="{ active: activeTab === tab }"
          @click="activeTab = tab"
        >{{ $t('settings.tabs.' + tab) }}</div>
      </template>
    </div>

    <div class="settings-content">

      <!-- ═══════════════ 对话 ═══════════════ -->
      <div v-if="activeTab === 'chat'" class="settings-section">
        <div class="settings-group">
          <div class="settings-group-title">{{ $t('settings.chat.userTitle') }}</div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.chat.userTitle') }}</div><div class="d">{{ $t('settings.chat.userTitleDesc') }}</div></div>
            <div class="setting-ctl"><input class="input w-200" v-model.lazy="userName" /></div>
          </div>
        </div>
        <div class="settings-divider"></div>
        <div class="settings-group">
          <div class="settings-group-title">{{ $t('settings.chat.modeTitle') }}</div>
          <p class="settings-hint">{{ $t('settings.chat.modeHint') }}</p>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.chat.processing') }}</div></div>
            <div class="setting-ctl">
              <div class="seg mode-seg">
                <div v-for="opt in cortexModeOptions" :key="opt.value" class="mode-tip-wrap">
                  <button
                    type="button"
                    :class="{ on: cortexMode === opt.value }"
                    :data-test="opt.dataTest || undefined"
                    :aria-describedby="'mode-tip-' + opt.value"
                    @click="cortexMode = opt.value"
                  >{{ $t(opt.labelKey) }}</button>
                  <div :id="'mode-tip-' + opt.value" class="mode-tip-card" :class="'tone-' + opt.tone" role="tooltip">
                    <div class="mode-tip-head">
                      <span class="mode-tip-title">{{ $t(opt.labelKey) }}</span>
                      <span class="mode-tip-badge">{{ $t('settings.chat.modeDetails.' + opt.value + '.badge') }}</span>
                    </div>
                    <p class="mode-tip-summary">{{ $t('settings.chat.modeDetails.' + opt.value + '.summary') }}</p>
                    <div class="mode-tip-row">
                      <span class="mode-tip-label">{{ $t('settings.chat.modeTip.mechanism') }}</span>
                      <p>{{ $t('settings.chat.modeDetails.' + opt.value + '.mechanism') }}</p>
                    </div>
                    <div class="mode-tip-row">
                      <span class="mode-tip-label">{{ $t('settings.chat.modeTip.bestFor') }}</span>
                      <p>{{ $t('settings.chat.modeDetails.' + opt.value + '.bestFor') }}</p>
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </div>
          <RiskSettingsPanel v-if="cortexMode === 'risk'" />
        </div>
        <div class="settings-divider"></div>
        <div class="settings-group">
          <div class="settings-group-title">{{ $t('settings.chat.execTitle') }}</div>
          <p class="settings-hint">{{ $t('settings.chat.execHint') }}</p>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.chat.safety') }}</div></div>
            <div class="setting-ctl">
              <div class="seg mode-seg">
                <div v-for="opt in execModeOptions" :key="opt.value" class="mode-tip-wrap">
                  <button
                    type="button"
                    :class="{ on: execMode === opt.value }"
                    :aria-describedby="'mode-tip-' + opt.value"
                    @click="execMode = opt.value"
                  >{{ $t(opt.labelKey) }}</button>
                  <div :id="'mode-tip-' + opt.value" class="mode-tip-card" :class="'tone-' + opt.tone" role="tooltip">
                    <div class="mode-tip-head">
                      <span class="mode-tip-title">{{ $t(opt.labelKey) }}</span>
                      <span class="mode-tip-badge">{{ $t('settings.chat.modeDetails.' + opt.value + '.badge') }}</span>
                    </div>
                    <p class="mode-tip-summary">{{ $t('settings.chat.modeDetails.' + opt.value + '.summary') }}</p>
                    <div class="mode-tip-row">
                      <span class="mode-tip-label">{{ $t('settings.chat.modeTip.mechanism') }}</span>
                      <p>{{ $t('settings.chat.modeDetails.' + opt.value + '.mechanism') }}</p>
                    </div>
                    <div class="mode-tip-row">
                      <span class="mode-tip-label">{{ $t('settings.chat.modeTip.bestFor') }}</span>
                      <p>{{ $t('settings.chat.modeDetails.' + opt.value + '.bestFor') }}</p>
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </div>
        </div>
        <div class="settings-divider"></div>
        <div class="settings-group">
          <div class="settings-group-title">{{ $t('settings.chat.workspaceTitle') }}</div>
          <p class="settings-hint">{{ $t('settings.chat.workspaceHint') }}</p>
          <div class="setting-row">
            <div class="lbl">
              <div class="t">{{ $t('settings.chat.workspaceLabel') }}</div>
              <div class="d">{{ $t('settings.chat.workspaceDesc') }}</div>
            </div>
            <div class="setting-ctl" style="flex-wrap: wrap;">
              <input
                class="input w-320"
                v-model="workspaceDirInput"
                :placeholder="$t('settings.chat.workspacePlaceholder')"
                @keydown.enter="saveWorkspaceDir(workspaceDirInput)"
              />
              <button class="btn btn-sm" @click="saveWorkspaceDir(workspaceDirInput)">{{ $t('settings.chat.workspaceSave') }}</button>
              <button class="btn btn-sm" :disabled="workspacePicking" @click="pickWorkspaceFolder">{{ $t('settings.chat.workspacePick') }}</button>
              <button class="btn btn-sm" :class="{ 'btn-primary': !workspaceDirValue }" @click="clearWorkspaceDir">{{ $t('settings.chat.workspaceUnlimited') }}</button>
            </div>
          </div>
        </div>
        <div class="settings-divider"></div>
        <div class="settings-group">
          <div class="settings-group-title">{{ $t('settings.chat.searchTitle') }}</div>
          <p class="settings-hint">{{ $t('settings.chat.searchHint') }}</p>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.chat.searchPriority') }}</div></div>
            <div class="setting-ctl"><input class="input w-360" v-model.lazy="searchEnginePriority" placeholder="ddg_html,ddg_lite,ddg_api,sogou,bing_cn,baidu" /></div>
          </div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.chat.searxngUrl') }}</div><div class="d">{{ $t('settings.chat.searxngDesc') }}</div></div>
            <div class="setting-ctl"><input class="input w-360" v-model.lazy="searxngUrl" placeholder="https://searx.example.com" /></div>
          </div>
        </div>
        <div class="settings-divider"></div>
        <div class="settings-group">
          <div class="settings-group-title">{{ $t('settings.model.title') }}</div>
          <p class="settings-hint">{{ $t('settings.model.hint') }}</p>
          <div v-for="tier in modelTiers" :key="tier.key" class="model-tier-block">
            <div class="model-tier-title">{{ $t(tier.labelKey) }}<span class="setting-group-title-hint"> —— {{ $t(tier.hintKey) }}</span></div>
            <div class="setting-row">
              <div class="lbl"><div class="t">{{ $t('settings.model.apiKey') }}</div></div>
              <div class="setting-ctl"><button type="button" class="btn" @click="sensitiveSetup.openWizard('credentials')">管理模型密钥</button></div>
            </div>
            <div class="setting-row">
              <div class="lbl"><div class="t">{{ $t('settings.model.apiUrl') }}</div></div>
              <div class="setting-ctl"><input class="input w-360" v-model="modelForm[tier.key].API_URL" placeholder="https://api.deepseek.com/v1/chat/completions" /></div>
            </div>
            <div class="setting-row">
              <div class="lbl"><div class="t">{{ $t('settings.model.name') }}</div></div>
              <div class="setting-ctl"><input class="input w-220" v-model="modelForm[tier.key].NAME" placeholder="deepseek-v4-flash" /></div>
            </div>
            <div class="setting-row">
              <div class="lbl"><div class="t">{{ $t('settings.model.provider') }}</div><div class="d">{{ $t('settings.model.providerDesc') }}</div></div>
              <div class="setting-ctl"><input class="input w-200" v-model="modelForm[tier.key].PROVIDER" placeholder="openrouter" /></div>
            </div>
            <div class="setting-row">
              <div class="lbl"><div class="t">{{ $t('settings.model.contextLength') }}</div><div class="d">{{ $t('settings.model.contextLengthDesc') }}</div></div>
              <div class="setting-ctl"><input class="input w-160" type="number" min="0" step="1000" v-model.number="modelForm[tier.key].CONTEXT_LENGTH" placeholder="128000" /></div>
            </div>
            <div class="setting-row">
              <div class="lbl"><div class="t">{{ $t('settings.model.maxOutputTokens') }}</div><div class="d">{{ $t('settings.model.maxOutputTokensDesc') }}</div></div>
              <div class="setting-ctl"><input class="input w-160" type="number" min="0" step="1000" v-model.number="modelForm[tier.key].MAX_TOKENS" placeholder="40000" /></div>
            </div>
            <div v-if="tierIsOpenRouter(tier)" class="setting-row">
              <div class="lbl"><div class="t">{{ $t('settings.model.openRouterSupplier') }}</div><div class="d">{{ $t('settings.model.openRouterSupplierDesc') }}</div></div>
              <div class="setting-ctl"><input class="input w-280" v-model="modelForm[tier.key].SUPPLIER" placeholder="DeepInfra, Together, Groq" /></div>
            </div>
            <div v-if="tier.key === 'LARGE'" class="setting-row">
              <div class="lbl"><div class="t">{{ $t('settings.model.apiFormat') }}</div><div class="d">{{ $t('settings.model.apiFormatDesc') }}</div></div>
              <div class="setting-ctl"><input class="input w-200" v-model="modelForm.LARGE.API_FORMAT" placeholder="openai" /></div>
            </div>
            <div class="setting-row">
              <div class="lbl"><div class="t">{{ $t('settings.model.enableThinking') }}</div><div class="d">{{ $t('settings.model.enableThinkingDesc') }}</div></div>
              <div class="setting-ctl"><label class="toggle-switch"><input type="checkbox" v-model="modelForm[tier.key].ENABLE_THINKING" /><span class="toggle-slider"></span></label></div>
            </div>
            <div class="setting-row">
              <div class="lbl"><div class="t">{{ $t('settings.model.enableImage') }}</div><div class="d">{{ $t('settings.model.enableImageDesc') }}</div></div>
              <div class="setting-ctl"><label class="toggle-switch"><input type="checkbox" v-model="modelForm[tier.key].ENABLE_IMAGE" /><span class="toggle-slider"></span></label></div>
            </div>
          </div>
          <div class="text-right" style="margin-top:12px">
            <button class="btn btn-sm btn-primary" :disabled="modelSaving" @click="saveModelForm">{{ modelSaving ? $t('settings.model.saving') : $t('settings.model.saveMain') }}</button>
          </div>
        </div>
        <div class="settings-divider"></div>
        <div class="settings-group">
          <div class="settings-group-title">{{ $t('settings.model.ctxTitle') }}</div>
          <p class="settings-hint">{{ $t('settings.model.ctxHint') }}</p>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.model.ctxMode') }}</div><div class="d">{{ $t('settings.model.ctxModeDesc') }}</div></div>
            <div class="setting-ctl">
              <select class="input w-220" v-model="contextLimitMode">
                <option value="ratio">{{ $t('settings.model.ctxModeRatio') }}</option>
                <option value="messages">{{ $t('settings.model.ctxModeMessages') }}</option>
                <option value="tokens">{{ $t('settings.model.ctxModeTokens') }}</option>
              </select>
            </div>
          </div>
          <div v-if="contextLimitMode === 'ratio'" class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.model.ctxRatio') }}</div><div class="d">{{ $t('settings.model.ctxRatioDesc') }}</div></div>
            <div class="setting-ctl"><input class="input w-140" type="number" min="5" max="95" step="1" v-model.number="contextCompressPercent" /></div>
          </div>
          <div v-if="contextLimitMode === 'messages'" class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.model.ctxMaxMessages') }}</div><div class="d">{{ $t('settings.model.ctxMaxMessagesDesc') }}</div></div>
            <div class="setting-ctl"><input class="input w-140" type="number" min="0" step="1" v-model.number="contextMaxMessages" /></div>
          </div>
          <div v-if="contextLimitMode === 'tokens'" class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.model.ctxMaxTokens') }}</div><div class="d">{{ $t('settings.model.ctxMaxTokensDesc') }}</div></div>
            <div class="setting-ctl"><input class="input w-160" type="number" min="0" step="1000" v-model.number="contextMaxTokens" /></div>
          </div>
        </div>
      </div>


      <!-- ═══════════════ 感知 ═══════════════ -->
      <div v-if="activeTab === 'perception'" class="settings-section">
        <div class="settings-group">
          <div class="settings-group-title">{{ $t('settings.perception.modules') }}</div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.perception.master') }}</div></div>
            <div class="setting-ctl"><label class="toggle-switch"><input type="checkbox" :checked="perceptionEnabled" @change="perceptionEnabled = !perceptionEnabled" /><span class="toggle-slider"></span></label></div>
          </div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.perception.screen') }}</div><div class="d">{{ $t('settings.perception.screenDesc') }}</div></div>
            <div class="setting-ctl"><label class="toggle-switch"><input type="checkbox" :checked="perceptionScreen" @change="perceptionScreen = !perceptionScreen" /><span class="toggle-slider"></span></label></div>
          </div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.perception.screenDiff') }}</div></div>
            <div class="setting-ctl"><label class="toggle-switch"><input type="checkbox" :checked="screenDiff" @change="screenDiff = !screenDiff" /><span class="toggle-slider"></span></label></div>
          </div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.perception.mcp') }}</div><div class="d">{{ $t('settings.perception.mcpDesc') }}</div></div>
            <div class="setting-ctl"><label class="toggle-switch"><input type="checkbox" :checked="perceptionMcp" @change="perceptionMcp = !perceptionMcp" /><span class="toggle-slider"></span></label></div>
          </div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.perception.internal') }}</div><div class="d">{{ $t('settings.perception.internalDesc') }}</div></div>
            <div class="setting-ctl"><label class="toggle-switch"><input type="checkbox" :checked="perceptionInternal" @change="perceptionInternal = !perceptionInternal" /><span class="toggle-slider"></span></label></div>
          </div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.perception.spatial') }}</div><div class="d">{{ $t('settings.perception.spatialDesc') }}</div></div>
            <div class="setting-ctl"><label class="toggle-switch"><input type="checkbox" :checked="spatialEnhancement" @change="spatialEnhancement = !spatialEnhancement" /><span class="toggle-slider"></span></label></div>
          </div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.perception.mental') }}</div><div class="d">{{ $t('settings.perception.mentalDesc') }}</div></div>
            <div class="setting-ctl"><label class="toggle-switch"><input type="checkbox" :checked="mentalEnabled" @change="mentalEnabled = !mentalEnabled" /><span class="toggle-slider"></span></label></div>
          </div>
          <template v-if="mentalEnabled">
            <div class="settings-hint">{{ $t('settings.perception.mentalModelHint') }}</div>
            <div class="setting-row">
              <div class="lbl"><div class="t">{{ $t('settings.perception.mentalModelProvider') }}</div><div class="d">{{ $t('settings.perception.mentalModelProviderDesc') }}</div></div>
              <div class="setting-ctl"><input class="input w-200" v-model="mentalModelForm.PROVIDER" placeholder="openrouter" /></div>
            </div>
            <div class="setting-row">
              <div class="lbl"><div class="t">{{ $t('settings.model.apiUrl') }}</div></div>
              <div class="setting-ctl"><input class="input w-360" v-model="mentalModelForm.API_URL" placeholder="https://openrouter.ai/api/v1/chat/completions" /></div>
            </div>
            <div class="setting-row">
              <div class="lbl"><div class="t">{{ $t('settings.model.apiKey') }}</div></div>
              <div class="setting-ctl"><button type="button" class="btn" @click="sensitiveSetup.openWizard('credentials')">管理心智/感知模型密钥</button></div>
            </div>
            <div class="setting-row">
              <div class="lbl"><div class="t">{{ $t('settings.model.name') }}</div></div>
              <div class="setting-ctl"><input class="input w-240" v-model="mentalModelForm.NAME" placeholder="deepseek/deepseek-v4.1-flash" /></div>
            </div>
            <div class="setting-row">
              <div class="lbl"><div class="t">{{ $t('settings.model.apiFormat') }}</div><div class="d">{{ $t('settings.model.apiFormatDesc') }}</div></div>
              <div class="setting-ctl"><input class="input w-200" v-model="mentalModelForm.API_FORMAT" placeholder="openai" /></div>
            </div>
            <div v-if="mentalModelIsOpenRouter" class="setting-row">
              <div class="lbl"><div class="t">{{ $t('settings.model.openRouterSupplier') }}</div><div class="d">{{ $t('settings.model.openRouterSupplierDesc') }}</div></div>
              <div class="setting-ctl"><input class="input w-280" v-model="mentalModelForm.SUPPLIER" placeholder="DeepInfra, Together, Groq" /></div>
            </div>
            <div class="setting-row">
              <div class="lbl"><div class="t">{{ $t('settings.model.maxTokens') }}</div></div>
              <div class="setting-ctl"><input class="input w-160" type="number" min="1" v-model="mentalModelForm.MAX_TOKENS" placeholder="1500" /></div>
            </div>
            <div class="setting-row">
              <div class="lbl"><div class="t">{{ $t('settings.model.temperature') }}</div></div>
              <div class="setting-ctl"><input class="input w-160" type="number" step="0.1" min="0" max="2" v-model="mentalModelForm.TEMPERATURE" placeholder="0.7" /></div>
            </div>
            <div class="setting-row">
              <div class="lbl"></div>
              <div class="setting-ctl">
                <button class="btn btn-sm btn-primary" :disabled="mentalModelSaving" @click="saveMentalModelForm">{{ mentalModelSaving ? $t('settings.model.saving') : $t('settings.perception.saveMentalModel') }}</button>
              </div>
            </div>
          </template>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.perception.memorySummary') }}</div><div class="d">{{ $t('settings.perception.memorySummaryDesc') }}</div></div>
            <div class="setting-ctl"><label class="toggle-switch"><input type="checkbox" :checked="memorySummaryEnabled" @change="memorySummaryEnabled = !memorySummaryEnabled" /><span class="toggle-slider"></span></label></div>
          </div>
          <div v-if="memorySummaryEnabled" class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.perception.memoryExtractThreshold') }}</div><div class="d">{{ $t('settings.perception.memoryExtractThresholdDesc') }}</div></div>
            <div class="setting-ctl"><input class="input" type="number" min="5" max="500" v-model.number="memoryExtractThreshold" /></div>
          </div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.perception.skills') }}</div><div class="d">{{ $t('settings.perception.skillsDesc') }}</div></div>
            <div class="setting-ctl"><label class="toggle-switch"><input type="checkbox" :checked="skillsEnabled" @change="skillsEnabled = !skillsEnabled" /><span class="toggle-slider"></span></label></div>
          </div>
        </div>

        <div class="settings-divider"></div>

        <div class="settings-group">
          <div class="settings-group-title">{{ $t('settings.voice.title') }}</div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.voice.input') }}</div></div>
            <div class="setting-ctl"><label class="toggle-switch"><input type="checkbox" :checked="voiceEnabled" @change="voiceEnabled = !voiceEnabled" /><span class="toggle-slider"></span></label></div>
          </div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.voice.model') }}</div><div class="d">{{ $t('settings.voice.modelDesc') }}</div></div>
            <div class="setting-ctl">
              <div class="seg">
                <button v-for="m in ['tiny', 'base', 'small', 'medium', 'large']" :key="m" :class="{ on: voiceModel === m }" @click="voiceModel = m">{{ m }}</button>
              </div>
            </div>
          </div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.voice.language') }}</div></div>
            <div class="setting-ctl"><input class="input w-120" v-model.lazy="voiceLanguage" /></div>
          </div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.voice.energy') }}</div></div>
            <div class="setting-ctl"><input class="input w-110" type="number" v-model.number="voiceEnergy" /></div>
          </div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.voice.maxDuration') }}</div></div>
            <div class="setting-ctl"><input class="input w-110" type="number" v-model.number="voiceMaxDuration" /></div>
          </div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.voice.backend') }}</div><div class="d">{{ $t('settings.voice.backendDesc') }}</div></div>
            <div class="setting-ctl">
              <div class="seg">
                <button :class="{ on: voiceBackend === 'local' }" @click="voiceBackend = 'local'">{{ $t('settings.voice.local') }}</button>
                <button :class="{ on: voiceBackend === 'api' }" @click="voiceBackend = 'api'">{{ $t('settings.voice.cloud') }}</button>
              </div>
            </div>
          </div>
          <template v-if="voiceBackend === 'api'">
            <div class="setting-row">
              <div class="lbl"><div class="t">{{ $t('settings.model.apiKey') }}</div></div>
              <div class="setting-ctl"><button type="button" class="btn" @click="sensitiveSetup.openWizard('credentials')">管理语音识别密钥</button></div>
            </div>
            <div class="setting-row">
              <div class="lbl"><div class="t">{{ $t('settings.model.apiUrl') }}</div><div class="d">{{ $t('settings.voice.emptyOpenAI') }}</div></div>
              <div class="setting-ctl"><input class="input w-240" v-model.lazy="voiceApiUrl" placeholder="https://api.openai.com/v1/audio/transcriptions" /></div>
            </div>
            <div class="setting-row">
              <div class="lbl"><div class="t">{{ $t('settings.model.name') }}</div><div class="d">{{ $t('settings.voice.apiModelDesc') }}</div></div>
              <div class="setting-ctl"><input class="input w-200" v-model.lazy="voiceApiModel" /></div>
            </div>
          </template>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.voice.modelFolder') }}</div></div>
            <div class="setting-ctl flex-gap-8">
              <button class="btn btn-sm" @click="openFolder('voice')">{{ $t('settings.voice.openFolder') }}</button>
              <button class="btn btn-sm btn-accent" @click="installVoiceDeps" :disabled="installingDeps">
                {{ installingDeps ? $t('settings.voice.installing') : $t('settings.voice.installDeps') }}
              </button>
            </div>
          </div>
          <div v-if="installResult" class="setting-row">
            <div class="lbl"></div>
            <div class="setting-ctl">
              <div class="install-result" :class="installResult.success ? 'success' : 'error'">
                <div v-for="(r, i) in installResult.results" :key="i" class="install-item">
                  <span class="pkg-name">{{ r.package }}</span>
                  <span class="pkg-status" :class="r.status">
                    {{ r.status === 'already_installed' || r.status === 'installed' ? $t('settings.voice.installed') : $t('settings.voice.installFailed') }}
                  </span>
                </div>
                <div class="install-msg">{{ installResult.message }}</div>
              </div>
            </div>
          </div>
        </div>

        <div class="settings-divider"></div>

        <div class="settings-group" data-test="owner-voice-card">
          <div class="settings-group-title">主人声音记忆与敏感配置向导</div>
          <p class="settings-hint">
            模型 API Key、桌宠 API Key、主人声纹与 macOS 隐私权限统一由向导一次性配置。普通说话人仅用于高级识别测试，不会进入常开上下文。
          </p>
          <div class="setting-row">
            <div class="lbl">
              <div class="t">主人声音记忆</div>
              <div class="d">
                {{ sensitiveSetup.ownerConfigured ? `已配置主人：${sensitiveSetup.status?.voice?.owner_name || '主人'}` : '尚未配置主人声纹（常开麦克风不可用）' }}
              </div>
            </div>
            <div class="setting-ctl" style="display:flex;gap:8px;">
              <button type="button" class="btn btn-sm btn-primary" data-test="settings-open-owner-wizard" @click="sensitiveSetup.openWizard('owner')">
                {{ sensitiveSetup.ownerConfigured ? '管理 / 重新录入主人声音' : '录入主人声音' }}
              </button>
              <button type="button" class="btn btn-sm" data-test="settings-open-sensitive-wizard" @click="sensitiveSetup.openWizard('credentials')">
                打开敏感配置与权限向导
              </button>
            </div>
          </div>
          <div class="setting-row">
            <div class="lbl">
              <div class="t">系统隐私权限（麦克风 / 系统通知 / 屏幕录制 / 辅助功能）</div>
              <div class="d">
                麦克风：{{ sensitiveSetup.status?.permissions?.microphone?.state === 'granted' ? '已授权' : '待检测/未授权' }} ·
                系统通知：{{ sensitiveSetup.status?.permissions?.notifications?.state === 'granted' ? '已授权' : '待检测/未授权' }} ·
                屏幕录制：{{ sensitiveSetup.status?.permissions?.screen_recording?.state === 'granted' ? '已授权' : '未授权' }} ·
                辅助功能：{{ sensitiveSetup.status?.permissions?.accessibility?.state === 'granted' ? '已授权' : '未授权' }}
              </div>
            </div>
            <div class="setting-ctl">
              <button type="button" class="btn btn-sm" data-test="settings-open-permissions-wizard" @click="sensitiveSetup.openWizard('permissions')">
                检测与引导系统权限
              </button>
            </div>
          </div>
        </div>

        <div class="settings-divider"></div>

        <div class="settings-group">
          <div class="settings-group-title">{{ $t('settings.voiceprint.title') }}（高级：普通说话人不会进入常开上下文）</div>
          <p class="settings-hint">{{ $t('settings.voiceprint.desc') }}</p>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.voiceprint.enabled') }}</div><div class="d">{{ $t('settings.voiceprint.enabledDesc') }}</div></div>
            <div class="setting-ctl"><label class="toggle-switch"><input type="checkbox" :checked="voiceprintEnabled" @change="voiceprintEnabled = !voiceprintEnabled" /><span class="toggle-slider"></span></label></div>
          </div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.voiceprint.threshold') }}</div><div class="d">{{ $t('settings.voiceprint.thresholdDesc') }}</div></div>
            <div class="setting-ctl"><input class="input w-110" type="number" min="0" max="0.99" step="0.05" v-model.number="voiceprintThreshold" /></div>
          </div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.voiceprint.autoRegister') }}</div><div class="d">{{ $t('settings.voiceprint.autoRegisterDesc') }}</div></div>
            <div class="setting-ctl"><label class="toggle-switch"><input type="checkbox" :checked="voiceprintAutoRegister" @change="voiceprintAutoRegister = !voiceprintAutoRegister" /><span class="toggle-slider"></span></label></div>
          </div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.voiceprint.profiles') }}</div><div class="d">{{ $t('settings.voiceprint.profilesDesc') }}</div></div>
            <div class="setting-ctl flex-wrap">
              <input class="input w-160" v-model="newSpeakerName" :placeholder="$t('settings.voiceprint.namePlaceholder')" />
              <button class="btn btn-sm btn-accent" @click="toggleRecordSpeaker" :disabled="speakerBusy">
                {{ speakerRecording ? $t('settings.voiceprint.stopRecord') : $t('settings.voiceprint.record') }}
              </button>
              <label class="btn btn-sm" :class="{ disabled: speakerBusy }">
                {{ $t('settings.voiceprint.uploadRegister') }}
                <input type="file" accept="audio/*" style="display:none" @change="onSpeakerFileRegister" :disabled="speakerBusy" />
              </label>
              <label class="btn btn-sm" :class="{ disabled: speakerBusy }">
                {{ $t('settings.voiceprint.testIdentify') }}
                <input type="file" accept="audio/*" style="display:none" @change="onSpeakerFileIdentify" :disabled="speakerBusy" />
              </label>
              <button class="btn btn-sm" @click="loadSpeakers" :disabled="speakersLoading" :title="$t('common.refresh')"><Icon name="refresh" :size="14" /></button>
            </div>
          </div>
          <div class="speaker-list" v-if="speakers.length">
            <div v-for="sp in speakers" :key="sp.name || sp" class="speaker-chip">
              <span class="speaker-name">{{ sp.name || sp }}</span>
              <span v-if="sp.sample_count" class="muted-sm">({{ sp.sample_count }})</span>
              <button class="btn btn-sm btn-danger" @click="deleteSpeakerProfile(sp.name || sp)" :disabled="speakerBusy">{{ $t('common.delete') }}</button>
            </div>
          </div>
          <div v-else class="muted-sm" style="margin: 4px 0 8px;">{{ $t('settings.voiceprint.empty') }}</div>
          <div v-if="speakerIdentifyResult" class="muted-sm" style="margin-bottom: 6px;">
            {{ speakerIdentifyResult.identified && speakerIdentifyResult.speaker
              ? $t('settings.voiceprint.identifiedResult', { speaker: speakerIdentifyResult.speaker, sim: Math.round((Number(speakerIdentifyResult.similarity) || 0) * 100) })
              : $t('settings.voiceprint.unidentifiedResult', { sim: Math.round((Number(speakerIdentifyResult.similarity) || 0) * 100) }) }}
          </div>
        </div>

        <div class="settings-divider"></div>

        <div class="settings-group">
          <div class="settings-group-title">{{ $t('settings.vision.title') }}</div>
          <p class="settings-hint">{{ $t('settings.vision.hint') }}</p>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.vision.chatImageMode') }}</div><div class="d">{{ $t('settings.vision.chatImageModeDesc') }}</div></div>
            <div class="setting-ctl">
              <div class="seg">
                <button :class="{ on: chatImageMode === 'describe' }" @click="chatImageMode = 'describe'" :title="$t('settings.vision.describeTitle')">{{ $t('settings.vision.describe') }}</button>
                <button :class="{ on: chatImageMode === 'direct' }" @click="chatImageMode = 'direct'" :title="$t('settings.vision.directTitle')">{{ $t('settings.vision.direct') }}</button>
              </div>
            </div>
          </div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.model.apiUrl') }}</div><div class="d">{{ $t('settings.vision.emptyOpenAI') }}</div></div>
            <div class="setting-ctl"><input class="input w-280" v-model.lazy="visionApiUrl" placeholder="https://api.openai.com/v1/chat/completions" /></div>
          </div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.model.apiKey') }}</div></div>
              <div class="setting-ctl"><button type="button" class="btn" @click="sensitiveSetup.openWizard('credentials')">管理视觉模型密钥</button></div>
          </div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.model.name') }}</div><div class="d">{{ $t('settings.vision.apiModelDesc') }}</div></div>
            <div class="setting-ctl"><input class="input w-240" v-model.lazy="visionApiModel" /></div>
          </div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.model.apiFormat') }}</div><div class="d">{{ $t('settings.vision.apiFormatDesc') }}</div></div>
            <div class="setting-ctl"><input class="input w-160" v-model.lazy="visionApiFormat" placeholder="openai" /></div>
          </div>
        </div>

        <div class="settings-divider"></div>

        <div class="settings-group">
          <div class="settings-group-title">{{ $t('settings.videoAnalysis.title') }}</div>
          <p class="settings-hint">{{ $t('settings.videoAnalysis.hint') }}</p>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.videoAnalysis.enabled') }}</div><div class="d">{{ $t('settings.videoAnalysis.enabledDesc') }}</div></div>
            <div class="setting-ctl"><label class="toggle-switch"><input type="checkbox" :checked="videoAnalysisEnabled" @change="videoAnalysisEnabled = !videoAnalysisEnabled" /><span class="toggle-slider"></span></label></div>
          </div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.videoAnalysis.segmentSeconds') }}</div><div class="d">{{ $t('settings.videoAnalysis.segmentSecondsDesc') }}</div></div>
            <div class="setting-ctl"><input class="input w-110" type="number" min="5" v-model.number="videoSegmentSeconds" /></div>
          </div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.videoAnalysis.framesPerSegment') }}</div><div class="d">{{ $t('settings.videoAnalysis.framesPerSegmentDesc') }}</div></div>
            <div class="setting-ctl"><input class="input w-110" type="number" min="1" max="12" v-model.number="videoFramesPerSegment" /></div>
          </div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.videoAnalysis.maxDuration') }}</div><div class="d">{{ $t('settings.videoAnalysis.maxDurationDesc') }}</div></div>
            <div class="setting-ctl"><input class="input w-110" type="number" min="10" v-model.number="videoMaxDuration" /></div>
          </div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.videoAnalysis.maxTotalFrames') }}</div><div class="d">{{ $t('settings.videoAnalysis.maxTotalFramesDesc') }}</div></div>
            <div class="setting-ctl"><input class="input w-110" type="number" min="10" v-model.number="videoMaxTotalFrames" /></div>
          </div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.videoAnalysis.frameWidth') }}</div><div class="d">{{ $t('settings.videoAnalysis.frameWidthDesc') }}</div></div>
            <div class="setting-ctl"><input class="input w-110" type="number" min="320" v-model.number="videoFrameWidth" /></div>
          </div>
        </div>

        <div class="settings-divider"></div>

        <div class="settings-group">
          <div class="settings-group-title">{{ $t('settings.pet.title') }}</div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.pet.enabled') }}</div><div class="d">{{ $t('settings.pet.enabledDesc') }}</div></div>
            <div class="setting-ctl"><a class="btn btn-primary" href="#/pet">{{ $t('settings.pet.goPage') }}</a></div>
          </div>
          <div class="setting-row">
            <div class="lbl"></div>
            <div class="setting-ctl">
              <button class="btn btn-sm" @click="openFolder('pet')">{{ $t('settings.pet.openFolder') }}</button>
            </div>
          </div>
          <p class="settings-hint">桌宠与 Skydive 共享全双工实时语音通道，可直接说话互动或发出控屏指令。</p>
        </div>
      </div>

      <!-- ═══════════════ 记忆库 ═══════════════ -->
      <div v-if="activeTab === 'memory'" class="settings-section">
        <div class="settings-group">
          <div class="settings-group-title">{{ $t('settings.memory.title') }}</div>
          <p class="settings-hint">{{ $t('settings.memory.hint') }}</p>
          <div class="flex-start-gap">
            <input class="input w-flex-260" v-model="newLibName" :placeholder="$t('settings.memory.newLibPlaceholder')" @keydown.enter="createLib" />
            <button class="btn btn-sm btn-primary" @click="createLib">{{ $t('settings.memory.create') }}</button>
            <button class="btn btn-sm" @click="loadMemoryLibs" :title="$t('common.refresh')"><Icon name="refresh" :size="14" /> {{ $t('common.refresh') }}</button>
          </div>
          <div v-if="memoryLibs.length === 0" class="empty-state empty-padded"><p class="empty-text">{{ $t('settings.memory.empty') }}</p></div>
          <div v-for="lib in memoryLibs" :key="lib.name" class="card card-mb">
            <div class="card-header card-header-flex">
              <b>{{ lib.name }}</b>
              <span v-if="lib.current" class="badge badge-blue">{{ $t('settings.memory.current') }}</span>
              <span class="badge badge-gray">{{ $t('settings.memory.eventCount', { count: lib.event_count ?? 0 }) }}</span>
            </div>
            <div class="flex-mt">
              <button v-if="!lib.current" class="btn btn-sm" @click="switchLib(lib.name)">{{ $t('settings.memory.switchTo') }}</button>
              <button class="btn btn-sm" @click="renameLib(lib)">{{ $t('settings.memory.rename') }}</button>
              <button v-if="lib.name !== '默认'" class="btn btn-sm btn-danger" @click="deleteLib(lib)">{{ $t('common.delete') }}</button>
            </div>
          </div>
        </div>
        <div class="settings-divider"></div>
        <div class="settings-group">
          <div class="settings-group-title">{{ $t('settings.perception.memoryModelTitle') }}</div>
          <p class="settings-hint">{{ $t('settings.perception.memoryModelHint') }}</p>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.perception.memorySummary') }}</div><div class="d">{{ $t('settings.perception.memorySummaryDesc') }}</div></div>
            <div class="setting-ctl"><label class="toggle-switch"><input type="checkbox" :checked="memorySummaryEnabled" @change="memorySummaryEnabled = !memorySummaryEnabled" /><span class="toggle-slider"></span></label></div>
          </div>
          <template v-if="memorySummaryEnabled">
            <div class="setting-row">
              <div class="lbl"><div class="t">{{ $t('settings.perception.memoryExtractThreshold') }}</div><div class="d">{{ $t('settings.perception.memoryExtractThresholdDesc') }}</div></div>
              <div class="setting-ctl"><input class="input" type="number" min="5" max="500" v-model.number="memoryExtractThreshold" /></div>
            </div>
            <div class="setting-row">
              <div class="lbl"><div class="t">{{ $t('settings.perception.memoryModelProvider') }}</div><div class="d">{{ $t('settings.perception.memoryModelProviderDesc') }}</div></div>
              <div class="setting-ctl"><input class="input w-200" v-model="memoryModelForm.PROVIDER" placeholder="openrouter" /></div>
            </div>
            <div class="setting-row">
              <div class="lbl"><div class="t">{{ $t('settings.model.apiUrl') }}</div></div>
              <div class="setting-ctl"><input class="input w-360" v-model="memoryModelForm.API_URL" placeholder="https://openrouter.ai/api/v1/chat/completions" /></div>
            </div>
            <div class="setting-row">
              <div class="lbl"><div class="t">{{ $t('settings.model.apiKey') }}</div></div>
              <div class="setting-ctl"><button type="button" class="btn" @click="sensitiveSetup.openWizard('credentials')">管理记忆模型密钥</button></div>
            </div>
            <div class="setting-row">
              <div class="lbl"><div class="t">{{ $t('settings.model.name') }}</div></div>
              <div class="setting-ctl"><input class="input w-240" v-model="memoryModelForm.NAME" placeholder="dots-studio/dots-3-note-preview:free" /></div>
            </div>
            <div class="setting-row">
              <div class="lbl"><div class="t">{{ $t('settings.model.apiFormat') }}</div><div class="d">{{ $t('settings.model.apiFormatDesc') }}</div></div>
              <div class="setting-ctl"><input class="input w-200" v-model="memoryModelForm.API_FORMAT" placeholder="openai" /></div>
            </div>
            <div v-if="memoryModelIsOpenRouter" class="setting-row">
              <div class="lbl"><div class="t">{{ $t('settings.model.openRouterSupplier') }}</div><div class="d">{{ $t('settings.model.openRouterSupplierDesc') }}</div></div>
              <div class="setting-ctl"><input class="input w-280" v-model="memoryModelForm.SUPPLIER" placeholder="DeepInfra, Together, Groq" /></div>
            </div>
            <div class="setting-row">
              <div class="lbl"></div>
              <div class="setting-ctl">
                <button class="btn btn-sm btn-primary" :disabled="memoryModelSaving" @click="saveMemoryModelForm">{{ memoryModelSaving ? $t('settings.model.saving') : $t('settings.perception.saveMemoryModel') }}</button>
              </div>
            </div>
          </template>
        </div>
      </div>

      <!-- ═══════════════ 系统 ═══════════════ -->
      <div v-if="activeTab === 'system'" class="settings-section">
        <div class="settings-group">
          <div class="settings-group-title">{{ $t('settings.system.localModelsTitle') }}</div>
          <p class="settings-hint">{{ $t('settings.system.localModelsHint') }}</p>
          <div class="setting-row">
            <div class="lbl">
              <div class="t">{{ $t('settings.system.embeddingPreload') }}</div>
              <div class="d">{{ $t('settings.system.embeddingPreloadDesc') }}</div>
            </div>
            <div class="setting-ctl">
              <label class="toggle-switch">
                <input type="checkbox" :checked="embeddingPreloadOnStartup" @change="embeddingPreloadOnStartup = !embeddingPreloadOnStartup" />
                <span class="toggle-slider"></span>
              </label>
            </div>
          </div>
        </div>

        <div class="settings-divider"></div>

        <div class="settings-group">
          <div class="settings-group-title">{{ $t('settings.doctor.title') }}</div>
          <p class="settings-hint">{{ $t('settings.doctor.hint') }}</p>

          <!-- 实时下载进度面板 -->
          <div v-if="activeInstallTask" class="install-progress-box">
            <div class="install-progress-head">
              <div class="install-progress-title">
                <span>{{ $t('settings.doctor.progressTitle') }}</span>
                <span class="mono-sm">
                  {{ Math.round(activeInstallTask.overall_percent || 0) }}%
                  ({{ activeInstallTask.done_count || 0 }}/{{ activeInstallTask.total_count || 0 }})
                </span>
              </div>
              <button
                v-if="isInstallRunning"
                class="btn btn-sm btn-danger"
                :disabled="installCancelling"
                @click="cancelComponentDownload"
              >
                {{ installCancelling ? $t('settings.doctor.cancelling') : $t('settings.doctor.cancelDownload') }}
              </button>
            </div>
            <div class="progress-track">
              <div
                class="progress-fill"
                :class="{
                  running: isInstallRunning,
                  done: activeInstallTask.status === 'done',
                  error: activeInstallTask.status === 'failed' || activeInstallTask.status === 'partial',
                }"
                :style="{ width: Math.min(100, Math.max(0, Number(activeInstallTask.overall_percent) || 0)) + '%' }"
              ></div>
            </div>
            <div class="install-items-list">
              <div v-for="it in (activeInstallTask.items || [])" :key="it.component" class="install-item-card">
                <div class="install-item-top">
                  <span class="pkg-name">{{ $t(doctorItemKeys[it.component] || it.component) }}</span>
                  <div class="install-item-meta">
                    <span v-if="it.total_bytes > 0" class="mono-sm muted-sm">
                      {{ fmtDownloadBytes(it.downloaded_bytes) }} / {{ fmtDownloadBytes(it.total_bytes) }}
                    </span>
                    <span v-else-if="it.downloaded_bytes > 0" class="mono-sm muted-sm">
                      {{ fmtDownloadBytes(it.downloaded_bytes) }}
                    </span>
                    <span class="mono-sm">{{ Math.round(it.percent || 0) }}%</span>
                    <span class="pkg-status" :class="it.status">{{ installStatusText(it.status) }}</span>
                  </div>
                </div>
                <div class="progress-track sm">
                  <div
                    class="progress-fill"
                    :class="{
                      running: it.status === 'running',
                      done: it.status === 'installed' || it.status === 'already_installed',
                      error: it.status === 'failed',
                    }"
                    :style="{ width: Math.min(100, Math.max(0, Number(it.percent) || 0)) + '%' }"
                  ></div>
                </div>
                <div class="install-item-stage">
                  <span class="muted-sm">{{ it.stage || it.detail }}</span>
                  <button
                    v-if="it.logs && it.logs.length"
                    class="btn-link-sm"
                    @click="toggleInstallLog(it.component)"
                  >
                    {{ expandedLogItems[it.component] ? $t('settings.doctor.hideLogs') : $t('settings.doctor.showLogs') }}
                  </button>
                </div>
                <pre v-if="expandedLogItems[it.component] && it.logs && it.logs.length" class="install-logs">{{ it.logs.join('\n') }}</pre>
              </div>
            </div>
          </div>

          <!-- 检测列表 + 多选复选框 + 单项下载 -->
          <div class="setting-row" v-for="c in (doctor?.checks || [])" :key="c.name">
            <div class="lbl doctor-lbl-row">
              <input
                v-if="!c.ok && c.installable"
                type="checkbox"
                class="doctor-checkbox"
                :checked="isComponentSelected(c.name)"
                :disabled="isInstallRunning"
                @change="toggleComponentSelection(c.name)"
              />
              <div class="flex-1">
                <div class="t">
                  <span :style="{ color: c.ok ? '#3ba55d' : (c.severity === 'required' ? '#ed4245' : '#faa61a') }">●</span>
                  {{ $t(doctorItemKeys[c.name] || c.name) }}
                  <span v-if="c.severity === 'optional'" class="d">（{{ $t('settings.doctor.optional') }}）</span>
                  <span v-if="c.size_hint" class="dep-badge">{{ c.size_hint }}</span>
                  <span v-if="c.heavy_memory" class="dep-badge warn">{{ $t('settings.doctor.heavyMemBadge') }}</span>
                </div>
                <div class="d">{{ c.detail }}</div>
                <div class="d" v-if="!c.ok && c.fix" style="opacity:0.85"><b>{{ $t('settings.doctor.fix') }}:</b> {{ c.fix }}</div>
              </div>
            </div>
            <div class="setting-ctl">
              <span v-if="c.ok" class="dep-ready-badge">{{ $t('settings.doctor.ready') }}</span>
              <button
                v-else-if="c.installable"
                class="btn btn-sm"
                :disabled="isInstallRunning"
                @click="startComponentDownload([c.name])"
              >
                {{ isInstallRunning && activeInstallTask?.current_component === c.name ? $t('settings.doctor.installing') : $t('settings.doctor.download') }}
              </button>
            </div>
          </div>

          <!-- 汇总与批量选择下载操作栏 -->
          <div class="setting-row">
            <div class="lbl">
              <div v-if="doctorError" class="d" style="color:var(--danger)">{{ doctorError }}</div>
              <div v-else-if="!doctor && doctorLoading" class="d">{{ $t('common.loading') }}</div>
              <div v-else class="d">{{ doctorFailed.length ? $t('settings.doctor.summaryFail', { n: doctorFailed.length }) : $t('settings.doctor.summaryOk') }}</div>
            </div>
            <div class="setting-ctl">
              <button class="btn btn-sm" :disabled="doctorLoading || isInstallRunning" @click="loadDoctor">{{ $t('settings.doctor.rerun') }}</button>
              <button
                v-if="standardMissingInstallable.length"
                class="btn btn-sm"
                :disabled="isInstallRunning"
                @click="selectStandardMissing"
              >{{ $t('settings.doctor.selectMissing') }}</button>
              <button
                v-if="selectedComponents.length"
                class="btn btn-sm"
                :disabled="isInstallRunning"
                @click="clearComponentSelection"
              >{{ $t('settings.doctor.clearSelection') }}</button>
              <button
                v-if="missingInstallable.length"
                class="btn btn-sm btn-primary"
                :disabled="isInstallRunning || selectedComponents.length === 0"
                @click="startComponentDownload(selectedComponents)"
              >{{ $t('settings.doctor.downloadSelected', { n: selectedComponents.length }) }}</button>
            </div>
          </div>
        </div>
        <div class="settings-group">
          <div class="settings-group-title">{{ $t('settings.system.voiceOutput') }}</div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.system.ttsEnabled') }}</div><div class="d">{{ $t('settings.system.ttsEnabledDesc') }}</div></div>
            <div class="setting-ctl"><label class="toggle-switch"><input type="checkbox" :checked="ttsEnabled" @change="ttsEnabled = !ttsEnabled" /><span class="toggle-slider"></span></label></div>
          </div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.system.ttsBackend') }}</div><div class="d">{{ $t('settings.system.ttsBackendDesc') }}</div></div>
            <div class="setting-ctl">
              <div class="seg">
                <button :class="{ on: ttsBackend === 'local' }" @click="ttsBackend = 'local'">{{ $t('settings.voice.local') }}</button>
                <button :class="{ on: ttsBackend === 'api' }" @click="ttsBackend = 'api'">{{ $t('settings.voice.cloud') }}</button>
              </div>
            </div>
          </div>
          <template v-if="ttsBackend === 'api'">
            <div class="setting-row">
              <div class="lbl"><div class="t">{{ $t('settings.model.apiKey') }}</div></div>
              <div class="setting-ctl"><button type="button" class="btn" @click="sensitiveSetup.openWizard('credentials')">管理 TTS 密钥</button></div>
            </div>
            <div class="setting-row">
              <div class="lbl"><div class="t">{{ $t('settings.model.apiUrl') }}</div><div class="d">{{ $t('settings.vision.emptyOpenAI') }}</div></div>
              <div class="setting-ctl"><input class="input w-240" v-model.lazy="ttsApiUrl" placeholder="https://api.openai.com/v1/audio/speech" /></div>
            </div>
            <div class="setting-row">
              <div class="lbl"><div class="t">{{ $t('settings.model.name') }}</div><div class="d">{{ $t('settings.system.ttsApiModelDesc') }}</div></div>
              <div class="setting-ctl"><input class="input w-200" v-model.lazy="ttsApiModel" /></div>
            </div>
            <div class="setting-row">
              <div class="lbl"><div class="t">{{ $t('settings.system.voice') }}</div><div class="d">{{ $t('settings.system.voiceDesc') }}</div></div>
              <div class="setting-ctl"><input class="input w-200" v-model.lazy="ttsApiVoice" /></div>
            </div>
          </template>
        </div>
        <div class="settings-divider"></div>
        <div class="settings-group">
          <div class="settings-group-title">{{ $t('settings.system.debugLog') }}</div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.system.debugMode') }}</div><div class="d">{{ $t('settings.system.debugModeDesc') }}</div></div>
            <div class="setting-ctl"><label class="toggle-switch"><input type="checkbox" :checked="debugEnabled" @change="debugEnabled = !debugEnabled" /><span class="toggle-slider"></span></label></div>
          </div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.system.logging') }}</div><div class="d">{{ $t('settings.system.loggingDesc') }}</div></div>
            <div class="setting-ctl"><label class="toggle-switch"><input type="checkbox" :checked="loggingEnabled" @change="loggingEnabled = !loggingEnabled" /><span class="toggle-slider"></span></label></div>
          </div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.system.logLevel') }}</div><div class="d">{{ $t('settings.system.logLevelDesc') }}</div></div>
            <div class="setting-ctl">
              <div class="seg">
                <button v-for="lv in ['DEBUG', 'INFO', 'WARNING', 'ERROR']" :key="lv" :class="{ on: logLevel === lv }" @click="logLevel = lv">{{ lv }}</button>
              </div>
            </div>
          </div>
          <div class="setting-row">
            <div class="lbl"><div class="t">{{ $t('settings.system.maxWorkers') }}</div><div class="d">{{ $t('settings.system.restartHint') }}</div></div>
            <div class="setting-ctl"><input class="input w-110" type="number" v-model.number="maxWorkers" /></div>
          </div>
        </div>
      </div>

      <!-- ═══════════════ 高级 ═══════════════ -->
      <div v-if="activeTab === 'advanced'" class="settings-section">
        <div class="settings-group">
          <div class="settings-group-title">{{ $t('settings.advanced.title') }}</div>
          <p class="settings-hint">{{ $t('settings.advanced.hint') }}</p>
          <div v-if="advancedKeys.length === 0" class="empty-state empty-padded"><p class="empty-text">{{ $t('settings.advanced.empty') }}</p></div>
          <table v-else class="data-table">
            <thead><tr><th>{{ $t('common.name') }}</th><th>{{ $t('settings.advanced.currentValue') }}</th><th>{{ $t('common.action') }}</th></tr></thead>
            <tbody>
              <tr v-for="k in advancedKeys" :key="k">
                <td><code class="text-sm">{{ k }}</code></td>
                <td><span class="mono-sm">{{ typeof configStore.config[k] === 'object' ? JSON.stringify(configStore.config[k]) : String(configStore.config[k]) }}</span></td>
                <td><button class="btn btn-sm" @click="editConfig(k, configStore.config[k])">{{ $t('common.edit') }}</button></td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <!-- ═══════════════ 通用设置 ═══════════════ -->
      <div v-if="activeTab === 'general'" class="settings-section">
        <div class="settings-group">
          <label class="settings-row">
            <span class="settings-row-label">{{ $t('settings.general.language') }}</span>
            <span class="flex-1-muted">{{ $t('settings.general.languageDesc') }}</span>
            <select class="input settings-lang-select" :value="localeStore.locale" @change="localeStore.setLocale($event.target.value)">
              <option v-for="(l, code) in locales" :key="code" :value="code">{{ l.name }}</option>
            </select>
          </label>
          <label class="settings-row" @click.prevent="launchAtStartup = !launchAtStartup">
            <span class="settings-row-label">{{ $t('settings.general.launchAtStartup') }}</span>
            <span class="flex-1-muted">{{ $t('settings.general.launchAtStartupDesc') }}</span>
            <span class="toggle-switch"><input type="checkbox" :checked="launchAtStartup" /><span class="toggle-slider"></span></span>
          </label>
          <label class="settings-row" @click.prevent="preventSleep = !preventSleep">
            <span class="settings-row-label">{{ $t('settings.general.preventSleep') }}</span>
            <span class="flex-1-muted">{{ $t('settings.general.preventSleepDesc') }}</span>
            <span class="toggle-switch"><input type="checkbox" :checked="preventSleep" /><span class="toggle-slider"></span></span>
          </label>
          <label class="settings-row" @click.prevent="allowLocation = !allowLocation">
            <span class="settings-row-label">{{ $t('settings.general.allowLocation') }}</span>
            <span class="flex-1-muted">{{ $t('settings.general.allowLocationDesc') }}</span>
            <span class="toggle-switch"><input type="checkbox" :checked="allowLocation" /><span class="toggle-slider"></span></span>
          </label>
        </div>
        <div class="settings-divider"></div>
        <div class="settings-group">
          <div class="settings-group-title">{{ $t('settings.general.shortcut') }}</div>
          <div class="settings-shortcut" @click="startEditShortcut">
            <input v-if="editingShortcut" ref="shortcutInput" v-model="shortcutKeys" class="input shortcut-input" @blur="saveShortcut" @keyup.enter="saveShortcut" />
            <span v-else class="shortcut-key">{{ shortcutKeys }}</span>
            <span class="shortcut-desc">{{ $t('settings.general.shortcutDesc') }}</span>
          </div>
        </div>
        <div class="settings-divider"></div>
        <div class="settings-group">
          <div class="settings-group-title">{{ $t('settings.general.dock') }}</div>
          <p class="settings-hint">{{ $t('settings.general.dockHint') }}</p>
        </div>
        <div class="settings-divider"></div>
        <div class="settings-group">
          <div class="settings-group-title">{{ $t('settings.general.storage') }}</div>
          <div class="settings-path-row">
            <span class="settings-path">{{ storagePath }}</span>
            <button class="btn btn-sm settings-copy-btn" @click="copyPath">
              <img class="settings-logo" src="/favicon.jpg" alt="Logo" />{{ $t('common.copy') }}
            </button>
          </div>
        </div>
        <div class="settings-divider"></div>
        <div class="settings-group">
          <div class="settings-version-row">
            <span class="settings-version-label">{{ $t('settings.general.currentVersion', { version: appVersion }) }}</span>
            <span v-if="updateInfo?.update_available" class="settings-update-badge" :title="$t('settings.general.goDownload')" @click="updateInfo.release_url && openLink(updateInfo.release_url)">{{ $t('settings.general.updateAvailable', { latest: updateInfo.latest }) }} ↗</span>
            <div class="settings-btn-row">
              <button class="btn btn-sm" @click="openDiagnostics">{{ $t('settings.general.diagnostics') }}</button>
              <button class="btn btn-sm" :disabled="checkingUpdate" @click="checkUpdates">{{ checkingUpdate ? $t('settings.general.checking') : $t('settings.general.checkUpdate') }}</button>
            </div>
          </div>
        </div>
        <div class="settings-divider"></div>
        <div class="settings-group">
          <div class="settings-links">
            <a class="settings-link" href="#" @click.prevent="openLink('https://cortexagent.com/terms')">{{ $t('settings.general.terms') }} <span class="link-arrow">↗</span></a>
            <a class="settings-link" href="#" @click.prevent="openLink('https://cortexagent.com/privacy')">{{ $t('settings.general.privacy') }} <span class="link-arrow">↗</span></a>
            <a class="settings-link" href="#" @click.prevent="openLink('https://cortexagent.com')">{{ $t('settings.general.website') }} <span class="link-arrow">↗</span></a>
            <a class="settings-link" href="#" @click.prevent="showLegalModal">{{ $t('settings.general.legal') }} <span class="link-arrow">↗</span></a>
          </div>
        </div>
        <div class="settings-copyright">{{ $t('settings.about.legalSummary') }}</div>
      </div>

      <!-- ═══════════════ 授权设置 ═══════════════ -->
      <div v-if="activeTab === 'auth'" class="settings-section">
        <div class="settings-group">
          <div class="settings-group-title">{{ $t('settings.auth.title', { count: Object.keys(configStore.config).length }) }}</div>
          <div v-if="Object.keys(configStore.config).length === 0" class="empty-state empty-padded"><p class="empty-text">{{ $t('settings.auth.empty') }}</p></div>
          <table v-else class="data-table">
            <thead><tr><th>{{ $t('settings.auth.key') }}</th><th>{{ $t('settings.advanced.currentValue') }}</th><th>{{ $t('common.action') }}</th></tr></thead>
            <tbody>
              <tr v-for="(v, k) in configStore.config" :key="k">
                <td><code class="text-sm">{{ k }}</code></td>
                <td><span class="config-cell-value">{{ isSecretKey(k) ? '••••••••' : (typeof v === 'object' ? JSON.stringify(v) : String(v)) }}</span></td>
                <td><button class="btn btn-sm" @click="editConfig(k, v)">{{ $t('common.edit') }}</button></td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <!-- ═══════════════ 关于 ═══════════════ -->
      <div v-if="activeTab === 'about'" class="settings-section">
        <div class="settings-about">
          <img class="settings-logo-lg" src="/favicon.jpg" alt="Logo" />
          <div class="settings-about-title">cortex</div>
          <div class="settings-about-version">v{{ appVersion }}</div>
          <p class="settings-about-desc">{{ $t('settings.about.desc') }}</p>
          <div class="legal-notice-box">{{ $t('settings.about.legalSummary') }}</div>
        </div>
        <div class="settings-divider"></div>
        <div class="settings-group">
          <div class="settings-links">
            <a class="settings-link" href="#" @click.prevent="openLink('https://cortexagent.com/terms')">{{ $t('settings.general.terms') }} <span class="link-arrow">↗</span></a>
            <a class="settings-link" href="#" @click.prevent="openLink('https://cortexagent.com/privacy')">{{ $t('settings.general.privacy') }} <span class="link-arrow">↗</span></a>
            <a class="settings-link" href="#" @click.prevent="openLink('https://cortexagent.com')">{{ $t('settings.general.website') }} <span class="link-arrow">↗</span></a>
            <a class="settings-link" href="#" @click.prevent="showLegalModal">{{ $t('settings.general.legal') }} <span class="link-arrow">↗</span></a>
            <a class="settings-link" href="#" @click.prevent="showLicensesModal">{{ $t('settings.general.licenses') }} <span class="link-arrow">↗</span></a>
          </div>
        </div>
      </div>

    </div>
  </div>

  <!-- Legal Notice Modal -->
  <div v-if="showLegal" class="modal-overlay" @click.self="showLegal = false">
    <div class="modal diag-modal">
      <div class="modal-header">
        <span>{{ $t('settings.general.legal') }}</span>
        <button class="btn btn-sm" @click="showLegal = false">✕</button>
      </div>
      <div class="modal-body">
        <div class="legal-markdown" v-html="legalHtml"></div>
      </div>
    </div>
  </div>

  <!-- Third-Party Licenses Modal -->
  <div v-if="showLicenses" class="modal-overlay" @click.self="showLicenses = false">
    <div class="modal diag-modal">
      <div class="modal-header">
        <span>{{ $t('settings.general.licenses') }}</span>
        <button class="btn btn-sm" @click="showLicenses = false">✕</button>
      </div>
      <div class="modal-body">
        <pre class="licenses-pre">{{ licensesContent }}</pre>
      </div>
    </div>
  </div>

  <!-- Diagnostics Modal -->
  <div v-if="showDiag" class="modal-overlay" @click.self="showDiag = false">
    <div class="modal diag-modal">
      <div class="modal-header">
        <span>{{ $t('settings.general.diagnostics') }}</span>
        <button class="btn btn-sm" @click="showDiag = false">✕</button>
      </div>
      <div class="modal-body">
        <div v-if="diagLoading" class="empty-state empty-padded-lg"><p class="empty-text">{{ $t('settings.diagCollecting') }}</p></div>
        <pre v-else class="diag-pre">{{ JSON.stringify(diagData, null, 2) }}</pre>
      </div>
      <div class="modal-footer">
        <button class="btn btn-sm" :disabled="diagLoading || !diagData" @click="copyDiag">{{ $t('settings.diagCopyAll') }}</button>
        <button class="btn btn-sm" @click="showDiag = false">{{ $t('common.close') }}</button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.info-box { background: var(--bg-inset); border: 1px solid var(--border); border-radius: 8px; padding: 12px 14px; font-size: 13px; color: var(--text-primary); line-height: 2; }
.info-box-title { font-weight: 600; margin-bottom: 4px; }
.info-box-sub { font-weight: 600; margin: 6px 0 0; }
.setting-group-title-hint { font-weight: 400; color: var(--text-muted); font-size: 12px; }
.flex-col { display: flex; flex-direction: column; gap: 8px; margin-top: 4px; }
.text-right { text-align: right; }
.mt-3 { margin-top: 12px; }
.flex-wrap { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
.flex-start-gap { display: flex; gap: 8px; margin-bottom: 12px; }
.card-mb { margin-bottom: 10px; }
.card-header-flex { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.flex-mt { margin-top: 10px; display: flex; gap: 8px; flex-wrap: wrap; }
.mono-sm { font-family: var(--font-mono); font-size: 12px; }
.flex-1 { flex: 1; min-width: 0; }
.setting-hint-inline { font-size: 12px; color: var(--text-secondary); }
.model-tier-block { margin: 4px 0 14px; padding: 12px 14px; border: 1px solid var(--border); border-radius: 8px; background: var(--bg-inset); }
.model-tier-title { font-size: 13px; font-weight: 600; color: var(--text-primary); margin-bottom: 8px; }
.muted-sm { font-size: 12px; color: var(--text-muted); }
.ml-2 { margin-left: 8px; }
.flex-1-muted { flex: 1; min-width: 0; font-size: 12px; color: var(--text-muted); }
.key-input { flex: 1; min-width: 0; }
.licenses-pre { white-space: pre-wrap; word-break: break-word; font-family: var(--font-mono); font-size: 12px; line-height: 1.6; color: var(--text-primary); margin: 0; }
.legal-markdown { font-size: 13px; line-height: 1.7; color: var(--text-primary); word-break: break-word; }
.legal-markdown :deep(h1) { font-size: 18px; font-weight: 700; margin: 0 0 12px; padding-bottom: 6px; border-bottom: 1px solid var(--border); color: var(--text-primary); }
.legal-markdown :deep(h2) { font-size: 15px; font-weight: 600; margin: 16px 0 8px; color: var(--text-primary); }
.legal-markdown :deep(h3) { font-size: 13.5px; font-weight: 600; margin: 12px 0 6px; color: var(--text-primary); }
.legal-markdown :deep(p) { margin: 0 0 8px; }
.legal-markdown :deep(ul), .legal-markdown :deep(ol) { margin: 0 0 10px; padding-left: 20px; }
.legal-markdown :deep(li) { margin: 3px 0; }
.legal-markdown :deep(hr) { border: none; border-top: 1px solid var(--border); margin: 12px 0; }
.legal-markdown :deep(blockquote) { margin: 8px 0; padding: 6px 12px; border-left: 3px solid var(--border); color: var(--text-secondary); }
.legal-markdown :deep(strong) { font-weight: 600; }
.legal-notice-box { margin-top: 12px; padding: 10px 14px; border-radius: 8px; border: 1px solid var(--border); background: var(--bg-secondary, rgba(128,128,128,0.06)); font-size: 12px; line-height: 1.65; color: var(--text-secondary); text-align: left; max-width: 620px; }
.key-status { margin-top: 8px; font-size: 12px; }
.key-unconfigured { color: var(--text-muted); }

.w-50 { width: 50px; }
.w-60 { width: 60px; }
.w-80 { width: 80px; }
.w-110 { width: 110px; text-align: right; }
.w-120 { width: 120px; }
.w-160 { width: 160px; max-width: 100%; box-sizing: border-box; }
.w-200 { width: 200px; max-width: 100%; box-sizing: border-box; }
.w-220 { width: 220px; max-width: 100%; box-sizing: border-box; }
.w-240 { width: 240px; max-width: 100%; box-sizing: border-box; }
.w-280 { width: 280px; max-width: 100%; box-sizing: border-box; }
.w-360 { width: 360px; max-width: 100%; box-sizing: border-box; }
.w-flex-260 { flex: 1; min-width: 0; max-width: 260px; }
.w-flex-220 { flex: 1; min-width: 220px; }
.flex-gap-8 { display: flex; gap: 8px; align-items: center; }

/* 依赖安装结果 */
.install-result { display: flex; flex-direction: column; gap: 4px; padding: 8px 12px; border-radius: 6px; font-size: 12px; }
.install-result.success { background: rgba(88,166,255,.08); border: 1px solid rgba(88,166,255,.2); }
.install-result.error { background: rgba(255,88,88,.08); border: 1px solid rgba(255,88,88,.2); }
.install-item { display: flex; justify-content: space-between; gap: 12px; }
.pkg-name { color: var(--text-primary); }
.pkg-status { font-weight: 500; }
.pkg-status.already_installed, .pkg-status.installed { color: #3ba55d; }
.pkg-status.running { color: var(--link, #3b82f6); }
.pkg-status.install_failed, .pkg-status.failed, .pkg-status.error { color: #ef4444; }
.pkg-status.cancelled { color: var(--text-muted); }
.install-msg { margin-top: 4px; color: var(--text-secondary); font-style: italic; }

/* 依赖选择与实时下载进度条 */
.doctor-lbl-row { display: flex; align-items: flex-start; gap: 10px; }
.doctor-checkbox { margin-top: 3px; width: 15px; height: 15px; cursor: pointer; flex-shrink: 0; accent-color: var(--link, #3b82f6); }
.dep-badge { display: inline-block; margin-left: 6px; padding: 1px 6px; border-radius: 4px; font-size: 11px; background: var(--bg-secondary); border: 1px solid var(--border); color: var(--text-secondary); vertical-align: middle; }
.dep-badge.warn { background: rgba(250,166,26,.12); border-color: rgba(250,166,26,.35); color: #d97706; }
.dep-ready-badge { font-size: 11px; font-weight: 500; color: #3ba55d; padding: 2px 8px; border-radius: 999px; background: rgba(59,165,93,.12); }
.install-progress-box { margin: 8px 0 14px; padding: 12px 14px; border-radius: 8px; border: 1px solid var(--border); background: var(--bg-secondary); display: flex; flex-direction: column; gap: 10px; }
.install-progress-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }
.install-progress-title { display: flex; align-items: center; gap: 10px; font-size: 13px; font-weight: 600; color: var(--text-primary); }
.progress-track { width: 100%; height: 8px; border-radius: 999px; background: var(--bg-inset, rgba(128,128,128,.16)); overflow: hidden; }
.progress-track.sm { height: 5px; }
.progress-fill { height: 100%; border-radius: 999px; background: var(--link, #3b82f6); transition: width 0.22s ease; }
.progress-fill.done { background: #3ba55d; }
.progress-fill.error { background: #ef4444; }
.install-items-list { display: flex; flex-direction: column; gap: 8px; }
.install-item-card { padding: 8px 10px; border-radius: 6px; background: var(--bg-tertiary); border: 1px solid var(--border-light); display: flex; flex-direction: column; gap: 5px; }
.install-item-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; font-size: 12px; }
.install-item-meta { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.install-item-stage { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
.btn-link-sm { background: none; border: none; padding: 0; font-size: 11px; color: var(--link, #3b82f6); cursor: pointer; }
.btn-link-sm:hover { text-decoration: underline; }
.install-logs { margin: 4px 0 0; padding: 8px; max-height: 150px; overflow: auto; border-radius: 6px; background: var(--bg-inset, rgba(0,0,0,.06)); font-family: var(--font-mono); font-size: 11px; line-height: 1.45; white-space: pre-wrap; word-break: break-all; color: var(--text-secondary); }

/* 声纹说话人列表 */
.speaker-list { display: flex; flex-wrap: wrap; gap: 8px; margin: 6px 0 8px; }
.speaker-chip { display: inline-flex; align-items: center; gap: 8px; padding: 4px 10px; border: 1px solid var(--border); border-radius: 6px; background: var(--bg-inset); font-size: 12px; }
.speaker-name { font-weight: 500; color: var(--text-primary); }

/* 模式切换按钮悬浮详情卡片 */
.mode-seg { overflow: visible; }
.mode-tip-wrap { position: relative; display: inline-flex; }
.mode-tip-card {
  position: absolute;
  top: calc(100% + 8px);
  right: 0;
  width: 320px;
  max-width: min(340px, calc(100vw - 48px));
  padding: 12px 14px;
  border-radius: 10px;
  background: var(--bg-elevated, var(--bg-secondary));
  border: 1px solid var(--border);
  box-shadow: var(--shadow-lg, 0 10px 28px rgba(0, 0, 0, 0.2));
  color: var(--text-primary);
  text-align: left;
  z-index: 60;
  pointer-events: none;
  opacity: 0;
  visibility: hidden;
  transform: translateY(-4px);
  transition: opacity 0.14s ease, transform 0.14s ease, visibility 0.14s ease;
}
.mode-tip-wrap:hover .mode-tip-card,
.mode-tip-wrap:focus-within .mode-tip-card {
  opacity: 1;
  visibility: visible;
  transform: translateY(0);
}
.mode-tip-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 6px;
}
.mode-tip-title { font-size: 13px; font-weight: 600; color: var(--text-primary); }
.mode-tip-badge {
  font-size: 11px;
  font-weight: 500;
  padding: 2px 7px;
  border-radius: 999px;
  background: var(--bg-tertiary);
  color: var(--text-secondary);
  white-space: nowrap;
}
.mode-tip-card.tone-info .mode-tip-badge { background: var(--info-bg, rgba(59, 130, 246, 0.12)); color: var(--info, #3b82f6); }
.mode-tip-card.tone-success .mode-tip-badge { background: var(--success-bg, rgba(34, 197, 94, 0.12)); color: var(--success, #22c55e); }
.mode-tip-card.tone-warning .mode-tip-badge { background: var(--warning-bg, rgba(245, 158, 11, 0.14)); color: var(--warning, #d97706); }
.mode-tip-card.tone-danger .mode-tip-badge { background: var(--danger-bg, rgba(239, 68, 68, 0.14)); color: var(--danger, #ef4444); }
.mode-tip-card.tone-purple .mode-tip-badge { background: rgba(168, 85, 247, 0.14); color: var(--purple, #a855f7); }
.mode-tip-summary {
  margin: 0 0 8px;
  font-size: 12px;
  line-height: 1.55;
  color: var(--text-primary);
}
.mode-tip-row { margin-top: 6px; padding-top: 6px; border-top: 1px solid var(--border-light, var(--border)); }
.mode-tip-label {
  display: block;
  font-size: 11px;
  font-weight: 600;
  color: var(--text-muted);
  margin-bottom: 2px;
}
.mode-tip-row p {
  margin: 0;
  font-size: 12px;
  line-height: 1.5;
  color: var(--text-secondary);
}
@media (max-width: 720px) {
  .mode-tip-card { left: 0; right: auto; }
}
</style>
