import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createTestPinia, stubFetch } from '@/test/helpers.js'
import ChatMessage from './ChatMessage.vue'

function mountMsg(message, opts = {}) {
  return mount(ChatMessage, {
    props: { message, index: opts.index ?? 0, isStreaming: opts.isStreaming ?? false },
    global: { plugins: [createTestPinia()] },
  })
}

describe('ChatMessage', () => {
  beforeEach(() => {
    // pet actions fetch
    stubFetch({ data: { actions: [] } })
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  describe('审批横幅 (approval)', () => {
    it('未解决时显示批准/拒绝按钮，点击 emit approve', async () => {
      const wrapper = mountMsg({ kind: 'approval', requestId: 'r1', target: 'exec_command', detail: 'rm -rf', resolved: false })
      expect(wrapper.text()).toContain('等待审批')
      expect(wrapper.text()).toContain('exec_command')
      await wrapper.find('.btn-danger').trigger('click')
      expect(wrapper.emitted('approve')[0]).toEqual(['r1', false, 'once'])
      await wrapper.find('.btn-primary').trigger('click')
      expect(wrapper.emitted('approve')[1]).toEqual(['r1', true, 'once'])
      await wrapper.find('[data-test="approve-session-tool"]').trigger('click')
      expect(wrapper.emitted('approve')[2]).toEqual(['r1', true, 'session_tool'])
      expect(wrapper.find('[data-test="approve-session-ws-write"]').exists()).toBe(false)

      const wWs = mountMsg({ kind: 'approval', requestId: 'r3', target: 'write_text_file', detail: 'a.py', canGrantWorkspaceWrite: true, resolved: false })
      await wWs.find('[data-test="approve-session-ws-write"]').trigger('click')
      expect(wWs.emitted('approve')[0]).toEqual(['r3', true, 'session_workspace_write'])
    })

    it('已解决时显示已批准/已拒绝', () => {
      const wrapper = mountMsg({ kind: 'approval', requestId: 'r1', resolved: true, approved: true })
      expect(wrapper.text()).toContain('已批准')
      const w2 = mountMsg({ kind: 'approval', requestId: 'r2', resolved: true, approved: false })
      expect(w2.text()).toContain('已拒绝')
    })
  })

  describe('提问面板 (intent)', () => {
    it('带选项时渲染选项按钮，点击 emit answer-intent', async () => {
      const wrapper = mountMsg({ kind: 'intent', requestId: 'i1', question: '选哪个？', options: ['A', 'B'], answered: false })
      expect(wrapper.text()).toContain('模型需要你确认')
      expect(wrapper.text()).toContain('选哪个？')
      const btns = wrapper.findAll('.intent-box .btn')
      expect(btns).toHaveLength(2)
      await btns[1].trigger('click')
      expect(wrapper.emitted('answer-intent')[0]).toEqual(['i1', 'B'])
    })

    it('无选项时显示输入框，提交后 emit', async () => {
      const wrapper = mountMsg({ kind: 'intent', requestId: 'i1', question: '输入答案', options: [], answered: false })
      const input = wrapper.find('input')
      await input.setValue('自定义答案')
      await wrapper.find('.intent-box .btn-primary').trigger('click')
      expect(wrapper.emitted('answer-intent')[0]).toEqual(['i1', '自定义答案'])
    })

    it('空输入不提交', async () => {
      const wrapper = mountMsg({ kind: 'intent', requestId: 'i1', question: 'q', options: [], answered: false })
      await wrapper.find('.intent-box .btn-primary').trigger('click')
      expect(wrapper.emitted('answer-intent')).toBeUndefined()
    })

    it('已回答时显示回答内容', () => {
      const wrapper = mountMsg({ kind: 'intent', requestId: 'i1', question: 'q', options: [], answered: true, answer: '已选B' })
      expect(wrapper.text()).toContain('已回答：已选B')
    })
  })

  describe('用户消息', () => {
    it('渲染用户名与文本', async () => {
      const wrapper = mountMsg({ role: 'user', content: '你好\n世界' })
      await flushPromises()
      expect(wrapper.text()).toContain('我')
      expect(wrapper.find('.message-bubble').html()).toContain('你好<br>世界')
    })

    it('带图片时渲染附件缩略图', () => {
      const wrapper = mountMsg({ role: 'user', content: '', images: ['data:image/png;base64,x'] })
      expect(wrapper.findAll('.user-attachment-img')).toHaveLength(1)
    })

    it('带 id 时显示编辑按钮，点击 emit edit', async () => {
      const wrapper = mountMsg({ role: 'user', content: 'x', id: 'm1' })
      await wrapper.findAll('.msg-action')[1].trigger('click')
      expect(wrapper.emitted('edit')[0]).toEqual([0])
    })

    it('无 id 时显示保存中', () => {
      const wrapper = mountMsg({ role: 'user', content: 'x' })
      expect(wrapper.text()).toContain('保存中…')
    })

    it('复制/删除按钮 emit copy/delete（无 id 时仅两个操作按钮）', async () => {
      const wrapper = mountMsg({ role: 'user', content: 'x' })
      const actions = wrapper.findAll('.msg-action')
      expect(actions).toHaveLength(2) // copy + delete（edit 需要 id）
      await actions[0].trigger('click')
      expect(wrapper.emitted('copy')[0]).toEqual([0])
      await actions[1].trigger('click')
      expect(wrapper.emitted('delete')[0]).toEqual([0])
    })
  })

  describe('AI 消息', () => {
    it('渲染 markdown 分段与身份名', async () => {
      const wrapper = mountMsg({ role: 'assistant', content: '# 标题\n\n代码块\n```js\nconst a = 1\n```', identity_name: '总指挥' })
      await flushPromises()
      expect(wrapper.text()).toContain('总指挥')
      expect(wrapper.find('.message-bubble').html()).toContain('<h1>标题</h1>')
    })

    it('深度思考折叠块渲染并可展开/收起', async () => {
      const wrapper = mountMsg({ role: 'assistant', content: '答', thinking: '思考过程' })
      await flushPromises()
      expect(wrapper.find('.deep-thinking').exists()).toBe(true)
      expect(wrapper.find('.deep-thinking-body').text()).toContain('思考过程')
      expect(wrapper.text()).toContain('答')
      await wrapper.find('.deep-thinking-head').trigger('click')
      expect(wrapper.find('.deep-thinking-body').exists()).toBe(false)
      await wrapper.find('.deep-thinking-head').trigger('click')
      expect(wrapper.find('.deep-thinking-body').text()).toContain('思考过程')
    })

    it('错误消息带 error 样式', () => {
      const wrapper = mountMsg({ role: 'assistant', content: '[安全拦截] x', error: true })
      expect(wrapper.find('.bubble-error').exists()).toBe(true)
    })

    it('思考详情不再渲染', async () => {
      const wrapper = mountMsg({ role: 'assistant', content: '答', meta: { innerMonologue: '内心', eventMemory: '事件', sessionMemory: '会话' } })
      await flushPromises()
      expect(wrapper.find('.meta-collapse').exists()).toBe(false)
      expect(wrapper.text()).not.toContain('内心独白')
      expect(wrapper.text()).not.toContain('事件记忆')
    })
  })

  describe('thinking/mental 消息', () => {
    it('thinking 消息不再渲染', () => {
      const wrapper = mountMsg({ kind: 'thinking', role: 'thinking', content: '思考内容' })
      expect(wrapper.find('.message').exists()).toBe(false)
      expect(wrapper.text()).not.toContain('思考内容')
    })

    it('mental 消息渲染心理活动', () => {
      const wrapper = mountMsg({ kind: 'mental', role: 'system', content: '心理活动内容' })
      expect(wrapper.text()).toContain('心理活动')
      expect(wrapper.text()).toContain('心理活动内容')
    })
  })

  describe('打字机效果', () => {
    it('typing 消息逐字显示 cursor，完成后消失', async () => {
      vi.useFakeTimers()
      const wrapper = mountMsg({ role: 'assistant', content: 'hello world', typing: true })
      await flushPromises()
      // 只推进一步（18ms）：仍在打字中 → 显示 cursor
      vi.advanceTimersByTime(18)
      await flushPromises()
      expect(wrapper.find('.streaming-cursor').exists()).toBe(true)
      // 推进足够长：打字完成 → cursor 消失
      vi.advanceTimersByTime(500)
      await flushPromises()
      expect(wrapper.find('.streaming-cursor').exists()).toBe(false)
      wrapper.unmount()
      vi.useRealTimers()
    })

    it('typing 过程中实时渲染 Markdown 标题与加粗（非原始纯文本）', async () => {
      vi.useFakeTimers()
      const mdText = '# 主标题\n\n## 二级标题\n\n- **项目名**：Cortex'
      const wrapper = mountMsg({ role: 'assistant', content: mdText, typing: true })
      await flushPromises()
      // 推进几步使标题行已打完，但整条消息仍在打字中
      vi.advanceTimersByTime(18 * 5)
      await flushPromises()
      expect(wrapper.find('.streaming-cursor').exists()).toBe(true)
      const html = wrapper.find('.message-bubble').html()
      expect(html).toContain('<h1>主标题</h1>')
      expect(html).toContain('<h2>二级标题</h2>')
      vi.advanceTimersByTime(500)
      await flushPromises()
      expect(wrapper.find('.streaming-cursor').exists()).toBe(false)
      expect(wrapper.find('.message-bubble').html()).toContain('<strong>项目名</strong>')
      wrapper.unmount()
      vi.useRealTimers()
    })
  })
})

describe('主管/专家输出气泡', () => {
  it('kind=expert 显示身份名与内容', () => {
    const wrapper = mountMsg({ kind: 'expert', name: '代码主管', content: '正在拆分任务' })
    expect(wrapper.text()).toContain('代码主管')
    expect(wrapper.text()).toContain('正在拆分任务')
  })

  it('expert 气泡不再渲染气泡内思考/工具（统一进过程流，§101）', () => {
    const wrapper = mountMsg({
      kind: 'expert', name: '实现专家', content: '已完成实现',
      _thinking: '【实现专家】分析依赖',
      _tools: ['todo: done (50 chars)'],
    })
    expect(wrapper.text()).toContain('实现专家')
    expect(wrapper.find('.expert-tools').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('todo: done (50 chars)')
  })

  it('expert 气泡 Markdown 内容渲染代码块', () => {
    const wrapper = mountMsg({ kind: 'expert', name: '实现专家', content: '```js\nconst a = 1\n```' })
    expect(wrapper.find('.code-block').exists()).toBe(true)
    expect(wrapper.text()).toContain('const a = 1')
  })

  it('点击用户图片附件打开大图预览 Lightbox，按 Esc 关闭', async () => {
    const wrapper = mountMsg({ role: 'user', content: '看图', images: ['data:image/png;base64,AA=='] })
    await wrapper.find('.user-attachment-img').trigger('click')
    expect(wrapper.find('[data-testid="image-lightbox"]').exists()).toBe(true)
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    await wrapper.vm.$nextTick()
    expect(wrapper.find('[data-testid="image-lightbox"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('kind=sticker 渲染表情包并拦截非法图片 URL', () => {
    const emojiWrap = mountMsg({
      kind: 'sticker',
      role: 'assistant',
      content: '😄 [开心]',
      sticker: { id: 'happy', label: '开心', emoji: '😄', caption: '你好呀' },
    })
    expect(emojiWrap.find('[data-test="sticker-bubble"]').exists()).toBe(true)
    expect(emojiWrap.text()).toContain('😄')
    expect(emojiWrap.text()).toContain('你好呀')

    const customWrap = mountMsg({
      kind: 'sticker',
      role: 'assistant',
      sticker: { id: 'custom_cat', label: 'cat', emoji: '🖼️', image_url: '/stickers/cat.png' },
    })
    expect(customWrap.find('img.sticker-img').attributes('src')).toBe('/stickers/cat.png')

    const xssWrap = mountMsg({
      kind: 'sticker',
      role: 'assistant',
      sticker: { id: 'bad', label: 'bad', emoji: '⚠️', image_url: 'javascript:alert(1)' },
    })
    expect(xssWrap.find('img.sticker-img').exists()).toBe(false)
    expect(xssWrap.find('.sticker-emoji').text()).toBe('⚠️')
  })

  it('kind=voice 渲染可播放音频控件并拦截非法音频 URL', () => {
    const okWrap = mountMsg({
      kind: 'voice',
      role: 'assistant',
      audioUrl: '/audio/reply_1.mp3?exp=9999999999&sig=abc',
      voiceText: '晚安啦',
    })
    expect(okWrap.find('[data-test="voice-bubble"]').exists()).toBe(true)
    expect(okWrap.find('audio').attributes('src')).toBe('/audio/reply_1.mp3?exp=9999999999&sig=abc')
    expect(okWrap.text()).toContain('晚安啦')

    const badWrap = mountMsg({
      kind: 'voice',
      role: 'assistant',
      audioUrl: 'javascript:alert(1)',
      voiceText: '忽略非法源',
    })
    expect(badWrap.find('audio').exists()).toBe(false)
    expect(badWrap.text()).toContain('忽略非法源')
  })

  it('自定义表情包图片加载失败时优雅降级回 emoji，且支持删除/复制操作', async () => {
    const stickerWrap = mountMsg({
      id: 'st_1',
      kind: 'sticker',
      role: 'assistant',
      sticker: { id: 'custom_missing', label: 'missing', emoji: '🥺', image_url: '/stickers/missing.png' },
    })
    expect(stickerWrap.find('img.sticker-img').exists()).toBe(true)
    await stickerWrap.find('img.sticker-img').trigger('error')
    expect(stickerWrap.find('img.sticker-img').exists()).toBe(false)
    expect(stickerWrap.find('.sticker-emoji').text()).toBe('🥺')
    await stickerWrap.find('.msg-action.danger').trigger('click')
    expect(stickerWrap.emitted('delete')[0]).toEqual([0])

    const voiceWrap = mountMsg({
      id: 'vm_1',
      kind: 'voice',
      role: 'assistant',
      audioUrl: '/audio/a.mp3',
      voiceText: '可复制文本',
    })
    const actions = voiceWrap.findAll('.msg-action')
    await actions[0].trigger('click')
    expect(voiceWrap.emitted('copy')[0]).toEqual([0])
    await actions[1].trigger('click')
    expect(voiceWrap.emitted('delete')[0]).toEqual([0])
  })
})
