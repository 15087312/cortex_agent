#include "lens.h"
#include "facts.h"
constexpr int WARM=0xffb190;
void proofTag(S name,double y,double a,int col=MINT) {
  dot(150,y,5,col,a);txt(name,173,y,26,1,col,0,a,2.4);
}
void title(){
 if(T<2){
  const double p=U[0];
  tag("CORTEX   /   TOOLS.SPEC.JS",142,311,p);
  reveal("11 项测试",132,484,124,2,ICE,0,p,-2);
  reveal("全部通过。",132,651,136,2,ICE,0,out(.34,1.04)*ss(2.,1.76),-2);
 }else if(T<4){
  double p=env(2,4,.19),z=out(2,2.84),j=out(2.85,3.16);
  begin(0,(1-z)*82);
  proofTag("实测   /   修复前",262,p);
  txt(S(correctTime)+"  执行了 calc_expr",140,384,61,2,ICE,0,p,-1);
  double k=2.76+.09*(T-2);
  camera("original",141,478,1470,334,510,682,k,p,22);
  double x=876+(284.-510.)*k,y=645+(725-682)*k;
  box(x,y,208*j,3,ORANGE,p*j,.8);
  end();
 }else if(T<8){
  double p=env(4.03,5.93,.26);
  txt("工具名空了",960,540,88,2,ORANGE,.5,p,4+12*(1.-p));
  txt("时间也错了",960,672,42,1,0xffb093,.5,env(4.52,5.94,.22),5);
  begin(960,540,1.+.038*(T-6.));
  reveal("测试漏了什么？",26,0,119,2,ICE,.5,U[2],1.7);end();
 }else{
  double p=U[3];begin(141,521,1.+.01*(T-10.));
  tag("CODING   /   FIELD TEST",5,-158,p);
  reveal("Cortex Agent",0,0,137,3,ICE,0,p,-4.8);
  reveal("这次，修自己的代码。",5,159,53,1,0xc0dfdc,0,out(9.11,9.75)*ss(11.69,11.38),3);
  end();
 }
}
void brief(){
 double p=env(12,16,.27),slide=out(12,12.72),z=ss(12.08,13.36);
 begin(0,60*(1-slide)-ss(15.62,16.)*76);
 proofTag("真实会话   /   第二轮",183,p);
 reveal("说清症状，给出文件位置。",138,306,76,2,ICE,0,slide*ss(16.,15.7),.2);
 int n=min(40,max(0,int((T-12.17)*15.9)));
 // Key presses captured in the running Vue client, including the path and test command.
 S file=n==40?"two-input":"two-type"+to_string(n);
 double wid=1492+148*z;
 camera(file,960-wid*.5,432,wid,412,857,638,2.05+.187*z,p,31);
 end();
}
void diagnosis(){
 double p=env(16,20,.3),slide=out(16,16.73);
 begin(139,0);
 tag("TRACE   /   TOOLS.VUE",4,271,p);
 reveal("对照接口，",0,417,90,2,ICE,0,slide*ss(20.,19.7));
 reveal("找到盲点。",0,541,90,2,ICE,0,out(16.23,16.88)*ss(20.,19.7));
 end();
 double a=env(16.88,19.95,.24);
 double w=1628+38*ss(17,20);
 camera("two-s123",129,672+(1-out(16.87,17.47))*48,w,255,858,366,2.21+.051*ss(17,20),a,20);
}
void compareFields(){
 S field[]={"tool_name","tool","tool_name"};
 S where[]={"旧测试传入","接口返回","页面读取"};
 for(int i=0;i<3;i++){
  double p=out(20.06+.12*i,20.68+.12*i)*ss(22.46,22.17);
  double x=960+(i-1)*561.6;
  reveal(field[i],x,786,58,6,0x0b282f,.5,p,0);
  reveal(where[i],x,874,39,1,0x254850,.5,p,2);
 }
}
void change(){
 bool timing=T>=26;
 double base=timing?26:22.5, p=env(base,timing?30:26,.32),r=out(base+.05,base+.78)*p;
 double x=138;
 tag(timing?"02   /   FORMAT.JS":"01   /   TOOLS.VUE",144,257,p);
 reveal(timing?"把秒当成了毫秒。":"页面漏读了 tool。",x,387,timing?66:68,2,ICE,0,r);
 if(!timing){
  double q=out(23.55,24.43);
  txt("e.",x,581,106,5,DIM,0,p,-3);
  txt("tool",x+121,581,106,6,q>.4?MINT:ICE,0,p,-3);
  double off=x+366;
  txt("_name",off,570+66*q,106,5,0xffad89,0,(1.-q)*p,-3);
  line(off-4,570,off-4+305*ss(23.15,23.58),570,4,ORANGE,(1.-q)*p);
  reveal("补读 tool，保留旧字段。",x,760,41,1,0xc7dfdd,0,out(23.98,24.52)*p);
 }else{
  double n=round(1000.*clip(U[8]/91.13));
  txt("×",x-4,594,115,7,MINT,0,p);
  txt(format("%.0f",n),x+100,575,155,3,MINT,0,p,-3);
  reveal("先换算，再显示时间。",x,757,42,1,0xc7dfdd,0,out(27.28,27.98)*p);
 }
}
void approval(){
 double p=U[9]*ss(32.68,32.45),click=U[10],d=ss(31.82,31.99);
 begin(960,540,.89+.11*p);
 txt("人工审批",0,-237,30,1,0xffcc88,.5,p,6);
 reveal("运行回归测试？",30,-94,75,2,ICE,.5,p);
 txt("npm test -- src/pages/Tools.spec.js",0,15,28,5,0xc6d8d6,.5,p,-.2);
 begin(0,139,1.-U[11]*.055);
 camera("two-review13",-408,-39,816,78,646,606,3.12,p*(1-d),16);
 txt("已允许本次执行",0,0,41,2,MINT,.5,d*p,1.);
 end();
 pointer(370.-451*click,294.-151*click,1.08-U[11]*.12,click*ss(32.04,31.86));
 end();
}
void tests(){
 if(T<34){
  double p=out(32.7,33.12)*ss(34.,33.84);
  tag("TOOLS.SPEC.JS",143,323,p);
  txt("13 / 13",132,516,156,3,MINT,0,p,-3);
  reveal("工具页测试通过",142,694,55,2,ICE,0,p,3);
 }else if(T<36){
  double p=env(34.03,35.68,.23);
  txt("CORTEX AGENT",960,421,34,1,0xffb190,.5,p,6);
  txt("撤回修复？",980,540,88,2,ORANGE,.5,p,4+12*(1-p));
  txt("它逐项撤回改动，再跑一次。",960,668,33,1,0xffbeaa,.5,p,1.5);
 }else{
  double p=U[12];
  begin(960,540,1.+.018*(T-38.));
  txt("回归测试   /   逐项验证",0,-168,34,1,MINT,.5,p,3);
  reveal("这次，抓住了两个错误。",38,-14,87,2,ICE,.5,p,1.);
  for(int i=0;i<2;i++){
    double x=(i-.5)*482,v=ss(36.37+.42*i,36.67+.42*i);
    dot(x-173,129,6,0xffa781,v*p);
    txt(i?"撤回时间换算":"撤回工具名修复",x-144,129,32,1,ICE,0,p*v);
    txt("FAIL",x+171,130,31,6,WARM,1,p*v);
  }
  begin();CGContextSetShadowWithColor(C,CGSizeMake(0,-2),10*scale,[NSColor colorWithWhite:0 alpha:1].CGColor);
  txt("恢复后，13 项全过。",16,235,42,2,MINT,.5,p*ss(37.47,37.93),1.);end();
  end();
 }
}
void proof(){
 double p=env(40,44,.26),e=ss(40.76,41.28),q=out(40,40.67);
 begin(0,75*(1-q));
 proofTag("同一次调用   /   "+S(correctTime)+"   /   calc_expr",178,p);
 reveal("回到刚才那一行。",137,310,80,2,ICE,0,q*ss(44.,43.75),.2);
 double y=602;
 double zoom=2.44+.064*(T-40);
 double center=575;
 double left=960-(center-284)*zoom;
 camera("original",141,y-174,1638,348,center,686,zoom,p*(1-e),25);
 camera("fixed",141,y-174,1638,348,center,686,zoom,p*e,25);
 double k=out(41.32,41.96)*p;
 box(left,y+(725-686)*zoom,192*k,3,MINT,k,1);
 box(960+(timeX-center)*zoom,y+(725-686)*zoom,142*k,3,MINT,k,1);
 txt("前端全量测试",146,890,37,1,DIM,0,p*ss(41.41,41.75),2.);
 txt("801 / 801",448,890,42,6,MINT,0,p*ss(41.54,41.94));
 end();
}
void typography(){
 if(T<12)title();
 else if(T<16)brief();
 else if(T<20)diagnosis();
 else if(T<22.5)compareFields();
 else if(T<30)change();
 else if(T<32.7)approval();
 else if(T<40)tests();
 else if(T<44)proof();
 else{
  double p=U[14];reveal("Cortex Agent",960,568,128,3,ICE,.5,p,-4.4);
  reveal("修好它，再证明它修好了。",986,715,48,1,0xb6dbd5,.5,out(44.36,45.2),4.);
  txt("github.com/15087312/cortex_agent",960,924,32,5,MINT,.5,ss(44.82,45.43),.7);
 }
}
void cover(){
 tag("CORTEX AGENT    /    CODING",140,276,1);
 txt("漏掉的",124,472,163,2,ICE,0,1,-4);
 txt("那一行",124,672,171,2,ICE,0,1,-5);
 dot(686,726,16,MINT,1);
 txt("11 项测试全过，为什么还会出错？",139,873,43,1,0xc4e0de,0,1,1);
}
