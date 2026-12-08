# -*- coding: utf-8 -*-
"""v1.1+ 发版打包（外壳 + 进程内 libmpv + 可移植 Python）。

    python build_v11.py [--force]

输出：
    ../build/v<VERSION>/PhotoWall/          可直接运行的目录
    ../releases/v<VERSION>/PhotoWall-v<VERSION>-win64.zip

与 v1.0 的 build.py 不同：v1.1 不是 PyInstaller onedir，而是
PhotoWallShell.exe（原生外壳）+ 一套随包走的 Python 运行时。
打包前提：run/shell/PhotoWallShell.exe 已编译好（见 tools/build_shell.ps1）。
"""
import json
import os
import re
import shutil
import sys
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(ROOT, "app")
RUN = os.path.abspath(os.path.join(ROOT, "..", "run"))
BUILD = os.path.abspath(os.path.join(ROOT, "..", "build"))
RELEASES = os.path.abspath(os.path.join(ROOT, "..", "releases"))

# 业务脚本 / 页面：进包
BUSINESS = [
    "shell_launcher.py", "tag_server.py", "transcode_helper.py",
    "sync_billfish.py", "lr_xmp_sync.py", "tag_gallery.html",
    "shell_inject.css", "shell_inject.js", "photowall.ico",
]
# 运行期数据：绝对不能进包
DATA_NAMES = {
    "tags.db", "settings.json", "dims.json", "libs.json", "videometa.json",
    "thumbs", "previews", "rawcache", "gifthumbs", "vidcache",
    "webview_data", "_local", ".shell_token",
}
# mpv 本体（app\mpv：mpv.exe + dll + mpv\fonts.conf）必须进包，
# 但它的运行期配置与缓存不许跟着走
MPV_DATA = {"portable_config", "cache", "cache2", "watch_later"}


def version():
    with open(os.path.join(APP, "tag_server.py"), "r", encoding="utf-8") as f:
        m = re.search(r'^VERSION\s*=\s*"([^"]+)"', f.read(), re.M)
    if not m:
        raise SystemExit("tag_server.py 里找不到 VERSION")
    return m.group(1)


def base_python():
    """从现有 venv 的 pyvenv.cfg 读出基础 Python，整份随包走。"""
    cfg = os.path.join(ROOT, ".venv", "pyvenv.cfg")
    with open(cfg, "r", encoding="utf-8") as f:
        m = re.search(r"^home\s*=\s*(.+)$", f.read(), re.M)
    if not m:
        raise SystemExit("pyvenv.cfg 里找不到 home")
    p = os.path.abspath(m.group(1).strip())
    if not os.path.isfile(os.path.join(p, "python.exe")):
        raise SystemExit("基础 Python 不存在: " + p)
    return p


def ignore_pycache(_dir, names):
    return [n for n in names if n in ("__pycache__", ".git", "*.pyc")]


