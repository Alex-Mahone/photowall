# -*- coding: utf-8 -*-
"""外壳启动器：只负责把 tag_server 跑起来，并把原生侧（视频窗/全屏）代理到 PhotoWallShell.exe。

tag_server.py 一个字节都不改：
  - 它调用 /mpv* 走的是 HELPER_PORT=8899，而 8899 现在由外壳（.NET）监听，
    所以播放链路自动换成进程内 libmpv；
  - 它需要 MPV_HOST.hwnd / set_rect / hide，这里用代理对象把调用转发给外壳；
  - 全屏走 WIN_FULLSCREEN[0]，同样转发。
"""
import os
import sys
import time
import json
import socket
import threading
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

BASE = HERE
os.environ["PHOTOWALL_DATA_DIR"] = BASE

import tag_server as core

core.DB = os.path.join(BASE, "tags.db")
core.THUMBS = os.path.join(BASE, "thumbs")
core.HTML = os.path.join(BASE, "tag_gallery.html")

SHELL = "http://127.0.0.1:8899"
TOKEN_FILE = os.path.join(BASE, ".shell_token")
DEBUG = os.environ.get("PW_DEBUG") == "1"


def _token():
    """外壳启动时写的一次性 token；本机其它进程没有它调不了 /shell/*。"""
    try:
        with open(TOKEN_FILE, "r", encoding="ascii") as f:
            return f.read().strip()
    except Exception:
        return ""


def _warn(msg):
    if DEBUG:
        sys.stderr.write("shell_launcher: " + msg + "\n")


def _call(path, obj=None, timeout=6):
    url = SHELL + path
    data = None
    headers = {"X-PW-Token": _token()}
    if obj is not None:
        data = json.dumps(obj).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8") or "{}")


class ShellMpvHost(object):
    """外壳里的视频窗。hwnd 只是 tag_server 用来拼 /mpvopen 的 wid，外壳自己不需要它。"""

    def __init__(self):
        self._hwnd = 0

    @property
    def hwnd(self):
        if not self._hwnd:
            try:
                self._hwnd = int(_call("/shell/hwnd", timeout=3).get("hwnd") or 0)
            except Exception as e:
                _warn("hwnd 查询失败: %s" % e)
                self._hwnd = 0   # 0 = 下次重新查询，不要把失败结果永久缓存
        return self._hwnd

    def set_rect(self, x, y, w, h, vw, vh):
        try:
            _call("/shell/rect", {"x": x, "y": y, "w": w, "h": h, "vw": vw, "vh": vh}, timeout=3)
        except Exception as e:
            _warn("set_rect 失败: %s" % e)

    def hide(self):
        try:
            _call("/shell/hide", {}, timeout=3)
        except Exception as e:
            _warn("hide 失败: %s" % e)


def _fullscreen(on):
    try:
        # 外壳 /shell/fullscreen 用 Num(body,"on","0")=="1" 判定，只认 1/0：
        # 传真假值会被当成 0（同理 false 也变 0），表现为"点全屏没反应"。
        return bool(_call("/shell/fullscreen", {"on": 1 if on else 0}, timeout=5).get("on"))
    except Exception:
        return False


def free_port(start=8765, tries=20):
    for port in range(start, start + tries):
        s = socket.socket()
        try:
            s.bind(("127.0.0.1", port))
            s.close()
            return port
        except OSError:
            s.close()
    raise RuntimeError("没有可用端口")


def main():
    os.makedirs(core.THUMBS, exist_ok=True)
    core.init_db()
    try:
        core.drag_tmp_cleanup()
    except Exception:
        pass

    core.MPV_HOST = ShellMpvHost()
    core.VOLUME_OVERLAY = None
    core.WIN_FULLSCREEN[0] = _fullscreen
    core.DRAG_HOST = None

    port = free_port()
    from http.server import ThreadingHTTPServer
    srv = ThreadingHTTPServer(("127.0.0.1", port), core.Handler)
    sys.stdout.write("PORT=%d\n" % port)
    sys.stdout.flush()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    while True:
        time.sleep(1)


if __name__ == "__main__":
    main()
