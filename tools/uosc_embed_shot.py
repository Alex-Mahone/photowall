# -*- coding: utf-8 -*-
"""用一个 tkinter 壳模拟 PhotoWall 的原生面板，把 mpv --wid 嵌进去，
   截图确认 uosc 皮肤在「嵌入子窗口」这种形态下能正常绘制。"""
import os
import subprocess
import sys
import time
import tkinter as tk

from PIL import ImageGrab

ROOT = r"C:\Users\Jeff\Code\projects\photowall"
MPV = os.path.join(ROOT, "app", "mpv", "mpv.exe")
CFG = os.path.join(ROOT, "app", "mpv", "portable_config")
SRC = sys.argv[1] if len(sys.argv) > 1 else r"C:\Users\Jeff\Code\_run\PhotoWall\vidcache\093866bc984d64d2.mp4"
OUT = sys.argv[2] if len(sys.argv) > 2 else os.path.join(ROOT, "build", "uosc", "embed.png")
W, H = 1200, 640

root = tk.Tk()
root.geometry("%dx%d+120+120" % (W, H + 8))
root.attributes("-topmost", True)
root.configure(bg="#1a1a1a")
root.overrideredirect(False)
holder = tk.Frame(root, bg="black", width=W, height=H)
holder.pack(fill="both", expand=True)
root.update()
root.update_idletasks()
hwnd = int(holder.winfo_id())
print("panel hwnd", hwnd)

cmd = [MPV, "--config-dir=" + CFG, "--force-window=yes", "--keep-open=yes",
       "--hwdec=auto-safe", "--vo=gpu", "--tone-mapping=bt.2390",
       "--hdr-compute-peak=yes", "--keepaspect=no", "--volume=0",
       "--wid=%d" % hwnd, "--", SRC]
proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

for _ in range(40):
    root.update()
    time.sleep(0.1)

x, y = root.winfo_rootx(), root.winfo_rooty()
# 鼠标移到画面里，让 uosc 的 proximity 把控件淡入
root.event_generate("<Motion>", x=W // 2, y=H // 2, warp=True)
for _ in range(25):
    root.update()
    time.sleep(0.05)

img = ImageGrab.grab(bbox=(x, y, x + W, y + H))
img.save(OUT)
print("shot", OUT, img.size)

proc.terminate()
try:
    proc.wait(timeout=5)
except Exception:
    proc.kill()
root.destroy()
