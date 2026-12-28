from pathlib import Path
import math
import numpy as np
from scipy.signal import resample_poly
import soundfile as sf

audio_dir=Path(__file__).resolve().parents[1]/"work/final/audio"
sample_rate=48000
duration=94
mix_frames=sample_rate*duration

def wave(path):
    samples, rate=sf.read(path,always_2d=True,dtype="float32")
    divisor=math.gcd(sample_rate,rate)
    if rate!=sample_rate:
        samples=resample_poly(samples,sample_rate//divisor,rate//divisor,axis=0)
    if samples.shape[1]==1:
        samples=np.repeat(samples,2,axis=1)
    return samples

def fade(samples,in_time,out_time):
    a,b=round(in_time*sample_rate),round(out_time*sample_rate)
    if a:samples[:a]*=np.linspace(0,1,a,dtype=np.float32)[:,None]
    if b:samples[-b:]*=np.linspace(1,0,b,dtype=np.float32)[:,None]

music=wave(next(audio_dir.glob("music-*.wav")))[:mix_frames]
if len(music)<mix_frames:
    music=np.pad(music,((0,mix_frames-len(music)),(0,0)))
fade(music,.25,1.3)
music*=.84
recordings=[
    (5.48,audio_dir/"narrator.aiff",.23),
    (56.40,audio_dir/"user-pet.aiff",.20),
    (61.13,next((audio_dir.parent/"service/data/output").glob("pet_tts_1798415050659*.wav")),.23),
    (66.95,audio_dir/"user-drive.aiff",.21),
]
bed_gain=np.ones(mix_frames,dtype=np.float32)
voice=np.zeros_like(music)
for start,path,target_rms in recordings:
    take=wave(path)
    fade(take,.025,.05)
    present=np.abs(take)>.004
    rms=float(np.sqrt(np.mean(take[present]**2))) if present.any() else 1
    take*=min(target_rms/max(rms,.01),.82/max(.01,float(np.abs(take).max())))
    i=round(start*sample_rate)
    j=i+len(take)
    voice[i:j]+=take
    left=max(0,i-round(.22*sample_rate))
    right=min(mix_frames,j+round(.38*sample_rate))
    bed_gain[left:i]=np.minimum(bed_gain[left:i],np.linspace(1,.39,i-left))
    bed_gain[i:j]=np.minimum(bed_gain[i:j],.39)
    bed_gain[j:right]=np.minimum(bed_gain[j:right],np.linspace(.39,1,right-j))
mix=music*bed_gain[:,None]+voice
peak=float(np.max(np.abs(mix)))
if peak>.87:mix*=.87/peak
sf.write(audio_dir/"mix.wav",mix,sample_rate,subtype="PCM_16")
