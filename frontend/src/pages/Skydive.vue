<script setup>
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { endpoints, request, getApiKey } from '@/api.js'
import { useToastStore } from '@/stores/toast.js'
import { useConfirm } from '@/composables/useDialog.js'
import Icon from '@/components/Icon.vue'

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
  if (!active.value) return '空闲'
  if (paused.value) return '已暂停'
  if (loopRunning.value) {
    const st = String(session.value?.state || '').toLowerCase()
    if (st === 'planning') return '规划中'
    if (st === 'executing') return '执行中'
    if (st === 'observing') return '等待画面'
    return '运行中'
  }
  return '已空闲'
})
const currentModeLabel = computed(() => {
  const m = session.value?.mode || mode.value
  if (m === 'drive') return '接管控制 (Drive)'
  if (m === 'guide') return '引导模式 (Guide)'
  if (m === 'dry_run') return '演练模式 (Dry Run)'
  return m
})

function _extractErr(err, fallback = '操作失败') {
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
    lastError.value = _extractErr(err, '获取桌面操作状态失败')
  }
}

async function startSession() {
  const goal = goalInput.value.trim()
  if (!goal) {
    toast.show('请输入要执行的桌面任务目标', 'error')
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
    toast.show('桌面操作会话已启动', 'success')
    goalInput.value = ''
    await refresh()
  } catch (err) {
    const msg = _extractErr(err, '启动失败')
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
    toast.show('指令已发送', 'success')
    instructionInput.value = ''
    await refresh()
  } catch (err) {
    const msg = _extractErr(err, '发送指令失败')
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
    toast.show(`已切换为 ${nextMode}`, 'success')
    await refresh()
  } catch (err) {
    mode.value = prevMode
    toast.show(_extractErr(err, '切换模式失败'), 'error')
  } finally {
    busy.value = false
  }
}

async function pauseOnly(reason = 'cancel_approval') {
  if (!active.value) return
  busy.value = true
  try {
    await endpoints.skydivePause(reason)
    toast.show('已暂停并取消待确认动作', 'info')
    await refresh()
  } catch (err) {
    toast.show(_extractErr(err, '暂停失败'), 'error')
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
      toast.show('已恢复运行', 'success')
    } else {
      await endpoints.skydivePause('manual_pause')
      toast.show('已暂停', 'info')
    }
    await refresh()
  } catch (err) {
    toast.show(_extractErr(err, '操作失败'), 'error')
  } finally {
    busy.value = false
  }
}

async function stopSession() {
  if (!(await confirm('确定停止当前桌面操作会话？', '停止确认'))) return
  busy.value = true
  try {
    await endpoints.skydiveStop('manual_stop')
    toast.show('已停止桌面操作', 'info')
    await refresh()
  } catch (err) {
    toast.show(_extractErr(err, '停止失败'), 'error')
  } finally {
    busy.value = false
  }
}

async function resetContext() {
  if (!(await confirm('确定重置桌面操作模型上下文？未完成的步骤上下文将被清空。', '重置确认'))) return
  busy.value = true
  try {
    await endpoints.skydiveResetContext()
    toast.show('桌面操作模型上下文已重置', 'success')
    await refresh()
  } catch (err) {
    toast.show(_extractErr(err, '重置上下文失败'), 'error')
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
    toast.show(_extractErr(err, '切换 Skydive 悬浮指令框失败'), 'error')
  }
}

async function approvePending() {
  const token = pendingAction.value?.token
  if (!token) return
  busy.value = true
  try {
    await endpoints.skydiveApprove(token, true)
    toast.show('已批准并继续执行', 'success')
    await refresh()
  } catch (err) {
    toast.show(_extractErr(err, '批准失败'), 'error')
  } finally {
    busy.value = false
  }
}

function formatStatusLabel(st) {
  const v = String(st || '').toLowerCase()
  if (!v) return '未知'
  if (v === 'executed' || v === 'ok' || v === 'success' || v === 'done') return '成功'
  if (v === 'failed' || v === 'error') return '失败'
  if (v === 'rejected' || v === 'blocked') return '已拦截'
  if (v === 'cancelled' || v === 'canceled') return '已取消'
  if (v === 'pending' || v === 'running') return '执行中'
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
    axPermissionGuide.value = ax?.message || ax?.guide || '请在 系统设置 → 隐私与安全性 → 辅助功能 中开启对应应用并重启后生效'
  } catch {
    // 忽略权限查询失败，避免影响主流程展示
  }
}

