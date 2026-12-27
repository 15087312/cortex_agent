<script setup>
import { ref, computed, onMounted, onBeforeUnmount } from 'vue'
import { endpoints, formatApiError } from '@/api.js'
import { useToastStore } from '@/stores/toast.js'
import { formatTime } from '@/utils/format.js'
import { useI18n } from 'vue-i18n'
import Icon from '@/components/Icon.vue'

const { t } = useI18n()
const toast = useToastStore()
const props = defineProps({ compact: { type: Boolean, default: false } })
const tools = ref([])
const events = ref([])
const bySource = ref(0)
const query = ref('')
const selected = ref(null)
const toolInfo = ref(null)
const toolResult = ref(null)
const infoLoading = ref(false)
const executing = ref(false)
const loading = ref(false)
let _selectSeq = 0

// 简单参数表单（primitive），复杂参数用 JSON
const formFields = ref([])
const formValues = ref({})
const showJson = ref(false)

function formatEventTime(event) {
  const ts = event.timestamp ?? event.time ?? event.datetime
  // 当前 /tools/events 的 timestamp 是 Unix 秒，旧记录还可能使用毫秒或 ISO 字符串。
  const isSeconds = typeof event.timestamp === 'number' &&
    ts >= 1_000_000_000 && ts < 10_000_000_000
  return formatTime(isSeconds ? ts * 1000 : ts)
}

async function loadData() {
  loading.value = true
  try {
    const [tr, er] = await Promise.all([endpoints.tools().catch(() => null), endpoints.toolEvents(20).catch(() => null)])
    const rawTools = tr?.data?.tools || {}
    tools.value = Array.isArray(rawTools)
      ? rawTools.map(t => (typeof t === 'string' ? { name: t } : t))
      : Object.keys(rawTools).map(n => ({ name: n, description: (rawTools[n] && typeof rawTools[n] === 'object' && rawTools[n].description) || '' }))
    bySource.value = tr?.data?.by_source ? Object.keys(tr.data.by_source).length : 0
    events.value = er?.data?.events || []
  } catch (e) {
    toast.show(formatApiError(e, t('common.failed')), 'error')
  } finally {
    loading.value = false
  }
}

const filteredTools = computed(() => {
  const q = query.value.toLowerCase()
  if (!q) return tools.value
  return tools.value.filter(t => (t.name || '').toLowerCase().includes(q))
})

async function handleSelect(name) {
  const seq = ++_selectSeq
  selected.value = name
  toolInfo.value = null
  toolResult.value = null
  formFields.value = []
  formValues.value = {}
  jsonText.value = '{}'
  showJson.value = false
  infoLoading.value = true
  try {
    const r = await endpoints.toolInfo(name)
    if (seq !== _selectSeq) return
    toolInfo.value = r.data || r
    // 尽力解析参数定义：spec.params / params / parameters（对象或数组）
    const spec = toolInfo.value?.spec || toolInfo.value?.tool || {}
    const rawParams = spec.params || spec.parameters || toolInfo.value?.params || {}
    formFields.value = buildFields(rawParams)
  } catch {
    if (seq === _selectSeq) toolInfo.value = null
  } finally {
    if (seq === _selectSeq) infoLoading.value = false
  }
}

function buildFields(rawParams) {
  if (!rawParams || typeof rawParams !== 'object') return []
  const fields = []
  const entries = Array.isArray(rawParams) ? rawParams.map((p, i) => [String(i), p]) : Object.entries(rawParams)
  for (const [key, def] of entries) {
    const d = (def && typeof def === 'object') ? def : { description: String(def) }
    const type = d.type || d.kind || 'string'
    const ft = ['integer', 'number'].includes(type) ? 'number' : ['boolean'].includes(type) ? 'boolean' : 'string'
    fields.push({ key, type: ft, required: !!d.required, description: d.description || '' })
  }
  return fields
}

