<script setup>
defineOptions({ name: 'Chat' })
import { ref, computed, onMounted, onActivated, onDeactivated, onUnmounted, nextTick } from 'vue'
import { useRoute } from 'vue-router'
import { useChatStore } from '@/stores/chat.js'
import { useSessionStore } from '@/stores/session.js'
import { useToastStore } from '@/stores/toast.js'
import { useWsStore } from '@/ws/store.js'
import { useConfigStore } from '@/stores/config.js'
import { useSensitiveSetupStore } from '@/stores/sensitiveSetup.js'
import { endpoints, request, formatApiError } from '@/api.js'
import { useConfirm, usePrompt } from '@/composables/useDialog.js'
import ChatMessage from '@/components/ChatMessage.vue'
import ChatInput from '@/components/ChatInput.vue'
import DeepThinking from '@/components/DeepThinking.vue'
import SessionList from '@/components/SessionList.vue'
import ModelSelector from '@/components/ModelSelector.vue'
import ThinkingIndicator from '@/components/ThinkingIndicator.vue'
import ThinkingStatusPanel from '@/components/ThinkingStatusPanel.vue'
import RiskBlackboardPanel from '@/components/RiskBlackboardPanel.vue'
import RiskPrivateViewModal from '@/components/RiskPrivateViewModal.vue'
import ContextPanel from '@/components/ContextPanel.vue'
import ToolCard from '@/components/tools/ToolCard.vue'
import SessionSettings from '@/components/SessionSettings.vue'
import Icon from '@/components/Icon.vue'
import { useI18n } from 'vue-i18n'

const route = useRoute()
const chat = useChatStore()
const session = useSessionStore()
const ws = useWsStore()
const configStore = useConfigStore()
const sensitiveSetup = useSensitiveSetupStore()
const cortexMode = computed(() => String(configStore.config?.CORTEX_MODE || 'agent'))
const isChatOnly = computed(() => cortexMode.value === 'chatonly')
const isRiskMode = computed(() => cortexMode.value === 'risk')
async function onSwitchCortexMode(ev) {
  const nextMode = String(ev?.target?.value || 'agent')
  if (!nextMode || nextMode === cortexMode.value) return
  try {
    await configStore.updateConfig('CORTEX_MODE', nextMode)
    const labelMap = {
      agent: t('settings.chat.agentMode'),
      chatonly: t('settings.chat.chatonlyMode'),
      risk: t('settings.chat.riskMode'),
    }
    toast.show(t('chat.modeSwitched', { mode: labelMap[nextMode] || nextMode }), 'success')
  } catch (e) {
    toast.show(t('settings.saveFailed') + ': ' + formatApiError(e, t('common.failed')), 'error')
  }
}
const toast = useToastStore()
const confirm = useConfirm()
const prompt = usePrompt()
const { t } = useI18n()
const sessionListCollapsed = ref(typeof window !== 'undefined' && window.innerWidth <= 768)
const showSettings = ref(false)
// todo 列表由 session_projection(todos) 推送；保留可写 computed，本地勾选/刷新仍可直接赋值
const todos = computed({ get: () => chat.todos, set: (v) => { chat.todos = v } })
const showTodos = ref(false)
const tracesOpen = ref(false)
const todoDone = computed(() => todos.value.filter((t) => t.status === 'completed').length)
// 上下文窗口占用（估算 token）：实时由 thinking_progress 填充，刷新后由
// session_projection(contextPressure) 恢复——两路都写 store，这里只读
const contextTokens = computed(() => chat.contextTokens)
const contextWindowSize = computed(() => chat.contextWindowSize)
const showContext = ref(false)
// 常驻的容量指示：处理中由 thinking_progress 更新，空闲时由 contextPressure 投影保留
const contextPct = computed(() => {
  const win = contextWindowSize.value || 0
  if (!win || !contextTokens.value) return 0
  return Math.max(0, Math.min(100, Math.round((contextTokens.value / win) * 100)))
})
// 有用量但占比 <0.5% 时四舍五入会得到 0%，显示为 0% 是误导
const contextPctLabel = computed(() =>
  contextPct.value === 0 && contextTokens.value > 0 ? '<1%' : contextPct.value + '%'
)

// 当前激活技能：从 thinking_progress 的 large 模型 runner 提取（后端 active_skill 字段）
const activeSkill = computed(() => {
  const large = chat.runners.find((r) => r.tier === 'large')
  return large?.active_skill || ''
})
async function loadTodos() {
  try {
    const sid = session.sessionId || ''
    const d = await request('GET', '/management/todos?session_id=' + encodeURIComponent(sid))
    todos.value = d?.data?.todos || []
  } catch {}
}
async function toggleTodo(todo) {
  const next = todo.status === 'completed' ? 'pending' : 'completed'
  try {
    const sid = session.sessionId || ''
    const d = await request('PUT', '/management/todos/' + encodeURIComponent(todo.id) + '/status?session_id=' + encodeURIComponent(sid), { status: next })
    if (d.success) todo.status = next
    else toast.show(t('chat.updateFailed') + ': ' + (d.error?.message || ''), 'error')
  } catch { toast.show(t('chat.updateFailed'), 'error') }
}
const messagesWrap = ref(null)
let watchTimer = null

// ── 分批渲染：最多同时渲染 RENDER_LIMIT 条，超出时顶部可加载更早 ──
const RENDER_LIMIT = 50
const RENDER_STEP = 50
const renderLimit = ref(RENDER_LIMIT)

const visibleMessages = computed(() =>
  chat.messages.slice(Math.max(0, chat.messages.length - renderLimit.value))
)
const msgOffset = computed(() => chat.messages.length - visibleMessages.value.length)
const hasMoreMessages = computed(() => chat.messages.length > visibleMessages.value.length)
// 本地还没渲染完 → 先扩大渲染窗口；本地已到底 → 再从服务端取一页更早历史
const canLoadOlder = computed(() => hasMoreMessages.value || chat.hasMoreHistory)

// 正在等待 AI 回复：最后一条消息是 user（或消息为空）→ 在用户消息下方显示“正在思考”
// 已经开始流式输出正文时不显示（避免“思考中”与正在写的答案同时出现）
const showThinkingWaiting = computed(() =>
  chat.processing &&
  !chat.streamTail?.content &&
  (chat.messages.length === 0 || chat.messages[chat.messages.length - 1].role === 'user')
)

