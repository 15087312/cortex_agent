"""Chinese performance, original Sound score edit, and effects for the product cut."""
from pathlib import Path
import sys
import subprocess
import numpy as np
from scipy.io import wavfile

RATE = 48000
DURATION = 88
WORK = Path("work/product")
def frame(time):
    return round(time * RATE)

def original(seconds):
    filename = next(Path("audio").glob(f"music-{seconds}s-*.wav"))
    rate, samples = wavfile.read(filename)
    assert rate == RATE
    return samples.astype(np.float32) / 32768

def add(dest, source, at, gain=1):
    offset = frame(at)
    dest[offset:offset+len(source)] += source * gain

music = original(48)
reel = original(18)
mix = np.zeros((frame(DURATION), 2), np.float32)
for dst, start, end in [(0,0,12), (12,12,28), (28,8,24), (44,16,32), (60,16,28), (72,32,48)]:
    selection = music[frame(start):frame(end)].copy()
    fade = np.linspace(0, 1, frame(.022), dtype=np.float32)[:, None]
    selection[:len(fade)] *= fade
    selection[-len(fade):] *= fade[::-1]
    add(mix,selection,dst,.68)

speech = [
    (0.8, "Reed", 220, "一个想法，说出来就够了。"),
    (5.7, "Tingting", 230, "明天要开评审，帮我比较两套上线方案，给我一页建议。"),
    (10.5, "Reed", 222, "一次许愿。总指挥拆任务，主管盯交付，专家查证据。"),
    (16.2, "Reed", 220, "角色提示词给每个智能体不同的职责和取舍。让人工智能管理人工智能。"),
    (24.2, "Reed", 219, "换个会话，长期记忆也能带上最新约定和待办，你不用再交代一遍。"),
    (31.4, "Reed", 216, "想把方案辩透？Risk 模式，让不同模型公开讨论，也能两两私聊。"),
    (41.4, "Reed", 220, "有异议，就找证据。总指挥把讨论收束成一份答复。"),
    (48.5, "Tingting", 220, "等一下，我刚看了演示画面，也读了你的评审笔记。回滚按钮在第三页。"),
    (54.9, "Reed", 220, "桌宠会主动来找你。它能做动作、发弹窗、发表情包，还能开口说话。"),
    (62.1, "Tingting", 225, "要不，我给你指一下？"),
    (66.6, "Tingting", 220, "打开评审资料，把上线建议找出来。"),
    (73.3, "Reed", 216, "直接跟它说，桌面操作就能动鼠标和键盘。按下退出键，随时可以暂停。"),
    (83.3, "Reed", 215, "Cortex Agent。从一句话开始。"),
]
voice = np.zeros(len(mix), np.float32)
caption_ranges = []
for i, (at, actor, rate, words) in enumerate(speech):
    aiff, wav = WORK / f"spoken-{i}.aiff", WORK / f"spoken-{i}.wav"
    subprocess.run(["say","-v",f"{actor} (中文（中国大陆）)","-r",str(rate),"-o",str(aiff),words], check=True)
    subprocess.run(["ffmpeg","-v","error","-y","-i",str(aiff),"-af","silenceremove=start_periods=1:start_threshold=-46dB,highpass=f=105,acompressor=threshold=0.11:ratio=3:attack=8:release=95","-ar","48000","-ac","1",str(wav)],check=True)
    _, samples = wavfile.read(wav)
    samples = samples.astype(np.float32)/32768
    max_duration=(speech[i+1][0] if i+1<len(speech) else 87.8)-at-.15
    if len(samples)>frame(max_duration):
        ratio=len(samples)/frame(max_duration)
        subprocess.run(["ffmpeg","-v","error","-y","-i",str(aiff),"-af",f"atempo={ratio:.4f},highpass=f=105,acompressor=threshold=0.11:ratio=3","-ar","48000","-ac","1",str(wav)],check=True)
        _, samples=wavfile.read(wav)
        samples=samples.astype(np.float32)/32768
    samples=samples[:frame(max_duration)]
    level = np.sqrt(np.mean(samples * samples))
    if level < .0001:raise RuntimeError(f"No speech for line {i}")
    samples *= min(6.,.145/level)
    f=frame(at); stop=f+len(samples)
    voice[f:stop]+=samples
    envelope=mix[max(0,f-frame(.12)):min(len(mix),stop+frame(.22))]
    width=len(envelope)
    control=np.full(width,.32,dtype=np.float32)
    head=min(frame(.12),width); tail=min(frame(.22),width)
    control[:head]=np.linspace(1,.32,head)
    control[-tail:]=np.linspace(.32,1,tail)
    envelope*=control[:,None]
    caption_ranges.append((f / RATE, stop / RATE, words))
    print(f"{at:.2f}-{stop/RATE:.2f} {actor}",flush=True)
for at,start,end,gain in [(0,.1,1.8,.8),(4,4,4.8,.6),(9.97,10.5,10.79,.65),(15.95,4,4.85,.62),(22.82,12,13.2,.9),(30,4,4.8,.66),(36.4,10.52,10.78,.72),(40.7,10.85,11.07,.65),(47.7,12,13.6,.9),(52.25,10.49,10.83,.6),(57.15,12,13.2,1.),(60.8,12,13.2,.85),(65.85,4,4.8,.7),(71.7,10.55,10.82,.8),(73.25,10.88,11.17,.8),(79.18,10.51,10.81,.75),(81.95,4,4.99,.82)]:
    seg=reel[frame(start):frame(end)].copy()
    fade=np.linspace(0,1,frame(.012),dtype=np.float32)[:,None]
    seg[:len(fade)]*=fade
    seg[-len(fade):]*=fade[::-1]
    add(mix,seg,at,gain)
mix+=voice[:,None]*.94
hot = np.abs(mix) > .77
mix[hot] = np.sign(mix[hot]) * (.77 + .16 * np.tanh((np.abs(mix[hot]) - .77) / .16))
mix[-frame(.26):]*=np.linspace(1,0,frame(.26))[:,None]
wavfile.write(Path(sys.argv[1]) if len(sys.argv)>1 else WORK/"audio.wav",RATE,(mix*29500).astype(np.int16))

def timestamp(seconds):
    total = round(seconds * 1000)
    minutes, tail = divmod(total, 60_000)
    whole, millis = divmod(tail, 1000)
    return f"00:{minutes:02d}:{whole:02d},{millis:03d}"

def wrap_cn(text):
    if len(text) < 29:
        return text
    for split_at in sorted(range(8,len(text)-7),key=lambda i:abs(i-len(text)/2)):
        if text[split_at-1] in "，。？！":
            return text[:split_at]+"\n"+text[split_at:]
    return text

caption_text = "\n".join(
    f"{i}\n{timestamp(start)} --> {timestamp(stop)}\n{wrap_cn(words)}\n"
    for i, (start, stop, words) in enumerate(caption_ranges, 1)
)
(WORK/"captions.srt").write_text(caption_text, encoding="utf-8")
