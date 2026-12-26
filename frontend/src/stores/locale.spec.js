import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { setActivePinia, createPinia } from 'pinia'
import { useLocaleStore } from './locale.js'
import { endpoints } from '@/api.js'

describe('useLocaleStore', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    localStorage.clear()
    document.documentElement.removeAttribute('lang')
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('init() 默认使用 zh 并同步 <html lang>，有持久化值时优先读取 localStorage', () => {
    const store = useLocaleStore()
    store.init()
    expect(store.locale).toBe('zh')
    expect(document.documentElement.getAttribute('lang')).toBe('zh')

    localStorage.setItem('cortex_locale', 'en')
    store.init()
    expect(store.locale).toBe('en')
    expect(document.documentElement.getAttribute('lang')).toBe('en')
  })

  it('toggle() 在 zh 与 en 间切换，持久化并同步后端配置', () => {
    const updateSpy = vi.spyOn(endpoints, 'updateConfig').mockResolvedValue({ data: { ok: true } })
    const store = useLocaleStore()
    store.init()

    store.toggle()
    expect(store.locale).toBe('en')
    expect(localStorage.getItem('cortex_locale')).toBe('en')
    expect(document.documentElement.getAttribute('lang')).toBe('en')
    expect(updateSpy).toHaveBeenCalledWith('user_language', 'en')

    store.toggle()
    expect(store.locale).toBe('zh')
    expect(localStorage.getItem('cortex_locale')).toBe('zh')
    expect(document.documentElement.getAttribute('lang')).toBe('zh')
    expect(updateSpy).toHaveBeenCalledWith('user_language', 'zh')
  })

  it('updateConfig 网络失败或同步抛错时容错不中断语言切换', async () => {
    vi.spyOn(endpoints, 'updateConfig').mockRejectedValueOnce(new Error('network down'))
    const store = useLocaleStore()

    expect(() => store.setLocale('en')).not.toThrow()
    expect(store.locale).toBe('en')
    expect(document.documentElement.getAttribute('lang')).toBe('en')

    vi.spyOn(endpoints, 'updateConfig').mockImplementationOnce(() => {
      throw new Error('sync boom')
    })
    expect(() => store.setLocale('zh')).not.toThrow()
    expect(store.locale).toBe('zh')
  })
})
