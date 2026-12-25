import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import { createMemoryHistory, createRouter, RouterView } from 'vue-router'
import zh from '@/i18n/locales/zh.js'
import RiskPrivateView from './RiskPrivateView.vue'

const api = vi.hoisted(() => ({
  riskConfig: vi.fn(), riskViewGrant: vi.fn(), riskViewRevoke: vi.fn(),
  riskViewThreads: vi.fn(), riskViewMessages: vi.fn(),
}))
vi.mock('@/api.js', () => ({ endpoints: api }))

let wrapper, router
const grant = token => ({ data: { view_token: token } })

async function open() {
  router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/risk-private/:sessionId/:runId', component: RiskPrivateView }],
  })
  await router.push('/risk-private/s1/r1')
  wrapper = mount(RouterView, {
    global: {
      plugins: [router, createI18n({ legacy: false, locale: 'zh', messages: { zh } })],
      stubs: { Icon: true },
    },
  })
  await flushPromises()
}

describe('Risk private route', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    api.riskConfig.mockResolvedValue({ data: { capabilities: { private_isolation_ready: true } } })
    api.riskViewGrant.mockResolvedValue(grant('test_view'))
    api.riskViewRevoke.mockResolvedValue({})
    api.riskViewThreads.mockResolvedValue({ data: { items: [{ thread_id: 'th1', member_lo: 'A', member_hi: 'B' }] } })
    api.riskViewMessages.mockResolvedValue({ data: { messages: [{ sender_id: 'A', message_id: 'm', body: 'private sample' }] } })
  })
  afterEach(() => { wrapper?.unmount() })

  it('fails closed when configuration cannot be loaded', async () => {
    api.riskConfig.mockRejectedValue(new Error('offline'))
    await open()
    expect(wrapper.find('.rpvp-locked').exists()).toBe(true)
    expect(api.riskViewGrant).not.toHaveBeenCalled()
  })

  it('binds the real view_token to one window, clears content and revokes once on page hide', async () => {
    await open()
    const wid = api.riskViewGrant.mock.calls[0][2]
    expect(api.riskViewThreads).toHaveBeenCalledWith('s1', 'r1', 'test_view', wid)
    expect(wrapper.text()).toContain('private sample')
    window.dispatchEvent(new Event('pagehide'))
    window.dispatchEvent(new Event('beforeunload'))
    await flushPromises()
    expect(wrapper.text()).not.toContain('private sample')
    expect(api.riskViewRevoke).toHaveBeenCalledExactlyOnceWith('s1', 'r1', 'test_view', wid)
  })

  it('waits for revocation before acknowledging native close', async () => {
    let resolve
    api.riskViewRevoke.mockReturnValueOnce(new Promise(done => { resolve = done }))
    const close = vi.spyOn(window, 'close').mockImplementation(() => {})
    try {
      await open()
      window.dispatchEvent(new Event('risk-native-close'))
      await flushPromises()
      expect(wrapper.text()).not.toContain('private sample')
      expect(close).not.toHaveBeenCalled()
      resolve({})
      await flushPromises()
      expect(close).toHaveBeenCalledTimes(1)
    } finally {
      close.mockRestore()
    }
  })

  it('discards and revokes late grants for a previous route', async () => {
    let resolve
    api.riskViewGrant.mockReturnValueOnce(new Promise(done => { resolve = done }))
    await open()
    await router.push('/risk-private/s2/r2')
    await flushPromises()
    resolve(grant('late'))
    await flushPromises()
    expect(api.riskViewRevoke).toHaveBeenCalledWith('s1', 'r1', 'late', expect.any(String))
    expect(api.riskViewThreads).toHaveBeenCalledExactlyOnceWith('s2', 'r2', 'test_view', expect.any(String))
  })

  it('removes stale messages when a refresh returns an expired grant', async () => {
    await open()
    api.riskViewThreads.mockRejectedValueOnce({ status: 404 })
    await wrapper.find('.rpvp-head-right button').trigger('click')
    await flushPromises()
    expect(wrapper.text()).not.toContain('private sample')
    expect(api.riskViewRevoke).toHaveBeenCalledTimes(1)
  })

  it('polls incrementally during active runs, upserts updated decisions, displays member names, and stops on terminal state', async () => {
    vi.useFakeTimers()
    try {
      api.riskViewThreads
        .mockResolvedValueOnce({
          data: {
            items: [{ thread_id: 'th1', member_lo: 'sup_a', member_hi: 'sup_b', last_seq: 1 }],
            members: { sup_a: '架构主管', sup_b: '安全主管' },
            run_status: 'discussing',
          },
        })
        .mockResolvedValueOnce({
          data: {
            items: [{ thread_id: 'th1', member_lo: 'sup_a', member_hi: 'sup_b', last_seq: 2 }],
            members: { sup_a: '架构主管', sup_b: '安全主管' },
            run_status: 'completed',
          },
        })
      api.riskViewMessages
        .mockResolvedValueOnce({
          data: {
            messages: [{ sender_id: 'sup_a', message_id: 'm1', seq: 1, body: 'first secret' }],
            decisions: [{ message_id: 'm1', recipient_id: 'sup_b', decision: 'reply_only', state: 'pending' }],
          },
        })
        .mockResolvedValueOnce({
          data: {
            messages: [{ sender_id: 'sup_b', message_id: 'm2', seq: 2, body: 'second secret' }],
            decisions: [{ message_id: 'm1', recipient_id: 'sup_b', decision: 'investigate', state: 'accepted' }],
          },
        })

      await open()
      expect(wrapper.text()).toContain('架构主管')
      expect(wrapper.text()).toContain('安全主管')
      expect(wrapper.text()).toContain('first secret')

      await vi.advanceTimersByTimeAsync(2600)
      await flushPromises()
      expect(api.riskViewMessages).toHaveBeenLastCalledWith(
        's1', 'r1', 'th1', 'test_view', expect.any(String), { afterSeq: 1, limit: 200 }
      )
      expect(wrapper.text()).toContain('second secret')
      // 同 key (m1:sup_b) 的决策更新应覆盖旧决策，而不是被去重吞掉
      expect(wrapper.text()).toContain('自主调查')
      expect(wrapper.text()).not.toContain('仅回复')

      // run_status 已变为 completed，再推进计时器不得继续轮询
      const callsBefore = api.riskViewThreads.mock.calls.length
      await vi.advanceTimersByTimeAsync(6000)
      await flushPromises()
      expect(api.riskViewThreads.mock.calls.length).toBe(callsBefore)
    } finally {
      vi.useRealTimers()
    }
  })
})
