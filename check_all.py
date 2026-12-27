# -*- coding: utf-8 -*-
"""PhotoWall 一条命令自检：打包自检 + 前端 JS 语法 + 运行中页面 smoke。

用法：
    .venv\\Scripts\\python.exe check_all.py
    .venv\\Scripts\\python.exe check_all.py --skip-build      # 只查 JS 语法 + 滤镜回归 + 运行中页面
    .venv\\Scripts\\python.exe check_all.py --skip-filters    # 跳过约 50s 的滤镜回归（快速自检）
    .venv\\Scripts\\python.exe check_all.py --url http://127.0.0.1:8765
    .venv\\Scripts\\python.exe check_all.py --strict          # 透传给 check_build.py

说明：
- check_build.py 需要 dist/run 产物已构建并部署（源码比 exe 新会直接 FAIL）。
- JS 语法检查用原生 node --check，不引入 ESLint/打包链。
- filters 用隔离临时图库＋无头 Edge 跑 4×21 预设矩阵、50% 强度、全 21 预设真实导出、多输入/批量导出/编辑组合（约 50s）。
- smoke 用系统 Edge/Chrome 的无头模式抓真实 DOM，确认首屏计数不是「正在载入图库…」。
退出码：有任一 FAIL 返回 1，否则 0。
"""
import argparse
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = os.path.dirname(os.path.abspath(__file__))
HTML_SRC = os.path.join(ROOT, "app", "tag_gallery.html")
RUN_DIR = os.path.normpath(os.path.join(ROOT, "..", "run"))
CHECK_BUILD = os.path.join(ROOT, "check_build.py")
VENV_PY = os.path.join(ROOT, ".venv", "Scripts", "python.exe")


class Result:
    def __init__(self):
        self.items = []

    def add(self, ok, name, detail=""):
        self.items.append((bool(ok), name, detail))
        print(("[PASS] " if ok else "[FAIL] ") + name + ((" — " + detail) if detail else ""), flush=True)

    def failed(self):
        return [x for x in self.items if not x[0]]


def find_node():
    exe = os.environ.get("PW_NODE_EXE") or shutil.which("node")
    if exe and os.path.exists(exe):
        return exe
    cands = [
        r"C:\Program Files\nodejs\node.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\nodejs\node.exe"),
    ]
    cands += glob.glob(os.path.expandvars(
        r"%LOCALAPPDATA%\Doubao\User Data\sandbox_runtime\bases\*\node\node.exe"))
    for p in cands:
        if p and os.path.exists(p):
            return p
    return ""


def find_browser():
    cands = [
        os.environ.get("PW_BROWSER_EXE", ""),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    for p in cands:
        if p and os.path.exists(p):
            return p
    return ""


def run_build_check(res, strict=False):
    py = VENV_PY if os.path.exists(VENV_PY) else sys.executable
    cmd = [py, CHECK_BUILD]
    if strict:
        cmd.append("--strict")
    try:
        p = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=90)
    except Exception as e:
        res.add(False, "check_build.py", "跑不起来：%s" % e)
        return
    lines = [l for l in (p.stdout or "").splitlines() if l.strip()]
    tail = lines[-1] if lines else ""
    if p.returncode == 0:
        res.add(True, "check_build.py", tail)
    else:
        print((p.stdout or "")[-4000:])
        if p.stderr:
            print((p.stderr or "")[-1000:])
        res.add(False, "check_build.py", tail or ("exit=%d" % p.returncode))


