import { describe, it, expect, afterEach, vi } from 'vitest'
import { pickAudioMimeType, ensureMicAvailable, formatMicError } from './audio.js'

afterEach(() => vi.unstubAllGlobals())

describe('pickAudioMimeType', () => {
  it('选择 WebEngine 支持的第一个类型', () => {
    vi.stubGlobal('MediaRecorder', class {
      static isTypeSupported(t) { return t === 'audio/ogg' }
    })
    expect(pickAudioMimeType()).toBe('audio/ogg')
  })

  it('无支持类型时返回空串（交给浏览器默认）', () => {
    vi.stubGlobal('MediaRecorder', class {
      static isTypeSupported() { return false }
    })
    expect(pickAudioMimeType()).toBe('')
  })

  it('没有 MediaRecorder 时返回空串', () => {
    vi.stubGlobal('MediaRecorder', undefined)
    expect(pickAudioMimeType()).toBe('')
  })
})

describe('ensureMicAvailable & formatMicError', () => {
  it('非安全上下文（mediaDevices 缺失）给出明确提示', () => {
    vi.stubGlobal('navigator', {})
    vi.stubGlobal('window', { isSecureContext: false, location: { hostname: '192.168.1.10' } })
    expect(() => ensureMicAvailable()).toThrow(/192\.168\.1\.10.*不支持录音/)
  })

  it('formatMicError 区分权限拒绝、无设备、被占用与 [object Event]', () => {
    expect(formatMicError({ name: 'NotAllowedError' })).toContain('麦克风权限被拒绝')
    expect(formatMicError({ name: 'NotFoundError' })).toContain('未检测到可用的麦克风设备')
    expect(formatMicError({ name: 'NotReadableError' })).toContain('麦克风正被其他程序占用')
    expect(formatMicError({ message: '[object Event]' })).toBe('语音服务连接失败或麦克风不可用')
  })
})
