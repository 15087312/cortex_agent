import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { resolve } from 'path'
import { readFileSync, existsSync } from 'fs'
import { homedir } from 'os'

// 统一版本读取路径：以根目录 VERSION 文件为单一来源（与后端 cortex/version.py、pyproject.toml 同源）
const __appVersion = readFileSync(resolve(__dirname, '../VERSION'), 'utf-8').trim()
// 统一法律声明读取路径：构建期内置根目录 LEGAL_NOTICE.md，避免 Qt 快启时后端未就绪回退短版
const __legalNoticePath = resolve(__dirname, '../LEGAL_NOTICE.md')
const __legalNotice = existsSync(__legalNoticePath) ? readFileSync(__legalNoticePath, 'utf-8').trim() : ''

function _readUiBridgeSecret() {
  try {
    const p = resolve(homedir(), '.cortex', '.ui-bridge')
    if (existsSync(p)) return readFileSync(p, 'utf-8').trim()
  } catch {}
  return ''
}

function _readBackendPort() {
  try {
    const p = resolve(homedir(), '.cortex', 'backend.port')
    if (existsSync(p)) {
      const n = parseInt(readFileSync(p, 'utf-8').trim(), 10)
      if (Number.isInteger(n) && n >= 1 && n <= 65535) return n
    }
  } catch {}
  return 8080
}

export default defineConfig({
  plugins: [
    vue(),
    {
      name: 'cortex-backend-port',
      configureServer(server) {
        server.middlewares.use('/backend-port', (_req, res) => {
          res.setHeader('Content-Type', 'application/json')
          res.end(JSON.stringify({ port: _readBackendPort() }))
        })
      },
    },
  ],
  resolve: {
    alias: {
      '@': resolve(__dirname, 'src'),
    },
  },
  define: {
    __APP_VERSION__: JSON.stringify(__appVersion),
    __LEGAL_NOTICE__: JSON.stringify(__legalNotice),
  },
  server: {
    port: 5173,
    proxy: {
      // 统一入口：全部指向主架构后端 :8080（api.main:app，含 chat_gateway /stream/*）
      '/api': {
        target: 'http://127.0.0.1:8080',
        changeOrigin: true,
        rewrite: (path) => path.replace(/^\/api/, ''),
        configure: (proxy) => {
          proxy.on('proxyReq', (proxyReq, req) => {
            // 开发代理绝不透传客户端伪造的原生客户端标识，避免普通 HTTP 页面绕过密钥录入边界
            proxyReq.removeHeader('x-cortex-native')
            const rawPath = (req.url || '').split('?')[0]
            if (
              rawPath === '/config/client-session' ||
              rawPath === '/api/config/client-session' ||
              rawPath.startsWith('/setup/sensitive/') ||
              rawPath.startsWith('/api/setup/sensitive/')
            ) {
              const secret = _readUiBridgeSecret()
              if (secret) proxyReq.setHeader('X-Cortex-Bridge', secret)
            }
          })
        },
        router: () => `http://127.0.0.1:${_readBackendPort()}`,
      },
      // /stream 保留前缀：chat_gateway 的 WS 端点是 /stream/ws/{sid}
      '/stream': {
        target: 'ws://127.0.0.1:8080',
        ws: true,
        router: () => `ws://127.0.0.1:${_readBackendPort()}`,
      },
      // /audio 代理：桌宠 TTS 音频播放（防止开发态 404 无声）
      '/audio': {
        target: 'http://127.0.0.1:8080',
        changeOrigin: true,
        router: () => `http://127.0.0.1:${_readBackendPort()}`,
      },
    },
  },
  build: {
    outDir: 'dist',
    assetsDir: 'assets',
  },
})
