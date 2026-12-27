#include <metal_stdlib>
using namespace metal;
struct Settings {int w,h;float time,bright;};
float hash(float2 p){float3 s=fract(p.xyx*float3(.1031,.1030,.0973));s+=dot(s,s.yzx+33.33);return fract((s.x+s.y)*s.z);}
float noise(float2 p){
 float2 a=floor(p),f=fract(p); f=f*f*(3.-2.*f);
 return mix(mix(hash(a),hash(a+float2(1,0)),f.x),mix(hash(a+float2(0,1)),hash(a+1.),f.x),f.y);
}
float octaves(float2 p){
 float v=0.,a=.5;
 for(int k=0;k<5;k++){v+=a*noise(p);p=float2(1.71*p.x+1.13*p.y,-1.13*p.x+1.71*p.y)+31.27;a*=.53;}
 return v;
}
float3 sky(float2 p,float t,float2 sun){
 float h=p.y;
 float3 c=mix(float3(.028,.073,.147),float3(.102,.244,.347),exp(-3.4*max(h,0.)));
 c=mix(c,float3(.86,.382,.275),exp(-9.8*max(h,0.))*.81);
 float dist=length(p-sun);
 float halo=exp(-2.8*dist);
 c+=float3(.68,.35,.08)*halo;
 float clouds=smoothstep(.35,.8,octaves(p*float2(2.4,14.)-float2(t*.025,.02*t)));
 c=mix(c,c*float3(.47,.57,.72)+.035,clouds*.6);
 c+=float3(1.,.823,.453)*smoothstep(.068,.066,dist);
 return c;
}
kernel void tide(constant Settings& v [[buffer(0)]], texture2d<float, access::read> front [[texture(0)]],texture2d<float,access::write> result [[texture(1)]],uint2 id [[thread_position_in_grid]]){
 if(id.x>=uint(v.w)||id.y>=uint(v.h))return;
 float2 uv=(float2(id)+.5)/float2(v.w,v.h);
 float4 top=front.read(id);
 float t=v.time;
 float3 c=top.rgb;
 if(top.a<.999){
  float2 p=float2((uv.x-.5)*1.77778,.65-uv.y);
  float2 sun=float2(.522+.055*sin(.12*t),.088+.013*cos(t*.256));
  float3 col;
  if(p.y>0){
   col=sky(p,t,sun);
   float star=hash(floor(p*90.));
   float sparkle=star>.987?smoothstep(.125,0.,length(fract(p*90.)-.5))*smoothstep(.09,.49,p.y):0.;
   col+=float3(1.,.92,.8)*sparkle*(.35+.3*sin(star*5000.+t));
   float coast=.012+.084*(octaves(float2(p.x*3,1.3))-.27)+.031*sin(p.x*5.-3);
   col=mix(col,float3(.044,.094,.153)+.13*exp(-4.*abs(p.x-sun.x)),smoothstep(coast+.001,coast-.001,p.y));
  }else{
   float d=max(.003,-p.y+.006);
   float2 q=float2(p.x/d*3.,1./d*8.);
   float w=octaves(q+float2(.37*t,.86*t))*.64+octaves(q*float2(.66,1.8)-float2(.22*t,.64*t))*.36;
   float x=p.x+(w-.5)*(.61+2.*d);
   float y=d*1.12+(w-.5)*.49;
   col=mix(float3(.033,.098,.146),float3(.09,.235,.294),w);
   col+=float3(.89,.39,.255)*exp(-9.*max(0.,y))*(.4+.5*w);
   col+=float3(1.,.58,.22)*exp(-10.*abs(x-sun.x))*(1.2-w)*.61;
   col+=float3(1.,.88,.59)*smoothstep(.091,.023,abs(x-sun.x))*smoothstep(.28,.11,abs(y-sun.y));
   col*=exp(-d*2.7);
  }
  float k=1.-.6*pow(length(uv-.5),1.6);
  float3 back=mix(float3(.019,.046,.078),col, (.16+.43*v.bright)*k);
  back+=float3(.008,.014,.017)*noise(uv*300.);
  back*=.55+.45*smoothstep(.98,.68,uv.y);
  back+=.024*(hash(float2(id)+fract(t*.77))-.5);
  c+=(1.-top.a)*back;
 }
 result.write(float4(c,1.),id);
}
