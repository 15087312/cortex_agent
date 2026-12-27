import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import { useSessionStore } from './session.js'
import { useWsStore } from '@/ws/store.js'
import { endpoints } from '@/api.js'
import { useI18n } from '@/i18n/init.js'

let _uid = 0
function uid() { return 'm' + (++_uid) }
let _traceSeq = 0
let _streamSeq = 0

// 工具调用记录识别（借鉴 dsh 轨迹：工具/委托等中间步骤从对话流分离到轨迹面板）
function _isToolTrace(text) {
  return /^[a-z_]+: (done|ok|error|→|exit=)/.test(text) ||
    /: done \(\d+ chars\)/.test(text) ||
    /^【(委托|创建主管|主管异常)/.test(text)
}

function _cleanThinking(text) {
  return String(text || '')
    .replace(/^[\s\u{2600}-\u{27BF}\u{1F000}-\u{1FAFF}\u{2B00}-\u{2BFF}]+/u, '')
    .replace(/^(\[[^\]]*\]\s*)+/, '')
    .replace(/[ \t\n\r]+$/, '')
}

// 事件时间（秒）统一解析：数字直接可用；字符串兼容 ISO / 本地时间（NAIVE UTC → 补 Z）。
// `chat_messages.created_at` 与 `session_events.created_at` 同存 naive UTC，可直接比较。
function _tsSec(v) {
  if (typeof v === 'number' && isFinite(v)) return v
  const s = String(v || '').trim()
  if (!s) return 0
  // JS 只认 3 位小数秒：毫秒之后的部分截断
  const norm = s.replace(/(\.\d{3})\d+/, '$1')
  const iso = /([zZ]|[+-]\d{2}:?\d{2})$/.test(norm) ? norm : norm + 'Z'
  const ms = Date.parse(iso)
  return isFinite(ms) ? ms / 1000 : 0
}

function _avatarCls(role) {
  const r = String(role || '').toLowerCase()
  if (r === 'supervisor') return 'avatar-supervisor'
  if (r === 'expert') return 'avatar-expert'
  if (r === 'user') return 'avatar-user'
  return 'avatar-large'
}

