<script setup>
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { useI18n } from 'vue-i18n'
import { endpoints, request, getApiKey } from '@/api.js'
import { useToastStore } from '@/stores/toast.js'
import { useConfirm } from '@/composables/useDialog.js'
import Icon from '@/components/Icon.vue'

const { t } = useI18n()
const toast = useToastStore()
const confirm = useConfirm()
const loading = ref(true)
const showRawApproval = ref(false)

const statusData = ref({ active: false, loop_running: false, session: null, task_plan: null, audit: [] })
const goalInput = ref('')
const instructionInput = ref('')
const mode = ref('drive')
const allowedAppsInput = ref('')
const busy = ref(false)
const lastError = ref('')
const axPermissionMissing = ref(false)
const axPermissionGuide = ref('')
const wsConnected = ref(false)

let _pollTimer = null
let _ws = null
let _wsReconnectTimer = null
let _unmounted = false

const active = computed(() => Boolean(statusData.value?.active && statusData.value?.session))
const loopRunning = computed(() => Boolean(statusData.value?.loop_running))
const session = computed(() => statusData.value?.session || null)
const taskPlan = computed(() => statusData.value?.task_plan || null)
const lastMessage = computed(() => statusData.value?.last_message || null)
const paused = computed(() => Boolean(session.value?.paused))
const pendingAction = computed(() => session.value?.pending_approval || null)
const sanitizedPendingAction = computed(() => {
  const raw = pendingAction.value
  if (!raw || typeof raw !== 'object') return null
  const out = {}
  for (const [k, v] of Object.entries(raw)) {
    if (/token|secret|key/i.test(k)) continue
    out[k] = v
  }
  return out
})
const auditList = computed(() => statusData.value?.audit || [])
const stepCount = computed(() => {
  const s = session.value
  if (!s) return '0'
  const cur = s.steps ?? s.step_count ?? 0
  const max = s.max_steps ?? 36
  return `${cur} / ${max}`
})
const currentStateLabel = computed(() => {
  if (!active.value) return t('skydive.stateIdle')
  if (paused.value) return t('skydive.statePaused')
  if (loopRunning.value) {
    const st = String(session.value?.state || '').toLowerCase()
    if (st === 'planning') return t('skydive.statePlanning')
    if (st === 'executing') return t('skydive.stateExecuting')
    if (st === 'observing') return t('skydive.stateObserving')
    return t('skydive.stateRunning')
  }
  return t('skydive.stateSessionIdle')
})
const currentModeLabel = computed(() => {
  const m = session.value?.mode || mode.value
  if (m === 'drive') return t('skydive.modeDrive')
  if (m === 'guide') return t('skydive.modeGuide')
  if (m === 'dry_run') return t('skydive.modeDryRun')
  return m
})

function _extractErr(err, fallback = t('skydive.errGeneric')) {
  if (!err) return fallback
  if (typeof err === 'string') return err
  const body = err.body
  if (body && typeof body === 'object') {
    return body.detail || body.message || body.error || fallback
  }
  if (typeof body === 'string' && body.trim()) return body.trim()
  return err.message || fallback
}

function _parseApps() {
  return allowedAppsInput.value
    .split(/[,，\n]/)
    .map(s => s.trim())
    .filter(Boolean)
}

let _refreshSeq = 0
let _wsConnecting = false

async function refresh() {
  const seq = ++_refreshSeq
  try {
    const res = await endpoints.skydiveStatus()
    if (_unmounted || seq !== _refreshSeq) return
    const data = res?.data || { active: false, session: null, audit: [] }
    const curPlan = statusData.value?.task_plan
    const nextPlan = data.task_plan
    const sameSession = statusData.value?.session?.id && data.session?.id && statusData.value.session.id === data.session.id
    if (
      sameSession &&
      curPlan &&
      nextPlan &&
      typeof curPlan.revision === 'number' &&
      typeof nextPlan.revision === 'number' &&
      nextPlan.revision < curPlan.revision
    ) {
      data.task_plan = curPlan
    }
    statusData.value = data
    if (data.session?.mode) {
      mode.value = data.session.mode
    }
    lastError.value = ''
  } catch (err) {
    if (_unmounted || seq !== _refreshSeq) return
    lastError.value = _extractErr(err, t('skydive.errFetchStatus'))
  }
}

