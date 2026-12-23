import { getApiKey } from '@/api.js'

// 全双工语音 WebSocket 客户端（§138 批次 C）。
// 后端 /stream/pet/voice 收 16kHz 16bit mono PCM，回推 JSON 帧：
//   {state} / {partial_text} / {final_text} / {tts_url} / {action:'interrupt_tts'}
// 麦克风采集用 ScriptProcessor（无需 AudioWorklet 构建配置），并做线性重采样。

const TARGET_SAMPLE_RATE = 16000

export class VoiceClient {
  constructor(options = {}) {
    this._WebSocket = options.WebSocketCtor || (typeof WebSocket !== 'undefined' ? WebSocket : null)
    this._customGetUserMedia = !!options.getUserMedia
    this._getUserMedia = options.getUserMedia || (() =>
      navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true } }))
    this._AudioContext = options.AudioContextCtor || (typeof AudioContext !== 'undefined' ? AudioContext : (typeof webkitAudioContext !== 'undefined' ? webkitAudioContext : null))
    this._host = options.host || null
    this._backendPort = null

    this._ws = null
    this._stream = null
    this._audioCtx = null
    this._source = null
    this._processor = null
    this._silentGain = null
    this._micActive = false

    this.onState = null
    this.onPartial = null
    this.onFinal = null
    this.onTtsUrl = null
    this.onInterrupt = null
    this.onSpeakerRejected = null
    this.onClose = null
    this.onError = null
    this._disconnected = false
  }

  get connected() {
    return !!this._ws && this._ws.readyState === 1
  }

  get micActive() {
    return this._micActive
  }

  async _resolveBackendPort() {
    // 与主会话 WS 一致：后端端口可能因占用自动回退，连语音 WS 前先探测真实端口
    try {
      const resp = await fetch('/backend-port', { signal: AbortSignal.timeout(3000) })
      const data = await resp.json()
      if (data && data.port) this._backendPort = data.port
    } catch { /* 探测失败沿用默认 8080 */ }
  }

  _hostAddr() {
    if (this._host) return this._host
    const hostname = (typeof window !== 'undefined' && window.location.hostname) || 'localhost'
    return hostname + ':' + (this._backendPort || 8080)
  }

  async connect() {
    if (this.connected) return
    if (!this._WebSocket) throw new Error('当前环境不支持 WebSocket')
    if (!this._host) await this._resolveBackendPort()
    const key = typeof getApiKey === 'function' ? (getApiKey() || '') : ''
    const auth = key ? `?api_key=${encodeURIComponent(key)}` : ''
    const isHttps = typeof window !== 'undefined' && window.location && window.location.protocol === 'https:'
    const proto = (!this._host && isHttps) ? 'wss' : 'ws'
    const url = `${proto}://${this._hostAddr()}/stream/pet/voice${auth}`
    this._disconnected = false
    const ws = new this._WebSocket(url)
    this._ws = ws

    await new Promise((resolve, reject) => {
      let settled = false
      const timer = setTimeout(() => {
        if (settled) return
        settled = true
        if (this._ws === ws) this._ws = null
        try { ws.onclose = null; ws.close() } catch {}
        reject(new Error('语音 WS 连接超时'))
      }, 8000)
      ws.onopen = () => {
        if (settled) return
        settled = true
        clearTimeout(timer)
        resolve()
      }
      ws.onerror = (e) => {
        clearTimeout(timer)
        const err = e instanceof Error ? e : new Error('语音服务连接失败（请确认后端运行且已开启实时语音与主人声纹）')
        if (!settled) {
          settled = true
          reject(err)
          return
        }
        try { this.onError?.(err) } catch {}
      }
      ws.onclose = (ev) => {
        clearTimeout(timer)
        this._stopMic()
        if (!settled) {
          settled = true
          const reason = ev?.reason ? `${ev.reason}` : `语音连接被关闭 (code ${ev?.code || 0})`
          reject(new Error(reason))
          return
        }
        try { this.onClose?.() } catch {}
      }
      ws.onmessage = (event) => {
        let data
        try { data = JSON.parse(event.data) } catch { return }
        if (!data || typeof data !== 'object') return
        try {
          if (data.state != null) this.onState?.(data.state)
          if (data.partial_text != null) this.onPartial?.(data.partial_text)
          if (data.final_text != null) this.onFinal?.(data.final_text)
          if (data.tts_url) this.onTtsUrl?.(data.tts_url)
          if (data.action === 'interrupt_tts') this.onInterrupt?.()
          if (data.speaker_rejected != null) this.onSpeakerRejected?.(data.speaker_rejected)
        } catch (e) {
          try { this.onError?.(e) } catch {}
        }
      }
    })
  }

  async startMic() {
    if (this._micActive) return
    if (!this._AudioContext) throw new Error('当前环境不支持 AudioContext')
    if (!this._customGetUserMedia && (typeof navigator === 'undefined' || !navigator.mediaDevices || typeof navigator.mediaDevices.getUserMedia !== 'function')) {
      throw new Error('当前页面不支持麦克风接口，请使用 localhost / 127.0.0.1 或桌面端打开')
    }
    try {
      const stream = await this._getUserMedia()
      if (this._disconnected || !this.connected) {
        try { stream?.getTracks?.().forEach((t) => t.stop()) } catch {}
        return
      }
      this._stream = stream
      const Ctx = this._AudioContext
      let ctx
      try {
        ctx = new Ctx({ sampleRate: TARGET_SAMPLE_RATE })
      } catch {
        // 部分硬件或 WebEngine 不支持指定 16kHz，回退默认采样率后由 toPcm16 重采样
        ctx = new Ctx()
      }
      this._audioCtx = ctx
      if (ctx.state === 'suspended' && typeof ctx.resume === 'function') {
        await ctx.resume()
      }
      if (this._disconnected || !this.connected) {
        this._stopMic()
        return
      }
      this._source = ctx.createMediaStreamSource(this._stream)
      const bufferSize = 1024
      this._processor = ctx.createScriptProcessor(bufferSize, 1, 1)
      const resampleRatio = ctx.sampleRate / TARGET_SAMPLE_RATE
      this._processor.onaudioprocess = (event) => {
        if (!this.connected) return
        const input = event.inputBuffer.getChannelData(0)
        const pcm = toPcm16(input, resampleRatio)
        if (pcm && pcm.byteLength) this.sendPCM(pcm)
      }
      this._silentGain = ctx.createGain()
      this._silentGain.gain.value = 0 // 不把麦克风回放进扬声器，避免啸叫
      this._source.connect(this._processor)
      this._processor.connect(this._silentGain)
      this._silentGain.connect(ctx.destination)
      this._micActive = true
    } catch (err) {
      this._stopMic()
      throw err
    }
  }

  sendPCM(pcm) {
    if (!this.connected) return false
    this._ws.send(pcm)
    return true
  }

  sendCommand(command, extra = {}) {
    if (!this.connected) return false
    this._ws.send(JSON.stringify({ command, ...extra }))
    return true
  }

  _stopMic() {
    try { this._processor && (this._processor.onaudioprocess = null) } catch {}
    try { this._source?.disconnect(); this._processor?.disconnect(); this._silentGain?.disconnect() } catch {}
    try { this._audioCtx?.close() } catch {}
    try { this._stream?.getTracks().forEach((t) => t.stop()) } catch {}
    this._processor = null
    this._source = null
    this._silentGain = null
    this._audioCtx = null
    this._stream = null
    this._micActive = false
  }

  disconnect() {
    this._disconnected = true
    this._stopMic()
    const ws = this._ws
    this._ws = null
    if (ws) {
      ws.onclose = null
      try { ws.close() } catch {}
    }
  }
}

// Float32 (-1..1) → Int16 PCM；ratio>1 时线性抽取到目标采样率
export function toPcm16(input, ratio = 1) {
  if (!input || !input.length) return null
  const outLen = Math.max(1, Math.floor(input.length / ratio))
  const out = new Int16Array(outLen)
  for (let i = 0; i < outLen; i++) {
    const pos = i * ratio
    const lo = Math.floor(pos)
    const hi = Math.min(lo + 1, input.length - 1)
    const frac = pos - lo
    const s = input[lo] * (1 - frac) + input[hi] * frac
    const clamped = Math.max(-1, Math.min(1, s))
    out[i] = clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff
  }
  return out.buffer
}

export default VoiceClient
