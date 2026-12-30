// Iris / 一句话之后. Layout coordinates are 1920x1080. All UI is sampled from native captures.
#include <sstream>
constexpr int GOLD=0xffc078, LILAC=0xbbb6ff, LIGHTBLUE=0x89caff;
const S real="final/edit/",cap="recall/frames/",here="iris/";
vector<double> clockPet;
double loc[390][6], envVoice[2820];
void prepare(){
 ifstream f("work/iris/actor.log"); S s;
 while(getline(f,s)){istringstream l(s); int id;double time;if(l>>id>>time && id==clockPet.size())clockPet.push_back(time);}
 ifstream track("work/iris/points.txt");for(auto& row:loc)for(double &v:row)track>>v;
 ifstream audio("work/iris/volume.txt");for(double &v:envVoice)audio>>v;
}
void ring(double x,double y,double r,double w,int c,double a){
 begin();CGContextSetLineWidth(C,w);CGContextSetRGBStrokeColor(C,(c>>16)/255.,((c>>8)&255)/255.,(c&255)/255.,clip(a));
 CGContextStrokeEllipseInRect(C,CGRectMake(x-r,y-r,2*r,2*r));end();
}
void castShadow(double blur=55,double opacity=.49){
 auto color=CGColorCreateGenericRGB(0.,.005,.011,opacity);
 CGContextSetShadowWithColor(C,CGSizeMake(0,-13*scale),blur*scale,color);CGColorRelease(color);
}
void crop(S name,double sx,double sy,double sw,double sh,double x,double y,double w,double a=1,double r=0,double reference=0,bool framed=true){
 if(a<.0002)return;
 auto img=load(name);double orig=CGImageGetWidth(img),f=reference>0?orig/reference:1,sc=w/sw,h=sh*sc;
 if(framed){
  begin();castShadow();box(x-1,y-1,w+2,h+2,ICE,a*.29,r+1);end();
 }
 begin();cliprect(x,y,w,h,r);
 paint(img,x-sx*sc,y-sy*sc,orig*sc/f,CGImageGetHeight(img)*sc/f,a);end();
}
void rise(S s,double x,double y,double size,double t,int color=ICE,int face=2,double center=0,double sp=-2,double dur=.61){
 double u=out(t,t+dur);
 if(u<=0)return;
 begin();cliprect(-2900,y-size*.77,5800,size*1.54);txt(s,x,y+1.28*size*(1-u),size,face,color,center,ss(t,t+.21),sp);end();
}
void tag(S lab,double x,double y,double t,int c=MINT){
 double a=out(t,t+.46);
 box(x,y-12,38*a,4,c,a);box(x,y,19*a,4,c,a);box(x,y+12,10*a,4,c,a);
 txt(lab,x+18+38*a,y,29,6,c,0,a,1.55);
}
void spot(double x,double y,double w,double h,double t,int color=MINT){
 double p=out(t,t+.8);
 box(x,y,w*p,h,color,.141,6);double u=min(2.8,h*.102);box(x,y+h-u,w*p,u,color,.85);
}
void splitText(S a,S b,double x,double y,double size,double start,int c=MINT){
 rise(a,x,y,size,start);rise(b,x,y+size*1.2,size,start+.16,c);
}
void openFilm(){
 if(T<2.6){
  double z=1+.048*T;begin(143,557,z);
  tag("DSH    /    write()",0,-225,.04);
  rise("有了结果",0,-27,145,.13);
  rise("tool/result",6,127,48,.54,MINT,5,0,-1);
  end();
 }else if(T<5.75){
  double u=ss(5.31,5.82);
  begin(137-120*u,552,1+.033*(T-2.6)+u*.18);
  tag("DSH    /    write()",0,-216,2.59,GOLD);
  rise("就算",0,-67,112,2.59);
  rise("完成了？",0,104,166,2.75,GOLD);
  end();
 }else{
  begin(144-80*ss(9.32,9.67),510+16*sin(T),.96+.02*(T-5.75));
  rise("Cortex",0,-27,225,6.03,ICE,4,0,-11,.95);
  rise("一次许愿，让 AI 管理 AI。",12,155,65,6.53,MINT,2,0,-2,.82);
  end();
 }
}
void wish(){
 if(T<12.9){
  double pan=ss(12.39,12.86),a=out(9.6,10.42);
  tag("AGENT    /    一次许愿",154,238,9.62);
  rise("你只说一句。",148,379,99,9.71);
  int i=int(clip((T-9.85)/1.82)*24+.64);
  double zoom=2.39+.052*(T-9.6);
  begin(150+(1-a)*950-zoom*(239+pan*777),537,zoom);
  crop(cap+"type"+to_string(i),0,0,1664,141,0,0,1664,1,0,0,false);
  double v=ss(12.71,12.91);
  ring(1588,80,36+49*v,2,MINT,(1-v)*ss(12.69,12.75));
  end();
 }else if(T<17.6){
  double a=out(12.9,13.69),focus=ss(14.14,15.52),v=ss(17.23,17.74);
  tag("AGENT    /    总指挥分派任务",147,143,12.92);
  rise("这段提示词，",137,270,91,12.93);
  rise("Cortex 来写。",667,270,91,13.14,MINT);
  double z=1.092+.10*focus+.045*v;
  begin(96-61*focus,413+480*(1-a)+19*focus-140*v,z,-.05*(1-a));
  double y=focus*163;
  crop(real+"delegate",28,y,1510,420-234*focus,0,0,1510,1,22);
  begin(-28,-y);
  spot(76,211,1360,38,14.43);spot(74,251,1426,39,14.82);spot(75,294,509,40,15.24);end();
  end();
  rise("目标、范围、验收条件，一起交代清楚。",960,875,47,15.28,ICE,1,.5,-.7);
 }else if(T<20.9){
  tag("AGENT    /    DSH 交接插件",156,183,17.6);
  double e=out(17.78,20.44);line(176,356,176,356+404*e,2,MINT,.48);
  S jobs[]={"总指挥","代码主管","实现专家"},acts[]={"定目标","拆任务","查接口"};
  for(int j=0;j<3;j++){
   double t=17.72+j*.68,y=355+j*202,k=out(t,t+.65);
   dot(176,y,24*k,MINT,.11);dot(176,y,9*k,MINT);ring(176,y,17+44*k,1.6,MINT,k*(1-k));
   rise(jobs[j],237,y,70,t,ICE);rise(acts[j],640,y,65,t+.16,MINT,1);
  }
 }else{
  begin(960,540,1+.025*(T-21.5));
  begin(-484,-255);tag("DSH    /    交接单初稿",0,0,20.91);end();
  rise("中断后，哪些事做完了？",0,-115,86,20.94,ICE,2,.5);
  line(-490,2,-490+980*out(21.29,22.1),2,2,ICE,.28);
  rise("有返回结果", -494,143,80,21.47,ICE,1);
  rise("→",0,142,79,21.75,DIM,3,.5);rise("已完成",147,138,113,22.03,MINT);
  end();
 }
}
void risk(){
 if(T<26.6){
  box(0,0,1920,1080,BG,.26);
  begin(960,503,1.04-.06*out(24.,25.4)+.12*ss(26.25,26.7));
  rise("Risk",0,-223,97,24.,GOLD,4,.5,-5);
  rise("照这个方案做，",0,-44,92,24.1,ICE,1,.5);
  rise("最可能在哪里翻车？",14,161,144,24.28,ICE,2,.5,-5);
  end();
 }else if(T<30.6){
  double p=out(26.6,27.44),q=out(27.44,28.42);
  tag("RISK    /    跨模型协作",126,135,26.61,GOLD);
  rise("公开质疑。",115,264,96,26.64);
  rise("私下求证。",853,264,96,27.34,GOLD);
  begin(114-650*(1-p),464+10*sin(T),1.31-.035*q,-.044*(1-p));
  txt("公共黑板",0,-51,32,2,ICE,0,p);
  crop(real+"report",0,0,670,348,0,0,670,1,15,650);
  spot(101,161,249,33,27.3,GOLD);
  end();
  begin(1032+870*(1-q),439-12*sin(T),1.128+.019*(T-28.),.055*(1-q));
  crop(real+"private",0,0,650,498,0,0,650,1,20,650);
  spot(37,402,269,30,28.75,GOLD);end();
 }else if(T<34.6){
  double p=out(30.6,31.39),q=ss(31.47,32.7);
  tag("RISK    /    查询主管复核  recovered.json",145,116,30.61,GOLD);
  rise("崩溃恢复时，系统会补一条",135,246,78,30.65);
  rise("「结果未知」。",1004,246,78,30.91,GOLD);
  begin(220-135*q,347+600*(1-p)+66*q,2.155+.46*q);
  double y=221*q;
  crop(cap+"board-2",0,y,670,285-59*q,0,0,670,1,12);
  begin(0,-y);spot(52,382,366,32,32.12,GOLD);spot(105,419,99,31,32.64,GOLD);end();end();
 }else if(T<37.4){
  double a=ss(34.89,36.42);
  tag("RISK    /    classify.mjs",140,157,34.6,GOLD);
  rise("写入是否成功，还得再查。",135,283,87,34.62);
  begin(131-49*a,449+230*(1-out(34.61,35.29))-78*a,1.53+1.26*a);
  crop(cap+"func",0,0,1086,266,0,0,1086,1,15);
  spot(46,96,498,36,35.05,GOLD);
  end();
 }else{
  box(0,0,1920,1080,BG,.28);
  double a=out(37.48,38.06),v=out(37.89,38.56);
  begin(960,540,.98+.024*(T-37.4));
  txt("write    /    TOOL_OUTCOME_UNKNOWN",0,-221,41,5,GOLD,.5,1,.4);
  txt("已完成",-347,0,131,2,ICE,.5,1-.53*v,-5);
  line(-593,5,-593+492*a,5,11,ORANGE,a);
  rise("→",0,-3,87,37.66,ICE,3,.5);
  rise("待核实",351,-6,159,37.83,GOLD,2,.5,-6);
  rise("4 项测试通过，含 DSH 崩溃恢复样本",0,222,46,38.23,ICE,1,.5,0);
  end();
 }
}
void roles(){
 tag("CORTEX    /    人物提示词编排",136,121,40.,LILAC);
 rise("一个动手。",128,254,100,40.04);
 rise("一个求证。",623,254,100,40.45,LILAC);
 double m=ss(41.,42.35),n=ss(42.43,43.5),b=ss(44.86,45.98);
 for(int i=0;i<2;i++){
  double a=out(40.16+.94*i,41.09+.94*i);
  begin(132+(i?1:-1)*(1-a)*1310,390+312*i+12*sin(T*.9+i),1,0.037*(1-a));
  double w=1656,z=.814+.505*(m*(1-i)*(1.-n)+n*i)+.044*b;
  double sh=225./z;
  crop(real+(i?"role-query":"role-code"),0,0,w/z,sh,0,0,w,1,23);
  begin(0,0,z);spot(195,105,i?804:287,39,i?42.79:40.91,LILAC);end();
  end();
 }
 rise("把做事方式写进每个角色的提示词。",960,980,44,43.,ICE,1,.5,0);
}
void memory(){
 if(T<47.96){
  tag("长期记忆    /    会话 4a8366ae",133,217,46.,LILAC);
  rise("记住这条规则。",122,358,96,46.04);
  double s=out(46.,46.75);
  begin(117+(1-s)*1100,502,4.22+.12*(T-46.));
  crop(cap+"remember-end",243,192,380,47,0,0,380,1,8,650);
  spot(137,12,30,9,46.57,LILAC);spot(270,12,29,9,46.9,LILAC);
  end();
 }else if(T<50.42){
  tag("长期记忆    /    自动提取",135,123,47.95,LILAC);
  rise("存进长期记忆。",126,244,87,47.97);
  double u=out(47.95,48.8),v=ss(48.77,50.51);
  begin(206-106*v,355+420*(1-u),1.33+.198*v);
  crop(cap+"detail",744,479,1198,482-57*v,0,0,1198,1,25);
  begin(50,120);
  spot(721,109,161,41,48.49,LILAC);spot(284,158,112,41,48.81,LILAC);end();end();
 }else if(T<52.28){
  begin(960,540,1+.072*(T-50.42)+.48*ss(52.,52.4));
  rise("重启后，",0,-85,90,50.42,ICE,1,.5);
  rise("另开新会话。",0,87,132,50.69,LILAC,2,.5);
  end();
 }else if(T<54.7){
  tag("长期记忆    /    新会话 ebde399e",156,230,52.28,LILAC);
  rise("不重复刚才的规则。",146,371,84,52.33);
  double k=out(52.28,52.99);
  begin(128+900*(1-k),485,8.04+.13*(T-52.28));
  crop(cap+"fresh-end",440,107,202,43,0,0,202,1,4,650);end();
 }else{
  double a=out(54.7,55.43),v=ss(55.05,58.83);
  tag("长期记忆    /    新会话 ebde399e",126,138,54.7,LILAC);
  rise("名字和规则，都记得。",117,257,87,54.75);
  begin(217-68*v,376+570*(1-a),6.92+.62*v);
  crop(cap+"fresh-end",265,250,218,74,0,0,218,1,4,650);
  spot(60,10,34,8,55.18,LILAC);spot(18,34,80,9,55.96,MINT);
  spot(18,44,116,9,56.67,GOLD);end();
 }
}
S seq(S prefix,int i){char tmp[12];sprintf(tmp,"%04d",i);return prefix+S(tmp);}
void pet(){
 double k=out(58.56,59.57),push=ss(59.1,63.81)*ss(65.8,64.1)+ss(68.84,70.15)*ss(72.4,71.3);
 double x=1432+10*sin(T*.6);
 auto wall=load(here+"wall");
 paint(wall,-50,-228,2020,2020);
 box(0,0,1920,1080,BG,.135);
 begin(-485-572*(1-k)-96*push,121-31*push,1.03+.048*push);
 crop(here+"findertest",439,0,1661,1284,0,0,1510,1,21);
 box(0,0,1510,1170,BG,.21,21);
 end();
 begin(0,0,1);
 begin();castShadow(22,.65);
 tag("LIVE2D    /    桌宠互动演示",146,348,58.86);
 if(T<64.14){
  rise("这次，",130,513,92,58.88);
  rise("它先开了口。",125,640,114,59.11);
 }else if(T<69.17){
  rise("嗯，打开文件夹。",132,494,78,64.18);
  rise("帮我把那份交接单",132,603,78,66.);
  rise("找出来。",132,713,78,67.52,MINT);
 }else{
  rise("用声音，",132,508,88,69.17);
  rise("接着聊。",130,642,121,69.32,MINT);
 }
 end();end();
 int current=int(T*30);
 for(int j=-26;j<=26;j++){
  double r=envVoice[current+j],v=5+46*r;
  box(413+10*j,868-v*.5,5.5,v,T>64.14&&T<69.14?ICE:MINT,.63+.37*r,2.75);
 }
 int i=std::clamp(int(lower_bound(clockPet.begin(),clockPet.end(),T-58.6)-clockPet.begin()),0,int(clockPet.size())-1);
 auto actor=load(seq(here+"actor/",i));
 double height=885+94*push, wid=height*CGImageGetWidth(actor)/CGImageGetHeight(actor);
 begin(x,1084+168*(1-k),1);
 paint(actor,-wid*.5,-height,wid,height);
 end();
 bool yes=T>67.;
 double alpha=yes?env(69.,72.29,.18):env(59.58,64.24,.21);
 if(alpha>.001){
  auto bubble=load(here+(yes?"actor/ok":"actor/ask"));double bw=(yes?432:1015)*(.951+.049*alpha);
  double h=bw*CGImageGetHeight(bubble)/CGImageGetWidth(bubble);
  paint(bubble,yes?x-bw*.5:1882-bw,86-30*push+26*(1-alpha),bw,h,alpha);
 }
}
void driver(){
 double t=T-72.35;int n=clamp(int(t*30+.01),0,389);
 double u=ss(.99,2.52,t),a=ss(2.99,3.77,t),b=ss(3.91,5.29,t),q=ss(5.72,6.99,t),close=ss(10.,10.96,t);
 double sw=808-352*u+215*a-251*b;
 sw=lerp(sw,651,q);sw=lerp(sw,547,close);
 double sx=lerp(202.,316.,q);sx=lerp(sx,201.,close);
 double sy=lerp(24.+1*u,0.,q)+24*close;
 double z=1920/sw;
 crop(seq(here+"frames/d",n+1),sx,sy,sw,sw*9/16,0,0,1920,1,0,1294,false);
 double x=(loc[n][0]-sx)*z,y=(loc[n][1]-sy)*z;
 double vis=ss(6.37,6.03,t)*ss(.0,.32,t);
 ring(x,y,32,2.6,MINT,.95*vis);ring(x,y,36,1,MINT,.46*vis);
 for(auto hit:{2.09,2.23,4.79}){
  double a=out(hit,hit+.72,t);
  dot(x,y,75*a,MINT,.15*(1-a));ring(x,y,36+72*a,3,MINT,4*a*(1-a));
 }
 if(t<6.3){
  double f=ss(6.26,5.79,t);begin(107,831+300*(1-f),.92);
  box(-15,-75,1310,209,0x070d12,.856,28);
  tag("SKYDIVE    /    macOS 桌面实录",29,-19,72.34);
  rise("打开文件夹，把那份交接单找出来。",24,63,58,72.46);end();
 }
 if(t>10.2){
  double g=out(10.25,10.84,t),p=env(82.56,82.98,.14);
  begin(140,703+345*(1-g),1);
  box(0,0,227,135,0x060910,.75,25);
  box(0,12*p,227,119,0xe3e9eb,1,25);
  txt("esc",107,61+12*p,54,6,BG,.5);
  rise("暂停，交还控制权。",274,62,72,82.77,ICE,2);
  rise("后续鼠标移动已取消",282,171,39,83.08,MINT,1,0,0);
  end();
 }
}
void closeFilm(){
 if(T<88.5){
  tag("白鹿清单    /    01  待核实",151,294,85.35,GOLD);
  splitText("这一次，","先不打勾。",134,465,139,85.5,GOLD);
  double a=out(85.87,86.6);
  line(1046,766,1046+743*a,302,9,GOLD,a);
 }else{
  rise("Cortex",960,608,148,88.94,ICE,4,.5,-7,.89);
  rise("一次许愿，让 AI 管理 AI。",972,779,61,89.41,MINT,2,.5,-1,.79);
  rise("github.com/15087312/cortex_agent",960,966,29,89.96,DIM,5,.5,1);
 }
}
void compose(){
 if(T<9.6)openFilm();else if(T<24)wish();else if(T<40)risk();else if(T<46)roles();
 else if(T<58.6)memory();else if(T<72.35)pet();else if(T<85.35)driver();else closeFilm();
 for(double t:{5.75,9.6,12.9,17.6,24.,26.6,30.6,37.4,40.,46.,50.42,52.28,58.6,72.35,85.35,88.5}){
  double u=(T-t+.18)/.42; if(u<=0||u>=1)continue;
  double x=lerp(-890,2520,ss(0.,1.,u));
  begin(x,-270,1,.26);
  int c=t>=24&&t<=37.4?GOLD:(t>39&&t<58?LILAC:MINT);
  box(-170,0,462,1920,c,.047);box(-63,0,154,1920,c,.07);box(0,0,4,1920,c,.37);end();
 }
}
