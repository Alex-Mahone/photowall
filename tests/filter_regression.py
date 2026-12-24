# -*- coding: utf-8 -*-
"""PhotoWall 滤镜回归门禁（独立临时图库，不碰真实照片库）。

覆盖：
  1) 4 张典型照片 × 21 个内置预设：CPU 落定 + WebGL 对比 + 异常指标阈值
  2) 2 张照片 × 21 个预设 × 50% 强度：确认强度生效、结果与 0%/100% 不同
  3) 2 张照片 × 21 个预设全量真实 /api/export_image：导出与 CPU 预览低频一致
  4) 多输入：透明 PNG、真实 HEIC、6:1 宽幅、1:6 竖幅、160px 小图、RAW（有样本时）
  5) 导出链路：JPG 质量档、PNG、缩放 maxSide、批量导出 zip
  6) 3 组“预设 + 其它调整”组合：光色/曲线与导出对比，局部蒙版/修复点做导出冒烟

用法：
    .venv\\Scripts\\python.exe tests\\filter_regression.py
    .venv\\Scripts\\python.exe tests\\filter_regression.py --json out.json
    .venv\\Scripts\\python.exe tests\\filter_regression.py --keep   # 保留临时图库/导出失败样本
退出码：0 全过；1 有失败项；参数/环境错误非 0。
"""
import argparse
import base64
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = pathlib.Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "app"
HTML_SRC = APP_DIR / "tag_gallery.html"
FIX_DIR = pathlib.Path(__file__).resolve().parent / "fixtures" / "filters"

# 阈值按当前渲染管线实测留出余量；改动滤镜代码时若触发，先确认不是预期风格变化。
THRESH = {
    "gl_diff": 12.0,        # WebGL 预览 vs CPU 落定，32×48 采样平均通道差 /255
    "gl_max": 45,           # 同上单通道最大差
    "clip_pct": 5.0,        # 高光裁剪（RGB 均 >=250）上限 %
    "black_pct": 50.0,      # 死黑（RGB 均 <=5）上限 %
    "blue_pct": 2.0,        # 强偏蓝块占比上限 %（自然蓝天通常远低于此）
    "green_pct": 2.0,       # 强偏绿块占比上限 %
    "min_std": 8.0,         # 输出不能接近纯色
    "min_mean": 12.0,
    "max_mean": 243.0,
    "strength_diff": 0.25,  # 50% 相对 0%/100% 的最小平均差（缩略图 /255）
    "export_lowfreq": 3.2,  # 导出 vs 预览 160px 低频平均差 /255
    "export_mae": 6.5,      # 导出 vs 预览整图平均差 /255
    "mono_chroma": 1.5,     # 黑白预设导出 R/G/B 均值最大差 /255
}

TYPICAL = [
    ("sunset_boat", "sunset_boat.jpg", "高反差夕阳海面"),
    ("portrait_cake", "portrait_cake.jpg", "室内人像肤色"),
    ("park_lake", "park_lake.jpg", "公园绿植湖水"),
    ("industrial_sky", "industrial_sky.jpg", "工业钢构蓝天"),
]
STRENGTH_IMGS = ["portrait_cake", "park_lake"]
EXPORT_IMGS = ["sunset_boat", "portrait_cake"]
EXTRA_INPUTS = [
    ("transparent.png", "透明 PNG"),
    ("real.heic", "真实 HEIC"),
    ("pano_wide.jpg", "6:1 宽幅"),
    ("tall_portrait.jpg", "1:6 竖幅"),
    ("tiny.jpg", "160px 小图"),
]
# ip_silver「银色」带暖调色彩分级，是暖调黑白，不按中性灰阶校验。
MONO_PRESETS = {"acros", "trix400", "hp5", "ip_mono", "ip_noir"}
RAW_CANDIDATES = [
    os.environ.get("PW_TEST_RAW", ""),
    r"C:\Users\Jeff\Pictures\整理库\01_拍摄照片\2023\2023-03\_DSC2804.ARW",
]


def log(msg):
    print(msg, flush=True)


def free_port():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def find_raw():
    for p in RAW_CANDIDATES:
        if p and os.path.isfile(p):
            return pathlib.Path(p)
    return None


def prepare_library(tmp):
    data = tmp / "data"
    lib = tmp / "lib" / "01_拍摄照片" / "2026" / "2026-12"
    data.mkdir(parents=True, exist_ok=True)
    lib.mkdir(parents=True, exist_ok=True)
    shutil.copy2(HTML_SRC, data / "tag_gallery.html")
    copied = []
    for fn in [x[1] for x in TYPICAL] + [x[0] for x in EXTRA_INPUTS]:
        src = FIX_DIR / fn
        if not src.is_file():
            raise RuntimeError("缺少测试夹具：%s" % src)
        shutil.copy2(src, lib / fn)
        copied.append(fn)
    raw = find_raw()
    if raw:
        shutil.copy2(raw, lib / raw.name)
        copied.append(raw.name)
    with open(data / "libs.json", "w", encoding="utf-8") as f:
        json.dump({"items": [{"name": "filter_fixtures", "path": str(tmp / "lib")}], "current": 0}, f, ensure_ascii=False)
    return data, lib, raw, copied


