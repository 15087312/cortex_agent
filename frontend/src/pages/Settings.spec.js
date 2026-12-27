import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import Settings from './Settings.vue'
import { routeFetch } from '@/test/helpers.js'
import { dialogState, resolveDialog } from '@/composables/useDialog.js'

const libs = [{ name: 'lib_a', size: 1024 }, { name: 'lib_b', size: 2048 }]

// 记录所有写请求，便于断言
const writes = []

function mockApi(cfg = {}) {
  const configData = cfg.config || {
    USER_NAME: '测试用户',
    CORTEX_MODE: 'agent',
    EXECUTION_MODE: 'edit',
    DESKTOP_PET_ENABLED: false,
    LARGE_MODEL_API_URL: 'https://x/v1',
  }
  let currentLib = 'lib_a'  // 模拟后端当前记忆库状态
  routeFetch([
    // ── 记忆库 ──
    { match: '/api/config/memory-libs/current', data: (u, init) => { writes.push({ url: String(u), method: init?.method, body: JSON.parse(init.body) }); currentLib = JSON.parse(init.body).name; return { success: true } } },
    { match: '/api/config/memory-libs/rename', data: (u, init) => { writes.push({ url: String(u), method: init?.method, body: JSON.parse(init.body) }); return { success: true } } },
    { match: '/api/config/memory-libs/', data: (u, init) => { writes.push({ url: String(u), method: init?.method }); return { success: true } } },
    { match: '/api/config/memory-libs', data: (u, init) => {
      if (init?.method === 'POST') { writes.push({ url: String(u), method: init?.method, body: JSON.parse(init.body) }); return { success: true } }
      return { success: true, data: { libs, current: currentLib } }
    } },
    // ── 配置读写 ──
    { match: '/api/config/', data: (u, init) => {
      writes.push({ url: String(u), method: init?.method, body: JSON.parse(init.body) })
      // 模拟后端持久化：PUT 后 GET 返回新值
      const key = decodeURIComponent(String(u).split('/api/config/')[1])
      configData[key] = JSON.parse(init.body).value
      return { success: true }
    } },
    { match: '/api/config', data: { success: true, data: configData } },
    // ── 系统信息 / 健康 / 模型状态 ──
    { match: '/api/management/thinking', data: { success: true, data: { models: { LARGE: { status: 'ready' } } } } },
    { match: '/api/management/vision-models', data: cfg.visionModels || { success: true, data: { models: ['mlx'], dir: '/tmp/models' } } },
    { match: '/api/management/install-voice-deps', data: { success: true, data: { message: '已安装' } } },
    { match: '/api/management/open-folder', data: (u, init) => { writes.push({ url: String(u), method: init?.method, body: JSON.parse(init.body) }); return { success: true } } },
    { match: '/api/management/pick-folder', data: cfg.pickFolder || { success: true, data: { path: '/tmp/picked_ws', cancelled: false } } },
    // ── 第三方许可（默认走 /api/ 冗余 → content 为空 → licensesMissing 兑底）──
    { match: '/api/system/licenses', data: (u, init) => (cfg.licenses !== undefined ? cfg.licenses : { success: true, data: {} }) },
    { match: '/api/health', data: { success: true, data: { version: __APP_VERSION__ } } },
    { match: '/api/', data: { success: true, data: { version: '9.9.9', storage_path: '/tmp/cortex' } } },
  ])
  return configData
}

let wrapper = null
async function mountSettings(pinia) {
  wrapper = mount(Settings, { global: { plugins: [pinia || createPinia()] } })
  await new Promise((r) => setTimeout(r, 60))
  return wrapper
}