async function loadMoreMessages() {
  if (loadingOlder.value) return
  loadingOlder.value = true
  const el = messagesWrap.value
  const prevHeight = el ? el.scrollHeight : 0
  const prevTop = el ? el.scrollTop : 0
  try {
    if (hasMoreMessages.value) {
      renderLimit.value += RENDER_STEP
    } else if (chat.hasMoreHistory) {
      // 本地已全部渲染但服务端还有更早的页：取回后按新增条数扩大渲染窗口
      const added = await chat.loadOlderHistory()
      if (added > 0) renderLimit.value += added
    }
  } finally {
    await nextTick()
    // 内容插在顶部：保持用户当前看到的位置不跳
    if (el) el.scrollTop = Math.max(0, prevTop + (el.scrollHeight - prevHeight))
    loadingOlder.value = false
  }
}

// ── 滚动状态：底部悬浮按钮 + 上滑到顶部附近自动加载更早消息（分批渲染，不一次性全量） ──
const isNearBottom = ref(true)
const loadingOlder = ref(false)
const NEAR_BOTTOM_PX = 120
const LOAD_MORE_TOP_PX = 80

function onMessagesScroll() {
  const el = messagesWrap.value
  if (!el) return
  const distBottom = el.scrollHeight - el.scrollTop - el.clientHeight
  isNearBottom.value = distBottom < NEAR_BOTTOM_PX
  if (el.scrollTop < LOAD_MORE_TOP_PX && canLoadOlder.value && !loadingOlder.value) {
    loadMoreMessages()
  }
}

// ── 标题行内编辑 ──
const editingTitle = ref(false)
const titleDraft = ref('')
const titleInputRef = ref(null)

function startEditTitle() {
  if (!session.sessionId) return
  editingTitle.value = true
  titleDraft.value = session.currentTitle
  nextTick(() => {
    titleInputRef.value?.focus()
    titleInputRef.value?.select?.()
  })
}
function onTitleEnter(e) {
  if (e.isComposing || e.keyCode === 229) return
  commitTitle()
}
async function commitTitle() {
  editingTitle.value = false
  const val = titleDraft.value.trim() || t('chat.newSession')
  if (session.sessionId && val && val !== session.currentTitle) {
    session.currentTitle = val
    try {
      await endpoints.updateSessionTitle(session.sessionId, val)
      await session.loadSessions()
    } catch {
      toast.show(t('chat.titleSaveFailed'), 'error')
    }
  }
}

// ── WS 事件处理 ──
// 事件归属判断：WS 可能保持处理中会话的连接（切走后仍监听其 done），
// 其他会话的 thinking/message 不混入当前消息流
const _isCurrent = (d) => !d.session_id || d.session_id === session.sessionId

// 错误回复前缀 → 渲染为报错横幅
const ERROR_PREFIXES = ['[思考失败]', '[模型调用失败]', '[工具调用达到上限', '[安全拦截]', '[安全审查拦截]', '[系统通知]']

const _onThinking = (d) => {
  if (!_isCurrent(d)) { chat.applyBackgroundEvent('thinking', d); return }
  if (!chat.stopped && session.sessionId) chat.markProcessing(session.sessionId, true)
  // 统一分派：安全审批/提问/思考折叠/专家气泡 由 store 的 dispatchThinking 处理（与恢复同一规则）
  const kind = chat.dispatchThinking(d)
  if (kind === 'approval' || kind === 'intent' || kind === 'thinking' || kind === 'expert' || kind === 'tool_trace') {
    scrollBottom()
  }
}

const _onMessage = (d) => {
  if (!_isCurrent(d)) { chat.applyBackgroundEvent('message', d); return }
  // 心理活动：独立标注显示（不受停止状态影响）
  if (d.msg_type === 'mental' || d.event === 'mental') {
    if (!d.content) return
    chat.addMessage({
      role: 'system',
      content: d.content,
      kind: 'mental',
      id: '',
    })
    chat.addMentalStep(d)
    scrollBottom()
    return
  }
  // 表情包消息：不中断正在进行的文本流，直接追加气泡
  if (d.event === 'sticker') {
    const data = d.data || {}
    chat.addMessage({
      role: 'assistant',
      kind: 'sticker',
      content: d.content || '',
      id: data.message_id || '',
      identity_name: data.identity_name || '',
      sticker: {
        ...(data.sticker || {}),
        id: data.sticker_id || data.sticker?.id || '',
        label: data.label || data.sticker?.label || '',
        emoji: data.emoji || data.sticker?.emoji || '',
        image_url: data.image_url || data.sticker?.image_url || '',
        caption: data.caption || '',
      },
    })
    scrollBottom()
    return
  }
  // 语音消息：不中断正在进行的文本流，直接追加可播放语音气泡
  if (d.event === 'voice_message') {
    const data = d.data || {}
    chat.addMessage({
      role: 'assistant',
      kind: 'voice',
      content: d.content || '',
      id: data.message_id || '',
      identity_name: data.identity_name || '',
      audioUrl: data.audio_url || '',
      voiceText: data.text || '',
    })
    scrollBottom()
    return
  }
  // 最终正文到达 → 流式尾巴让位给落定的消息气泡
  const hadStreamPreview = !!chat.streamTail?.content
  chat.clearStream()
  // 用户已主动停止：忽略后端补发的 message，避免"按了停止又冒出回复"
  if (chat.stopped) return
  const content = d.content || ''
  if (content) {
    // 思考元数据（内心独白 + 事件记忆 + 会话记忆）→ 附加到消息下方展开栏
    // 会话记忆：优先展示后端实际注入 AI 的【对话历史】原文（同一数据源，保证与 AI 看到的一致）；
    // 后端未提供时回退为本地消息组装（兜底）
    const m = d.data?.meta || {}
    const sessionMemory = m.conversation_history || chat.messages
      .filter(x => x.role === 'user' || x.role === 'assistant')
      .slice(-6)
      .map(x => `[${x.role === 'user' ? 'user' : 'assistant'}]: ${(x.content || '').slice(0, 200)}`)
      .join('\n')
    // 错误回复检测 → 渲染为报错横幅（红色）
    const isError = ERROR_PREFIXES.some(p => content.startsWith(p))
    // 非流式：直接渲染最终答案 + 打字机；本轮的思考过程合并到消息 thinking（框内折叠）
    const thinkText = chat.consumeThinking()
    chat.addMessage({
      role: 'assistant',
      content,
      id: d.data?.message_id || '',
      identity_name: d.data?.identity_name || '',
      // 已经用 chunk 边收边显示过 → 最终气泡直接落定，不再用打字机把同一段话重放一遍
      typing: !hadStreamPreview,
      error: isError,
      thinking: thinkText,
      meta: {
        innerMonologue: m.inner_monologue || '',
        eventMemory: m.event_memory || '',
        sessionMemory,
      },
    })
  } else {
    chat.finalizeStream('')
  }
  scrollBottom()
}