function buildParamsFromForm() {
  const params = {}
  for (const f of formFields.value) {
    const v = formValues.value[f.key]
    if (v === '' || v == null) continue
    if (f.type === 'number') params[f.key] = Number(v)
    else if (f.type === 'boolean') params[f.key] = v
    else params[f.key] = String(v)
  }
  return params
}

async function handleCall() {
  if (executing.value || !selected.value) return
  let params = {}
  if (showJson.value) {
    try { params = JSON.parse(jsonText.value) } catch { toast.show(t('tools.paramError'), 'error'); return }
  } else {
    const missing = formFields.value.filter(f => f.required && (formValues.value[f.key] === '' || formValues.value[f.key] === null || formValues.value[f.key] === undefined))
    if (missing.length) {
      toast.show(t('tools.paramError') + ': ' + missing.map(f => f.key).join(', '), 'error')
      return
    }
    params = buildParamsFromForm()
  }
  executing.value = true
  try {
    const r = await endpoints.callTool(selected.value, params)
    toolResult.value = JSON.stringify(r.data, null, 2)
  } catch (e) {
    toolResult.value = t('tools.errorPrefix') + formatApiError(e, t('common.failed'))
  } finally {
    executing.value = false
  }
}

const jsonText = ref('{}')

let timer = null
onMounted(() => { loadData(); timer = setInterval(loadData, 30000) })
onBeforeUnmount(() => { if (timer) clearInterval(timer) })
</script>