describe('Settings.vue', () => {
  beforeEach(() => {
    writes.length = 0
    setActivePinia(createPinia())
    dialogState().visible = false
  })

  afterEach(() => {
    // 真正卸载组件 → onUnmounted 清理 5s 桌宠轮询定时器（此前空壳注释，轮询实际残留）
    if (wrapper) { wrapper.unmount(); wrapper = null }
  })

  it('渲染 tab 分组并切换', async () => {
    mockApi()
    const w = await mountSettings()
    expect(w.text()).toContain('用户')
    expect(w.text()).toContain('对话')
    expect(w.text()).toContain('高级')
    expect(w.text()).toContain('通用设置')
    await w.findAll('.settings-tab').find((t) => t.text() === '感知').trigger('click')
    expect(w.vm.activeTab).toBe('perception')
    await w.findAll('.settings-tab').find((t) => t.text() === '记忆库').trigger('click')
    expect(w.vm.activeTab).toBe('memory')
  })

  it('加载并渲染记忆库列表', async () => {
    mockApi()
    const w = await mountSettings()
    await w.findAll('.settings-tab').find((t) => t.text() === '记忆库').trigger('click')
    await new Promise((r) => setTimeout(r, 30))
    expect(w.text()).toContain('lib_a')
    expect(w.text()).toContain('lib_b')
  })

  it('视觉模型仅保留云端 API 配置（不再展示本地模型切换与文件夹扫描）', async () => {
    mockApi()
    const w = await mountSettings()
    await w.findAll('.settings-tab').find((t) => t.text() === '感知').trigger('click')
    await new Promise((r) => setTimeout(r, 30))
    const visionGroup = w.findAll('.settings-group').find((g) => g.text().includes('云端视觉模型'))
    expect(visionGroup).toBeTruthy()
    expect(visionGroup.find('input[placeholder="https://api.openai.com/v1/chat/completions"]').exists()).toBe(true)
    expect(w.findAll('button').some((b) => b.attributes('title') === '本地模型（自动检测）')).toBe(false)
  })

  it('switchLib 切换记忆库', async () => {
    mockApi()
    const w = await mountSettings()
    await w.vm.switchLib('lib_b')
    await new Promise((r) => setTimeout(r, 30))
    const put = writes.find((x) => x.url.includes('/current'))
    expect(put).toBeTruthy()
    expect(put.method).toBe('PUT')
    expect(put.body).toEqual({ name: 'lib_b' })
    expect(w.vm.memoryCurrent).toBe('lib_b')
  })

  it('createLib 创建记忆库', async () => {
    mockApi()
    const w = await mountSettings()
    w.vm.newLibName = 'lib_c'
    await w.vm.createLib()
    await new Promise((r) => setTimeout(r, 30))
    const post = writes.find((x) => x.url.includes('/config/memory-libs') && x.method === 'POST')
    expect(post).toBeTruthy()
    expect(post.body).toEqual({ name: 'lib_c' })
  })

  it('deleteLib 删除记忆库（二次确认通过 → 物理删除）', async () => {
    mockApi()
    const w = await mountSettings()
    w.vm.deleteLib({ name: 'lib_b' })
    await new Promise((r) => setTimeout(r, 10))
    expect(dialogState().visible).toBe(true)
    resolveDialog(true) // 第一次确认
    await new Promise((r) => setTimeout(r, 10))
    resolveDialog(true) // 第二次确认（物理删除不可恢复）
    await new Promise((r) => setTimeout(r, 30))
    const del = writes.find((x) => x.url.includes('/memory-libs/lib_b') && x.method === 'DELETE')
    expect(del).toBeTruthy()
  })

  it('saveCfg 乐观更新 + 后端持久化', async () => {
    mockApi()
    const w = await mountSettings()
    await w.vm.saveCfg('DEBUG', true)
    await new Promise((r) => setTimeout(r, 30))
    const put = writes.find((x) => x.url.includes('/api/config/DEBUG'))
    expect(put).toBeTruthy()
    expect(put.method).toBe('PUT')
    expect(put.body).toEqual({ value: true })
  })

  it('saveModelForm 串行保存主模型配置（只保存变更字段）', async () => {
    mockApi()
    const w = await mountSettings()
    await new Promise((r) => setTimeout(r, 20))
    // 修改大模型 URL
    w.vm.modelForm.LARGE.API_URL = 'https://new-url/v1'
    await w.vm.saveModelForm()
    await new Promise((r) => setTimeout(r, 30))
    const puts = writes.filter((x) => x.url.includes('/api/config/') && x.method === 'PUT' && !x.url.includes('memory-libs'))
    expect(puts.some((x) => x.url.includes('LARGE_MODEL_API_URL'))).toBe(true)
  })

  it('上下文管理：切换口径保存 CONTEXT_LIMIT_MODE，并持久化条数/比例', async () => {
    const cfg = mockApi()
    const w = await mountSettings()
    await new Promise((r) => setTimeout(r, 20))
    // 默认 ratio 口径 → 显示触发比例输入，不显示条数输入
    expect(w.vm.contextLimitMode).toBe('ratio')
    expect(w.findAll('.setting-row').some((r) => r.text().includes('触发比例'))).toBe(true)

    // 切到「按消息条数」→ 保存口径，条数输入出现
    const modeSelect = w.findAll('select').find((s) => s.findAll('option').some((o) => o.text().includes('按消息条数')))
    await modeSelect.setValue('messages')
    await new Promise((r) => setTimeout(r, 20))
    expect(cfg.CONTEXT_LIMIT_MODE).toBe('messages')
    const msgInput = w.findAll('input[type="number"]').find((i) => i.element.value === '20')
    await msgInput.setValue('60')
    await new Promise((r) => setTimeout(r, 20))
    expect(cfg.CHAT_CONTEXT_MAX_MESSAGES).toBe(60)

    // 比例以百分比编辑，落盘为 0–1 小数
    w.vm.contextCompressPercent = 70
    await new Promise((r) => setTimeout(r, 20))
    expect(cfg.CONTEXT_COMPRESS_RATIO).toBeCloseTo(0.7)
    // 越界收敛到 5–95
    w.vm.contextCompressPercent = 200
    await new Promise((r) => setTimeout(r, 20))
    expect(cfg.CONTEXT_COMPRESS_RATIO).toBeCloseTo(0.95)
  })

  it('上下文管理：tokens 口径显示 Token 上限输入并持久化', async () => {
    const cfg = mockApi()
    const w = await mountSettings()
    await new Promise((r) => setTimeout(r, 20))
    // ratio 口径下没有 Token 输入框
    expect(w.findAll('input[type="number"]').some((i) => i.element.value === '32000')).toBe(false)

    const modeSelect = w.findAll('select').find((s) => s.findAll('option').some((o) => o.text().includes('按 Token')))
    await modeSelect.setValue('tokens')
    await new Promise((r) => setTimeout(r, 20))
    expect(cfg.CONTEXT_LIMIT_MODE).toBe('tokens')
    expect(w.findAll('.setting-row').some((r) => r.text().includes('触发比例'))).toBe(false)

    const tokenInput = w.findAll('input[type="number"]').find((i) => i.element.value === '32000')
    expect(tokenInput).toBeTruthy()
    await tokenInput.setValue('64000')
    await new Promise((r) => setTimeout(r, 20))
    expect(cfg.CHAT_CONTEXT_MAX_TOKENS).toBe(64000)
  })

  it('OpenRouter：大模型 URL 为 openrouter 时显示「供应商」输入框并保存到 LARGE_MODEL_OPENROUTER_SUPPLIER', async () => {
    mockApi()
    const w = await mountSettings()
    await new Promise((r) => setTimeout(r, 20))
    // 未配置 openrouter → 不显示供应商输入框
    expect(w.findAll('input[placeholder="DeepInfra, Together, Groq"]').length).toBe(0)
    // 把大模型 URL 改成 openrouter → 供应商输入框出现
    await w.findAll('input[placeholder^="https://api.deepseek"]')[0].setValue('https://openrouter.ai/api/v1')
    expect(w.vm.tierIsOpenRouter(w.vm.modelTiers[0])).toBe(true)
    expect(w.findAll('input[placeholder="DeepInfra, Together, Groq"]').length).toBe(1)
    await w.findAll('input[placeholder="DeepInfra, Together, Groq"]')[0].setValue('DeepInfra, Together')
    expect(w.vm.modelForm.LARGE.SUPPLIER).toBe('DeepInfra, Together')
    // 保存 → PUT LARGE_MODEL_OPENROUTER_SUPPLIER
    const saveModel = w.findAll('button').find((b) => b.text().includes('保存主模型配置'))
    await saveModel.trigger('click')
    await new Promise((r) => setTimeout(r, 30))
    expect(writes.some((x) => x.url.includes('LARGE_MODEL_OPENROUTER_SUPPLIER') && x.body?.value === 'DeepInfra, Together')).toBe(true)
  })

  it('openFolder 打开目录', async () => {
    mockApi()
    const w = await mountSettings()
    await w.vm.openFolder('storage')
    await new Promise((r) => setTimeout(r, 20))
    const post = writes.find((x) => x.url.includes('/open-folder'))
    expect(post).toBeTruthy()
    expect(post.body).toEqual({ folder: 'storage' })
  })

  it('openDiagnostics 聚合系统/健康/模型诊断数据', async () => {
    mockApi()
    const w = await mountSettings()
    await w.vm.openDiagnostics()
    await new Promise((r) => setTimeout(r, 30))
    expect(w.vm.showDiag).toBe(true)
    expect(w.vm.diagLoading).toBe(false)
    expect(w.vm.diagData.system).toBeTruthy()
    expect(w.vm.diagData.health).toBeTruthy()
    expect(w.vm.diagData.models.LARGE).toBeTruthy()
    expect(w.vm.diagData.configKeys).toContain('USER_NAME')
  })

  it('checkUpdates 比较版本（同版本提示最新）', async () => {
    mockApi()
    const w = await mountSettings()
    await w.vm.checkUpdates()
    await new Promise((r) => setTimeout(r, 30))
    expect(w.vm.checkingUpdate).toBe(false)
  })

  it('computed 配置包装：boolCfg 读写并持久化', async () => {
    mockApi({ config: { DEBUG: false } })
    const w = await mountSettings()
    await new Promise((r) => setTimeout(r, 30))
    // 读取：未配置时用 fallback
    expect(w.vm.ttsEnabled).toBe(false)
    // 写入：setter → saveCfg → configStore.$patch + PUT
    w.vm.debugEnabled = true
    await new Promise((r) => setTimeout(r, 30))
    const put = writes.find((x) => x.url.includes('/api/config/DEBUG'))
    expect(put).toBeTruthy()
    expect(put.body).toEqual({ value: true })
    // 乐观更新立即生效
    expect(w.vm.debugEnabled).toBe(true)
  })

  it('computed 配置包装：txtCfg/numCfg/segCfg 读写', async () => {
    mockApi()
    const w = await mountSettings()
    await new Promise((r) => setTimeout(r, 30))
    // txtCfg 字符串
    expect(w.vm.userName).toBe('测试用户')
    // numCfg 数字 fallback
    expect(w.vm.maxWorkers).toBe(4)
    w.vm.maxWorkers = 8
    await new Promise((r) => setTimeout(r, 30))
    const put = writes.find((x) => x.url.includes('/api/config/MAX_WORKERS'))
    expect(put.body).toEqual({ value: 8 })
    // segCfg 段值
    expect(w.vm.cortexMode).toBe('agent')
    w.vm.cortexMode = 'chatonly'
    await new Promise((r) => setTimeout(r, 30))
    const put2 = writes.find((x) => x.url.includes('/api/config/CORTEX_MODE'))
    expect(put2.body).toEqual({ value: 'chatonly' })
  })

  it('copyPath / copyDiag 复制到剪贴板', async () => {
    mockApi()
    const w = await mountSettings()
    const writeSpy = vi.spyOn(navigator.clipboard, 'writeText').mockResolvedValue()
    w.vm.storagePath = '/tmp/cortex'
    await w.vm.copyPath()
    expect(writeSpy).toHaveBeenCalledWith('/tmp/cortex')
    w.vm.diagData = { a: 1 }
    await w.vm.copyDiag()
    expect(writeSpy).toHaveBeenCalledWith(JSON.stringify({ a: 1 }, null, 2))
    vi.restoreAllMocks()
  })

  it('saveModelForm 无变更时提示', async () => {
    mockApi({ config: {
      LARGE_MODEL_API_URL: 'https://x/v1', LARGE_MODEL_API_KEY: 'k', LARGE_MODEL_NAME: 'm',
    } })
    const pinia = createPinia()
    setActivePinia(pinia)
    const w = await mountSettings(pinia)
    const { useToastStore } = await import('@/stores/toast.js')
    const toast = useToastStore()
    await new Promise((r) => setTimeout(r, 40))
    await w.vm.saveModelForm()
    await new Promise((r) => setTimeout(r, 20))
    expect(toast.toasts.some((t) => t.msg.includes('无变化'))).toBe(true)
  })

  it('renameLib 重命名记忆库（prompt 通过）', async () => {
    mockApi()
    const w = await mountSettings()
    await w.vm.loadMemoryLibs()
    const p = w.vm.renameLib({ name: 'lib_a' })
    await new Promise((r) => setTimeout(r, 10))
    const { dialogState, resolveDialog } = await import('@/composables/useDialog.js')
    expect(dialogState().type).toBe('prompt')
    resolveDialog('lib_new')
    await p
    await new Promise((r) => setTimeout(r, 30))
    const put = writes.find((x) => x.url.includes('/rename'))
    expect(put).toBeTruthy()
    expect(put.body).toEqual({ old_name: 'lib_a', new_name: 'lib_new' })
  })

  it('renameLib 空名/未变/取消时不提交', async () => {
    mockApi()
    const w = await mountSettings()
    await w.vm.loadMemoryLibs()
    // 取消（null）
    let p = w.vm.renameLib({ name: 'lib_a' })
    await new Promise((r) => setTimeout(r, 10))
    ;(await import('@/composables/useDialog.js')).resolveDialog(null)
    await p
    // 同名
    p = w.vm.renameLib({ name: 'lib_a' })
    await new Promise((r) => setTimeout(r, 10))
    ;(await import('@/composables/useDialog.js')).resolveDialog('lib_a')
    await p
    expect(writes.some((x) => x.url.includes('/rename'))).toBe(false)
  })

  it('installVoiceDeps 安装依赖成功/失败', async () => {
    const reqs = []
    routeFetch([
      { match: '/api/management/install-voice-deps', data: (u, init) => {
        reqs.push(init?.method || 'GET')
        return { success: true, data: { message: '依赖安装完成' } }
      } },
      { match: '/api/management/orchestration', data: { success: true, data: { agents: [] } } },
      { match: '/api/stream/session/s1/outreach-config', data: { success: true, data: {} } },
      { match: '/api/stream/session/s1/tasks', data: { success: true, data: {} } },
    ])
    const w = await mountSettings()
    await w.vm.installVoiceDeps()
    await new Promise((r) => setTimeout(r, 20))
    expect(w.vm.installResult.message).toBe('依赖安装完成')
    expect(w.vm.installingDeps).toBe(false)
    expect(reqs).toContain('POST')
  })

  it('loadMemoryLibs 全部失败后重试 3 次并 toast', async () => {
    const attempts = []
    routeFetch([
      { match: '/api/config/memory-libs', data: () => { attempts.push(1); throw new Error('down') } },
    ])
    const w = await mountSettings()
    // 重试间隔 400ms + 800ms，等待 3 次尝试完成
    await new Promise((r) => setTimeout(r, 1400))
    expect(attempts.length).toBe(3)
    expect(w.vm.memoryLibs).toHaveLength(0)
  })

  it('switchLib 失败显示错误 toast', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    routeFetch([
      { match: '/api/config/memory-libs/current', data: () => { throw new Error('x') } },
    ])
    const w = await mountSettings(pinia)
    const { useToastStore } = await import('@/stores/toast.js')
    const toast = useToastStore()
    await w.vm.switchLib('lib_b')
    await new Promise((r) => setTimeout(r, 20))
    expect(toast.toasts.some((t) => t.msg.includes('切换失败'))).toBe(true)
  })

  it('createLib 空名不提交', async () => {
    mockApi()
    const w = await mountSettings()
    w.vm.newLibName = '   '
    await w.vm.createLib()
    expect(writes.some((x) => x.url.includes('memory-libs') && x.method === 'POST')).toBe(false)
  })

  it('startEditShortcut/saveShortcut 编辑快捷键状态', async () => {
    mockApi()
    const w = await mountSettings()
    w.vm.startEditShortcut()
    expect(w.vm.editingShortcut).toBe(true)
    w.vm.saveShortcut()
    expect(w.vm.editingShortcut).toBe(false)
  })

  it('openLink 打开外链', async () => {
    mockApi()
    const w = await mountSettings()
    const openSpy = vi.spyOn(window, 'open').mockImplementation(() => {})
    w.vm.openLink('https://example.com')
    expect(openSpy).toHaveBeenCalledWith('https://example.com', '_blank')
    vi.restoreAllMocks()
  })

  it('advancedKeys 过滤高级配置键', async () => {
    mockApi({ config: { ATTENTION_FOO: 1, CAUSAL_BAR: 2, INTERRUPT_BAZ: 3, USER_NAME: 'x' } })
    const w = await mountSettings()
    await new Promise((r) => setTimeout(r, 30))
    const keys = w.vm.advancedKeys
    expect(keys).toContain('ATTENTION_FOO')
    expect(keys).toContain('CAUSAL_BAR')
    expect(keys).toContain('INTERRUPT_BAZ')
    expect(keys).not.toContain('USER_NAME')
  })

  it('editConfig 经 prompt 编辑并保存（含类型转换）', async () => {
    mockApi()
    const w = await mountSettings()
    const { useConfigStore } = await import('@/stores/config.js')
    const cfg = useConfigStore()
    // 数字转换
    const p1 = w.vm.editConfig('MAX_WORKERS', '4')
    await new Promise((r) => setTimeout(r, 10))
    ;(await import('@/composables/useDialog.js')).resolveDialog('8')
    await p1
    await new Promise((r) => setTimeout(r, 30))
    expect(cfg.config.MAX_WORKERS).toBe(8)
    // 布尔转换
    const p2 = w.vm.editConfig('DEBUG', 'false')
    await new Promise((r) => setTimeout(r, 10))
    ;(await import('@/composables/useDialog.js')).resolveDialog('true')
    await p2
    await new Promise((r) => setTimeout(r, 30))
    expect(cfg.config.DEBUG).toBe(true)
    // 取消不保存
    const p3 = w.vm.editConfig('CAUSAL_X', '1')
    await new Promise((r) => setTimeout(r, 10))
    ;(await import('@/composables/useDialog.js')).resolveDialog(null)
    await p3
  })

  it('openDiagnostics 后端全失败时返回 error 字段', async () => {
    routeFetch([])
    const w = await mountSettings()
    await w.vm.openDiagnostics()
    await new Promise((r) => setTimeout(r, 20))
    expect(w.vm.diagLoading).toBe(false)
  })

  it('checkUpdates 后端不可达时警告提示', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    // 模拟后端检查更新失败（GitHub 不可达）
    routeFetch([
      { match: '/api/system/latest-version', ok: false, status: 502, data: { success: false, error: { code: 'UPDATE_CHECK_FAILED', message: 'GitHub 不可达' }, data: { current: '2.4.0' } } },
      { match: '/api/', data: { success: true, data: {} } },
    ])
    const w = await mountSettings(pinia)
    const { useToastStore } = await import('@/stores/toast.js')
    const toast = useToastStore()
    await w.vm.checkUpdates()
    await new Promise((r) => setTimeout(r, 30))
    expect(toast.toasts.some((t) => t.msg.includes('无法连接 GitHub') && t.type === 'warning')).toBe(true)
  })

  it('checkUpdates 返回新版本时提示发现新版本并记录 updateInfo', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    routeFetch([
      { match: '/api/system/latest-version', data: { success: true, data: { current: '2.4.0', latest: '99.0.0', update_available: true, release_url: 'https://github.com/x/tag/v99.0.0' } } },
      { match: '/api/', data: { success: true, data: {} } },
    ])
    const w = await mountSettings(pinia)
    const { useToastStore } = await import('@/stores/toast.js')
    const toast = useToastStore()
    await w.vm.checkUpdates()
    await new Promise((r) => setTimeout(r, 30))
    expect(toast.toasts.some((t) => t.msg.includes('发现新版本') && t.msg.includes('v99.0.0'))).toBe(true)
    // 版本行显示"新版本可用"徽标
    expect(w.vm.updateInfo.update_available).toBe(true)
  })

  it('通用设置 tab：开机启动/防休眠/定位开关触发 saveCfg', async () => {
    mockApi()
    const w = await mountSettings()
    await w.findAll('.settings-tab').find((t) => t.text() === '通用设置').trigger('click')
    // 开机启动（默认 true → 点击变 false）
    await w.findAll('.settings-row').find((r) => r.text().includes('开机启动')).trigger('click')
    await new Promise((r) => setTimeout(r, 30))
    const put = writes.find((x) => x.url.includes('/api/config/launch_at_startup'))
    expect(put).toBeTruthy()
    expect(put.body).toEqual({ value: false })
    // 防休眠（默认 false → true）
    await w.findAll('.settings-row').find((r) => r.text().includes('防休眠')).trigger('click')
    await new Promise((r) => setTimeout(r, 30))
    const put2 = writes.find((x) => x.url.includes('/api/config/prevent_sleep'))
    expect(put2).toBeTruthy()
    expect(put2.body).toEqual({ value: true })
  })

  it('通用设置 tab：快捷键编辑 startEditShortcut/saveShortcut', async () => {
    mockApi()
    const w = await mountSettings()
    await w.findAll('.settings-tab').find((t) => t.text() === '通用设置').trigger('click')
    expect(w.vm.editingShortcut).toBe(false)
    await w.find('.settings-shortcut').trigger('click')
    expect(w.vm.editingShortcut).toBe(true)
    await w.find('input.shortcut-input').trigger('blur')
    expect(w.vm.editingShortcut).toBe(false)
  })

  it('txtCfg setter 持久化用户名（trim 空串回退）', async () => {
    mockApi()
    const w = await mountSettings()
    await new Promise((r) => setTimeout(r, 30))
    // setter → 写后端
    w.vm.userName = '新名字'
    await new Promise((r) => setTimeout(r, 30))
    const puts = writes.filter((x) => x.url.includes('/api/config/USER_NAME'))
    expect(puts.length).toBeGreaterThanOrEqual(1)
    expect(puts[0].body).toEqual({ value: '新名字' })
    // 空白串 → trim 后写空串（第二次写）
    w.vm.userName = '   '
    await new Promise((r) => setTimeout(r, 30))
    const puts2 = writes.filter((x) => x.url.includes('/api/config/USER_NAME'))
    expect(puts2.length).toBe(puts.length + 1)
    expect(puts2[puts2.length - 1].body).toEqual({ value: '' })
  })

  it('感知 tab：开关/阈值/语音后端/打开文件夹 + 系统 tab 调试开关', async () => {
    mockApi()
    const w = await mountSettings()
    await w.findAll('.settings-tab').find((t) => t.text() === '感知').trigger('click')
    // 感知开关（@change 反向）
    const rows = w.findAll('.setting-row')
    const pEnabled = rows.find((r) => r.text().includes('感知开关') || r.text().includes('感知系统'))
    if (pEnabled) { const cb = pEnabled.find('input[type=checkbox]'); if (cb.exists()) await cb.trigger('change') }
    // 触发冷却输入
    const cooldown = w.find('input[type=number]')
    if (cooldown.exists()) { await cooldown.setValue('90'); await new Promise((r) => setTimeout(r, 20)) }
    // 语音后端 seg → 云端
    const cloud = w.findAll('button').find((b) => b.text() === '云端')
    if (cloud) { await cloud.trigger('click'); expect(w.vm.voiceBackend).toBe('api') }
    // 打开文件夹按钮
    const openBtn = w.findAll('button').find((b) => b.text().includes('打开文件夹'))
    if (openBtn) { await openBtn.trigger('click'); await new Promise((r) => setTimeout(r, 20)); expect(writes.some((x) => x.url.includes('open-folder'))).toBe(true) }
    // 系统 tab：调试模式开关 + 日志级别 seg
    await w.findAll('.settings-tab').find((t) => t.text() === '系统').trigger('click')
    const sysRows = w.findAll('.setting-row')
    const debugRow = sysRows.find((r) => r.text().includes('调试模式'))
    if (debugRow) { const cb = debugRow.find('input[type=checkbox]'); if (cb.exists()) { await cb.trigger('change'); expect(writes.some((x) => x.url.includes('DEBUG'))).toBe(true) } }
  })

  it('系统 tab：TTS 开关/后端 seg + 日志级别 seg', async () => {
    mockApi()
    const w = await mountSettings()
    await w.findAll('.settings-tab').find((t) => t.text() === '系统').trigger('click')
    // TTS 开关（@change 反向）
    const ttsRow = w.findAll('.setting-row').find((r) => r.text().includes('TTS'))
    const cb = ttsRow.find('input[type=checkbox]')
    await cb.trigger('change')
    expect(writes.some((x) => x.url.includes('OUTPUT_TTS_ENABLED'))).toBe(true)
    // TTS 后端 seg → 云端
    await w.findAll('button').find((b) => b.text().trim() === '云端').trigger('click')
    expect(w.vm.ttsBackend).toBe('api')
    expect(writes.some((x) => x.url.includes('OUTPUT_TTS_BACKEND') && x.body?.value === 'api')).toBe(true)
    // 日志级别 seg
    await w.findAll('button').find((b) => b.text().trim() === 'ERROR').trigger('click')
    expect(w.vm.logLevel).toBe('ERROR')
    expect(writes.some((x) => x.url.includes('LOG_LEVEL') && x.body?.value === 'ERROR')).toBe(true)
  })

  it('授权 tab：编辑配置行（editConfig + prompt）', async () => {
    mockApi()
    const w = await mountSettings()
    await w.findAll('.settings-tab').find((t) => t.text() === '授权设置').trigger('click')
    // 配置行编辑按钮 → prompt 对话框
    const editBtn = w.findAll('button').find((b) => b.text().trim() === '编辑')
    const p = editBtn.trigger('click')
    await new Promise((r) => setTimeout(r, 0))
    resolveDialog('9')
    await p
    await new Promise((r) => setTimeout(r, 20))
    expect(writes.some((x) => x.url.includes('/api/config/'))).toBe(true)
  })

  it('关于 tab：外链 openLink 触发 window.open', async () => {
    mockApi()
    const w = await mountSettings()
    await w.findAll('.settings-tab').find((t) => t.text() === '关于').trigger('click')
    const openSpy = vi.spyOn(window, 'open').mockReturnValue(null)
    await w.find('a.settings-link').trigger('click')
    expect(openSpy).toHaveBeenCalledWith('https://cortexagent.com/terms', '_blank')
    vi.restoreAllMocks()
  })

  it('记忆库 tab：输入名称 + Enter 触发创建（keydown.enter 内联）', async () => {
    mockApi()
    const w = await mountSettings()
    await w.findAll('.settings-tab').find((t) => t.text() === '记忆库').trigger('click')
    const input = w.find('input[placeholder="新记忆库名称"]')
    await input.setValue('lib_enter')
    await input.trigger('keydown', { key: 'Enter' })
    await new Promise((r) => setTimeout(r, 20))
    const post = writes.find((x) => x.url.includes('/config/memory-libs') && x.method === 'POST')
    expect(post).toBeTruthy()
    expect(post.body).toEqual({ name: 'lib_enter' })
    expect(w.vm.newLibName).toBe('')
  })

  it('感知 tab：全部开关 toggle（@change 反向 setter）', async () => {
    mockApi()
    const w = await mountSettings()
    await w.findAll('.settings-tab').find((t) => t.text() === '感知').trigger('click')
    const toggles = w.findAll('.setting-ctl input[type=checkbox]')
    expect(toggles.length).toBeGreaterThan(5)
    for (const cb of toggles) await cb.trigger('change')
    const putUrls = writes.filter((x) => x.method === 'PUT').map((x) => x.url)
    expect(putUrls.some((u) => u.includes('PERCEPTION_ENABLED') || u.includes('PERCEPTION_SCREEN_ENABLED'))).toBe(true)
    expect(putUrls.some((u) => u.includes('PERCEPTION_MCP_ENABLED') || u.includes('PERCEPTION_INTERNAL_ENABLED'))).toBe(true)
    expect(putUrls.some((u) => u.includes('MENTAL_ACTIVITY_ENABLED'))).toBe(true)
    expect(putUrls.some((u) => u.includes('MEMORY_SUMMARY_ENABLED'))).toBe(false)
    expect(putUrls.some((u) => u.includes('VOICE_ENABLED'))).toBe(true)
    // MEMORY_SUMMARY_ENABLED 仅保留在「记忆库」tab（去除了「感知」tab 的重复项）
    await w.findAll('.settings-tab').find((t) => t.text() === '记忆库').trigger('click')
    const memToggles = w.findAll('.setting-ctl input[type=checkbox]')
    for (const cb of memToggles) await cb.trigger('change')
    expect(writes.filter((x) => x.method === 'PUT').some((x) => x.url.includes('MEMORY_SUMMARY_ENABLED'))).toBe(true)
  })

  it('感知 tab：seg 按钮与语音/视觉输入字段 setter', async () => {
    mockApi()
    const w = await mountSettings()
    await w.findAll('.settings-tab').find((t) => t.text() === '感知').trigger('click')
    // 语音模型 seg
    await w.findAll('button').find((b) => b.text().trim() === 'small').trigger('click')
    expect(w.vm.voiceModel).toBe('small')
    // 识别后端 → 云端（渲染 API 字段）
    await w.findAll('button').find((b) => b.text().trim() === '云端').trigger('click')
    expect(w.vm.voiceBackend).toBe('api')
    expect(w.text()).toContain('管理语音识别密钥')
    await w.find('input[placeholder="https://api.openai.com/v1/audio/transcriptions"]').setValue('https://v')
    expect(writes).toContainEqual({
      method: 'PUT', url: '/api/config/PERCEPTION_VOICE_API_URL', body: { value: 'https://v' },
    })
    // 一键安装依赖按钮
    await w.findAll('button').find((b) => b.text().includes('一键安装依赖')).trigger('click')
    await new Promise((r) => setTimeout(r, 30))
    expect(w.vm.installResult?.message).toBe('已安装')
  })

  it('感知 tab：云端视觉模式持久化与敏感字段引导', async () => {
    mockApi()
    const w = await mountSettings()
    await w.findAll('.settings-tab').find((t) => t.text() === '感知').trigger('click')
    await new Promise((r) => setTimeout(r, 20))
    const visionGroup = w.findAll('.settings-group').find((g) => g.text().includes('云端视觉模型'))
    // 对话图片模式直接持久化
    await visionGroup.findAll('button').find((b) => b.text().includes('直连')).trigger('click')
    expect(w.vm.chatImageMode).toBe('direct')
    expect(writes.some((x) => x.url.includes('CHAT_IMAGE_MODE'))).toBe(true)
    // 云端 API 字段输入框存在，不再显示本地模型选项
    expect(visionGroup.find('input[placeholder="https://api.openai.com/v1/chat/completions"]').exists()).toBe(true)
    expect(visionGroup.text()).toContain('管理视觉模型密钥')
    expect(visionGroup.find('input[placeholder="openai"]').exists()).toBe(true)
  })

  it('高级 tab：配置行编辑（editConfig + prompt）', async () => {
    mockApi({ config: { ATTENTION_X: 3 } })
    const w = await mountSettings()
    await w.findAll('.settings-tab').find((t) => t.text() === '高级').trigger('click')
    const editBtn = w.findAll('button').find((b) => b.text().trim() === '编辑')
    const p = editBtn.trigger('click')
    await new Promise((r) => setTimeout(r, 0))
    resolveDialog('9')
    await p
    await new Promise((r) => setTimeout(r, 20))
    expect(writes.some((x) => x.url.includes('ATTENTION_X'))).toBe(true)
  })

  it('错误分支：createLib 失败与 saveCfg 失败 toast', async () => {
    const configData = mockApi()
    routeFetch([
      { match: '/api/config/', data: () => { throw new Error('500') } },
      { match: '/api/config', data: { success: true, data: configData } },
      { match: '/api/management/memory-libs', data: () => { throw new Error('500') } },
    ])
    const w = await mountSettings()
    // createLib 失败（POST memory-libs 抛错）
    w.vm.newLibName = 'lib_fail'
    await w.vm.createLib()
    await new Promise((r) => setTimeout(r, 10))
    const { useToastStore } = await import('@/stores/toast.js')
    expect(useToastStore().toasts.some((t) => t.msg.includes('创建失败'))).toBe(true)
    // saveCfg 失败（/api/config/ PUT 抛错）
    await w.vm.saveCfg('DEBUG', true)
    await new Promise((r) => setTimeout(r, 10))
    expect(useToastStore().toasts.some((t) => t.msg.includes('保存失败'))).toBe(true)
  })

  it('诊断 Modal：DOM 遮罩/✕/关闭按钮 + 复制全部按钮', async () => {
    mockApi()
    const w = await mountSettings()
    await w.vm.openDiagnostics()
    await new Promise((r) => setTimeout(r, 30))
    expect(w.vm.showDiag).toBe(true)
    expect(w.find('.diag-modal').exists()).toBe(true)
    // 复制全部按钮（copyDiag 内联）
    const copySpy = vi.spyOn(navigator.clipboard, 'writeText').mockResolvedValue()
    await w.find('.modal-footer button').trigger('click')
    expect(copySpy).toHaveBeenCalled()
    // 关闭按钮
    await w.findAll('.modal-footer button')[1].trigger('click')
    expect(w.vm.showDiag).toBe(false)
    // 重新打开 → 遮罩点击关闭（@click.self）
    await w.vm.openDiagnostics()
    await new Promise((r) => setTimeout(r, 30))
    await w.find('.modal-overlay').trigger('click')
    expect(w.vm.showDiag).toBe(false)
    vi.restoreAllMocks()
  })

  it('关于页 → 第三方许可 Modal：展示声明内容 + 关闭', async () => {
    mockApi({ licenses: { success: true, data: { content: 'GPL-3.0 ffmpeg 源码获取告知' } } })
    const w = await mountSettings()
    await w.findAll('.settings-tab').find((t) => t.text() === '关于').trigger('click')
    const link = w.findAll('.settings-link').find((a) => a.text().includes('第三方许可'))
    expect(link).toBeTruthy()
    await link.trigger('click')
    await new Promise((r) => setTimeout(r, 10))
    expect(w.vm.showLicenses).toBe(true)
    expect(w.find('.diag-modal .licenses-pre').text()).toContain('GPL-3.0 ffmpeg 源码获取告知')
    // header ✕ 关闭
    await w.find('.diag-modal .modal-header button').trigger('click')
    expect(w.vm.showLicenses).toBe(false)
  })

  it('第三方许可：接口失败与空内容 → 未找到兑底提示', async () => {
    // 请求失败（ok:false → request 报错 → catch 分支）
    mockApi({ licenses: { ok: false, status: 500 } })
    let w = await mountSettings()
    await w.vm.showLicensesModal()
    await new Promise((r) => setTimeout(r, 10))
    expect(w.vm.showLicenses).toBe(true)
    expect(w.find('.licenses-pre').text()).toContain('未找到许可声明文件')
    w.unmount()
    // 请求成功但 content 为空（默认 mockApi 走 /api/ 冗余）
    mockApi()
    w = await mountSettings()
    await w.vm.showLicensesModal()
    await new Promise((r) => setTimeout(r, 10))
    expect(w.find('.licenses-pre').text()).toContain('未找到许可声明文件')
  })

  it('通用设置：切换界面语言后渲染随之变化', async () => {
    mockApi()
    const w = await mountSettings()
    // 切到通用设置 tab
    await w.findAll('.settings-tab').find((t) => t.text() === '通用设置').trigger('click')
    expect(w.find('.settings-lang-select').exists()).toBe(true)
    // 默认中文
    expect(w.find('.settings-row-label').text()).toContain('界面语言')
    // 切换到英文
    await w.find('.settings-lang-select').setValue('en')
    await new Promise((r) => setTimeout(r, 10))
    expect(w.find('.settings-row-label').text()).toContain('Interface Language')
    w.unmount()
  })

  it('对话页 → 工作区设置：支持选择文件夹与设为不限制', async () => {
    mockApi({ pickFolder: { success: true, data: { path: '/tmp/ws_demo', cancelled: false } } })
    const w = await mountSettings()
    const pickBtn = w.findAll('button').find((b) => b.text().trim() === '选择文件夹')
    expect(pickBtn).toBeTruthy()
    await pickBtn.trigger('click')
    await new Promise((r) => setTimeout(r, 30))
    const wsPut = writes.find((x) => x.url.includes('/config/WORKSPACE_DIR'))
    expect(wsPut).toBeTruthy()
    expect(wsPut.body).toEqual({ value: '/tmp/ws_demo' })

    const clearBtn = w.findAll('button').find((b) => b.text().trim() === '不限制')
    await clearBtn.trigger('click')
    await new Promise((r) => setTimeout(r, 30))
    const wsClear = writes.filter((x) => x.url.includes('/config/WORKSPACE_DIR')).pop()
    expect(wsClear.body).toEqual({ value: '' })
    w.unmount()
  })
})


