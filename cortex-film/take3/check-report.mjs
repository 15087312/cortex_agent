import { chromium } from '../../frontend/node_modules/playwright/index.mjs'
import assert from 'node:assert/strict'
const browser=await chromium.launch({channel:'chrome'})
try{
 for(const width of [1050,390]){
  const tab=await browser.newPage({viewport:{width,height:870},deviceScaleFactor:1})
  await tab.goto(new URL('../export/code/Cortex-Report.html',import.meta.url).href)
  assert.equal(await tab.locator('img').evaluateAll(imgs=>imgs.every(i=>i.naturalWidth===2464)),true)
  assert.equal(await tab.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true)
  await tab.screenshot({path:'work/code/report-'+width+'.png'})
  await tab.locator('#before').click()
  assert.equal(await tab.locator('#beforeImg').isVisible(),true)
  await tab.locator('#zoom').click()
  assert.match(await tab.locator('#box').getAttribute('class'),/full/)
  await tab.locator('#after').click()
  assert.equal(await tab.locator('#afterImg').isVisible(),true)
  console.log(width,'OK')
  await tab.close()
 }
}finally{await browser.close()}