const showRiskBoard = ref(false)
const showRiskPrivate = ref(false)
const activeRiskRunId = ref('')
const activePrivateRunId = ref('')
const riskBoardTick = ref(0)
const activePrivateMembers = computed(() => {
  const r = chat.riskRuns.find(x => x.runId === activePrivateRunId.value)
  return Array.isArray(r?.members) ? r.members : []
})

const _onRisk = (d) => {
  if (!_isCurrent(d)) return
  if (!chat.stopped && session.sessionId && d.event !== 'run.finished') {
    chat.markProcessing(session.sessionId, true)
  }
  chat.applyRiskEvent(d)
  if (d.run_id && !activeRiskRunId.value) {
    activeRiskRunId.value = d.run_id
  }
  if (['round.opened', 'board.posted', 'round.reviewed', 'run.finished'].includes(d.event)) {
    riskBoardTick.value += 1
  }
  scrollBottom()
}

function isQtWebEngine() {
  return /QtWebEngine/i.test(globalThis?.navigator?.userAgent || '')
}

function closeNativeRiskPrivatePane() {
  if (!isQtWebEngine()) return
  try { window.prompt('cortex:risk-private-close', '') } catch {}
}

function toggleSidePanel(name) {
  if (name === 'context') {
    const next = !showContext.value
    showContext.value = next
    if (next) { showTodos.value = false; showRiskBoard.value = false; showRiskPrivate.value = false }
  } else if (name === 'todos') {
    const next = !showTodos.value
    showTodos.value = next
    if (next) { showContext.value = false; showRiskBoard.value = false; showRiskPrivate.value = false }
  } else if (name === 'riskBoard') {
    const next = !showRiskBoard.value
    showRiskBoard.value = next
    if (next) {
      if (!activeRiskRunId.value && chat.riskRuns.length) {
        activeRiskRunId.value = chat.riskRuns[chat.riskRuns.length - 1].runId
      }
      showContext.value = false; showTodos.value = false; showRiskPrivate.value = false
    }
  }
}

function handleOpenRiskPrivate(runId) {
  if (!chat.riskPrivateIsolationReady) return
  const targetRunId = runId || activePrivateRunId.value || (chat.riskRuns.length ? chat.riskRuns[chat.riskRuns.length - 1].runId : '')
  if (targetRunId) activePrivateRunId.value = targetRunId
  // Cortex Qt 桌面端直接通过同源 window.open 交由 MainWindow 在会话栏右侧停靠独立无痕 QWebEngineView
  if (isQtWebEngine() && session.sessionId && targetRunId) {
    const sid = encodeURIComponent(session.sessionId)
    const rid = encodeURIComponent(targetRunId)
    const target = `${window.location.origin}${window.location.pathname}#/risk-private/${sid}/${rid}`
    showRiskPrivate.value = false
    try {
      window.open(target, '_blank', 'noopener,noreferrer')
      return
    } catch {}
  }
  showRiskBoard.value = false
  showContext.value = false
  showTodos.value = false
  showRiskPrivate.value = true
}

function toggleRiskPrivateSidePane() {
  if (isQtWebEngine()) {
    let nativeOpen = false
    try {
      nativeOpen = window.prompt('cortex:risk-private-is-open', '') === 'open'
    } catch {}
    if (nativeOpen) {
      closeNativeRiskPrivatePane()
      return
    }
  }
  if (showRiskPrivate.value) {
    showRiskPrivate.value = false
    return
  }
  handleOpenRiskPrivate(activePrivateRunId.value || (chat.riskRuns.length ? chat.riskRuns[chat.riskRuns.length - 1].runId : ''))
}

const _onSkill = (d) => {
  if (!_isCurrent(d)) { chat.applyBackgroundEvent('skill', d); return }
  chat.addSkillStep(d)
}

const _onDone = (d) => {
  if (d.session_id && d.session_id !== session.sessionId) {
    // 处理中其他会话完成 → 仅清理该会话状态（并行会话互不干扰）
    chat.finalizeSession(d.session_id)
    return
  }
  chat.markTurnDone()
  chat.finalizeStream('')
  // 兜底：回合末投影帧可能先于 done 到达，也可能因 WS 抖动丢失（真机遇到过），
  // REST 再读一次确保容量条显示的是最终占用而不是 0。
  chat.loadProjections(session.sessionId)
}
const _onError = (d) => {
  if (d.session_id && d.session_id !== session.sessionId) {
    // 其他会话的错误：仅清理该会话处理状态，不影响当前会话
    chat.finalizeSession(d.session_id)
    return
  }
  chat.finalizeStream('')
  toast.show(t('chat.errorPrefix') + ': ' + (d.content || t('chat.unknown')), 'error')
}

const _onRunnerFailed = (d) => {
  if (!_isCurrent(d)) return
  // 子 runner（主管/专家）失败：提示但不结束整轮（父级可能仍在工作）
  toast.show(t('chat.runnerFailed') + ': ' + (d.data?.error || d.content || ''), 'error')
}
const _onStatus = (d) => {
  if (!_isCurrent(d)) { chat.applyBackgroundEvent('status', d); return }
  if (!chat.stopped && session.sessionId) chat.markProcessing(session.sessionId, true)
  chat.elapsed = d.data?.elapsed_s || 0
  // 解析 thinking_progress → 在线模型状态（大循环 指挥/主管/专家 层级）+ 上下文占用。
  // store 侧保持“最近一次非零 token”语义：心跳带 0 时不清空上下文条。
  chat.applyRunnerSnapshot(d.data)
  // 过程流面板的模型状态沿用本次快照（显示"当时"运行的模型，非实时刷新）
  chat.setProcessSnapshot({
    large_model: d.data?.large_model || null,
    active_supervisors: d.data?.active_supervisors || [],
    active_experts: d.data?.active_experts || [],
    context_tokens: d.data?.context_tokens || 0,
    context_window_size: d.data?.context_window_size || 0,
  })
}