async function startSession() {
  const goal = goalInput.value.trim()
  if (!goal) {
    toast.show(t('skydive.errNeedGoal'), 'error')
    return
  }
  busy.value = true
  lastError.value = ''
  try {
    await endpoints.skydiveStart({
      goal,
      mode: mode.value,
      allowed_apps: _parseApps(),
      auto_execute: mode.value === 'drive',
      auto_run_goal: true,
    })
    toast.show(t('skydive.msgStarted'), 'success')
    goalInput.value = ''
    await refresh()
  } catch (err) {
    const msg = _extractErr(err, t('skydive.errStart'))
    lastError.value = msg
    toast.show(msg, 'error')
  } finally {
    busy.value = false
  }
}

async function sendInstruction() {
  const text = instructionInput.value.trim()
  if (!text) return
  if (!active.value) {
    goalInput.value = text
    instructionInput.value = ''
    await startSession()
    return
  }
  busy.value = true
  lastError.value = ''
  try {
    await endpoints.skydiveInstruction({
      text,
      auto_execute: mode.value === 'drive',
      continuous: true,
    })
    toast.show(t('skydive.msgSent'), 'success')
    instructionInput.value = ''
    await refresh()
  } catch (err) {
    const msg = _extractErr(err, t('skydive.errSend'))
    lastError.value = msg
    toast.show(msg, 'error')
  } finally {
    busy.value = false
  }
}

async function switchMode(nextMode) {
  if (busy.value) return
  const prevMode = mode.value
  mode.value = nextMode
  if (!active.value) return
  busy.value = true
  try {
    await endpoints.skydiveMode(nextMode)
    toast.show(t('skydive.msgModeSwitched', { mode: nextMode }), 'success')
    await refresh()
  } catch (err) {
    mode.value = prevMode
    toast.show(_extractErr(err, t('skydive.errSwitchMode')), 'error')
  } finally {
    busy.value = false
  }
}

async function pauseOnly(reason = 'cancel_approval') {
  if (!active.value) return
  busy.value = true
  try {
    await endpoints.skydivePause(reason)
    toast.show(t('skydive.msgPausedCancel'), 'info')
    await refresh()
  } catch (err) {
    toast.show(_extractErr(err, t('skydive.errPause')), 'error')
  } finally {
    busy.value = false
  }
}

async function togglePause() {
  if (!active.value) return
  busy.value = true
  try {
    if (paused.value) {
      await endpoints.skydiveResume()
      toast.show(t('skydive.msgResumed'), 'success')
    } else {
      await endpoints.skydivePause('manual_pause')
      toast.show(t('skydive.msgPaused'), 'info')
    }
    await refresh()
  } catch (err) {
    toast.show(_extractErr(err, t('skydive.errGeneric')), 'error')
  } finally {
    busy.value = false
  }
}

async function stopSession() {
  if (!(await confirm(t('skydive.confirmStop'), t('skydive.confirmStopTitle')))) return
  busy.value = true
  try {
    await endpoints.skydiveStop('manual_stop')
    toast.show(t('skydive.msgStopped'), 'info')
    await refresh()
  } catch (err) {
    toast.show(_extractErr(err, t('skydive.errStop')), 'error')
  } finally {
    busy.value = false
  }
}

async function resetContext() {
  if (!(await confirm(t('skydive.confirmReset'), t('skydive.confirmResetTitle')))) return
  busy.value = true
  try {
    await endpoints.skydiveResetContext()
    toast.show(t('skydive.msgResetDone'), 'success')
    await refresh()
  } catch (err) {
    toast.show(_extractErr(err, t('skydive.errReset')), 'error')
  } finally {
    busy.value = false
  }
}

async function toggleFloatingDialog() {
  try {
    await request('POST', '/stream/pet/skydive/v2/overlay', {
      kind: 'dialog_toggle',
      payload: {},
      ttl_ms: 0,
    })
  } catch (err) {
    toast.show(_extractErr(err, t('skydive.errToggleDialog')), 'error')
  }
}

