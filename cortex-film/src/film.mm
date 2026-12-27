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
const char* faces[]={"PingFangSC-Regular","PingFangSC-Medium","PingFangSC-Semibold","HelveticaNeue-Medium","HelveticaNeue-Bold","Menlo-Regular","Menlo-Bold","HelveticaNeue","AvenirNext-DemiBold","PingFangSC-Light","HelveticaNeue-Light"};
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
CGImageRef loadImage(S file){NSURL* u=[NSURL fileURLWithPath:ns("assets/"+file+".png")];auto source=CGImageSourceCreateWithURL((__bridge CFURLRef)u,NULL);auto pic=CGImageSourceCreateImageAtIndex(source,0,NULL);CFRelease(source);return pic;}
CGImageRef pic[22];
void drawImage(int k,double x,double y,double width,double a=1){
 double h=width*CGImageGetHeight(pic[k])/CGImageGetWidth(pic[k]);
 begin(x,y+h);CGContextScaleCTM(C,1,-1);CGContextSetAlpha(C,clip(a));CGContextDrawImage(C,CGRectMake(0,0,width,h),pic[k]);end();}
#include "type.h"
#include "portrait.h"
#include "core.h"
#include "product.h"
id<MTLDevice> device;
id<MTLTexture> tex(MTLPixelFormat fmt,int w,int h){
 auto d=[MTLTextureDescriptor texture2DDescriptorWithPixelFormat:fmt width:w height:h mipmapped:NO];d.usage=MTLTextureUsageShaderRead|MTLTextureUsageShaderWrite;d.storageMode=MTLStorageModeShared;return[device newTextureWithDescriptor:d];}
