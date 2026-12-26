<script setup>
import { ref, computed, nextTick, onMounted, onUnmounted } from 'vue'
import { useRouter } from 'vue-router'
import { endpoints } from '@/api.js'
import { renderMarkdown } from '@/utils/markdown.js'
import { sanitizeHtml } from '@/utils/sanitize.js'
import { useThemeStore } from '@/stores/theme.js'
import { useConfigStore } from '@/stores/config.js'
import { useSensitiveSetupStore } from '@/stores/sensitiveSetup.js'
import { useWakeLock, useGeolocation } from '@/composables/index.js'
import { dialogState, resolveDialog } from '@/composables/useDialog.js'
import { useToastStore } from '@/stores/toast.js'
import { useI18n } from 'vue-i18n'
import Sidebar from '@/components/Sidebar.vue'
import StatusBar from '@/components/StatusBar.vue'
import Toast from '@/components/Toast.vue'
import DialogHost from '@/components/DialogHost.vue'
import SensitiveSetupWizard from '@/components/SensitiveSetupWizard.vue'
import ErrorBoundary from '@/components/ErrorBoundary.vue'
import LoadingState from '@/components/LoadingState.vue'

const theme = useThemeStore()
theme.init()
const configStore = useConfigStore()
const sensitiveSetupStore = useSensitiveSetupStore()

// Wire system composables (self-initializing, react to config changes)
useWakeLock()
useGeolocation()

// ── 全局键盘快捷键 ──
// 优先级：用户配置的 shortcut_keys（设置 → 通用设置 → 启动快捷键）> 内置默认
// 解析 '⌥ + T' / 'Cmd+K' / 'Ctrl+Shift+P' 等格式，真实消费后端配置（非摆设）
const router = useRouter()
const toast = useToastStore()
const { t } = useI18n()

function _isTyping(el) {
  const t = (el && el.tagName) || ''
  return t === 'INPUT' || t === 'TEXTAREA' || (el && el.isContentEditable)
}

function parseShortcut(str) {
  const parts = String(str || '').split('+').map((s) => s.trim()).filter(Boolean)
  const sc = { ctrl: false, meta: false, alt: false, shift: false, key: '' }
  for (const p of parts) {
    const l = p.toLowerCase()
    if (['⌘', 'cmd', 'command', 'meta', 'win', '⊞'].includes(l)) sc.meta = true
    else if (['⌥', 'alt', 'option', 'opt'].includes(l)) sc.alt = true
    else if (['⇧', 'shift'].includes(l)) sc.shift = true
    else if (['⌃', 'ctrl', 'control'].includes(l)) sc.ctrl = true
    else if (l) sc.key = l
  }
  return sc
}

function shortcutMatches(e, sc) {
  if (!sc.key) return false
  if (e.ctrlKey !== sc.ctrl || e.metaKey !== sc.meta || e.altKey !== sc.alt || e.shiftKey !== sc.shift) return false
  if ((e.key || '').toLowerCase() === sc.key) return true
  // macOS Option+Letter produces special characters (e.g. Option+T -> '†'); fall back to physical e.code
  if (sc.key.length === 1 && e.code) {
    if (sc.key >= 'a' && sc.key <= 'z' && e.code === 'Key' + sc.key.toUpperCase()) return true
    if (sc.key >= '0' && sc.key <= '9' && e.code === 'Digit' + sc.key) return true
  }
  return false
}

function _hasOpenModal() {
  if (showLegalConsent.value || sensitiveSetupStore.wizardOpen || dialogState().visible) return true
  if (typeof document !== 'undefined' && document.querySelector?.('.modal-overlay')) return true
  return false
}

// 聚焦对话输入框（真实生效动作，切页后等待渲染再聚焦）
function _focusChat() {
  const fire = () => window.dispatchEvent(new CustomEvent('cortex-focus-input'))
  if (router.currentRoute?.value?.path === '/chat') {
    fire()
    return
  }
  const nav = router.push('/chat')
  if (nav && typeof nav.then === 'function') {
    nav.then(() => nextTick(fire)).catch(() => {})
  } else {
    fire()
  }
}

function onKeydown(e) {
  if (e.key === 'Escape') {
    if (dialogState().visible) {
      resolveDialog(dialogState().type === 'confirm' ? false : null)
      return
    }
    return
  }
  if (_hasOpenModal()) return

  // 1) 用户配置的快捷键（后端持久化，实时读取）
  const cfgShortcut = configStore.config?.shortcut_keys || configStore.config?.SHORTCUT_KEYS
  if (cfgShortcut) {
    const sc = parseShortcut(cfgShortcut)
    if (sc.key && shortcutMatches(e, sc)) {
      e.preventDefault()
      _focusChat()
      return
    }
  }
  // 2) 内置默认：Cmd/Ctrl+K 聚焦输入（不拦截 Cmd/Ctrl+Shift+K 或 Alt+K）
  const mod = e.ctrlKey || e.metaKey
  if (mod && !e.shiftKey && !e.altKey && (e.key === 'k' || e.key === 'K')) {
    e.preventDefault()
    _focusChat()
    return
  }
  if (e.key === '/' && !_isTyping(e.target)) {
    e.preventDefault()
    window.dispatchEvent(new CustomEvent('cortex-focus-input'))
    return
  }
  if (e.key === '?' && !_isTyping(e.target)) {
    e.preventDefault()
    toast.show(t('shortcut.hint'), 'info')
  }
}

