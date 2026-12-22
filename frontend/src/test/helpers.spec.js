import { afterEach, describe, expect, it } from 'vitest'
import { routeFetch } from './helpers.js'

afterEach(() => {
  delete globalThis.fetch
})

describe('routeFetch', () => {
  it('默认未命中返回空 JSON（兼容既有用例）', async () => {
    const fn = routeFetch([])
    const res = await fn('/unknown')
    expect(res.ok).toBe(true)
    expect(res.status).toBe(200)
    expect(await res.json()).toEqual({})
  })

  it('strict 模式未命中必须显式失败，不能把漏配路由伪装成 200', async () => {
    const fn = routeFetch([{ match: '/known', data: { ok: 1 } }], { strict: true })

    await expect(fn('/unknown', { method: 'POST' })).rejects.toThrow(
      /routeFetch: unmatched POST .*\/unknown/,
    )

    const res = await fn('/known')
    expect(await res.json()).toEqual({ ok: 1 })
  })
})
