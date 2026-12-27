<script setup>
import { ref, watch, onMounted, onUnmounted } from 'vue'
import { useRouter, useRoute } from 'vue-router'
import { useThemeStore } from '@/stores/theme.js'
import Icon from '@/components/Icon.vue'

const router = useRouter()
const route = useRoute()
const theme = useThemeStore()
const appVersion = __APP_VERSION__

const navSections = [
  {
    labelKey: 'nav.mine',
    items: [
      { route: '/dashboard', labelKey: 'nav.dashboard', icon: 'dashboard' },
      { route: '/chat', labelKey: 'nav.chat', icon: 'message' },
      { route: '/pet', labelKey: 'nav.pet', icon: 'bot' },
      { route: '/skydive', labelKey: 'nav.skydive', icon: 'monitor' },
      { route: '/memory', labelKey: 'nav.memory', icon: 'file' },
      { route: '/tasks', labelKey: 'nav.tasks', icon: 'circle' },
      { route: '/settings', labelKey: 'nav.settings', icon: 'settings' },
    ]
  },
]

// 开发者分组（默认折叠；直接访问开发者路由时自动展开）
const devSections = [
  {
    labelKey: 'nav.developer',
    items: [
      { route: '/modules', labelKey: 'nav.modules', icon: 'puzzle' },
      { route: '/plugins', labelKey: 'nav.plugins', icon: 'plug' },
      { route: '/causal', labelKey: 'nav.causal', icon: 'network' },
      { route: '/orchestration', labelKey: 'nav.orchestration', icon: 'settings' },
      { route: '/security', labelKey: 'nav.security', icon: 'shield' },
      { route: '/system', labelKey: 'nav.system', icon: 'info' },
    ]
  },
]
function isDevRoute(path) {
  return devSections[0].items.some(i => path === i.route || path.startsWith(i.route + '/'))
}
const devExpanded = ref(isDevRoute(route.path || ''))
const mobileOpen = ref(false)

watch(() => route.path, (p, oldP) => {
  if (isDevRoute(p || '')) devExpanded.value = true
  if (oldP && p !== oldP) mobileOpen.value = false
})

function onKeydown(e) {
  if (e.key === 'Escape' && mobileOpen.value) mobileOpen.value = false
}
onMounted(() => window.addEventListener('keydown', onKeydown))
onUnmounted(() => window.removeEventListener('keydown', onKeydown))

function isActive(itemRoute) {
  return route.path === itemRoute || route.path.startsWith(itemRoute + '/')
}
function navTo(item) {
  router.push(item.route)
  mobileOpen.value = false
}
</script>

<template>
  <button
    type="button"
    class="sidebar-toggle"
    :aria-label="mobileOpen ? $t('nav.closeMenu') : $t('nav.openMenu')"
    :aria-expanded="mobileOpen"
    @click="mobileOpen = !mobileOpen"
  >
    <Icon :name="mobileOpen ? 'x' : 'menu'" :size="16" />
  </button>
  <div v-if="mobileOpen" class="sidebar-backdrop" @click="mobileOpen = false"></div>
  <nav class="sidebar" :class="{ open: mobileOpen }">
    <div class="sidebar-header"><img class="logo" src="/favicon.jpg" alt="Logo" /><span class="brand-name">cortex</span><span class="brand-badge">AGENT</span></div>
    <div class="sidebar-nav">
      <template v-for="section in navSections" :key="section.labelKey">
        <div class="nav-section">{{ $t(section.labelKey) }}</div>
        <div
          v-for="item in section.items"
          :key="item.route"
          class="nav-item"
          :class="{ active: isActive(item.route) }"
          role="button"
          tabindex="0"
          :aria-current="isActive(item.route) ? 'page' : undefined"
          @click="navTo(item)"
          @keydown.enter.prevent="navTo(item)"
          @keydown.space.prevent="navTo(item)"
        >
          <span class="nav-item-icon"><Icon :name="item.icon" :size="16" /></span>
          <span>{{ $t(item.labelKey) }}</span>
        </div>
      </template>

      <!-- 开发者分组（默认折叠） -->
      <div
        class="nav-section dev-toggle"
        role="button"
        tabindex="0"
        :aria-expanded="devExpanded"
        @click="devExpanded = !devExpanded"
        @keydown.enter.prevent="devExpanded = !devExpanded"
        @keydown.space.prevent="devExpanded = !devExpanded"
      >
        <span>{{ $t(devSections[0].labelKey) }}</span>
        <Icon :name="devExpanded ? 'down' : 'right'" :size="12" />
      </div>
      <template v-if="devExpanded">
        <div
          v-for="item in devSections[0].items"
          :key="item.route"
          class="nav-item"
          :class="{ active: isActive(item.route) }"
          role="button"
          tabindex="0"
          :aria-current="isActive(item.route) ? 'page' : undefined"
          @click="navTo(item)"
          @keydown.enter.prevent="navTo(item)"
          @keydown.space.prevent="navTo(item)"
        >
          <span class="nav-item-icon"><Icon :name="item.icon" :size="16" /></span>
          <span>{{ $t(item.labelKey) }}</span>
        </div>
      </template>
    </div>
    <div class="sidebar-footer">
      <span class="version">v{{ appVersion }}</span>
      <button class="theme-toggle" @click="theme.toggle()" :title="$t('nav.toggleTheme')">
        <Icon :name="theme.isDark ? 'sun' : 'moon'" :size="16" />
      </button>
    </div>
  </nav>
</template>
