from finder import *
import asyncio,subprocess,json
sys.path.insert(0,str(Path.cwd().parent))
from modules.desktop_pet.skydive_runtime.session import SkydiveSession,ControlMode
from modules.desktop_pet.skydive_runtime.executors.physical import PhysicalExecutor
from modules.desktop_pet.skydive_runtime.scheduler import ActionScheduler,ScheduledAction
from modules.desktop_pet.skydive_runtime.takeover import UserTakeoverMonitor
from modules.desktop_pet.skydive_runtime.privacy import PrivacyAndRiskGuard
from config.settings import settings
from PIL import Image
from modules.output_system.input_controller import input_controller
from infra.tool_manager.tool_registry import ToolRegistry
d=Path('work/iris')
root=(d/'项目文件').resolve()
plan=json.loads(next(json.loads(l)['content'] for l in Path('work/recall/plan.events.jsonl').read_text().splitlines() if json.loads(l)['type']=='message'))
assert [(m['action'],m['target']) for m in plan]==[('double','DSH插件'),('click','白鹿清单.rtf'),('press','space')]
goal=json.loads((d/'owner.json').read_text())['data']['text']
f=app('com.apple.finder')
def fg():return K.NSWorkspace.sharedWorkspace().frontmostApplication().bundleIdentifier()
def safewin(title):
 w=top(f)
 if fg()!='com.apple.finder' or get(w,'Title')!=title:raise RuntimeError('Finder unfocused or title changed')
 return w
def lookup(w,title):
 if not w:return
 if get(w,'Role')=='AXTextField' and get(w,'Value') in [title,title.removesuffix('.rtf')]:
  return coords(w)
 for v in get(w,'Children') or []:
  a=lookup(v,title)
  if a:return a
scope=dict(allowed_apps=['Finder'],allowed_region=(76,89,1395,865))
s=SkydiveSession(goal=goal,mode=ControlMode.DRIVE,**scope)
guard=PrivacyAndRiskGuard(**scope)
mon=UserTakeoverMonitor(s.pause)
phy=PhysicalExecutor(takeover_monitor=mon)
size=input_controller.get_screen_size()
assert size==(1470,956)
surface=Image.new('RGB',size)
async def go(item):
 w=safewin(item.window)
 win=('Finder',get(w,'Title'))
 v=guard.check_all(window=win,action=item.action,params=item.params,reason=item.reason,image_size=size)
 if not v.allowed or v.requires_confirmation: raise RuntimeError(v)
 return await phy.execute(item,image=surface,window=win,cancelled=lambda:not s.is_generation_current(item.generation))
schedule=ActionScheduler(s,go)
begin=0
async def act(action,window,reason,**params):
 a=ScheduledAction(action,params,s.generation,reason,executor_hint='physical',window=window,requires_physical=True)
 r=await schedule.execute_one(a)
 print(round(time.monotonic()-begin,3),action,params,r.status,r.message,flush=True)
 assert r.ok
async def record():
 global begin
 prev=K.NSWorkspace.sharedWorkspace().frontmostApplication()
 subprocess.run(['open',str(root)],check=True)
 await asyncio.sleep(.8)
 w=safewin(root.name)
 place(w,65,75,1340,804)
 await asyncio.sleep(.7)
 assert coords(w)[:3]==(65,75,1340) and coords(w)[3]>785, coords(w)
 assert lookup(w,'DSH插件')
 print('goal',goal,'monitor',Q.CGPreflightListenEventAccess(),flush=True)
 mon.start()
 begin=time.monotonic()
 await act('move',root.name,'移到文件窗口',x=882,y=511)
 rec=subprocess.Popen(['screencapture','-x','-v','-k','-V13','-R88,97,1294,760',str((d/(sys.argv[1]+'.mov')).resolve())])
 try:
  await asyncio.sleep(1.55)
  for i,item in enumerate(plan):
   name=root.name if i==0 else 'DSH插件'
   w=safewin(name)
   if i<2:
    pos=lookup(w,item['target'])
    if not pos:find(w);raise RuntimeError('missing target')
    x,y,b,h=pos
    p=dict(x=x+b//2,y=y+h//2)
    assert 295<p['x']<1360 and 126<p['y']<848
    await act('move',name,'定位'+item['target'],**p)
    await asyncio.sleep(.45)
    assert lookup(safewin(name),item['target'])==pos
    await act(item['action'],name,item['target'],**p)
    await asyncio.sleep(1.2)
    if i==0:await act('move','DSH插件','浏览目录',x=800,y=372)
   else:
    await act('press',name,'打开快速查看',key='space')
    await asyncio.sleep(4.3)
  if fg()!='com.apple.finder':raise RuntimeError('unfocused before Esc')
  stale=ScheduledAction('move',{'x':828,'y':353},s.generation,'验证暂停',window='DSH插件',requires_physical=True)
  assert schedule.enqueue(stale)
  print('Esc',time.monotonic()-begin)
  for state in [True,False]:
   Q.CGEventPost(Q.kCGHIDEventTap,Q.CGEventCreateKeyboardEvent(None,53,state))
   await asyncio.sleep(.12)
  await asyncio.sleep(.5)
  print('paused',s.is_paused,s.pause_reason)
  assert s.is_paused and s.pause_reason=='esc_pressed'
  assert (await schedule.execute_one(stale)).status=='cancelled'
 finally:
  mon.stop()
  (d/(sys.argv[1]+'.json')).write_text(json.dumps(dict(plan=plan,goal=goal,audit=s.audit_entries(),paused=s.is_paused),ensure_ascii=False,indent=2))
  rec.wait(timeout=20)
  if fg()=='com.apple.finder' and prev.bundleIdentifier()!='com.apple.finder':prev.activateWithOptions_(2)
asyncio.run(record())
