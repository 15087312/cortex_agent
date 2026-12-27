#include <metal_stdlib>
using namespace metal;
typedef float2 V;
typedef float3 C;
struct Params{int w,h;float time,aa;float k[20];};
constexpr sampler sm(coord::normalized,filter::linear,address::clamp_to_edge);
constant C mint=C(.12,1.,.72),sky=C(.16,.56,1.),gold=C(1.,.55,.18),coral=C(1.,.133,.04),snow=C(.76,1.,.96),dark=C(.00048,.0012,.0017);
constant float pi=3.14159265;
float sat(float v){return saturate(v);}
float sq(float v){return v*v;}
float ss(float a,float b,float t){float u=sat((t-a)/(b-a));return u*u*(3.-2.*u);}
float out(float a,float b,float t){return 1.-sq(sq(1.-sat((t-a)/(b-a))));}
float bell(float x){return exp2(-x*x);}
float fade(float x){return exp2(-abs(x));}
float hash(float n){return fract(sin(n*1.173)*4374.512);}
float hash2(V p){C p3=fract(C(p.xyx)*.1031);p3+=dot(p3,p3.yzx+33.33);return fract((p3.x+p3.y)*p3.z);}
V rot(V v,float r){return V(v.x*cos(r)-v.y*sin(r),v.y*cos(r)+v.x*sin(r));}
float rndbox(V p,V b,float r){V q=abs(p)-b+r;return min(max(q.x,q.y),0.)+length(max(q,0.))-r;}
C dust(V uv,float t,float count){
 C c=0.;
 for(int i=0;i<4;i++){float k=float(i);
 V u=uv*(count+k*3.)+V(t*(.38+.45*k),t*.122)+k*5.;
 V id=floor(u);float a=hash2(id+9.);V v=fract(u)-.1-.8*V(a,hash2(id));float rad=.013+sq(k)*.004;
 float l=length(v)/rad;float d=bell(l)*ss(.75,1.,hash2(id+4.))*sat(.5+.5*sin(a*40.+t*1.7));
 c+=mix(mint,snow,a)*d*(.43/(1.+k*k));}return c;}
C silk(V p,float t,float px,int mode){
 bool end=mode==2;
 float v=end?t-36.:t;
 float pan=end?(-.14+.26*ss(36.,40.,t)):.16-.25*v;
 V q=rot(p,(end?-.24:.27)-.09*v);
 q.x+=pan;float x=q.x;
 float z0=end?.35:.23;
 C c=dark+sky*.004*bell(p.y+1.)+mint*.007*bell(q.x-1.);
 // Several bundles with independent focus planes, fine strands, specular wave packets.
 for(int i=0;i<108;i++){
  float f=float(i),h=hash(f+40.),m=hash(f+91.),g=hash(f+31.);
  float b=floor(f/36.);float u=fract(f/36.)-.5;
  float ph=x*(1.63-.15*b)+v*.74+.7*b;
  float spine=.5*sin(ph)-.14*sin(2.36*x-.7*v);
  float span=(.4+.22*b+.38*sin(ph*1.44+1.5));
  float y=spine+u*span+.09*(h-.5)+.2*b-.24+.08*sin(x*2.+3.6*g+v);
  if(end)y=mix(y*.82,-.38+u*.36+b*.13+.11*sin(x*1.25+g),.66*ss(36.,39.,t));
  float d=abs(q.y-y);
  float depth=(b-1.)*.52+u*.7+.38*(g-.5)+.36*sin(.87*x+v+.85*b);
  float focus=abs(depth-.1);
  float w0=(.00065+.0016*m*m)*sqrt(1.+sq(.82*cos(ph)-.33*cos(2.36*x-.7*v)+.49*u*cos(ph*1.44+1.5)));
  float w=w0+px*.45+.046*focus*focus;
  if(d>w*3.+.01)continue;
  float o=d/w;
  float fiber=(.76*bell(o*1.48)+.4*bell((o-.75)*5.))*w0/w;
  float packet=fract(.231*x-.68*v+.18*h+.7*b+.009*f)-.5;
  float speed=bell(packet*9.)+5.*bell(packet*61.);
  float spot=pow(sat(.5+.5*cos(x*14.+v*7.+g*335.)),9.)*bell(packet*3.);
  C tone=mix(sky,mint,ss(-.14,.42,m));
  tone=mix(tone,snow,.52*spot+.2*speed/(1.+speed));
  if(g>.936)tone=gold;
  c+=tone*fiber*(.11+1.2*sq(h)+(.5+m*1.9)*speed+3.*spot);
  c+=mint*.025*w0/(d+.005);
 }
 return c+dust(p,t,5.)*.46;}
