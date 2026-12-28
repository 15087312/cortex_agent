import {buildHandoff} from '../export/iris/handoff/handoff.mjs'
import {readFileSync, writeFileSync,copyFileSync} from 'node:fs'
const items=JSON.parse(readFileSync('work/iris/recovered.json'))
const doc=buildHandoff(items)
if(doc.pending.length!==1||doc.completed.length!==0)throw Error()
const p='work/iris/项目文件/DSH插件/'
for(let name of ['classify.mjs','handoff.mjs','handoff.test.mjs','recovered.json'])copyFileSync('export/iris/handoff/'+name,p+name)
const esc = text => Array.from(text).map(c=>c.charCodeAt(0)>127?'\\u'+(c.charCodeAt(0)>32767?c.charCodeAt(0)-65536:c.charCodeAt(0))+'?':c).join('')
const fmt=String.raw
const line=doc.pending[0]
writeFileSync(p+'白鹿清单.rtf',fmt`{\rtf1\ansi\deff0{\fonttbl{\f0 PingFang SC;}{\f1 Helvetica Neue;}{\f2 Menlo;}}{\colortbl;\red14\green44\blue54;\red28\green127\blue113;\red188\green74\blue29;\red80\green104\blue111;}\paperw12240\paperh11700\margl1150\margr1050\margt1050\margb820
\pard\sa340\f1\fs30\cf2\b CORTEX    /    DSH   +   HANDOFF\b0\par
\pard\sa440\f0\fs68\cf1\b ${esc('白鹿清单')}\b0\par
\pard\sa240\f0\fs34\cf1 ${esc('会话恢复     /     '+doc.completed.length+' 项已完成     /     '+doc.pending.length+' 项待核实')}\par
\pard\sa280\f1\fs23\cf4 ___________________________________________\par
\pard\sa220\f0\fs52\cf3\b ${esc('待核实  ·  写入文件')}\b0\par
\pard\sa330\f2\fs29\cf4 ${line.name}   /   ${line.reason}\par
\pard\sa140\f0\fs36\cf1 ${esc('写入时会话中断，实际结果未知。')}\par
\pard\f0\fs36\cf1 ${esc('请先检查文件，再决定是否重试。')}\par}`)