def serve_child(args):
    os.environ["PHOTOWALL_DATA_DIR"] = args.data_dir
    sys.path.insert(0, str(APP_DIR))
    import tag_server as ts  # noqa: E402
    ts.init_db()
    from http.server import ThreadingHTTPServer
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), ts.Handler)
    print("FILTER_TEST_SERVER_READY files=%d" % len(ts.FILES), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    
    
def wait_server(base, proc, log_path, timeout=60):
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        if proc.poll() is not None:
            txt = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""
            raise RuntimeError("测试服务提前退出（%s）：%s" % (proc.returncode, txt[-1500:]))
        try:
            with urllib.request.urlopen(base + "/api/lib", timeout=3) as r:
                j = json.loads(r.read().decode("utf-8", "replace"))
                if j.get("ok") and j.get("files"):
                    return j
        except Exception as e:
            last = str(e)
        time.sleep(0.4)
    txt = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""
    raise RuntimeError("测试服务 60s 未就绪（%s）：%s" % (last, txt[-1500:]))


def http_post_json(base, path, payload, timeout=180):
    req = urllib.request.Request(base + path, data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.headers.get("Content-Type", ""), r.read()
    except urllib.error.HTTPError as e:
        txt = e.read().decode("utf-8", "replace")[:400]
        raise RuntimeError("HTTP %d：%s" % (e.code, txt))


def http_export(base, item_id, edit, fmt="jpg", max_side=1024, quality=95):
    body = json.dumps({
        "id": item_id,
        "opts": {"format": fmt, "quality": quality, "maxSide": max_side, "keepExif": False},
        "edit": edit,
    }).encode("utf-8")
    req = urllib.request.Request(base + "/api/export_image", data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            raw = r.read()
            ctype = r.headers.get("Content-Type", "")
            if "json" in ctype:
                raise RuntimeError("导出接口返回 JSON：%s" % raw.decode("utf-8", "replace")[:300])
            return raw, ctype
    except urllib.error.HTTPError as e:
        txt = e.read().decode("utf-8", "replace")[:400]
        raise RuntimeError("HTTP %d：%s" % (e.code, txt))


def decode_image(raw):
    from PIL import Image
    import pillow_heif
    pillow_heif.register_heif_opener()
    im = Image.open(io.BytesIO(raw))
    im.load()
    return im


def b64_image(data_url):
    return base64.b64decode(data_url.split(",", 1)[1])


def lowfreq_diff(a_img, b_img, width=160):
    from PIL import Image
    import numpy as np
    w = width
    h = max(1, round(w * max(1, a_img.height) / max(1, a_img.width)))
    a = np.asarray(a_img.convert("RGB").resize((w, h), Image.Resampling.LANCZOS), dtype=np.float32)
    b = np.asarray(b_img.convert("RGB").resize((w, h), Image.Resampling.LANCZOS), dtype=np.float32)
    return float(np.abs(a - b).mean())


def mae(a_img, b_img):
    import numpy as np
    if a_img.size != b_img.size:
        a_img = a_img.resize(b_img.size, 0)
    a = np.asarray(a_img.convert("RGB"), dtype=np.float32)
    b = np.asarray(b_img.convert("RGB"), dtype=np.float32)
    return float(np.abs(a - b).mean())


METRICS_JS = r"""
() => {
  const cv=document.getElementById('emCanvas');
  const tw=360, th=Math.max(1,Math.round(tw*cv.height/Math.max(1,cv.width)));
  const oc=document.createElement('canvas'); oc.width=tw; oc.height=th;
  const oct=oc.getContext('2d',{willReadFrequently:true}); oct.drawImage(cv,0,0,tw,th);
  const dat=oct.getImageData(0,0,tw,th).data;
  let n=tw*th, sl=0, sl2=0, sclip=0, sblack=0, ssat=0, blue=0, red=0, green=0;
  for(let i=0;i<dat.length;i+=4){
    const r=dat[i],g=dat[i+1],bl=dat[i+2];
    const lum=.2126*r+.7152*g+.0722*bl;
    sl+=lum; sl2+=lum*lum;
    if(r>=250&&g>=250&&bl>=250) sclip++;
    if(r<=5&&g<=5&&bl<=5) sblack++;
    const mx=Math.max(r,g,bl), mn=Math.min(r,g,bl); ssat+=mx>0?(mx-mn)/mx:0;
    if(bl>r+80&&bl>g+60) blue++;
    if(r>g+80&&r>bl+60) red++;
    if(g>r+60&&g>bl+40) green++;
  }
  const mean=sl/n, std=Math.sqrt(Math.max(0,sl2/n-mean*mean));
  let glDiff=null, glMax=null, glOk=false;
  try{
    glOk=edGlDrawLook();
    if(glOk){
      const g=emGl, gl=g.gl, W=g.cv.width, H=g.cv.height;
      const buf=new Uint8Array(W*H*4);
      gl.readPixels(0,0,W,H,gl.RGBA,gl.UNSIGNED_BYTE,buf);
      const cd=cv.getContext('2d').getImageData(0,0,W,H).data;
      let sum=0, cnt=0, mx=0;
      for(let gy=0;gy<32;gy++) for(let gx=0;gx<48;gx++){
        const x=Math.floor((gx+.5)*W/48), y=Math.floor((gy+.5)*H/32);
        const ci=(y*W+x)*4, gi=((H-1-y)*W+x)*4;
        for(let c=0;c<3;c++){const d=Math.abs(cd[ci+c]-buf[gi+c]); sum+=d; if(d>mx)mx=d; cnt++;}
      }
      glDiff=sum/cnt; glMax=mx;
    }
  }catch(e){glOk=false;}
  const url=oc.toDataURL('image/jpeg',0.85);
  return {
    url,
    metrics:{
      mean:+mean.toFixed(2), std:+std.toFixed(2),
      clip:+(sclip/n*100).toFixed(3), black:+(sblack/n*100).toFixed(3),
      sat:+(ssat/n).toFixed(3),
      blue:+(blue/n*100).toFixed(3), red:+(red/n*100).toFixed(3), green:+(green/n*100).toFixed(3)
    },
    glOk, glDiff:glDiff===null?null:+glDiff.toFixed(3), glMax
  };
}
"""

FLUSH_JS = r"""
() => {
  if(ED._prevRaf){cancelAnimationFrame(ED._prevRaf);ED._prevRaf=0;}
  if(ED._settleTimer){clearTimeout(ED._settleTimer);ED._settleTimer=0;}
  edPreviewLook();
}
"""

CAPTURE_CPU_JS = r"""
() => {
  const cv=document.getElementById('emCanvas');
  const W=cv.width, H=cv.height;
  const c=document.createElement('canvas'); c.width=W; c.height=H;
  const x=c.getContext('2d'); x.imageSmoothingEnabled=true; x.imageSmoothingQuality='high';
  x.drawImage(cv,0,0,W,H);
  return {url:c.toDataURL('image/jpeg',0.95), w:W, h:H};
}
"""

SNAP_SMALL_JS = r"""
() => {
  const cv=document.getElementById('emCanvas');
  const tw=320, th=Math.max(1,Math.round(tw*cv.height/Math.max(1,cv.width)));
  const c=document.createElement('canvas'); c.width=tw; c.height=th;
  const x=c.getContext('2d'); x.drawImage(cv,0,0,tw,th);
  return c.toDataURL('image/jpeg',0.85);
}
"""


def metrics_bad(m, color_gate=True):
    reasons = []
    if m["std"] < THRESH["min_std"]:
        reasons.append("std=%.2f<%.2f" % (m["std"], THRESH["min_std"]))
    if not (THRESH["min_mean"] <= m["mean"] <= THRESH["max_mean"]):
        reasons.append("mean=%.2f" % m["mean"])
    checks = [("clip", THRESH["clip_pct"]), ("black", THRESH["black_pct"])]
    if color_gate:
        checks += [("blue", THRESH["blue_pct"]), ("green", THRESH["green_pct"])]
    for k, lim in checks:
        if m[k] > lim:
            reasons.append("%s=%.2f%%>%.2f%%" % (k, m[k], lim))
    return reasons


def run(args):
    from playwright.sync_api import sync_playwright
    import pillow_heif
    pillow_heif.register_heif_opener()

    tmp = pathlib.Path(tempfile.mkdtemp(prefix="pw_filter_reg_"))
    proc = None
    browser = None
    pw = None
    report = {"sections": {}, "failures": [], "started": time.strftime("%Y-%m-%d %H:%M:%S")}
    try:
        data, lib, raw_path, copied = prepare_library(tmp)
        port = free_port()
        base = "http://127.0.0.1:%d" % port
        log_path = tmp / "server.log"
        logf = open(log_path, "w", encoding="utf-8")
        proc = subprocess.Popen(
            [sys.executable, str(pathlib.Path(__file__).resolve()), "--serve",
             "--data-dir", str(data), "--port", str(port)],
            cwd=str(ROOT), stdout=logf, stderr=subprocess.STDOUT, text=True,
        )
        wait_server(base, proc, log_path)
        log("[OK] 隔离测试服务已就绪：%d 个夹具，端口 %d" % (len(copied), port))

        def fail(section, msg):
            report["failures"].append({"section": section, "msg": msg})
            log("  [FAIL] %s — %s" % (section, msg))

        def ok_section(section, detail):
            report["sections"][section] = {"ok": not any(f["section"] == section for f in report["failures"]), "detail": detail}
            log("[%s] %s — %s" % ("PASS" if report["sections"][section]["ok"] else "FAIL", section, detail))

        pw = sync_playwright().start()
        try:
            browser = pw.chromium.launch(headless=True, channel="msedge", args=["--disable-lcd-text"])
        except Exception:
            browser = pw.chromium.launch(headless=True)
        pg = browser.new_page(viewport={"width": 1440, "height": 900})
        page_errors = []
        pg.on("pageerror", lambda e: page_errors.append(str(e)))
        pg.goto(base + "/?scope=all", wait_until="domcontentloaded")
        pg.wait_for_function("() => typeof DATA !== 'undefined' && DATA.length>0", timeout=60000)
        pg.wait_for_timeout(600)
        presets = pg.evaluate("() => EM_PRESETS.map(p=>({id:p.id,name:p.name}))")
        pid_list = [p["id"] for p in presets]
        if len(presets) != 21:
            fail("presets", "预设数量不是 21：%d" % len(presets))
        items = pg.evaluate("() => DATA.map(x=>({id:x.id,name:x.name||''}))")
        id_by_name = {os.path.basename(x["name"]): x["id"] for x in items}
        missing = [fn for fn in copied if fn not in id_by_name]
        if missing:
            raise RuntimeError("图库未识别夹具：%s；已识别：%s" % (missing, sorted(id_by_name)))

        def open_editor(fn):
            iid = id_by_name[fn]
            pg.evaluate("()=>{if(ED.open)closeEditor(true);}")
            pg.evaluate("(id)=>{openEditor(byId(id));}", iid)
            pg.wait_for_function("(id) => ED.open && ED.id===id && ED.img && ED.baseCanvas && ED.baseCanvas.width>0",
                                 arg=iid, timeout=30000)
            pg.wait_for_timeout(350)
            return iid

        def flush():
            pg.evaluate(FLUSH_JS)
            pg.wait_for_timeout(40)

        def apply_preset(pid):
            pg.evaluate("(pid)=>{edApplyPreset(pid,true);}", pid)
            flush()

        # ---------- 1. 典型照片 × 21 预设矩阵 ----------
        sec = "典型图×21预设矩阵"
        t0 = time.time()
        matrix = {}
        maxes = {"glDiff": 0.0, "glMax": 0, "clip": 0.0, "black": 0.0, "blue": 0.0, "green": 0.0}
        for key, fn, label in TYPICAL:
            open_editor(fn)
            matrix[key] = []
            for pinfo in presets:
                pid = pinfo["id"]
                apply_preset(pid)
                r = pg.evaluate(METRICS_JS)
                m = r["metrics"]
                for k in maxes:
                    v = r.get(k) if k in ("glDiff", "glMax") else m.get(k)
                    if v is not None:
                        maxes[k] = max(maxes[k], v)
                bad = metrics_bad(m)
                if not r["glOk"] or r["glDiff"] is None:
                    bad.append("WebGL 未成功出图")
                else:
                    if r["glDiff"] > THRESH["gl_diff"]:
                        bad.append("glDiff=%.2f>%.2f" % (r["glDiff"], THRESH["gl_diff"]))
                    if r["glMax"] > THRESH["gl_max"]:
                        bad.append("glMax=%d>%d" % (r["glMax"], THRESH["gl_max"]))
                if bad:
                    fail(sec, "%s × %s：%s" % (key, pid, "，".join(bad)))
                matrix[key].append({"preset": pid, **m, "glOk": r["glOk"], "glDiff": r["glDiff"], "glMax": r["glMax"]})
            log("  matrix %s（%s）完成 %d/%d，累计 %.1fs" % (key, label, len(matrix), len(TYPICAL), time.time() - t0))
        report["matrix"] = matrix
        report["matrix_max"] = maxes
        ok_section(sec, "%d 样本；最大 glDiff=%.2f / glMax=%d / clip=%.2f%% / black=%.2f%% / blue=%.2f%% / green=%.2f%%" % (
            len(TYPICAL) * len(presets), maxes["glDiff"], maxes["glMax"], maxes["clip"], maxes["black"], maxes["blue"], maxes["green"]))

        # ---------- 2. 每个预设 50% 强度 ----------
        sec = "每预设50%强度"
        t0 = time.time()
        min_half = (999.0, "")
        min_vs_full = (999.0, "")
        for key in STRENGTH_IMGS:
            fn = dict((k, f) for k, f, _ in TYPICAL)[key]
            open_editor(fn)
            pg.evaluate("()=>{edResetAll();}")
            flush()
            base_im = decode_image(b64_image(pg.evaluate(SNAP_SMALL_JS)))
            for pinfo in presets:
                pid = pinfo["id"]
                apply_preset(pid)
                full_im = decode_image(b64_image(pg.evaluate(SNAP_SMALL_JS)))
                full_pay = pg.evaluate("()=>edLookPayloadFromState()")
                pg.evaluate("(pid)=>{ED.presetStrength=50;edApplyPreset(pid,{keepStrength:true,noHistory:true});}", pid)
                flush()
                half_im = decode_image(b64_image(pg.evaluate(SNAP_SMALL_JS)))
                half_pay = pg.evaluate("()=>edLookPayloadFromState()")
                if full_pay == half_pay:
                    fail(sec, "%s × %s：50%% 与 100%% 参数完全相同" % (key, pid))
                dh = lowfreq_diff(base_im, half_im)
                df = lowfreq_diff(half_im, full_im)
                if dh < min_half[0]:
                    min_half = (dh, "%s×%s" % (key, pid))
                if df < min_vs_full[0]:
                    min_vs_full = (df, "%s×%s" % (key, pid))
                if dh < THRESH["strength_diff"]:
                    fail(sec, "%s × %s：50%% 相对原图几乎无变化 diff=%.3f" % (key, pid, dh))
                if df < THRESH["strength_diff"]:
                    fail(sec, "%s × %s：50%% 与 100%% 几乎无差别 diff=%.3f" % (key, pid, df))
        report["strength"] = {"min_vs_base": round(min_half[0], 3), "min_vs_full": round(min_vs_full[0], 3)}
        ok_section(sec, "%d 样本；50%% 相对原图最小差 %.2f（%s），相对 100%% 最小差 %.2f（%s）" % (
            len(STRENGTH_IMGS) * len(presets), min_half[0], min_half[1], min_vs_full[0], min_vs_full[1]))

        # ---------- 3. 全 21 预设真实导出 vs 前端预览 ----------
        sec = "全预设真实导出对比"
        t0 = time.time()
        exp_rows = []
        worst_low = (0.0, "")
        worst_mae = (0.0, "")
        worst_mono = (0.0, "")
        for key in EXPORT_IMGS:
            fn = dict((k, f) for k, f, _ in TYPICAL)[key]
            iid = open_editor(fn)
            for pinfo in presets:
                pid = pinfo["id"]
                apply_preset(pid)
                cap = pg.evaluate(CAPTURE_CPU_JS)
                cpu_im = decode_image(b64_image(cap["url"]))
                edit = pg.evaluate("()=>edLookPayloadFromState()")
                raw, _ctype = http_export(base, iid, edit, fmt="jpg", max_side=1024, quality=95)
                exp_im = decode_image(raw)
                if exp_im.size != cpu_im.size:
                    fail(sec, "%s × %s：尺寸不一致 cpu=%s api=%s" % (key, pid, cpu_im.size, exp_im.size))
                    continue
                lf = lowfreq_diff(cpu_im, exp_im, 160)
                ma = mae(cpu_im, exp_im)
                if lf > worst_low[0]:
                    worst_low = (lf, "%s×%s" % (key, pid))
                if ma > worst_mae[0]:
                    worst_mae = (ma, "%s×%s" % (key, pid))
                mono_diff = 0.0
                if pid in MONO_PRESETS:
                    import numpy as np
                    arr = np.asarray(exp_im.convert("RGB"), dtype=np.float32).mean(axis=(0, 1))
                    mono_diff = float(arr.max() - arr.min())
                    if mono_diff > worst_mono[0]:
                        worst_mono = (mono_diff, "%s×%s" % (key, pid))
                    if mono_diff > THRESH["mono_chroma"]:
                        fail(sec, "%s × %s：黑白预设导出偏色，通道均值差 %.2f" % (key, pid, mono_diff))
                if lf > THRESH["export_lowfreq"]:
                    fail(sec, "%s × %s：低频差 %.2f>%.2f" % (key, pid, lf, THRESH["export_lowfreq"]))
                if ma > THRESH["export_mae"]:
                    fail(sec, "%s × %s：整体 MAE %.2f>%.2f" % (key, pid, ma, THRESH["export_mae"]))
                exp_rows.append({"img": key, "preset": pid, "lowfreq": round(lf, 3), "mae": round(ma, 3), "mono": round(mono_diff, 3)})
            log("  export parity %s 完成，累计 %.1fs" % (key, time.time() - t0))
        report["export"] = exp_rows
        ok_section(sec, "%d 次导出；最大低频差 %.2f/255（%s），最大 MAE %.2f/255（%s），黑白最大通道均值差 %.2f" % (
            len(exp_rows), worst_low[0], worst_low[1], worst_mae[0], worst_mae[1], worst_mono[0]))

        # ---------- 4. 多输入类型 ----------
        sec = "多输入格式与画幅"
        extras = []
        for fn, label in EXTRA_INPUTS:
            iid = open_editor(fn)
            apply_preset("ip_vivid")
            r = pg.evaluate(METRICS_JS)
            m = r["metrics"]
            bad = metrics_bad(m, color_gate=False)
            if bad:
                fail(sec, "%s 预览异常：%s" % (fn, "，".join(bad)))
            edit = pg.evaluate("()=>edLookPayloadFromState()")
            if fn == "transparent.png":
                raw, _ = http_export(base, iid, edit, fmt="png", max_side=1024, quality=95)
                out = decode_image(raw)
                if out.mode != "RGBA":
                    fail(sec, "透明 PNG 导出丢失 RGBA：mode=%s" % out.mode)
                else:
                    import numpy as np
                    al = np.asarray(out.getchannel("A"))
                    if al.min() > 10 or al.max() < 240:
                        fail(sec, "透明 PNG 导出 alpha 范围异常：min=%d max=%d" % (al.min(), al.max()))
            else:
                raw, _ = http_export(base, iid, edit, fmt="jpg", max_side=1024, quality=95)
                out = decode_image(raw)
                if fn in ("pano_wide.jpg", "tall_portrait.jpg", "tiny.jpg"):
                    src_im = decode_image((FIX_DIR / fn).read_bytes())
                    ra0 = src_im.width / max(1, src_im.height)
                    ra1 = out.width / max(1, out.height)
                    if abs(ra0 - ra1) / max(ra0, 1e-6) > 0.02:
                        fail(sec, "%s 导出画幅比例变化：%.3f → %.3f（%s）" % (fn, ra0, ra1, out.size))
                if out.width < 2 or out.height < 2 or out.width > 1024 or out.height > 1024:
                    fail(sec, "%s 导出尺寸异常：%s" % (fn, out.size))
            extras.append({"file": fn, "label": label, "preview": m, "glOk": r["glOk"]})
            log("  extra %s（%s）完成" % (fn, label))
        if raw_path:
            fn = raw_path.name
            iid = id_by_name[fn]
            pg.evaluate("()=>{if(ED.open)closeEditor(true);}")
            pg.evaluate("(id)=>{openEditor(byId(id));}", iid)
            pg.wait_for_timeout(180)
            raw_ui = pg.evaluate("()=>({closed:!ED.open, toast:(document.getElementById('toast')||{}).textContent||''})")
            if not raw_ui["closed"] or "RAW 原片暂不支持" not in raw_ui["toast"]:
                fail(sec, "RAW 未按设计拦截：closed=%s toast=%r" % (raw_ui["closed"], raw_ui["toast"][:80]))
            # 单张导出接口也应明确拒绝，而不是 500 traceback
            req = urllib.request.Request(
                base + "/api/export_image",
                data=json.dumps({"id": iid, "opts": {"format": "jpg", "maxSide": 512}}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            try:
                with urllib.request.urlopen(req, timeout=30) as rr:
                    body = rr.read().decode("utf-8", "replace")
                    ctype = rr.headers.get("Content-Type", "")
                    if "json" not in ctype or "RAW" not in body:
                        fail(sec, "RAW 导出接口未返回明确拒绝：%s %s" % (rr.status, body[:120]))
            except urllib.error.HTTPError as e:
                fail(sec, "RAW 导出接口返回 HTTP %d：%s" % (e.code, e.read().decode("utf-8", "replace")[:160]))
            extras.append({"file": fn, "label": "真实 RAW（%s，按设计拦截）" % raw_path.name,
                           "blocked": raw_ui["closed"], "toast": raw_ui["toast"]})
            log("  extra RAW %s：前端明确拦截 + 接口明确拒绝（按设计不支持直接编辑 RAW）" % fn)
        else:
            log("  [SKIP] RAW 样本不存在（可设 PW_TEST_RAW）；其余多输入已覆盖")
        report["extras"] = extras
        ok_section(sec, "%d 种输入（含 %s）预览与导出通过" % (len(extras), "RAW" if raw_path else "无 RAW 样本"))

        # ---------- 5. 导出格式/质量/缩放/批量 ----------
        sec = "导出格式/缩放/批量"
        iid = open_editor("portrait_cake.jpg")
        apply_preset("portra400")
        cap = pg.evaluate(CAPTURE_CPU_JS)
        cpu_im = decode_image(b64_image(cap["url"]))
        edit = pg.evaluate("()=>edLookPayloadFromState()")
        fmt_results = []
        sizes = {}
        for fmt, q, ms, tag in [("jpg", 95, 1024, "jpg-q95"), ("jpg", 82, 1024, "jpg-q82"),
                                ("png", 95, 1024, "png"), ("jpg", 95, 400, "jpg-400")]:
            raw, _ = http_export(base, iid, edit, fmt=fmt, max_side=ms, quality=q)
            out = decode_image(raw)
            sizes[tag] = len(raw)
            ref = cpu_im
            if ms < max(cpu_im.size):
                ref = cpu_im.copy()
                ref.thumbnail((ms, ms), 3)
            if max(out.size) > ms:
                fail(sec, "%s 输出超过 maxSide=%d：%s" % (tag, ms, out.size))
            if fmt == "png" and raw[:8] != b"\x89PNG\r\n\x1a\n":
                fail(sec, "%s 不是有效 PNG 头" % tag)
            if fmt == "jpg" and raw[:2] != b"\xff\xd8":
                fail(sec, "%s 不是有效 JPEG 头" % tag)
            lf = lowfreq_diff(ref, out, 160)
            if lf > THRESH["export_lowfreq"]:
                fail(sec, "%s 与预览低频差 %.2f>%.2f" % (tag, lf, THRESH["export_lowfreq"]))
            fmt_results.append({"tag": tag, "bytes": len(raw), "size": list(out.size), "lowfreq": round(lf, 3)})
        if sizes["jpg-q82"] >= sizes["jpg-q95"]:
            fail(sec, "JPEG q82 体积未小于 q95：%d vs %d" % (sizes["jpg-q82"], sizes["jpg-q95"]))

        batch_ids = [id_by_name["sunset_boat.jpg"], id_by_name["portrait_cake.jpg"]]
        st, ctype, raw = http_post_json(base, "/api/export_batch", {
            "ids": batch_ids,
            "opts": {"format": "jpg", "quality": 90, "maxSide": 512, "keepExif": False},
        })
        import zipfile
        try:
            zf = zipfile.ZipFile(io.BytesIO(raw))
            names = zf.namelist()
            if len(names) != 2:
                fail(sec, "批量导出 zip 应有 2 张，实际 %d：%s" % (len(names), names))
            for n in names:
                zim = decode_image(zf.read(n))
                if max(zim.size) > 512 or min(zim.size) < 2:
                    fail(sec, "批量导出 %s 尺寸异常：%s" % (n, zim.size))
            batch_info = {"bytes": len(raw), "files": names}
        except Exception as e:
            fail(sec, "批量导出 zip 无法读取：%s" % e)
            batch_info = {"error": str(e)}
        report["export_formats"] = {"items": fmt_results, "batch": batch_info}
        ok_section(sec, "JPG q95/q82、PNG、缩放 400、批量 2 张均通过；q82=%dB < q95=%dB" % (
            sizes["jpg-q82"], sizes["jpg-q95"]))

        # ---------- 6. 预设 + 其它调整组合 ----------
        sec = "预设+其它调整组合"
        combos = []
        iid = open_editor("portrait_cake.jpg")

        def compare_export(tag):
            cap = pg.evaluate(CAPTURE_CPU_JS)
            cpu_im = decode_image(b64_image(cap["url"]))
            edit = pg.evaluate("()=>edLookPayloadFromState()")
            raw, _ = http_export(base, iid, edit, fmt="jpg", max_side=1024, quality=95)
            exp_im = decode_image(raw)
            if exp_im.size != cpu_im.size:
                fail(sec, "%s：导出尺寸 %s != 预览 %s" % (tag, exp_im.size, cpu_im.size))
                return
            lf = lowfreq_diff(cpu_im, exp_im, 160)
            ma = mae(cpu_im, exp_im)
            if lf > THRESH["export_lowfreq"] or ma > THRESH["export_mae"]:
                fail(sec, "%s：预览/导出不一致 lowfreq=%.2f mae=%.2f" % (tag, lf, ma))
            combos.append({"combo": tag, "lowfreq": round(lf, 3), "mae": round(ma, 3)})

        # A: 预设 + 光色/细节多滑杆
        apply_preset("portra400")
        pg.evaluate("""()=>{
          const t=ED.tone;
          t.exp=+Math.max(-2,Math.min(2,(+t.exp||0)+0.3)).toFixed(2);
          t.con=Math.max(-100,Math.min(100,(+t.con||0)+12));
          t.sh=Math.max(-100,Math.min(100,(+t.sh||0)+15));
          t.clar=Math.max(-100,Math.min(100,(+t.clar||0)+18));
          t.sharp=Math.max(0,Math.min(100,(+t.sharp||0)+25));
          t.nrL=Math.min(100,(+t.nrL||0)+18);
          t.grain=Math.min(100,(+t.grain||0)+10);
          edSyncToneControls();
        }""")
        flush()
        compare_export("Portra400+光色/细节")

        # B: 预设 + 曲线
        open_editor("portrait_cake.jpg")
        apply_preset("chrome")
        pg.evaluate("""()=>{
          ED.curves.rgb=[[0,0],[64,58],[128,142],[192,202],[255,255]];
          ED.curves.b=[[0,0],[128,120],[255,255]];
          edPaintCurve();
        }""")
        flush()
        compare_export("ClassicChrome+曲线")

        # C: 预设 + 径向蒙版 + 污点修复（局部管线只做导出冒烟，要求成图有效且与仅预设不同）
        open_editor("portrait_cake.jpg")
        apply_preset("ip_vivid")
        cap0 = pg.evaluate(CAPTURE_CPU_JS)
        im0 = decode_image(b64_image(cap0["url"]))
        edit_plain = pg.evaluate("()=>edBuildPayload()")
        raw0, _ = http_export(base, iid, edit_plain, fmt="png", max_side=1024, quality=95)
        out0 = decode_image(raw0)
        pg.evaluate("""()=>{
          ED.masks=[{kind:'radial',cx:.5,cy:.5,rx:.28,ry:.28,feather:.35,exp:.45,temp:0,sat:0,clar:0,sharp:0,invert:false}];
          ED.spots=[{x:.32,y:.42,r:.025,mode:'heal'}];
          edSyncLocalButtons(); edRenderLocalLists(); edPaintMasks();
        }""")
        flush()
        cap1 = pg.evaluate(CAPTURE_CPU_JS)
        im1 = decode_image(b64_image(cap1["url"]))
        edit_full = pg.evaluate("()=>edBuildPayload()")
        raw, _ = http_export(base, iid, edit_full, fmt="png", max_side=1024, quality=95)
        out = decode_image(raw)
        import numpy as np
        arr = np.asarray(out.convert("RGB"), dtype=np.float32)
        if out.width < 2 or out.height < 2 or float(arr.std()) < 3.0 or float(arr.mean()) < 5.0:
            fail(sec, "Vivid+径向蒙版+修复点：导出结果接近空白或尺寸异常 %s" % (out.size,))
        d = lowfreq_diff(im0, im1, 160)
        if d < 0.2:
            fail(sec, "Vivid+径向蒙版+修复点：预览几乎无变化 diff=%.3f" % d)
        de = lowfreq_diff(out0, out, 160)
        if de < 0.1:
            fail(sec, "Vivid+径向蒙版+修复点：导出几乎未应用局部调整 diff=%.3f" % de)
        combos.append({"combo": "Vivid+径向蒙版+修复点", "smoke_only": True,
                       "preview_diff": round(d, 3), "export_diff": round(de, 3), "export_size": list(out.size)})
        report["combos"] = combos
        ok_section(sec, "%d 组（2 组像素对比 + 1 组局部编辑导出冒烟，局部调整导出差 %.2f）" % (len(combos), de))

        if page_errors:
            fail("页面错误", "%d 条：%s" % (len(page_errors), page_errors[:3]))
        else:
            report["sections"]["页面错误"] = {"ok": True, "detail": "0 条"}
            log("[PASS] 页面错误 — 0 条")

        report["elapsed_s"] = round(time.time() - report.get("_t0", time.time()), 1)
        return report
    finally:
        try:
            if browser is not None:
                browser.close()
        except Exception:
            pass
        try:
            pw.stop()
        except Exception:
            pass
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
        if args.keep:
            log("[KEEP] 临时目录保留：%s" % tmp)
        else:
            shutil.rmtree(tmp, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser(description="PhotoWall 滤镜回归")
    ap.add_argument("--serve", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--data-dir", default="", help=argparse.SUPPRESS)
    ap.add_argument("--port", type=int, default=0, help=argparse.SUPPRESS)
    ap.add_argument("--json", default="", help="把结果写入 JSON 文件")
    ap.add_argument("--keep", action="store_true", help="保留临时目录")
    args = ap.parse_args()
    if args.serve:
        serve_child(args)
        return 0
    started = time.time()
    try:
        report = run(args)
        report["elapsed_s"] = round(time.time() - started, 1)
    except Exception as e:
        import traceback
        traceback.print_exc()
        log("[FAIL] 滤镜回归运行异常：%s" % e)
        return 2
    if args.json:
        pathlib.Path(args.json).write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    bad = report.get("failures") or []
    print("-" * 60)
    print("filter_regression: %d sections / %d failures / %.1fs" % (
        len(report.get("sections", {})), len(bad), report.get("elapsed_s", 0)))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())