<script setup>
import { ref, computed } from 'vue'
import { endpoints, formatApiError } from '@/api.js'
import { useToastStore } from '@/stores/toast.js'
import { useConfirm } from '@/composables/useDialog.js'
import Icon from '@/components/Icon.vue'
import { useI18n } from 'vue-i18n'

const props = defineProps({
  sessions: { type: Array, default: () => [] },
  activeId: { type: String, default: null },
  collapsed: { type: Boolean, default: false },
  processingIds: { type: Array, default: () => [] },
})

const emit = defineEmits(['select', 'delete', 'rename', 'new', 'update:collapsed'])
const { t } = useI18n()
const toast = useToastStore()
const confirm = useConfirm()

const search = ref('')
const manage = ref(false)
const selected = ref({})

const filtered = computed(() => {
  const q = search.value.trim().toLowerCase()
  if (!q) return props.sessions
  return props.sessions.filter((s) =>
    (s.title || '').toLowerCase().includes(q) || (s.session_id || '').toLowerCase().includes(q)
  )
})
const selectedCount = computed(() => Object.values(selected.value).filter(Boolean).length)

function toggleManage() {
  manage.value = !manage.value
  selected.value = {}
}

function toggleOne(sid) {
  selected.value = { ...selected.value, [sid]: !selected.value[sid] }
}

function toggleAll() {
  const allSelected = filtered.value.length > 0 && filtered.value.every((s) => selected.value[s.session_id])
  selected.value = {}
  if (!allSelected) for (const s of filtered.value) selected.value[s.session_id] = true
}

async function handleBatchDelete() {
  const ids = filtered.value.filter((s) => selected.value[s.session_id]).map((s) => s.session_id)
  if (!ids.length) return
  if (!(await confirm(t('sessionList.batchDeleteConfirm', { count: ids.length })))) return
  try {
    const r = await endpoints.batchDeleteSessions(ids)
    toast.show(t('sessionList.deleted', { count: r.data?.count || ids.length }), 'success')
    manage.value = false
    selected.value = {}
    emit('delete', null)  // 通知父组件刷新
  } catch (e) {
    toast.show(t('sessionList.deleteFailed', { err: formatApiError(e, t('common.failed')) }), 'error')
  }
}

function isRunning(sid) {
  return props.processingIds?.includes(sid)
}
</script>

<template>
  <div class="session-list" :class="{ collapsed }">
    <template v-if="collapsed">
      <div class="session-list-collapsed-inner">
        <button class="session-expand-btn" @click="emit('update:collapsed', false)" :title="$t('sessionList.expandList')"><Icon name="right" :size="16" /></button>
      </div>
    </template>

    <template v-else>
      <div class="session-list-header">
        <h3 style="font-size:14px;color:var(--text-secondary)">{{ $t('sessionList.title') }}</h3>
        <div style="display:flex;gap:4px">
          <button v-if="manage" class="btn btn-sm btn-danger" :disabled="!selectedCount" @click="handleBatchDelete"><Icon name="trash" :size="13" /> {{ $t('common.delete') }}({{ selectedCount }})</button>
          <button class="btn btn-sm" :class="{ 'btn-primary': manage }" @click="toggleManage">{{ manage ? $t('sessionList.done') : $t('sessionList.batch') }}</button>
          <button class="session-collapse-btn" @click="emit('update:collapsed', true)" :title="$t('sessionList.collapseList')"><Icon name="left" :size="16" /></button>
        </div>
      </div>
      <div class="session-list-body">
        <button class="btn btn-sm" style="width:100%;justify-content:center;margin-bottom:8px" @click="emit('new')">+ {{ $t('sessionList.newSession') }}</button>
        <div class="session-search">
          <Icon name="search" :size="14" style="color:var(--text-muted)" />
          <input class="input" v-model="search" :placeholder="$t('sessionList.searchPlaceholder')" style="border:none;background:transparent;flex:1;padding:4px 0;outline:none" />
          <button v-if="search" type="button" class="btn btn-sm" style="padding:0 4px;border:none;background:transparent;color:var(--text-muted)" :title="$t('sessionList.clearSearch')" @click="search = ''">
            <Icon name="x" :size="12" />
          </button>
        </div>
        <div v-if="manage" class="session-manage-bar">
          <label style="display:flex;align-items:center;gap:6px;font-size:12px;color:var(--text-secondary);cursor:pointer">
            <input type="checkbox" :checked="filtered.length > 0 && filtered.every(s => selected[s.session_id])" @change="toggleAll" /> {{ $t('sessionList.selectAll') }}
          </label>
          <span style="flex:1"></span>
          <span style="font-size:11px;color:var(--text-muted)">{{ $t('sessionList.clickToSelect') }}</span>
        </div>
        <div v-if="filtered.length === 0" class="chat-sessions-empty">{{ search.trim() ? $t('sessionList.noMatch') : $t('sessionList.empty') }}</div>
        <div
          v-for="s in filtered"
          :key="s.session_id"
          class="session-item"
          :class="{ active: !manage && activeId === s.session_id, 'manage-checked': manage && selected[s.session_id] }"
          @click="manage ? toggleOne(s.session_id) : emit('select', s.session_id)"
        >
          <div class="session-item-main">
            <input v-if="manage" type="checkbox" :checked="!!selected[s.session_id]" @click.stop="toggleOne(s.session_id)" />
            <div class="session-item-text">
              <div class="session-title">
                <span v-if="isRunning(s.session_id)" class="status-dot checking" style="display:inline-block;width:6px;height:6px;margin-right:5px;vertical-align:middle"></span>
                {{ (s.title || s.session_id || '').slice(0, 30) }}
              </div>
              <div class="session-time">
                {{ (s.last_active || s.created_at || '').slice(5, 16).replace('T', ' ') }}
                <template v-if="s.message_count"> · {{ $t('sessionList.messages', { count: s.message_count }) }}</template>
              </div>
            </div>
          </div>
          <div v-if="!manage" class="session-item-actions" @click.stop>
            <button class="btn btn-sm" @click="emit('rename', s.session_id)" :title="$t('sessionList.rename')"><Icon name="pencil" :size="13" /></button>
            <button class="btn btn-sm" style="color:var(--danger)" @click="emit('delete', s.session_id)" :title="$t('common.delete')"><Icon name="trash" :size="13" /></button>
          </div>
        </div>
      </div>
    </template>
  </div>
</template>
