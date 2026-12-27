<script setup>
import { ref, computed, onMounted, onBeforeUnmount } from 'vue'
import { endpoints, formatApiError, createController } from '@/api.js'
import { useToastStore } from '@/stores/toast.js'
import { useConfirm } from '@/composables/useDialog.js'
import { copyCodeBlock } from '@/utils/markdown.js'
import { useI18n } from 'vue-i18n'
import Icon from '@/components/Icon.vue'
import CodeBlock from '@/components/CodeBlock.vue'

const { t, locale } = useI18n()
const toast = useToastStore()
const confirm = useConfirm()

const PLUGIN_NAME_RE = /^[\p{L}\p{N}_][\p{L}\p{N}_.-]{0,63}$/u

const STARTER_TEMPLATE = `def apply(ctx):
    def greet(name: str = "world") -> str:
        return f"hello, {name}"

    ctx.provide_tool(
        "greet",
        greet,
        description="Return a friendly greeting",
        params={"name": "Name to greet"},
    )
`

const plugins = ref([])
const loading = ref(true)
const loadError = ref('')
const authoringDisabled = ref(false)
const searchQuery = ref('')
const statusFilter = ref('all') // 'all' | 'mounted' | 'unmounted' | 'failed'
const selectedName = ref('')

// Create / Edit form state
const showForm = ref(false)
const editingName = ref('')
const form = ref({
  name: '',
  source: '',
  trialEnabled: false,
  trialTool: '',
  trialArgs: '{}',
  replace: false,
})
const formError = ref('')
const submitting = ref(false)

// Detail action state
const acting = ref('') // '' | 'remount' | 'unmount' | 'delete'
const detailError = ref('')
const togglingTools = ref({})

let _loadSeq = 0
let _activeCtrl = null

