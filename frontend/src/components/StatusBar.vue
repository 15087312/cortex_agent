<script setup>
import { useHealthStore } from '@/stores/health.js'
import { onMounted, onUnmounted } from 'vue'
import Icon from '@/components/Icon.vue'

const health = useHealthStore()

onMounted(() => health.startPolling())
onUnmounted(() => health.stop())
</script>

<template>
  <div class="status-bar">
    <div class="status-item">
      <span class="status-dot" :class="health.status"></span>
      <span>{{ health.status === 'healthy' ? $t('statusbar.healthy') : health.status === 'degraded' ? $t('statusbar.degraded') : health.status === 'checking' ? $t('statusbar.checking') : $t('statusbar.disconnected') }}</span>
    </div>
    <div v-if="health.moduleCount > 0" class="status-item" :title="$t('statusbar.modulesTitle')"><Icon name="puzzle" :size="12" /><span>{{ health.moduleCount }}</span></div>
    <div class="spacer"></div>
    <div class="status-item"><span>{{ health.backendText }}</span></div>
  </div>
</template>
