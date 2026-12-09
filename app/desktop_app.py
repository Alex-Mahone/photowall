# -*- coding: utf-8 -*-
"""照片墙桌面程序：内嵌 HTTP 服务 + pywebview 原生窗口。
双击 exe 即开一个独立软件窗口，不依赖浏览器、不显示地址栏。
标签数据 tags.db 与缩略图 thumbs 放在 exe 同目录，复制整个程序目录即可迁移。
"""
import os
import sys
import time
import socket
import threading
import shutil

HERE = os.path.dirname(os.path.abspath(__file__))
FROZEN = getattr(sys, "frozen", False)
if FROZEN:
    BASE = os.path.dirname(sys.executable)
    RES = getattr(sys, "_MEIPASS", BASE)
else:
    BASE = HERE
    RES = HERE

# 允许 .deps 里的 PIL / pillow_heif 在源码运行时被找到
for p in (os.path.join(HERE, "..", ".deps"), os.path.join(RES, ".deps")):
    p = os.path.abspath(p)
    if os.path.isdir(p) and p not in sys.path:
        sys.path.insert(0, p)

# 数据目录（exe 同目录）；HTML 优先读 exe 旁边的文件，改功能无需重打包
DATA_DIR = BASE
HTML_PATH = os.path.join(DATA_DIR, "tag_gallery.html")
if os.path.exists(HTML_PATH):
    os.environ["PHOTOWALL_DATA_DIR"] = DATA_DIR
else:
    shutil_copy = None
    src_html = os.path.join(RES, "tag_gallery.html")
    if not os.path.exists(src_html):
        src_html = os.path.join(HERE, "tag_gallery.html")
    if os.path.exists(src_html):
        shutil.copy2(src_html, HTML_PATH)
    os.environ["PHOTOWALL_DATA_DIR"] = DATA_DIR

import tag_server as core

DB_PATH = os.path.join(DATA_DIR, "tags.db")
THUMB_DIR = os.path.join(DATA_DIR, "thumbs")

# 覆盖服务端模块级路径（函数都在运行时读取这些全局变量）
core.DB = DB_PATH
core.THUMBS = THUMB_DIR
core.HTML = HTML_PATH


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


_HELPER_PROC = None


def _stop_transcode_helper():
    """退出时先请 helper 自己退（它会顺带收掉 mpv），再兜底杀进程。

    只靠 helper 那边的「父进程没了就自杀」是 2 秒轮询，这段时间 8899 还占着、
    mpv 还挂着；显式收一次，关窗到彻底退出之间就没有空档。
    """
    global _HELPER_PROC
    try:
        import urllib.request as _u
        _u.urlopen("http://127.0.0.1:8899/shutdown", timeout=1.2).read()
    except Exception:
        pass
    p = _HELPER_PROC
    if p is not None:
        try:
            p.wait(timeout=1.2)
        except Exception:
            try:
                p.terminate()
                p.wait(timeout=1.2)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
    _HELPER_PROC = None


class DragHost:
    """把照片墙的卡片"拖到程序外"交给 Windows 原生拖放。

    网页自己做不了这件事：页面只能给出缩略图的 URL，资源管理器/微信只会当成网址。
    这里给出的是真实存在的文件路径（tag_server 已复制/硬链接好的临时副本），
    目标拿到的是标准 CF_HDROP，所以微信、QQ、PS 这些都能直接收。

    两个硬条件：必须在 UI 线程调；必须在鼠标左键还按着的时候调（OLE 靠这个抓鼠标），
    所以前端一检测到"按住并移动了几像素"就发请求，不等松手。
    """

    def __init__(self, form):
        self._form = form

    def drag(self, paths):
        def log(msg):
            # 拖出是纯交互的东西，出问题只能靠这一行线索定位（最多留 64KB）
            try:
                p = os.path.join(DATA_DIR, "drag_debug.log")
                if os.path.exists(p) and os.path.getsize(p) > 65536:
                    os.remove(p)
                with open(p, "a", encoding="utf-8") as f:
                    f.write("%s %s\n" % (time.strftime("%H:%M:%S"), msg))
            except Exception:
                pass

        def run():
            try:
                import clr  # noqa: F401
                clr.AddReference("System.Windows.Forms")
                from System.Windows.Forms import DataObject, DataFormats, DragDropEffects
                from System import Array, String, Int32, BitConverter
                from System.IO import MemoryStream

                data = DataObject()
                data.SetData(DataFormats.FileDrop, Array[String]([str(p) for p in paths]))
                # Preferred DropEffect = COPY：告诉目标"我这是复制"。
                # 只是偏好，目标可以不遵守；真正的保证在于我们给的是临时副本。
                buf = MemoryStream()
                b = BitConverter.GetBytes(Int32(1))   # DROPEFFECT_COPY
                buf.Write(b, 0, len(b))
                buf.Position = 0
                data.SetData("Preferred DropEffect", buf)
                log("start n=%d" % len(paths))
                eff = self._form.DoDragDrop(data, DragDropEffects.Copy)
                log("end effect=%s" % eff)
            except Exception as e:
                log("error %r" % (e,))

        try:
            from System import Action as _Action
            if self._form.InvokeRequired:
                self._form.BeginInvoke(_Action(run))
            else:
                run()
        except Exception:
            pass


