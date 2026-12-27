S format(const char *fmt,double x){char b[128];snprintf(b,128,fmt,x);return b;}
void tag(S label,double x,double y,double a,int col=MINT){
 box(x,y-2,45,3,col,a);
 txt(label,x+64,y,24,5,col,0,a,2.1);
}
void reveal(S words,double x,double y,double z,int f,int c,double align,double p,double track=0){
 if(p<=0)return;begin();cliprect(x-1700,y-.74*z,3400,z*1.52);
 txt(words,x,y+(1.-p)*z*1.04,z,f,c,align,ss(0.,.75,p),track);end();}
void pointer(double x,double y,double s,double a,int col=ICE){
 if(a<=0)return;
 begin(x,y,s,-.18);CGContextSetShadowWithColor(C,CGSizeMake(0,-2),5,[NSColor colorWithWhite:0 alpha:.6].CGColor);
 double points[7][2]={{0,0},{1,45},{12,33},{21,53},{29,49},{20,30},{36,30}};
 CGContextMoveToPoint(C,0,0);for(int i=1;i<7;i++)CGContextAddLineToPoint(C,points[i][0],points[i][1]);
 CGContextClosePath(C);CGContextSetRGBStrokeColor(C,0,0,0,a);CGContextSetLineWidth(C,2);rgb(col,a);CGContextDrawPath(C,kCGPathFillStroke);end();}
void taskTag(double a, bool dark=false){
 int col=dark?0x15353a:DIM;
 dot(148,95,5.5,dark?0x15353a:MINT,a);
 txt("任务演示",170,95,26,1,col,0,a,2.);
}
void stream(bool second){
 double p=out(second?32.7:2.,second?33.18:2.55);
 double n=second?round(lerp(75.,87.,ss(32.7,33.71))):round(lerp(42.,87.,U[1]/87.));
 tag("SSE   /   EVENT ID",145,340,p);
 begin(144,540,.95+.05*p);
 txt(format("%03.0f",n),-6,0,260,3,ICE,0,p,-1.0);end();
 for(int i=0;i<36;i++){
  double h=8+18*(i%5==0);
  box(149+i*13,713,2,h,i<36*n/87?MINT:DIM,(i<36*n/87?.88:.2)*p);}
 reveal("正在运行回归测试",145,811,47,1,ICE,0,p,2.);
}
void lost(bool last){
 double a=last?T-34.:T-4.;
 double p=out(.035,.38,a)*ss(last?1.4:1.98,last?1.15:1.67,a);
 txt("连接中断",960,540,95,2,ORANGE,.5,p,6+22*(1.-p));
 txt(last?"Last-Event-ID: 87":"EVENT  087",960,657,26,5,0xffa688,.5,p,2.2);
 if(!last){begin(960,540,1.+.045*(T-6.));
 reveal("又要从头来？",26,0,128,2,ICE,.5,U[2],4);end();}
 else txt("正在重新连接",960,431,34,1,MINT,.5,ss(34.56,34.96)*ss(35.48,35.22),6);
}
void brand(bool last){
 if(!last){
 double p=U[3];begin(141,523,1.+.01*(T-10.));
 tag("MULTI-AGENT RUNTIME",5,-158,p);
 reveal("Cortex Agent",0,0,137,3,ICE,0,p,-4.8);
 reveal("多智能体运行时",5,160,52,1,0xc0dfdc,0,out(9.12,9.78)*ss(11.69,11.38),6);
 end();
 }else{
 double p=U[14];reveal("Cortex Agent",960,568,128,3,ICE,.5,p,-4.4);
 reveal("让复杂任务，有始有终。",986,715,48,1,0xb6dbd5,.5,out(44.36,45.2),4.);
 double a=ss(44.82,45.43);
 txt("github.com/15087312/cortex_agent",960,924,32,5,MINT,.5,a,.7);
 }
}
void task(bool done){
 double v=done?U[13]:U[4],u=clip(v-1.),a=clip(v),e=clip(v-2.);
 double w=lerp(1435.,done?3140.:3160.,u)*(1.+e*.24);
 double cx=lerp(500.,done?716.:708.,u);
 double cy=lerp(310.45,done?362.:530.,u);
 double z=w/1000.;
 double ty=lerp(574.,done?518.:606.,u)+150.*(1.-a);
 begin(960.,ty,z*(.88+.12*a),lerp(done?.043:-.04,0.,a));
 CGContextTranslateCTM(C,-cx,-cy);
 double h=1000.*CGImageGetHeight(pic[1])/CGImageGetWidth(pic[1]);
 CGContextSetShadowWithColor(C,CGSizeMake(0,-26),95,[NSColor colorWithRed:0. green:.6 blue:.48 alpha:.29].CGColor);
 box(-2.,-2.,1004.,h+4.,0x86bcb9,.42,16);
 CGContextSetShadowWithColor(C,CGSizeZero,0,NULL);
 cliprect(0,0,1000,h,15);
 int n=int(round(clip((T-13.53)/1.62)*18.));
 drawImage(done?2:(n<18?3+n:1),0,0,1000.);
 if(!done){
  double click=ss(15.,15.49);
  if(click>0)pointer(1000.-45.*click,585.-54.*click,.43-.076*ss(15.43,15.52),click);
 }
 end();
 box(0,0,1920,1080,0x030a0c,(1.-a)*.79+e*.29);
 if(!done){
  double m=ss(.53,.95,u);
  box(0,0,1920,471,0x0c1213,1.*m);
  for(int j=0;j<68;j++)box(0,471+j,1920,1,0x0c1213,1.*m*ss(68,0,j));
 }
 taskTag(.95);
 if(!done){
  double p=out(13.52,14.07)*ss(15.78,15.47);
  reveal("用一句话，交代任务。",994,374,71,2,ICE,.5,p,1);
 }
 if(done){
  double p=out(42.,42.6)*ss(43.97,43.72);
  begin(960,894);
  box(-418,-53,836,106,0x0d2923,p,56);
  line(-319,0,-303,14,5,MINT,p);line(-303,14,-276,-17,5,MINT,p);
  txt("修复完成，12 项测试通过",46,0,46,2,MINT,.5,p,2);end();
 }
}
void team(){
 double p=U[5];tag("ORCHESTRATION",139,257,p);
 reveal("三层协作",130,381,110,2,ICE,0,p,-1.7);
 S name[]={"总指挥","代码主管","专家"};S action[]={"明确目标","拆解任务","分工执行"};
 for(int i=0;i<3;i++){
  double u=out(16.71+i*.31,17.34+i*.31)*ss(19.99,19.65+i*.04);
  double y=554+i*103;
  double x=143-52*(1.-u);txt(S("0")+to_string(i+1),x,y,25,5,MINT,0,u,1);
  txt(name[i],x+79,y,48,2,ICE,0,u,1);
  line(x+314,y,x+355,y,1.7,DIM,u*.76);
  txt(action[i],x+400,y,43,0,0xc0dbda,0,u,1);
 }
}
void experts(){
 S name[]={"实现专家","审查专家","测试专家"};
 S verb[]={"修复超时逻辑","检查代码变更","补上边界测试"};
 for(int i=0;i<3;i++){
  double u=out(20.13+.14*i,20.72+.14*i)*ss(22.46,22.17);
  double x=960+(i-1)*561.6;
  reveal(name[i],x,788,56,2,0x0b282f,.5,u,2);
  reveal(verb[i],x,872,35,1,0x254850,.5,u,2);
 }
}
void dataScene(bool logs){
 double start=logs?26.12:22.7;
 double p=out(start,start+.52)*ss(logs?29.90:25.88,logs?29.62:25.61);
 
 double x=138;
 tag(logs?"OBSERVATION MASKING":"TOOL DISCOVERY",x,235,p);
 reveal(logs?"长日志，先存档。":"工具，按需加载。",x-3,366,75,2,ICE,0,p,-1.);
 if(!logs){
   begin(x,562,.88+clip(U[7])*.12);
   double w=txt("145",0,0,148,3,ICE,0,p*.98,-1.7);
   double k=out(23.84,24.49);
   line(w+46,3,w+46+100*k,3,6,MINT,k*p);line(w+113,-28,w+146,4,6,MINT,k*p);line(w+113,34,w+146,2,6,MINT,k*p);
   txt("22",w+189,0,150,3,MINT,0,k*p,-5);
   end();
   reveal("默认加载 22 个核心工具",x,737,43,1,0xd2e7e4,0,out(23.95,24.49)*p);
 } else{
   S number="−"+format("%.2f",U[8]);
   double w=txt(number,x-6,563,151,3,MINT,0,p,-1.0);
   txt("%",x+w+5,585,97,3,MINT,0,p,-2);
   reveal("工具输出的上下文占用量",x,733,42,1,0xd2e7e4,0,p);
 }
 txt(logs?"离线评测 v2   /   82,013 → 7,274 字符":"离线评测 v2   /   共 145 个工具",x,926,27,0,DIM,0,p,1);
}
void approve(){
 double a=U[9]*ss(32.68,32.45),d=ss(31.8,31.98),click=U[10];
 int col=T<31.87?0xffcc88:MINT;
 begin(960,585,.86+.14*a);
 txt("人工审批",0,-244,29,1,col,.5,a,6);
 reveal(d>.6?"已批准执行":"运行回归测试？",d>.6?0:38,-94,77,2,ICE,.5,a);
 txt("pytest tests/login",0,23,39,5,0xc6d8d6,.5,a,.4);
 begin(0,184,1.-U[11]*.1);
 box(-156,-47,312,94,col,a,52);
 txt(d>.6?"已允许":"允许一次",0,0,37,2,0x071010,.5,a,1.3);end();
 pointer(495.-443*click,350.-158*click+.3*sin(11.*T),1.2-U[11]*.12,click*ss(32.29,31.88));
 end();}
