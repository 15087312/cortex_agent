import { test, expect } from '@playwright/test'
import { setupSpaMocks } from './spa-fixtures.js'

const ARTIFACT_SHOT_DIR = process.env.CORTEX_VISUAL_AUDIT_DIR || ''

async function maybeShot(page, name) {
  if (!ARTIFACT_SHOT_DIR) return
  await page.screenshot({ path: `${ARTIFACT_SHOT_DIR}/${name}.png`, fullPage: false })
}

function parseRgb(str) {
  const m = String(str || '').match(/rgba?\((\d+),\s*(\d+),\s*(\d+)/)
  if (!m) return null
  return [Number(m[1]), Number(m[2]), Number(m[3])]
}

function colorDistance(a, b) {
  if (!a || !b) return 999
  return Math.abs(a[0] - b[0]) + Math.abs(a[1] - b[1]) + Math.abs(a[2] - b[2])
}

test('设计令牌统一性：亮暗主题 color-scheme 切换 & Skydive 危险按钮对比度正常', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 })
  await setupSpaMocks(page)
  await page.route('**/api/stream/pet/skydive/v2/session/status', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        success: true,
        data: { active: true, session: { state: 'running', goal: '演示视觉一致性' }, task_plan: { revision: 1, summary: '2 步', items: [{ id: 1, title: '打开应用', status: 'done' }, { id: 2, title: '校验界面', status: 'in_progress' }] }, audit: [{ ts: Date.now() / 1000, kind: 'click', status: 'ok', detail: '已点击目标' }] },
      }),
    }),
  )

  await page.goto('/#/skydive', { waitUntil: 'domcontentloaded' })
  // 显式等待真实内容与危险按钮挂载（杜绝静默跳过对比度断言）
  const dangerBtn = page.locator('.skydive-page button.btn-danger').first()
  await expect(dangerBtn).toBeVisible({ timeout: 10_000 })
  await page.waitForTimeout(350)

  const lightScheme = await page.evaluate(() => getComputedStyle(document.documentElement).colorScheme)
  expect(lightScheme).toContain('light')

  // 证伪旧缺陷：Skydive 的 .btn-danger 不得出现红底红字
  const colors = await dangerBtn.evaluate((el) => {
    const cs = getComputedStyle(el)
    return { color: cs.color, bg: cs.backgroundColor }
  })
  expect(colorDistance(parseRgb(colors.color), parseRgb(colors.bg))).toBeGreaterThan(250)
  await maybeShot(page, 'skydive_light')

  // 切换到暗色主题并断言 color-scheme 同步为 dark
  await page.locator('.theme-toggle').click()
  await page.waitForTimeout(250)
  const darkScheme = await page.evaluate(() => getComputedStyle(document.documentElement).colorScheme)
  expect(darkScheme).toContain('dark')
  await maybeShot(page, 'skydive_dark')
})

test('Chat 表情包/语音消息渲染、XSS 拦截、断图降级与亮暗截图', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 })
  await setupSpaMocks(page, {
    messagesBySession: {
      'sess-alpha': [
        { role: 'user', content: '给我发个表情包和语音吧' },
        {
          role: 'assistant',
          content: '好的，马上安排！',
          metadata: { identity_name: '总指挥' },
        },
        {
          role: 'assistant',
          content: '😄 [开心] 祝你写代码顺顺利利',
          metadata: {
            identity_name: '总指挥',
            kind: 'sticker',
            sticker: { id: 'happy', label: '开心', emoji: '😄', caption: '写代码顺利' },
          },
        },
        {
          role: 'assistant',
          content: '⚠️ [broken]',
          metadata: {
            identity_name: '总指挥',
            kind: 'sticker',
            sticker: { id: 'bad', label: 'bad', emoji: '🥺', image_url: 'javascript:alert(1)' },
          },
        },
        {
          role: 'assistant',
          content: '🔊 晚上好，今天辛苦了。',
          metadata: {
            identity_name: '总指挥',
            kind: 'voice',
            voice: { audio_url: '/audio/demo.mp3', text: '晚上好，今天辛苦了。' },
          },
        },
      ],
    },
  })

  await page.goto('/#/chat', { waitUntil: 'domcontentloaded' })
  await page.locator('.session-title', { hasText: '架构评审讨论' }).first().click()
  await expect(page.locator('[data-test="sticker-bubble"]')).toHaveCount(2)
  await expect(page.locator('[data-test="voice-bubble"]')).toHaveCount(1)
  await expect(page.locator('img.sticker-img')).toHaveCount(0)
  await expect(page.locator('[data-test="voice-bubble"] audio')).toHaveAttribute('src', '/audio/demo.mp3')
  await maybeShot(page, 'chat_light')

  await page.locator('.theme-toggle').click()
  await page.waitForTimeout(150)
  await maybeShot(page, 'chat_dark')
})

