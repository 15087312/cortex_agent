import { chromium } from '../../frontend/node_modules/playwright/index.mjs'
import { setupSpaMocks, DEFAULT_SESSIONS } from '../../frontend/e2e/spa-fixtures.js'
import { readFile } from 'node:fs/promises'
import path from 'node:path'

const browser = await chromium.launch({ channel: 'chrome', args: ['--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader', '--mute-audio'] })
const ui = await browser.newPage({viewport:{width:1140,height:700},deviceScaleFactor:2,locale:'zh-CN'})
const pet = await browser.newPage({viewport:{width:450,height:590},deviceScaleFactor:1.5,locale:'zh-CN'})
const dist = path.resolve('../frontend/dist')
const petRoot = path.resolve('../frontend/pet')
const now = new Date().toISOString()
const request = '明天要开评审，帮我比较两套上线方案，给我一页建议。'
const choice = '**推荐方案 B：分批上线**\n\n先用 5% 流量验证 30 分钟，再按指标逐步扩大。\n\n- **方案 A，全量上线**：当天完成，但故障波及所有用户。\n- **方案 B，分批上线**：多一个观察窗口，可在异常时快速回退。\n\n**验收条件**：错误率持续超阈值时停止放量，执行回滚预案。'
const sessions = DEFAULT_SESSIONS.map((s,i)=>({...s,title:['上线方案评审','产品资料'][i],created_at:now,last_active:now}))
const options = {sessions,messagesBySession:{'sess-alpha':[
  {role:'user',content:request,timestamp:now},
  {role:'assistant',content:choice,timestamp:now},
]}}
async function assets(route, root) {
  const address=new URL(route.request().url())
  if(address.hostname!=='cortex.local') return route.abort()
  const file=path.resolve(root,'.'+(address.pathname==='/'?'/index.html':address.pathname))
  if(!file.startsWith(root+'/'))return route.abort()
  try{await route.fulfill({path:file})}catch{return route.abort()}
}
await ui.route('**/*', route=>assets(route,dist))
await ui.addInitScript(()=>{ localStorage.setItem('cortex_theme','dark') })
await setupSpaMocks(ui,options)
const frame='assets/product/'
const parts=await Promise.allSettled([
 (async()=>{
   await ui.goto('http://cortex.local/#/chat')
   await ui.locator('.chat-input-field').fill(request)
   await ui.waitForTimeout(250)
   await ui.screenshot({path:frame+'agent-in.png',caret:'hide'})
   await ui.locator('.session-title',{hasText:'上线方案评审'}).first().click()
   await ui.getByText('推荐方案 B：分批上线').first().waitFor({timeout:5000})
   await ui.screenshot({path:frame+'agent-out.png',caret:'hide'})
 })(),
 (async()=>{
   await pet.route('**/*', route=>assets(route,petRoot))
   await pet.route('**/stream/**', route=>route.fulfill({json:{success:true,data:{active:false}}}))
   await pet.route(/\/capture-pet$/,async route=>{
     await route.fulfill({contentType:'text/html',body:`<!doctype html><style>html,body{margin:0;background:transparent}canvas{display:block}</style>
       <script src="/lib/pixi.min.js"></script><script src="/lib/live2dcubismcore.min.js"></script>
       <script src="/lib/live2d.min.js"></script><script src="/lib/pixi-live2d-display.min.js"></script><script src="/lib/cubism4.min.js"></script><body><script>
       (async()=>{
         const app=new PIXI.Application({width:450,height:590,transparent:true,antialias:true,preserveDrawingBuffer:true,resolution:1.5,autoDensity:true});
         document.body.appendChild(app.view); app.view.id='stage';
         const m=await PIXI.live2d.Live2DModel.from('/models/haru/Haru.model3.json',{autoInteract:false});
         app.stage.addChild(m);
         m.anchor.set(.5,.79);m.position.set(227,572);m.scale.set(650/m.internalModel.originalHeight);
         m.focus(185,354);window.demoPet=m;
         window.__runPetAction=({expression,motion_group,index})=>{
            if(expression)m.expression(expression);
            if(motion_group)m.motion(motion_group,index,3);
         };
       })().catch(e=>console.error(String(e)));
       </script>`})
   })
   pet.on('console',msg=>{if(msg.type()==='error')console.error(msg.text())})
   pet.on('pageerror',err=>console.error(String(err)))
   await pet.goto('http://cortex.local/capture-pet')
   await pet.waitForFunction(()=>window.demoPet,null,{timeout:9000})
   await pet.waitForTimeout(600)
   const stage=pet.locator('#stage')
   for(let i=0;i<46;i++){
     if(i===7)await pet.evaluate(()=>window.__runPetAction({action:'motion',motion_group:'TapBody',index:0,expression:'F02',duration_ms:3300}))
     if(i===32)await pet.evaluate(()=>window.__runPetAction({action:'expression',expression:'F05',duration_ms:3000}))
     await stage.screenshot({path:frame+'pet/'+i+'.png',omitBackground:true,timeout:4000})
   }
 })()
])
await browser.close()
for(const p of parts)if(p.status==='rejected')console.error(p.reason)
if(parts.some(p=>p.status==='rejected'))process.exitCode=1
