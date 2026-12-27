from pathlib import Path
import json,sys,requests,datetime as dt
work=Path(__file__).resolve().parents[1]/'work/code'
s=requests.Session()
s.trust_env=False
url='http://127.0.0.1:18946/api'
s.headers.update({'origin':'http://127.0.0.1:18946'})
r=s.post(url+'/config/client-session');print('session',r.status_code)
r.raise_for_status()
s.headers.update({'X-API-Key':r.json()['data']['session_token']})
if 'new' in sys.argv:
 r=s.post(url+'/tools/call',json={'tool_name':'calc_expr','params':{'expression':'2400 - 200 + 800'}},timeout=10)
 print('call',r.status_code,r.text[:180])
r=s.get(url+'/tools/events?limit=20')
r.raise_for_status()
events=[{k:e.get(k) for k in ('tool','timestamp','datetime','success')} for e in r.json()['data']['events']]
(work/('after-event.json' if 'later' in sys.argv else 'event.json')).write_text(json.dumps(events,ensure_ascii=False,indent=2))
print('events',len(events),events[-2:])
