<script setup>
// 上下文预览面板：容量检查 + 下一轮将发送的上下文结构查看。
// 数据来自只读 REST /stream/sessions/{id}/context-preview；不触发模型调用。
defineOptions({ name: 'ContextPanel' })
import { ref, computed, watch, onMounted } from 'vue'
import { useI18n } from 'vue-i18n'
import { endpoints, formatApiError } from '@/api.js'
import Icon from './Icon.vue'

const props = defineProps({
  sessionId: { type: String, default: '' },
  // 实时占用来自 session_projection(contextPressure)，预览未加载时用它兜底
  contextTokens: { type: Number, default: 0 },
  contextWindowSize: { type: Number, default: 0 },
})
const emit = defineEmits(['close', 'sync-window'])
const { t } = useI18n()

const loading = ref(false)
const error = ref('')
const preview = ref(null)
const expanded = ref({})
const viewTab = ref('actual') // 'actual' (最近实际发送给 API) | 'next' (下一轮预估)

let _loadSeq = 0
async function load() {
  const sid = props.sessionId
  const seq = ++_loadSeq
  if (!sid) {
    preview.value = null
    return
  }
  loading.value = true
  error.value = ''
  try {
    const r = await endpoints.sessionContextPreview(sid)
    if (seq !== _loadSeq || props.sessionId !== sid) return
    if (r?.success === false) throw new Error(r?.error?.message || 'failed')
    preview.value = r?.data || null
    const freshWin = Number(preview.value?.window || 0)
    if (freshWin > 0 && freshWin !== props.contextWindowSize) {
      emit('sync-window', freshWin)
    }
  } catch (e) {
    if (seq !== _loadSeq || props.sessionId !== sid) return
    preview.value = null
    error.value = formatApiError(e, t('chat.contextPanel.failed'))
  } finally {
    if (seq === _loadSeq) loading.value = false
  }
}

onMounted(load)
watch(() => props.sessionId, () => {
  expanded.value = {}
  preview.value = null
  load()
})
watch(() => props.contextWindowSize, (next, prev) => {
  if (next && prev && next !== prev && props.sessionId && preview.value?.window !== next) {
    load()
  }
})

const hasActualRequest = computed(() =>
  Array.isArray(preview.value?.last_request?.messages) && preview.value.last_request.messages.length > 0
)
const activeTab = computed(() => (hasActualRequest.value ? viewTab.value : 'next'))
const activePayload = computed(() =>
  activeTab.value === 'actual' && hasActualRequest.value ? preview.value.last_request : preview.value
)
const messages = computed(() =>
  Array.isArray(activePayload.value?.messages) ? activePayload.value.messages : []
)
const activeEstimatedTokens = computed(() => Number(activePayload.value?.estimated_tokens || 0))
const activeToolsTokens = computed(() => Number(activePayload.value?.tools_tokens || 0))
const activeToolNames = computed(() =>
  Array.isArray(activePayload.value?.tool_names) ? activePayload.value.tool_names : []
)
const liveTokens = computed(() =>
  props.contextTokens || preview.value?.last_request?.total_tokens || preview.value?.total_tokens || preview.value?.estimated_tokens || 0
)
const windowSize = computed(() => props.contextWindowSize || preview.value?.window || 0)
const pct = computed(() => {
  const win = windowSize.value
  if (!win) return 0
  return Math.max(0, Math.min(100, Math.round((liveTokens.value / win) * 100)))
})
// 有真实用量却不足 0.5% 时，显示 <1% 而不是误导性的 0%
const pctLabel = computed(() =>
  pct.value === 0 && liveTokens.value > 0 ? '<1%' : pct.value + '%'
)
const fillWidth = computed(() => (pct.value === 0 && liveTokens.value > 0 ? 1 : pct.value) + '%')
const fmt = (n) => Number(n || 0).toLocaleString()

function roleLabel(role) {
  const key = `chat.contextPanel.role.${role}`
  const label = t(key)
  return label === key ? (role || '?') : label
}
function sourceLabel(source) {
  const key = `chat.contextPanel.source.${source}`
  const label = t(key)
  return label === key ? (source || '') : label
}
function toggle(i) {
  expanded.value = { ...expanded.value, [i]: !expanded.value[i] }
}
function switchTab(tab) {
  viewTab.value = tab
  expanded.value = {}
}
</script>