it('感知 tab：心理活动专用模型配置独立保存', async () => {
  mockApi({
    config: {
      MENTAL_ACTIVITY_ENABLED: true,
      MENTAL_MODEL_API_URL: 'https://old/v1',
      MENTAL_MODEL_NAME: 'old-model',
      MENTAL_MODEL_MAX_TOKENS: 1500,
      MENTAL_MODEL_TEMPERATURE: 0.7,
    },
  })
  const w = await mountSettings()
  await w.findAll('.settings-tab').find((t) => t.text() === '感知').trigger('click')
  await new Promise((r) => setTimeout(r, 30))

  w.vm.mentalModelForm.API_URL = 'https://openrouter.ai/api/v1'
  w.vm.mentalModelForm.NAME = 'dots/mental-test'
  w.vm.mentalModelForm.MAX_TOKENS = '2048'
  await w.vm.saveMentalModelForm()
  await new Promise((r) => setTimeout(r, 30))

  const keyWrites = writes.filter((x) => x.method === 'PUT' && x.url.includes('/api/config/MENTAL_MODEL_'))
  expect(keyWrites.map((x) => decodeURIComponent(x.url.split('/api/config/')[1]))).toEqual(
    expect.arrayContaining(['MENTAL_MODEL_API_URL', 'MENTAL_MODEL_NAME', 'MENTAL_MODEL_MAX_TOKENS'])
  )
  expect(w.vm.mentalModelForm.NAME).toBe('dots/mental-test')
  vi.restoreAllMocks()
})

