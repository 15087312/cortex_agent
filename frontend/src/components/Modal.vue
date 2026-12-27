<script setup>
import { ref, onMounted, onUnmounted } from 'vue'

defineProps({
  title: { type: String, default: '' },
})

const emit = defineEmits(['close'])
const modalRef = ref(null)
let prevFocus = null

function onKeydown(e) {
  if (e.key === 'Escape') {
    e.stopPropagation()
    emit('close')
  }
}

onMounted(() => {
  prevFocus = typeof document !== 'undefined' ? document.activeElement : null
  window.addEventListener('keydown', onKeydown)
  if (modalRef.value && typeof modalRef.value.focus === 'function') {
    const first = modalRef.value.querySelector('input, textarea, select, button')
    if (first && typeof first.focus === 'function') first.focus()
  }
})
onUnmounted(() => {
  window.removeEventListener('keydown', onKeydown)
  if (prevFocus && typeof prevFocus.focus === 'function' && prevFocus.isConnected) {
    try { prevFocus.focus() } catch {}
  }
})
</script>

<template>
  <div class="modal-overlay" @click.self="emit('close')">
    <div ref="modalRef" class="modal" role="dialog" aria-modal="true" tabindex="-1">
      <h3 v-if="title">{{ title }}</h3>
      <slot />
      <div class="modal-actions">
        <slot name="actions" />
      </div>
    </div>
  </div>
</template>
