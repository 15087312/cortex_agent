<script setup>
import { ref, watch, nextTick } from 'vue'
import { dialogState, resolveDialog } from '@/composables/useDialog.js'

const state = dialogState()
const input = ref('')
const inputRef = ref(null)
const cancelBtnRef = ref(null)
let prevFocus = null

function isComposing(e) {
  return !!(e?.isComposing || e?.keyCode === 229)
}

watch(() => state.visible, async (v) => {
  if (v) {
    prevFocus = typeof document !== 'undefined' ? document.activeElement : null
    input.value = state.defaultValue || ''
    await nextTick()
    if (state.type === 'prompt' && inputRef.value) {
      inputRef.value.focus()
      inputRef.value.select()
    } else if (state.type === 'confirm' && cancelBtnRef.value) {
      cancelBtnRef.value.focus()
    }
  } else if (prevFocus && typeof prevFocus.focus === 'function' && prevFocus.isConnected) {
    const target = prevFocus
    prevFocus = null
    await nextTick()
    try { target.focus() } catch {}
  }
})

function onEnter(e) {
  if (isComposing(e)) return
  e.preventDefault()
  ok()
}

function ok() {
  resolveDialog(state.type === 'prompt' ? input.value : true)
}

function cancel() {
  resolveDialog(state.type === 'prompt' ? null : false)
}
</script>

<template>
  <div v-if="state.visible" class="modal-overlay" @click.self="cancel">
    <div
      class="modal"
      role="dialog"
      aria-modal="true"
      :style="{ minWidth: state.multiline ? 'min(560px, calc(100vw - 32px))' : (state.type === 'prompt' ? 'min(360px, calc(100vw - 32px))' : 'min(320px, calc(100vw - 32px))'), maxWidth: 'calc(100vw - 32px)' }"
    >
      <h3>{{ state.title || (state.type === 'prompt' ? state.message : '') }}</h3>
      <p
        v-if="state.type === 'confirm' || (state.type === 'prompt' && state.title && state.message)"
        style="color:var(--text-secondary);font-size:14px;line-height:1.6;white-space:pre-wrap"
      >{{ state.message }}</p>
      <textarea
        v-if="state.type === 'prompt' && state.multiline"
        ref="inputRef"
        v-model="input"
        class="input edit-textarea"
        spellcheck="false"
        @keydown.esc="cancel"
        @keydown.ctrl.enter="ok"
        @keydown.meta.enter="ok"
      ></textarea>
      <input
        v-else-if="state.type === 'prompt'"
        ref="inputRef"
        v-model="input"
        class="input"
        style="width:100%;margin:12px 0"
        @keydown.enter="onEnter"
        @keydown.esc="cancel"
      />
      <div v-if="state.type === 'prompt' && state.multiline" class="edit-hint">{{ $t('chat.editMsgHint') }}</div>
      <div class="modal-actions">
        <button ref="cancelBtnRef" class="btn" @click="cancel">{{ $t('common.cancel') }}</button>
        <button class="btn" :class="state.type === 'confirm' ? 'btn-danger' : 'btn-primary'" @click="ok">{{ $t('common.confirm') }}</button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.edit-textarea {
  display: block;
  width: 100%;
  min-height: 260px;
  max-height: 60vh;
  margin: 12px 0 4px;
  padding: 10px 12px;
  font-size: 14px;
  line-height: 1.7;
  resize: vertical;
  box-sizing: border-box;
  font-family: inherit;
}
.edit-hint {
  color: var(--text-secondary);
  font-size: 12px;
  margin-bottom: 10px;
}
</style>
