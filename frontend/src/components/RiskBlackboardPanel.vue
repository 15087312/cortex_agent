<script setup>
defineOptions({ name: 'RiskBlackboardPanel' })
import { ref, computed, watch, onMounted, nextTick } from 'vue'
import { useI18n } from 'vue-i18n'
import { endpoints } from '@/api.js'
import Icon from './Icon.vue'

const props = defineProps({
  sessionId: { type: String, default: '' },
  runId: { type: String, default: '' },
  liveRuns: { type: Array, default: () => [] },
  refreshTick: { type: Number, default: 0 },
})
const emit = defineEmits(['close', 'select-run'])
const { t } = useI18n()

const loading = ref(false)
const error = ref('')
const runs = ref([])
const selectedRunId = ref(props.runId || '')
const posts = ref([])
const roleFilter = ref('all')
const listEl = ref(null)

let _loadSeq = 0

const mergedRuns = computed(() => {
  const byId = new Map()
  for (const r of props.liveRuns || []) {
    if (!r?.runId) continue
    byId.set(r.runId, {
      run_id: r.runId,
      state: r.state || 'running',
      target_rounds: r.targetRounds || 0,
      completed_rounds: r.completedRounds || 0,
      created_at: r.createdAt || '',
      isLive: true,
    })
  }
  for (const r of runs.value || []) {
    if (!r?.run_id) continue
    const prev = byId.get(r.run_id)
    byId.set(r.run_id, {
      ...r,
      ...(prev ? { state: prev.state || r.state, completed_rounds: prev.completed_rounds || r.completed_rounds } : {}),
    })
  }
  return Array.from(byId.values())
})

const filteredPosts = computed(() => {
  if (roleFilter.value === 'all') return posts.value
  return posts.value.filter(p => String(p.sender_tier || '').toLowerCase() === roleFilter.value)
})

const groupedRounds = computed(() => {
  const map = new Map()
  for (const p of filteredPosts.value) {
    const rno = Number(p.round_no || 0)
    if (!map.has(rno)) map.set(rno, [])
    map.get(rno).push(p)
  }
  return Array.from(map.entries())
    .sort((a, b) => a[0] - b[0])
    .map(([roundNo, items]) => ({
      roundNo,
      items: items.slice().sort((a, b) => (a.public_seq || 0) - (b.public_seq || 0)),
    }))
})

const roleFilters = computed(() => [
  { key: 'all', label: t('riskBoard.filterAll') },
  { key: 'large', label: t('riskBoard.tier.large') },
  { key: 'supervisor', label: t('riskBoard.tier.supervisor') },
  { key: 'expert', label: t('riskBoard.tier.expert') },
  { key: 'user', label: t('riskBoard.tier.user') },
])

function maxSeq() {
  let max = 0
  for (const p of posts.value) {
    const s = Number(p.public_seq || 0)
    if (s > max) max = s
  }
  return max
}

function mergePosts(incoming) {
  if (!Array.isArray(incoming) || !incoming.length) return 0
  const byId = new Map(posts.value.map(p => [p.post_id, p]))
  let added = 0
  for (const p of incoming) {
    if (!p?.post_id) continue
    if (!byId.has(p.post_id)) added += 1
    byId.set(p.post_id, p)
  }
  posts.value = Array.from(byId.values()).sort((a, b) => (a.public_seq || 0) - (b.public_seq || 0))
  return added
}

async function loadRuns() {
  const sid = props.sessionId
  if (!sid) {
    runs.value = []
    return
  }
  try {
    const r = await endpoints.riskRuns(sid, 50)
    if (props.sessionId !== sid) return
    runs.value = Array.isArray(r?.data?.items) ? r.data.items : []
    if (!selectedRunId.value && mergedRuns.value.length) {
      selectedRunId.value = mergedRuns.value[0].run_id
    }
  } catch {
    if (props.sessionId === sid) runs.value = []
  }
}

