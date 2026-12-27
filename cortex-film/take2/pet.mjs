import {browser,url,init,snap,action,cue,work} from './common.mjs'
import fs from 'node:fs/promises'
// Capture the production floating window with a virtual clock. Advance in exact
// 1/30 s steps; the model, physics, popup, and toolbar are the production page.
const idx=+(process.argv[2]||0)
await fs.mkdir(work+'live'+idx,{recursive:true})
const p=await init(400,464,2.5,idx)
try {
 const t=new Date()
 await p.clock.install({time:t})
 await p.clock.pauseAt(new Date(t.getTime()+1500))
 await p.goto(url+'/pet/index.html')
 await p.waitForTimeout(600)
 await p.clock.runFor(1900)
 await p.waitForTimeout(400)
 const cdp=await p.context().newCDPSession(p)
 await cdp.send('Emulation.setDefaultBackgroundColorOverride',{color:{r:0,g:0,b:0,a:0}})
 for(let i=0;i<288;i++){
   if(i===14)await action(p,0)
   if(i===31)await fetch(url+'/cue/file',{method:'POST',body:'{}',headers:{'content-type':'application/json'}})
   await p.clock.runFor(i%3===0?34:33)
   const {data}=await cdp.send('Page.captureScreenshot',{format:'png',optimizeForSpeed:true})
   await fs.writeFile(work+'live'+idx+'/'+i+'.png',Buffer.from(data,'base64'))
   if(i%30===0) console.log(i,await p.locator('#bubble').isVisible(),await p.locator('#bubble').textContent())
 }
} finally {await browser.close()}
