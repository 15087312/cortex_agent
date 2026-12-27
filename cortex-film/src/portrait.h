// Alternate composition for 9:16. These screen positions use 1080 × 1920 design coordinates.
void verticalType(){
 double x=540;
 if(T<2.){
  double a=U[0];tag("CORTEX AGENT",90,241,a);
  reveal("只差",85,416,118,2,ICE,0,a);
  reveal("最后一步。",82,581,134,2,ICE,0,out(.35,1.02)*ss(2.,1.76));
 }else if(T<4.){
  double a=out(2.,2.49);
  tag("SSE   /   EVENT ID",90,266,a);
  txt(format("%03.0f",round(lerp(42.,87.,U[1]/87.))),79,449,277,3,ICE,0,a,-7.);
  reveal("正在运行回归测试",90,667,59,2,ICE,0,a);
 }else if(T<8.){
  begin(x,960,.88);CGContextTranslateCTM(C,-960,-540);
  lost(false);end();
 }else if(T<12.){
  double a=U[3];
  reveal("Cortex Agent",540,436,140,3,ICE,.5,a,-5.7);
  reveal("多智能体运行时",540,593,52,1,0xc0dfdc,.5,a,6.);
 }else if(T<20.){
  double a=U[5];
  tag("ORCHESTRATION",94,222,a);
  reveal("三层协作",86,372,111,2,ICE,0,a);
  S name[]={"总指挥","代码主管","专家"},desc[]={"明确目标","拆解任务","分工执行"};
  for(int i=0;i<3;i++){
   double u=out(16.43+i*.31,17.04+i*.31)*ss(19.99,19.65+i*.04);
   double y=554+i*96;
   double xx=96-50*(1.-u);txt(S("0")+to_string(i+1),xx,y,34,5,MINT,0,u,1);
   txt(name[i],xx+91,y,57,2,ICE,0,u,1);
   line(xx+384,y,xx+524,y,1.7,DIM,u*.76);
   txt(desc[i],xx+593,y,52,0,0xc0dbda,0,u,1);}
 }else if(T<40.){
  double a=U[12];txt("SSE   /   已重连",x,683,37,1,MINT,.5,a,3.);
  reveal("从断点补回",x,861,106,2,ICE,.5,a);
  reveal("遗漏的事件。",x+44,1000,106,2,ICE,.5,a);
  for(int i=0;i<5;i++){double x1=540+(i-2)*177;
   double v=ss(36.49+.35*i,36.86+.35*i);
   if(i<4)line(x1+54,1196,x1+123,1196,2,MINT,a*v*.65);
   txt(format("%03.0f",87.+i),x1,1196,39,5,i==0?0xffb18a:MINT,.5,a*(.18+.82*v),1.5);}
 }else if(T<44.){
  double a=U[13],p=clip(a);
  tag("CORTEX AGENT",92,242,p);
  reveal("修复登录超时",85,410,96,2,ICE,0,p);
  reveal("12 项测试通过",87,555,96,2,MINT,0,out(40.3,40.86));
  double ww=922+25*clip(a-1);double k=ww/566;
  begin(540.,1061.+155*(1.-p),k);
  CGContextTranslateCTM(C,-710.,-337.);
  box(426,187,568,300,0x89e4da,.5,20);
  cliprect(427,188,566,298,19);
  drawImage(2,0,0,1000.);end();
  txt("任务演示",540,1464,35,1,DIM,.5,p,4);
 }else{
  double p=U[14];reveal("Cortex Agent",x,960,131,3,ICE,.5,p,-5.7);
  reveal("让复杂任务，有始有终。",x+23,1120,51,1,0xb6dbd5,.5,out(44.36,45.2),3.);
  txt("github.com/15087312/cortex_agent",540,1480,39,5,MINT,.5,ss(44.82,45.43),.2);
 }
}
