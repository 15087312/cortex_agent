"""Crop reproducible footage and typeset the real prototype test output."""
from pathlib import Path
import shutil
from PIL import Image, ImageDraw, ImageFont, ImageFilter

root=Path(__file__).resolve().parents[1]
work=root/"work/final"
raw=work/"frames"
edit=work/"edit"
edit.mkdir(exist_ok=True)
(edit/"pet").mkdir(exist_ok=True)

def image(source):
    return Image.open(raw/(source+".png")).convert("RGBA")

def crop(src,dst,area=None):
    shot=image(src)
    if area:
        scale_x=shot.width/1344
        scale_y=shot.height/840
        a,b,c,d=area
        shot=shot.crop((round(a*scale_x),round(b*scale_y),round(c*scale_x),round(d*scale_y)))
    shot.save(edit/(dst+".png"))

crop("agent-request","input",(500,701,1325,804))
crop("agent-0402","delegate",(536,478,1313,752))
delegate_path=edit/"delegate.png"
shot=Image.open(delegate_path).convert("RGBA")
bounds=(607,0,1460,39)
shot.paste(shot.crop(bounds).filter(ImageFilter.GaussianBlur(15)),bounds)
shot.save(delegate_path)
crop("agent-final-0038","expert",(498,305,1325,732))
crop("board-wide","board",(490,108,1336,745))
report=image("board-3")
report.crop((0,0,report.width,min(409,report.height))).save(edit/"report.png")
crop("private-wide","private",(950,3,1338,408))
crop("risk-proof-end","risk-final",(515,236,1325,635))
for name in ("code","query"):
    shot=image("role-"+name)
    shot.crop((0,0,shot.width,min(350,shot.height))).save(edit/("role-"+name+".png"))
preview=image("persona-query")
preview.crop((0,0,preview.width,min(348,preview.height))).save(edit/"persona.png")
crop("pet-chat","pet-chat",(289,105,1338,695))
if (raw/"pet-popup.png").exists():
    crop("pet-popup","popup")
crop("drive-running","drive",(228,3,1334,661))
crop("drive-paused","pause",(228,3,1334,661))
crop("memory-wide","memory",(226,0,1333,368))
crop("memory-record","memory-row")
motions=sorted((raw/"pet-motion").glob("*.png")) or sorted((raw/"pet-retake").glob("*.png"))[-230:]
for i in range(216):
    source=motions[min(len(motions)-1,int(i*(len(motions)-1)/215))]
    shutil.copyfile(source,edit/"pet"/f"{i:04}.png")
shutil.copyfile(motions[len(motions)//2],edit/"pet-still.png")

report_text=(root/"export/final/handoff-check.txt").read_text()
assert "# pass 3" in report_text and "# fail 0" in report_text
report_text=report_text.replace(r"\#", "#")
rows=[line[2:] for line in report_text.splitlines() if line.startswith(('# - ', '# ## '))]
shot=Image.new("RGB",(1770,570),"#101722")
draw=ImageDraw.Draw(shot)
font="/System/Library/Fonts/Hiragino Sans GB.ttc"
mono="/System/Library/Fonts/Menlo.ttc"
sans=lambda size:ImageFont.truetype(font,size)
menlo=lambda size:ImageFont.truetype(mono,size)
draw.text((70,52),"DSH / HANDOFF",font=menlo(27),fill="#86b7ff")
draw.text((70,125),"交接单",font=sans(75),fill="#f1f0e8")
draw.line((64,232,1704,232),fill="#415364",width=2)
parts=iter(rows)
assert next(parts)=="## 已完成"
good=next(parts).removeprefix("- ")
assert next(parts)=="## 待核实"
bad=[text.removeprefix("- ") for text in parts]
draw.text((70,273),"已完成",font=sans(37),fill="#86b7ff")
draw.text((70,358),good,font=sans(54),fill="#f1f0e8")
draw.text((670,273),"待核实",font=sans(37),fill="#ffbd73")
for i,text in enumerate(bad):draw.text((670,357+64*i),text,font=sans(39),fill="#f1f0e8")
draw.text((70,502),"node --test handoff.test.mjs     PASS  3 / 3",font=menlo(22),fill="#a9b9cd")
shot.save(edit/"artifact.png")
