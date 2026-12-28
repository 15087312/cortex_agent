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
'说清你要什么。拆任务、找证据、检查结果，交给 Cortex。',
'你只说了一句。总指挥，却写了整段提示词。',
'做到一半断了，怎么接着做？它建议，留一张交接单。',
'公共黑板上，有人提出了质疑。专家还可以私聊。',
'一个负责动手，一个专门找问题。每个角色，都能单独设定。',
'这条规则，进入了它的长期记忆。',
'到底写进去了没有？得再查一次。',
'交接单上，哪些事能算完成？',
'你只要说清楚，想做什么。怎么分工，怎么检查，交给它。',
'提示词？不用自己写。',
'它把你的要求，写进了长期记忆。'
],start=16):
 name='vo%02d'%i
 p=out/(name+'.wav')
 if not p.exists():
  mx.random.seed(106+i)
  f=tts._synth_qwen3(words)
  if not f:continue
  Path(f).replace(p)
 print(name,sf.info(str(p)).duration,words,flush=True)
