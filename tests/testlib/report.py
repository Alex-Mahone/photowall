# -*- coding: utf-8 -*-
"""把运行结果写成 HTML + JSON 报告（不依赖第三方库）。"""
import html
import json
import os
import time

CSS = """
:root{--bg:#f6f7f9;--card:#fff;--line:#e3e6ea;--txt:#1f2328;--dim:#6a737d;
--pass:#1a7f37;--passbg:#e8f5ec;--fail:#c62828;--failbg:#fdecec;
--known:#6b4fbb;--knownbg:#f1ecfd;--skip:#8a6d1f;--skipbg:#fdf6e3;}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--txt);
font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;padding:28px}
.wrap{max-width:1040px;margin:0 auto}
h1{font-size:20px;margin:0 0 4px}
.meta{color:var(--dim);font-size:12.5px}
.cards{display:flex;gap:12px;margin:18px 0 22px;flex-wrap:wrap}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;
padding:12px 18px;min-width:132px}
.card .n{font-size:22px;font-weight:600;line-height:1.2}
.card .k{color:var(--dim);font-size:12px}
section{background:var(--card);border:1px solid var(--line);border-radius:12px;
padding:16px 18px;margin-bottom:16px}
section h2{font-size:15px;margin:0 0 10px;display:flex;justify-content:space-between}
section h2 span{color:var(--dim);font-weight:400;font-size:12.5px}
table{width:100%;border-collapse:collapse}
td{padding:7px 8px;border-top:1px solid var(--line);vertical-align:top}
tr:first-child td{border-top:0}
.badge{display:inline-block;padding:1px 9px;border-radius:999px;font-size:12px;
font-weight:600;white-space:nowrap}
.pass{color:var(--pass);background:var(--passbg)}
.fail,.error{color:var(--fail);background:var(--failbg)}
.known{color:var(--known);background:var(--knownbg)}
.skip{color:var(--skip);background:var(--skipbg)}
.name{width:46%}
.ms{width:74px;text-align:right;color:var(--dim);font-size:12.5px}
.msg{color:var(--dim);font-size:12.5px}
pre.msg{white-space:pre-wrap;word-break:break-all;color:#7a2718;background:#fff7f5;
border-left:3px solid #f0b3a4;padding:8px 10px;border-radius:6px;margin:6px 0 0;font-size:12px}
.issues li{margin:6px 0}
.foot{color:var(--dim);font-size:12px;text-align:center;margin:18px 0 4px}
"""

BADGE = {"pass": "通过", "fail": "失败", "error": "异常", "skip": "跳过", "known": "已知缺陷"}


def _suite_key(name):
    return name.rsplit(".", 1)[-1]


def build(records, meta, out_dir):
    os.makedirs(out_dir, exist_ok=True)
    n = {"pass": 0, "fail": 0, "error": 0, "skip": 0, "known": 0}
    for r in records:
        n[r["status"]] = n.get(r["status"], 0) + 1
    total = len(records)
    bad = n["fail"] + n["error"]
    actionable = max(1, total - n["skip"] - n["known"])
    elapsed = meta.get("elapsed", 0)

    # 按用例模块分组，保持首次出现顺序
    groups, order = {}, []
    for r in records:
        k = r["suite"]
        if k not in groups:
            groups[k] = []
            order.append(k)
        groups[k].append(r)

    parts = []
    parts.append("<!doctype html><html lang='zh-CN'><meta charset='utf-8'>")
    parts.append("<title>PhotoWall 测试报告</title><style>%s</style>" % CSS)
    parts.append("<body><div class='wrap'>")
    parts.append("<h1>PhotoWall 自动化测试报告</h1>")
    parts.append("<div class='meta'>%s ｜ 用时 %.1fs ｜ 目标 %s ｜ Python %s</div>" % (
        time.strftime("%Y-%m-%d %H:%M:%S"), elapsed,
        html.escape(meta.get("target", "")), html.escape(meta.get("python", ""))))
    parts.append("<div class='cards'>")
    parts.append("<div class='card'><div class='n'>%d</div><div class='k'>用例总数</div></div>" % total)
    parts.append("<div class='card'><div class='n' style='color:var(--pass)'>%d</div><div class='k'>通过</div></div>" % n["pass"])
    parts.append("<div class='card'><div class='n' style='color:var(--fail)'>%d</div><div class='k'>新增失败</div></div>" % bad)
    parts.append("<div class='card'><div class='n' style='color:var(--known)'>%d</div><div class='k'>已知缺陷</div></div>" % n["known"])
    parts.append("<div class='card'><div class='n' style='color:var(--skip)'>%d</div><div class='k'>跳过</div></div>" % n["skip"])
    parts.append("<div class='card'><div class='n'>%d%%</div><div class='k'>通过率</div></div>" % (
        round(n["pass"] * 100.0 / actionable)))
    parts.append("</div>")

    if bad:
        parts.append("<section><h2>新增失败<span>这些要修</span></h2><ol class='issues'>")
        for r in records:
            if r["status"] in ("fail", "error"):
                first = (r["message"].strip().splitlines() or [""])[-1]
                parts.append("<li><b>%s</b> — %s</li>" % (
                    html.escape(r["name"].split(".")[-1]), html.escape(first[:200])))
        parts.append("</ol></section>")

    known_rows = [r for r in records if r["status"] == "known"]
    if known_rows:
        parts.append("<section><h2>已知缺陷<span>基线内，暂不判失败</span></h2><ol class='issues'>")
        for r in known_rows:
            issue = r.get("issue") or {}
            parts.append("<li><b>%s</b> — %s<br><span class='msg'>修法：%s</span></li>" % (
                html.escape(issue.get("title", r["name"].split(".")[-1])),
                html.escape((r["message"].strip().splitlines() or [""])[-1][:160]),
                html.escape(issue.get("fix", ""))))
        parts.append("</ol></section>")

    if meta.get("fixed_hint"):
        parts.append("<section><h2>基线该更新<span>这些已变绿</span></h2><p class='msg'>"
                     "已修复，可以从 tests\\known_issues.json 删掉：%s</p></section>" % (
                         html.escape("、".join(meta["fixed_hint"]))))

    for k in order:
        rows = groups[k]
        ok = sum(1 for r in rows if r["status"] == "pass")
        parts.append("<section><h2>%s<span>%d/%d 通过</span></h2><table>" % (
            html.escape(_suite_key(k)), ok, len(rows)))
        for r in rows:
            parts.append("<tr><td><span class='badge %s'>%s</span></td>"
                         "<td class='name'>%s</td><td class='ms'>%.0f ms</td></tr>" % (
                             r["status"], BADGE.get(r["status"], r["status"]),
                             html.escape(r["name"].split(".")[-1]), r["ms"]))
            if r["message"] and r["status"] != "pass":
                parts.append("<tr><td></td><td colspan='2'><pre class='msg'>%s</pre></td></tr>" % (
                    html.escape(r["message"])))
        parts.append("</table></section>")

    parts.append("<div class='foot'>数据目录与图库均为本次运行的临时副本，真实图库与 tags.db 未读写。"
                 "已知缺陷清单：tests\\known_issues.json。</div>")
    parts.append("</div></body></html>")

    html_path = os.path.join(out_dir, "report.html")
    with open(html_path, "w", encoding="utf-8") as f:
        f.write("\n".join(parts))

    json_path = os.path.join(out_dir, "report.json")
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump({"meta": meta, "summary": n, "total": total, "results": records},
                  f, ensure_ascii=False, indent=2)
    return html_path, json_path