async function loadBoard({ incremental = false } = {}) {
  const sid = props.sessionId
  const rid = selectedRunId.value
  if (!sid || !rid) {
    posts.value = []
    return
  }
  const seq = ++_loadSeq
  const wasNearBottom = (() => {
    const el = listEl.value
    if (!el) return true
    return el.scrollHeight - el.scrollTop - el.clientHeight < 100
  })()

  if (!incremental) {
    loading.value = true
    error.value = ''
  }
  try {
    let cursor = incremental ? maxSeq() : 0
    let totalAdded = 0
    for (let page = 0; page < 10; page++) {
      const r = await endpoints.riskBoard(sid, rid, { afterSeq: cursor, limit: 200 })
      if (seq !== _loadSeq || props.sessionId !== sid || selectedRunId.value !== rid) return
      if (r?.success === false) {
        throw new Error(r?.error?.message || 'load_failed')
      }
      const items = Array.isArray(r?.data?.items) ? r.data.items : []
      if (!incremental && page === 0) {
        posts.value = []
      }
      totalAdded += mergePosts(items)
      if (!r?.data?.has_more || !r?.data?.next_cursor || r.data.next_cursor <= cursor) {
        break
      }
      cursor = Number(r.data.next_cursor)
    }
    if (totalAdded > 0 && wasNearBottom) {
      await nextTick()
      if (listEl.value) listEl.value.scrollTop = listEl.value.scrollHeight
    }
  } catch (e) {
    if (seq !== _loadSeq) return
    error.value = String(e?.message || e)
  } finally {
    if (seq === _loadSeq) loading.value = false
  }
}

async function refreshAll() {
  await loadRuns()
  if (selectedRunId.value) {
    await loadBoard({ incremental: false })
  }
}

function onSelectRun(ev) {
  const rid = String(ev?.target?.value || '')
  selectedRunId.value = rid
  emit('select-run', rid)
  posts.value = []
  error.value = ''
  loadBoard({ incremental: false })
}

function avatarText(post) {
  const name = String(post?.sender_name || '').trim()
  if (name) return name.slice(0, 1).toUpperCase()
  const tier = String(post?.sender_tier || '').toLowerCase()
  if (tier === 'large') return 'C'
  if (tier === 'supervisor') return 'S'
  if (tier === 'expert') return 'E'
  if (tier === 'user') return 'U'
  return 'A'
}

function tierLabel(tier) {
  const k = String(tier || 'large').toLowerCase()
  const key = `riskBoard.tier.${k}`
  const val = t(key)
  return val === key ? k : val
}

function kindLabel(kind) {
  const k = String(kind || '').toLowerCase()
  if (!k) return ''
  const key = `riskBoard.kind.${k}`
  const val = t(key)
  return val === key ? k : val
}

function roundTitle(roundNo) {
  if (roundNo === 0) return t('riskBoard.goalRound')
  return t('riskBoard.roundLabel', { n: roundNo })
}

function formatRunLabel(r) {
  const idShort = String(r.run_id || '').slice(-8)
  const stKey = `riskCard.state.${r.state || 'running'}`
  const st = t(stKey)
  const stateText = st === stKey ? (r.state || '') : st
  const rounds = r.target_rounds ? ` · ${r.completed_rounds || 0}/${r.target_rounds}` : ''
  return `${idShort} · ${stateText}${rounds}`
}

function formatTime(iso) {
  if (!iso) return ''
  const norm = /([zZ]|[+-]\d{2}:?\d{2})$/.test(iso) ? iso : iso + 'Z'
  const d = new Date(norm)
  if (Number.isNaN(d.getTime())) return ''
  return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })
}

onMounted(refreshAll)

watch(() => props.sessionId, () => {
  selectedRunId.value = props.runId || ''
  posts.value = []
  error.value = ''
  refreshAll()
})

watch(() => props.runId, (next) => {
  if (next && next !== selectedRunId.value) {
    selectedRunId.value = next
    posts.value = []
    error.value = ''
    loadBoard({ incremental: false })
  }
})

watch(() => props.refreshTick, () => {
  if (selectedRunId.value) {
    loadBoard({ incremental: true })
  } else {
    refreshAll()
  }
})
</script>

