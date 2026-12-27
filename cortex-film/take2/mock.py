"""Isolated, loopback-only HTTP/WS rehearsal server. No app DB or provider keys."""
from aiohttp import web
from pathlib import Path
import datetime as dt, asyncio, json, re, time
from lines import lines
src=Path(__file__).resolve().parent
out=src.parent/'work/live'
base=src.parents[1]/'frontend'
voices={k:t for k,_,t in lines}
names=['DeepSeek · 场地','Qwen · 预算']
sid='cinema'
run='sea-01'
NOW=dt.datetime.now().astimezone()
def stamp(i=0):return (NOW+dt.timedelta(seconds=i)).isoformat()
def session(k,title,i=0):
    return dict(session_id=k,title=title,created_at=stamp(i),last_active=stamp(i),message_count=2,is_main=k==sid)
sessions=[session(sid,'海边放映计划'),session('equipment','社团设备清单',-86400*8),session('venue','海湾草坪踩点',-86400*12)]
memory=[
 ('放映社有一台投影仪，办活动不用再租。','fact',.98,8),
 ('社团的活动对观众免费开放。','fact',.95,10),
 ('活动预算先留出两成，给意外开销。','strategy',.90,12),
 ('周末放映，优先选靠海的场地。','fact',.87,17)]
mem=[dict(id='m'+str(i),time=stamp(-86400*d),fact=f,type=t,importance=s) for i,(f,t,s,d) in enumerate(memory)]
agents=[dict(name=n,role=r,tier=t,model_id=m,custom_persona=c,active=True,is_custom=t!='large') for n,r,t,m,c in [
 ('总指挥','commander','large','Gemini','听完各方意见，给我一个能执行的方案。先说结论，再列数字。'),
 ('场地策划','producer','supervisor','DeepSeek','大胆提案。先想怎么让观众喜欢，再准备一套雨天方案。'),
 ('预算审核','auditor','supervisor','Qwen','专挑漏洞。每一笔钱都要对着报价单核，尤其留意重复收费。'),
 ('设备协调','equipment','expert','Qwen','先查社团的现有设备，再列要租的清单。')]]
nodes=[dict(id=k,label=n,tier=t,count=c) for k,n,t,c in [('u','我','user',1),('l','总指挥','large',3),('a','场地策划','supervisor',2),('b','预算审核','supervisor',3),('x','场地联络','expert',1),('y','设备协调','expert',2),('z','费用核算','expert',1)]]
edges=[{'from':a,'to':b,'type':'呼唤' if i<6 else '回复'} for i,(a,b) in enumerate(['ul','la','lb','ax','ay','bz','xa','ya','zb','al','bl'])]
plan='''### 够。周六去海湾草坪，先留 600 元应急。

**社团有投影仪，这笔租金省了。** 按 50 人准备，预计花费 **2,400 元**。

| 场地 | 幕布 | 音响 | 坐垫 | 投影仪 |
| --- | --- | --- | --- | --- |
| 1,500 元 | 400 元 | 200 元 | 300 元 | 自带 |

**今天**　确认场地和放映授权，锁定设备。  
**周六**　提前一小时搭幕试音，暂定 19:00 开场。'''
revised='''### 下雨也能放，刚好 3,000 元。

雨棚套餐已经含音响。取消单租的 **200 元**，刚好补上差额。

**2,400 − 200 ＋ 800 ＝ 3,000 元**'''
posts=[dict(post_id='p'+str(i),sender_tier=t,sender_name=n,public_seq=i+1,round_no=1,kind=k,body=b,created_at=stamp(i*4)) for i,(t,n,k,b) in enumerate([
('large','Gemini · 总指挥','question','下雨也想照常放映。能守住 3,000 元吗？'),
('supervisor',names[0],'report','加订 800 元的雨棚，50 个座位都能盖住。'),
('supervisor',names[1],'report','等一下。只剩 600 元，还差 200 元。'),
('large','Gemini · 总指挥','review','取消单租音响，改订带音响的雨棚。合计 3,000 元。')])]
dialog=[dict(message_id='m'+str(i),sender_id='sup_'+str(ix),body=b,round_no=1,created_at=stamp(10+i*3)) for i,(ix,b) in enumerate([
 (1,'能把雨棚报价单的最后一行发我吗？'),(0,'「含音响一套，免安装费。」'),(1,'那就退掉单租的音响，正好省 200 元。'),(0,'好，我去改预订清单。')])]