const _onAck = (d) => {
  if (d.event === 'session_ready') {
    const targetSid = d.session_id || session.sessionId
    if (targetSid && typeof d.data?.processing === 'boolean') {
      chat.markProcessing(targetSid, d.data.processing)
      if (targetSid === session.sessionId && d.data.processing) {
        chat.hint = t('chat.thinking')
      }
    }
    return
  }
  if (!_isCurrent(d)) { chat.applyBackgroundEvent('ack', d); return }
  if (d.event === 'stop_ignored') {
    const run = chat.riskRuns.find(r => r.runId === d.data?.run_id)
    if (run?.stopping) {
      run.stopping = false
      if (run.stopReason === 'stopping') run.stopReason = ''
      chat.loadRiskRuns(session.sessionId)
    }
    return
  }
  // 任何 ack（received / busy）带 message_id 都回填最后一条 user 消息（供删除/编辑使用）。
  // busy 时后端也已保存 user 消息（不再丢弃），故需回填其 id 保持一致
  if (d.data?.message_id) {
    const last = chat.messages[chat.messages.length - 1]
    if (last && last.role === 'user' && !last.id) last.id = d.data.message_id
  }
  if (d.event === 'busy') {
    // 后端正忙：若消息已直接注入当前思考（interjected），说明已被处理，不再重发；
    // 否则提示并稍后重发（避免"一直加载"）。
    if (d.data?.interjected) {
      chat.hint = t('chat.interjected')
      setTimeout(() => { if (chat.hint === t('chat.interjected')) chat.hint = '' }, 2500)
    } else {
      chat.hint = t('chat.sessionBusy')
      setTimeout(() => chat.retryLastInput(), 2500)
    }
  }
}

const _onProactive = (d) => {
  const content = d.content || ''
  if (!content) return
  // 主动搭话发到"上一次对话会话"——若当前不在该会话，刷新会话列表以便用户看到，不混入当前消息流
  if (d.session_id && d.session_id !== session.sessionId) {
    session.loadSessions()
    return
  }
  chat.addMessage({ role: 'assistant', content, id: d.data?.message_id || '', proactive: true })
  scrollBottom()
}

// ── 轨迹入流（Phase 3）：工具卡片插到“调用发生时最后一条消息”下方 ──
const _tracesByKey = computed(() => {
  const map = new Map()
  for (const tr of chat.traces) {
    const key = tr.afterKey
    if (!key) continue
    const list = map.get(key)
    if (list) list.push(tr)
    else map.set(key, [tr])
  }
  return map
})

function tracesAfter(item) {
  const out = []
  for (const key of [item._id, item.id]) {
    if (!key) continue
    const list = _tracesByKey.value.get(key)
    if (list) out.push(...list)
  }
  return out
}

const inlineTracesOpen = ref({})

function _inlineTraceKey(item) {
  return item._id || item.id || ''
}

function isInlineTracesOpen(item) {
  return !!inlineTracesOpen.value[_inlineTraceKey(item)]
}

function toggleInlineTraces(item) {
  const key = _inlineTraceKey(item)
  if (!key) return
  inlineTracesOpen.value = {
    ...inlineTracesOpen.value,
    [key]: !inlineTracesOpen.value[key],
  }
}

function inlineTracesStatus(list) {
  if (list.some(tr => tr.status === 'running')) return 'tr-running'
  if (list.some(tr => ['error', 'timeout', 'denied', 'invalid', 'interrupted'].includes(tr.status))) return 'tr-error'
  return 'tr-ok'
}

// 无法定位到消息的轨迹（历史回放 / 尚无消息时的调用）→ 仍走折叠面板
const detachedTraces = computed(() => {
  const keys = new Set()
  for (const m of chat.messages) {
    if (m._id) keys.add(m._id)
    if (m.id) keys.add(m.id)
  }
  return chat.traces.filter(tr => !tr.afterKey || !keys.has(tr.afterKey))
})

// 流式正文增量（Phase 3）：边收边写进尾巴气泡，最终 message 到达时替换
const _onChunk = (d) => {
  if (!_isCurrent(d)) { chat.applyBackgroundEvent('chunk', d); return }
  if (!chat.stopped && session.sessionId) chat.markProcessing(session.sessionId, true)
  chat.appendStreamChunk(d)
  scrollBottom()
}

// 结构化工具轨迹：tool_call 建“运行中”行，tool_result 原地补齐状态/耗时/预览
const _onTool = (d) => {
  if (!_isCurrent(d)) { chat.applyBackgroundEvent('tool', d); return }
  if (!chat.stopped && session.sessionId) chat.markProcessing(session.sessionId, true)
  if (d.event === 'tool_call') {
    // 工具调用开始 → 把上一轮流式正文落成一条普通助手消息，再接工具卡片。
    // 不能直接 clearStream：模型调用工具前的说明（如“我先看看文件”）也是给用户看的，
    // 清掉会导致这段正文彻底消失（工具轨迹面板已不在对话流展示）。
    chat.commitStreamAsMessage()
    chat.addToolCall(d)
  } else if (d.event === 'tool_result') {
    chat.addToolResult(d)
  }
  scrollBottom()
}

// todo 变更推送：后端 todo 工具执行后推送，收到即按需拉取（替代 3s 轮询）
const _onTodo = (d) => {
  // 只刷新当前会话的 todo（后端按 session 隔离推送）
  if (d.session_id && d.session_id !== session.sessionId) return
  loadTodos()
}

// Phase 4：服务端投影整值快照（todos / runners / 上下文占用 / token 用量）。
// 按 key 覆盖、按 seq 丢旧帧；实时帧与回放重复时以更新的 seq 为准。
const _onProjection = (d) => {
  if (!_isCurrent(d)) return
  chat.applyProjection(d.data)
}

// Phase 4.b：待审批/待回答的整快照——刷新/重连后据此重建横幅（否则回合会挂死）
const _onRequest = (d) => {
  if (!_isCurrent(d)) return
  chat.applyPendingRequests(d.data?.requests)
}

function scrollBottom(force = false) {
  nextTick(() => {
    const el = messagesWrap.value
    if (!el) return
    // 仅在用户接近底部时自动滚到底（force=进入会话/发送消息时强制）
    if (!force && el.scrollHeight - el.scrollTop - el.clientHeight > 120) return

    if (!force) {
      const prevBehavior = el.style.scrollBehavior
      el.style.scrollBehavior = 'auto'
      el.scrollTop = el.scrollHeight
      isNearBottom.value = true
      el.style.scrollBehavior = prevBehavior
      return
    }

    // 打开会话时强制贴底：
    // 1) 临时关闭 smooth，否则从顶部平滑滚动的过程会经过顶部触发“加载更早消息”，
    //    随后 loadMoreMessages 的 scrollTop 修正会把位置拉回上方，最终停在中间/顶部。
    // 2) 图片/代码块/字体可能在下一帧才撑开高度，连续两帧再贴一次底。
    const prevBehavior = el.style.scrollBehavior
    el.style.scrollBehavior = 'auto'
    el.scrollTop = el.scrollHeight
    isNearBottom.value = true

    const snap = () => {
      if (messagesWrap.value === el) el.scrollTop = el.scrollHeight
    }
    if (typeof requestAnimationFrame === 'function') {
      requestAnimationFrame(() => {
        snap()
        requestAnimationFrame(() => {
          snap()
          el.style.scrollBehavior = prevBehavior
        })
      })
    } else {
      el.style.scrollBehavior = prevBehavior
    }
  })
}