C transit(V p,float t,float px){
 float a=t>30.?t-30.:t;float speed=ss(2.,4.,a);
 V point=V(.63-.32*speed,.15+.04*speed);
 V v=rot(p-point,.17-.2*speed);float r=length(v);float theta=atan2(v.y,v.x)/pi;
 C color=mix(mint,gold,.04);C c=dark+.036*mint*bell(r*2.)+.09*mint*fade(r*9.);
 for(int j=0;j<3;j++){
   float rad=15.+float(j)*13.;
   float k=theta*rad+sin(r+j+a)*.34+j*.811;
   float s=hash(floor(k)+float(j)*37.);
   float d=abs(fract(k)-.5)*r*pi/rad;
   float z=1./(r+.09)*.59+a*(2.+.72*s)+10.*s;
   float q=fract(z)-.5;float l=bell(q*(7.+s*9.));
   float width=.0005+.001*s*s+.0004*r+px*.5;
   C hue=mix(sky,mint,s);if(s<.095)hue=gold;
   c+=hue*(.008+.3*sq(s)+l*2.35)*bell(d/width)*ss(.1,.45,r)*ss(.4,.73,s+.23);
   c+=hue*bell(d/.018)*l*.18;
 }
 float ring=1./(fract(a*.74)+.05)*.19;
 c+=snow*bell((r-ring)/(.0015+px))*.3;
 c+=snow*.17*bell(v.y*540.)*fade(v.x*2.)+.1*mint*bell(v.y*54.)*fade(v.x*3.);
 c+=snow*1.2*fade(r*53.);
 return c;}
C interrupt(V p,float t,float px){
 bool last=t>30.;float a=last?t-34.:t-4.;
 float on=last?ss(1.05,2.,a):ss(3.1,4.,a);
 float split=.18+.4*out(0.,.65,a)-.58*on;
 float shake=exp2(-7.*a)*.081+.0013;
 float dy=(hash(floor(p.x*52.)+floor(40.*t))-.5)*shake;
 float gap=abs(p.x)-split;float d=abs(p.y-dy);
 float fadeout=last?1.:1.-ss(1.63,2.1,a);
 C tint=mix(coral,mint,on);
 C c=dark+tint*.017*bell(1.9*p.y)*fadeout;
 c+=tint*(bell(d/(.00125+px*.4))*1.4+.052*fade(16.*d))*ss(-.01,.021,gap)*fadeout;
 float r=length(V(d,gap));
 c+=tint*(2.8*fade(r*150.)+.13*fade(16.*r))*fadeout;
 c+=mint*on*(bell(d*450.)*6.+.57*fade(d*12.))*bell(.83*p.x);
 c+=mint*on*on*fade(length(p)*8.)*3.;
 return c;}
C envMap(C r,C pos,float t){
 r=normalize(r+.23*pos);
 r.xz=rot(r.xz,t*.54);
 float a=atan2(r.x,r.z);float h=r.y;
 C c=dark+.011*sky*(h+.99);
 float s=sin(a+.32);
 c+=C(1.3,1.56,1.7)*ss(.4,.97,h)*(.65+.4*s);
 c+=C(.33,.9,1.3)*bell((h-.24)*16.)*sat(s+.4);
 c+=mint*.46*bell((h+.44)*26.);
 c+=snow*2.6*bell((h+.39)*180.);
 c+=C(1.,.97,.83)*4.2*bell((cos(a+.6)-.31)*23.)*ss(-.8,.3,h);
 c+=C(.44,1.,1.)*7.*bell((cos(a-.41)-.1)*69.);
 c+=C(.3,.54,.88)*.91*bell((cos(a+1.25)+.38)*6.);
 c+=C(.12,.79,.64)*2.*bell((sin(a*1.5)+.68)*25.)*ss(.24,-.51,h);
 c+=gold*1.35*bell((sin(a+1.)-.18)*22.)*ss(0.,-.45,h);
 return c;}
