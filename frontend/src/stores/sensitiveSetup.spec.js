import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { setActivePinia, createPinia } from 'pinia'
import { useSensitiveSetupStore } from './sensitiveSetup.js'
import { endpoints } from '@/api.js'

const FIRST_RUN_DISMISSED_KEY = 'cortex_sensitive_setup_prompted_v1'

describe('useSensitiveSetupStore', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    localStorage.clear()
  })

  afterEach(() => {
    vi.restoreAllMocks()
    vi.unstubAllEnvs()
    vi.useRealTimers()
  })

  it('openWizard 不写入 FIRST_RUN_DISMISSED_KEY，仅 closeWizard 才持久化', async () => {
    vi.spyOn(endpoints, 'sensitiveSetupStatus').mockResolvedValue({
      data: { requires_setup: true, voice: { owner_configured: false } },
    })
    const store = useSensitiveSetupStore()

    store.openWizard('voice')
    expect(store.wizardOpen).toBe(true)
    expect(store.initialStep).toBe('voice')
    expect(localStorage.getItem(FIRST_RUN_DISMISSED_KEY)).toBeNull()

    store.closeWizard()
    expect(store.wizardOpen).toBe(false)
    expect(localStorage.getItem(FIRST_RUN_DISMISSED_KEY)).toBe('1')
  })

  it('applyAll 失败时保留错误信息、复位 applying、并透传异常给调用方', async () => {
    const err = Object.assign(new Error('invalid api key'), {
      body: { message: '模型 Key 校验失败' },
    })
    vi.spyOn(endpoints, 'applySensitiveSetup').mockRejectedValue(err)

    const store = useSensitiveSetupStore()
    await expect(store.applyAll({ LARGE_MODEL_API_KEY: 'bad' })).rejects.toBe(err)
    expect(store.applying).toBe(false)
    expect(store.error).toBe('模型 Key 校验失败')
  })

  it('applyAll 成功时保存结果、刷新状态并复位 applying', async () => {
    const applySpy = vi.spyOn(endpoints, 'applySensitiveSetup').mockResolvedValue({
      data: { saved: true },
    })
    const statusSpy = vi.spyOn(endpoints, 'sensitiveSetupStatus').mockResolvedValue({
      data: {
        requires_setup: false,
        voice: { owner_configured: true, always_on_allowed: true, effective_mode: 'always_on' },
      },
    })

    const store = useSensitiveSetupStore()
    const res = await store.applyAll({ LARGE_MODEL_API_KEY: 'sk-ok' }, [], 'idem-1')
    expect(res).toEqual({ data: { saved: true } })
    expect(applySpy).toHaveBeenCalledWith({ LARGE_MODEL_API_KEY: 'sk-ok' }, [], 'idem-1')
    expect(statusSpy).toHaveBeenCalledTimes(1)
    expect(store.applying).toBe(false)
    expect(store.ownerConfigured).toBe(true)
    expect(store.alwaysOnAllowed).toBe(true)
    expect(store.effectiveMode).toBe('always_on')
  })

  it('checkFirstRunSetup 在 test 模式下跳过，在 production 模式下按退避重试后拉起向导', async () => {
    const statusSpy = vi.spyOn(endpoints, 'sensitiveSetupStatus').mockResolvedValue({
      data: { requires_setup: true },
    })
    const store = useSensitiveSetupStore()

    // 默认 test 环境跳过
    await store.checkFirstRunSetup()
    expect(statusSpy).not.toHaveBeenCalled()
    expect(store.wizardOpen).toBe(false)

    // 切换到 production 环境并模拟冷启动前两次失败、第三次成功
    vi.stubEnv('MODE', 'production')
    vi.useFakeTimers()
    statusSpy.mockReset()
    statusSpy
      .mockRejectedValueOnce(new Error('backend booting 1'))
      .mockRejectedValueOnce(new Error('backend booting 2'))
      .mockResolvedValue({ data: { requires_setup: true } })

    const p = store.checkFirstRunSetup()
    await vi.advanceTimersByTimeAsync(500)
    await vi.advanceTimersByTimeAsync(1000)
    await p

    // 前 2 次失败 + 第 3 次成功 + openWizard 内部 fetchStatus 1 次
    expect(statusSpy).toHaveBeenCalledTimes(4)
    expect(store.wizardOpen).toBe(true)
    expect(store.initialStep).toBe('credentials')
    // 仍未 dismiss，避免未完成向导即被永久屏蔽
    expect(localStorage.getItem(FIRST_RUN_DISMISSED_KEY)).toBeNull()
  })

  it('checkFirstRunSetup 在已 dismiss 时只拉取状态不弹窗', async () => {
    vi.stubEnv('MODE', 'production')
    localStorage.setItem(FIRST_RUN_DISMISSED_KEY, '1')
    const statusSpy = vi.spyOn(endpoints, 'sensitiveSetupStatus').mockResolvedValue({
      data: { requires_setup: true },
    })

    const store = useSensitiveSetupStore()
    await store.checkFirstRunSetup()
    expect(statusSpy).toHaveBeenCalledTimes(1)
    expect(store.wizardOpen).toBe(false)
  })

  it('requestSystemPermissions 直接合并返回的 permissions，否则回退 fetchStatus', async () => {
    const reqSpy = vi.spyOn(endpoints, 'requestSystemPermissions')
      .mockResolvedValueOnce({ data: { permissions: { microphone: { state: 'granted' } } } })
      .mockResolvedValueOnce({ data: { ok: true } })
    const statusSpy = vi.spyOn(endpoints, 'sensitiveSetupStatus').mockResolvedValue({
      data: { permissions: { accessibility: { state: 'granted' } } },
    })

    const store = useSensitiveSetupStore()
    await store.requestSystemPermissions('microphone')
    expect(reqSpy).toHaveBeenCalledWith(['microphone'])
    expect(store.status.permissions.microphone.state).toBe('granted')
    expect(statusSpy).not.toHaveBeenCalled()

    await store.requestSystemPermissions(['accessibility'])
    expect(statusSpy).toHaveBeenCalledTimes(1)
  })
})
