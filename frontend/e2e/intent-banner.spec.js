import { test, expect } from '@playwright/test'

// 可视化冒烟：真实 Chromium + 真实 CSS 渲染提问框/审批框。
// 断言计算样式与布局（jsdom 无法覆盖），并落一张截图便于人工确认。
test('提问框/审批框真实可见，选项可点击并回传载荷', async ({ page }) => {
  await page.goto('/e2e/intent-banner.html')

  // ── 提问框 ──
  const intent = page.locator('#intent-host .intent-box')
  await expect(intent).toBeVisible()
  await expect(intent).toContainText('用哪个框架？')
  const options = intent.locator('button')
  await expect(options).toHaveCount(2)
  await expect(options.nth(0)).toBeVisible()
  await expect(options.nth(1)).toBeVisible()

  // 真实计算样式：框有可见边框/背景，不是 0 尺寸
  const style = await intent.evaluate((el) => {
    const s = getComputedStyle(el)
    const r = el.getBoundingClientRect()
    return { border: s.borderTopWidth, bg: s.backgroundColor, w: r.width, h: r.height }
  })
  expect(parseFloat(style.border)).toBeGreaterThan(0)
  expect(style.bg).not.toBe('rgba(0, 0, 0, 0)')
  expect(style.w).toBeGreaterThan(100)
  expect(style.h).toBeGreaterThan(40)

  await options.nth(1).click()
  await expect(page.locator('#last-event')).toContainText('answer-intent')
  await expect(page.locator('#last-event')).toContainText('req_intent_1')
  await expect(page.locator('#last-event')).toContainText('React')

  // ── 审批框 ──
  const approval = page.locator('#approval-host .approval-box')
  await expect(approval).toBeVisible()
  await expect(approval).toContainText('exec_command')
  await expect(approval).toContainText('rm -rf build')
  await approval.getByRole('button').nth(1).click()
  await expect(page.locator('#last-event')).toContainText('approve')
  await expect(page.locator('#last-event')).toContainText('req_approval_1')
  await expect(page.locator('#last-event')).toContainText('true')

  await page.screenshot({ path: 'test-results/intent-banner.png', fullPage: true })
})
