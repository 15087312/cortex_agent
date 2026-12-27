from pathlib import Path
import numpy as np
from scipy.io import wavfile
from scipy.ndimage import gaussian_filter1d
import subprocess as sp
W=Path('work/live')
E=Path('export/live')
R=48000
N=96*R
def F(x):return int(round(x*R))
def read(p):
 sr,d=wavfile.read(p)
 return sr,d.astype('float32')/32768
def layer(path):
 sr,x=read(next(Path("audio").glob('music-'+str(path)+'s-*.wav')))
 assert sr==R
 return x
music=layer(96)
fx=layer(18)
mix=np.zeros_like(music)
speech=np.zeros(N,np.float32)
caps=[]
def fade(y,a=.011,b=.021):
 y[:F(a)]*=np.linspace(0,1,F(a))
 y[-F(b):]*=np.linspace(1,0,F(b))
 return y
def speak(src,at,start,end,to,words,sub=None,vol=1):
 sr,x=read(W/'voice'/(src+'.wav'))
 sam=x[round(start*sr):round(end*sr)]
 speed=(end-start)/(to-at)
 args=['ffmpeg','-loglevel','error','-f','f32le','-ar',str(sr),'-ac','1','-i','-','-af','highpass=f=85,atempo=%.6f,acompressor=threshold=0.1:ratio=2:attack=7:release=100'%speed,'-ar',str(R),'-f','f32le','-']
 y=np.frombuffer(sp.check_output(args,input=sam.tobytes()),np.float32).copy()
 fade(y)
 y*=.148*vol/(np.mean(y*y)**.5)
 speech[F(at):F(at)+len(y)]+=y
 if sub is None:sub=(at+.015,to-.045)
 caps.append((*sub,words))
 if speed>1.31 or speed<.89:print(src,round(at,2),round(speed,3))
s=speak
s('altwish',.22,.095,2.77,2.94,'周六，想在海边放场露天电影')
s('altwish',3,3,4.87,4.95,'预算三千，够吗？')
s('opening',5.04,.26,3.01,7.77,'这，就是你要写的全部提示词')
s('opening',7.99,3.53,6.42,10.68,'在 Agent 模式里，一次许愿')
s('opening',10.73,6.53,9.42,13.43,'剩下的，让 AI 管理 AI')
s('opening',13.59,9.9,12.25,15.77,'总指挥把任务拆开')
s('opening',15.85,12.70,16.58,19.36,'找场地、查设备、算预算，分头去做')
s('recall',19.48,.57,2.66,21.36,'八天前，你提过一次')
s('recall',21.42,2.89,4.61,23,'社团有台投影仪')
s('recall',23.12,4.98,8.43,26.24,'有了长期记忆，换个会话，它也记得')
s('recall',26.33,8.57,12.74,30,'所以这张预算表里，投影仪，零元')
s('recall',30.04,12.79,15.29,32.27,'还能留出六百块应急')
s('altwish',32.65,5.08,7.33,34.92,'那，万一下雨呢？')
s('talk',35.07,.42,3.24,37.58,'想让它们像同事一样商量？')
s('talk',37.66,3.42,5.46,39.58,'试试 Risk 模式')
s('talk',39.73,5.72,9.66,43.53,'不同模型可以在公共聊天板上直接争论')
s('talk',43.81,10.24,13.02,46.24,'场地策划说，加个雨棚')
s('talk',46.45,13.42,16.61,49.29,'预算审核一算，还差两百')
s('chat',49.48,1.18,3.78,51.83,'它们还能一对一私聊',vol=.91)
s('dmsoft',51.94,3.5,6.65,54.64,'你看，报价单最后一行写着')
s('dmsoft',54.72,6.88,8.87,56.54,'雨棚自带音响')
s('dmsoft',56.64,8.94,11.98,59.42,'省下这笔租金，正好三千')
s('roles',59.6,.72,2.69,61.34,'通过提示词编排')
s('roles',61.36,2.9,4.98,63.22,'你可以让一个大胆提案')
s('roles',63.28,5.24,7.8,65.59,'让另一个专挑漏洞')
s('friend',65.7,.32,3.08,68.12,'桌宠还能主动查看本地文件')
s('friend',68.14,3.39,4.77,69.43,'弹窗提醒你')
s('pet',69.5,.18,1.7,70.78,'哎，先别发！')
s('pet',70.79,1.76,5.2,73.87,'我看了场地回信，七点才能进场')
s('friend',73.91,5.06,6.88,75.44,'它能自己做动作')
s('friend',75.46,6.99,9.02,77.13,'在会话里发表情包')
s('friend',77.14,9.17,11.4,78.99,'甚至发来一条语音')
s('voice',78.94,0,5.28,83.62,'还得留时间搭幕布呀',(79.17,81.56))
caps.append((81.57,83.46,'八点开场，怎么样？'))
s('altwish',83.56,7.43,11.26,86.96,'好啊，帮我把海报上的开场时间改到八点')
s('gosoft',87,0.72,2.65,88.62,'有了桌面操作')
s('gosoft',88.66,2.73,6.91,92.03,'你说一句话，它就能帮你点选、输入')
s('gosoft',92.04,6.97,8.59,93.39,'把海报改好')
s('end',93.62,.39,1.88,95.20,'Cortex Agent')
def sound(at,start,end,vol):
 a=fx[F(start):F(end)].copy()
 for v in a.T:fade(v,.009,.023)
 mix[F(at):F(at)+len(a)]+=a*vol
