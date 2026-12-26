import { mount, flushPromises } from '@vue/test-utils'
import { describe, it, expect, afterEach, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import ChatInput from '@/components/ChatInput.vue'
import { dialogState, resolveDialog } from '@/composables/useDialog.js'
import { routeFetch } from '@/test/helpers.js'

// jsdom 无 FileReader：用同步假实现模拟 dataURL 读取
class FakeFileReader {
  onload = null
  readAsDataURL() {
    this.onload?.({ target: { result: 'data:image/png;base64,AAABB=' } })
  }
}

function makeFile(name, type) {
  return new File(['dummy'], name, { type })
}

function mountInput() {
  return mount(ChatInput, {
    props: { processing: false, hint: '' },
    global: { stubs: { Icon: true } },
  })
}

async function addImage(wrapper, name = 't.png', type = 'image/png') {
  vi.stubGlobal('FileReader', FakeFileReader)
  const fileInput = wrapper.find('input[type="file"]')
  Object.defineProperty(fileInput.element, 'files', {
    value: [makeFile(name, type)],
    configurable: true,
  })
  await fileInput.trigger('change')
}

async function sendClick(wrapper, text) {
  if (text !== undefined) await wrapper.find('textarea').setValue(text)
  await wrapper.find('button.chat-send-btn').trigger('click')
}

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('ChatInput 发送载荷契约', () => {
  it('纯文本发送：attachments 为空数组', async () => {
    const wrapper = mountInput()
    await sendClick(wrapper, 'hello')
    const payload = wrapper.emitted('send')[0][0]
    expect(payload.text).toBe('hello')
    expect(payload.attachments).toEqual([])
    wrapper.unmount()
  })

  it('空输入不触发发送', async () => {
    const wrapper = mountInput()
    await sendClick(wrapper, '')
    expect(wrapper.emitted('send')).toBeUndefined()
    wrapper.unmount()
  })

  it('图片附件发送为 {type, name, data} 字典（历史 bug 回归：不得丢字段）', async () => {
    const wrapper = mountInput()
    await addImage(wrapper)
    await sendClick(wrapper, '看看这张图')
    const payload = wrapper.emitted('send')[0][0]
    expect(payload.attachments).toEqual([
      { type: 'image/png', name: 't.png', data: 'data:image/png;base64,AAABB=' },
    ])
    wrapper.unmount()
  })

  it('仅图片不带文字也能发送（历史 bug 回归：不得拦截）', async () => {
    const wrapper = mountInput()
    await addImage(wrapper)
    await sendClick(wrapper, '')
    const payload = wrapper.emitted('send')[0][0]
    expect(payload.text).toBe('')
    expect(payload.attachments).toHaveLength(1)
    wrapper.unmount()
  })

  it('多附件逐项保留 type/name/data', async () => {
    const wrapper = mountInput()
    await addImage(wrapper, 'a.png', 'image/png')
    await addImage(wrapper, 'b.jpg', 'image/jpeg')
    await sendClick(wrapper, '两张图')
    const payload = wrapper.emitted('send')[0][0]
    expect(payload.attachments).toHaveLength(2)
    expect(payload.attachments[0].type).toBe('image/png')
    expect(payload.attachments[0].name).toBe('a.png')
    expect(payload.attachments[1].type).toBe('image/jpeg')
    expect(payload.attachments[1].name).toBe('b.jpg')
    wrapper.unmount()
  })
})

describe('ChatInput 交互细节', () => {
  it('默认不再显示发送键左侧的 Enter 提示；动态 hint 仍显示', () => {
    const w = mountInput()
    expect(w.find('.chat-input-hint').exists()).toBe(false)
    w.unmount()

    const w2 = mount(ChatInput, {
      props: { processing: true, hint: '思考中…' },
      global: { stubs: { Icon: true } },
    })
    expect(w2.find('.chat-input-hint').text()).toBe('思考中…')
    w2.unmount()
  })

  it('Enter 发送、Shift+Enter 不发送（换行）', async () => {
    const wrapper = mountInput()
    const ta = wrapper.find('textarea')
    await ta.setValue('回车发送')
    await ta.trigger('keydown', { key: 'Enter', shiftKey: false })
    expect(wrapper.emitted('send')).toHaveLength(1)
    // Shift+Enter
    await ta.setValue('换行')
    await ta.trigger('keydown', { key: 'Enter', shiftKey: true })
    expect(wrapper.emitted('send')).toHaveLength(1)
    wrapper.unmount()
  })

  it('processing 时发送按钮禁用且 handleSend 不触发', async () => {
    const wrapper = mount(ChatInput, {
      props: { processing: true, hint: '思考中...' },
      global: { stubs: { Icon: true } },
    })
    const btn = wrapper.find('button.chat-send-btn')
    expect(btn.attributes('disabled')).toBeDefined()
    await wrapper.find('textarea').setValue('内容')
    await btn.trigger('click')
    expect(wrapper.emitted('send')).toBeUndefined()
    // placeholder 提示思考中
    expect(wrapper.find('textarea').attributes('placeholder')).toContain('AI 思考中')
    wrapper.unmount()
  })

  it('非图片大文件（>1MB）拦截并 toast', async () => {
    const wrapper = mountInput()
    const big = new File([new Uint8Array(1024 * 1024 + 1)], 'big.txt', { type: 'text/plain' })
    const fileInput = wrapper.find('input[type="file"]')
    Object.defineProperty(fileInput.element, 'files', { value: [big], configurable: true })
    await fileInput.trigger('change')
    const toast = wrapper.emitted('toast')
    expect(toast).toBeTruthy()
    expect(toast[0][0].message).toContain('文件过大')
    expect(wrapper.vm.attachments).toHaveLength(0)
    wrapper.unmount()
  })

  it('IME 合成中按 Enter 不发送，且切换 sessionId 保留各自草稿', async () => {
    const wrapper = mount(ChatInput, {
      props: { processing: false, hint: '', sessionId: 's1' },
      global: { stubs: { Icon: true } },
    })
    const ta = wrapper.find('textarea')
    await ta.setValue('草稿A')
    await ta.trigger('keydown', { key: 'Enter', isComposing: true })
    expect(wrapper.emitted('send')).toBeUndefined()

    await wrapper.setProps({ sessionId: 's2' })
    expect(ta.element.value).toBe('')
    await ta.setValue('草稿B')

    await wrapper.setProps({ sessionId: 's1' })
    expect(ta.element.value).toBe('草稿A')
    await wrapper.setProps({ sessionId: 's2' })
    expect(ta.element.value).toBe('草稿B')
    wrapper.unmount()
  })

  it('图片超过 10MB 与视频超过 50MB 分别拦截并提示对应上限', async () => {
    const wrapper = mountInput()
    const fileInput = wrapper.find('input[type="file"]')
    const bigImg = new File([new Uint8Array(10 * 1024 * 1024 + 1)], 'huge.png', { type: 'image/png' })
    Object.defineProperty(fileInput.element, 'files', { value: [bigImg], configurable: true })
    await fileInput.trigger('change')
    expect(wrapper.emitted('toast')[0][0].message).toContain('10MB')

    const bigVid = new File([new Uint8Array(1)], 'huge.mp4', { type: 'video/mp4' })
    Object.defineProperty(bigVid, 'size', { value: 50 * 1024 * 1024 + 1 })
    Object.defineProperty(fileInput.element, 'files', { value: [bigVid], configurable: true })
    await fileInput.trigger('change')
    expect(wrapper.emitted('toast')[1][0].message).toContain('50MB')
    wrapper.unmount()
  })

  it('removeAttachment 移除指定附件', async () => {
    const wrapper = mountInput()
    await addImage(wrapper, 'a.png', 'image/png')
    await addImage(wrapper, 'b.jpg', 'image/jpeg')
    expect(wrapper.vm.attachments).toHaveLength(2)
    wrapper.vm.removeAttachment(0)
    expect(wrapper.vm.attachments).toHaveLength(1)
    expect(wrapper.vm.attachments[0].name).toBe('b.jpg')
    wrapper.unmount()
  })

  it('粘贴图片触发附件添加', async () => {
    const wrapper = mountInput()
    vi.stubGlobal('FileReader', FakeFileReader)
    const file = makeFile('paste.png', 'image/png')
    const clipboardData = { items: [{ type: 'image/png', getAsFile: () => file }] }
    const ta = wrapper.find('textarea')
    await ta.trigger('paste', { clipboardData })
    expect(wrapper.vm.attachments).toHaveLength(1)
    expect(wrapper.vm.attachments[0].type).toBe('image/png')
    wrapper.unmount()
  })

  it('粘贴非图片内容不处理', async () => {
    const wrapper = mountInput()
    const clipboardData = { items: [{ type: 'text/plain', getAsFile: () => null }] }
    await wrapper.find('textarea').trigger('paste', { clipboardData })
    expect(wrapper.vm.attachments).toHaveLength(0)
    wrapper.unmount()
  })

  it('拖放文件添加附件；拖入时显示 drag-over 样式', async () => {
    const wrapper = mountInput()
    vi.stubGlobal('FileReader', FakeFileReader)
    const area = wrapper.find('.chat-input-area')
    await area.trigger('dragover', { dataTransfer: { types: ['Files'] } })
    expect(wrapper.vm.dragging).toBe(true)
    const file = makeFile('drop.png', 'image/png')
    await area.trigger('drop', { dataTransfer: { files: [file] } })
    expect(wrapper.vm.dragging).toBe(false)
    expect(wrapper.vm.attachments).toHaveLength(1)
    wrapper.unmount()
  })

  it('拖入后 dragleave 清除 drag-over 样式', async () => {
    const wrapper = mountInput()
    const area = wrapper.find('.chat-input-area')
    await area.trigger('dragover', { dataTransfer: { types: ['Files'] } })
    expect(wrapper.vm.dragging).toBe(true)
    await area.trigger('dragleave')
    expect(wrapper.vm.dragging).toBe(false)
    wrapper.unmount()
  })

  it('cortex-focus-input 事件聚焦输入框', async () => {
    const wrapper = mountInput()
    const ta = wrapper.find('textarea')
    const focusSpy = vi.spyOn(ta.element, 'focus')
    window.dispatchEvent(new CustomEvent('cortex-focus-input'))
    expect(focusSpy).toHaveBeenCalled()
    // 卸载后不再监听
    wrapper.unmount()
    focusSpy.mockClear()
    window.dispatchEvent(new CustomEvent('cortex-focus-input'))
    expect(focusSpy).not.toHaveBeenCalled()
    vi.restoreAllMocks()
  })

  it('发送后清空输入与附件', async () => {
    const wrapper = mountInput()
    await addImage(wrapper)
    await sendClick(wrapper, '发送后清空')
    expect(wrapper.vm.input).toBe('')
    expect(wrapper.vm.attachments).toHaveLength(0)
    wrapper.unmount()
  })
})

describe('ChatInput 语音/联网搜索按钮', () => {
  it('点击地球按钮切换联网搜索并随发送载荷提交', async () => {
    const wrapper = mountInput()
    const globe = wrapper.findAll('button.chat-btn-icon')[2]
    await globe.trigger('click')
    expect(globe.classes()).toContain('chat-btn-active')
    await sendClick(wrapper, '查一下')
    expect(wrapper.emitted('send')[0][0].webSearch).toBe(true)
    wrapper.unmount()
  })

  it('点击麦克风开始录音（MIME 不支持时回退浏览器默认）', async () => {
    const track = { stop: vi.fn() }
    const stream = { getTracks: () => [track] }
    const getUserMedia = vi.fn().mockResolvedValue(stream)
    vi.stubGlobal('navigator', { ...navigator, mediaDevices: { getUserMedia } })
    class FakeRecorder {
      static isTypeSupported() { return false }
      constructor(_stream, opts) {
        this.mimeType = opts?.mimeType || 'audio/webm'
        this.state = 'inactive'
        this.ondataavailable = null
        this.onstop = null
      }
      start() { this.state = 'recording' }
      stop() { this.state = 'inactive'; this.onstop?.() }
    }
    vi.stubGlobal('MediaRecorder', FakeRecorder)
    const wrapper = mountInput()
    const mic = wrapper.findAll('button.chat-btn-icon')[1]
    await mic.trigger('click')
    await Promise.resolve()
    expect(getUserMedia).toHaveBeenCalled()
    expect(mic.classes()).toContain('chat-btn-recording')
    wrapper.unmount()
  })
})

describe('ChatInput 技能选择下拉', () => {
  const skills = [
    { id: 'ui_design', name: 'UI 设计', description: 'd1', enabled: true },
    { id: 'code_review', name: '代码审查', description: 'd2', enabled: true },
    { id: 'disabled_one', name: '已禁用', description: 'd3', enabled: false },
  ]

  function stubSkills() {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      json: () => Promise.resolve({ success: true, data: { skills } }),
    }))
  }

  it('默认不注入技能，载荷 skillId 为空', async () => {
    stubSkills()
    const wrapper = mountInput()
    await flushPromises()
    await sendClick(wrapper, '你好')
    expect(wrapper.emitted('send')[0][0].skillId).toBe('')
    wrapper.unmount()
  })

  it('展开下拉后只列出已启用技能，选中后随载荷提交', async () => {
    stubSkills()
    const wrapper = mountInput()
    await flushPromises()
    await wrapper.find('.chat-skill-picker button').trigger('click')
    const items = wrapper.findAll('.chat-skill-item')
    // 首项为「不注入技能」，其余为已启用技能（已禁用项被过滤）
    expect(items).toHaveLength(3)
    expect(wrapper.text()).not.toContain('已禁用')
    await items[1].trigger('click')
    await sendClick(wrapper, '做个页面')
    expect(wrapper.emitted('send')[0][0].skillId).toBe('ui_design')
    expect(wrapper.find('.chat-skill-menu').exists()).toBe(false)
    wrapper.unmount()
  })

  it('选中后按钮高亮，可重新选回不注入', async () => {
    stubSkills()
    const wrapper = mountInput()
    await flushPromises()
    const trigger = wrapper.find('.chat-skill-picker button')
    await trigger.trigger('click')
    await wrapper.findAll('.chat-skill-item')[1].trigger('click')
    expect(trigger.classes()).toContain('chat-btn-active')
    await trigger.trigger('click')
    await wrapper.findAll('.chat-skill-item')[0].trigger('click')
    expect(trigger.classes()).not.toContain('chat-btn-active')
    await sendClick(wrapper, '随便聊聊')
    expect(wrapper.emitted('send')[0][0].skillId).toBe('')
    wrapper.unmount()
  })

  it('点击页面其它区域关闭下拉', async () => {
    stubSkills()
    const wrapper = mountInput()
    await flushPromises()
    await wrapper.find('.chat-skill-picker button').trigger('click')
    expect(wrapper.find('.chat-skill-menu').exists()).toBe(true)
    document.body.click()
    await flushPromises()
    expect(wrapper.find('.chat-skill-menu').exists()).toBe(false)
    wrapper.unmount()
  })

  it('技能接口失败时下拉为空且不影响发送', async () => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('boom')))
    const wrapper = mountInput()
    await flushPromises()
    await wrapper.find('.chat-skill-picker button').trigger('click')
    expect(wrapper.findAll('.chat-skill-item')).toHaveLength(1)
    await sendClick(wrapper, '还能发')
    expect(wrapper.emitted('send')[0][0].skillId).toBe('')
    wrapper.unmount()
  })
})