struct Form{float ry,rx,rz,D,w,sep,thick; int stacks;};
C turn(C p,Form f){
 p.xy=rot(p.xy,f.rz);p.xz=rot(p.xz,f.ry);p.yz=rot(p.yz,f.rx);return p;}
float local(C &p,Form f){
 float index=clamp(round(p.z/f.sep),-float(f.stacks),float(f.stacks));p.z-=index*f.sep;return index;}
float shape(C p,Form b){
 local(p,b);V a=V(rndbox(p.xy,V(1.),.24),abs(p.z)-b.thick);
 float radius=min(b.thick*.46,.058);
 a+=radius;return min(max(a.x,a.y),0.)+length(max(a,0.))-radius;}
C normal(C p,Form b){
 C e=C(.00065,0.,0.);
 return normalize(C(shape(p+e.xyy,b)-shape(p-e.xyy,b),shape(p+e.yxy,b)-shape(p-e.yxy,b),shape(p+e.yyx,b)-shape(p-e.yyx,b)));}
float deer(V q,texture2d<float> logo){
 V uv=.5+q*V(.401,-.401);
 float r=logo.sample(sm,uv).r;return ss(.32,.85,r);}
C studio(V p,float t){
 C c=dark+.004*sky*bell(p.x+.3);
 c+=mint*(.066*bell(length((p-V(.98,-.3))*V(.95,1.7)))+.018*bell(p.x-1.6));
 c+=sky*.059*bell(length((p-V(.63,.78))*V(1.41,2.1)));
 c+=snow*.018*bell((p.y+.8)*4.)*bell(p.x-.44);
 return c;}
