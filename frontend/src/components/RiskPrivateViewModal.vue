<script setup>
defineOptions({ name: 'RiskPrivateViewModal' })
import { ref, computed, watch, onMounted, onUnmounted } from 'vue'
import { useI18n } from 'vue-i18n'
import { createRiskViewGrant } from '@/riskViewGrant.js'
import { endpoints } from '@/api.js'
import Icon from './Icon.vue'

const props = defineProps({
  sessionId: { type: String, default: '' },
  runId: { type: String, default: '' },
  members: { type: Array, default: () => [] },
  liveRuns: { type: Array, default: () => [] },
  privateIsolationReady: { type: Boolean, default: false },
  docked: { type: Boolean, default: false },
})
const emit = defineEmits(['close', 'select-run'])
const { t } = useI18n()

// 仅内存持有窗口 ID 与短期只读凭证，绝不落 localStorage / sessionStorage
const grant = createRiskViewGrant()
let _loadSeq = 0

const loading = ref(false)
const error = ref('')
const threads = ref([])
const apiMemberNames = ref({})
const selectedThreadId = ref('')
const messages = ref([])
const decisions = ref([])
const deletingId = ref('')

const memberNameMap = computed(() => {
  const map = new Map()
  for (const [id, name] of Object.entries(apiMemberNames.value || {})) {
    if (id && name) map.set(id, name)
  }
  for (const m of props.members || []) {
    if (m?.id && m?.name) map.set(m.id, m.name)
    if (m?.member_id && m?.display_name) map.set(m.member_id, m.display_name)
  }
  return map
})

function memberLabel(id) {
  return memberNameMap.value.get(id) || id || '?'
}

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

function resetSecrets() {
  _loadSeq++
  grant.clear()
  loading.value = false
  deletingId.value = ''
  threads.value = []
  apiMemberNames.value = {}
  selectedThreadId.value = ''
  messages.value = []
  decisions.value = []
  error.value = ''
}

async function ensureGrantAndLoadThreads() {
  if (!props.privateIsolationReady || !props.sessionId || !props.runId) {
    resetSecrets()
    return
  }
  const seq = ++_loadSeq
  loading.value = true
  error.value = ''
  try {
    const token = await grant.acquire(props.sessionId, props.runId)
    if (seq !== _loadSeq) return
    if (!token) throw new Error(t('riskPrivate.grantFailed'))
    const r = await endpoints.riskViewThreads(props.sessionId, props.runId, grant.token, grant.windowId)
    if (seq !== _loadSeq) return
    const items = Array.isArray(r?.data?.items) ? r.data.items : []
    if (r?.data?.members && typeof r.data.members === 'object') {
      apiMemberNames.value = { ...apiMemberNames.value, ...r.data.members }
    }
    threads.value = items
    if (!items.length) {
      selectedThreadId.value = ''
      messages.value = []
      decisions.value = []
      return
    }
    const nextId = items.some(x => x.thread_id === selectedThreadId.value)
      ? selectedThreadId.value
      : items[0].thread_id
    selectedThreadId.value = nextId
    await loadMessages(nextId, seq)
  } catch (e) {
    if (seq !== _loadSeq) return
    if ([401, 403, 404].includes(e?.status)) resetSecrets()
    const msg = e?.body?.error?.message || e?.message || String(e)
    error.value = msg
  } finally {
    if (seq === _loadSeq) loading.value = false
  }
}