describe('ChatInput 工作区设置与对话框权限切换', () => {
  function mockConfigApi(initial = {}) {
    const state = { WORKSPACE_DIR: '', EXECUTION_MODE: 'edit', ...initial }
    const writes = []
    routeFetch([
      { match: '/api/management/skills', data: { success: true, data: { skills: [] } } },
      { match: '/api/management/pick-folder', data: { success: true, data: { path: '/tmp/my_project', cancelled: false } } },
      {
        match: '/api/config/',
        data: (u, init) => {
          const key = decodeURIComponent(String(u).split('/api/config/')[1])
          const body = JSON.parse(init.body)
          writes.push({ key, value: body.value })
          state[key] = body.value
          return { success: true, data: { key, new_value: body.value } }
        },
      },
      { match: '/api/config', data: () => ({ success: true, data: { ...state } }) },
    ])
    return { state, writes }
  }

  function mountWithPinia() {
    const pinia = createPinia()
    setActivePinia(pinia)
    return mount(ChatInput, {
      props: { processing: false, hint: '' },
      global: { plugins: [pinia], stubs: { Icon: true } },
    })
  }

  it('选择文件夹后显示目录名并高亮，点击不限制可清除工作区', async () => {
    const { writes } = mockConfigApi()
    const wrapper = mountWithPinia()
    await flushPromises()

    const wsBtn = wrapper.find('.chat-workspace-picker .chat-context-chip')
    expect(wsBtn.text()).toContain('不限制')
    expect(wsBtn.classes()).not.toContain('is-bound')

    // 展开工作区菜单并点「选择文件夹…」
    await wsBtn.trigger('click')
    const pickItem = wrapper.findAll('.chat-workspace-menu .chat-popover-item')[0]
    await pickItem.trigger('click')
    await flushPromises()

    expect(writes).toContainEqual({ key: 'WORKSPACE_DIR', value: '/tmp/my_project' })
    expect(wsBtn.text()).toContain('my_project')
    expect(wsBtn.classes()).toContain('is-bound')

    // 切回不限制
    await wsBtn.trigger('click')
    const clearItem = wrapper.findAll('.chat-workspace-menu .chat-popover-item')[2]
    await clearItem.trigger('click')
    await flushPromises()

    expect(writes).toContainEqual({ key: 'WORKSPACE_DIR', value: '' })
    expect(wsBtn.text()).toContain('不限制')
    expect(wsBtn.classes()).not.toContain('is-bound')
    wrapper.unmount()
  })

  it('手动输入路径通过非阻塞 prompt 弹窗生效', async () => {
    const { writes } = mockConfigApi()
    const wrapper = mountWithPinia()
    await flushPromises()

    await wrapper.find('.chat-workspace-picker .chat-context-chip').trigger('click')
    const manualItem = wrapper.findAll('.chat-workspace-menu .chat-popover-item')[1]
    manualItem.trigger('click')
    await flushPromises()

    expect(dialogState().visible).toBe(true)
    resolveDialog('/Users/demo/repo')
    await flushPromises()

    expect(writes).toContainEqual({ key: 'WORKSPACE_DIR', value: '/Users/demo/repo' })
    expect(wrapper.find('.chat-workspace-picker .chat-context-chip').text()).toContain('repo')
    wrapper.unmount()
  })

  it('对话框权限模式切换实时持久化 EXECUTION_MODE', async () => {
    const { writes } = mockConfigApi({ EXECUTION_MODE: 'edit' })
    const wrapper = mountWithPinia()
    await flushPromises()

    const permBtn = wrapper.find('.chat-perm-picker .chat-context-chip')
    expect(permBtn.text()).toContain('确认')

    await permBtn.trigger('click')
    const items = wrapper.findAll('.chat-perm-menu .chat-popover-item')
    expect(items).toHaveLength(5)
    // 第 1 项为「只读」(plan)
    await items[0].trigger('click')
    await flushPromises()

    expect(writes).toContainEqual({ key: 'EXECUTION_MODE', value: 'plan' })
    expect(permBtn.text()).toContain('只读')
    expect(wrapper.emitted('toast')).toBeTruthy()
    wrapper.unmount()
  })
})
