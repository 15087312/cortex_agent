<script setup>
defineOptions({ name: 'Pet' })
import { ref, computed, onMounted, onUnmounted, nextTick, watch } from 'vue'
import { useToastStore } from '@/stores/toast.js'
import { useSensitiveSetupStore } from '@/stores/sensitiveSetup.js'
import { endpoints, request, getApiKey } from '@/api.js'
import Icon from '@/components/Icon.vue'
import ToolCard from '@/components/tools/ToolCard.vue'
import { useI18n } from 'vue-i18n'
import { useConfirm } from '@/composables/useDialog.js'
import { pickAudioMimeType, ensureMicAvailable, formatMicError } from '@/utils/audio.js'
import { VoiceClient } from '@/ws/voice_client.js'

const { t } = useI18n()
const toast = useToastStore()
const sensitiveSetup = useSensitiveSetupStore()
const confirm = useConfirm()

// ── 页面 UI 状态持久化（切走/重进桌宠页不丢失 Tab、草稿、停止状态与搜索过滤）──
const _PET_UI_STORAGE_KEY = 'cortex_pet_page_state_v1'
function _readPetUiState() {
  try {
    const raw = localStorage.getItem(_PET_UI_STORAGE_KEY)
    const parsed = raw ? JSON.parse(raw) : null
    return parsed && typeof parsed === 'object' ? parsed : {}
  } catch { return {} }
}
function _patchPetUiState(patch) {
  try {
    const next = { ..._readPetUiState(), ...patch }
    localStorage.setItem(_PET_UI_STORAGE_KEY, JSON.stringify(next))
  } catch { /* 静默 */ }
}
const _savedUi = _readPetUiState()

// ── Tab ──
const tab = ref(['chat', 'settings', 'memory'].includes(_savedUi.tab) ? _savedUi.tab : 'chat')
watch(tab, (val) => {
  _patchPetUiState({ tab: val })
  if (recording.value) stopRecording()
})

// ── 对话 ──
let _uid = 0                      // 工具气泡本地 id 计数
const messages = ref([])          // {role, content}
const input = ref(typeof _savedUi.input === 'string' ? _savedUi.input : '')
watch(input, (val) => { _patchPetUiState({ input: val }) })
const sending = ref(false)
const sleeping = ref(false)
let currentStreamIsAuto = false
let currentRoundCount = 0
const abortCtl = ref(null)
const messagesWrap = ref(null)
let autoTimer = null // 连续思考模式的下一轮定时器
let stopAuto = _savedUi.stopAuto === true // 用户点「停止」后终止本页的持续思考（持久化）
function setStopAuto(v) {
  stopAuto = !!v
  _patchPetUiState({ stopAuto })
}
let autoStartTimer = null // 开启总开关后延迟启动自动回复（等首屏历史/配置就绪）
const sendQueue = [] // 排队等待发送的消息（AI 输出中用户新发的消息）

// ── 语音录制 ──
const recording = ref(false)
let petMediaRecorder = null
let petAudioChunks = []
let petActiveStream = null

async function toggleRecording() {
  if (recording.value) { stopRecording() } else { await startRecording() }
}

async function startRecording() {
  let stream = null
  try {
    ensureMicAvailable()
    stream = await navigator.mediaDevices.getUserMedia({ audio: true })
    if (unmounted) {
      stream.getTracks().forEach(t => t.stop())
      return
    }
    petActiveStream = stream
    const mime = pickAudioMimeType()
    petMediaRecorder = mime ? new MediaRecorder(stream, { mimeType: mime }) : new MediaRecorder(stream)
    petAudioChunks = []
    petMediaRecorder.ondataavailable = (e) => { if (e.data.size > 0) petAudioChunks.push(e.data) }
    petMediaRecorder.onstop = async () => {
      try { stream.getTracks().forEach(t => t.stop()) } catch {}
      if (petActiveStream === stream) petActiveStream = null
      const blob = new Blob(petAudioChunks, { type: petMediaRecorder?.mimeType || mime || 'audio/webm' })
      petAudioChunks = []
      await transcribeAudio(blob, input)
    }
    petMediaRecorder.start()
    recording.value = true
  } catch (e) {
    if (stream) {
      try { stream.getTracks().forEach(t => t.stop()) } catch {}
      if (petActiveStream === stream) petActiveStream = null
    }
    toast.show(formatMicError(e) || t('pet.micError'), 'error')
  }
}

function stopRecording() {
  if (petMediaRecorder && petMediaRecorder.state !== 'inactive') {
    petMediaRecorder.stop()
    recording.value = false
  }
}

async function transcribeAudio(blob, target = input) {
  try {
    const r = await endpoints.petManualTranscribe(blob, 'zh')
    if (r?.success && r.data?.text) {
      target.value += (target.value ? ' ' : '') + r.data.text
    } else {
      toast.show(t('pet.transcribeFailed'), 'error')
    }
  } catch (e) {
    const reason = e?.body?.reason || e?.body?.error?.reason || ''
    if (reason === 'embedding_dim_mismatch' || reason === 'backend_mismatch') {
      toast.show('声纹模型已升级，请在设置中重新录入主人声纹', 'warning')
    } else if (e?.status === 403 || e?.body?.code === 'NOT_OWNER') {
      toast.show('仅识别主人声音，非主人语音已忽略', 'warning')
    } else {
      toast.show(t('pet.transcribeFailed'), 'error')
    }
  }
}

function openOwnerVoiceWizard() {
  sensitiveSetup.openWizard('owner')
}

function onRealtimeToggleClick() {
  // 允许未录入主人声纹时直接开启常开（开放收音模式，将录入所有人声音）
}

// 智能滚动：只有当用户原本就在底部附近时才跟随新输出；
// 用户向上翻阅历史时不强制拽回底部（距离底阈 60px）
let stickToBottom = true
function onMessagesScroll() {
  const el = messagesWrap.value
  if (!el) return
  stickToBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 60
}
function scrollDown({ force = false } = {}) {
  if (!force && !stickToBottom) return
  nextTick(() => {
    const el = messagesWrap.value
    if (el) el.scrollTop = el.scrollHeight
  })
}

function _normalizeToolTrace(tc, fallbackId) {
  if (!tc || typeof tc !== 'object') return null
  return {
    callId: tc.callId || tc.call_id || fallbackId,
    name: tc.name || '',
    args: tc.args || {},
    status: tc.status || 'ok',
    view: tc.view || null,
    durationMs: Number(tc.durationMs || 0),
    error: tc.error || '',
    preview: tc.preview || '',
  }
}

let lastSeenHistoryId = 0
async function loadHistory() {
  try {
    const r = await endpoints.petHistory(100)
    const rawItems = r?.data?.items || []
    const items = []
    let maxId = 0
    for (const m of rawItems) {
      const mid = Number(m.id || 0)
      if (mid > maxId) maxId = mid
      if (Array.isArray(m.tool_calls) && m.tool_calls.length) {
        m.tool_calls.forEach((tc, idx) => {
          const trace = _normalizeToolTrace(tc, `hist_${mid}_${idx}`)
          if (trace) {
            items.push({
              _id: `ht_${mid}_${idx}`,
              role: 'assistant',
              content: '',
              thinking: '',
              tool: trace,
            })
          }
        })
      }
      items.push({
        id: m.id,
        role: m.role,
        content: m.content,
        source: m.source || 'chat',
        thinking: m.thinking || '',
      })
    }
    messages.value = items
    if (maxId > 0) lastSeenHistoryId = maxId
    scrollDown()
  } catch { /* 后端未就绪时静默 */ }
}

// ── 语音播放（桌宠回复 TTS）──
let currentAudio = null
function playPetAudio(url, onEnded = null) {
  let called = false
  const done = () => {
    if (called) return
    called = true
    if (onEnded) onEnded()
  }
  try {
    stopPetAudio()
    const audio = new Audio(url)
    currentAudio = audio
    // 全双工链路：播放结束（或 autoplay 被拦截）都要回执 tts_done，后端状态机才能从 SPEAKING 回 IDLE
    if (onEnded) {
      audio.onended = () => { if (currentAudio === audio) done() }
      audio.onerror = () => { if (currentAudio === audio) done() }
    }
    audio.play().catch((err) => {
      if (currentAudio !== audio) return
      console.warn('[PetAudio] 播放失败:', err)
      if (err && err.name === 'NotAllowedError') {
        toast.show('浏览器阻止了语音自动播放，请点击页面任意处以允许声音', 'warning')
      } else if (err && err.name !== 'AbortError') {
        toast.show('语音播放失败，请检查音频服务', 'warning')
      }
      done()
    })
  } catch { done() }
}
function stopPetAudio() {
  if (currentAudio) {
    try {
      currentAudio.onended = null
      currentAudio.onerror = null
      currentAudio.pause()
      currentAudio.currentTime = 0
    } catch { /* */ }
    currentAudio = null
  }
}

// ── 全双工语音（浏览器麦克风 → WS PCM → 后端 VAD/ASR → TTS URL）──
// 与上面"后端麦克风 + SSE"的半双工路径并存；只在用户显式开启时建立这条链路。
const voiceFullDuplex = ref(false)
const voicePartial = ref('')
const voiceFinal = ref('')
const voiceWsState = ref('')
let voiceClient = null
let voiceConnecting = false
let voiceFinalTimer = null

async function startFullDuplexVoice() {
  if (voiceConnecting || voiceClient) return
  if (!masterEnabled.value) {
    toast.show(t('pet.masterDisabledHint'), 'warning')
    return
  }
  if (!cfg.value.realtime_voice) {
    toast.show('请先在桌宠「设置」中开启「实时语音（常开）」并保存', 'warning')
    return
  }
  voiceConnecting = true
  let client = null
  try {
    ensureMicAvailable()
    client = new VoiceClient()
    client.onState = (state) => { voiceWsState.value = state }
    client.onPartial = (text) => { voicePartial.value = text }
    client.onFinal = (text) => {
      voiceFinal.value = text
      voicePartial.value = ''
      // 后端异步完成语音回复后刷新对话列表，让语音消息与回复实时出现在聊天区
      if (voiceFinalTimer) clearTimeout(voiceFinalTimer)
      voiceFinalTimer = setTimeout(() => {
        voiceFinalTimer = null
        if (!unmounted && !sending.value) loadHistory()
      }, 1200)
    }
    client.onTtsUrl = (url) => {
      if (!sending.value) loadHistory()
      // 播放结束后发 tts_done，否则后端状态机停在 SPEAKING，下一轮无法开始
      playPetAudio(url, () => client.sendCommand('tts_done'))
    }
    client.onInterrupt = () => { stopPetAudio(); voicePartial.value = '' }
    client.onClose = () => { voiceFullDuplex.value = false; voiceWsState.value = '' }
    client.onError = (e) => { toast.show(t('pet.voiceMicError', { err: formatMicError(e) }), 'error') }
    await client.connect()
    if (unmounted) {
      try { client.disconnect() } catch {}
      return
    }
    await client.startMic()
    if (unmounted) {
      try { client.disconnect() } catch {}
      return
    }
    voiceClient = client
    voiceFullDuplex.value = true
  } catch (e) {
    try { (client || voiceClient)?.disconnect() } catch {}
    voiceClient = null
    voiceFullDuplex.value = false
    toast.show(t('pet.voiceMicError', { err: formatMicError(e) }), 'error')
  } finally {
    voiceConnecting = false
  }
}

