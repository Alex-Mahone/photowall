# -*- coding: utf-8 -*-
"""打包产物自检：确认 run\\PhotoWall.exe 真的带上了当前源码。

为什么需要它：tag_server.py / desktop_app.py 被 PyInstaller 编进 exe 内部，
磁盘上 run\\tag_server.py 那份副本永远不会被加载。只在源码层跑通测试，
接口在 exe 里可能根本不存在——"源码绿、产物红"。

用法：
    .venv\\Scripts\\python.exe check_build.py            # 全部检查（含真起进程）
    .venv\\Scripts\\python.exe check_build.py --skip-runtime

退出码：有 FAIL 返回 1，否则 0。WARN 不影响退出码。
"""
import argparse
import hashlib
import json
import marshal
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import types
import urllib.error
import urllib.request

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = os.path.dirname(os.path.abspath(__file__))          # src\
PROJ = os.path.dirname(ROOT)                                # 仓库根（run\ 在这一层）
APP = os.path.join(ROOT, "app")
EXE = os.path.join(PROJ, "run", "PhotoWall.exe")
EXE_DIST = os.path.join(ROOT, "dist", "PhotoWall", "PhotoWall.exe")
HTML_SRC = os.path.join(APP, "tag_gallery.html")
HTML_RUN = os.path.join(PROJ, "run", "tag_gallery.html")
HTML_FALLBACK = os.path.join(PROJ, "run", "_internal", "tag_gallery.html")
VERSION_INFO = os.path.join(ROOT, "version_info.txt")

PORTS = list(range(8765, 8785))
MTIME_TOL = 2.0          # 秒；文件系统时间精度与构建耗时都不该卡得太死

# 打包链路里必须新鲜的文件（改了这些不重打包 = 产物是旧的）
PACKED = [
    (os.path.join(APP, "desktop_app.py"), "入口脚本（单实例/黑屏修复都在这）"),
    (os.path.join(APP, "tag_server.py"), "服务端（接口都在这）"),
    (VERSION_INFO, "版本资源"),
    (os.path.join(ROOT, "build.spec"), "打包配置"),
]

# —— 断言用的特征串：换了实现记得同步改这里 ——
NEED_TAG_SERVER = [
    "/api/import_scan",
    "/api/import_start",
    "/api/import_progress",
    "/api/import_fs",
    "这是整个磁盘的根目录，请选里面的具体文件夹",
    "不能导入整理库自己（请选库外的文件夹）",
    "这个文件夹里没有可导入的图片或视频（或都已导入）",
]
NEED_DESKTOP = [
    "照片墙已经在运行了",
    "同时开两份会让第二个窗口黑屏",
    "webview_data_test",
    "照片墙 · 标签管理  v%s",
]

R = []          # (level, code, text)
_TMP_FILES = []


def _cleanup_tmp():
    for p in _TMP_FILES:
        try:
            os.remove(p)
        except Exception:
            pass


def rec(level, code, text):
    R.append((level, code, text))
    print("[%-4s] %-3s %s" % (level, code, text))


def ok(code, text):
    rec("PASS", code, text)


def warn(code, text):
    rec("WARN", code, text)


def bad(code, text):
    rec("FAIL", code, text)


def info(code, text):
    rec("INFO", code, text)


