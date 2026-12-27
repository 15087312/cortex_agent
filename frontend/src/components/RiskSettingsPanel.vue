<script setup>
import { ref, reactive, computed, onMounted } from 'vue'
import { endpoints } from '@/api.js'
import { useToastStore } from '@/stores/toast.js'
import { useI18n } from 'vue-i18n'

const { t } = useI18n()
const toast = useToastStore()

const loading = ref(false)
const saving = ref(false)
const loadError = ref('')
const saveError = ref('')
const conflictWarning = ref(false)
const version = ref(1)

const capabilities = reactive({
  risk_enabled: true,
  private_isolation_ready: false,
  deep_recall_isolated: false,
})

const DEFAULT_SETTINGS = {
  // 1. 讨论策略
  round_policy: 'adaptive',
  rounds: 4,
  min_rounds: 0,
  stagnation_rounds: 2,
  supervisor_ids: [],
  max_supervisors: 2,
  dispatch_mode: 'parallel',
  max_parallel: 2,
  max_experts: 3,
  // 2. 记忆召回
  recall_candidates: 30,
  recall_items: 12,
  memory_tokens: 6000,
  recall_threshold: 0.1,
  deep_recall: 'auto',
  recall_timeout_s: 8,
  // 3. 公共与私聊
  board_tokens: 50000,
  max_posts_per_round: 24,
  private_enabled: true,
  wake_supervisor_on_dm: true,
  max_pairs: 6,
  private_exchanges_per_pair: 4,
  private_retention_days: 7,
  // 4. 自主行为
  supervisor_autonomy: true,
  allow_autonomous_expert_delegation: true,
  allow_unassigned_readonly_self_check: false,
  max_autonomous_tasks_per_supervisor: 3,
  max_autonomy_depth: 2,
  // 5. 资源控制
  round_timeout_s: 180,
  run_timeout_s: 900,
  max_model_calls: 48,
  max_total_tokens: 1000000,
  retry_limit: 1,
}

const form = reactive({
  ...DEFAULT_SETTINGS,
  supervisor_ids: [],
})

const lastCustomRetentionDays = ref(7)
const retentionMode = computed(() => {
  if (form.private_retention_days === 0) return 'immediate'
  if (typeof form.private_retention_days === 'number' && form.private_retention_days < 0) return 'permanent'
  return 'custom'
})

function setRetentionMode(mode) {
  if (typeof form.private_retention_days === 'number' && form.private_retention_days > 0) {
    lastCustomRetentionDays.value = form.private_retention_days
  }
  if (mode === 'immediate') {
    form.private_retention_days = 0
  } else if (mode === 'permanent') {
    form.private_retention_days = -1
  } else {
    form.private_retention_days = Math.min(3650, Math.max(1, Math.round(Number(lastCustomRetentionDays.value) || 7)))
  }
}

function resetDefaults() {
  for (const k of Object.keys(DEFAULT_SETTINGS)) {
    form[k] = Array.isArray(DEFAULT_SETTINGS[k]) ? [...DEFAULT_SETTINGS[k]] : DEFAULT_SETTINGS[k]
  }
  lastCustomRetentionDays.value = DEFAULT_SETTINGS.private_retention_days
  saveError.value = ''
  conflictWarning.value = false
}

const supervisorIdsText = computed({
  get: () => (Array.isArray(form.supervisor_ids) ? form.supervisor_ids.join(', ') : ''),
  set: (v) => {
    form.supervisor_ids = String(v || '')
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean)
  },
})

// 与后端 estimate_calls() 对齐的实时预算估算
const liveEstimate = computed(() => {
  const nSup = Math.max(1, Number(form.max_supervisors) || 1)
  const r = Math.max(1, Number(form.rounds) || 1)
  const baseDiscussionCalls = 1 + r * (nSup + 1)
  const reserveFinalCalls = 1
  const maxPrivateCalls = form.private_enabled
    ? Math.max(0, Number(form.max_pairs) || 0) * Math.max(0, Number(form.private_exchanges_per_pair) || 0) * 2
    : 0
  const maxCalls = Math.max(1, Number(form.max_model_calls) || 1)
  const estimatedTotalUpper = baseDiscussionCalls + reserveFinalCalls + maxPrivateCalls
  const headroomAfterBase = Math.max(0, maxCalls - baseDiscussionCalls - reserveFinalCalls)
  const budgetShortfall = Math.max(0, estimatedTotalUpper - maxCalls)
  return {
    base_discussion_calls: baseDiscussionCalls,
    reserve_final_calls: reserveFinalCalls,
    max_private_calls: maxPrivateCalls,
    estimated_total_upper: estimatedTotalUpper,
    headroom_after_base: headroomAfterBase,
    budget_shortfall_for_full_private: budgetShortfall,
    private_budget_warning: budgetShortfall > 0,
  }
})

