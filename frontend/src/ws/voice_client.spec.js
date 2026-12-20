import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { VoiceClient, toPcm16 } from './voice_client.js'
import { setApiKey } from '@/api.js'

class FakeWebSocket {
  static instances = []
  constructor(url) {
    this.url = url
    this.readyState = 0
    this.sent = []
    FakeWebSocket.instances.push(this)
  }
  close() { this.readyState = 3 }
  send(data) { this.sent.push(data) }
  _open() { this.readyState = 1; this.onopen?.() }
  _msg(data) { this.onmessage?.({ data: JSON.stringify(data) }) }
  _close() { this.readyState = 3; this.onclose?.() }
}

class FakeAudioContext {
  // 模拟浏览器忽略 sampleRate 请求：始终给 48k，验证客户端自行重采样到 16k
  constructor() { this.sampleRate = 48000; this.destination = {}; this.closed = false }
  createMediaStreamSource() { return { connect() {}, disconnect() {} } }
  createGain() { return { gain: { value: 0 }, connect() {}, disconnect() {} } }
  createScriptProcessor() { return { onaudioprocess: null, connect() {}, disconnect() {} } }
  close() { this.closed = true; return Promise.resolve() }
}

describe('VoiceClient', () => {
  let client

  beforeEach(() => {
    FakeWebSocket.instances = []
    vi.stubGlobal('WebSocket', FakeWebSocket)
    setApiKey('sek')
    client = new VoiceClient({ WebSocketCtor: FakeWebSocket, host: 'localhost:8080' })
  })

  afterEach(() => {
    client.disconnect()
    vi.unstubAllGlobals()
    setApiKey('')
  })

  it('connect 使用 /stream/pet/voice 且带 api_key', async () => {
    const p = client.connect()
    const ws = FakeWebSocket.instances[0]
    expect(ws.url).toBe('ws://localhost:8080/stream/pet/voice?api_key=sek')
    ws._open()
    await p
    expect(client.connected).toBe(true)
  })

  it('分发 state / partial_text / final_text / tts_url / interrupt_tts 帧', async () => {
    const calls = { state: [], partial: [], final: [], url: [], interrupt: 0 }
    client.onState = (v) => calls.state.push(v)
    client.onPartial = (v) => calls.partial.push(v)
    client.onFinal = (v) => calls.final.push(v)
    client.onTtsUrl = (v) => calls.url.push(v)
    client.onInterrupt = () => { calls.interrupt++ }
    const p = client.connect()
    const ws = FakeWebSocket.instances[0]
    ws._open()
    await p
    ws._msg({ state: 'LISTENING' })
    ws._msg({ partial_text: '你好' })
    ws._msg({ final_text: '你好世界' })
    ws._msg({ tts_url: '/audio/pet_tts.wav' })
    ws._msg({ action: 'interrupt_tts' })
    expect(calls).toEqual({
      state: ['LISTENING'], partial: ['你好'], final: ['你好世界'],
      url: ['/audio/pet_tts.wav'], interrupt: 1,
    })
  })

  it('sendCommand 发送 tts_done JSON，sendPCM 发送二进制', async () => {
    const p = client.connect()
    const ws = FakeWebSocket.instances[0]
    ws._open()
    await p
    expect(client.sendCommand('tts_done')).toBe(true)
    expect(JSON.parse(ws.sent[0])).toEqual({ command: 'tts_done' })
    const pcm = new Int16Array([1, 2, 3]).buffer
    expect(client.sendPCM(pcm)).toBe(true)
    expect(ws.sent[1]).toBe(pcm)
  })

  it('startMic 把 48k 浮点帧重采样成 16k Int16 PCM 并发送', async () => {
    let processor
    class Ctx48k extends FakeAudioContext {
      createScriptProcessor() { processor = super.createScriptProcessor(); return processor }
    }
    client = new VoiceClient({
      WebSocketCtor: FakeWebSocket, host: 'localhost:8080',
      AudioContextCtor: Ctx48k,
      getUserMedia: async () => ({ getTracks: () => [{ stop() {} }] }),
    })
    const p = client.connect()
    FakeWebSocket.instances[0]._open()
    await p
    await client.startMic()
    expect(client.micActive).toBe(true)
    const frame = new Float32Array(4800).fill(0.5) // 100ms @48k → 1600 samples @16k
    processor.onaudioprocess({ inputBuffer: { getChannelData: () => frame } })
    const sent = FakeWebSocket.instances[0].sent[0]
    expect(sent).toBeInstanceOf(ArrayBuffer)
    expect(new Int16Array(sent).length).toBe(1600)
  })

  it('disconnect 关闭 WS 并停止麦克风', async () => {
    const p = client.connect()
    const ws = FakeWebSocket.instances[0]
    ws._open()
    await p
    client.disconnect()
    expect(ws.readyState).toBe(3)
    expect(client.connected).toBe(false)
  })

  it('握手阶段被后端 close(1008) 拒绝时 reject 可读错误（非 [object Event]）', async () => {
    const p = client.connect()
    const ws = FakeWebSocket.instances[0]
    ws.onclose?.({ code: 1008, reason: 'Realtime voice disabled' })
    await expect(p).rejects.toThrow('Realtime voice disabled')
  })

  it('AudioContext 不支持 16kHz 时回退默认采样率并 resume suspended 上下文', async () => {
    let resumed = false
    let ctorCalls = 0
    class FallbackCtx extends FakeAudioContext {
      constructor(opts) {
        ctorCalls++
        if (opts && opts.sampleRate === 16000) {
          throw new DOMException('16kHz unsupported', 'NotSupportedError')
        }
        super()
        this.state = 'suspended'
      }
      async resume() { resumed = true; this.state = 'running' }
    }
    client = new VoiceClient({
      WebSocketCtor: FakeWebSocket, host: 'localhost:8080',
      AudioContextCtor: FallbackCtx,
      getUserMedia: async () => ({ getTracks: () => [{ stop() {} }] }),
    })
    const p = client.connect()
    FakeWebSocket.instances[0]._open()
    await p
    await client.startMic()
    expect(ctorCalls).toBe(2)
    expect(resumed).toBe(true)
    expect(client.micActive).toBe(true)
  })
})

describe('toPcm16', () => {
  it('映射 -1/0/1 到 Int16 极值并裁剪越界值', () => {
    const pcm = new Int16Array(toPcm16(new Float32Array([-1, 0, 1, 9])))
    expect(pcm[0]).toBe(-32768)
    expect(pcm[1]).toBe(0)
    expect(pcm[2]).toBe(32767)
    expect(pcm[3]).toBe(32767)
  })
})