def main():
    force = "--force" in sys.argv
    v = version()
    out = os.path.join(BUILD, "v" + v, "PhotoWall")
    zip_path = os.path.join(RELEASES, "v" + v, "PhotoWall-v%s-win64.zip" % v)
    if (os.path.exists(out) or os.path.exists(zip_path)) and not force:
        raise SystemExit("产物已存在，加 --force 覆盖:\n  %s\n  %s" % (out, zip_path))

    shell_exe = os.path.join(RUN, "shell", "PhotoWallShell.exe")
    if not os.path.isfile(shell_exe):
        raise SystemExit("缺少外壳，请先运行 tools\\build_shell.ps1：\n  " + shell_exe)

    if os.path.isdir(out):
        shutil.rmtree(out)
    os.makedirs(out)

    # 1. 业务文件（源在 app\，运行目录就是程序目录）
    for name in BUSINESS:
        src = os.path.join(APP, name)
        if not os.path.isfile(src):
            raise SystemExit("缺少业务文件: " + src)
        shutil.copy2(src, os.path.join(out, name))
    for name in ("ffmpeg.exe",):
        src = os.path.join(APP, name)
        if os.path.isfile(src):
            shutil.copy2(src, os.path.join(out, name))
    # 启动入口：两个 bat 都用 "%~dp0"，整包搬到哪都能双击。
    for name in ("启动.bat", "启动-带日志.bat"):
        src = os.path.join(RUN, name)
        if not os.path.isfile(src):
            raise SystemExit("缺少启动脚本: " + src)
        shutil.copy2(src, os.path.join(out, name))
    if os.path.isdir(os.path.join(APP, "mpv")):
        shutil.copytree(os.path.join(APP, "mpv"), os.path.join(out, "mpv"), ignore=ignore_pycache)

    # 2. 外壳：exe / WebView2 DLL / libmpv-2.dll
    shutil.copytree(os.path.join(RUN, "shell"), os.path.join(out, "shell"),
                    ignore=shutil.ignore_patterns("previous", "*.pdb"))
    # 从 shell\ 往上一级就是程序根，venv 和它同级；写死上一级，换机器也不会指错。
    with open(os.path.join(out, "shell", "python_path.txt"), "w", encoding="utf-8") as f:
        f.write(r"..\venv\Scripts\pythonw.exe" + "\n")

    # 3. 可移植 Python：基础运行时 + venv，pyvenv.cfg 改成相对路径
    shutil.copytree(base_python(), os.path.join(out, "py"), ignore=ignore_pycache)
    shutil.copytree(os.path.join(ROOT, ".venv"), os.path.join(out, "venv"), ignore=ignore_pycache)
    cfg = os.path.join(out, "venv", "pyvenv.cfg")
    with open(cfg, "w", encoding="utf-8") as f:
        f.write(("home = ..\\py\n"
                 "include-system-site-packages = false\n"
                 "version = %d.%d.%d\n" % sys.version_info[:3] +
                 "executable = ..\\py\\python.exe\n"
                 "command = ..\\py\\python.exe -m venv venv\n"))

    # 4. 文档（白名单：不要带 probe / 私人截图）
    doc = os.path.join(ROOT, "docs", "使用说明.md")
    if os.path.isfile(doc):
        shutil.copy2(doc, os.path.join(out, "使用说明.txt"))

    # 5. 出包前检查：一个用户数据都不能混进去
    bad = []
    for dirpath, dirnames, filenames in os.walk(out):
        for n in dirnames + filenames:
            if n in DATA_NAMES:
                bad.append(os.path.relpath(os.path.join(dirpath, n), out))
    mpvdir = os.path.join(out, "mpv")
    if os.path.isdir(mpvdir):
        for n in sorted(MPV_DATA):
            if os.path.exists(os.path.join(mpvdir, n)):
                bad.append(os.path.join("mpv", n))
    if bad:
        raise SystemExit("包里混进了运行数据，已中止:\n  " + "\n  ".join(bad[:20]))

    total = sum(os.path.getsize(os.path.join(r, f))
                for r, _, fs in os.walk(out) for f in fs)
    manifest = {
        "version": v, "built": time.strftime("%Y-%m-%d %H:%M:%S"),
        "files": sum(len(fs) for _, _, fs in os.walk(out)),
        "bytes": total,
    }
    with open(os.path.join(out, "build-info.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)

    os.makedirs(os.path.dirname(zip_path), exist_ok=True)
    if os.path.isfile(zip_path):
        os.remove(zip_path)
    zip_base = os.path.splitext(zip_path)[0]
    shutil.make_archive(zip_base, "zip", root_dir=os.path.dirname(out), base_dir="PhotoWall")

    print("目录: %s" % out)
    print("zip : %s" % zip_path)
    print("文件 %d 个，%.0f MB，zip %.0f MB" %
          (manifest["files"], total / 1048576.0, os.path.getsize(zip_path) / 1048576.0))


if __name__ == "__main__":
    main()
