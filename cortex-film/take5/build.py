from pathlib import Path as P
import re,subprocess
out=P('work/iris')
s=P('src/stage.metal').read_text()
s=s[:s.index('C silk(')]+s[s.index('C envMap('):s.index('C studio(')]+P('take5/optics.in').read_text()+s[s.index(' if(length(q)>2.02'):s.index('C lenses(')]+P('take5/kernel.in').read_text()+s[s.index('kernel void shrink('):]
s=re.sub('float glitch=.*','float glitch=max(bell((t-2.62)*12.),bell((t-37.4)*12.));',s)
s=re.sub(r'col\*=P.k\[19\].*','col*=ss(94.,93.29,t);',s)
(out/'optic.metal').write_text(s)
s=P('src/film.mm').read_text()
s=s[s.index('id<MTLDevice> device;'):]
s=s.replace('src/stage.metal','work/iris/optic.metal')
s=re.sub(r' bool product=.*? int n=',' W=abs(atoi(argv[1]));H=W*9/16;scale=W/1920.;\n int n=',s,flags=re.S)
s=re.sub(r'pic\[0\]=loadImage.*','auto icon=load("../assets/icon");',s).replace('pic[0]','icon')
s=re.sub(r' vector<float> keys.*','prepare();',s)
s=re.sub(' if\\(portrait.*? CGContextClearRect',' Params p={W,H,float(T),float(aa)};\n CGContextClearRect',s,flags=re.S)
s=re.sub(r' if\(product\)Product.*',' compose();',s)
s=re.sub('stringWithFormat:product.*?,int\\(round','stringWithFormat:@"work/iris/f%05d.png",int(round',s)
h=P('take4/film.mm').read_text().split('void edge(')[0].replace('work/final/edit/','work/').replace('>26','>9').replace('../take2','../../take2')
h=h.replace('if(!source)return nullptr;', 'if(!source){fprintf(stderr,"No image %s\\n",name.c_str());exit(6);}')
(out/'film.mm').write_text(h+'\n#include "../../take5/scene.h"\n'+s)
subprocess.check_call('clang++ -std=c++17 -O3 -Wno-deprecated-declarations -fobjc-arc -framework Cocoa -framework Metal -framework MetalPerformanceShaders -framework CoreText work/iris/film.mm -o work/iris/film'.split())
