# -*- coding: utf-8 -*-
"""Billfish ↔ tags.db 双向增量同步。

- Billfish 用链接模式，bf_file.name 是 xxx.lnk，真实路径在 .lnk 的 LinkInfo 里。
- 标签源：Billfish 的 bf_tag_v2 + bf_tag_join_file；本工具 tags.db 的 tags 字段。
- 冲突策略：以「有实际时间戳的一侧」为准；两侧都有时按 updated / born 新者覆盖。
- 写库前必须确认 Billfish 未运行（由调用方检查）。
"""
import os
import re
import json
import struct
import sqlite3
import subprocess
from datetime import datetime

BILLFISH_DB = r"C:\Users\Jeff\Pictures\Bilifish\图片库\.bf\billfish.db"
LIBROOT = r"C:\Users\Jeff\Pictures\Bilifish\图片库"
TAGS_DB = None  # 由调用方注入（exe 同目录）


def npath(p):
    return os.path.normcase(os.path.normpath(p)) if p else ""


def parse_lnk(path):
    """解析 .lnk 得到真实路径；兼容 GBK / Unicode(超长路径) 两种存储。"""
    try:
        b = open(path, "rb").read()
        if len(b) < 76 or b[:4] != b"\x4c\x00\x00\x00":
            return None
        flags = struct.unpack_from("<I", b, 20)[0]
        off = 76
        if flags & 0x1:
            off += 2 + struct.unpack_from("<H", b, off)[0]
        if flags & 0x2 and off + 28 <= len(b):
            ls = off
            li_hdr = struct.unpack_from("<I", b, ls + 4)[0]
            lbp_off = struct.unpack_from("<I", b, ls + 16)[0]
            cps_off = struct.unpack_from("<I", b, ls + 24)[0]
            base, suffix = "", ""
            if lbp_off and ls + lbp_off < len(b):
                raw = b[ls + lbp_off:].split(b"\x00", 1)[0]
                for enc in ("gbk", "mbcs", "utf-8"):
                    try:
                        base = raw.decode(enc)
                        break
                    except Exception:
                        continue
            if cps_off and ls + cps_off < len(b):
                try:
                    suffix = b[ls + cps_off:].split(b"\x00", 1)[0].decode("gbk")
                except Exception:
                    pass
            if not base and li_hdr >= 0x24 and ls + 36 <= len(b):
                ub, uc = struct.unpack_from("<II", b, ls + 28)
                if ub and ls + ub < len(b):
                    base = b[ls + ub:].decode("utf-16-le", "replace").split("\x00", 1)[0]
                if uc and ls + uc < len(b):
                    suffix = b[ls + uc:].decode("utf-16-le", "replace").split("\x00", 1)[0]
            if base:
                return base + suffix
        m = re.search(rb"[A-Za-z]:\\[^\x00]{4,}", b)
        if m:
            try:
                return m.group(0).decode("gbk")
            except Exception:
                pass
    except Exception:
        pass
    return None


def billfish_running():
    try:
        r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq Billfish.exe"],
                           capture_output=True, timeout=8)
        out = (r.stdout or b"").decode("utf-8", "ignore")
        return "Billfish.exe" in out
    except Exception:
        return False


def read_billfish():
    """返回 (file_id -> real_path, tag_id -> name, file_id -> [(tag, born)])"""
    if not os.path.exists(BILLFISH_DB):
        raise RuntimeError("Billfish 数据库不存在")
    con = sqlite3.connect("file:" + BILLFISH_DB + "?mode=ro", uri=True)
    rows = list(con.execute("select id,name from bf_file where is_hide=0"))
    tags = {r[0]: r[1] for r in con.execute("select id,name from bf_tag_v2")}
    joins = list(con.execute("select file_id,tag_id,born from bf_tag_join_file"))
    con.close()

    lnk_index = {}
    for dp, _, fns in os.walk(LIBROOT):
        for fn in fns:
            if fn.lower().endswith(".lnk"):
                lnk_index.setdefault(fn, []).append(os.path.join(dp, fn))

    id2path = {}
    for fid, name in rows:
        cands = lnk_index.get(name, [])
        if cands:
            real = parse_lnk(cands[0])
            if real:
                id2path[fid] = real

    file_tags = {}
    for fid, tid, born in joins:
        tname = tags.get(tid)
        if fid in id2path and tname:
            file_tags.setdefault(fid, []).append((tname, born or 0))
    return id2path, tags, file_tags


def to_ts(iso):
    if not iso:
        return 0
    try:
        return datetime.fromisoformat(iso).timestamp()
    except Exception:
        return 0