<template>
  <div class="context-panel">
    <div class="ctx-head">
      <span class="ctx-title"><Icon name="database" :size="14" /> {{ $t('chat.contextPanel.title') }}</span>
      <div class="ctx-head-actions">
        <button class="chat-btn-icon" :title="$t('chat.contextPanel.refresh')" :disabled="loading" @click="load"><Icon name="refresh" :size="14" /></button>
        <button class="chat-btn-icon" :title="$t('chat.collapse')" @click="emit('close')"><Icon name="right" :size="14" /></button>
      </div>
    </div>

    <div class="ctx-body">
      <!-- 容量检查：实时占用优先，预览估算兜底 -->
      <div class="ctx-cap">
        <div class="ctx-cap-row">
          <span>{{ $t('chat.contextPanel.capacity') }}</span>
          <b :class="{ warn: pct >= 70, danger: pct >= 90 }">{{ pctLabel }}</b>
        </div>
        <div class="ctx-track">
          <div class="ctx-fill" :class="{ warn: pct >= 70, danger: pct >= 90 }" :style="{ width: fillWidth }"></div>
        </div>
        <div class="ctx-meta">{{ $t('chat.contextPanel.tokens', { tokens: fmt(liveTokens), window: fmt(windowSize) }) }}</div>
        <div class="ctx-meta">{{ $t('chat.contextPanel.estimated', { tokens: fmt(activeEstimatedTokens), tools: fmt(activeToolsTokens) }) }}</div>
        <div class="ctx-meta">{{ $t('chat.contextPanel.injection', { mode: preview?.mode || '-', ratio: Math.round((preview?.ratio || 0) * 100) }) }}</div>
      </div>

      <div v-if="hasActualRequest" class="ctx-tabs">
        <button class="ctx-tab" :class="{ active: activeTab === 'actual' }" @click="switchTab('actual')">
          {{ $t('chat.contextPanel.tabActual') }}
        </button>
        <button class="ctx-tab" :class="{ active: activeTab === 'next' }" @click="switchTab('next')">
          {{ $t('chat.contextPanel.tabNext') }}
        </button>
      </div>

      <div class="ctx-stats">
        <div>{{ $t('chat.contextPanel.history', { included: fmt(preview?.history_included), total: fmt(preview?.history_total) }) }}</div>
        <div v-if="preview?.history_dropped" class="ctx-muted">{{ $t('chat.contextPanel.dropped', { count: fmt(preview?.history_dropped) }) }}</div>
        <div v-if="preview?.will_summarize" class="ctx-muted">{{ $t('chat.contextPanel.willSummarize') }}</div>
        <div class="ctx-muted">{{ preview?.summary_used ? $t('chat.contextPanel.summaryOn') : $t('chat.contextPanel.summaryOff') }}</div>
        <div v-if="activeToolNames.length" class="ctx-muted">{{ $t('chat.contextPanel.tools', { count: fmt(activeToolNames.length) }) }}</div>
      </div>

      <div class="ctx-note"><Icon name="info" :size="12" /><span>{{ activeTab === 'actual' ? $t('chat.contextPanel.actualHint') : $t('chat.contextPanel.hint') }}</span></div>
      <div class="ctx-source ctx-muted">
        {{ preview?.system_source === 'captured' ? $t('chat.contextPanel.captured') : $t('chat.contextPanel.estimatedSource') }}
      </div>

      <div v-if="loading && !messages.length" class="ctx-muted">{{ $t('chat.contextPanel.loading') }}</div>
      <div v-else-if="error" class="ctx-error">{{ $t('chat.contextPanel.failed') }}: {{ error }}</div>
      <div v-else-if="!messages.length" class="ctx-muted">{{ $t('chat.contextPanel.empty') }}</div>

      <div class="ctx-messages">
        <div v-for="(m, i) in messages" :key="i" class="ctx-msg" :class="'src-' + m.source">
          <div class="ctx-msg-head" @click="toggle(i)">
            <span class="ctx-role" :class="'role-' + m.role">{{ roleLabel(m.role) }}<template v-if="m.name"> · {{ m.name }}</template></span>
            <span class="ctx-source-tag">{{ sourceLabel(m.source) }}</span>
            <span class="ctx-msg-tokens">{{ fmt(m.tokens) }} tk</span>
            <Icon :name="expanded[i] ? 'down' : 'right'" :size="12" />
          </div>
          <pre v-if="expanded[i]" class="ctx-msg-body">{{ m.content }}</pre>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.ctx-tabs {
  display: flex;
  gap: 4px;
  margin: 8px 0;
  padding: 2px;
  border-radius: 6px;
  background: var(--bg-subtle, rgba(128, 128, 128, 0.1));
}
.ctx-tab {
  flex: 1;
  border: none;
  background: transparent;
  color: inherit;
  font-size: 12px;
  padding: 4px 8px;
  border-radius: 4px;
  cursor: pointer;
  opacity: 0.75;
}
.ctx-tab.active {
  background: var(--bg-elevated, rgba(128, 128, 128, 0.22));
  font-weight: 600;
  opacity: 1;
}
</style>
