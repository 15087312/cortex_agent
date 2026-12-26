import { test, expect } from '@playwright/test'
import { setupSpaMocks } from './spa-fixtures.js'

test('移动端窄视口 (390x844)：侧边栏默认收起，点汉堡展开，点遮罩或切路由自动收起', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  await setupSpaMocks(page)
  await page.goto('/#/chat', { waitUntil: 'domcontentloaded' })

  const sidebar = page.locator('nav.sidebar')
  const toggle = page.locator('.sidebar-toggle')
  await expect(toggle).toBeVisible()
  await expect(sidebar).not.toHaveClass(/\bopen\b/)

  // 点击汉堡展开侧边栏与遮罩
  await toggle.click()
  await expect(sidebar).toHaveClass(/\bopen\b/)
  const backdrop = page.locator('.sidebar-backdrop')
  await expect(backdrop).toBeVisible()

  // 点击遮罩自动收起
  await backdrop.click({ position: { x: 350, y: 400 } })
  await expect(sidebar).not.toHaveClass(/\bopen\b/)

  // 再次展开并点击设置导航项，切路由后自动收起
  await toggle.click()
  await expect(sidebar).toHaveClass(/\bopen\b/)
  await sidebar.locator('.nav-item', { hasText: /设置|Settings/ }).first().click()
  await expect(page).toHaveURL(/#\/settings/)
  await expect(sidebar).not.toHaveClass(/\bopen\b/)
})

test('亮/暗主题切换校验 --text-muted 计算色值与 StatusBar 健康指示点可见性', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 })
  await setupSpaMocks(page)
  await page.goto('/#/chat', { waitUntil: 'domcontentloaded' })

  // 等待健康状态进入 healthy，断言状态点有真实尺寸且可见
  const dot = page.locator('.status-bar .status-dot.healthy')
  await expect(dot).toBeVisible({ timeout: 10_000 })
  const dotBox = await dot.boundingBox()
  expect(dotBox.width).toBeGreaterThan(0)
  expect(dotBox.height).toBeGreaterThan(0)

  const getMutedColor = () =>
    page.evaluate(() => getComputedStyle(document.documentElement).getPropertyValue('--text-muted').trim())
  const before = await getMutedColor()
  expect(before.length).toBeGreaterThan(0)

  // 切换亮/暗主题
  await page.locator('.theme-toggle').click()
  const after = await getMutedColor()
  expect(after.length).toBeGreaterThan(0)
  expect(after).not.toBe(before)
})

test('首次启动法律协议与敏感配置向导顺序弹出不重叠，且弹窗期间拦截全局快捷键', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 })
  await setupSpaMocks(page, {
    legalAccepted: false,
    sensitiveDismissed: false,
    requiresSetup: true,
  })
  await page.goto('/#/settings', { waitUntil: 'domcontentloaded' })

  // 1) 仅弹出法律协议弹窗，敏感配置向导此时不应重叠出现
  const legalModal = page.locator('.legal-consent-modal')
  await expect(legalModal).toBeVisible({ timeout: 10_000 })
  await expect(page.locator('.modal-overlay')).toHaveCount(1)

  // 2) 弹窗打开期间按 Ctrl+K 不应把后台导航跳回 #/chat
  await page.keyboard.press('Control+k')
  await expect(page).toHaveURL(/#\/settings/)

  // 3) 同意法律协议后，才顺序拉起敏感配置向导
  await legalModal.locator('button.btn-primary').click()
  await expect(legalModal).toBeHidden()
  await expect(page.locator('.modal-overlay')).toHaveCount(1, { timeout: 10_000 })
})