C glass(V p,float t,float px,texture2d<float> logo){
 bool many=t>15.99&&t<22.;bool tail=t>43.99;bool macro=t<8.95;
 float a=many?t-16.:(tail?t-44.:t-8.);
 float u=out(0.,1.62,a);
 V q=p;
 float z=many?.745-.105*ss(0.,2.,a)+.03*ss(3.,4.,a):.68+.035*cos(a);
 float shift=many?.73:(tail?0.:.84);
 Form f;f.stacks=many?1:0;f.thick=many?.092:.19;
 f.sep=many?.20+.45*ss(.16,1.37,a)+.12*ss(1.56,3.8,a):1.;
 f.rz=many?.20*sin(a*1.47):-.12+.08*a;
 f.rx=many?1.12-.178*cos(a*1.42):-.29+.13*a;
 f.ry=many?-.87+a*.32:.76-.137*a;
 if(many){q.x-=shift*(.49+.51*u);q.y+=.015;z+=.84*(1.-u);}
 else if(tail){q.y-=.40;z=.229+.12*(1.-u);f.ry=.4*(1.-u)+.1*cos(a);f.rx=.08*cos(a);f.rz=0.;}
 else {q.x-=shift*out(.36,1.8,a);q.y+=.04-.08*sin(a*1.2);z+=2.35*(1.-u)+1.2*ss(3.58,4.,a);f.ry+=1.03*(1.-u);f.rx-=.58*(1.-u);f.rz-=.72*(1.-u);}
 C c=studio(p,t);
 if(tail)c=dark+(c-dark)*.26+mint*.031*bell(length(q)*2.1);
 if(length(q)>2.02*z)return c;
 C ro=turn(C(0,0,6.),f),rd=turn(normalize(C(q/z,-6.)),f);
 float d=3.5;bool hit=false;C w;
 for(int i=0;i<82;i++){w=ro+rd*d;float h=shape(w,f);if(h<.0005){hit=true;break;}if(d>8.3)break;d+=h;}
 if(!hit)return c;
 C n=normal(w,f);C r=reflect(rd,n);C tr=refract(rd,n,.678);
 C lp=w;float index=local(lp,f);
 float facing=abs(dot(rd,n));float F=.055+.945*pow(1.-facing,3.6);
 C reflection=envMap(r,w,t);
 float dist=rndbox(lp.xy,V(1.),.24);
 float top=ss(.54,.96,abs(n.z));
 C col=reflection*(F*.61+.035*(1.-top));
 float eye=1./max(.17,abs(tr.z));
 float travel=lp.z<-.01?.0:(lp.z+f.thick)*eye;
 V g=lp.xy+tr.xy*travel;
 float d2=rndbox(g,V(.935),.211);
 float bevel=ss(-.06,.0,dist);
 C turquoise=mix(C(.001,.008,.022),C(.004,.185,.155),sat(.41+.38*g.x-.36*g.y));
 C tone=index>0.?snow:(index<0.?sky:mint);
 if(many)turquoise=mix(turquoise,tone*.074,.55);
 C body=turquoise*(.38+.42*ss(.85,-.9,g.y)+.11*sin(t*2.+4.*g.y));
 body+=mint*.026*bell((g.y+g.x*.74+.38)*3.);
 body+=tone*(.46*bell((d2+.004)*124.)+.067*bell(d2*20.)+.6*bell((dist+.049)*270.));
 body+=snow*bell((d2+.032)*480.)*.5;
 float wave=g.x*.57+g.y+.95*sin(t*1.3);
 body+=sky*(.041*bell(wave*5.)+.05*bell((wave+.18)*31.));
 float d3=abs(lp.z);
 body+=tone*(.025+.085*abs(n.y))*bevel;
 body+=envMap(reflect(tr,C(0,0,1.)),lp,t)*.08*(1.-top);
 body+=mint*(.12*bell((d3-.022)*146.)+.6*bell((d3-.065)*230.))*(1.-top);
 if(!many||index>0.){
   V uv=lp.xy+tr.xy*.095;
   float a1=deer(uv,logo),a2=deer(uv+tr.xy*.061,logo);
   C emblem=mix(C(.55,.45,.26),C(1.02,.92,.72),sat(uv.y+.7));
   emblem*=pow(logo.sample(sm,.5+uv*V(.401,-.401)).rgb,C(2.4));emblem+=.38*snow*bell((wave-.1)*5.);
   body=mix(body,body*.42+gold*.3,a2*top);body=mix(body,emblem,a1*top);
 }else{
   V grid=fract(g*17.)-.5;
   body+=tone*.62*bell(length(grid)*6.5);
 }
 col+=body*(1.-F);
 col+=tone*bell((dist+.008)*220.)*.34;
 return col;}