export const useChatStore = defineStore('chat', () => {
  const t = useI18n().global.t
  const session = useSessionStore()
  const ws = useWsStore()

  // 角色显示名（随语言设置变化）
  function roleName(role) {
    const r = String(role || '').toLowerCase()
    if (r === 'user') return t('chat.roleUser')
    if (r === 'supervisor') return t('chat.roleSupervisor')
    if (r === 'expert') return t('chat.roleExpert')
    return t('chat.roleOrchestrator')
  }

  const messages = ref([])
  const currentModel = ref('large')
  const streamingIdx = ref(-1)
  // 状态提示（对齐 js chatHint）：'' | '思考中...' | '会话正在处理中，请稍候…'
  const hint = ref('')
  const elapsed = ref(0)
  // 用户主动停止后，忽略后端后续补发的 message（避免"按了停止又冒出回复"）
  const _stopped = ref(false)
  const _lastInput = ref(null)
  // 正在处理的会话 id 集合（多会话并行：每个处理中的会话独立连接、独立状态）
  const _processingSids = ref(new Set())
  // 当前 WS 连接的会话 id 集合（多会话并行连接）
  const _connectedSids = ref(new Set())
  // 正在切换会话/拉取历史中（防止看门狗在历史加载与 WS 握手窗口内误判“连接断开”）
  const switching = ref(false)
  // 当前会话是否处理中（由集合派生，切换会话互不干扰）
  const processing = computed(() => _processingSids.value.has(session.sessionId))
  // 当前会话的处理中 id（null 表示当前会话空闲）
  const processingSid = computed(() => processing.value ? session.sessionId : null)
  // 思考循环在线模型状态（由 thinking_progress 解析）：[{model_id, tier, name, status, status_detail, round, max_turns, supervisor, last_thought}]
  const runners = ref([])
  // ── 会话投影（Phase 4） ──
  // 服务端把派生状态（todos/runners/tokenUsage/contextPressure）作为整值快照推来，
  // 每帧带 seq（与事件日志同一计数器）：前端按 key 覆盖，seq 不大于已应用值就丢弃。
  // 这样重连补发/回放读到的旧快照不会盖掉更新的状态。
  const projections = ref({})      // key → value（最近一次应用的快照）
  const todos = ref([])            // todos 投影
  const tokenUsage = ref(null)     // tokenUsage 投影 {prompt, completion, total, by_tier}
  const contextTokens = ref(0)     // contextPressure 投影（当前上下文占用 token）
  const contextWindowSize = ref(0) // contextPressure 投影（上下文窗口大小）
  const _projSeq = {}              // key → 已应用的最大 seq（非响应式）
  // ── 可应答请求（Phase 4.b） ──
  // 待审批/待回答的整快照（服务端 `session_request` 帧）：刷新/重连后据此重建横幅，
  // 用户在横幅里作答即可继续（以前刷新后横幅直接消失，回合永久挂住）。
  const pendingRequests = ref([])
  const hasPendingRequest = computed(() => pendingRequests.value.length > 0)
  // 过程流：本轮连续思考 + 调度语言（无身份标签），持久化到 DB，会话恢复后重建
  const processFlow = ref([])
  // 过程流面板的模型状态快照（显示"当时"情况，非实时）
  const processSnapshot = ref(null)
  // DSH 式统一轨迹时间线（本轮实时）：技能/思考/工具/完成 按时间排序串成一条线
  const trajectory = ref([])
  // 事件日志回放标记：回放期间不往实时轨迹里塞条目（避免把历史塞进当前轮）
  let _replaying = false
  // 运行轨迹：工具调用/委托等中间步骤（借鉴 dsh，从对话流分离）
  const traces = ref([])
  // 流式正文尾巴（Phase 3）：`chunk` 帧边收边显示，最终 `message` 到达时替换
  const streamTail = ref(null)
  const _thinkingSeen = new Set()
  // 后台会话视图缓存：切换会话时保存运行中/含中途消息的会话现场，并在后台持续接收其 WS 事件
  const _sessionStates = new Map()

  function _saveSessionState(sid) {
    if (!sid) return
    const shouldKeep = (
      _processingSids.value.has(sid)
      || !!streamTail.value?.content
      || !!pendingThinking.value
      || messages.value.some(m => m && m.interim)
    )
    if (!shouldKeep) {
      _sessionStates.delete(sid)
      return
    }
    _sessionStates.set(sid, {
      messages: [...messages.value],
      traces: traces.value.map(tr => ({ ...tr })),
      streamTail: streamTail.value ? { ...streamTail.value } : null,
      pendingThinking: pendingThinking.value,
      processFlow: [...processFlow.value],
      processSnapshot: processSnapshot.value ? { ...processSnapshot.value } : null,
      trajectory: [...trajectory.value],
      runners: [...runners.value],
      elapsed: elapsed.value,
      hint: hint.value,
      streamingIdx: streamingIdx.value,
      stopped: _stopped.value,
      thinkingSeen: new Set(_thinkingSeen),
      historyRows: [..._historyRows],
      historyCursor: _historyCursor,
      historyExhausted: historyExhausted.value,
    })
  }

  function _restoreSessionState(sid) {
    const snap = _sessionStates.get(sid)
    if (!snap) return false
    _sessionStates.delete(sid)
    messages.value = snap.messages
    traces.value = snap.traces
    streamTail.value = snap.streamTail
    pendingThinking.value = snap.pendingThinking
    processFlow.value = snap.processFlow
    processSnapshot.value = snap.processSnapshot
    trajectory.value = snap.trajectory
    runners.value = snap.runners
    elapsed.value = snap.elapsed
    hint.value = _processingSids.value.has(sid) ? (snap.hint || t('chat.thinking')) : ''
    streamingIdx.value = snap.streamingIdx
    _stopped.value = snap.stopped
    _thinkingSeen.clear()
    snap.thinkingSeen.forEach(x => _thinkingSeen.add(x))
    _historyRows = snap.historyRows
    _historyCursor = snap.historyCursor
    historyExhausted.value = snap.historyExhausted
    historyLoading.value = false
    return true
  }

  function dropSessionState(sid) {
    if (!sid) return
    _sessionStates.delete(sid)
  }

  function _bgLastMessageKey(bg) {
    const msgs = bg.messages
    for (let i = msgs.length - 1; i >= 0; i--) {
      const m = msgs[i]
      if (!m || m.kind === 'process') continue
      return m._id || m.id || ''
    }
    return ''
  }

  function _bgCommitStream(bg) {
    const tail = bg.streamTail
    bg.streamTail = null
    const content = (tail?.content || '').trim()
    if (!content) return null
    const msg = {
      _id: uid(),
      role: 'assistant',
      content,
      identity_name: tail.identityName || '',
      interim: true,
    }
    bg.messages.push(msg)
    return msg
  }

  function _bgPersistProcess(bg) {
    if (!bg.processFlow.length && !bg.processSnapshot && !bg.trajectory.length) return
    bg.messages.push({
      _id: uid(),
      kind: 'process',
      role: 'system',
      content: bg.processFlow.join('\n\n'),
      runners: bg.processSnapshot,
      trajectory: bg.trajectory,
      _processOpen: false,
    })
    bg.processFlow = []
    bg.processSnapshot = null
    bg.trajectory = []
    bg.thinkingSeen.clear()
  }

  function _bgFinalize(sid, bg) {
    bg.streamTail = null
    _bgPersistProcess(bg)
    bg.streamingIdx = -1
    bg.hint = ''
    bg.runners = []
    bg.pendingThinking = ''
    _processingSids.value.delete(sid)
  }

  function applyBackgroundEvent(kind, d) {
    const sid = d?.session_id
    if (!sid || sid === session.sessionId) return false
    const bg = _sessionStates.get(sid)
    if (!bg) return false
    if (kind === 'done') {
      const last = bg.trajectory[bg.trajectory.length - 1]
      if (!last || last.kind !== 'done') {
        bg.trajectory.push({ ts: Date.now(), kind: 'done', title: '已完成' })
      }
      _bgFinalize(sid, bg)
      return true
    }
    if (kind === 'error') {
      _bgFinalize(sid, bg)
      return true
    }
    if (kind === 'chunk') {
      if (!bg.stopped) _processingSids.value.add(sid)
      const delta = d?.content || ''
      if (!delta) return true
      const tier = _tierOf(d)
      const turn = Number(d?.data?.turn ?? 0)
      if (!bg.streamTail || (turn && bg.streamTail.turn !== turn)) {
        bg.streamTail = {
          _id: 'sk' + (++_streamSeq),
          role: 'assistant',
          content: '',
          tier: tier || 'large',
          identityName: d?.data?.identity_name || '',
          turn,
        }
      }
      bg.streamTail.content += delta
      if (!bg.streamTail.identityName && d?.data?.identity_name) {
        bg.streamTail.identityName = d.data.identity_name
      }
      return true
    }
    if (kind === 'thinking') {
      if (!bg.stopped) _processingSids.value.add(sid)
      const c = classifyThinking(d)
      if (c.kind === 'delegation') {
        const ident = d.data?.identity_name || ''
        bg.messages.push({
          _id: uid(),
          role: c.tier || 'large',
          kind: 'delegation',
          name: ident || roleName(c.tier),
          tag: c.tag || '委托',
          target: c.target || '',
          avatarCls: _avatarCls(c.tier),
          content: c.text,
          id: '',
        })
      } else if (c.kind === 'expert' && c.entryType === 'response') {
        const ident = d.data?.identity_name || ''
        const text = _cleanThinking(d.content || '')
        if (text) {
          bg.messages.push({
            _id: uid(),
            role: c.tier,
            kind: 'expert',
            name: ident || roleName(c.tier),
            avatarCls: _avatarCls(c.tier),
            content: text,
            id: '',
          })
        }
      } else if (c.kind === 'tool_trace') {
        const line = _cleanThinkingText({ content: c.text })
        if (line && !bg.thinkingSeen.has(line)) {
          bg.thinkingSeen.add(line)
          bg.processFlow.push(line)
        }
      } else if (c.kind === 'thinking') {
        if (String(d?.data?.source || '').toLowerCase() === 'reasoning') {
          if (d?.data?.streaming) {
            const delta = String(d?.content || '')
            if (delta) bg.pendingThinking += delta
          } else {
            const reasoningText = _cleanThinkingText(d)
            if (reasoningText && !bg.thinkingSeen.has(reasoningText)) {
              bg.thinkingSeen.add(reasoningText)
              bg.pendingThinking += (bg.pendingThinking ? '\n\n' : '') + reasoningText
              bg.trajectory.push({ ts: Date.now(), kind: 'thinking', title: reasoningText.slice(0, 200) })
            }
          }
        } else {
          const raw = String(d?.content || '')
          const line = _isToolTrace(raw) ? _cleanThinkingText({ content: raw.slice(0, 200) }) : _cleanThinkingText(d)
          if (line && !bg.thinkingSeen.has(line)) {
            bg.thinkingSeen.add(line)
            bg.processFlow.push(line)
            if (!_isToolTrace(raw)) bg.trajectory.push({ ts: Date.now(), kind: 'thinking', title: line.slice(0, 200) })
          }
        }
      }
      return true
    }
    if (kind === 'tool') {
      if (!bg.stopped) _processingSids.value.add(sid)
      const p = d.data || {}
      if (d.event === 'tool_call') {
        _bgCommitStream(bg)
        if (p.call_id && bg.traces.some(it => it.kind === 'tool' && it.callId === p.call_id)) return true
        const item = {
          _id: 'tr' + (++_traceSeq),
          kind: 'tool',
          callId: p.call_id || '',
          name: p.name || 'tool',
          args: p.args || {},
          status: p.status || 'running',
          durationMs: 0,
          preview: '',
          error: '',
          resultChars: 0,
          view: p.view || null,
          tier: p.tier || '',
          identityName: p.identity_name || '',
          afterKey: p.afterKey !== undefined ? p.afterKey : _bgLastMessageKey(bg),
          time: Date.now(),
        }
        bg.traces.push(item)
        bg.trajectory.push({
          ts: Date.now(), kind: _toolKind(item), title: _toolTitle(item),
          status: item.status, callId: item.callId, durationMs: 0,
          view: item.view, identityName: item.identityName,
        })
      } else if (d.event === 'tool_result') {
        let item = null
        for (let i = bg.traces.length - 1; i >= 0; i--) {
          const it = bg.traces[i]
          if (it.kind !== 'tool') continue
          if (p.call_id ? it.callId === p.call_id : it.status === 'running') { item = it; break }
        }
        if (!item) {
          item = {
            _id: 'tr' + (++_traceSeq),
            kind: 'tool',
            callId: p.call_id || '',
            name: p.name || 'tool',
            args: p.args || {},
            status: p.status || 'ok',
            durationMs: 0,
            preview: '',
            error: '',
            resultChars: 0,
            view: p.view || null,
            tier: p.tier || '',
            identityName: p.identity_name || '',
            afterKey: p.afterKey !== undefined ? p.afterKey : _bgLastMessageKey(bg),
            time: Date.now(),
          }
          bg.traces.push(item)
        }
        item.status = p.status || 'ok'
        item.durationMs = p.duration_ms || 0
        item.preview = p.result_preview || ''
        item.error = p.error || ''
        item.resultChars = p.result_chars || 0
        if (p.view) item.view = p.view
        else if (p.status && p.status !== 'running') item.view = null
        const te = bg.trajectory.find(e => e.callId === item.callId)
        if (te) {
          te.status = item.status
          te.durationMs = item.durationMs
          te.view = item.view
          te.preview = item.preview
          te.error = item.error
        }
      }
      return true
    }
    if (kind === 'message') {
      if (d.msg_type === 'mental' || d.event === 'mental') {
        if (!d.content) return true
        bg.messages.push({ _id: uid(), role: 'system', content: d.content, kind: 'mental', id: '' })
        bg.trajectory.push({ ts: Date.now(), kind: 'thinking', title: String(d.content).trim().slice(0, 200) })
        return true
      }
      if (d.event === 'sticker') {
        const data = d.data || {}
        bg.messages.push({
          _id: uid(), role: 'assistant', kind: 'sticker', content: d.content || '',
          id: data.message_id || '', identity_name: data.identity_name || '',
          sticker: {
            ...(data.sticker || {}),
            id: data.sticker_id || data.sticker?.id || '',
            label: data.label || data.sticker?.label || '',
            emoji: data.emoji || data.sticker?.emoji || '',
            image_url: data.image_url || data.sticker?.image_url || '',
            caption: data.caption || '',
          },
        })
        return true
      }
      if (d.event === 'voice_message') {
        const data = d.data || {}
        bg.messages.push({
          _id: uid(), role: 'assistant', kind: 'voice', content: d.content || '',
          id: data.message_id || '', identity_name: data.identity_name || '',
          audioUrl: data.audio_url || '', voiceText: data.text || '',
        })
        return true
      }
      bg.streamTail = null
      if (bg.stopped) return true
      const content = d.content || ''
      if (content) {
        const m = d.data?.meta || {}
        const sessionMemory = m.conversation_history || bg.messages
          .filter(x => x.role === 'user' || x.role === 'assistant')
          .slice(-6)
          .map(x => `[${x.role === 'user' ? 'user' : 'assistant'}]: ${(x.content || '').slice(0, 200)}`)
          .join('\n')
        const thinkText = bg.pendingThinking
        bg.pendingThinking = ''
        bg.messages.push({
          _id: uid(),
          role: 'assistant',
          content,
          id: d.data?.message_id || '',
          identity_name: d.data?.identity_name || '',
          typing: false,
          error: ['[思考失败]', '[模型调用失败]', '[工具调用达到上限', '[安全拦截]', '[安全审查拦截]', '[系统通知]'].some(p => content.startsWith(p)),
          thinking: thinkText,
          meta: {
            innerMonologue: m.inner_monologue || '',
            eventMemory: m.event_memory || '',
            sessionMemory,
          },
        })
      } else {
        _bgFinalize(sid, bg)
      }
      return true
    }
    if (kind === 'status') {
      if (!bg.stopped) _processingSids.value.add(sid)
      bg.elapsed = d.data?.elapsed_s || 0
      bg.runners = _flattenRunners(d.data)
      bg.processSnapshot = {
        large_model: d.data?.large_model || null,
        active_supervisors: d.data?.active_supervisors || [],
        active_experts: d.data?.active_experts || [],
        context_tokens: d.data?.context_tokens || 0,
        context_window_size: d.data?.context_window_size || 0,
      }
      return true
    }
    if (kind === 'ack' && d.data?.message_id) {
      const last = bg.messages[bg.messages.length - 1]
      if (last && last.role === 'user' && !last.id) last.id = d.data.message_id
      return true
    }
    if (kind === 'skill') {
      const p = d.data || {}
      const unload = d.event === 'skill_unloaded'
      const name = p.name || p.skill_id || ''
      if (name) {
        bg.trajectory.push({
          ts: Date.now(), kind: 'skill',
          title: (unload ? '停用技能 ' : '加载技能 ') + name,
          phase: p.phase || (unload ? 'done' : 'start'),
          skillId: p.skill_id || '',
        })
      }
      return true
    }
    return false
  }

  // ── Risk 模式多轮协作进度状态（P4.2） ──
  const riskRuns = ref([])
  const riskPrivateIsolationReady = ref(false)
  const _riskEventIds = new Set()

  function resetRiskRuns() {
    riskRuns.value = []
    _riskEventIds.clear()
  }

  function _ensureRiskRun(runId, sessionId) {
    let run = riskRuns.value.find(r => r.runId === runId)
    if (!run) {
      run = {
        runId,
        sessionId: sessionId || session.sessionId || '',
        state: 'starting',
        targetRounds: 0,
        completedRounds: 0,
        currentRound: 0,
        roundPolicy: 'fixed',
        currentQuestion: '',
        members: [],
        recallCount: 0,
        completedTasks: 0,
        pendingTasks: 0,
        callsUsed: 0,
        maxModelCalls: 0,
        tokensUsed: 0,
        maxTotalTokens: 0,
        stopReason: '',
        finalMessageId: '',
        privateExchanges: 0,
      }
      riskRuns.value.push(run)
    }
    return run
  }

  function _extractRecallCount(recallStats) {
    if (!recallStats || typeof recallStats !== 'object') return 0
    const totals = recallStats.totals
    if (totals && typeof totals === 'object' && totals.items_returned != null) {
      return Number(totals.items_returned) || 0
    }
    return Number(recallStats.total_injected ?? recallStats.injected ?? recallStats.count ?? 0) || 0
  }

  function _applyRiskUsage(run, usage) {
    if (!usage || typeof usage !== 'object') return
    const usedCalls = usage.used_calls ?? usage.calls_used
    if (usedCalls != null) run.callsUsed = Number(usedCalls) || 0
    if (usage.max_model_calls != null) run.maxModelCalls = Number(usage.max_model_calls) || 0
    const usedTokens = usage.used_tokens ?? usage.tokens_used
    if (usedTokens != null) run.tokensUsed = Number(usedTokens) || 0
    if (usage.max_total_tokens != null) run.maxTotalTokens = Number(usage.max_total_tokens) || 0
  }

  function applyRiskEvent(ev) {
    if (!ev || !ev.run_id) return false
    if (ev.event_id) {
      if (_riskEventIds.has(ev.event_id)) return false
      _riskEventIds.add(ev.event_id)
    }
    const run = _ensureRiskRun(ev.run_id, ev.session_id)
    const d = ev.data || {}
    const event = String(ev.event || '')
    const roundNo = Number(ev.round_no || 0)

    if (event === 'run.started') {
      run.state = 'discussing'
      run.targetRounds = Number(d.target_rounds || run.targetRounds || 0)
      run.roundPolicy = d.round_policy || run.roundPolicy
      if (Array.isArray(d.supervisors)) {
        run.members = d.supervisors.map((name, idx) => ({
          id: 'sup_' + idx,
          name: String(name),
          status: 'idle',
        }))
        run.pendingTasks = run.members.length
      }
      if (d.recall_count != null) run.recallCount = Number(d.recall_count) || 0
      if (d.private_isolation_ready != null) {
        riskPrivateIsolationReady.value = Boolean(d.private_isolation_ready)
      }
    } else if (event === 'round.opened') {
      run.state = 'discussing'
      if (roundNo > 0) run.currentRound = roundNo
      if (d.question) run.currentQuestion = String(d.question)
      run.pendingTasks = run.members.length
      for (const m of run.members) m.status = 'working'
    } else if (event === 'board.posted') {
      if (d.kind === 'report') {
        const sender = String(d.sender_name || '')
        const m = run.members.find(x => x.name === sender)
        if (m) m.status = 'reporting'
        run.completedTasks += 1
        if (run.pendingTasks > 0) run.pendingTasks -= 1
      }
    } else if (event === 'private.exchanged') {
      const pairKey = String(d.thread_id || d.pair || '_default')
      const nextCount = Number(d.exchanges_completed ?? 0) || 0
      if (!run._privatePairCounts || typeof run._privatePairCounts !== 'object') {
        run._privatePairCounts = {}
      }
      const prev = Number(run._privatePairCounts[pairKey] || 0)
      run._privatePairCounts[pairKey] = nextCount > 0 ? Math.max(prev, nextCount) : prev + 1
      run.privateExchanges = Object.values(run._privatePairCounts).reduce((a, b) => a + (Number(b) || 0), 0)
    } else if (event === 'round.reviewed') {
      run.state = d.continue ? 'discussing' : 'finalizing'
      if (d.completed_rounds != null) run.completedRounds = Number(d.completed_rounds) || 0
      if (Array.isArray(d.missing_members)) {
        for (const mid of d.missing_members) {
          const m = run.members.find(x => x.id === mid || x.name === mid)
          if (m) m.status = 'missing'
        }
      }
      for (const m of run.members) {
        if (m.status === 'reporting' || m.status === 'working') m.status = 'done'
      }
    } else if (event === 'budget.updated') {
      _applyRiskUsage(run, d)
    } else if (event === 'run.finished') {
      run.stopping = false
      run.state = String(d.state || 'completed')
      run.stopReason = String(d.stop_reason || '')
      if (d.completed_rounds != null) run.completedRounds = Number(d.completed_rounds) || 0
      if (d.final_message_id) run.finalMessageId = String(d.final_message_id)
      run.pendingTasks = 0
      for (const m of run.members) {
        if (m.status === 'working' || m.status === 'reporting') m.status = 'done'
      }
      _applyRiskUsage(run, d.usage)
    }
    return true
  }

  function stopRiskRun(runId) {
    if (!runId) return
    const run = riskRuns.value.find(r => r.runId === runId)
    if (run && ['starting', 'discussing', 'reviewing', 'finalizing', 'running'].includes(run.state)) {
      if (run.stopping) return
      run.stopping = true
      _sendWithRetry({ type: 'stop', run_id: runId })
      run.stopReason = run.stopReason || 'stopping'
    }
  }

  async function loadRiskRuns(sid) {
    if (!sid) return
    try {
      const cfgRes = await endpoints.riskConfig()
      if (session.sessionId && session.sessionId !== sid) return
      riskPrivateIsolationReady.value = Boolean(cfgRes?.data?.capabilities?.private_isolation_ready)
    } catch {
      if (!session.sessionId || session.sessionId === sid) {
        riskPrivateIsolationReady.value = false
      }
    }
    let items = []
    try {
      const r = await endpoints.riskRuns(sid, 20)
      if (session.sessionId && session.sessionId !== sid) return
      items = Array.isArray(r?.data?.items) ? r.data.items : []
    } catch {
      return
    }
    const activeStates = new Set(['starting', 'discussing', 'reviewing', 'finalizing', 'running'])
    // 按时间正序展示（后端按 created_at desc 返回）
    const ordered = items.slice().reverse()
    for (const raw of ordered) {
      if (!raw?.run_id) continue
      const existing = riskRuns.value.find(x => x.runId === raw.run_id)
      const rawState = String(raw.state || 'completed')
      // 仅当内存与后端都处于活跃态时保留实时进度；若后端已进入终态，必须覆盖以免断线完成的任务一直显示讨论中
      if (existing && activeStates.has(existing.state) && activeStates.has(rawState)) continue
      const usage = raw.usage || {}
      const recallTotal = _extractRecallCount(raw.recall_stats)
      const usedCalls = usage.used_calls ?? usage.calls_used ?? 0
      const usedTokens = usage.used_tokens ?? usage.tokens_used ?? 0
      const mapped = {
        runId: raw.run_id,
        sessionId: raw.session_id || sid,
        state: rawState,
        stopping: false,
        targetRounds: Number(raw.target_rounds || 0),
        completedRounds: Number(raw.completed_rounds || 0),
        currentRound: Number(raw.completed_rounds || raw.attempted_rounds || 0),
        roundPolicy: raw.round_policy || 'fixed',
        currentQuestion: '',
        members: existing?.members || [],
        recallCount: recallTotal || existing?.recallCount || 0,
        completedTasks: existing?.completedTasks || Number(raw.completed_rounds || 0),
        pendingTasks: 0,
        callsUsed: Number(usedCalls) || 0,
        maxModelCalls: Number(usage.max_model_calls || 0),
        tokensUsed: Number(usedTokens) || 0,
        maxTotalTokens: Number(usage.max_total_tokens || 0),
        stopReason: String(raw.stop_reason || ''),
        finalMessageId: String(raw.final_message_id || ''),
        privateExchanges: existing?.privateExchanges || 0,
        fromHistory: true,
      }
      if (existing) Object.assign(existing, mapped)
      else riskRuns.value.push(mapped)
    }
  }

  // ── 历史分页（上滑加载更早消息） ──
  // 首屏只取最近 HISTORY_PAGE_SIZE 条；用户在顶部继续上滑时，用最旧一行的 id
  // 作为 before_id 向 DB 再取一页（严格更早），而不是把「最多 100 条」写死在前端。
  const HISTORY_PAGE_SIZE = 100
  const historyExhausted = ref(true)   // true = 没有更早消息 / 尚未进入会话
  const historyLoading = ref(false)
  const hasMoreHistory = computed(() =>
    !!session.sessionId && !historyExhausted.value
  )
  let _historyRows = []                // 已加载的原始消息行（正序，含 thought/process）
  let _historyCursor = ''              // 已加载最旧一行的 id（下一页的 before_id）

  function _tierOf(d) {
    return String(d.data?.tier || d.data?.dialog_tier || d.tier || '').toLowerCase()
  }

  // 主管/专家的实际输出 → 每次创建新气泡（同身份多次发言不合并）
  // 该身份的推理/工具轨迹统一进过程流（见 §101），气泡只承载最终回复
  function addExpertMessage(d) {
    const tier = _tierOf(d)
    if (tier !== 'supervisor' && tier !== 'expert') return
    const ident = d.data?.identity_name || ''
    messages.value.push({
      _id: uid(),
      role: tier,
      kind: 'expert',
      name: ident || roleName(tier),
      avatarCls: tier === 'supervisor' ? 'avatar-supervisor' : 'avatar-expert',
      content: d.content || '',
      id: '',
    })
  }

  function _resetViewState() {
    session.sessionId = null
    session.currentTitle = t('chat.newSession')
    const prevById = new Map()
    for (const m of messages.value) {
      if (m && m.id && m._id) prevById.set(m.id, m._id)
    }
    const _stableUid = (rowId) => (rowId && prevById.get(rowId)) || uid()

    messages.value = []
    hint.value = ''
    elapsed.value = 0
    streamingIdx.value = -1
    _stopped.value = false
    _lastInput.value = null
    runners.value = []
    traces.value = []
    streamTail.value = null
    processFlow.value = []
    processSnapshot.value = null
    trajectory.value = []
    pendingThinking.value = ''
    resetProjections()
    resetPending()
    resetRiskRuns()
    _thinkingSeen.clear()
    _historyRows = []
    _historyCursor = ''
    historyExhausted.value = true
    historyLoading.value = false
    ws.reset()
  }

  // 新会话/首次进入时也要拉取私聊隔离能力：否则仅 switchToSession 会拉取，
  // 新会话实时跑 Risk 时按钮永远灰且误报「私聊隔离未就绪」。
  async function refreshRiskCapabilities() {
    try {
      const cfgRes = await endpoints.riskConfig()
      const cap = cfgRes?.data?.capabilities
      if (cap && cap.private_isolation_ready != null) {
        riskPrivateIsolationReady.value = Boolean(cap.private_isolation_ready)
      }
    } catch {
      // 静默回退：保留当前值，由 run.started 事件或切换会话时的 loadRiskRuns 校正
    }
  }

  async function init() {
    // 页面初次挂载初始化：断开旧 WS、重置全部会话状态
    try { ws.wsClient.disconnectAll() } catch {}
    _processingSids.value = new Set()
    _connectedSids.value = new Set()
    _sessionStates.clear()
    _resetViewState()
    refreshRiskCapabilities()
  }

  async function startNewSession() {
    // 新建并行会话：先保存运行中会话现场，再清空当前视图，保留后台运行中会话的 WS 连接与 _processingSids，
    // 这样多个会话可同时运行，切回运行中会话时停止按钮、中途消息与流式推送都保持正常。
    _saveSessionState(session.sessionId)
    _resetViewState()
    refreshRiskCapabilities()
  }

  async function switchToSession(sid) {
    switching.value = true
    try {
      const prevSid = session.sessionId
      if (prevSid && prevSid !== sid) {
        _saveSessionState(prevSid)
      }
      session.switchSession(sid)
      const prevById = new Map()
    for (const m of messages.value) {
      if (m && m.id && m._id) prevById.set(m.id, m._id)
    }
    const _stableUid = (rowId) => (rowId && prevById.get(rowId)) || uid()

      // 清空模型状态：避免显示旧会话的思考循环与残留深度思考
      runners.value = []
      resetProjections()
      resetPending()
      resetRiskRuns()

      // 若切回的是后台运行中/含中途消息的会话，直接恢复实时现场，不丢流式尾巴、思考与中途消息
      if (_restoreSessionState(sid)) {
        ws.reset()
        await loadProjections(sid)
        if (session.sessionId !== sid) return
        await loadRiskRuns(sid)
        if (session.sessionId !== sid) return
        _connectedSids.value.add(sid)
        try {
          await Promise.race([ws.wsClient.connect(sid), new Promise(r => setTimeout(r, 8000))])
        } catch {}
        return
      }

      messages.value = []
      pendingThinking.value = ''
      streamTail.value = null
      traces.value = []
      processFlow.value = []
      processSnapshot.value = null
      trajectory.value = []
      _thinkingSeen.clear()
      elapsed.value = 0
      streamingIdx.value = -1
      // 处理状态按会话隔离（_processingSids 集合），切换会话不重置其他会话的处理状态
      _stopped.value = false
      hint.value = _processingSids.value.has(sid) ? t('chat.thinking') : ''
      // 上一会话的分页请求即使还在路上，回来后也会因 sid 不匹配被丢弃
      historyLoading.value = false
      historyExhausted.value = true
      _historyRows = []
      _historyCursor = ''
      // 双源加载：优先 /stream 消息，空则回退 /management dialog
      let msgs = []
      let usedFallback = false
      try {
        const r = await endpoints.sessionMessages(sid, HISTORY_PAGE_SIZE)
        msgs = (r.data && Array.isArray(r.data)) ? r.data : (r.data?.messages || [])
      } catch {}
      if (msgs.length === 0) {
        try {
          const r2 = await endpoints.sessionDialog(sid, 100)
          const dialog = (r2.data?.dialog || []).map(d => ({
            role: d.role || d.sender || 'assistant',
            content: d.content || d.text || '',
            created_at: d.timestamp || d.time,
          }))
          if (dialog.length) {
            msgs = dialog
            usedFallback = true
          }
        } catch {}
      }
      if (session.sessionId !== sid) return
      // ── 统一重放：持久化消息用同一 classifyThinking 分类（保证与运行时规则唯一） ──
      traces.value = []
      streamTail.value = null
      processSnapshot.value = null
      trajectory.value = []
      // 历史分页状态：_historyRows 是「已加载的原始行」，_historyCursor 指向其中最早的一条。
      _historyRows = msgs
      _historyCursor = msgs[0]?.id || ''
      // 恰好一页时不确定后面还有没有：保留入口，下一次请求返回空再判定到头
      historyExhausted.value = usedFallback || msgs.length < HISTORY_PAGE_SIZE
      const userAnchors = _applyHistoryRows(msgs)
      // 末尾仍未挂出的思考 → 丢弃（与运行时 consumeThinking 未消费一致）
      const found = session.sessions.find(x => x.session_id === sid)
      session.currentTitle = found?.title || found?.name || (sid.slice(0, 12) + '...')
      // 工具轨迹从事件日志回放（与运行时同一套 addToolCall/addToolResult）
      await replayToolEvents(sid, 500, userAnchors)
      if (session.sessionId !== sid) return
      // 派生状态从投影读回（todos/上下文占用/token 用量）；实时帧到达后按 seq 覆盖
      await loadProjections(sid)
      if (session.sessionId !== sid) return
      // 历史 Risk 运行记录与隔离能力状态回放（失败静默，不影响普通会话）
      await loadRiskRuns(sid)
      if (session.sessionId !== sid) return
      ws.reset()
      streamingIdx.value = -1
      // 多会话并行：始终连接目标会话（处理中的其他会话连接保留，互不干扰）
      _connectedSids.value.add(sid)
      try {
        await Promise.race([ws.wsClient.connect(sid), new Promise(r => setTimeout(r, 8000))])
      } catch {}
    } finally {
      if (session.sessionId === sid) switching.value = false
    }
  }

  // 把「持久化消息行」重建为界面消息（首屏与上滑分页共用同一套分类规则）。
  // 返回用户消息锚点（工具轨迹回放定位用）。
  // preserveLive=true：加载更早历史时保留尚未落库/不在本次行集里的实时消息与过程流，
  // 不能因为「重建历史」把正在进行的回复吞掉。
  function _applyHistoryRows(rows, preserveLive = false) {
    const knownIds = new Set((rows || []).map(r => r.id).filter(Boolean))
    const liveMsgs = preserveLive
      ? messages.value.filter(m => !m.id || !knownIds.has(m.id))
      : []
    const liveFlow = preserveLive ? [...processFlow.value] : []
    const liveThinking = preserveLive ? pendingThinking.value : ''

    const prevById = new Map()
    for (const m of messages.value) {
      if (m && m.id && m._id) prevById.set(m.id, m._id)
    }
    const _stableUid = (rowId) => (rowId && prevById.get(rowId)) || uid()

    messages.value = []
    processFlow.value = []
    pendingThinking.value = ''
    _thinkingSeen.clear()

    // 若会话中已有 role=process 聚合记录（新格式），则跳过逐条 thought 折叠（避免重复）
    const hasProcessAgg = (rows || []).some(m => m.role === 'process')
    // 用户消息 = 回放定位锚点（老会话没有 user_message 事件时按时间回退）
    const userAnchors = []  // [{ key, ts }]
    let pendingLargeThinking = ''
    // 老数据 assistant 消息没有 identity_name：用同轮大模型思考的身份回填，
    // 避免切人设后历史发言者统一回退成「总指挥」
    let lastLargeIdentity = ''
    for (const d of (rows || [])) {
      const tier = d.tier || ''
      // 心理活动 → 独立心理活动框（与运行时 mental 事件一致）
      if (d.role === 'mental') {
        messages.value.push({
          _id: _stableUid(d.id),
          kind: 'mental',
          role: 'system',
          content: d.content || '',
          id: d.id || '',
        })
        continue
      }
      // 过程流快照（role=process，后端持久化的连续思考+调度+模型状态） → 渲染为过程面板消息
      if (d.role === 'process') {
        messages.value.push({
          _id: _stableUid(d.id),
          kind: 'process',
          role: 'system',
          content: d.content || '',
          runners: d.metadata?.runners || null,
          _processOpen: false,
          id: d.id || '',
        })
        continue
      }
      // 思考/对话步骤 → 用统一 classifyThinking 分类（与运行时同一套规则）
      if (d.role === 'thought') {
        const ident = d.identity_name || d.metadata?.identity_name || ''
        const evt = {
          content: d.content || '',
          data: {
            tier,
            dialog_tier: tier,
            identity_name: ident,
            // 必须还原 entry_type：否则主管/专家最终回复会被当成过程推理吞掉（§91/§101）
            entry_type: d.entry_type || d.metadata?.entry_type || '',
            // reasoning 思考优先于过程流聚合恢复，刷新后仍显示深度思考块
            source: d.metadata?.source || d.source || '',
          },
        }
        const c = classifyThinking(evt)
        if (c.kind === 'skip' || c.kind === 'approval' || c.kind === 'intent') continue
        if (c.kind === 'interim') {
          if (c.text) {
            messages.value.push({
              _id: _stableUid(d.id),
              role: 'assistant',
              content: c.text,
              id: d.id || '',
              identity_name: ident || lastLargeIdentity,
              interim: true,
            })
          }
          continue
        }
        if (c.kind === 'delegation') {
          messages.value.push({
            _id: _stableUid(d.id),
            role: c.tier || 'large',
            kind: 'delegation',
            name: ident || roleName(c.tier),
            tag: c.tag || '委托',
            target: c.target || '',
            avatarCls: _avatarCls(c.tier),
            content: c.text,
            id: d.id || '',
          })
          continue
        }
        if (c.kind === 'tool_trace') {
          // 过程流聚合已包含工具/委托步骤 → 不再重复；否则与运行时 dispatchThinking 同款进过程流
          if (!hasProcessAgg) addProcessStep(c.text)
          continue
        }
        if (c.kind === 'expert') {
          // 每次输出独立气泡（同身份多次输出不合并）；推理/工具轨迹统一在过程流
          messages.value.push({
            _id: _stableUid(d.id),
            role: c.tier,
            kind: 'expert',
            name: ident || roleName(c.tier),
            avatarCls: _avatarCls(c.tier),
            content: c.text,
            id: d.id || '',
          })
          continue
        }
        if (c.kind === 'thinking') {
          // 大模型的思考身份 = 本轮回复者；记录供无 identity_name 的老 assistant 消息回填
          if (ident && (tier === 'large' || !tier)) lastLargeIdentity = ident
          if (c.tier === 'supervisor' || c.tier === 'expert') {
            // 主管/专家推理 = 过程内容 → 过程流（运行时 addThinkingStep 同款，不挂气泡思考区）
            if (!hasProcessAgg) addProcessStep(c.text)
            continue
          }
          // 过程流聚合会包含普通思考；但 reasoning 是模型真实深度思考，仍要挂到最终回复
          if (hasProcessAgg && c.source !== 'reasoning') continue
          if (c.text) pendingLargeThinking += (pendingLargeThinking ? '\n\n' : '') + c.text
          continue
        }
        continue
      }
      // 普通消息（user / assistant 终稿）
      let role = (d.role === 'user') ? 'user' : (d.role || 'large')
      if (!d.role) {
        if (tier === 'supervisor') role = 'supervisor'
        else if (tier === 'expert') role = 'expert'
        else if (tier === 'large') role = 'large'
      }
      const msg = {
        _id: _stableUid(d.id),
        role,
        content: d.content || d.text || '',
        id: d.id || '',
        identity_name: d.metadata?.identity_name || (role === 'user' ? '' : lastLargeIdentity),
      }
      if (d.metadata?.kind === 'sticker' || d.metadata?.sticker) {
        msg.kind = 'sticker'
        msg.sticker = d.metadata?.sticker || null
      } else if (d.metadata?.kind === 'voice' || d.metadata?.voice) {
        const v = d.metadata?.voice || {}
        msg.kind = 'voice'
        msg.audioUrl = v.audio_url || ''
        msg.voiceText = v.text || ''
      }
      const images = Array.isArray(d.images)
        ? d.images
        : (Array.isArray(d.metadata?.images) ? d.metadata.images : null)
      const files = Array.isArray(d.files)
        ? d.files
        : (Array.isArray(d.metadata?.files) ? d.metadata.files : null)
      if (images && images.length) msg.images = images
      if (files && files.length) msg.files = files
      if (role === 'user') userAnchors.push({ key: msg.id || msg._id, ts: _tsSec(d.created_at) })
      // 大模型回复：把累积的思考挂到该回复的思考区（与运行时 addMessage thinking 一致）
      if ((role === 'large' || role === 'assistant') && pendingLargeThinking) {
        msg.thinking = pendingLargeThinking
        pendingLargeThinking = ''
      }
      messages.value.push(msg)
    }
    // 末尾仍未挂出的思考 → 丢弃（与运行时 consumeThinking 未消费一致）

    if (preserveLive) {
      // 历史步骤已按时间顺序重建；本轮实时步骤追加到末尾（按文本去重）
      for (const line of liveFlow) {
        if (!line || _thinkingSeen.has(line)) continue
        _thinkingSeen.add(line)
        processFlow.value.push(line)
      }
      if (liveThinking) pendingThinking.value = liveThinking
      if (liveMsgs.length) messages.value.push(...liveMsgs)
    }
    return userAnchors
  }

  // 上滑加载更早一页：用最旧一行的 id 作为游标（比 offset 稳定，实时新增消息不会造成重复/漏条）。
  // 返回本次新渲染出的界面消息条数，供页面把分批渲染窗口一起扩大。
  async function loadOlderHistory() {
    const sid = session.sessionId
    if (!sid || historyLoading.value || historyExhausted.value) return 0
    historyLoading.value = true
    try {
      const r = await endpoints.sessionMessages(sid, HISTORY_PAGE_SIZE, _historyCursor || undefined)
      if (session.sessionId !== sid) return 0
      const older = (r.data && Array.isArray(r.data)) ? r.data : (r.data?.messages || [])
      if (!older.length) {
        historyExhausted.value = true
        return 0
      }
      if (older.length < HISTORY_PAGE_SIZE) historyExhausted.value = true
      // 游标是严格小于，理论上不会重叠；仍按 id 兜底去重，避免边界删除/插入导致重复气泡
      const known = new Set(_historyRows.map(m => m.id).filter(Boolean))
      const fresh = older.filter(m => !m.id || !known.has(m.id))
      if (!fresh.length) {
        historyExhausted.value = true
        return 0
      }
      _historyRows = [...fresh, ..._historyRows]
      _historyCursor = older[0]?.id || _historyCursor
      const beforeCount = messages.value.length
      const anchors = _applyHistoryRows(_historyRows, true)
      // 更早页里的用户消息会成为新锚点 → 重放工具事件，把老工具卡片挂回原位
      await replayToolEvents(sid, 500, anchors)
      return Math.max(0, messages.value.length - beforeCount)
    } catch {
      return 0
    } finally {
      if (session.sessionId === sid) historyLoading.value = false
    }
  }

  // 测试/内部辅助：标记指定会话为处理中（并行会话集合操作）
  function markProcessing(sid, on = true) {
    if (!sid) return
    if (on) _processingSids.value.add(sid)
    else _processingSids.value.delete(sid)
  }

  function addMessage(msg) {
    messages.value.push({ _id: uid(), ...msg })
  }

  // ── 思考步骤：累积到当前轮回复的思考区（折叠在回复框内，不独立成消息） ──
  const pendingThinking = ref('')
  function _stripReplyText(raw) {
    // 后端"思考控制/思考结束：{result_summary}"段的 summary 就是最终回复本身，
    // 那不是思考过程——从思考区剔除，避免与正式回复重复
    return String(raw)
      .replace(/思考结束[：:，,]?\s*[\s\S]*$/i, '')
      .replace(/【思考控制】[；;，,\s]*$/i, '')
      .trim()
  }

  function _cleanThinkingText(d) {
    // 去掉身份标签（【总指挥】【主管】【专家】等）与 "思考："/"【思考】" 前缀，还原纯思考内容。
    // 保留结构性前缀（【委托】【创建主管】等）以继续匹配工具/委托分类。
    return _stripReplyText(_cleanThinking(String(d?.content || '')))
      .replace(/^【思考】\s*/, '')
      .replace(/^【[^】]*(总指挥|主管|专家|orchestrator|supervisor|expert)[^】]*】\s*/i, '')
      .replace(/^思考[：:]\s*/, '')
      .trim()
  }

  function addThinkingStep(d) {
    // DeepSeek reasoning 优先处理：它是模型真实思考，不能先被工具轨迹规则误判。
    if (String(d?.data?.source || '').toLowerCase() === 'reasoning') {
      // 流式 reasoning：逐段原样拼接，不能按整段清洗/加空行，否则每个 token 都会单独成段
      if (d?.data?.streaming) {
        const delta = String(d?.content || '')
        if (delta) pendingThinking.value += delta
        return
      }
      const reasoningText = _cleanThinkingText(d)
      if (!reasoningText) return
      if (_thinkingSeen.has(reasoningText)) return
      _thinkingSeen.add(reasoningText)
      pendingThinking.value += (pendingThinking.value ? '\n\n' : '') + reasoningText
      _pushTrajectory({ ts: Date.now(), kind: 'thinking', title: reasoningText.slice(0, 200) })
      return
    }
    const treeRaw = String(d?.content || '')
    const isTrace = _isToolTrace(treeRaw)
    // 工具/委托等中间步骤 → 过程流（结构化轨迹由 addToolCall/addToolResult 提供）
    if (isTrace) {
      addProcessStep(treeRaw.slice(0, 200))
      return
    }
    const text = _cleanThinkingText(d)
    if (!text) return
    // 主管/专家的推理 → 过程流（不混入总思考区）
    const tier = _tierOf(d)
    if (tier === 'supervisor' || tier === 'expert') {
      addProcessStep(text)
      _pushTrajectory({ ts: Date.now(), kind: 'thinking', title: text.slice(0, 200) })
      return
    }
    // 大模型连续思考/调度语言 → 过程流
    addProcessStep(text)
    _pushTrajectory({ ts: Date.now(), kind: 'thinking', title: text.slice(0, 200) })
  }

  // 去重：流式增量可能重复推送相同片段（用 Set 精确匹配，不用 includes 子串）
  function addProcessStep(text) {
    const line = _cleanThinkingText({ content: text })
    if (!line) return
    if (_thinkingSeen.has(line)) return
    _thinkingSeen.add(line)
    processFlow.value.push(line)
  }

  function consumeThinking() {
    const t = pendingThinking.value
    pendingThinking.value = ''
    return t
  }

  function clearStream() {
    streamTail.value = null
  }

  // 工具调用前模型说出的正文：落成一条普通助手消息后再接工具卡片，
  // 避免 _onTool 直接 clearStream 把这段说明丢掉。
  function commitStreamAsMessage() {
    const tail = streamTail.value
    streamTail.value = null
    const content = (tail?.content || '').trim()
    if (!content) return null
    const msg = {
      _id: uid(),
      role: 'assistant',
      content,
      identity_name: tail.identityName || '',
      interim: true,
    }
    messages.value.push(msg)
    return msg
  }

  // 流式正文增量：同一次生成（turn 相同）累加到同一个尾巴；换轮/新任务则重置
  function appendStreamChunk(d) {
    const delta = d?.content || ''
    if (!delta) return
    const tier = _tierOf(d)
    const turn = Number(d?.data?.turn ?? 0)
    const tail = streamTail.value
    if (!tail || (turn && tail.turn !== turn)) {
      streamTail.value = {
        _id: 'sk' + (++_streamSeq),
        role: 'assistant',
        content: '',
        tier: tier || 'large',
        identityName: d?.data?.identity_name || '',
        turn,
      }
    }
    streamTail.value.content += delta
    if (!streamTail.value.identityName && d?.data?.identity_name) {
      streamTail.value.identityName = d.data.identity_name
    }
  }

  function finalizeStream(content) {
    clearStream()
    const idx = streamingIdx.value
    if (idx >= 0 && messages.value[idx]) {
      const final = content || messages.value[idx].content
      messages.value[idx] = { ...messages.value[idx], content: final }
    }
    streamingIdx.value = -1
    // 本轮结束 → 将过程流固化为一条会话消息（持久化，刷新后仍恢复）
    _persistLiveProcess()
    // 仅清理当前会话的处理状态（其他会话的处理状态保留，互不干扰）
    _processingSids.value.delete(session.sessionId)
    hint.value = ''
    if (!processing.value) runners.value = []
    pendingThinking.value = ''  // 清理残留思考（未合并到回复时丢弃）
  }

  // 按会话完成清理（后端 done 事件携带 session_id，切走后仍可精确清理对应会话）
  function finalizeSession(sid, { dropCache = false } = {}) {
    if (!sid) return
    if (dropCache) {
      _sessionStates.delete(sid)
      _processingSids.value.delete(sid)
      if (sid === session.sessionId) {
        clearStream()
        streamingIdx.value = -1
        hint.value = ''
        runners.value = []
        pendingThinking.value = ''
      }
      return
    }
    const bg = _sessionStates.get(sid)
    if (bg) {
      const last = bg.trajectory[bg.trajectory.length - 1]
      if (!last || last.kind !== 'done') {
        bg.trajectory.push({ ts: Date.now(), kind: 'done', title: '已完成' })
      }
      _bgFinalize(sid, bg)
      return
    }
    _processingSids.value.delete(sid)
    if (sid === session.sessionId) {
      clearStream()
      _persistLiveProcess()
      streamingIdx.value = -1
      hint.value = ''
      runners.value = []
      pendingThinking.value = ''
    }
  }

  // 将本轮累积的过程流固化为消息（有内容或快照才固化）；固化后清空待发缓冲
  function _persistLiveProcess() {
    const flow = processFlow.value || []
    const snap = processSnapshot.value
    const traj = trajectory.value || []
    if (!flow.length && !snap && !traj.length) return
    messages.value.push({
      _id: uid(),
      kind: 'process',
      role: 'system',
      content: flow.join('\n\n'),
      runners: snap,
      trajectory: traj,
      _processOpen: false,
    })
    processFlow.value = []
    processSnapshot.value = null
    trajectory.value = []
    _thinkingSeen.clear()
  }

  async function _ensureConnected(targetSid = '') {
    const sid = targetSid || session.sessionId
    if (!sid) return false
    if (ws.wsClient.isConnected(sid)) return true
    // 多会话并行：确保当前会话有独立连接（其他会话连接保留）
    _connectedSids.value.add(sid)
    try {
      await Promise.race([ws.wsClient.connect(sid), new Promise(r => setTimeout(r, 8000))])
    } catch {}
    return ws.wsClient.isConnected(sid)
  }

  // 发送前确保连接就绪；失败则最多等待 ~8s 重试（对齐 js/pages/chat.js sendMessage）
  async function _sendWithRetry(payload, targetSid = '') {
    const sid = targetSid || session.sessionId
    if (!sid) return false
    for (let w = 0; w < 8; w++) {
      if (ws.wsClient.send(sid, payload)) return true
      await new Promise(r => setTimeout(r, 1000))
    }
    return false
  }

  function _newClientRequestId() {
    try {
      if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
        return 'req_' + crypto.randomUUID()
      }
    } catch {}
    return 'req_' + Date.now().toString(36) + '_' + Math.random().toString(36).slice(2, 10)
  }

  async function sendMessage(content, attachments, webSearch = false, skillId = '') {
    if (!session.sessionId) {
      await session.createSession()
    }
    const sid = session.sessionId
    if (!sid) return false
    _stopped.value = false
    const clientRequestId = _newClientRequestId()
    _lastInput.value = { content, attachments, webSearch, skillId, clientRequestId }
    trajectory.value = []
    _processingSids.value.add(sid)
    await _ensureConnected(sid)
    const ok = await _sendWithRetry({
      type: 'input',
      content,
      model: currentModel.value,
      attachments,
      web_search: !!webSearch,
      skill_id: skillId || '',
      client_request_id: clientRequestId,
    }, sid)
    if (!ok) {
      _processingSids.value.delete(sid)
      if (session.sessionId === sid) hint.value = ''
    }
    return ok
  }

  // 后端 busy 丢弃 input 后重发（会话处理完成后会自动恢复）
  function retryLastInput() {
    if (_stopped.value || !_lastInput.value || !processing.value) return
    if (!ws.wsClient.isConnected(session.sessionId)) return
    _sendWithRetry({
      type: 'input',
      content: _lastInput.value.content,
      model: currentModel.value,
      attachments: _lastInput.value.attachments,
      web_search: !!_lastInput.value.webSearch,
      skill_id: _lastInput.value.skillId || '',
      client_request_id: _lastInput.value.clientRequestId || '',
    })
  }

  function stop() {
    _stopped.value = true
    _sendWithRetry({ type: 'stop' })
    _processingSids.value.delete(session.sessionId)
    if (streamTail.value?.content) {
      commitStreamAsMessage()
    }
    finalizeStream('')
  }

  function clearMessages() {
    const prevById = new Map()
    for (const m of messages.value) {
      if (m && m.id && m._id) prevById.set(m.id, m._id)
    }
    const _stableUid = (rowId) => (rowId && prevById.get(rowId)) || uid()

    messages.value = []
    hint.value = ''
    elapsed.value = 0
    streamingIdx.value = -1
    _stopped.value = false
    _processingSids.value.delete(session.sessionId)
    runners.value = []
    traces.value = []
    streamTail.value = null
    processFlow.value = []
    processSnapshot.value = null
    trajectory.value = []
    pendingThinking.value = ''
    // 后端清空对话时同步删除投影与待办（chat_gateway.clear_session_messages）→ 本地也清掉
    resetProjections()
    resetPending()
    resetRiskRuns()
    _sessionStates.delete(session.sessionId)
  }

  function setProcessSnapshot(snap) {
    processSnapshot.value = snap || null
  }

  // ── 消息操作（后端同步） ──
  async function deleteMessageAt(idx) {
    const m = messages.value[idx]
    if (!m) return false
    if (m.id) {
      try {
        await endpoints.deleteMessage(session.sessionId, m.id)
      } catch {
        return false
      }
    }
    const wasAiFinal = ['assistant', 'large', 'supervisor', 'expert'].includes(String(m.role || '').toLowerCase())
      || (m.kind === 'process')
    messages.value.splice(idx, 1)
    // 删除 AI 最终回复时，联动移除其上方紧邻的过程流面板（与后端同轮思考清理一致）
    if (wasAiFinal) {
      const prev = messages.value[idx - 1]
      if (prev && prev.kind === 'process') messages.value.splice(idx - 1, 1)
    }
    return true
  }

  async function editMessageAt(idx, content) {
    const m = messages.value[idx]
    if (!m) return false
    try {
      if (m.id) {
        await endpoints.updateMessage(session.sessionId, m.id, content)
      }
      messages.value[idx] = { ...m, content }
      return true
    } catch {
      return false
    }
  }

  // ── 安全审批（专家要执行有风险命令时） ──
  function addApproval(d) {
    const payload = d.data?.payload || {}
    const sev = d.data?.stage_event || {}
    const requestId = payload.request_id
    if (!requestId) return
    if (messages.value.some(m => m.kind === 'approval' && m.requestId === requestId)) return
    messages.value.push({
      _id: uid(),
      kind: 'approval',
      role: 'system',
      requestId,
      target: sev.target || '',
      detail: payload.detail || '',
      canGrantWorkspaceWrite: !!payload.can_grant_workspace_write,
      resolved: false,
      approved: null,
    })
  }

  function approve(requestId, approved, scope = 'once') {
    const normalizedScope = approved && ['once', 'session_tool', 'session_workspace_write'].includes(scope) ? scope : 'once'
    const reason = approved
      ? (normalizedScope === 'session_tool'
        ? '用户批准（本会话放行此工具）'
        : (normalizedScope === 'session_workspace_write' ? '用户批准（本会话放行工作区写入）' : '用户批准'))
      : '用户拒绝'
    _sendWithRetry({ type: 'security_response', request_id: requestId, approved, scope: normalizedScope, reason })
    const m = messages.value.find(x => x.kind === 'approval' && x.requestId === requestId)
    if (m) { m.resolved = true; m.approved = approved }
  }

  // ── 模型提问（ask_user_intent：需要用户选择/输入） ──
  function addIntent(d) {
    const payload = d.data?.payload || {}
    const requestId = payload.request_id
    if (!requestId) return
    if (messages.value.some(m => m.kind === 'intent' && m.requestId === requestId)) return
    messages.value.push({
      _id: uid(),
      kind: 'intent',
      role: 'system',
      requestId,
      question: payload.question || '',
      options: Array.isArray(payload.options) ? payload.options : [],
      answered: false,
      answer: '',
    })
  }

  function answerIntent(requestId, answer) {
    if (answer === undefined || answer === null || String(answer).trim() === '') return
    _sendWithRetry({ type: 'interactive_response', request_id: requestId, answer: String(answer) })
    const m = messages.value.find(x => x.kind === 'intent' && x.requestId === requestId)
    if (m) { m.answered = true; m.answer = String(answer) }
  }

  // ── 工具轨迹（结构化事件；Phase 0 由 model_runner 推送） ──
  // 一次调用 = 一条记录：call 建“运行中”行，result 原地补齐状态/耗时/预览，
  // 不再靠 _isToolTrace 正则从中文摘要里猜工具名。

  // 轨迹锚点：记下调用发生时“最后一条消息”，前端据此把工具卡片插进对话流
  // （Phase 3 交错）；历史回放拿不到可靠位置，置空 → 落回轨迹面板。
  function _lastMessageKey() {
    const list = messages.value || []
    for (let i = list.length - 1; i >= 0; i--) {
      const m = list[i]
      if (!m) continue
      const key = m.id || m._id
      if (key) return key
    }
    return ''
  }

  // ── DSH 式统一轨迹时间线 ──
  // 把 技能/思考/工具/完成 这些不同来源的步骤，按时间顺序串成一条可渲染的时间线。
  // 回放期间（_replaying）不写入，避免历史事件污染当前轮的实时轨迹。
  function _pushTrajectory(entry) {
    if (_replaying) return
    trajectory.value.push(entry)
  }

  // 工具轨迹 → 时间线条目种类（与图标/标签映射一致）
  function _toolKind(item) {
    const card = item.view && item.view.card
    if (card === 'terminal') return 'command'
    if (card === 'read') return 'read'
    if (card === 'diff') return 'diff'
    if (card === 'search') return 'search'
    if (card === 'web') return 'web'
    return 'tool'
  }
  function _toolTitle(item) {
    const v = item.view
    if (v && v.title) return v.title
    return item.name || 'tool'
  }

  function addSkillStep(d) {
    const p = d.data || {}
    const name = p.name || p.skill_id || ''
    const unload = d.event === 'skill_unloaded'
    _pushTrajectory({
      ts: Date.now(),
      kind: 'skill',
      title: (unload ? '停用技能 ' : '加载技能 ') + name,
      phase: p.phase || (unload ? 'done' : 'start'),
      skillId: p.skill_id || '',
    })
  }

  // 心理活动（内心独白）：作为"思考"步骤纳入时间线（chat_light / agent 均有）
  function addMentalStep(d) {
    const text = String(d?.content || '').trim()
    if (!text) return
    _pushTrajectory({ ts: Date.now(), kind: 'thinking', title: text.slice(0, 200) })
  }

  function markTurnDone() {
    if (_replaying) return
    const last = trajectory.value[trajectory.value.length - 1]
    if (last && last.kind === 'done') return
    _pushTrajectory({ ts: Date.now(), kind: 'done', title: '已完成' })
  }

  function addToolCall(d) {
    const p = d.data || {}
    // 同一 call_id 只建一行（重连补发/历史回放可能与实时事件重叠）
    if (p.call_id) {
      const existing = traces.value.find(it => it.kind === 'tool' && it.callId === p.call_id)
      if (existing) {
        if (p.args && Object.keys(p.args).length && !Object.keys(existing.args || {}).length) {
          existing.args = p.args
        }
        // 历史回放给的是权威锚点：加载更早消息后允许把工具卡片改挂到更早的对话位置。
        // 空锚点不清除已有值（实时锚点可能比不完整的回放更准）。
        if (p.afterKey) existing.afterKey = p.afterKey
        return existing
      }
    }
    const item = {
      _id: 'tr' + (++_traceSeq),
      kind: 'tool',
      callId: p.call_id || '',
      name: p.name || 'tool',
      args: p.args || {},
      status: p.status || 'running',
      durationMs: 0,
      preview: '',
      error: '',
      resultChars: 0,
      // 卡片渲染意图（服务端 tool_view 计算，实时与回放同源）
      view: p.view || null,
      tier: p.tier || '',
      identityName: p.identity_name || '',
      // 插入位置：最后一条消息的 id（回放传空字符串 → 走轨迹面板）
      afterKey: p.afterKey !== undefined ? p.afterKey : _lastMessageKey(),
      time: Date.now(),
    }
    traces.value.push(item)
    _pushTrajectory({
      ts: Date.now(), kind: _toolKind(item), title: _toolTitle(item),
      status: item.status, callId: item.callId, durationMs: 0,
      view: item.view, identityName: item.identityName,
    })
    return item
  }

  function addToolResult(d) {
    const p = d.data || {}
    // 找最近一条同 callId 的运行中记录（缺 callId 时退回最后一条未完成）
    let item = null
    for (let i = traces.value.length - 1; i >= 0; i--) {
      const it = traces.value[i]
      if (it.kind !== 'tool') continue
      const same = p.call_id ? it.callId === p.call_id : it.status === 'running'
      if (same) { item = it; break }
    }
    if (!item) {
      // 漏收 call（如运行期断线）→ 用 result 补一条已落定的记录
      item = addToolCall({ data: { ...p, status: p.status || 'ok' } })
    }
    item.status = p.status || 'ok'
    item.durationMs = p.duration_ms || 0
    item.preview = p.result_preview || ''
    item.error = p.error || ''
    item.resultChars = p.result_chars || 0
    // 结果卡片覆盖调用骨架（无 view 时清空 → 前端回退 generic）
    if (p.view) item.view = p.view
    else if (p.status && p.status !== 'running') item.view = null
    // 时间线里对应的工具条目同步状态/详情
    if (!_replaying) {
      const te = trajectory.value.find(e => e.callId === item.callId)
      if (te) {
        te.status = item.status
        te.durationMs = item.durationMs
        te.view = item.view
        te.preview = item.preview
        te.error = item.error
      }
    }
    return item
  }

  // ── 事件日志回放（Phase 1/3） ──
  // 刷新/重开会话时按 seq 读取持久事件，用与实时相同的方法重建工具轨迹。
  // 正文气泡与过程流仍由 chat_messages 重建；事件表只用来补工具轨迹与“位置”。
  // 按 seq 分页读取（长会话事件远超一页；最多 10 页 = 5000 条，避免卡死首屏）
  async function replayToolEvents(sid, pageSize = 500, userAnchors = []) {
    _replaying = true
    try {
    let after = 0
    // 当前轮用户消息 → 本轮的工具卡片插在它后面（对应实时侧的 _lastMessageKey）
    let anchor = ''
    // 事件日志是否属于新格式（出现过 user_message 事件）。决定能不能用助手终稿
    // 事件推进锚点：老会话没有用户消息事件，一推进就会把工具挂到上一轮回复下面。
    let sawUserEvent = false
    // 本次重建出的消息 id 集合：终稿事件只认确定存在的那条
    const knownIds = new Set()
    for (const m of messages.value || []) {
      if (m?.id) knownIds.add(m.id)
      if (m?._id) knownIds.add(m._id)
    }
    // 老会话（本次改动之前）没有 user_message 事件：按时间回退到“此前最近一条
    // 用户消息”。两侧时间同为 UTC，容忍 1s 内的同秒抖动；仍找不到就留空（折叠面板）。
    const byTime = (ev) => {
      const ts = _tsSec(ev.timestamp)
      if (!ts || !userAnchors.length) return ''
      let key = ''
      for (const a of userAnchors) {
        if (a.ts && a.ts <= ts + 1) key = a.key
      }
      return key
    }
    for (let page = 0; page < 10; page++) {
      let events = []
      try {
        const r = await endpoints.sessionEvents(sid, after, pageSize)
        if (session.sessionId && session.sessionId !== sid) return
        events = (r.data?.events) || []
      } catch {
        return
      }
      if (!events.length) return
      for (const ev of events) {
        // 用户消息开新一轮：气泡本身由 chat_messages 重建，这里只推进锚点。
        if (ev.type === 'user_message') {
          sawUserEvent = true
          anchor = ev.data?.message_id || anchor
          continue
        }
        // 助手终稿也推进锚点，同一轮内才是“说一句 → 调工具 → 接着说”的交错。
        // 仅限新格式会话（老会话没 user_message 事件，推进会全错一轮），
        // 且只认确定落库的那条消息（终稿未落库/被截断时保留上一锚点，
        // 宁可不定位（落折叠面板）也不错位）。
        if (ev.type === 'message' && sawUserEvent) {
          const mid = ev.data?.message_id || ''
          if (mid && knownIds.has(mid)) anchor = mid
          continue
        }
        if (ev.type !== 'tool') continue
        const ev2 = { ...ev, data: { ...(ev.data || {}), afterKey: anchor || byTime(ev) } }
        if (ev.event === 'tool_call') addToolCall(ev2)
        else if (ev.event === 'tool_result') addToolResult(ev2)
      }
      const lastSeq = events[events.length - 1]._seq || 0
      if (events.length < pageSize || !lastSeq || lastSeq <= after) return
      after = lastSeq
    }
    } finally {
      _replaying = false
    }
  }

  // ── 会话投影的应用与恢复（Phase 4） ──

  // 模型状态快照 → 扁平列表：与 status/thinking_progress 帧同一套形状，
  // 实时帧与投影恢复共用同一函数，避免两处各写一份层级映射。
  function _flattenRunners(data) {
    const list = []
    const add = (r, tier, sup) => { if (r && r.model_id) list.push({ ...r, tier, supervisor: sup || '' }) }
    if (data?.large_model) add(data.large_model, 'large', '')
    ;(data?.active_supervisors || []).forEach(s => add(s, 'supervisor', s?.supervisor || ''))
    ;(data?.active_experts || []).forEach(e => add(e, 'expert', e?.supervisor || ''))
    return list
  }

  // 应用实时模型状态（无 seq：最新即真理）。上下文数只在有值时覆盖——
  // 心跳里的 0 不代表“上下文清空了”，直接盖会让上下文条闪一下。
  function applyRunnerSnapshot(data) {
    if (!data || typeof data !== 'object') return
    runners.value = _flattenRunners(data)
    if (data.context_tokens) contextTokens.value = data.context_tokens
    if (data.context_window_size) contextWindowSize.value = data.context_window_size
  }

  function _applyProjectionValue(key, value) {
    if (key === 'runners') { applyRunnerSnapshot(value); return }
    if (key === 'todos') { todos.value = Array.isArray(value?.todos) ? value.todos : []; return }
    if (key === 'tokenUsage') { tokenUsage.value = (value && typeof value === 'object') ? value : null; return }
    if (key === 'contextPressure') {
      // 投影是权威快照：0 也要应用（与实时心跳的“保持非零”不同）
      const tokens = Number(value?.tokens)
      const window = Number(value?.window)
      if (Number.isFinite(tokens) && tokens >= 0) contextTokens.value = tokens
      if (Number.isFinite(window) && window >= 0) contextWindowSize.value = window
    }
  }

  // 应用一帧投影；返回是否真的应用（旧 seq → false，便于测试与调试）
  function applyProjection(frame) {
    const key = String(frame?.key || '')
    if (!key) return false
    const seq = Number(frame?.seq || 0)
    const prev = _projSeq[key] || 0
    if (seq > 0 && seq <= prev) return false
    if (seq > 0) _projSeq[key] = seq
    projections.value = { ...projections.value, [key]: frame.value }
    _applyProjectionValue(key, frame.value)
    return true
  }

  function clearTodos() {
    todos.value = []
  }

  function resetProjections() {
    Object.keys(_projSeq).forEach(k => { delete _projSeq[k] })
    projections.value = {}
    todos.value = []
    tokenUsage.value = null
    contextTokens.value = 0
    contextWindowSize.value = 0
  }

  // 切换/重开会话时读回当前快照（失败静默：投影只是加速恢复，不影响主流程）
  async function loadProjections(sid) {
    if (!sid) return
    let list = []
    try {
      const r = await endpoints.sessionProjections(sid)
      if (session.sessionId && session.sessionId !== sid) return
      list = r?.data?.projections || []
    } catch { return }
    for (const p of list) applyProjection(p)
  }

  // ── 可应答请求的应用（Phase 4.b） ──
  // 快照是权威的：有的要求横幅存在，没有的说明服务端已结束（响应/自动拒绝/断线清理）
  // → 横幅置为失效，避免留下按钮却点了没反应。
  function applyPendingRequests(list) {
    const reqs = (Array.isArray(list) ? list : []).filter(r => r && r.request_id)
    pendingRequests.value = reqs
    const ids = new Set(reqs.map(r => r.request_id))
    for (const r of reqs) {
      if (String(r.kind) === 'question') addIntent({ data: { payload: r } })
      else addApproval({ data: { payload: r, stage_event: { target: r.target } } })
    }
    for (const m of messages.value) {
      if (m.kind !== 'approval' && m.kind !== 'intent') continue
      if (!m.requestId || ids.has(m.requestId)) continue
      if (m.kind === 'approval') {
        if (!m.resolved) { m.resolved = true; m.approved = null; m.stale = true }
      } else if (!m.answered) { m.answered = true; m.stale = true }
    }
  }

  function resetPending() {
    pendingRequests.value = []
  }

  // ── 统一思考事件分类（运行时 WS 与 loadHistory 恢复共用，保证展示规则唯一） ──
  // 返回: { kind: 'approval'|'intent'|'tool_trace'|'thinking'|'expert'|'skip', tier, text }
  function classifyThinking(d) {
    const tier = _tierOf(d)
    // 广播条目类型（thought/response/thinking）：response=最终回复气泡；其余=过程流
    const entryType = String(d.data?.entry_type || '').toLowerCase()
    // 调用工具前的中间正文（历史恢复用；实时由 commitStreamAsMessage 创建）
    if (entryType === 'interim' && (tier === 'large' || tier === '')) {
      return { kind: 'interim', tier, text: String(d.content || '').trim() }
    }
    // 流式正文增量：已由 chunk 帧渲染进流式气泡，不再重复写过程流
    if (entryType === 'streaming_delta' && (tier === 'large' || tier === '')) return { kind: 'skip', tier }
    // 安全审查/审批/提问 → 跳过（瞬态交互，不重建横幅、不折叠进思考区）
    if (tier === 'security') return { kind: 'skip', tier }
    // 安全审批 / 模型提问（实时才有 request_id；恢复时后端标 tier='security' 已在上方跳过）
    const sev = d.data?.stage_event
    if (sev?.event_type === 'security' && d.data?.payload?.request_id) {
      const action = String(sev.action || '')
      if (action.indexOf('等待用户审批') >= 0) return { kind: 'approval', tier, d }
      if (action.indexOf('user_intent_request') >= 0) return { kind: 'intent', tier, d }
    }
    const text = _stripReplyText(_cleanThinking(d.content || ''))
    const source = String(d.data?.source || '').toLowerCase()
    // DeepSeek reasoning 优先于委托/工具轨迹关键词规则，避免真实思考文本因含"【委托】"或工具名被误吞
    if (source === 'reasoning') {
      if (tier === 'supervisor' || tier === 'expert') {
        return { kind: 'thinking', tier, text, entryType: entryType || 'process', source }
      }
      if (tier === 'thinking' || tier === 'large' || tier === '') {
        return { kind: 'thinking', tier, text, source }
      }
    }
    // 任务分配/委托对话（【委托】/【创建主管】/【主管异常】）→ 会话内可视化卡片
    const delMatch = text.match(/【(委托|创建主管|主管异常)】\s*([\s\S]*)/)
    if (delMatch) {
      const body = delMatch[2].trim()
      const tm = body.match(/委托给\s+([A-Za-z0-9_.\-\u4e00-\u9fa5]+)/)
      return {
        kind: 'delegation',
        tier,
        tag: delMatch[1],
        target: tm ? tm[1] : '',
        text: body,
      }
    }
    // 工具/委托等中间步骤 → 运行轨迹
    if (_isToolTrace(text)) return { kind: 'tool_trace', tier, text: text.slice(0, 200) }
    // supervisor/expert：entry_type='response' → 最终回复气泡；其余 → 过程流
    if (tier === 'supervisor' || tier === 'expert') {
      if (entryType === 'response') return { kind: 'expert', tier, text, entryType: 'response' }
      return { kind: 'thinking', tier, text, entryType: entryType || 'process', source }
    }
    // 大模型思考 → 折叠到回复
    if (tier === 'thinking' || tier === 'large' || tier === '') return { kind: 'thinking', tier, text, source }
    return { kind: 'skip', tier }
  }

  // ── 统一思考事件分派（运行时 WS 事件用） ──
  // 返回事件类型：'approval' | 'intent' | 'delegation' | 'thinking' | 'expert' | 'tool_trace' | ''（未处理/跳过）
  function dispatchThinking(d) {
    const c = classifyThinking(d)
    switch (c.kind) {
      case 'approval': addApproval(d); return 'approval'
      case 'intent': addIntent(d); return 'intent'
      case 'delegation': {
        const ident = d.data?.identity_name || ''
        messages.value.push({
          _id: uid(),
          role: c.tier || 'large',
          kind: 'delegation',
          name: ident || roleName(c.tier),
          tag: c.tag || '委托',
          target: c.target || '',
          avatarCls: _avatarCls(c.tier),
          content: c.text,
          id: '',
        })
        return 'delegation'
      }
      case 'tool_trace':
        // 旧文本摘要只进过程流；结构化轨迹由 tool 事件（addToolCall/Result）负责
        addProcessStep(c.text)
        return 'tool_trace'
      case 'expert': {
        // 仅 entry_type='response' 的最终回复创建气泡；过程推理走过程流
        if (c.entryType === 'response') addExpertMessage(d)
        return 'expert'
      }
      case 'thinking':
        addThinkingStep(d)
        return 'thinking'
      default: return ''
    }
  }

  return {
    messages, processing, currentModel, streamingIdx, hint, elapsed,
    stopped: _stopped, processingSid, runners, traces, streamTail, processFlow, processSnapshot, trajectory,
    projections, todos, tokenUsage, contextTokens, contextWindowSize,
    applyProjection, applyRunnerSnapshot, loadProjections, resetProjections, clearTodos,
    pendingRequests, hasPendingRequest, applyPendingRequests, resetPending,
    init, startNewSession, switching, switchToSession, loadOlderHistory, hasMoreHistory, historyLoading, historyExhausted,
    addMessage, addThinkingStep, addProcessStep,
    addExpertMessage, addToolCall, addToolResult, replayToolEvents, consumeThinking, dispatchThinking, classifyThinking,
    addSkillStep, addMentalStep, markTurnDone,
    appendStreamChunk, clearStream, commitStreamAsMessage, pendingThinking,
    finalizeStream, finalizeSession, sendMessage, retryLastInput, stop, clearMessages,
    setProcessSnapshot,
    deleteMessageAt, editMessageAt,
    addApproval, approve, addIntent, answerIntent,
    applyBackgroundEvent, dropSessionState,
    riskRuns, riskPrivateIsolationReady, applyRiskEvent, stopRiskRun, resetRiskRuns, loadRiskRuns,
    markProcessing,
    // 只读查询任意会话的处理态：当前 session 的 computed processing 无法观察其它会话，
    // 导致跨会话 done 清理的测试变成空转断言。
    isProcessingSession: (sid) => _processingSids.value.has(sid),
  }
})
