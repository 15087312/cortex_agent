<script setup>
import { ref, computed, onBeforeUnmount } from 'vue'
import { useI18n } from 'vue-i18n'
import { endpoints } from '@/api.js'
import { useToastStore } from '@/stores/toast.js'
import Modal from '@/components/Modal.vue'

const { t, locale } = useI18n()
const toast = useToastStore()
const scope = ref(null)
const rows = ref([])
const draft = ref(null)
const reports = ref('')
const duration = ref(1)
const busy = ref(false)
const error = ref('')
const timestamp = ref(Date.now())
let request = null

const ids = computed(() => reports.value.trim().split(/[\s,，、]+/).filter(Boolean))
const valid = computed(() => ids.value.length > 0 && ids.value.length <= 100 &&
  ids.value.every(id => /^[a-z0-9][a-z0-9_-]{0,79}$/i.test(id)) &&
  new Set(ids.value.map(id => id.toLowerCase())).size === ids.value.length)
const ready = computed(() => !error.value && scope.value?.workspace && scope.value.model_id &&
  ['control', 'edit'].includes(scope.value.mode))
const matches = g => g.workspace === scope.value?.workspace && g.model_id === scope.value?.model_id &&
  g.mode === scope.value?.mode
const groups = computed(() => {
  const byId = new Map()
  for (const row of rows.value) {
    if (!byId.has(row.grant_id)) byId.set(row.grant_id, { ...row, items: [], done: 0 })
    const group = byId.get(row.grant_id)
    group.items.push(row)
    if (row.archived != null) group.done++
  }
  return Array.from(byId.values())
})

function state(g) {
  if (g.revoked != null) return 'revoked'
  if (g.done === g.items.length) return 'done'
  if (g.expires != null && g.expires * 1000 <= timestamp.value) return 'expired'
  return matches(g) ? 'pending' : 'mismatch'
}

async function refresh() {
  if (busy.value) return
  request?.abort()
  const current = request = new AbortController()
  try {
    const res = await endpoints.reportGrants(current.signal)
    if (current.signal.aborted) return
    if (!res?.scope || !Array.isArray(res.grants)) throw new Error('invalid grant response')
    scope.value = res.scope
    rows.value = res.grants
    timestamp.value = Date.now()
    error.value = ''
  } catch {
    if (!current.signal.aborted) error.value = t('reportGrants.unavailable')
  }
}
defineExpose({ refresh })
onBeforeUnmount(() => request?.abort())

function openForm() {
  if (!ready.value) return
  draft.value = { ...scope.value }
  reports.value = ''
  duration.value = 1
}

async function change(grant) {
  if (busy.value) return
  if (!grant && (!valid.value || !ready.value || !draft.value || !matches(draft.value))) return
  busy.value = true
  request?.abort()
  try {
    if (grant) {
      const res = await endpoints.revokeReportGrant(grant.grant_id)
      if (res?.revoked !== true) throw new Error('unconfirmed revocation')
    } else {
      const expires_at = duration.value ? Math.floor(Date.now() / 1000) + 86400 * duration.value : null
      const res = await endpoints.issueReportGrant({ ...draft.value, report_ids: ids.value, expires_at })
      if (!res?.grant_id) throw new Error('unconfirmed grant')
      draft.value = null
    }
    toast.show(t(grant ? 'reportGrants.revokedOK' : 'reportGrants.issued'), 'success')
  } catch {
    toast.show(t('reportGrants.failed'), 'error')
  } finally {
    busy.value = false
    await refresh()
  }
}
</script>