<template>
  <div>
    <div class="page-header" v-if="!compact">
      <h2>{{ $t('tools.title') }}</h2>
      <button class="btn btn-sm" @click="loadData"><Icon name="refresh" :size="14" /> {{ $t('common.refresh') }}</button>
    </div>
    <div class="page-body">
      <div class="stat-grid grid-3-fixed">
        <div class="stat-card"><div class="stat-icon stat-icon-blue"><Icon name="wrench" :size="18" /></div><div class="stat-value">{{ tools.length }}</div><div class="stat-label">{{ $t('tools.total') }}</div></div>
        <div class="stat-card"><div class="stat-icon stat-icon-purple"><Icon name="layers" :size="18" /></div><div class="stat-value">{{ bySource }}</div><div class="stat-label">{{ $t('tools.sourceCategories') }}</div></div>
        <div class="stat-card"><div class="stat-icon stat-icon-green"><Icon name="activity" :size="18" /></div><div class="stat-value">{{ events.length }}</div><div class="stat-label">{{ $t('tools.recentCalls') }}</div></div>
      </div>

      <div class="dash-grid">
        <div class="card card-scroll">
          <div class="card-header">{{ $t('tools.list') }} ({{ tools.length }})</div>
          <div class="tool-search" style="display:flex;align-items:center;gap:4px">
            <input class="input w-full" v-model="query" :placeholder="$t('tools.searchPlaceholder')" />
            <button v-if="query" type="button" class="btn btn-sm" @click="query = ''" :title="$t('common.reset')"><Icon name="x" :size="12" /></button>
          </div>
          <div v-if="loading && filteredTools.length === 0" class="empty-state tool-empty"><p class="empty-text">{{ $t('common.loading') }}</p></div>
          <div v-else-if="filteredTools.length === 0" class="empty-state tool-empty"><p class="empty-text">{{ $t('tools.emptyList') }}</p></div>
          <div v-else v-for="t in filteredTools" :key="t.name" class="tool-item" :class="{ selected: selected === t.name }" @click="handleSelect(t.name)">
            <div class="tool-name">{{ t.name }}</div>
            <div v-if="t.description" class="tool-desc">{{ t.description }}</div>
          </div>
        </div>
        <div class="card card-scroll">
          <div class="card-header">{{ $t('tools.detail') }}</div>
          <div v-if="!selected" class="empty-state tool-empty"><p class="empty-text">{{ $t('tools.selectTool') }}</p></div>
          <div v-else class="tool-detail">
            <div v-if="infoLoading" class="tool-loading">{{ $t('common.loading') }}</div>
            <template v-else>
              <div class="detail-row"><span class="detail-label">{{ $t('common.description') }}</span>{{ toolInfo?.description || toolInfo?.name || '-' }}</div>
              <div class="detail-row"><span class="detail-label">{{ $t('tools.source') }}</span>{{ toolInfo?.source || 'builtin' }}</div>

              <div class="tool-call-section">
                <strong>{{ $t('tools.callTool') }}</strong>
                <button v-if="formFields.length" class="btn btn-sm" @click="showJson = !showJson">{{ showJson ? $t('tools.formMode') : $t('tools.jsonMode') }}</button>
              </div>

              <!-- 参数表单（简单参数） -->
              <div v-if="formFields.length && !showJson" class="tool-form-mt">
                <div v-for="f in formFields" :key="f.key" class="tool-param-row" style="flex-wrap:wrap">
                  <span class="detail-label">{{ f.key }}<template v-if="f.required"> *</template></span>
                  <input v-if="f.type === 'number'" class="input w-full max-w-240" type="number" v-model="formValues[f.key]" />
                  <label v-else-if="f.type === 'boolean'" class="toggle-switch tool-toggle"><input type="checkbox" v-model="formValues[f.key]" /><span class="toggle-slider"></span></label>
                  <input v-else class="input w-full max-w-240" v-model="formValues[f.key]" />
                  <span v-if="f.description" style="width:100%;font-size:11px;color:var(--text-muted);margin-top:2px">{{ f.description }}</span>
                </div>
              </div>
              <!-- JSON 参数（复杂/无 schema） -->
              <textarea v-else class="input tool-json-textarea" v-model="jsonText" placeholder='{"param": "value"}'></textarea>

              <div class="tool-exec-btn"><button class="btn btn-sm" :disabled="executing" @click="handleCall"><Icon name="play" :size="14" /> {{ executing ? $t('common.loading') : $t('tools.execute') }}</button></div>
              <pre v-if="toolResult" class="json-output">{{ toolResult }}</pre>
            </template>
          </div>
        </div>
      </div>

      <div class="card dash-mt"><div class="card-header">{{ $t('tools.history') }} ({{ events.length }})</div>
        <table class="data-table" v-if="events.length > 0"><thead><tr><th>{{ $t('tools.tool') }}</th><th>{{ $t('common.time') }}</th></tr></thead><tbody><tr v-for="e in events" :key="e.id || e.timestamp"><td>{{ e.tool_name || e.tool || e.name || '' }}</td><td>{{ formatEventTime(e) }}</td></tr></tbody></table>
        <div v-else class="empty-state tool-empty"><p class="empty-text">{{ $t('tools.historyEmpty') }}</p></div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.stat-icon-blue { background: rgba(88,166,255,.15); color: #58a6ff; }
.stat-icon-purple { background: rgba(163,113,247,.15); color: #a371f7; }
.stat-icon-green { background: rgba(63,185,80,.15); color: var(--success); }
.dash-grid { display: grid; grid-template-columns: 1fr 1.2fr; gap: 12px; margin-top: 12px; }
.card-scroll { max-height: 400px; overflow-y: auto; }
.tool-search { padding: 8px 12px; }
.tool-desc { font-size: 12px; color: var(--text-muted); margin-top: 2px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.tool-name { font-weight: 600; }
.tool-loading { padding: 12px; color: var(--text-muted); }
.tool-call-section { margin-top: 12px; display: flex; align-items: center; gap: 8px; }
.tool-form-mt { margin-top: 8px; }
.tool-toggle { margin: 0; }
.tool-json-textarea { width: 100%; min-height: 70px; font-family: var(--font-mono); margin-top: 8px; }
.tool-exec-btn { margin-top: 8px; }
.tool-empty { padding: 32px; }
.dash-mt { margin-top: 12px; }
</style>
