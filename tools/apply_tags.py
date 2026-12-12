# -*- coding: utf-8 -*-
"""给图库批量打「能算出来的」标签，并给露肤/疑似成人内容打复核标签。

原则：只写有客观依据的标签，不猜内容。
  结构类  视频 / 动图 / RAW / 手机 / 平板 / 相机 / 黑白 / 长图 / 截图
  内容类  NSFW（多帧肤色比很高）/ 待复核（肤色比中等，需要人眼过一遍）

肤色比只是筛子，不是判定：本机没有 NSFW 模型，也没有外网装模型，
所以中等分的一律进「待复核」，由人（或看图确认）再决定，不直接扣 NSFW 帽子。

用法：python tools/apply_tags.py [--dry]
"""
import hashlib
import json
import os
import sqlite3
import sys
from datetime import datetime

import numpy as np
from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "..", "run", "data")
DB = os.path.join(DATA, "tags.db")
THUMBS = os.path.join(DATA, "thumbs")
DEV = os.path.join(DATA, "devices.json")
DIMS = os.path.join(DATA, "origdims.json")
SKIN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "skin_scan.json")
VS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vid_skin.json")

VIDEO_EXT = {".mov", ".mp4", ".m4v", ".avi", ".mts", ".mkv", ".wmv"}
RAW_EXT = {".arw", ".cr2", ".nef", ".dng", ".raf", ".orf"}
PHONE = ("iphone", "huawei", "honor", "xiaomi", "redmi", "oppo", "vivo", "oneplus", "meizu",
         "samsung", "sm-", "pixel", "realme", "nokia", "motorola")
TABLET = ("ipad", "matepad", "tab")
CAMERA = ("sony", "canon", "nikon", "fujifilm", "panasonic", "olympus", "leica", "ricoh",
          "hasselblad", "dji", "gopro", "insta360")
# 常见手机/平板截屏分辨率（竖着存横着存都列一遍）
SHOT_DIMS = {(750, 1334), (1334, 750), (1080, 1920), (1920, 1080), (1125, 2436), (2436, 1125),
             (1170, 2532), (2532, 1170), (1242, 2688), (2688, 1242), (1284, 2778), (2778, 1284),
             (1290, 2796), (2796, 1290), (1179, 2556), (2556, 1179), (1488, 2266), (2266, 1488),
             (1668, 2388), (2388, 1668), (2048, 1536), (1536, 2048), (1620, 2160), (2160, 1620),
             (1440, 2560), (2560, 1440), (1440, 3120), (3120, 1440), (1600, 2560), (2560, 1600),
             (1080, 2400), (2400, 1080), (1080, 2340), (2340, 1080), (1220, 2712), (2712, 1220)}

NSFW_MIN = 0.22        # 视频多帧最大肤色比>=此值：标 NSFW（对照样本：14 条成人视频命中 3，38 条普通视频 0 误报）
REVIEW_VID = 0.15      # 视频：中等分进「待复核」
REVIEW_PIC = 2.0       # 照片不做自动判定：单帧肤色比在照片上几乎无区分度（橙色衣服 0.76、猫 0.76、米色纸面 1.0）
PHOTO_REVIEW = False   # 需要时改成 True，用 REVIEW_PIC 收「待复核」


def fid(p):
    return hashlib.sha1(p.encode("utf-8")).hexdigest()[:16]


def is_gray(tp):
    """缩略图基本无彩色 → 黑白照。"""
    try:
        im = Image.open(tp)
        im.load()
        a = np.asarray(im.convert("HSV"), dtype=np.uint8)
    except Exception:
        return False
    s = a[..., 1].astype(np.float32) / 255.0
    return float(np.percentile(s, 92)) < 0.12 and float(s.mean()) < 0.06


def device_tag(dev):
    d = (dev or "").lower()
    if not d:
        return None
    if any(k in d for k in TABLET):
        return "平板"
    if any(k in d for k in PHONE):
        return "手机"
    if any(k in d for k in CAMERA):
        return "相机"
    return None


def main():
    dry = "--dry" in sys.argv
    dev = json.load(open(DEV, encoding="utf-8"))
    dims = json.load(open(DIMS, encoding="utf-8"))
    skin = {d["path"]: d for d in json.load(open(SKIN, encoding="utf-8"))}
    vs = {}
    if os.path.isfile(VS):
        vs = {d["path"]: d for d in json.load(open(VS, encoding="utf-8"))}

    con = sqlite3.connect(DB)
    old = {}
    for p, t in con.execute("select path, tags from tags"):
        try:
            old[p] = json.loads(t or "[]")
        except Exception:
            old[p] = []
    paths = [p for (p,) in con.execute("select path from ident")]
    con.close()

    plan, cnt = {}, {}
    for p in paths:
        ext = os.path.splitext(p)[1].lower()
        who = fid(p)
        tags = []
        if ext in VIDEO_EXT:
            tags.append("视频")
        if ext == ".gif":
            tags.append("动图")
        if ext in RAW_EXT:
            tags.append("RAW")
        dt = device_tag(dev.get(who, ""))
        if dt:
            tags.append(dt)
        w, h = dims.get(who, [0, 0])
        if w and h and h / max(1, w) >= 2.2:
            tags.append("长图")
        if not dt and "01_拍摄照片" in p and ext in (".png", ".heic") and (w, h) in SHOT_DIMS:
            tags.append("截图")
        tp = os.path.join(THUMBS, who + ".jpg")
        if os.path.isfile(tp) and is_gray(tp):
            tags.append("黑白")
        # 露肤：视频用多帧最大，图片用单帧
        ratio = None
        if ext in VIDEO_EXT and p in vs:
            ratio = vs[p]["max"]
        elif p in skin:
            ratio = max(skin[p]["ratio"], skin[p]["center"])
        if ratio is not None:
            if ext in VIDEO_EXT:
                if ratio >= NSFW_MIN:
                    tags.append("NSFW")
                elif ratio >= REVIEW_VID:
                    tags.append("待复核")
            elif PHOTO_REVIEW and ratio >= REVIEW_PIC:
                tags.append("待复核")
        if tags:
            plan[p] = tags
            for t in tags:
                cnt[t] = cnt.get(t, 0) + 1

    print("将写入", len(plan), "个文件；标签统计：", json.dumps(cnt, ensure_ascii=False))
    if dry:
        json.dump(plan, open(os.path.join(os.path.dirname(SKIN), "tags_plan.json"), "w", encoding="utf-8"),
                  ensure_ascii=False)
        print("dry run，只写 tags_plan.json")
        return

    now = datetime.now().isoformat(timespec="seconds")
    added = 0
    con = sqlite3.connect(DB)
    for p, tags in plan.items():
        cur = old.get(p, [])
        new = cur + [t for t in tags if t not in cur]
        if new == cur:
            continue
        js = json.dumps(new, ensure_ascii=False)
        if p in old:            # 只动 tags / updated，评分和备注原样留着
            con.execute("update tags set tags=?, updated=? where path=?", (js, now, p))
        else:
            con.execute("insert into tags(path,tags,rating,note,updated) values(?,?,0,'',?)",
                        (p, js, now))
        added += 1
    con.commit()
    con.close()
    print("写入完成：", added, "行")


if __name__ == "__main__":
    main()
