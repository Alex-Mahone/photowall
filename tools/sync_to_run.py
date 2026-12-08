# -*- coding: utf-8 -*-
"""把 src/app 下的开发版文件同步到 run 运行实例。

    python tools/sync_to_run.py            # 同步
    python tools/sync_to_run.py --check    # 只比对，不一致时退出码 1

v1.1 的运行实例在 ../run，它读的是自己的那一份 python/html/js，
不是 src/app。改完源码忘记同步，就会出现"源码对了但程序还是旧的"。
发版用 build_v11.py（它从 src/app 直接出包），平时开发用这个脚本。
"""
import hashlib
import os
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # .../src
APP = os.path.join(ROOT, "app")
RUN = os.path.abspath(os.path.join(ROOT, "..", "run"))

FILES = [
    "shell_launcher.py", "tag_server.py", "sync_billfish.py", "lr_xmp_sync.py",
    "tag_gallery.html", "shell_inject.css", "shell_inject.js",
]
# v1.0 遗留文件，v1.1 运行实例不需要；src 里保留是为了打包向后兼容。
OPTIONAL = {"transcode_helper.py", "photowall.ico"}


def md5(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def main():
    check_only = "--check" in sys.argv
    bad = []
    for name in FILES:
        src = os.path.join(APP, name)
        dst = os.path.join(RUN, name)
        if not os.path.isfile(src):
            print("MISS src: %s" % src)
            bad.append(name)
            continue
        if not os.path.isfile(dst):
            if name in OPTIONAL:
                print("SKIP      %s (v1.1 run 不需要)" % name)
                continue
            print("MISS dst: %s" % dst)
            bad.append(name)
            continue
        same = md5(src) == md5(dst)
        if same:
            print("OK      %s" % name)
        else:
            print("DIFF    %s" % name)
            bad.append(name)
            if not check_only:
                shutil.copy2(src, dst)
                print("  -> synced to %s" % dst)
    if check_only and bad:
        print("\n%d file(s) differ; run without --check to sync." % len(bad))
        return 1
    print("\nDone. %s" % ("check only" if check_only else "synced"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