struct Params{int w,h;float time,aa;float values[20];};
int main(int argc,char**argv){@autoreleasepool{
 device=MTLCreateSystemDefaultDevice();auto queue=[device newCommandQueue];NSError *err=nil;
 auto source=[NSString stringWithContentsOfFile:@"src/stage.metal" encoding:NSUTF8StringEncoding error:&err];
 auto lib=[device newLibraryWithSource:source options:nil error:&err];if(!lib){fprintf(stderr,"%s\n",err.localizedDescription.UTF8String);return 1;}
 auto pipeline=[&](NSString *s){id<MTLComputePipelineState> ps=[device newComputePipelineStateWithFunction:[lib newFunctionWithName:s] error:&err];if(!ps){fprintf(stderr,"%s\n",err.localizedDescription.UTF8String);exit(1);}return ps;};
 auto stage=pipeline(@"photograph"),down=pipeline(@"shrink"),grade=pipeline(@"finish");
 bool product=getenv("CORTEX_PRODUCT_CUT")!=nullptr;
 bool core=getenv("CORTEX_CORE_CUT")!=nullptr;
 bool portrait=atoi(argv[1])<0; W=abs(atoi(argv[1]));H=portrait?W*16/9:W*9/16;scale=portrait?W/1080.:W/1920.;
 int n=atoi(argv[2]),first=atoi(argv[3]),stop=atoi(argv[4]);int aa=atoi(argv[5]);bool still=argc>6;int chunk=W*H*4;
 auto hdr=tex(MTLPixelFormatRGBA16Float,W,H),outp=tex(MTLPixelFormatRGBA8Unorm,W,H);
 auto sm=tex(MTLPixelFormatRGBA16Float,W/4,H/4),light=tex(MTLPixelFormatRGBA16Float,W/4,H/4),full=tex(MTLPixelFormatRGBA16Float,W/4,H/4);
 auto logo=tex(MTLPixelFormatRGBA8Unorm,1024,1024);
 auto blur=[[MPSImageGaussianBlur alloc]initWithDevice:device sigma:3.2*scale];auto bloom=[[MPSImageGaussianBlur alloc]initWithDevice:device sigma:18*scale];
 space=CGColorSpaceCreateDeviceRGB();pic[0]=loadImage("icon");if(product)Product::load();pic[1]=loadImage("in");pic[2]=loadImage("out");for(int k=0;k<18;k++)pic[3+k]=loadImage("type"+to_string(k));
 auto buff=[device newBufferWithLength:MAX(chunk,4194304) options:MTLResourceStorageModeShared];
 const int flag=kCGImageAlphaPremultipliedLast|kCGBitmapByteOrder32Big;
 C=CGBitmapContextCreate(buff.contents,1024,1024,8,4096,space,flag);CGContextDrawImage(C,CGRectMake(0,0,1024,1024),pic[0]);CGContextRelease(C);
 [logo replaceRegion:MTLRegionMake2D(0,0,1024,1024) mipmapLevel:0 withBytes:buff.contents bytesPerRow:4096];
 auto overlay=tex(MTLPixelFormatRGBA8Unorm,W,H);
 C=CGBitmapContextCreate(buff.contents,W,H,8,W*4,space,flag);CGContextTranslateCTM(C,0,H);CGContextScaleCTM(C,scale,-scale);
 CGContextSetInterpolationQuality(C,kCGInterpolationHigh);CGContextSetShouldAntialias(C,true);
 vector<float> keys(n*89*20,0.f);FILE* file=fopen("work/keys.bin","rb");if(file){auto sz=fread(keys.data(),4,keys.size(),file);fclose(file);}
 auto start=CFAbsoluteTimeGetCurrent();
 for(int i=first;i<stop;i++)@autoreleasepool{
 T=still?atof(argv[i-first+6]):double(i)/n;
 if(portrait&&!core&&!product) T=T<12?T:(T<16?T+4.:T+20.);
 Params p={W,H,float(T),float(aa)};for(int j=0;j<20;j++)U[j]=p.values[j]=keys[int(round(T*n))*20+j];
 p.values[19]=product?2.f:(core?1.f:0.f);
 CGContextClearRect(C,CGRectMake(0,0,1920,1920));
 if(product)Product::draw();else if(core)CoreCut::draw(portrait);else if(portrait)verticalType();else typography();
 [overlay replaceRegion:MTLRegionMake2D(0,0,W,H) mipmapLevel:0 withBytes:buff.contents bytesPerRow:W*4];
 auto cb=[queue commandBuffer];
 auto compute=[&](id<MTLComputePipelineState> pass,NSArray<id<MTLTexture>>* textures,int w,int h){
   id<MTLComputeCommandEncoder> enc=[cb computeCommandEncoder];[enc setComputePipelineState:pass];[enc setBytes:&p length:sizeof(p) atIndex:0];int k=0;
   for(id<MTLTexture> tx in textures)[enc setTexture:tx atIndex:k++];[enc dispatchThreads:MTLSizeMake(w,h,1) threadsPerThreadgroup:MTLSizeMake(16,16,1)];[enc endEncoding];};
 compute(stage,@[hdr,logo],W,H);compute(down,@[hdr,sm],W/4,H/4);
 [blur encodeToCommandBuffer:cb sourceTexture:sm destinationTexture:light];[bloom encodeToCommandBuffer:cb sourceTexture:light destinationTexture:full];
 compute(grade,@[hdr,overlay,light,full,outp],W,H);
 [cb commit];[cb waitUntilCompleted];if(cb.error!=nil){fprintf(stderr,"%s\n",cb.error.localizedDescription.UTF8String);return 1;}
 [outp getBytes:buff.contents bytesPerRow:W*4 fromRegion:MTLRegionMake2D(0,0,W,H) mipmapLevel:0];
 if(still){auto image=CGBitmapContextCreateImage(C);auto url=[NSURL fileURLWithPath:[NSString stringWithFormat:product?@"work/product/f%05d.png":core?(portrait?@"work/core/v%05d.png":@"work/core/f%05d.png"):(portrait?@"work/v%05d.png":@"work/f%05d.png"),int(round(T*100))]];auto dest=CGImageDestinationCreateWithURL((__bridge CFURLRef)url,CFSTR("public.png"),1,NULL);CGImageDestinationAddImage(dest,image,NULL);CGImageDestinationFinalize(dest);CFRelease(dest);CGImageRelease(image);}
 else if(fwrite(buff.contents,1,chunk,stdout)!=chunk)return 2;
 if(i%30==0||i==stop-1)fprintf(stderr,"Frame %d / %d  %.2f sec\n",i+1,stop,CFAbsoluteTimeGetCurrent()-start);
 }
}}
