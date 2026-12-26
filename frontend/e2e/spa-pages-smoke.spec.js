import { test, expect } from '@playwright/test'
import { setupSpaMocks } from './spa-fixtures.js'

const SMOKE_ROUTES = [
  '#/settings',
  '#/tools',
  '#/graph',
  '#/skydive',
  '#/security',
  '#/memory',
  '#/tasks',
  '#/skills',
]

test('核心页面全量冒烟：访问 8 个页面零未捕获异常', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 })
  await setupSpaMocks(page)

  const pageErrors = []
  page.on('pageerror', (err) => pageErrors.push(String(err)))

  for (const hash of SMOKE_ROUTES) {
    await page.goto('/' + hash, { waitUntil: 'domcontentloaded' })
    await page.waitForTimeout(150)
    await expect(page.locator('.page-view')).toBeVisible()
  }

  expect(pageErrors).toEqual([])
})

test('Graph 页面 .graph-canvas 位于可滚动容器内不裁切', async ({ page }) => {
  await page.setViewportSize({ width: 900, height: 700 })
  await setupSpaMocks(page)
  await page.goto('/#/graph', { waitUntil: 'domcontentloaded' })

  const flow = page.locator('.graph-flow')
  const canvas = page.locator('.graph-canvas')
  await expect(canvas).toBeVisible({ timeout: 10_000 })

  const metrics = await flow.evaluate((el) => ({
    overflowX: getComputedStyle(el).overflowX,
    scrollWidth: el.scrollWidth,
    clientWidth: el.clientWidth,
  }))
  expect(['auto', 'scroll']).toContain(metrics.overflowX)
  expect(metrics.scrollWidth).toBeGreaterThanOrEqual(metrics.clientWidth)
})

test('Settings 页面侧边搜索即时过滤配置分类', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 })
  await setupSpaMocks(page)
  await page.goto('/#/settings', { waitUntil: 'domcontentloaded' })

  const searchInput = page.locator('input[type="search"], input[placeholder*="搜索"], input[placeholder*="Search"]').first()
  await expect(searchInput).toBeVisible({ timeout: 10_000 })

  const tabItems = page.locator('.settings-sidebar .settings-tab')
  const beforeCount = await tabItems.count()
  await searchInput.fill('模型')
  const afterCount = await tabItems.count()
  expect(beforeCount).toBeGreaterThan(0)
  expect(afterCount).toBeGreaterThan(0)
  expect(afterCount).toBeLessThan(beforeCount)
})

test('Tools 页面缺少必填参数时拦截执行并提示错误，不发工具调用请求', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 })
  let called = false
  await setupSpaMocks(page, {
    onToolCall: () => { called = true },
  })
  await page.goto('/#/tools', { waitUntil: 'domcontentloaded' })

  const toolItem = page.locator('.tool-item', { hasText: 'read_file' }).first()
  await expect(toolItem).toBeVisible({ timeout: 10_000 })
  await toolItem.click()

  // path 为必填参数，留空直接点击执行
  const execBtn = page.locator('.tool-exec-btn button')
  await expect(execBtn).toBeVisible()
  await execBtn.click()

  // 不应触发后端调用，并出现错误提示
  expect(called).toBe(false)
  const alert = page.locator('.toast-container .alert, [role="alert"]').first()
  await expect(alert).toBeVisible()
  await expect(alert).toContainText('path')
})