test('Pet 页面中文 IME Enter 不误发，并验证亮暗主题与空态渲染', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 })
  await setupSpaMocks(page)
  await page.route('**/api/stream/pet/**', (route) => {
    const u = route.request().url()
    if (u.includes('/config')) return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ success: true, data: { loop_type: 'custom', tools_enabled: true, tools_whitelist: [], max_loop_rounds: 5, min_think_interval: 5, voice_enabled: true } }) })
    if (u.includes('/personas')) return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ success: true, data: { items: [{ id: 1, name: '小皮', prompt: '友好助手' }], active_id: 1 } }) })
    if (u.includes('/history')) return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ success: true, data: { items: [{ id: 1, role: 'assistant', content: '嗨，今天想聊点什么？' }] } }) })
    if (u.includes('/memory')) return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ success: true, data: { items: [] } }) })
    if (u.includes('/voice/status')) return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ success: true, data: { running: false, state: 'idle', always_on_allowed: false } }) })
    if (u.includes('/window')) return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ success: true, data: { running: false } }) })
    if (u.includes('/events')) return route.fulfill({ status: 200, contentType: 'text/event-stream', body: '' })
    return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ success: true, data: {} }) })
  })

  await page.goto('/#/pet', { waitUntil: 'domcontentloaded' })
  await page.route('**/api/config', (route) => {
    if (route.request().method() === 'GET') {
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ success: true, data: { DESKTOP_PET_ENABLED: true, EXECUTION_MODE: 'edit', APP_ENV: 'dev' } }),
      })
    }
    return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ success: true, data: {} }) })
  })
  await page.reload({ waitUntil: 'domcontentloaded' })
  const input = page.locator('.pet-input')
  await expect(input).toBeEnabled({ timeout: 10_000 })
  await input.fill('你好')
  await input.dispatchEvent('keydown', { key: 'Enter', isComposing: true, bubbles: true, cancelable: true })
  await expect(input).toHaveValue('你好')
  await page.waitForTimeout(300)
  await maybeShot(page, 'pet_light')

  await page.locator('.theme-toggle').click()
  await page.waitForTimeout(250)
  await maybeShot(page, 'pet_dark')
})

test('桌宠悬浮窗 pet/index.html 统一石墨/珍珠视觉令牌且动作接口正常', async ({ page }) => {
  await page.setViewportSize({ width: 520, height: 520 })
  await page.route('**/stream/pet/**', (route) =>
    route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ success: true, data: {} }) }),
  )
  await page.route('**/config/client-session', (route) =>
    route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ success: true, data: { session_token: 'mock' } }) }),
  )
  const errors = []
  page.on('pageerror', (e) => errors.push(String(e)))

  await page.goto('/pet/index.html', { waitUntil: 'domcontentloaded' })
  await page.evaluate(() => {
    window.__setPetDisplayMode && window.__setPetDisplayMode('bar_only')
    window.__runPetAction && window.__runPetAction({ action: 'expression', expression: 'happy', mood_emoji: '😄', text: '风格已统一啦' })
  })
  await page.waitForTimeout(150)

  const segBg = await page.locator('.seg-btn.active').first().evaluate((el) => getComputedStyle(el).backgroundColor)
  // 珍珠白 rgb(245, 247, 250)，而非旧版霓虹青 #38bdf8
  expect(segBg).toBe('rgb(245, 247, 250)')
  const sendBg = await page.locator('#send-btn').evaluate((el) => getComputedStyle(el).backgroundColor)
  expect(sendBg).toBe('rgb(245, 247, 250)')
  await maybeShot(page, 'pet_dock_dark')
  expect(errors).toEqual([])
})

test('移动端 390x844 Chat 会话栏默认收起，主输入区不水平溢出', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  await setupSpaMocks(page)
  await page.goto('/#/chat', { waitUntil: 'domcontentloaded' })
  await expect(page.locator('.session-list.collapsed')).toBeVisible({ timeout: 10_000 })
  await expect(page.locator('.chat-input-field')).toBeVisible()
  const overflow = await page.evaluate(() => ({
    scrollW: document.documentElement.scrollWidth,
    clientW: document.documentElement.clientWidth,
  }))
  expect(overflow.scrollW).toBeLessThanOrEqual(overflow.clientW + 1)
})