def sync(tags_db_path, dry_run=False):
    """返回同步报告 dict。dry_run=True 只预览不写库。"""
    global TAGS_DB
    TAGS_DB = tags_db_path
    if billfish_running():
        return {"ok": False, "error": "Billfish 正在运行，请先退出 Billfish 再同步（避免写库冲突）"}

    id2path, bf_tags, file_tags = read_billfish()
    bf_by_path = {}
    for fid, p in id2path.items():
        bf_by_path[npath(p)] = (fid, [(t, b) for t, b in file_tags.get(fid, [])])

    con = sqlite3.connect("file:" + TAGS_DB + "?mode=ro", uri=True)
    own = {}
    for p, tj, rating, note, updated in con.execute(
            "select path,tags,rating,note,updated from tags"):
        try:
            tl = json.loads(tj) if tj else []
        except Exception:
            tl = []
        own[npath(p)] = (p, tl, to_ts(updated))
    con.close()

    from_bf = []   # (path, new_tags)
    to_bf = []     # (file_id, tag)
    created_tags = set()

    # 1) Billfish 标签 → tags.db（按路径匹配，只合并标签字段）
    for np, (fid, bt) in bf_by_path.items():
        if not bt:
            continue
        names = [t for t, _ in bt]
        newest = max([b for _, b in bt] or [0])
        op = own.get(np)
        if op is None:
            from_bf.append((np, names))
        else:
            old = set(op[1])
            merged = old | set(names)
            if merged != old:
                from_bf.append((np, sorted(merged)))

    # 2) tags.db 标签 → Billfish（只加标签，不删 Billfish 上的标签，避免误删）
    bf_tag_names = {n.lower() for n in bf_tags.values()}
    for np, (orig, tl, ts) in own.items():
        if not tl:
            continue
        hit = bf_by_path.get(np)
        if not hit:
            continue
        fid, bt = hit
        have = {t.lower() for t, _ in bt}
        for t in tl:
            if t.lower() not in have:
                to_bf.append((fid, t))
                if t.lower() not in bf_tag_names:
                    created_tags.add(t)
                    bf_tag_names.add(t.lower())

    # 用解析出的原始大小写路径替换归一化 key（normcase 会把中文路径转小写，
    # 前端按精确路径匹配会失败）
    path_orig = {}
    for fid, p in id2path.items():
        path_orig[npath(p)] = p
    from_bf = [(path_orig.get(np, np), tags) for np, tags in from_bf]

    report = {
        "ok": True,
        "dry_run": dry_run,
        "billfish_files": len(id2path),
        "billfish_tags": len(bf_tags),
        "own_records": len(own),
        "from_billfish": len(from_bf),
        "to_billfish": len(to_bf),
        "new_tags_in_billfish": sorted(created_tags),
        "samples_from": [[os.path.basename(p), t] for p, t in from_bf[:5]],
        "samples_to": [[os.path.basename(id2path.get(f, "")), t] for f, t in to_bf[:5]],
    }

    if dry_run:
        return report

    # 写 tags.db
    if from_bf:
        con = sqlite3.connect(TAGS_DB)
        for np, names in from_bf:
            orig = next((p for p, _, _ in own.values() if npath(p) == np), np)
            if np in own:
                orig = own[np][0]
            now = datetime.now().isoformat(timespec="seconds")
            con.execute(
                "insert into tags(path,tags,rating,note,updated) values(?,?,?,?,?) "
                "on conflict(path) do update set tags=excluded.tags,updated=excluded.updated",
                (orig, json.dumps(names, ensure_ascii=False), 0, "", now))
        con.commit()
        con.close()

    # 写 Billfish（新标签 + 关联）
    if to_bf:
        con = sqlite3.connect(BILLFISH_DB)
        now = int(datetime.now().timestamp())
        tid_map = {name.lower(): tid for tid, name in
                   con.execute("select id,name from bf_tag_v2")}
        for t in created_tags:
            cur = con.execute(
                "insert into bf_tag_v2(name,pid,seq,icon,color,born) values(?,?,?,?,?,?)",
                (t, 0, 0.9, 0, 0, now))
            tid_map[t.lower()] = cur.lastrowid
        added = 0
        for fid, t in to_bf:
            tid = tid_map.get(t.lower())
            if not tid:
                continue
            exists = con.execute(
                "select 1 from bf_tag_join_file where file_id=? and tag_id=?", (fid, tid)).fetchone()
            if not exists:
                con.execute("insert into bf_tag_join_file(file_id,tag_id,born) values(?,?,?)",
                            (fid, tid, now))
                added += 1
        con.commit()
        con.close()
        report["written_to_billfish"] = added

    return report