def _start_transcode_helper():
    """在创建 WebView2 窗口之前启动独立转码进程。
    窗口创建后主进程会被 WebView2 加进禁止创建子进程的 Job，ffmpeg 起不来（rc=5）；
    转码交给这个独立 exe，通过本机 HTTP 通信。"""
    global _HELPER_PROC
    import subprocess as _sp
    exe = os.path.join(BASE, "transcode_helper", "transcode_helper.exe")
    if not os.path.exists(exe):
        exe = os.path.join(RES, "transcode_helper", "transcode_helper.exe")
    if not os.path.exists(exe):
        return
    try:
        # CREATE_BREAKAWAY_FROM_JOB：WebView2 窗口会把主进程放进受限 Job，
        # 子进程继承后连 ffmpeg/mpv 都起不来（rc=5）；这里让 helper 脱离该 Job。
        # 某些外层 Job 不允许 breakaway，失败时退回普通启动，至少不阻断软件。
        base_flags = getattr(_sp, "CREATE_NO_WINDOW", 0)
        try:
            _HELPER_PROC = _sp.Popen([exe, "8899"],
                      creationflags=base_flags | getattr(_sp, "CREATE_BREAKAWAY_FROM_JOB", 0),
                      stdout=_sp.DEVNULL, stderr=_sp.DEVNULL, stdin=_sp.DEVNULL)
        except OSError:
            _HELPER_PROC = _sp.Popen([exe, "8899"], creationflags=base_flags,
                      stdout=_sp.DEVNULL, stderr=_sp.DEVNULL, stdin=_sp.DEVNULL)
        # 等它就绪
        import urllib.request as _u
        for _ in range(30):
            try:
                _u.urlopen("http://127.0.0.1:8899/ping", timeout=1).read()
                return
            except Exception:
                time.sleep(0.2)
    except Exception:
        pass


def _find_webview2(ctrl):
    """在 WinForms 控件树里找 WebView2（pywebview 的浏览器本体），用来夺回键盘焦点。"""
    try:
        for c in ctrl.Controls:
            try:
                tn = c.GetType().FullName or ""
            except Exception:
                tn = ""
            if "WebView2" in tn:
                return c
            r = _find_webview2(c)
            if r is not None:
                return r
    except Exception:
        pass
    return None


