# -*- coding: utf-8 -*-
"""v28：灯箱画面适配（铺满窄边）+ 控制栏音量滑块。"""
import os, sys, json, threading
from datetime import datetime
from http.server import ThreadingHTTPServer
import os, sys
HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, ".."))
APP = os.path.join(REPO, "app")
# 数据目录：默认用本机安装实例，可用环境变量覆盖（脚本只读 tags.db 与缩略图缓存）
DATA = os.environ.get("PHOTOWALL_HOME", "C:/Users/Jeff/Code/_run/PhotoWall")
os.environ["PHOTOWALL_DATA_DIR"] = DATA
sys.path.insert(0, APP)
_deps = os.path.join(REPO, ".deps")
if os.path.isdir(_deps):
    sys.path.insert(0, _deps)
sys.path.insert(0, os.path.join(ROOT, "gallery")); sys.path.insert(0, os.path.join(ROOT, ".deps"))
import tag_server as core
from playwright.sync_api import sync_playwright

PORT = 9720
RUN = os.path.join(HERE, "runs", "v28_" + datetime.now().strftime("%Y%m%d_%H%M%S"))
os.makedirs(RUN, exist_ok=True)
core.DB=os.path.join(DATA,"tags.db"); core.THUMBS=os.path.join(DATA,"thumbs")
core.HTML=os.path.join(APP, "tag_gallery.html")
core.init_db(); core.load_libs(); core.scan_lib()
srv=ThreadingHTTPServer(("127.0.0.1",PORT),core.Handler)
threading.Thread(target=srv.serve_forever,daemon=True).start()
R={"checks":{}, "info":{}, "errors":{}}
with sync_playwright() as p:
    b=p.chromium.launch(headless=True, channel="msedge")
    pg=b.new_page(viewport={"width":1440,"height":900})
    pg.on("pageerror", lambda e: R["errors"].setdefault("pageerror",[]).append(str(e)))
    pg.on("console", lambda m: R["errors"].setdefault("console",[]).append(m.text) if m.type=="error" else None)
    pg.goto("http://127.0.0.1:%d/?scope=photos"%PORT, wait_until="domcontentloaded")
    pg.wait_for_function("() => typeof DATA!=='undefined' && DATA.length>100", timeout=120000)
    pg.wait_for_timeout(1200)

    picks = pg.evaluate("""() => {
      const imgs=DATA.filter(x=>!isVideo(x) && x.w>0 && x.h>0).map(x=>({id:x.id,name:x.name,w:x.w,h:x.h,ar:x.w/x.h}));
      imgs.sort((a,b)=>a.ar-b.ar);
      at=imgs[0], wide=imgs[imgs.length-1];
      let mid=null,best=1e9;
      for(const x of imgs){const d=Math.abs(x.ar-1440/900); if(d<best){best=d;mid=x}}
      return {tall:at, wide:wide, normal:mid};
    }""")
    R["info"]["picks"]={k:{kk:vv for kk,vv in v.items() if kk!='name'} for k,v in picks.items()}
    print("PICKS", R["info"]["picks"], flush=True)

    def probe(x, tag):
        pg.evaluate("(id)=>openLb(id)", x["id"])
        pg.wait_for_timeout(900)
        return pg.evaluate("""() => {
          const m=document.getElementById('lbmain'), im=document.getElementById('big');
          const r=im.getBoundingClientRect(), mr=m.getBoundingClientRect();
          return {nat:[im.naturalWidth,im.naturalHeight],
                  shown:[Math.round(r.width),Math.round(r.height)],
                  box:[Math.round(mr.width),Math.round(mr.height)],
                  pad:[getComputedStyle(m).paddingLeft,getComputedStyle(m).paddingTop],
                  overflow:getComputedStyle(m).overflow,
                  cls:m.className,
                  canScrollY:m.scrollHeight>m.clientHeight+1,
                  canScrollX:m.scrollWidth>m.clientWidth+1,
                  scroll:[m.scrollLeft,m.scrollTop]}
        }""")

    tall = probe(picks["tall"], "tall")
    print("TALL", tall, flush=True)
    pg.screenshot(path=os.path.join(RUN,"tall.png"))
    R["checks"]["tall_fills_width"] = abs(tall["shown"][0]-min(tall["nat"][0], tall["box"][0]-2*float(tall["pad"][0].replace('px',''))))<=2
    R["checks"]["tall_scroll_y"] = tall["canScrollY"] and not tall["canScrollX"]

    wide = probe(picks["wide"], "wide")
    print("WIDE", wide, flush=True)
    R["checks"]["wide_not_upscaled"] = wide["shown"][1] <= wide["nat"][1]+1
    R["checks"]["wide_no_scroll_when_small"] = not wide["canScrollX"]

    normal = probe(picks["normal"], "normal")
    print("NORMAL", normal, flush=True)
    R["checks"]["normal_not_upscaled"] = normal["shown"][0] <= normal["nat"][0]+1 and normal["shown"][1] <= normal["nat"][1]+1

    # 音量滑块（mpvbox 平时 display:none，先摆出来量）
    pg.evaluate("""() => {
      const b=document.getElementById('mpvbox');
      b.style.display='flex'; b.style.width='820px'; b.style.height='520px';
      bindVolSlider();
    }""")
    pg.wait_for_timeout(200)
    vol = pg.evaluate("""() => {
      const r=document.getElementById('mpvvolbar');
      return {exists:!!r, w:r?r.getBoundingClientRect().width:0, h:r?r.getBoundingClientRect().height:0,
              value:r?r.value:null, unit:r?getComputedStyle(r).display:null};
    }""")
    print("VOL", vol, flush=True)
    R["checks"]["vol_slider_in_bar"] = vol["exists"] and vol["w"]>=50
    # 模拟拖动
    R["checks"]["vol_drag_updates"] = pg.evaluate("""() => {
      const r=document.getElementById('mpvvolbar');
      r.value=40; r.dispatchEvent(new Event('input',{bubbles:true}));
      return Math.round(mpvLastVol)===40 && r.value==='40';
    }""")
    R["checks"]["vol_mute_icon"] = pg.evaluate("""() => {
      const r=document.getElementById('mpvvolbar');
      r.value=0; r.dispatchEvent(new Event('input',{bubbles:true}));
      return mpvMuted===true && document.getElementById('mpvbar').classList.contains('muted');
    }""")
    R["checks"]["vol_restore"] = pg.evaluate("""() => {
      document.getElementById('mpvvol').click();
      const r=document.getElementById('mpvvolbar');
      return mpvMuted===false && Math.round(mpvLastVol)>0 && r.value===String(mpvLastVol);
    }""")
    print("CHECKS", R["checks"], flush=True)
    print("ERRORS", R["errors"], flush=True)
    R["ok"]=all(R["checks"].values())
    print("OK", R["ok"], flush=True)
    json.dump(R, open(os.path.join(RUN,"result.json"),"w",encoding="utf-8"), ensure_ascii=False, indent=1)
    print("RUN", RUN, flush=True)
    b.close()
