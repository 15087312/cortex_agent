import {chromium} from '../../frontend/node_modules/playwright/index.mjs'
import fs from 'node:fs/promises'
import {fileURLToPath} from 'node:url'
process.chdir(fileURLToPath(new URL('../work/code',import.meta.url)))
const host='http://127.0.0.1:18946/'
const browser=await chromium.launch({channel:'chrome',args:['--mute-audio','--disable-background-timer-throttling','--disable-renderer-backgrounding']})
const [mode='before',name='one']=process.argv.slice(2)
const w=mode==='run'
const client=await browser.newPage({viewport:{width:1232,height:760},deviceScaleFactor:2,locale:'zh-CN',timezoneId:'Asia/Shanghai',...(w?{recordVideo:{dir:'raw',size:{width:1232,height:760}}}:{})})
await client.addInitScript(()=>{for(let [k,v] of Object.entries({cortex_theme:'dark',cortex_locale:'zh',cortex_legal_accepted_v1:1,cortex_sensitive_setup_prompted_v1:1}))localStorage.setItem(k,String(v))})
client.setDefaultTimeout(6000)
const t0=Date.now()
let done=false,started=false,last=0
const snap=async k=>client.screenshot({path:'frames/'+k+'.png',caret:'hide'})
const wait=ms=>client.waitForTimeout(ms)
const clean=s=>String(s||'').replaceAll(process.cwd(),'[case]').replace(/(?:sk-|api_key=)\S+/g,'[redacted]').slice(0,230)
client.on('response',r=>{if(r.status()>=400)console.log('response',r.status(),new URL(r.url()).pathname)})
client.on('pageerror',e=>console.log('UI',clean(e.message)))
client.on('websocket',ws=>{
 if(!ws.url().includes('/stream/ws/'))return
 console.log('WS connected')
 ws.on('framesent',({payload})=>{try{let d=JSON.parse(payload);if(d.type==='input')started=true; console.log('sent',d.type)}catch{}})
 ws.on('framereceived',({payload})=>{
 try{
  const d=JSON.parse(payload)
  let a={sec:+((Date.now()-t0)/1000).toFixed(2),type:d.type,event:d.event,tool:d.data?.name,identity:d.data?.identity_name,session:d.session_id,seq:d.seq,status:d.data?.status}
  if(['error','message','done','runner_failed'].includes(d.type))a.text=clean(d.content||d.error||d.message)
  if(!['thinking','chunk','mental','status'].includes(d.type))console.log(JSON.stringify(a))
  if(['error','runner_failed','done'].includes(d.type)&&started){done=true;last=Date.now()}
  fs.appendFile(name+'.events.jsonl',JSON.stringify(a)+'\n')
 }catch{}
 })
})
try{
 if(!w){
   await client.goto(host+'#/tools')
   await wait(1200)
   const rows=client.locator('.card.dash-mt .data-table tbody tr')
   console.log('rows',await rows.count())
   await rows.first().scrollIntoViewIfNeeded()
   await wait(350)
   console.log('row',await rows.first().innerText(),await rows.first().boundingBox())
   await snap(mode)
   if(mode==='after'){
    await rows.last().scrollIntoViewIfNeeded()
    await snap('latest')
   }
 } else{
   await client.goto(host+'#/chat')
   await wait(950)
   await snap(name+'-start')
   const words=(await fs.readFile('../../take3/'+name+'.txt','utf8')).trim()
   const field=client.locator('.chat-input-field')
   await field.click()
   const chunks=words.match(/.{1,4}/gu)
   for(const [i,part] of chunks.entries()){
      await client.keyboard.insertText(part);await snap(name+'-type'+i)
   }
   await snap(name+'-input')
   console.log('request',chunks.length)
   await field.press('Enter')
   const until=Date.now()+2100000
   let next=0,approval=0,waiting=false
   while(Date.now()<until){
     await wait(490)
     if(done && Date.now()-last>4500)break
     if(Date.now()>next){next=Date.now()+2700;await snap(name+'-s'+Math.floor((Date.now()-t0)/1000))}
     const pending=client.locator('.approval-box:has(.approval-actions)').first()
     if(await pending.isVisible()){
       const iid=await pending.evaluate(e=>e.__film ??= Math.random());if(iid!==waiting){approval++;waiting=iid;console.log('REVIEW',approval,clean(await pending.innerText()));await snap(name+'-review'+approval)}
       let cmd=await fs.readFile(name+'.action','utf8').catch(()=>'')
       if(cmd.trim()==='allow '+approval||cmd.trim()==='reject '+approval){
        await fs.unlink(name+'.action')
        await pending.locator(cmd.startsWith('allow')?'.btn-primary':'.btn-danger').first().click()
        console.log('responded',approval);waiting=false;await wait(550)
       }
     }
     if(await fs.stat(name+'.stop').catch(()=>null)) break
   }
   await snap(name+'-end')
   console.log('END',started,done,clean((await client.locator('body').innerText()).slice(-740)))
 }
}catch(e){await snap(name+'-err');console.error(clean(e));process.exitCode=1}
finally{const v=client.video();await client.close();if(v)await v.saveAs(name+'.webm');await browser.close()}