async function approvePending() {
  const token = pendingAction.value?.token
  if (!token) return
  busy.value = true
  try {
    await endpoints.skydiveApprove(token, true)
    toast.show(t('skydive.msgApproved'), 'success')
    await refresh()
  } catch (err) {
    toast.show(_extractErr(err, t('skydive.errApprove')), 'error')
  } finally {
    busy.value = false
  }
}

function formatStatusLabel(st) {
  const v = String(st || '').toLowerCase()
  if (!v) return t('skydive.stUnknown')
  if (v === 'executed' || v === 'ok' || v === 'success' || v === 'done') return t('skydive.stSuccess')
  if (v === 'failed' || v === 'error') return t('skydive.stFailed')
  if (v === 'rejected' || v === 'blocked') return t('skydive.stBlocked')
  if (v === 'cancelled' || v === 'canceled') return t('skydive.stCancelled')
  if (v === 'pending' || v === 'running') return t('skydive.stRunning')
  return v
}

function statusBadgeClass(st) {
  const v = String(st || '').toLowerCase()
  if (v === 'executed' || v === 'ok' || v === 'success' || v === 'done') return 'skydive-status-ok'
  if (v === 'failed' || v === 'error' || v === 'rejected' || v === 'blocked') return 'skydive-status-err'
  if (v === 'pending' || v === 'running') return 'skydive-status-warn'
  return 'skydive-status-muted'
}

function formatAuditTime(ts) {
  if (!ts) return ''
  try {
    const d = new Date(typeof ts === 'number' && ts < 1e12 ? ts * 1000 : ts)
    return d.toLocaleTimeString()
  } catch {
    return String(ts)
  }
}

async function checkPermissions() {
  try {
    const res = await endpoints.sensitiveSetupStatus()
    if (_unmounted) return
    const ax = res?.data?.permissions?.accessibility
    axPermissionMissing.value = Boolean(ax && ax.state && ax.state !== 'granted')
    axPermissionGuide.value = ax?.message || ax?.guide || t('skydive.axDefaultGuide')
  } catch {
    // 忽略权限查询失败，避免影响主流程展示
  }
}

async function openAxSettings() {
  try {
    await endpoints.openSystemSettings('accessibility')
    toast.show(t('skydive.axOpenedMsg'), 'info')
  } catch (err) {
    toast.show(_extractErr(err, t('skydive.axOpenFailed')), 'error')
  }
}

async function requestAxPrompt() {
  try {
    await endpoints.requestSystemPermissions(['accessibility'])
    toast.show(t('skydive.axPromptSent'), 'info')
    await checkPermissions()
  } catch (err) {
    toast.show(_extractErr(err, t('skydive.axPromptFailed')), 'error')
  }
}

async function connectSkydiveWs() {
  if (_unmounted || _ws || _wsConnecting) return
  _wsConnecting = true
  try {
    let port = 8080
    try {
      const resp = await fetch(`${window.location.origin}/backend-port`, { signal: AbortSignal.timeout(3000) })
      const body = await resp.json()
      if (body && body.port) port = body.port
    } catch { /* fallback 8080 */ }
    if (_unmounted || _ws) return
    const proto = window.location.protocol === 'https:' ? 'wss' : 'ws'
    const host = window.location.hostname || '127.0.0.1'
    const key = typeof getApiKey === 'function' ? (getApiKey() || '') : ''
    const qs = key ? `?api_key=${encodeURIComponent(key)}` : ''
    let ws = null
    try {
      ws = new WebSocket(`${proto}://${host}:${port}/stream/pet/skydive/ws${qs}`)
    } catch {
      if (!_unmounted) _wsReconnectTimer = setTimeout(connectSkydiveWs, 2500)
      return
    }
    _ws = ws
    ws.onopen = () => { wsConnected.value = true }
    ws.onmessage = (ev) => {
      let msg = null
      try { msg = JSON.parse(ev.data) } catch { return }
      if (!msg || typeof msg !== 'object') return
      if (msg.event === 'task_plan_updated' && msg.data) {
        statusData.value = { ...statusData.value, task_plan: msg.data }
        return
      }
      if (msg.event === 'status') {
        const patch = msg.data || { active: msg.active, session: msg.session }
        statusData.value = { ...statusData.value, ...patch }
        return
      }
      if (msg.event === 'dialog_message' && msg.data && msg.data.text) {
        statusData.value = {
          ...statusData.value,
          last_message: { kind: 'show_dialog', text: msg.data.text, ts: Date.now() / 1000 },
        }
        refresh()
        return
      }
      if (['done', 'ask', 'ask_user'].includes(msg.event) && msg.data && msg.data.reason) {
        statusData.value = {
          ...statusData.value,
          last_message: { kind: msg.event, text: msg.data.reason, ts: Date.now() / 1000 },
        }
        refresh()
        return
      }
      if (['step_completed', 'step_failed', 'command_cancelled', 'focus_replan', 'escalate_replan', 'done', 'ask', 'ask_user', 'dialog_message', 'stopped', 'approval_required', 'paused', 'resumed', 'session_paused', 'session_resumed'].includes(msg.event)) {
        refresh()
      }
    }
    ws.onclose = () => {
      wsConnected.value = false
      if (_ws === ws) _ws = null
      if (!_unmounted) {
        _wsReconnectTimer = setTimeout(connectSkydiveWs, 2500)
      }
    }
    ws.onerror = () => {
      try { ws.close() } catch { /* */ }
    }
  } finally {
    _wsConnecting = false
  }
}

