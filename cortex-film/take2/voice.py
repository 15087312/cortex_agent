from pathlib import Path
import os, sys, importlib.util, time
from lines import lines
root = Path(__file__).resolve().parents[2]
work=root/'cortex-film/work/live/voice'
work.mkdir(parents=True,exist_ok=True)
os.environ.update(HF_HUB_OFFLINE='1',PET_TTS_ENGINE='qwen3', PET_TTS_QWEN_MODEL="mlx-community/Qwen3-TTS-12Hz-0.6B-CustomVoice-8bit",PET_TTS_QWEN_INSTRUCT='')
spec=importlib.util.spec_from_file_location('tts',root/'modules/desktop_pet/voice/tts.py')
tts=importlib.util.module_from_spec(spec)
spec.loader.exec_module(tts)
tts._output_dir=lambda: work
import mlx.core as mx
import soundfile as sf
for i,(key,spk,words) in enumerate(lines):
    f=work/(key+'.wav')
    if f.exists() or (len(sys.argv)>1 and key not in sys.argv[1:]): continue
    mx.random.seed(9623+i)
    os.environ["PET_TTS_QWEN_SPEAKER"]=spk
    start=time.monotonic()
    path=tts._synth_qwen3(words)
    if not path: raise RuntimeError(key)
    Path(path).rename(f)
    print(key,spk,sf.info(f).duration,round(time.monotonic()-start,1),flush=True)