void replay(){
 double a=U[12];
 double x=960;
 begin(x,540.,1.+.018*(T-38.));
 txt("SSE   /   已重连",0,-162,31,1,MINT,.5,a,3.);
 reveal("从断点补回遗漏的事件。",51,-8,95,2,ICE,.5,a,1.);
 for(int i=0;i<5;i++){
  double x1=(i-2)*183;
  double v=ss(36.49+.35*i,36.86+.35*i);
  if(i<4)line(x1+54,152,x1+129,152,1.5,MINT,a*v*.65);
  txt(format("%03.0f",87.+i),x1,152,34,5,i==0?0xffb18a:MINT,.5,a*(.18+.82*v),1.5);
 }
 end();}
void typography(){
 if(T<2.){
 double p=U[0];tag("CORTEX AGENT",143,318,p);
 reveal("只差",134,497,118,2,ICE,0,p,-2);
 reveal("最后一步。",132,665,132,2,ICE,0,out(.35,1.02)*ss(2.,1.76),-2);
 } else if(T<4.)stream(false);
 else if(T<8.)lost(false);
 else if(T<12.)brand(false);
 else if(T<16.)task(false);
 else if(T<20.)team();
 else if(T<22.5)experts();
 else if(T<26.)dataScene(false);
 else if(T<30.)dataScene(true);
 else if(T<32.7)approve();
 else if(T<34.)stream(true);
 else if(T<36.)lost(true);
 else if(T<40.)replay();
 else if(T<44.)task(true);
 else brand(true);
}