function stopFullDuplexVoice() {
  try { voiceClient?.disconnect() } catch {}
  voiceClient = null
  voiceFullDuplex.value = false
  voiceWsState.value = ''
  voicePartial.value = ''
  stopPetAudio()
}

function toggleFullDuplexVoice() {
  if (voiceFullDuplex.value) stopFullDuplexVoice()
  else startFullDuplexVoice()
}

function isEmptyAssistant(m) {
  return !!(m && m.role === 'assistant' && !m.content && !m.thinking && !m.tool)
}
function popTrailingEmptyAssistants() {
  while (isEmptyAssistant(messages.value[messages.value.length - 1])) {
    messages.value.pop()
  }
}

// 工具全部执行完毕、等待模型输出下一段文字/思考时，仅在列表末尾展示唯一一个“思考中…”
const showPostToolWaiting = computed(() => {
  if (!sending.value || sleeping.value || messages.value.length === 0) return false
  const tail = messages.value[messages.value.length - 1]
  if (!tail || !tail.tool || tail.tool.status === 'running') return false
  return !messages.value.some((m) => m.tool && m.tool.status === 'running')
})

// SSE 帧泵：与文本聊天/互动共用（token / chunk / round_complete / error / done）。
// 返回流结束时的最后一条消息引用（供 noReply / 失败提示写入）
async function pumpSse(res, { last, onRoundStart, onError, onFallback, onDone } = {}) {
  const reader = res.body.getReader()
  const decoder = new TextDecoder()
  let buf = ''
  const ensureTextBubble = () => {
    if (!last || last.role !== 'assistant' || last.tool || !messages.value.includes(last)) {
      messages.value.push({ role: 'assistant', content: '', thinking: '' })
      last = messages.value[messages.value.length - 1]
    }
    return last
  }
  for (;;) {
    const { done, value } = await reader.read()
    if (done) break
    buf += decoder.decode(value, { stream: true })
    // sse-starlette 默认用 \r\n 行分隔（帧尾为 \r\n\r\n），兼容纯 \n\n
    const frames = buf.split(/\r?\n\r?\n/)
    buf = frames.pop()
    frames.forEach((frame) => {
      // 合并全部 data: 行（多行 data 拼接；\r 由 trim 去除）
      const data = frame.split('\n')
        .filter((l) => l.startsWith('data:'))
        .map((l) => l.slice(5).trim())
        .join('')
      if (!data) return
      const evName = frame.split('\n')
        .filter((l) => l.startsWith('event:'))
        .map((l) => l.slice(6).trim())[0] || ''
      let evt
      try { evt = JSON.parse(data) } catch { return }
      if (evName === 'done') {
        // SSE 结束：删掉本轮最后可能遗留的空白消息（round_complete 后未再收到内容）；
        // 语音开关开启时，done 帧携带后端合成好的音频 URL → 播放桌宠回复
        popTrailingEmptyAssistants()
        const tail = messages.value[messages.value.length - 1]
        if (tail && tail.role === 'assistant') last = tail
        if (evt.audio_url) playPetAudio(evt.audio_url)
        if (evt.fallback && onFallback) onFallback()
        if (onDone) onDone(evt)
      } else if (evName === 'sleep' || evt.sleeping != null) {
        sleeping.value = !!evt.sleeping
        if (sleeping.value) popTrailingEmptyAssistants()
      } else if (evt.token != null) {
        sleeping.value = false
        ensureTextBubble().content += evt.token
        scrollDown()
      } else if (evt.chunk != null) {
        sleeping.value = false
        ensureTextBubble().thinking += evt.chunk
        scrollDown()
      } else if (evt.round_complete) {
        if (onRoundStart) onRoundStart()
        if (!sleeping.value && !isEmptyAssistant(messages.value[messages.value.length - 1])) {
          messages.value.push({ role: 'assistant', content: '', thinking: '' })
        }
        last = messages.value[messages.value.length - 1]
        scrollDown()
      } else if (evt.tool && evt.tool.call_id != null) {
        sleeping.value = false
        const tl = evt.tool
        if (tl.event === 'tool_call') {
          // 移走前面尚未产出任何文字/思考的空占位气泡，避免工具卡片上方悬留空白“思考中…”
          popTrailingEmptyAssistants()
          // 新工具调用 → 生成 trace 形状对象（供 ToolCard 渲染）
          messages.value.push({
            _id: 't' + (++_uid),
            role: 'assistant',
            content: '',
            thinking: '',
            tool: {
              callId: tl.call_id,
              name: tl.name || '',
              args: tl.args || {},
              status: 'running',
              view: tl.view || null,
              durationMs: 0,
              error: '',
              preview: '',
            },
          })
          last = messages.value[messages.value.length - 1]
        } else if (tl.event === 'tool_result') {
          // 工具结果 → 按 call_id 找已有卡片原地更新
          const existing = [...messages.value].reverse().find(
            (m) => m.tool && m.tool.callId === tl.call_id,
          )
          if (existing) {
            existing.tool.status = tl.status || 'ok'
            existing.tool.preview = tl.preview || ''
            existing.tool.view = tl.view || existing.tool.view
          }
        }
        scrollDown()
      } else if (evt.error) {
        if (onError) onError(evt.error)
        const target = ensureTextBubble()
        target.content = (target.content ? target.content + '\n' : '') + t('pet.error') + '：' + evt.error
        scrollDown()
      }
    })
  }
  // 流关闭（含无显式 done 帧的收尾）：清理末尾遗留的空白占位气泡
  popTrailingEmptyAssistants()
  const tail = messages.value[messages.value.length - 1]
  if (tail && tail.role === 'assistant') last = tail
  return last
}

async function send(autoText, queuedText = '') {
  const isAuto = autoText === '' // 空字符串 = 主动思考模式
  if (!masterEnabled.value) return // 桌宠关闭：不自动回复，也不接受手动对话
  // 任何一次发送都优先于“待启动的自动首轮 / 续聊定时器”，避免并发重叠
  if (autoStartTimer) { clearTimeout(autoStartTimer); autoStartTimer = null }
  if (autoTimer) { clearTimeout(autoTimer); autoTimer = null }
  if (isAuto && (stopAuto || sending.value)) return
  if (!isAuto) {
    setStopAuto(false) // 手动发消息 = 重新唤醒桌宠（自动续聊链路恢复并持久化）
  }
  const text = isAuto ? '' : (queuedText ? String(queuedText).trim() : input.value.trim())
  if (!isAuto && !text) return
  // AI 正在输出时处理用户消息：
  // 若当前处于休眠/后台主动思考/已进入第2轮续聊，立即中断后台流并发送用户消息（不再无限排队）；
  // 仅当正在实时生成用户上一条手动消息的首轮回复时才短暂排队，该轮一结束立即触发发送。
  if (!isAuto && sending.value) {
    sendQueue.push(text)
    if (!queuedText) input.value = ''
    if (sleeping.value || currentStreamIsAuto || currentRoundCount >= 1) {
      if (abortCtl.value) {
        abortCtl.value.abort()
        return
      }
    }
    toast.show(t('pet.queuedMessage'), 'info')
    return
  }
  if (!isAuto && !queuedText) input.value = ''
  popTrailingEmptyAssistants()
  if (!isAuto) messages.value.push({ role: 'user', content: text })
  messages.value.push({ role: 'assistant', content: '', thinking: '' })
  sending.value = true
  sleeping.value = false
  currentStreamIsAuto = isAuto
  currentRoundCount = 0
  scrollDown({ force: true }) // 用户主动发言/新气泡：回到底部
  const ctl = new AbortController()
  abortCtl.value = ctl
  let last = messages.value[messages.value.length - 1]
  let roundCount = 0
  let chatEpochLocal = ++chatEpoch
  let nextDelayFromServer = null
  const intervalSec = () => {
    const n = Number(cfg.value.min_think_interval)
    return Number.isFinite(n) ? Math.max(0, n) : 5
  }
  // 连续思考模式（单次循环 + 定时再启动）：切走其他页面仍保持单实例续聊，仅显式停止/关总开关/设轮次上限才停
  const shouldContinue = () => !stopAuto && masterEnabled.value && cfg.value.max_loop_rounds === 0
  try {
    const apiKey = getApiKey()
    const res = await fetch('/api/stream/pet/chat', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Accept: 'text/event-stream',
        ...(apiKey ? { 'X-API-Key': apiKey } : {}),
      },
      body: JSON.stringify({ text }),
      signal: ctl.signal,
    })
    if (!res.ok || !res.body) throw new Error('HTTP ' + res.status)
    let streamError = ''
    let fallbackNotified = false
    last = await pumpSse(res, {
      last,
      onRoundStart: () => {
        roundCount++
        currentRoundCount = roundCount
        // 有排队的用户消息且当前轮已产出完：立即结束本次流，让 finally 立刻发出排队消息
        if (sendQueue.length > 0 && abortCtl.value === ctl) {
          ctl.abort()
        }
      },
      onError: (msg) => { streamError = msg },
      onFallback: () => {
        if (fallbackNotified) return
        fallbackNotified = true
        toast.show(t('pet.apiFallback'), 'info')
      },
      onDone: (evt) => {
        if (evt && evt.next_delay != null && Number.isFinite(Number(evt.next_delay))) {
          nextDelayFromServer = Math.max(0, Number(evt.next_delay))
        }
      },
    })
    if (chatEpochLocal !== chatEpoch) return
    if (streamError) {
      // 模型/API 失败：保留本地气泡（错误原因已写入），不要用历史覆盖；
      // 同时停掉自动续聊，避免余额不足等错误被反复重试。
      stopAuto = true
      if (autoTimer) { clearTimeout(autoTimer); autoTimer = null }
      if (autoStartTimer) { clearTimeout(autoStartTimer); autoStartTimer = null }
      if (!isAuto) toast.show(t('pet.error') + '：' + streamError, 'error')
    } else {
      if (!isAuto && (!last || !last.content) && roundCount === 0) {
        if (!last || last.role !== 'assistant' || last.tool) {
          messages.value.push({ role: 'assistant', content: t('pet.noReply'), thinking: '' })
        } else {
          last.content = t('pet.noReply')
        }
      }
      // 正常结束后重拉历史：为已持久化的消息补上 id（支持逐条删除）
      await loadHistory()
      if (chatEpochLocal !== chatEpoch) return
      // 定时再启动：本次单轮思考完成后按后端返回的 next_delay（含退避与自主 sleep）预约下一轮。
      // 防重护栏：本轮产出与上一条助手消息完全相同 → 模型在复述，停止自动续聊
      const historyAfter = messages.value
      let lastTwo = null
      for (let i = historyAfter.length - 1; i >= 0; i--) {
        const m = historyAfter[i]
        if (m.role === 'assistant' && m.content) {
          if (lastTwo === null) { lastTwo = m.content; continue }
          if (lastTwo === m.content) { lastTwo = false }
          break
        }
      }
      if (lastTwo === false) {
        stopAuto = true
        toast.show(t('pet.stoppedRepetition'), 'info')
      }
      if (shouldContinue()) {
        if (autoTimer) clearTimeout(autoTimer)
        const delaySec = nextDelayFromServer !== null ? nextDelayFromServer : intervalSec()
        autoTimer = setTimeout(() => { autoTimer = null; if (!stopAuto && !sending.value) send('') }, delaySec * 1000)
      }
    }
  } catch (e) {
    if (e.name === 'AbortError') {
      popTrailingEmptyAssistants()
    } else {
      if (!last || !last.content) {
        if (!last || last.role !== 'assistant' || last.tool) {
          messages.value.push({ role: 'assistant', content: t('pet.sendFailed'), thinking: '' })
        } else {
          last.content = t('pet.sendFailed')
        }
      }
      if (!isAuto) toast.show(t('pet.sendFailed'), 'error')
      stopAuto = true
      if (autoTimer) { clearTimeout(autoTimer); autoTimer = null }
    }
  } finally {
    sending.value = false
    sleeping.value = false
    currentStreamIsAuto = false
    abortCtl.value = null
    scrollDown()
    // 队列中有排队消息（仅当前会话仍有效时）→ 自动发送下一条
    if (chatEpochLocal === chatEpoch && sendQueue.length > 0) {
      const next = sendQueue.shift()
      send(undefined, next)
    }
  }
}

