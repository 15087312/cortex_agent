import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import SensitiveSetupWizard from './SensitiveSetupWizard.vue'
import { useSensitiveSetupStore, SENSITIVE_CONFIG_KEYS } from '@/stores/sensitiveSetup.js'
import { endpoints } from '@/api.js'

describe('SensitiveSetupWizard', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.restoreAllMocks()
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  function mockStatus(overrides = {}) {
    return {
      success: true,
      data: {
        setup_completed_at: null,
        requires_setup: true,
        models: {
          large: { configured: true, key_last4: 'ab12', api_url: 'https://api.example.com', model: 'gemini-2.5' },
        },
        pet: { configured: false, key_last4: '', api_url: '', model: '' },
        voice: {
          owner_configured: false,
          owner_name: '',
          voiceprint_enabled: true,
          requested_mode: 'manual',
          effective_mode: 'manual',
          always_on_allowed: false,
          blocked_reason: 'owner_voiceprint_required',
          voice_enabled: false,
          auto_speak: false,
        },
        permissions: {
          microphone: { state: 'not_determined', can_request: true, restart_required: false, settings_url: 'x-apple://mic', guide: '系统设置 → 隐私与安全性 → 麦克风', message: '未申请' },
          notifications: { state: 'not_determined', can_request: true, restart_required: false, settings_url: 'x-apple://notif', guide: '系统设置 → 通知', message: '尚未检测系统通知' },
          screen_recording: { state: 'denied', can_request: true, restart_required: true, settings_url: 'x-apple://sc', guide: '系统设置 → 隐私与安全性 → 屏幕录制', message: '需重启' },
          accessibility: { state: 'not_determined', can_request: true, restart_required: true, settings_url: 'x-apple://ax', guide: '系统设置 → 隐私与安全性 → 辅助功能', message: '未授予' },
        },
        ...overrides,
      },
    }
  }

  it('does not echo plaintext API keys and allows always_on open mode when owner is missing', async () => {
    vi.spyOn(endpoints, 'sensitiveSetupStatus').mockResolvedValue(mockStatus({
      voice: {
        owner_configured: false,
        owner_name: '',
        voiceprint_enabled: true,
        requested_mode: 'manual',
        effective_mode: 'manual',
        always_on_allowed: true,
        owner_only: false,
        listen_scope: 'all',
        blocked_reason: '',
        voice_enabled: false,
        auto_speak: false,
      },
    }))
    const store = useSensitiveSetupStore()
    store.openWizard('credentials')

    const wrapper = mount(SensitiveSetupWizard)
    await flushPromises()

    // Key 输入框绝不回显明文，只展示 last4
    expect(wrapper.find('[data-test="large-api-key-input"]').element.value).toBe('')
    expect(wrapper.text()).toContain('尾号 ab12')

    // 切到语音模式步骤：无主人时也允许选择常开，并明确提示将录入所有人声音
    await wrapper.find('[data-test="wizard-tab-voice"]').trigger('click')
    const alwaysOnRadio = wrapper.find('[data-test="wizard-mode-always-on"]')
    expect(alwaysOnRadio.element.disabled).toBe(false)
    expect(wrapper.find('[data-test="wizard-always-on-open-note"]').exists()).toBe(true)
  })

  it('submits apply once with key changes and shows restart warning', async () => {
    vi.stubGlobal('location', {protocol: 'https:'})
    vi.spyOn(endpoints, 'credentialTicket').mockResolvedValue({ ticket: 'mock' })
    const statusSpy = vi.spyOn(endpoints, 'sensitiveSetupStatus').mockResolvedValue(mockStatus({
      voice: {
        owner_configured: true,
        owner_name: '主人',
        voiceprint_enabled: true,
        requested_mode: 'manual',
        effective_mode: 'manual',
        always_on_allowed: true,
        blocked_reason: '',
      },
    }))
    const applySpy = vi.spyOn(endpoints, 'applySensitiveSetup').mockResolvedValue({
      success: true,
      applied: ['models.large', 'voice.mode', 'permissions'],
      requires_restart: true,
      warnings: ['屏幕录制权限需要重启应用后生效'],
    })

    const store = useSensitiveSetupStore()
    store.openWizard('credentials')
    const wrapper = mount(SensitiveSetupWizard)
    await flushPromises()

    vi.unstubAllGlobals()
    await wrapper.find('[data-test="unlock"]').trigger('click')
    await flushPromises()
    await wrapper.find('[data-test="vision-api-key-input"]').setValue('test-vision-key')
    // 输入新 Key
    await wrapper.find('[data-test="large-api-key-input"]').setValue('sk-new-secret-9999')

    // 切到权限页：重新检测只调用 GET status，不调用 apply
    await wrapper.find('[data-test="wizard-tab-permissions"]').trigger('click')
    const beforeRecheck = statusSpy.mock.calls.length
    await wrapper.find('[data-test="recheck-perms-btn"]').trigger('click')
    await flushPromises()
    expect(statusSpy.mock.calls.length).toBe(beforeRecheck + 1)
    expect(applySpy).not.toHaveBeenCalled()

    // 勾选申请全部权限并进入最后一步提交
    await wrapper.find('[data-test="request-all-perms-btn"]').trigger('click')
    await wrapper.find('[data-test="wizard-tab-confirm"]').trigger('click')
    await wrapper.find('[data-test="wizard-apply-btn"]').trigger('click')
    await flushPromises()

    expect(applySpy).toHaveBeenCalledTimes(1)
    const [payload] = applySpy.mock.calls[0]
    expect(payload.models.vision.api_key).toEqual({set:'test-vision-key'})
    expect(payload.models.large.api_key).toEqual({ set: 'sk-new-secret-9999' })
    expect(payload.permissions.request).toEqual(['microphone', 'notifications', 'screen_recording', 'accessibility'])
    expect(wrapper.find('[data-test="wizard-restart-notice"]').exists()).toBe(true)
  })

  it('guides and immediately tests microphone and system notifications permissions', async () => {
    vi.spyOn(endpoints, 'sensitiveSetupStatus').mockResolvedValue(mockStatus())
    const reqPermSpy = vi.spyOn(endpoints, 'requestSystemPermissions').mockImplementation(async (perms) => ({
      success: true,
      data: {
        results: Object.fromEntries(perms.map(p => [p, { state: 'granted', message: '已授权' }])),
        permissions: {
          ...mockStatus().data.permissions,
          ...Object.fromEntries(perms.map(p => [p, {
            ...mockStatus().data.permissions[p],
            state: 'granted',
            message: '已授权',
          }])),
        },
      },
    }))

    const stopTrack = vi.fn()
    const getUserMedia = vi.fn().mockResolvedValue({ getTracks: () => [{ stop: stopTrack }] })
    vi.stubGlobal('navigator', {
      userAgent: 'Mozilla/5.0',
      mediaDevices: { getUserMedia },
      permissions: { query: vi.fn().mockResolvedValue({ state: 'prompt' }) },
    })
    const notifReq = vi.fn().mockResolvedValue('granted')
    vi.stubGlobal('Notification', { permission: 'default', requestPermission: notifReq })

    const store = useSensitiveSetupStore()
    store.openWizard('owner')
    const wrapper = mount(SensitiveSetupWizard)
    await flushPromises()

    // Step 2 主人声纹页在麦克风未授权时展示引导条，并可一键检测授权
    expect(wrapper.find('[data-test="owner-mic-permission-guide"]').exists()).toBe(true)
    await wrapper.find('[data-test="owner-guide-request-mic"]').trigger('click')
    await flushPromises()
    expect(getUserMedia).toHaveBeenCalledWith({ audio: true })
    expect(stopTrack).toHaveBeenCalled()
    expect(reqPermSpy).toHaveBeenCalledWith(['microphone'])

    // 切到 Step 4 系统权限页，点击系统通知「申请 / 发送测试通知」同时触发页面与系统通知检测
    await wrapper.find('[data-test="wizard-tab-permissions"]').trigger('click')
    expect(wrapper.find('[data-test="perm-row-notifications"]').text()).toContain('系统设置 → 通知')
    await wrapper.find('[data-test="request-perm-notifications"]').trigger('click')
    await flushPromises()
    expect(notifReq).toHaveBeenCalledTimes(1)
    expect(reqPermSpy).toHaveBeenCalledWith(['notifications'])
    wrapper.unmount()
  })

  it('keeps all nine key inputs outside of the Qt document', async () => {
    vi.stubGlobal('navigator', { userAgent: 'QtWebEngine/6.8' })
    vi.spyOn(endpoints, 'sensitiveSetupStatus').mockResolvedValue(mockStatus())
    const prompt = vi.spyOn(window, 'prompt').mockReturnValue('saved')
    useSensitiveSetupStore().openWizard('credentials')
    const wrapper = mount(SensitiveSetupWizard)
    await flushPromises()
    expect(wrapper.findAll('input[type=password]')).toHaveLength(0)
    const buttons = wrapper.findAll('button').filter(b => b.text() === '安全输入并保存')
    expect(buttons).toHaveLength(9)
    await buttons[0].trigger('click')
    expect(prompt).toHaveBeenCalledWith('cortex:credential', JSON.stringify({
      tier: 'large', url: 'https://api.example.com',
    }))
    wrapper.unmount()
  })

  it('preserves draft keys after ticket expiry, auto-renews on apply, and collapses optional tiers', async () => {
    vi.stubGlobal('location', { protocol: 'http:', hostname: '127.0.0.1' })
    vi.spyOn(endpoints, 'sensitiveSetupStatus').mockResolvedValue(mockStatus())
    const ticketSpy = vi.spyOn(endpoints, 'credentialTicket').mockResolvedValue({ ticket: 'mock' })
    const applySpy = vi.spyOn(endpoints, 'applySensitiveSetup').mockResolvedValue({
      success: true, applied: ['models.vision'], requires_restart: false, warnings: [],
    })
    useSensitiveSetupStore().openWizard('credentials')
    const wrapper = mount(SensitiveSetupWizard)
    await flushPromises()
    // 默认折叠 7 项可选模型
    expect(wrapper.find('.ssw-optional-models').attributes('style')).toContain('display: none')
    await wrapper.find('[data-test="toggle-optional-models"]').trigger('click')
    expect(wrapper.find('.ssw-optional-models').attributes('style') || '').not.toContain('display: none')
    // 本机回环 HTTP（127.0.0.1）按 W3C Secure Context 允许解锁录入
    vi.useFakeTimers()
    await wrapper.find('[data-test="unlock"]').trigger('click')
    await vi.advanceTimersByTimeAsync(0)
    const input = wrapper.find('[data-test="vision-api-key-input"]')
    expect(input.element.disabled).toBe(false)
    await input.setValue('test-placeholder')
    // 55s 票据到期绝不清空用户草稿
    await vi.advanceTimersByTimeAsync(55000)
    expect(input.element.value).toBe('test-placeholder')
    expect(input.element.disabled).toBe(false)
    // 提交时自动续签一次票据
    vi.useRealTimers()
    await wrapper.find('[data-test="wizard-tab-confirm"]').trigger('click')
    await wrapper.find('[data-test="wizard-apply-btn"]').trigger('click')
    await flushPromises()
    expect(ticketSpy).toHaveBeenCalledTimes(2)
    expect(applySpy).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })

  it('exports SENSITIVE_CONFIG_KEYS covering secret keys only (non-secret params save directly)', () => {
    expect(SENSITIVE_CONFIG_KEYS.has('LARGE_MODEL_API_KEY')).toBe(true)
    expect(SENSITIVE_CONFIG_KEYS.has('SIMPLE_API_KEY')).toBe(true)
    expect(SENSITIVE_CONFIG_KEYS.has('VOICEPRINT_ENABLED')).toBe(false)
    expect(SENSITIVE_CONFIG_KEYS.has('VOICEPRINT_THRESHOLD')).toBe(false)
    expect(SENSITIVE_CONFIG_KEYS.has('LARGE_MODEL_NAME')).toBe(false)
    expect(SENSITIVE_CONFIG_KEYS.has('USER_NAME')).toBe(false)
  })
})
