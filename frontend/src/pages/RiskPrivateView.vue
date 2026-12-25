<script setup>
defineOptions({ name: 'RiskPrivateView' })
import { ref, computed, watch, onMounted, onUnmounted } from 'vue'
import { useRoute } from 'vue-router'
import { useI18n } from 'vue-i18n'
import { createRiskViewGrant } from '@/riskViewGrant.js'
import { endpoints } from '@/api.js'
import Icon from '@/components/Icon.vue'

const route = useRoute()
const { t } = useI18n()

const sessionId = computed(() => String(route.params.sessionId || '').trim())
const runId = computed(() => String(route.params.runId || '').trim())

const ACTIVE_RUN_STATES = new Set(['preparing', 'discussing', 'reviewing', 'finalizing'])
const POLL_INTERVAL_MS = 2500

// 独立窗口专用：仅内存持有窗口 ID 与短期只读凭证，绝不落 localStorage / sessionStorage / URL
const grant = createRiskViewGrant()
let _loadSeq = 0
let _pollTimer = null
let _pollInFlight = false

const loading = ref(false)
const isolationReady = ref(false)
const error = ref('')
const threads = ref([])
const memberNames = ref({})
const runStatus = ref('')
const selectedThreadId = ref('')
const messages = ref([])
const decisions = ref([])
const deletingId = ref('')

const activeThread = computed(() =>
  threads.value.find(th => th.thread_id === selectedThreadId.value) || null
)

const decisionsByMsg = computed(() => {
  const map = new Map()
  for (const d of decisions.value || []) {
    if (!d?.message_id) continue
    const list = map.get(d.message_id) || []
    list.push(d)
    map.set(d.message_id, list)
  }
  return map
})

function memberLabel(id) {
  if (!id) return '?'
  return memberNames.value[id] || id
}

function isRunActive(status) {
  return ACTIVE_RUN_STATES.has(String(status || '').toLowerCase())
}

function stopPolling() {
  if (_pollTimer !== null) {
    clearInterval(_pollTimer)
    _pollTimer = null
  }
  _pollInFlight = false
}

function syncPolling() {
  if (isolationReady.value && grant.token && isRunActive(runStatus.value)) {
    if (_pollTimer === null) {
      _pollTimer = setInterval(() => {
        pollIncremental()
      }, POLL_INTERVAL_MS)
    }
  } else {
    stopPolling()
  }
}

function mergeDecisions(incoming) {
  if (!Array.isArray(incoming) || !incoming.length) return
  const byKey = new Map()
  for (const d of decisions.value || []) {
    byKey.set(`${d?.message_id || ''}:${d?.recipient_id || ''}`, d)
  }
  for (const d of incoming) {
    byKey.set(`${d?.message_id || ''}:${d?.recipient_id || ''}`, d)
  }
  decisions.value = Array.from(byKey.values())
}

function mergeMessages(incoming) {
  if (!Array.isArray(incoming) || !incoming.length) return
  const seen = new Set(messages.value.map(m => m?.message_id))
  const next = [...messages.value]
  for (const m of incoming) {
    if (!m?.message_id || seen.has(m.message_id)) continue
    seen.add(m.message_id)
    next.push(m)
  }
  messages.value = next
}

function currentLastSeq() {
  let maxSeq = 0
  for (const m of messages.value || []) {
    const s = Number(m?.seq || 0)
    if (s > maxSeq) maxSeq = s
  }
  return maxSeq
}

function resetSecrets() {
  stopPolling()
  _loadSeq++
  const released = grant.clear()
  loading.value = false
  deletingId.value = ''
  threads.value = []
  memberNames.value = {}
  runStatus.value = ''
  selectedThreadId.value = ''
  messages.value = []
  decisions.value = []
  error.value = ''
  return released
}

async function checkIsolationAndLoad() {
  isolationReady.value = false
  resetSecrets()
  if (!sessionId.value || !runId.value) return
  const seq = _loadSeq
  loading.value = true
  try {
    const cfgRes = await endpoints.riskConfig()
    if (seq !== _loadSeq) return
    isolationReady.value = Boolean(cfgRes?.data?.capabilities?.private_isolation_ready)
  } catch {
    if (seq !== _loadSeq) return
    isolationReady.value = false
  }
  if (!isolationReady.value) {
    loading.value = false
    return
  }
  await ensureGrantAndLoadThreads(seq)
}

