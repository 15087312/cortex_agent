<script setup>
import { computed, ref, watch, onMounted, onBeforeUnmount } from 'vue'
import { parseMarkdownSegments } from '@/utils/markdown.js'
import { sanitizeHtml } from '@/utils/sanitize.js'
import CodeBlock from '@/components/CodeBlock.vue'
import Icon from '@/components/Icon.vue'
import DeepThinking from '@/components/DeepThinking.vue'
import { useI18n } from 'vue-i18n'

const props = defineProps({
  message: { type: Object, required: true },
  index: { type: Number, required: true },
  isStreaming: { type: Boolean, default: false },
})

const emit = defineEmits(['copy', 'delete', 'edit', 'approve', 'answer-intent', 'retry'])
const { t } = useI18n()

const isUser = computed(() => props.message.role === 'user')
const kind = computed(() => props.message.kind || '')

const messageClass = computed(() => {
  if (kind.value === 'approval') return 'approval-banner'
  if (kind.value === 'intent') return 'intent-banner'
  if (kind.value === 'mental') return 'ai mental-step'
  return isUser.value ? 'user' : 'ai'
})

/** 用户消息：纯文本转义 + 换行 */
const userHtml = computed(() => {
  return escapeHtml(props.message.content).replace(/\n/g, '<br>')
})

function escapeHtml(s) {
  const d = document.createElement('div')
  d.textContent = s
  return d.innerHTML
}

// ── 打字机效果（仅 typing:true 的 AI 消息，实时解析 Markdown 逐字揭示） ──
const typing = ref(false)
const shown = ref('')
let typeTimer = null

/** AI 消息：Markdown 结构化解析为 text / code 片段（打字机与流式期间同样实时渲染） */
const segments = computed(() => {
  if (isUser.value || (kind.value && kind.value !== 'expert')) return []
  const raw = typing.value ? shown.value : props.message.content
  return parseMarkdownSegments(raw)
})

watch(
  () => props.message?.content,
  (val) => {
    if (props.message?.typing === true && !props.message?.typingDone && val) startTyping()
  },
  { immediate: true },
)

function startTyping() {
  if (typeTimer) clearTimeout(typeTimer)
  const full = props.message.content || ''
  if (!full) return
  typing.value = true
  shown.value = ''
  const stepSize = Math.max(3, Math.ceil(full.length / 240))
  let i = 0
  const step = () => {
    i = Math.min(i + stepSize, full.length)
    shown.value = full.slice(0, i)
    if (i < full.length) {
      typeTimer = setTimeout(step, 18)
    } else {
      typeTimer = null
      typing.value = false
      props.message.typingDone = true
    }
  }
  step()
}

// ── 图片附件大图预览 Lightbox ──
const lightboxSrc = ref('')
function openLightbox(src) {
  if (!src) return
  lightboxSrc.value = src
}
function closeLightbox() {
  lightboxSrc.value = ''
}
function onLightboxKeydown(e) {
  if (e.key === 'Escape' && lightboxSrc.value) {
    e.stopPropagation()
    closeLightbox()
  }
}
onMounted(() => window.addEventListener('keydown', onLightboxKeydown))
onBeforeUnmount(() => {
  window.removeEventListener('keydown', onLightboxKeydown)
  if (typeTimer) clearTimeout(typeTimer)
})

// ── 提问面板：无预设选项时用输入框 ──
const intentInput = ref('')

function submitIntent() {
  const val = intentInput.value.trim()
  if (!val) return
  emit('answer-intent', props.message.requestId, val)
}

function onIntentEnter(e) {
  if (e.isComposing || e.keyCode === 229) return
  e.preventDefault()
  submitIntent()
}
</script>

