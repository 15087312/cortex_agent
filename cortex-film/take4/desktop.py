"""Capture the actual Live2D Qt WebEngine surface in a private filming profile."""
from pathlib import Path
import os
import sys

root = Path(__file__).resolve().parents[1]/"work/final"
Path.home = classmethod(lambda cls: cls(root/"profile"))
os.chdir(root/"service")
sys.path[:0]=[str(root/"service"),str(root/"service/frontend")]
os.environ["CORTEX_PET_NO_WATCHDOG"]="1"
from pet_launch import QApplication, create_pet_widget
from PyQt6.QtCore import QTimer
app=QApplication(sys.argv)
app.setApplicationName("Cortex Pet")
app.setQuitOnLastWindowClosed(False)
pet=create_pet_widget()
dest=root/"frames"/os.environ.get("CORTEX_FILM_PET_SLOT","pet-retake")
dest.mkdir(exist_ok=True)
counter=0
def capture():
    global counter
    if not (root/"pet.capture").exists(): return
    shot=pet.view.grab()
    if not shot.isNull():
        shot.save(str(dest / f"{counter:06}.png"))
        counter+=1
    if getattr(pet, "_bubble", None) is not None and pet._bubble.isVisible():
        pet._bubble.grab().save(str(root/"frames/pet-popup.png"))
    if counter >= 300: app.quit()
timer=QTimer()
timer.timeout.connect(capture)
timer.start(67)
pet.view.page().loadFinished.connect(lambda ok: print("Live2D page loaded",ok,flush=True))
app.exec()