def sha12(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()[:12].upper()


def fmt_time(ts):
    return time.strftime("%m-%d %H:%M:%S", time.localtime(ts))


# ---------------------------------------------------------------- B1 工作区
def check_git():
    try:
        out = subprocess.run(["git", "status", "--porcelain"], cwd=ROOT,
                             capture_output=True, text=True, timeout=20)
    except Exception as e:
        warn("B1", "拿不到 git 状态（%s），跳过" % e)
        return
    if out.returncode != 0:
        warn("B1", "git 返回 %d，可能是 git 不可用" % out.returncode)
        return
    lines = [l for l in out.stdout.splitlines() if l.strip()]
    if not lines:
        ok("B1", "工作区干净，产物对应的源码就是 HEAD")
        return
    packed_names = {os.path.basename(p) for p, _ in PACKED}
    packed_dirty, other_py = [], []
    for l in lines:
        name = os.path.basename(l.split()[-1].strip('"'))
        if name in packed_names:
            packed_dirty.append(name)
        elif name.endswith(".py"):
            other_py.append(name)
    if packed_dirty:
        bad("B1", "打包链路里的源码未提交却可能已进产物：%s（先提交或明确这是临时构建）"
            % "、".join(packed_dirty))
    elif other_py:
        warn("B1", "有未提交的 .py（%s），不在打包链路内，不影响产物" % "、".join(other_py[:4]))
    else:
        info("B1", "工作区有 %d 处未提交改动（不含打包链路 .py）：%s"
             % (len(lines), "、".join(os.path.basename(l.split()[-1]) for l in lines[:4])))


# ---------------------------------------------------------------- B2 产物一致
def check_artifact():
    if not os.path.exists(EXE):
        bad("B2", "找不到 %s" % EXE)
        return None
    st = os.stat(EXE)
    if not os.path.exists(EXE_DIST):
        warn("B2", "run 有 exe，但 dist 产物不存在（只验了 run）")
        info("B2", "run: %s B, %s, %s" % (f"{st.st_size:,}", fmt_time(st.st_mtime), sha12(EXE)))
        return st
    h1, h2 = sha12(EXE), sha12(EXE_DIST)
    s2 = os.path.getsize(EXE_DIST)
    if h1 == h2 and st.st_size == s2:
        ok("B2", "run 与 dist 一致：%s B, %s, sha %s"
           % (f"{st.st_size:,}", fmt_time(st.st_mtime), h1))
    else:
        bad("B2", "run 与 dist 不一致：run %s B/%s vs dist %s B/%s"
            % (f"{st.st_size:,}", h1, f"{s2:,}", h2))
    return st


# ---------------------------------------------------------------- B3 源码新鲜度
def check_mtime(exe_stat):
    if exe_stat is None:
        return
    em = exe_stat.st_mtime
    stale = []
    for path, desc in PACKED:
        if not os.path.exists(path):
            bad("B3", "缺文件 %s（%s）" % (os.path.relpath(path, ROOT), desc))
            continue
        m = os.path.getmtime(path)
        if m > em + MTIME_TOL:
            stale.append("%s 比 exe 新 %.0fs（%s）"
                         % (os.path.relpath(path, ROOT), m - em, desc))
    if stale:
        bad("B3", "源码比 exe 新，产物过期：" + "；".join(stale))
    else:
        newest = max(os.path.getmtime(p) for p, _ in PACKED if os.path.exists(p))
        ok("B3", "打包入 .py 都不晚于 exe（最新 %s vs exe %s，余量 %.1fs）"
           % (fmt_time(newest), fmt_time(em), em - newest))
    # 顺手看看页面：页面不进 exe，改完拷到 run\ 就生效
    if os.path.exists(HTML_SRC) and os.path.exists(HTML_RUN):
        hs, hr = sha12(HTML_SRC), sha12(HTML_RUN)
        if hs == hr:
            ok("B3b", "run\\tag_gallery.html 与源码一致：%s（%s B），改页面不必重打包"
               % (hr, f"{os.path.getsize(HTML_RUN):,}"))
        else:
            bad("B3b", "run\\tag_gallery.html 与源码不一致：run %s vs src %s——页面会显示旧界面"
                % (hr, hs))
        if os.path.exists(HTML_FALLBACK):
            hf = sha12(HTML_FALLBACK)
            if hf != hs:
                info("B3b", "_internal 里的页面副本是旧的（%s）；只有 run 根目录那份丢了才会用到它" % hf)


# ---------------------------------------------------------------- B4 归档结构
def open_archive():
    try:
        from PyInstaller.archive.readers import CArchiveReader
    except Exception as e:
        bad("B4", "读归档需要 PyInstaller（%s），请在 .venv 里跑" % e)
        return None, None, None
    arc = CArchiveReader(EXE)
    return arc, CArchiveReader, None


def check_archive(arc):
    """返回 (pyz_reader, desktop_code)。"""
    if arc is None:
        return None, None
    names = list(arc.toc.keys())
    info("B4", "归档顶层 %d 条：%s" % (len(names), ", ".join(names)))
    if "PYZ.pyz" not in names:
        bad("B4", "归档里没有 PYZ.pyz，打包方式变了？")
        return None, None
    if "desktop_app" not in names:
        bad("B4", "归档里没有 desktop_app 入口脚本")
        return None, None
    ok("B4", "归档含 PYZ.pyz 与 desktop_app 入口（入口不在 PYZ 里，必须单独解）")

    from PyInstaller.archive.readers import ZlibArchiveReader
    tmp = os.path.join(tempfile.gettempdir(), "pw_check_pyz_%d.pyz" % os.getpid())
    with open(tmp, "wb") as f:
        f.write(arc.extract("PYZ.pyz"))
    # 注意：ZlibArchiveReader 是按需从文件里读的，别在 extract 之前删临时文件，
    # 否则会报 "appears to have been moved or deleted since this application was launched"。
    z = ZlibArchiveReader(tmp)
    _TMP_FILES.append(tmp)
    mods = list(z.toc.keys())
    if "tag_server" in mods:
        ok("B4b", "PYZ 共 %d 个模块，tag_server 在其中" % len(mods))
    else:
        bad("B4b", "PYZ 共 %d 个模块，但没有 tag_server" % len(mods))

    code = None
    try:
        code = marshal.loads(arc.extract("desktop_app"))
    except Exception as e:
        # 老式归档可能带 16 字节 pyc 头；只做兜底，不掩盖问题
        raw = arc.extract("desktop_app")
        for off in (16, 12, 8):
            try:
                code = marshal.loads(raw[off:])
                warn("B4c", "desktop_app 需要跳过 %d 字节头才解得出（%s），归档格式与预期不同" % (off, e))
                break
            except Exception:
                continue
        if code is None:
            bad("B4c", "desktop_app 解不出来：%s" % e)
    return (z if "tag_server" in mods else None), code


def consts_of(code):
    """递归收集 code 对象里的字符串常量。"""
    out = []

    def walk(c):
        if isinstance(c, types.CodeType):
            for k in c.co_consts:
                if isinstance(k, str):
                    out.append(k)
                elif isinstance(k, types.CodeType):
                    walk(k)
    walk(code)
    return out


def check_consts(pyz, desktop_code):
    if pyz is None:
        bad("B5", "跳过接口断言：拿不到 PYZ 里的 tag_server")
    else:
        code = pyz.extract("tag_server")
        blob = "\n".join(consts_of(code))
        miss = [m for m in NEED_TAG_SERVER if m not in blob]
        if miss:
            bad("B5", "exe 里的 tag_server 缺 %d 条特征：%s" % (len(miss), " / ".join(miss)))
        else:
            ok("B5", "tag_server 常量齐：%d 条接口/文案特征全中" % len(NEED_TAG_SERVER))

    if desktop_code is None:
        bad("B5b", "跳过启动链路断言：desktop_app 解不出来")
        return
    blob = "\n".join(consts_of(desktop_code))
    miss = [m for m in NEED_DESKTOP if m not in blob]
    if miss:
        bad("B5b", "exe 里的 desktop_app 缺 %d 条特征：%s" % (len(miss), " / ".join(miss)))
    else:
        ok("B5b", "desktop_app 常量齐：单实例提示、黑屏文案、测试目录、标题模板全中")


# ---------------------------------------------------------------- B6 版本三处
def check_version(desktop_code):
    src = open(os.path.join(APP, "tag_server.py"), encoding="utf-8").read()
    m = re.search(r'^VERSION\s*=\s*"([^"]+)"', src, re.M)
    if not m:
        bad("B6", "tag_server.py 里找不到 VERSION")
        return None
    ver = m.group(1)

    vinfo = open(VERSION_INFO, encoding="utf-8").read()
    nums = re.search(r"filevers=\((\d+),\s*(\d+),\s*(\d+),\s*(\d+)\)", vinfo)
    fv = re.search(r"StringStruct\(u'FileVersion',\s*u'([^']+)'\)", vinfo)
    pv = re.search(r"StringStruct\(u'ProductVersion',\s*u'([^']+)'\)", vinfo)
    tuple_ver = "%s.%s.%s" % nums.groups()[:3] if nums else "?"
    bad_ones = []
    if tuple_ver != ver:
        bad_ones.append("filevers=%s" % tuple_ver)
    if not fv or fv.group(1) != ver:
        bad_ones.append("FileVersion=%s" % (fv.group(1) if fv else "缺失"))
    if not pv or pv.group(1) != ver:
        bad_ones.append("ProductVersion=%s" % (pv.group(1) if pv else "缺失"))

    title_hard = re.findall(r"照片墙 · 标签管理\s+v(\d+\.\d+\.\d+)", vinfo + src)
    if title_hard:
        bad_ones.append("标题里写死了 v%s" % title_hard[0])

    if desktop_code is not None:
        dblob = "\n".join(consts_of(desktop_code))
        if "照片墙 · 标签管理  v%s" not in dblob:
            bad_ones.append("窗口标题模板不在 desktop_app 里")
    else:
        dtxt = open(os.path.join(APP, "desktop_app.py"), encoding="utf-8").read()
        if '"照片墙 · 标签管理  v%s" % core.VERSION' not in dtxt:
            bad_ones.append("窗口标题没接 VERSION")

    if bad_ones:
        bad("B6", "版本四处不一致（源码 VERSION=%s）：%s" % (ver, "；".join(bad_ones)))
    else:
        ok("B6", "版本一致：VERSION=filevers=FileVersion=ProductVersion=%s，标题取 core.VERSION" % ver)

    # exe 资源里的版本，证明确实是这版打出来的
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             "(Get-Item '%s').VersionInfo.FileVersion" % EXE],
            capture_output=True, text=True, timeout=25,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        got = (out.stdout or "").strip()
        if got == ver:
            ok("B6b", "exe 资源版本 = %s" % got)
        elif got:
            bad("B6b", "exe 资源版本是 %s，源码是 %s——产物不是这版打的" % (got, ver))
        else:
            warn("B6b", "读不到 exe 资源版本（%s）" % (out.stderr or "").strip()[:60])
    except Exception as e:
        warn("B6b", "读 exe 版本失败：%s" % e)
    return ver


