# -*- coding: utf-8 -*-
"""v30：截图确认三处布局微调（只读，不改用户数据）。
   ① 大图勾选框叠在画面左上角 ② 批量标签胶囊有可见边框且浮层够宽 ③ 删除确认是底部横条。
   复用 v29 的 mock tag_server 起法，headless chromium 真渲染 + 几何断言 + 截图。"""
import os, sys, threading
from datetime import datetime
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, ".."))
APP = os.path.join(REPO, "app")
DATA = os.environ.get("PHOTOWALL_HOME", "C:/Users/Jeff/Code/_run/PhotoWall")
os.environ["PHOTOWALL_DATA_DIR"] = DATA
sys.path.insert(0, APP)
_deps = os.path.join(REPO, ".deps")
if os.path.isdir(_deps):
    sys.path.insert(0, _deps)

import tag_server as core  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

PORT = 9735
RUN = os.path.join(HERE, "runs", "v30_" + datetime.now().strftime("%Y%m%d_%H%M%S"))
os.makedirs(RUN, exist_ok=True)
core.DB = os.path.join(DATA, "tags.db")
core.THUMBS = os.path.join(DATA, "thumbs")
core.HTML = os.path.join(APP, "tag_gallery.html")
core.init_db(); core.load_libs()
print("[v30] files=%d" % core.scan_lib(), flush=True)
srv = ThreadingHTTPServer(("127.0.0.1", PORT), core.Handler)
threading.Thread(target=srv.serve_forever, daemon=True).start()

R = {"checks": {}, "info": {}, "errors": {}}
with sync_playwright() as p:
    b = p.chromium.launch(headless=True, channel="msedge")
    pg = b.new_page(viewport={"width": 1440, "height": 900})
    pg.on("pageerror", lambda e: R["errors"].setdefault("pageerror", []).append(str(e)))
    pg.goto("http://127.0.0.1:%d/?scope=photos" % PORT, wait_until="domcontentloaded")
    pg.wait_for_function("() => typeof DATA!=='undefined' && DATA.length>100", timeout=120000)
    pg.wait_for_timeout(1200)

    img = pg.evaluate("() => { const x=DATA.find(v=>!isVideo(v)&&v.w>0&&v.h>0); return x?{id:x.id,name:x.name}:null }")
    R["info"]["img"] = img

    # ① 勾选框位置：在 lbmain 内、贴左上角
    pg.evaluate("(id)=>openLb(id)", img["id"])
    pg.wait_for_timeout(600)
    R["checks"]["01_pick_in_lbmain"] = pg.evaluate("""() => {
      const el=document.getElementById('btnLbPick'), main=document.getElementById('lbmain');
      return !!(el && el.parentElement===main);
    }""")
    R["checks"]["01_pick_top_left"] = pg.evaluate("""() => {
      const el=document.getElementById('btnLbPick'), main=document.getElementById('lbmain');
      const a=el.getBoundingClientRect(), m=main.getBoundingClientRect();
      return {pick:[Math.round(a.x),Math.round(a.y)], main:[Math.round(m.x),Math.round(m.y)],
              dx:Math.round(a.x-m.x), dy:Math.round(a.y-m.y), w:Math.round(a.width)};
    }""")
    pg.screenshot(path=os.path.join(RUN, "01_lightbox_pick.png"))

    # ② 批量标签胶囊：可见边框 + 浮层宽度
    pg.evaluate("() => { closeLb(); selected.clear(); const x=DATA[0]; selected.add(x.id); updateBatch(); }")
    pg.wait_for_timeout(300)
    pg.evaluate("() => { document.getElementById('batchTag').focus(); showBatchTagQuick(); }")
    pg.wait_for_timeout(300)
    R["checks"]["02_tag_capsule"] = pg.evaluate("""() => {
      const q=document.getElementById('batchTagQuick'), b=q.querySelector('.tq');
      if(!b) return {err:'no capsule'};
      const cs=getComputedStyle(b), qr=q.getBoundingClientRect();
      return {border:cs.borderTopWidth+' '+cs.borderTopColor, bg:cs.backgroundColor,
              color:cs.color, font:cs.fontSize, qw:Math.round(qr.width),
              caps:q.querySelectorAll('.tq').length};
    }""")
    pg.screenshot(path=os.path.join(RUN, "02_batch_tags.png"))

    # ③ 删除确认：底部横条（非居中大弹窗）
    R["checks"]["03_confirm_bar"] = pg.evaluate("""() => {
      settings.confirmDelete=true;
      const p=confirmDelete('确定把这 1 张图送入回收站吗？\\n\\n不是永久删除，可从回收站还原。');
      window.__p=p;
      const box=document.querySelector('#delConfirm .dlgbox');
      const r=box.getBoundingClientRect();
      return {x:Math.round(r.x), y:Math.round(r.y), w:Math.round(r.width), h:Math.round(r.height),
              bottomGap:Math.round(innerHeight-r.bottom),
              maskBg:getComputedStyle(document.getElementById('delConfirm')).backgroundColor,
              titleDisplay:getComputedStyle(document.querySelector('.dlgtitle')).display};
    }""")
    pg.screenshot(path=os.path.join(RUN, "03_delete_confirm.png"))
    pg.evaluate("() => { document.getElementById('dcCancel').click(); window.__p&&window.__p.then(()=>{}); }")
    b.close()

for k, v in R["checks"].items():
    print("CHECK", k, "=", v)
print("PAGEERRORS", R["errors"].get("pageerror", []))
print("RUN", RUN)
