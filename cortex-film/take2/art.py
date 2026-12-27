"""Original vector artwork for the editable local poster."""
from random import Random
from math import sin,pi
from pathlib import Path
rnd=Random(72)
r=rnd.uniform
svg=['''<svg viewBox="0 0 1440 810" width="1440" height="810" xmlns="http://www.w3.org/2000/svg">
<defs>
<linearGradient id="sky" x2="0" y2="1"><stop stop-color="#081632"/><stop offset=".48" stop-color="#254866"/><stop offset=".75" stop-color="#df7a72"/><stop offset="1" stop-color="#ffc27e"/></linearGradient>
<linearGradient id="sea" x2="0" y2="1"><stop stop-color="#266380"/><stop offset="1" stop-color="#062036"/></linearGradient>
<linearGradient id="scrim"><stop stop-color="#051831"/><stop offset=".28" stop-color="#081e3b" stop-opacity=".85"/><stop offset=".69" stop-color="#061331" stop-opacity="0"/></linearGradient>
<radialGradient id="light"><stop stop-color="#ffbb65" stop-opacity=".72"/><stop offset="1" stop-color="#fe9358" stop-opacity="0"/></radialGradient>
<filter id="f"><feTurbulence type="fractalNoise" baseFrequency=".60" numOctaves="3" stitchTiles="stitch"/><feColorMatrix type="saturate" values="0"/></filter>
<g id="tree"><path d="M1 0Q-16 -57 0 -105Q-10 -52 10 0" fill="#061831"/><g fill="#061831">''']
def add(x):svg.append(x)
for angle in (0,-32,-59,-95,-134,-161,-187,-212):
 add(f'<path transform="translate(0,-100) rotate({angle})" d="M0 0 Q38 -46 78 7 Q54 -10 46 -5L49 -13L40 -6L31 -9L32 -15L26 -8Z"/>')
add('''</g></g><path id="g" d="M0 0Q17 -4 23 5Q33 -6 48 -5Q31 -2 23 13Q12 1 0 0" fill="#152b44"/></defs>
<rect width="1440" height="558" fill="url(#sky)"/>
<circle cx="1009" cy="452" r="421" fill="url(#light)"/><circle cx="1009" cy="452" r="183" fill="#ffdfa1"/>''')
for i in range(188):
 x=r(0,1440);y=r(10,340);s=r(.3,1.65)
 add(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{s:.2f}" fill="#fff5c3" opacity="{r(.2,.8):.2f}"/>')
for i in range(20):
 x=r(110,1440);y=r(295,523);w=r(52,410);h=r(1,10)
 add(f'<path d="M{x-w:.0f} {y:.0f}q{w*.62:.1f} {-h:.1f} {w:.1f} 0l{w*.17:.1f} 3Z" fill="#fed8b2" opacity="{r(.13,.41):.2f}"/>')
add('''<use href="#g" transform="translate(991 324) rotate(-17) scale(1.2)"/><use href="#g" transform="translate(941 356) rotate(12) scale(.8)"/><use href="#g" transform="translate(1083 297) rotate(-21) scale(.66)"/>
<path d="M-5 390Q347 342 610 482L729 505L773 503L846 535L911 546L1162 551L1256 515L1295 520L1440 460V575H0Z" fill="#6c5870"/>
<path d="M0 460L510 476L593 503L646 489L713 519L777 538L864 551H0Z" fill="#173451"/>
<rect y="550" width="1440" height="260" fill="url(#sea)"/>''')
for i in range(600):
 x=r(0,1440);y=r(551,790);w=r(.7,69)
 add(f'<path d="M{x:.1f} {y:.1f}l{w:.1f} -1" stroke="#90d5d7" opacity="{r(.06,.32):.2f}" stroke-width="{r(.5,2.1):.2f}"/>')
for i in range(289):
 y=r(551,774);x=rnd.gauss(1010,(y-547)*.35+48);w=r(5,97)
 add(f'<path d="M{x-w/2:.1f} {y:.1f}l{w:.1f} -1" stroke="#ffca8d" opacity="{r(.21,.89):.2f}" stroke-width="{r(.4,3.8):.1f}"/>')
add('''<path fill="#13243e" d="M1202 540l93 -39 65 -9 80 -42v120h-292Z"/>
<g transform="translate(1310 512)" fill="#11213b"><path d="M-29 0L-14 -140H15L27 0Z"/><rect x="-24" y="-140" width="48" height="8"/><rect x="-14" y="-166" width="28" height="26" fill="#ffda91"/><path d="M-22 -166L0 -189L24 -166Z"/><path d="M0 -187V-201M-15 -140V-170M15 -140V-170" stroke="#11213b" stroke-width="4"/><path d="M-15 -158L-430 -231L-430 -94L-15 -144Z" fill="#fff8d5" opacity=".17"/></g>
<rect width="1440" height="810" fill="url(#scrim)"/>
<path fill="#06172d" d="M0 525Q435 623 772 653T1440 641V810H0Z"/>
<use href="#tree" transform="translate(1436 687) rotate(-4) scale(2.1)"/>
<g transform="translate(860 582)"><rect x="-4" y="-100" width="219" height="133" fill="#07182d"/><rect x="3" y="-94" width="205" height="119" fill="#ffeac1"/><path d="M1 30V96M210 30V96" stroke="#08182d" stroke-width="9"/><path d="M95 -52L121 -35L95 -18Z" fill="#f3a978"/></g>''')
for j in range(3):
 for i in range(13):
  x=725+47*i+r(-15,15);y=655+j*37+r(-9,9)
  c=['#11213b','#0b1c34','#06172d'][j]
  add(f'<g transform="translate({x:.0f} {y:.0f}) scale({r(.7,1.12):.2f})" fill="{c}"><circle cy="-11" r="11"/><path d="M-25 34Q-26 -3 -12 -3H12Q25 -2 26 34Z"/></g>')
add('''<path d="M702 773L1440 780V810H702Z" fill="#06172d"/>
<rect width="1440" height="810" opacity=".115" filter="url(#f)" style="mix-blend-mode:screen"/></svg>''')
Path(__file__).with_name('sea.svg').write_text(''.join(svg))
