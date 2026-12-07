# -*- coding: utf-8 -*-
"""Lightroom Classic ↔ tags.db 通过 XMP 侧车文件双向增量同步。

原则：
- 只写同名 .xmp 侧车文件，绝不修改原片（JPEG/RAW 都不碰）。
- 只增不删：写 XMP 时保留侧车里已有的关键词；读回 tags.db 时也保留已有标签。
- 已有 .xmp 在改写前备份到 backup_dir，防止 Lightroom 的编辑参数丢失。
- 两个方向都是增量合并，不覆盖、不删除任何一侧已有标签。
"""
import os
import json
import shutil
import sqlite3
import hashlib
import subprocess
from datetime import datetime
from xml.etree import ElementTree as ET

LIB = r"C:\Users\Jeff\Pictures\整理库"
PHOTO_DIR = os.path.join(LIB, "01_拍摄照片")
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".heic", ".webp", ".bmp", ".tif", ".tiff", ".arw"}
LR_PROC = "Lightroom.exe"

RDF = "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}"
DC = "{http://purl.org/dc/elements/1.1/}"
X = "{adobe:ns:meta/}"
for _p, _u in (
    ("x", "adobe:ns:meta/"),
    ("rdf", "http://www.w3.org/1999/02/22-rdf-syntax-ns#"),
    ("dc", "http://purl.org/dc/elements/1.1/"),
    ("xmp", "http://ns.adobe.com/xap/1.0/"),
    ("lr", "http://ns.adobe.com/lightroom/1.0/"),
    ("photoshop", "http://ns.adobe.com/photoshop/1.0/"),
):
    ET.register_namespace(_p, _u)


def lr_running():
    try:
        r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq " + LR_PROC],
                           capture_output=True, timeout=8)
        out = (r.stdout or b"").decode("utf-8", "ignore")
        if LR_PROC.lower() not in out.lower():
            out = (r.stdout or b"").decode("gbk", "ignore")
        return LR_PROC.lower() in out.lower()
    except Exception:
        return False


def photo_files():
    out = []
    for dp, _, fns in os.walk(PHOTO_DIR):
        for fn in fns:
            if os.path.splitext(fn)[1].lower() in IMAGE_EXT:
                out.append(os.path.join(dp, fn))
    out.sort()
    return out


def xmp_paths(p):
    """Lightroom RAW 侧车通常叫 全名.xmp；也有工具用 去扩展名.xmp，两者都兼容。"""
    return [p + ".xmp", os.path.splitext(p)[0] + ".xmp"]


def parse_xmp(path):
    if not os.path.isfile(path):
        return []
    try:
        root = ET.parse(path).getroot()
        tags = []
        for desc in root.iter(RDF + "Description"):
            subj = desc.find(DC + "subject")
            if subj is None:
                continue
            for container in subj:
                for li in container:
                    if li.tag == RDF + "li":
                        t = (li.text or "").strip()
                        if t and t not in tags:
                            tags.append(t)
        return tags
    except Exception:
        return []


def read_xmp_tags(p):
    tags = []
    for xp in xmp_paths(p):
        for t in parse_xmp(xp):
            if t not in tags:
                tags.append(t)
    return tags


def _ensure_desc(root):
    for desc in root.iter(RDF + "Description"):
        return desc
    rdf = root.find(RDF + "RDF")
    if rdf is None:
        rdf = ET.SubElement(root, RDF + "RDF")
    return ET.SubElement(rdf, RDF + "Description", {RDF + "about": ""})


