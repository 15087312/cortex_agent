"""Package only public UI captures, relevant test output and the two distinct diffs."""
import base64,json,re,html,zipfile
from pathlib import Path
root=Path(__file__).resolve().parents[1]
w=root/'work/code'
out=root/'export/code'
get=lambda p:(w/p).read_text()
esc=html.escape
data = json.loads(get('compare.json'))
assert data['fixed']==data['expected']==[['calc_expr','08:33:53']]
assert data['original']==[['','03:32:11']]
for file,result in [('original','11 passed (11)'),('new','13 passed (13)'),('all-final','801 passed (801)'),('reviewed','805 passed (805)'),('backend','84 passed'),('regression','1 failed | 12 passed (13)'),('regression-time','1 failed | 12 passed (13)'),('green','5 passed (5)')]:
 assert result in get(file+'.log')
def png(name):
 return 'data:image/png;base64,'+base64.b64encode((w/'frames'/f'{name}.png').read_bytes()).decode()
page='''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>漏掉的那一行 · Cortex 编程实测</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#091113;color:#e7f2f1;font:16px/1.75 -apple-system,"PingFang SC",sans-serif}main{width:min(940px,91%);margin:58px auto 80px}header{border-bottom:1px solid #244144;padding-bottom:22px}h1{font-size:clamp(38px,7vw,69px);margin:23px 0;line-height:1.14;letter-spacing:-.03em}h2{font-size:25px;margin:46px 0 10px}p{max-width:810px;color:#bfd0d1}strong{color:#f6ffff}.tag,a,code,b{color:#7ff1d2}a{text-underline-offset:5px}small,.tag{font:13px/1.5 Menlo,monospace;letter-spacing:1px}code,pre{font-family:Menlo,monospace}pre{padding:18px;white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.7;background:#101d20;border-radius:8px;font-size:14px}details{padding:12px 0}summary{color:#a4dfd4;cursor:pointer}button{border:0;background:#1c2a2e;color:#d5e6e6;font:inherit;cursor:pointer;border-radius:99px;padding:7px 21px}button[aria-pressed=true]{background:#7ff1d2;color:#072220}nav{display:flex;flex-wrap:wrap;gap:10px;margin:20px 0 12px}.shot{position:relative;width:100%;aspect-ratio:6/1;overflow:hidden;border:1px solid #385351;border-radius:14px;background:#181818}.shot img{position:absolute;width:140%;top:-420%;left:-28%}.shot.full{aspect-ratio:1232/760}.shot.full img{width:100%;top:0;left:0}th,td{border-bottom:1px solid #213538;padding:12px 6px;text-align:left}th{color:#95aeb0;font-weight:500}table{width:100%;border-collapse:collapse;font-size:15px}td:last-child{color:#7ff1d2}.warn{color:#ffad84}small{color:#b6c6c7}footer{margin-top:52px;border-top:1px solid #274345;padding-top:18px}#status{margin-top:14px;font-variant-numeric:tabular-nums}@media(max-width:600px){main{margin-top:30px}button{font-size:14px;padding:6px 12px}td,th{font-size:13px}h2{font-size:22px}}
</style>
<main>
<header><span class=tag>CORTEX AGENT　 /　 0.2.4　 /　 编程实测</span>
<h1>漏掉的那一行</h1>
<p>工具页原有的 <strong>11 项测试全部通过</strong>，一次成功调用却只留下一条空白的工具名，时间也不对。我们把问题交给 Cortex，随后独立验证它提交的代码。</p>
</header>
<h2>同一条调用，两份前端</h2>
<p>原版后端在上海时间 <strong>08:33:53</strong> 执行了 <code>calc_expr</code>，算出 2400 − 200 + 800 = 3000。两份客户端同时请求同一后端，逐项核对原始事件。下方可切换两张浏览器原图。</p>
<nav><button id=before aria-pressed=false>修复前</button><button id=after aria-pressed=true>修复后</button><button id=zoom aria-pressed=false>查看完整页面</button></nav>
<div class=shot id=box><img id=beforeImg hidden src="@before" alt="原工具页，工具名为空，显示 03:32:11"><img id=afterImg src="@after" alt="修改后的工具页显示 calc_expr 和 08:33:53"></div>
<div id=status aria-live=polite>修复后　calc_expr　08:33:53</div>
<details><summary>查看接口字段和两个页面实际显示的值</summary><pre>@json</pre></details>
<h2>Cortex 拿到了哪些信息</h2>
<p>第一轮仅描述症状。查找过程中一次命令审批超时，这轮被中止，未生成补丁。第二轮给出页面位置、后端目录和运行测试的命令，未提供错误字段名或换算方法。</p>
<pre>@prompt</pre>
<p>项目副本使用真实 Vue 页面、FastAPI、Agent 模式和配置的 <code>deepseek/deepseek-v4-flash-0731</code>。模型调用、修改和运行测试均为实际执行。第二轮从发送到完成约 12 分 35 秒，包含 28 次单独审批的等待时间。工具结果共 62 条，其中两次操作报错后改用其他方式完成。日志中调用者均为总指挥。</p>
<p>旧测试把工具名写成 <code>tool_name</code>，接口实际发送 <code>tool</code>。页面按毫秒解析后端传来的秒数。Cortex 修改了工具页、共用时间函数、测试以及后端兼容字段。影片最后的界面对照仍用原版后端，原有的两个字段已足够验证修复。</p>
<h2>怎样确认新测试能抓住旧错误</h2>
<p>Cortex 在隔离副本里逐一撤回改动并重跑测试。我们在另一份副本上复验，两个失败项分别对应工具名和时间。把两处旧逻辑一起放回时，两项同时失败。</p>
<table><thead><tr><th>验证范围</th><th>代码状态</th><th>结果</th></tr></thead><tbody>
<tr><td>工具页原测试</td><td>原版</td><td>11 项通过</td></tr>
<tr><td>工具页新测试</td><td>只撤回工具名修复</td><td><span class=warn>1 项失败</span>，12 项通过</td></tr>
<tr><td>工具页新测试</td><td>只撤回时间修复</td><td><span class=warn>1 项失败</span>，12 项通过</td></tr>
<tr><td>工具页新测试</td><td>恢复两处改动</td><td>13 项通过</td></tr>
<tr><td>独立验收</td><td>原版 → Cortex 补丁</td><td>2 / 5 → 5 / 5</td></tr>
<tr><td>前端全部测试</td><td>Cortex 补丁</td><td>801 项通过</td></tr>
<tr><td>工具管理器和 API</td><td>Cortex 补丁</td><td>84 项通过</td></tr>
</tbody></table>
<p>独立验收使用最初在 08:13:32 采集的事件和兼容性样本，在组件测试中回放。影片和上方对照使用稍后 08:33:53 的同一次新调用。实拍界面未替换 API 响应。影片沿用《最后一步》的音乐和三维镜头，输入、诊断、审批按钮和历史记录取自运行中的页面，镜头经剪辑、裁切和加速。</p>
<h2>补丁审校</h2>
<p>Cortex 原补丁将所有小于 10¹² 的正数当成秒。额外测试发现，2000 年 1 月 1 日 12:34:56 的毫秒值 <code>946701296000</code> 会显示为 <span class=warn>06:13:20</span>。原补丁保留这一行为，方便复核。</p>
<p>另附的审校版将换算限制在工具历史的十位秒级时间戳，保留共享函数和后端，增加 6 项表格单元格检查。该版本的 805 项前端测试全部通过。两版均通过前端构建，均未合入项目。两份补丁各自基于原版，选用其一即可。</p>
<footer><a href="Cortex-fix.patch">Cortex 原始补丁</a>　<a href="Cortex-reviewed.patch">审校版补丁</a>　<a href="Cortex-Evidence.zip">验收材料</a></footer>
</main>
<script>
const el=id=>document.getElementById(id);
function show(after){
el("beforeImg").hidden=after;el("afterImg").hidden=!after;
el("before").setAttribute("aria-pressed",!after);el("after").setAttribute("aria-pressed",after);
el("status").textContent=after?"修复后　calc_expr　08:33:53":"修复前　工具名空白　03:32:11";
}
el("before").onclick=()=>show(false);el("after").onclick=()=>show(true);
el("zoom").onclick=()=>{const on=el("box").classList.toggle("full");el("zoom").setAttribute("aria-pressed",on);el("zoom").textContent=on?"只看调用历史":"查看完整页面"}
</script></html>'''
page=page.replace('@before',png('original')).replace('@after',png('fixed')).replace('@json',esc(get('compare.json'))).replace('@prompt',esc((root/'take3/two.txt').read_text().strip()))
(out/'Cortex-Report.html').write_text(page)
with zipfile.ZipFile(out/'Cortex-Evidence.zip','w',zipfile.ZIP_DEFLATED) as z:
 for f in ['Cortex-Report.html','Cortex-fix.patch','Cortex-reviewed.patch']: z.write(out/f,f)
 for f in ['CortexCheck.spec.js','compare.mjs','one.txt','two.txt']: z.write(root/'take3'/f,'take3/'+f)
 for f in ['event.json','compare.json','frames/original.png','frames/fixed.png']: z.write(w/f,f)
 for name in ['original','new','red','green','regression','regression-time','counter','all-final','reviewed','build','reviewed-build','edge','backend','backend-event']:
  s=get(name+'.log').replace(str(root.parents[0]),'[project]').replace(str(Path.home()),'[home]')
  if name=='backend-event':s=s.splitlines()[-1]
  if name=='backend':s='\n'.join(t for t in s.splitlines() if 'passed' in t or 'test_tool_manager' in t or 'DeprecationWarning' in t)
  z.writestr('checks/'+name+'.txt',s)
 trace=[{k:d.get(k) for k in ('sec','event','tool','identity','status')} for d in map(json.loads,get('two.events.jsonl').splitlines()) if d.get('event')=='tool_result']
 z.writestr('checks/actions.json',json.dumps(trace,ensure_ascii=False,indent=2))
