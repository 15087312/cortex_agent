"""Mix the original 48 kHz score and the isolated Sound foley reel."""
from pathlib import Path
import numpy as np
from scipy.io import wavfile
from scipy.signal import resample_poly
from fractions import Fraction
sr=48000
def load(length):
    path=next(Path('audio').glob(f'music-{length}s-*.wav'))
    rate,x=wavfile.read(path)
    assert rate==sr and x.shape==(sr*length,2)
    return x.astype(float)/32768
score=load(48)
fx=load(18)
def ix(t):return int(round(t*sr))
def ease(x):return .5-.5*np.cos(np.clip(x,0,1)*np.pi)
def render(short):
    # Both phrases land on 120 BPM bar lines. Join them ahead of the downbeat.
    if short:
        out=score[:ix(28)].copy()
        t=15.82
        join=ix(t)
        ramp=ease(np.arange(ix(.14))/ix(.14))[:,None]
        out[join:join+len(ramp)]=out[join:join+len(ramp)]*(1-ramp)+score[join+ix(20):join+ix(20)+len(ramp)]*ramp
        out[join+len(ramp):]=score[join+ix(20)+len(ramp):]
    else:out=score.copy()
    def cue(at,lo,hi,db=0,ratio=1,pan=0,reverse=False,tail=.04):
        if short:
            if at>=35.0: at-=20
            elif at>=12.:return
        seg=fx[ix(lo):ix(hi)].copy()
        if reverse:seg=seg[::-1]
        k=Fraction(ratio).limit_denominator(100)
        seg=resample_poly(seg,k.denominator,k.numerator,axis=0)
        seg*=10**(db/20)*np.sqrt([1.-pan,1+pan])
        t=np.arange(len(seg))/sr
        seg*=(ease(t/.006)*ease((len(seg)/sr-t)/tail))[:,None]
        out[ix(at):ix(at)+len(seg)]+=seg
    cue(.07,.04,1.97,1,.87,-.33)
    cue(1.79,1.26,1.94,3,1.28,.25)
    cue(3.92,1.965,2.60,-4,1.04)
    cue(4.015,4.,4.82,-3,.74)
    cue(5.92,10.54,10.76,-9,.82,-.1)
    cue(6.34,15.72,17.997,4,1.39)
    cue(7.965,4.,4.89,0,1.12)
    cue(8.83,11.98,13.68,5,.95,.18)
    cue(11.42,.275,1.96,2,1.62,-.1,True)
    cue(13.45,6.945,8.35,2,.858,.12)
    cue(15.43,8.42,8.68,-2,1,.49)
    cue(15.18,.3,1.965,6,1.72,.1)
    for i in range(3):cue(16.71+.31*i,10.55,10.8,-6,1.11+.19*i,-.37+.35*i)
    cue(19.356,16.9,17.99,4,1.72)
    cue(19.97,11.999,13.6,6,1.36,-.13)
    cue(22.44,6.92,8.35,-1,1.6,.27)
    cue(23.925,4.,4.91,-1,1.13)
    cue(25.71,.08,1.962,4,.79,.43,True)
    cue(27.893,4.,4.99,-1,.86)
    cue(29.08,16.15,17.985,5,1.99)
    cue(29.925,10.54,10.82,-4,.71)
    cue(31.73,8.392,8.878,-2,1.1)
    cue(31.931,11.98,13.39,5,1.1)
    cue(33.922,1.95,2.645,-3,1.27)
    cue(35.02,16.4,17.99,8,1.65)
    cue(35.952,4.,4.995,1,.98)
    cue(36.16,.19,1.95,6,.83,.26)
    for i in range(4):cue(36.645+.35*i,10.55,10.8,-9,1.21+.18*i,-.5+.32*i)
    cue(39.35,.2,1.96,4,1.54,-.27,True)
    cue(42.031,11.98,13.52,10,1.04,.05)
    cue(43.944,3.98,4.995,1,.89)
    # Trim peaks very gently, retain the two deliberate breaks and the logo decay.
    out*=.954
    threshold=.812
    above=abs(out)>threshold
    out[above]=np.sign(out[above])*(threshold+.071*np.tanh((abs(out[above])-threshold)/.071))
    out[:ix(.006)]*=ease(np.arange(ix(.006))/ix(.006))[:,None]
    out[-ix(.22):]*=ease(np.arange(ix(.22))[::-1]/ix(.22))[:,None]
    name='portrait' if short else 'full'
    wavfile.write('work/'+name+'.wav',sr,np.round(out*32767).astype('int16'))
    print(name,20*np.log10(abs(out).max()),20*np.log10(np.mean(out**2)**.5))
render(False)
render(True)
