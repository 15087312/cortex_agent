from memclient import *
import json,time
file=work/'idle.sse'
def run():
 r=session.post(origin+'/api/stream/pet/chat',json={'text':'','immediate':True},timeout=65,stream=True)
 with file.open('w') as f:
  for l in r.iter_lines():
   if l:f.write(l.decode()+'\n')
 print('status',r.status_code)
 print(str(api('GET','/stream/pet/history')['data']['items'][-1:])[:215])
run()
