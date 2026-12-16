# -*- coding: utf-8 -*-
"""打包产物自检：确认 exe 真的带上了当前源码。

为什么需要它：tag_server.py / desktop_app.py 被 PyInstaller 编进 exe 内部，
磁盘上 run\\tag_server.py 那份副本永远不会被加载。只在源码层跑通测试，
接口在 exe 里可能根本不存在——"源码绿、产物红"。

用法：
    .venv\\Scripts\\python.exe check_build.py                  # 默认只跑静态项
    .venv\\Scripts\\python.exe check_build.py --check-runtime  # 额外真起实例打接口（发版前手跑）
    .venv\\Scripts\\python.exe check_build.py --strict         # WARN 升级为 FAIL（发版前严格档）
    .venv\\Scripts\\python.exe check_build.py --no-git         # 显式放弃工作区闸门（不推荐）
    .venv\\Scripts\\python.exe check_build.py --exe dist\\PhotoWall\\PhotoWall.exe

退出码：有 FAIL 返回 1，否则 0。WARN 不影响退出码（除非 --strict）。

两条不可降级的闸门：
  B1 工作区——打包链路的 .py 未提交就进了产物，等于产物对不上任何一次提交。
  B6b exe 资源版本——直接读 exe 里的 VS_VERSIONINFO，不依赖外部命令。
工具缺失（git 找不到、版本资源读不出）都按 FAIL 处理，不给"自我豁免"。
"""
import argparse
import ctypes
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
import urllib.request

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = os.path.dirname(os.path.abspath(__file__))          # src\
PROJ = os.path.dirname(ROOT)                                # 仓库根（run\ 在这一层）
APP = os.path.join(ROOT, "app")
EXE_RUN = os.path.join(PROJ, "run", "PhotoWall.exe")
EXE_DIST = os.path.join(ROOT, "dist", "PhotoWall", "PhotoWall.exe")
HTML_SRC = os.path.join(APP, "tag_gallery.html")
HTML_RUN = os.path.join(PROJ, "run", "tag_gallery.html")
HTML_INTERNAL = os.path.join(PROJ, "run", "_internal", "tag_gallery.html")
VERSION_INFO = os.path.join(ROOT, "version_info.txt")

PORTS = list(range(8765, 8785))
MTIME_TOL = 2.0          # 秒；文件系统时间精度与构建耗时都不该卡得太死
STAMP_MODULE = "_build_stamp"     # build.py 生成的构建戳模块，随 exe 一起打进去

# 打包链路里必须新鲜的文件（改了这些不重打包 = 产物是旧的）
PACKED = [
    (os.path.join(APP, "desktop_app.py"), "入口脚本（单实例/黑屏修复都在这）"),
    (os.path.join(APP, "tag_server.py"), "服务端（接口都在这）"),
    (VERSION_INFO, "版本资源"),
    (os.path.join(ROOT, "build.spec"), "打包配置"),
]
PACKED_REL = {os.path.relpath(p, ROOT).replace("\\", "/") for p, _ in PACKED}

# —— 断言用的特征串：换了实现记得同步改这里 ——
NEED_TAG_SERVER = [
    "/api/import_scan",
    "/api/import_start",
    "/api/import_progress",
    "/api/import_fs",
    "这是整个磁盘的根目录，请选里面的具体文件夹",
    "不能导入整理库自己（请选库外的文件夹）",
    "这个文件夹里没有可导入的图片或视频（或都已导入）",
    "/api/boot_log",
    "确认文件夹替换",
    "超时未拷全",
]
NEED_DESKTOP = [
    "照片墙已经在运行了",
    "同时开两份会让第二个窗口黑屏",
    "webview_data_test",
    "照片墙 · 标签管理  v%s",
]

GIT_CANDIDATES = [
    r"C:\Program Files\Git\cmd\git.exe",
    r"C:\Program Files (x86)\Git\cmd\git.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Programs\Git\cmd\git.exe"),
    os.path.expandvars(r"%USERPROFILE%\scoop\apps\git\current\cmd\git.exe"),
]

R = []          # (level, code, text)
_TMP_FILES = []
_GIT = [None]   # 找到的 git 路径，给 B3c 比对 stamp..HEAD 用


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