<template>
  <aside class="risk-board-panel" data-testid="risk-board-panel">
    <div class="rb-head">
      <span class="rb-title"><Icon name="message" :size="14" /> {{ $t('riskBoard.title') }}</span>
      <div class="rb-head-actions">
        <button class="chat-btn-icon" :title="$t('riskBoard.refresh')" :disabled="loading" @click="refreshAll">
          <Icon name="refresh" :size="14" />
        </button>
        <button class="chat-btn-icon" :title="$t('chat.collapse')" @click="emit('close')">
          <Icon name="right" :size="14" />
        </button>
      </div>
    </div>

    <div v-if="mergedRuns.length" class="rb-run-bar">
      <label class="rb-run-label">{{ $t('riskBoard.selectRun') }}</label>
      <select class="rb-run-select" :value="selectedRunId" data-testid="risk-board-run-select" @change="onSelectRun">
        <option v-for="r in mergedRuns" :key="r.run_id" :value="r.run_id">
          {{ formatRunLabel(r) }}
        </option>
      </select>
    </div>

    <div class="rb-filters">
      <button
        v-for="f in roleFilters"
        :key="f.key"
        type="button"
        class="rb-filter-chip"
        :class="{ active: roleFilter === f.key }"
        :data-testid="'rb-filter-' + f.key"
        @click="roleFilter = f.key"
      >
        {{ f.label }}
      </button>
    </div>

    <div ref="listEl" class="rb-body">
      <div v-if="loading && !posts.length" class="rb-state">{{ $t('riskBoard.loading') }}</div>
      <div v-else-if="error" class="rb-state rb-error">{{ $t('riskBoard.loadFailed') }}: {{ error }}</div>
      <div v-else-if="!mergedRuns.length" class="rb-state">{{ $t('riskBoard.noRuns') }}</div>
      <div v-else-if="!groupedRounds.length" class="rb-state">{{ $t('riskBoard.empty') }}</div>

      <section
        v-for="group in groupedRounds"
        :key="group.roundNo"
        class="rb-round"
        :data-testid="'rb-round-' + group.roundNo"
      >
        <div class="rb-round-header">
          <span>{{ roundTitle(group.roundNo) }}</span>
          <span class="rb-round-count">{{ group.items.length }}</span>
        </div>

        <article
          v-for="post in group.items"
          :key="post.post_id"
          class="rb-post"
          :class="['tier-' + (post.sender_tier || 'large'), 'kind-' + (post.kind || 'post')]"
          :data-testid="'rb-post-' + post.post_id"
        >
          <div class="rb-post-head">
            <span class="rb-avatar" :class="'av-' + (post.sender_tier || 'large')">{{ avatarText(post) }}</span>
            <div class="rb-meta">
              <div class="rb-meta-top">
                <span class="rb-sender">{{ post.sender_name || tierLabel(post.sender_tier) }}</span>
                <span class="rb-tier">{{ tierLabel(post.sender_tier) }}</span>
                <span v-if="post.kind" class="rb-kind" :class="'k-' + post.kind">{{ kindLabel(post.kind) }}</span>
              </div>
              <div class="rb-meta-sub">
                <span>#{{ post.public_seq }}</span>
                <span v-if="formatTime(post.created_at)">{{ formatTime(post.created_at) }}</span>
              </div>
            </div>
          </div>
          <div class="rb-post-body">{{ post.body }}</div>
          <div v-if="Array.isArray(post.evidence_refs) && post.evidence_refs.length" class="rb-evidence">
            <span v-for="(refItem, idx) in post.evidence_refs" :key="idx" class="rb-ev-chip">{{ refItem }}</span>
          </div>
        </article>
      </section>
    </div>
  </aside>
</template>

<style scoped>
.risk-board-panel {
  width: 360px;
  max-width: 42vw;
  min-width: 280px;
  flex-shrink: 0;
  display: flex;
  flex-direction: column;
  border-left: 1px solid var(--border-color, rgba(128, 128, 128, 0.22));
  background: var(--bg-panel, var(--bg-secondary, rgba(20, 24, 32, 0.96)));
  height: 100%;
  overflow: hidden;
}

.rb-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 10px 12px;
  border-bottom: 1px solid var(--border-color, rgba(128, 128, 128, 0.18));
}

