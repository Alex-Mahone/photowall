# -*- coding: utf-8 -*-
"""一键打包 PhotoWall（Windows x64，onedir）。

    python build.py

流程：构建戳 → helper 独立进程 → 主程序 → 复制 ffmpeg / 使用说明 → 同步页面兜底副本
      → 产物自检（静态项）→ 输出 dist\\PhotoWall\\
前置条件：app\\mpv\\mpv.exe 与 app\\ffmpeg.exe 已就位（仓库不带这两个二进制）。
"""
import os
import shutil
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(ROOT, "app")
DIST = os.path.join(ROOT, "dist")
WORK = os.path.join(ROOT, "build")
HELPER_OUT = os.path.join(WORK, "helper_dist")

GIT_CANDIDATES = [
    r"C:\Program Files\Git\cmd\git.exe",
    r"C:\Program Files (x86)\Git\cmd\git.exe",
]


def run(args):
    print(">", " ".join(args), flush=True)
    subprocess.check_call([sys.executable, "-m", "PyInstaller"] + args, cwd=ROOT)


def find_git():
    w = shutil.which("git")
    if w:
        return w
    for c in GIT_CANDIDATES:
        if os.path.isfile(c):
            return c
    return None


def write_stamp():
    """把 HEAD + 构建时间写进 app\\_build_stamp.py，随 exe 打进去。

    为什么需要：check_build 用 mtime 判断"源码是否比产物新"只是启发式，
    touch 一下或把 mtime 改回去就骗过去了。构建戳是硬锚——exe 里带着哪个提交，
    一比就知道，跟文件时间无关。
    """
    git = find_git()
    head = ""
    if git:
        try:
            head = subprocess.run([git, "rev-parse", "--short", "HEAD"], cwd=ROOT,
                                  capture_output=True, text=True, timeout=15
                                  ).stdout.strip()
        except Exception:
            head = ""
    stamp = "%s %s" % (head or "nogit", time.strftime("%Y-%m-%d %H:%M:%S"))
    path = os.path.join(APP, "_build_stamp.py")
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("# -*- coding: utf-8 -*-\n"
                "# 由 build.py 生成，勿手改；.gitignore 已忽略。\n"
                "STAMP = %r\n" % stamp)
    print("构建戳：", stamp, flush=True)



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
    write_stamp()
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

    # 页面兜底副本：desktop_app 优先读 exe 旁边的 tag_gallery.html，读不到才回落到 _internal。
    # 不在这里同步，run 根目录那份一旦丢了，程序会静默开出旧界面。
    internal = os.path.join(out, "_internal")
    if os.path.isdir(internal):
        shutil.copy2(os.path.join(APP, "tag_gallery.html"),
                     os.path.join(internal, "tag_gallery.html"))
        share_html = os.path.join(APP, "share_page.html")
        if os.path.isfile(share_html):
            shutil.copy2(share_html, os.path.join(internal, "share_page.html"))

    total = sum(os.path.getsize(os.path.join(r, f))
                for r, _, fs in os.walk(out) for f in fs)
    print("\n完成：%s（%.0f MB）" % (out, total / 1048576), flush=True)

    sys.exit(verify(out))


def verify(out):
    """打包完立刻跑静态自检：这是"源码绿、产物红"唯一能当场拦住的地方。
    运行时那段（--check-runtime）留到发版前手跑——此刻你多半正开着程序看效果，必撞端口。"""
    exe = os.path.join(out, "PhotoWall.exe")
    print("\n--- 产物自检（静态项）---", flush=True)
    rc = subprocess.call([sys.executable, os.path.join(ROOT, "check_build.py"),
                          "--exe", exe])
    if rc:
        print("\n自检有 FAIL：产物先别发。上面每条都写了是哪个环节，修完重打。", flush=True)
    else:
        print("\n自检通过；要不要同步到 run\\ 见 docs\\发版与上传.md。", flush=True)
    return rc


if __name__ == "__main__":
    main()