def sha256_file(path):
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def run_js_check(res):
    node = find_node()
    if not node:
        res.add(False, "前端 JS 语法", "找不到 node（可设 PW_NODE_EXE）")
        return
    try:
        html = open(HTML_SRC, encoding="utf-8").read()
    except Exception as e:
        res.add(False, "前端 JS 语法", "读不到 %s：%s" % (HTML_SRC, e))
        return
    scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, re.S)
    if not scripts:
        res.add(False, "前端 JS 语法", "HTML 里没有内联 <script>")
        return
    fd, path = tempfile.mkstemp(suffix=".js", prefix="pw_check_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n;\n".join(scripts))
        p = subprocess.run([node, "--check", path], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=30)
        if p.returncode == 0:
            res.add(True, "前端 JS 语法", "%d 段内联脚本 node --check 通过" % len(scripts))
        else:
            res.add(False, "前端 JS 语法", ((p.stderr or p.stdout or "").strip()[-800:] or "node --check 失败"))
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def run_run_sync_check(res):
    """源码里的 tag_gallery.html 必须与 run 目录（含 _internal）完全一致。

    以前改完源码只同步 run 一份、忘了 _internal，或者根本没同步，程序仍然跑旧页面。
    """
    if not os.path.isdir(RUN_DIR):
        res.add(True, "运行目录页面同步", "未找到 run 目录，跳过")
        return
    if not os.path.isfile(HTML_SRC):
        res.add(False, "运行目录页面同步", "源码页面不存在：%s" % HTML_SRC)
        return
    src_hash = sha256_file(HTML_SRC)
    targets = [
        ("run", os.path.join(RUN_DIR, "tag_gallery.html")),
        ("run/_internal", os.path.join(RUN_DIR, "_internal", "tag_gallery.html")),
    ]
    missing = [name for name, p in targets if not os.path.isfile(p)]
    if missing:
        res.add(False, "运行目录页面同步", "缺少：" + "、".join(missing))
        return
    stale = [name for name, p in targets if sha256_file(p) != src_hash]
    if stale:
        res.add(False, "运行目录页面同步",
                "未同步：" + "、".join(stale) + "（请复制源码页面到 run 与 run/_internal）")
    else:
        res.add(True, "运行目录页面同步", "run 与 _internal 均与源码一致（%s）" % src_hash[:12])


def run_pure_logic_tests(res):
    node = find_node()
    if not node:
        res.add(False, "纯函数回归测试", "找不到 node（可设 PW_NODE_EXE）")
        return
    test_file = os.path.join(ROOT, "tests", "pure_logic.test.cjs")
    if not os.path.isfile(test_file):
        res.add(False, "纯函数回归测试", "缺少 %s" % test_file)
        return
    try:
        p = subprocess.run([node, "--test", test_file], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=30)
    except Exception as e:
        res.add(False, "纯函数回归测试", "跑不起来：%s" % e)
        return
    lines = [l for l in (p.stdout or "").splitlines() if l.strip()]
    tail = lines[-1] if lines else ""
    if p.returncode == 0:
        res.add(True, "纯函数回归测试", tail or "node --test 通过")
    else:
        print((p.stdout or "")[-2000:])
        print((p.stderr or "")[-1000:])
        res.add(False, "纯函数回归测试", tail or ("exit=%d" % p.returncode))


def run_sim_group_rules_test(res):
    """横向 dHash 撞车时，纵向哈希/均值哈希/宽高比校验必须把无关图挡在相似组外。"""
    script = os.path.join(ROOT, "tests", "sim_group_rules.test.py")
    if not os.path.isfile(script):
        res.add(False, "相似组规则回归", "缺少 %s" % script)
        return
    py = VENV_PY if os.path.exists(VENV_PY) else sys.executable
    try:
        p = subprocess.run([py, script], cwd=ROOT, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=60)
        lines = [l for l in (p.stdout or "").splitlines() if l.strip()]
        tail = lines[-1] if lines else ""
        if p.returncode == 0:
            res.add(True, "相似组规则回归", "2/2 通过")
        else:
            print((p.stdout or "")[-2000:])
            print((p.stderr or "")[-1000:])
            res.add(False, "相似组规则回归", tail or ("exit=%d" % p.returncode))
    except Exception as e:
        res.add(False, "相似组规则回归", "跑不起来：%s" % e)


