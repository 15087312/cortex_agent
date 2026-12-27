#import <Cocoa/Cocoa.h>
#import <Metal/Metal.h>
#import <MetalPerformanceShaders/MetalPerformanceShaders.h>
#include <cmath>
#include <algorithm>
#include <string>
#include <vector>
#include <map>
#include <cstdio>
using namespace std;
using S=std::string;
int W,H;
double T,U[20],scale;
double clip(double a){return min(1.,max(0.,a));}
double ss(double a,double b,double t=T){double u=clip((t-a)/(b-a));return u*u*(3-2*u);}
double out(double a,double b,double t=T){return 1.-pow(1.-clip((t-a)/(b-a)),4);}
double lerp(double a,double b,double x){return a+(b-a)*x;}
double env(double start,double end,double span=.3){return ss(start,start+span)*ss(end,end-span);}
NSString *ns(S a){return [NSString stringWithUTF8String:a.c_str()];}
CGContextRef C; CGColorSpaceRef space;
constexpr int ICE=0xf1fbfb, MINT=0x70ffda, DIM=0x9abdbf, ORANGE=0xff794d, BG=0x060c0e;
void rgb(int color,double a=1){CGContextSetRGBFillColor(C,(color>>16)/255.,((color>>8)&255)/255.,(color&255)/255.,clip(a));}
void box(double x,double y,double w,double h,int color,double a=1,double r=0){
 if(w<=0||h<=0||a<=0)return;rgb(color,a);CGRect frame=CGRectMake(x,y,w,h);
 if(r>0){auto p=CGPathCreateWithRoundedRect(frame,r,r,NULL);CGContextAddPath(C,p);CGContextFillPath(C);CGPathRelease(p);}else CGContextFillRect(C,frame);
}
void dot(double x,double y,double r,int color,double a=1){rgb(color,a);CGContextFillEllipseInRect(C,CGRectMake(x-r,y-r,2*r,2*r));}
void line(double x,double y,double X,double Y,double w,int color,double a=1){
 CGContextSetRGBStrokeColor(C,(color>>16)/255.,((color>>8)&255)/255.,(color&255)/255.,clip(a));
 CGContextSetLineWidth(C,w);CGContextMoveToPoint(C,x,y);CGContextAddLineToPoint(C,X,Y);CGContextStrokePath(C);}
void begin(double x=0,double y=0,double s=1,double d=0){
 CGContextSaveGState(C);CGContextTranslateCTM(C,x,y);CGContextRotateCTM(C,d);CGContextScaleCTM(C,s,s);}
void end(){CGContextRestoreGState(C);}
const char* faces[]={"PingFangSC-Regular","PingFangSC-Medium","PingFangSC-Semibold","HelveticaNeue-Medium","HelveticaNeue-Bold","Menlo-Regular","Menlo-Bold","HelveticaNeue","AvenirNext-DemiBold","PingFangSC-Light","HelveticaNeue-Light","STSongti-SC-Black","Baskerville-Italic","AvenirNext-Bold","STSongti-SC-Bold"};
map<pair<int,int>,CTFontRef> fonts;
double txt(S str,double x,double y,double z,int f=1,int color=ICE,double align=0,double a=1,double spacing=0){
 if(a<=.0001||str.empty()||z<=0)return 0;
 auto key=make_pair(f,int(round(z*4)));if(!fonts.count(key))fonts[key]=CTFontCreateWithName((__bridge CFStringRef)ns(faces[f]),key.second/4.,NULL);
 auto font=fonts[key]; auto attr=[[NSAttributedString alloc]initWithString:ns(str) attributes:@{(__bridge NSString*)kCTFontAttributeName:(__bridge id)font,(__bridge NSString*)kCTKernAttributeName:@(spacing),(__bridge NSString*)kCTForegroundColorFromContextAttributeName:@YES}];
 auto el=CTLineCreateWithAttributedString((__bridge CFAttributedStringRef)attr);
 double width=CTLineGetTypographicBounds(el,NULL,NULL,NULL)-spacing;
 CGRect r=CTLineGetBoundsWithOptions(el,kCTLineBoundsUseGlyphPathBounds);
 begin(x-align*width,y+CGRectGetMidY(r));CGContextScaleCTM(C,1,-1);CGContextSetTextMatrix(C,CGAffineTransformIdentity);CGContextSetTextPosition(C,0,0);rgb(color,a);CTLineDraw(el,C);end();CFRelease(el);
 return width;
}
void cliprect(double x,double y,double w,double h,double radius=0){
 auto path=CGPathCreateWithRoundedRect(CGRectMake(x,y,w,h),radius,radius,NULL);
 CGContextAddPath(C,path);CGContextClip(C);CGPathRelease(path);}
