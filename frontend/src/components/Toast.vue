<script setup>
import { useToastStore } from '@/stores/toast.js'
import Icon from '@/components/Icon.vue'

const toast = useToastStore()
function iconOf(type) {
  if (type === 'success') return 'check'
  if (type === 'error' || type === 'warning') return 'alert'
  return 'info'
}
</script>

<template>
  <TransitionGroup name="toast" tag="div" class="toast-container">
    <div
      v-for="t in toast.toasts"
      :key="t.id"
      class="alert toast-item"
      :class="'alert-' + t.type"
      :role="t.type === 'error' ? 'alert' : 'status'"
      :aria-live="t.type === 'error' ? 'assertive' : 'polite'"
      @click="toast.dismiss(t.id)"
      @mouseenter="toast.pause(t.id)"
      @mouseleave="toast.resume(t.id)"
    >
      <Icon :name="iconOf(t.type)" :size="14" class="toast-ic" />
      <span class="toast-msg">{{ t.msg }}</span>
    </div>
  </TransitionGroup>
</template>

<style scoped>
.toast-container {
  position: fixed; top: 16px; right: 16px; z-index: var(--z-toast);
  display: flex; flex-direction: column; gap: 8px; pointer-events: none;
  max-width: min(380px, calc(100vw - 32px));
}
.toast-item {
  margin: 0; pointer-events: auto;
  border-radius: var(--radius-md);
  backdrop-filter: blur(18px) saturate(1.4);
  -webkit-backdrop-filter: blur(18px) saturate(1.4);
  box-shadow: var(--shadow-md);
  cursor: pointer;
  padding: 10px 14px;
  align-items: flex-start;
  font-size: var(--text-base);
  line-height: 1.45;
  transition: transform var(--duration) var(--ease-spring), opacity var(--duration) var(--ease-out);
}
.toast-ic { flex-shrink: 0; margin-top: 2px; }
.toast-msg { flex: 1; min-width: 0; word-break: break-word; }
.toast-enter-from { opacity: 0; transform: translateY(-8px) scale(0.96); }
.toast-leave-to { opacity: 0; transform: translateX(18px) scale(0.96); }
.toast-move { transition: transform var(--duration) var(--ease-spring); }
</style>