C lenses(V p,float t,float px){
 float a=t-20.,u=out(0.,.77,a);
 V q=p;
 float z=1.+.65*(1.-u)+2.*sq(ss(2.12,2.5,a));
 q.y-=.134;q/=z;
 int j=int(clamp(round(q.x/max(.12,1.04*u)),-1.,1.));
 q.x-=float(j)*1.04*u;
 float r=length(q);
 C ink=C(.014,.028,.034);
 float angle=atan2(q.y,q.x);
 C hue=j<0?mint:(j>0?C(.87,.64,.27):C(.21,.57,1.));
 C backdrop=C(.77,.87,.85)*(.4+.56*bell(p.y-1.))+.18*sky*bell(p.x+.32);
 backdrop*=1.-.49*bell(length(V(q.x*2.7,(q.y+.426)*15.)))-.26*bell(length(V(q.x*1.6,(q.y+.53)*5.)));
 backdrop+=hue*.83*bell(length(V(q.x*4.,(q.y+.427)*24.)));
 float R=(.367+.012*sin(t*3.+float(j)))*(.12+.88*u);
 if(r>R+px)return backdrop;
 C n=C(q/R,sqrt(max(0.,1.-sq(r/R))));
 C view=C(0.,0.,-1.),norm=n;norm.xy=rot(norm.xy,-.09*a+.42*j);
 C rr=reflect(view,norm);C refl=envMap(rr,norm,.7*t+j);
 float f=.04+.86*pow(1.-n.z,3.);
 C c=ink*.36+refl*(f*.45+.09*ss(.45,.94,n.y));
 float lr=r/R;
 c+=hue*(.5+.4*cos(2.*angle+a))*bell((lr-.91)*19.);
 c+=snow*.57*bell((lr-.967)*121.);
 c+=sky*.4*bell((lr-.87)*94.);
 c+=hue*.32*bell((lr-.77)*28.)*ss(-.2,-.9,n.y);
 C m=n;m.xy=rot(m.xy,.22*j+a*.91);m.xz=rot(m.xz,a*1.41+.84*float(j));m.zy=rot(m.zy,a*1.2);
 float ring=abs(m.z);float inner=ss(.84,.6,lr);
 float lines=m.y*13.+3.*sin(m.z*5.+t);
 float wire=abs(fract(lines)-.5);
 float packet=bell((m.x-sin(t*4.))*.3);
 c+=inner*hue*(.045+ss(.105,.014,wire)*(.18+.88*sq(m.x))*packet);
 c+=inner*hue*bell((lr-.65)*53.)*.34;
 c+=.48*hue*bell((n.y+.6)*7.)*ss(.9,.6,lr);
 c+=1.3*snow*bell((n.y-.62-.18*n.x)*32.)*bell(n.x*2.5);
 return mix(c,backdrop,ss(R-px,R+px,r));}
C tools(V p,float t,float px){
 float a=t-22.5;
 float v=out(0.,.84,a);float u=ss(1.43,2.2,a);
 C c=studio(p,t)*.73;
 V q=p-V(.754,.0);
 q=rot(q,.51-.27*v-.09*a);
 q.y/=.73+.18*v;
 q/=1.+.94*(1.-v)+.8*ss(3.21,3.54,a);
 q=q/(1.-.175*q.y);
 q=q/.117;
 V id=round(q);
 V g=q-id;
 float sid=id.x+15.*id.y;
 float index=sid+67.;
 if(index<0.||index>144.||abs(id.x)>7.1)return c;
 float key=step(.5,step(abs(id.x),5.)*step(abs(id.y-.5),.501));
 float active=1.-u*(1.-key);
 float wave=ss(0.,.4,a-.018*(id.x+id.y+12.));
 float pop=bell((id.x-a*11.+16.)*.3);
 float elev=.025+wave*(.044+.24*active+.092*pop);
 g.y-=.74*elev;g.x+=.12*elev;
 float d=rndbox(g,V(.446),.112);
 float base=rndbox(g-V(.0,-elev*.56),V(.446,.446+elev*.48),.112);
 float h=hash(index+4.);float flare=bell((t*8.-187.-id.x+id.y)*.43);
 C highlight=mix(sky,mint,h);
 if(base>.023)return c*.29+highlight*active*.021*wave*fade(base*11.);
 C cap=C(.011,.022,.031)+highlight*.035*ss(-.4,.33,g.y);
 cap+=wave*active*(highlight*(.06+.12*h+.22*flare)+C(.07)*pop);
 cap+=wave*active*key*u*(mint*(.92+.19*cos(sid+t*9.)));
 cap+=highlight*(.13+.92*active)*wave*bell((d+.043)*39.);
 cap+=snow*.43*bell((d+.018)*72.)*ss(.1,.38,g.y);
 cap+=highlight*(active*wave+.08)*bell(length(g)*11.);
 C bezel=highlight*(.014+wave*active*.08)*(.49+.44*cos(g.y*31.));
 return mix(bezel,cap,ss(.0,-.021,d));}