function onInputEnter(e) {
  if (e && (e.isComposing || e.keyCode === 229)) return
  // 回车发送前用户必然在底部（输入框就在底部），发送后强制跟随
  stickToBottom = true
  send()
}

function stopSend() {
  if (autoTimer) { clearTimeout(autoTimer); autoTimer = null }
  setStopAuto(true) // 停止按钮同时终止持续思考链并持久化
  stopPetAudio() // 同时停止语音播放
  if (voiceClient && voiceFullDuplex.value) {
    try { voiceClient.sendCommand('tts_done') } catch { /* */ }
  }
  if (abortCtl.value) abortCtl.value.abort()
}

async function delMessage(m) {
  if (!m.id) return
  if (!(await confirm(t('common.confirmTitle') + ' — ' + t('common.delete') + '?'))) return
  try {
    const r = await endpoints.deletePetHistoryMessage(m.id)
    if (r?.success) {
      const idx = messages.value.indexOf(m)
      if (idx >= 0) messages.value.splice(idx, 1)
      toast.show(t('pet.msgDeleted'), 'success')
    } else {
      toast.show(t('pet.saveFailed'), 'error')
    }
  } catch { toast.show(t('pet.saveFailed'), 'error') }
}

// ── 设置 ──
const cfg = ref({
  persona: '', api_url: '', api_model: '', api_format: '', api_provider: '',
  api_key_set: false, loop_type: 'direct', memory_enabled: true,
  self_exploration_enabled: false,
  voice_enabled: false,
  realtime_voice: false,
  auto_speak: false,
  proactive_speak: false,
})
// 工具勾选：候选 = 全部工具；已选 = cfg.tools_whitelist
const allTools = ref([])   // [{name, description}]
const allowedToolNames = ref([])  // 后端透传的 PET_TOOL_WHITELIST，确保只展示真实生效工具
const toolSearch = ref(typeof _savedUi.toolSearch === 'string' ? _savedUi.toolSearch : '')
watch(toolSearch, (val) => { _patchPetUiState({ toolSearch: val }) })
async function loadAllTools() {
  try {
    const r = await endpoints.tools()
    const raw = r?.data?.tools || {}
    allTools.value = Array.isArray(raw)
      ? raw.map((x) => (typeof x === 'string' ? { name: x } : x))
      : Object.keys(raw).map((n) => ({
          name: n,
          description: (raw[n] && typeof raw[n] === 'object' && raw[n].description) || '',
        }))
  } catch { allTools.value = [] }
}
const filteredToolChoices = computed(() => {
  const allowSet = allowedToolNames.value.length ? new Set(allowedToolNames.value) : null
  const base = allowSet ? allTools.value.filter((x) => allowSet.has(x.name)) : allTools.value
  const q = (toolSearch.value || '').toLowerCase().trim()
  return q ? base.filter((x) => (x.name || '').toLowerCase().includes(q)) : base
})
function isToolAllowed(name) {
  return Array.isArray(cfg.value.tools_whitelist) && cfg.value.tools_whitelist.includes(name)
}
function toggleTool(name, checked) {
  const cur = Array.isArray(cfg.value.tools_whitelist) ? [...cfg.value.tools_whitelist] : []
  const i = cur.indexOf(name)
  if (checked && i < 0) cur.push(name)
  if (!checked && i >= 0) cur.splice(i, 1)
  cfg.value.tools_whitelist = cur
}
const savingCfg = ref(false)
// 桌宠总开关（全局 DESKTOP_PET_ENABLED，运行时启停后端引擎）
const masterEnabled = ref(true)
const savingMaster = ref(false)

// ── 人设（每个人设独立会话；编辑态与启用态分开，避免误切会话）──
const personas = ref([])
const activePersonaId = ref(null)   // 当前启用的人设（引擎正在用）
const editingPersonaId = ref(null)  // 编辑器里正在编辑的人设
const headerPersonaId = ref(null)   // 页眉快捷切换
const personaNameDraft = ref('')
const personaPromptDraft = ref('')
const personaCreating = ref(false)  // 新建模式（不污染当前人设内容）
const personaSaving = ref(false)

const personaDirty = computed(() => {
  if (personaCreating.value) {
    return !!(personaNameDraft.value.trim() || personaPromptDraft.value.trim())
  }
  const cur = personas.value.find((p) => p.id === editingPersonaId.value)
  if (!cur) return false
  return personaNameDraft.value !== (cur.name || '') || personaPromptDraft.value !== (cur.prompt || '')
})

async function loadMasterEnabled() {
  try {
    // 后端只提供 GET /config（整体配置），无 GET /config/{key}；
    // 读整体配置才能拿到上次保存的桌宠总开关（刷新/重启后遵循上次设置）。
    const r = await endpoints.config()
    const d = r?.data || {}
    masterEnabled.value = d.DESKTOP_PET_ENABLED !== false
  } catch { /* 静默，保持默认 true */ }
}

// 打开/关闭桌面宠物（进程级：拉起/停止窗口进程 + 同步引擎总开关）
// 窗口进程由后端 window_supervisor 统一持有：崩溃自动重启、Web 页可见状态。
function stopAutoLoop() {
  if (autoTimer) { clearTimeout(autoTimer); autoTimer = null }
  if (autoStartTimer) { clearTimeout(autoStartTimer); autoStartTimer = null }
  setStopAuto(true)
  if (abortCtl.value) abortCtl.value.abort()
  stopPetAudio()
}

function startAutoLoop({ force = false } = {}) {
  if (!masterEnabled.value) return
  if (!force && (stopAuto || cfg.value.max_loop_rounds !== 0)) return
  if (force) setStopAuto(false)
  if (autoTimer) { clearTimeout(autoTimer); autoTimer = null }
  if (autoStartTimer) clearTimeout(autoStartTimer)
  // 等首屏历史/配置加载完再开始，避免与初始渲染竞态
  autoStartTimer = setTimeout(() => {
    autoStartTimer = null
    if (masterEnabled.value && !stopAuto && !sending.value && cfg.value.max_loop_rounds === 0) send('')
  }, 200)
}

async function setMasterEnabled(v) {
  if (savingMaster.value || v === masterEnabled.value) return true
  savingMaster.value = true
  try {
    if (v) {
      const r = await endpoints.updateConfig('DESKTOP_PET_ENABLED', true)
      if (r?.success === false) throw new Error('config')
      try {
        const w = await endpoints.petWindowStart()
        if (w?.success === false) {
          toast.show(t('pet.windowStartFailed') + '：' + (w?.error || ''), 'error')
        } else {
          toast.show(t('pet.enabled'), 'success')
        }
      } catch {
        toast.show(t('pet.windowStartFailed'), 'error')
      }
    } else {
      // 先停窗口进程，再关引擎开关（后端不可达时仍继续关开关）
      try { await endpoints.petWindowStop() } catch { /* 忽略，继续 */ }
      const r = await endpoints.updateConfig('DESKTOP_PET_ENABLED', false)
      if (r?.success === false) throw new Error('config')
      toast.show(t('pet.disabled'), 'success')
      if (abortCtl.value) abortCtl.value.abort() // 关闭时中断当前思考
    }
    masterEnabled.value = v
    if (v) startAutoLoop({ force: true })
    else stopAutoLoop()
    await loadWindowStatus()
    return true
  } catch {
    toast.show(t('pet.saveFailed'), 'error')
    return false
  } finally {
    savingMaster.value = false
  }
}

// 开关失败时把 DOM 勾选状态回滚到真实值（:checked 绑定在值未变化时不会重绘）
async function onMasterToggle(e) {
  const ok = await setMasterEnabled(e.target.checked)
  if (!ok) e.target.checked = masterEnabled.value
}

// ── 桌宠窗口进程状态（后端监管：运行中/pid/崩溃重启次数）──
const petWindow = ref({ running: false, pid: null, restarts: 0, exit_code: null, gave_up_auto_restart: false })
async function loadWindowStatus() {
  try {
    const r = await endpoints.petWindowStatus()
    if (r?.data) petWindow.value = { ...petWindow.value, ...r.data }
  } catch { /* 静默 */ }
}
let windowPollTimer = null

const LOOP_TYPES = [
  { value: 'direct', labelKey: 'pet.loopDirect' },
  { value: 'custom', labelKey: 'pet.loopCustom' },
]

async function loadConfig() {
  try {
    const r = await endpoints.petConfig()
    const d = r?.data || {}
    allowedToolNames.value = Array.isArray(d.allowed_tools) ? d.allowed_tools : []
    cfg.value = {
      persona: d.persona || '', api_url: d.api_url || '', api_model: d.api_model || '',
      api_format: d.api_format || '', api_provider: d.api_provider || '',
      api_key_set: !!d.api_key_set, loop_type: d.loop_type || 'direct',
      memory_enabled: d.memory_enabled !== false,
      min_think_interval: d.min_think_interval ?? 5,
      tools_enabled: d.tools_enabled !== false,
      self_exploration_enabled: d.self_exploration_enabled === true,
      max_history: d.max_history ?? 8,
      max_output_tokens: d.max_output_tokens ?? 512,
      max_loop_rounds: d.max_loop_rounds ?? 0,
      idle_backoff_max: d.idle_backoff_max ?? 8,
      voice_enabled: !!d.voice_enabled,
      realtime_voice: !!d.realtime_voice,
      auto_speak: !!d.auto_speak,
      proactive_speak: !!d.proactive_speak,
      tools_whitelist: Array.isArray(d.tools_whitelist) ? d.tools_whitelist : [],
    }
  } catch { /* 静默 */ }
}