async function loadMessages(threadId, parentSeq = null) {
  if (!props.privateIsolationReady || !threadId || !grant.token) return
  const seq = parentSeq ?? ++_loadSeq
  if (parentSeq == null) {
    loading.value = true
    error.value = ''
  }
  try {
    const r = await endpoints.riskViewMessages(
      props.sessionId,
      props.runId,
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
    error.value = e?.body?.error?.message || e?.message || String(e)
  } finally {
    if (parentSeq == null && seq === _loadSeq) loading.value = false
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
    await endpoints.riskViewDeleteThread(props.sessionId, props.runId, threadId)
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

function openStandaloneWindow() {
  if (!props.sessionId || !props.runId) return
  const sid = encodeURIComponent(props.sessionId)
  const rid = encodeURIComponent(props.runId)
  const target = `${window.location.origin}${window.location.pathname}#/risk-private/${sid}/${rid}`
  try {
    window.open(target, '_blank', 'noopener,noreferrer,width=920,height=640')
  } catch {}
  if (props.docked) {
    emit('close')
  }
}

onMounted(() => {
  window.addEventListener('pagehide', resetSecrets)
  ensureGrantAndLoadThreads()
})
onUnmounted(() => {
  window.removeEventListener('pagehide', resetSecrets)
  resetSecrets()
})

watch(() => [props.sessionId, props.runId, props.privateIsolationReady], () => {
  resetSecrets()
  ensureGrantAndLoadThreads()
})
</script>

<template>
  <component
    :is="docked ? 'aside' : 'div'"
    :class="docked ? 'rpv-docked' : 'rpv-backdrop'"
    data-testid="risk-private-modal"
    @click.self="!docked && emit('close')"
  >
    <div :class="docked ? 'rpv-docked-inner' : 'rpv-window'" :role="docked ? 'complementary' : 'dialog'" :aria-modal="!docked">
      <header class="rpv-head">
        <div class="rpv-head-left">
          <Icon name="lock" :size="14" />
          <span class="rpv-title">{{ $t('riskPrivate.title') }}</span>
          <span class="rpv-badge">{{ $t('riskPrivate.readOnlyBadge') }}</span>
        </div>
        <div class="rpv-head-right">
          <button
            v-if="sessionId && runId"
            type="button"
            class="chat-btn-icon"
            data-testid="rpv-open-window"
            :title="$t('riskPrivate.openWindow')"
            @click="openStandaloneWindow"
          >
            <Icon name="external-link" :size="14" />
          </button>
          <button
            v-if="privateIsolationReady"
            type="button"
            class="chat-btn-icon"
            :disabled="loading"
            :title="$t('riskPrivate.refresh')"
            @click="ensureGrantAndLoadThreads"
          >
            <Icon name="refresh" :size="14" />
          </button>
          <button
            type="button"
            class="chat-btn-icon"
            data-testid="rpv-close"
            :title="$t('common.close')"
            @click="emit('close')"
          >
            <Icon name="close" :size="14" />
          </button>
        </div>
      </header>

      <div v-if="docked && liveRuns.length > 1" class="rpv-run-bar" data-testid="rpv-run-bar">
        <button
          v-for="r in liveRuns"
          :key="r.runId"
          type="button"
          class="rpv-run-chip"
          :class="{ active: r.runId === runId }"
          @click="emit('select-run', r.runId)"
        >
          {{ r.runId }}
        </button>
      </div>

      <div v-if="!privateIsolationReady" class="rpv-locked" data-testid="rpv-locked">
        <Icon name="shield" :size="28" />
        <h3>{{ $t('riskPrivate.isolationLocked') }}</h3>
        <p>{{ $t('riskPrivate.isolationLockedDesc') }}</p>
      </div>

      <div v-else class="rpv-layout">
        <aside class="rpv-sidebar">
          <div class="rpv-sidebar-title">{{ $t('riskPrivate.threadList') }}</div>
          <div v-if="!threads.length && !loading" class="rpv-empty">{{ $t('riskPrivate.noThreads') }}</div>
          <div
            v-for="th in threads"
            :key="th.thread_id"
            class="rpv-thread-item"
            :class="{ active: th.thread_id === selectedThreadId }"
            :data-testid="'rpv-thread-' + th.thread_id"
            @click="selectThread(th.thread_id)"
          >
            <div class="rpv-thread-main">
              <div class="rpv-thread-pair">
                {{ memberLabel(th.member_lo) }} ↔ {{ memberLabel(th.member_hi) }}
              </div>
              <div class="rpv-thread-meta">
                {{ $t('riskPrivate.msgCount', { count: th.last_seq || 0 }) }}
              </div>
            </div>
            <button
              type="button"
              class="rpv-del-btn"
              :disabled="deletingId === th.thread_id"
              :data-testid="'rpv-del-' + th.thread_id"
              :title="$t('riskPrivate.deleteThread')"
              @click.stop="deleteThread(th.thread_id)"
            >
              <Icon name="trash" :size="12" />
            </button>
          </div>
        </aside>

        <section class="rpv-chat">
          <div v-if="error" class="rpv-error" data-testid="rpv-error">{{ error }}</div>
          <div v-if="loading && !messages.length" class="rpv-empty">{{ $t('riskPrivate.loading') }}</div>
          <div v-else-if="!activeThread" class="rpv-empty">{{ $t('riskPrivate.selectThread') }}</div>
          <div v-else-if="!messages.length" class="rpv-empty">{{ $t('riskPrivate.noMessages') }}</div>
          <div v-else class="rpv-messages">
            <div
              v-for="msg in messages"
              :key="msg.message_id"
              class="rpv-bubble-row"
              :class="{ right: isRightBubble(msg) }"
              :data-testid="'rpv-msg-' + msg.message_id"
            >
              <div class="rpv-bubble">
                <div class="rpv-bubble-meta">
                  <span class="rpv-sender">{{ memberLabel(msg.sender_id) }}</span>
                  <span v-if="msg.round_no" class="rpv-round">{{ $t('riskBoard.roundLabel', { n: msg.round_no }) }}</span>
                  <span v-if="formatTime(msg.created_at)" class="rpv-time">{{ formatTime(msg.created_at) }}</span>
                </div>
                <div class="rpv-bubble-body">{{ msg.body }}</div>
                <div v-if="decisionsByMsg.get(msg.message_id)?.length" class="rpv-decisions">
                  <span
                    v-for="dec in decisionsByMsg.get(msg.message_id)"
                    :key="dec.message_id + '_' + dec.recipient_id"
                    class="rpv-dec-chip"
                  >
                    {{ memberLabel(dec.recipient_id) }}: {{ decisionText(dec.decision) }}
                  </span>
                </div>
              </div>
            </div>
          </div>
        </section>
      </div>

      <footer class="rpv-foot">
        {{ $t('riskPrivate.footerNotice') }}
      </footer>
    </div>
  </component>
</template>

<style scoped>
.rpv-docked {
  width: 400px;
  max-width: 44vw;
  min-width: 310px;
  height: 100%;
  flex-shrink: 0;
  border-left: 1px solid var(--border, rgba(128, 128, 128, 0.22));
  background: var(--bg-secondary, #ffffff);
  color: var(--text-primary, #0f1115);
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

.rpv-docked-inner {
  width: 100%;
  height: 100%;
  display: flex;
  flex-direction: column;
  min-height: 0;
}

.rpv-docked .rpv-layout {
  flex-direction: column;
}

.rpv-docked .rpv-sidebar {
  width: 100%;
  max-height: 132px;
  border-right: none;
  border-bottom: 1px solid var(--border, rgba(128, 128, 128, 0.18));
}

.rpv-docked .rpv-bubble {
  max-width: 90%;
}

.rpv-run-bar {
  display: flex;
  gap: 6px;
  padding: 6px 12px;
  overflow-x: auto;
  border-bottom: 1px solid var(--border, rgba(128, 128, 128, 0.16));
  flex-shrink: 0;
}

.rpv-run-chip {
  font-size: 11px;
  font-family: monospace;
  padding: 2px 8px;
  border-radius: 999px;
  border: 1px solid var(--border, rgba(128, 128, 128, 0.28));
  background: transparent;
  color: inherit;
  cursor: pointer;
  white-space: nowrap;
}

.rpv-run-chip.active {
  background: rgba(59, 130, 246, 0.16);
  border-color: rgba(59, 130, 246, 0.45);
}

.rpv-backdrop {
  position: fixed;
  inset: 0;
  z-index: 1200;
  background: rgba(0, 0, 0, 0.56);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 20px;
}

.rpv-window {
  width: min(860px, 94vw);
  height: min(600px, 86vh);
  background: var(--bg-secondary, #ffffff);
  color: var(--text-primary, #0f1115);
  border: 1px solid var(--border, rgba(128, 128, 128, 0.28));
  border-radius: 12px;
  display: flex;
  flex-direction: column;
  overflow: hidden;
  box-shadow: 0 20px 60px rgba(0, 0, 0, 0.45);
}

.rpv-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 10px 14px;
  border-bottom: 1px solid var(--border, rgba(128, 128, 128, 0.2));
}

.rpv-head-left, .rpv-head-right {
  display: flex;
  align-items: center;
  gap: 8px;
}

.rpv-title { font-size: 13.5px; font-weight: 600; }

.rpv-badge {
  font-size: 10.5px;
  padding: 1px 7px;
  border-radius: 999px;
  background: var(--warning-bg);
  color: var(--warning);
}

.rpv-locked {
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

.rpv-locked h3 { margin: 0; font-size: 15px; }
.rpv-locked p { margin: 0; font-size: 12.5px; max-width: 420px; line-height: 1.6; opacity: 0.78; }

.rpv-layout {
  flex: 1;
  display: flex;
  min-height: 0;
}

.rpv-sidebar {
  width: 240px;
  flex-shrink: 0;
  border-right: 1px solid var(--border, rgba(128, 128, 128, 0.18));
  overflow-y: auto;
  padding: 8px;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.rpv-sidebar-title {
  font-size: 11px;
  font-weight: 600;
  opacity: 0.65;
  padding: 4px 6px;
}

.rpv-thread-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  padding: 8px;
  border-radius: 8px;
  cursor: pointer;
  border: 1px solid transparent;
}

.rpv-thread-item:hover { background: var(--bg-hover); }
.rpv-thread-item.active {
  background: var(--info-bg);
  border-color: color-mix(in srgb, var(--info) 38%, transparent);
}

.rpv-thread-main { min-width: 0; flex: 1; }
.rpv-thread-pair { font-size: 12px; font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.rpv-thread-meta { font-size: 10.5px; opacity: 0.62; margin-top: 2px; }

.rpv-del-btn {
  background: none;
  border: none;
  color: inherit;
  opacity: 0.5;
  cursor: pointer;
  padding: 4px;
  border-radius: 4px;
}
.rpv-del-btn:hover { opacity: 1; color: var(--danger); }

.rpv-chat {
  flex: 1;
  overflow-y: auto;
  padding: 12px 16px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.rpv-messages { display: flex; flex-direction: column; gap: 10px; }

.rpv-bubble-row { display: flex; justify-content: flex-start; }
.rpv-bubble-row.right { justify-content: flex-end; }

.rpv-bubble {
  max-width: 78%;
  padding: 8px 11px;
  border-radius: 10px;
  border: 1px solid var(--border, rgba(128, 128, 128, 0.2));
  background: var(--bg-tertiary, rgba(128, 128, 128, 0.08));
}

.rpv-bubble-row.right .rpv-bubble {
  background: var(--info-bg);
  border-color: color-mix(in srgb, var(--info) 32%, transparent);
}

.rpv-bubble-meta {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 10.5px;
  opacity: 0.7;
  margin-bottom: 4px;
}

.rpv-sender { font-weight: 600; opacity: 1; }
.rpv-bubble-body { font-size: 12.5px; line-height: 1.5; white-space: pre-wrap; word-break: break-word; }

.rpv-decisions { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 6px; }
.rpv-dec-chip {
  font-size: 10px;
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--success-bg);
  color: var(--success);
}

.rpv-empty {
  font-size: 12px;
  opacity: 0.65;
  text-align: center;
  padding: 20px 8px;
}

.rpv-error {
  font-size: 12px;
  color: var(--danger);
  padding: 6px 10px;
  border-radius: 6px;
  background: var(--danger-bg);
}

.rpv-foot {
  font-size: 11px;
  opacity: 0.65;
  padding: 7px 14px;
  border-top: 1px solid var(--border, rgba(128, 128, 128, 0.16));
}
</style>
