from pathlib import Path
import numpy as np,soundfile as sf,subprocess,math,re,json
from scipy import signal
from scipy.ndimage import maximum_filter1d,uniform_filter1d
d=Path('work/iris/audio')
fs=48000;length=fs*94
def load(f):
 a,s=sf.read(f,always_2d=True,dtype='float32')
 if f.name=='serena.wav':assert len(a)/s<5
 if s!=fs:
  g=math.gcd(s,fs);a=signal.resample_poly(a,fs//g,s//g,axis=0)
 if a.shape[1]==1:a=a.repeat(2,axis=1)
 return a
def edge(a,x=.006,y=.035):
 a=a.copy();u,v=round(x*fs),round(y*fs)
 if u:a[:u]*=np.linspace(0,1,u)[:,None]
 if v:a[-v:]*=np.linspace(1,0,v)[:,None]
 return a
music=load(next(d.glob('music-94s*.wav')))[:length]
fx=load(next(d.glob('music-18s*.wav')))
bed=np.zeros_like(music)
def lay(bus,p,a):
 i=round(fs*p);j=min(length,i+len(a));bus[max(i,0):j]+=a[max(0,-i):j-i]
def cue(p,s,e,gain,pan=0,speed=1):
 a=fx[int(s*fs):int(e*fs)]
 if speed!=1:a=signal.resample_poly(a,100,round(speed*100),axis=0)
 a=edge(a,.004,min(.07,(e-s)*.19))
 a*=gain/max(.001,np.max(np.abs(a)))
 a*=np.sqrt([1-pan,1+pan])
 lay(bed,p,a)
def swoosh(t,g=.25,speed=1,pan=0):
 cue(t-.64/speed,6.87,8.95,g,pan,speed)
def tap(t,g=.17,pan=0,speed=1):
 cue(t-.034/speed,3.146,3.34,g,pan,speed)
def swell(t,g=.25):
 cue(t-.36,14.65,17.85,g)
def pip(t,g=.15,pan=.3,speed=1.):
 cue(t-.03/speed,9.15,9.354,g,pan,speed)
swoosh(.33,.34,.87,.17)
cue(2.54,11.96,12.23,.17,-.21)
cue(2.57,13.06,13.85,.24,.17,.88)
swell(5.8,.32)
swoosh(9.66,.21,1.28)
cue(9.85,.0,2.15,.155,-.2,1.04)
tap(12.79,.24,.44)
swoosh(13.01,.21,1.14,-.36)
cue(14.41,.0,1.4,.078,.21,1.46)
swoosh(17.77,.25,.87,.36)
for i in range(3):tap(17.83+.68*i,.13,-.45+i*.17,1.25-i*.16)
swoosh(21.,.17,1.4)
pip(22.22,.09,.18)
cue(23.61,11.99,13.75,.15,.2)
swell(24.,.18)
swoosh(26.77,.16,1.29,-.5)
swoosh(27.62,.14,1.34,.6)
swoosh(30.66,.225,1.21)
tap(32.14,.15,-.18,.81)
cue(34.64,.5,2.06,.14,.17,1.18)
cue(37.29,11.96,12.24,.19,-.34,.81)
swoosh(37.61,.23,.67,.43)
tap(38.14,.23,.32,.75)
swell(40.,.24)
swoosh(42.6,.14,1.34,-.4)
swoosh(46.06,.19,1.41)
cue(46.36,1.,2.06,.09,.43)
tap(48.09,.19,.21,.86)
swoosh(50.44,.27,.91)
cue(52.66,.01,1.37,.07,-.22)
pip(54.89,.072,-.1)
swoosh(58.65,.20,1.16)
pip(59.59,.09,.49,.84)
tap(64.21,.045,-.34)
pip(69.08,.061,.48,1.)
swoosh(72.44,.235,1.01,-.24)
tap(74.48,.32,-.51,.88);tap(74.61,.275,-.38,.92)
tap(77.16,.31,-.29,.87)
cue(78.38,1.94,2.17,.23,-.13,.78)
swoosh(78.74,.19,1.18)
cue(82.59,1.92,2.31,.36,0,.72)
swoosh(83.03,.15,1.22,-.14)
swoosh(85.38,.16,.7)
cue(86.03,13.146,13.76,.10)
swell(88.73,.32)
pip(89.35,.067,.24,.8)
# Spot level automation, including a short breath after the real Esc event.
key=[(0,1.32),(2,.99),(4,.76),(5.91,.72),(6.3,.68),(22.9,.72),(24.17,.56),(37,.54),(38,.77),(40,.69),(46,.73),(52,.75),(56.8,1.),(58.7,.44),(59.53,.28),(61.7,.35),(65,.52),(71,.57),(72.7,.9),(73.94,.75),(74.12,.66),(81.86,.64),(82.67,.57),(82.73,.045),(83.11,.043),(84.05,.31),(85.37,.64),(88.3,.77),(92.,.85),(94,0.)]
m=np.interp(np.arange(length)/fs,*zip(*key)).astype('f')
takes=[(1.28,0),(5.84,40),(12.64,42),(17.37,28),(23.42,4),(26.7,29),(30.99,45),(37.43,47),(39.94,20),(46.49,9),(50.05,49),(54.44,11),(81.29,36,1.21),(85.43,38)]
dialogue=[(59.61,'serena'),(64.05,'owner'),(69.06,'reply')]
def speak(p,v,cut=0):
 pet=isinstance(v,str)
 a=load(d/((v if pet else 'vo%02d'%v)+'.wav'))[round(cut*fs):]
 sos=signal.butter(2,70 if v=='owner' else 97,fs=fs,btype='highpass',output='sos')
 a=signal.sosfilt(sos,a,axis=0)
 energy=np.sqrt(np.maximum(0,uniform_filter1d(a[:,0]**2,round(fs*.062))))
 ref=np.percentile(energy,81)
 # modest compression preserves pauses, and a softer top end on sibilants
 a*=((.129 if pet else .117)/ref)*(np.maximum(.8,energy/ref)**-.47)[:,None]
 a-=signal.sosfilt(signal.butter(2,8200,fs=fs,btype='highpass',output='sos'),a,axis=0)*.15
 a=edge(a,.014,.048)
 if pet:a*=np.sqrt([1.09,.91] if v=='owner' else [.92,1.08])
 lay(voice,p,a)
 for ms,gain in [(.038,.023),(.061,.018),(.092,.012)]:
  lay(voice,p+ms,a*gain)
 if not pet:
  active=np.where(energy>ref*.05)[0]
  start=int(p*fs)+active[0];end=int(p*fs)+active[-1]
  x=max(0,start-int(.38*fs));y=min(length,end+int(.62*fs))
  level=.32 if p>=22 else .41
  curve=np.interp(np.arange(x,y),[x,start,end,y],[1,level,level,1])
  duck[x:y]=np.minimum(duck[x:y],curve)
def master(s,a):
 a=edge(a,.035,.62)
 peak=maximum_filter1d(np.max(np.abs(a),axis=1),size=2401)
 gain=np.minimum(1.,.792/np.maximum(peak,.001))
 a*=uniform_filter1d(gain,size=951)[:,None]
 sf.write(d/(s+'.wav'),a,fs,subtype='PCM_24')
 print(s,round(20*np.log10(np.max(np.abs(a))),1),'dBFS',flush=True)
 sf.write(d/(s+'_vox.wav'),voice,fs,subtype='PCM_24')
for title,lines in [('Narration',takes+dialogue),('Cinema',dialogue)]:
 voice=np.zeros_like(music);duck=np.ones(length,'f')
 for entry in lines:speak(*entry)
 mix=music*(duck*m)[:,None]+bed*(.74+.26*duck[:,None])+voice
 master(title,mix)
