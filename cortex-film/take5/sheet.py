from PIL import Image
import glob,sys
files=sorted(glob.glob('work/iris/f[0-9]*.png'))
if len(sys.argv)>1:files=[f for f in files if float(sys.argv[1])<=int(f[-9:-4])/100<float(sys.argv[2])]
o=Image.new('RGB',(1440,270*((len(files)+2)//3)))
for i,f in enumerate(files):
 a=Image.open(f).convert('RGB').resize((480,270),Image.Resampling.LANCZOS)
 o.paste(a,(480*(i%3),270*(i//3)))
o.save('work/iris/checksheet.jpg',quality=94)
