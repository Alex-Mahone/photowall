# -*- coding: utf-8 -*-
"""照片墙桌面程序：内嵌 HTTP 服务 + pywebview 原生窗口。
双击 exe 即开一个独立软件窗口，不依赖浏览器、不显示地址栏。
标签数据 tags.db 与缩略图 thumbs 放在 exe 同目录，复制整个程序目录即可迁移。
"""
import os
import sys
import json
import time
import socket
import threading
import shutil

_BOOT_T0 = time.time()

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

# 程序目录与数据目录分离：exe 旁边只放程序（发版可整体替换），
# 库 / 缓存 / 配置统一放 data\，更新版本不必再担心清掉用户数据。
DATA_DIR = os.environ.get("PHOTOWALL_TEST_DATA_DIR") or os.path.join(BASE, "data")
try:
    os.makedirs(DATA_DIR, exist_ok=True)
except Exception:
    pass
# HTML 仍读 exe 旁边的文件，改页面无需重打包
HTML_PATH = os.path.join(BASE, "tag_gallery.html")
if not os.path.exists(HTML_PATH):
    src_html = os.path.join(RES, "tag_gallery.html")
    if not os.path.exists(src_html):
        src_html = os.path.join(HERE, "tag_gallery.html")
    if os.path.exists(src_html):
        shutil.copy2(src_html, HTML_PATH)
SHARE_HTML_PATH = os.path.join(BASE, "share_page.html")
if not os.path.exists(SHARE_HTML_PATH):
    src_share = os.path.join(RES, "share_page.html")
    if not os.path.exists(src_share):
        src_share = os.path.join(HERE, "share_page.html")
    if os.path.exists(src_share):
        shutil.copy2(src_share, SHARE_HTML_PATH)
os.environ["PHOTOWALL_DATA_DIR"] = DATA_DIR

import tag_server as core
core.BOOT_T0 = _BOOT_T0

# build.py 生成：HEAD 短哈希 + 构建时间。check_build.py 拿它当"产物对应哪个提交"的硬锚，
# 不依赖文件时间（touch / 恢复 mtime 都骗不过）。源码直跑时没有这个模块，回落成 dev。
try:
    from _build_stamp import STAMP as BUILD_STAMP
except Exception:
    BUILD_STAMP = "dev"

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
    # 测试实例自己没起过 helper，就别去打 8899 的 shutdown——那会误伤用户正在用的那份。
    if _HELPER_PROC is None and os.environ.get("PHOTOWALL_TEST_MODE") == "1":
        return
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


def _theme_dark():
    """当前主题是不是深色：先看 settings.json 的 theme，system 就跟随系统的深浅色。"""
    try:
        import json
        p = os.path.join(DATA_DIR, "settings.json")
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                t = str((json.load(f) or {}).get("theme") or "system").lower()
            if t == "dark":
                return True
            if t == "light":
                return False
    except Exception:
        pass
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
            v, _ = winreg.QueryValueEx(k, "AppsUseLightTheme")
            return not int(v)
    except Exception:
        return False        # 判断不出来按浅色走：白底总比黑底不突兀


def _dark_surface(form):
    """窗口底色和 WebView2 控件底色都换成页面背景色（跟主题走：浅色 #f3f3f3、深色 #202020）。

    清单第 8 / 9 条：启动首帧、最小化/最大化补间的那一瞬间，露出来的是系统默认的那层白——
    看着就是「开窗先白一下」和「动画时右侧一条浅色（黑）边」。窗口底和控件默认底都改成
    跟页面同一块底色以后，页面第一帧画出来之前露出的也是同一块底，接缝就看不出来了。
    2026-12-13 用户反馈：这里原来固定深色 #12151b，浅色主题下开窗先黑一下，改成跟主题。
    不透明色是必要的：WebView2 的 DefaultBackgroundColor 一旦设成透明，宿主那层反而更显眼。
    """
    try:
        import clr  # noqa: F401
        import System.Drawing as SD
        dark = _theme_dark()
        col = SD.Color.FromArgb(0x20, 0x20, 0x20) if dark else SD.Color.FromArgb(0xf3, 0xf3, 0xf3)
        try:
            form.BackColor = col
        except Exception:
            _boot_log("surface: form backcolor failed\n" + traceback.format_exc())
        wv = _find_webview2(form)
        if wv is None:
            _boot_log("surface: webview2 not found")
            return
        try:
            wv.DefaultBackgroundColor = col
            _boot_log("surface: ok (%s)" % ("dark" if dark else "light"))
        except Exception:
            _boot_log("surface: control failed\n" + traceback.format_exc())
    except Exception:
        _boot_log("surface failed\n" + traceback.format_exc())


def _enable_native_context_menu(form):
    """WebView2 这边要做两件事，跟页面的右键菜单配合。

    1. 关掉自动填充（IsGeneralAutofillEnabled）。它会在输入框下面弹一个原生下拉，
       是独立窗口、永远盖在页面元素之上——用户右键时那个「剪切 / 复制 / 粘贴」就被它压住了。
       桌面程序里的路径框也不该有浏览器那套输入历史。
    2. 打开原生菜单（AreDefaultContextMenusEnabled）。pywebview 在非 debug 模式下会把它关掉
       （webview/platforms/edgechromium.py: settings.AreDefaultContextMenusEnabled = _state['debug']）。
       页面现在自己画菜单，这里留着只是兜底：万一页面脚本出错，右键不至于完全没反应。

    就绪前赋值拿不到对象，所以用 Timer 轮询几次。
    """
    try:
        import clr  # noqa: F401
        from System.Windows.Forms import Timer
    except Exception:
        return
    wv = _find_webview2(form)
    if wv is None:
        _boot_log("contextmenu: webview2 control not found")
        return
    tries = {"n": 0}

    def tick(sender, args):
        tries["n"] += 1
        core = None
        try:
            core = wv.CoreWebView2
        except Exception:
            core = None
        if core is not None:
            try:
                core.Settings.AreDefaultContextMenusEnabled = True
                core.Settings.IsGeneralAutofillEnabled = False
                core.Settings.IsPasswordAutosaveEnabled = False
                _boot_log("contextmenu: native menus enabled, autofill off")
            except Exception:
                _boot_log("contextmenu: set failed\n" + traceback.format_exc())
            try:
                sender.Stop()
                sender.Dispose()
            except Exception:
                pass
        elif tries["n"] > 150:      # 15 秒还没就绪就放弃，不常驻轮询
            _boot_log("contextmenu: core webview2 not ready, give up")
            try:
                sender.Stop()
                sender.Dispose()
            except Exception:
                pass

    t = Timer()
    t.Interval = 100
    t.Tick += tick
    t.Start()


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
        self._poster_path = ""
        self._poster_on = False
        try:
            self._poster_over = PosterOverlay(form, self)
        except Exception as e:
            self._poster_over = None
            try:
                with open(os.path.join(DATA_DIR, "mpvhost_error.log"), "a", encoding="utf-8") as f:
                    f.write("poster overlay init failed: %r\n" % (e,))
            except Exception:
                pass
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

    def set_rect(self, x, y, w, h, vw, vh, poster=None):
        # 前端给的是 CSS 像素，WinForms 面板要物理像素。宽高必须用同一个缩放比：
        # 分开用 sx/sy 时，只要视口和 client 区的比例有微小差异，Panel 宽高比就被
        # 破坏，mpv 按 keepaspect 补黑边（尤其中间那条 1~2px 的竖黑边）。
        if poster is not None:
            self._poster_path = poster or ""
            self._poster_on = bool(poster and os.path.isfile(poster))
        s = self._form.ClientSize.Width / max(1.0, vw)
        # 面板要严格铺满容器、并向右下各多 1px：以前为了露出容器 1px 边框，
        # 把面板四周内缩 1px（px+1、pw-2），结果四周留出一条 1px 的缝 ——
        # 缝里透出网页 #mpvview 的浅色底，就是用户反复看到的"画面底部白线"
        # （贴在黑边上，像多出来一条进度条）。铺满 + 右下多 1px 把舍入缝吃掉，
        # 多出的 1px 压在控制栏 top 边框上，看不出来。
        px, py = int(round(x * s)), int(round(y * s))
        pw = max(1, int(round(w * s)) + 1)
        ph = max(1, int(round(h * s)) + 1)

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
            if self._poster_on and self._poster_over is not None:
                # 首帧还没解出来：缩略图盖层跟着视频面板一起摆，避免黑屏
                self._poster_over.show_now(self._poster_path, px, py, pw, ph)
            elif self._poster_over is not None:
                self._poster_over.hide_now()

        self._ui(apply)

    def poster_done(self):
        """mpv 已解出首帧：收掉缩略图盖层，露出真实画面。"""
        self._poster_on = False

        def apply():
            if self._poster_over is not None:
                self._poster_over.hide_now()

        self._ui(apply)

    def hide(self):
        self._poster_on = False
        self._poster_path = ""
        if self._poster_over is not None:
            self._poster_over.hide()
        self._ui(lambda: setattr(self._panel, "Visible", False))


