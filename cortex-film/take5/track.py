import cv2 as cv,numpy as np
from pathlib import Path
d=Path('work/iris')
def load(i):return cv.imread(str(d/('frames/d%04d.png'%i)),0)
# Derive reference and track the cursor baked in the native recording.
ref=load(1)[824:856,1584:1610]
frames=[]
for i in range(1,391):
 f=load(i)
 _,r,_,(x,y)=cv.minMaxLoc(cv.matchTemplate(f[0:920,410:1800],ref,cv.TM_CCOEFF_NORMED))
 x=(410+x+4)/2;y=(y+4)/2
 if r>.55:pos=(x,y)
 frames.append([*pos,r,f[145,821],f[209,1216],f[385,771]])
np.savetxt(d/'points.txt',frames,fmt='%.3f')
for i,(x,y,r,a,b,c) in enumerate(frames):
 if i==0 or (x,y)!=tuple(frames[i-1][:2]) or [a,b,c]!=frames[i-1][3:]:
  print(round(i/30,2),x,y,round(r,2),a,b,c)
