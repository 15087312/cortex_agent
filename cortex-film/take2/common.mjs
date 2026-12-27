import { chromium } from '../../frontend/node_modules/playwright/index.mjs'
import fs from 'node:fs/promises'
export const url='http://127.0.0.1:18937'
export const work='work/live/'
export const browser=await chromium.launch({channel:"chrome",args:['--disable-background-timer-throttling','--disable-renderer-backgrounding','--disable-backgrounding-occluded-windows','--mute-audio','--enable-unsafe-swiftshader','--autoplay-policy=no-user-gesture-required']})
export async function cue(c,d={}){
  const res=await fetch(url+'/cue/'+c,{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify(d)})
  if(!res.ok)throw Error(c+' '+await res.text())
  return (await res.json()).data
}
export async function init(width=1320,height=800,ds=2,pet=0,mode='pet_only',record=false){
 const p=await browser.newPage({...(record?{recordVideo:{dir:work+'raw',size:{width,height}}}:{}),viewport:{width,height},deviceScaleFactor:ds,locale:'zh-CN'})
 p.setDefaultTimeout(5000)
 p.on('pageerror',e=>console.error(String(e).slice(0,220)))
 p.on('response',r=>{if (r.status()>=400)console.error(r.status(),r.url())})
 p.on('console',m=>{if(m.type()==='error')console.error(m.text().slice(0,140))})
 await p.route('**/*',r=>r.request().url().startsWith(url+'/')?r.continue():r.abort())
 await p.addInitScript(({pet,mode})=>{
    for(let [k,v] of Object.entries({cortex_theme:'dark',cortex_locale:'zh',cortex_legal_accepted_v1:'1',cortex_sensitive_setup_prompted_v1:'1',pet_model_idx:String(pet),pet_display_mode:mode}))localStorage.setItem(k,v)
 },{pet,mode})
 return p
}
export async function snap(p,id,opts={}){
 await p.screenshot({path:work+id+'.png',caret:'hide',...opts})
}
export async function action(p,idx){
 const cmd=(await (await fetch(url+'/stream/pet/action?idx='+idx)).json()).data
 await p.evaluate(c=>window.__runPetAction(c),cmd)
}
