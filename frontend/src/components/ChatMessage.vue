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

function _safeMediaUrl(raw, allowedPrefix) {
  const s = String(raw || '').trim()
  if (!s) return ''
  if (s.startsWith(allowedPrefix)) return s
  if (/^https?:\/\//i.test(s)) return s
  return ''
}

const safeStickerUrl = computed(() => _safeMediaUrl(props.message.sticker?.image_url, '/stickers/'))
const safeAudioUrl = computed(() => _safeMediaUrl(props.message.audioUrl, '/audio/'))
const stickerImgFailed = ref(false)
watch(safeStickerUrl, () => { stickerImgFailed.value = false })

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

/** AI 消息：Markdown 结构化解析为 text / code 片段（预净化 HTML，避免模板重渲染重复 sanitize） */
const segments = computed(() => {
  if (isUser.value || (kind.value && kind.value !== 'expert')) return []
  const raw = typing.value ? shown.value : props.message.content
  return parseMarkdownSegments(raw).map((seg) =>
    seg.type === 'text' ? { ...seg, safeHtml: sanitizeHtml(seg.html) } : seg,
  )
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
watch(lightboxSrc, (val) => {
  if (val) {
    window.addEventListener('keydown', onLightboxKeydown)
  } else {
    window.removeEventListener('keydown', onLightboxKeydown)
  }
})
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
        <div class="approval-title"><Icon name="alert" :size="14" /> {{ $t('chatMessage.waitingApproval') }}：<b>{{ message.target }}</b></div>
        <div class="approval-detail">{{ message.detail }}</div>
        <div class="approval-actions">
          <button class="btn btn-sm btn-danger" @click="emit('approve', message.requestId, false, 'once')">{{ $t('chatMessage.reject') }}</button>
          <button class="btn btn-sm btn-primary" @click="emit('approve', message.requestId, true, 'once')">{{ $t('chatMessage.approve') }}</button>
          <button
            v-if="message.target"
            class="btn btn-sm"
            data-test="approve-session-tool"
            @click="emit('approve', message.requestId, true, 'session_tool')"
          >{{ $t('chatMessage.approveSessionTool') }}</button>
          <button
            v-if="message.canGrantWorkspaceWrite"
            class="btn btn-sm"
            data-test="approve-session-ws-write"
            @click="emit('approve', message.requestId, true, 'session_workspace_write')"
          >{{ $t('chatMessage.approveSessionWsWrite') }}</button>
        </div>
      </template>
      <div v-else class="approval-resolved">{{ message.stale ? $t('chatMessage.requestExpired') : (message.approved ? $t('chatMessage.approvedResult') : $t('chatMessage.rejectedResult')) }}</div>
    </div>

    <!-- 模型提问面板 -->
    <div v-else-if="kind === 'intent'" class="intent-box">
      <template v-if="!message.answered">
        <div class="intent-title">{{ $t('chatMessage.needsConfirmation') }}：<b>{{ message.question }}</b></div>
        <div v-if="message.options && message.options.length" class="intent-options">
          <button
            v-for="opt in message.options"
            :key="opt"
            class="btn btn-sm"
            @click="emit('answer-intent', message.requestId, String(opt))"
          >{{ opt }}</button>
        </div>
        <div v-else class="intent-input-row">
          <input
            v-model="intentInput"
            class="input"
            :placeholder="$t('chatMessage.answerPlaceholder')"
            @keydown.enter="onIntentEnter"
          />
          <button class="btn btn-sm btn-primary" @click="submitIntent">{{ $t('common.submit') }}</button>
        </div>
      </template>
      <div v-else class="intent-resolved">{{ message.stale ? $t('chatMessage.requestExpired') : ($t('chatMessage.answeredLabel') + '：' + (message.answer || '')) }}</div>
    </div>

    <!-- 表情包消息 -->
    <template v-else-if="kind === 'sticker'">
      <div class="message-avatar avatar-large"></div>
      <div class="message-body">
        <div class="message-name">{{ message.identity_name || $t('chatMessage.commander') }}</div>
        <div class="message-bubble sticker-bubble" data-test="sticker-bubble">
          <img
            v-if="safeStickerUrl && !stickerImgFailed"
            :src="safeStickerUrl"
            :alt="message.sticker?.label || 'sticker'"
            class="sticker-img"
            @error="stickerImgFailed = true"
          />
          <span v-else class="sticker-emoji">{{ message.sticker?.emoji || '😄' }}</span>
          <span v-if="message.sticker?.caption || message.sticker?.label" class="sticker-caption">
            {{ message.sticker?.caption || message.sticker?.label }}
          </span>
        </div>
        <div v-if="message.id" class="message-actions">
          <button class="msg-action danger" @click="emit('delete', index)" :title="$t('common.delete')"><Icon name="trash" :size="13" /></button>
        </div>
      </div>
    </template>

    <!-- 语音消息 -->
    <template v-else-if="kind === 'voice'">
      <div class="message-avatar avatar-large"></div>
      <div class="message-body">
        <div class="message-name">{{ message.identity_name || $t('chatMessage.commander') }}</div>
        <div class="message-bubble voice-bubble" data-test="voice-bubble">
          <div class="voice-meta-row"><Icon name="mic" :size="12" /><span>{{ $t('pet.voiceLabel') }}</span></div>
          <audio v-if="safeAudioUrl" controls preload="none" :src="safeAudioUrl" class="voice-audio"></audio>
          <div v-if="message.voiceText || message.content" class="voice-text">
            {{ message.voiceText || message.content }}
          </div>
        </div>
        <div class="message-actions">
          <button v-if="message.voiceText || message.content" class="msg-action" @click="emit('copy', index)" :title="$t('common.copy')"><Icon name="copy" :size="13" /></button>
          <button v-if="message.id" class="msg-action danger" @click="emit('delete', index)" :title="$t('common.delete')"><Icon name="trash" :size="13" /></button>
        </div>
      </div>
    </template>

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
        <div class="message-name delegation-header">
          <span>{{ message.name || $t('chatMessage.commander') }}</span>
          <span class="delegation-tag">{{ message.tag || '委托' }}</span>
          <template v-if="message.target">
            <span class="delegation-arrow">→</span>
            <span class="delegation-target">{{ message.target }}</span>
          </template>
        </div>
        <div class="message-bubble delegation-bubble">{{ message.content }}</div>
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
              <div v-if="seg.type === 'text'" v-html="seg.safeHtml"></div>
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
                class="user-attachment-img is-zoomable"
                @click="openLightbox(src)"
              />
              <span v-for="(fname, fi) in (message.files || [])" :key="'file-' + fi" class="chat-attachment-file user-attachment-file-chip">
                <Icon name="file" :size="12" /> {{ fname }}
              </span>
            </div>
            <div v-if="message.content" v-html="userHtml"></div>
          </div>

          <!-- AI 消息（流式 / 打字机 / 完成统一实时渲染 Markdown 片段 + 代码块） -->
          <template v-else>
            <template v-for="(seg, i) in segments" :key="i">
              <div v-if="seg.type === 'text'" v-html="seg.safeHtml"></div>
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
    class="modal-overlay lightbox-overlay"
    data-testid="image-lightbox"
    @click.self="closeLightbox"
  >
    <img :src="lightboxSrc" class="lightbox-img" />
    <button type="button" class="btn btn-sm lightbox-close-btn" @click="closeLightbox">
      <Icon name="x" :size="16" />
    </button>
  </div>
</template>