function applyPayload(data) {
  if (!data) return
  if (typeof data.version === 'number') version.value = data.version
  if (data.settings && typeof data.settings === 'object') {
    for (const k of Object.keys(form)) {
      if (k in data.settings && data.settings[k] !== undefined) {
        form[k] = data.settings[k]
      }
    }
    if (typeof data.settings.private_retention_days === 'number' && data.settings.private_retention_days > 0) {
      lastCustomRetentionDays.value = data.settings.private_retention_days
    }
  }
  if (data.capabilities && typeof data.capabilities === 'object') {
    capabilities.risk_enabled = Boolean(data.capabilities.risk_enabled)
    capabilities.private_isolation_ready = Boolean(data.capabilities.private_isolation_ready)
    capabilities.deep_recall_isolated = Boolean(data.capabilities.deep_recall_isolated)
  }
}

async function loadConfig() {
  loading.value = true
  loadError.value = ''
  conflictWarning.value = false
  saveError.value = ''
  try {
    const res = await endpoints.riskConfig()
    const payload = res?.data || res
    applyPayload(payload)
  } catch (e) {
    loadError.value = e?.body?.error?.message || e?.message || String(e?.status || t('settings.networkError'))
  } finally {
    loading.value = false
  }
}

function formatValidationError(e) {
  const base = e?.body?.error?.message || e?.body?.detail || t('settings.risk.validationError')
  const details = e?.body?.error?.details
  if (Array.isArray(details) && details.length > 0) {
    const formatted = details
      .map((d) => {
        const loc = Array.isArray(d?.loc) && d.loc.length ? d.loc.join('.') + ': ' : ''
        const msg = d?.msg || ''
        return (loc + msg).trim()
      })
      .filter(Boolean)
      .join('；')
    if (formatted) return `${base}（${formatted}）`
  }
  return String(base)
}

async function saveConfig() {
  saving.value = true
  saveError.value = ''
  conflictWarning.value = false
  try {
    const payloadSettings = {}
    for (const k of Object.keys(form)) {
      payloadSettings[k] = Array.isArray(form[k]) ? [...form[k]] : form[k]
    }
    payloadSettings.min_rounds = 0
    payloadSettings.round_policy = 'adaptive'
    const res = await endpoints.updateRiskConfig(payloadSettings, version.value)
    const payload = res?.data || res
    applyPayload(payload)
    toast.show(t('settings.risk.saved'), 'success')
  } catch (e) {
    if (e?.status === 409) {
      conflictWarning.value = true
      saveError.value = t('settings.risk.conflict')
      toast.show(t('settings.risk.conflict'), 'warning')
    } else if (e?.status === 422) {
      const detail = formatValidationError(e)
      saveError.value = detail
      toast.show(t('settings.saveFailed') + ': ' + detail, 'error')
    } else {
      const msg = e?.body?.error?.message || e?.message || String(e?.status || t('settings.networkError'))
      saveError.value = msg
      toast.show(t('settings.saveFailed') + ': ' + msg, 'error')
    }
  } finally {
    saving.value = false
  }
}

onMounted(() => {
  loadConfig()
})
</script>