# ---------------------------------------------------------------- B7 运行时
def _http(url, data=None, timeout=5):
    body = None if data is None else json.dumps(data).encode("utf-8")
    req = urllib.request.Request(url, data=body,
                                 headers={"Content-Type": "application/json"},
                                 method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, json.loads(r.read().decode("utf-8", "ignore"))


def _listening(port):
    try:
        with socket.socket() as c:
            c.settimeout(0.15)
            return c.connect_ex(("127.0.0.1", port)) == 0
    except Exception:
        return False


def check_runtime():
    busy = [p for p in PORTS if _listening(p)]
    if busy:
        bad("B7", "端口 %s 已被占（可能 PhotoWall 正开着）：先完全退出再跑本工具，"
                  "否则会误判成我们的实例" % busy[:4])
        return
    ok("B7", "8765–8784 全空闲，可以起隔离实例")

    tmpdir = tempfile.mkdtemp(prefix="pw_check_")
    env = dict(os.environ)
    env.update({
        "PHOTOWALL_TEST_MODE": "1",
        "PHOTOWALL_TEST_DATA_DIR": tmpdir,
        "PHOTOWALL_TEST_HIDDEN": "1",
    })
    env.pop("PHOTOWALL_DATA_DIR", None)

    proc = None
    port = None
    try:
        proc = subprocess.Popen([EXE], cwd=os.path.dirname(EXE), env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        t0 = time.time()
        while time.time() - t0 < 60:
            if proc.poll() is not None:
                bad("B7", "进程起来就退了（rc=%s），看 run\\_boot.log" % proc.returncode)
                return
            for p in PORTS:
                try:
                    st, d = _http("http://127.0.0.1:%d/api/settings" % p, timeout=0.5)
                except Exception:
                    continue
                if st == 200 and isinstance(d, dict) and ("theme" in d or "thumbSize" in d):
                    port = p
                    break
            if port:
                break
            time.sleep(0.3)
        if not port:
            bad("B7", "60 秒内没等到服务端端口")
            return
        ok("B7", "隔离实例已监听 127.0.0.1:%d（数据目录 %s）" % (port, tmpdir))

        base = "http://127.0.0.1:%d" % port
        st, d = _http(base + "/api/import_progress")
        if st == 200 and d.get("ok") is True and d.get("state") == "idle":
            ok("B7b", "/api/import_progress 存在且空闲（state=idle）")
        else:
            bad("B7b", "/api/import_progress 异常：%s %s" % (st, str(d)[:80]))

        st, d = _http(base + "/api/import_scan", {"dir": "D:\\"})
        msg = str(d.get("error", ""))
        if st == 200 and d.get("ok") is False and "这是整个磁盘的根目录" in msg:
            ok("B7c", "/api/import_scan 拒绝盘符根：%s" % msg)
        else:
            bad("B7c", "/api/import_scan 没拦住盘符根（可能接口不存在）：%s %s" % (st, str(d)[:100]))

        missing = os.path.join(tmpdir, "definitely_not_here_%d" % int(time.time()))
        st, d = _http(base + "/api/import_scan", {"dir": missing})
        if st == 200 and d.get("ok") is False and "不存在" in str(d.get("error", "")):
            ok("B7d", "不存在的目录也有明确报错：%s" % d.get("error"))
        else:
            bad("B7d", "不存在的目录返回异常：%s %s" % (st, str(d)[:100]))
    finally:
        if proc is not None and proc.poll() is None:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            try:
                proc.wait(timeout=10)
            except Exception:
                pass
        time.sleep(0.6)
        left = [p for p in PORTS if _listening(p)]
        if port and left:
            warn("B7e", "退出后端口仍在监听：%s" % left)
        elif port:
            ok("B7e", "退出后进程与端口都已释放")
        shutil.rmtree(tmpdir, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser(description="PhotoWall 打包产物自检")
    ap.add_argument("--skip-runtime", action="store_true", help="不启动真实进程（只查静态）")
    args = ap.parse_args()

    print("=" * 72)
    print("PhotoWall 产物自检    exe: %s" % EXE)
    print("=" * 72)

    check_git()
    est = check_artifact()
    check_mtime(est)
    arc = None
    try:
        if est is not None:
            from PyInstaller.archive.readers import CArchiveReader
            arc = CArchiveReader(EXE)
    except Exception as e:
        bad("B4", "打不开归档：%s" % e)
    pyz, dcode = check_archive(arc)
    check_consts(pyz, dcode)
    check_version(dcode)
    if args.skip_runtime:
        info("B7", "按 --skip-runtime 跳过运行时检查")
    else:
        check_runtime()

    _cleanup_tmp()
    n_fail = sum(1 for lv, _, _ in R if lv == "FAIL")
    n_warn = sum(1 for lv, _, _ in R if lv == "WARN")
    n_pass = sum(1 for lv, _, _ in R if lv == "PASS")
    print("-" * 72)
    print("结果：PASS %d / WARN %d / FAIL %d" % (n_pass, n_warn, n_fail))
    if n_fail:
        print("失败项：")
        for lv, code, text in R:
            if lv == "FAIL":
                print("  - %s %s" % (code, text))
    return 1 if n_fail else 0


if __name__ == "__main__":
    sys.exit(main())
