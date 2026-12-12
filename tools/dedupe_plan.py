# -*- coding: utf-8 -*-
"""查重计划：按 ident 的 (size, fp) 粗分组，再逐份算全文件 sha256 确认同一份内容。

只用「大小 + 头尾各 64KB」的 fp 不足以决定删谁（中部不同也会撞），
所以进删除清单前一律再用整份 sha256 复核 —— 只删真·字节相同的副本。

每组保留一份，优先级：
  1) 已经打过标签 / 有评分 / 有备注的（用户动过的）
  2) 扩展名与文件头一致（.JPG 里装 HEIC 字节那种留不得）
  3) 01_拍摄照片 / 02_拍摄视频 优先于 03_网络素材 / 04_其他视频
  4) 路径是标准 YYYY\\YYYY-MM 结构的
  5) 文件名没有 __2 / (1) 这类副本后缀的
  6) 更早的 mtime（被认为是最早那份）

输出 plan.json：{keep, drop[], groups[], stats}
用法：python tools/dedupe_plan.py [--apply-plan]
"""
import hashlib
import json
import os
import sqlite3
import sys
from collections import defaultdict, Counter

DATA = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "..", "run", "data")
DB = os.path.join(DATA, "tags.db")
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dedupe_plan.json")

MAGIC = [
    (b"\xff\xd8\xff", "jpg"),
    (b"\x89PNG", "png"),
    (b"GIF8", "gif"),
    (b"RIFF", "webp"),          # RIFF....WEBP，粗略够用
    (b"\x00\x00\x00", "heic"),  # ftyp 在偏移 4，这里单独判
    (b"II*\x00", "raw"),
    (b"MM\x00*", "raw"),
]


def head_kind(p):
    try:
        with open(p, "rb") as f:
            b = f.read(16)
    except Exception:
        return ""
    ext = os.path.splitext(p)[1].lower().lstrip(".")
    if b[4:8] == b"ftyp":
        brand = b[8:12]
        if brand in (b"heic", b"heix", b"hevc", b"heim", b"heis", b"mif1", b"msf1"):
            return "heic"
        if brand == b"avif":
            return "avif"
        if brand in (b"qt  ", b"isom", b"mp41", b"mp42"):
            return "mov" if ext in ("mov", "mp4", "m4v") else "mov"
    if b.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if b.startswith(b"\x89PNG"):
        return "png"
    if b.startswith(b"GIF8"):
        return "gif"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "webp"
    if b.startswith(b"II*\x00") or b.startswith(b"MM\x00*"):
        return "raw"
    return ""


def ext_ok(p):
    """扩展名与文件头是否一致（.jpg 里装 heic、.mp4 里装 mov 这类都算不一致）。"""
    kind = head_kind(p)
    ext = os.path.splitext(p)[1].lower().lstrip(".")
    if not kind:
        return True                      # 认不出来就不判
    if kind == "heic":
        return ext in ("heic", "heif")
    if kind == "avif":
        return ext in ("avif", "heic")
    if kind == "mov":
        return ext in ("mov", "mp4", "m4v", "avi", "mts")
    return ext == kind or (kind == "raw" and ext in ("arw", "cr2", "dng", "nef", "raf", "orf"))


def sha256(p, bufsize=1 << 20):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        while True:
            b = f.read(bufsize)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def score(p, tagged):
    s = 0
    if p in tagged:
        s += 100
    if ext_ok(p):
        s += 50
    top = p.split(os.sep)
    if "01_拍摄照片" in top or "02_拍摄视频" in top:
        s += 30
    if len(top) >= 3 and top[-3].isdigit() and top[-2].startswith(top[-3]) and "-" in top[-2]:
        s += 10
    n = os.path.basename(p)
    if "__2" not in n and "(1)" not in n and " - 副本" not in n:
        s += 5
    return s


def main():
    con = sqlite3.connect(DB)
    tagged = {p for (p,) in con.execute("select path from tags")}
    rows = list(con.execute("select path,size,fp from ident"))
    con.close()

    by_fp = defaultdict(list)
    for p, size, fp in rows:
        if fp:
            by_fp[(size, fp)].append(p)

    groups, drop, keepers = [], [], []
    stats = Counter()
    seen_groups = 0
    for (size, fp), paths in by_fp.items():
        if len(paths) < 2:
            continue
        seen_groups += 1
        alive = [p for p in paths if os.path.isfile(p)]
        missing = [p for p in paths if p not in alive]
        if len(alive) < 2:
            stats["组内只剩一份/丢失"] += 1
            continue
        full = defaultdict(list)
        for p in alive:
            try:
                full[sha256(p)].append(p)
            except Exception:
                stats["读不了"] += 1
        for digest, same in full.items():
            if len(same) < 2:
                continue
            same.sort(key=lambda p: (-score(p, tagged), os.path.getmtime(p) if os.path.exists(p) else 0, len(p), p))
            k = same[0]
            keepers.append(k)
            groups.append({"size": size, "sha256": digest, "keep": k, "drop": same[1:]})
            drop.extend(same[1:])
            stats["字节相同的组"] += 1
        if len(full) > 1:
            stats["同 fp 但中部不同（保留）"] += len(full)

    total = sum(os.path.getsize(p) for p in drop if os.path.isfile(p))
    plan = {
        "generated": __import__("datetime").datetime.now().isoformat(timespec="seconds"),
        "library": r"C:\Users\Jeff\Pictures\整理库",
        "scanned": len(rows),
        "fp_groups": seen_groups,
        "groups": groups,
        "drop": drop,
        "stats": dict(stats),
        "drop_files": len(drop),
        "drop_bytes": total,
    }
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(plan, f, ensure_ascii=False, indent=1)
    print(json.dumps({k: v for k, v in plan.items() if k != "groups"}, ensure_ascii=False)[:1200])
    print("保留", len(keepers), "删除", len(drop), "可回收 %.2f GB" % (total / 1024 ** 3))
    print("plan ->", OUT)
    ext = Counter(os.path.splitext(p)[1].lower() for p in drop)
    print("待删扩展名", ext.most_common(10))


if __name__ == "__main__":
    main()
