import {browser,work,url,init,snap,action,cue} from './common.mjs'
import fs from 'node:fs/promises'
const records={}
const wait=ms=>new Promise(r=>setTimeout(r,ms))
let p
async function take(id,delay=150){
 await wait(delay);await snap(p,id)
 records[id]=await p.evaluate(()=>Object.fromEntries(['.chat-input-field','.chat-mode-select','.chat-main','.risk-card','.rb-post','.rpv-messages','.message-bubble','.voice-audio','.sticker-img','.memory-timeline','.persona-textarea','.graph-canvas','.skydive-input','.session-collapse-btn','[data-test="risk-open-board"]','[data-test="risk-open-private"]','.tool-card','.chat-header-title','.chat-messages','.btn-primary'].map(s=>[s,[...document.querySelectorAll(s)].map(a=>{let b=a.getBoundingClientRect();return [b.x,b.y,b.width,b.height].map(Math.round)})]).filter(x=>x[1].length)))
 console.log(id)
}
async function type(sel,words,name){
 let field=p.locator(sel)
 await field.click()
 let i=0
 for(const word of words){
   await p.keyboard.insertText(word)
   await take(name+(++i),12)
 }
}
async function send(q){
 await p.locator('.chat-input-field').press('Enter')
 for(let i=0;i<35;i++){
  if((await cue('check')).inputs.at(-1)?.includes(q))return
  await wait(100)
 }
 throw Error('did not send '+q)
}
async function stream(key,n,step){
 for(let i=0;i<n;i++){
   await cue(key,{part:i*step,size:step})
   await take(key+i,32)
 }
 await cue(key);await take(key,500)
}
async function view(route,tag,w=1320,h=800){
 const q=p
 p=await init(w,h)
 await p.goto(url+'/#/'+route)
 await take(tag,470)
 return async()=>{await p.close();p=q}
}
try{
 await cue('reset')
 p=await init(1320,800,2,0,'pet_only',true)
 const live=p.video()
 await p.goto(url+'/#/chat')
 await p.locator('.session-title').filter({hasText:'社团设备清单'}).first().click()
 await take('previous',350)
 await p.locator('.session-title').filter({hasText:'海边放映计划'}).first().click()
 await take('start',350)
 await type('.chat-input-field',['周六，','想在','海边','放','一场','露天电影。','三千块，','够吗？'],'wish')
 await send('三千')
 await take('sent',370)
 await (await view('graph','graph',1500,800))()
 const closeMem=await view('memory','memory')
 await p.locator('.view-toggle button').last().click()
 await take('timeline')
 await closeMem()
 const closeRoles=await view('orchestration','roles',1360,860)
 await p.locator('.persona-textarea').nth(2).evaluate(el=>el.scrollIntoView({block:'center'}))
 await take('persona',400)
 await closeRoles()
 await stream('plan',23,9)
 await p.locator('.chat-mode-select').selectOption('risk')
 await p.locator('.session-collapse-btn').click()
 await take('switched',500)
 await type('.chat-input-field',['那，','万一','下雨','呢？'],'rain')
 await send('下雨')
 await cue('risk')
 await take('risk',540)
 if(!await p.locator('[data-test="risk-open-board"]').isVisible())await p.locator('.risk-card-head').click()
 await take('members',260)
 await wait(2450)
 await cue('board')
 await p.locator('[data-test="risk-open-board"]').click()
 await take('board1',350)
 for(let i=2;i<=3;i++){
  await cue('board')
  await take('board'+i,980)
 }
 await cue('private',{count:1})
 await p.locator('[data-testid="chat-risk-private-btn"]').click()
 await take('dm1',410)
 for(let i=2;i<=4;i++){
   await cue('private',{count:i})
   await p.locator('button[title="刷新私聊"]').click()
   await take('dm'+i,1250)
 }
 await p.locator('[data-testid="chat-risk-private-btn"]').click()
 await cue('board')
 await p.locator('button[title="公共聊天黑板"]').click()
 await take('board4',370)
 await p.locator('button[title="公共聊天黑板"]').click()
 await cue('finish')
 await stream('revised',10,8)
 await cue('file')
 await take('file',460)
 await p.locator('.chat-traces-inline-header').last().click()
 await p.locator('.trace-toggle').last().click()
 await p.locator('.tool-card-read').last().scrollIntoViewIfNeeded()
 await take('reading',460)
 await p.locator('.chat-traces-inline-header').last().click()
 await cue('sticker')
 await take('sticker',510)
 await cue('voice')
 await take('speak',560)
 const a=p.locator('audio.voice-audio').last()
 await a.scrollIntoViewIfNeeded()
 await take('ready',420)
 const box=await a.boundingBox()
 await p.mouse.click(box.x+22,box.y+box.height/2)
 await wait(220)
 console.log('audio',await a.evaluate(el=>[el.currentTime,el.duration,el.paused]))
 for(let i=0;i<23;i++){
   await take('v'+i,135)
   records['v'+i].clock=await a.evaluate(el=>el.currentTime)
 }
 const closeSky=await view('skydive','skydive')
 await type('.skydive-input',['帮我','把海报','上的','开场时间','改到','八点。'],'cmd')
 await p.locator('.skydive-command-box .btn-primary').click()
 await take('drive',500)
 const poster=await init(1440,810,2)
 await poster.goto(url+'/poster.html')
 await poster.waitForTimeout(720)
 await snap(poster,'before')
 const hour=poster.locator('#hour')
 const pos=await hour.boundingBox()
 console.log('hour',pos)
 let j=0
 for (const a of await cue('action')){
   if(a.action==='double'){
     await hour.dblclick()
     await snap(poster,'selected',{caret:'initial'})
   }else if(a.action==='type'){
     await poster.keyboard.type(a.text[0])
     await snap(poster,'first',{caret:'initial'})
     await poster.keyboard.type(a.text[1])
     await snap(poster,'second',{caret:'initial'})
   }else{
     await poster.mouse.click(975,190)
     if((await hour.innerText())!=='20')throw Error('wrong time')
     await snap(poster,'after')
     await fs.writeFile('export/live/海边放映夜.html',(await poster.content()).replace('/sea.svg','data:image/svg+xml;base64,'+(await fs.readFile('take2/sea.svg')).toString('base64')))
   }
   await cue('step',{step:j+1,kind:a.action,description:['选中海报的开场时间','将 19 改为 20','确认开场时间为 20:00'][j++]})
 }
 await poster.close()
 await p.reload()
 await take('audit',640)
 await closeSky()
 await p.close()
 await live.saveAs(work+'native.webm')
 console.log('result',await cue('check'))
} catch(e){console.error(e);await snap(p,'problem');console.log((await p.locator('body').innerText()).slice(-800));process.exitCode=1}
finally{await fs.writeFile(work+'bounds.json',JSON.stringify(records,null,1));await browser.close()}