async function ensureGrantAndLoadThreads(parentSeq = null) {
  if (!isolationReady.value || !sessionId.value || !runId.value) {
    resetSecrets()
    return
  }
  const seq = parentSeq ?? ++_loadSeq
  if (parentSeq == null) {
    loading.value = true
    error.value = ''
  }
  try {
    const token = await grant.acquire(sessionId.value, runId.value)
    if (seq !== _loadSeq) return
    if (!token) throw new Error(t('riskPrivate.grantFailed'))
    const r = await endpoints.riskViewThreads(sessionId.value, runId.value, grant.token, grant.windowId)
    if (seq !== _loadSeq) return
    const items = Array.isArray(r?.data?.items) ? r.data.items : []
    if (r?.data?.members && typeof r.data.members === 'object') {
      memberNames.value = { ...memberNames.value, ...r.data.members }
    }
    if (typeof r?.data?.run_status === 'string') {
      runStatus.value = r.data.run_status
    }
    threads.value = items
    if (!items.length) {
      selectedThreadId.value = ''
      messages.value = []
      decisions.value = []
      syncPolling()
      return
    }
    const nextId = items.some(x => x.thread_id === selectedThreadId.value)
      ? selectedThreadId.value
      : items[0].thread_id
    selectedThreadId.value = nextId
    await loadMessages(nextId, seq)
    if (seq === _loadSeq) syncPolling()
  } catch (e) {
    if (seq !== _loadSeq) return
    if ([401, 403, 404].includes(e?.status)) resetSecrets()
    if (e?.status === 403) isolationReady.value = false
    error.value = e?.body?.error?.message || e?.message || String(e)
  } finally {
    if (seq === _loadSeq) loading.value = false
  }
}

async function loadMessages(threadId, parentSeq = null) {
  if (!isolationReady.value || !threadId || !grant.token) return
  const seq = parentSeq ?? ++_loadSeq
  if (parentSeq == null) {
    loading.value = true
    error.value = ''
  }
  try {
    const r = await endpoints.riskViewMessages(
      sessionId.value,
      runId.value,
      threadId,
      grant.token,
      grant.windowId,
      { afterSeq: 0, limit: 200 }
    )
    if (seq !== _loadSeq || selectedThreadId.value !== threadId) return
    messages.value = Array.isArray(r?.data?.messages) ? r.data.messages : []
    decisions.value = Array.isArray(r?.data?.decisions) ? r.data.decisions : []
  } catch (e) {
    if (seq !== _loadSeq) return
    if ([401, 403, 404].includes(e?.status)) resetSecrets()
    if (e?.status === 403) isolationReady.value = false
    error.value = e?.body?.error?.message || e?.message || String(e)
  } finally {
    if (parentSeq == null && seq === _loadSeq) loading.value = false
  }
}

async function pollIncremental() {
  if (_pollInFlight || !isolationReady.value || !sessionId.value || !runId.value || !grant.token) {
    return
  }
  const seq = _loadSeq
  _pollInFlight = true
  try {
    const r = await endpoints.riskViewThreads(sessionId.value, runId.value, grant.token, grant.windowId)
    if (seq !== _loadSeq) return
    const items = Array.isArray(r?.data?.items) ? r.data.items : []
    if (r?.data?.members && typeof r.data.members === 'object') {
      memberNames.value = { ...memberNames.value, ...r.data.members }
    }
    if (typeof r?.data?.run_status === 'string') {
      runStatus.value = r.data.run_status
    }
    threads.value = items
    if (!items.length) {
      selectedThreadId.value = ''
      messages.value = []
      decisions.value = []
      syncPolling()
      return
    }
    const stillValid = items.some(x => x.thread_id === selectedThreadId.value)
    if (!stillValid) {
      selectedThreadId.value = items[0].thread_id
      messages.value = []
      decisions.value = []
    }
    const tid = selectedThreadId.value
    if (tid) {
      const afterSeq = stillValid ? currentLastSeq() : 0
      const mr = await endpoints.riskViewMessages(
        sessionId.value,
        runId.value,
        tid,
        grant.token,
        grant.windowId,
        { afterSeq, limit: 200 }
      )
      if (seq !== _loadSeq || selectedThreadId.value !== tid) return
      mergeMessages(mr?.data?.messages)
      mergeDecisions(mr?.data?.decisions)
    }
    syncPolling()
  } catch (e) {
    if (seq !== _loadSeq) return
    if ([401, 403, 404].includes(e?.status)) {
      resetSecrets()
      if (e?.status === 403) isolationReady.value = false
    }
  } finally {
    _pollInFlight = false
  }
}

