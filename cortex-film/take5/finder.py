import ApplicationServices as A, Quartz as Q,AppKit as K
from pathlib import Path
import sys,time
def get(obj,k):
 return A.AXUIElementCopyAttributeValue(obj,'AX'+k,None)[1] if obj else None
def app(b):
 apps=K.NSRunningApplication.runningApplicationsWithBundleIdentifier_(b)
 return A.AXUIElementCreateApplication(apps[0].processIdentifier()) if apps else None
def top(ap):return get(ap,'FocusedWindow')
def put(w,p,v):return A.AXUIElementSetAttributeValue(w,'AX'+p,v)
def place(w,x,y,width,height):
 put(w,'Position',A.AXValueCreate(A.kAXValueCGPointType,(x,y)))
 put(w,'Size',A.AXValueCreate(A.kAXValueCGSizeType,(width,height)))
def coords(w):
 return tuple(round(a) for k,t in [('Position',1),('Size',2)] for a in A.AXValueGetValue(get(w,k),t,None)[1])
def targets():
 return [q for q in Q.CGWindowListCopyWindowInfo(Q.kCGWindowListOptionOnScreenOnly|Q.kCGWindowListExcludeDesktopElements,0) if q.get('kCGWindowName') in ('项目文件','DSH插件','白鹿清单','白鹿清单.rtf')]
def find(w,depth=0):
 if not w or depth>13:return
 v=get(w,'Title') or get(w,'Value') or get(w,'Description') or ''
 if isinstance(v,str) and any(s in v for s in ['DSH插件','白鹿清单','项目文件']):
  print(depth,get(w,'Role'),v[:30],coords(w))
 for c in get(w,'Children') or []:find(c,depth+1)
if __name__=='__main__':
 ap=app('com.apple.finder')
 w=top(ap)
 if get(w,'Title') in ('项目文件','DSH插件'):
  if 'setup' in sys.argv:place(w,120,158,1050,642);time.sleep(.35)
  print(get(w,'Title'),coords(w))
  find(w)
 for q in targets():print(q['kCGWindowNumber'],q['kCGWindowName'],q['kCGWindowBounds'])