let _pollTick = 0
onMounted(async () => {
  try {
    await Promise.all([refresh(), checkPermissions()])
  } finally {
    loading.value = false
  }
  if (_unmounted) return
  connectSkydiveWs()
  _pollTimer = setInterval(() => {
    _pollTick++
    // WS 已连接时降频为每 16s 保底同步，断连时保持 2s 轮询
    if (wsConnected.value && _pollTick % 8 !== 0) return
    refresh()
  }, 2000)
})

onUnmounted(() => {
  _unmounted = true
  if (_pollTimer) clearInterval(_pollTimer)
  if (_wsReconnectTimer) clearTimeout(_wsReconnectTimer)
  if (_ws) {
    try { _ws.close() } catch { /* */ }
    _ws = null
  }
})
</script>

<template>
  <div class="skydive-page">
    <div class="page-header skydive-header">
      <h2>{{ $t('skydive.title') }}</h2>
      <span class="skydive-subtitle">{{ $t('skydive.subtitle') }}</span>
      <button class="btn btn-sm skydive-dialog-btn" @click="toggleFloatingDialog" :title="$t('skydive.floatingDialogTitle')">
        <Icon name="message-square" :size="14" /> {{ $t('skydive.floatingDialog') }}
      </button>
    </div>

    <div class="page-body">
      <div class="stat-grid stat-grid-4">
        <div class="stat-card" :class="{ 'skydive-running': active && !paused }">
          <div class="stat-icon"><Icon :name="active ? (paused ? 'pause' : 'circle') : 'stop'" :size="18" /></div>
          <div class="stat-value">{{ currentStateLabel }}</div>
          <div class="stat-label">{{ $t('skydive.statState') }}</div>
        </div>
        <div class="stat-card">
          <div class="stat-icon"><Icon name="monitor" :size="18" /></div>
          <div class="stat-value stat-value-sm">{{ currentModeLabel }}</div>
          <div class="stat-label">{{ $t('skydive.statMode') }}</div>
        </div>
        <div class="stat-card">
          <div class="stat-icon"><Icon name="clock" :size="18" /></div>
          <div class="stat-value">{{ stepCount }}</div>
          <div class="stat-label">{{ $t('skydive.statSteps') }}</div>
        </div>
        <div class="stat-card">
          <div class="stat-icon"><Icon name="shield" :size="18" /></div>
          <div class="stat-value">{{ pendingAction ? $t('skydive.approvalPending') : $t('skydive.approvalNone') }}</div>
          <div class="stat-label">{{ $t('skydive.statApproval') }}</div>
        </div>
      </div>

      <div v-if="axPermissionMissing" class="skydive-perm-banner">
        <div class="skydive-perm-text">
          <strong>{{ $t('skydive.axBannerTitle') }}</strong>
          <span>{{ axPermissionGuide }}</span>
        </div>
        <div class="skydive-perm-actions">
          <button class="btn btn-primary btn-sm" @click="openAxSettings">{{ $t('skydive.axOpenSettings') }}</button>
          <button class="btn btn-sm" @click="requestAxPrompt">{{ $t('skydive.axRequestPrompt') }}</button>
          <button class="btn btn-sm" @click="checkPermissions">{{ $t('skydive.axRecheck') }}</button>
        </div>
      </div>

      <div v-if="lastError" class="skydive-error">{{ lastError }}</div>

      <div class="card dash-mt">
        <div class="card-header">{{ $t('skydive.panelTitle') }}</div>

        <div class="setting-row">
          <div class="lbl">
            <div class="t">{{ $t('skydive.modeTitle') }}</div>
            <div class="d">{{ $t('skydive.modeDesc') }}</div>
          </div>
          <div class="setting-ctl skydive-modes">
            <button class="btn btn-sm" :class="{ 'btn-primary': mode === 'drive' }" @click="switchMode('drive')">Drive</button>
            <button class="btn btn-sm" :class="{ 'btn-primary': mode === 'guide' }" @click="switchMode('guide')">Guide</button>
            <button class="btn btn-sm" :class="{ 'btn-primary': mode === 'dry_run' }" @click="switchMode('dry_run')">Dry Run</button>
          </div>
        </div>

        <div class="setting-row">
          <div class="lbl">
            <div class="t">{{ $t('skydive.allowedAppsTitle') }}</div>
            <div class="d">{{ $t('skydive.allowedAppsDesc') }}</div>
          </div>
          <div class="setting-ctl skydive-input-wrap">
            <input
              v-model="allowedAppsInput"
              class="input"
              type="text"
              :placeholder="$t('skydive.allowedAppsPlaceholder')"
              :disabled="active"
            />
          </div>
        </div>

        <div class="skydive-command-box">
          <template v-if="!active">
            <input
              v-model="goalInput"
              class="input skydive-input"
              type="text"
              :placeholder="$t('skydive.goalPlaceholder')"
              @keyup.enter="startSession"
            />
            <button class="btn btn-primary btn-sm" :disabled="busy" @click="startSession">
              <Icon name="play" :size="14" /> {{ $t('skydive.startTask') }}
            </button>
          </template>
          <template v-else>
            <input
              v-model="instructionInput"
              class="input skydive-input"
              type="text"
              :placeholder="$t('skydive.instructionPlaceholder')"
              @keyup.enter="sendInstruction"
            />
            <button class="btn btn-primary btn-sm" :disabled="busy" @click="sendInstruction">
              <Icon name="send" :size="14" /> {{ $t('skydive.send') }}
            </button>
            <button class="btn btn-sm" :disabled="busy" @click="togglePause">
              <Icon :name="paused ? 'play' : 'pause'" :size="14" /> {{ paused ? $t('skydive.resume') : $t('skydive.pause') }}
            </button>
            <button class="btn btn-sm btn-danger" :disabled="busy" @click="stopSession">
              <Icon name="stop" :size="14" /> {{ $t('skydive.stop') }}
            </button>
            <button class="btn btn-sm" :disabled="busy" @click="resetContext">
              {{ $t('skydive.resetContext') }}
            </button>
          </template>
        </div>

        <div class="skydive-goal">
          <span v-if="session?.goal"><strong>{{ $t('skydive.currentGoal') }}</strong>{{ session.goal }}</span>
          <span v-else class="skydive-subtitle">{{ $t('skydive.waitingTask') }}</span>
          <span class="skydive-ws-tag" :class="{ on: wsConnected }">{{ wsConnected ? $t('skydive.wsLive') : $t('skydive.wsPolling') }}</span>
        </div>
      </div>

      <div v-if="lastMessage && lastMessage.text" class="card dash-mt skydive-reply-card">
        <div class="card-header">{{ lastMessage.kind === 'ask' || lastMessage.kind === 'ask_user' ? $t('skydive.replyNeedConfirm') : lastMessage.kind === 'show_dialog' ? $t('skydive.replyTip') : $t('skydive.replyTitle') }}</div>
        <div class="skydive-reply-text">{{ lastMessage.text }}</div>
      </div>

      <div v-if="taskPlan && taskPlan.items && taskPlan.items.length" class="card dash-mt">
        <div class="card-header">{{ $t('skydive.planTitle', { rev: taskPlan.revision ?? 1 }) }}</div>
        <div v-if="taskPlan.plan_summary" class="skydive-plan-summary">{{ taskPlan.plan_summary }}</div>
        <div class="skydive-plan-list">
          <div v-for="item in taskPlan.items" :key="item.id" class="skydive-plan-item" :class="`st-${item.status}`">
            <span class="skydive-plan-mark">{{ item.status === 'done' ? '✓' : item.status === 'in_progress' ? '▸' : (item.status === 'failed' || item.status === 'blocked') ? '!' : '○' }}</span>
            <span class="skydive-plan-title">{{ item.id }}. {{ item.title }}</span>
          </div>
        </div>
      </div>

      <div v-if="pendingAction" class="card dash-mt skydive-approval">
        <div class="card-header">{{ $t('skydive.approvalTitle') }}</div>
        <div class="skydive-approval-body">
          <div class="skydive-approval-grid">
            <template v-if="pendingAction.action || pendingAction.kind">
              <span class="skydive-approval-label">{{ $t('skydive.approvalAction') }}</span>
              <strong>{{ pendingAction.action || pendingAction.kind }}</strong>
            </template>
            <template v-if="pendingAction.target || pendingAction.app">
              <span class="skydive-approval-label">{{ $t('skydive.approvalTarget') }}</span>
              <span>{{ pendingAction.target || pendingAction.app }}</span>
            </template>
            <template v-if="pendingAction.reason || pendingAction.summary || pendingAction.detail || pendingAction.message">
              <span class="skydive-approval-label">{{ $t('skydive.approvalReason') }}</span>
              <span class="skydive-approval-reason">{{ pendingAction.reason || pendingAction.summary || pendingAction.detail || pendingAction.message }}</span>
            </template>
          </div>
          <div class="skydive-approval-toggle">
            <button type="button" class="btn btn-sm" @click="showRawApproval = !showRawApproval">
              {{ showRawApproval ? $t('skydive.hideRaw') : $t('skydive.showRaw') }}
            </button>
          </div>
          <pre v-if="showRawApproval" class="skydive-pre">{{ JSON.stringify(sanitizedPendingAction, null, 2) }}</pre>
          <div class="skydive-approval-actions">
            <button class="btn btn-primary btn-sm" :disabled="busy" @click="approvePending">{{ $t('skydive.approveExec') }}</button>
            <button class="btn btn-sm" :disabled="busy" @click="pauseOnly('cancel_approval')">{{ $t('skydive.pauseCancel') }}</button>
          </div>
        </div>
      </div>

      <div class="card dash-mt">
        <div class="card-header">{{ $t('skydive.auditTitle', { count: auditList.length }) }}</div>
        <div v-if="auditList.length === 0" class="empty-state skydive-empty">
          <p class="empty-text">{{ $t('skydive.auditEmpty') }}</p>
        </div>
        <div v-else class="skydive-audit-list">
          <div v-for="(item, idx) in auditList" :key="idx" class="skydive-audit-item">
            <span class="skydive-audit-time">{{ formatAuditTime(item.ts || item.timestamp) }}</span>
            <span class="badge">{{ item.kind || item.action || item.event || 'step' }}</span>
            <span
              class="badge skydive-status-badge"
              :class="statusBadgeClass(item.status)"
            >{{ formatStatusLabel(item.status) }}</span>
            <span v-if="item.executor" class="skydive-audit-meta">{{ item.executor }}</span>
            <span class="skydive-audit-detail">{{ item.detail || item.message || item.reason || '' }}</span>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.skydive-header { display: flex; align-items: center; gap: 12px; }