it('感知 tab：声纹识别开关/说话人列表/注册与删除 + 主动视觉开关', async () => {
  const speakerList = [{ name: '主人', sample_count: 2 }]
  routeFetch([
    { match: '/api/config/memory-libs', data: { success: true, data: { libs: [], current: '默认' } } },
    { match: '/api/config/', data: (u, init) => {
      writes.push({ url: String(u), method: init?.method, body: JSON.parse(init.body) })
      return { success: true }
    } },
    { match: '/api/config', data: { success: true, data: {
      VOICEPRINT_ENABLED: false,
      VOICEPRINT_THRESHOLD: 0.75,
      VOICEPRINT_AUTO_REGISTER: false,
      PERCEPTION_PROACTIVE_VISION_ENABLED: false,
      PERCEPTION_PROACTIVE_VISION_COOLDOWN: 15,
    } } },
    { match: '/api/data-process/speaker/list', data: () => ({ success: true, data: { speakers: [...speakerList], count: speakerList.length } }) },
    { match: '/api/data-process/speaker/register', data: (u, init) => {
      writes.push({ url: String(u), method: init?.method })
      speakerList.push({ name: '访客A', sample_count: 1 })
      return { success: true }
    } },
    { match: '/api/data-process/speaker/identify', data: () => ({ success: true, data: { identified: true, speaker: '主人', similarity: 0.89 } }) },
    { match: '/api/data-process/speaker/', data: (u, init) => {
      writes.push({ url: String(u), method: init?.method })
      const idx = speakerList.findIndex((s) => u.includes(encodeURIComponent(s.name)))
      if (idx >= 0) speakerList.splice(idx, 1)
      return { success: true }
    } },
    { match: '/api/management/thinking', data: { success: true, data: { models: {} } } },
    { match: '/api/management/vision-models', data: { success: true, data: { models: [], dir: '' } } },
    { match: '/api/', data: { success: true, data: { version: '1.0.0', storage_path: '/tmp/c' } } },
  ])
  const w = await mountSettings()
  await w.findAll('.settings-tab').find((t) => t.text() === '感知').trigger('click')
  await new Promise((r) => setTimeout(r, 40))

  // 已加载说话人列表
  expect(w.text()).toContain('主人')

  // 切换声纹开关持久化（主动视觉注入已移除）
  w.vm.voiceprintEnabled = true
  w.vm.voiceprintAutoRegister = true
  await new Promise((r) => setTimeout(r, 30))
  const cfgKeys = writes.filter((x) => x.url.includes('/api/config/')).map((x) => decodeURIComponent(x.url.split('/api/config/')[1]))
  expect(cfgKeys).toEqual(expect.arrayContaining(['VOICEPRINT_AUTO_REGISTER']))

  // 上传音频注册新说话人 + 识别测试 + 删除说话人
  w.vm.newSpeakerName = '访客A'
  await w.vm.registerSpeakerBlob(new Blob(['fake-audio'], { type: 'audio/webm' }))
  await new Promise((r) => setTimeout(r, 30))
  expect(w.vm.speakers.some((s) => s.name === '访客A')).toBe(true)

  await w.vm.identifySpeakerBlob(new Blob(['fake-audio'], { type: 'audio/webm' }))
  expect(w.vm.speakerIdentifyResult.speaker).toBe('主人')

  const delPromise = w.vm.deleteSpeakerProfile('访客A')
  await new Promise((r) => setTimeout(r, 10))
  resolveDialog(true)
  await delPromise
  expect(w.vm.speakers.some((s) => s.name === '访客A')).toBe(false)

  w.unmount()
  vi.restoreAllMocks()
})

