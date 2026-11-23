// Playwright 可视化冒烟：真实浏览器 + 真实 CSS 渲染「提问框 / 审批框」，
// 并验证选项按钮可点击、事件载荷正确（jsdom 测不到计算样式与真实布局）。
import { createApp, h, ref } from 'vue'
import { createI18n } from 'vue-i18n'
import ChatMessage from '@/components/ChatMessage.vue'
import zh from '@/i18n/locales/zh.js'
import '../css/theme.css'
import '../css/layout.css'
import '../css/components.css'

const i18n = createI18n({ legacy: false, locale: 'zh', messages: { zh } })

const app = createApp({
  setup() {
    const last = ref('')
    const record = (tag) => (...args) => {
      last.value = tag + ':' + JSON.stringify(args)
    }
    const intent = {
      kind: 'intent',
      requestId: 'req_intent_1',
      question: '用哪个框架？',
      options: ['Vue', 'React'],
    }
    const approval = {
      kind: 'approval',
      requestId: 'req_approval_1',
      target: 'exec_command',
      detail: '调用者: expert\n参数: command="rm -rf build"',
    }
    return () => h('div', { style: 'padding:24px;max-width:900px' }, [
      h('div', { id: 'intent-host' }, [
        h(ChatMessage, {
          message: intent,
          index: 0,
          onAnswerIntent: record('answer-intent'),
        }),
      ]),
      h('div', { id: 'approval-host', style: 'margin-top:16px' }, [
        h(ChatMessage, {
          message: approval,
          index: 1,
          onApprove: record('approve'),
        }),
      ]),
      h('pre', { id: 'last-event' }, last.value),
    ])
  },
})
app.use(i18n)
app.mount('#app')
