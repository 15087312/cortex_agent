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
'会话突然中断，怎么接着做？它给出的方案，是一张交接单。',
'不同的模型，能在公共黑板上讨论，也可以私聊。',
'有人提了个反例。系统崩溃后，也会补上一条结果。可文件，真的写进去了吗？',
'有人把崩溃记录翻了出来。原来，系统会自动补上一条结果。',
'这一次，先不打勾。',
'它先开了口。',
'重启。换个新对话，它还记得吗？',
'清单叫什么，哪些事要核实，它都记得。',
'鼠标在动。想接手？按一下退出键。',
'留一张交接单。下次回来，就知道从哪儿继续了。',
'这次，我们先不打勾。',
'用户只说了一句。总指挥就把目标、边界和验收条件，都写进了提示词。',
'说清你要什么。拆任务，找证据，检查结果，交给 Cortex。',
'做到一半，突然中断。怎么接着做？它提议，做个交接单插件。'
],start=27):
 name='vo%02d'%i
 p=out/(name+'.wav')
 if not p.exists():
  mx.random.seed(122)
  f=tts._synth_qwen3(words)
  if not f:continue
  Path(f).replace(p)
 print(name,sf.info(str(p)).duration,words,flush=True)