def reset():
    return dict(mode='agent',board=0,private=0,active=False,steps=0,started=False,inputs=[],reply={},history={sid:[],'equipment':[dict(role='user',content='放映社已经有一台投影仪啦，以后办活动不用再租。',timestamp=stamp(-86400*8)),dict(role='assistant',content='记住了。下次做预算，投影仪按自带算。',timestamp=stamp(-86400*8+2))]})
state=reset()
socks={}
def ok(x):return web.json_response({'success':True,'data':x})
def event(e,**kw):return dict(type='risk',event=e,run_id=run,round_no=1,session_id=sid,data=kw)
async def cue(c,body):
    global state
    if c=='reset':state=reset();return ok(True)
    if c=='check':return ok({k:v for k,v in state.items() if k!='history'})
    frames=[]
    if c=='risk':
        assert state['mode']=='risk' and len(state['inputs'])>=2
        state['started']=True
        frames=[event('run.started',target_rounds=1,supervisors=names,recall_count=2,private_isolation_ready=True),event('round.opened',question='下雨怎么办？总预算不超过 3,000 元。'),event('budget.updated',calls_used=3,max_model_calls=12,tokens_used=1768,max_total_tokens=12000)]
    if c=='board':
        state['board']+=1
        frames=[event('board.posted',**posts[state['board']-1])]
    if c=='private':
        state['private']=body['count']
        frames=[event('private.exchanged',thread_id='tent',exchanges_completed=state['private']//2)]
    if c=='finish':
        frames=[event('round.reviewed',completed_rounds=1),event('run.finished',state='completed',completed_rounds=1)]
    if c in ['plan','revised']:
        assert len(state['inputs'])>0
        a=plan if c=='plan' else revised
        if 'part' in body:
            frames=[dict(type='chunk',content=a[body['part']:body['part']+body['size']],data=dict(identity_name='总指挥',turn=1))]
        else:
            frames=[dict(type='message',content=a,data=dict(message_id=c,identity_name='总指挥',meta=dict(event_memory=mem[0]['fact']))),dict(type='done')]
            state['history'][sid].append(dict(role='assistant',content=a,timestamp=stamp()))
    if c=='file':
        note=(src/'场地回信.txt').read_text()
        assert '19:00' in note
        fields=dict(call_id='read',name='read_file',args={'path':'场地回信.txt'},identity_name='桌宠')
        frames=[dict(type='tool',event='tool_call',data=fields),dict(type='tool',event='tool_result',data=dict(**fields,status='ok',duration_ms=35,result_preview=note,result_chars=len(note),view=dict(card='read',title='场地回信.txt',lines=list(enumerate(note.splitlines(),1)))))]
        state['reply']=dict(time=time.time()+1,text='先别发海报！回信说，19:00 才能进场。')
    if c=='sticker':
        frames=[dict(type='message',event='sticker',data=dict(identity_name='桌宠',image_url='/stickers/notice.svg',caption='等一下！',sticker_id='notice'))]
    if c=='voice':
        frames=[dict(type='message',event='voice_message',data=dict(identity_name='桌宠',audio_url='/audio/voice.wav',text=voices['voice']))]
    if c=='step':
        assert state['active']
        state['steps']=body['step']
        state.setdefault('audit',[]).insert(0,dict(ts=time.time(),kind=body['kind'],status='executed',detail=body['description']))
    if c=='action':
        assert state['active'] and '改到八点' in state['goal']
        return ok([{'action':'double','field':'hour'},{'action':'type','text':'20'},{'action':'click','field':'sky'}])
    if frames:
        if sid not in socks and c=='file':return ok(True)
        if sid not in socks:return web.Response(status=409,text='waiting for chat ws')
        for f in frames:await socks[sid].send_json(f)
    return ok(True)
async def api(req):
    p=req.path.removeprefix('/api').rstrip('/')
    if p.startswith('/cue/'):return await cue(p.split('/')[-1],await req.json())
    if p.startswith('/stream/ws/') or p.endswith('/ws'):
        key=p.split('/')[-1]
        s=web.WebSocketResponse()
        await s.prepare(req)
        socks[key]=s
        async for m in s:
            if m.type!=web.WSMsgType.TEXT:continue
            d=m.json()
            if d.get('type')=='input':
                state['inputs'].append(d['content'])
                state['history'].setdefault(key,[]).append(dict(role='user',content=d['content'],timestamp=stamp()))
                print('WS',key,state['mode'],d['content'],flush=True)
        if socks.get(key)==s:socks.pop(key,None)
        return s
    if p=='/backend-port':return web.json_response({'port':req.url.port})
    if p=='/config/client-session':return ok(dict(session_token='rehearsal',expires_in=900))
    if p=='/health':return ok(dict(status='healthy',version='0.2.4'))
    if p=='/management/modules':return ok(dict(total=13,modules=[]))
    if p=='/setup/sensitive/status':return ok(dict(requires_setup=False,credentials={'large_model_configured':True},permissions={k:{'state':'granted'} for k in ['accessibility','microphone','screen_recording']}))
    if p=='/config':return ok(dict(CORTEX_MODE=state['mode'],LARGE_MODEL_NAME='Gemini',EXECUTION_MODE='edit',DESKTOP_PET_ENABLED=True))
    if p.lower()=='/config/cortex_mode':state['mode']=(await req.json())['value'];return ok(dict(updated=True))
    if p=='/config/risk':return ok(dict(capabilities=dict(private_isolation_ready=True)))
    if p=='/stream/sessions':return ok(sessions)
    if p=='/stream/session':return ok(sessions[0])
    if p=='/management/orchestration':return ok(dict(agents=agents))
    if p=='/management/memory/events':return ok(dict(total=len(mem),events=mem))
    if p.endswith('/graph'):return ok(dict(graph=dict(nodes=nodes,edges=edges)))
    if p.startswith('/stream/session') and p.endswith('/messages'):return ok(dict(messages=state['history'].get(p.split('/')[-2],[])))
    if p.endswith('/events'):return ok(dict(events=[]))
    if p.endswith('/runs'):return ok(dict(items=[dict(run_id=run,state='discussing',target_rounds=1)] if state['started'] else []))
    if p.endswith('/board'):return ok(dict(items=posts[int(req.query.get('after_seq',0)):state['board']],has_more=False))
    if p.startswith('/risk-view/'):
        if p.endswith('/grant'):return ok(dict(view_token='rehearsal-local'))
        if p.endswith('/threads'):return ok(dict(items=[dict(thread_id='tent',member_lo='sup_0',member_hi='sup_1',last_seq=state['private'])],members={'sup_0':names[0],'sup_1':names[1]}))
        if p.endswith('/messages'):return ok(dict(messages=dialog[:state['private']],decisions=[]))
    if p.endswith('/last-reply'):return ok(state['reply'])
    if p=='/stream/pet/action':return ok(dict(type='pet_action',action='motion',motion_group='TapBody',index=int(req.query.get('idx',0)),duration_ms=3000))
    if p.endswith('/session/start'):
        d=await req.json()
        assert d['mode']=='drive' and '八点' in d['goal']
        print('SKYDIVE',d,flush=True)
        state['active']=True;state['goal']=d['goal']
        return ok(dict(reason='正在修改海报上的开场时间。'))
    if p.endswith('/session/status'):return ok(dict(active=state['active'],loop_running=state['active'] and state['steps']<3,session=dict(state='executing',mode='drive',goal=state.get('goal',''),step_count=state['steps']) if state['active'] else None,audit=state.get('audit',[])))
    if p=='/stream/pet/voice/status':return ok(dict(enabled=False))
    if p=='/tools':return ok(dict(tools={'read_file':dict(description='读取本地文件',enabled=True)}))
    if req.path.startswith(('/api/','/stream/','/setup/','/config/')):return ok({})
    if p=='/stickers/notice.svg':return web.FileResponse(src/'notice.svg')
    if p=='/audio/voice.wav':return web.FileResponse(out/'voice/voice.wav')
    if p in ['/poster','/poster.html']:return web.FileResponse(src/'poster.html',headers={'Content-Type':'text/html; charset=utf-8'})
    if p=='/sea.svg':return web.FileResponse(src/'sea.svg')
    if p=='/reply.txt':return web.FileResponse(src/'场地回信.txt',headers={'Content-Type':'text/plain; charset=utf-8'})
    d,fn=(base/'pet',p[5:]) if p.startswith('/pet/') else (out/'client',p[1:] or 'index.html')
    f=(d/fn).resolve()
    if d.resolve() in f.parents and f.is_file():return web.FileResponse(f)
    raise web.HTTPNotFound()
app=web.Application()
app.router.add_route('*','/{tail:.*}',api)
if __name__=='__main__':web.run_app(app,host='127.0.0.1',port=18937)
