# -*- coding: utf-8 -*-
"""v29：视频进网页（真合成）回归——画面在 <video> 里播，控制栏操作同一个元素。"""
import os
import sys
import json
import threading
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

PORT = 9704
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

R = {"checks": {}, "requests": [], "errors": {}}

with sync_playwright() as p:
    b = p.chromium.launch(headless=True, channel="msedge")
    page = b.new_page(viewport={"width": 1440, "height": 900})
    page.on("pageerror", lambda e: R["errors"].setdefault("pageerror", []).append(str(e)))
    page.on("console", lambda m: R["errors"].setdefault("console", []).append(m.text) if m.type == "error" else None)
    page.on("request", lambda r: R["requests"].append(r.url) if "/api/mpv" in r.url or "/api/mpvrect" in r.url else None)
    page.goto("http://127.0.0.1:%d/?scope=photos" % PORT, wait_until="domcontentloaded")
    page.wait_for_function("() => typeof DATA !== 'undefined' && DATA.length > 100", timeout=120000)
    page.wait_for_timeout(800)

    vidid = page.evaluate("() => {const x = DATA.find(isVideo); return x ? x.id : null}")
    R["video_id"] = vidid
    if not vidid:
        R["errors"]["no_video"] = "库里没有视频"
    else:
        page.evaluate("id => openLb(id)", vidid)
        # 原片能解就直接播；不能解会自动走 1080p 转码缓存（最多等 4 分钟）
        page.wait_for_function(
            "() => {const v=document.getElementById('bigvid');"
            "return !!(v && v.readyState >= 2 && v.videoWidth > 0)}", timeout=240000)
        page.wait_for_timeout(1500)

        R["checks"]["video_visible"] = page.evaluate(
            "() => {const v=document.getElementById('bigvid');"
            "const r=v.getBoundingClientRect();"
            "return getComputedStyle(v).display!=='none' && r.width>100 && r.height>100}")
        R["checks"]["no_native_panel"] = page.evaluate(
            "() => getComputedStyle(document.getElementById('mpvview')).display==='none'")
        R["checks"]["playing"] = page.evaluate(
            "() => {const v=document.getElementById('bigvid'); return !v.paused}")
        R["checks"]["time_advances"] = page.evaluate(
            "() => document.getElementById('bigvid').currentTime > 0.5")
        R["boxes"] = page.evaluate("""() => {
          const v=document.getElementById('bigvid').getBoundingClientRect();
          const bx=document.getElementById('mpvbox').getBoundingClientRect();
          const bar=document.getElementById('mpvbar').getBoundingClientRect();
          return {v:[v.width,v.height],box:[bx.width,bx.height],bar:[bar.width,bar.height]}}""")
        # 画面尺寸和容器一致，没有黑边占位偏差
        R["checks"]["box_matches_video"] = (
            abs(R["boxes"]["v"][0] - R["boxes"]["box"][0]) < 2
            and abs(R["boxes"]["v"][1] - R["boxes"]["box"][1]) < 2)

        # 点画面暂停（原生面板时代这一下是被吞掉的）
        page.evaluate("""() => {const v=document.getElementById('bigvid');
          const r=v.getBoundingClientRect();v.dispatchEvent(
          new MouseEvent('click',{bubbles:true,clientX:r.left+r.width/2,clientY:r.top+r.height/2}))}""")
        page.wait_for_timeout(300)
        R["checks"]["click_pauses"] = page.evaluate("() => document.getElementById('bigvid').paused")
        page.evaluate("() => mpvPlayToggle()")
        page.wait_for_timeout(400)
        R["checks"]["space_resumes"] = page.evaluate("() => !document.getElementById('bigvid').paused")

        # 控制栏：进度条跳转 + 音量
        page.evaluate("() => mpvCmd('seekabs',{seconds:2})")
        page.wait_for_timeout(500)
        R["seek_after"] = page.evaluate("() => Math.round(document.getElementById('bigvid').currentTime*10)/10")
        R["checks"]["seek_works"] = 1.6 <= R["seek_after"] <= 3.4
        R["checks"]["duration_text"] = page.evaluate(
            "() => document.getElementById('mpvdur').textContent !== '00:00'")
        page.evaluate("() => mpvSetVolume(35)")
        page.wait_for_timeout(150)
        R["checks"]["volume_works"] = page.evaluate(
            "() => Math.abs(document.getElementById('bigvid').volume-0.35)<0.03")
        page.evaluate("() => mpvVolToggle()")
        R["checks"]["mute_toggle"] = page.evaluate("() => document.getElementById('bigvid').muted")
        page.evaluate("() => mpvVolToggle()")

        # 沉浸：鼠标在画面上动一下，控制栏靠 DOM mousemove 就能升起（不再轮询光标）
        page.evaluate("() => setImmersive(true)")
        page.wait_for_timeout(3400)
        R["immersive_hidden"] = page.evaluate("() => !document.getElementById('lb').classList.contains('ctlshow')")
        page.mouse.move(600, 400)
        page.mouse.move(620, 420)
        page.wait_for_timeout(200)
        R["checks"]["immersive_ctl_on_mousemove"] = page.evaluate(
            "() => document.getElementById('lb').classList.contains('ctlshow')")
        page.evaluate("() => setImmersive(false)")
        page.screenshot(path=os.path.join(RUN, "video_in_page.png"))
        R["checks"]["no_cursor_poll"] = not any("/api/cursor" in u for u in R["requests"])
        R["checks"]["no_mpvopen"] = not any("/api/mpvopen" in u for u in R["requests"])

    b.close()

srv.shutdown()
R["ok"] = all(R["checks"].values()) and not R["errors"].get("pageerror")
with open(os.path.join(RUN, "result.json"), "w", encoding="utf-8") as f:
    json.dump(R, f, ensure_ascii=False, indent=2)
print(json.dumps({k: v for k, v in R.items() if k != "requests"}, ensure_ascii=False, indent=1))
print("RUN", RUN)
