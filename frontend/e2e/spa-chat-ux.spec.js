import { test, expect } from '@playwright/test'
import { setupSpaMocks } from './spa-fixtures.js'

test('完整 SPA Chat：中文输入法合成期间 Enter 不误发，合成结束后正常发送', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 })
  await setupSpaMocks(page)
  await page.goto('/#/chat', { waitUntil: 'domcontentloaded' })

  const field = page.locator('.chat-input-field')
  await expect(field).toBeVisible()
  await field.fill('测试中文输入法')

  // 模拟 IME 合成中按 Enter
  await field.dispatchEvent('keydown', { key: 'Enter', isComposing: true, bubbles: true, cancelable: true })
  await expect(field).toHaveValue('测试中文输入法')

  // 合成结束后按 Enter 发送（输入框被清空）
  await field.press('Enter')
  await expect(field).toHaveValue('')
})

test('多会话切换保留各自未发草稿，图片点击打开灯箱并支持 Esc 与遮罩关闭', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 })
  await setupSpaMocks(page)
  await page.goto('/#/chat', { waitUntil: 'domcontentloaded' })

  // 选中会话 A（含图片附件）
  await page.locator('.session-title', { hasText: '架构评审讨论' }).first().click()
  const field = page.locator('.chat-input-field')
  await field.fill('会话A的未发送草稿')

  // 验证消息图片点击打开灯箱，Esc 关闭
  const msgImg = page.locator('.message img').first()
  await expect(msgImg).toBeVisible()
  await msgImg.click()
  const lightbox = page.locator('[data-testid="image-lightbox"]')
  await expect(lightbox).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(lightbox).toBeHidden()

  // 再次打开灯箱，点击遮罩关闭
  await msgImg.click()
  await expect(lightbox).toBeVisible()
  await lightbox.click({ position: { x: 10, y: 10 } })
  await expect(lightbox).toBeHidden()

  // 切到会话 B 输入草稿 B，再切回会话 A 校验草稿保留
  await page.locator('.session-title', { hasText: '前端性能优化' }).first().click()
  await expect(field).toHaveValue('')
  await field.fill('会话B的草稿内容')

  await page.locator('.session-title', { hasText: '架构评审讨论' }).first().click()
  await expect(field).toHaveValue('会话A的未发送草稿')
})

test('从 Dashboard 点击会话跳转 Chat（KeepAlive 激活）正确切换到目标会话', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 })
  await setupSpaMocks(page)

  // 先挂载一次 Chat（进入 KeepAlive 缓存），再切到 Dashboard
  await page.goto('/#/chat', { waitUntil: 'domcontentloaded' })
  await expect(page.locator('.chat-input-field')).toBeVisible()

  await page.goto('/#/dashboard', { waitUntil: 'domcontentloaded' })
  const dashRow = page.locator('tr.dash-session-row', { hasText: '前端性能优化' }).first()
  await expect(dashRow).toBeVisible({ timeout: 10_000 })
  await dashRow.locator('button').click()

  await expect(page).toHaveURL(/#\/chat/)
  await expect(page.locator('.chat-header-title')).toContainText('前端性能优化')
})
