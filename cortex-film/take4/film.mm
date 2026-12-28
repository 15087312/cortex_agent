#include "../take2/graphics.h"
#include <fstream>
#include <filesystem>
#include <deque>
#include <memory>
constexpr int NIGHT=0x0a111d, INK=0x15243b, LIGHT=0xf1f0e8, GREY=0xa9b9cd, AMBER=0xffbd73, BLUE=0x86b7ff;
map<S,CGImageRef> stills;
deque<S> cacheOrder;
S folder="work/final/edit/";
bool exists(S name){return std::filesystem::exists(folder+name+".png");}
CGImageRef load(S name){
 if(stills.count(name))return stills[name];
 NSURL *url=[NSURL fileURLWithPath:ns(folder+name+".png")];
 auto source=CGImageSourceCreateWithURL((__bridge CFURLRef)url,NULL);
 if(!source)return nullptr;
 auto img=CGImageSourceCreateImageAtIndex(source,0,NULL);CFRelease(source);
 if(!img)return nullptr;
 stills[name]=img;cacheOrder.push_back(name);
 if(cacheOrder.size()>26){auto key=cacheOrder.front();cacheOrder.pop_front();CGImageRelease(stills[key]);stills.erase(key);}
 return img;
}
void paint(CGImageRef img,double x,double y,double w,double h,double a=1){
 if(!img)return;
 begin(x,y+h);CGContextSetAlpha(C,a);CGContextScaleCTM(C,1,-1);
 CGContextDrawImage(C,CGRectMake(0,0,w,h),img);end();
}
void edge(double x,double y,double w,double h,double r,int c,int alpha=36){
 auto path=CGPathCreateWithRoundedRect(CGRectMake(x,y,w,h),r,r,NULL);
 CGContextAddPath(C,path);
 CGContextSetRGBStrokeColor(C,(c>>16)/255.,((c>>8)&255)/255.,(c&255)/255.,alpha/100.);
 CGContextSetLineWidth(C,1.4);CGContextStrokePath(C);CGPathRelease(path);
}
void photo(S asset,double x,double y,double w,double h,double a=1,double pan=0){
 if(a<.0001)return;
 auto img=load(asset);if(!img)return;
 double fitted=min(w/CGImageGetWidth(img),h/CGImageGetHeight(img));
 double iw=CGImageGetWidth(img)*fitted,ih=CGImageGetHeight(img)*fitted;
 x+=(w-iw)*.5;y+=(h-ih)*.5;
 box(x,y,iw,ih,0x1b232f,a,17);
 begin();cliprect(x,y,iw,ih,17);
 double s=.017*pan;
 paint(img,x-iw*s*.5,y-ih*s*.5,iw*(1+s),ih*(1+s),a);
 end();edge(x,y,iw,ih,17,GREY,int(a*31));
}
double entry(double at,double span=.52){return out(at,at+span);}
void label(S s,int col=BLUE){dot(94,73,4,col);txt(s,113,73,25,6,col,0,1,1.8);}
void title(S a,S b="",double at=0,double x=90,double y=235,double sz=103){
 const auto p=entry(at,.68);
 txt(a,x,y+22*(1-p),sz,2,LIGHT,0,p,-2.2);
 if(!b.empty())txt(b,x,y+sz*1.16+22*(1-p),sz,2,LIGHT,0,p,-2.2);
}
void note(S s,double x=93,double y=921,double z=30,int c=GREY){txt(s,x,y,z,1,c,0,1,.7);}
void outside(){
 box(0,0,1920,1080,NIGHT);
 begin();
 CGFloat cols[]={.055,.083,.14,1.,.085,.149,.24,1.,.025,.043,.077,1.};
 CGFloat pos[]={0.,.49,1.};
 auto g=CGGradientCreateWithColorComponents(space,cols,pos,3);
 CGContextDrawLinearGradient(C,g,CGPointMake(120,10),CGPointMake(1830,1130),0);CGGradientRelease(g);end();
 const double d=fmod(T*29.,78.);
 for(int i=-1;i<27;i++){
    double x=49+i*78+d;
    line(x,0,x,1080,1,BLUE,.026);
 }
 for(int j=1;j<15;j++)line(0,j*78,1920,j*78,1,BLUE,.024);
 line(88,1012,1832,1012,1,GREY,.28);
 line(89,1012,89+1742*clip(T/94.),1012,2,AMBER,.83);
 txt("CORTEX",1831,73,24,6,GREY,1,.8,2.7);
}
void request(){
 label("AGENT");
 if(T<4.7){
    title("一次许愿。","",.12,93,218,142);
    photo("input",99,426+73*(1-entry(.32)),1722,382,entry(.32,1),ss(1.1,4.7));
    note("我想做一个 dsh 的小插件，解决一个真实问题。",98,866,33,LIGHT);
 }else if(T<12.8){
    title("总指挥把任务讲清楚。","",4.7,93,191,84);
    photo("delegate",650,306+53*(1-entry(4.7)),1180,639,entry(4.7,.71),ss(4.7,12.8));
    const S terms[]={"查证插件接口","写出最小原型","用测试验收"};
    for(int j=0;j<3;j++){
       double a=entry(5.2+j*.7);
       dot(109,392+j*134,5,AMBER,a);
       txt(terms[j],140,392+j*134,43,2,LIGHT,0,a);
    }
    note("真实委托  /  Cortex 生成任务说明",94,910,26);
 }else if(T<17.35){
    title("主管把查证交给专家。","",12.8,93,195,83);
    photo("expert",134,295,1650,638,entry(12.8),.42);
 } else {
    title("先交一份可复验的原型。","",17.35,93,191,78);
    photo("artifact",101,301,1715,590,entry(17.35),.5);
    note("实测后补做的交接插件原型  /  3 项检查通过",95,935,26);
 }
}
void risk(){
 label("RISK",AMBER);
 if(T<27.1){
  title("最可能在哪里翻车？","",23.,92,191,92);
  photo("board",581,313,1250,625,entry(23),.4);
  txt("原方案",93,449,32,6,AMBER);
  txt("有工具结果",93,542,61,2,LIGHT);
  txt("就算完成。",93,635,61,2,LIGHT);
 }else if(T<32.1){
  title("争论从公开讨论开始。","",27.1,92,180,79);
  photo("report",91,283,863,635,entry(27.1),.52);
  photo("private",1011,283,817,635,entry(28.02),.25);
  note("审查专家 · 公共黑板",92,951,28);
  note("审查专家 → 代码主管 · 实测私聊",1015,951,28);
 }else if(T<37.2){
  title("恢复补了一条结果。","",32.1,92,193,84);
  note("崩溃时，工具已开始，结果尚未写入。",96,309,36);
  line(95,404,1822,404,1,GREY,.5);
  txt("TOOL_OUTCOME_UNKNOWN",92,567,104,6,AMBER,0,entry(32.91,.65),-3.3);
  txt("恢复记录的状态是「结果未知」。",95,735,57,2,LIGHT,0,entry(33.8));
  note("DSH 会话持久化回归测试  /  实际通过",93,897,29);
 }else{
  title("结论变了。","",37.2,90,200,100);
  photo("risk-final",650,292,1158,643,entry(37.2),.4);
  txt("结果未知",92,470,63,2,AMBER,0,entry(37.5));
  txt("列为待核实。",92,570,60,2,LIGHT,0,entry(37.92));
 }
}
void personas(){
 label("人物提示词编排");
 title("这场分歧来自两种工作方式。","",43.,90,184,77);
 photo("role-code",100,292,1720,275,entry(43),.38);
 photo("role-query",100,610,1720,275,entry(44.69),.59);
 if(T>46.46 && exists("persona")){
    box(0,250,1920,685,NIGHT,ss(46.46,47.13)*.85);
    photo("persona",100,266,1720,626,entry(46.55),.5);
 }
 note("角色配置和实际提示词预览",98,960,25);
}
void pet(){
 label("桌宠 · LIVE2D",AMBER);
 title("表情、弹窗和语音。","",50.,90,183,79);
 box(1020,256,810,704,0x141d2b,1,36);
 line(1115,854,1735,854,1,GREY,.28);
 int f=min(215,max(0,int((T-50.)*13.4)));
 char key[48];snprintf(key,sizeof(key),"pet/%04d",f);
 auto img=load(key);if(!img)img=load("pet-still");
 if(img){
  double h=627,w=h*CGImageGetWidth(img)/CGImageGetHeight(img);
  paint(img,1417-w/2,315,w,h);
 }
 photo("pet-chat",105,308,844,539,entry(50.2),.5);
 if(T>=60.5)photo("popup",1035,269,772,118,entry(60.5,.46),0);
 if(T<57.3){
   note("真实 Live2D 录屏 · 接口触发演示",105,903,28);
 }else{
   txt("看一下最终建议。",105,858,44,2,LIGHT,0,entry(57.3));
   note("录制用语音 · 真实接口触发",105,942,26);
 }
}
void drive(){
 label("桌面操作",AMBER);
 title("打开文件夹，把建议找出来。","",66.,90,178,75);
 if(T<72.5)photo("drive",95,274,1725,647,entry(66.),.7);
 else if(T<76.3){
   photo("artifact",95,282,1725,587,entry(72.5),.63);
   note("要打开的文件 · DSH 交接单",95,908,27);
 }else photo("pause",95,274,1725,647,entry(76.3),.59);
 if(T<76.3)note("Skydive 真实控制台 · 操作演示",95,944,28);
 else {box(91,911,236,54,AMBER,1,10);txt("已暂停",209,938,32,2,NIGHT,.5);note("试运行会话  /  通过暂停接口停止",365,937,29);}
}
void memory(){
 label("长期记忆");
 title("决定留下来，下次再用。","",83.,91,186,89);
 photo("memory",100,306,1720,502,entry(83),.8);
 if(T>=84.7)photo("memory-row",102,724,1716,126,entry(84.7),.5);
 note("记忆库里的真实记录  /  未知结果列为待核实",96,930,29);
}
void compose(){
 outside();
 if(T>=100.){
   label("CORTEX AGENT");
   title("一次许愿，","让 AI 管理 AI。",99.,112,339,121);
   photo("delegate",1073,331,772,406,1,.3);
   note("从一段真实的 DSH 编程任务开始",116,846,40,LIGHT);
   return;
 }
 if(T<23)request();
 else if(T<43)risk();
 else if(T<50)personas();
 else if(T<66)pet();
 else if(T<83)drive();
 else if(T<90.5)memory();
 else{
   double a=entry(90.5,1);
   line(715,373,1205,373,2,AMBER,a);
   txt("Cortex",960,502,184,3,LIGHT,.5,a,-6);
   txt("一次许愿，让 AI 管理 AI。",960,680,48,2,GREY,.5,a,1.1);
   txt("github.com/15087312/cortex_agent",960,880,25,5,BLUE,.5,a,1);
 }
 box(0,0,1920,1080,NIGHT,ss(93.57,94.));
}
int main(int argc,char **argv){@autoreleasepool{
 if(argc<3){fprintf(stderr,"film WIDTH FPS [SECONDS...]\n");return 2;}
 W=atoi(argv[1]);H=W*9/16;scale=W/1920.;
 const int fps=atoi(argv[2]);const bool still=argc>3;
 vector<unsigned char> pixels(W*H*4);
 space=CGColorSpaceCreateWithName(kCGColorSpaceSRGB);
 C=CGBitmapContextCreate(pixels.data(),W,H,8,W*4,space,kCGImageAlphaPremultipliedLast|kCGBitmapByteOrder32Big);
 CGContextTranslateCTM(C,0,H); CGContextScaleCTM(C,scale,-scale);
 CGContextSetInterpolationQuality(C,kCGInterpolationHigh);
 const int count=still?argc-3:94*fps;
 for(int n=0;n<count;n++)@autoreleasepool{
   T=still?atof(argv[n+3]):double(n)/fps;
   compose();
   if(still){
      auto img=CGBitmapContextCreateImage(C);
      auto url=[NSURL fileURLWithPath:[NSString stringWithFormat:@"work/final/preview-%05d.png",int(round(T*100.))]];
      auto dest=CGImageDestinationCreateWithURL((__bridge CFURLRef)url,CFSTR("public.png"),1,NULL);
      CGImageDestinationAddImage(dest,img,NULL);CGImageDestinationFinalize(dest);CFRelease(dest);CGImageRelease(img);
   }else if(fwrite(pixels.data(),1,pixels.size(),stdout)!=pixels.size())return 3;
   if(n%240==0)fprintf(stderr,"frame %d/%d\n",n,count);
 }
 CGContextRelease(C);CGColorSpaceRelease(space);
}}