function selectThread(threadId) {
  if (threadId === selectedThreadId.value) return
  selectedThreadId.value = threadId
  messages.value = []
  decisions.value = []
  loadMessages(threadId)
}

async function deleteThread(threadId) {
  if (!threadId || deletingId.value) return
  const seq = ++_loadSeq
  loading.value = false
  deletingId.value = threadId
  error.value = ''
  try {
    await endpoints.riskViewDeleteThread(sessionId.value, runId.value, threadId)
    if (seq !== _loadSeq) return
    threads.value = threads.value.filter(th => th.thread_id !== threadId)
    if (selectedThreadId.value === threadId) {
      selectedThreadId.value = threads.value[0]?.thread_id || ''
      messages.value = []
      decisions.value = []
      if (selectedThreadId.value) await loadMessages(selectedThreadId.value)
    }
  } catch (e) {
    if (seq !== _loadSeq) return
    error.value = e?.body?.error?.message || e?.message || String(e)
  } finally {
    if (deletingId.value === threadId) deletingId.value = ''
  }
}

function isRightBubble(msg) {
  if (!activeThread.value) return false
  return msg?.sender_id === activeThread.value.member_hi
}

function formatTime(iso) {
  if (!iso) return ''
  const norm = /([zZ]|[+-]\d{2}:?\d{2})$/.test(iso) ? iso : iso + 'Z'
  const d = new Date(norm)
  if (Number.isNaN(d.getTime())) return ''
  return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })
}

function decisionText(code) {
  const k = String(code || '').toLowerCase()
  const key = 'riskPrivate.decision.' + k
  const val = t(key)
  return val === key ? code : val
}

async function closeWindow() {
  isolationReady.value = false
  await resetSecrets()
  try { window.close() } catch {}
}

function _onPageHide() {
  resetSecrets()
}

onMounted(() => {
  window.addEventListener('risk-native-close', closeWindow)
  window.addEventListener('pagehide', _onPageHide)
  window.addEventListener('beforeunload', _onPageHide)
  checkIsolationAndLoad()
})

onUnmounted(() => {
  window.removeEventListener('risk-native-close', closeWindow)
  window.removeEventListener('pagehide', _onPageHide)
  window.removeEventListener('beforeunload', _onPageHide)
  resetSecrets()
})

watch([sessionId, runId], () => {
  checkIsolationAndLoad()
})
</script>

