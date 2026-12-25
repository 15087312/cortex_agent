import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import zh from '@/i18n/locales/zh.js'
import en from '@/i18n/locales/en.js'
import RiskPrivateViewModal from './RiskPrivateViewModal.vue'

const grantMock = vi.fn()
const threadsMock = vi.fn()
const messagesMock = vi.fn()
const deleteMock = vi.fn()

vi.mock('@/api.js', () => ({
  endpoints: {
    riskViewRevoke: vi.fn().mockResolvedValue({}),
    riskViewGrant: (...args) => grantMock(...args),
    riskViewThreads: (...args) => threadsMock(...args),
    riskViewMessages: (...args) => messagesMock(...args),
    riskViewDeleteThread: (...args) => deleteMock(...args),
  },
}))

const i18n = createI18n({
  legacy: false,
  locale: 'zh',
  messages: { zh, en },
})

function mountModal(props = {}) {
  return mount(RiskPrivateViewModal, {
    props: {
      sessionId: 's1',
      runId: 'r1',
      members: [
        { id: 'orchestrator', name: '总指挥' },
        { id: 'sup_code', name: '代码主管' },
      ],
      privateIsolationReady: true,
      ...props,
    },
    global: {
      plugins: [i18n],
      stubs: { Icon: { template: '<span class="icon-stub" />' } },
    },
  })
}

describe('RiskPrivateViewModal', () => {
  beforeEach(() => {
    grantMock.mockReset()
    threadsMock.mockReset()
    messagesMock.mockReset()
    deleteMock.mockReset()

    grantMock.mockResolvedValue({ success: true, data: { view_token: 'tok_mem_1' } })
    threadsMock.mockResolvedValue({
      success: true,
      data: {
        items: [
          { thread_id: 'th1', member_lo: 'orchestrator', member_hi: 'sup_code', last_seq: 2 },
        ],
      },
    })
    messagesMock.mockResolvedValue({
      success: true,
      data: {
        thread: { thread_id: 'th1', member_lo: 'orchestrator', member_hi: 'sup_code' },
        messages: [
          { message_id: 'm1', seq: 1, sender_id: 'orchestrator', round_no: 1, body: '请私下核查超时逻辑', created_at: '2026-12-24T10:00:00' },
          { message_id: 'm2', seq: 2, sender_id: 'sup_code', round_no: 1, body: '已确认两处重试边界', created_at: '2026-12-24T10:01:00' },
        ],
        decisions: [
          { message_id: 'm1', recipient_id: 'sup_code', decision: 'investigate', state: 'recorded' },
        ],
      },
    })
    deleteMock.mockResolvedValue({ success: true, data: { deleted: 'th1' } })
  })

  it('stays locked and never calls /risk-view when isolation is not ready', async () => {
    const wrapper = mountModal({ privateIsolationReady: false })
    await flushPromises()

    expect(wrapper.find('[data-testid="rpv-locked"]').exists()).toBe(true)
    expect(grantMock).not.toHaveBeenCalled()
    expect(threadsMock).not.toHaveBeenCalled()
  })

  it('grants memory-only token, lists threads, renders bubbles & decisions', async () => {
    const wrapper = mountModal()
    await flushPromises()

    expect(grantMock).toHaveBeenCalledTimes(1)
    expect(threadsMock).toHaveBeenCalledTimes(1)
    expect(messagesMock).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain('总指挥 ↔ 代码主管')
    expect(wrapper.text()).toContain('请私下核查超时逻辑')
    expect(wrapper.text()).toContain('已确认两处重试边界')
    expect(wrapper.find('[data-testid="rpv-msg-m2"]').classes()).toContain('right')
  })

  it('opens a standalone route without forwarding credentials', async () => {
    const popup = vi.spyOn(window, 'open').mockImplementation(() => null)
    const wrapper = mountModal()
    try {
      await flushPromises()
      await wrapper.get('[data-testid="rpv-open-window"]').trigger('click')
      const [url, target, options] = popup.mock.calls[0]
      expect(url).toBe(window.location.origin + window.location.pathname + '#/risk-private/s1/r1')
      expect(target).toBe('_blank')
      expect(options).toContain('noopener,noreferrer')
    } finally {
      popup.mockRestore()
      wrapper.unmount()
    }
  })

  it('deletes a thread via dedicated delete API without read-only token', async () => {
    const wrapper = mountModal()
    await flushPromises()

    await wrapper.find('[data-testid="rpv-del-th1"]').trigger('click')
    await flushPromises()

    expect(deleteMock).toHaveBeenCalledWith('s1', 'r1', 'th1')
    expect(wrapper.find('[data-testid="rpv-thread-th1"]').exists()).toBe(false)
  })

  it('renders as non-blocking docked side pane in chat sidebar with run switcher', async () => {
    const wrapper = mountModal({
      docked: true,
      liveRuns: [{ runId: 'r1' }, { runId: 'r2' }],
    })
    await flushPromises()

    const root = wrapper.get('[data-testid="risk-private-modal"]')
    expect(root.element.tagName).toBe('ASIDE')
    expect(root.classes()).toContain('rpv-docked')
    expect(root.classes()).not.toContain('rpv-backdrop')
    expect(wrapper.find('[data-testid="rpv-run-bar"]').exists()).toBe(true)

    const buttons = wrapper.findAll('[data-testid="rpv-run-bar"] button')
    expect(buttons).toHaveLength(2)
    await buttons[1].trigger('click')
    expect(wrapper.emitted('select-run')?.[0]).toEqual(['r2'])
  })

  it('displays friendly member names returned by /risk-view threads API', async () => {
    threadsMock.mockResolvedValueOnce({
      data: {
        items: [{ thread_id: 'th1', member_lo: 'sup_alpha', member_hi: 'sup_beta', last_seq: 1 }],
        members: { sup_alpha: '架构主管', sup_beta: '安全主管' },
        run_status: 'completed',
      },
    })
    const wrapper = mountModal({ members: [] })
    await flushPromises()
    expect(wrapper.text()).toContain('架构主管')
    expect(wrapper.text()).toContain('安全主管')
  })
})