class MpvHost:
    """在照片墙主窗口里放一块 WinForms 面板，mpv 通过 --wid 把画面渲染到这里。

    面板是主窗口的子控件，所以视频不会再弹独立窗口；HTTP 线程只负责算坐标，
    真正的 WinForms 操作必须 BeginInvoke 回 UI 线程，避免跨线程报错。
    """

    def __init__(self, form):
        import clr  # noqa: F401  pywebview 启动后已加载 pythonnet
        from System import Action
        from System.Drawing import Color, Point, Size
        from System.Windows.Forms import Panel

        self._form = form
        self._action = Action
        self._point = Point
        self._size = Size
        self._panel = Panel()
        self._panel.BackColor = Color.Black
        self._panel.Visible = False
        self._last = None
        form.Controls.Add(self._panel)
        self._panel.BringToFront()
        self.hwnd = int(self._panel.Handle.ToInt64())
        self._wv = _find_webview2(form)
        if self._wv is not None:
            threading.Thread(target=self._reclaim_keyboard, daemon=True,
                             name="mpv-focus").start()

    def _reclaim_keyboard(self):
        """点一下视频画面，焦点就跑到 mpv 的窗口上，之后 Esc/空格页面收不到
        （表现是"点过视频就关不掉大图、空格不暂停"）。
        --input-vo-keyboard=no 只让 mpv 不处理键，焦点仍被它攥着；这里每 300ms
        看一眼前台线程的焦点窗口，只要落在 mpv.exe 上就还给 WebView2。
        """
        import ctypes
        from ctypes import wintypes

        class GUITHREADINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD),
                        ("flags", wintypes.DWORD),
                        ("hwndActive", wintypes.HWND),
                        ("hwndFocus", wintypes.HWND),
                        ("hwndCapture", wintypes.HWND),
                        ("hwndMenuOwner", wintypes.HWND),
                        ("hwndMoveSize", wintypes.HWND),
                        ("hwndCaret", wintypes.HWND),
                        ("rcCaret", wintypes.RECT)]

        u = ctypes.windll.user32
        k = ctypes.windll.kernel32
        QUERY = 0x1000
        while True:
            time.sleep(0.3)
            try:
                if not self._panel.Visible:
                    continue
                gti = GUITHREADINFO()
                gti.cbSize = ctypes.sizeof(gti)
                if not u.GetGUIThreadInfo(0, ctypes.byref(gti)):
                    continue
                hwnd = gti.hwndFocus
                if not hwnd:
                    continue
                pid = wintypes.DWORD(0)
                u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if not pid.value:
                    continue
                h = k.OpenProcess(QUERY, False, pid.value)
                if not h:
                    continue
                try:
                    buf = ctypes.create_unicode_buffer(1024)
                    n = wintypes.DWORD(1024)
                    ok = k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n))
                finally:
                    k.CloseHandle(h)
                if not ok or os.path.basename(buf.value).lower() != "mpv.exe":
                    continue
                self._ui(lambda: self._wv.Focus())
            except Exception:
                pass

    def _ui(self, fn):
        try:
            if self._panel.InvokeRequired:
                self._panel.BeginInvoke(self._action(fn))
            else:
                fn()
        except Exception:
            pass

    def set_rect(self, x, y, w, h, vw, vh):
        # 前端给的是 CSS 像素，WinForms 面板要物理像素。宽高必须用同一个缩放比：
        # 分开用 sx/sy 时，只要视口和 client 区的比例有微小差异，Panel 宽高比就被
        # 破坏，mpv 按 keepaspect 补黑边（尤其中间那条 1~2px 的竖黑边）。
        s = self._form.ClientSize.Width / max(1.0, vw)
        # 原生面板右边缘若正好压在 WebView2 容器边框上，会盖掉那 1px 浅灰边，
        # 露出 mpv 自己的黑底（用户截图里 x=1023 的纯黑竖线）。整体内缩 1px，
        # 让容器的 box-shadow 边框露出来。
        px, py = int(round(x * s)) + 1, int(round(y * s)) + 1
        pw = max(1, int(round(w * s)) - 2)
        # 高宽也从同一比例推，别独立 round：各差 1px 就会把 16:9 搓歪，
        # mpv keepaspect 再在右缘补一条细黑边。
        ph = max(1, int(round(pw * h / max(1.0, w))))

        def apply():
            # 只有尺寸/位置真的变了才动面板。每 400ms 无条件重设会持续触发
            # mpv 的 resize 事件，悬浮控制条刚显示就被它收回去。
            if self._last != (px, py, pw, ph):
                self._panel.Location = self._point(px, py)
                self._panel.Size = self._size(pw, ph)
                self._last = (px, py, pw, ph)
            if not self._panel.Visible:
                self._panel.Visible = True
                self._panel.BringToFront()

        self._ui(apply)

    def hide(self):
        self._ui(lambda: setattr(self._panel, "Visible", False))


