/**
 * 将浏览器 MediaRecorder 录制的音频 Blob（webm/opus/mp4 等）直接解码并编码为
 * 16kHz 单声道 16-bit PCM WAV，彻底消除后端对 ffmpeg 的依赖。
 */

function _resampleLinear(input, origSr, targetSr) {
  if (origSr === targetSr || input.length === 0) return input
  const ratio = targetSr / origSr
  const outLen = Math.max(1, Math.round(input.length * ratio))
  const out = new Float32Array(outLen)
  const scale = (input.length - 1) / Math.max(1, outLen - 1)
  for (let i = 0; i < outLen; i++) {
    const pos = i * scale
    const idx = Math.floor(pos)
    const frac = pos - idx
    const a = input[idx] || 0
    const b = input[Math.min(idx + 1, input.length - 1)] || 0
    out[i] = a + (b - a) * frac
  }
  return out
}

export function encodePcm16Wav(samples, sampleRate = 16000) {
  const numSamples = samples.length
  const buffer = new ArrayBuffer(44 + numSamples * 2)
  const view = new DataView(buffer)

  const writeStr = (offset, str) => {
    for (let i = 0; i < str.length; i++) {
      view.setUint8(offset + i, str.charCodeAt(i))
    }
  }

  writeStr(0, 'RIFF')
  view.setUint32(4, 36 + numSamples * 2, true)
  writeStr(8, 'WAVE')
  writeStr(12, 'fmt ')
  view.setUint32(16, 16, true) // PCM chunk size
  view.setUint16(20, 1, true) // PCM format
  view.setUint16(22, 1, true) // mono
  view.setUint32(24, sampleRate, true)
  view.setUint32(28, sampleRate * 2, true) // byte rate
  view.setUint16(32, 2, true) // block align
  view.setUint16(34, 16, true) // bits per sample
  writeStr(36, 'data')
  view.setUint32(40, numSamples * 2, true)

  let offset = 44
  for (let i = 0; i < numSamples; i++) {
    const s = Math.max(-1, Math.min(1, samples[i] || 0))
    view.setInt16(offset, s < 0 ? s * 0x8000 : s * 0x7fff, true)
    offset += 2
  }
  return new Blob([buffer], { type: 'audio/wav' })
}

export async function blobToWav16k(blob, targetSr = 16000) {
  if (!blob) return blob
  if (String(blob.type || '').toLowerCase().includes('wav')) return blob
  const AudioCtx = typeof window !== 'undefined'
    ? (window.AudioContext || window.webkitAudioContext)
    : null
  if (!AudioCtx || typeof blob.arrayBuffer !== 'function') {
    return blob
  }
  let ctx = null
  try {
    const arrayBuf = await blob.arrayBuffer()
    if (!arrayBuf || arrayBuf.byteLength === 0) return blob
    ctx = new AudioCtx()
    const audioBuf = await ctx.decodeAudioData(arrayBuf.slice(0))
    const chCount = Math.max(1, audioBuf.numberOfChannels || 1)
    const length = audioBuf.length
    const mono = new Float32Array(length)
    for (let ch = 0; ch < chCount; ch++) {
      const chData = audioBuf.getChannelData(ch)
      for (let i = 0; i < length; i++) {
        mono[i] += chData[i] / chCount
      }
    }
    const resampled = _resampleLinear(mono, audioBuf.sampleRate || targetSr, targetSr)
    return encodePcm16Wav(resampled, targetSr)
  } catch {
    return blob
  } finally {
    if (ctx && typeof ctx.close === 'function') {
      try { await ctx.close() } catch {}
    }
  }
}
