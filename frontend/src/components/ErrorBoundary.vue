<script setup>
import { ref, watch, onErrorCaptured } from 'vue'
import { useRoute } from 'vue-router'

const error = ref(null)

let route = null
try {
  route = useRoute()
} catch {}

if (route) {
  watch(() => route.fullPath, () => {
    error.value = null
  })
}

onErrorCaptured((err) => {
  error.value = err?.message || String(err)
  return false
})
</script>

<template>
  <div v-if="error" class="error-boundary">
    <div class="alert alert-error">
      <span>{{ $t('errorBoundary.loadFailed') }}: {{ error }}</span>
      <button class="btn btn-sm" @click="error = null">{{ $t('common.retry') }}</button>
    </div>
  </div>
  <slot v-else />
</template>
