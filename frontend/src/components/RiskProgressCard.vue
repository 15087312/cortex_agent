<script setup>
import { ref, computed } from 'vue'
import { useI18n } from 'vue-i18n'
import Icon from '@/components/Icon.vue'

const props = defineProps({
  run: { type: Object, required: true },
  privateIsolationReady: { type: Boolean, default: false },
})

const emit = defineEmits(['stop', 'open-board', 'open-private'])
const { t } = useI18n()

const isActive = computed(() => {
  const s = String(props.run?.state || '').toLowerCase()
  return s === 'starting' || s === 'discussing' || s === 'reviewing' || s === 'finalizing' || s === 'running'
})

const isAbnormalEnd = computed(() => {
  const s = String(props.run?.state || '').toLowerCase()
  return s === 'interrupted' || s === 'partial' || s === 'failed' || s === 'cancelled'
})

const stopReasonLabel = computed(() => {
  const code = String(props.run?.stopReason || '').trim()
  if (!code) return ''
  const key = 'riskCard.stopReason.' + code
  const val = t(key)
  return val === key ? code : val
})

const expanded = ref(!props.run?.fromHistory || isActive.value)

const stateLabel = computed(() => {
  const s = String(props.run?.state || 'running').toLowerCase()
  const key = 'riskCard.state.' + s
  const val = t(key)
  return val === key ? s : val
})

const roundText = computed(() => {
  const cur = Number(props.run?.currentRound ?? props.run?.completedRounds ?? 0)
  const target = Number(props.run?.targetRounds ?? 0)
  return target > 0 ? `${cur}/${target}` : String(cur)
})

const members = computed(() => Array.isArray(props.run?.members) ? props.run.members : [])
const recallCount = computed(() => Number(props.run?.recallCount ?? 0))
const completedTasks = computed(() => Number(props.run?.completedTasks ?? 0))
const pendingTasks = computed(() => Number(props.run?.pendingTasks ?? 0))
const callsUsed = computed(() => Number(props.run?.callsUsed ?? 0))
const maxCalls = computed(() => Number(props.run?.maxModelCalls ?? 0))
const tokensUsed = computed(() => Number(props.run?.tokensUsed ?? 0))
const maxTokens = computed(() => Number(props.run?.maxTotalTokens ?? 0))

const progressPct = computed(() => {
  const target = Number(props.run?.targetRounds ?? 0)
  const done = Number(props.run?.completedRounds ?? 0)
  if (!target) return isActive.value ? 15 : 100
  return Math.max(0, Math.min(100, Math.round((done / target) * 100)))
})

function memberStatusLabel(status) {
  const s = String(status || 'idle').toLowerCase()
  const key = 'riskCard.memberStatus.' + s
  const val = t(key)
  return val === key ? s : val
}

function formatNum(n) {
  const v = Number(n) || 0
  if (v >= 10000) return (v / 1000).toFixed(1) + 'k'
  return String(v)
}

function handleStop() {
  if (!isActive.value) return
  emit('stop', props.run.runId)
}

function handleOpenPrivate() {
  if (!props.privateIsolationReady) return
  emit('open-private', props.run.runId)
}
</script>

