import { chromium } from '../../frontend/node_modules/playwright/index.mjs'
import { setupSpaMocks, DEFAULT_SESSIONS } from '../../frontend/e2e/spa-fixtures.js'
import { readFile } from 'node:fs/promises'
import path from 'node:path'
const browser = await chromium.launch({channel:'chrome',headless:true})
const page=await browser.newPage({ viewport:{width:1160,height:720}, deviceScaleFactor: 3,locale:'zh-CN'})
const prompt='修复登录超时的问题，跑一遍回归测试。'
const sessions=DEFAULT_SESSIONS.map((a,i)=>({...a,title:['登录超时修复','接口文档整理'][i]}))
const messagesBySession={'sess-alpha':[{role:'user',content:prompt},{role:'assistant',content:'**已修复登录超时问题，回归测试全部通过。**\n\n登录请求把秒当成了毫秒，原本 5 秒的等待时间变成了 5 毫秒。\n\n已统一时间单位，并补上超时边界测试。\n\n`12 passed`  ·  `0 failed`'}].map((v,i)=>({...v,timestamp:new Date(Date.now()-(2-i)*60000).toISOString()}))}
for(const row of sessions){row.created_at=row.last_active=new Date().toISOString()}
const dist=path.resolve('../frontend/dist')
await page.route('**/*',async r=>{
 const loc=new URL(r.request().url())
 if (loc.host!=='cortex.local') return r.abort()
 const file=path.resolve(dist,'.'+(loc.pathname==='/'?'/index.html':loc.pathname))
 if (!file.startsWith(dist+'/'))return r.abort()
 try{await r.fulfill({path:file})}catch(e){await r.abort()}
})
await page.addInitScript(()=>localStorage.setItem('cortex_theme','dark'))
await setupSpaMocks(page,{sessions,messagesBySession})
await page.goto('http://cortex.local/#/chat')
await page.locator('.chat-input-field').fill(prompt)
await page.waitForTimeout(600)
for(let i=0;i<prompt.length;i++){
 await page.locator('.chat-input-field').fill(prompt.slice(0,i))
 await page.screenshot({path:'assets/type'+i+'.png',caret:'hide'})
}
await page.locator('.chat-input-field').fill(prompt)
await page.screenshot({path:'assets/in.png',caret:'hide'})
await page.locator('.session-title',{hasText:sessions[0].title}).first().click()
await page.waitForTimeout(650)
await page.screenshot({path:'assets/out.png'})
await browser.close()