.skydive-dialog-btn { margin-left: auto; display: inline-flex; align-items: center; gap: 6px; }
.skydive-subtitle { font-size: 12px; color: var(--text-muted); }
.stat-grid-4 { grid-template-columns: repeat(4, 1fr); }
.stat-value-sm { font-size: 15px; }
.skydive-running { border-color: color-mix(in srgb, var(--success) 55%, transparent); }
.dash-mt { margin-top: 12px; }
.skydive-error {
  margin-top: 12px;
  padding: 10px 12px;
  border-radius: var(--radius-sm);
  border: 1px solid color-mix(in srgb, var(--danger) 30%, transparent);
  background: var(--danger-bg);
  color: var(--danger);
  font-size: 13px;
}
.skydive-perm-banner {
  margin-top: 12px;
  padding: 12px 14px;
  border-radius: var(--radius-sm);
  border: 1px solid color-mix(in srgb, var(--warning) 35%, transparent);
  border-left: 3px solid var(--warning);
  background: var(--warning-bg);
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  font-size: 13px;
}
.skydive-perm-text { flex: 1; min-width: 240px; line-height: 1.5; }
.skydive-perm-actions { display: flex; gap: 8px; flex-wrap: wrap; }
.skydive-modes { display: flex; gap: 6px; }
.skydive-input-wrap { min-width: 280px; }
.skydive-input-wrap .input { width: 100%; }
.skydive-command-box { display: flex; gap: 8px; margin-top: 14px; align-items: center; }
.skydive-input { flex: 1; }
.skydive-goal { margin-top: 10px; font-size: 13px; color: var(--text-muted); display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.skydive-ws-tag { font-size: 11px; padding: 1px 7px; border-radius: var(--radius-full); background: var(--bg-tertiary); color: var(--text-muted); }
.skydive-ws-tag.on { background: var(--success-bg); color: var(--success); }
.skydive-reply-card { border-color: color-mix(in srgb, var(--info) 38%, transparent); }
.skydive-reply-text { font-size: 13px; line-height: 1.6; white-space: pre-wrap; }
.skydive-plan-summary { font-size: 12px; color: var(--text-muted); margin-bottom: 8px; }
.skydive-plan-list { display: flex; flex-direction: column; gap: 6px; }
.skydive-plan-item { display: flex; align-items: center; gap: 8px; font-size: 13px; padding: 6px 10px; border-radius: var(--radius-xs); background: var(--bg-tertiary); }
.skydive-plan-item.st-done .skydive-plan-title { opacity: 0.65; text-decoration: line-through; }
.skydive-plan-item.st-done .skydive-plan-mark { color: var(--success); }
.skydive-plan-item.st-in_progress { background: var(--info-bg); color: var(--info); font-weight: 600; }
.skydive-plan-item.st-failed,
.skydive-plan-item.st-blocked { background: var(--danger-bg); color: var(--danger); }
.skydive-plan-mark { width: 14px; text-align: center; }
.skydive-approval-body { display: flex; flex-direction: column; gap: 10px; }
.skydive-approval-grid { display: grid; grid-template-columns: auto 1fr; gap: 6px 12px; font-size: 13px; }
.skydive-approval-label { color: var(--text-muted); }
.skydive-approval-reason { white-space: pre-wrap; word-break: break-word; }
.skydive-approval-toggle { margin-bottom: 2px; }
.skydive-pre {
  margin: 0;
  padding: 10px;
  border-radius: var(--radius-sm);
  background: var(--bg-tertiary);
  border: 1px solid var(--border-light);
  font-family: var(--font-mono);
  font-size: 12px;
  overflow-x: auto;
}
.skydive-approval-actions { display: flex; gap: 8px; }
.skydive-empty { padding: 24px; }
.skydive-audit-list { display: flex; flex-direction: column; gap: 8px; max-height: 360px; overflow-y: auto; }
.skydive-audit-item {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12px;
  padding: 6px 10px;
  border-radius: var(--radius-xs);
  background: var(--bg-tertiary);
}
.skydive-audit-time { color: var(--text-muted); white-space: nowrap; font-family: var(--font-mono); font-size: 11px; }
.skydive-audit-detail { flex: 1; word-break: break-all; }
.skydive-audit-meta { font-size: 11px; color: var(--text-muted); white-space: nowrap; }
.skydive-status-badge { font-weight: 600; white-space: nowrap; }
.skydive-status-ok { background: var(--success-bg); color: var(--success); }
.skydive-status-err { background: var(--danger-bg); color: var(--danger); }
.skydive-status-warn { background: var(--warning-bg); color: var(--warning); }
.skydive-status-muted { background: var(--bg-tertiary); color: var(--text-muted); }
</style>