<template>
  <main class="rpvp-page" data-testid="risk-private-page">
    <header class="rpvp-head">
      <div class="rpvp-head-left">
        <Icon name="lock" :size="15" />
        <h1 class="rpvp-title">{{ $t('riskPrivate.title') }}</h1>
        <span class="rpvp-badge">{{ $t('riskPrivate.readOnlyBadge') }}</span>
        <span v-if="runId" class="rpvp-run-id">{{ runId }}</span>
      </div>
      <div class="rpvp-head-right">
        <button
          v-if="isolationReady"
          type="button"
          class="chat-btn-icon"
          :disabled="loading"
          :title="$t('riskPrivate.refresh')"
          @click="ensureGrantAndLoadThreads()"
        >
          <Icon name="refresh" :size="14" />
        </button>
        <button
          type="button"
          class="chat-btn-icon"
          data-testid="rpvp-close"
          :title="$t('common.close')"
          @click="closeWindow"
        >
          <Icon name="close" :size="14" />
        </button>
      </div>
    </header>

    <div v-if="!isolationReady" class="rpvp-locked" data-testid="rpvp-locked">
      <Icon name="shield" :size="32" />
      <h2>{{ $t('riskPrivate.isolationLocked') }}</h2>
      <p>{{ $t('riskPrivate.isolationLockedDesc') }}</p>
    </div>

    <div v-else class="rpvp-layout">
      <aside class="rpvp-sidebar">
        <div class="rpvp-sidebar-title">{{ $t('riskPrivate.threadList') }}</div>
        <div v-if="!threads.length && !loading" class="rpvp-empty">{{ $t('riskPrivate.noThreads') }}</div>
        <div
          v-for="th in threads"
          :key="th.thread_id"
          class="rpvp-thread-item"
          :class="{ active: th.thread_id === selectedThreadId }"
          :data-testid="'rpvp-thread-' + th.thread_id"
          @click="selectThread(th.thread_id)"
        >
          <div class="rpvp-thread-main">
            <div class="rpvp-thread-pair">
              {{ memberLabel(th.member_lo) }} ↔ {{ memberLabel(th.member_hi) }}
            </div>
            <div class="rpvp-thread-meta">
              {{ $t('riskPrivate.msgCount', { count: th.last_seq || 0 }) }}
            </div>
          </div>
          <button
            type="button"
            class="rpvp-del-btn"
            :disabled="deletingId === th.thread_id"
            :data-testid="'rpvp-del-' + th.thread_id"
            :title="$t('riskPrivate.deleteThread')"
            @click.stop="deleteThread(th.thread_id)"
          >
            <Icon name="trash" :size="12" />
          </button>
        </div>
      </aside>

      <section class="rpvp-chat">
        <div v-if="error" class="rpvp-error" data-testid="rpvp-error">{{ error }}</div>
        <div v-if="loading && !messages.length" class="rpvp-empty">{{ $t('riskPrivate.loading') }}</div>
        <div v-else-if="!activeThread" class="rpvp-empty">{{ $t('riskPrivate.selectThread') }}</div>
        <div v-else-if="!messages.length" class="rpvp-empty">{{ $t('riskPrivate.noMessages') }}</div>
        <div v-else class="rpvp-messages">
          <div
            v-for="msg in messages"
            :key="msg.message_id"
            class="rpvp-bubble-row"
            :class="{ right: isRightBubble(msg) }"
            :data-testid="'rpvp-msg-' + msg.message_id"
          >
            <div class="rpvp-bubble">
              <div class="rpvp-bubble-meta">
                <span class="rpvp-sender">{{ memberLabel(msg.sender_id) }}</span>
                <span v-if="msg.round_no" class="rpvp-round">{{ $t('riskBoard.roundLabel', { n: msg.round_no }) }}</span>
                <span v-if="formatTime(msg.created_at)" class="rpvp-time">{{ formatTime(msg.created_at) }}</span>
              </div>
              <div class="rpvp-bubble-body">{{ msg.body }}</div>
              <div v-if="decisionsByMsg.get(msg.message_id)?.length" class="rpvp-decisions">
                <span
                  v-for="dec in decisionsByMsg.get(msg.message_id)"
                  :key="dec.message_id + '_' + dec.recipient_id"
                  class="rpvp-dec-chip"
                >
                  {{ memberLabel(dec.recipient_id) }}: {{ decisionText(dec.decision) }}
                </span>
              </div>
            </div>
          </div>
        </div>
      </section>
    </div>

    <footer class="rpvp-foot">
      {{ $t('riskPrivate.footerNotice') }}
    </footer>
  </main>
</template>

