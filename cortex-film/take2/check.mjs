import {browser,url,init,snap,action,cue} from './common.mjs'
await cue('reset')
try{
 const p=await init(1320,800,1)
 await p.goto(url+'/#/chat')
 await p.waitForTimeout(550)
 await snap(p,'main')
 console.log((await p.locator('body').innerText()).slice(0,460))
 for(let idx of [1,0]){
   const q=await init(460,460,1.5,idx)
   await q.goto(url+'/pet/index.html')
   await q.waitForTimeout(1400)
   await snap(q,'pet-'+idx,{omitBackground:true})
   await action(q,1)
   await q.waitForTimeout(1150)
   await snap(q,'act-'+idx,{omitBackground:true})
   await q.close()
 }
}finally{await browser.close()}
