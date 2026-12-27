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
#include <deque>
constexpr int WHITE=0xffffff;
map<S,CGImageRef> images;
deque<S> fifo;
CGImageRef photo(S k){
 if(images.count(k))return images.at(k);
 auto path=ns("work/code/frames/"+k+".png");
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
