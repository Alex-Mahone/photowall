# -*- coding: utf-8 -*-
"""按 dedupe_plan.json 执行删除：分批走服务端 delete_stage + delete_purge。

走服务端而不是自己动文件，是为了让它同步清索引、缩略图、视频缓存，
页面上也不会残留已经不存在的路径。

用法：python tools/dedupe_run.py [--limit N] [--batch N] [--dry]
"""
import json
import os
import sys
import time
import urllib.request

BASE = "http://127.0.0.1:8765"
PLAN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dedupe_plan.json")
TODO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dedupe_todo.json")
LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dedupe_run.json")


def post(path, payload):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(BASE + path, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=600) as r:
        return json.loads(r.read().decode("utf-8"))


def main():
    limit = None
    batch = 400
    dry = False
    src = PLAN
    args = sys.argv[1:]
    for i, a in enumerate(args):
        if a == "--limit":
            limit = int(args[i + 1])
        elif a == "--batch":
            batch = int(args[i + 1])
        elif a == "--todo":
            src = TODO
        elif a == "--dry":
            dry = True

    if src.endswith("dedupe_todo.json"):
        todo_all = json.load(open(src, encoding="utf-8"))
    else:
        todo_all = json.load(open(src, encoding="utf-8"))["drop"]
    todo = [p for p in todo_all if os.path.isfile(p)]
    missing = len(todo_all) - len(todo)
    if limit:
        todo = todo[:limit]
    print("待处理", len(todo), "已不存在", missing, "批大小", batch)
    if dry:
        print("dry run：不删除")
        return

    gone, failed, t0 = [], [], time.time()
    for i in range(0, len(todo), batch):
        chunk = todo[i:i + batch]
        st = post("/api/delete_stage", {"paths": chunk})
        tok = st.get("token")
        moved = st.get("moved") or []
        bad = st.get("failed") or []
        if not tok or not moved:
            failed.extend(bad)
            print("第 %d 批暂存失败" % (i // batch + 1), st.get("failed")[:2])
            continue
        pg = post("/api/delete_purge", {"token": tok})
        gone.extend(moved)
        failed.extend(bad)
        failed.extend(pg.get("failed") or [])
        el = time.time() - t0
        print("进度 %d/%d  已删 %d  失败 %d  用时 %.0fs" % (min(i + batch, len(todo)), len(todo), len(gone), len(failed), el), flush=True)

    json.dump({"gone": gone, "failed": failed, "seconds": round(time.time() - t0, 1)},
              open(LOG, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("完成：删除 %d，失败 %d，用时 %.0fs" % (len(gone), len(failed), time.time() - t0))


if __name__ == "__main__":
    main()