<template>
  <div v-if="kind !== 'process' && kind !== 'thinking'" class="message" :class="messageClass">
    <!-- 安全审批横幅 -->
    <div v-if="kind === 'approval'" class="approval-box">
      <template v-if="!message.resolved">
        <div style="font-size:13px;font-weight:600;color:var(--danger)"><Icon name="alert" :size="14" /> {{ $t('chatMessage.waitingApproval') }}：<b>{{ message.target }}</b></div>
        <div style="font-size:11px;color:var(--text-muted);margin-top:4px;white-space:pre-wrap;word-break:break-all">{{ message.detail }}</div>
        <div style="margin-top:10px;display:flex;gap:8px">
          <button class="btn btn-sm btn-danger" @click="emit('approve', message.requestId, false)">{{ $t('chatMessage.reject') }}</button>
          <button class="btn btn-sm btn-primary" @click="emit('approve', message.requestId, true)">{{ $t('chatMessage.approve') }}</button>
        </div>
      </template>
      <div v-else style="opacity:.7">{{ message.stale ? $t('chatMessage.requestExpired') : (message.approved ? $t('chatMessage.approvedResult') : $t('chatMessage.rejectedResult')) }}</div>
    </div>

    <!-- 模型提问面板 -->
    <div v-else-if="kind === 'intent'" class="intent-box">
      <template v-if="!message.answered">
        <div style="font-size:13px;font-weight:600;color:var(--accent)">{{ $t('chatMessage.needsConfirmation') }}：<b>{{ message.question }}</b></div>
        <div v-if="message.options && message.options.length" style="margin-top:8px;display:flex;gap:8px;flex-wrap:wrap">
          <button
            v-for="opt in message.options"
            :key="opt"
            class="btn btn-sm"
            @click="emit('answer-intent', message.requestId, String(opt))"
          >{{ opt }}</button>
        </div>
        <div v-else style="margin-top:8px;display:flex;gap:8px">
          <input
            v-model="intentInput"
            class="input"
            style="flex:1;min-width:160px"
            :placeholder="$t('chatMessage.answerPlaceholder')"
            @keydown.enter="onIntentEnter"
          />
          <button class="btn btn-sm btn-primary" @click="submitIntent">{{ $t('common.submit') }}</button>
        </div>
      </template>
      <div v-else style="opacity:.7">{{ message.stale ? $t('chatMessage.requestExpired') : ($t('chatMessage.answeredLabel') + '：' + (message.answer || '')) }}</div>
    </div>

    <!-- 心理活动 -->
    <template v-else-if="kind === 'mental'">
      <div class="message-avatar" :class="message.avatarCls"></div>
      <div class="message-body">
        <div class="message-name"><span class="mental-badge">{{ $t('chatMessage.mental') }}</span></div>
        <div class="message-bubble mental-bubble">{{ message.content }}</div>
      </div>
    </template>

    <!-- 任务分配 / 委托过程卡片（谁 → 委派给谁 + 任务内容） -->
    <template v-else-if="kind === 'delegation'">
      <div class="message-avatar" :class="message.avatarCls"></div>
      <div class="message-body">
        <div class="message-name" style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
          <span>{{ message.name || $t('chatMessage.commander') }}</span>
          <span style="font-size:11px;padding:1px 6px;border-radius:999px;background:var(--accent-soft, rgba(99,102,241,.14));color:var(--accent);font-weight:600">{{ message.tag || '委托' }}</span>
          <template v-if="message.target">
            <span style="color:var(--text-muted);font-size:12px">→</span>
            <span style="font-size:12px;font-weight:600;color:var(--text)">{{ message.target }}</span>
          </template>
        </div>
        <div
          class="message-bubble delegation-bubble"
          style="border-left:3px solid var(--accent);background:var(--bg-secondary, rgba(148,163,184,.08));font-size:13px;white-space:pre-wrap;word-break:break-word"
        >{{ message.content }}</div>
      </div>
    </template>

    <!-- 主管/专家实际输出：仅 Markdown 内容（推理/工具轨迹统一在过程流） -->
    <template v-else-if="kind === 'expert'">
      <div class="message-avatar" :class="message.avatarCls"></div>
      <div class="message-body">
        <div class="message-name">{{ message.name || $t('chatMessage.expert') }}</div>
        <!-- Markdown 内容（与总指挥一致：文本 v-html + 代码块） -->
        <div class="message-bubble expert-bubble">
          <template v-if="segments.length">
            <template v-for="(seg, si) in segments" :key="si">
              <div v-if="seg.type === 'text'" v-html="sanitizeHtml(seg.html)"></div>
              <CodeBlock
                v-else-if="seg.type === 'code'"
                :language="seg.language"
                :code="seg.code"
                :highlighted-html="seg.highlightedHtml"
              />
            </template>
          </template>
          <template v-else>{{ message.content }}</template>
        </div>
      </div>
    </template>

    <!-- 普通消息 -->
    <template v-else>
      <div class="message-avatar" :class="isUser ? 'avatar-user' : 'avatar-large'"></div>
      <div class="message-body">
        <div class="message-name">{{ isUser ? $t('chatMessage.me') : (message.identity_name || $t('chatMessage.commander')) }}</div>
        <!-- 模型深度思考（deepseek reasoning_content）：可折叠，默认展开 -->
        <DeepThinking v-if="!isUser && message.thinking" :text="message.thinking" />
        <div class="message-bubble" :class="{ 'bubble-error': message.error, 'bubble-proactive': !isUser && message.proactive }">
          <!-- 用户消息：纯文本与附件 -->
          <div v-if="isUser">
            <div v-if="(message.images && message.images.length) || (message.files && message.files.length)" class="user-attachments">
              <img
                v-for="(src, i) in (message.images || [])"
                :key="'img-' + i"
                :src="src"
                class="user-attachment-img"
                style="cursor:zoom-in"
                @click="openLightbox(src)"
              />
              <span v-for="(fname, fi) in (message.files || [])" :key="'file-' + fi" class="chat-attachment-file" style="border:1px solid var(--border);border-radius:var(--radius-sm);background:var(--bg-tertiary)">
                <Icon name="file" :size="12" /> {{ fname }}
              </span>
            </div>
            <div v-if="message.content" v-html="userHtml"></div>
          </div>

          <!-- AI 消息（流式 / 打字机 / 完成统一实时渲染 Markdown 片段 + 代码块） -->
          <template v-else>
            <template v-for="(seg, i) in segments" :key="i">
              <div v-if="seg.type === 'text'" v-html="sanitizeHtml(seg.html)"></div>
              <CodeBlock
                v-else-if="seg.type === 'code'"
                :language="seg.language"
                :code="seg.code"
                :highlighted-html="seg.highlightedHtml"
              />
            </template>
            <!-- 打字中或流式中：光标提示“还在写” -->
            <span v-if="typing || isStreaming" class="streaming-cursor">▊</span>
          </template>
        </div>
        <div v-if="!typing && !isStreaming" class="message-actions">
          <button class="msg-action" @click="emit('copy', index)" :title="$t('common.copy')"><Icon name="copy" :size="13" /></button>
          <button v-if="message.id" class="msg-action" @click="emit('edit', index)" :title="$t('common.edit')"><Icon name="pencil" :size="13" /></button>
          <button v-if="message.sendFailed || (!isUser && message.error)" class="msg-action" @click="emit('retry', index)" :title="$t('chatMessage.retrySend')"><Icon name="refresh" :size="13" /></button>
          <button class="msg-action danger" @click="emit('delete', index)" :title="$t('common.delete')"><Icon name="trash" :size="13" /></button>
          <span v-if="message.role === 'user' && message.sendFailed" class="msg-saving" style="color:var(--danger)">{{ $t('chatMessage.sendFailed') }}</span>
          <span v-else-if="message.role === 'user' && !message.id" class="msg-saving" :title="$t('chatMessage.waitingSave')">{{ $t('chatMessage.saving') }}</span>
        </div>
      </div>
    </template>
  </div>
  <div
    v-if="lightboxSrc"
    class="modal-overlay"
    data-testid="image-lightbox"
    style="z-index:calc(var(--z-modal) + 20);cursor:zoom-out"
    @click.self="closeLightbox"
  >
    <img
      :src="lightboxSrc"
      style="max-width:92vw;max-height:92vh;object-fit:contain;border-radius:var(--radius);box-shadow:var(--shadow-xl);cursor:default"
    />
    <button
      type="button"
      class="btn btn-sm"
      style="position:fixed;top:18px;right:18px"
      @click="closeLightbox"
    >
      <Icon name="x" :size="16" />
    </button>
  </div>
</template>

