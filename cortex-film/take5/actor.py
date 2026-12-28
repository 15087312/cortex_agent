from pathlib import Path
import time,os,sys,json,threading
from memclient import api
cut=Path(__file__).resolve().parents[1]
root=cut/'work/recall'
dest=cut/'work/iris/actor'
dest.mkdir(exist_ok=True)
Path.home=classmethod(lambda cls:cls(root/'profile'))
os.chdir(root/'service')
sys.path[:0]=[str(root/'service'),str(root/'service/frontend')]
os.environ['CORTEX_PET_NO_WATCHDOG']='1'
from pet_launch import QApplication,create_pet_widget
from PyQt6.QtCore import QTimer,Qt
app=QApplication(sys.argv)
app.setQuitOnLastWindowClosed(False)
pet=create_pet_widget()
pet.move(1090,520)
clock=0
n=0
def send(t,path,data):
 time.sleep(max(0,clock+t-time.monotonic()))
 print(path,api("POST","/stream/pet/"+path,json=data).get('success'),flush=True)
def direct():
 send(1,'popup',dict(text='昨天那份交接单，还有一项没确认。要打开看看吗？',duration_ms=5300))
 send(1.1,'action',dict(action='expression',expression='thinking',duration_ms=1900))
 send(10.3,'action',dict(action='expression',expression='happy',duration_ms=2100))
 send(10.4,'popup',dict(text='好，我帮你找。',duration_ms=3300))
def frame():
 global n
 t=time.monotonic()-clock
 img=pet.view.grab()
 if not img.isNull():img.save(str(dest/f'{n:04d}.png'))
 if getattr(pet,'_bubble',None) and pet._bubble.isVisible() and n%6==0:
  pet._bubble.grab().save(str(dest/('ask.png' if t<8 else 'ok.png')))
 print(n,round(t,4))
 n+=1
 if t>15:app.quit()
def start():
 global clock
 clock=time.monotonic()
 threading.Thread(target=direct,daemon=True).start()
 timer.start(33)
timer=QTimer()
timer.setTimerType(Qt.TimerType.PreciseTimer)
timer.timeout.connect(frame)
pet.view.page().loadFinished.connect(lambda ok:print('loaded',ok))
QTimer.singleShot(4000,start)
app.exec()