<style scoped>
.rpvp-page {
  width: 100vw;
  height: 100vh;
  display: flex;
  flex-direction: column;
  background: var(--bg-secondary, #ffffff);
  color: var(--text-primary, #0f1115);
  border-left: 1px solid var(--border, rgba(128, 128, 128, 0.2));
  overflow: hidden;
}

:global(body[data-theme="dark"]) .rpvp-page {
  --bg-secondary: #181c24;
  --bg-tertiary: #232833;
  --border: rgba(255, 255, 255, 0.14);
  --text-primary: #e6edf3;
  --text-secondary: #9aa4b2;
  --text-muted: #8b949e;
}

.rpvp-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 10px 16px;
  border-bottom: 1px solid var(--border, rgba(128, 128, 128, 0.2));
}

.rpvp-head-left, .rpvp-head-right {
  display: flex;
  align-items: center;
  gap: 8px;
}

.rpvp-title { margin: 0; font-size: 14px; font-weight: 600; }

.rpvp-badge {
  font-size: 10.5px;
  padding: 1px 7px;
  border-radius: 999px;
  background: rgba(245, 158, 11, 0.16);
  color: #f59e0b;
}

.rpvp-run-id {
  font-size: 11px;
  opacity: 0.55;
  font-family: monospace;
}

.rpvp-locked {
  flex: 1;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  text-align: center;
  padding: 24px;
  gap: 10px;
  opacity: 0.85;
}

.rpvp-locked h2 { margin: 0; font-size: 16px; }
.rpvp-locked p { margin: 0; font-size: 13px; max-width: 440px; line-height: 1.6; opacity: 0.78; }

.rpvp-layout {
  flex: 1;
  display: flex;
  min-height: 0;
}

.rpvp-sidebar {
  width: 260px;
  flex-shrink: 0;
  border-right: 1px solid var(--border, rgba(128, 128, 128, 0.18));
  overflow-y: auto;
  padding: 8px;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.rpvp-sidebar-title {
  font-size: 11px;
  font-weight: 600;
  opacity: 0.65;
  padding: 4px 6px;
}

.rpvp-thread-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  padding: 8px;
  border-radius: 8px;
  cursor: pointer;
  border: 1px solid transparent;
}

.rpvp-thread-item:hover { background: rgba(128, 128, 128, 0.1); }
.rpvp-thread-item.active {
  background: rgba(59, 130, 246, 0.14);
  border-color: rgba(59, 130, 246, 0.4);
}

.rpvp-thread-main { min-width: 0; flex: 1; }
.rpvp-thread-pair { font-size: 12.5px; font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.rpvp-thread-meta { font-size: 10.5px; opacity: 0.62; margin-top: 2px; }

.rpvp-del-btn {
  background: none;
  border: none;
  color: inherit;
  opacity: 0.5;
  cursor: pointer;
  padding: 4px;
  border-radius: 4px;
}
.rpvp-del-btn:hover { opacity: 1; color: #ef4444; }

.rpvp-chat {
  flex: 1;
  overflow-y: auto;
  padding: 14px 18px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.rpvp-messages { display: flex; flex-direction: column; gap: 10px; }
.rpvp-bubble-row { display: flex; justify-content: flex-start; }
.rpvp-bubble-row.right { justify-content: flex-end; }

.rpvp-bubble {
  max-width: 78%;
  padding: 8px 11px;
  border-radius: 10px;
  border: 1px solid var(--border, rgba(128, 128, 128, 0.2));
  background: var(--bg-tertiary, rgba(128, 128, 128, 0.08));
}

.rpvp-bubble-row.right .rpvp-bubble {
  background: rgba(59, 130, 246, 0.14);
  border-color: rgba(59, 130, 246, 0.32);
}

.rpvp-bubble-meta {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 10.5px;
  opacity: 0.7;
  margin-bottom: 4px;
}

.rpvp-sender { font-weight: 600; opacity: 1; }
.rpvp-bubble-body { font-size: 12.5px; line-height: 1.5; white-space: pre-wrap; word-break: break-word; }

.rpvp-decisions { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 6px; }
.rpvp-dec-chip {
  font-size: 10px;
  padding: 1px 6px;
  border-radius: 999px;
  background: rgba(16, 185, 129, 0.16);
  color: #10b981;
}

.rpvp-empty {
  font-size: 12px;
  opacity: 0.65;
  text-align: center;
  padding: 20px 8px;
}

.rpvp-error {
  font-size: 12px;
  color: #ef4444;
  padding: 6px 10px;
  border-radius: 6px;
  background: rgba(239, 68, 68, 0.1);
}

.rpvp-foot {
  font-size: 11px;
  opacity: 0.65;
  padding: 7px 16px;
  border-top: 1px solid var(--border, rgba(128, 128, 128, 0.16));
}

/* 停靠在 Cortex Qt 会话侧边栏（窄宽度 ~380-560px）时自动切为上下布局，保证气泡全宽可读 */
@media (max-width: 640px) {
  .rpvp-layout {
    flex-direction: column;
  }
  .rpvp-sidebar {
    width: 100%;
    max-height: 132px;
    border-right: none;
    border-bottom: 1px solid var(--border, rgba(128, 128, 128, 0.18));
    padding: 6px 10px;
  }
  .rpvp-chat {
    padding: 10px 12px;
  }
  .rpvp-bubble {
    max-width: 90%;
  }
}
</style>