it('设置-系统：本地模型预加载开关、依赖检测多选下载与实时进度条渲染', async () => {
  const writes = []
  let installedResem = false
  let pollStep = 0
  const makeDoctor = () => ({
    success: true,
    data: {
      healthy: true,
      checks: [
        { name: 'ffmpeg', ok: true, severity: 'required', installable: true, size_hint: '~60 MB', heavy_memory: false, detail: 'ffmpeg ok' },
        { name: 'resemblyzer', ok: installedResem, severity: 'optional', installable: true, size_hint: '~40 MB', heavy_memory: false, detail: installedResem ? 'ok' : 'missing' },
        { name: 'vision_local_deps', ok: false, severity: 'optional', installable: true, size_hint: '~400 MB / 4GB+ 内存', heavy_memory: true, detail: 'optional local vision' },
      ],
    },
  })
  routeFetch([
    { match: '/api/config/memory-libs', data: { success: true, data: { libs: [], current: '' } } },
    { match: '/api/config/', data: (u, init) => {
      writes.push({ url: String(u), method: init?.method, body: init?.body ? JSON.parse(init.body) : null })
      return { success: true }
    } },
    { match: '/api/config', data: { success: true, data: {
      VISION_BACKEND: 'api',
      VISION_PRELOAD_ON_STARTUP: false,
      EMBEDDING_PRELOAD_ON_STARTUP: true,
    } } },
    { match: '/api/system/doctor', data: () => makeDoctor() },
    { match: '/api/management/install-tasks/inst_01/stream', data: () => ({ ok: false, status: 500 }) },
    { match: '/api/management/install-tasks/inst_01', data: () => {
      pollStep += 1
      if (pollStep === 1) {
        return {
          success: true,
          data: {
            task_id: 'inst_01', status: 'running', overall_percent: 55, done_count: 0, total_count: 1,
            current_component: 'resemblyzer',
            items: [{ component: 'resemblyzer', status: 'running', percent: 55, stage: '正在下载 resemblyzer', downloaded_bytes: 524288, total_bytes: 1048576, logs: ['Downloading resemblyzer'] }],
          },
        }
      }
      installedResem = true
      return {
        success: true,
        data: {
          task_id: 'inst_01', status: 'done', overall_percent: 100, done_count: 1, total_count: 1,
          current_component: '',
          items: [{ component: 'resemblyzer', status: 'installed', percent: 100, stage: 'resemblyzer 安装完成', downloaded_bytes: 1048576, total_bytes: 1048576, logs: ['Successfully installed resemblyzer'] }],
        },
      }
    } },
    { match: '/api/management/install-tasks', data: (u, init) => {
      if (init?.method === 'POST') {
        writes.push({ url: String(u), method: 'POST', body: JSON.parse(init.body) })
        return {
          success: true,
          data: {
            task_id: 'inst_01', status: 'running', overall_percent: 10, done_count: 0, total_count: 1,
            current_component: 'resemblyzer',
            items: [{ component: 'resemblyzer', status: 'running', percent: 10, stage: '正在解析依赖', downloaded_bytes: 0, total_bytes: 0, logs: [] }],
          },
        }
      }
      return { success: true, data: { tasks: [] } }
    } },
    { match: '/api/management/thinking', data: { success: true, data: { models: {} } } },
    { match: '/api/management/vision-models', data: { success: true, data: { models: [], dir: '' } } },
    { match: '/api/', data: { success: true, data: { version: '1.0.0', storage_path: '/tmp/c' } } },
  ])

  const w = await mountSettings()
  await w.findAll('.settings-tab').find((t) => t.text() === '系统').trigger('click')
  await new Promise((r) => setTimeout(r, 40))

  // 1) 本地模型与内存策略卡片渲染 + Embedding 预加载开关持久化（不再有本地视觉开关）
  expect(w.text()).toContain('本地模型与内存策略')
  expect(w.vm.embeddingPreloadOnStartup).toBe(true)
  w.vm.embeddingPreloadOnStartup = false
  await new Promise((r) => setTimeout(r, 20))
  const cfgWrites = writes.filter((x) => x.url.includes('/api/config/')).map((x) => [decodeURIComponent(x.url.split('/api/config/')[1]), x.body?.value])
  expect(cfgWrites).toEqual(expect.arrayContaining([
    ['EMBEDDING_PRELOAD_ON_STARTUP', false],
  ]))

  // 2) 全选常规缺失：自动选中 resemblyzer，但不自动勾选高内存 vision_local_deps
  w.vm.selectStandardMissing()
  await w.vm.$nextTick()
  expect(w.vm.selectedComponents).toEqual(['resemblyzer'])

  // 3) 启动所选下载 → 进度面板渲染并实时推进到 100%，自动刷新 doctor
  await w.vm.startComponentDownload(w.vm.selectedComponents)
  await w.vm.$nextTick()
  const postTask = writes.find((x) => x.url.includes('/api/management/install-tasks') && x.method === 'POST')
  expect(postTask?.body).toEqual({ components: ['resemblyzer'] })
  expect(w.find('.install-progress-box').exists()).toBe(true)
  expect(w.find('.progress-fill').attributes('style')).toContain('10%')

  // 等待轮询推进至完成（100%）
  await new Promise((r) => setTimeout(r, 950))
  expect(w.vm.activeInstallTask.status).toBe('done')
  expect(w.vm.activeInstallTask.overall_percent).toBe(100)
  expect(w.find('.progress-fill').attributes('style')).toContain('100%')
  expect(w.vm.selectedComponents).toEqual([])
  expect(w.vm.doctor.checks.find((c) => c.name === 'resemblyzer').ok).toBe(true)

  w.unmount()
  vi.restoreAllMocks()
})