.rb-title {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  font-weight: 600;
}

.rb-head-actions {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.rb-run-bar {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 12px 4px;
}

.rb-run-label {
  font-size: 11px;
  opacity: 0.72;
  white-space: nowrap;
}

.rb-run-select {
  flex: 1;
  min-width: 0;
  font-size: 12px;
  padding: 4px 6px;
  border-radius: 6px;
  border: 1px solid var(--border-color, rgba(128, 128, 128, 0.28));
  background: var(--bg-input, transparent);
  color: inherit;
}

.rb-filters {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
  padding: 8px 12px;
  border-bottom: 1px solid var(--border-color, rgba(128, 128, 128, 0.15));
}

.rb-filter-chip {
  font-size: 11px;
  padding: 3px 8px;
  border-radius: 999px;
  border: 1px solid var(--border-color, rgba(128, 128, 128, 0.26));
  background: transparent;
  color: inherit;
  cursor: pointer;
  opacity: 0.78;
}

.rb-filter-chip.active {
  background: var(--accent);
  border-color: var(--accent);
  color: var(--text-inverse);
  opacity: 1;
}

.rb-body {
  flex: 1;
  overflow-y: auto;
  padding: 10px 12px 16px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.rb-state {
  font-size: 12px;
  opacity: 0.72;
  text-align: center;
  padding: 20px 8px;
}

.rb-error {
  color: var(--danger);
  opacity: 1;
}

.rb-round {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.rb-round-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 11px;
  font-weight: 600;
  opacity: 0.8;
  padding: 2px 4px;
  border-bottom: 1px dashed var(--border-color, rgba(128, 128, 128, 0.25));
}

.rb-round-count {
  font-weight: 500;
  opacity: 0.7;
}

.rb-post {
  border: 1px solid var(--border-color, rgba(128, 128, 128, 0.22));
  border-radius: 8px;
  padding: 9px 10px;
  background: var(--bg-card, rgba(128, 128, 128, 0.06));
}

.rb-post.kind-report {
  border-left: 3px solid var(--success);
}

.rb-post.kind-review {
  border-left: 3px solid var(--purple);
}

.rb-post.kind-goal {
  border-left: 3px solid var(--warning);
}

.rb-post-head {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 6px;
}

.rb-avatar {
  width: 24px;
  height: 24px;
  border-radius: 50%;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: 11px;
  font-weight: 700;
  flex-shrink: 0;
  color: #fff;
  background: #64748b;
}

.rb-avatar.av-large { background: var(--avatar-large-bg); }
.rb-avatar.av-supervisor { background: var(--avatar-supervisor-bg); }
.rb-avatar.av-expert { background: var(--avatar-expert-bg); }
.rb-avatar.av-user { background: var(--avatar-user-bg); }

.rb-meta {
  min-width: 0;
  flex: 1;
}

.rb-meta-top {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 5px;
  font-size: 12px;
}

.rb-sender {
  font-weight: 600;
}

.rb-tier {
  font-size: 10px;
  opacity: 0.72;
}

.rb-kind {
  font-size: 10px;
  padding: 1px 6px;
  border-radius: 999px;
  background: rgba(128, 128, 128, 0.16);
}

.rb-kind.k-report {
  background: var(--success-bg);
  color: var(--success);
}

.rb-kind.k-review {
  background: color-mix(in srgb, var(--purple) 14%, transparent);
  color: var(--purple);
}

.rb-kind.k-goal {
  background: var(--warning-bg);
  color: var(--warning);
}

.rb-meta-sub {
  display: flex;
  gap: 8px;
  font-size: 10px;
  opacity: 0.58;
  margin-top: 1px;
}

.rb-post-body {
  font-size: 12px;
  line-height: 1.5;
  white-space: pre-wrap;
  word-break: break-word;
}

.rb-evidence {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  margin-top: 6px;
}

.rb-ev-chip {
  font-size: 10px;
  padding: 1px 6px;
  border-radius: 4px;
  background: rgba(128, 128, 128, 0.14);
  opacity: 0.85;
}
</style>
