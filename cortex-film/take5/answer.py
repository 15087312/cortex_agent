from client import *
import json,sys,asyncio,websockets
async def go():
 sid=(work/(sys.argv[1]+'.sid')).read_text()
 async with websockets.connect('ws://127.0.0.1:18946/stream/ws/'+sid+'?api_key='+session.headers['X-API-Key'],origin=origin,proxy=None) as ws:
  await ws.send(json.dumps(dict(type='interactive_response',request_id=sys.argv[2],answer=sys.argv[3])))
  await asyncio.sleep(1)
asyncio.run(go())
