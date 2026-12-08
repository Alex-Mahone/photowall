# -*- coding: utf-8 -*-
"""v29：7 项调整的前端回归（前 6 项，浏览器 headless 即可验证）。
   ① 大图勾选 ② 批量标签快捷选单 ③ 删除确认弹框 ④ 评分悬停预览
   ⑤ 大图删除直接下一张 ⑥ 切视频进度条乱跳守卫（逻辑层断言）。
   只读本机 tags.db 与缩略图，不写任何用户数据。"""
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

PORT = 9732
RUN = os.path.join(HERE, "runs", "v29_" + datetime.now().strftime("%Y%m%d_%H%M%S"))
os.makedirs(RUN, exist_ok=True)
core.DB = os.path.join(DATA, "tags.db")
core.THUMBS = os.path.join(DATA, "thumbs")
core.HTML = os.path.join(APP, "tag_gallery.html")
core.init_db()
core.load_libs()
print("[v29] files=%d" % core.scan_lib(), flush=True)
srv = ThreadingHTTPServer(("127.0.0.1", PORT), core.Handler)
threading.Thread(target=srv.serve_forever, daemon=True).start()

R = {"checks": {}, "info": {}, "errors": {}}
with sync_playwright() as p:
    b = p.chromium.launch(headless=True, channel="msedge")
    pg = b.new_page(viewport={"width": 1440, "height": 900})
    pg.on("pageerror", lambda e: R["errors"].setdefault("pageerror", []).append(str(e)))
    pg.on("console", lambda m: R["errors"].setdefault("console", []).append(m.text) if m.type == "error" else None)
    pg.goto("http://127.0.0.1:%d/?scope=photos" % PORT, wait_until="domcontentloaded")
    pg.wait_for_function("() => typeof DATA!=='undefined' && DATA.length>100", timeout=120000)
    pg.wait_for_timeout(1200)

    # 找一张有尺寸的图片
    img = pg.evaluate("""() => { const x=DATA.find(v=>!isVideo(v)&&v.w>0&&v.h>0); return x?{id:x.id,name:x.name}:null }""")
    R["info"]["img"] = img

    # ① 大图勾选
    pg.evaluate("(id)=>openLb(id)", img["id"])
    pg.wait_for_timeout(700)
    R["checks"]["01_pick_button_exists"] = pg.evaluate("() => !!document.getElementById('btnLbPick')")
    R["checks"]["01_pick_toggle"] = pg.evaluate("""() => {
      const x=shown[cur]; selected.delete(x.id); updateBatch();
      document.getElementById('btnLbPick').click();
      const on1 = selected.has(x.id) && document.getElementById('btnLbPick').classList.contains('on');
      document.getElementById('btnLbPick').click();
      const off = !selected.has(x.id) && !document.getElementById('btnLbPick').classList.contains('on');
      return on1 && off;
    }""")
    R["checks"]["01_pick_sync_on_open"] = pg.evaluate("""() => {
      const a=shown[cur], b=shown[(cur+1)%shown.length];
      selected.clear(); selected.add(b.id);
      openLb(b.id);
      const ok = document.getElementById('btnLbPick').classList.contains('on');
      selected.clear(); updateBatch(); openLb(a.id);
      return ok;
    }""")

    # ③ 删除确认弹框（Promise 化 + 取消/确认 + Esc）
    R["checks"]["03_confirm_is_promise"] = pg.evaluate("""() => {
      const old=settings.confirmDelete; settings.confirmDelete=true;
      const p=confirmDelete('test');
      const isPromise = p && typeof p.then==='function';
      const shownDlg = document.getElementById('delConfirm').classList.contains('show');
      document.getElementById('dcCancel').click();
      p.then(v=>{ settings.confirmDelete=old; window.__dcCancelResult=v; });
      return isPromise && shownDlg;
    }""")
    pg.wait_for_timeout(150)
    R["checks"]["03_cancel_returns_false"] = pg.evaluate("() => window.__dcCancelResult===false")
    R["checks"]["03_ok_returns_true"] = pg.evaluate("""() => {
      const old=settings.confirmDelete; settings.confirmDelete=true;
      let out=null; confirmDelete('x').then(v=>out=v);
      document.getElementById('dcOk').click();
      settings.confirmDelete=old;
      return new Promise(r=>setTimeout(()=>r(out===true),80));
    }""")
    R["checks"]["03_disabled_passes"] = pg.evaluate("""() => {
      const old=settings.confirmDelete; settings.confirmDelete=false;
      let out=null; confirmDelete('x').then(v=>out=v);
      settings.confirmDelete=old;
      return new Promise(r=>setTimeout(()=>r(out===true && !document.getElementById('delConfirm').classList.contains('show')),80));
    }""")

    # ④ 评分悬停预览
    R["checks"]["04_star_hover_preview"] = pg.evaluate("""() => {
      const el=document.getElementById('starpick');
      if(el.children.length<5) return false;
      const sp=el.children[2]; // 第 3 颗
      sp.dispatchEvent(new MouseEvent('mousemove',{bubbles:true}));
      const pv=[...el.children].map(c=>{const s=c.querySelector('svg');return s&&s.classList.contains('pv')});
      const ok = pv[0]&&pv[1]&&pv[2]&&!pv[3]&&!pv[4];
      el.dispatchEvent(new MouseEvent('mouseleave',{bubbles:true}));
      const cleared=[...el.children].every(c=>!c.querySelector('svg').classList.contains('pv'));
      return ok && cleared;
    }""")

    # ② 批量标签快捷选单
    R["checks"]["02_batch_quick_exists"] = pg.evaluate("() => !!document.getElementById('batchTagQuick')")
    R["checks"]["02_batch_quick_populate"] = pg.evaluate("""() => {
      const x=shown[cur]; selected.clear(); selected.add(x.id); updateBatch();
      document.getElementById('batchTag').focus();
      const el=document.getElementById('batchTagQuick');
      const shownDlg=el.classList.contains('show');
      const n=el.querySelectorAll('.tq').length;
      document.getElementById('batchTag').blur();
      return shownDlg && n>0;
    }""")

    # ⑥ 切视频守卫：mpvOpen 开头同步清定时器 + hold 窗口（源码级断言 + 函数行为）
    R["checks"]["06_seek_hold_guard"] = pg.evaluate("""() => {
      // 直接调用 mpvPoll 不应在 hold 窗口内改写 seekA.dur（模拟切视频冻结）
      seekA.hold = performance.now()+5000;
      seekA.dur = 12.34;
      const s=document.getElementById('mpvseek'); const oldMax=s.max;
      // 伪造一个 running 的 poll 结果：用 mock fetch
      const realFetch=window.fetch;
      window.fetch=()=>Promise.resolve({json:()=>Promise.resolve({running:true,time:3,duration:99,paused:false})});
      mpvPoll();
      return new Promise(r=>setTimeout(()=>{
        window.fetch=realFetch;
        const ok = Math.abs(seekA.dur-12.34)<0.01 && s.max===oldMax;
        seekA.hold=0;
        r(ok);
      },120));
    }""")
    R["info"]["mpvopen_src"] = pg.evaluate("""() => {
      const s=mpvOpen.toString();
      return {clearsTimer:/clearInterval\(mpvPollTimer\)/.test(s), hasHold:/seekA\.hold=performance\.now\(\)\+/.test(s)};
    }""")
    R["checks"]["06_mpvopen_sync_clear"] = R["info"]["mpvopen_src"]["clearsTimer"]
    R["checks"]["06_mpvopen_hold"] = R["info"]["mpvopen_src"]["hasHold"]

    # ⑤ 大图删除直接下一张：源码级确认 delCurrent 不再 closeLb + 直接 openLb 下一张
    R["info"]["del_src"] = pg.evaluate("""() => {
      const s=delCurrent.toString();
      // closeLb 只允许出现在「删光了」的兜底分支里（if(!shown.length)），成功删除主路径不得无条件 closeLb
      const earlyClose = /json\(\);if\(!j\.ok\)\{[^}]*return\}\s*closeLb\(\)/.test(s);
      const guardedClose = /if\(!shown\.length\)\{closeLb\(\);return\}/.test(s);
      return {noCloseLb: !earlyClose && guardedClose, noPlayback:!/playbackDelete/.test(s), nextOpen:/openLb\(shown\[/.test(s)};
    }""")
    R["checks"]["05_no_close_lb"] = R["info"]["del_src"]["noCloseLb"]
    R["checks"]["05_no_playback_anim"] = R["info"]["del_src"]["noPlayback"]
    R["checks"]["05_open_next"] = R["info"]["del_src"]["nextOpen"]

    pg.screenshot(path=os.path.join(RUN, "final.png"))
    b.close()

srv.shutdown()
R["errors"]["pageerror"] = R["errors"].get("pageerror", [])
R["errors"]["console"] = R["errors"].get("console", [])
passed = sum(1 for v in R["checks"].values() if v)
total = len(R["checks"])
R["result"] = "%d/%d" % (passed, total)
R["ok"] = (passed == total and not R["errors"]["pageerror"])
print("RESULT", R["result"], "PAGEERRORS", len(R["errors"]["pageerror"]), flush=True)
import json
with open(os.path.join(RUN, "result.json"), "w", encoding="utf-8") as f:
    json.dump(R, f, ensure_ascii=False, indent=2)
print("RUN", RUN, flush=True)
sys.exit(0 if R["ok"] else 1)