class VolumeOverlay:
    """悬停音量按钮时浮在视频画面上的原生音量条。

    视频区是 mpv 的 WinForms 面板盖在 WebView2 上，DOM 浮层会被挡住，
    所以用 WinForms 子控件画在 mpv 面板里（显示可靠）。鼠标事件由网页
    喇叭区域捕获后通过 /api/volpopup 传进来（原生浮层收不到鼠标，
    WebView2 的 Chrome 窗口盖在所有 WinForms 子控件之上）。
    外观用标准子控件拼：白色卡片 + 数字 + 灰轨道 + 蓝填充 + 圆点。
    """

    W, H = 36, 116
    BAR_W, BAR_H = 4, 76
    PAD_TOP = 30

    def __init__(self, form, host, on_volume):
        import clr  # noqa: F401
        from System import Action
        from System.Drawing import Color, Point, Size, ContentAlignment
        from System.Windows.Forms import Panel, Label

        self._form = form
        self._host = host
        self._action = Action
        self._on_volume = on_volume
        self._point, self._size = Point, Size
        self._vol = 100
        self._last = None

        self._panel = Panel()
        self._panel.BackColor = Color.FromArgb(255, 255, 255, 255)
        self._panel.Visible = False
        self._lbl = Label()
        self._lbl.Text = "100"
        self._lbl.ForeColor = Color.FromArgb(255, 26, 26, 26)
        self._lbl.BackColor = Color.FromArgb(255, 255, 255, 255)
        self._lbl.TextAlign = ContentAlignment.MiddleCenter
        try:
            from System.Drawing import Font, FontStyle
            self._lbl.Font = Font("Segoe UI", 8.5, FontStyle.Bold)
        except Exception:
            pass
        self._panel.Controls.Add(self._lbl)
        self._track = Panel()
        self._track.BackColor = Color.FromArgb(255, 214, 219, 226)
        self._panel.Controls.Add(self._track)
        self._fill = Panel()
        self._fill.BackColor = Color.FromArgb(255, 0, 103, 192)
        self._panel.Controls.Add(self._fill)
        # WinForms 里后加的控件在最底层：轨道会把同位置的蓝色填充整个盖住
        # （截图里"100% 却是一条灰条"）。填充和圆点必须显式提到前面。
        self._fill.BringToFront()
        self._lbl.BringToFront()
        # 浮层挂进 mpv 面板：视频能盖住网页，浮层也就盖在视频上
        host._panel.Controls.Add(self._panel)

    def _scale(self):
        try:
            return self._form.ClientSize.Width / max(1.0, getattr(self, "_vw", self._form.ClientSize.Width))
        except Exception:
            return 1.0

    def _ui(self, fn):
        try:
            if self._panel.InvokeRequired:
                self._panel.BeginInvoke(self._action(fn))
            else:
                fn()
        except Exception:
            pass

    def _round(self, w, h):
        """圆角卡片：直角白条浮在画面上太生硬，切个 6px 圆角就融进去了。"""
        try:
            from System.Drawing.Drawing2D import GraphicsPath
            from System.Drawing import Region
            r = max(2, min(6, int(min(w, h) // 2)))
            path = GraphicsPath()
            path.AddArc(0, 0, 2 * r, 2 * r, 180, 90)
            path.AddArc(w - 2 * r, 0, 2 * r, 2 * r, 270, 90)
            path.AddArc(w - 2 * r, h - 2 * r, 2 * r, 2 * r, 0, 90)
            path.AddArc(0, h - 2 * r, 2 * r, 2 * r, 90, 90)
            path.CloseFigure()
            self._panel.Region = Region(path)
        except Exception:
            pass

    def _parts(self, s):
        bx = (self.W - self.BAR_W) // 2
        fh = max(1, int(round(self.BAR_H * self._vol / 100.0)))
        try:
            self._lbl.Text = str(int(self._vol))
            self._lbl.Location = self._point(0, int(round(4*s)))
            self._lbl.Size = self._size(int(round(self.W*s)), int(round(16*s)))
            self._track.Location = self._point(int(round(bx*s)), int(round(self.PAD_TOP*s)))
            self._track.Size = self._size(max(2,int(round(self.BAR_W*s))), int(round(self.BAR_H*s)))
            self._fill.Location = self._point(int(round(bx*s)), int(round((self.PAD_TOP+self.BAR_H-fh)*s)))
            self._fill.Size = self._size(max(2,int(round(self.BAR_W*s))), max(1,int(round(fh*s))))
        except Exception:
            pass

    def show(self, x, y, vw, vh, vol, anchor_x, anchor_y):
        """网页坐标：x,y 视频区左上角，anchor 喇叭中心；volume 当前音量。"""
        self._vw = vw
        self._vol = max(0, min(100, int(vol)))
        s = self._scale()
        # 相对 mpv 面板的局部坐标
        px = int(round((anchor_x - x) * s - self.W * s / 2))
        py = int(round((anchor_y - y - 16 - self.H) * s))
        pw = max(1, int(round(self.W * s)))
        ph = max(1, int(round(self.H * s)))

        def apply():
            try:
                if self._last != (px, py, pw, ph):
                    self._panel.Location = self._point(px, py)
                    self._panel.Size = self._size(pw, ph)
                    self._round(pw, ph)
                    self._last = (px, py, pw, ph)
                self._parts(s)
                if not self._panel.Visible:
                    self._panel.Visible = True
            except Exception:
                pass
        self._ui(apply)

    def hide(self):
        self._ui(lambda: setattr(self._panel, "Visible", False))

    def set_volume(self, vol):
        self._vol = max(0, min(100, int(vol)))
        s = self._scale()
        self._ui(lambda: self._parts(s))


class ProgressOverlay:
    """视频画面底部的进度条 —— 独立顶层小窗，浮在 mpv 视频之上。

    为什么不用 mpv 自己画（lua + ASS）：要靠脚本加载、靠页面发消息、靠 mpv 不被重启，
    任何一环出问题就是"条又没了"，网页也收不到它的鼠标事件。
    为什么不做成 mpv 面板里的子控件：mpv 用 --wid 嵌入后，它的子窗口压在同一父容器的
    所有 WinForms 子控件之上（实测：音量浮层、进度条都画不出来，窗口可见但完全被视频盖住）。
    所以这里做成无边框 TopMost 小窗，跟着视频区走：位置、进度、拖动、悬停全在自己手里。

    外观：深色细条（高 34），半透明灰轨道 + 蓝色已播段 + 右侧 00:12 / 01:22。
    """

    H = 34          # 逻辑高度（含上下留白），条本身 6px
    BAR = 6
    PAD = 14        # 条内左右留白
    MARGIN = 28     # 条两侧离画面边缘的留白
    BOTTOM = 58     # 距视频区底部

    def __init__(self, form, host, on_seek):
        import clr  # noqa: F401
        from System import Action
        from System.Drawing import Color, Point, Size, ContentAlignment, Font, FontStyle
        from System.Windows.Forms import (Form, FormBorderStyle, FormStartPosition,
                                          Panel, Label)

        self._form = form
        self._action = Action
        self._on_seek = on_seek
        self._point, self._size = Point, Size
        self._vw = 1920.0
        self._dur = 0.0
        self._pos = 0.0
        self._dragging = False
        self._last = None
        self._shown = False
        self._hooked = False

        win = Form()
        win.FormBorderStyle = getattr(FormBorderStyle, 'None')   # None 是 Python 关键字，只能这样取
        win.StartPosition = FormStartPosition.Manual
        win.ShowInTaskbar = False
        win.MinimizeBox = False
        win.MaximizeBox = False
        win.TopMost = False        # 靠 Owner 关系保证在主窗之上，见下
        win.Opacity = 0.94
        win.BackColor = Color.FromArgb(255, 16, 19, 24)
        win.Text = "PhotosWallProgress"
        # 关键：全屏时主窗自己是 TopMost，两个 TopMost 窗口谁在上看谁最后设置，
        # 光靠 TopMost 会被主窗压住（表现就是"条明明显示着却看不见"）。
        # 做成主窗的 Owned 窗口，z 序上天然永远在 owner 之上。
        try:
            win.Owner = form
        except Exception as e:
            self._log("owner-fail %r" % (e,))
        self._win = win

        self._track = Panel()
        self._track.BackColor = Color.FromArgb(255, 62, 68, 78)
        win.Controls.Add(self._track)

        self._fill = Panel()
        self._fill.BackColor = Color.FromArgb(255, 138, 180, 248)   # 主题蓝 #8AB4F8
        win.Controls.Add(self._fill)
        self._fill.BringToFront()

        self._lbl = Label()
        self._lbl.Text = "00:00 / 00:00"
        self._lbl.ForeColor = Color.FromArgb(255, 226, 232, 240)
        self._lbl.BackColor = Color.FromArgb(255, 16, 19, 24)
        self._lbl.TextAlign = ContentAlignment.MiddleRight
        try:
            self._lbl.Font = Font("Segoe UI", 8.5, FontStyle.Regular)
        except Exception:
            pass
        win.Controls.Add(self._lbl)
        self._lbl.BringToFront()

        for c in (win, self._track, self._fill, self._lbl):
            try:
                c.MouseDown += self._down
                c.MouseMove += self._move
                c.MouseUp += self._up
            except Exception:
                pass

        # 注意：这里绝不能挂 form.Deactivate -> hide。Show() 这个小窗会让主窗体
        # 失活一次，Deactivate 立刻把它藏起来，下一次轮询又 Show —— 500ms 一次死循环，
        # 表现就是"进度条一直闪、一直看不见"（日志里 show/hide 成对刷屏就是这个）。

        # 先把句柄建出来（此时还在 UI 线程）：之后每次刷新都能安全地 BeginInvoke 回来，
        # 也能在显示前就把 WS_EX_NOACTIVATE 打上，点它不会抢走播放器的键盘焦点。
        try:
            _ = win.Handle
            self._noactivate()
        except Exception as e:
            self._log("init-handle-fail %r" % (e,))

    # ---- 内部 ----
    def _scale(self):
        try:
            return self._form.ClientSize.Width / max(1.0, self._vw)
        except Exception:
            return 1.0

    def _log(self, msg):
        """出问题时的唯一线索：这些覆盖层的异常都是静默吞的，留个日志好查。"""
        try:
            import os, time
            p = os.path.join(os.environ.get("TEMP", "."), "pw_prog_overlay.log")
            with open(p, "a", encoding="utf-8") as f:
                f.write("%s %s\n" % (time.strftime("%H:%M:%S"), msg))
        except Exception:
            pass

    def _ui(self, fn):
        """一律回主窗体线程执行：小窗还没 Show 过时它没有句柄，InvokeRequired
        会假报 False，导致跨线程 Show 直接抛异常（表现就是"条永远不出现"）。"""
        try:
            self._form.BeginInvoke(self._action(fn))
        except Exception as e:
            self._log("ui-dispatch-fail %r" % (e,))
            try:
                fn()
            except Exception as e2:
                self._log("ui-run-fail %r" % (e2,))

    def _noactivate(self):
        """不抢焦点：点进度条时别把键盘焦点从播放器上抢走（WS_EX_NOACTIVATE）。"""
        if self._hooked:
            return
        try:
            import ctypes
            GWL_EXSTYLE, WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW = -20, 0x08000000, 0x00000080
            h = int(self._win.Handle.ToInt64())
            u = ctypes.windll.user32
            cur = u.GetWindowLongW(h, GWL_EXSTYLE)
            u.SetWindowLongW(h, GWL_EXSTYLE, cur | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)
            self._hooked = True
        except Exception:
            pass

    def _raise(self):
        """贴着主窗往上排：把条插到"主窗上方那个窗口"的下面，等于主窗正上方。
        不能用 HWND_TOPMOST —— 条已经是主窗的 Owned 窗口，系统托管它的层叠关系，
        硬设 TopMost 反而会跳出 owner 的层，被全屏主窗压住。"""
        try:
            import ctypes
            u = ctypes.windll.user32
            h = int(self._win.Handle.ToInt64())
            owner = int(self._form.Handle.ToInt64())
            prev = u.GetWindow(owner, 3)      # GW_HWNDPREV
            u.SetWindowPos(h, prev if prev else 0, 0, 0, 0, 0,
                           0x0002 | 0x0001 | 0x0010)   # NOMOVE|NOSIZE|NOACTIVATE
        except Exception:
            pass

    @staticmethod
    def _fmt(t):
        t = max(0, int(t or 0))
        h, s = divmod(t, 3600)
        m, s = divmod(s, 60)
        return ("%d:%02d:%02d" % (h, m, s)) if h else ("%02d:%02d" % (m, s))

    def _round(self, w, h):
        """切圆角：全宽直角黑条压在画面上太硬。"""
        try:
            from System.Drawing.Drawing2D import GraphicsPath
            from System.Drawing import Region
            r = max(2, min(10, int(h // 2)))
            path = GraphicsPath()
            path.AddArc(0, 0, 2 * r, 2 * r, 180, 90)
            path.AddArc(w - 2 * r, 0, 2 * r, 2 * r, 270, 90)
            path.AddArc(w - 2 * r, h - 2 * r, 2 * r, 2 * r, 0, 90)
            path.AddArc(0, h - 2 * r, 2 * r, 2 * r, 90, 90)
            path.CloseFigure()
            self._win.Region = Region(path)
        except Exception as e:
            self._log("round-fail %r" % (e,))

    def _parts(self, s):
        """按缩放比摆轨道/填充/文字，并刷新文字。轨道给右侧时间留出位置，
        别让文字压在蓝条上（那样越接近片尾越看不清）。"""
        try:
            w = max(1, int(round(self._win.Width)))
            hgt = max(1, int(round(self._win.Height)))
            pad = max(2, int(round(self.PAD * s)))
            barh = max(3, int(round(self.BAR * s)))
            tw = max(10, int(round(96 * s)))          # 右侧时间区宽度
            cy = (hgt - barh) // 2
            track_w = max(4, w - pad * 2 - tw)
            self._track.Location = self._point(pad, cy)
            self._track.Size = self._size(track_w, barh)
            frac = 0.0 if self._dur <= 0 else max(0.0, min(1.0, self._pos / self._dur))
            fill_w = max(0, int(round(track_w * frac)))
            self._fill.Location = self._point(pad, cy)
            self._fill.Size = self._size(fill_w, barh)
            self._fill.Visible = fill_w > 0
            self._lbl.Text = "%s / %s" % (self._fmt(self._pos), self._fmt(self._dur))
            self._lbl.Location = self._point(w - pad - tw, 0)
            self._lbl.Size = self._size(tw, hgt)
        except Exception as e:
            self._log("parts-fail %r" % (e,))

    def _local_frac(self):
        try:
            from System.Windows.Forms import Cursor
            p = self._win.PointToClient(Cursor.Position)
            w = max(1, self._win.Width)
            pad = max(2, int(round(self.PAD * self._scale())))
            tw = max(10, int(round(96 * self._scale())))
            # 拖到时间区里也算拖到末尾，别让最右 96px 变成拖不动的死区
            span = float(max(1, w - pad * 2 - tw))
            return max(0.0, min(1.0, (p.X - pad) / span))
        except Exception:
            return 0.0

    def _down(self, sender, e):
        self._dragging = True
        self._on_seek(self._local_frac(), self._dur)

    def _move(self, sender, e):
        if self._dragging:
            self._on_seek(self._local_frac(), self._dur)

    def _up(self, sender, e):
        self._dragging = False

    # ---- 外部接口 ----
    def show(self, x, y, w, h, vw, vh, pos, dur):
        """x,y,w,h 是视频区在网页里的矩形；vw,vh 是网页视口。"""
        self._vw = max(1.0, vw)
        self._pos = float(pos or 0)
        self._dur = float(dur or 0)
        s = self._scale()
        mx = int(round(self.MARGIN * s))
        pw = max(60, int(round(w * s)) - mx * 2)
        ph = max(12, int(round(self.H * s)))
        # 网页客户区左上角换算成屏幕坐标，再叠上视频区偏移
        try:
            org = self._form.PointToScreen(self._point(0, 0))
            ox, oy = int(org.X), int(org.Y)
        except Exception:
            ox = oy = 0
        px = ox + int(round(x * s)) + mx
        py = oy + int(round(y * s)) + max(0, int(round((h - self.BOTTOM) * s)) - ph)

        def apply():
            try:
                if not self._shown:
                    self._win.Show()
                    self._shown = True
                    self._noactivate()
                    self._log("show %s,%s %sx%s visible=%s" % (px, py, pw, ph, self._win.Visible))
                    # Show 会把焦点抢走，立刻还给主窗体：不然播放器的键盘快捷键会失灵
                    try:
                        self._form.Activate()
                    except Exception:
                        pass
                if self._last != (px, py, pw, ph):
                    from System.Drawing import Rectangle
                    self._win.Bounds = Rectangle(px, py, pw, ph)
                    self._round(pw, ph)
                    self._last = (px, py, pw, ph)
                self._raise()
                self._parts(s)
            except Exception as e:
                self._log("show-fail %r at %s,%s %sx%s" % (e, px, py, pw, ph))
        self._ui(apply)

    def hide(self):
        def apply():
            try:
                if self._shown:
                    self._log("hide")
                self._win.Hide()
                self._shown = False
            except Exception as e:
                self._log("hide-fail %r" % (e,))
        self._ui(apply)


def make_fullscreen_toggle(form):
    """屏幕全屏：把主窗口临时改成无边框、铺满当前显示器，返回是否已全屏。

    HTML5 的 requestFullscreen 在 WebView2 里只让网页内容铺满 WebView 控件，
    外面那圈 Windows 标题栏还在，用户看到的就是"点全屏没反应"。这里直接动
    原生窗口：先记下边框/位置/最大化状态，退出时原样还原。
    """
    from System import Action
    from System.Windows.Forms import FormBorderStyle, FormWindowState, Screen

    st = {"on": False, "border": None, "bounds": None, "state": None, "top": False}

    def apply(on):
        try:
            if on and not st["on"]:
                st["border"] = form.FormBorderStyle
                st["state"] = form.WindowState
                st["bounds"] = form.Bounds
                st["top"] = bool(form.TopMost)
                form.WindowState = FormWindowState.Normal     # 先退出最大化再改边框
                form.FormBorderStyle = FormBorderStyle(0)   # None 是 Python 关键字，用枚举值 0
                form.Bounds = Screen.FromControl(form).Bounds
                form.TopMost = True
                st["on"] = True
            elif not on and st["on"]:
                form.TopMost = bool(st["top"])
                form.WindowState = FormWindowState.Normal
                form.FormBorderStyle = st["border"]
                try:
                    form.Bounds = st["bounds"]
                except Exception:
                    pass
                form.WindowState = st["state"]
                st["on"] = False
            return st["on"]
        except Exception:
            return st["on"]

    def set_on(on):
        box = {"v": st["on"]}

        def run():
            box["v"] = apply(on)

        try:
            if form.InvokeRequired:
                form.Invoke(Action(run))
            else:
                run()
        except Exception:
            pass
        return box["v"]

    return set_on


def main():
    os.makedirs(THUMB_DIR, exist_ok=True)
    core.init_db()
    _start_transcode_helper()
    try:
        core.drag_tmp_cleanup()   # 清上次异常退出留下的拖出副本
    except Exception:
        pass

    # 迁移旧数据：若程序目录还没有 tags.db，从源码目录复制一份（保留已打标签）
    if not os.path.exists(DB_PATH):
        old = os.path.join(HERE, "tags.db")
        if os.path.exists(old):
            shutil.copy2(old, DB_PATH)
    old_thumbs = os.path.join(HERE, "thumbs")
    if os.path.isdir(old_thumbs):
        for fn in os.listdir(old_thumbs):
            src = os.path.join(old_thumbs, fn)
            dst = os.path.join(THUMB_DIR, fn)
            if os.path.isfile(src) and not os.path.exists(dst):
                shutil.copy2(src, dst)

    port = free_port()
    from http.server import ThreadingHTTPServer
    srv = ThreadingHTTPServer(("127.0.0.1", port), core.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    # WebView2 的沙箱进程在部分机器/部分时刻会起不来，表现是窗口一片纯黑或纯白、页面根本不加载。
    # 页面只来自本机 127.0.0.1，不加载任何外部内容，关掉沙箱不影响安全，能兜住这个白屏。
    os.environ.setdefault("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", "--no-sandbox")
    import webview
    # 带时间戳参数，强制每次启动都向服务端取最新界面，避免浏览器缓存旧页面
    url = "http://127.0.0.1:%d/?v=%d" % (port, int(time.time()))
    window = webview.create_window(
        "照片墙 · 标签管理  v%s" % core.VERSION,
        url,
        width=1400,
        height=900,
        min_size=(1000, 650),
        background_color="#12151b",
        confirm_close=False,
    )

    def on_shown():
        # pywebview 的事件回调不一定在 WinForms UI 线程；控件必须回 UI 线程创建。
        import clr  # noqa: F401
        from System import Action

        def build():
            try:
                core.MPV_HOST = MpvHost(window.native)

                def on_vol(v):
                    # 原生浮层拖动：写回 mpv + 通知前端同步喇叭图标/数字
                    try:
                        core._helper_json("/mpvcmd", {"cmd": "volume", "value": v})
                    except Exception:
                        pass
                    core.VOL_FROM_NATIVE[0] = (int(v), time.time())

                core.VOLUME_OVERLAY = VolumeOverlay(window.native, core.MPV_HOST, on_vol)

                def on_seek(frac, dur):
                    # 原生进度条被拖动：直接换算成绝对时间丢给 mpv
                    try:
                        if dur and dur > 0:
                            core._helper_json("/mpvcmd", {"cmd": "seekabs",
                                                          "seconds": max(0.0, min(1.0, frac)) * dur})
                    except Exception:
                        pass

                core.PROG_OVERLAY = ProgressOverlay(window.native, core.MPV_HOST, on_seek)
                core.WIN_FULLSCREEN[0] = make_fullscreen_toggle(window.native)
                core.DRAG_HOST = DragHost(window.native)
            except Exception:
                import traceback
                try:
                    with open(os.path.join(DATA_DIR, "mpvhost_error.log"), "w", encoding="utf-8") as f:
                        f.write(traceback.format_exc())
                except Exception:
                    pass
                core.MPV_HOST = None   # 极端情况下退回独立窗口，不影响照片功能
                core.VOLUME_OVERLAY = None

        try:
            window.native.Invoke(Action(build))
        except Exception:
            build()

    cleanup = {"thread": None}

    def on_closing():
        # 关闭时任何阻塞都会直接表现为「点了 × 窗口半天不动」，所以收尾全部丢后台：
        # closing 回调立刻返回，窗口马上消失，helper/mpv 在背后收掉。
        def _cleanup():
            try:
                srv.shutdown()
            except Exception:
                pass
            # 收掉 helper（连带 mpv）：否则关窗后它还要等 2 秒轮询才发现父进程没了，
            # 那段时间 8899 和视频文件都被占着（打包/更新文件时就会撞上"文件被占用"）。
            _stop_transcode_helper()
            # 拖出用的临时副本：退出全清（程序崩了也不怕，下次启动清旧的）
            try:
                core.drag_tmp_cleanup(all_of_it=True)
            except Exception:
                pass

        t = threading.Thread(target=_cleanup, name="pw-cleanup", daemon=True)
        cleanup["thread"] = t
        t.start()

    window.events.shown += on_shown
    window.events.closing += on_closing
    # 固定缓存目录并关闭隐私模式：界面localStorage与设置能跨重启保留，且随程序目录迁移
    webview.start(private_mode=False,
                  storage_path=os.path.join(DATA_DIR, "webview_data"))
    # 窗口已消失，这里只等后台收尾（通常 <1 秒，最多 6 秒），避免进程拖着不走
    if cleanup["thread"] is not None:
        cleanup["thread"].join(timeout=6)
    os._exit(0)


if __name__ == "__main__":
    main()
