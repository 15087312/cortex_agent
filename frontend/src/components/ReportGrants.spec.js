import { afterEach, describe, expect, it } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { routeFetch } from '@/test/helpers.js'
import Security from '@/pages/Security.vue'
import ReportGrants from './ReportGrants.vue'

const path = '/api/security/report-grants'
const scope = { workspace: '/tmp/owner', mode: 'control', model_id: 'large_primary' }
function grant(id) {
  return { ...scope, report_id: id, grant_id: 'current', archived: null, expires: null,
    revoked: null, active_requests: 2, revoked_requests: 0, broad_requests: 1 }
}
let page
afterEach(() => page?.unmount())

async function open(result) {
  const writes = []
  routeFetch([
    { match: '/security/status', data: { data: { state: {} } } },
    { match: '/security/audit', data: { data: { logs: [] } } },
    { match: (url, opts) => url === path && opts.method === 'GET', data: () => result },
    { match: (url, opts) => url === path && opts.method === 'POST', data: (_, opts) => {
      const body = JSON.parse(opts.body)
      writes.push(body)
      result.grants = body.report_ids.map(grant)
      return { grant_id: 'current' }
    } },
    { match: (url, opts) => url === path + '/current' && opts.method === 'DELETE', data: (url) => {
      writes.push(url)
      result.grants = result.grants.map(item => ({ ...item, revoked: 100 }))
      return { revoked: true }
    } },
  ], { strict: true })
  page = mount(Security, { global: { plugins: [createPinia()] } })
  await flushPromises()
  return { panel: page.getComponent(ReportGrants), writes }
}
const button = (name) => page.get('[data-action="' + name + '"]')

describe('Report permissions', () => {
  it('requires a deliberate grant and shows per-item questions and revocation', async () => {
    const { writes } = await open({ scope, grants: [] })
    await button('new').trigger('click')
    expect(button('issue').element.disabled).toBe(true)
    await button('sample').trigger('click')
    expect(page.get('select').element.value).toBe('1')
    await page.get('select').setValue('0')
    expect(writes).toEqual([])
    await button('issue').trigger('click')
    await flushPromises()
    const ids = Array.from({ length: 10 }, (_, i) => 'R' + String(i + 1).padStart(2, '0'))
    expect(writes).toEqual([{ ...scope, report_ids: ids, expires_at: null }])
    expect(page.findAll('details tbody tr')).toHaveLength(10)
    expect(page.get('details tbody tr').findAll('td').map(c => c.text())).toEqual(['R01', '未归档', '2', '0', '1'])
    await button('revoke').trigger('click')
    await flushPromises()
    expect(writes[1]).toBe(path + '/current')
    expect(page.text()).toContain('已撤销')
    expect(page.text()).not.toContain('直至手动撤销')
    expect(page.find('[data-action="revoke"]').exists()).toBe(false)
  })
  it('blocks duplicate IDs, traversal and a workspace change while the form is open', async () => {
    const result = { scope, grants: [] }
    const { panel, writes } = await open(result)
    await button('new').trigger('click')
    for (const bad of ['R01 r01', '../R02', 'R02.txt', '*']) {
      await page.get('textarea').setValue(bad)
      expect(button('issue').element.disabled).toBe(true)
    }
    await page.get('textarea').setValue('R01，R02')
    expect(button('issue').element.disabled).toBe(false)
    result.scope = { ...scope, workspace: '/tmp/changed' }
    await panel.vm.refresh()
    expect(button('issue').element.disabled).toBe(true)
    expect(writes).toEqual([])
  })
  it('distinguishes expired grants from grants with work remaining', async () => {
    await open({ scope, grants: [{ ...grant('R03'), expires: 100 }] })
    expect(page.text()).toContain('已到期')
    expect(page.text()).toContain('到期时间')
    expect(page.find('[data-action="revoke"]').exists()).toBe(false)
  })
  it('preserves revocation while plan mode prevents new grants', async () => {
    await open({ scope: { ...scope, mode: 'plan' }, grants: [grant('R09')] })
    expect(button('new').element.disabled).toBe(true)
    expect(button('revoke').element.disabled).toBe(false)
    expect(page.text()).toContain('环境不匹配')
  })
  it('does not assume a failed or incomplete read means authorization', async () => {
    await open({})
    expect(button('new').element.disabled).toBe(true)
    expect(page.get('[role="alert"]').text()).toContain('无法核对授权')
  })
})
