from pathlib import Path
import sys,os,shutil
sys.path.insert(0,str(Path.cwd().parent))
from config.settings import settings
from modules.desktop_pet.voice import tts
import mlx.core as mx
import soundfile as sf
out=Path('work/iris/audio').resolve()
settings.OUTPUT_TTS_OUTPUT_DIR=str(out)
settings.LOGGING_ENABLED=False
for name,speaker,words,seed in [('owner','Ryan','嗯，打开文件夹，帮我把那份交接单找出来。',46),('owner2','Aiden','好啊，打开文件夹，帮我把交接单找出来。',66),('reply','Serena','好，我帮你找。',85)]:
 os.environ['PET_TTS_QWEN_SPEAKER']=speaker
 os.environ['PET_TTS_QWEN_INSTRUCT']='放松的朋友之间聊天，真实，自然，语气温和。'
 mx.random.seed(seed)
 f=tts._synth_qwen3(words)
 if f:
  p=Path(f).replace(out/(name+'.wav'))
  print(name,sf.info(str(p)).duration)
shutil.copy('work/direction/recordings/pet.wav',out/'serena.wav')
