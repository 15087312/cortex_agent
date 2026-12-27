import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { createTestPinia } from '@/test/helpers.js'
import { useThemeStore } from '@/stores/theme.js'
import { resolve } from 'path'
import { readFileSync } from 'fs'
import { cwd } from 'process'
import Sidebar from './Sidebar.vue'
// 统一版本读取路径：以根目录 VERSION 文件为单一来源（与 vite define __APP_VERSION__ 同源），发版不破测试
// 注：vitest 运行时 __dirname = frontend/（工作目录），故相对取 ../VERSION
const appVersion = readFileSync(resolve(cwd(), '../VERSION'), 'utf-8').trim()

function makeRouter() {
  return createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/', redirect: '/chat' },
      { path: '/chat', component: { template: '<div>chat</div>' } },
      { path: '/dashboard', component: { template: '<div>dash</div>' } },
      { path: '/plugins', component: { template: '<div>plugins</div>' } },
      { path: '/settings', component: { template: '<div>set</div>' } },
      { path: '/security', component: { template: '<div>sec</div>' } },
    ],
  })
}

describe('Sidebar', () => {
  let router
  beforeEach(() => {
    router = makeRouter()
    localStorage.clear()
  })

  it('渲染导航项与版本', async () => {
    const w = mount(Sidebar, { global: { plugins: [createTestPinia(), router] } })
    await router.isReady()
    expect(w.text()).toContain('cortex')
    expect(w.text()).toContain('对话')
    expect(w.text()).toContain('设置')
    // 版本号从根目录 VERSION 读取（与 vite define __APP_VERSION__ 同源），发版不破测试
    expect(w.text()).toContain('v' + appVersion)
  })

  it('点击导航跳转', async () => {
    const w = mount(Sidebar, { global: { plugins: [createTestPinia(), router] } })
    await router.isReady()
    const items = w.findAll('.nav-item')
    const chat = items.find(i => i.text().includes('对话'))
    await chat.trigger('click')
    expect(router.currentRoute.value.path).toBe('/chat')
  })

  it('开发者分组默认折叠，点击展开', async () => {
    const w = mount(Sidebar, { global: { plugins: [createTestPinia(), router] } })
    await router.isReady()
    expect(w.text()).not.toContain('因果图')
    await w.find('.dev-toggle').trigger('click')
    expect(w.text()).toContain('插件')
    expect(w.text()).toContain('因果图')
    expect(w.text()).toContain('安全')
    const pluginsNav = w.findAll('.nav-item').find(i => i.text().includes('插件'))
    await pluginsNav.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/plugins')
  })

  it('主题切换按钮调用 store', async () => {
    const w = mount(Sidebar, { global: { plugins: [createTestPinia(), router] } })
    await router.isReady()
    const theme = useThemeStore()
    theme.init()
    await w.findAll('.theme-toggle')[0].trigger('click')
    expect(theme.isDark).toBe(true)
  })

  it('当前路由高亮 active', async () => {
    await router.push('/dashboard')
    const w = mount(Sidebar, { global: { plugins: [createTestPinia(), router] } })
    await router.isReady()
    const items = w.findAll('.nav-item')
    const dash = items.find(i => i.text().includes('仪表盘'))
    expect(dash.classes()).toContain('active')
  })

  it('直接访问开发者路由时自动展开开发者分组，移动端切换按钮可开关抽屉', async () => {
    await router.push('/security')
    const w = mount(Sidebar, { global: { plugins: [createTestPinia(), router] } })
    await router.isReady()
    expect(w.text()).toContain('安全')
    const toggle = w.find('.sidebar-toggle')
    expect(toggle.exists()).toBe(true)
    await toggle.trigger('click')
    expect(w.find('.sidebar').classes()).toContain('open')
    await toggle.trigger('click')
    expect(w.find('.sidebar').classes()).not.toContain('open')
  })
})
