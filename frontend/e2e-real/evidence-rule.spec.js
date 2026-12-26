import { test, expect } from '@playwright/test'
import { execFileSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import path from 'node:path'

// 真机验收：防编造规则是否真的进入每一轮 prompt（读真实后端日志，不看 mock）
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..')
const PY = path.join(ROOT, '.venv311/bin/python')
const DB = path.join(ROOT, 'data/memory.db')
const LOG = path.join(ROOT, 'data/logs/modules/thinking/core/workflow_thinker.log')

function dbTruth(sql) {
  return execFileSync(PY, [
    '-c',
    `import sqlite3,json;c=sqlite3.connect(${JSON.stringify(DB)});c.row_factory=sqlite3.Row;print(json.dumps(dict(c.execute(${JSON.stringify(sql)}).fetchone() or {}),ensure_ascii=False))`,
  ], { encoding: 'utf8' }).trim()
}

function logText() {
  return execFileSync('cat', [LOG], { encoding: 'utf8' })
}

async function getSessionToken(page) {
  return page.evaluate(async () => {
    const r = await fetch('/api/config/client-session', { method: 'POST', cache: 'no-store' })
    if (!r.ok) throw new Error(`client-session failed: HTTP ${r.status}`)
    const j = await r.json()
    return j?.data?.session_token || ''
  })
}

async function withAgentMode(page, fn) {
  const token = await getSessionToken(page)
  const origMode = await page.evaluate(async (tok) => {
    const headers = tok ? { 'X-API-Key': tok } : {}
    const r = await fetch('/api/config', { headers })
    if (!r.ok) throw new Error(`GET /api/config failed: HTTP ${r.status}`)
    const j = await r.json()
    return j?.data?.CORTEX_MODE || 'agent'
  }, token)

  const switched = String(origMode).toLowerCase() !== 'agent'
  if (switched) {
    const ok = await page.evaluate(async (tok) => {
      const headers = { 'Content-Type': 'application/json' }
      if (tok) headers['X-API-Key'] = tok
      const r = await fetch('/api/config/CORTEX_MODE', {
        method: 'PUT',
        headers,
        body: JSON.stringify({ value: 'agent' }),
      })
      return r.ok
    }, token)
    expect(ok).toBe(true)
  }

  try {
    return await fn(token)
  } finally {
    if (switched) {
      const freshTok = await getSessionToken(page).catch(() => token)
      await page.evaluate(async ({ tok, mode }) => {
        const headers = { 'Content-Type': 'application/json' }
        if (tok) headers['X-API-Key'] = tok
        await fetch('/api/config/CORTEX_MODE', {
          method: 'PUT',
          headers,
          body: JSON.stringify({ value: mode }),
        }).catch(() => {})
      }, { tok: freshTok, mode: origMode })
    }
  }
}

async function deleteSessionIfNew(page, prevSid, token) {
  const latest = JSON.parse(dbTruth(
    `select session_id from chat_sessions order by created_at desc limit 1`
  ))
  if (latest?.session_id && latest.session_id !== prevSid) {
    const freshTok = await getSessionToken(page).catch(() => token)
    await page.evaluate(async ({ id, tok }) => {
      const headers = tok ? { 'X-API-Key': tok } : {}
      await fetch(`/api/stream/session/${encodeURIComponent(id)}`, {
        method: 'DELETE',
        headers,
      }).catch(() => {})
    }, { id: latest.session_id, tok: freshTok })
  }
}

async function enterApp(page) {
  await page.goto('/', { waitUntil: 'networkidle' })
  const agree = page.getByRole('button', { name: '已知晓并同意继续使用' })
  if (await agree.count()) await agree.click()
  const closeWizard = page.locator('.modal-overlay button', { hasText: /跳过|稍后|关闭|Skip|Close/ }).first()
  if (await closeWizard.count()) {
    await closeWizard.click().catch(() => {})
  }
  await expect(page.locator('.status-bar .status-dot.healthy')).toBeVisible({ timeout: 30_000 })
  await expect(page.locator('.chat-header-title')).toBeVisible()
}

test('真实一轮：防编造规则注入本轮 prompt（读真机日志验证效果）', async ({ page }) => {
  const before = (logText().match(/\[TaskContract\] evidence_rule 已注入/g) || []).length

  await enterApp(page)
  const prevLatest = JSON.parse(dbTruth(
    `select session_id from chat_sessions order by created_at desc limit 1`
  ))
  const prevSid = prevLatest?.session_id || ''

  await withAgentMode(page, async (token) => {
    try {
      await page.getByRole('button', { name: /\+\s*新建会话/ }).click()
      await page.locator('.chat-input-field').fill('请只回复四个字：验证成功。')
      await page.locator('.chat-send-btn').click()

      // 真机等待：日志里出现本轮的契约注入（模型调用之前发生，与模型 API 成功与否无关）
      await expect.poll(() => {
        const txt = logText()
        const after = (txt.match(/\[TaskContract\] evidence_rule 已注入/g) || []).length
        return after - before
      }, { timeout: 60_000 }).toBeGreaterThan(0)

      // 效果验证：注入后的契约长度必须大于"未注入规则"的基线（空契约 329 字符）。
      // 这是真实运行时数值，不是 mock：回退接线后本断言会失败。
      const injected = logText().match(/\[TaskContract\] evidence_rule 已注入[^"\n]*/g) || []
      const last = injected.at(-1)
      expect(last).toMatch(/tier=large/)
      const len = Number(last.match(/len=(\d+)/)[1])
      expect(len).toBeGreaterThan(400)

      // 页面必须正常（即使外部模型 API 临时故障，也不应白屏/崩溃）
      await expect(page.locator('.chat-header-title')).toBeVisible()
      await expect(page.locator('.chat-input-field')).toBeVisible()

      await page.screenshot({ path: 'e2e-real/05-evidence-rule-injected.png', fullPage: true })
    } finally {
      await deleteSessionIfNew(page, prevSid, token)
    }
  })
})
