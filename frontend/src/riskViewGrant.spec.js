import { describe, it, expect, vi, afterEach } from 'vitest'
import { createRiskViewGrant } from './riskViewGrant.js'
import { endpoints } from '@/api.js'

function deferred() {
  let resolve, reject
  const promise = new Promise((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

describe('createRiskViewGrant', () => {
  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('同一 (sid, rid) 复用缓存 token，不重复签发', async () => {
    const grantSpy = vi.spyOn(endpoints, 'riskViewGrant').mockResolvedValue({
      data: { view_token: 'tok-1' },
    })
    vi.spyOn(endpoints, 'riskViewRevoke').mockResolvedValue({})

    const g = createRiskViewGrant()
    const t1 = await g.acquire('s1', 'r1')
    const t2 = await g.acquire('s1', 'r1')

    expect(t1).toBe('tok-1')
    expect(t2).toBe('tok-1')
    expect(g.token).toBe('tok-1')
    expect(grantSpy).toHaveBeenCalledTimes(1)
  })

  it('竞态防泄漏：A 请求在途时调用 clear()，A 迟到返回必须立即 revoke 且不写入 token', async () => {
    const dA = deferred()
    vi.spyOn(endpoints, 'riskViewGrant').mockReturnValueOnce(dA.promise)
    const revokeSpy = vi.spyOn(endpoints, 'riskViewRevoke').mockResolvedValue({})

    const g = createRiskViewGrant()
    const pA = g.acquire('sA', 'rA')
    g.clear()

    dA.resolve({ data: { view_token: 'tok-stale-A' } })
    const res = await pA

    expect(res).toBe('')
    expect(g.token).toBe('')
    expect(revokeSpy).toHaveBeenCalledWith('sA', 'rA', 'tok-stale-A', g.windowId)
  })

  it('竞态防泄漏：A 在途时切换到 B，B 先返回后 A 迟到返回，自动回收 A 且不覆盖 B', async () => {
    const dA = deferred()
    const dB = deferred()
    vi.spyOn(endpoints, 'riskViewGrant')
      .mockReturnValueOnce(dA.promise)
      .mockReturnValueOnce(dB.promise)
    const revokeSpy = vi.spyOn(endpoints, 'riskViewRevoke').mockResolvedValue({})

    const g = createRiskViewGrant()
    const pA = g.acquire('sA', 'rA')
    const pB = g.acquire('sB', 'rB')

    dB.resolve({ data: { view_token: 'tok-B' } })
    expect(await pB).toBe('tok-B')
    expect(g.token).toBe('tok-B')

    dA.resolve({ data: { view_token: 'tok-A' } })
    expect(await pA).toBe('')
    expect(g.token).toBe('tok-B')
    expect(revokeSpy).toHaveBeenCalledWith('sA', 'rA', 'tok-A', g.windowId)
  })

  it('clear() 撤销当前有效 grant 并容错处理 revoke 异常', async () => {
    vi.spyOn(endpoints, 'riskViewGrant').mockResolvedValue({
      data: { view_token: 'tok-live' },
    })
    const revokeSpy = vi.spyOn(endpoints, 'riskViewRevoke').mockRejectedValue(new Error('offline'))

    const g = createRiskViewGrant()
    await g.acquire('s1', 'r1')
    expect(g.token).toBe('tok-live')

    await expect(g.clear()).resolves.toBeUndefined()
    expect(g.token).toBe('')
    expect(revokeSpy).toHaveBeenCalledWith('s1', 'r1', 'tok-live', g.windowId)
  })
})