<template>
  <div class="risk-settings-panel" data-test="risk-settings-panel">
    <div class="risk-panel-header">
      <div>
        <div class="settings-group-title">{{ $t('settings.risk.title') }}</div>
        <p class="settings-hint">{{ $t('settings.risk.hint') }}</p>
      </div>
      <div class="risk-panel-meta">
        <span class="risk-badge risk-badge-version" data-test="risk-config-version">v{{ version }}</span>
        <span
          v-if="!capabilities.private_isolation_ready"
          class="risk-badge risk-badge-warn"
          data-test="risk-private-isolation-badge"
          :title="$t('settings.risk.isolationNotReadyDesc')"
        >
          {{ $t('settings.risk.isolationNotReady') }}
        </span>
      </div>
    </div>

    <div v-if="loading" class="risk-banner risk-banner-info">{{ $t('common.loading') }}</div>
    <div v-if="loadError" class="risk-banner risk-banner-error">
      <span>{{ $t('settings.risk.loadFailed') }}: {{ loadError }}</span>
      <button type="button" class="btn btn-sm" @click="loadConfig">{{ $t('common.retry') }}</button>
    </div>
    <div v-if="conflictWarning" class="risk-banner risk-banner-warn" data-test="risk-conflict-banner">
      <span>{{ $t('settings.risk.conflict') }}</span>
      <button type="button" class="btn btn-sm" data-test="risk-reload-btn" @click="loadConfig">{{ $t('settings.risk.reloadLatest') }}</button>
    </div>
    <div v-if="saveError && !conflictWarning" class="risk-banner risk-banner-error" data-test="risk-save-error">
      <span>{{ saveError }}</span>
    </div>

    <!-- 1. 讨论策略 -->
    <div class="risk-group" data-test="risk-group-discussion">
      <div class="risk-group-title">{{ $t('settings.risk.groups.discussion') }}</div>
      <div class="setting-row">
        <div class="lbl"><div class="t">{{ $t('settings.risk.rounds') }}</div><div class="d">{{ $t('settings.risk.roundsDesc') }}</div></div>
        <div class="setting-ctl"><input class="input w-110" type="number" min="1" max="20" data-test="risk-max-rounds-input" v-model.number="form.rounds" /></div>
      </div>
      <div class="setting-row">
        <div class="lbl"><div class="t">{{ $t('settings.risk.maxSupervisors') }}</div></div>
        <div class="setting-ctl"><input class="input w-110" type="number" min="1" max="4" v-model.number="form.max_supervisors" /></div>
      </div>
      <div class="setting-row">
        <div class="lbl"><div class="t">{{ $t('settings.risk.dispatchMode') }}</div><div class="d">{{ $t('settings.risk.dispatchModeDesc') }}</div></div>
        <div class="setting-ctl">
          <select class="input w-140" data-test="risk-dispatch-mode-select" v-model="form.dispatch_mode">
            <option value="parallel">{{ $t('settings.risk.dispatchParallel') }}</option>
            <option value="sequential">{{ $t('settings.risk.dispatchSequential') }}</option>
          </select>
        </div>
      </div>
      <div class="setting-row">
        <div class="lbl"><div class="t">{{ $t('settings.risk.maxParallel') }}</div><div class="d">{{ $t('settings.risk.maxParallelDesc') }}</div></div>
        <div class="setting-ctl"><input class="input w-110" type="number" min="1" max="4" v-model.number="form.max_parallel" /></div>
      </div>
      <div class="setting-row">
        <div class="lbl"><div class="t">{{ $t('settings.risk.maxExperts') }}</div></div>
        <div class="setting-ctl"><input class="input w-110" type="number" min="0" max="8" v-model.number="form.max_experts" /></div>
      </div>
      <div class="setting-row">
        <div class="lbl"><div class="t">{{ $t('settings.risk.supervisorIds') }}</div><div class="d">{{ $t('settings.risk.supervisorIdsDesc') }}</div></div>
        <div class="setting-ctl"><input class="input w-240" v-model="supervisorIdsText" :placeholder="$t('settings.risk.supervisorIdsPlaceholder')" /></div>
      </div>
    </div>

    <!-- 2. 记忆召回 -->
    <div class="risk-group" data-test="risk-group-recall">
      <div class="risk-group-title">{{ $t('settings.risk.groups.recall') }}</div>
      <div class="setting-row">
        <div class="lbl"><div class="t">{{ $t('settings.risk.recallCandidates') }}</div></div>
        <div class="setting-ctl"><input class="input w-110" type="number" min="5" max="100" v-model.number="form.recall_candidates" /></div>
      </div>
      <div class="setting-row">
        <div class="lbl"><div class="t">{{ $t('settings.risk.recallItems') }}</div></div>
        <div class="setting-ctl"><input class="input w-110" type="number" min="1" :max="Math.min(30, form.recall_candidates || 30)" v-model.number="form.recall_items" /></div>
      </div>
      <div class="setting-row">
        <div class="lbl"><div class="t">{{ $t('settings.risk.memoryTokens') }}</div></div>
        <div class="setting-ctl"><input class="input w-110" type="number" min="512" max="200000" step="1000" v-model.number="form.memory_tokens" /></div>
      </div>
      <div class="setting-row">
        <div class="lbl"><div class="t">{{ $t('settings.risk.recallThreshold') }}</div></div>
        <div class="setting-ctl"><input class="input w-110" type="number" min="0" max="1" step="0.05" v-model.number="form.recall_threshold" /></div>
      </div>
      <div class="setting-row">
        <div class="lbl"><div class="t">{{ $t('settings.risk.deepRecall') }}</div><div class="d">{{ $t('settings.risk.deepRecallDesc') }}</div></div>
        <div class="setting-ctl">
          <div class="seg">
            <button type="button" :class="{ on: form.deep_recall === 'auto' }" @click="form.deep_recall = 'auto'">{{ $t('settings.risk.deepAuto') }}</button>
            <button type="button" :class="{ on: form.deep_recall === 'on' }" @click="form.deep_recall = 'on'">{{ $t('common.on') }}</button>
            <button type="button" :class="{ on: form.deep_recall === 'off' }" @click="form.deep_recall = 'off'">{{ $t('common.off') }}</button>
          </div>
        </div>
      </div>
      <div class="setting-row">
        <div class="lbl"><div class="t">{{ $t('settings.risk.recallTimeout') }}</div></div>
        <div class="setting-ctl"><input class="input w-110" type="number" min="2" max="30" v-model.number="form.recall_timeout_s" /></div>
      </div>
    </div>

    <!-- 3. 公共与私聊 -->
    <div class="risk-group" data-test="risk-group-comms">
      <div class="risk-group-title">
        <span>{{ $t('settings.risk.groups.comms') }}</span>
        <span v-if="!capabilities.private_isolation_ready" class="risk-inline-note">{{ $t('settings.risk.isolationNotReadyDesc') }}</span>
      </div>
      <div class="setting-row">
        <div class="lbl"><div class="t">{{ $t('settings.risk.boardTokens') }}</div></div>
        <div class="setting-ctl"><input class="input w-110" type="number" min="512" max="500000" step="1000" data-test="risk-board-tokens-input" v-model.number="form.board_tokens" /></div>
      </div>
      <div class="setting-row">
        <div class="lbl"><div class="t">{{ $t('settings.risk.maxPostsPerRound') }}</div></div>
        <div class="setting-ctl"><input class="input w-110" type="number" min="4" max="100" v-model.number="form.max_posts_per_round" /></div>
      </div>
      <div class="setting-row">
        <div class="lbl"><div class="t">{{ $t('settings.risk.privateEnabled') }}</div><div class="d">{{ $t('settings.risk.privateEnabledDesc') }}</div></div>
        <div class="setting-ctl"><label class="toggle-switch"><input type="checkbox" v-model="form.private_enabled" /><span class="toggle-slider"></span></label></div>
      </div>
      <div class="setting-row">
        <div class="lbl"><div class="t">{{ $t('settings.risk.wakeSupervisorOnDm') }}</div></div>
        <div class="setting-ctl"><label class="toggle-switch"><input type="checkbox" v-model="form.wake_supervisor_on_dm" :disabled="!form.private_enabled" /><span class="toggle-slider"></span></label></div>
      </div>
      <div class="setting-row">
        <div class="lbl"><div class="t">{{ $t('settings.risk.maxPairs') }}</div></div>
        <div class="setting-ctl"><input class="input w-110" type="number" min="1" max="20" v-model.number="form.max_pairs" :disabled="!form.private_enabled" /></div>
      </div>
      <div class="setting-row">
        <div class="lbl"><div class="t">{{ $t('settings.risk.privateExchanges') }}</div></div>
        <div class="setting-ctl"><input class="input w-110" type="number" min="1" max="8" v-model.number="form.private_exchanges_per_pair" :disabled="!form.private_enabled" /></div>
      </div>
      <div class="setting-row">
        <div class="lbl"><div class="t">{{ $t('settings.risk.privateRetentionDays') }}</div></div>
        <div class="setting-ctl">
          <div class="risk-retention-ctl">
            <div class="seg" data-test="risk-retention-seg">
              <button
                type="button"
                data-test="risk-retention-immediate"
                :class="{ on: retentionMode === 'immediate' }"
                @click="setRetentionMode('immediate')"
              >{{ $t('settings.risk.retentionImmediate') }}</button>
              <button
                type="button"
                data-test="risk-retention-custom"
                :class="{ on: retentionMode === 'custom' }"
                @click="setRetentionMode('custom')"
              >{{ $t('settings.risk.retentionCustom') }}</button>
              <button
                type="button"
                data-test="risk-retention-permanent"
                :class="{ on: retentionMode === 'permanent' }"
                @click="setRetentionMode('permanent')"
              >{{ $t('settings.risk.retentionPermanent') }}</button>
            </div>
            <div v-if="retentionMode === 'custom'" class="risk-retention-custom-box">
              <input
                class="input w-90"
                type="number"
                min="1"
                max="3650"
                data-test="risk-retention-custom-input"
                v-model.number="form.private_retention_days"
              />
              <span class="risk-retention-unit">{{ $t('settings.risk.retentionDaysUnit') }}</span>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- 4. 自主行为 -->
    <div class="risk-group" data-test="risk-group-autonomy">
      <div class="risk-group-title">{{ $t('settings.risk.groups.autonomy') }}</div>
      <div class="setting-row">
        <div class="lbl"><div class="t">{{ $t('settings.risk.supervisorAutonomy') }}</div><div class="d">{{ $t('settings.risk.supervisorAutonomyDesc') }}</div></div>
        <div class="setting-ctl"><label class="toggle-switch"><input type="checkbox" v-model="form.supervisor_autonomy" /><span class="toggle-slider"></span></label></div>
      </div>
      <div class="setting-row">
        <div class="lbl"><div class="t">{{ $t('settings.risk.allowExpertDelegation') }}</div><div class="d">{{ $t('settings.risk.allowExpertDelegationDesc') }}</div></div>
        <div class="setting-ctl"><label class="toggle-switch"><input type="checkbox" v-model="form.allow_autonomous_expert_delegation" :disabled="!form.supervisor_autonomy" /><span class="toggle-slider"></span></label></div>
      </div>
      <div class="setting-row">
        <div class="lbl"><div class="t">{{ $t('settings.risk.allowUnassignedSelfCheck') }}</div><div class="d">{{ $t('settings.risk.allowUnassignedSelfCheckDesc') }}</div></div>
        <div class="setting-ctl"><label class="toggle-switch"><input type="checkbox" v-model="form.allow_unassigned_readonly_self_check" :disabled="!form.supervisor_autonomy" /><span class="toggle-slider"></span></label></div>
      </div>
      <div class="setting-row">
        <div class="lbl"><div class="t">{{ $t('settings.risk.maxAutonomousTasks') }}</div></div>
        <div class="setting-ctl"><input class="input w-110" type="number" min="1" max="10" v-model.number="form.max_autonomous_tasks_per_supervisor" :disabled="!form.supervisor_autonomy" /></div>
      </div>
      <div class="setting-row">
        <div class="lbl"><div class="t">{{ $t('settings.risk.maxAutonomyDepth') }}</div></div>
        <div class="setting-ctl"><input class="input w-110" type="number" min="1" max="3" v-model.number="form.max_autonomy_depth" :disabled="!form.supervisor_autonomy" /></div>
      </div>
    </div>

    <!-- 5. 资源控制 -->
    <div class="risk-group" data-test="risk-group-resources">
      <div class="risk-group-title">{{ $t('settings.risk.groups.resources') }}</div>
      <div class="setting-row">
        <div class="lbl"><div class="t">{{ $t('settings.risk.maxModelCalls') }}</div><div class="d">{{ $t('settings.risk.maxModelCallsDesc') }}</div></div>
        <div class="setting-ctl"><input class="input w-110" type="number" min="4" max="200" v-model.number="form.max_model_calls" /></div>
      </div>
      <div class="setting-row">
        <div class="lbl"><div class="t">{{ $t('settings.risk.maxTotalTokens') }}</div></div>
        <div class="setting-ctl"><input class="input w-140" type="number" min="10000" max="20000000" step="50000" v-model.number="form.max_total_tokens" /></div>
      </div>
      <div class="setting-row">
        <div class="lbl"><div class="t">{{ $t('settings.risk.roundTimeout') }}</div></div>
        <div class="setting-ctl"><input class="input w-110" type="number" min="30" max="900" v-model.number="form.round_timeout_s" /></div>
      </div>
      <div class="setting-row">
        <div class="lbl"><div class="t">{{ $t('settings.risk.runTimeout') }}</div></div>
        <div class="setting-ctl"><input class="input w-110" type="number" min="60" max="3600" v-model.number="form.run_timeout_s" /></div>
      </div>
      <div class="setting-row">
        <div class="lbl"><div class="t">{{ $t('settings.risk.retryLimit') }}</div></div>
        <div class="setting-ctl"><input class="input w-110" type="number" min="0" max="2" v-model.number="form.retry_limit" /></div>
      </div>

      <!-- 实时预算核算提示 -->
      <div
        class="risk-budget-box"
        :class="{ warn: liveEstimate.private_budget_warning }"
        data-test="risk-budget-summary"
      >
        <div class="risk-budget-line">
          <span>{{ $t('settings.risk.budgetBase', { n: liveEstimate.base_discussion_calls }) }}</span>
          <span>{{ $t('settings.risk.budgetFinal', { n: liveEstimate.reserve_final_calls }) }}</span>
          <span>{{ $t('settings.risk.budgetPrivate', { n: liveEstimate.max_private_calls }) }}</span>
          <span><b>{{ $t('settings.risk.budgetUpper', { n: liveEstimate.estimated_total_upper, limit: form.max_model_calls }) }}</b></span>
        </div>
        <div v-if="liveEstimate.private_budget_warning" class="risk-budget-warn" data-test="risk-budget-warning">
          {{ $t('settings.risk.budgetWarning', { shortfall: liveEstimate.budget_shortfall_for_full_private, headroom: liveEstimate.headroom_after_base }) }}
        </div>
      </div>
    </div>

    <div class="risk-panel-footer">
      <button type="button" class="btn btn-sm" data-test="risk-reset-btn" :disabled="loading || saving" @click="resetDefaults">{{ $t('settings.risk.resetDefaults') }}</button>
      <button type="button" class="btn btn-sm" :disabled="loading || saving" @click="loadConfig">{{ $t('common.refresh') }}</button>
      <button type="button" class="btn btn-sm btn-primary" data-test="risk-save-btn" :disabled="loading || saving" @click="saveConfig">
        {{ saving ? $t('common.saving') : $t('settings.risk.save') }}
      </button>
    </div>
  </div>
