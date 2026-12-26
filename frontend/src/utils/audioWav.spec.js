import { describe, it, expect, vi, afterEach } from 'vitest'
import { encodePcm16Wav, blobToWav16k } from './audioWav.js'

function readAscii(view, offset, len) {
  let out = ''
  for (let i = 0; i < len; i++) {
    out += String.fromCharCode(view.getUint8(offset + i))
  }
  return out
}

async function blobToArrayBuffer(blob) {
  if (typeof blob.arrayBuffer === 'function') return await blob.arrayBuffer()
  return await new Response(blob).arrayBuffer()
}

describe('audioWav 工具', () => {
  const origAudioContext = window.AudioContext
  const origWebkitAudioContext = window.webkitAudioContext

  afterEach(() => {
    window.AudioContext = origAudioContext
    window.webkitAudioContext = origWebkitAudioContext
    vi.restoreAllMocks()
  })

  it('encodePcm16Wav 生成合法 RIFF/WAVE/fmt/data 头、正确长度并钳制越界样本', async () => {
    const samples = new Float32Array([2.5, 1.0, 0.0, -1.0, -3.2])
    const wav = encodePcm16Wav(samples, 16000)

    expect(wav).toBeInstanceOf(Blob)
    expect(wav.type).toBe('audio/wav')

    const buf = await blobToArrayBuffer(wav)
    expect(buf.byteLength).toBe(44 + samples.length * 2)

    const view = new DataView(buf)
    expect(readAscii(view, 0, 4)).toBe('RIFF')
    expect(view.getUint32(4, true)).toBe(36 + samples.length * 2)
    expect(readAscii(view, 8, 4)).toBe('WAVE')
    expect(readAscii(view, 12, 4)).toBe('fmt ')
    expect(view.getUint32(16, true)).toBe(16) // PCM chunk size
    expect(view.getUint16(20, true)).toBe(1) // PCM format
    expect(view.getUint16(22, true)).toBe(1) // mono
    expect(view.getUint32(24, true)).toBe(16000) // sample rate
    expect(view.getUint32(28, true)).toBe(32000) // byte rate
    expect(view.getUint16(32, true)).toBe(2) // block align
    expect(view.getUint16(34, true)).toBe(16) // bits per sample
    expect(readAscii(view, 36, 4)).toBe('data')
    expect(view.getUint32(40, true)).toBe(samples.length * 2)

    // 校验越界钳制不溢出
    expect(view.getInt16(44, true)).toBe(0x7fff) // 2.5 -> 1.0
    expect(view.getInt16(46, true)).toBe(0x7fff) // 1.0
    expect(view.getInt16(48, true)).toBe(0)      // 0.0
    expect(view.getInt16(50, true)).toBe(-0x8000) // -1.0
    expect(view.getInt16(52, true)).toBe(-0x8000) // -3.2 -> -1.0
  })

  it('blobToWav16k 在空值、已是 WAV、空 Blob、解码异常时安全降级返回原对象', async () => {
    expect(await blobToWav16k(null)).toBeNull()

    const alreadyWav = new Blob(['RIFF'], { type: 'audio/wav' })
    expect(await blobToWav16k(alreadyWav)).toBe(alreadyWav)

    const closeSpy = vi.fn(async () => {})
    window.AudioContext = class {
      decodeAudioData() {
        return Promise.reject(new Error('bad codec'))
      }
      close = closeSpy
    }

    const emptyWebm = new Blob([], { type: 'audio/webm' })
    expect(await blobToWav16k(emptyWebm)).toBe(emptyWebm)

    const badWebm = new Blob([new Uint8Array([1, 2, 3, 4])], { type: 'audio/webm' })
    expect(await blobToWav16k(badWebm)).toBe(badWebm)
    expect(closeSpy).toHaveBeenCalledTimes(1)
  })

  it('blobToWav16k 将双声道高频音频混音并重采样为 16kHz 单声道 WAV', async () => {
    const closeSpy = vi.fn(async () => {})
    window.AudioContext = class {
      async decodeAudioData() {
        // 48kHz, 6 samples -> 16kHz 应重采样为 2 samples
        const ch0 = new Float32Array([0.4, 0.4, 0.4, 0.4, 0.4, 0.4])
        const ch1 = new Float32Array([0.6, 0.6, 0.6, 0.6, 0.6, 0.6])
        return {
          numberOfChannels: 2,
          length: 6,
          sampleRate: 48000,
          getChannelData: (ch) => (ch === 0 ? ch0 : ch1),
        }
      }
      close = closeSpy
    }

    const src = new Blob([new Uint8Array([9, 8, 7, 6])], { type: 'audio/webm' })
    const out = await blobToWav16k(src, 16000)
    expect(out).not.toBe(src)
    expect(out.type).toBe('audio/wav')

    const buf = await blobToArrayBuffer(out)
    expect(buf.byteLength).toBe(44 + 2 * 2)
    const view = new DataView(buf)
    expect(view.getUint32(24, true)).toBe(16000)
    // (0.4 + 0.6) / 2 = 0.5 -> ~16383
    expect(view.getInt16(44, true)).toBeGreaterThan(16000)
    expect(view.getInt16(44, true)).toBeLessThan(16500)
    expect(closeSpy).toHaveBeenCalledTimes(1)
  })
})