C sheets(V p,float t,float px){
 float a=t-26.,u=ss(.35,1.98,a);
 float dissolve=ss(3.56,4.01,a);
 C c=studio(p,t)*.66;
 V q=p-V(.79,.03);
 q=rot(q,-.22+.16*a);
 q/=1.+.26*(1.-out(0.,.91,a))+dissolve;
 float ry=.42+a*.11;
 float rx=.34+.14*sin(a*1.3)+u*.12;
 float gap=mix(.055,.0075,u);
 for(int i=0;i<27;i++){
  float f=float(i);
  float z=(f-13.)*gap;
  V uv=q;
  uv.y=(uv.y-z)/rx;
  uv=rot(uv,ry);
  float d=rndbox(uv,V(.612,.45),.048);
  if(d>.15)continue;
  C hue=mix(sky,mint,f/26.);
  float light=bell((f-.43-9.*a)*.31)+.17*bell((f+5.*a-31.)*.4);
  float line=bell(d*199.);
  float grid=ss(.18,.06,abs(fract(uv.y*20.)-.5))*ss(.51,.45,abs(uv.x))*ss(.38,.34,abs(uv.y));
  float code=step(.24,hash2(floor(uv*V(47.,20.))))*grid;
  float show=ss(.49,.12,uv.x);
  C mat=C(.002,.016,.018)+hue*(.04+light*.23+code*.32*show)+hue*bell((uv.x-.5*sin(t*2.8))*.6)*.066;
  c=mix(c,mat,ss(.003,-.002,d)*.78);
  c+=hue*(.32+.35*light)*line+snow*.23*bell((d+.016)*412.);
  c+=hue*.023*fade(d*31.);
  if(i==26){
   c+=mint*.19*bell((uv.y-.378)*90.)*ss(.53,.49,abs(uv.x));
   c+=mint*.12*bell((uv.y+.378)*90.)*ss(.53,.49,abs(uv.x));
  }
 }
 return c;}
C approval(V p,float t){
 float a=t-30.;float u=ss(1.75,2.,a);
 C col=dark;
 C hue=mix(gold,mint,u);
 float rad=length(p+V(0.,.083));
 float r=.81+.07*cos(a*3.);
 col+=hue*(.066*bell((rad-r)*5.)+.16*bell((rad-r)*377.));
 float ring=atan2(p.y+.083,p.x)*120./pi;
 float arc=ss(.37,.45,fract(ring+a*6.))*ss(.63,.55,fract(ring+a*6.));
 col+=hue*(.007+.18*arc)*ss(.043,.021,abs(rad-r-.056));
 col+=mint*.184*bell((rad-(a-1.74)*2.1)*90.);
 col+=.018*hue*bell(rad);
 return col;}

C scene(V p,float t,float px,texture2d<float> logo){
 if(t<2.)return silk(p,t,px,0)*(.007+.76*ss(-.82,.48,p.x-.1*p.y));
 if(t<4.|| (t>=32.7&&t<34.))return transit(p,t,px)*(.012+.73*ss(-.82,.48,p.x));
 if(t<8.||(t>=34.&&t<36.))return interrupt(p,t,px);
 if(t<12.||(t>=16.&&t<20.)||t>=44.)return glass(p,t,px,logo);
 if(t>=20.&&t<22.5)return lenses(p,t,px);
 if(t>=22.5&&t<26.)return tools(p,t,px);
 if(t>=26.&&t<30.)return sheets(p,t,px);
 if(t>=30.&&t<32.7)return approval(p,t);
 if(t>=36.&&t<40.)return silk(p,t,px,2)*(.00042+.79*ss(.29,.64,abs(p.y)+.08*sq(p.x)));
 return studio(p,t);}
C portraitStage(V p,float t,float px,texture2d<float> logo){
 if(t<2.)return silk(rot(p-V(0.,-.41),.52)*1.48,t,px*1.48,0)*(.001+.83*ss(.37,-.24,p.y));
 if(t<4.)return transit(p*1.35+V(.42,.69),t,px*1.35)*(.006+.85*ss(.35,-.18,p.y));
 if(t<8.)return interrupt(p*V(2.42,1.68),t,px*2.);
 if(t<12.)return glass(p*1.8+V(.84*out(.36,1.8,t-8.),.55),t,px*1.8,logo);
 if(t<20.)return glass(p*2.18+V(.73,.80),t,px*2.18,logo);
 if(t<40.)return silk(rot(p,.81)*1.24,t,px,2)*(.00024+.74*ss(.30,.58,abs(p.y-.01)));
 if(t<44.)return studio(p+.61,t);
 return glass(p-V(0.,-.003),t,px,logo);
}

