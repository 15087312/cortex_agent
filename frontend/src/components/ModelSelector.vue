<script setup>
import { computed } from 'vue'
import { useChatStore } from '@/stores/chat.js'

// 展示当前会话正在执行操作的活跃模型（基于实时 runners 状态），非选择器
defineProps({ sessionId: { type: String, default: '' } })
const chat = useChatStore()

const OPERATING_STATUSES = new Set(['thinking', 'tool_loop'])

const models = computed(() => {
  if (!chat.processing || !chat.runners.length) return []
  const operating = chat.runners.filter((r) => OPERATING_STATUSES.has(r.status))
  // 优先仅展示正在思考/调用工具的模型；委派交接瞬间若尚无子模型上报，回退展示 waiting_delegation
  const active = operating.length
    ? operating
    : chat.runners.filter((r) => r.status === 'waiting_delegation')
  return active.map((r) => ({
    id: r.model_id || `${r.tier || 'large'}:${r.name || r.role || ''}`,
    label: r.name || r.role || r.model_id || r.tier || '',
    tier: r.tier || 'large',
  }))
})
</script>

<template>
  <div class="chat-model-tags" v-if="models.length">
    <span v-for="m in models" :key="m.id" class="chat-model-tag" :class="'tag-' + m.tier">{{ m.label }}</span>
  </div>
</template>

<style scoped>
.chat-model-tags { display: inline-flex; align-items: center; min-width: 0; gap: 4px; overflow: hidden; }
.chat-model-tag {
  max-width: 160px; overflow: hidden; text-overflow: ellipsis;
  font-size: 11px; padding: 2px 8px; border-radius: 10px;
  background: rgba(139,148,158,0.12); color: var(--text-muted); white-space: nowrap;
}
.tag-large { background: rgba(139,92,246,0.15); color: #a78bfa; }
.tag-supervisor { background: rgba(59,130,246,0.15); color: #60a5fa; }
.tag-expert { background: rgba(245,158,11,0.15); color: #fbbf24; }
</style>