function _onContextWindowUpdated(e) {
  const win = Number(e?.detail?.window || 0)
  if (win > 0) chat.contextWindowSize = win
}

let _unmounted = false
onMounted(async () => {
  window.addEventListener('cortex-context-window-updated', _onContextWindowUpdated)
  // 先注册 WS 监听，避免会话列表请求（快速启动时可能重试）阻塞对话功能初始化
  await chat.init()
  if (_unmounted) return
  // 支持从仪表盘等通过 ?session= 跳转到指定会话
  // 必须走 switchToSession：加载历史消息 + 建立该会话的 WS 连接，
  // 仅设置 sessionId（switchSession）会导致历史不加载、回复接收不到
  const qsid = route.query?.session
  if (qsid) {
    try {
      await chat.switchToSession(String(qsid))
      if (_unmounted) return
      renderLimit.value = RENDER_LIMIT
      scrollBottom(true)
    } catch {}
  }
  ws.wsClient.on('thinking', _onThinking)
  ws.wsClient.on('message', _onMessage)
  ws.wsClient.on('mental', _onMessage)  // 心理活动事件（msg_type='mental'）复用 _onMessage 分支
  ws.wsClient.on('done', _onDone)
  ws.wsClient.on('error', _onError)
  ws.wsClient.on('runner_failed', _onRunnerFailed)
  ws.wsClient.on('ack', _onAck)
  ws.wsClient.on('status', _onStatus)
  ws.wsClient.on('proactive', _onProactive)
  ws.wsClient.on('todo', _onTodo)
  ws.wsClient.on('session_projection', _onProjection)
  ws.wsClient.on('session_request', _onRequest)
  ws.wsClient.on('tool', _onTool)
  ws.wsClient.on('skill', _onSkill)
  ws.wsClient.on('chunk', _onChunk)
  ws.wsClient.on('risk', _onRisk)
  // 会话列表：带退避重试（快速启动时后端可能尚未就绪，首屏请求会 502）
  session.loadSessionsWithRetry()
  // 连接看门狗：忽略切换会话/WS 握手与重连窗口，仅在连续真正失连且重连失败时才提示断连
  let _missedTicks = 0
  watchTimer = setInterval(() => {
    const sid = session.sessionId
    if (!sid || !chat.processing || chat.switching) {
      _missedTicks = 0
      return
    }
    if (ws.wsClient.isConnected(sid) || ws.wsClient.isConnecting?.(sid)) {
      _missedTicks = 0
      return
    }
    _missedTicks++
    if (_missedTicks === 1) {
      // 首次检测到断连：先主动重连一次，不立刻清空处理态
      try { ws.wsClient.connect(sid).catch(() => {}) } catch {}
      return
    }
    if (_missedTicks >= 3) {
      _missedTicks = 0
      chat.finalizeStream('')
      toast.show(t('chat.connectionLost'), 'error')
    }
  }, 2000)
  // 初始加载 todo（仅在已选会话时拉取，避免空 session_id 无效请求）
  if (session.sessionId) loadTodos()
})

// KeepAlive 初次挂载也会触发 onActivated，首次加载交给上面的带重试请求。
let firstActivation = true
onActivated(async () => {
  if (firstActivation) {
    firstActivation = false
  } else {
    session.loadSessions()
    const qsid = route.query?.session ? String(route.query.session) : ''
    if (qsid && qsid !== session.sessionId) {
      try {
        await chat.switchToSession(qsid)
        renderLimit.value = RENDER_LIMIT
        scrollBottom(true)
        return
      } catch {}
    }
  }
  if (session.sessionId && chat.messages.length && isNearBottom.value) scrollBottom(true)
})

onDeactivated(() => {
  showRiskPrivate.value = false
  closeNativeRiskPrivatePane()
})

onUnmounted(() => {
  _unmounted = true
  showRiskPrivate.value = false
  closeNativeRiskPrivatePane()
  window.removeEventListener('cortex-context-window-updated', _onContextWindowUpdated)
  ws.wsClient.off('thinking', _onThinking)
  ws.wsClient.off('message', _onMessage)
  ws.wsClient.off('mental', _onMessage)
  ws.wsClient.off('done', _onDone)
  ws.wsClient.off('error', _onError)
  ws.wsClient.off('runner_failed', _onRunnerFailed)
  ws.wsClient.off('ack', _onAck)
  ws.wsClient.off('status', _onStatus)
  ws.wsClient.off('proactive', _onProactive)
  ws.wsClient.off('todo', _onTodo)
  ws.wsClient.off('session_projection', _onProjection)
  ws.wsClient.off('session_request', _onRequest)
  ws.wsClient.off('tool', _onTool)
  ws.wsClient.off('skill', _onSkill)
  ws.wsClient.off('chunk', _onChunk)
  ws.wsClient.off('risk', _onRisk)
  if (watchTimer) clearInterval(watchTimer)
})

async function handleSend({ text, attachments, webSearch, skillId }) {
  // 有待审批/待回答时输入区被接管：先处理横幅，避免消息插到等待中间
  if (chat.processing || chat.hasPendingRequest) return
  const images = (attachments || [])
    .filter(a => a && String(a.type || '').startsWith('image/'))
    .map(a => a.data)
  const files = (attachments || [])
    .filter(a => a && !String(a.type || '').startsWith('image/'))
    .map(a => a.name || 'file')
  const userMsg = { role: 'user', content: text, images, files, _rawAttachments: attachments || [], _webSearch: !!webSearch, _skillId: skillId || '' }
  chat.addMessage(userMsg)
  chat.hint = t('chat.thinking')
  scrollBottom(true)
  const ok = await chat.sendMessage(text, attachments, webSearch, skillId || '')
  if (ok === false) {
    userMsg.sendFailed = true
    toast.show(t('chatMessage.sendFailed'), 'error')
  }
}

async function handleRetryMessage(idx) {
  const msg = chat.messages[idx]
  if (!msg || chat.processing) return
  if (msg.role === 'user' && msg.sendFailed) {
    msg.sendFailed = false
    chat.hint = t('chat.thinking')
    const ok = await chat.sendMessage(msg.content || '', msg._rawAttachments || [], !!msg._webSearch, msg._skillId || '')
    if (ok === false) {
      msg.sendFailed = true
      toast.show(t('chatMessage.sendFailed'), 'error')
    }
    return
  }
  if (msg.role === 'assistant' && msg.error) {
    // 找到前一条用户消息重发
    for (let i = idx - 1; i >= 0; i--) {
      const prev = chat.messages[i]
      if (prev?.role === 'user') {
        handleSend({
          text: prev.content || '',
          attachments: prev._rawAttachments || [],
          webSearch: !!prev._webSearch,
          skillId: prev._skillId || '',
        })
        return
      }
    }
  }
}