sound(2.5,4,4.88,.5)
sound(7.74,4,4.97,.45)
sound(13.45,4,4.99,.43)
sound(23.05,10.49,10.8,.56)
sound(32.4,10.95,11.27,.55)
sound(37.72,10.49,10.8,.57)
sound(39.56,4,4.98,.39)
sound(43.93,10.51,10.82,.47)
sound(46.43,10.85,11.1,.42)
sound(49.36,4,4.86,.39)
sound(52.47,10.51,10.8,.44)
sound(54.59,10.85,11.11,.45)
sound(59.45,4,4.96,.4)
sound(68.05,12.07,13.69,.55)
sound(76.09,10.51,10.79,.51)
sound(78.89,10.84,11.07,.63)
sound(86.66,10.52,10.8,.65)
sound(89.11,10.52,10.8,.65)
sound(89.78,10.85,11.1,.52)
sound(90.02,10.52,10.8,.45)
sound(93.26,12.13,13.66,.47)
# Slow gain control keeps dialogue up front without pumping at word boundaries.
pwr=np.sqrt((music.reshape(-1,480,2)**2).mean((1,2)))
bed=gaussian_filter1d(pwr,44)
gain=np.minimum(.89,.040/np.maximum(bed,.002))
duck=gaussian_filter1d(np.minimum(1, np.sqrt(np.mean(speech.reshape(-1,480)**2,axis=1))*40),12)
mix+=music*np.repeat(gain*(1-.35*duck),480)[:,None]
mix+=speech[:,None]*.93
mix[-F(.47):]*=np.linspace(1,0,F(.47))[:,None]
hot=np.abs(mix)>.73
mix[hot]=np.sign(mix[hot])*(.73+.19*np.tanh((np.abs(mix[hot])-.73)/.19))
wavfile.write(W/'mix.wav',R,(mix*31500).astype(np.int16))
def tm(t):
 m,rest=divmod(round(t*1000),60000);s,ms=divmod(rest,1000)
 return f'00:{m:02}:{s:02},{ms:03}'
(E/'Cortex.zh.srt').write_text(''.join(f'{i}\n{tm(a)} --> {tm(b)}\n{txt}\n\n' for i,(a,b,txt) in enumerate(caps,1)))
(W/'sub.inc').write_text(''.join(f'{{{a:.3f},{b:.3f},"{txt}"}},\n' for a,b,txt in caps))
