# -*- coding: utf-8 -*-
"""把肤色候选排成带编号的联络表，供人工（看图）复核。

用法：python tools/skin_sheets.py [--min 0.15] [--per 30] [--out DIR]
输出：DIR\sheet_01.png ...，每格左上角标着它在 skin_scan.json 里的序号。
复核完把要打标的序号记下来，交给 tools/apply_tags.py。
"""
import hashlib
import json
import os
import sys

from PIL import Image, ImageDraw, ImageFont

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "..", "run", "data")
THUMBS = os.path.join(DATA, "thumbs")
SCAN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "skin_scan.json")
COLS, ROWS, CELL = 6, 5, 180


def main():
    mn, per, out_dir = 0.15, COLS * ROWS, os.path.join(os.environ["TEMP"], "skinsheets")
    a = sys.argv[1:]
    for i, x in enumerate(a):
        if x == "--min":
            mn = float(a[i + 1])
        elif x == "--out":
            out_dir = a[i + 1]
    os.makedirs(out_dir, exist_ok=True)
    data = json.load(open(SCAN, encoding="utf-8"))
    cand = [(i, d) for i, d in enumerate(data) if max(d["ratio"], d["center"]) >= mn]
    print("候选", len(cand), "张，每张表", per)
    try:
        font = ImageFont.truetype(r"C:\Windows\Fonts\consola.ttf", 20)
    except Exception:
        font = ImageFont.load_default()
    n = 0
    for s in range(0, len(cand), per):
        chunk = cand[s:s + per]
        sheet = Image.new("RGB", (COLS * CELL, ROWS * CELL), (24, 24, 24))
        dr = ImageDraw.Draw(sheet)
        for k, (idx, d) in enumerate(chunk):
            tp = os.path.join(THUMBS, d["fid"] + ".jpg")
            try:
                im = Image.open(tp)
                im.load()
                im = im.convert("RGB")
            except Exception:
                continue
            w, h = im.size
            side = min(w, h)
            im = im.crop(((w - side) // 2, (h - side) // 2, (w + side) // 2, (h + side) // 2))
            im = im.resize((CELL, CELL), Image.LANCZOS)
            x, y = (k % COLS) * CELL, (k // COLS) * CELL
            sheet.paste(im, (x, y))
            txt = str(idx) + (" V" if d["video"] else "")
            dr.rectangle([x, y, x + 8 + 11 * len(txt), y + 24], fill=(0, 0, 0))
            dr.text((x + 4, y + 2), txt, fill=(0, 255, 120), font=font)
        n += 1
        p = os.path.join(out_dir, "sheet_%02d.png" % n)
        sheet.save(p)
        print(p, len(chunk))
    json.dump([{"idx": i, "path": d["path"], "ratio": d["ratio"], "video": d["video"]} for i, d in cand],
              open(os.path.join(out_dir, "cand.json"), "w", encoding="utf-8"), ensure_ascii=False)
    print("sheets ->", out_dir)


if __name__ == "__main__":
    main()