async function saveConfig() {
  savingCfg.value = true
  try {
    const patch = {
      api_url: cfg.value.api_url,
      api_model: cfg.value.api_model,
      api_format: cfg.value.api_format,
      api_provider: cfg.value.api_provider,
      loop_type: cfg.value.loop_type,
      memory_enabled: cfg.value.memory_enabled,
      min_think_interval: Number.isFinite(Number(cfg.value.min_think_interval)) ? Math.max(0, Number(cfg.value.min_think_interval)) : 5,
      tools_enabled: cfg.value.tools_enabled,
      self_exploration_enabled: !!cfg.value.self_exploration_enabled,
      max_history: Math.max(1, Number(cfg.value.max_history) || 8),
      max_output_tokens: Math.max(1, Number(cfg.value.max_output_tokens) || 512),
      max_loop_rounds: Math.max(0, Number(cfg.value.max_loop_rounds) || 0),
      idle_backoff_max: Math.max(1, Number(cfg.value.idle_backoff_max) || 8),
      voice_enabled: !!cfg.value.voice_enabled,
      realtime_voice: !!cfg.value.realtime_voice,
      auto_speak: !!cfg.value.auto_speak,
      proactive_speak: !!cfg.value.proactive_speak,
      tools_whitelist: Array.isArray(cfg.value.tools_whitelist) ? cfg.value.tools_whitelist : [],
    }
    const r = await endpoints.updatePetConfig(patch)
    if (r?.success) {
      toast.show(t('pet.saved'), 'success')
      await loadConfig()
      // 配置更新后若正在运行旧的主动思考流，立即中止并用新配置重新定时（如切换自主探索开关）
      if (sending.value && currentStreamIsAuto && abortCtl.value) {
        abortCtl.value.abort()
      }
      if (autoTimer) {
        clearTimeout(autoTimer)
        autoTimer = null
      }
      if (masterEnabled.value && !stopAuto && cfg.value.max_loop_rounds === 0 && !sending.value) {
        startAutoLoop()
      }
    } else {
      toast.show(t('pet.saveFailed'), 'error')
    }
  } catch {
    toast.show(t('pet.saveFailed'), 'error')
  } finally {
    savingCfg.value = false
  }
}

async function clearHistory() {
  if (autoTimer) { clearTimeout(autoTimer); autoTimer = null }
  try {
    const r = await endpoints.clearPetHistory()
    if (r?.success) { messages.value = []; toast.show(t('pet.historyCleared'), 'success') }
  } catch { toast.show(t('pet.saveFailed'), 'error') }
}

async function confirmClearHistory() {
  if (!(await confirm(t('pet.clearHistoryConfirm')))) return
  chatEpoch++
  sendQueue.length = 0
  stopAuto = true
  if (autoTimer) { clearTimeout(autoTimer); autoTimer = null }
  if (autoStartTimer) { clearTimeout(autoStartTimer); autoStartTimer = null }
  if (abortCtl.value) abortCtl.value.abort()
  stopPetAudio()
  await clearHistory()
}

// ── 人设管理：列表 + 独立编辑器（编辑不切会话，启用才切）──
function _fillEditor(p) {
  editingPersonaId.value = p?.id ?? null
  personaNameDraft.value = p?.name || ''
  personaPromptDraft.value = p?.prompt || ''
  personaCreating.value = false
}

async function loadPersonas() {
  try {
    const r = await endpoints.petPersonas()
    personas.value = r?.data?.items || []
    activePersonaId.value = r?.data?.active_id ?? (personas.value[0]?.id ?? null)
    headerPersonaId.value = activePersonaId.value
    // 编辑器跟随：没在新建、且编辑对象不存在时，回到当前启用的人设
    if (!personaCreating.value && !personas.value.some((p) => p.id === editingPersonaId.value)) {
      _fillEditor(personas.value.find((p) => p.id === activePersonaId.value) || personas.value[0])
    }
  } catch { /* 静默 */ }
}

async function editPersona(p) {
  if (!p) return
  if (!personaCreating.value && p.id === editingPersonaId.value) return
  if (personaDirty.value && !(await confirm(t('pet.personaDiscardConfirm')))) return
  _fillEditor(p)
}

async function startCreatePersona() {
  if (personaDirty.value && !(await confirm(t('pet.personaDiscardConfirm')))) return
  editingPersonaId.value = null
  personaNameDraft.value = ''
  personaPromptDraft.value = ''
  personaCreating.value = true
}

async function cancelPersonaEdit() {
  if (personaDirty.value && !(await confirm(t('pet.personaDiscardConfirm')))) return
  _fillEditor(personas.value.find((p) => p.id === activePersonaId.value) || personas.value[0])
}

async function savePersona() {
  const name = personaNameDraft.value.trim()
  const prompt = personaPromptDraft.value.trim()
  if (!name) { toast.show(t('pet.personaEmptyName'), 'error'); return }
  if (!prompt) { toast.show(t('pet.personaPromptEmpty'), 'error'); return }
  personaSaving.value = true
  try {
    if (personaCreating.value) {
      const r = await endpoints.createPetPersona(name, prompt)
      if (!r?.success) { toast.show(t('pet.personaDuplicate'), 'error'); return }
      await loadPersonas()
      _fillEditor(r.data)
      // 新建后直接启用：少一步点击，也避免“建好了却仍用旧人设”的困惑
      await activatePersona(r.data.id, { silent: true })
      toast.show(t('pet.personaCreated'), 'success')
    } else {
      if (!editingPersonaId.value) return
      const r = await endpoints.updatePetPersona(editingPersonaId.value, { name, prompt })
      if (r?.success === false) { toast.show(t('pet.personaDuplicate'), 'error'); return }
      await loadPersonas()
      await loadConfig()
      toast.show(t('pet.personaSaved'), 'success')
    }
  } catch { toast.show(t('pet.saveFailed'), 'error') }
  finally { personaSaving.value = false }
}

// 启用人设：停掉旧人设的流式输出与自动循环，清空旧排队消息，避免串会话
async function activatePersona(pid, { silent = false } = {}) {
  if (!pid) return
  chatEpoch++
  sendQueue.length = 0
  stopAuto = true
  if (autoTimer) { clearTimeout(autoTimer); autoTimer = null }
  if (autoStartTimer) { clearTimeout(autoStartTimer); autoStartTimer = null }
  if (abortCtl.value) abortCtl.value.abort()
  stopPetAudio()
  const r = await endpoints.activatePetPersona(pid)
  if (r?.success === false) throw new Error(r?.error || 'activate failed')
  activePersonaId.value = pid
  headerPersonaId.value = pid
  await loadConfig()
  await loadHistory()
  if (!silent) {
    const active = personas.value.find((p) => p.id === pid)
    toast.show(t('pet.personaSwitched', { name: active?.name || '' }), 'success')
  }
  // 恢复自动回复（仅在总开关开启且处于永久持续思考模式 max_loop_rounds===0 时）
  if (masterEnabled.value && cfg.value.max_loop_rounds === 0) {
    stopAuto = false
    if (autoTimer) clearTimeout(autoTimer)
    const n = Number(cfg.value.min_think_interval)
    const waitSec = Number.isFinite(n) ? Math.max(0, n) : 5
    autoTimer = setTimeout(() => {
      autoTimer = null
      if (!stopAuto && !sending.value) send('')
    }, waitSec * 1000)
  }
}

// 页眉下拉：切换到该人设（失败回滚选中项）
async function switchPersona() {
  const pid = Number(headerPersonaId.value)
  if (!pid || pid === activePersonaId.value) return
  try {
    await activatePersona(pid)
    if (!personaDirty.value) _fillEditor(personas.value.find((p) => p.id === pid))
  } catch {
    headerPersonaId.value = activePersonaId.value
    toast.show(t('pet.personaSwitchFailed'), 'error')
  }
}

async function deletePersona(p) {
  if (!p || personas.value.length <= 1) {
    toast.show(t('pet.personaLastCannotDelete'), 'error')
    return
  }
  if (!(await confirm(t('pet.personaDeleteConfirm', { name: p.name })))) return
  try {
    const r = await endpoints.deletePetPersona(p.id)
    if (!r?.success) throw new Error(r?.error || 'delete failed')
    const wasActive = p.id === activePersonaId.value
    if (p.id === editingPersonaId.value) editingPersonaId.value = null
    await loadPersonas()
    if (wasActive) {
      await activatePersona(activePersonaId.value, { silent: true })
      headerPersonaId.value = activePersonaId.value
    }
    toast.show(t('pet.personaDeleted'), 'success')
  } catch { toast.show(t('pet.saveFailed'), 'error') }
}

// ── 显示：<say> 是发声标记，气泡里不展示标签 ──
function stripSay(text) {
  return String(text || '').replace(/<\/?\s*say\s*>/gi, '').trim()
}