async function handleNewSession() {
  showRiskBoard.value = false
  showRiskPrivate.value = false
  activeRiskRunId.value = ''
  activePrivateRunId.value = ''
  closeNativeRiskPrivatePane()
  // 仅重置当前视图，不中断后台运行中会话的 WS 连接与处理状态（支持多会话并行）
  await chat.startNewSession()
}

async function handleSessionSelect(sid) {
  showRiskBoard.value = false
  showRiskPrivate.value = false
  activeRiskRunId.value = ''
  activePrivateRunId.value = ''
  closeNativeRiskPrivatePane()
  // switchToSession 内部先 resetProjections() 再按 seq 读回该会话的投影
  await chat.switchToSession(sid)
  // 进入会话默认定位到最新消息（强制，不受"接近底部才滚"守卫限制）
  renderLimit.value = RENDER_LIMIT
  scrollBottom(true)
}

async function handleSessionDelete(sid) {
  // 批量删除完成（SessionList 已处理），刷新列表并检查当前会话是否已被删
  if (!sid) {
    await session.loadSessions()
    const list = Array.isArray(session.sessions) ? session.sessions : []
    if (session.sessionId && list.length && !list.some(s => s.session_id === session.sessionId)) {
      const deadSid = session.sessionId
      try { ws.wsClient.disconnect(deadSid) } catch {}
      chat.finalizeSession(deadSid, { dropCache: true })
      await chat.switchToSession(list[0].session_id)
      renderLimit.value = RENDER_LIMIT
      scrollBottom(true)
    }
    return
  }
  if (!(await confirm(t('chat.confirmDeleteSession')))) return
  try {
    await session.deleteSession(sid)
  } catch (e) {
    toast.show(t('chat.deleteFailed') + ': ' + formatApiError(e, ''), 'error')
    return
  }
  try { ws.wsClient.disconnect(sid) } catch {}
  chat.finalizeSession(sid, { dropCache: true })
  if (sid === session.sessionId) {
    showRiskPrivate.value = false
    activePrivateRunId.value = ''
    closeNativeRiskPrivatePane()
    // 删除当前会话 → 切换到最近一个，否则回到新会话
    if (session.sessions.length > 0) {
      await chat.switchToSession(session.sessions[0].session_id)
    } else {
      await chat.startNewSession()
    }
    renderLimit.value = RENDER_LIMIT
    scrollBottom(true)
  }
}

async function handleSessionRename(sid) {
  const s = session.sessions.find(x => x.session_id === sid)
  const val = await prompt(t('chat.renameTitle'), s?.title || '')
  if (val === null || !val.trim()) return
  try {
    await endpoints.updateSessionTitle(sid, val.trim())
    await session.loadSessions()
    if (sid === session.sessionId) session.currentTitle = val.trim()
  } catch {
    toast.show(t('chat.renameFailed'), 'error')
  }
}

function handleCopyMessage(idx) {
  const msg = chat.messages[idx]
  if (!msg?.content) return
  if (navigator.clipboard?.writeText) {
    navigator.clipboard.writeText(msg.content)
      .then(() => toast.show(t('common.copied'), 'success'))
      .catch(() => copyTextFallback(msg.content))
  } else {
    copyTextFallback(msg.content)
  }
}

function copyTextFallback(text) {
  try {
    const ta = document.createElement('textarea')
    ta.value = text
    ta.style.cssText = 'position:fixed;top:0;left:0;opacity:0;width:1px;height:1px'
    document.body.appendChild(ta)
    ta.focus()
    ta.select()
    const ok = document.execCommand('copy')
    document.body.removeChild(ta)
    toast.show(ok ? t('common.copied') : t('chat.copyFailed'), ok ? 'success' : 'error')
  } catch {
    toast.show(t('chat.copyFailed'), 'error')
  }
}

async function handleDeleteMessage(idx) {
  const msg = chat.messages[idx]
  if (!msg) return
  if (!(await confirm(t('chat.confirmDeleteMessage')))) return
  const ok = await chat.deleteMessageAt(idx)
  if (!ok) toast.show(t('chat.deleteFailed'), 'error')
}

async function handleEditMessage(idx) {
  const msg = chat.messages[idx]
  if (!msg?.id) {
    toast.show(t('chat.msgNotSaved'), 'warning')
    return
  }
  const val = await prompt(t('chat.editMsgTitle'), msg.content, { multiline: true })
  if (val === null) return
  const ok = await chat.editMessageAt(idx, val)
  if (!ok) toast.show(t('chat.editFailed'), 'error')
}

async function handleClearTodos() {
  if (!todos.value.length || !session.sessionId) return
  if (!(await confirm(t('chat.confirmClearTodos')))) return
  try {
    const r = await endpoints.clearTodos(session.sessionId)
    if (r?.success === false) throw new Error(r?.error?.message || 'failed')
    chat.clearTodos()
  } catch (e) {
    toast.show(t('chat.todoClearFailed') + ': ' + formatApiError(e, t('common.failed')), 'error')
  }
}

async function handleClearChat() {
  if (chat.messages.length === 0) return
  if (!(await confirm(t('chat.confirmClear')))) return
  if (chat.processing) chat.stop()
  chat.clearMessages()
  try {
    if (session.sessionId) {
      await request('DELETE', '/stream/session/' + encodeURIComponent(session.sessionId) + '/messages')
      await session.loadSessions()
    }
  } catch { toast.show(t('chat.localClearedBackendFailed'), 'error') }
}

function handleApprove(requestId, approved, scope = 'once') {
  chat.approve(requestId, approved, scope)
}

function handleAnswerIntent(requestId, answer) {
  chat.answerIntent(requestId, answer)
}
</script>

