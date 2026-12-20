import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import { createTestPinia } from '@/test/helpers.js'
import { useChatStore } from '@/stores/chat.js'
import { useSessionStore } from '@/stores/session.js'
import ModelSelector from './ModelSelector.vue'

function mountWithRunners({ processing = true, runners = [] } = {}) {
  const pinia = createTestPinia()
  const session = useSessionStore(pinia)
  const chat = useChatStore(pinia)
  session.sessionId = 's1'
  if (processing) chat.markProcessing('s1')
  chat.runners = runners
  return mount(ModelSelector, {
    props: { sessionId: 's1' },
    global: { plugins: [pinia] },
  })
}

describe('ModelSelector', () => {
  it('仅展示当前正在操作（thinking / tool_loop）的模型，过滤已完成和等待委派的模型', () => {
    const w = mountWithRunners({
      runners: [
        { model_id: 'm1', name: '总指挥', tier: 'large', status: 'waiting_delegation' },
        { model_id: 'm2', name: '前端主管', tier: 'supervisor', status: 'completed' },
        { model_id: 'm3', name: '代码专家', tier: 'expert', status: 'tool_loop' },
        { model_id: 'm4', name: '审查专家', tier: 'expert', status: 'thinking' },
      ],
    })
    const tags = w.findAll('.chat-model-tag')
    expect(tags).toHaveLength(2)
    expect(w.text()).toContain('代码专家')
    expect(w.text()).toContain('审查专家')
    expect(w.text()).not.toContain('总指挥')
    expect(w.text()).not.toContain('前端主管')
  })

  it('委派交接瞬间尚无子模型操作时，回退展示 waiting_delegation 模型', () => {
    const w = mountWithRunners({
      runners: [
        { model_id: 'm1', name: '总指挥', tier: 'large', status: 'waiting_delegation' },
        { model_id: 'm2', name: '代码专家', tier: 'expert', status: 'completed' },
      ],
    })
    const tags = w.findAll('.chat-model-tag')
    expect(tags).toHaveLength(1)
    expect(w.text()).toContain('总指挥')
  })

  it('会话空闲或无活跃模型时不渲染任何模型标签', () => {
    const idle = mountWithRunners({
      processing: false,
      runners: [{ model_id: 'm1', name: '总指挥', tier: 'large', status: 'thinking' }],
    })
    expect(idle.findAll('.chat-model-tag')).toHaveLength(0)

    const done = mountWithRunners({
      processing: true,
      runners: [{ model_id: 'm1', name: '总指挥', tier: 'large', status: 'completed' }],
    })
    expect(done.findAll('.chat-model-tag')).toHaveLength(0)
  })
})