class PosterOverlay:
    """视频起播前的首帧封面 —— 独立 Owned 无边框小窗，盖在 mpv 面板上。

    mpv 用 --wid 嵌入后窗口立刻出现，但第一帧解码前是黑的；WebView2 的 DOM
    又被原生面板挡住，所以复用 ProgressOverlay 的 Owned 窗口思路：先盖缩略图，
    等 helper 确认 time-pos 可读（首帧已渲染）再隐藏。WS_EX_TRANSPARENT 保证
    显示期间鼠标点击仍能穿透到视频/网页。
    """

    def __init__(self, form, host):
        import clr  # noqa: F401
        from System import Action
        from System.Drawing import Color
        from System.Windows.Forms import (Form, FormBorderStyle, FormStartPosition,
                                          PictureBox, PictureBoxSizeMode, DockStyle)

        self._form = form
        self._host = host
        self._action = Action
        self._win = Form()
        self._win.FormBorderStyle = getattr(FormBorderStyle, 'None')   # None 是 Python 关键字
        self._win.StartPosition = FormStartPosition.Manual
        self._win.ShowInTaskbar = False
        self._win.MinimizeBox = False
        self._win.MaximizeBox = False
        self._win.TopMost = False
        self._win.BackColor = Color.Black
        self._win.Text = "PhotosWallPoster"
        try:
            self._win.Owner = form
        except Exception:
            pass
        self._pic = PictureBox()
        self._pic.Dock = DockStyle.Fill
        self._pic.SizeMode = PictureBoxSizeMode.Zoom
        self._pic.BackColor = Color.Black
        self._win.Controls.Add(self._pic)
        self._img = None
        self._path = ""
        self._shown = False
        self._ever = False
        self._fading = False
        self._fade_gen = 0
        try:
            _ = self._win.Handle
        except Exception:
            pass

    def _ui(self, fn):
        try:
            self._form.BeginInvoke(self._action(fn))
        except Exception:
            try:
                fn()
            except Exception:
                pass

    def _style(self):
        try:
            import ctypes
            u = ctypes.windll.user32
            h = int(self._win.Handle.ToInt64())
            GWL_EXSTYLE = -20
            WS_EX_LAYERED, WS_EX_TRANSPARENT = 0x00080000, 0x00000020
            WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW = 0x08000000, 0x00000080
            cur = u.GetWindowLongW(h, GWL_EXSTYLE)
            u.SetWindowLongW(h, GWL_EXSTYLE,
                             cur | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)
        except Exception:
            pass

    def _set_alpha(self, a):
        try:
            import ctypes
            u = ctypes.windll.user32
            h = int(self._win.Handle.ToInt64())
            u.SetLayeredWindowAttributes(h, 0, max(0, min(255, int(a))), 2)
        except Exception:
            pass

    def _alpha(self, on):
        self._set_alpha(255 if on else 0)

    def _raise(self):
        try:
            import ctypes
            u = ctypes.windll.user32
            h = int(self._win.Handle.ToInt64())
            owner = int(self._form.Handle.ToInt64())
            prev = u.GetWindow(owner, 3)      # GW_HWNDPREV：插到主窗正上方
            u.SetWindowPos(h, prev if prev else 0, 0, 0, 0, 0,
                           0x0002 | 0x0001 | 0x0010)   # NOMOVE|NOSIZE|NOACTIVATE
        except Exception:
            pass

    def _load(self, path):
        from System.Drawing import Image, Bitmap
        from System.IO import FileStream, FileMode, FileAccess, FileShare
        try:
            fs = FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite)
            try:
                img = Image.FromStream(fs)
                bmp = Bitmap(img)
                img.Dispose()
            finally:
                fs.Close()
            if self._img is not None:
                try:
                    self._img.Dispose()
                except Exception:
                    pass
            self._img = bmp
            self._pic.Image = bmp
            return True
        except Exception:
            return False

    def _hide_now(self):
        """淡出封面：mpv 首帧已暂停在下面，140ms 透明过渡能吃掉两张图之间
        残余的色调/缩放微差，不会看到硬切一下。"""
        if not self._shown or self._fading:
            return
        self._fading = True
        self._fade_gen += 1
        gen = self._fade_gen

        def run():
            import time as _t
            steps = 8
            try:
                for i in range(1, steps + 1):
                    _t.sleep(0.018)
                    if gen != self._fade_gen:
                        return
                    a = int(255 * (steps - i) / steps)
                    self._ui(lambda v=a, g=gen: self._set_alpha(v) if g == self._fade_gen else None)
            finally:
                if gen == self._fade_gen:
                    self._fading = False
                    self._shown = False
                    self._ui(lambda g=gen: self._set_alpha(0) if g == self._fade_gen else None)

        import threading as _th
        _th.Thread(target=run, daemon=True).start()

    def _hide_now_instant(self):
        self._fade_gen += 1
        self._fading = False
        if self._shown:
            self._shown = False
            self._alpha(False)

    def hide_now(self):
        self._hide_now()

    def show_now(self, path, px, py, pw, ph):
        try:
            self._fade_gen += 1
            self._fading = False
            if path != self._path:
                self._path = path
                if not self._load(path):
                    self._img = None
                    self._pic.Image = None
                    self._hide_now()
                    return
            from System.Drawing import Rectangle, Point
            org = self._form.PointToScreen(Point(0, 0))
            self._win.Bounds = Rectangle(org.X + px, org.Y + py, pw, ph)
            if not self._ever:
                self._win.Show()
                self._ever = True
                self._style()
                try:
                    self._form.Activate()
                    wv = getattr(self._host, "_wv", None)
                    if wv is not None:
                        wv.Focus()
                except Exception:
                    pass
            if not self._shown:
                self._set_alpha(255)
                self._shown = True
            self._raise()
        except Exception:
            pass

    def show(self, path, px, py, pw, ph):
        def apply():
            self.show_now(path, px, py, pw, ph)

        self._ui(apply)

    def hide(self):
        self._ui(self._hide_now_instant)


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


def make_glyph_btn(paint):
    """造一个「图标按钮」：图标不用图标字体，直接按窗口进度条里那几个内联 <svg>
    的路径用 GDI+ 现画，保证两条同形（用字体近似的四格/四箭头一眼就能看出不一样）。
    paint(g, w, h) 由调用方提供；尺寸或状态变了调 .Invalidate() 重画。"""
    import clr  # noqa: F401
    from System.Windows.Forms import ControlStyles, PaintEventHandler, Panel
    p = Panel()
    try:
        p.SetStyle(ControlStyles.OptimizedDoubleBuffer |
                   ControlStyles.AllPaintingInWmPaint |
                   ControlStyles.UserPaint, True)
        p.UpdateStyles()
    except Exception:
        pass

    def _on_paint(sender, e):
        try:
            # UserPaint 模式下背景不会自动刷，先自己清一遍，否则移动/改尺寸时留残影
            e.Graphics.Clear(sender.BackColor)
            paint(e.Graphics, int(sender.Width), int(sender.Height))
        except Exception:
            pass

    p._pw_paint = PaintEventHandler(_on_paint)
    p.Paint += p._pw_paint
    return p


