/** 选择当前浏览器/WebEngine 支持的录音 MIME 类型（QtWebEngine 不一定支持 audio/webm）。 */
export function pickAudioMimeType() {
  if (typeof MediaRecorder === 'undefined') return ''
  const candidates = [
    'audio/webm;codecs=opus',
    'audio/webm',
    'audio/ogg;codecs=opus',
    'audio/ogg',
    'audio/mp4',
  ]
  for (const type of candidates) {
    try {
      if (MediaRecorder.isTypeSupported(type)) return type
    } catch {
      // 某些 WebEngine 没有 isTypeSupported，继续尝试下一个
    }
  }
  return ''
}

/** 检查当前上下文是否支持浏览器麦克风录音（非 localhost/HTTPS 下 mediaDevices 会被禁用）。 */
export function ensureMicAvailable() {
  if (typeof navigator === 'undefined' || !navigator.mediaDevices || typeof navigator.mediaDevices.getUserMedia !== 'function') {
    const host = typeof window !== 'undefined' ? window.location.hostname : ''
    const isSecure = typeof window !== 'undefined' ? window.isSecureContext : true
    if (!isSecure || (host && host !== 'localhost' && host !== '127.0.0.1' && host !== '::1')) {
      throw new Error(`当前地址 (${host || '非安全上下文'}) 不支持录音，请改用 http://localhost 或 http://127.0.0.1 打开`)
    }
    throw new Error('当前浏览器或桌面容器不支持录音接口 (navigator.mediaDevices.getUserMedia 不可用)')
  }
}

/** 将麦克风 / 语音异常转为可读中文提示。 */
export function formatMicError(err) {
  if (!err) return '未知麦克风错误'
  const name = String(err.name || '')
  const msg = String(err.message || (typeof err === 'string' ? err : ''))
  if (name === 'NotAllowedError' || name === 'PermissionDeniedError') {
    return '麦克风权限被拒绝，请在浏览器地址栏或 macOS「系统设置 → 隐私与安全性 → 麦克风」中允许访问'
  }
  if (name === 'NotFoundError' || name === 'DevicesNotFoundError') {
    return '未检测到可用的麦克风设备，请检查音频输入设备连接'
  }
  if (name === 'NotReadableError' || name === 'TrackStartError') {
    return '麦克风正被其他程序占用或硬件读取失败，请关闭占用程序后重试'
  }
  if (name === 'OverconstrainedError') {
    return '麦克风不支持请求的采样率或音频参数'
  }
  if (msg && msg !== '[object Event]') return msg
  return '语音服务连接失败或麦克风不可用'
}
