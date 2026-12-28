import { chromium } from '../work/final/service/frontend/node_modules/playwright/index.mjs'
import fs from 'node:fs/promises'
import { fileURLToPath } from 'node:url'
process.chdir(fileURLToPath(new URL('../work/recall', import.meta.url)))
const [kind='agent', previous='', label=kind] = process.argv.slice(2)
const origin = 'http://127.0.0.1:18953'
const browser = await chromium.launch({channel:'chrome',args:['--mute-audio', '--disable-background-timer-throttling']})
const page = await browser.newPage({
  viewport:{width:1344,height:840}, deviceScaleFactor:2, locale:'zh-CN', timezoneId:'Asia/Shanghai',
  recordVideo:{dir:'raw',size:{width:1344,height:840}}
})
await page.addInitScript(()=>{for (const [k,v] of Object.entries({
  cortex_theme:'dark',cortex_locale:'zh',cortex_legal_accepted_v1:1,cortex_sensitive_setup_prompted_v1:1
}))localStorage.setItem(k,String(v))})
const wait = ms=>page.waitForTimeout(ms)
const snap = name=>page.screenshot({path:'frames/'+label+'-'+name+'.png',caret:'hide'})
const log = (...parts)=>console.log(new Date().toISOString(), ...parts)
const file = await fs.open(label+'.events.jsonl','a')
let done=false, sent=false, sid='', pending='', reviews=0
const prompts = {
 agent:'我想做一个 dsh 的小插件，解决一个真实问题。',
 risk:'如果照这个方案做，最可能在哪里翻车？当前草案是 DSH 会话交接插件，有 tool/result 就列为完成。请一位主管支持最小实现，一位主管检查中断场景。先在黑板发提案，需要时私聊同事并让专家在工作区查证，说明是哪条实际证据改变了正式答复。工作区 /Users/abc/PycharmProjects/ai_backend/cortex-film/work/final/case/复现记录.txt 是刚跑过的实际测试和源码；请主管在讨论中委托专家读取，再将验证结果发到公共黑板。',
 memory:'上次做的那个 DSH 插件，有什么规则要保留？'
}
page.on('websocket',ws=>{
  if(!ws.url().includes('/stream/ws/'))return
  ws.on('framesent',({payload})=>{try{if(JSON.parse(payload).type==='input')sent=true}catch{}})
  ws.on('framereceived',({payload})=>{
    try {
      const d = JSON.parse(payload)
      const item = {t:Date.now(),id:d.session_id,type:d.type,event:d.event,data:d.data,content:d.content}
      const accepted = ['tool','message','done','error','runner_failed','user_message','session_request','risk','delegation']
      if(accepted.includes(d.type) || /risk|delegat|recall/.test(d.event||'')){
        file.appendFile(JSON.stringify(item)+'\n').catch(()=>{})
        log(d.type,d.event,d.data?.name??'',d.data?.identity_name??'', d.data?.status??'')
      }
      if(sent && d.session_id && !sid) {sid=d.session_id;fs.writeFile(label+'.sid',sid).catch(()=>{})}
      if(sent && ['done','runner_failed','error'].includes(d.type))done=true
    } catch {}
  })
})
page.on('pageerror',err=>log('UI',err.message.slice(0,150)))
try {
 await page.goto(origin+'/#/chat')
 const field = page.locator('.chat-input-field')
 await field.waitFor({timeout:12000})
 await wait(650)
 if(previous==='latest'){
   const card=page.locator('.session-item').first()
   log('latest card count',await card.count())
   if(await card.count())await card.click()
   await wait(600)
 }
 const mode=page.getByTestId('chat-cortex-mode-select')
 if(kind==='risk'){
   await mode.selectOption('risk')
   await wait(950)
 } else if(kind==='memory'){
   await mode.selectOption('chatonly')
   await wait(950)
 }else if((await mode.inputValue())!=='agent'){
   await mode.selectOption('agent')
   await wait(950)
 }
 await snap('ready')
 await field.click()
 await field.fill(process.env.LINE||prompts[kind])
 await snap('request')
 await field.press('Enter')
 let n=0
 while(n<205){
   await wait(1150)
   const approval=page.locator('.approval-box:has(.approval-actions)').first()
   if(await approval.isVisible()){
     const text=await approval.innerText()
     if(text!==pending){pending=text; reviews++; log('REVIEW',reviews,text.split('\n').slice(1,4).join(' ').slice(0,200)); await snap('review-'+reviews)}
     const approvalFile=label+'.approval'
     const command=(await fs.readFile(approvalFile,'utf8').catch(()=>'' )).trim()
     if(command==='allow '+reviews || command==='reject '+reviews){
       await fs.unlink(approvalFile)
       await approval.locator(command.startsWith('allow')?'.btn-primary':'.btn-danger').first().click()
       pending=''
     }
   }else pending=''
   if(kind==='risk' && n%4===0){
     const toggle=page.getByRole('button',{name:'公共黑板',exact:true})
     if(await toggle.first().isVisible().catch(()=>false) && !(await page.locator('.risk-blackboard-panel, .risk-board-panel, .rb-head').first().isVisible().catch(()=>false))) {
       await toggle.first().click().catch(()=>{})
     }
   }
   if(n%5===0){await snap(String(n).padStart(4,'0'))}
   n++
   if(done){await wait(1500);break}
   if(await fs.stat(label+'.stop').catch(()=>null))break
 }
 await snap('end')
 await fs.writeFile(label+'.body.txt',await page.locator('body').innerText())
 log('END',sid,done)
} finally {
 const video=page.video()
 await page.close()
 await video.saveAs(label+'.webm')
 await file.close()
 await browser.close()
}