# ---------------------------------------------------------------- git
def find_git():
    """按 环境变量 → PATH → 常见安装路径 找 git。返回 (路径或 None, 来源)。"""
    env = os.environ.get("PW_GIT_EXE")
    if env:
        return (env if os.path.isfile(env) else None, "PW_GIT_EXE=%s" % env)
    w = shutil.which("git")
    if w:
        return (w, "PATH")
    for c in GIT_CANDIDATES:
        if c and os.path.isfile(c):
            return (c, "常见安装路径")
    return (None, "")


def git_out(git, args):
    try:
        out = subprocess.run([git] + args, cwd=ROOT, capture_output=True,
                             text=True, timeout=30,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception as e:
        return None, str(e)
    if out.returncode != 0:
        return None, (out.stderr or "").strip()[:120]
    return out.stdout, ""


# ---------------------------------------------------------------- B1 工作区
def check_git(no_git):
    """返回当前 HEAD 短哈希（拿不到就 None，供 B3c 用）。"""
    if no_git:
        warn("B1", "按 --no-git 跳过工作区检查——这是拦「未提交源码进产物」的主闸门，"
                   "只在明确知道自己在做什么时用")
        return None
    git, how = find_git()
    if not git:
        bad("B1", "找不到 git（PATH 与 %s 都没有）。这条不能降级成 WARN："
                  "要么装 git，要么用 PW_GIT_EXE 指定，或显式 --no-git"
            % GIT_CANDIDATES[0])
        return None
    out, err = git_out(git, ["status", "--porcelain"])
    if out is None:
        bad("B1", "git 执行失败（%s）：%s" % (how, err))
        return None
    _GIT[0] = git
    head_out, _ = git_out(git, ["rev-parse", "--short", "HEAD"])
    head = (head_out or "").strip() or None
    lines = [l for l in out.splitlines() if l.strip()]
    if not lines:
        ok("B1", "工作区干净（git: %s），产物对应 HEAD %s" % (how, head or "?"))
        return head
    packed_names = {os.path.basename(p) for p, _ in PACKED}
    packed_dirty, other_py = [], []
    for l in lines:
        name = os.path.basename(l.split()[-1].strip('"'))
        if name in packed_names:
            packed_dirty.append(name)
        elif name.endswith(".py"):
            other_py.append(name)
    if packed_dirty:
        bad("B1", "打包链路里的源码未提交却可能已进产物：%s（先提交，别让产物对不上任何提交）"
            % "、".join(packed_dirty))
    elif other_py:
        warn("B1", "有未提交的 .py（%s），不在打包链路内，不影响产物" % "、".join(other_py[:4]))
    else:
        info("B1", "工作区有 %d 处未提交改动（不含打包链路 .py）：%s"
             % (len(lines), "、".join(os.path.basename(l.split()[-1]) for l in lines[:4])))
    return head


# ---------------------------------------------------------------- B2 产物一致
def check_artifact(exe):
    if not os.path.exists(exe):
        bad("B2", "找不到 %s" % exe)
        return None
    st = os.stat(exe)
    other = EXE_DIST if os.path.abspath(exe) == os.path.abspath(EXE_RUN) else EXE_RUN
    base = "本次校验对象 %s：%s B, %s, sha %s" % (
        os.path.basename(os.path.dirname(exe)), f"{st.st_size:,}", fmt_time(st.st_mtime), sha12(exe))
    if not os.path.exists(other):
        warn("B2", base + "；对照产物不存在（%s）" % other)
        return st
    h1, h2 = sha12(exe), sha12(other)
    s2 = os.path.getsize(other)
    if h1 == h2 and st.st_size == s2:
        ok("B2", base + "；与对照产物一致")
        return st
    detail = ("%s B/sha %s vs %s B/sha %s"
              % (f"{st.st_size:,}", h1, f"{s2:,}", h2))
    if os.path.abspath(exe) == os.path.abspath(EXE_RUN):
        bad("B2", "run 与 dist 不一致：%s——出货副本是旧包" % detail)
    else:
        warn("B2", "run\\PhotoWall.exe 与本次产物不一致：%s；记得把 dist\\PhotoWall\\* 同步到 run\\"
             % detail)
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


def check_stamp(pyz, mods, head):
    """构建戳：build.py 把 HEAD + 构建时间写进 _build_stamp，随 exe 打进去。
    比 mtime 硬——touch 或恢复 mtime 都骗不过它。"""
    if pyz is None:
        return
    if STAMP_MODULE not in (mods or []):
        warn("B3c", "exe 里没有构建戳（这版构建还没带 %s），只能靠 mtime 判断；"
                    "跑一次 build.py 之后这条会变成硬闸门" % STAMP_MODULE)
        return
    try:
        blob = "\n".join(consts_of(pyz.extract(STAMP_MODULE)))
    except Exception as e:
        bad("B3c", "构建戳模块存在但取不出来：%s" % e)
        return
    m = re.search(r"\b([0-9a-f]{7,40})\b", blob)
    stamp = m.group(1) if m else ""
    when = re.search(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", blob)
    if not stamp:
        bad("B3c", "构建戳里没有哈希：%s" % blob[:60])
        return
    if not head:
        info("B3c", "构建戳 %s（%s），但没拿到 HEAD 无法比对" % (stamp, when.group(0) if when else "?"))
        return
    if head.startswith(stamp) or stamp.startswith(head):
        ok("B3c", "exe 构建戳 %s = HEAD，产物就是这次提交打的（%s）"
           % (stamp, when.group(0) if when else "?"))
        return
    # 戳比 HEAD 旧：可能只是事后补了文档/工具提交。只要 stamp..HEAD 没碰到打包链路的文件，
    # 产物对打包源码仍然有效，不必为一个 docs 提交重打一遍。
    git = _GIT[0]
    if git:
        changed, err = git_out(git, ["diff", "--name-only", "%s..%s" % (stamp, head)])
        if changed is not None:
            touched = sorted(set(changed.split()) & PACKED_REL)
            if not touched:
                others = len([l for l in changed.splitlines() if l.strip()])
                ok("B3c", "exe 构建戳 %s 早于 HEAD %s，但其间只改了 %d 个非打包文件（文档/工具），"
                          "打包源码没变，无需重打" % (stamp, head, others))
                return
            bad("B3c", "exe 构建戳 %s 之后又改了打包链路的源码：%s——重新打包"
                % (stamp, "、".join(touched)))
            return
        bad("B3c", "exe 构建戳 %s 与 HEAD %s 不一致，且比不出差异（%s）——按过期处理"
            % (stamp, head, err))
        return
    bad("B3c", "exe 构建戳 %s ≠ 当前 HEAD %s——产物比源码旧，重新打包" % (stamp, head))


def check_html():
    if not (os.path.exists(HTML_SRC) and os.path.exists(HTML_RUN)):
        bad("B3b", "页面文件缺失：src=%s run=%s"
            % (os.path.exists(HTML_SRC), os.path.exists(HTML_RUN)))
        return
    hs, hr = sha12(HTML_SRC), sha12(HTML_RUN)
    if hs == hr:
        ok("B3b", "run\\tag_gallery.html 与源码一致：%s（%s B），改页面不必重打包"
           % (hr, f"{os.path.getsize(HTML_RUN):,}"))
    else:
        bad("B3b", "run\\tag_gallery.html 与源码不一致：run %s vs src %s——页面会显示旧界面"
            % (hr, hs))
    # 兜底副本：根目录那份丢了，程序会悄悄回落到这里
    if not os.path.exists(HTML_INTERNAL):
        warn("B3b2", "_internal 里没有页面兜底副本；run 根目录那份丢了会开不出界面")
        return
    hi = sha12(HTML_INTERNAL)
    if hi == hs:
        ok("B3b2", "_internal 兜底副本与源码一致：%s" % hi)
    else:
        warn("B3b2", "_internal 兜底副本是旧的（%s）；run\\tag_gallery.html 一旦丢失，"
                    "程序会静默回落到这份旧 UI。build.py 现在会在打包后同步它" % hi)


# ---------------------------------------------------------------- B4 归档结构
def check_archive(exe):
    """返回 (pyz_reader, pyz_modules, desktop_code, error)。"""
    try:
        from PyInstaller.archive.readers import CArchiveReader, ZlibArchiveReader
    except Exception as e:
        bad("B4", "读归档需要 PyInstaller（%s），请在 .venv 里跑" % e)
        return None, [], None
    try:
        arc = CArchiveReader(exe)
    except Exception as e:
        bad("B4", "打不开归档（%s）" % e)
        return None, [], None
    names = list(arc.toc.keys())
    info("B4", "归档顶层 %d 条：%s" % (len(names), ", ".join(names)))
    if "PYZ.pyz" not in names:
        bad("B4", "归档里没有 PYZ.pyz，打包方式变了？")
        return None, [], None
    if "desktop_app" not in names:
        bad("B4", "归档里没有 desktop_app 入口脚本")
        return None, [], None
    ok("B4", "归档含 PYZ.pyz 与 desktop_app 入口（入口不在 PYZ 里，必须单独解）")

    tmp = os.path.join(tempfile.gettempdir(), "pw_check_pyz_%d_%d.pyz" % (os.getpid(), int(time.time())))
    with open(tmp, "wb") as f:
        f.write(arc.extract("PYZ.pyz"))
    # ZlibArchiveReader 按需读文件：extract() 之前删临时文件会报 moved or deleted，
    # 所以统一留到退出时清。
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
        # 老式归档可能带 pyc 头；只做兜底，出现就说明归档格式与预期不同
        raw = arc.extract("desktop_app")
        for off in (16, 12, 8):
            try:
                code = marshal.loads(raw[off:])
                warn("B4c", "desktop_app 需要跳过 %d 字节头才解得出（%s）" % (off, e))
                break
            except Exception:
                continue
        if code is None:
            bad("B4c", "desktop_app 解不出来：%s" % e)
    return (z if "tag_server" in mods else None), mods, code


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
        blob = "\n".join(consts_of(pyz.extract("tag_server")))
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


# ---------------------------------------------------------------- B6 版本
def exe_file_version(path):
    """直接读 exe 的 VS_VERSIONINFO（不依赖 powershell / wmic）。"""
    from ctypes import wintypes

    class VS_FIXEDFILEINFO(ctypes.Structure):
        _fields_ = [
            ("dwSignature", wintypes.DWORD),
            ("dwStrucVersion", wintypes.DWORD),
            ("dwFileVersionMS", wintypes.DWORD),
            ("dwFileVersionLS", wintypes.DWORD),
            ("dwProductVersionMS", wintypes.DWORD),
            ("dwProductVersionLS", wintypes.DWORD),
            ("dwFileFlagsMask", wintypes.DWORD),
            ("dwFileFlags", wintypes.DWORD),
            ("dwFileOS", wintypes.DWORD),
            ("dwFileType", wintypes.DWORD),
            ("dwFileSubtype", wintypes.DWORD),
            ("dwFileDateMS", wintypes.DWORD),
            ("dwFileDateLS", wintypes.DWORD),
        ]

    ver = ctypes.WinDLL("version")
    ver.GetFileVersionInfoSizeW.restype = wintypes.DWORD
    ver.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
    size = ver.GetFileVersionInfoSizeW(path, None)
    if not size:
        raise OSError("GetFileVersionInfoSizeW 失败（err=%d）" % ctypes.get_last_error())
    buf = ctypes.create_string_buffer(size)
    if not ver.GetFileVersionInfoW(path, 0, size, buf):
        raise OSError("GetFileVersionInfoW 失败（err=%d）" % ctypes.get_last_error())
    ptr = ctypes.c_void_p()
    ln = wintypes.UINT()
    if not ver.VerQueryValueW(buf, "\\", ctypes.byref(ptr), ctypes.byref(ln)):
        raise OSError("VerQueryValueW 失败（err=%d）" % ctypes.get_last_error())
    fi = ctypes.cast(ptr, ctypes.POINTER(VS_FIXEDFILEINFO)).contents
    ms, ls = fi.dwFileVersionMS, fi.dwFileVersionLS
    return "%d.%d.%d.%d" % (ms >> 16, ms & 0xFFFF, ls >> 16, ls & 0xFFFF)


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

    wrong = []
    if tuple_ver != ver:
        wrong.append("filevers=%s" % tuple_ver)
    if not fv or fv.group(1) != ver:
        wrong.append("FileVersion=%s" % (fv.group(1) if fv else "缺失"))
    if not pv or pv.group(1) != ver:
        wrong.append("ProductVersion=%s" % (pv.group(1) if pv else "缺失"))
    hard = re.findall(r"照片墙 · 标签管理\s+v(\d+\.\d+\.\d+)", vinfo + src)
    if hard:
        wrong.append("标题里写死了 v%s" % hard[0])
    if desktop_code is not None:
        if "照片墙 · 标签管理  v%s" not in "\n".join(consts_of(desktop_code)):
            wrong.append("窗口标题模板不在 desktop_app 里")
    else:
        dtxt = open(os.path.join(APP, "desktop_app.py"), encoding="utf-8").read()
        if '"照片墙 · 标签管理  v%s" % core.VERSION' not in dtxt:
            wrong.append("窗口标题没接 VERSION")

    if wrong:
        bad("B6", "版本不一致（源码 VERSION=%s）：%s" % (ver, "；".join(wrong)))
    else:
        ok("B6", "版本一致：VERSION=filevers=FileVersion=ProductVersion=%s，标题取 core.VERSION" % ver)

    try:
        got = exe_file_version(exe_path_global())
    except Exception as e:
        bad("B6b", "读不出 exe 资源版本（%s）——这条不降级，读不到就等于没验证产物版本" % e)
        return ver
    if got == ver or got.startswith(ver + "."):
        ok("B6b", "exe 资源版本 = %s（ctypes 直读 VS_VERSIONINFO）" % got)
    else:
        bad("B6b", "exe 资源版本是 %s，源码是 %s——产物不是这版打的" % (got, ver))
    return ver


_EXE = [EXE_RUN]


def exe_path_global():
    return _EXE[0]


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


def check_runtime(exe):
    busy = [p for p in PORTS if _listening(p)]
    if busy:
        warn("B7", "端口 %s 已被占（多半 PhotoWall 正开着）——端口被占不等于产物有问题，"
                   "跳过运行时检查；要验就先完全退出程序再跑" % busy[:4])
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
        proc = subprocess.Popen([exe], cwd=os.path.dirname(exe), env=env,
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
        if st == 200 and d.get("ok") is False and "根目录" in msg:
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
    ap.add_argument("--exe", default=EXE_RUN, help="校验哪个 exe（默认 run\\PhotoWall.exe）")
    ap.add_argument("--check-runtime", action="store_true", help="真起隔离实例打接口（发版前手跑）")
    ap.add_argument("--skip-runtime", action="store_true", help="(兼容旧用法) 不跑运行时，等同于默认")
    ap.add_argument("--strict", action="store_true", help="WARN 升级为 FAIL")
    ap.add_argument("--no-git", action="store_true", help="显式跳过工作区检查（不推荐）")
    args = ap.parse_args()

    exe = os.path.abspath(args.exe)
    _EXE[0] = exe

    print("=" * 72)
    print("PhotoWall 产物自检    exe: %s" % exe)
    print("=" * 72)

    head = check_git(args.no_git)
    est = check_artifact(exe)
    check_mtime(est)
    check_html()
    pyz, mods, dcode = check_archive(exe)
    check_stamp(pyz, mods, head)
    check_consts(pyz, dcode)
    check_version(dcode)
    if args.check_runtime and not args.skip_runtime:
        check_runtime(exe)
    else:
        info("B7", "默认不跑运行时（打完之后多半正开着程序，必撞端口）；"
                   "发版前用 --check-runtime 再跑一次")

    _cleanup_tmp()
    if args.strict:
        upgraded = [i for i, (lv, _, _) in enumerate(R) if lv == "WARN"]
        if upgraded:
            print("-" * 72)
            print("--strict：把 %d 条 WARN 升级为 FAIL" % len(upgraded))
            for i in upgraded:
                lv, code, text = R[i]
                R[i] = ("FAIL", code, text)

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