<template>
  <div class="chat-layout">
    <SessionList
      :sessions="session.sessions"
      :activeId="session.sessionId"
      :collapsed="sessionListCollapsed"
      :processingIds="(Array.isArray(session.sessions) ? session.sessions : []).filter(s => chat.isProcessingSession(s.session_id)).map(s => s.session_id)"
      @update:collapsed="v => sessionListCollapsed = v"
      @select="handleSessionSelect"
      @delete="handleSessionDelete"
      @rename="handleSessionRename"
      @new="handleNewSession"
      :style="{ width: (sessionListCollapsed ? 40 : 260) + 'px', maxWidth: (sessionListCollapsed ? 40 : 260) + 'px', flexShrink: 0, minWidth: 0 }"
    />
    <div class="chat-main">
      <div class="chat-header">
        <div class="chat-header-left">
          <span v-if="!editingTitle" class="chat-header-title" :class="{ editable: !!session.sessionId }" @click="startEditTitle">{{ session.currentTitle }}</span>
          <input
            v-else
            ref="titleInputRef"
            v-model="titleDraft"
            class="edit-title-input"
            maxlength="50"
            @blur="commitTitle"
            @keydown.enter="onTitleEnter"
            @keydown.esc="editingTitle = false"
          />
          <select
            class="chat-mode-select"
            :value="cortexMode"
            :title="$t('chat.modeSwitchTitle')"
            data-testid="chat-cortex-mode-select"
            @change="onSwitchCortexMode"
          >
            <option value="agent">{{ $t('settings.chat.agentMode') }}</option>
            <option value="chatonly">{{ $t('settings.chat.chatonlyMode') }}</option>
            <option value="risk">{{ $t('settings.chat.riskMode') }}</option>
          </select>
          <ModelSelector v-if="!isChatOnly" :session-id="session.sessionId" />
          <!-- 当前激活技能（来自 thinking_progress 的 large_model.active_skill） -->
          <span v-if="activeSkill && !isChatOnly" class="chat-skill-chip" :title="$t('chat.currentSkillTitle', { skill: activeSkill })">⚡ {{ activeSkill }}</span>
        </div>
        <div class="chat-header-right">
          <button
            v-if="contextWindowSize"
            class="chat-ctx-chip"
            :class="{ warn: contextPct >= 70, danger: contextPct >= 90 }"
            :title="$t('chat.contextChipTitle', { pct: contextPct })"
            @click="toggleSidePanel('context')"
          ><Icon name="activity" :size="13" /> {{ contextPctLabel }}</button>
          <button v-else class="chat-btn-icon" :class="{ active: showContext }" @click="toggleSidePanel('context')" :title="$t('chat.contextButton')"><Icon name="database" :size="15" /></button>
          <button class="chat-btn-icon" :class="{ active: showRiskBoard }" @click="toggleSidePanel('riskBoard')" v-if="session.sessionId && !isChatOnly && (isRiskMode || chat.riskRuns.length)" :title="$t('riskBoard.title')"><Icon name="message" :size="15" /></button>
          <button
            class="chat-btn-icon"
            :class="{ active: showRiskPrivate }"
            data-testid="chat-risk-private-btn"
            v-if="session.sessionId && !isChatOnly && chat.riskPrivateIsolationReady && chat.riskRuns.length"
            :title="$t('riskPrivate.title')"
            @click="toggleRiskPrivateSidePane"
          ><Icon name="lock" :size="15" /></button>
          <button v-if="!isChatOnly" class="chat-btn-icon" :class="{ active: showTodos }" @click="toggleSidePanel('todos')" :title="$t('chat.todoList')"><Icon name="list" :size="15" /></button>
          <button class="chat-btn-icon" @click="showSettings = true" v-if="session.sessionId" :title="$t('chat.sessionSettingsTitle')"><Icon name="settings" :size="15" /></button>
          <button class="chat-btn-icon" @click="handleClearChat" :title="$t('chat.clearChat')"><Icon name="trash" :size="15" /></button>
        </div>
      </div>

      <!-- 未配置 API Key 引导横幅 -->
      <div
        v-if="sensitiveSetup.requiresSetup"
        data-testid="chat-setup-banner"
        style="display:flex;align-items:center;justify-content:space-between;gap:12px;padding:8px 16px;background:var(--warning-bg);color:var(--warning);border-bottom:1px solid var(--border);font-size:13px"
      >
        <span><Icon name="alert" :size="14" /> {{ $t('chat.apiKeyMissing') }}</span>
        <button class="btn btn-sm btn-primary" @click="sensitiveSetup.openWizard('credentials')">{{ $t('chat.goConfigure') }}</button>
      </div>

      <!-- 消息区 -->
      <div ref="messagesWrap" class="chat-messages" @scroll="onMessagesScroll">
        <div v-if="chat.messages.length === 0 && !chat.processing" class="chat-welcome">
          <div class="welcome-icon"><Icon name="message" :size="40" /></div>
          <h2>{{ $t('chat.startNewChat') }}</h2>
          <p>{{ $t('chat.welcomeDesc') }}</p>
          <div class="quick-actions">
            <div class="quick-action" @click="handleSend({ text: $t('chat.quickGreetingText'), attachments: [] })">{{ $t('chat.quickGreeting') }}</div>
            <div class="quick-action" @click="handleSend({ text: $t('chat.quickAnalyzeText'), attachments: [] })">{{ $t('chat.quickAnalyze') }}</div>
            <div class="quick-action" @click="handleSend({ text: $t('chat.quickCodeText'), attachments: [] })">{{ $t('chat.quickCode') }}</div>
          </div>
        </div>

        <!-- 运行轨迹（未落位）：历史回放的工具/委托等中间步骤 -->
        <div v-if="detachedTraces.length" class="chat-traces">
          <div class="chat-traces-header" @click="tracesOpen = !tracesOpen">
            <span>{{ $t('chat.tracesTitle', { count: detachedTraces.length }) }}</span>
            <span class="chevron">{{ tracesOpen ? $t('chat.tracesCollapse') : $t('chat.tracesExpand') }}</span>
          </div>
          <div v-if="tracesOpen" class="chat-traces-body">
            <template v-for="tr in detachedTraces" :key="tr._id || tr.time">
              <!-- 结构化工具轨迹（Phase 0）+ 工具卡片（Phase 2）：按 view.card 分派 -->
              <ToolCard v-if="tr.kind === 'tool'" :trace="tr" />
              <!-- 旧会话只有文本摘要（traces 不持久化，仅历史重建时出现） -->
              <div v-else class="trace-item">
                <span class="trace-dot"></span>{{ tr.text }}
              </div>
            </template>
          </div>
        </div>

        <div class="chat-load-more" v-if="canLoadOlder" @click="loadMoreMessages">
          {{ loadingOlder ? $t('common.loading') : (hasMoreMessages ? $t('chat.loadEarlier', { count: chat.messages.length - visibleMessages.length }) : $t('chat.loadEarlierMore')) }}
        </div>

        <template v-for="(item, i) in visibleMessages" :key="item._id">
          <ChatMessage
            :message="item"
            :index="msgOffset + i"
            @copy="handleCopyMessage"
            @delete="handleDeleteMessage"
            @edit="handleEditMessage"
            @retry="handleRetryMessage"
            @approve="handleApprove"
            @answer-intent="handleAnswerIntent"
          />
          <!-- 本步骤调用的工具卡片：跟在这条消息下面，默认折叠、点击展开 -->
          <div v-if="tracesAfter(item).length" class="chat-traces-inline">
            <div class="chat-traces-inline-header" @click="toggleInlineTraces(item)">
              <span class="trace-dot" :class="inlineTracesStatus(tracesAfter(item))"></span>
              <span class="chat-traces-inline-title">{{ $t('chat.tracesTitle', { count: tracesAfter(item).length }) }}</span>
              <span class="chevron">{{ isInlineTracesOpen(item) ? $t('chat.tracesCollapse') : $t('chat.tracesExpand') }}</span>
            </div>
            <div v-if="isInlineTracesOpen(item)" class="chat-traces-inline-body">
              <template v-for="tr in tracesAfter(item)" :key="tr._id || tr.time">
                <ToolCard v-if="tr.kind === 'tool'" :trace="tr" />
                <div v-else class="trace-item">
                  <span class="trace-dot"></span>{{ tr.text }}
                </div>
              </template>
            </div>
          </div>
        </template>

        <!-- 模型深度思考（本轮流式）：最终 message 到达后并入该条回复的折叠块 -->
        <DeepThinking
          v-if="chat.pendingThinking"
          :text="chat.pendingThinking"
          live
        />

        <!-- 流式正文尾巴（未落定的正文）：边生成边显示，最终 message 到达后被替换 -->
        <ChatMessage
          v-if="chat.streamTail && chat.streamTail.content"
          :key="chat.streamTail._id"
          :message="{ role: 'assistant', content: chat.streamTail.content, identity_name: chat.streamTail.identityName }"
          :index="msgOffset + visibleMessages.length"
          :is-streaming="true"
        />

        <!-- 正在等待 AI 回复：显示在最后一条用户消息下方 -->
        <ThinkingStatusPanel v-if="chat.processing && chat.runners.length" :runners="chat.runners" :elapsed="chat.elapsed" :context-tokens="contextTokens" :context-window-size="contextWindowSize" />
        <ThinkingIndicator v-if="showThinkingWaiting" :label="chat.elapsed ? $t('chat.thinkingElapsed', { elapsed: chat.elapsed }) : $t('chat.thinkingState')" />
      </div>

      <!-- 回到底部悬浮按钮：离开底部时出现 -->
      <transition name="chat-fade">
        <button
          v-if="!isNearBottom && chat.messages.length"
          class="chat-scroll-bottom"
          :title="$t('chat.scrollBottom')"
          @click="scrollBottom(true)"
        >
          <Icon name="down" :size="16" />
          <span v-if="chat.processing" class="chat-scroll-dot"></span>
        </button>
      </transition>

      <ChatInput :session-id="session.sessionId" :processing="chat.processing" :blocked="chat.hasPendingRequest" :hint="chat.hint" @send="handleSend" @toast="(t) => toast.show(t.message, t.type)">
        <template #actions>
          <button v-if="chat.processing" class="btn btn-sm btn-stop" @click="chat.stop()"><Icon name="stop" :size="14" /> {{ $t('chat.stop') }}</button>
        </template>
      </ChatInput>
    </div>

    <!-- 上下文预览面板：容量检查 + 下一轮将发送的上下文结构 -->
    <ContextPanel
      v-if="showContext"
      :session-id="session.sessionId"
      :context-tokens="contextTokens"
      :context-window-size="contextWindowSize"
      @sync-window="(w) => { if (w > 0) chat.contextWindowSize = w }"
      @close="showContext = false"
    />

    <!-- Risk 公共聊天黑板面板（P4.3）：实时发言、按轮次分组、角色筛选、历史回放 -->
    <RiskBlackboardPanel
      v-if="showRiskBoard && session.sessionId"
      :session-id="session.sessionId"
      :run-id="activeRiskRunId"
      :live-runs="chat.riskRuns"
      :refresh-tick="riskBoardTick"
      @select-run="(rid) => { activeRiskRunId = rid }"
      @close="showRiskBoard = false"
    />

    <!-- todo 待办面板（模型通过 todo 工具维护，按当前会话隔离） -->
    <div v-if="showTodos" class="todo-panel">
      <div class="todo-header">
        <span>{{ $t('chat.todoCount', { done: todoDone, total: todos.length }) }}</span>
        <button class="chat-btn-icon" :disabled="!todos.length" @click="handleClearTodos" :title="$t('chat.todoClear')"><Icon name="trash" :size="14" /></button>
        <button class="chat-btn-icon" @click="showTodos = false" :title="$t('chat.collapse')"><Icon name="right" :size="14" /></button>
      </div>
      <div class="todo-progress">
        <div class="todo-progress-bar" :style="{ width: (todos.length ? (todoDone / todos.length) * 100 : 0) + '%' }"></div>
      </div>
      <div class="todo-list">
        <div
          v-for="(t, i) in todos" :key="t.id || i"
          class="todo-item"
          :title="t.status === 'completed' ? $t('chat.todoClickRestore') : $t('chat.todoClickComplete')"
          @click="toggleTodo(t)"
        >
          <span class="todo-icon">{{ t.status === 'completed' ? '☑' : t.status === 'in_progress' ? '◐' : '☐' }}</span>
          <span class="todo-text" :class="{ done: t.status === 'completed' }">{{ t.content }}</span>
        </div>
        <div v-if="!todos.length" class="todo-empty">{{ $t('chat.todoEmpty') }}<br/><span class="todo-empty-hint">{{ $t('chat.todoEmptyHint') }}</span></div>
      </div>
    </div>

    <!-- Risk 双人私聊只读观察侧窗：停靠于会话栏右侧（非遮罩弹窗，支持一键切入 Qt 无痕侧窗） -->
    <RiskPrivateViewModal
      v-if="showRiskPrivate && session.sessionId"
      docked
      :session-id="session.sessionId"
      :run-id="activePrivateRunId"
      :members="activePrivateMembers"
      :live-runs="chat.riskRuns"
      :private-isolation-ready="chat.riskPrivateIsolationReady"
      @select-run="(rid) => { activePrivateRunId = rid }"
      @close="showRiskPrivate = false"
    />

    <!-- 会话设置弹窗 -->
    <SessionSettings
      v-if="showSettings && session.sessionId"
      :session-id="session.sessionId"
      :title="session.currentTitle"
      @close="showSettings = false"
    />
  </div>
</template>

<style scoped>
.chat-mode-select {
  height: 26px;
  padding: 0 8px;
  border-radius: 6px;
  border: 1px solid var(--border);
  background: var(--bg-tertiary, var(--bg-secondary));
  color: var(--text-primary);
  font-size: 12px;
  cursor: pointer;
}
</style>