async function openAxSettings() {
  try {
    await endpoints.openSystemSettings('accessibility')
    toast.show('已打开系统设置 → 隐私与安全性 → 辅助功能，勾选后重启生效', 'info')
  } catch (err) {
    toast.show(_extractErr(err, '无法自动打开系统设置，请手动前往 系统设置 → 隐私与安全性 → 辅助功能'), 'error')
  }
}

async function requestAxPrompt() {
  try {
    await endpoints.requestSystemPermissions(['accessibility'])
    toast.show('已触发系统授权提示并打开辅助功能设置，勾选后重启生效', 'info')
    await checkPermissions()
  } catch (err) {
    toast.show(_extractErr(err, '触发系统授权失败'), 'error')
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
      <h2>桌面操作 (Skydive)</h2>
      <span class="skydive-subtitle">独立桌面控制通道 · 与桌宠对话完全分离</span>
      <button class="btn btn-sm skydive-dialog-btn" @click="toggleFloatingDialog" title="显示或隐藏桌面毛玻璃指令悬浮框">
        <Icon name="message-square" :size="14" /> 悬浮指令框
      </button>
    </div>

    <div class="page-body">
      <div class="stat-grid stat-grid-4">
        <div class="stat-card" :class="{ 'skydive-running': active && !paused }">
          <div class="stat-icon"><Icon :name="active ? (paused ? 'pause' : 'circle') : 'stop'" :size="18" /></div>
          <div class="stat-value">{{ currentStateLabel }}</div>
          <div class="stat-label">会话状态</div>
        </div>
        <div class="stat-card">
          <div class="stat-icon"><Icon name="monitor" :size="18" /></div>
          <div class="stat-value stat-value-sm">{{ currentModeLabel }}</div>
          <div class="stat-label">控制模式</div>
        </div>
        <div class="stat-card">
          <div class="stat-icon"><Icon name="clock" :size="18" /></div>
          <div class="stat-value">{{ stepCount }}</div>
          <div class="stat-label">执行步数</div>
        </div>
        <div class="stat-card">
          <div class="stat-icon"><Icon name="shield" :size="18" /></div>
          <div class="stat-value">{{ pendingAction ? '待确认' : '无' }}</div>
          <div class="stat-label">审批状态</div>
        </div>
      </div>

      <div v-if="axPermissionMissing" class="skydive-perm-banner">
        <div class="skydive-perm-text">
          <strong>需要「辅助功能」权限才能操作桌面：</strong>
          <span>{{ axPermissionGuide }}</span>
        </div>
        <div class="skydive-perm-actions">
          <button class="btn btn-primary btn-sm" @click="openAxSettings">一键打开辅助功能设置</button>
          <button class="btn btn-sm" @click="requestAxPrompt">弹出系统授权</button>
          <button class="btn btn-sm" @click="checkPermissions">重新检测</button>
        </div>
      </div>

      <div v-if="lastError" class="skydive-error">{{ lastError }}</div>

      <div class="card dash-mt">
        <div class="card-header">控制面板</div>

        <div class="setting-row">
          <div class="lbl">
            <div class="t">控制模式</div>
            <div class="d">接管模式会直接操作鼠标键盘；引导模式仅高亮提示</div>
          </div>
          <div class="setting-ctl skydive-modes">
            <button class="btn btn-sm" :class="{ 'btn-primary': mode === 'drive' }" @click="switchMode('drive')">Drive</button>
            <button class="btn btn-sm" :class="{ 'btn-primary': mode === 'guide' }" @click="switchMode('guide')">Guide</button>
            <button class="btn btn-sm" :class="{ 'btn-primary': mode === 'dry_run' }" @click="switchMode('dry_run')">Dry Run</button>
          </div>
        </div>

        <div class="setting-row">
          <div class="lbl">
            <div class="t">授权应用（可选）</div>
            <div class="d">留空表示允许当前桌面操作；多个应用用逗号分隔</div>
          </div>
          <div class="setting-ctl skydive-input-wrap">
            <input
              v-model="allowedAppsInput"
              class="input"
              type="text"
              placeholder="例如：Safari, Chrome, Code"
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
              placeholder="输入桌面操作任务，例如：打开浏览器搜索天气"
              @keyup.enter="startSession"
            />
            <button class="btn btn-primary btn-sm" :disabled="busy" @click="startSession">
              <Icon name="play" :size="14" /> 启动任务
            </button>
          </template>
          <template v-else>
            <input
              v-model="instructionInput"
              class="input skydive-input"
              type="text"
              placeholder="向当前会话发送追加指令…"
              @keyup.enter="sendInstruction"
            />
            <button class="btn btn-primary btn-sm" :disabled="busy" @click="sendInstruction">
              <Icon name="send" :size="14" /> 发送
            </button>
            <button class="btn btn-sm" :disabled="busy" @click="togglePause">
              <Icon :name="paused ? 'play' : 'pause'" :size="14" /> {{ paused ? '恢复' : '暂停' }}
            </button>
            <button class="btn btn-sm btn-danger" :disabled="busy" @click="stopSession">
              <Icon name="stop" :size="14" /> 停止
            </button>
            <button class="btn btn-sm" :disabled="busy" @click="resetContext">
              重置上下文
            </button>
          </template>
        </div>

        <div class="skydive-goal">
          <span v-if="session?.goal"><strong>当前目标：</strong>{{ session.goal }}</span>
          <span v-else class="skydive-subtitle">等待任务</span>
          <span class="skydive-ws-tag" :class="{ on: wsConnected }">{{ wsConnected ? 'WS 实时' : '轮询' }}</span>
        </div>
      </div>

      <div v-if="lastMessage && lastMessage.text" class="card dash-mt skydive-reply-card">
        <div class="card-header">{{ lastMessage.kind === 'ask' || lastMessage.kind === 'ask_user' ? '需要确认' : lastMessage.kind === 'show_dialog' ? 'AI 提示' : 'AI 回复' }}</div>
        <div class="skydive-reply-text">{{ lastMessage.text }}</div>
      </div>

      <div v-if="taskPlan && taskPlan.items && taskPlan.items.length" class="card dash-mt">
        <div class="card-header">执行待办 (rev {{ taskPlan.revision }})</div>
        <div v-if="taskPlan.plan_summary" class="skydive-plan-summary">{{ taskPlan.plan_summary }}</div>
        <div class="skydive-plan-list">
          <div v-for="item in taskPlan.items" :key="item.id" class="skydive-plan-item" :class="`st-${item.status}`">
            <span class="skydive-plan-mark">{{ item.status === 'done' ? '✓' : item.status === 'in_progress' ? '▸' : (item.status === 'failed' || item.status === 'blocked') ? '!' : '○' }}</span>
            <span>{{ item.id }}. {{ item.title }}</span>
          </div>
        </div>
      </div>

      <div v-if="pendingAction" class="card dash-mt skydive-approval">
        <div class="card-header">待确认动作</div>
        <div class="skydive-approval-body">
          <div style="display:grid;grid-template-columns:auto 1fr;gap:6px 12px;font-size:13px;margin-bottom:10px">
            <template v-if="pendingAction.action || pendingAction.kind">
              <span style="color:var(--text-muted)">动作类型</span>
              <strong>{{ pendingAction.action || pendingAction.kind }}</strong>
            </template>
            <template v-if="pendingAction.target || pendingAction.app">
              <span style="color:var(--text-muted)">目标</span>
              <span>{{ pendingAction.target || pendingAction.app }}</span>
            </template>
            <template v-if="pendingAction.reason || pendingAction.summary || pendingAction.detail || pendingAction.message">
              <span style="color:var(--text-muted)">说明</span>
              <span style="white-space:pre-wrap">{{ pendingAction.reason || pendingAction.summary || pendingAction.detail || pendingAction.message }}</span>
            </template>
          </div>
          <div style="margin-bottom:8px">
            <button type="button" class="btn btn-sm" @click="showRawApproval = !showRawApproval">
              {{ showRawApproval ? '收起原始参数' : '查看原始参数（已脱敏）' }}
            </button>
          </div>
          <pre v-if="showRawApproval" class="skydive-pre">{{ JSON.stringify(sanitizedPendingAction, null, 2) }}</pre>
          <div class="skydive-approval-actions">
            <button class="btn btn-primary btn-sm" :disabled="busy" @click="approvePending">批准执行</button>
            <button class="btn btn-sm" :disabled="busy" @click="pauseOnly('cancel_approval')">暂停并取消</button>
          </div>
        </div>
      </div>

      <div class="card dash-mt">
        <div class="card-header">执行记录 ({{ auditList.length }})</div>
        <div v-if="auditList.length === 0" class="empty-state skydive-empty">
          <p class="empty-text">暂无桌面操作记录</p>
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
.skydive-running { border-color: var(--success, #22c55e); }
.dash-mt { margin-top: 12px; }
.skydive-error {
  margin-top: 12px;
  padding: 10px 12px;
  border-radius: 8px;
  background: rgba(239, 68, 68, 0.12);
  color: #ef4444;
  font-size: 13px;
}
.skydive-perm-banner {
  margin-top: 12px;
  padding: 12px 14px;
  border-radius: 8px;
  border: 1px solid rgba(245, 158, 11, 0.4);
  background: rgba(245, 158, 11, 0.12);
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
.skydive-input-wrap { min-width: 240px; }
.skydive-command-box { display: flex; gap: 8px; margin-top: 14px; align-items: center; }
.skydive-input { flex: 1; }
.skydive-goal { margin-top: 10px; font-size: 13px; color: var(--text-muted); display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.skydive-ws-tag { font-size: 11px; padding: 1px 6px; border-radius: 999px; background: rgba(148, 163, 184, 0.16); color: var(--text-muted); }
.skydive-ws-tag.on { background: rgba(34, 197, 94, 0.16); color: #22c55e; }
.skydive-reply-card { border-color: rgba(56, 189, 248, 0.35); }
.skydive-reply-text { font-size: 13px; line-height: 1.6; white-space: pre-wrap; }
.skydive-plan-summary { font-size: 12px; color: var(--text-muted); margin-bottom: 8px; }
.skydive-plan-list { display: flex; flex-direction: column; gap: 6px; }
.skydive-plan-item { display: flex; align-items: center; gap: 8px; font-size: 13px; padding: 5px 8px; border-radius: 6px; background: var(--bg-secondary, rgba(127, 127, 127, 0.06)); }
.skydive-plan-item.st-done { opacity: 0.65; text-decoration: line-through; }
.skydive-plan-item.st-in_progress { background: rgba(59, 130, 246, 0.14); font-weight: 600; }
.skydive-plan-item.st-failed,
.skydive-plan-item.st-blocked { background: rgba(239, 68, 68, 0.14); color: #ef4444; }
.skydive-plan-mark { width: 14px; text-align: center; }
.skydive-approval-body { display: flex; flex-direction: column; gap: 10px; }
.skydive-pre {
  margin: 0;
  padding: 10px;
  border-radius: 8px;
  background: var(--bg-secondary, rgba(127, 127, 127, 0.08));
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
  padding: 6px 8px;
  border-radius: 6px;
  background: var(--bg-secondary, rgba(127, 127, 127, 0.06));
}
.skydive-audit-time { color: var(--text-muted); white-space: nowrap; }
.skydive-audit-detail { flex: 1; word-break: break-all; }
.btn-danger { color: #ef4444; }
.skydive-audit-meta { font-size: 11px; color: var(--text-muted); white-space: nowrap; }
.skydive-status-badge { font-weight: 600; white-space: nowrap; }
.skydive-status-ok { background: rgba(34, 197, 94, 0.16); color: #22c55e; }
.skydive-status-err { background: rgba(239, 68, 68, 0.16); color: #ef4444; }
.skydive-status-warn { background: rgba(245, 158, 11, 0.18); color: #f59e0b; }
.skydive-status-muted { background: rgba(148, 163, 184, 0.18); color: var(--text-muted); }
</style>
