import { createRouter, createWebHashHistory } from 'vue-router'
import { useToastStore } from '@/stores/toast.js'
import { useI18n } from '@/i18n/init.js'

// 依赖 Cortex 后端（localhost:8080）的页面，访问前需健康检查
const CORTEX_DEPENDENT_PATHS = [
  '/dashboard',
  '/pet',
  '/skydive',
  '/modules',
  '/plugins',
  '/memory',
  '/causal',
  '/tools',
  '/security',
  '/system',
  '/settings',
]

const routes = [
  { path: '/', redirect: '/chat' },
  { path: '/chat', name: 'Chat', component: () => import('@/pages/Chat.vue') },
  { path: '/pet', name: 'Pet', component: () => import('@/pages/Pet.vue') },
  { path: '/skydive', name: 'Skydive', component: () => import('@/pages/Skydive.vue') },
  { path: '/dashboard', name: 'Dashboard', component: () => import('@/pages/Dashboard.vue') },
  { path: '/modules', name: 'Modules', component: () => import('@/pages/Modules.vue') },
  { path: '/plugins', name: 'Plugins', component: () => import('@/pages/Plugins.vue') },
  { path: '/memory', name: 'Memory', component: () => import('@/pages/Memory.vue') },
  { path: '/tasks', name: 'ScheduledTasks', component: () => import('@/pages/ScheduledTasks.vue') },
  { path: '/skills', name: 'Skills', component: () => import('@/pages/Skills.vue') },
  { path: '/causal', name: 'Causal', component: () => import('@/pages/Causal.vue') },
  { path: '/graph', name: 'Graph', component: () => import('@/pages/Graph.vue') },
  { path: '/orchestration', name: 'Orchestration', component: () => import('@/pages/Orchestration.vue') },
  { path: '/tools', name: 'Tools', component: () => import('@/pages/Tools.vue') },
  { path: '/security', name: 'Security', component: () => import('@/pages/Security.vue') },
  { path: '/system', name: 'System', component: () => import('@/pages/System.vue') },
  { path: '/settings', name: 'Settings', component: () => import('@/pages/Settings.vue') },
  {
    path: '/risk-private/:sessionId/:runId',
    name: 'RiskPrivateView',
    component: () => import('@/pages/RiskPrivateView.vue'),
    meta: { standalone: true },
  },
]

const router = createRouter({
  history: createWebHashHistory(),
  routes,
})

/**
 * 全局前置守卫：对依赖 Cortex 后端（8080）的页面，先等后端完全就绪再进入。
 *
 * - /chat（对话页本身可作为降级入口）不检查
 * - 后端启动较慢（感知/视觉/embedding 初始化可达数十秒），首次打开可能未就绪。
 *   此时持续轮询 /api/health 等就绪（最多 60s），就绪后再进入目标页，
 *   不再"失败就重定向 /chat"——后端启动完，前端自然加载好，无需手动重进。
 * - 超过 60s 仍未就绪 → 提示并回到 /chat（此时多半是后端确实没启动）
 */
const HEALTH_POLL_INTERVAL = 2000
const HEALTH_POLL_TIMEOUT = 60000
let _navGen = 0

async function _waitForBackend(gen) {
  const deadline = Date.now() + HEALTH_POLL_TIMEOUT
  let hinted = false
  while (Date.now() < deadline) {
    if (gen !== _navGen) return 'cancelled'
    try {
      const controller = new AbortController()
      const timeout = setTimeout(() => controller.abort(), 5000)
      const res = await fetch('/api/health', { signal: controller.signal })
      clearTimeout(timeout)
      if (gen !== _navGen) return 'cancelled'
      if (res.ok) return 'ready'
    } catch {
      // 网络错误/超时，继续轮询
    }
    if (gen !== _navGen) return 'cancelled'
    if (!hinted) {
      hinted = true
      try {
        const toast = useToastStore()
        toast.show(useI18n().global.t('app.waitingBackend'), 'info')
      } catch {}
    }
    await new Promise(r => setTimeout(r, HEALTH_POLL_INTERVAL))
  }
  return gen !== _navGen ? 'cancelled' : 'timeout'
}

router.beforeEach(async (to, from, next) => {
  const gen = ++_navGen
  const needsCheck = CORTEX_DEPENDENT_PATHS.some(p =>
    to.path === p || to.path.startsWith(p + '/')
  )

  if (!needsCheck) {
    next()
    return
  }

  const result = await _waitForBackend(gen)
  if (result === 'cancelled') {
    next(false)
    return
  }
  if (result === 'ready') {
    next()
    return
  }

  // 长时间未就绪 → 提示并回到对话页
  try {
    const toast = useToastStore()
    toast.show(useI18n().global.t('app.backendNotResponding'), 'error')
  } catch {
    // Pinia 可能尚未初始化，忽略 toast 失败
  }
  next('/chat')
})

// 前端构建更新后，旧页面内存中的懒加载 chunk 已删除（hash 变化）
// 动态 import 失败 → 自动刷新拉取最新 index.html + chunk，避免白屏
router.onError((error) => {
  const msg = error?.message || ''
  if (
    msg.includes('Failed to fetch dynamically imported module') ||
    msg.includes('Unable to preload CSS') ||
    msg.includes('Importing a module script failed')
  ) {
    try { window.location.reload() } catch {}
  }
})

export default router