function safePetMediaUrl(raw, allowedPrefix) {
  const s = String(raw || '').trim()
  if (!s) return ''
  if (s.startsWith(allowedPrefix)) return s
  if (/^https?:\/\//i.test(s)) return s
  return ''
}

async function activateEditingPersona() {
  try {
    await activatePersona(editingPersonaId.value)
  } catch {
    toast.show(t('pet.personaSwitchFailed'), 'error')
  }
}

// ── 实时监听状态（后端麦克风）──
const voiceStatus = ref({ running: false, state: 'idle', tts_backend: '', pending: 0, cooldown: 0, last_error: '' })
let voicePollTimer = null
let lastVoiceDispatchSeen = 0
const activeMoodChip = ref(null)
let moodChipTimer = null
function showMoodChip(emoji, label) {
  if (!emoji && !label) return
  activeMoodChip.value = { emoji: emoji || '', label: label || '' }
  if (moodChipTimer) clearTimeout(moodChipTimer)
  moodChipTimer = setTimeout(() => { activeMoodChip.value = null; moodChipTimer = null }, 4000)
}
let petEventsAbort = null
let petEventsRetry = null

function applyIncomingMessage(msg) {
  if (!msg || !msg.role || typeof msg.content !== 'string') return
  const content = msg.content.trim()
  if (!content) return
  const mid = Number(msg.id || 0)
  if (mid > 0) {
    if (messages.value.some((m) => Number(m.id || 0) === mid)) return
    if (mid > lastSeenHistoryId) lastSeenHistoryId = mid
  }
  if (msg.role === 'user') {
    // 若本地 send() 刚插入了尚未拿到 id 的同文用户气泡，原位补齐 id，不重复显示
    for (let i = messages.value.length - 1; i >= Math.max(0, messages.value.length - 4); i--) {
      const m = messages.value[i]
      if (m.role === 'user' && !m.id && m.content === content) {
        if (mid > 0) m.id = mid
        return
      }
    }
    messages.value.push({ id: mid || undefined, role: 'user', content, source: msg.source || 'chat', thinking: '' })
    scrollDown({ force: true })
    return
  }
  if (msg.role === 'assistant') {
    const normIncoming = stripSay(content)
    // 若末尾近期已有同文助手气泡（含本页正在流式输出或刚流完尚未补 id 的气泡），原位补齐 id/thinking，绝不重复插入
    for (let i = messages.value.length - 1; i >= Math.max(0, messages.value.length - 6); i--) {
      const m = messages.value[i]
      if (m.role === 'assistant' && !m.tool && stripSay(m.content) === normIncoming) {
        if (mid > 0 && !m.id) m.id = mid
        if (msg.thinking && !m.thinking) m.thinking = msg.thinking
        return
      }
    }
    // 桌宠页自身正在流式接收（无论手动对话还是主动思考）均由 pumpSse 直接渲染，避免与 /stream/pet/events 双重显示
    if (sending.value) return
    popTrailingEmptyAssistants()
    if (Array.isArray(msg.tool_calls) && msg.tool_calls.length) {
      msg.tool_calls.forEach((tc, idx) => {
        const trace = _normalizeToolTrace(tc, `ev_${mid || Date.now()}_${idx}`)
        if (trace) {
          messages.value.push({
            _id: `et_${++_uid}`,
            role: 'assistant',
            content: '',
            thinking: '',
            tool: trace,
          })
        }
      })
    }
    messages.value.push({
      id: mid || undefined,
      role: 'assistant',
      content,
      source: msg.source || 'chat',
      thinking: msg.thinking || '',
    })
    scrollDown()
  }
}

function stopPetEvents() {
  if (petEventsRetry) { clearTimeout(petEventsRetry); petEventsRetry = null }
  if (petEventsAbort) {
    try { petEventsAbort.abort() } catch {}
    petEventsAbort = null
  }
}

function connectPetEvents() {
  if (unmounted || petEventsAbort) return
  const ctl = new AbortController()
  petEventsAbort = ctl
  const apiKey = getApiKey()
  fetch('/api/stream/pet/events', {
    method: 'GET',
    headers: {
      Accept: 'text/event-stream',
      ...(apiKey ? { 'X-API-Key': apiKey } : {}),
    },
    signal: ctl.signal,
  })
    .then(async (res) => {
      if (!res.ok || !res.body) throw new Error('HTTP ' + res.status)
      const reader = res.body.getReader()
      const decoder = new TextDecoder('utf-8')
      let buf = ''
      let curEvent = ''
      while (!unmounted && petEventsAbort === ctl) {
        const { value, done } = await reader.read()
        if (done) break
        buf += decoder.decode(value, { stream: true })
        const lines = buf.split('\n')
        buf = lines.pop() || ''
        for (const raw of lines) {
          const line = raw.trim()
          if (!line) { curEvent = ''; continue }
          if (line.startsWith('event:')) {
            curEvent = line.slice(6).trim()
          } else if (line.startsWith('data:')) {
            try {
              const payload = JSON.parse(line.slice(5).trim())
              if (curEvent === 'message') applyIncomingMessage(payload)
              else if (curEvent === 'sticker') {
                messages.value.push({
                  _id: `st_${++_uid}`,
                  id: payload.message_id || undefined,
                  role: 'assistant',
                  content: payload.text || '',
                  thinking: '',
                  sticker: {
                    ...(payload.sticker || {}),
                    id: payload.sticker_id || payload.sticker?.id || '',
                    label: payload.label || payload.sticker?.label || '',
                    emoji: payload.emoji || payload.sticker?.emoji || '',
                    image_url: payload.image_url || payload.sticker?.image_url || '',
                    caption: payload.caption || '',
                  },
                })
                scrollDown()
              } else if (curEvent === 'voice_message') {
                const audioUrl = safePetMediaUrl(payload.audio_url, '/audio/')
                messages.value.push({
                  _id: `vm_${++_uid}`,
                  id: payload.message_id || undefined,
                  role: 'assistant',
                  content: payload.text || '',
                  thinking: '',
                  audioUrl,
                  voiceText: payload.text || '',
                })
                scrollDown()
                if (audioUrl) playPetAudio(audioUrl)
              } else if (curEvent === 'pet_action' && (payload.mood_emoji || payload.text || payload.mood_label)) {
                showMoodChip(payload.mood_emoji || '', payload.text || payload.mood_label || '')
              }
            } catch {}
          }
        }
      }
    })
    .catch(() => {})
    .finally(() => {
      if (petEventsAbort === ctl) petEventsAbort = null
      if (!unmounted) {
        petEventsRetry = setTimeout(() => { petEventsRetry = null; connectPetEvents() }, 1500)
      }
    })
}
let lastVoiceRejectedSeen = 0
const petPageLoadedAt = Date.now() / 1000

const voiceStateLabel = computed(() => {
  // 未运行时不能显示「空闲」——那会让人以为在听、只是没说话
  if (!voiceStatus.value.running) return t('pet.voiceOff')
  const s = voiceStatus.value.state
  return t(s === 'listening' ? 'pet.voiceListening' : s === 'transcribing' ? 'pet.voiceTranscribing' : 'pet.voiceIdle')
})
const isOwnerOnly = computed(() => Boolean(
  voiceStatus.value?.owner_only
  ?? (voiceStatus.value?.owner_configured && voiceStatus.value?.voiceprint_enabled),
))

async function loadVoiceStatus() {
  try {
    const r = await request('GET', '/stream/pet/voice/status')
    if (r?.data) {
      voiceStatus.value = { ...voiceStatus.value, ...r.data }
      const remoteLastId = Number(r.data.last_history_id || 0)
      if (remoteLastId > lastSeenHistoryId && !sending.value) {
        lastSeenHistoryId = remoteLastId
        loadHistory()
      }
      const disp = r.data.last_voice_dispatch
      if (disp && disp.time && disp.time > lastVoiceDispatchSeen) {
        const fresh = lastVoiceDispatchSeen > 0 || disp.time > petPageLoadedAt
        lastVoiceDispatchSeen = disp.time
        if (fresh && disp.status === 'replied' && !sending.value) {
          loadHistory()
        }
      }
      if (r.data.last_rejected_time && r.data.last_rejected_time > lastVoiceRejectedSeen && r.data.last_rejected_reason) {
        const fresh = lastVoiceRejectedSeen > 0 || r.data.last_rejected_time > petPageLoadedAt
        lastVoiceRejectedSeen = r.data.last_rejected_time
        if (fresh) {
          const reason = r.data.last_rejected_reason
          const sim = Number(r.data.last_similarity || 0)
          if (reason === 'embedding_dim_mismatch' || reason === 'backend_mismatch') {
            toast.show('声纹模型已升级，请在设置中重新录入主人声纹', 'warning')
          } else if (reason === 'extract_failed') {
            toast.show('本次语音过短或不够清晰，未能提取声纹', 'warning')
          } else {
            const simHint = sim > 0 ? `（相似度 ${sim.toFixed(2)}）` : ''
            toast.show(`实时语音未发送：声纹未匹配主人${simHint}`, 'warning')
          }
        }
      }
    }
  } catch { /* 静默 */ }
}

// ── 记忆 ──
const memories = ref([])
const memKind = ref(['fact', 'preference', 'event'].includes(_savedUi.memKind) ? _savedUi.memKind : 'fact')
const memText = ref(typeof _savedUi.memText === 'string' ? _savedUi.memText : '')
watch(memKind, (val) => { _patchPetUiState({ memKind: val }) })
watch(memText, (val) => { _patchPetUiState({ memText: val }) })
const memLoading = ref(false)

const MEM_KINDS = [
  { value: 'fact', labelKey: 'pet.memKindFact' },
  { value: 'preference', labelKey: 'pet.memKindPref' },
  { value: 'event', labelKey: 'pet.memKindEvent' },
]

async function loadMemory() {
  memLoading.value = true
  try {
    const r = await endpoints.petMemory(100)
    memories.value = (r?.data?.items || []).map((m) => ({
      ...m,
      time: m.created_at ? new Date(m.created_at * 1000).toLocaleString() : '',
    }))
  } catch { /* 静默 */ } finally { memLoading.value = false }
}

async function addMemory() {
  const text = memText.value.trim()
  if (!text) return
  try {
    const r = await endpoints.addPetMemory(memKind.value, text)
    if (r?.success) {
      memText.value = ''
      await loadMemory()
      toast.show(t('pet.memAdded'), 'success')
    }
  } catch { toast.show(t('pet.saveFailed'), 'error') }
}

async function delMemory(mid) {
  if (!(await confirm(t('common.confirmTitle') + ' — ' + t('common.delete') + '?'))) return
  try {
    const r = await endpoints.deletePetMemory(mid)
    if (r?.success) {
      await loadMemory()
      toast.show(t('common.success'), 'success')
    } else {
      toast.show(t('pet.saveFailed'), 'error')
    }
  } catch { toast.show(t('pet.saveFailed'), 'error') }
}

// 跨路由切换保留桌宠单实例常驻思考：
// - 切走其他页面时，正在跑的自动思考流与续聊 autoTimer 继续运行（仅清本页轮询定时器与录音轨）；
// - 重新回到 /pet 时，新实例清掉旧实例的挂起定时器与轮询并平滑接管单实例节律，绝不叠加并发流。
const _PET_SINGLETON_KEY = '__cortexPetSingleton'

let unmounted = false
let chatEpoch = 0

onMounted(async () => {
  unmounted = false
  const prev = globalThis[_PET_SINGLETON_KEY]
  if (prev && typeof prev.handover === 'function') {
    prev.handover()
  }
  const clearPolls = () => {
    if (windowPollTimer) { clearInterval(windowPollTimer); windowPollTimer = null }
    if (voicePollTimer) { clearInterval(voicePollTimer); voicePollTimer = null }
    stopPetEvents()
  }
  globalThis[_PET_SINGLETON_KEY] = {
    handover: () => {
      // 新实例接棒：停掉旧实例的轮询、待触发续聊定时器与在途流，防止新旧实例并发双跑
      stopAuto = true
      clearPolls()
      if (autoTimer) { clearTimeout(autoTimer); autoTimer = null }
      if (autoStartTimer) { clearTimeout(autoStartTimer); autoStartTimer = null }
      if (abortCtl.value) { try { abortCtl.value.abort() } catch {} }
    },
  }
  await loadConfig()
  if (unmounted) return
  loadAllTools()
  await loadPersonas()
  if (unmounted) return
  await loadHistory()
  if (unmounted) return
  await loadMasterEnabled()
  if (unmounted) return
  loadMemory()
  loadWindowStatus()
  loadVoiceStatus()
  // 窗口进程状态轮询（10s）：崩溃/重启后页眉徽标同步
  clearPolls()
  windowPollTimer = setInterval(loadWindowStatus, 10000)
  // 实时监听状态轮询（2s）：是否在听 / 自动发送同步 / 声纹拦截提示
  voicePollTimer = setInterval(loadVoiceStatus, 2000)
  // 实时消息/回复 SSE 推送（悬浮框输入毫秒级直达桌宠页，不阻塞在 sending.value 上）
  connectPetEvents()
  // 总开关开启 → 启动/接管单实例自动思考循环
  if (masterEnabled.value) startAutoLoop()
})

onUnmounted(() => {
  unmounted = true
  // 永久思考常驻设计：切到其他页面时不中止正在进行的自动思考流与续聊 autoTimer，
  // 仅清理未启动的 autoStartTimer、本页重复轮询定时器、录音轨与全双工麦克风连接。
  if (autoStartTimer) { clearTimeout(autoStartTimer); autoStartTimer = null }
  if (voiceFinalTimer) { clearTimeout(voiceFinalTimer); voiceFinalTimer = null }
  if (moodChipTimer) { clearTimeout(moodChipTimer); moodChipTimer = null }
  if (petMediaRecorder && petMediaRecorder.state !== 'inactive') {
    try {
      petMediaRecorder.onstop = null
      petMediaRecorder.stop()
      petMediaRecorder.stream?.getTracks().forEach((tr) => tr.stop())
    } catch {}
  }
  if (petActiveStream) {
    try { petActiveStream.getTracks().forEach((tr) => tr.stop()) } catch {}
    petActiveStream = null
  }
  stopFullDuplexVoice()
  if (windowPollTimer) { clearInterval(windowPollTimer); windowPollTimer = null }
  if (voicePollTimer) { clearInterval(voicePollTimer); voicePollTimer = null }
  stopPetEvents()
})
</script>

<template>
  <div class="pet-page">
    <div class="pet-header">
      <div class="pet-header-left">
        <span class="pet-title"><Icon name="bot" :size="16" /> {{ $t('nav.pet') }}</span>
        <span class="pet-badge">{{ cfg.loop_type }}</span>
        <select
          v-if="personas.length"
          v-model="headerPersonaId"
          class="input pet-persona-select"
          :title="$t('pet.personaSwitch')"
          @change="switchPersona"
        >
          <option v-for="p in personas" :key="p.id" :value="p.id">{{ p.name }}</option>
        </select>
      </div>
      <div class="pet-header-right">
        <span v-if="activeMoodChip" class="badge badge-blue pet-mood-chip" data-test="pet-mood-chip">{{ activeMoodChip.emoji }} {{ activeMoodChip.label }}</span>
        <span v-if="petWindow.running" class="badge badge-green" :title="'pid ' + petWindow.pid">{{ $t('pet.windowRunning') }} · {{ petWindow.pid }}</span>
        <span v-else class="badge badge-gray">{{ $t('pet.windowStopped') }}</span>
        <button
          v-if="tab === 'chat' && messages.length"
          class="chat-btn-icon"
          :title="$t('pet.clearHistory')"
          @click="confirmClearHistory"
        ><Icon name="trash" :size="14" /></button>
        <div class="seg">
          <button :class="{ on: tab === 'chat' }" @click="tab = 'chat'">{{ $t('pet.tabChat') }}</button>
          <button :class="{ on: tab === 'settings' }" @click="tab = 'settings'">{{ $t('pet.tabSettings') }}</button>
          <button :class="{ on: tab === 'memory' }" @click="tab = 'memory'">{{ $t('pet.tabMemory') }}</button>
        </div>
      </div>
    </div>

    <!-- 对话 -->
    <div v-if="tab === 'chat'" class="pet-chat">
      <div ref="messagesWrap" class="pet-messages" @scroll="onMessagesScroll">
        <div v-if="messages.length === 0" class="pet-empty">{{ $t('pet.chatEmpty') }}</div>
        <div v-for="(m, i) in messages" :key="i" class="pet-msg" :class="m.role">
          <div class="pet-msg-role">
            {{ m.role === 'user' ? $t('pet.you') : $t('pet.pet') }}
            <button v-if="m.id && !sending" class="pet-msg-del" @click="delMessage(m)" :title="$t('common.delete')"><Icon name="trash" :size="11" /></button>
          </div>
          <div class="pet-msg-body">
            <div v-if="m.thinking" class="pet-thinking">
              <div class="pet-thinking-label">
                <span class="pet-thinking-dot"></span>
                {{ $t('pet.thinkingLabel') }}
              </div>
              <div class="pet-thinking-text">{{ m.thinking }}</div>
            </div>
            <div v-if="m.sticker" class="pet-sticker-box">
              <img
                v-if="safePetMediaUrl(m.sticker.image_url, '/stickers/') && !m.sticker._imgFailed"
                :src="safePetMediaUrl(m.sticker.image_url, '/stickers/')"
                :alt="m.sticker.label || 'sticker'"
                class="pet-sticker-img"
                @error="m.sticker._imgFailed = true"
              />
              <span v-else class="pet-sticker-emoji">{{ m.sticker.emoji || '😄' }}</span>
              <span v-if="m.sticker.caption || m.sticker.label" class="pet-sticker-caption">{{ m.sticker.caption || m.sticker.label }}</span>
            </div>
            <div v-else-if="m.audioUrl" class="pet-voice-box">
              <div class="voice-meta-row"><Icon name="mic" :size="12" /><span>{{ $t('pet.voiceLabel') }}</span></div>
              <audio v-if="safePetMediaUrl(m.audioUrl, '/audio/')" controls preload="none" :src="safePetMediaUrl(m.audioUrl, '/audio/')" class="pet-voice-audio"></audio>
              <div v-if="m.voiceText || m.content" class="pet-voice-text">{{ m.voiceText || m.content }}</div>
            </div>
            <div v-else-if="m.content" class="pet-msg-text">{{ stripSay(m.content) }}</div>
            <div v-else-if="sending && !sleeping && i === messages.length - 1 && !m.thinking && !m.tool && m.role === 'assistant'" class="pet-waiting">
              <span class="pet-waiting-dots"><i></i><i></i><i></i></span>
              {{ $t('pet.thinking') }}
            </div>
            <ToolCard v-if="m.tool" :trace="m.tool" />
          </div>
        </div>
        <div v-if="showPostToolWaiting" class="pet-msg assistant">
          <div class="pet-msg-role">{{ $t('pet.pet') }}</div>
          <div class="pet-msg-body">
            <div class="pet-waiting">
              <span class="pet-waiting-dots"><i></i><i></i><i></i></span>
              {{ $t('pet.thinking') }}
            </div>
          </div>
        </div>
      </div>
      <div class="pet-input-row">
        <input
          v-model="input"
          class="input pet-input"
          :disabled="!masterEnabled"
          :placeholder="masterEnabled ? $t('pet.inputPlaceholder') : $t('pet.masterDisabledHint')"
          @keydown.enter="onInputEnter"
        />
        <button class="btn btn-icon" :class="{ 'btn-recording': recording }" :disabled="!masterEnabled" @click="toggleRecording" :title="recording ? $t('pet.stopRecording') : $t('pet.startRecording')"><Icon name="mic" :size="14" /></button>
        <button class="btn btn-icon" :class="{ 'btn-recording': voiceFullDuplex }" :disabled="!masterEnabled" data-test="full-duplex-voice" @click="toggleFullDuplexVoice" :title="voiceFullDuplex ? $t('pet.stopFullDuplex') : $t('pet.startFullDuplex')"><Icon name="activity" :size="14" /></button>
        <button class="btn btn-primary" :disabled="!masterEnabled" @click="send"><Icon name="send" :size="14" /> {{ $t('pet.send') }}</button>
        <button v-if="sending" class="btn" @click="stopSend"><Icon name="x" :size="14" /> {{ $t('pet.stop') }}</button>
      </div>
    </div>

    <!-- 设置 -->
    <div v-else-if="tab === 'settings'" class="pet-settings">
      <div class="settings-group">
        <div class="settings-group-title">{{ $t('pet.masterTitle') }}</div>
        <div class="setting-row">
          <div class="lbl">
            <div class="t">{{ $t('pet.masterEnabled') }}</div>
            <div class="d">{{ masterEnabled ? $t('pet.masterEnabledDesc') : $t('pet.masterDisabledDesc') }}</div>
          </div>
          <div class="setting-ctl">
            <label class="toggle-switch">
              <input
                type="checkbox"
                data-test="pet-master-toggle"
                :checked="masterEnabled"
                :disabled="savingMaster"
                @change="onMasterToggle"
              />
              <span class="toggle-slider"></span>
            </label>
          </div>
        </div>
      </div>

      <div class="settings-divider"></div>
      <div class="settings-group persona-manager">
        <div class="settings-group-title">{{ $t('pet.personaManage') }}</div>
        <div class="persona-grid">
          <!-- 左：人设列表（点击只编辑，不改会话） -->
          <div class="persona-list">
            <button
              v-for="p in personas"
              :key="p.id"
              class="persona-item"
              :class="{ on: !personaCreating && p.id === editingPersonaId, using: p.id === activePersonaId }"
              data-test="persona-item"
              @click="editPersona(p)"
            >
              <span class="persona-item-name">{{ p.name }}</span>
              <span v-if="p.id === activePersonaId" class="persona-item-tag">{{ $t('pet.personaInUse') }}</span>
            </button>
            <button class="persona-add" data-test="persona-add" @click="startCreatePersona">
              <Icon name="plus" :size="13" /> {{ $t('pet.personaNew') }}
            </button>
          </div>

          <!-- 右：编辑器（新建与编辑分开，不互相污染） -->
          <div class="persona-editor">
            <div class="persona-editor-head">
              <span class="persona-editor-title">
                {{ personaCreating ? $t('pet.personaNewTitle') : $t('pet.personaEditTitle') }}
              </span>
              <span v-if="personaDirty" class="persona-dirty" data-test="persona-dirty">{{ $t('pet.personaDirty') }}</span>
            </div>
            <label class="persona-field">
              <span class="persona-field-lbl">{{ $t('pet.personaNameLabel') }}</span>
              <input
                v-model="personaNameDraft"
                class="input"
                data-test="persona-name-input"
                maxlength="40"
                :placeholder="$t('pet.personaNamePlaceholder')"
              />
            </label>
            <label class="persona-field">
              <span class="persona-field-lbl">{{ $t('pet.personaPromptLabel') }}</span>
              <textarea
                v-model="personaPromptDraft"
                class="input pet-persona-input"
                data-test="persona-prompt-input"
                rows="8"
                :placeholder="$t('pet.personaPromptPlaceholder')"
              ></textarea>
            </label>
            <div class="persona-actions">
              <button class="btn btn-primary" data-test="persona-save" :disabled="personaSaving" @click="savePersona">
                {{ personaCreating ? $t('pet.personaCreate') : $t('pet.personaSaveChanges') }}
              </button>
              <button class="btn" data-test="persona-cancel" :disabled="personaSaving" @click="cancelPersonaEdit">{{ $t('pet.personaCancel') }}</button>
              <button
                v-if="!personaCreating && editingPersonaId && editingPersonaId !== activePersonaId"
                class="btn"
                data-test="persona-activate"
                :disabled="personaSaving"
                @click="activateEditingPersona"
              >{{ $t('pet.personaActivate') }}</button>
              <button
                v-if="!personaCreating && editingPersonaId && personas.length > 1"
                class="btn btn-danger"
                data-test="persona-delete"
                :disabled="personaSaving"
                @click="deletePersona(personas.find((p) => p.id === editingPersonaId))"
              >{{ $t('pet.personaDelete') }}</button>
            </div>
            <div class="persona-hint">{{ $t('pet.personaDesc') }}</div>
          </div>
        </div>
      </div>

      <div class="settings-divider"></div>
      <div class="settings-group">
        <div class="settings-group-title">{{ $t('pet.apiTitle') }}</div>
        <div class="setting-row">
          <div class="lbl"><div class="t">{{ $t('pet.apiUrl') }}</div><div class="d">{{ $t('pet.apiUrlDesc') }}</div></div>
          <div class="setting-ctl"><input class="input w-240" v-model="cfg.api_url" :disabled="cfg.api_key_set" :title="cfg.api_key_set ? '已绑定桌宠密钥，请点下方「管理桌宠密钥」在向导中修改地址' : ''" placeholder="https://api.openai.com/v1" /></div>
        </div>
        <div class="setting-row">
          <div class="lbl"><div class="t">{{ $t('pet.apiKey') }}</div><div class="d">{{ cfg.api_key_set ? $t('pet.apiKeySet') : $t('pet.apiKeyDesc') }}</div></div>
          <div class="setting-ctl"><button type="button" class="btn" @click="sensitiveSetup.openWizard('credentials')">管理桌宠密钥</button></div>
        </div>
        <div class="setting-row">
          <div class="lbl"><div class="t">{{ $t('pet.apiModel') }}</div><div class="d">{{ $t('pet.apiModelDesc') }}</div></div>
          <div class="setting-ctl"><input class="input w-240" v-model="cfg.api_model" placeholder="gpt-4o-mini" /></div>
        </div>
        <div class="setting-row">
          <div class="lbl"><div class="t">{{ $t('pet.apiFormat') }}</div><div class="d">{{ $t('pet.apiFormatDesc') }}</div></div>
          <div class="setting-ctl"><input class="input w-160" v-model="cfg.api_format" placeholder="openai / dashscope / anthropic" /></div>
        </div>
        <div class="setting-row">
          <div class="lbl"><div class="t">{{ $t('pet.apiProvider') }}</div><div class="d">{{ $t('pet.apiProviderDesc') }}</div></div>
          <div class="setting-ctl"><input class="input w-160" v-model="cfg.api_provider" placeholder="openai / dashscope / anthropic" /></div>
        </div>
      </div>

      <div class="settings-divider"></div>
      <div class="settings-group">
        <div class="settings-group-title">{{ $t('pet.loopTitle') }}</div>
        <div class="setting-row">
          <div class="lbl"><div class="t">{{ $t('pet.loopType') }}</div><div class="d">{{ $t('pet.loopTypeDesc') }}</div></div>
          <div class="setting-ctl">
            <select v-model="cfg.loop_type" class="input">
              <option v-for="l in LOOP_TYPES" :key="l.value" :value="l.value">{{ $t(l.labelKey) }}</option>
            </select>
          </div>
        </div>
        <div class="setting-row">
          <div class="lbl"><div class="t">{{ $t('pet.memoryEnabled') }}</div><div class="d">{{ $t('pet.memoryEnabledDesc') }}</div></div>
          <div class="setting-ctl"><label class="toggle-switch"><input type="checkbox" v-model="cfg.memory_enabled" /><span class="toggle-slider"></span></label></div>
        </div>
        <div class="setting-row">
          <div class="lbl"><div class="t">{{ $t('pet.loopInterval') }}</div><div class="d">{{ $t('pet.loopIntervalDesc') }}</div></div>
          <div class="setting-ctl"><input class="input w-100" type="number" min="0" step="0.5" v-model.number="cfg.min_think_interval" /></div>
        </div>
        <div class="setting-row">
          <div class="lbl"><div class="t">{{ $t('pet.loopToolsEnabled') }}</div><div class="d">{{ $t('pet.loopToolsEnabledDesc') }}</div></div>
          <div class="setting-ctl"><label class="toggle-switch"><input type="checkbox" v-model="cfg.tools_enabled" /><span class="toggle-slider"></span></label></div>
        </div>
        <div class="setting-row" data-test="pet-self-exploration">
          <div class="lbl"><div class="t">{{ $t('pet.selfExploration') }}</div><div class="d">{{ $t('pet.selfExplorationDesc') }}</div></div>
          <div class="setting-ctl"><label class="toggle-switch"><input type="checkbox" v-model="cfg.self_exploration_enabled" /><span class="toggle-slider"></span></label></div>
        </div>
        <div class="setting-row pet-tools-whitelist" data-test="pet-tools-whitelist">
          <div class="lbl">
            <div class="t">{{ $t('pet.toolsWhitelist') }}</div>
            <div class="d">{{ $t('pet.toolsWhitelistDesc') }}</div>
          </div>
          <div class="setting-ctl pet-tools-picker">
            <input class="input" type="search" v-model="toolSearch" :placeholder="$t('pet.toolsSearchPlaceholder')" />
            <div class="pet-tools-grid">
              <label v-for="tool in filteredToolChoices" :key="tool.name" class="pet-tool-choice" :title="tool.description || tool.name">
                <input type="checkbox" :disabled="!cfg.tools_enabled" :checked="isToolAllowed(tool.name)" @change="toggleTool(tool.name, $event.target.checked)" />
                <span>{{ tool.name }}</span>
              </label>
              <div v-if="!filteredToolChoices.length" class="pet-tools-empty">{{ $t('pet.toolsSearchEmpty') }}</div>
            </div>
            <div class="pet-tools-count">{{ $t('pet.toolsSelected') }} {{ (cfg.tools_whitelist || []).length }}</div>
          </div>
        </div>
        <div class="setting-row">
          <div class="lbl"><div class="t">{{ $t('pet.loopHistory') }}</div><div class="d">{{ $t('pet.loopHistoryDesc') }}</div></div>
          <div class="setting-ctl"><input class="input w-100" type="number" min="1" max="16" v-model.number="cfg.max_history" /></div>
        </div>
        <div class="setting-row">
          <div class="lbl"><div class="t">{{ $t('pet.loopMaxOutput') }}</div><div class="d">{{ $t('pet.loopMaxOutputDesc') }}</div></div>
          <div class="setting-ctl"><input class="input w-100" type="number" min="64" max="4096" step="64" v-model.number="cfg.max_output_tokens" /></div>
        </div>
        <div class="setting-row">
          <div class="lbl"><div class="t">{{ $t('pet.loopRounds') }}</div><div class="d">{{ $t('pet.loopRoundsDesc') }}</div></div>
          <div class="setting-ctl"><input class="input w-100" type="number" min="0" max="50" v-model.number="cfg.max_loop_rounds" /></div>
        </div>
        <div class="setting-row">
          <div class="lbl"><div class="t">{{ $t('pet.idleBackoffMax') }}</div><div class="d">{{ $t('pet.idleBackoffMaxDesc') }}</div></div>
          <div class="setting-ctl"><input class="input w-100" type="number" min="1" max="64" step="1" v-model.number="cfg.idle_backoff_max" /></div>
        </div>
        <div class="setting-row">
          <div class="lbl"><div class="t">{{ $t('pet.voiceEnabled') }}</div><div class="d">{{ $t('pet.voiceEnabledDesc') }}</div></div>
          <div class="setting-ctl"><label class="toggle-switch"><input type="checkbox" v-model="cfg.voice_enabled" /><span class="toggle-slider"></span></label></div>
        </div>
        <div class="setting-row">
          <div class="lbl">
            <div class="t">{{ $t('pet.realtimeVoice') }}</div>
            <div class="d">
              {{ $t('pet.realtimeVoiceDesc') }}
              <span v-if="!isOwnerOnly" style="color: var(--warning); margin-left: 6px;" data-test="open-mic-hint">
                （未启用主人声纹，将录入所有人声音）
              </span>
            </div>
          </div>
          <div class="setting-ctl" style="display:flex;align-items:center;gap:8px;">
            <button
              v-if="!isOwnerOnly"
              type="button"
              class="btn btn-sm"
              data-test="open-owner-setup-btn"
              @click="openOwnerVoiceWizard"
            >
              录入主人声音
            </button>
            <label class="toggle-switch" @click="onRealtimeToggleClick">
              <input
                type="checkbox"
                v-model="cfg.realtime_voice"
                data-test="realtime-voice-toggle"
              />
              <span class="toggle-slider"></span>
            </label>
          </div>
        </div>
        <div class="setting-row">
          <div class="lbl"><div class="t">{{ $t('pet.autoSpeak') }}</div><div class="d">{{ $t('pet.autoSpeakDesc') }}</div></div>
          <div class="setting-ctl"><label class="toggle-switch"><input type="checkbox" v-model="cfg.auto_speak" :disabled="!cfg.voice_enabled" data-test="auto-speak-toggle" /><span class="toggle-slider"></span></label></div>
        </div>
        <div class="setting-row">
          <div class="lbl"><div class="t">{{ $t('pet.proactiveSpeak') }}</div><div class="d">{{ $t('pet.proactiveSpeakDesc') }}</div></div>
          <div class="setting-ctl"><label class="toggle-switch"><input type="checkbox" v-model="cfg.proactive_speak" :disabled="!cfg.voice_enabled" data-test="proactive-speak-toggle" /><span class="toggle-slider"></span></label></div>
        </div>
        <div class="setting-row voice-status">
          <div class="lbl">
            <div class="t">{{ $t('pet.voiceStatusTitle') }}</div>
            <div class="d voice-status-line">
              <span class="voice-chip" :class="voiceStatus.running ? 'on' : 'off'" data-test="voice-state">{{ voiceStateLabel }}</span>
              <span class="voice-chip" data-test="voice-effective-mode">
                {{ voiceStatus.effective_mode === 'always_on' ? (isOwnerOnly ? '常开（仅主人）' : '常开（所有人）') : '手动录音' }}
              </span>
              <span v-if="voiceStatus.tts_backend">{{ $t('pet.voiceTts') }} {{ voiceStatus.tts_backend }}</span>
              <span v-if="voiceStatus.asr_backend" :style="voiceStatus.asr_backend === 'none' ? 'color: var(--danger)' : ''">
                ASR {{ voiceStatus.asr_backend === 'none' ? '未就绪（需安装 openai-whisper 或配置云端 STT）' : voiceStatus.asr_backend }}
              </span>
              <span v-if="voiceStatus.pending">{{ $t('pet.voicePending', { n: voiceStatus.pending }) }}</span>
              <span>{{ $t('pet.voiceCooldownHint', { sec: voiceStatus.cooldown || cfg.min_think_interval || 0 }) }}</span>
            </div>
            <div v-if="voiceStatus.last_error" class="voice-err">{{ $t('pet.voiceMicError', { err: voiceStatus.last_error }) }}</div>
            <div class="voice-say-hint">{{ $t('pet.sayHint') }}</div>
            <div v-if="voiceFullDuplex" class="voice-say-hint" data-test="full-duplex-transcript">
              {{ $t('pet.fullDuplexHint') }} [{{ voiceWsState }}] {{ voicePartial || voiceFinal }}
            </div>
          </div>
        </div>
      </div>

      <div class="pet-settings-actions">
        <button class="btn btn-primary" :disabled="savingCfg" @click="saveConfig">{{ savingCfg ? $t('pet.saving') : $t('pet.save') }}</button>
        <button class="btn" @click="confirmClearHistory">{{ $t('pet.clearHistory') }}</button>
      </div>
    </div>

    <!-- 记忆 -->
    <div v-else class="pet-memory">
      <div class="pet-memory-add">
        <select v-model="memKind" class="input" style="width:130px">
          <option v-for="k in MEM_KINDS" :key="k.value" :value="k.value">{{ $t(k.labelKey) }}</option>
        </select>
        <input v-model="memText" class="input" style="flex:1" :placeholder="$t('pet.memPlaceholder')" @keydown.enter="addMemory" />
        <button class="btn btn-primary" @click="addMemory"><Icon name="plus" :size="14" /> {{ $t('pet.memAdd') }}</button>
      </div>
      <div v-if="memLoading" class="pet-empty">{{ $t('common.loading') }}</div>
      <div v-else-if="memories.length === 0" class="pet-empty">{{ $t('pet.memEmpty') }}</div>
      <div v-for="m in memories" :key="m.id" class="pet-mem-row">
        <span class="badge">{{ m.kind }}</span>
        <span class="pet-mem-text">{{ m.text }}</span>
        <span class="pet-mem-time">{{ m.time }}</span>
        <button class="pet-mem-del" @click="delMemory(m.id)" :title="$t('common.delete')"><Icon name="trash" :size="13" /></button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.pet-page {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
}
.pet-header {
  flex-wrap: wrap; gap: 8px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 10px 16px;
  border-bottom: 1px solid var(--border-light);
}
.pet-header-left { display: flex; align-items: center; gap: 8px; }
.pet-header-right { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.pet-title { font-weight: 600; display: flex; align-items: center; gap: 6px; }
.pet-persona-select { width: 112px; padding: 3px 8px; font-size: 12px; }
.pet-msg-text { white-space: pre-wrap; }
/* ── 人设管理：左列表 + 右编辑器 ── */
.persona-grid { display: grid; grid-template-columns: 200px 1fr; gap: 14px; align-items: start; }
.persona-list { display: flex; flex-direction: column; gap: 6px; }
.persona-item {
  display: flex; align-items: center; gap: 6px; width: 100%; text-align: left;
  padding: 8px 10px; border: 1px solid var(--border-light); border-radius: 8px;
  background: var(--bg-secondary); color: var(--text); cursor: pointer; font-size: 13px;
}
.persona-item:hover { border-color: var(--border); }
.persona-item.on { border-color: var(--primary); background: var(--bg); }
.persona-item-name { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.persona-item-tag {
  font-size: 10px; padding: 1px 6px; border-radius: 6px;
  background: var(--info-bg); color: var(--info); flex-shrink: 0;
}
.persona-add {
  display: flex; align-items: center; justify-content: center; gap: 4px;
  padding: 7px 10px; border: 1px dashed var(--border); border-radius: 8px;
  background: none; color: var(--text-muted); cursor: pointer; font-size: 12px;
}
.persona-add:hover { color: var(--primary); border-color: var(--primary); }
.persona-editor { display: flex; flex-direction: column; gap: 10px; min-width: 0; }
.persona-editor-head { display: flex; align-items: center; gap: 8px; }
.persona-editor-title { font-size: 13px; font-weight: 600; }
.persona-dirty { font-size: 11px; color: var(--warning, #d97706); }
.persona-field { display: flex; flex-direction: column; gap: 4px; }
.persona-field-lbl { font-size: 12px; color: var(--text-muted); }
.persona-actions { display: flex; flex-wrap: wrap; gap: 8px; }
.persona-hint { font-size: 11px; color: var(--text-muted); }
/* ── 实时监听状态 ── */
.voice-status-line { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }
.voice-chip { font-size: 11px; padding: 1px 8px; border-radius: 999px; }
.voice-chip.on { background: var(--success-bg, #dcfce7); color: var(--success, #15803d); }
.voice-chip.off { background: var(--border-light); color: var(--text-muted); }
.voice-err { font-size: 11px; color: var(--danger, #dc2626); margin-top: 4px; }
.voice-say-hint { font-size: 11px; color: var(--text-muted); margin-top: 4px; }
.pet-badge {
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 6px;
  background: var(--info-bg);
  color: var(--info);
}
.pet-chat { flex: 1; display: flex; flex-direction: column; min-height: 0; }
.pet-messages {
  flex: 1;
  overflow-y: auto;
  padding: 16px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.pet-empty { color: var(--text-muted); text-align: center; padding: 40px 0; }
.pet-msg { max-width: 78%; display: flex; flex-direction: column; gap: 2px; }
.pet-msg.user { align-self: flex-end; align-items: flex-end; }
.pet-msg.assistant { align-self: flex-start; align-items: flex-start; }
.pet-msg-role { font-size: 11px; color: var(--text-muted); display: flex; align-items: center; gap: 6px; }
.pet-msg-del {
  border: none; background: none; cursor: pointer;
  padding: 0 2px; color: var(--text-muted); opacity: .5;
  display: inline-flex; align-items: center;
}
.pet-msg-del:hover { opacity: 1; color: var(--danger); }
.pet-msg-body {
  padding: 10px 14px;
  border-radius: var(--radius-lg);
  background: var(--bg-secondary);
  border: 1px solid var(--border-light);
  white-space: pre-wrap;
  word-break: break-word;
  line-height: 1.55;
  font-size: var(--text-base);
}
.pet-msg.assistant .pet-msg-body { border-bottom-left-radius: 6px; }
.pet-msg.user .pet-msg-body { background: var(--bg-tertiary); border-color: var(--border-light); border-bottom-right-radius: 6px; }
.pet-mood-chip { animation: fadeIn var(--duration-slow) var(--ease-out); }
.pet-thinking {
  margin-bottom: 8px;
  padding: 8px 12px;
  border-radius: 8px;
  background: var(--bg-tertiary);
  border-left: 2px solid var(--purple);
  font-size: 12px;
  color: var(--text-secondary);
  white-space: pre-wrap;
  word-break: break-word;
}
.pet-thinking-label {
  font-weight: 600;
  margin-bottom: 4px;
  opacity: .85;
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 11px;
  text-transform: uppercase;
  letter-spacing: .5px;
}
.pet-thinking-dot {
  width: 6px; height: 6px;
  border-radius: 50%;
  background: var(--purple);
  animation: pet-thinking-pulse 1.2s ease-in-out infinite;
}
@keyframes pet-thinking-pulse {
  0%, 100% { opacity: .4; transform: scale(.8); }
  50% { opacity: 1; transform: scale(1.2); }
}
.pet-thinking-text { max-height: 180px; overflow-y: auto; line-height: 1.5; }
.pet-waiting {
  color: var(--text-secondary);
  font-size: 13px;
  display: flex;
  align-items: center;
  gap: 6px;
}
.pet-waiting-dots { display: inline-flex; gap: 3px; }
.pet-waiting-dots i {
  width: 5px; height: 5px;
  border-radius: 50%;
  background: var(--text-secondary);
  animation: pet-waiting-bounce 1.4s ease-in-out infinite;
}
.pet-waiting-dots i:nth-child(2) { animation-delay: .2s; }
.pet-waiting-dots i:nth-child(3) { animation-delay: .4s; }
@keyframes pet-waiting-bounce {
  0%, 60%, 100% { transform: translateY(0); opacity: .4; }
  30% { transform: translateY(-4px); opacity: 1; }
}
.pet-input-row { display: flex; min-width: 0; gap: 8px; padding: 12px 16px; border-top: 1px solid var(--border-light); }
.pet-input { flex: 1 1 0; width: 0; min-width: 0; }
.btn-recording { background: var(--danger-bg); color: var(--danger); animation: pulse-recording 1.5s ease-in-out infinite; }
@keyframes pulse-recording { 0%, 100% { opacity: 1; } 50% { opacity: 0.5; } }
.pet-settings { flex: 1; overflow-y: auto; padding: 16px; }
.pet-settings .settings-group { margin-bottom: 8px; }
.pet-persona-input { width: 100%; resize: vertical; font-family: inherit; }
.pet-settings-actions { display: flex; gap: 8px; margin-top: 16px; }
.pet-tools-picker { min-width: 0; max-width: 520px; }
.pet-tools-picker > .input { width: 100%; margin-bottom: 6px; }
.pet-tools-grid {
  max-height: 200px; overflow-y: auto; display: flex; flex-wrap: wrap; gap: 4px 8px;
  border: 1px solid var(--border, #444); border-radius: 6px; padding: 8px;
}
.pet-tool-choice { display: inline-flex; align-items: center; gap: 4px; font-size: 12px; cursor: pointer; white-space: nowrap; }
.pet-tool-choice input { margin: 0; }
.pet-tools-empty, .pet-tools-count { font-size: 12px; color: var(--text-muted, #888); margin-top: 6px; }
.pet-memory { flex: 1; overflow-y: auto; padding: 16px; }
.pet-memory-add { display: flex; min-width: 0; gap: 8px; margin-bottom: 14px; }
.pet-memory-add .input { min-width: 0; }
.pet-mem-row {
  display: flex;
  align-items: center;
  min-width: 0;
  gap: 10px;
  padding: 8px 10px;
  border-radius: 8px;
  background: var(--bg-secondary);
  border: 1px solid var(--border-light);
  margin-bottom: 6px;
}
.pet-mem-text { flex: 1; min-width: 0; word-break: break-word; }
.pet-mem-time { flex-shrink: 0; font-size: 11px; color: var(--text-muted); white-space: nowrap; }
.pet-mem-del { border: none; background: none; cursor: pointer; color: var(--text-muted); }
.pet-mem-del:hover { color: var(--danger); }
.pet-sticker-box { display: inline-flex; flex-direction: column; align-items: center; gap: 4px; padding: 4px 6px; }
.pet-sticker-img { width: 112px; height: 112px; object-fit: contain; border-radius: 10px; }
.pet-sticker-emoji { font-size: 46px; line-height: 1.1; }
.pet-sticker-caption { font-size: 12px; color: var(--text-secondary); }
.pet-voice-box { display: flex; flex-direction: column; gap: 6px; min-width: 210px; }
.pet-voice-audio { max-width: 260px; height: 34px; }
.pet-voice-text { font-size: 13px; color: var(--text-secondary); }
</style>
