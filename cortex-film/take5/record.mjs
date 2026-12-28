import { chromium } from '../work/final/service/frontend/node_modules/playwright/index.mjs'
import fs from 'node:fs/promises'
import {fileURLToPath} from 'node:url'
process.chdir(fileURLToPath(new URL('../work/recall',import.meta.url)))
const browser=await chromium.launch({channel:'chrome',args:['--mute-audio','--use-gl=angle','--use-angle=swiftshader','--enable-unsafe-swiftshader']})
const tab=await browser.newPage({viewport:{width:1344,height:840},deviceScaleFactor:2,locale:'zh-CN',timezoneId:'Asia/Shanghai'})
tab.setDefaultTimeout(6500)
await tab.addInitScript(()=>{for(const [k,v] of Object.entries({cortex_theme:'dark',cortex_locale:'zh',cortex_legal_accepted_v1:1,cortex_sensitive_setup_prompted_v1:1}))localStorage.setItem(k,String(v))})
const goto=async path=>{await tab.goto('http://127.0.0.1:18953/#/'+path);await tab.waitForTimeout(950)}
const shoot=(element,name)=>element.screenshot({path:'frames/'+name+'.png',caret:'hide',timeout:8500})
const runs={
 input:async()=>{
  await goto('chat')
  const el=tab.locator('.chat-input-field')
  const text='我想做一个 dsh 的小插件，解决一个真实问题。'
  for(let i=0;i<=text.length;i++){
   await el.fill(text.slice(0,i))
   await tab.screenshot({path:'frames/type'+i+'.png',clip:{x:498,y:698,width:832,height:80}})
  }
 },
 code:async()=>{
  await goto('chat')
  const item=tab.locator('.session-item').filter({hasText:'判断一条操作'}).first()
  await item.click()
  await tab.waitForTimeout(750)
  const c=tab.locator('pre').filter({hasText:'export function classify'}).last()
  await shoot(c,'func')
 },

 board:async()=>{
   await goto('chat')
   let sid=(await fs.readFile('red.sid','utf8')).trim()
   const item=tab.locator('.session-item').filter({hasText:sid.slice(0,25)})
   if(await item.count())await item.first().click()
   else await tab.locator('.session-item').filter({hasText:'如果照这个方案做'}).first().click()
   await tab.waitForTimeout(2200)
   await tab.getByTitle('公共聊天黑板',{exact:true}).click()
   await tab.locator('.rb-post').first().waitFor()
   const posts=tab.locator('.rb-post')
   for(let i=0;i<await posts.count();i++)await shoot(posts.nth(i),'board-'+i)
   await shoot(tab,'board-wide')
   const privateBtn=tab.getByTestId('chat-risk-private-btn')
   if(await privateBtn.isVisible()){
      await privateBtn.click();await tab.waitForTimeout(1400)
      await shoot(tab,'private-wide')
      const p=tab.getByText('私聊会话',{exact:true}).first()
      if(await p.isVisible())await shoot(p.locator('../..'),'private-section')
   }
 },
 roles:async()=>{
   for(const [role,name] of [['code','代码主管'],['query','查询主管']]){
      await goto('orchestration')
      const row=tab.locator('.agent-row').filter({hasText:name}).first()
      await row.locator(':scope > div:first-child button').last().evaluate(node=>node.click());await tab.waitForTimeout(350)
      await shoot(row,'role-'+role)
      await row.getByRole('button',{name:/预览/}).first().evaluate(node=>node.click())
      await tab.waitForTimeout(700)
      const preview=tab.locator('.modal-overlay:visible .code-preview').first()
      await shoot(preview,'persona-'+role)
      await tab.getByRole('button',{name:'关闭',exact:true}).last().evaluate(node=>node.click())
   }
 },
 memory:async()=>{
    await goto('memory')
    await tab.waitForTimeout(650)
    await shoot(tab,'memory-wide')
    const e=tab.locator('tr').filter({hasText:'白鹿清单'}).first()
    const exact=tab.locator('tr').filter({hasText:'用户为DSH交接插件制定了规则'}).last()
    await exact.getByText('详情',{exact:true}).click()
    await tab.waitForTimeout(420)
    await shoot(tab,'detail')
    await shoot(tab.locator('.detail-table'),'fact')
 },
 pet:async()=>{
   tab.on('pageerror',e=>console.log('pet error',e.message.slice(0,105)))
   tab.on('console',e=>{if(e.type()==='error')console.log('pet console',e.text().slice(0,105))})
   await goto('pet')
   await tab.waitForTimeout(2000)
   await shoot(tab,'pet-chat')
   const model=tab.locator('#live2d-wrap, .live2d-container, canvas').first()
   if(await model.count())await shoot(model,'pet-actor').catch(e=>console.log(e.message.slice(0,165)))
 },
 drive:async()=>{
   await goto('skydive')
   await shoot(tab,'drive-ui')
 }
}
for(const k of process.argv.slice(2)){
 try{await runs[k]();console.log(k,'captured')}catch(e){console.log(k,e.message.slice(0,350))}
}
await browser.close()
