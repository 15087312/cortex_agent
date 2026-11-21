import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import DeepThinking from './DeepThinking.vue'

describe('DeepThinking', () => {
  it('默认展开可折叠，标题与箭头随状态变化', async () => {
    const w = mount(DeepThinking, { props: { text: '思考内容' } })
    expect(w.find('.deep-thinking-body').text()).toBe('思考内容')
    expect(w.find('.trace-chevron').exists()).toBe(false)
    expect(w.find('.deep-thinking-chevron').text()).toBe('▾')
    await w.find('.deep-thinking-head').trigger('click')
    expect(w.find('.deep-thinking-body').exists()).toBe(false)
    expect(w.find('.deep-thinking-chevron').text()).toBe('▸')
  })

  it('live 起始即展开并显示呼吸点', async () => {
    const w = mount(DeepThinking, {
      props: { text: '正在思考', live: true, defaultOpen: false },
    })
    expect(w.find('.deep-thinking-body').text()).toBe('正在思考')
    expect(w.find('.deep-thinking-live').exists()).toBe(true)
    expect(w.find('.deep-thinking-dot').exists()).toBe(true)
    expect(w.text()).toContain('正在深度思考')
  })

  it('live 从 false 变 true 时自动展开', async () => {
    const w = mount(DeepThinking, {
      props: { text: '稍后展开', live: false, defaultOpen: false },
    })
    expect(w.find('.deep-thinking-body').exists()).toBe(false)
    await w.setProps({ live: true })
    expect(w.find('.deep-thinking-body').text()).toBe('稍后展开')
  })
})