C coreStage(V p,float t,float px,bool vertical,texture2d<float> logo){
 if(t<4.){
   V v=vertical?rot(p-V(0.,-.43),.6)*1.62:p;
   float mask=vertical?ss(.17,-.41,p.y):ss(-.29,1.02,p.x);
   return studio(p,t)*.35+silk(v,t*.68,px,0)*(.36*mask);
 }
 if(t<8.){
   V v=vertical?p*V(2.2,1.7):p;
   return interrupt(v,t,px)*(.23+.32*ss(0.,.78,abs(p.x)))*(.11+.89*ss(vertical?.34:.53,vertical?.54:.86,abs(p.x)));
 }
 if(t<12.)return vertical?portraitStage(p,t,px,logo):glass(p,t,px,logo);
 if(t<16.){
   float tt=t+4.;
   return vertical?portraitStage(p,tt,px,logo):glass(p,tt,px,logo);
 }
 if(t<22.){
   V v=vertical?p*1.6+V(-.22,.19):p;
   C base=studio(p,t)*.34;
   return base+silk(v,t*.31,px,0)*(.015+.13*(vertical?ss(.11,.71,abs(v.x)):ss(-.28,1.10,v.x)));
 }
 if(t<26.){
   V v=vertical?p*1.89+V(.754,1.08):p;
   return tools(v,t+.5,px)*(vertical?.21+.79*ss(.07,-.32,p.y):1.);
 }
 if(t<30.){
   V q=vertical?p+V(0.,.18):p-V(.76,-.04);
   C base=studio(p,t)*.41;
   float a=t-26.,r=length(q*V(.88,1.2));
   for(int i=0;i<5;i++){
     float fi=float(i);
     base+=mint*.09*bell((r-.21-.126*fi)*267.)*bell((r-.67*(a-.6)+fi*.03)*3.2);
   }
   V grid=fract(q*21.)-.5;
   base+=sky*.057*bell(length(grid)*11.)*fade(r*1.72);
   base+=mint*.10*fade(r*3.4);
   return base;
 }
 if(t<36.){
   float a=t-30.;
   V q=p*(vertical?1.4:1.)-V(vertical?0.:1.38,vertical?-.71:.19);
   float r=length(q);
   C tone=mix(mint,gold,ss(3.1,4.,a));
   float rPulse=fract(a*.72)*1.62;
   return dark+.028*tone*bell(r*1.6)+tone*.029*bell((r-rPulse)*125.)+
      tone*.015*bell((r-.86)*47.)+.03*sky*bell(p.x+.6);
 }
 if(t<44.){
   C base=mix(C(.61,.74,.72),C(.94,1.08,1.04),ss(.73,-.18,p.y));
   float depth=vertical?1.4:1.;
   V v=rot(p+V(-.13,.14),.28);
   V grid=fract(v*16.*depth)-.5;
   float shine=bell((v.y+.81-.29*cos(v.x*1.8+t*.37))*5.2);
   float shade=ss(.16,1.69,abs(p.x));
   return base-mint*.046*bell(length(grid)*11.)*shade+snow*.33*shine;
 }
 return glass(p,t,px,logo);
}

