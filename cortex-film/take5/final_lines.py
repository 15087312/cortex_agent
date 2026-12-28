from pathlib import Path
import sys,os
sys.path.insert(0,str(Path.cwd().parent))
from config.settings import settings
from modules.desktop_pet.voice import tts
import mlx.core as mx
import soundfile as sf
out=Path('work/iris/audio').resolve()
settings.OUTPUT_TTS_OUTPUT_DIR=str(out)
settings.LOGGING_ENABLED=False
os.environ['PET_TTS_QWEN_SPEAKER']='Serena'
os.environ['PET_TTS_QWEN_INSTRUCT']='像在给朋友讲一个你亲身经历的故事。语气沉静自信，清晰紧凑，自然换气，平实克制，普通话。'
for i,words in enumerate([
'提示词不用你写。总指挥，连怎么验收都想好了。',
'提示词，它来写。连怎么验收，都写得清清楚楚。',
'崩溃记录里，有一条系统补上的结果。上面写着，结果未知。那文件，真的写进去了吗？',
'有人翻出了崩溃记录。系统补上的那条结果，写的是，结果未知。',
'有人翻出了崩溃记录。原来那条结果写的是，结果未知。',
'所以，这次写入，只能算，待核实。',
'清单的名字，分类的规则，它都记得。',
'重启，再开个新对话，试试看。',
'让它动手，你随时都能接手。'
],start=42):
 name='vo%02d'%i
 p=out/(name+'.wav')
 if not p.exists():
  mx.random.seed(122)
  f=tts._synth_qwen3(words)
  if not f:continue
  Path(f).replace(p)
 print(name,sf.info(str(p)).duration,words,flush=True)
