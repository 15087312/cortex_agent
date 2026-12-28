from memclient import *
import json
d=work.parent/'iris'
for voice in ['owner2','owner']:
 try:
  out=api('POST','/stream/pet/voice/transcribe',files={'file':('recording.wav',(d/'audio'/f'{voice}.wav').read_bytes(),'audio/wav')},data={'language':'zh'})
  (d/(voice+'.json')).write_text(json.dumps(out,ensure_ascii=False))
  print(out.get('data',{}).get('text'),out.get('success'),out.keys())
 except Exception as e:print(str(e)[:130])
