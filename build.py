# -*- coding: utf-8 -*-
"""一键打包 PhotoWall（Windows x64，onedir）。

    python build.py

流程：helper 独立进程 → 主程序 → 复制 ffmpeg / 使用说明 → 输出 dist\\PhotoWall\\
前置条件：app\\mpv\\mpv.exe 与 app\\ffmpeg.exe 已就位（仓库不带这两个二进制）。
"""
import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(ROOT, "app")
DIST = os.path.join(ROOT, "dist")
WORK = os.path.join(ROOT, "build")
HELPER_OUT = os.path.join(WORK, "helper_dist")


def run(args):
    print(">", " ".join(args), flush=True)
    subprocess.check_call([sys.executable, "-m", "PyInstaller"] + args, cwd=ROOT)


def check_inputs():
    missing = []
    if not os.path.isfile(os.path.join(APP, "mpv", "mpv.exe")):
        missing.append(r"app\mpv\mpv.exe（mpv 播放器）")
    if not os.path.isfile(os.path.join(APP, "ffmpeg.exe")):
        missing.append(r"app\ffmpeg.exe（视频探测/转码）")
    if missing:
        print("缺少外部二进制，先补齐再打包：")
        for m in missing:
            print("  -", m)
        sys.exit(1)


def main():
    check_inputs()
    os.makedirs(WORK, exist_ok=True)
    run(["--noconfirm", "--clean", "--distpath", HELPER_OUT, "--workpath",
         os.path.join(WORK, "helper_work"), "helper.spec"])
    run(["--noconfirm", "--clean", "--distpath", DIST, "--workpath",
         os.path.join(WORK, "main_work"), "build.spec"])

    out = os.path.join(DIST, "PhotoWall")
    shutil.copy2(os.path.join(APP, "ffmpeg.exe"), os.path.join(out, "ffmpeg.exe"))
    doc = os.path.join(ROOT, "docs", "使用说明.md")
    if os.path.isfile(doc):
        shutil.copy2(doc, os.path.join(out, "使用说明.txt"))

    total = sum(os.path.getsize(os.path.join(r, f))
                for r, _, fs in os.walk(out) for f in fs)
    print("\n完成：%s（%.0f MB）" % (out, total / 1048576))


if __name__ == "__main__":
    main()