<template>
  <section class="card reports">
    <div class="card-header">
      <span>{{ t('reportGrants.title') }}</span>
      <button class="btn btn-sm" data-action="new" :disabled="!ready || busy" @click="openForm">
        {{ t('reportGrants.newGrant') }}
      </button>
    </div>
    <p v-if="error" role="alert" class="error">{{ error }}</p>
    <p v-else-if="!scope" class="muted">{{ t('common.loading') }}</p>
    <p v-else-if="!ready" class="muted">{{ t('reportGrants.setup') }}</p>
    <p v-else-if="!groups.length" class="muted">{{ t('reportGrants.empty') }}</p>
    <article v-for="g in groups" :key="g.grant_id">
      <div class="head">
        <span class="badge" :class="state(g) === 'pending' && !error ? 'badge-green' : ''">
          {{ error ? t('reportGrants.unavailable') : t('reportGrants.' + state(g)) }}
        </span>
        <strong>{{ t('reportGrants.created', { done: g.done, total: g.items.length }) }}</strong>
        <span v-if="g.revoked == null && g.done < g.items.length" class="muted">
          {{ g.expires ? t('reportGrants.expiresAt', { date: new Date(g.expires * 1000).toLocaleString(locale) }) : t('reportGrants.forever') }}
        </span>
        <button v-if="['pending', 'mismatch'].includes(state(g))" class="btn btn-sm revoke"
          data-action="revoke" :disabled="busy" @click="change(g)">{{ t('reportGrants.revoke') }}</button>
      </div>
      <p class="muted path">{{ g.model_id }} · {{ g.mode }} · {{ g.workspace }}/reports/</p>
      <details>
        <summary>{{ g.items.map(item => item.report_id).join(', ') }}</summary>
        <div class="scroll">
          <table class="data-table">
            <thead><tr>
              <th>{{ t('reportGrants.reportIds') }}</th>
              <th>{{ t('security.result') }}</th>
              <th>{{ t('reportGrants.activeRequests') }}</th>
              <th>{{ t('reportGrants.afterRevoke') }}</th>
              <th>{{ t('reportGrants.broad') }}</th>
            </tr></thead>
            <tbody><tr v-for="item in g.items" :key="item.report_id">
              <td>{{ item.report_id }}</td>
              <td>{{ t(item.archived != null ? 'reportGrants.archived' : 'reportGrants.unused') }}</td>
              <td>{{ item.active_requests }}</td><td>{{ item.revoked_requests }}</td><td>{{ item.broad_requests }}</td>
            </tr></tbody>
          </table>
        </div>
        <p class="muted">{{ t('reportGrants.counterHint') }}</p>
      </details>
    </article>

    <Modal v-if="draft" :title="t('reportGrants.newGrant')" @close="!busy && (draft = null)">
      <div class="form">
        <p>{{ t('reportGrants.model') }} <strong>{{ draft.model_id }}</strong>
          · {{ t('reportGrants.mode') }} <strong>{{ draft.mode }}</strong></p>
        <div class="path">{{ t('reportGrants.folder') }} <code>{{ draft.workspace }}/reports/</code></div>
        <p class="muted">{{ t('reportGrants.rules') }}</p>
        <label>{{ t('reportGrants.reportIds') }}
          <textarea v-model="reports" class="input" :placeholder="t('reportGrants.example')" :disabled="busy" />
        </label>
        <button v-if="!reports" class="btn btn-sm sample" data-action="sample" :disabled="busy"
          @click="reports = Array.from({length: 10}, (_, i) => 'R' + String(i + 1).padStart(2, '0')).join(', ')">
          {{ t('reportGrants.sample') }}
        </button>
        <p v-if="reports && !valid" class="error" role="alert">{{ t('reportGrants.invalid') }}</p>
        <label>{{ t('reportGrants.valid') }}
          <select v-model="duration" class="input" :disabled="busy">
            <option :value="1">{{ t('reportGrants.day') }}</option>
            <option :value="7">{{ t('reportGrants.week') }}</option>
            <option :value="0">{{ t('reportGrants.forever') }}</option>
          </select>
        </label>
        <p v-if="!matches(draft) || !ready" class="error" role="alert">{{ error || t('reportGrants.expiredView') }}</p>
        <p v-else-if="valid">{{ t('reportGrants.preview', { count: ids.length }) }}</p>
      </div>
      <template #actions>
        <button class="btn" :disabled="busy" @click="draft = null">{{ t('common.cancel') }}</button>
        <button class="btn btn-primary" :disabled="busy || !ready || !valid || !matches(draft)"
          data-action="issue" @click="change(null)">{{ t('reportGrants.issue') }}</button>
      </template>
    </Modal>
  </section>
</template>

<style scoped>
.reports { font-size: var(--text-sm); line-height: 1.55; }
.reports p { margin: 0; }
.muted { color: var(--text-secondary); }
.revoke, .error { color: var(--danger); }
article { padding: 12px 0 4px; border-top: 1px solid var(--border-light); }
.head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.revoke { margin-left: auto; }
.path, summary { overflow-wrap: anywhere; }
summary { cursor: pointer; margin-block: 6px; }
.scroll { overflow-x: auto; }
.form, label { display: grid; gap: 10px; }
.form { margin-top: 14px; }
.sample { justify-self: start; }
.input { box-sizing: border-box; min-width: 0; width: 100%; }
</style>
