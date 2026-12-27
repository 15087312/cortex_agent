#include "graphics.h"
#include <fstream>
#include <deque>
constexpr int PAPER=0xfff3db,PEACH=0xffb176, AQUA=0x8be5df,WHITE=0xffffff,SLATE=0xacc4d5;
double bright=.55;
struct Label{double a,b;const char *str;};
Label subs[]={
#include "../work/live/sub.inc"
};
map<S,CGImageRef> images;
deque<S> fifo;
CGImageRef photo(S k){
 if(images.count(k))return images.at(k);
 auto path=ns(k=="icon"?"work/live/client/icon.png":"work/live/"+k+".png");
 auto source=CGImageSourceCreateWithURL((__bridge CFURLRef)[NSURL fileURLWithPath:path],NULL);
 if(!source){fprintf(stderr,"missing %s\n",k.c_str());exit(1);}
 auto im=CGImageSourceCreateImageAtIndex(source,0,(__bridge CFDictionaryRef)@{(__bridge NSString*)kCGImageSourceShouldCacheImmediately:@YES});
 CFRelease(source);
 if(fifo.size()>11){auto a=fifo.front();fifo.pop_front();CGImageRelease(images.at(a));images.erase(a);}
 images[k]=im;fifo.push_back(k);return im;
}
void image(S k,double x,double y,double width,double a=1){
 if(a<=.0001)return;
 auto img=photo(k);double h=width*CGImageGetHeight(img)/CGImageGetWidth(img);
 begin(x,y+h);CGContextScaleCTM(C,1,-1);CGContextSetAlpha(C,clip(a));CGContextDrawImage(C,CGRectMake(0,0,width,h),img);end();
}
void stroke(double x,double y,double w,double h,double radius,int c,double a,double sw=1){
 auto path=CGPathCreateWithRoundedRect(CGRectMake(x,y,w,h),radius,radius,NULL);
 CGContextAddPath(C,path);CGContextSetRGBStrokeColor(C,(c>>16)/255.,((c>>8)&255)/255.,(c&255)/255.,clip(a));
 CGContextSetLineWidth(C,sw);CGContextStrokePath(C);CGPathRelease(path);
}
void shade(double x,double y,double w,double h,double rad,double a){
 begin();CGFloat cc[]={0.,.007,.03,.56*a};auto sc=CGColorCreate(space,cc);CGContextSetShadowWithColor(C,CGSizeMake(0,14*scale),42*scale,sc);CGColorRelease(sc);
 box(x,y,w,h,0x10131a,a,rad);end();
}
// Optical framing on a native capture. Arguments cx/cy/zoom are in CSS pixels.
void camera(S k,double x,double y,double w,double h,double cx,double cy,double zoom,double a=1,double rad=25){
 if(a<=.0001)return;
 double u=CGImageGetWidth(photo(k))/2.,v=CGImageGetHeight(photo(k))/2.;
 zoom=max(zoom,max(w/u,h/v));
 cx=clamp(cx,w/zoom/2,u-w/zoom/2);cy=clamp(cy,h/zoom/2,v-h/zoom/2);
 if(rad>0)shade(x,y,w,h,rad,a);
 begin();cliprect(x,y,w,h,rad);
 image(k,x+w/2-cx*zoom,y+h/2-cy*zoom,u*zoom,a);
 end();if(rad>0)stroke(x+.4,y+.4,w-.8,h-.8,rad,WHITE,.235*a,1.5);
}
void brand(double a=1,double x=88,double y=77){
 if(a<=0)return;begin();cliprect(x,y-24,48,48,13);image("icon",x,y-24,48,a);end();
 txt("cortex",x+62,y-1,39,13,WHITE,0,a,-1.6);
 txt("AGENT",x+198,y+3,17.5,8,SLATE,0,a,3);
}
void slug(S cn,S en,double a=1){
 brand(a);
 txt(en,1636,77,18,8,PEACH,1,a,3.8);
 line(1663,66,1663,89,1.3,SLATE,.53*a);
 txt(cn,1830,77,25,1,PAPER,1,a,1.4);
}
void header(S h,double t,double x=92,double y=214,double size=75){
 auto k=out(t,t+.65);
 txt(h,x,y+27*(1-k),size,2,PAPER,0,k,-1.8);
}
void mark(double x,double y,double w,double start,double stop){
 auto a=env(start,stop,.15);
 if(a<=.001)return;
 double k=out(start,start+.41);
 line(x,y,x+w*k,y,4.2,PEACH,a*.95);
 dot(x+w*k,y,2.4,PEACH,a);
}
void subtitle(){
 if(T>93.4)return;
 for(auto& c:subs)if(T>=c.a&&T<c.b){
  double a=ss(c.a,c.a+.055)*ss(c.b,c.b-.05);
  double y=1001;
  begin();CGFloat color[]={0.,.005,.014,.99};auto sc=CGColorCreate(space,color);CGContextSetShadowWithColor(C,CGSizeMake(0,3*scale),7*scale,sc);CGColorRelease(sc);
  txt(c.str,960,y,38,1,WHITE,.5,a,1.25);end();
 }
}
void side(double start,S num,S h1,S h2,S sub){
 double k=out(start,start+.62),m=out(start+.08,start+.74),n=out(start+.26,start+.84);
 txt(num,104,286+30*(1-k),32,12,PEACH,0,k,1.4);
 txt(h1,99,412+(1-k)*38,76,2,PAPER,0,k,-2);
 txt(h2,99,515+(1-m)*45,76,2,PAPER,0,m,-2);
 line(104,620,104+68*n,620,3,PEACH,n);
 txt(sub,104,685+30*(1-n),31,1,WHITE,0,n,1);
}
void cursor(double x,double y,double t,double a=1,double s=1){
 auto k=ss(t-.04,t+.04)*ss(t+.2,t+.06);
 auto ring=ss(t,t+.44);
 if(ring>0&&ring<1)stroke(x-55*ring,y-55*ring,110*ring,110*ring,55*ring,PEACH,(1-ring)*.85*a,4);
 begin(x,y,s*(1.-k*.18));
 CGMutablePathRef p=CGPathCreateMutable();CGPathMoveToPoint(p,NULL,0,0);
 for(auto pt:vector<CGPoint>{{0,39},{9,31},{16,46},{23,43},{16,28},{29,27},{0,0}})CGPathAddLineToPoint(p,NULL,pt.x,pt.y);
 CGContextAddPath(C,p);CGContextSetLineJoin(C,kCGLineJoinRound);CGContextSetLineWidth(C,2.7);CGContextSetRGBStrokeColor(C,0.,0.,0.,a);rgb(WHITE,a);CGContextDrawPath(C,kCGPathFillStroke);CGPathRelease(p);end();
}
void fadebox(double t,double d=.17){
 if(fabs(T-t)<d)box(0,0,1920,1080,0x091325,.52*pow(1.-fabs(T-t)/d,2));
}
void movie(){
 bright=.6;
 if(T>98){
    bright=1;
    begin(126,161);cliprect(0,0,85,85,19);image("icon",0,0,85);end();
    txt("Cortex Agent",239,203,62,13,WHITE,0,1,-2);
    txt("一次许愿，",112,431,119,2,PAPER,0,1,-4.8);
    txt("让 AI 管理 AI。",112,582,112,2,PEACH,0,1,-4);
    txt("海边放映夜",124,898,38,1,PAPER,0,1,6);
    line(397,898,489,898,2,PEACH,.8);
    txt("CORTEX  IN  ACTION",519,898,20,8,PAPER,0,1,3);
    begin(1418,423,1.,.04);camera("after",-412,-265,918,516,720,405,.638);end();
    begin(1349,728,1.,-.045);camera("revised",-430,-128,871,269,506,517,1.83);end();
    return;
 }
 if(T<2.66){
   double k=out(0,2.65),j=ss(.0,1.9);
   camera("before",0,0,1920,1080,lerp(981,720,k),lerp(496,405,k),lerp(3.2,1.334,k),1,0);
   box(0,0,1920,1080,0x051022,1-ss(0,.3));
   box(0,0,1920,540*(1-out(0,.65)),0x04101c);
   box(0,1080-540*(1-out(0,.65)),1920,540*(1-out(0,.65)),0x04101c);
   box(0,895,1920,185,0x0c2036,j);
 }else if(T<7.88){
   double k=out(2.66,3.46),pull=ss(4.87,5.87);
   int f=T<2.80?2:T<2.94?4:T<3.12?5:T<3.41?6:T<4.2?7:8;
   slug("智能体模式","AGENT");
   header("三千块，够吗？",2.73,92,228,86);
   double x=90,y=346+(1-k)*85;
   double z=2.11+.045*ss(2.66,4.9);
   if(T<5.12)camera("wish"+to_string(f),x,y,1740,430,902,672,z,k);
   else{
     auto q=out(5.12,5.87);
     camera("sent",x,y,1740,430,990,lerp(598,534,q),2.22+.26*ss(5.12,7.88));
     mark(877,561+(566-lerp(598,534,q))*(2.22+.26*ss(5.12,7.88)),702,5.78,7.75);
   }
   if(T<5.25)cursor(lerp(1410,1748,out(4.11,4.96)),lerp(689,622,out(4.11,4.96)),5.08,env(4.08,5.23,.12),.86);
 }else if(T<13.52){
   double k=out(7.88,8.7),v=out(10.47,11.38);
   bright=.87;brand();txt("01    /    AGENT",1828,78,22,8,PEACH,1,k,3);
   txt("一次许愿。",88,363+(1-k)*54,110,2,PAPER,0,k,-4);
   txt("让 AI 管理 AI。",88,514+(1-v)*42,94,2,PEACH,0,v,-1);
   txt("说出目标，团队自己分工。",94,663,33,1,PAPER,0,v,1.2);
   double z=.792+.040*ss(8,13.4);
   camera("plan",782+110*(1-k),209,1038,627,702,392,z,k,23);
   
 }else if(T<19.45){
   slug("智能体模式","AGENT");
   header("一件事，谁来做？",13.52,90,189,63);
   double k=out(13.52,14.22),rise=ss(14.86,16.75);
   camera("graph",89,277+40*(1-k),1742,665,lerp(617,861,rise),400,lerp(2.18,1.397,rise),k);
 }else if(T<23.08){
   slug("长期记忆","MEMORY");
   header("八天前",19.45,90,214,78);
   double k=out(19.45,20.18),j=ss(19.72,21.5);
   camera("previous",90,328+42*(1-k),1740,516,lerp(881,1048,j),lerp(505,469,j),lerp(2.1,3.23,j),k);
 }else if(T<26.32){
   slug("长期记忆","MEMORY");header("上次说过的，这次还记得。",23.08,90,204,67);
   double k=out(23.08,23.68);
   camera("timeline",90,326,1740,526,547,335,2.86+.25*ss(23.08,26.4),k);
 }else if(T<32.45){
   slug("智能体模式","AGENT");header("一张预算表，一份排期。",26.32,90,188,65);
   int f=min(22,(int)((T-26.32)/.067));
   S shot=T<27.88?"plan"+to_string(f):"plan";
   double z=2.68+.26*ss(27.93,31.98);
   double y=f<22?lerp(540,494,ss(26.32,27.78)):494;
   camera(shot,90,266,1740,661,782,y,z);
   // Film annotation under the actual line for the projector rental.
   mark(960+(570-782)*z,596+(471-494)*z,164*z,28.28,30.05);
   mark(960+(735-782)*z,596+(449-494)*z,90*z,30.07,32.33);
 }else if(T<35.04){
   bright=.89;slug("智能体模式","AGENT");
   auto k=out(32.45,33.23);int n=T<33.1?1:T<33.72?2:T<34.35?3:4;
   txt("万一下雨呢？",960,335+38*(1-k),114,11,PAPER,.5,k,1);
   camera("rain"+to_string(n),237,541+48*(1-k),1446,256,610,695,3.38,k);
 }else if(T<39.72){
   slug("多模型协作","RISK");
   auto k=out(35.04,35.87),d=ss(36.53,37.65);
   header("让它们像同事一样商量。",35.04,91,201,72);
   double z=lerp(1.45,3.36,d);
   camera(T<37.73?"plan":"switched",89,369,1742,426,lerp(698,686,d)-(T>=37.73?220:0),0,z,k);
   cursor(lerp(1410,1036,out(36.9,37.66)),lerp(705,475,out(36.9,37.66)),37.73,env(36.89,38.13,.14));
   if(T>=38.08)mark(753,527,320,38.08,39.66);
 }else if(T<49.4){
   slug("公共聊天黑板","RISK");
   side(39.72,"01   /   Public","不同模型，","公开讨论。","场地策划   ×   预算审核");
   double k=out(39.72,40.5),pan=ss(42.08,44.47);
   S frame=T<43.91?"board1":T<46.47?"board2":"board3";
   camera(frame,816+(1-k)*107,149,1002,776,1140,lerp(139,279,pan),2.78,k);
   if(T>46.45){auto q=out(46.45,47.23);txt("还差 200 元",104,807+20*(1-q),56,2,PEACH,0,q,-1);}
 }else if(T<56.13){
   slug("私聊观察侧窗","RISK");
   side(49.4,"02   /   Private","两两私聊，","核对细节。","DeepSeek   ↔   Qwen");
   auto k=out(49.4,50.02),pan=ss(50.85,52.74);
   int n=T<52.49?1:T<54.55?2:3;
   camera("dm"+to_string(n),810+67*(1-k),149,1008,776,1120,lerp(154,243,pan),2.52,k);
 }else if(T<59.54){
   slug("多模型协作","RISK");header("去掉一次重复收费。",56.13,90,202,73);
   auto k=out(56.13,56.67);
   camera("revised",90,325+45*(1-k),1740,522,514,514,3.31+.3*ss(56.13,59.42),k);
 }else if(T<65.63){
   slug("提示词编排","PERSONAS");
   header("每个 AI，都有自己的脾气。",59.54,90,199,66);
   auto k=out(59.54,60.27),j=ss(60.05,61.66),u=ss(62.98,63.94);
   double z=lerp(1.53,3.04,j);
   camera("persona",90,290+38*(1-k),1740,612,lerp(742,533,j),lerp(437,391,j)+105*u,z,k);
 }else if(T<68.05){
   slug("桌宠","COMPANION");
   header("它先看到了那封回信。",65.63,90,210,72);
   auto k=out(65.63,66.1);
   camera("reading",90,335,1740,570,569,570,2.83+.14*ss(65.7,68),k);
 }else if(T<76.32){
   slug("桌宠","COMPANION");
   double k=out(68.05,68.79),q=ss(73.72,74.62);
   double bw=lerp(1222,1157,q);
   camera("before",80,183+30*(1-k),bw,bw*9./16,720,405,bw/1440.,k);
   int f=clamp((int)round((T-68.05)*30+17),0,287);
   double w=746+12*q;
   image("live0/"+to_string(f),1548-w*.5-q*57,945-w*464/400.,w,k);
 }else if(T<83.55){
   slug("桌宠","COMPANION");
   side(76.32,"Live2D","表情包，","还有语音。","一条来自桌宠的消息");
   auto k=out(76.32,76.88),q=ss(77.54,78.61);
   int n=clamp((int)round(((T-78.94)*5.28/4.68-.206)*4.),0,22);
   S frame=T<78.95?"ready":"v"+to_string(n);
   double z=lerp(2.89,2.17,q);
   double cy=lerp(357,406,q);
   camera(frame,780+55*(1-k),142,1038,793,461,cy,z,k);
   if(T>78.11&&T<79.61)cursor(1299+(373-461)*z+115*(1-out(78.11,78.9)),538.5+(518-cy)*z+145*(1-out(78.11,78.9)),78.97,env(78.11,79.61,.14),.88);
 }else if(T<87.51){
   slug("桌面操作","SKYDIVE");header("开场时间，改到八点。",83.55,90,188,67);
   int n=clamp(1+(int)((T-83.91)*2.65),1,6);
   auto k=out(83.55,84.19),q=ss(85.87,86.61);
   auto z=lerp(2.97,1.64,q);
   camera(T<86.86?"cmd"+to_string(n):"drive",90,285+45*(1-k),1740,617,lerp(507,773,q),404,z,k);
   if(T>86.1&&T<87.12)cursor(lerp(1420,1702,q),lerp(677,623,q),86.78,env(86.1,87.12,.13),.86);
 }else if(T<91.14){
   slug("桌面操作","SKYDIVE");
   auto k=ss(87.55,89.06),pull=ss(90.35,91.29);
   S frame=T<89.20?"before":T<89.79?"selected":T<90.04?"first":T<90.30?"second":"after";
   double z=lerp(1.20834,2.65,k*(1.-pull*.68)),cy=810.-784/2./z;
   camera(frame,90,147,1740,784,870/z,cy,z);
   double x=lerp(1390,90+258*z,out(87.89,89.14)),y=lerp(409,931-103*z,out(87.89,89.14));
   cursor(x,y,89.21,env(87.85,89.75,.26));
 }else if(T<92.42){
   slug("桌面操作","SKYDIVE");
   camera("audit",90,158,1740,753,553,566,2.68);
 }else if(T<93.44){
   camera("after",0,0,1920,1080,720,405,1.34+.055*ss(92.48,93.53),1,0);
   box(0,926,1920,154,0x071932,.98);
 }else{
   bright=1;
   double k=out(93.53,94.08),q=out(93.7,94.38);
   begin(942,437,lerp(.93,1.,k));cliprect(-412,-77,154,154,40);image("icon",-412,-77,154,k);end();
   txt("Cortex Agent",1049,433+(1-k)*22,109,13,PAPER,.5,k,-4.7);
   txt("一次许愿，让 AI 管理 AI。",960,623+21*(1-q),48,1,WHITE,.5,q,4);
 }
 subtitle();
 for(double t:{2.66,7.88,13.52,19.45,23.08,26.32,32.45,35.04,39.72,49.4,56.13,59.54,65.63,68.05,76.32,83.55,87.51,91.14,92.42,93.44})fadebox(t);
 box(0,0,1920,1080,0x01050b,ss(95.66,96.0));
}
struct Settings{int w,h;float time,bright;};
int main(int argc,char**argv){@autoreleasepool{
 bool still=argc>1;
 W=1920;H=1080;scale=1.;
 auto device=MTLCreateSystemDefaultDevice();auto queue=[device newCommandQueue];NSError *err=nil;
 auto source=[NSString stringWithContentsOfFile:@"take2/sea.metal" encoding:NSUTF8StringEncoding error:&err];
 auto lib=[device newLibraryWithSource:source options:nil error:&err];if(!lib){fprintf(stderr,"%s\n",err.localizedDescription.UTF8String);return 1;}
 auto stage=[device newComputePipelineStateWithFunction:[lib newFunctionWithName:@"tide"] error:&err];
 if(!stage){fprintf(stderr,"%s\n",err.localizedDescription.UTF8String);return 1;}
 int chunk=W*H*4;
 auto pixels=[device newBufferWithLength:chunk options:MTLResourceStorageModeShared];
 const int flag=kCGImageAlphaPremultipliedLast|kCGBitmapByteOrder32Big;
 space=CGColorSpaceCreateWithName(kCGColorSpaceSRGB);
 C=CGBitmapContextCreate(pixels.contents,W,H,8,W*4,space,flag);CGContextTranslateCTM(C,0,H);CGContextScaleCTM(C,scale,-scale);
 CGContextSetInterpolationQuality(C,kCGInterpolationHigh);
 auto d=[MTLTextureDescriptor texture2DDescriptorWithPixelFormat:MTLPixelFormatRGBA8Unorm width:W height:H mipmapped:NO];d.usage=MTLTextureUsageShaderRead|MTLTextureUsageShaderWrite;d.storageMode=MTLStorageModeShared;
 auto layer=[device newTextureWithDescriptor:d],result=[device newTextureWithDescriptor:d];
 auto start=CFAbsoluteTimeGetCurrent();
 int n=still?argc-1:96*30;
 for(int i=0;i<n;i++)@autoreleasepool{
  T=still?atof(argv[i+1]):i/30.;
  CGContextClearRect(C,CGRectMake(0,0,1920,1080));
  movie();
  Settings s{W,H,float(T),float(bright)};
  auto region=MTLRegionMake2D(0,0,W,H);
  [layer replaceRegion:region mipmapLevel:0 withBytes:pixels.contents bytesPerRow:W*4];
  auto cb=[queue commandBuffer];auto ce=[cb computeCommandEncoder];[ce setComputePipelineState:stage];
  [ce setTexture:layer atIndex:0];[ce setTexture:result atIndex:1];[ce setBytes:&s length:sizeof(s) atIndex:0];
  [ce dispatchThreads:MTLSizeMake(W,H,1) threadsPerThreadgroup:MTLSizeMake(16,16,1)];[ce endEncoding];[cb commit];[cb waitUntilCompleted];
  if(cb.error){fprintf(stderr,"%s\n",cb.error.localizedDescription.UTF8String);return 1;}
  [result getBytes:pixels.contents bytesPerRow:W*4 fromRegion:region mipmapLevel:0];
  if(still){auto img=CGBitmapContextCreateImage(C);auto url=[NSURL fileURLWithPath:[NSString stringWithFormat:@"work/live/check-%s.png",argv[i+1]]];auto dest=CGImageDestinationCreateWithURL((__bridge CFURLRef)url,CFSTR("public.png"),1,NULL);CGImageDestinationAddImage(dest,img,NULL);CGImageDestinationFinalize(dest);CFRelease(dest);CGImageRelease(img);}
  else if(fwrite(pixels.contents,1,chunk,stdout)!=chunk)return 2;
  if(i%90==0||i==n-1)fprintf(stderr,"frame %d / %d  %.2f sec\n",i+1,n,CFAbsoluteTimeGetCurrent()-start);
 }
}}
