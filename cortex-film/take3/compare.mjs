// Both unmodified clients share the same running backend. No routes are mocked.
import {chromium} from '../../frontend/node_modules/playwright/index.mjs'
import fs from 'node:fs/promises'
import {fileURLToPath} from 'node:url'
import assert from 'node:assert/strict'
process.chdir(fileURLToPath(new URL('../work/code',import.meta.url)))
const browser=await chromium.launch({channel:'chrome'})
const rowsSel='.card.dash-mt .data-table tbody tr'
const capture=async(name,port)=>{
 const page=await browser.newPage({viewport:{width:1232,height:760},deviceScaleFactor:2,locale:'zh-CN',timezoneId:'Asia/Shanghai'})
 await page.addInitScript(()=>{for(let [k,v] of Object.entries({cortex_theme:'dark',cortex_locale:'zh',cortex_legal_accepted_v1:1,cortex_sensitive_setup_prompted_v1:1}))localStorage.setItem(k,String(v))})
 page.setDefaultTimeout(8000)
 const resp=page.waitForResponse(r=>r.url().includes('/tools/events?'))
 await page.goto('http://127.0.0.1:'+port+'/#/tools')
 const ev=(await (await resp).json()).data.events.map(({tool,timestamp,datetime,success})=>({tool,timestamp,datetime,success}))
 const rows=page.locator(rowsSel)
 await rows.first().waitFor()
 await page.waitForTimeout(550)
 assert.equal(await rows.count(),ev.length)
 await rows.last().scrollIntoViewIfNeeded()
 await page.waitForTimeout(400)
 const result=await rows.evaluateAll(rs=>rs.map(r=>[...r.cells].map(c=>c.innerText)))
 const rect=await rows.last().locator('td').evaluateAll(cells=>cells.map(c=>c.getBoundingClientRect().toJSON()))
 await page.screenshot({path:'frames/'+name+'.png',caret:'hide'})
 return {ev,result,rect}
}
try {
 const [a,b]=await Promise.all([capture('original',18947),capture('fixed',18946)])
 assert.deepEqual(a.ev,b.ev)
 const expected=b.ev.map(e=>[e.tool,new Date(e.timestamp*1000).toLocaleTimeString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false,hour:'2-digit',minute:'2-digit',second:'2-digit'})])
 const compare={events:b.ev,expected,original:a.result,fixed:b.result}
 console.log(JSON.stringify(compare),a.rect,b.rect)
 await fs.writeFile('compare.json',JSON.stringify(compare,null,2))
 assert.deepEqual(b.result,expected)
 assert.notDeepEqual(a.result,expected)
 assert.equal(b.ev.length,1)
 assert.equal(b.ev[0].tool,'calc_expr')
 console.log('PASS / same backend, same event, both cells verified.')
} finally{await browser.close()}