</template>

<style scoped>
.risk-settings-panel {
  margin-top: 12px;
  padding: 14px;
  border: 1px solid var(--border);
  border-radius: 10px;
  background: var(--bg-inset);
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.risk-panel-header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}
.risk-panel-meta {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.risk-badge {
  font-size: 11px;
  font-weight: 500;
  padding: 2px 8px;
  border-radius: 999px;
  border: 1px solid var(--border);
  background: var(--bg-secondary);
  color: var(--text-secondary);
}
.risk-badge-warn {
  background: rgba(250, 166, 26, 0.14);
  border-color: rgba(250, 166, 26, 0.4);
  color: #b45309;
}
.risk-group {
  padding: 10px 12px;
  border: 1px solid var(--border-light, var(--border));
  border-radius: 8px;
  background: var(--bg-tertiary, transparent);
}
.risk-group-title {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
  margin-bottom: 6px;
}
.risk-inline-note {
  font-size: 11px;
  font-weight: 400;
  color: #b45309;
}
.risk-banner {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 8px 12px;
  border-radius: 6px;
  font-size: 12px;
}
.risk-banner-info {
  background: rgba(59, 130, 246, 0.08);
  border: 1px solid rgba(59, 130, 246, 0.25);
  color: var(--text-secondary);
}
.risk-banner-warn {
  background: rgba(250, 166, 26, 0.12);
  border: 1px solid rgba(250, 166, 26, 0.35);
  color: #b45309;
}
.risk-banner-error {
  background: rgba(239, 68, 68, 0.1);
  border: 1px solid rgba(239, 68, 68, 0.3);
  color: #dc2626;
}
.risk-budget-box {
  margin-top: 8px;
  padding: 8px 10px;
  border-radius: 6px;
  border: 1px solid var(--border);
  background: var(--bg-secondary);
  font-size: 12px;
  color: var(--text-secondary);
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.risk-budget-box.warn {
  border-color: rgba(250, 166, 26, 0.45);
  background: rgba(250, 166, 26, 0.08);
}
.risk-budget-line {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
}
.risk-budget-warn {
  color: #b45309;
  font-weight: 500;
}
.risk-panel-footer {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}
.risk-retention-ctl {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.risk-retention-custom-box {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.risk-retention-unit {
  font-size: 12px;
  color: var(--text-secondary);
}
.w-90 { width: 90px; text-align: right; }
.w-110 { width: 110px; text-align: right; }
.w-140 { width: 140px; text-align: right; }
.w-240 { width: 240px; max-width: 100%; box-sizing: border-box; }
</style>