class ProgressOverlay:
    """全屏/沉浸态的视频控制条 —— 独立顶层小窗，浮在 mpv 视频之上。

    为什么不用 mpv 自己画（lua + ASS）：要靠脚本加载、靠页面发消息、靠 mpv 不被重启，
    任何一环出问题就是"条又没了"，网页也收不到它的鼠标事件。
    为什么不做成 mpv 面板里的子控件：mpv 用 --wid 嵌入后，它的子窗口压在同一父容器的
    所有 WinForms 子控件之上（实测：音量浮层、进度条都画不出来，窗口可见但完全被视频盖住）。
    所以这里做成无边框 Owned 小窗：显示、位置、进度、播放、音量、自动隐藏全在自己手里。

    内容（左到右）：播放/暂停 · 当前/总时长 · 进度条 · 音量图标 · 音量条。
    鼠标一动就出来，静止 2.6 秒自己收起；鼠标停在条上或正在拖动时不收。

    【两个进度条的名字，后面都按这个叫】
    - 「窗口进度条」= 网页里的 `#mpvbar`（tag_gallery.html），宿在视频下方、贴容器底的通栏，
      只在窗口态出现，配色跟随主题（浅色白底 / 深色 #2b2b2b）。
    - 「全屏进度条」= 本类，原生浮层，只在沉浸/全屏时浮在画面底部，配色由页面推送的主题色驱动。
    两者共用同一套规格：50px 高、左右内边距 12、圆角圆形播放键 38、时间 11px、
    进度轨道 4px + 13px 圆点拇指、音量条 4px + 11px 圆点拇指。
    """

    H = 50          # 逻辑高度（与窗口进度条 #mpvbar 一致）
    BAR = 4         # 进度轨道粗细（与 #mpvseek 一致）
    PAD = 12        # 左右内边距（与 #mpvbar padding 一致）
    MARGIN = 0      # 通栏：左右贴到视频区边缘（窗口进度条就是贴边的）
    BOTTOM = 0      # 贴到视频区最下方
    RADIUS = 0      # 直角；窗口进度条是通栏直角，不做圆角
    IDLE_MS = 3000  # 鼠标静止多久后收起（3 秒：进入沉浸/全屏时这条自动弹出来，
                    # 留够时间让人看见「退出」按钮；原来 1.5 秒太快，用户以为界面上没按钮）
    HOLD_MS = 4000  # 鼠标一直停在条上不动，最多挂多久也收起

    # Segoe MDL2 Assets 是 Windows 自带的图标字体，比自己画路径省事且不会缺字
    FONT_ICON = "Segoe MDL2 Assets"
    IC_PLAY = "\uE768"
    IC_PAUSE = "\uE769"
    IC_VOL = "\uE767"
    IC_MUTE = "\uE74F"
    # 注意：右端两个模式键的图标是 _draw_glyph 手绘的 24×24 路径，
    # 和上面这些 Segoe 字形常量无关，改字形不会影响绘制。

    def __init__(self, form, host, on_seek, on_play, on_volume, on_cmd=None,
                 on_skip=None):
        import clr  # noqa: F401
        from System import Action
        from System.Drawing import Color, Point, Size, ContentAlignment, Font, FontStyle
        from System.Windows.Forms import (Form, FormBorderStyle, FormStartPosition,
                                          Panel, Label, Timer)

        self._form = form
        self._host = host          # MpvHost：拿 _wv 用，显示后把键盘焦点还给 WebView2
        self._action = Action
        self._on_seek = on_seek
        self._on_play = on_play
        self._on_volume = on_volume
        self._on_cmd = on_cmd      # ('immersive' / 'fullscreen')：交给页面去切模式
        self._on_skip = on_skip    # (seconds)：后退/前进 5 秒
        self._point, self._size = Point, Size
        self._vw = 1920.0
        self._pos = 0.0
        self._dur = 0.0
        self._vol = 100.0
        self._lastvol = 100.0     # 静音前的音量，点喇叭回来用
        self._paused = False
        self._playmode = "stop"     # stop / loop / next：播放完停止、循环播放、顺序播放
        self._lastPlaymode = None
        self._mode = None          # None / 'seek' / 'vol'
        self._pending = None       # 'play' / 'mute'：按下时记着，松手没移动才算点击
        self._shown = False
        self._everShown = False    # 窗口是否已经在屏幕外 Show 过一次（之后不再 Show/Hide）
        self._enabled = False
        self._hooked = False
        self._lastp = None
        self._lastPaused = None   # 上一次画播放键时的暂停态，用来决定要不要重画图标
        self._lastActive = 0.0
        self._insideSince = None   # 光标一直停在条上的起点，用来做"挂着不动也收"
        self._lastUpd = 0.0        # 上一次收到页面 update 的时间：页面不推了就说明不该显示
        self._localPauseAt = 0.0   # 原生条上刚按过播放/暂停的时间：这段时间不让页面旧状态回盖
        # 两次页面推送之间的平滑纠偏：偏差不直接写回（那样会隔半秒往回抽一下），
        # 而是在 _corrDur 秒内稍微调速吃掉，显示值只会匀速前进。
        self._corr0 = 0.0
        self._corrAt = 0.0
        self._corrDur = 0.0
        # 实测播放速率：虚拟音频设备时钟偏慢时 mpv 实际只有 0.6x，进度条不能固定按 1x 外推
        self._rate = 1.0
        self._rateInit = False
        self._nposPrev = None
        self._nposAt = 0.0
        self._pal = None           # 页面推来的主题色 {'card','fg','sub','border','accent'}
        self._geom = (0, 0, 0, 0)
        self._last = None
        self._lastw = 0

        # 初始底色用白：条现在永远跟窗口进度条一样是浅色 card 底，页面第一次推主题色之前
        # 若先用深色底，Show 出来的头一两帧就是"白条上几个黑方块"（用户看到的黑块）。
        bg = Color.FromArgb(255, 255, 255, 255)
        win = Form()
        win.FormBorderStyle = getattr(FormBorderStyle, 'None')   # None 是 Python 关键字
        win.StartPosition = FormStartPosition.Manual
        win.ShowInTaskbar = False
        win.MinimizeBox = False
        win.MaximizeBox = False
        win.TopMost = False        # 靠 Owner 关系保证在主窗之上
        win.Opacity = 1.0          # 不透明：窗口进度条也是实心的，通栏白/深条不穿透画面
        win.BackColor = bg
        win.Text = "PhotosWallProgress"
        # 全屏时主窗自己是 TopMost，两个 TopMost 窗口谁在上看谁最后设置，
        # 光靠 TopMost 会被主窗压住（表现就是"条明明显示着却看不见"）。
        # 做成主窗的 Owned 窗口，z 序上天然永远在 owner 之上。
        try:
            win.Owner = form
        except Exception as e:
            self._log("owner-fail %r" % (e,))
        self._win = win

        def icon_lbl(ch, size=11):
            l = Label()
            l.Text = ch
            l.TextAlign = ContentAlignment.MiddleCenter
            l.BackColor = bg
            l.ForeColor = Color.FromArgb(255, 235, 240, 248)
            try:
                l.Font = Font(self.FONT_ICON, size, FontStyle.Regular)
            except Exception:
                pass
            return l

        # 顶部 1px 分隔线：窗口进度条是 border-top，通栏贴边时靠它跟画面分界
        self._topline = Panel()
        self._topline.BackColor = Color.FromArgb(255, 58, 58, 58)
        win.Controls.Add(self._topline)

        # 左端三键：后退 5 秒 / 播放暂停（38 圆实心 accent）/ 前进 5 秒 ——
        # 顺序和尺寸照抄窗口进度条 #mpvbar 里的 .mbtn / .mbtn.play
        self._btnPrev = self._mkbtn("prev", 18, "sub")
        self._btnPrev.BackColor = bg
        win.Controls.Add(self._btnPrev)

        self._btnPlay = self._mkbtn("play", 16, "white")
        self._btnPlay.BackColor = Color.FromArgb(255, 0, 103, 192)
        win.Controls.Add(self._btnPlay)

        self._btnNext = self._mkbtn("next", 18, "sub")
        self._btnNext.BackColor = bg
        win.Controls.Add(self._btnNext)

        # 时间：窗口进度条是「当前时间 | 轨道 | 总时长」，两个 .mtime 各 42px 居中、11px 字。
        # AutoSize 一定要关掉 —— Label 默认 AutoSize=True，Width 会被文字撑开，
        # 每跳一秒宽度就变、文字位置就挪一下（就是"重绘时时间跳出来"的来源）。
        def mtime():
            l = Label()
            l.AutoSize = False
            l.Text = "00:00"
            l.TextAlign = ContentAlignment.MiddleCenter
            l.BackColor = bg
            l.ForeColor = Color.FromArgb(255, 160, 160, 160)
            try:
                l.Font = Font("Segoe UI", 8.25, FontStyle.Regular)
            except Exception:
                pass
            return l

        self._lblCur = mtime()
        self._lblDur = mtime()
        win.Controls.Add(self._lblCur)
        win.Controls.Add(self._lblDur)

        # 进度命中区：只有 4px 的轨道太难点，命中区整高，视觉仍是细条
        self._phit = Panel()
        self._phit.BackColor = bg
        win.Controls.Add(self._phit)

        self._track = Panel()
        self._track.BackColor = Color.FromArgb(255, 58, 58, 58)
        self._phit.Controls.Add(self._track)

        self._fill = Panel()
        self._fill.BackColor = Color.FromArgb(255, 0, 103, 192)
        self._phit.Controls.Add(self._fill)
        self._fill.BringToFront()

        # 圆点拇指：外圈主题色 13px、内芯白色 9px，效果等同窗口进度条的
        # 「白底 + 2px 主题色描边」滑块，WinForms 没有描边色，就用两层圆叠
        self._thumb = Panel()
        self._thumb.BackColor = Color.FromArgb(255, 0, 103, 192)
        self._thumbIn = Panel()
        self._thumbIn.BackColor = Color.White
        self._thumb.Controls.Add(self._thumbIn)
        self._phit.Controls.Add(self._thumb)
        self._thumb.BringToFront()

        self._btnVol = icon_lbl(self.IC_VOL, 11)
        self._btnVol.ForeColor = Color.FromArgb(255, 240, 240, 240)
        win.Controls.Add(self._btnVol)

        # 播放方式：一个按钮循环切换 播放完停止 / 循环播放 / 顺序播放，
        # 位置和窗口进度条一致：总时长之后、音量图标之前。
        self._btnMode = self._mkbtn("mode", 18, "sub")
        self._btnMode.BackColor = bg
        win.Controls.Add(self._btnMode)

        # 模式按钮：左「四角框」= 窗口满屏（沉浸）开关，右「显示器」= 屏幕全屏开关。
        # 清单第27条：两种模式各一个键，进入和退出用同一个图标（不做图标随状态切换），
        # 点一下由页面 toggle 状态，和网页顶栏那两个按钮走同一条路，避免两套状态。
        self._btnImm = self._mkbtn("immersive", 18, "sub")
        self._btnImm.BackColor = bg
        win.Controls.Add(self._btnImm)

        self._btnFull = self._mkbtn("full", 18, "sub")
        self._btnFull.BackColor = bg
        win.Controls.Add(self._btnFull)

        # 清单第34条：这条控制栏最右那个 ✕ 不要了——沉浸态已经有网页右上角的关闭键，
        # Esc 也能退，多一个键反而和"四角框/显示器"两键挤在一起。这里只留两键。
        self._vhit = Panel()
        self._vhit.BackColor = bg
        win.Controls.Add(self._vhit)

        self._vtrack = Panel()
        self._vtrack.BackColor = Color.FromArgb(255, 58, 58, 58)
        self._vhit.Controls.Add(self._vtrack)

        self._vfill = Panel()
        self._vfill.BackColor = Color.FromArgb(255, 0, 103, 192)
        self._vhit.Controls.Add(self._vfill)
        self._vfill.BringToFront()

        self._vthumb = Panel()
        self._vthumb.BackColor = Color.FromArgb(255, 0, 103, 192)
        self._vthumbIn = Panel()
        self._vthumbIn.BackColor = Color.White
        self._vthumb.Controls.Add(self._vthumbIn)
        self._vhit.Controls.Add(self._vthumb)
        self._vthumb.BringToFront()

        # 新控件刚创建时是默认 200×100 的灰色 Panel，谁先 Show 就先露出这几块大方块
        # ——用户看到的"沉浸模式进度条上的黑块"就是它：窗口抢在 _parts() 排版之前显示出来。
        # 一律先藏起来，等 _parts() 排好位置再放出来，任何情况下都不会露出生尺寸。
        for c in (self._topline, self._btnPrev, self._btnPlay, self._btnNext,
                  self._lblCur, self._lblDur, self._phit, self._btnVol,
                  self._btnMode, self._btnImm, self._btnFull, self._vhit):
            try:
                c.Visible = False
            except Exception:
                pass

        for c in (win, self._btnPrev, self._btnPlay, self._btnNext,
                  self._lblCur, self._lblDur, self._phit, self._track,
                  self._fill, self._thumb, self._thumbIn, self._btnVol,
                  self._btnMode, self._vhit,
                  self._vtrack, self._vfill, self._vthumb, self._vthumbIn,
                  self._btnImm, self._btnFull):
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

        # 自动隐藏靠全局光标轮询：鼠标事件在 mpv 画面里根本到不了这边，
        # 只能自己看光标位置有没有在动。
        self._timer = Timer()
        # 30fps：原生进度条要在两次 500ms 页面更新之间按时间外推，
        # 120ms 一跳仍然能看出"一抽一抽"；33ms 才能连续走。
        self._timer.Interval = 33
        self._timer.Tick += self._tick
        try:
            self._timer.Start()
        except Exception as e:
            self._log("timer-fail %r" % (e,))

        # 跟着主窗走：Owned 窗口在 Windows 里**不**随 owner 移动，位置全靠我们自己摆。
        # 只靠页面 500ms 一次的 update 重算，拖动/缩放窗口时条就会落在原地、
        # 隔半秒才跳过去（看着就是"条和窗口分开移动"）。挂 Move/Resize 实时重摆。
        try:
            self._form.Move += self._on_geom
            self._form.Resize += self._on_geom
        except Exception as e:
            self._log("hook-geom-fail %r" % (e,))

    def _on_geom(self, sender, e):
        """主窗移动或缩放：立刻把条摆回视频区底部。"""
        try:
            if self._shown:
                self._place()
        except Exception as e:
            self._log("geom-fail %r" % (e,))

    # ---- 内部 ----
    def _clear_corr(self):
        self._corr0 = 0.0
        self._corrDur = 0.0

    def _disp_pos(self, now=None):
        """当前应显示的进度：基准 + 距上次更新外推 + 平滑纠偏。
        纠偏走完时把 _corr0 折进 _pos（_lastUpd 不变）保持位置连续；
        播放中偏移只改变速度，不允许倒退。"""
        if now is None:
            now = time.time()
        pos = float(self._pos)
        if self._mode == "seek" or self._paused or self._dur <= 0:
            return max(0.0, min(self._dur, pos)) if self._dur > 0 else max(0.0, pos)
        corr = 0.0
        if self._corrDur > 0:
            p = (now - self._corrAt) / self._corrDur
            if p >= 1.0:
                self._pos = pos = min(self._dur, max(0.0, pos + self._corr0))
                self._corr0 = 0.0
                self._corrDur = 0.0
            else:
                corr = self._corr0 * max(0.0, p)
        dt = max(0.0, now - self._lastUpd)
        return max(0.0, min(self._dur, pos + dt * self._rate + corr))

    def _log(self, msg):
        """出问题时的唯一线索：这些覆盖层的异常都是静默吞的，留个日志好查。
        只记状态切换与异常，且超过 256KB 就重写，别让日志越长越大。"""
        try:
            import os
            p = os.path.join(os.environ.get("TEMP", "."), "pw_prog_overlay.log")
            if os.path.exists(p) and os.path.getsize(p) > 262144:
                os.remove(p)
            with open(p, "a", encoding="utf-8") as f:
                f.write("%s %s\n" % (time.strftime("%H:%M:%S"), msg))
        except Exception:
            pass

    def _scale(self):
        try:
            return self._form.ClientSize.Width / max(1.0, self._vw)
        except Exception:
            return 1.0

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
        """不抢焦点：点控制条时别把键盘焦点从播放器上抢走（WS_EX_NOACTIVATE）。"""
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

    def _round(self, w, h):
        """圆角/直角。RADIUS=0 时回到直角（通栏贴边，和窗口进度条一致）。"""
        try:
            from System.Drawing.Drawing2D import GraphicsPath
            from System.Drawing import Region
            r = int(round(self.RADIUS * self._scale())) if self.RADIUS else 0
            if r <= 0:
                self._win.Region = None
                return
            r = min(r, int(h // 2))
            path = GraphicsPath()
            path.AddArc(0, 0, 2 * r, 2 * r, 180, 90)
            path.AddArc(w - 2 * r, 0, 2 * r, 2 * r, 270, 90)
            path.AddArc(w - 2 * r, h - 2 * r, 2 * r, 2 * r, 0, 90)
            path.AddArc(0, h - 2 * r, 2 * r, 2 * r, 90, 90)
            path.CloseFigure()
            self._win.Region = Region(path)
        except Exception as e:
            self._log("round-fail %r" % (e,))

    @staticmethod
    def _fmt(t):
        t = max(0, int(t or 0))
        h, s = divmod(t, 3600)
        m, s = divmod(s, 60)
        return ("%d:%02d:%02d" % (h, m, s)) if h else ("%02d:%02d" % (m, s))

    @staticmethod
    def _hex(s, default):
        """#RRGGBB / #RGB -> Color；解析不了就退回默认色。"""
        from System.Drawing import Color
        try:
            t = (s or "").strip().lstrip("#")
            if len(t) == 3:
                t = "".join(c * 2 for c in t)
            if len(t) != 6:
                return default
            return Color.FromArgb(255, int(t[0:2], 16), int(t[2:4], 16), int(t[4:6], 16))
        except Exception:
            return default

    # ---- 图标自绘（照抄窗口进度条里那几个内联 SVG 的 24×24 路径） ----
    def _mkbtn(self, kind, size, colorkey):
        """造图标按钮。paint 时才取颜色，所以换主题只要 _apply_pal + Invalidate，
        不用重建控件。colorkey: 'sub' 跟随主题次要色 / 'white' 播放键里的白图标。"""
        def _paint(g, w, h):
            self._draw_glyph(g, kind, w, h, size, colorkey)
        return make_glyph_btn(_paint)

    def _draw_glyph(self, g, kind, w, h, size, colorkey):
        """kind: prev/next/play/pause/imm/full。
        坐标全部是窗口进度条 SVG 的 24×24 视图盒坐标，按按钮尺寸居中缩放。"""
        try:
            from System import Array, Single
            from System.Drawing import Color, Pen, PointF, RectangleF, SolidBrush
            from System.Drawing.Drawing2D import (GraphicsPath, LineCap, LineJoin,
                                                  SmoothingMode)
            g.SmoothingMode = SmoothingMode.AntiAlias
            if colorkey == "white":
                col = Color.White
            else:
                col = self._hex((self._pal or {}).get("sub"),
                                Color.FromArgb(255, 160, 160, 160))
            k = max(0.5, float(size) / 24.0)
            ox = (float(w) - 24.0 * k) / 2.0
            oy = (float(h) - 24.0 * k) / 2.0

            def pt(x, y):
                return PointF(Single(ox + x * k), Single(oy + y * k))

            def poly(pts):
                br = SolidBrush(col)
                path = GraphicsPath()
                path.AddPolygon(Array[PointF]([pt(x, y) for (x, y) in pts]))
                g.FillPath(br, path)
                path.Dispose()
                br.Dispose()

            if kind in ("play", "pause"):
                # 播放中显示暂停双竖，暂停中显示三角（和 #mpvbar.paused 的切换一致）
                if not self._paused:
                    br = SolidBrush(col)
                    g.FillRectangle(br, RectangleF(pt(6, 5).X, pt(6, 5).Y,
                                                   Single(4 * k), Single(14 * k)))
                    g.FillRectangle(br, RectangleF(pt(14, 5).X, pt(14, 5).Y,
                                                   Single(4 * k), Single(14 * k)))
                    br.Dispose()
                else:
                    poly([(7, 4.5), (19, 12), (7, 19.5)])
            elif kind == "prev":
                poly([(11.5, 12), (18, 7), (18, 17)])
                poly([(5, 12), (11.5, 7), (11.5, 17)])
            elif kind == "next":
                poly([(12.5, 12), (6, 7), (6, 17)])
                poly([(19, 12), (12.5, 7), (12.5, 17)])
            elif kind == "immersive":
                # 四角框：窗口满屏（沉浸）开关。进入/退出都用这一个图标，不随状态变。
                pen = Pen(col, Single(max(1.0, 2.0 * k)))
                pen.StartCap = LineCap.Round
                pen.EndCap = LineCap.Round
                pen.LineJoin = LineJoin.Round
                for pts in (((3, 9), (3, 3), (9, 3)),
                            ((15, 3), (21, 3), (21, 9)),
                            ((21, 15), (21, 21), (15, 21)),
                            ((9, 21), (3, 21), (3, 15))):
                    g.DrawLines(pen, Array[PointF]([pt(x, y) for (x, y) in pts]))
                pen.Dispose()
            elif kind == "full":
                pen = Pen(col, Single(max(1.0, 2.0 * k)))
                pen.LineJoin = LineJoin.Round
                g.DrawRectangle(pen, Single(pt(3, 4.5).X), Single(pt(3, 4.5).Y),
                                Single(18 * k), Single(12.5 * k))
                g.DrawLine(pen, pt(12, 17), pt(12, 21))
                g.DrawLine(pen, pt(8.5, 21), pt(15.5, 21))
                pen.Dispose()
            elif kind == "exit":
                # 退出键：一个 ✕，比沉浸/全屏那两个图标更直白
                pen = Pen(col, Single(max(1.2, 2.2 * k)))
                pen.StartCap = LineCap.Round
                pen.EndCap = LineCap.Round
                g.DrawLine(pen, pt(7, 7), pt(17, 17))
                g.DrawLine(pen, pt(17, 7), pt(7, 17))
                pen.Dispose()
            elif kind == "mode":
                pen = Pen(col, Single(max(1.3, 1.9 * k)))
                pen.StartCap = LineCap.Round
                pen.EndCap = LineCap.Round
                pen.LineJoin = LineJoin.Round
                if self._playmode == "loop":
                    # 循环播放：上下两条回环箭头
                    g.DrawLines(pen, Array[PointF]([pt(7, 8), pt(17, 8), pt(14.5, 5.5)]))
                    g.DrawLines(pen, Array[PointF]([pt(17, 16), pt(7, 16), pt(9.5, 18.5)]))
                elif self._playmode == "next":
                    # 顺序播放：列表 + 下一段三角
                    g.DrawLine(pen, pt(4, 6.5), pt(13, 6.5))
                    g.DrawLine(pen, pt(4, 11.5), pt(11, 11.5))
                    g.DrawLine(pen, pt(4, 16.5), pt(9, 16.5))
                    poly([(15, 10.5), (21, 14), (15, 17.5)])
                else:
                    # 播放完停止：播放三角 + 终止竖线
                    g.DrawLines(pen, Array[PointF]([pt(5, 6), pt(13.5, 12), pt(5, 18), pt(5, 6)]))
                    g.DrawLine(pen, pt(17.5, 6), pt(17.5, 18))
                pen.Dispose()
        except Exception as e:
            self._log("glyph-fail %s %r" % (kind, e))

    def _apply_pal(self):
        """全屏进度条直接套用窗口进度条的配色：底色 card、文字 sub、轨道 border、强调 accent。
        位置也贴画面最下方通栏、直角，观感与窗口进度条一致；
        只在沉浸/全屏时出现，行为（自动隐藏/拖动/音量）不变。"""
        try:
            from System.Drawing import Color
            p = self._pal or {}
            card = self._hex(p.get("card"), Color.FromArgb(255, 255, 255, 255))
            sub = self._hex(p.get("sub"), Color.FromArgb(255, 160, 160, 160))
            bd = self._hex(p.get("border"), Color.FromArgb(255, 58, 58, 58))
            acc = self._hex(p.get("accent"), Color.FromArgb(255, 76, 194, 255))
            self._win.BackColor = card
            for c in (self._phit, self._vhit):
                c.BackColor = card
            for l in (self._lblCur, self._lblDur):
                l.BackColor = card
                l.ForeColor = sub
            self._topline.BackColor = bd
            self._btnPlay.BackColor = acc
            self._btnPlay.ForeColor = Color.White
            self._btnVol.BackColor = card
            self._btnVol.ForeColor = sub
            for b in (self._btnPrev, self._btnNext, self._btnImm, self._btnFull,
                      self._btnMode):
                b.BackColor = card
                try:
                    b.Invalidate()
                except Exception:
                    pass
            self._track.BackColor = bd
            self._vtrack.BackColor = bd
            self._fill.BackColor = acc
            self._vfill.BackColor = acc
            self._thumb.BackColor = acc
            self._vthumb.BackColor = acc
        except Exception as e:
            self._log("pal-fail %r" % (e,))

    def _circle(self, c):
        """把控件裁成圆形（播放键、圆点拇指）。WinForms 没有 border-radius，只能设 Region。"""
        try:
            from System.Drawing import Region
            from System.Drawing.Drawing2D import GraphicsPath
            cw, ch = int(c.Width), int(c.Height)
            if cw <= 0 or ch <= 0:
                return
            p = GraphicsPath()
            p.AddEllipse(0, 0, cw, ch)
            c.Region = Region(p)
        except Exception as e:
            self._log("circle-fail %r" % (e,))

    def _parts(self, s):
        """按缩放比摆按钮/时间/轨道/音量，并刷新文字与图标。
        左右顺序、尺寸、间距全部照抄「窗口进度条」#mpvbar：
        内边距 12、间距 8；后退 34 / 播放 38 圆 / 前进 34；当前时间 42 | 轨道 | 总时长 42；
        音量图标 34 + 间距 6 + 音量条 76；右端沉浸 34、全屏 34。"""
        try:
            w = max(80, int(round(self._win.Width)))
            hgt = max(20, int(round(self._win.Height)))
            pad = max(6, int(round(self.PAD * s)))
            gap = max(4, int(round(8 * s)))
            b34 = max(24, int(round(34 * s)))
            btn = max(24, int(round(38 * s)))
            tm = max(30, int(round(42 * s)))
            vw = max(40, int(round(76 * s)))
            vgap = max(4, int(round(6 * s)))
            bar = max(3, int(round(self.BAR * s)))
            hit_h = max(12, int(round(26 * s)))
            th = max(9, int(round(13 * s)))
            thin = max(5, int(round(9 * s)))
            vth = max(8, int(round(11 * s)))
            vthin = max(4, int(round(7 * s)))

            def mid(h):
                return (hgt - h) // 2

            self._topline.Location = self._point(0, 0)
            self._topline.Size = self._size(w, max(1, int(round(1 * s))))

            # 左半：后退 5s · 播放 · 前进 5s · 当前时间（从左往右累加）
            x = pad
            self._btnPrev.Location = self._point(x, mid(b34))
            self._btnPrev.Size = self._size(b34, b34)
            x += b34 + gap
            self._btnPlay.Location = self._point(x, mid(btn))
            self._btnPlay.Size = self._size(btn, btn)
            self._circle(self._btnPlay)
            x += btn + gap
            self._btnNext.Location = self._point(x, mid(b34))
            self._btnNext.Size = self._size(b34, b34)
            x += b34 + gap
            self._lblCur.Location = self._point(x, 0)
            self._lblCur.Size = self._size(tm, hgt)
            x += tm + gap

            # 右半一律从右端反推，不靠累加：累加差 4px 最右按钮就顶出窗口
            full_x = w - pad - b34              # 最右：屏幕全屏（显示器），清单第34条去掉了后面的 ✕
            imm_x = full_x - b34 - gap          # 窗口满屏（四角框）
            vox = imm_x - gap - vw              # 音量条左端
            vbx = vox - vgap - b34              # 音量图标左端
            mbx = vbx - gap - b34               # 播放方式图标（总时长之后、音量之前）
            dur_x = mbx - gap - tm              # 总时长左端
            track_w = max(40, dur_x - gap - x)

            self._phit.Location = self._point(x, 0)
            self._phit.Size = self._size(track_w, hgt)
            cy = (hgt - bar) // 2
            self._track.Location = self._point(0, cy)
            self._track.Size = self._size(track_w, bar)
            # 页面每 500ms 推一次 pos；两次推送之间按真实时间外推，否则进度条只会
            # 每半秒往前跳一格（看着像抽搐）。拖动进度条/暂停时不外推。
            pos = self._disp_pos()
            frac = 0.0 if self._dur <= 0 else max(0.0, min(1.0, pos / self._dur))
            fw = max(0, int(round(track_w * frac)))
            self._fill.Location = self._point(0, cy)
            self._fill.Size = self._size(fw, bar)
            self._fill.Visible = fw > 0
            # 圆点拇指：13px 圆压在当前进度处，拖到头也不出界
            tx = min(track_w - th, max(0, fw - th // 2))
            self._thumb.Location = self._point(tx, mid(th))
            self._thumb.Size = self._size(th, th)
            self._thumbIn.Location = self._point((th - thin) // 2, (th - thin) // 2)
            self._thumbIn.Size = self._size(thin, thin)
            self._circle(self._thumb)
            self._circle(self._thumbIn)

            self._lblDur.Location = self._point(dur_x, 0)
            self._lblDur.Size = self._size(tm, hgt)

            self._btnMode.Location = self._point(mbx, mid(b34))
            self._btnMode.Size = self._size(b34, b34)
            if self._lastPlaymode is None or self._lastPlaymode != self._playmode:
                self._lastPlaymode = self._playmode
                try:
                    self._btnMode.Invalidate()
                except Exception:
                    pass

            # 音量：34 的图标热区（视觉仍是裸图标）、音量条 76
            self._btnVol.Location = self._point(vbx, mid(b34))
            self._btnVol.Size = self._size(b34, b34)

            self._vhit.Location = self._point(vox, mid(hit_h))
            self._vhit.Size = self._size(vw, hit_h)
            vy = (hit_h - bar) // 2
            self._vtrack.Location = self._point(0, vy)
            self._vtrack.Size = self._size(vw, bar)
            vfrac = max(0.0, min(1.0, self._vol / 100.0))
            vfw = max(0, int(round(vw * vfrac)))
            self._vfill.Location = self._point(0, vy)
            self._vfill.Size = self._size(vfw, bar)
            self._vfill.Visible = vfrac > 0
            vtx = min(vw - vth, max(0, vfw - vth // 2))
            self._vthumb.Location = self._point(vtx, (hit_h - vth) // 2)
            self._vthumb.Size = self._size(vth, vth)
            self._vthumbIn.Location = self._point((vth - vthin) // 2, (vth - vthin) // 2)
            self._vthumbIn.Size = self._size(vthin, vthin)
            self._circle(self._vthumb)
            self._circle(self._vthumbIn)

            # 窗口满屏 / 屏幕全屏 / 退出：34 裸图标按钮，与音量图标同尺寸同节奏
            self._btnImm.Location = self._point(imm_x, mid(b34))
            self._btnImm.Size = self._size(b34, b34)
            self._btnFull.Location = self._point(full_x, mid(b34))
            self._btnFull.Size = self._size(b34, b34)

            self._lblCur.Text = self._fmt(pos)
            self._lblDur.Text = self._fmt(self._dur)
            self._btnVol.Text = self.IC_MUTE if self._vol <= 0.5 else self.IC_VOL
            # 播放键的三角/双竖只在状态真变了时重画，避免每秒无谓重绘
            # （注意别借用 _lastp：那是 _tick 里存光标位置的）
            if self._lastPaused is None or self._lastPaused != self._paused:
                self._lastPaused = self._paused
                try:
                    self._btnPlay.Invalidate()
                except Exception:
                    pass

            # 排版完成，放行（构造时先藏起来，见 _build 里的说明）
            for c in (self._topline, self._btnPrev, self._btnPlay, self._btnNext,
                      self._lblCur, self._lblDur, self._phit, self._btnVol,
                      self._btnMode, self._btnImm, self._btnFull, self._vhit):
                if not c.Visible:
                    c.Visible = True
        except Exception as e:
            self._log("parts-fail %r" % (e,))

    # ---- 鼠标 ----
    def _hit(self):
        from System.Windows.Forms import Cursor
        return self._win.PointToClient(Cursor.Position)

    def _down(self, sender, e):
        try:
            p = self._hit()
            self._lastActive = time.time()
            if self._btnPrev.Bounds.Contains(p):
                self._pending = "prev"
            elif self._btnNext.Bounds.Contains(p):
                self._pending = "next"
            elif self._btnPlay.Bounds.Contains(p):
                self._pending = "play"
            elif self._btnVol.Bounds.Contains(p):
                self._pending = "mute"
            elif getattr(self, "_btnMode", None) is not None and self._btnMode.Bounds.Contains(p):
                self._pending = "mode"
            elif getattr(self, "_btnImm", None) is not None and self._btnImm.Bounds.Contains(p):
                self._pending = "immersive"
            elif getattr(self, "_btnFull", None) is not None and self._btnFull.Bounds.Contains(p):
                self._pending = "full"
            elif self._phit.Bounds.Contains(p):
                self._mode = "seek"
                self._seek_at(p.X)
            elif self._vhit.Bounds.Contains(p):
                self._mode = "vol"
                self._vol_at(p.X)
        except Exception as e:
            self._log("down-fail %r" % (e,))

    def _move(self, sender, e):
        try:
            if self._mode is None:
                return
            self._lastActive = __import__("time").time()
            p = self._hit()
            if self._mode == "seek":
                self._seek_at(p.X)
            else:
                self._vol_at(p.X)
        except Exception:
            pass

    def _up(self, sender, e):
        try:
            if self._pending in ("prev", "next"):
                # 后退/前进 5 秒：和窗口进度条那两个键一样走相对 seek
                try:
                    if self._on_skip:
                        self._on_skip(-5 if self._pending == "prev" else 5)
                except Exception:
                    pass
            elif self._pending == "play":
                now = time.time()
                was_paused = self._paused
                if not was_paused:
                    # 暂停瞬间先按当前显示值冻结（含正在走的纠偏），别倒回上一次页面推送的 _pos
                    if self._mode != "seek" and self._dur > 0:
                        self._pos = self._disp_pos(now)
                    self._clear_corr()
                    self._paused = True
                else:
                    self._paused = False
                self._lastUpd = now
                self._localPauseAt = now
                self._parts(self._scale())
                try:
                    self._on_play()
                except Exception:
                    pass
            elif self._pending == "mute":
                self._vol = 0.0 if self._vol > 0.5 else max(1.0, self._lastvol)
                self._parts(self._scale())
                try:
                    self._on_volume(self._vol)
                except Exception:
                    pass
            elif self._pending == "mode":
                # 播放方式：本地先切图标，把目标状态交给页面统一保存并同步回 mpv
                order = ("stop", "loop", "next")
                try:
                    nxt = order[(order.index(self._playmode) + 1) % 3]
                except Exception:
                    nxt = "loop"
                self._playmode = nxt
                self._lastPlaymode = nxt
                try:
                    self._btnMode.Invalidate()
                except Exception:
                    pass
                try:
                    if self._on_cmd:
                        self._on_cmd("playmode:" + nxt)
                except Exception:
                    pass
            elif self._pending == "immersive":
                # 窗口满屏开关交给页面（页面是唯一状态持有者）；全屏态下页面会先退全屏
                try:
                    if self._on_cmd:
                        self._on_cmd("immersive")
                except Exception:
                    pass
            elif self._pending == "full":
                # 模式切换交给页面（它是唯一的模式状态持有者），这里只发意图
                try:
                    if self._on_cmd:
                        self._on_cmd("fullscreen")
                except Exception:
                    pass
            elif self._pending == "exit":
                # 退出键 = 按 Esc：页面侧 'esc' 自己判断"全屏就先退全屏，否则退沉浸"
                try:
                    if self._on_cmd:
                        self._on_cmd("esc")
                except Exception:
                    pass
            self._mode = None
            self._pending = None
        except Exception as e:
            self._log("up-fail %r" % (e,))

    def _seek_at(self, px):
        try:
            self._pos = self._frac(px, self._phit) * max(0.0, self._dur)
            self._clear_corr()
            # 拖动/松手后从当前位置重新起算外推，否则会拿松手前旧的 _lastUpd
            # 一路外推到片尾（或倒回旧位置）。
            self._lastUpd = time.time()
            self._parts(self._scale())
            self._on_seek(self._frac(px, self._phit), self._dur)
        except Exception:
            pass

    def _vol_at(self, px):
        try:
            f = self._frac(px, self._vhit)
            self._vol = 100.0 * f
            if self._vol > 0.5:
                self._lastvol = self._vol
            self._parts(self._scale())
            self._on_volume(self._vol)
        except Exception as e:
            self._log("vol-at-fail %r" % (e,))

    def _frac(self, px, ctl):
        w = max(1, ctl.Width)
        return max(0.0, min(1.0, (px - ctl.Left) / float(w)))

    # ---- 显示/隐藏 ----
    def _alpha(self, on):
        """用分层窗口的 alpha 显隐，位置永远不动。

        Hide()/Show() 和"把窗口移出屏幕再移回来"都会让 Windows 先给出未绘制的窗体内容，
        50px 通栏闪一帧黑 —— 用户截图里那块黑就是这个。alpha 只是合成层的不透明度，
        不触发绘制，切过去就是已经画好的画面，不会有中间帧。
        隐藏时顺带打上 WS_EX_TRANSPARENT，让看不见的条不挡住底下的鼠标点击。
        """
        try:
            import ctypes
            u = ctypes.windll.user32
            GWL_EXSTYLE, WS_EX_LAYERED, WS_EX_TRANSPARENT = -20, 0x00080000, 0x00000020
            LWA_ALPHA = 0x2
            h = int(self._win.Handle.ToInt64())
            cur = u.GetWindowLongW(h, GWL_EXSTYLE)
            ex = cur | WS_EX_LAYERED
            if on:
                ex &= ~WS_EX_TRANSPARENT
            else:
                ex |= WS_EX_TRANSPARENT
            if ex != cur:
                u.SetWindowLongW(h, GWL_EXSTYLE, ex)
            u.SetLayeredWindowAttributes(h, 0, 255 if on else 0, LWA_ALPHA)
        except Exception as e:
            self._log("alpha-fail %r" % (e,))

    def _stage(self):
        """第一次把条 Show 出来（先摆在屏幕外，避免启动时闪一下），之后永远不再 Show/Hide。"""
        if self._everShown:
            return
        try:
            from System.Drawing import Rectangle
            self._shown = False
            self._win.Bounds = Rectangle(0, -20000, 200, self.H)
            self._win.Show()
            self._everShown = True
            self._noactivate()
            self._alpha(False)
            self._last = None
            self._place()              # 摆回正常位置，此时 alpha=0 看不见
            self._log("stage")
        except Exception as e:
            self._log("stage-fail %r" % (e,))

    def _show_now(self, why=""):
        try:
            self._lastActive = time.time()
            if not self._shown:
                self._shown = True
                self._place()          # 先把版面摆到当前进度再亮，避免亮出来的是上一帧
                if not self._everShown:
                    self._win.Show()
                    self._everShown = True
                self._alpha(True)
                self._noactivate()
                self._log("show %s" % (why,))
                try:
                    self._form.Activate()   # Show 会抢焦点，立刻还给主窗
                    # 主窗拿到焦点还不够：Esc/空格要在网页里生效，焦点必须落在 WebView2 上。
                    # 否则全屏时按 Esc 毫无反应（用户"全屏按 esc 退不出去"就是这个）。
                    wv = getattr(self._host, "_wv", None)
                    if wv is not None:
                        wv.Focus()
                except Exception:
                    pass
            self._raise()
        except Exception as e:
            self._log("show-fail %r" % (e,))

    def _hide_now(self, why="idle"):
        try:
            if self._shown:
                self._shown = False
                self._alpha(False)     # 只把不透明度降到 0，位置和绘制都不动
                self._log("hide-%s" % (why,))
        except Exception as e:
            self._log("hide-fail %r" % (e,))

    def _is_fg(self):
        """主窗（含它里面的 mpv 子窗口）是不是当前前台窗口。
        窗口被别的程序挡在后面时，光标扫过它原来的位置不该把条唤出来 —— 条是画在
        屏幕上的独立小窗，不判断前台就会浮在别人的窗口上面，看着像"遮挡无效"。"""
        try:
            import ctypes
            import os
            u = ctypes.windll.user32
            fg = u.GetForegroundWindow()
            if not fg:
                return False
            me = int(self._form.Handle.ToInt64())
            if int(fg) == me:
                return True
            # mpv 用 --wid 嵌进主窗，它的窗口在 owner 链上，取根窗口比就够
            try:
                if int(u.GetAncestor(int(fg), 2)) == me:   # GA_ROOT
                    return True
            except Exception:
                pass
            # 兜底：前台窗口属于本进程（拖拽层、音量浮层这类）
            pid = ctypes.c_ulong(0)
            u.GetWindowThreadProcessId(int(fg), ctypes.byref(pid))
            return int(pid.value) == os.getpid()
        except Exception:
            return True

    def _tick(self, sender, e):
        """全局光标轮询：动一下就出，静止 1.5 秒就收。"""
        try:
            if not self._enabled:
                return
            # 页面已经不再推送（退出沉浸、关灯箱、切到图片）就停手。
            # 阈值不能小：WebView2 在后台/被遮挡时会把 500ms 定时器节流到 1 秒以上，
            # 按 1.5 秒判死会把"正常播放中"误判成"页面不推了"，条就一显示就被收掉
            # ——这正是用户看到的"进度条又不见了、闪一下就没"。6 秒足够容忍节流。
            if self._lastUpd and time.time() - self._lastUpd > 6.0:
                self._enabled = False
                if self._shown:
                    self._hide_now("stale")
                return
            from System.Windows.Forms import Cursor
            p = Cursor.Position
            px, py = int(p.X), int(p.Y)
            moved = (self._lastp is None
                     or abs(px - self._lastp[0]) > 3 or abs(py - self._lastp[1]) > 3)
            self._lastp = (px, py)
            # 窗口在后台（被别的窗口挡住）就彻底不参与：不显示、已在显示的直接收。
            # 拖动中（_mode）保持，别把手里的进度条收走。
            if self._mode is None and not self._is_fg():
                self._insideSince = None
                if self._shown:
                    self._hide_now("bg")
                return
            if not self._form.Bounds.Contains(p):
                # 鼠标跑到别的屏幕上去了，别把条留在画面里
                if self._shown and self._mode is None:
                    self._hide_now("out")
                return
            inside = self._shown and self._win.Bounds.Contains(p)
            if self._shown:
                # 兜底：拖动/贴边/最大化这类不走 Move 的情况也跟上主窗
                self._place()
            # 鼠标停在条上不马上收（方便连着点播放/拖进度），但一直不动也别永远挂着：
            # 连续停在条上超过 HOLD_MS 就收，动一下再出来。拖动中（_mode）不算。
            if inside and self._mode is None:
                if self._insideSince is None:
                    self._insideSince = time.time()
                elif time.time() - self._insideSince > self.HOLD_MS / 1000.0:
                    self._lastp = (px, py)
                    self._insideSince = None
                    self._hide_now("hold")
                    return
            else:
                self._insideSince = None
            if moved or inside or self._mode is not None:
                self._lastActive = time.time()
                if not self._shown:
                    self._show_now("auto")
            elif self._shown and time.time() - self._lastActive > self.IDLE_MS / 1000.0:
                self._hide_now("idle")
        except Exception as e:
            self._log("tick-fail %r" % (e,))

    # ---- 外部接口 ----
    def update(self, x, y, w, h, vw, vh, pos, dur, paused, vol, wake=False, pal=None,
               playmode="stop", rate=None):
        """页面每 500ms 推一次：几何 + 进度 + 播放态 + 音量 + 主题色。
        wake=True 表示"这次要主动亮出来"（刚进全屏、刚点全屏按钮）。
        pal = {'card','fg','sub','border','accent'} 五个 hex，让全屏进度条和窗口进度条同色。
        rate = 页面根据 mpv 真实 time-pos 实测的播放速率（虚拟声卡偏慢时约 0.65）。"""
        if playmode in ("stop", "loop", "next"):
            self._playmode = playmode
        now = time.time()
        use_page_rate = False
        if rate is not None:
            try:
                rr = float(rate)
                if 0.15 < rr < 4.0:
                    self._rate = rr
                    self._rateInit = True
                    use_page_rate = True
            except Exception:
                pass
        local_hold = (now - self._localPauseAt) <= 1.2
        self._vw = max(1.0, vw)
        old_dur = self._dur
        self._dur = float(dur or 0)
        new_paused = self._paused if local_hold else bool(paused)
        if self._mode != "seek":
            npos = float(pos or 0)
            if self._dur > 0:
                npos = max(0.0, min(self._dur, npos))
            if local_hold:
                # 原生条刚切过播放/暂停，页面要等下一次 /api/mpvpos 才追上新状态：
                # 这段时间按本地显示值续走，不让页面旧状态拉回去，也不能原地冻结。
                self._pos = self._disp_pos(now)
                self._clear_corr()
                self._nposPrev = None
            elif self._paused or new_paused or old_dur <= 0:
                # 暂停态 / 起播 / 播放状态切换：直接以页面时间为准
                self._pos = npos
                self._clear_corr()
                self._nposPrev = None
                if old_dur <= 0:
                    self._rate = 1.0
                    self._rateInit = False
            elif npos <= 0.001 and (self._nposPrev is None or self._nposPrev <= 0.001) and npos <= self._pos + 0.05:
                # 页面在等 mpv 真正开始走 time-pos（起播缓冲），原生条也先停在 0，别自己跑出去
                self._pos = 0.0
                self._clear_corr()
                self._nposPrev = npos
                self._nposAt = now
            else:
                # 先用旧速率算当前显示值并固定锚点，再更新实测速率；
                # 若先改速率再算，会拿新速率重算过去半个轮询周期，进度条瞬间回退。
                cur = self._disp_pos(now)
                self._pos = cur
                self._clear_corr()
                # 页面已带实测速率时直接用；没有时退回按页面推送的进度自己估
                if not use_page_rate and self._nposPrev is not None:
                    dw = now - self._nposAt
                    dpos = npos - self._nposPrev
                    if dw > 0.15 and dpos > 0.015:
                        obs = dpos / dw
                        if 0.15 < obs < 4.0:
                            a = 0.4 if self._rateInit else 0.75
                            self._rate = max(0.2, min(4.0, self._rate * (1.0 - a) + obs * a))
                            self._rateInit = True
                self._nposPrev = npos
                self._nposAt = now
                # 播放→播放：页面推来的 npos 可能因网络/排队略有落后。
                # 按实测速率外推，偏差先用减速/加速平滑吃掉，只有 >2.5s 的循环/大跨度 seek 才直接跳；
                # 减速有下限，保证播放中显示值永不倒退。
                err = npos - cur
                if abs(err) > 2.5:
                    self._pos = npos
                    self._clear_corr()
                elif abs(err) > 0.06:
                    base_rate = max(0.2, self._rate)
                    if err < 0:
                        cdur = max(0.35, abs(err) / (base_rate * 0.55))
                    else:
                        cdur = max(0.35, min(3.0, err / (base_rate * 0.6)))
                    self._corr0 = err
                    self._corrAt = now
                    self._corrDur = cdur
                else:
                    self._clear_corr()
            self._lastUpd = now
        if not local_hold:
            self._paused = new_paused
        if self._mode != "vol":
            try:
                v = float(vol if vol is not None else 100)
            except Exception:
                v = 100.0
            self._vol = max(0.0, min(100.0, v))
            if self._vol > 0.5:
                self._lastvol = self._vol
        self._geom = (x, y, w, h, vw, vh)
        if isinstance(pal, dict) and pal:
            self._pal = pal
            self._ui(self._apply_pal)
        self._enabled = True
        if self._mode != "seek":
            self._lastUpd = now
        self._ui(self._stage)       # 首次把它 Show 到屏幕外，之后只靠移动位置显隐
        if wake:
            self._lastActive = time.time()
            self._ui(self._show_now)
        self._ui(self._place)

    def _place(self):
        try:
            x, y, w, h, vw, vh = self._geom
            s = self._scale()
            mx = int(round(self.MARGIN * s))
            pw = max(80, int(round(w * s)) - mx * 2)
            ph = max(20, int(round(self.H * s)))
            try:
                org = self._form.PointToScreen(self._point(0, 0))
                ox, oy = int(org.X), int(org.Y)
            except Exception:
                ox = oy = 0
            px = ox + int(round(x * s)) + mx
            py = oy + int(round(y * s)) + max(0, int(round((h - self.BOTTOM) * s)) - ph)
            if self._last != (px, py, pw, ph):
                from System.Drawing import Rectangle
                self._win.Bounds = Rectangle(px, py, pw, ph)
                self._round(pw, ph)
                self._last = (px, py, pw, ph)
            self._parts(s)
        except Exception as e:
            self._log("place-fail %r" % (e,))

    def hide(self):
        def apply():
            try:
                self._enabled = False
                self._hide_now()
            except Exception as e:
                self._log("hide-call-fail %r" % (e,))
        self._ui(apply)


def make_titlebar_toggle(form):
    """清单第37条：沉浸模式连 Windows 标题栏一起收掉（只去边框，不铺满屏幕、不改 TopMost）。

    做法和 make_fullscreen_toggle 一样：记下原边框与窗口尺寸，退出时原样还原。
    去掉边框后客户区会吃掉标题栏那 30 多 px，画面自然变大一点——这正是"沉浸"要的。
    """
    from System import Action
    from System.Windows.Forms import FormBorderStyle, FormWindowState

    st = {"on": False, "border": None, "bounds": None, "state": None}

    def apply(on):
        try:
            if on and not st["on"]:
                st["border"] = form.FormBorderStyle
                st["state"] = form.WindowState
                st["bounds"] = form.Bounds
                if form.WindowState != FormWindowState.Normal:
                    form.WindowState = FormWindowState.Normal
                form.FormBorderStyle = FormBorderStyle(0)   # None 是 Python 关键字，用枚举值 0
                st["on"] = True
            elif not on and st["on"]:
                form.FormBorderStyle = st["border"]
                try:
                    if st["bounds"] is not None:
                        form.Bounds = st["bounds"]
                except Exception:
                    pass
                try:
                    form.WindowState = st["state"]
                except Exception:
                    pass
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


def make_window_corner(form):
    """窗口四角圆角：Windows 11 原生 DWM 只提供三档圆角偏好（0 直角 / 4 小圆角 / 8 标准）。

    走 DwmSetWindowAttribute(DWMWA_WINDOW_CORNER_PREFERENCE)，保留系统圆角抗锯齿、
    窗口阴影与原生标题栏；传入逻辑 px，映射到最近一档并返回实际档位，不支持时返回 None。
    （SetWindowRgn 可做任意像素，但会破坏原生标题栏/阴影，且顶角会被 DWM 非客户区盖住，故不用。）
    """
    import ctypes
    from ctypes import wintypes
    from System import Action

    dwm = ctypes.windll.dwmapi
    try:
        dwm.DwmSetWindowAttribute.restype = ctypes.c_long
        dwm.DwmSetWindowAttribute.argtypes = [
            wintypes.HWND, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint]
    except Exception:
        pass
    DWMWA_WINDOW_CORNER_PREFERENCE = 33
    DWMWCP_DONOTROUND, DWMWCP_ROUND, DWMWCP_ROUNDSMALL = 1, 2, 3

    def pick(radius):
        try:
            r = float(radius)
        except Exception:
            r = 8.0
        if r <= 0.5:
            return DWMWCP_DONOTROUND
        if r <= 6.0:
            return DWMWCP_ROUNDSMALL
        return DWMWCP_ROUND

    def set_radius(radius):
        pref = pick(radius)
        box = {"ok": False}

        def run():
            try:
                hwnd = int(form.Handle.ToInt64())
                val = ctypes.c_int(pref)
                hr = dwm.DwmSetWindowAttribute(hwnd, DWMWA_WINDOW_CORNER_PREFERENCE,
                                               ctypes.byref(val), 4)
                box["ok"] = (hr == 0)
            except Exception:
                box["ok"] = False

        try:
            if form.InvokeRequired:
                form.Invoke(Action(run))
            else:
                run()
        except Exception:
            pass
        return pref if box["ok"] else None

    return set_radius


def make_fullscreen_toggle(form):
    """屏幕全屏：把主窗口临时改成无边框、铺满当前显示器，返回是否已全屏。

    HTML5 的 requestFullscreen 在 WebView2 里只让网页内容铺满 WebView 控件，
    外面那圈 Windows 标题栏还在，用户看到的就是"点全屏没反应"。这里直接动
    原生窗口：先记下边框/位置/最大化状态，退出时原样还原。
    """
    from System import Action
    from System.Drawing import Rectangle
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
                sc = Screen.FromControl(form)
                r = sc.Bounds
                form.Bounds = r
                # 无边框全屏时 Windows 仍按 DWM extended frame 留 1px 透明边，
                # 四周就透出一条桌面色；往外顶 2px 把这条缝推出屏幕
                form.Bounds = Rectangle(r.X - 2, r.Y - 2, r.Width + 4, r.Height + 4)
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


_SINGLE_INSTANCE_HANDLE = None


def _activate_existing_instance(timeout=3.0):
    """找已在运行的主窗口并提到前台；找不到返回 False。"""
    import ctypes
    from ctypes import wintypes

    u = ctypes.windll.user32
    hit = []
    CB = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd, _lparam):
        if not u.IsWindowVisible(hwnd):
            return True
        n = u.GetWindowTextLengthW(hwnd)
        if n <= 0:
            return True
        buf = ctypes.create_unicode_buffer(n + 1)
        u.GetWindowTextW(hwnd, buf, n + 1)
        if buf.value.startswith("照片墙"):
            hit.append(hwnd)
            return False
        return True

    cb = CB(_cb)
    t0 = time.time()
    while time.time() - t0 < timeout:
        u.EnumWindows(cb, 0)
        if hit:
            h = hit[0]
            if u.IsIconic(h):
                u.ShowWindow(h, 9)       # SW_RESTORE
            u.BringWindowToTop(h)
            u.SetForegroundWindow(h)
            if u.GetForegroundWindow() != h:
                # 前台锁：把目标线程与当前前台线程临时挂一起再抢一次
                tid_fg = u.GetWindowThreadProcessId(u.GetForegroundWindow(), None)
                tid_tg = u.GetWindowThreadProcessId(h, None)
                if tid_fg and tid_tg and tid_fg != tid_tg:
                    u.AttachThreadInput(tid_fg, tid_tg, True)
                    u.BringWindowToTop(h)
                    u.SetForegroundWindow(h)
                    u.AttachThreadInput(tid_fg, tid_tg, False)
            return True
        time.sleep(0.3)
    return False


def _boot_log(msg):
    r"""启动链路打点：写 data\startup.log（毫秒时间戳 + 启动后耗时，格式见 core.boot_log）。"""
    try:
        core.boot_log(msg)
        return
    except Exception:
        pass
    try:
        p = os.path.join(DATA_DIR, "startup.log")
        if os.path.exists(p) and os.path.getsize(p) > 256 * 1024:
            os.replace(p, p + ".1")      # 只留上一份，别无限长
        now = time.time()
        ms = int((now % 1) * 1000)
        with open(p, "a", encoding="utf-8") as f:
            f.write("%s.%03d [+%dms] pid=%d %s\n" % (
                time.strftime("%m-%d %H:%M:%S", time.localtime(now)), ms,
                int((now - _BOOT_T0) * 1000), os.getpid(), msg))
    except Exception:
        pass

_SINGLE_INSTANCE_NAME = "Local\\PhotoWall.SingleInstance"


def _find_running_instance():
    """跨会话找一个已经开着的实例，返回它监听的端口（没有就返回 0）。

    为什么不能只靠命名互斥量：`Local\\` 只在同一个会话/桌面里可见。程序在另一个
    桌面（比如虚拟桌面）里跑着时，这边双击图标会以为"没有实例"，于是起了第二个。
    两个实例共用 data\\webview_data，WebView2 的浏览器进程起不来，用户看到的就是
    **窗口一片黑**（服务端其实正常，端口也能访问）。所以先用端口探一遍。
    """
    import socket as _s
    import urllib.request as _u
    for port in range(8765, 8785):
        # 先花几十微秒试连一下：直接 urlopen 一个没人听的端口，在没有实例时
        # 20 个端口串起来能拖好几秒，双击下去就是"没反应"。
        try:
            with _s.socket() as c:
                c.settimeout(0.05)
                if c.connect_ex(("127.0.0.1", port)) != 0:
                    continue
        except Exception:
            continue
        try:
            with _u.urlopen("http://127.0.0.1:%d/api/settings" % port, timeout=0.6) as r:
                if r.status != 200:
                    continue
                body = r.read(2048)
            d = json.loads(body.decode("utf-8", "ignore"))
            # 认一下是不是自己人：这条接口返回的就是设置字典
            if isinstance(d, dict) and ("theme" in d or "thumbSize" in d):
                return port
        except Exception:
            continue
    return 0


def _show_already_running():
    """另一个桌面里开着一份、又没法把它的窗口叫到前面时，至少给个可读的提示，
    而不是让用户对着黑窗口发呆。"""
    import ctypes
    try:
        ctypes.windll.user32.MessageBoxW(
            None,
            "照片墙已经在运行了（可能在另一个桌面或虚拟桌面里）。\n"
            "请先关掉那一份，再重新打开；同时开两份会让第二个窗口黑屏。",
            "照片墙", 0x00000040)      # MB_ICONINFORMATION
    except Exception:
        pass


def _wait_mutex_gone(name, timeout=15.0):
    """等旧实例彻底退出（同名的互斥量对象消失），返回 True 表示可以接管。

    注意判据是"对象还在不在"，不是"有没有人持有"：PhotoWall 只用 CreateMutex
    做存在性标记，从来不 WaitForSingleObject 去抢所有权，所以互斥量始终是
    signaled 的 —— 按"无人持有"判断会立刻误判成旧实例已退出，拿去 CreateMutex
    又照样撞 183，进程白等一场直接退出（用户看到的就是双击没反应）。

    用户点窗口 X 之后进程还要 3~5 秒才真正结束（等转码子进程、关 WebView2），
    这几秒里双击图标就会走到这里。
    """
    import ctypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.restype = ctypes.c_void_p
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]

    t0 = time.time()
    while time.time() - t0 < timeout:
        h = k32.CreateMutexW(None, False, name)
        err = ctypes.get_last_error()
        if h:
            k32.CloseHandle(h)
        if err != 183:                   # 对象不存在了：旧实例已经彻底退出
            return True
        time.sleep(0.25)
    return False


def acquire_single_instance():
    """同一时间只允许一个实例；已在跑就把它提到前台并返回 False。

    用命名互斥量判断：进程退出时系统自动释放，不会留下需要清理的锁文件。
    旧实例正在退出（找不到窗口、但互斥量还没释放）时，等它退出后自己接管继续启动。
    """
    global _SINGLE_INSTANCE_HANDLE
    import ctypes

    # 自动化测试模式：总控会另开一个隔离实例（独立数据目录、随机端口、窗口隐藏），
    # 这时必须让开单实例锁，否则撞上用户正在用的那份就直接退出了。
    if os.environ.get("PHOTOWALL_TEST_MODE") == "1":
        _boot_log("acquire: test mode, skip single-instance lock")
        return True

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.restype = ctypes.c_void_p
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    h = k32.CreateMutexW(None, False, _SINGLE_INSTANCE_NAME)
    err = ctypes.get_last_error()
    if err != 183:                       # 没撞上已有实例：正常启动
        _SINGLE_INSTANCE_HANDLE = h
        _boot_log("acquire: got mutex")
        return True

    # 撞上了。**先把自己刚打开的句柄关掉**：不关的话对象被本进程续着命，
    # 下面等"对象消失"就永远等不到（旧实例早退了，等的却是自己）。
    try:
        if h:
            k32.CloseHandle(h)
    except Exception:
        pass
    _SINGLE_INSTANCE_HANDLE = None

    # 先试着把已有窗口叫到前面（正常"已经开着"的情况）。
    _boot_log("acquire: already exists")
    if _activate_existing_instance(2.0):
        _boot_log("acquire: activated existing window, exit")
        return False
    # 叫不到窗口 = 旧实例正在退出。等它彻底退掉，然后自己接管，
    # 别静默退出（那样用户双击完两边都没窗口）。
    _boot_log("acquire: no window -> wait mutex gone")
    if not _wait_mutex_gone(_SINGLE_INSTANCE_NAME, 15.0):
        # 等满也没等到：多半旧实例卡住没退。这时保持老行为，不再开第二个。
        _boot_log("acquire: wait timed out")
        _activate_existing_instance(1.0)
        return False
    h = k32.CreateMutexW(None, False, _SINGLE_INSTANCE_NAME)
    err = ctypes.get_last_error()
    _SINGLE_INSTANCE_HANDLE = h
    _boot_log("acquire: retake mutex err=%d" % err)
    if err == 183:                       # 极小概率：别人抢先开了
        _activate_existing_instance(2.0)
        return False
    return True


def _main_inner():
    _boot_log("main: begin, build stamp %s" % BUILD_STAMP)
    _boot_log("main: server tag_server %s" % getattr(core, "VERSION", "?"))
    # 先跨会话查一遍：另一个桌面里开着的实例，命名互斥量看不见，会把这里放过去。
    if os.environ.get("PHOTOWALL_TEST_MODE") != "1":
        other = _find_running_instance()
        if other:
            _boot_log("main: found instance on port %d" % other)
            if not _activate_existing_instance(2.0):
                _boot_log("main: other instance not activatable, notify and exit")
                _show_already_running()
            return
    if not acquire_single_instance():
        _boot_log("main: acquire said no, exit")
        return
    os.makedirs(THUMB_DIR, exist_ok=True)
    core.init_db()
    _start_transcode_helper()
    try:
        core.drag_tmp_cleanup()   # 清上次异常退出留下的拖出副本
    except Exception:
        pass

    # 迁移旧数据：若程序目录还没有 tags.db，从源码目录复制一份（保留已打标签）
    # 测试模式整段跳过：测试用的是临时数据目录，把开发目录的旧库/旧缩略图搬进去，
    # 一是破坏用例隔离（凭空多出 5000 多张缩略图、标签也不是测试库的），
    # 二是每次白拷 200 多 MB，三是拷到一半撞上 CopyFile2 句柄错误会直接把启动打断
    # （2026-12-14 流畅度层跑不起来就是这里 WinError 6 退出码 1）。
    if os.environ.get("PHOTOWALL_TEST_MODE") != "1":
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
                    try:
                        shutil.copy2(src, dst)
                    except OSError as e:   # 单个旧缩略图搬不动不该挡住启动
                        _boot_log("migrate thumb failed %s: %s" % (fn, e))

    port = free_port()
    _boot_log("main: port=%d" % port)
    from http.server import ThreadingHTTPServer
    srv = ThreadingHTTPServer(("127.0.0.1", port), core.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    # 先把文件列表算热：整库 7000 多个文件逐个 stat 要 1 秒多，WebView2 起窗口也要 2 秒左右，
    # 这段时间正好用来预热 /api/files 的缓存，页面打开时直接命中、首屏就是满墙
    # （否则先画"正在载入图库…"再跳，用户体感就是"要重新加载一次"）。
    def _warm_files():
        # 首屏用的是 scope=all；其余 scope 切过去时按需算（有内存缓存兜着）。
        # 必须等窗口先出来再算：整库 7000 多个文件 stat 一遍要 1.4 秒、纯 Python 循环，
        # 跟 WebView2 初始化抢 CPU/GIL，启动会明显变慢（用户反馈过"双击后启动变慢"）。
        # 首屏的数据由磁盘缓存 files_cache.json 顶上，这个预热只是把缓存刷新成最新。
        time.sleep(3.0)
        try:
            core._files_json("all")
        except Exception:
            pass
    threading.Thread(target=_warm_files, daemon=True, name="warm-files").start()

    # WebView2 的沙箱进程在部分机器/部分时刻会起不来，表现是窗口一片纯黑或纯白、页面根本不加载。
    # 页面只来自本机 127.0.0.1，不加载任何外部内容，关掉沙箱不影响安全，能兜住这个白屏。
    os.environ.setdefault("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", "--no-sandbox")
    # 自动化测试要连 WebView2 的调试端口（CDP）：只有环境变量指定端口时才开，正常启动不受影响。
    _cdp_port = os.environ.get("PHOTOWALL_CDP_PORT")
    if _cdp_port:
        _args = os.environ.get("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", "")
        os.environ["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = (
            _args + " --remote-debugging-port=" + str(_cdp_port)).strip()
        _boot_log("main: cdp port %s" % _cdp_port)
    import webview
    # 带时间戳参数，强制每次启动都向服务端取最新界面，避免浏览器缓存旧页面
    url = "http://127.0.0.1:%d/?v=%d" % (port, int(time.time()))
    window = webview.create_window(
        "照片墙  v%s" % core.VERSION,
        url,
        width=1400,
        height=900,
        min_size=(1000, 650),
        background_color="#12151b",
        confirm_close=False,
        # 测试模式可以把窗口藏起来：WebView2 照样初始化、页面照样按 1400×900 排版，
        # 只是不占用户桌面（跑测试时别闪一个窗口出来）。
        hidden=os.environ.get("PHOTOWALL_TEST_HIDDEN") == "1",
    )

    def on_shown():
        # pywebview 的事件回调不一定在 WinForms UI 线程；控件必须回 UI 线程创建。
        import clr  # noqa: F401
        from System import Action

        def build():
            try:
                _dark_surface(window.native)   # 清单 8/9：窗口底与 WebView 默认底换成页面背景色（跟主题）
                core.MPV_HOST = MpvHost(window.native)
                # 输入框要能右键复制/粘贴（pywebview 非 debug 下把原生右键菜单关了）
                try:
                    _enable_native_context_menu(window.native)
                except Exception:
                    _boot_log("contextmenu: hook failed\n" + traceback.format_exc())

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

                def on_play():
                    # 原生条的播放/暂停键：让 mpv 自己翻转 pause
                    try:
                        core._helper_json("/mpvcmd", {"cmd": "pause"})
                    except Exception:
                        pass

                def on_volume(v):
                    # 原生条的音量：写回 mpv，同时让网页的音量图标/数值跟上
                    try:
                        core._helper_json("/mpvcmd", {"cmd": "volume", "value": float(v)})
                    except Exception:
                        pass
                    core.VOL_FROM_NATIVE[0] = (int(v), time.time())

                def on_cmd(name):
                    # 原生条上的沉浸/全屏按钮：入队，等页面 500ms 轮询取走后执行
                    try:
                        import json as _json
                        import urllib.request as _u
                        req = _u.Request(
                            "http://127.0.0.1:%d/api/progcmd" % core.PORT,
                            data=_json.dumps({"cmd": name}).encode("utf-8"),
                            headers={"Content-Type": "application/json"})
                        _u.urlopen(req, timeout=2).read()
                    except Exception:
                        pass

                def on_skip(sec):
                    # 原生条的后退/前进 5 秒：相对 seek，和窗口进度条那两个键同一条命令
                    try:
                        core._helper_json("/mpvcmd", {"cmd": "seek", "seconds": float(sec)})
                    except Exception:
                        pass

                core.PROG_OVERLAY = ProgressOverlay(window.native, core.MPV_HOST,
                                                    on_seek, on_play, on_volume, on_cmd,
                                                    on_skip)
                core.WIN_FULLSCREEN[0] = make_fullscreen_toggle(window.native)
                core.WIN_TITLEBAR[0] = make_titlebar_toggle(window.native)
                core.WIN_RADIUS[0] = make_window_corner(window.native)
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
    # 测试实例（PHOTOWALL_TEST_MODE）用独立目录：跟用户正在用的那份共用同一个
    # WebView2 用户目录时，后来的那个会起不来、窗口一片黑。
    _wv_dir = "webview_data_test" if os.environ.get("PHOTOWALL_TEST_MODE") == "1" else "webview_data"
    _boot_log("main: webview.start")
    try:
        webview.start(private_mode=False,
                      storage_path=os.path.join(DATA_DIR, _wv_dir))
    except Exception:
        import traceback
        _boot_log("main: webview.start FAILED\n" + traceback.format_exc())
        raise
    # 窗口已消失，这里只等后台收尾（通常 <1 秒，最多 6 秒），避免进程拖着不走
    if cleanup["thread"] is not None:
        cleanup["thread"].join(timeout=6)
    os._exit(0)


def main():
    try:
        _main_inner()
    except Exception:
        import traceback
        _boot_log("FATAL\n" + traceback.format_exc())
        raise


if __name__ == "__main__":
    main()
