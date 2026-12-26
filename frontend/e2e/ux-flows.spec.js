import { test, expect } from '@playwright/test'

test('IME 输入法合成中按 Enter 不误发送，合成结束后 Enter 正常发送', async ({ page }) => {
  await page.goto('/e2e/chat-input.html')
  const field = page.locator('.chat-input-field')
  await field.fill('你好')

  // 模拟中文输入法合成期间按 Enter
  await field.dispatchEvent('keydown', { key: 'Enter', isComposing: true, bubbles: true, cancelable: true })
  await expect(page.locator('#last-payload')).not.toContainText('你好')

  // 模拟 keyCode=229 兼容路径
  await field.evaluate((el) => {
    const ev = new KeyboardEvent('keydown', { key: 'Enter', keyCode: 229, bubbles: true, cancelable: true })
    el.dispatchEvent(ev)
  })
  await expect(page.locator('#last-payload')).not.toContainText('你好')

  // 合成结束后按 Enter 正常发送
  await field.press('Enter')
  await expect(page.locator('#last-payload')).toContainText('你好')
})

test('多行输入高度可增长至 160px 且超出后启用内部滚动不截断', async ({ page }) => {
  await page.goto('/e2e/chat-input.html')
  const field = page.locator('.chat-input-field')
  const manyLines = Array.from({ length: 12 }, (_, i) => `第 ${i + 1} 行测试文本`).join('\n')
  await field.fill(manyLines)
  const metrics = await field.evaluate((el) => ({
    maxHeight: getComputedStyle(el).maxHeight,
    overflowY: getComputedStyle(el).overflowY,
    clientHeight: el.clientHeight,
    scrollHeight: el.scrollHeight,
  }))
  expect(metrics.maxHeight).toBe('160px')
  expect(metrics.overflowY).toBe('auto')
  expect(metrics.scrollHeight).toBeGreaterThan(metrics.clientHeight)
})

test('上传非图片文件显示完整文件名条而非 64px 截断方块', async ({ page }) => {
  await page.goto('/e2e/chat-input.html')
  const fileInput = page.locator('input[type="file"]')
  await fileInput.setInputFiles({
    name: 'architecture-review-notes.txt',
    mimeType: 'text/plain',
    buffer: Buffer.from('hello world'),
  })
  const chip = page.locator('.chat-attachment-item.is-file')
  await expect(chip).toBeVisible()
  await expect(chip).toContainText('architecture-review-notes.txt')
  const box = await chip.boundingBox()
  expect(box.width).toBeGreaterThan(100)
})
