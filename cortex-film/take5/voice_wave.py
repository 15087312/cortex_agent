import numpy as np,soundfile as sf
out=np.zeros(2820)
for name,time in [('serena',59.61),('owner',64.05),('reply',69.06)]:
 a,s=sf.read('work/iris/audio/'+name+'.wav')
 width=s//30;rms=np.std(a[:len(a)//width*width].reshape(-1,width),1)
 i=round(time*30);out[i:i+len(rms)]=np.sqrt(rms/rms.max())
np.savetxt('work/iris/volume.txt',np.convolve(out,[.15,.7,.15],'same'))