// ── 首次启动法律声明确认（纯本地工具，不提供任何 AI 服务）──
const LEGAL_ACCEPT_KEY = 'cortex_legal_accepted_v1'
const DEFAULT_LEGAL_NOTICE = (typeof __LEGAL_NOTICE__ === 'string' && __LEGAL_NOTICE__) ? __LEGAL_NOTICE__ : ''
const showLegalConsent = ref(false)
const legalConsentContent = ref(DEFAULT_LEGAL_NOTICE)
const legalConsentHtml = computed(() =>
  sanitizeHtml(renderMarkdown(legalConsentContent.value || DEFAULT_LEGAL_NOTICE || t('settings.general.legalFallback')))
)

function _shouldShowLegalConsent() {
  if (import.meta.env?.MODE === 'test') return false
  try {
    return typeof localStorage !== 'undefined' && localStorage.getItem(LEGAL_ACCEPT_KEY) !== '1'
  } catch {
    return false
  }
}

async function openLegalConsentIfNeeded() {
  if (!_shouldShowLegalConsent()) return
  if (DEFAULT_LEGAL_NOTICE) {
    legalConsentContent.value = DEFAULT_LEGAL_NOTICE
    showLegalConsent.value = true
    endpoints.legal()
      .then((r) => {
        if (r?.data?.content) legalConsentContent.value = r.data.content
      })
      .catch(() => {})
    return
  }
  try {
    const r = await endpoints.legal()
    legalConsentContent.value = r?.data?.content || t('settings.general.legalFallback')
  } catch {
    legalConsentContent.value = t('settings.general.legalFallback')
  }
  showLegalConsent.value = true
}

function acceptLegalConsent() {
  try {
    localStorage.setItem(LEGAL_ACCEPT_KEY, '1')
  } catch {}
  showLegalConsent.value = false
  sensitiveSetupStore.checkFirstRunSetup()
}

onMounted(async () => {
  window.addEventListener('keydown', onKeydown)
  await openLegalConsentIfNeeded()
  if (!showLegalConsent.value) {
    sensitiveSetupStore.checkFirstRunSetup()
  }
})
onUnmounted(() => window.removeEventListener('keydown', onKeydown))
</script>

<template>
  <div class="app-shell">
    <div class="app-body">
      <Sidebar />
      <main class="main-content">
        <ErrorBoundary>
          <div class="page-view">
            <router-view v-slot="{ Component }">
              <!-- 缓存 Chat：切换页面不销毁，保持 WS 监听与思考状态。
                   不用 <transition mode="out-in">：与 KeepAlive 组合在从设置页切回时
                   会丢失缓存的 Chat（空白页，需再点一次才恢复）——Vue 3.5 已知问题 -->
              <KeepAlive :include="['Chat']">
                <Suspense>
                  <component :is="Component" />
                  <template #fallback>
                    <LoadingState :text="$t('app.loading')" />
                  </template>
                </Suspense>
              </KeepAlive>
            </router-view>
          </div>
        </ErrorBoundary>
      </main>
    </div>
    <StatusBar />
  </div>
  <Toast />
  <DialogHost />
  <SensitiveSetupWizard />
  <div v-if="showLegalConsent" class="modal-overlay">
    <div class="modal legal-consent-modal">
      <div class="modal-header">
        <span>{{ $t('settings.general.legalTitle') }}</span>
      </div>
      <div class="modal-body">
        <div class="legal-markdown" v-html="legalConsentHtml"></div>
      </div>
      <div class="modal-footer">
        <button class="btn btn-primary" @click="acceptLegalConsent">{{ $t('settings.general.legalAccept') }}</button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.legal-consent-modal {
  max-width: 640px;
  width: 92vw;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}
.legal-consent-modal .modal-header,
.legal-consent-modal .modal-footer {
  flex-shrink: 0;
}
.legal-consent-modal .modal-body {
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
}
.legal-markdown {
  font-size: 13px;
  line-height: 1.7;
  color: var(--text-primary);
  word-break: break-word;
}
.legal-markdown :deep(h1) {
  font-size: 18px;
  font-weight: 700;
  margin: 0 0 12px;
  padding-bottom: 6px;
  border-bottom: 1px solid var(--border);
  color: var(--text-primary);
}
.legal-markdown :deep(h2) {
  font-size: 15px;
  font-weight: 600;
  margin: 16px 0 8px;
  color: var(--text-primary);
}
.legal-markdown :deep(h3) {
  font-size: 13.5px;
  font-weight: 600;
  margin: 12px 0 6px;
  color: var(--text-primary);
}
.legal-markdown :deep(p) {
  margin: 0 0 8px;
}
.legal-markdown :deep(ul),
.legal-markdown :deep(ol) {
  margin: 0 0 10px;
  padding-left: 20px;
}
.legal-markdown :deep(li) {
  margin: 3px 0;
}
.legal-markdown :deep(hr) {
  border: none;
  border-top: 1px solid var(--border);
  margin: 12px 0;
}
.legal-markdown :deep(blockquote) {
  margin: 8px 0;
  padding: 6px 12px;
  border-left: 3px solid var(--border);
  color: var(--text-secondary);
}
.legal-markdown :deep(strong) {
  font-weight: 600;
}
</style>