def run_filter_regression(res):
    """4×21 预设矩阵 + 50% 强度 + 全 21 预设真实导出 + 多输入/批量/编辑组合。"""
    script = os.path.join(ROOT, "tests", "filter_regression.py")
    if not os.path.isfile(script):
        res.add(False, "滤镜回归测试", "缺少 %s" % script)
        return
    py = VENV_PY if os.path.exists(VENV_PY) else sys.executable
    fd, out_json = tempfile.mkstemp(suffix=".json", prefix="pw_filter_reg_")
    os.close(fd)
    try:
        p = subprocess.run([py, script, "--json", out_json], cwd=ROOT, capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=300)
        lines = [l for l in (p.stdout or "").splitlines() if l.strip()]
        tail = lines[-1] if lines else ""
        if p.returncode == 0:
            res.add(True, "滤镜回归测试", tail or "通过")
        else:
            fails = [l for l in lines if "[FAIL]" in l or "filter_regression:" in l]
            print("\n".join(fails[-24:]) or (p.stdout or "")[-3000:])
            if p.stderr:
                print((p.stderr or "")[-1000:])
            res.add(False, "滤镜回归测试", (fails[-1] if fails else tail) or ("exit=%d" % p.returncode))
    except subprocess.TimeoutExpired:
        res.add(False, "滤镜回归测试", "超过 300 秒未完成")
    except Exception as e:
        res.add(False, "滤镜回归测试", "跑不起来：%s" % e)
    finally:
        try:
            os.remove(out_json)
        except OSError:
            pass


def http_get(url, timeout=10):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.status, r.headers.get("Content-Type", ""), r.read()


def run_smoke(res, base):
    base = base.rstrip("/")
    # 1) 页面能开
    try:
        st, ct, raw = http_get(base + "/?smoke=1")
        html = raw.decode("utf-8", "replace")
        ok = st == 200 and 'id="count"' in html and "<script" in html
        res.add(ok, "页面能开", "GET / -> %d, %d bytes" % (st, len(raw)))
    except Exception as e:
        res.add(False, "页面能开", str(e))
        return
    # 2) /api/lib 返回正常
    try:
        st, ct, raw = http_get(base + "/api/lib")
        j = json.loads(raw.decode("utf-8", "replace"))
        ok = st == 200 and isinstance(j, dict) and j.get("ok") is True and "files" in j
        detail = "ok=%s online=%s files=%s" % (j.get("ok"), j.get("online"), j.get("files"))
        res.add(ok, "/api/lib 返回", detail)
    except Exception as e:
        res.add(False, "/api/lib 返回", str(e))
    # 3) 无头浏览器真渲染首屏计数
    browser = find_browser()
    if not browser:
        res.add(False, "首屏计数渲染", "找不到 Edge/Chrome（可设 PW_BROWSER_EXE）")
        return
    ud = tempfile.mkdtemp(prefix="pw_smoke_edge_")
    try:
        cmd = [
            browser, "--headless=new", "--disable-gpu", "--no-first-run",
            "--no-default-browser-check", "--window-size=1400,900",
            "--user-data-dir=" + ud, "--virtual-time-budget=7000",
            "--dump-dom", base + "/?smoke=1",
        ]
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=40)
        dom = p.stdout or ""
        m = re.search(r'id="count"[^>]*>(.*?)</(?:div|span)>', dom, re.S)
        chunk = m.group(1) if m else ""
        text = re.sub(r"<[^>]+>", " ", chunk)
        text = re.sub(r"\s+", " ", text).strip()
        has_count = bool(re.search(r"显示\s*[\d,]+", text)) and "正在载入图库" not in text
        has_card = 'class="card' in dom
        ok = p.returncode == 0 and has_count and has_card
        res.add(ok, "首屏计数渲染", "count=%r cards=%s" % (text[:60], "yes" if has_card else "no"))
    except subprocess.TimeoutExpired:
        res.add(False, "首屏计数渲染", "无头浏览器 40 秒超时")
    except Exception as e:
        res.add(False, "首屏计数渲染", str(e))
    finally:
        shutil.rmtree(ud, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser(description="PhotoWall 一条命令自检")
    ap.add_argument("--url", default="http://127.0.0.1:8765", help="运行中的 PhotoWall 地址")
    ap.add_argument("--skip-build", action="store_true", help="跳过 check_build.py")
    ap.add_argument("--skip-filters", action="store_true", help="跳过约 50s 的滤镜回归")
    ap.add_argument("--strict", action="store_true", help="check_build.py 用 --strict")
    args = ap.parse_args()

    res = Result()
    if not args.skip_build:
        run_build_check(res, args.strict)
    run_run_sync_check(res)
    run_js_check(res)
    run_pure_logic_tests(res)
    run_sim_group_rules_test(res)
    if not args.skip_filters:
        run_filter_regression(res)
    run_smoke(res, args.url)

    bad = res.failed()
    print("-" * 60)
    print("check_all: %d passed / %d failed" % (len(res.items) - len(bad), len(bad)))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())