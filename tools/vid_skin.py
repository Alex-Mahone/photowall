# -*- coding: utf-8 -*-
"""视频多帧肤色采样：一帧不可靠（片头/字幕帧可能完全没皮肤），取多帧最大值。

用 run\\ffmpeg.exe 在 5 个时间点各抽一帧（160px 短边），逐帧算肤色占比，
取 max / 中位。用来把「片中有大面积裸肤」的视频挑出来复核。

用法：python tools/vid_skin.py [--limit N] [--out FILE] [--paths FILE]
"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile

import numpy as np
from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "..", "run", "data")
DB = os.path.join(DATA, "tags.db")
FFMPEG = os.path.join(ROOT, "..", "run", "ffmpeg.exe")
VMETA = os.path.join(DATA, "videometa.json")
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vid_skin.json")
VIDEO_EXT = {".mov", ".mp4", ".m4v", ".avi", ".mts", ".mkv", ".wmv"}
POINTS = (0.12, 0.3, 0.5, 0.7, 0.88)


def fid(path):
    return hashlib.sha1(path.encode("utf-8")).hexdigest()[:16]


def skin_ratio(img):
    im = img.convert("RGB")
    w, h = im.size
    if w < 16 or h < 16:
        return 0.0
    hsv = np.asarray(im.convert("HSV"), dtype=np.uint8).astype(np.float32)
    H = hsv[..., 0] * (360.0 / 256.0)
    S = hsv[..., 1] / 255.0
    V = hsv[..., 2] / 255.0
    m = (H <= 25) & (S >= 0.16) & (S <= 0.72) & (V >= 0.22)
    hh, ww = m.shape[0] // 8 * 8, m.shape[1] // 8 * 8
    if hh < 24 or ww < 24:
        return float(m.mean())
    small = m[:hh, :ww].reshape(hh // 8, 8, ww // 8, 8).mean(axis=(1, 3)) > 0.55
    er = small.copy()
    er[1:-1, 1:-1] = (small[1:-1, 1:-1] & small[:-2, 1:-1] & small[2:, 1:-1]
                      & small[1:-1, :-2] & small[1:-1, 2:])
    return float(np.repeat(np.repeat(er, 8, axis=0), 8, axis=1).mean())


def frames(path, dur):
    tmp = tempfile.mkdtemp(prefix="vs_")
    vals = []
    for i, t in enumerate(POINTS):
        dst = os.path.join(tmp, "f%d.jpg" % i)
        cmd = [FFMPEG, "-v", "error", "-ss", "%.2f" % max(0.0, dur * t), "-i", path,
               "-frames:v", "1", "-vf", "scale=160:-2", "-y", dst]
        try:
            subprocess.run(cmd, timeout=40, creationflags=0x08000000,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            continue
        if os.path.isfile(dst):
            try:
                im = Image.open(dst)
                im.load()
                vals.append(skin_ratio(im))
            except Exception:
                pass
    return vals


def main():
    limit = None
    paths_file = None
    a = sys.argv[1:]
    for i, x in enumerate(a):
        if x == "--limit":
            limit = int(a[i + 1])
        elif x == "--paths":
            paths_file = a[i + 1]
        elif x == "--out":
            global OUT
            OUT = a[i + 1]
    vmeta = json.load(open(VMETA, encoding="utf-8")) if os.path.isfile(VMETA) else {}
    if paths_file:
        paths = json.load(open(paths_file, encoding="utf-8"))
    else:
        import sqlite3
        con = sqlite3.connect(DB)
        paths = [p for (p,) in con.execute("select path from ident")]
        con.close()
        paths = [p for p in paths if os.path.splitext(p)[1].lower() in VIDEO_EXT]
    if limit:
        paths = paths[:limit]
    print("视频", len(paths), flush=True)
    out = []
    for i, p in enumerate(paths):
        if not os.path.isfile(p):
            continue
        dur = (vmeta.get(fid(p)) or {}).get("dur") or 8.0
        vals = frames(p, float(dur))
        if not vals:
            continue
        out.append({"path": p, "fid": fid(p), "max": round(max(vals), 4),
                    "mean": round(sum(vals) / len(vals), 4), "n": len(vals)})
        if (i + 1) % 25 == 0:
            print("  处理", i + 1, "/", len(paths), flush=True)
    out.sort(key=lambda d: -d["max"])
    json.dump(out, open(OUT, "w", encoding="utf-8"), ensure_ascii=False)
    print("完成", len(out), "->", OUT)
    for t in (0.5, 0.4, 0.35, 0.3, 0.25, 0.2):
        print("max>=%.2f  %d" % (t, sum(1 for d in out if d["max"] >= t)))


if __name__ == "__main__":
    main()