<template>
  <div class="risk-card" :class="['state-' + (run.state || 'running')]" data-test="risk-progress-card">
    <div class="risk-card-head" data-test="risk-card-toggle" @click="expanded = !expanded">
      <div class="risk-head-left">
        <span class="risk-dot" :class="{ live: isActive }"></span>
        <span class="risk-title">{{ $t('riskCard.title') }}</span>
        <span class="risk-state-badge" data-test="risk-card-state">{{ stateLabel }}</span>
        <span class="risk-meta-chip" data-test="risk-card-rounds">
          {{ $t('riskCard.roundsLabel', { text: roundText }) }}
        </span>
        <span v-if="callsUsed || maxCalls" class="risk-meta-chip" data-test="risk-card-calls-chip">
          {{ maxCalls ? `${callsUsed}/${maxCalls}` : callsUsed }} {{ $t('riskCard.callsUnit') }}
        </span>
      </div>
      <div class="risk-head-right" @click.stop>
        <button
          v-if="isActive"
          type="button"
          class="risk-btn risk-btn-stop"
          data-test="risk-card-stop"
          @click="handleStop"
        >
          <Icon name="square" :size="11" /> {{ $t('riskCard.stop') }}
        </button>
        <button
          type="button"
          class="risk-btn-chevron"
          :aria-expanded="expanded"
          :title="expanded ? $t('riskCard.collapse') : $t('riskCard.expand')"
          @click="expanded = !expanded"
        >
          {{ expanded ? '▲' : '▼' }}
        </button>
      </div>
    </div>

    <div class="risk-progress-bar">
      <div class="risk-progress-fill" :class="{ live: isActive }" :style="{ width: progressPct + '%' }"></div>
    </div>

    <div v-if="expanded" class="risk-card-body" data-test="risk-card-body">
      <div v-if="!isActive && (isAbnormalEnd || stopReasonLabel)" class="risk-recovery" :class="'rec-' + (run.state || 'failed')" data-test="risk-card-recovery">
        <span v-if="stopReasonLabel" class="risk-recovery-reason">
          {{ $t('riskCard.stopReasonLabel') }}：{{ stopReasonLabel }}
        </span>
        <span v-if="isAbnormalEnd" class="risk-recovery-note">
          {{ $t('riskCard.recoveryNotice') }}
        </span>
      </div>

      <div v-if="run.currentQuestion" class="risk-question">
        <span class="risk-label">{{ $t('riskCard.currentTopic') }}</span>
        <span class="risk-question-text">{{ run.currentQuestion }}</span>
      </div>

      <div class="risk-stats-grid">
        <div class="risk-stat" data-test="risk-stat-recall">
          <div class="risk-stat-k">{{ $t('riskCard.recallCount') }}</div>
          <div class="risk-stat-v">{{ recallCount }}</div>
        </div>
        <div class="risk-stat" data-test="risk-stat-tasks">
          <div class="risk-stat-k">{{ $t('riskCard.tasks') }}</div>
          <div class="risk-stat-v">{{ completedTasks }} / {{ completedTasks + pendingTasks }}</div>
        </div>
        <div class="risk-stat" data-test="risk-stat-calls">
          <div class="risk-stat-k">{{ $t('riskCard.modelCalls') }}</div>
          <div class="risk-stat-v">{{ maxCalls ? `${callsUsed} / ${maxCalls}` : callsUsed }}</div>
        </div>
        <div class="risk-stat" data-test="risk-stat-tokens">
          <div class="risk-stat-k">{{ $t('riskCard.tokens') }}</div>
          <div class="risk-stat-v">{{ maxTokens ? `${formatNum(tokensUsed)} / ${formatNum(maxTokens)}` : formatNum(tokensUsed) }}</div>
        </div>
      </div>

      <div v-if="members.length" class="risk-members" data-test="risk-card-members">
        <div class="risk-label">{{ $t('riskCard.members') }}</div>
        <div class="risk-member-list">
          <div
            v-for="m in members"
            :key="m.id || m.name"
            class="risk-member-chip"
            :class="'m-' + (m.status || 'idle')"
          >
            <span class="risk-member-dot"></span>
            <span class="risk-member-name">{{ m.name }}</span>
            <span class="risk-member-status">{{ memberStatusLabel(m.status) }}</span>
          </div>
        </div>
      </div>

      <div class="risk-card-actions">
        <button
          type="button"
          class="risk-btn"
          data-test="risk-open-board"
          @click="emit('open-board', run.runId)"
        >
          {{ $t('riskCard.openBoard') }}
        </button>
        <button
          type="button"
          class="risk-btn"
          data-test="risk-open-private"
          :disabled="!privateIsolationReady"
          :title="privateIsolationReady ? $t('riskCard.openPrivate') : $t('riskCard.privateDisabledTip')"
          @click="handleOpenPrivate"
        >
          {{ $t('riskCard.openPrivate') }}
        </button>
        <span v-if="!privateIsolationReady" class="risk-private-tip" data-test="risk-private-tip">
          {{ $t('riskCard.privateDisabledShort') }}
        </span>
      </div>
    </div>
  </div>
</template>

