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
'有了结果，就算完成了吗？',
'说清你要什么。拆任务，找证据，检查结果，交给扣特克斯。',
'提示词，它会替你写好。',
'做到一半断了，怎么接着做？给下一个人，留张交接单。',
'可要是照这个方案做，最容易在哪儿翻车？',
'有人在黑板上提出了质疑。专家私下找主管求证。',
'原来，崩溃之后，系统也会补上一条结果。',
'文件到底写没写进去，还得核实。',
'你能给每个助手写下不同的做事方式。一个动手，一个求证。',
'把这条规则，存进长期记忆。',
'重启，再开一个新对话。',
'它还记得清单的名字，也记得怎么分。',
'按下退出键，随时接手。',
'这一次，先不打勾。',
'说清你要什么。拆任务，找证据，检查结果，交给 Cortex。',
'一次许愿，让人工智能自己分工。'
]):
 if i==1:continue
 name='vo%02d'%i
 p=out/(name+'.wav')
 if not p.exists():
  mx.random.seed(106+i)
  f=tts._synth_qwen3(words)
  if not f:continue
  Path(f).replace(p)
 print(name,sf.info(str(p)).duration,words,flush=True)
