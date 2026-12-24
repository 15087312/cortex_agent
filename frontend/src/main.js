import { createApp } from 'vue'
import { createPinia } from 'pinia'
import router from './router.js'
import { RouterView } from 'vue-router'
import App from './App.vue'
import { autoDetectApiKey, watchApiKey } from './api.js'
import { install } from './i18n/init.js'
import { useLocaleStore } from './stores/locale.js'
import '../css/theme.css'
import '../css/layout.css'
import '../css/components.css'
import './assets/hljs-dark.css'

// 启动即自动检测后端 API key（通过本机代理获取短期会话）。
// 快速启动（--qt）下后端可能比窗口晚就绪：watchApiKey 后台退避重试，确保 key 最终落地。
autoDetectApiKey()
watchApiKey()

// 独立窗口不挂载主应用，避免启动聊天、侧栏及全局会话监听。
const standalone = router.resolve(window.location.hash.slice(1) || '/').meta.standalone
const app = createApp(standalone ? RouterView : App)
app.use(createPinia())
install(app)
app.use(router)

// 应用持久化的界面语言（读取 localStorage）
useLocaleStore().init()

app.mount('#app')