def write_xmp(p, tags, backup_dir=None):
    """把关键词合并写入侧车；返回 (changed, xmp_path, error)。"""
    paths = xmp_paths(p)
    target = next((x for x in paths if os.path.isfile(x)), paths[0])
    old = read_xmp_tags(p)
    merged = list(dict.fromkeys(old + [t for t in tags if t and t not in old]))
    if merged == old:
        return False, target, ""

    if os.path.isfile(target) and backup_dir:
        try:
            os.makedirs(backup_dir, exist_ok=True)
            key = hashlib.sha1(target.encode("utf-8")).hexdigest()[:16] + ".xmp"
            bak = os.path.join(backup_dir, key)
            if not os.path.exists(bak):
                shutil.copy2(target, bak)
        except Exception:
            pass

    try:
        if os.path.isfile(target):
            root = ET.parse(target).getroot()
        else:
            root = ET.Element(X + "xmpmeta")
        desc = _ensure_desc(root)
        subj = desc.find(DC + "subject")
        if subj is None:
            subj = ET.SubElement(desc, DC + "subject")
        for ch in list(subj):
            subj.remove(ch)
        bag = ET.SubElement(subj, RDF + "Bag")
        for t in merged:
            ET.SubElement(bag, RDF + "li").text = t
        body = ET.tostring(root, encoding="unicode")
        xml = '<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>\n' + body + \
              '\n<?xpacket end="w"?>\n'
        tmp = target + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(xml)
        os.replace(tmp, target)
        return True, target, ""
    except Exception as e:
        return False, target, str(e)


def read_tags_db(db_path):
    con = sqlite3.connect("file:" + db_path + "?mode=ro", uri=True)
    d = {}
    for path, tags in con.execute("select path,tags from tags"):
        try:
            d[path] = json.loads(tags) if tags else []
        except Exception:
            d[path] = []
    con.close()
    return d


def merge_tags_db(db_path, updates):
    if not updates:
        return 0
    now = datetime.now().isoformat(timespec="seconds")
    con = sqlite3.connect(db_path)
    n = 0
    for path, add in updates.items():
        row = con.execute("select tags from tags where path=?", (path,)).fetchone()
        try:
            old = json.loads(row[0]) if row and row[0] else []
        except Exception:
            old = []
        merged = list(dict.fromkeys(old + add))
        if merged == old:
            continue
        con.execute(
            "insert into tags(path,tags,rating,note,updated) values(?,?,0,'',?) "
            "on conflict(path) do update set tags=excluded.tags,updated=excluded.updated",
            (path, json.dumps(merged, ensure_ascii=False), now))
        n += 1
    con.commit()
    con.close()
    return n


def sync(db_path, backup_dir=None, dry_run=True):
    """返回同步报告。dry_run=True 只统计不写任何文件。"""
    if not os.path.isdir(PHOTO_DIR):
        raise RuntimeError("拍摄照片目录不存在")
    files = photo_files()
    tg = read_tags_db(db_path)
    to_xmp, from_xmp = [], []
    for p in files:
        db_tags = tg.get(p, [])
        x_tags = read_xmp_tags(p)
        miss_in_xmp = [t for t in db_tags if t not in x_tags]
        miss_in_db = [t for t in x_tags if t not in db_tags]
        if miss_in_xmp:
            to_xmp.append([os.path.basename(p), miss_in_xmp])
        if miss_in_db:
            from_xmp.append([os.path.basename(p), miss_in_db])

    report = {
        "ok": True,
        "photos": len(files),
        "xmp_existing": sum(1 for p in files if any(os.path.isfile(x) for x in xmp_paths(p))),
        "to_xmp": len(to_xmp),
        "from_xmp": len(from_xmp),
        "samples_to": to_xmp[:6],
        "samples_from": from_xmp[:6],
        "lightroom_running": lr_running(),
        "dry_run": dry_run,
        "applied_xmp": 0,
        "applied_db": 0,
        "errors": [],
    }
    if dry_run:
        return report

    for p in files:
        db_tags = tg.get(p, [])
        if not db_tags:
            continue
        changed, _, err = write_xmp(p, db_tags, backup_dir)
        if changed:
            report["applied_xmp"] += 1
        if err:
            report["errors"].append([os.path.basename(p), err])

    updates = {}
    for p in files:
        x_tags = read_xmp_tags(p)
        if not x_tags:
            continue
        old = tg.get(p, [])
        add = [t for t in x_tags if t not in old]
        if add:
            updates[p] = add
    report["applied_db"] = merge_tags_db(db_path, updates)
    return report
