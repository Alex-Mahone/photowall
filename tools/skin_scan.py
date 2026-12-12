# -*- coding: utf-8 -*-
"""肤色候选初筛（用于 NSFW 人工复核，不做自动判定）。

第一版只用 YCbCr 区间，结果米色纸面、米墙、木头全被算成皮肤（占比 1.0），
所以加一层 HSV 约束把「暖色但不是皮肤」的东西排掉：
  色相 H ∈ [0,25]   —— 皮肤偏红黄，米白/木色多在 30-45
  饱和 S ∈ [0.16,0.72] —— 纸面/白墙饱和太低，纯色橙又太高
  明度 V ∈ [0.22,1.0]
并且要求连通性：把 mask 下采样到 1/8 后做 3x3 腐蚀，只留成片的区域，
碎点（噪点、暖色小物件）不算。

输出 skin_scan.json：[{path, fid, ratio, center, video}]
"""
import hashlib
import json
import os
import sqlite3
import sys

import numpy as np
from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "..", "run", "data")
DB = os.path.join(DATA, "tags.db")
THUMBS = os.path.join(DATA, "thumbs")
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "skin_scan.json")
VIDEO_EXT = {".mov", ".mp4", ".m4v", ".avi", ".mts", ".mkv", ".wmv"}


def fid(path):
    return hashlib.sha1(path.encode("utf-8")).hexdigest()[:16]


def skin_ratio(img):
    im = img.convert("RGB")
    w, h = im.size
    if w < 16 or h < 16:
        return 0.0, 0.0
    hsv = np.asarray(im.convert("HSV"), dtype=np.uint8).astype(np.float32)
    H = hsv[..., 0] * (360.0 / 256.0)          # PIL 的 H 是 0-255
    S = hsv[..., 1] / 255.0
    V = hsv[..., 2] / 255.0
    m = (H <= 25) & (S >= 0.16) & (S <= 0.72) & (V >= 0.22)
    # 下采样 8 倍做腐蚀：碎点不算皮肤
    hh, ww = m.shape[0] // 8 * 8, m.shape[1] // 8 * 8
    if hh < 24 or ww < 24:
        return float(m.mean()), float(m.mean())
    small = m[:hh, :ww].reshape(hh // 8, 8, ww // 8, 8).mean(axis=(1, 3)) > 0.55
    er = small.copy()
    er[1:-1, 1:-1] = (small[1:-1, 1:-1] & small[:-2, 1:-1] & small[2:, 1:-1]
                      & small[1:-1, :-2] & small[1:-1, 2:])
    up = np.repeat(np.repeat(er, 8, axis=0), 8, axis=1)
    whole = float(up.mean())
    y0, y1 = int(up.shape[0] * 0.2), int(up.shape[0] * 0.8)
    x0, x1 = int(up.shape[1] * 0.2), int(up.shape[1] * 0.8)
    return whole, float(up[y0:y1, x0:x1].mean())


def main():
    con = sqlite3.connect(DB)
    paths = [p for (p,) in con.execute("select path from ident")]
    con.close()
    out, n = [], 0
    for p in paths:
        tp = os.path.join(THUMBS, fid(p) + ".jpg")
        if not os.path.isfile(tp):
            continue
        try:
            img = Image.open(tp)
            img.load()
            whole, c = skin_ratio(img)
        except Exception:
            continue
        out.append({"path": p, "fid": fid(p), "ratio": round(whole, 4), "center": round(c, 4),
                    "video": os.path.splitext(p)[1].lower() in VIDEO_EXT})
        n += 1
        if n % 3000 == 0:
            print("扫了", n, flush=True)
    out.sort(key=lambda d: -max(d["ratio"], d["center"]))
    json.dump(out, open(OUT, "w", encoding="utf-8"), ensure_ascii=False)
    print("总", len(out), "->", OUT)
    for t in (0.5, 0.4, 0.35, 0.3, 0.25, 0.2, 0.15, 0.1):
        print(">=%.2f  全部 %d  视频 %d" % (t, sum(1 for d in out if d["ratio"] >= t),
                                       sum(1 for d in out if d["ratio"] >= t and d["video"])))


if __name__ == "__main__":
    main()