function parsePluginScope(scopePath) {
  const raw = String(scopePath || '').trim()
  if (!raw) return { displayName: '', scopePath: '' }
  const withoutRoot = raw.startsWith('root/') ? raw.slice(5) : raw
  const displayName = withoutRoot.replace(/#\d+$/, '')
  return { displayName, scopePath: raw }
}

function classifyStatus(p) {
  if (p?.mounted) return 'mounted'
  if (p?.status === 'failed') return 'failed'
  return 'unmounted'
}

function statusBadgeClass(p) {
  const st = classifyStatus(p)
  if (st === 'mounted') return 'badge-green'
  if (st === 'failed') return 'badge-red'
  return 'badge-gray'
}

function statusLabel(p) {
  const st = classifyStatus(p)
  if (st === 'mounted') return t('plugins.statusMounted')
  if (st === 'failed') return t('plugins.statusFailed')
  return t('plugins.statusUnmounted')
}

function riskBadgeClass(risk) {
  const lv = String(risk || 'LOW').toUpperCase()
  if (lv === 'CRITICAL' || lv === 'HIGH') return 'badge-red'
  if (lv === 'MEDIUM') return 'badge-yellow'
  return 'badge-green'
}

function formatDateTime(ts) {
  if (!ts) return '-'
  const d = new Date(ts)
  if (Number.isNaN(d.getTime())) return String(ts).slice(0, 19).replace('T', ' ')
  return d.toLocaleString(locale.value === 'en' ? 'en-US' : 'zh-CN', {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  })
}

function buildToolIndex(toolsRes) {
  const byPlugin = new Map()
  const scopesByPlugin = new Map()
  const rawTools = toolsRes?.data?.tools || {}
  const entries = Array.isArray(rawTools)
    ? rawTools.map((item) => [item?.name || '', item])
    : Object.entries(rawTools)

  for (const [toolName, info] of entries) {
    if (!toolName || !info || typeof info !== 'object') continue
    const pluginScope = String(info.plugin_name || '').trim()
    if (!pluginScope) continue
    const { displayName } = parsePluginScope(pluginScope)
    if (!displayName) continue
    if (!byPlugin.has(displayName)) byPlugin.set(displayName, [])
    byPlugin.get(displayName).push({
      name: toolName,
      description: info.description || '',
      risk_level: info.risk_level || 'LOW',
      category: info.category || '',
      tags: Array.isArray(info.tags) ? info.tags : [],
      enabled: info.enabled !== false,
      plugin_name: pluginScope,
      params: info.params || {},
    })
    scopesByPlugin.set(displayName, pluginScope)
  }

  for (const list of byPlugin.values()) {
    list.sort((a, b) => a.name.localeCompare(b.name))
  }
  return { byPlugin, scopesByPlugin }
}

function buildScopeSet(loadedRes) {
  const list = loadedRes?.data?.plugins || []
  const map = new Map()
  for (const rawScope of list) {
    const { displayName, scopePath } = parsePluginScope(rawScope)
    if (displayName && !map.has(displayName)) {
      map.set(displayName, scopePath)
    }
  }
  return map
}

function mergePluginRecord(base, toolIndex, loadedScopes) {
  const name = base.name
  const toolDetails = toolIndex.byPlugin.get(name) || []
  const toolNames = Array.isArray(base.tools) && base.tools.length
    ? [...new Set([...base.tools, ...toolDetails.map((item) => item.name)])].sort()
    : toolDetails.map((item) => item.name)
  const detailMap = new Map(toolDetails.map((item) => [item.name, item]))
  const resolvedTools = toolNames.map((tName) => detailMap.get(tName) || {
    name: tName,
    description: '',
    risk_level: 'LOW',
    category: '',
    tags: [],
    enabled: true,
    plugin_name: '',
    params: {},
  })

  return {
    name,
    source: typeof base.source === 'string' ? base.source : '',
    hasSource: typeof base.source === 'string' && base.source.length > 0,
    status: base.status || (base.mounted ? 'ok' : 'unmounted'),
    error: base.error || '',
    created: base.created || '',
    updated: base.updated || '',
    mounted: !!base.mounted,
    ephemeral: !!base.ephemeral,
    scopePath: toolIndex.scopesByPlugin.get(name) || loadedScopes.get(name) || '',
    tools: toolNames,
    toolDetails: resolvedTools,
    capabilities: Array.isArray(base.capabilities) ? [...base.capabilities].sort() : [],
    ports: Array.isArray(base.ports) ? [...base.ports].sort() : [],
  }
}

async function loadData() {
  const seq = ++_loadSeq
  if (_activeCtrl) _activeCtrl.abort()
  const ctrl = createController()
  _activeCtrl = ctrl

  loading.value = true
  loadError.value = ''

  try {
    const [authoredResult, loadedResult, toolsResult] = await Promise.allSettled([
      endpoints.authoredPlugins(ctrl.signal),
      endpoints.loadedPlugins(ctrl.signal),
      endpoints.tools('plugin', ctrl.signal),
    ])

    if (seq !== _loadSeq) return

    const loadedRes = loadedResult.status === 'fulfilled' ? loadedResult.value : null
    const toolsRes = toolsResult.status === 'fulfilled' ? toolsResult.value : null
    const toolIndex = buildToolIndex(toolsRes)
    const loadedScopes = buildScopeSet(loadedRes)

    if (authoredResult.status === 'fulfilled') {
      authoringDisabled.value = false
      const rows = Array.isArray(authoredResult.value?.data?.plugins)
        ? authoredResult.value.data.plugins
        : []
      const seen = new Set()
      const merged = []

      for (const row of rows) {
        if (!row?.name) continue
        seen.add(row.name)
        merged.push(mergePluginRecord({ ...row, ephemeral: false }, toolIndex, loadedScopes))
      }

      // 补充仅通过 mount_source 挂载在内存中、尚未写盘的插件
      const extraNames = new Set([...loadedScopes.keys(), ...toolIndex.byPlugin.keys()])
      const ephemeralDetails = await Promise.all(
        [...extraNames]
          .filter((name) => !seen.has(name))
          .map(async (name) => {
            try {
              const detail = await endpoints.authoredPlugin(name, ctrl.signal)
              const d = detail?.data
              if (!d) return null
              return {
                name,
                source: d.row?.source || '',
                status: d.row?.status || (d.mounted ? 'ok' : 'unmounted'),
                error: d.row?.error || '',
                created: d.row?.created || '',
                updated: d.row?.updated || '',
                mounted: !!d.mounted,
                ephemeral: d.row == null,
                tools: d.tools || [],
                capabilities: d.capabilities || [],
                ports: d.ports || [],
              }
            } catch (err) {
              if (err?.status === 404) return null
              return {
                name,
                source: '',
                status: 'ok',
                error: '',
                created: '',
                updated: '',
                mounted: true,
                ephemeral: true,
                tools: (toolIndex.byPlugin.get(name) || []).map((item) => item.name),
                capabilities: [],
                ports: [],
              }
            }
          }),
      )
      if (seq !== _loadSeq) return
      for (const item of ephemeralDetails) {
        if (item) merged.push(mergePluginRecord(item, toolIndex, loadedScopes))
      }
      plugins.value = merged
    } else {
      const err = authoredResult.reason
      if (err?.status === 404 || err?.status === 405) {
        authoringDisabled.value = true
        statusFilter.value = 'all'
        if (loadedResult.status === 'rejected' && toolsResult.status === 'rejected') {
          plugins.value = []
          loadError.value = formatApiError(toolsResult.reason || loadedResult.reason, t('plugins.loadFailed'))
        } else {
          const names = [...new Set([...loadedScopes.keys(), ...toolIndex.byPlugin.keys()])].sort()
          plugins.value = names.map((name) => mergePluginRecord({
            name,
            source: '',
            status: 'ok',
            error: '',
            created: '',
            updated: '',
            mounted: true,
            ephemeral: false,
            tools: (toolIndex.byPlugin.get(name) || []).map((item) => item.name),
            capabilities: [],
            ports: [],
          }, toolIndex, loadedScopes))
        }
      } else {
        authoringDisabled.value = false
        plugins.value = []
        loadError.value = formatApiError(err, t('plugins.loadFailed'))
      }
    }

    if (selectedName.value && !plugins.value.some((p) => p.name === selectedName.value)) {
      selectedName.value = ''
    }
    if (!selectedName.value && !showForm.value && plugins.value.length > 0) {
      selectedName.value = plugins.value[0].name
    }
  } finally {
    if (seq === _loadSeq) loading.value = false
  }
}

const totalCount = computed(() => plugins.value.length)
const mountedCount = computed(() => plugins.value.filter((p) => p.mounted).length)
const inactiveCount = computed(() => plugins.value.filter((p) => !p.mounted).length)
const totalBindings = computed(() =>
  plugins.value.reduce(
    (sum, p) => sum + p.tools.length + p.capabilities.length + p.ports.length,
    0,
  ),
)

const filteredPlugins = computed(() => {
  const q = searchQuery.value.trim().toLowerCase()
  return plugins.value.filter((p) => {
    const st = classifyStatus(p)
    if (statusFilter.value !== 'all' && st !== statusFilter.value) return false
    if (!q) return true
    const haystack = [
      p.name,
      p.scopePath,
      ...p.tools,
      ...p.capabilities,
      ...p.ports,
    ]
      .join(' ')
      .toLowerCase()
    return haystack.includes(q)
  })
})

const activePlugin = computed(() =>
  plugins.value.find((p) => p.name === selectedName.value) || null,
)

const sourceLineCount = computed(() => {
  if (!form.value.source) return 0
  return form.value.source.split('\n').length
})

function selectPlugin(name) {
  selectedName.value = name
  showForm.value = false
  detailError.value = ''
}

function openCreateForm() {
  if (authoringDisabled.value) return
  editingName.value = ''
  form.value = {
    name: '',
    source: '',
    trialEnabled: false,
    trialTool: '',
    trialArgs: '{}',
    replace: false,
  }
  formError.value = ''
  detailError.value = ''
  showForm.value = true
}

function openEditForm(plugin, { forceReplace = false } = {}) {
  if (authoringDisabled.value || !plugin?.hasSource) return
  editingName.value = plugin.name
  form.value = {
    name: plugin.name,
    source: plugin.source,
    trialEnabled: false,
    trialTool: plugin.tools[0] || '',
    trialArgs: '{}',
    replace: !!forceReplace,
  }
  formError.value = ''
  detailError.value = ''
  showForm.value = true
}

function closeForm() {
  showForm.value = false
  formError.value = ''
}

async function insertTemplate() {
  if (form.value.source.trim() && !(await confirm(t('plugins.confirmReplaceTemplate')))) {
    return
  }
  form.value.source = STARTER_TEMPLATE
  if (form.value.trialEnabled && !form.value.trialTool) {
    form.value.trialTool = 'greet'
  }
}

function onSourceKeydown(e) {
  if (e.key !== 'Tab') return
  e.preventDefault()
  const el = e.target
  const start = el.selectionStart
  const end = el.selectionEnd
  const val = form.value.source
  form.value.source = val.slice(0, start) + '    ' + val.slice(end)
  requestAnimationFrame(() => {
    el.selectionStart = el.selectionEnd = start + 4
  })
}

async function submitForm() {
  if (submitting.value || authoringDisabled.value) return
  formError.value = ''

  const name = form.value.name.trim()
  if (!PLUGIN_NAME_RE.test(name)) {
    formError.value = t('plugins.nameInvalid')
    return
  }
  if (!form.value.source.trim()) {
    formError.value = t('plugins.sourceRequired')
    return
  }

  const payload = {
    name,
    source: form.value.source,
    replace: !!form.value.replace,
  }

  if (form.value.trialEnabled) {
    const toolName = form.value.trialTool.trim()
    if (!toolName) {
      formError.value = t('plugins.trialToolRequired')
      return
    }
    let parsedArgs = {}
    try {
      parsedArgs = JSON.parse(form.value.trialArgs.trim() || '{}')
    } catch {
      formError.value = t('plugins.trialArgsInvalid')
      return
    }
    if (!parsedArgs || typeof parsedArgs !== 'object' || Array.isArray(parsedArgs)) {
      formError.value = t('plugins.trialArgsInvalid')
      return
    }
    payload.trial = { tool: toolName, args: parsedArgs }
  }

  submitting.value = true
  try {
    const res = await endpoints.submitAuthoredPlugin(payload)
    if (res?.success === false) {
      formError.value = res?.error?.message || t('plugins.mountFailed')
      return
    }
    const trialRan = !!res?.data?.trial_ran
    toast.show(
      trialRan
        ? t('plugins.mountedWithTrial', { name })
        : t('plugins.mountedOk', { name }),
      'success',
    )
    selectedName.value = name
    showForm.value = false
    formError.value = ''
    await loadData()
  } catch (err) {
    formError.value = formatApiError(err, t('plugins.mountFailed'))
  } finally {
    submitting.value = false
  }
}

async function remountPlugin(plugin) {
  if (!plugin || !plugin.hasSource || acting.value || authoringDisabled.value) return
  acting.value = 'remount'
  detailError.value = ''
  try {
    const res = await endpoints.submitAuthoredPlugin({
      name: plugin.name,
      source: plugin.source,
      replace: false,
    })
    if (res?.success === false) {
      detailError.value = res?.error?.message || t('plugins.mountFailed')
      return
    }
    toast.show(t('plugins.mountedOk', { name: plugin.name }), 'success')
    await loadData()
  } catch (err) {
    detailError.value = formatApiError(err, t('plugins.mountFailed'))
  } finally {
    acting.value = ''
  }
}

async function unmountPlugin(plugin) {
  if (!plugin || !plugin.mounted || acting.value || authoringDisabled.value) return
  if (plugin.ephemeral && !(await confirm(t('plugins.confirmUnmountEphemeral', { name: plugin.name })))) {
    return
  }
  acting.value = 'unmount'
  detailError.value = ''
  try {
    const res = await endpoints.deleteAuthoredPlugin(plugin.name, false)
    if (res?.success === false) {
      detailError.value = res?.error?.message || t('plugins.unmountFailed')
      return
    }
    toast.show(
      plugin.ephemeral
        ? t('plugins.unmountedEphemeralOk', { name: plugin.name })
        : t('plugins.unmountedOk', { name: plugin.name }),
      'success',
    )
    await loadData()
  } catch (err) {
    detailError.value = formatApiError(err, t('plugins.unmountFailed'))
  } finally {
    acting.value = ''
  }
}

async function deletePlugin(plugin) {
  if (!plugin || acting.value || authoringDisabled.value) return
  if (!(await confirm(t('plugins.confirmDelete', { name: plugin.name })))) return
  acting.value = 'delete'
  detailError.value = ''
  try {
    const res = await endpoints.deleteAuthoredPlugin(plugin.name, true)
    if (res?.success === false) {
      detailError.value = res?.error?.message || t('plugins.deleteFailed')
      return
    }
    toast.show(t('plugins.deletedOk', { name: plugin.name }), 'success')
    if (selectedName.value === plugin.name) selectedName.value = ''
    await loadData()
  } catch (err) {
    detailError.value = formatApiError(err, t('plugins.deleteFailed'))
  } finally {
    acting.value = ''
  }
}

async function toggleTool(tool, ev) {
  if (!tool?.name || togglingTools.value[tool.name]) return
  const prev = !!tool.enabled
  const next = !prev
  togglingTools.value = { ...togglingTools.value, [tool.name]: true }
  try {
    const res = await endpoints.setToolEnabled(tool.name, next)
    if (res?.success === false) {
      if (ev?.target) ev.target.checked = prev
      toast.show(res?.error?.message || t('plugins.toolToggleFailed'), 'error')
      return
    }
    tool.enabled = next
    toast.show(
      next
        ? t('plugins.toolEnabledToast', { name: tool.name })
        : t('plugins.toolDisabledToast', { name: tool.name }),
      'success',
    )
  } catch (err) {
    if (ev?.target) ev.target.checked = prev
    toast.show(formatApiError(err, t('plugins.toolToggleFailed')), 'error')
  } finally {
    const copy = { ...togglingTools.value }
    delete copy[tool.name]
    togglingTools.value = copy
  }
}

async function copyError(text) {
  try {
    await copyCodeBlock(text)
    toast.show(t('common.copied'), 'success')
  } catch {
    toast.show(t('chat.copyFailed'), 'error')
  }
}

function summaryText(plugin) {
  if (authoringDisabled.value) {
    return t('plugins.readOnlyToolsSummary', { tools: plugin.tools.length })
  }
  return t('plugins.countsSummary', {
    tools: plugin.tools.length,
    caps: plugin.capabilities.length,
    ports: plugin.ports.length,
  })
}

onMounted(loadData)
onBeforeUnmount(() => {
  if (_activeCtrl) _activeCtrl.abort()
})
</script>

<template>
  <div>
    <div class="page-header">
      <h2><Icon name="plug" :size="18" /> {{ $t('plugins.title') }}</h2>
      <div class="header-actions">
        <button type="button" class="btn btn-sm" :disabled="loading" @click="loadData">
          <Icon name="refresh" :size="14" /> {{ $t('common.refresh') }}
        </button>
        <button
          type="button"
          class="btn btn-sm btn-primary"
          :disabled="authoringDisabled"
          :title="authoringDisabled ? $t('plugins.authoringDisabledTooltip') : ''"
          @click="openCreateForm"
        >
          <Icon name="plus" :size="14" /> {{ $t('plugins.newPlugin') }}
        </button>
      </div>
    </div>

    <div class="page-body">
      <div v-if="authoringDisabled" class="alert alert-info plugin-banner" role="status">
        <Icon name="info" :size="16" class="banner-icon" />
        <div class="banner-body">
          <strong>{{ $t('plugins.authoringDisabledTitle') }}</strong>
          <p>{{ $t('plugins.authoringDisabledDesc') }}</p>
        </div>
      </div>

      <div v-if="loadError" class="alert alert-error plugin-banner" role="alert">
        <Icon name="alert" :size="16" class="banner-icon" />
        <div class="banner-body">
          <strong>{{ $t('plugins.loadFailed') }}</strong>
          <p>{{ loadError }}</p>
        </div>
        <button type="button" class="btn btn-sm" @click="loadData">{{ $t('common.retry') }}</button>
      </div>

      <div class="stat-grid">
        <div class="stat-card">
          <div class="stat-value">{{ totalCount }}</div>
          <div class="stat-label">{{ $t('plugins.total') }}</div>
        </div>
        <div class="stat-card">
          <div class="stat-value">{{ mountedCount }}</div>
          <div class="stat-label">{{ $t('plugins.running') }}</div>
        </div>
        <div class="stat-card">
          <div class="stat-value">{{ inactiveCount }}</div>
          <div class="stat-label">{{ $t('plugins.inactive') }}</div>
        </div>
        <div class="stat-card">
          <div class="stat-value">{{ totalBindings }}</div>
          <div class="stat-label">{{ $t('plugins.bindings') }}</div>
        </div>
      </div>

      <div class="plugins-grid">
        <!-- 左侧插件列表 -->
        <div class="card list-card">
          <div class="card-header">
            <span>{{ $t('plugins.listTitle', { count: filteredPlugins.length }) }}</span>
          </div>

          <div class="search-bar list-search">
            <input
              v-model="searchQuery"
              type="text"
              class="input"
              :placeholder="$t('plugins.searchPlaceholder')"
            />
            <button
              v-if="searchQuery"
              type="button"
              class="btn btn-sm"
              :title="$t('common.reset')"
              @click="searchQuery = ''"
            >
              <Icon name="x" :size="12" />
            </button>
          </div>

          <div v-if="!authoringDisabled" class="seg filter-seg">
            <button type="button" :class="{ on: statusFilter === 'all' }" @click="statusFilter = 'all'">
              {{ $t('plugins.filterAll') }}
            </button>
            <button type="button" :class="{ on: statusFilter === 'mounted' }" @click="statusFilter = 'mounted'">
              {{ $t('plugins.filterMounted') }}
            </button>
            <button type="button" :class="{ on: statusFilter === 'unmounted' }" @click="statusFilter = 'unmounted'">
              {{ $t('plugins.filterUnmounted') }}
            </button>
            <button type="button" :class="{ on: statusFilter === 'failed' }" @click="statusFilter = 'failed'">
              {{ $t('plugins.filterFailed') }}
            </button>
          </div>

          <div v-if="loading && plugins.length === 0" class="empty-state list-empty">
            <p class="empty-text">{{ $t('common.loading') }}</p>
          </div>
          <div v-else-if="filteredPlugins.length === 0" class="empty-state list-empty">
            <span class="empty-icon"><Icon name="inbox" :size="24" /></span>
            <p class="empty-text">{{ plugins.length === 0 ? $t('plugins.empty') : $t('plugins.emptyFiltered') }}</p>
          </div>
          <div v-else class="plugin-list">
            <div
              v-for="p in filteredPlugins"
              :key="p.name"
              class="plugin-item"
              :class="{ selected: !showForm && selectedName === p.name }"
              role="button"
              tabindex="0"
              @click="selectPlugin(p.name)"
              @keydown.enter.prevent="selectPlugin(p.name)"
              @keydown.space.prevent="selectPlugin(p.name)"
            >
              <div class="plugin-item-top">
                <span class="plugin-item-name">{{ p.name }}</span>
                <div class="plugin-item-badges">
                  <span v-if="p.ephemeral" class="badge badge-yellow">{{ $t('plugins.ephemeralBadge') }}</span>
                  <span class="badge" :class="statusBadgeClass(p)">{{ statusLabel(p) }}</span>
                </div>
              </div>
              <div class="plugin-item-meta">{{ summaryText(p) }}</div>
              <div v-if="p.error" class="plugin-item-err">{{ p.error }}</div>
            </div>
          </div>
        </div>

        <!-- 右侧详情 / 编辑器 -->
        <div class="card detail-card">
          <!-- 创建 / 编辑表单 -->
          <template v-if="showForm">
            <div class="card-header">
              <span>{{ editingName ? $t('plugins.editPlugin', { name: editingName }) : $t('plugins.newPlugin') }}</span>
              <button type="button" class="btn btn-sm" @click="closeForm">
                <Icon name="x" :size="13" /> {{ $t('common.close') }}
              </button>
            </div>

            <div class="alert alert-warning security-alert">
              <Icon name="alert" :size="15" class="banner-icon" />
              <span>{{ $t('plugins.securityHint') }}</span>
            </div>

            <div class="form-field">
              <label class="field-label" for="plugin-name-input">{{ $t('plugins.nameLabel') }}</label>
              <input
                id="plugin-name-input"
                v-model="form.name"
                type="text"
                class="input w-full mono"
                :placeholder="$t('plugins.namePlaceholder')"
                :disabled="!!editingName"
              />
              <span class="field-hint">{{ $t('plugins.nameRuleHint') }}</span>
            </div>

            <div class="form-field">
              <div class="field-label-row">
                <label class="field-label" for="plugin-source-input">{{ $t('plugins.sourceLabel') }}</label>
                <div class="field-tools">
                  <span class="field-hint">{{ $t('plugins.lineCount', { count: sourceLineCount }) }}</span>
                  <button type="button" class="btn btn-sm" @click="insertTemplate">
                    {{ $t('plugins.insertTemplate') }}
                  </button>
                </div>
              </div>
              <textarea
                id="plugin-source-input"
                v-model="form.source"
                class="input source-textarea"
                rows="14"
                spellcheck="false"
                :placeholder="$t('plugins.sourcePlaceholder')"
                @keydown="onSourceKeydown"
              ></textarea>
            </div>

            <div class="form-options">
              <label class="checkbox-row">
                <input v-model="form.trialEnabled" type="checkbox" />
                <span>{{ $t('plugins.trialToggle') }}</span>
              </label>

              <div v-if="form.trialEnabled" class="trial-box">
                <input
                  v-model="form.trialTool"
                  type="text"
                  class="input mono"
                  :placeholder="$t('plugins.trialToolPlaceholder')"
                />
                <textarea
                  v-model="form.trialArgs"
                  class="input mono trial-args"
                  rows="3"
                  spellcheck="false"
                  :placeholder="$t('plugins.trialArgsPlaceholder')"
                ></textarea>
              </div>

              <label class="checkbox-row">
                <input v-model="form.replace" type="checkbox" />
                <span>{{ $t('plugins.replaceLabel') }}</span>
              </label>
            </div>

            <div v-if="formError" class="error-box" role="alert">
              <div class="error-box-header">
                <span>{{ $t('plugins.errorSection') }}</span>
                <button type="button" class="btn btn-sm" @click="copyError(formError)">
                  <Icon name="copy" :size="12" /> {{ $t('plugins.copyError') }}
                </button>
              </div>
              <pre class="plugin-error-pre">{{ formError }}</pre>
            </div>

            <div class="form-actions">
              <button type="button" class="btn btn-sm" :disabled="submitting" @click="closeForm">
                {{ $t('common.cancel') }}
              </button>
              <button type="button" class="btn btn-sm btn-primary" :disabled="submitting" @click="submitForm">
                <Icon :name="submitting ? 'loader' : 'check'" :size="13" />
                {{ submitting ? $t('plugins.submitting') : $t('plugins.submitMount') }}
              </button>
            </div>
          </template>

          <!-- 插件详情视图 -->
          <template v-else-if="activePlugin">
            <div class="detail-header">
              <div class="detail-title-group">
                <h3 class="detail-name">{{ activePlugin.name }}</h3>
                <span class="badge" :class="statusBadgeClass(activePlugin)">{{ statusLabel(activePlugin) }}</span>
                <span v-if="activePlugin.ephemeral" class="badge badge-yellow">{{ $t('plugins.ephemeralBadge') }}</span>
              </div>

              <div v-if="!authoringDisabled" class="detail-actions">
                <button
                  v-if="activePlugin.mounted"
                  type="button"
                  class="btn btn-sm"
                  :disabled="!!acting"
                  @click="unmountPlugin(activePlugin)"
                >
                  <Icon name="stop" :size="12" />
                  {{ acting === 'unmount' ? $t('plugins.unmounting') : $t('plugins.unmount') }}
                </button>
                <button
                  v-else-if="activePlugin.hasSource"
                  type="button"
                  class="btn btn-sm btn-primary"
                  :disabled="!!acting"
                  @click="remountPlugin(activePlugin)"
                >
                  <Icon name="play" :size="12" />
                  {{ acting === 'remount' ? $t('plugins.remounting') : $t('plugins.remount') }}
                </button>
                <button
                  type="button"
                  class="btn btn-sm"
                  :disabled="!!acting || !activePlugin.hasSource"
                  @click="openEditForm(activePlugin)"
                >
                  <Icon name="pencil" :size="12" /> {{ $t('common.edit') }}
                </button>
                <button
                  type="button"
                  class="btn btn-sm btn-danger"
                  :disabled="!!acting"
                  @click="deletePlugin(activePlugin)"
                >
                  <Icon name="trash" :size="12" /> {{ $t('common.delete') }}
                </button>
              </div>
            </div>

            <div v-if="activePlugin.error" class="error-box" role="alert">
              <div class="error-box-header">
                <span>{{ $t('plugins.startupError') }}</span>
                <button type="button" class="btn btn-sm" @click="copyError(activePlugin.error)">
                  <Icon name="copy" :size="12" /> {{ $t('plugins.copyError') }}
                </button>
              </div>
              <pre class="plugin-error-pre">{{ activePlugin.error }}</pre>
            </div>

            <div v-if="detailError" class="error-box" role="alert">
              <div class="error-box-header">
                <span>{{ $t('plugins.errorSection') }}</span>
                <div class="detail-actions">
                  <button
                    v-if="activePlugin.hasSource"
                    type="button"
                    class="btn btn-sm"
                    @click="openEditForm(activePlugin, { forceReplace: true })"
                  >
                    {{ $t('plugins.editWithReplace') }}
                  </button>
                  <button type="button" class="btn btn-sm" @click="copyError(detailError)">
                    <Icon name="copy" :size="12" /> {{ $t('plugins.copyError') }}
                  </button>
                </div>
              </div>
              <pre class="plugin-error-pre">{{ detailError }}</pre>
            </div>

            <div class="meta-grid">
              <div v-if="!authoringDisabled" class="meta-cell">
                <span class="meta-label">{{ $t('plugins.metaPersistence') }}</span>
                <span class="meta-value">{{ activePlugin.ephemeral ? $t('plugins.ephemeral') : $t('plugins.persisted') }}</span>
              </div>
              <div v-if="activePlugin.scopePath" class="meta-cell">
                <span class="meta-label">{{ $t('plugins.metaScope') }}</span>
                <span class="meta-value mono">{{ activePlugin.scopePath }}</span>
              </div>
              <div v-if="activePlugin.created" class="meta-cell">
                <span class="meta-label">{{ $t('plugins.metaCreated') }}</span>
                <span class="meta-value">{{ formatDateTime(activePlugin.created) }}</span>
              </div>
              <div v-if="activePlugin.updated" class="meta-cell">
                <span class="meta-label">{{ $t('plugins.metaUpdated') }}</span>
                <span class="meta-value">{{ formatDateTime(activePlugin.updated) }}</span>
              </div>
            </div>

            <!-- 工具清单 -->
            <div class="section">
              <h4 class="section-title">{{ $t('plugins.toolsTitle', { count: activePlugin.toolDetails.length }) }}</h4>
              <div v-if="activePlugin.toolDetails.length > 0" class="tool-list">
                <div v-for="tool in activePlugin.toolDetails" :key="tool.name" class="tool-row">
                  <div class="tool-row-main">
                    <div class="tool-row-head">
                      <span class="mono tool-row-name">{{ tool.name }}</span>
                      <span class="badge" :class="riskBadgeClass(tool.risk_level)">{{ tool.risk_level }}</span>
                      <span v-if="!tool.enabled" class="badge badge-gray">{{ $t('common.disabled') }}</span>
                    </div>
                    <div v-if="tool.description" class="tool-row-desc">{{ tool.description }}</div>
                  </div>
                  <label class="toggle-switch" :title="$t('plugins.toggleToolHint')">
                    <input
                      type="checkbox"
                      :checked="tool.enabled"
                      :disabled="!!togglingTools[tool.name]"
                      @change="toggleTool(tool, $event)"
                    />
                    <span class="toggle-slider"></span>
                  </label>
                </div>
              </div>
              <div v-else class="section-empty">
                {{ activePlugin.mounted ? $t('plugins.noTools') : $t('plugins.unmountedToolsHint') }}
              </div>
            </div>

            <!-- 能力与横切端口 -->
            <div v-if="!authoringDisabled" class="bindings-grid">
              <div class="section">
                <h4 class="section-title">{{ $t('plugins.capsTitle', { count: activePlugin.capabilities.length }) }}</h4>
                <div v-if="activePlugin.capabilities.length > 0" class="chip-list">
                  <span v-for="cap in activePlugin.capabilities" :key="cap" class="badge badge-blue mono">{{ cap }}</span>
                </div>
                <div v-else class="section-empty">{{ $t('common.none') }}</div>
              </div>
              <div class="section">
                <h4 class="section-title">{{ $t('plugins.portsTitle', { count: activePlugin.ports.length }) }}</h4>
                <div v-if="activePlugin.ports.length > 0" class="chip-list">
                  <span v-for="port in activePlugin.ports" :key="port" class="badge badge-blue mono">{{ port }}</span>
                </div>
                <div v-else class="section-empty">{{ $t('common.none') }}</div>
              </div>
            </div>
            <div v-else class="section-empty">{{ $t('plugins.authoringDisabledCapsHint') }}</div>

            <!-- 源码 -->
            <div class="section">
              <h4 class="section-title">{{ $t('plugins.sourceTitle') }}</h4>
              <CodeBlock v-if="activePlugin.hasSource" language="python" :code="activePlugin.source" />
              <div v-else class="section-empty">
                {{ authoringDisabled ? $t('plugins.sourceUnavailable') : $t('plugins.noSourcePersisted') }}
              </div>
            </div>
          </template>

          <!-- 空选择态 -->
          <div v-else class="empty-state detail-empty">
            <span class="empty-icon"><Icon name="plug" :size="28" /></span>
            <p class="empty-text">{{ $t('plugins.selectHint') }}</p>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.plugin-banner {
  align-items: flex-start;
  margin-bottom: var(--space-lg);
}
.banner-icon {
  flex-shrink: 0;
  margin-top: 2px;
}
.banner-body {
  flex: 1;
  min-width: 0;
}
.banner-body p {
  margin-top: 3px;
  font-size: var(--text-sm);
  line-height: 1.5;
  opacity: 0.92;
}
.plugins-grid {
  display: grid;
  grid-template-columns: minmax(280px, 1fr) 1.6fr;
  gap: var(--space-md);
  align-items: start;
}
.list-card,
.detail-card {
  min-width: 0;
}
.list-search {
  margin-bottom: var(--space-sm);
}
.filter-seg {
  margin-bottom: var(--space-md);
}
.plugin-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  max-height: 600px;
  overflow-y: auto;
}
.plugin-item {
  padding: 10px 12px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-light);
  background: var(--bg-primary);
  cursor: pointer;
}
.plugin-item:hover {
  background: var(--bg-tertiary);
  border-color: var(--border);
}
.plugin-item.selected {
  background: var(--info-bg);
  border-color: color-mix(in srgb, var(--info) 38%, transparent);
}
.plugin-item-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.plugin-item-name {
  font-family: var(--font-mono);
  font-size: var(--text-base);
  font-weight: 600;
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.plugin-item-badges {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-shrink: 0;
}
.plugin-item-meta {
  font-size: var(--text-xs);
  color: var(--text-muted);
  margin-top: 4px;
}
.plugin-item-err {
  font-size: var(--text-xs);
  color: var(--danger);
  margin-top: 4px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.list-empty,
.detail-empty {
  padding: 40px 16px;
}
.detail-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px;
  margin-bottom: var(--space-lg);
}
.detail-title-group {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  min-width: 0;
}
.detail-name {
  font-family: var(--font-mono);
  font-size: var(--text-lg);
  font-weight: 650;
  word-break: break-all;
}
.detail-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}
.meta-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
  gap: 8px 14px;
  padding: 12px;
  border-radius: var(--radius-sm);
  background: var(--bg-tertiary);
  border: 1px solid var(--border-light);
  margin-bottom: var(--space-lg);
}
.meta-cell {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}
.meta-label {
  font-size: var(--text-xs);
  color: var(--text-muted);
}
.meta-value {
  font-size: var(--text-sm);
  color: var(--text-primary);
  word-break: break-all;
}
.section {
  margin-top: var(--space-lg);
}
.section-title {
  font-size: var(--text-sm);
  font-weight: 600;
  color: var(--text-secondary);
  margin-bottom: var(--space-sm);
}
.section-empty {
  font-size: var(--text-xs);
  color: var(--text-muted);
  padding: 8px 0;
}
.tool-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.tool-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 9px 12px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-light);
  background: var(--bg-primary);
}
.tool-row-main {
  flex: 1;
  min-width: 0;
}
.tool-row-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}
.tool-row-name {
  font-size: var(--text-sm);
  font-weight: 600;
  color: var(--text-primary);
}
.tool-row-desc {
  font-size: var(--text-xs);
  color: var(--text-muted);
  margin-top: 3px;
  line-height: 1.45;
}
.bindings-grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: var(--space-md);
}
.chip-list {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.security-alert {
  font-size: var(--text-xs);
  margin-bottom: var(--space-md);
}
.form-field {
  display: flex;
  flex-direction: column;
  gap: 5px;
  margin-bottom: var(--space-md);
}
.field-label-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.field-tools {
  display: flex;
  align-items: center;
  gap: 8px;
}
.field-label {
  font-size: var(--text-sm);
  font-weight: 600;
  color: var(--text-secondary);
}
.field-hint {
  font-size: var(--text-xs);
  color: var(--text-muted);
}
.source-textarea {
  width: 100%;
  font-family: var(--font-mono);
  font-size: var(--text-sm);
  line-height: 1.5;
  min-height: 240px;
}
.form-options {
  display: flex;
  flex-direction: column;
  gap: 10px;
  margin-bottom: var(--space-md);
}
.checkbox-row {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  font-size: var(--text-sm);
  color: var(--text-primary);
  cursor: pointer;
}
.checkbox-row input {
  margin-top: 3px;
}
.trial-box {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 10px 12px;
  border-radius: var(--radius-sm);
  background: var(--bg-tertiary);
  border: 1px solid var(--border-light);
}
.trial-args {
  font-size: var(--text-xs);
  min-height: 64px;
}
.error-box {
  margin-top: var(--space-md);
  margin-bottom: var(--space-md);
  border: 1px solid color-mix(in srgb, var(--danger) 35%, transparent);
  background: var(--danger-bg);
  border-radius: var(--radius-sm);
  overflow: hidden;
}
.error-box-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
  padding: 6px 10px;
  font-size: var(--text-xs);
  font-weight: 600;
  color: var(--danger);
  border-bottom: 1px solid color-mix(in srgb, var(--danger) 20%, transparent);
}
.plugin-error-pre {
  margin: 0;
  padding: 10px 12px;
  font-family: var(--font-mono);
  font-size: var(--text-xs);
  line-height: 1.5;
  color: var(--danger);
  white-space: pre-wrap;
  word-break: break-word;
  max-height: 240px;
  overflow-y: auto;
}
.form-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  margin-top: var(--space-lg);
}
.mono {
  font-family: var(--font-mono);
}
.w-full {
  width: 100%;
}

@media (max-width: 900px) {
  .plugins-grid,
  .bindings-grid {
    grid-template-columns: 1fr;
  }
}
</style>