<style scoped>
.risk-card {
  margin: 8px 0 12px;
  border: 1px solid var(--border);
  border-radius: 10px;
  background: var(--bg-inset);
  overflow: hidden;
  font-size: 12.5px;
}
.risk-card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 8px 12px;
  cursor: pointer;
  user-select: none;
  flex-wrap: wrap;
}
.risk-head-left, .risk-head-right {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.risk-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: #6b7280;
  flex-shrink: 0;
}
.risk-dot.live {
  background: #3b82f6;
  box-shadow: 0 0 0 3px rgba(59, 130, 246, 0.18);
}
.state-completed .risk-dot { background: #10b981; }
.state-failed .risk-dot, .state-partial .risk-dot, .state-interrupted .risk-dot { background: #ef4444; }
.state-cancelled .risk-dot { background: #f59e0b; }
.risk-title {
  font-weight: 600;
  color: var(--text-primary);
}
.risk-state-badge {
  font-size: 11px;
  padding: 1px 7px;
  border-radius: 999px;
  border: 1px solid var(--border);
  background: var(--bg-secondary);
  color: var(--text-secondary);
}
.risk-meta-chip {
  font-size: 11.5px;
  color: var(--text-secondary);
  font-family: var(--font-mono);
}
.risk-progress-bar {
  height: 2px;
  background: var(--border-light, var(--border));
  width: 100%;
}
.risk-progress-fill {
  height: 100%;
  background: #10b981;
  transition: width 0.25s ease;
}
.risk-progress-fill.live {
  background: #3b82f6;
}
.risk-card-body {
  padding: 10px 12px 12px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.risk-question {
  display: flex;
  gap: 6px;
  align-items: baseline;
  color: var(--text-secondary);
  line-height: 1.5;
}
.risk-question-text {
  color: var(--text-primary);
  word-break: break-word;
}
.risk-label {
  font-size: 11px;
  color: var(--text-muted);
  white-space: nowrap;
  flex-shrink: 0;
}
.risk-stats-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 8px;
}
@media (max-width: 640px) {
  .risk-stats-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
.risk-stat {
  padding: 6px 8px;
  border-radius: 6px;
  border: 1px solid var(--border-light, var(--border));
  background: var(--bg-secondary);
}
.risk-stat-k {
  font-size: 11px;
  color: var(--text-muted);
}
.risk-stat-v {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
  font-family: var(--font-mono);
  margin-top: 2px;
}
.risk-members {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.risk-member-list {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.risk-member-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 2px 8px;
  border-radius: 999px;
  border: 1px solid var(--border);
  background: var(--bg-secondary);
  font-size: 11.5px;
}
.risk-member-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #9ca3af;
}
.risk-member-chip.m-working .risk-member-dot,
.risk-member-chip.m-reporting .risk-member-dot { background: #3b82f6; }
.risk-member-chip.m-done .risk-member-dot { background: #10b981; }
.risk-member-chip.m-missing .risk-member-dot { background: #ef4444; }
.risk-member-name { color: var(--text-primary); font-weight: 500; }
.risk-member-status { color: var(--text-muted); font-size: 11px; }
.risk-card-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.risk-btn {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 4px 10px;
  border-radius: 6px;
  border: 1px solid var(--border);
  background: var(--bg-secondary);
  color: var(--text-primary);
  font-size: 11.5px;
  cursor: pointer;
}
.risk-btn:hover:not(:disabled) {
  border-color: var(--link, #3b82f6);
}
.risk-btn:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}
.risk-btn-stop {
  border-color: rgba(239, 68, 68, 0.45);
  color: #dc2626;
}
.risk-btn-chevron {
  background: none;
  border: none;
  color: var(--text-muted);
  cursor: pointer;
  padding: 2px 4px;
  font-size: 11px;
}
.risk-recovery {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 6px 9px;
  border-radius: 6px;
  border: 1px solid rgba(245, 158, 11, 0.35);
  background: rgba(245, 158, 11, 0.1);
  font-size: 11.5px;
  line-height: 1.45;
}
.risk-recovery.rec-failed, .risk-recovery.rec-interrupted {
  border-color: rgba(239, 68, 68, 0.35);
  background: rgba(239, 68, 68, 0.08);
}
.risk-recovery-reason { font-weight: 600; color: var(--text-primary); }
.risk-recovery-note { color: var(--text-secondary); }
.risk-private-tip {
  font-size: 11px;
  color: var(--text-muted);
}
</style>