C productStage(V p,float t,float px,texture2d<float> logo){
 if(t<4.)return dark+silk(p,t*.66,px,0)*(.05+.72*ss(-.57,.61,p.x));
 if(t>=81.)return t<82.?glass(p,44.,px,logo)*ss(81.,82.,t):glass(p,t-38.,px,logo);
 C c=studio(p,t)*.33;
 if(t>=30.&&t<47.)c=c*.62+C(.021,.010,.049)*bell(length(p-V(.7,-.19)));
 if(t>=47.&&t<66.)c=c*.43+C(.096,.042,.031)*bell(length((p-V(1.04,-.19))*V(1.2,1.38)));
 if(t>=66.&&t<81.)c=c*.55+sky*.029*bell(length(p-V(.27,-.48)));
 V grid=fract(p*17.)-.5;
 c+=snow*.004*bell(length(grid)*13.);
 if(t>=23.&&t<30.)c+=.042*silk(p*1.15,t*.46,px,0);
 return c;
}
kernel void photograph(constant Params &P[[buffer(0)]],texture2d<half,access::write> dst[[texture(0)]],texture2d<float> logo[[texture(1)]],uint2 id[[thread_position_in_grid]]){
 float px=2./float(P.h);
 V uv=(V(id)+.5-.5*V(P.w,P.h))*V(px,-px);float t=P.time;
 C col=0.; int aa=int(P.aa);
 for(int i=0;i<aa;i++){
   V off=aa==1?V(0.):V(fract(float(i)*.75487766+.25)-.5,(float(i)+.5)/float(aa)-.5);
   float shutter=(t<4.|| (t>=36.&&t<40.))?.005:.010;
   float t2=t+shutter*off.y;
   t2=max(floor(t*2.)*.5,t2);
   if(t>=32.7)t2=max(32.7,t2);
   if(P.k[19]>1.5){
     col+=productStage(uv+off*px,max(floor(t),t2),px,logo);
   }else if(P.k[19]>.5){
     t2=max(floor(t)*1.,t2);
     col+=coreStage(uv+off*px,t2,px,P.h>P.w,logo);
   }else{
     col+=(P.h>P.w)?portraitStage(uv+off*px,t2,px,logo):scene(uv+off*px,t2,px,logo);
   }
 }
 col/=float(aa);
 dst.write(half4(half3(col),1.),id);}
kernel void shrink(constant Params &P[[buffer(0)]],texture2d<float> src[[texture(0)]],texture2d<half,access::write> dst[[texture(1)]],uint2 id[[thread_position_in_grid]]){
 V uv=(V(id)*4.+2.)/V(P.w,P.h);C col=0.;
 for(int i=-1;i<=1;i+=2)for(int j=-1;j<=1;j+=2)col+=src.sample(sm,uv+V(i,j)/V(P.w,P.h)).rgb;
 dst.write(half4(half3(max(0.,col*.25-.055)),1.),id);}
C filmcurve(C c){c=max(C(.0),c);return saturate((c*(2.51*c+.03))/(c*(2.43*c+.59)+.14));}
kernel void finish(constant Params &P[[buffer(0)]],texture2d<float> src[[texture(0)]],texture2d<float> title[[texture(1)]],texture2d<float> nearGlow[[texture(2)]],texture2d<float> farGlow[[texture(3)]],texture2d<half,access::write> dst[[texture(4)]],uint2 id[[thread_position_in_grid]]){
 V res=V(P.w,P.h);V uv=(V(id)+.5)/res;float t=P.time;
 V p=(uv-.5)*V(res.x/res.y,1.)*2.;
 float dist=length(p);
 float glitch=P.k[19]>1.5?0.:P.k[19]>.5?bell((t-4.)*10.):max(bell((t-4.)*10.),bell((t-34.)*10.));
 float line=hash(floor(uv.y*63.)+floor(t*60.));
 uv.x+=glitch*(line-.5)*.11*ss(.56,1.,hash(line*67.));
 float2 ab=p*.00019*(.26+dist)+V(.008*glitch,0.);
 C col=C(src.sample(sm,uv+ab).r,src.sample(sm,uv).g,src.sample(sm,uv-ab).b);
 col+=.135*nearGlow.sample(sm,uv).rgb+.155*farGlow.sample(sm,uv).rgb;
 col*=1.05-.14*dot(p,p);
 col=pow(filmcurve(col),C(.4545));
 col+=C(.009,.014,.017);
 float4 top=title.sample(sm,uv);
 col=col*(1.-top.a)+top.rgb;
 col+=.16*glitch*ss(.87,1.,line);
 float grain=hash2(V(id)+fract(t*.27)*400.);
 col+=(grain-.5)*.016;
 col*=P.k[19]>1.5?ss(88.,87.42,t):ss(48.,47.47,t);
 dst.write(half4(half3(col),1.),id);}
