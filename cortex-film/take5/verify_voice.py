from memclient import *
import json,glob
d=work.parent/'iris'
for f in [*sorted((d/'audio').glob('vo*.wav')),d/'audio/serena.wav',d/'audio/reply.wav']:
 try:
  out=api('POST','/stream/pet/voice/transcribe',files={'file':('recording.wav',f.read_bytes(),'audio/wav')},data={'language':'zh'})
  print(f.stem,out.get('data',{}).get('text'),flush=True)
 except Exception as e:print(str(e)[:130])
