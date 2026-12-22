// Run with node scripts/audit_skydive_dock.cjs in frontend. No real network or input devices.
const { JSDOM, VirtualConsole } = require('jsdom')
const { readFileSync } = require('node:fs')
const { join } = require('node:path')
const html = readFileSync(join(__dirname, '../pet/index.html'), 'utf8')
const dom = new JSDOM(html, {
  url: 'http://127.0.0.1:8080/pet/index.html',
  runScripts: 'outside-only', virtualConsole: new VirtualConsole(),
})
const w = dom.window
const element = id => w.document.getElementById(id)
const tick = () => new Promise(resolve => setTimeout(resolve, 15))
const writes = []
const check = (name, expected, actual) => console.log(expected ? 'PASS' : 'REVIEW', name, actual)
let session = null
w.WebSocket = class { close() {} }
w.ResizeObserver = class { observe() {} }
w.fetch = async (url, opts = {}) => {
  const route = url.split('/').pop()
  let ok = true
  let data = {}
  if (url.includes('/skydive/v2/session/')) {
    if (route === 'status') {
      data = {active: !!session, session}
    } else {
      const body = JSON.parse(opts.body)
      writes.push([route, body])
      if (route === 'start') {
        session = {...body, session_id: 'demo', paused: false}
        data = session
      } else if (['stop', 'approve'].includes(route)) {
        ok = false
      }
    }
  }
  return {ok, status: ok ? 200 : 401, json: async () => ok ? {success: true, data} : {detail: 'unauthorized'}}
}

async function run() {
  const script = [...w.document.scripts].find(s => !s.src && s.textContent.includes('submitCommand'))
  w.eval(script.textContent)
  await tick()
  element('channel-select').value = 'guide'
  element('cmd-input').value = '测试'
  element('send-btn').click()
  await tick()
  check('dock/start', !!session && session.allowed_region === null, writes.at(-1)?.[0])
  w.document.querySelector('[data-scope-region=left]').click()
  await tick()
  element('cmd-input').value = '查看左侧'
  element('send-btn').click()
  await tick()
  const label = element('scope-toggle-btn').textContent
  check('dock/scope', !label.includes('已限') || !!session.allowed_region,
    {label, activeRegion: session.allowed_region, route: writes.at(-1)?.[0]})
  element('stop-btn').click()
  await tick()
  const notice = element('dock-reply-text').textContent
  check('dock/stop-401', !notice.includes('已停止'), notice)
}
run().catch(err => { console.error(err); process.exitCode = 1 }).finally(() => w.close())
