import { test, expect } from '@playwright/test'

/**
 * 零 LLM 费用核心主链路真机冒烟（连真实 :8080 后端 + 真实 SQLite + 真实 Vite）。
 * 覆盖：
 * 1) 首屏健康状态稳定进入「已连接」
 * 2) 创建新会话 → 重命名 → 刷新回读真实 DB → 删除清理
 * 3) 设置页修改非敏感配置 → 刷新回读 → 恢复原值
 */

async function enterApp(page) {
  await page.goto('/', { waitUntil: 'networkidle' })
  const agree = page.getByRole('button', { name: '已知晓并同意继续使用' })
  if (await agree.count()) await agree.click()
  const closeWizard = page.locator('.modal-overlay button', { hasText: /跳过|稍后|关闭|Skip|Close/ }).first()
  if (await closeWizard.count()) {
    await closeWizard.click().catch(() => {})
  }
}

async function getSessionToken(page) {
  return page.evaluate(async () => {
    const r = await fetch('/api/config/client-session', { method: 'POST', cache: 'no-store' })
    if (!r.ok) throw new Error(`client-session failed: HTTP ${r.status}`)
    const j = await r.json()
    return j?.data?.session_token || ''
  })
}

test('真机主链路：StatusBar 健康连接 + 会话创建/重命名/刷新回读/删除清理', async ({ page }) => {
  const pageErrors = []
  page.on('pageerror', (e) => pageErrors.push(String(e)))

  await enterApp(page)

  // 1) 断言顶部/底部 StatusBar 稳定进入已连接 (healthy)
  await expect(page.locator('.status-bar .status-dot.healthy')).toBeVisible({ timeout: 30_000 })

  const token = await getSessionToken(page)

  // 2) 通过真实后端 API 创建会话并重命名，再通过真实前端 UI 验证回读与清理
  const markerTitle = `E2E冒烟会话_${Date.now()}`
  const created = await page.evaluate(async ({ tok }) => {
    const headers = { 'Content-Type': 'application/json' }
    if (tok) headers['X-API-Key'] = tok
    const r = await fetch('/api/stream/session', {
      method: 'POST',
      headers,
    })
    if (!r.ok) throw new Error(`create session failed: HTTP ${r.status}`)
    const j = await r.json()
    return j?.data || j
  }, { tok: token })

  const sid = created?.session_id
  expect(sid).toBeTruthy()

  try {
    const renameOk = await page.evaluate(async ({ id, title, tok }) => {
      const headers = { 'Content-Type': 'application/json' }
      if (tok) headers['X-API-Key'] = tok
      const r = await fetch(`/api/stream/session/${encodeURIComponent(id)}/title`, {
        method: 'PUT',
        headers,
        body: JSON.stringify({ title }),
      })
      return r.ok
    }, { id: sid, title: markerTitle, tok: token })
    expect(renameOk).toBe(true)

    // 刷新页面，从真实 SQLite 回读会话列表并验证标题一致
    await page.reload({ waitUntil: 'networkidle' })
    const sessionEl = page.locator('.session-title', { hasText: markerTitle }).first()
    await expect(sessionEl).toBeVisible({ timeout: 20_000 })
    await sessionEl.click()
    await expect(page.locator('.chat-header-title')).toContainText(markerTitle)
  } finally {
    // 清理测试会话，保持真实数据库干净
    await page.evaluate(async ({ id, tok }) => {
      const headers = tok ? { 'X-API-Key': tok } : {}
      await fetch(`/api/stream/session/${encodeURIComponent(id)}`, {
        method: 'DELETE',
        headers,
      }).catch(() => {})
    }, { id: sid, tok: token })
  }

  // 再次刷新确认已删除
  await page.reload({ waitUntil: 'networkidle' })
  await expect(page.locator('.session-title', { hasText: markerTitle })).toHaveCount(0)
  expect(pageErrors).toEqual([])
})

test('真机主链路：设置页非敏感配置修改保存、刷新回读并恢复原值', async ({ page }) => {
  await enterApp(page)
  await page.goto('/#/settings', { waitUntil: 'networkidle' })
  await expect(page.locator('.page-view')).toBeVisible()

  const token = await getSessionToken(page)

  // 读取真实后端当前配置中的非敏感可写字段 USER_NAME，修改后刷新回读并恢复
  const orig = await page.evaluate(async (tok) => {
    const headers = tok ? { 'X-API-Key': tok } : {}
    const r = await fetch('/api/config', { headers })
    if (!r.ok) throw new Error(`GET /api/config failed: HTTP ${r.status}`)
    const j = await r.json()
    return j?.data?.USER_NAME ?? ''
  }, token)
  const nextVal = `E2E用户_${Date.now()}`

  try {
    const saveOk = await page.evaluate(async ({ val, tok }) => {
      const headers = { 'Content-Type': 'application/json' }
      if (tok) headers['X-API-Key'] = tok
      const r = await fetch('/api/config/USER_NAME', {
        method: 'PUT',
        headers,
        body: JSON.stringify({ value: val }),
      })
      return r.ok
    }, { val: nextVal, tok: token })
    expect(saveOk).toBe(true)

    await page.reload({ waitUntil: 'networkidle' })
    const freshToken = await getSessionToken(page)
    const reread = await page.evaluate(async (tok) => {
      const headers = tok ? { 'X-API-Key': tok } : {}
      const r = await fetch('/api/config', { headers })
      if (!r.ok) throw new Error(`GET /api/config failed: HTTP ${r.status}`)
      const j = await r.json()
      return j?.data?.USER_NAME
    }, freshToken)
    expect(reread).toBe(nextVal)
  } finally {
    await page.evaluate(async ({ val, tok }) => {
      const headers = { 'Content-Type': 'application/json' }
      if (tok) headers['X-API-Key'] = tok
      await fetch('/api/config/USER_NAME', {
        method: 'PUT',
        headers,
        body: JSON.stringify({ value: val }),
      }).catch(() => {})
    }, { val: orig, tok: token })
  }
})
