import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia } from 'pinia'
import OwnerVoiceSetup from './OwnerVoiceSetup.vue'
import { useSensitiveSetupStore } from '@/stores/sensitiveSetup.js'

vi.mock('@/utils/audioWav.js', () => ({
  blobToWav16k: vi.fn(async (b) => new Blob(['WAV'], { type: 'audio/wav', _orig: b })),
}))

class FakeMediaRecorder {
  static isTypeSupported = vi.fn(() => true)
  static instances = []
  constructor(stream, opts = {}) {
    this.stream = stream
    this.mimeType = opts.mimeType || 'audio/webm'
    this.state = 'inactive'
    this.ondataavailable = null
    this.onstop = null
    FakeMediaRecorder.instances.push(this)
  }
  start() {
    this.state = 'recording'
  }
  stop() {
    if (this.state === 'inactive') return
    this.state = 'inactive'
    if (this.ondataavailable) {
      this.ondataavailable({ data: new Blob(['chunk'], { type: this.mimeType }) })
    }
    if (this.onstop) this.onstop()
  }
}

function makeFakeStream() {
  const stop = vi.fn()
  return {
    stopSpy: stop,
    getTracks: () => [{ stop }],
  }
}

describe('OwnerVoiceSetup 组件', () => {
  let wrapper = null
  let origMediaDevices = null
  let origMediaRecorder = null

  beforeEach(() => {
    vi.useFakeTimers()
    FakeMediaRecorder.instances = []
    origMediaDevices = navigator.mediaDevices
    origMediaRecorder = globalThis.MediaRecorder
    globalThis.MediaRecorder = FakeMediaRecorder
  })

  afterEach(() => {
    if (wrapper) {
      wrapper.unmount()
      wrapper = null
    }
    vi.restoreAllMocks()
    vi.useRealTimers()
    Object.defineProperty(navigator, 'mediaDevices', {
      configurable: true,
      value: origMediaDevices,
    })
    globalThis.MediaRecorder = origMediaRecorder
  })

  function setGetUserMedia(fn) {
    Object.defineProperty(navigator, 'mediaDevices', {
      configurable: true,
      value: { getUserMedia: fn },
    })
  }

  function mountComp(props = {}) {
    const pinia = createPinia()
    wrapper = mount(OwnerVoiceSetup, {
      props: { samples: [null, null, null], ...props },
      global: { plugins: [pinia] },
    })
    return { wrapper, pinia }
  }

  it('麦克风权限拒绝 (NotAllowedError) 与无设备 (NotFoundError) 均给出明确提示并复位状态', async () => {
    const denied = Object.assign(new Error('denied'), { name: 'NotAllowedError' })
    setGetUserMedia(vi.fn().mockRejectedValueOnce(denied))
    const { wrapper: w } = mountComp()

    await w.find('[data-test="owner-record-btn-0"]').trigger('click')
    await flushPromises()
    expect(w.find('[data-test="owner-voice-error"]').text()).toContain('麦克风权限被拒绝')
    expect(w.find('[data-test="owner-record-btn-0"]').text()).toContain('开始录制')

    const notFound = Object.assign(new Error('no mic'), { name: 'NotFoundError' })
    setGetUserMedia(vi.fn().mockRejectedValueOnce(notFound))
    await w.find('[data-test="owner-record-btn-1"]').trigger('click')
    await flushPromises()
    expect(w.find('[data-test="owner-voice-error"]').text()).toContain('未检测到可用麦克风设备')
    expect(w.find('[data-test="owner-record-btn-1"]').text()).toContain('开始录制')
  })

  it('请求麦克风超时后提示错误，且迟到的 getUserMedia 流立即 track.stop() 防止麦克风常亮泄漏', async () => {
    let lateResolve
    setGetUserMedia(vi.fn(() => new Promise((res) => { lateResolve = res })))
    const { wrapper: w } = mountComp()

    await w.find('[data-test="owner-record-btn-0"]').trigger('click')
    expect(w.find('[data-test="owner-record-btn-0"]').text()).toContain('正在请求麦克风')

    await vi.advanceTimersByTimeAsync(8000)
    await flushPromises()
    expect(w.find('[data-test="owner-voice-error"]').text()).toContain('请求麦克风超时')
    expect(w.find('[data-test="owner-record-btn-0"]').text()).toContain('开始录制')

    // 超时后迟到的流到达：必须立刻 stop 所有 track
    const lateStream = makeFakeStream()
    lateResolve(lateStream)
    await flushPromises()
    expect(lateStream.stopSpy).toHaveBeenCalledTimes(1)
  })

  it('录音完成转 WAV 后按槽位发出 update:samples，卸载时清理 timer 与 media tracks', async () => {
    const stream = makeFakeStream()
    setGetUserMedia(vi.fn().mockResolvedValue(stream))
    const { wrapper: w } = mountComp()

    // 开始录制第 2 个槽位 (idx = 1)
    await w.find('[data-test="owner-record-btn-1"]').trigger('click')
    await flushPromises()
    expect(w.find('[data-test="owner-record-btn-1"]').text()).toContain('停止录音')

    await vi.advanceTimersByTimeAsync(500)
    // 再次点击停止录制
    await w.find('[data-test="owner-record-btn-1"]').trigger('click')
    await flushPromises()

    const emitted = w.emitted('update:samples')
    expect(emitted).toBeTruthy()
    const samples = emitted[0][0]
    expect(samples[0]).toBeNull()
    expect(samples[1]).toBeInstanceOf(Blob)
    expect(samples[1].type).toBe('audio/wav')
    expect(samples[2]).toBeNull()
    expect(stream.stopSpy).toHaveBeenCalled()

    // 再次开启录制并在录制中卸载组件，验证 tracks 被清理
    const stream2 = makeFakeStream()
    setGetUserMedia(vi.fn().mockResolvedValue(stream2))
    await w.find('[data-test="owner-record-btn-0"]').trigger('click')
    await flushPromises()
    w.unmount()
    wrapper = null
    expect(stream2.stopSpy).toHaveBeenCalled()
  })

  it('已有主人声纹时可执行测试识别并展示验证结果', async () => {
    const stream = makeFakeStream()
    setGetUserMedia(vi.fn().mockResolvedValue(stream))
    const { wrapper: w, pinia } = mountComp({
      existingOwner: true,
      existingOwnerName: 'Alice',
    })
    const store = useSensitiveSetupStore(pinia)
    const testSpy = vi.spyOn(store, 'testOwnerVoice').mockResolvedValue({
      data: { matched: true, speaker: 'Alice', similarity: 0.91 },
    })

    await w.find('[data-test="owner-test-btn"]').trigger('click')
    await flushPromises()
    await vi.advanceTimersByTimeAsync(3000)
    await flushPromises()

    expect(testSpy).toHaveBeenCalledTimes(1)
    expect(w.find('[data-test="owner-test-result"]').text()).toContain('验证通过（主人：Alice，相似度 91%）')
    expect(stream.stopSpy).toHaveBeenCalled()
  })
})
