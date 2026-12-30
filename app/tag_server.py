# -*- coding: utf-8 -*-
"""本地照片墙服务：支持标签/评分/备注，标签存独立 SQLite，不碰 Billfish 数据库。"""
import os
import sys
import traceback
import io
import re
import glob
import gzip
import json
import math
import shutil
import struct
import sqlite3
import hashlib
import mimetypes
import subprocess
import tempfile
import random
import base64
import secrets
import zipfile
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import webbrowser
import ctypes
from ctypes import wintypes
from datetime import datetime
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, quote

HERE = os.path.dirname(os.path.abspath(__file__))
WS = os.path.dirname(HERE)
# 版本号唯一来源：窗口标题、页面角标、打包 exe 属性都以这里为准，
# 免得几处各写一遍然后对不上（v1.0 / v1.01 混着跑过）。
VERSION = "1.5.1"
sys.path.insert(0, os.path.join(WS, ".deps"))
try:
    import pillow_heif
    pillow_heif.register_heif_opener()
except Exception:
    pass
from PIL import Image, ImageOps, ImageDraw, ImageFile, ExifTags, ImageFilter, ImageFont
try:
    import segno
except Exception:
    segno = None

# 有些照片文件传输中断被截断，默认会整张拒收；允许加载已下载的部分，至少能看到画面
ImageFile.LOAD_TRUNCATED_IMAGES = True

# 打包后数据/HTML 跟随 exe 所在目录，改 HTML 无需重打包
BASE_DIR = os.environ.get("PHOTOWALL_DATA_DIR", HERE)
BOOT_T0 = time.time()
_BOOT_LOG_LOCK = threading.Lock()
_BOOT_EVENTS_LOGGED = set()


def boot_log(msg):
    """启动性能打点：写 data\\startup.log，带毫秒时间戳和启动后耗时（+ms）。

    桌面壳的 _boot_log 与前端 POST /api/boot_log 共用这一份格式，
    这样 surface: ok / data: ready / ui: first_paint 可以直接相减看耗时。
    """
    try:
        p = os.path.join(BASE_DIR, "startup.log")
        if os.path.exists(p) and os.path.getsize(p) > 256 * 1024:
            os.replace(p, p + ".1")
        now = time.time()
        ms = int((now % 1) * 1000)
        elapsed = int((now - BOOT_T0) * 1000)
        with open(p, "a", encoding="utf-8") as f:
            f.write("%s.%03d [+%dms] pid=%d %s\n" % (
                time.strftime("%m-%d %H:%M:%S", time.localtime(now)), ms,
                elapsed, os.getpid(), msg))
    except Exception:
        pass


DB = os.path.join(BASE_DIR, "tags.db")
APP_LOG = os.path.join(BASE_DIR, "app.log")
_APP_LOG_LOCK = threading.Lock()


def app_log(msg, detail=""):
    """统一错误日志：写 BASE_DIR\\app.log（超过 2MB 轮转一份 .1）。"""
    try:
        os.makedirs(BASE_DIR, exist_ok=True)
        if os.path.exists(APP_LOG) and os.path.getsize(APP_LOG) > 2 * 1024 * 1024:
            try:
                os.replace(APP_LOG, APP_LOG + ".1")
            except Exception:
                pass
        now = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
        text = "[%s] %s" % (now, str(msg)[:4000])
        if detail:
            text += "\n" + str(detail)[:12000]
        with _APP_LOG_LOCK:
            with open(APP_LOG, "a", encoding="utf-8") as f:
                f.write(text.rstrip() + "\n")
    except Exception:
        pass


def app_log_exc(prefix):
    """在 except 块里调用：记录当前异常堆栈到 app.log。"""
    try:
        app_log(prefix, traceback.format_exc())
    except Exception:
        pass


def _thread_excepthook(args):
    try:
        detail = "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback))
        name = getattr(getattr(args, "thread", None), "name", "?")
        app_log("后台线程未捕获异常 [%s]" % name, detail)
    except Exception:
        pass


try:
    threading.excepthook = _thread_excepthook
except Exception:
    pass


def _sys_excepthook(exc_type, exc_value, exc_tb):
    try:
        detail = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        app_log("主线程未捕获异常", detail)
    except Exception:
        pass
    sys.__excepthook__(exc_type, exc_value, exc_tb)


try:
    sys.excepthook = _sys_excepthook
except Exception:
    pass


def db_conn(timeout=20):
    """统一 SQLite 连接：WAL + NORMAL 同步 + busy_timeout，给多个后台线程并发读写用。"""
    con = sqlite3.connect(DB, timeout=timeout)
    try:
        con.execute("PRAGMA busy_timeout=5000")
        con.execute("PRAGMA synchronous=NORMAL")
    except Exception:
        pass
    return con


# 后台元数据补扫（尺寸/原图尺寸/机型/镜头/拍摄日/GPS/视频探测）共用 I/O 闸门：
# 这些 worker 只在缺缓存时跑，但冷启动/新导入时可能同时扫全库，限制并发读盘避免彼此拖慢。
_META_IO_GATE = threading.Semaphore(2)


SETTINGS = os.path.join(BASE_DIR, "settings.json")
LIBS_JSON = os.path.join(BASE_DIR, "libs.json")
XMP_BACKUP = os.path.join(BASE_DIR, "xmp_backup")
THUMBS = os.path.join(BASE_DIR, "thumbs")
# 小尺寸缩略图缓存（从主缩略图再缩小，供小格子用；不改主缩略图缓存，可随时删）
SMALLTHUMBS = os.path.join(BASE_DIR, "thumbs_small")
RAWCACHE = os.path.join(BASE_DIR, "rawcache")
PREVIEWS = os.path.join(BASE_DIR, "previews")   # 大图“能立刻显示”的预览缓存（长边 2200）
EDIT_BACKUP_DIR = os.path.join(BASE_DIR, "edit_backups")   # 旧版编辑前的扁平备份，兼容迁移用
EDIT_VERSIONS_DIR = os.path.join(BASE_DIR, "edit_versions")  # 每张图每次状态的版本副本（可还原）
EDIT_HISTORY = os.path.join(BASE_DIR, "edit_history.json")   # 编辑历史清单
GIFTHUMBS = os.path.join(BASE_DIR, "gifthumbs")  # 动图缩略（限尺寸/限帧数，WebP），悬停播放用，可删
VIDCACHE = os.path.join(BASE_DIR, "vidcache")  # 视频转码预览缓存（H.264 MP4），可删，会按需重建
VIDMETA = os.path.join(BASE_DIR, "videometa.json")  # 视频时长/编码/分辨率缓存
DIMS = os.path.join(BASE_DIR, "dims.json")     # 宽高缓存：前端按真实比例排瀑布流，避免先占位再跳
HTML = os.path.join(BASE_DIR, "tag_gallery.html")

# 手机相册中转夹：iPhone 走 MTP，没有盘符，Win32 文件 API 打不开；在主进程里用 Shell COM 枚举
# MTP 设备也不靠谱（实测一次卡 4 分钟不返回、一次直接返回空表），所以不直接读手机，
# 改为盯住这个目录——用户在资源管理器里把手机里的月份文件夹拖进来，拷完这里就能扫描导入。
PHONE_INBOX = os.environ.get("PHOTOWALL_PHONE_INBOX") or (
    "D:\\iPhone导入" if os.path.isdir("D:\\") else os.path.join(os.path.expanduser("~"), "Pictures", "iPhone导入"))
# 手机照片的暂存区：选完手机文件夹先拷到这里，再当成普通文件夹走原有扫描/归类/查重。
# 对用户不可见（导入框里只有一个「浏览…」的路径框），下次选手机或关掉导入框就清掉。
PHONE_STAGE = os.path.join(BASE_DIR, "phone_stage")
_PHONE = {"key": None, "since": 0.0}
PHONE_PICK = os.path.join(BASE_DIR, "phone_pick.json")
PHONE_PICK_PS = os.path.join(BASE_DIR, "phone_pick.ps1")
PHONE_PICK_LOG = os.path.join(BASE_DIR, "phone_pick.log")
# 手机整机全导的分两步：脚本先把 Internal Storage 里的月份文件夹名字列出来（只列文件夹，不点进去数文件——
# MTP 上枚举文件会卡死），页面勾完把名字写进这个文件，脚本看到就只拷这几个
PHONE_SEL = os.path.join(BASE_DIR, "phone_sel.json")
_PHONE_START_LOCK = threading.RLock()
_PHONE_PROC = {"p": None}
_PHONE_LIST_BUSY = {"v": False}
# 最近一次导入失败要留盘：软件关掉/闪退后再开也要能看到，直到用户点「知道了」或补导成功才消。
IMPORT_ISSUE = os.path.join(BASE_DIR, "import_issue.json")
PHONE_PREV_ISSUE = os.path.join(BASE_DIR, "phone_prev_issue.json")
_ISSUE_LOCK = threading.Lock()


def import_issue_read():
    try:
        with io.open(IMPORT_ISSUE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def import_issue_write(d):
    with _ISSUE_LOCK:
        try:
            p = IMPORT_ISSUE + ".tmp"
            with io.open(p, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False)
            os.replace(p, IMPORT_ISSUE)
        except Exception:
            pass


def import_issue_clear(only_sig=None):
    with _ISSUE_LOCK:
        try:
            if only_sig:
                old = import_issue_read()
                if not old or old.get("sig") != only_sig:
                    return
            if os.path.exists(IMPORT_ISSUE):
                os.remove(IMPORT_ISSUE)
        except Exception:
            pass


def phone_issue_from_state(st):
    """把 phone_pick.json 的完成/失败状态转成一条可持久保存的导入问题；没问题返回 None。"""
    if not isinstance(st, dict):
        return None
    stage = st.get("stage")
    if stage == "done":
        failed = [str(x) for x in (st.get("failedFolders") or []) if x]
        partial = [str(x) for x in (st.get("partialFolders") or []) if x]
        note = str(st.get("note") or "")
        if not note and not failed and not partial:
            return None
        folders = []
        for x in failed + partial:
            if x not in folders:
                folders.append(x)
        if not folders:
            # 兼容旧版没写 failedFolders/partialFolders 的 note
            for x in re.findall(r"(\d{6}_[A-Za-z0-9]+)", note):
                if x not in folders:
                    folders.append(x)
        at = time.time()
        try:
            at = os.path.getmtime(PHONE_PICK)
        except Exception:
            pass
        return {"at": at, "kind": "phone", "note": note or "手机导入中断",
                "folders": folders, "failed": failed, "partial": partial,
                "selected": [str(x) for x in (st.get("selectedFolders") or [])],
                "dismissed": False}
    if stage == "error":
        msg = str(st.get("src") or "手机导入失败")
        at = time.time()
        try:
            at = os.path.getmtime(PHONE_PICK)
        except Exception:
            pass
        return {"at": at, "kind": "phone", "note": "手机拷贝失败：" + msg,
                "folders": [], "failed": [], "partial": [], "selected": [], "dismissed": False}
    return None


def _phone_issue_sync(st):
    """手机拷贝完成/失败时自动记到盘里（不看前端轮询是否还活着，闪退也不丢）。
    同一条问题已经记过（哪怕用户点过「知道了」）就不覆盖，避免关了又冒出来。"""
    d = phone_issue_from_state(st)
    if not d:
        return None
    sig = "phone|" + str(st.get("stage")) + "|" + d["note"]
    with _ISSUE_LOCK:
        old = import_issue_read()
        if old and old.get("sig") == sig:
            return old
        # 已经记着「某个文件夹没拷全」时，后面一次权限/连接报错不要把这条更重要的记录冲掉
        # （错误本身会显示在导入框的状态行里；没拷全的文件夹要留到补导成功再清）
        if old and not old.get("dismissed") and old.get("kind") == "phone" and (old.get("folders") or []) and not (d.get("folders") or []):
            return old
        d["sig"] = sig
        try:
            p = IMPORT_ISSUE + ".tmp"
            with io.open(p, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False)
            os.replace(p, IMPORT_ISSUE)
        except Exception:
            pass
        return d
PHONE_PICK_PS_TEXT = r"""param([string]$Out, [string]$Dest, [string]$Mode = "pick", [string]$Names = "")
$ErrorActionPreference = "Stop"
function W($stage, $src, $sig, $note, $list, $extra) {
  $o = [ordered]@{ stage = $stage; src = $src; sig = $sig }
  if ($note) { $o["note"] = $note }
  if ($list) { $o["list"] = @($list) }
  if ($extra) { foreach ($k in $extra.Keys) { $o[$k] = $extra[$k] } }
  [IO.File]::WriteAllText($Out, ($o | ConvertTo-Json -Compress -Depth 4), (New-Object Text.UTF8Encoding($false)))
}
W "picking" "" ""
Add-Type -AssemblyName System.Windows.Forms
$cs = @"
using System;
using System.Runtime.InteropServices;
public static class PickFolder {
  [ComImport, Guid("43826d1e-e718-42ee-bc55-a1e261c37bfe"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
  public interface IShellItem {
    void BindToHandler(); void GetParent();
    void GetDisplayName(uint sigdn, out IntPtr psz);
    void GetAttributes(); void Compare();
  }
  [ComImport, Guid("42f85136-db7e-439c-85f1-e4075d135fc8"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
  public interface IFileDialog {
    [PreserveSig] int Show(IntPtr parent);
    void SetFileTypes(); void SetFileTypeIndex(); void GetFileTypeIndex(); void Advise(); void Unadvise();
    void SetOptions(uint fos); void GetOptions();
    void SetDefaultFolder(); void SetFolder(); void GetFolder(); void GetCurrentSelection();
    void SetFileName([MarshalAs(UnmanagedType.LPWStr)] string name); void GetFileName();
    void SetTitle([MarshalAs(UnmanagedType.LPWStr)] string title);
    void SetOkButtonLabel([MarshalAs(UnmanagedType.LPWStr)] string label);
    void SetFileNameLabel([MarshalAs(UnmanagedType.LPWStr)] string label);
    void GetResult(out IShellItem item);
    void AddPlace(); void SetDefaultExtension(); void Close(); void SetClientGuid(); void ClearClientData(); void SetFilter();
  }
  [ComImport, Guid("d57c7288-d4ad-4768-be02-9d969532d960"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
  public interface IFileOpenDialog : IFileDialog {
    void GetResults(); void GetSelectedItems();
  }
  [ComImport, Guid("DC1C5A9C-E88A-4dde-A5A1-60F82A20AEF7")]
  public class FileOpenDialogCo { }
  [ComImport, Guid("947aab5f-0a5c-4c13-b4d6-4bf7836fc9f8"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
  public interface IFileOperation {
    void Advise(); void Unadvise(); void SetOperationFlags(uint f); void SetProgressMessage(); void SetProgressDialog();
    void SetProperties(); void SetOwnerWindow(); void ApplyPropertiesToItem(); void ApplyPropertiesToItems();
    void RenameItem(); void RenameItems(); void MoveItem(); void MoveItems();
    void CopyItem(IShellItem src, IShellItem dst, IntPtr sink);
    void CopyItems(); void DeleteItem(); void DeleteItems(); void NewItem();
    void PerformOperations(); void GetAnyOperationsAborted();
  }
  [ComImport, Guid("3ad05575-8857-4850-9277-11b85bdb8e09")]
  public class FileOperationCo { }
  [DllImport("shell32.dll", CharSet = CharSet.Unicode, PreserveSig = false)]
  static extern void SHCreateItemFromParsingName(string path, IntPtr pbc, ref Guid riid,
      [MarshalAs(UnmanagedType.Interface)] out IShellItem item);
  static string Name(IShellItem item, uint sigdn) {
    IntPtr p; item.GetDisplayName(sigdn, out p);
    string s = Marshal.PtrToStringUni(p);
    Marshal.FreeCoTaskMem(p);
    return s;
  }
  // 返回 "解析名\n显示名"：设备里的文件夹解析名拿回来再 Namespace 是空的，
  // 得靠显示名回设备树里按名字找（实测唯一稳的路子）。
  public static string Pick(string title) {
    IFileOpenDialog dlg = (IFileOpenDialog)new FileOpenDialogCo();
    dlg.SetOptions(0x20);
    dlg.SetTitle(title);
    int hr = dlg.Show(IntPtr.Zero);
    if (hr != 0) return null;
    IShellItem item; dlg.GetResult(out item);
    return Name(item, 0x80028000) + "\n" + Name(item, 0);
  }
  public static void CopyTo(string srcName, string destDir) {
    Guid iid = new Guid("43826d1e-e718-42ee-bc55-a1e261c37bfe");
    IShellItem src; SHCreateItemFromParsingName(srcName, IntPtr.Zero, ref iid, out src);
    IShellItem dst; SHCreateItemFromParsingName(destDir, IntPtr.Zero, ref iid, out dst);
    IFileOperation op = (IFileOperation)new FileOperationCo();
    op.SetOperationFlags(0x0010 | 0x0200);
    op.CopyItem(src, dst, IntPtr.Zero);
    op.PerformOperations();
  }
}
// MTP 拷到一半常弹「复制文件或文件夹时出错:无法确定请求的值」：这个框是模态的，CopyHere 会一直等
// 人点确定，人不在电脑前就永远卡住（实测 22 个文件夹卡在第 5 个）。这里起一个后台线程盯着本进程
// 的窗口，标题带「出错/错误/无法」的框自动点「确定」，并把次数记下来给脚本判断这次拷贝是被打断的
public static class ErrorWatch {
  delegate bool EnumProc(IntPtr h, IntPtr l);
  [DllImport("user32.dll")] static extern bool EnumWindows(EnumProc f, IntPtr l);
  [DllImport("user32.dll")] static extern bool EnumChildWindows(IntPtr h, EnumProc f, IntPtr l);
  [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr h);
  [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetWindowText(IntPtr h, System.Text.StringBuilder s, int n);
  [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetClassName(IntPtr h, System.Text.StringBuilder s, int n);
  [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
  [DllImport("user32.dll")] static extern IntPtr GetDlgItem(IntPtr h, int id);
  [DllImport("user32.dll")] static extern int GetDlgCtrlID(IntPtr h);
  [DllImport("user32.dll")] static extern bool PostMessage(IntPtr h, uint msg, IntPtr w, IntPtr l);
  [DllImport("user32.dll")] static extern IntPtr SendMessage(IntPtr h, uint msg, IntPtr w, IntPtr l);
  [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr h, out RECT r);
  [DllImport("user32.dll")] static extern bool SetForegroundWindow(IntPtr h);
  [DllImport("user32.dll")] static extern bool SetCursorPos(int x, int y);
  [DllImport("user32.dll")] static extern void mouse_event(uint f, uint dx, uint dy, uint dw, UIntPtr e);
  struct RECT { public int L,T,R,B; }
  public static int hits = 0;
  public static int skipHits = 0;
  public static int permHits = 0;
  public static int replaceHits = 0;
  static System.Threading.Timer tm;
  static uint me;
  static IntPtr lastH = IntPtr.Zero;
  static DateTime lastT = DateTime.MinValue;
  static IntPtr lastSkipH = IntPtr.Zero;
  static DateTime lastSkipT = DateTime.MinValue;
  static IntPtr lastReplH = IntPtr.Zero;
  static DateTime lastReplT = DateTime.MinValue;
  public static void Start() {
    me = (uint)System.Diagnostics.Process.GetCurrentProcess().Id;
    tm = new System.Threading.Timer(delegate(object st) { Sweep(); }, null, 800, 800);
  }
  public static void Stop() { if (tm != null) { tm.Dispose(); tm = null; } }
  static IntPtr FindChildById(IntPtr h, int id) {
    IntPtr found = IntPtr.Zero;
    EnumChildWindows(h, delegate(IntPtr ch, IntPtr l) {
      if (found == IntPtr.Zero && GetDlgCtrlID(ch) == id) found = ch;
      return true;
    }, IntPtr.Zero);
    return found;
  }
  static void ClickControl(IntPtr owner, IntPtr ctl) {
    if (ctl == IntPtr.Zero) return;
    SetForegroundWindow(owner);
    RECT r; GetWindowRect(ctl, out r);
    int x = (r.L + r.R) / 2, y = (r.T + r.B) / 2;
    SetCursorPos(x, y);
    System.Threading.Thread.Sleep(50);
    mouse_event(0x0002, 0, 0, 0, UIntPtr.Zero);
    System.Threading.Thread.Sleep(50);
    mouse_event(0x0004, 0, 0, 0, UIntPtr.Zero);
  }
  static bool HandleReplace(IntPtr h) {
    // 「确认文件夹替换 / 替换或跳过文件」是模态框，CopyHere 会一直等：
    // 勾上「为所有当前项目执行此操作」再点「是」，后面遇到同名文件也不再问。
    IntPtr all = FindChildById(h, 16663);
    if (all != IntPtr.Zero) {
      IntPtr chk = SendMessage(all, 0x00F0, IntPtr.Zero, IntPtr.Zero);
      if ((chk.ToInt64() & 0x3) == 0) ClickControl(h, all);
    }
    IntPtr yes = FindChildById(h, 6);
    if (yes == IntPtr.Zero) yes = FindChildById(h, 1);
    if (yes == IntPtr.Zero) return false;
    ClickControl(h, yes);
    return true;
  }
  // 复制某个文件失败时系统框带「跳过」按钮：点「跳过」只丢这一个文件，后面的继续拷；
  // 没有跳过按钮（权限/设备掉线这类整机错误）才走原来的确定=中止。
  static IntPtr FindSkipButton(IntPtr h) {
    IntPtr found = IntPtr.Zero;
    EnumChildWindows(h, delegate(IntPtr ch, IntPtr l) {
      if (found == IntPtr.Zero && IsWindowVisible(ch)) {
        var cb = new System.Text.StringBuilder(64); GetClassName(ch, cb, 64);
        if (cb.ToString() == "Button") {
          var tb = new System.Text.StringBuilder(64); GetWindowText(ch, tb, 64);
          string bt = tb.ToString();
          if (bt.IndexOf("跳过") >= 0 || bt.IndexOf("Skip", StringComparison.OrdinalIgnoreCase) >= 0) {
            found = ch; return false;
          }
        }
      }
      return true;
    }, IntPtr.Zero);
    return found;
  }
  static IntPtr FindOkButton(IntPtr h) {
    IntPtr found = IntPtr.Zero;
    EnumChildWindows(h, delegate(IntPtr ch, IntPtr l) {
      if (found == IntPtr.Zero && IsWindowVisible(ch)) {
        var cb = new System.Text.StringBuilder(64); GetClassName(ch, cb, 64);
        if (cb.ToString() == "Button") {
          var tb = new System.Text.StringBuilder(64); GetWindowText(ch, tb, 64);
          string bt = tb.ToString();
          if (bt.Length > 0) found = ch;
        }
      }
      return true;
    }, IntPtr.Zero);
    return found;
  }
  static void Sweep() {
    try {
      EnumWindows(delegate(IntPtr h, IntPtr l) {
        if (!IsWindowVisible(h)) return true;
        uint pid; GetWindowThreadProcessId(h, out pid);
        if (pid != me) return true;
        var sb = new System.Text.StringBuilder(256);
        GetWindowText(h, sb, 256);
        string t = sb.ToString();
        /* 先处理文件夹合并确认框（不是错误，不要计入 hits） */
        bool isReplace = t.IndexOf("确认文件夹替换") >= 0 || t.IndexOf("替换或跳过文件") >= 0
          || FindChildById(h, 16663) != IntPtr.Zero;
        if (isReplace) {
          if (h == lastReplH && (DateTime.Now - lastReplT).TotalSeconds < 3) return true;
          lastReplH = h; lastReplT = DateTime.Now;
          if (HandleReplace(h)) { System.Threading.Interlocked.Increment(ref replaceHits); }
          return true;
        }
        string all = t;
        EnumChildWindows(h, delegate(IntPtr ch, IntPtr l2) {
          var sc = new System.Text.StringBuilder(512);
          GetWindowText(ch, sc, 512);
          if (sc.Length > 0) all += "|" + sc.ToString();
          return true;
        }, IntPtr.Zero);
        var cn = new System.Text.StringBuilder(64);
        GetClassName(h, cn, 64);
        IntPtr okBtn = GetDlgItem(h, 1);
        if (okBtn == IntPtr.Zero) okBtn = FindOkButton(h);
        /* 系统 MTP 错误框（如「你没有访问该设备的权限」）正文在 DirectUI 里枚举不到，
           用 #32770 + 设备名标题 + 可见按钮兜底识别；排除我们自己的文件夹选择框 */
        bool deviceErr = cn.ToString() == "#32770" && okBtn != IntPtr.Zero && t.IndexOf("选择") < 0 &&
          (t.IndexOf("Apple", StringComparison.OrdinalIgnoreCase) >= 0 || t.IndexOf("iPhone", StringComparison.OrdinalIgnoreCase) >= 0 || t.IndexOf("Android", StringComparison.OrdinalIgnoreCase) >= 0);
        bool perm = deviceErr || all.IndexOf("权限") >= 0 || all.IndexOf("访问该设备") >= 0 || all.IndexOf("访问被拒绝") >= 0;
        bool err = perm || t.IndexOf("出错") >= 0 || t.IndexOf("错误") >= 0 || t.IndexOf("无法") >= 0;
        if (err) {
          if (!perm) {
            IntPtr skip = FindSkipButton(h);
            if (skip != IntPtr.Zero) {
              if (h == lastSkipH && (DateTime.Now - lastSkipT).TotalSeconds < 2) return true;
              lastSkipH = h; lastSkipT = DateTime.Now;
              PostMessage(skip, 0x00F5, IntPtr.Zero, IntPtr.Zero);
              System.Threading.Interlocked.Increment(ref skipHits);
              return true;
            }
          }
          if (h == lastH && (DateTime.Now - lastT).TotalSeconds < 5) return true;
          lastH = h; lastT = DateTime.Now;
          IntPtr b = okBtn;
          if (b != IntPtr.Zero) PostMessage(b, 0x00F5, IntPtr.Zero, IntPtr.Zero);
          else PostMessage(h, 0x0010, IntPtr.Zero, IntPtr.Zero);
          System.Threading.Interlocked.Increment(ref hits);
          if (perm) System.Threading.Interlocked.Increment(ref permHits);
        }
        return true;
      }, IntPtr.Zero);
    } catch { }
  }
}
"@
Add-Type -TypeDefinition $cs -Language CSharp
[ErrorWatch]::Start()
# 三种跑法：pick＝弹系统框选（老路子）；list＝不弹框，直接把 Internal Storage 的文件夹名字报回去；
# copy＝不弹框，按给的名字拷。后两种给应用内「浏览」页里的手机那一栏用
$p = ""
$leaf = ""
if ($Mode -eq "pick") {
  $raw = [PickFolder]::Pick("选择手机里的文件夹：选 Internal Storage 会列出里面所有文件夹，勾着导；进一层选单个月份就只导那个月")
  if (-not $raw) { W "cancelled" "" ""; exit }
  $parts = $raw -split "`n", 2
  $p = $parts[0]
  $leaf = $parts[1]
  if ($p -notlike "::*") { W "path" $p ""; exit }
}
$null = [IO.Directory]::CreateDirectory($Dest)
$sh = New-Object -ComObject Shell.Application
function Find-Child($folder, $name) {
  for ($k = 0; $k -lt 40; $k++) {
    if ([ErrorWatch]::permHits -gt 0) { return $null }
    $it = @($folder.Items()) | Where-Object { $_.Name -eq $name } | Select-Object -First 1
    if ($it) { return $it }
    Start-Sleep -Milliseconds 400
  }
  return $null
}
$picks = @()
$BLOCK = @("Android", "LOST.DIR", ".Trash", '$RECYCLE.BIN', "System Volume Information")
# 暂存区里某个目录现在有多少文件、多大：只读本地盘，不碰手机（MTP 枚举文件会卡住，别试）
function StageSig($path) {
  try {
    $items = @(Get-ChildItem -LiteralPath $path -Recurse -File -Force -ErrorAction SilentlyContinue)
    $sum = ($items | Measure-Object -Property Length -Sum).Sum
    if ($null -eq $sum) { $sum = 0 }
    return "$($items.Count)/$([int64]$sum)"
  } catch { return "" }
}
$PERM_MSG = "iPhone 没有响应或还没授权访问：先完全退出电脑上的「Apple 设备」App（它会占用手机连接），保持手机解锁，拔掉数据线重插并在手机上点「信任」/允许访问照片；仍不行就换一个 USB 口或数据线再试"
try {
  # 设备不一定马上在「此电脑」里列出来（尤其应用内直接读、没先弹系统框的时候）：
  # 重试十几秒，别一次拿空就当没有手机
  $dev = $null
  for ($i = 0; $i -lt 30; $i++) {
    if ([ErrorWatch]::permHits -gt 0) { break }
    $thispc = $sh.Namespace(17)
    $dev = @($thispc.Items()) | Where-Object { $_.Path -like "::*" } | Select-Object -First 1
    if ($dev) { break }
    Start-Sleep -Milliseconds 500
  }
  if ([ErrorWatch]::permHits -gt 0) { W "error" $PERM_MSG ""; exit }
  if (-not $dev) { W "error" "没看到手机：先解锁手机、允许访问，再拔插一次数据线（设备的枚举服务被系统停了也会这样）"; exit }
  $storage = Find-Child $dev.GetFolder "Internal Storage"
  if ([ErrorWatch]::permHits -gt 0) { W "error" $PERM_MSG ""; exit }
  if (-not $storage) { W "error" "没找到 Internal Storage，手机可能锁屏了"; exit }
  if ($Mode -eq "list") {
    $hl0 = [ErrorWatch]::hits
    $kidsL = @(@($storage.GetFolder.Items()) | Where-Object { $_.IsFolder -and ($_.Name -notin $BLOCK) })
    if ([ErrorWatch]::permHits -gt 0) { W "error" $PERM_MSG ""; exit }
    if ([ErrorWatch]::hits -gt $hl0) { W "error" "读取手机文件夹时被系统打断，请拔插数据线后再试" ""; exit }
    W "folders" $p ($kidsL.Count.ToString()) "" (@($kidsL | ForEach-Object { $_.Name }))
    exit
  }
  if ($Mode -eq "copy") {
    $want = @($Names -split ",") | Where-Object { $_ }
    $picks = @(@($storage.GetFolder.Items()) | Where-Object { $_.IsFolder -and ($want -contains $_.Name) })
    if ([ErrorWatch]::permHits -gt 0) { W "error" $PERM_MSG ""; exit }
    if (-not $picks.Count) { W "error" "手机上没找到这些文件夹"; exit }
  } elseif ($leaf -eq "Internal Storage" -or $leaf -eq $dev.Name) {
    # 选到 Internal Storage（或设备本身）这一层＝整机全导，但照 30 个文件夹全拷会几十 GB、还要几十分钟，
    # 所以分两步：先把这一层的文件夹名字列给页面（只列文件夹，不点进去数文件——MTP 上枚举文件会卡住），
    # 用户勾完把名字写进 phone_sel.json，脚本看到才拷
    $kids = @(@($storage.GetFolder.Items()) | Where-Object { $_.IsFolder -and ($_.Name -notin $BLOCK) })
    if ([ErrorWatch]::permHits -gt 0) { W "error" $PERM_MSG ""; exit }
    if (-not $kids.Count) { W "error" "Internal Storage 里没有可导的文件夹"; exit }
    W "folders" $p ($kids.Count.ToString()) "" (@($kids | ForEach-Object { $_.Name }))
    $selFile = [IO.Path]::Combine([IO.Path]::GetDirectoryName($Out), "phone_sel.json")
    $tp = Get-Date
    $sel = $null
    while ($true) {
      [System.Windows.Forms.Application]::DoEvents()
      if (Test-Path -LiteralPath $selFile) {
        try { $sel = Get-Content -LiteralPath $selFile -Raw -Encoding UTF8 | ConvertFrom-Json } catch { $sel = $null }
        Remove-Item -LiteralPath $selFile -Force -ErrorAction SilentlyContinue
        break
      }
      if (((Get-Date) - $tp).TotalMinutes -gt 30) { W "cancelled" "" ""; exit }
      Start-Sleep -Milliseconds 400
    }
    $want = @($sel.names) | Where-Object { $_ }
    if (-not $want.Count) { W "cancelled" "" ""; exit }
    $picks = @($kids | Where-Object { $want -contains $_.Name })
    if (-not $picks.Count) { W "error" "勾选的文件夹在手机里没找到"; exit }
  } else {
    $one = Find-Child $storage.GetFolder $leaf
    if ([ErrorWatch]::permHits -gt 0) { W "error" $PERM_MSG ""; exit }
    if (-not $one) { W "error" ("设备里没找到文件夹：" + $leaf); exit }
    $picks = @($one)
  }
} catch {
  if ([ErrorWatch]::permHits -gt 0 -or $_.Exception.Message -match "权限|访问该设备|访问被拒绝") { W "error" $PERM_MSG ""; exit }
  W "error" ("设备树走查失败：" + $_.Exception.Message); exit
}
# 一个一个拷：每开始一个文件夹先看剩余空间（低于 3 GB 就停，别把系统盘塞满），
# 拷完这个再等它落盘稳定（同样只看本地文件数/大小），然后才轮到下一个
# 拷一个文件夹进暂存区，返回落了几个文件。
# MTP 拷贝是一张一张过来的、卡顿几十秒很常见：要连续 20 次（约 40 秒）没变化才算这个文件夹拷完，
# 判早了脚本退出会把还没拷完的复制任务一起掐掉。一个文件都没落（MTP 半路断了）就隔 3 秒再试，最多 3 次
# 拷一个文件夹进暂存区（返回落了几个文件），拷完等落盘稳定才轮到下一个。
# MTP 拷贝是一张一张过来的、卡顿几十秒很常见：要连续 20 次（约 40 秒）没变化才算这个文件夹拷完，
# 判早了脚本退出会把还没拷完的复制任务一起掐掉。
# 中途弹「出错」框会被后台线程自动点掉，这次算被打断（lastErrored），隔 3 秒把同一文件夹再拷一遍，
# 最多 3 遍（已落的会被覆盖）；3 遍都还被打断就标成「只拷了一部分」，接着拷下一个文件夹。
$script:lastErrored = $false
$script:lastTimedOut = $false
$script:lastSkipped = 0
$script:permErr = $false
function CopyFolder($item, $name) {
  $target = Join-Path $Dest $name
  $script:lastErrored = $false
  $script:lastTimedOut = $false
  $script:lastSkipped = 0
  for ($try = 1; $try -le 3; $try++) {
    $h0 = [ErrorWatch]::hits
    $p0 = [ErrorWatch]::permHits
    $sk0 = [ErrorWatch]::skipHits
    # 上一次被打断可能留下半截目标目录；先清掉再重拷，避免 Windows 弹「确认文件夹替换」把拷贝卡死
    if (Test-Path -LiteralPath $target) {
      try { Remove-Item -LiteralPath $target -Recurse -Force -ErrorAction SilentlyContinue } catch { }
    }
    try { $sh.Namespace($Dest).CopyHere($item, 1044) } catch { }
    $t0 = Get-Date; $prev = ""; $same = 0; $timedOut = $false; $seen = $false
    while ($true) {
      [System.Windows.Forms.Application]::DoEvents()
      $s = StageSig $target
      if (-not $seen -and $s -and $s -notlike "0/*") { $seen = $true }
      if ($s -eq $prev -and $s -ne "") { $same++ } else { $same = 0; $prev = $s }
      if ($same -ge 25) {
        # 有大文件夹 MTP 要先「准备/统计」很久，一个文件都还没落时不能按 40 秒就判完；
        # 空目录要等满 180 秒还没动静才算失败重试
        if ($seen) { break }
        if (((Get-Date) - $t0).TotalSeconds -ge 180) { break }
      }
      if (((Get-Date) - $t0).TotalMinutes -gt 60) { $timedOut = $true; break }
      Start-Sleep -Seconds 2
    }
    if ([ErrorWatch]::permHits -gt $p0) { $script:permErr = $true; $script:lastErrored = $true; break }
    if ($timedOut) { $script:lastTimedOut = $true; break }
    $errored = ([ErrorWatch]::hits -gt $h0)
    if ($errored) {
      $script:lastErrored = $true
      Start-Sleep -Seconds 3
      continue
    }
    $cnt = 0
    try { $cnt = @(Get-ChildItem -LiteralPath $target -File -Force -ErrorAction SilentlyContinue).Count } catch { }
    if ($cnt -gt 0) {
      # 这一轮无报错、无超时、落盘稳定：即使前面重试过也算补全成功
      $script:lastErrored = $false
      $script:lastTimedOut = $false
      $script:lastSkipped = [Math]::Max(0, [ErrorWatch]::skipHits - $sk0)
      return $cnt
    }
    Start-Sleep -Seconds 3
  }
  $cnt = 0
  try { $cnt = @(Get-ChildItem -LiteralPath $target -File -Force -ErrorAction SilentlyContinue).Count } catch { }
  return $cnt
}
$done = 0
$spaceStop = ""
$failed = @()
$partial = @()
$partialFolders = @()
$root = [IO.Path]::GetPathRoot($Dest)
try {
  foreach ($it in $picks) {
    try {
      $freeGB = (New-Object IO.DriveInfo($root)).AvailableFreeSpace / 1GB
    } catch { $freeGB = 999 }
    if ($freeGB -lt 3) { $spaceStop = ("磁盘只剩 " + [math]::Round($freeGB, 1) + " GB，先导了 " + $done + " 个文件夹"); break }
    W "copying" $p (($picks.IndexOf($it) + 1).ToString() + "/" + $picks.Count.ToString() + "|" + $it.Name) ""
    $got = CopyFolder $it $it.Name
    if ($script:permErr) { [ErrorWatch]::Stop(); W "error" $PERM_MSG ""; exit }
    if ($got -le 0) { $failed += $it.Name }
    else {
      if ($script:lastSkipped -gt 0) { $partial += ($it.Name + "（其余已拷，跳过 " + $script:lastSkipped + " 个手机读不出的文件）"); $partialFolders += $it.Name }
      if ($script:lastTimedOut) { $partial += ($it.Name + "（已拷 " + $got + " 个，重试 3 轮仍超时未拷全）"); $partialFolders += $it.Name }
      elseif ($script:lastErrored) { $partial += ($it.Name + "（已拷 " + $got + " 个，手机中途报错，重试 3 轮仍未拷全）"); $partialFolders += $it.Name }
    }
    $done++
  }
} catch {
  [ErrorWatch]::Stop()
  W "error" ("拷贝中断：" + $_.Exception.Message); exit
}
[ErrorWatch]::Stop()
$sigAll = StageSig $Dest
$noteAll = @()
if ($spaceStop) { $noteAll += $spaceStop }
if ($failed.Count -gt 0) { $noteAll += ("完全没拷成的文件夹：" + ($failed -join "、") + "。请重新连接手机后，在「手机 · Internal Storage」里重新勾选补导") }
if ($partial.Count -gt 0) { $noteAll += ("未拷贝完整的文件夹：" + ($partial -join "、") + "。请重新连接手机后，在「手机 · Internal Storage」里单独勾选该文件夹补导") }
$extra = @{ selectedFolders = @($picks | ForEach-Object { $_.Name }); failedFolders = @($failed); partialFolders = @($partialFolders) }
if ($noteAll.Count -gt 0) { W "done" $p $sigAll ($noteAll -join "；") $null $extra } else { W "done" $p $sigAll "" $null $extra }
"""

# 缩略图规格版本：改了尺寸/质量/解码方式就 +1，旧缩略图会自动作废重建，用户不用管缓存
THUMB_VER = "3"
_thumb_state = {"running": False, "done": 0, "total": 0, "failed": 0, "stage": "idle", "t0": 0}
_thumb_lock = threading.Lock()
_LAST_ACT = [0.0]        # 最近一次「用户真的在动」的请求时间，后台重建时给前台让路
# 页面自己定时拉的接口不算用户活动：一开视频就有 mpvpos 500ms / mpvrect 400ms / cursor 两条轮询，
# 导入时还有 import_progress 500ms、分类计数 import_plan 1.2s —— 这些都算“用户在动”的话，
# 缩略图补齐会被永久让路，表现为「导入完了墙上还是空的」。真正的滚动/点图会拉 /thumb、/api/files、/api/tags，仍然算。
_PASSIVE_PATHS = ("/api/mpvpos", "/api/mpvrect", "/api/cursor",
                  "/api/import_progress", "/api/import_plan",
                  "/api/thumbstat", "/api/dimstat", "/api/dups", "/api/ai/status")

# RAW 真解码（LibRaw）。没装 rawpy 时自动退回“读内嵌预览”模式。
try:
    import rawpy
    RAW_OK = True
except Exception:
    rawpy = None
    RAW_OK = False
RAW_EXTS = (".arw", ".cr2", ".cr3", ".nef", ".dng", ".raf", ".orf", ".rw2", ".pef", ".srw")
RAW_FULL_MAX = 2600          # 缓存的大图长边（像素），够全屏看细节
PREVIEW_MAX = 2200           # 大图预览长边：够 2K 屏看，又不至于解码慢
PREVIEW_VER = "3"            # 预览规格版本，改了尺寸/质量就 +1（v3：RAW 内嵌预览按容器 EXIF 方向摆正）
_prev_sem = threading.Semaphore(2)   # 同时最多 2 张预览生成，快速连翻时不把 CPU 打死
_raw_sem = threading.Semaphore(2)   # 同时最多 2 个 RAW 解码，避免卡住其他请求
if not os.path.exists(HTML):
    HTML = os.path.join(HERE, "tag_gallery.html")
PORT = 8765
# 视频切换序号：旧请求晚到时直接丢弃，别让 mpv 播上一部而页面高亮这一部
MPV_OPEN_SEQ = [0]
MPV_OPEN_LOCK = threading.Lock()


def _recycle_fail_msg(res):
    reasons = {
        0x0005: "拒绝访问（文件被占用或磁盘只读）",
        0x0020: "文件正被其他程序占用",
        0x004C7: "操作被取消或该磁盘不支持回收站",
        0x0011: "文件不存在",
        0x00B7: "文件名不合法",
        0x00A1: "磁盘空间不足",
        0x00CC: "磁盘不支持回收站（如网络盘 / 移动盘 / exFAT）",
    }
    reason = reasons.get(res, "")
    return "删除失败(0x%X)%s" % (res, "：" + reason if reason else "")


def to_recycle_bin_many(paths):
    """一次 Shell 操作把多个文件送入 Windows 回收站（清空回收站时批量调用，避免逐文件慢）。
    返回 (ok, message)。pFrom 用 \0 分隔、双 \0 结尾。"""
    paths = [os.path.abspath(p) for p in (paths or []) if p]
    if not paths:
        return True, ""
    try:
        class SHFILEOPSTRUCTW(ctypes.Structure):
            _fields_ = [
                ("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT),
                ("pFrom", wintypes.LPCWSTR), ("pTo", wintypes.LPCWSTR),
                ("fFlags", ctypes.c_uint16), ("fAnyOperationsAborted", wintypes.BOOL),
                ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR),
            ]

        op = SHFILEOPSTRUCTW()
        op.hwnd = None
        op.wFunc = 3  # FO_DELETE
        src = "\x00".join(paths) + "\x00\x00"
        buf = ctypes.create_unicode_buffer(len(src) + 1)
        for i, ch in enumerate(src):
            buf[i] = ch
        op.pFrom = ctypes.cast(buf, wintypes.LPCWSTR)
        op.pTo = None
        # FOF_ALLOWUNDO=0x40 进回收站, FOF_NOCONFIRMATION=0x10, FOF_SILENT=0x4
        op.fFlags = 0x40 | 0x10 | 0x4
        res = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
        if res == 0 and not op.fAnyOperationsAborted:
            return True, ""
        return False, _recycle_fail_msg(res)
    except Exception as e:
        return False, str(e)


def to_recycle_bin(path):
    """把文件送入 Windows 回收站，返回 (ok, message)。"""
    return to_recycle_bin_many([path])

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".heic", ".webp", ".bmp", ".tif", ".tiff"} | set(RAW_EXTS)
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm", ".mts", ".m2ts", ".ts",
             ".wmv", ".flv", ".hevc", ".3gp", ".mpg", ".mpeg"}
MEDIA_EXT = IMAGE_EXT | VIDEO_EXT
# 「拍摄照片」视图同时收下自己拍的视频（原来只认 01，02 里的视频一台都列不出来）
PHOTO_TOPS = ("01_拍摄照片", "02_拍摄视频", "04_其他视频")

# ---------- 视频：缩略图取首帧，预览优先原文件，浏览器解不了再转 H.264 ----------
# ffmpeg 来自 imageio-ffmpeg 的静态包（开发期装在 .deps），打包时把 exe 放进 _internal。
_FFMPEG = [None]
_VLOCK = threading.Lock()
_VTHUMB_LOCK = threading.Lock()
# 所有 ffmpeg 子进程串行，避免并发启动互相抢资源
_FFMPEG_LOCK = threading.Lock()
_VMETA = {}
_VPREP = {}


def copy_files_to_clipboard(paths):
    """把文件放进 Windows 剪贴板（CF_HDROP），可直接粘到资源管理器 / 微信 / PS。

    写的是「文件」而不是位图：目标程序自己决定拿原图还是缩略图，也不丢 EXIF。
    """
    files = [os.path.abspath(p) for p in (paths or []) if p and os.path.isfile(p)]
    if not files:
        return False, "没有可复制的文件"
    k32 = ctypes.windll.kernel32
    u32 = ctypes.windll.user32
    k32.GlobalAlloc.restype = ctypes.c_void_p
    k32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalLock.argtypes = [ctypes.c_void_p]
    k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    k32.GlobalFree.argtypes = [ctypes.c_void_p]
    u32.SetClipboardData.restype = ctypes.c_void_p
    u32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    body = b"".join(f.encode("utf-16-le") + b"\x00\x00" for f in files) + b"\x00\x00"
    # DROPFILES：pFiles=20（结构体大小）、pt=(0,0)、fNC=0、fWide=1（Unicode 路径）
    blob = struct.pack("<IiiII", 20, 0, 0, 0, 1) + body
    h = k32.GlobalAlloc(0x0042, len(blob))          # GMEM_MOVEABLE | GMEM_ZEROINIT
    if not h:
        return False, "内存分配失败"
    ptr = k32.GlobalLock(h)
    if not ptr:
        k32.GlobalFree(h)
        return False, "锁定内存失败"
    ctypes.memmove(ptr, blob, len(blob))
    k32.GlobalUnlock(h)
    if not u32.OpenClipboard(None):
        k32.GlobalFree(h)
        return False, "剪贴板被其他程序占用"
    try:
        u32.EmptyClipboard()
        if not u32.SetClipboardData(15, h):         # CF_HDROP
            k32.GlobalFree(h)
            return False, "写入剪贴板失败"
    finally:
        u32.CloseClipboard()
    return True, "已复制 %d 个文件" % len(files)


def copy_text_to_clipboard(text):
    """写纯文本到剪贴板（复制路径用；不依赖网页的剪贴板权限）。"""
    data = (str(text or "") + "\x00").encode("utf-16-le")
    k32 = ctypes.windll.kernel32
    u32 = ctypes.windll.user32
    k32.GlobalAlloc.restype = ctypes.c_void_p
    k32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalLock.argtypes = [ctypes.c_void_p]
    k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    k32.GlobalFree.argtypes = [ctypes.c_void_p]
    u32.SetClipboardData.restype = ctypes.c_void_p
    u32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    h = k32.GlobalAlloc(0x0042, len(data))
    if not h:
        return False, "内存分配失败"
    ptr = k32.GlobalLock(h)
    if not ptr:
        k32.GlobalFree(h)
        return False, "锁定内存失败"
    ctypes.memmove(ptr, data, len(data))
    k32.GlobalUnlock(h)
    if not u32.OpenClipboard(None):
        k32.GlobalFree(h)
        return False, "剪贴板被其他程序占用"
    try:
        u32.EmptyClipboard()
        if not u32.SetClipboardData(13, h):     # CF_UNICODETEXT
            k32.GlobalFree(h)
            return False, "写入剪贴板失败"
    finally:
        u32.CloseClipboard()
    return True, "ok"


def reveal_in_explorer(path):
    """打开资源管理器并选中这个文件。"""
    p = os.path.abspath(path or "")
    if not os.path.exists(p):
        return False, "文件不存在"
    try:
        subprocess.Popen(["explorer.exe", "/select," + p])
        return True, "ok"
    except Exception as e:
        return False, str(e)


def ffmpeg_exe():
    if _FFMPEG[0]:
        return _FFMPEG[0]
    try:
        import imageio_ffmpeg
        p = imageio_ffmpeg.get_ffmpeg_exe()
        if p and os.path.isfile(p):
            _FFMPEG[0] = p
            return p
    except Exception:
        pass
    # 优先用程序目录下的 ffmpeg.exe（短路径、无版本号）；GUI 进程里带版本号的长路径
    # 偶发 rc=5，短路径实测正常
    for d in (BASE_DIR, os.path.dirname(sys.executable)):
        short = os.path.join(d, "ffmpeg.exe")
        if os.path.isfile(short):
            _FFMPEG[0] = short
            return short
    roots = [BASE_DIR, os.path.join(BASE_DIR, "_internal"), HERE,
             os.path.dirname(sys.executable)]
    try:
        roots.append(os.path.join(os.path.dirname(sys.executable), "_internal"))
    except Exception:
        pass
    for root in roots:
        try:
            for p in glob.glob(os.path.join(root, "ffmpeg*.exe")):
                if os.path.isfile(p):
                    _FFMPEG[0] = p
                    return p
        except Exception:
            pass
    p = shutil.which("ffmpeg") or shutil.which("ffmpeg.exe")
    if p:
        _FFMPEG[0] = p
    return _FFMPEG[0]


def _no_window():
    """从桌面程序起 ffmpeg 时不要闪一个控制台窗口。"""
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR),
                ("lpDesktop", wintypes.LPWSTR), ("lpTitle", wintypes.LPWSTR),
                ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
                ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
                ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD),
                ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
                ("lpReserved2", ctypes.c_void_p), ("hStdInput", wintypes.HANDLE),
                ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE)]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD)]


def _win_create_process(argv, timeout_ms=1800000, err_file=None):
    """用 Windows API 直接起进程，绕开 Python subprocess。
    桌面程序里 pywebview 起窗口后，subprocess.run 会诡异地返回 rc=5（连 cmd /c exit 0
    都是），但 CreateProcessW 直接调用正常。stderr 写到 err_file 供调用方读取。"""
    k32 = ctypes.windll.kernel32
    # 显式声明 64 位安全句柄类型，并让输出文件句柄可被 child 继承；
    # 否则 ffmpeg 的 stderr 写不到文件，探测结果永远是空（旧缓存全是 dur=0 的原因）。
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                wintypes.HANDLE]
    k32.SetHandleInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
    k32.SetHandleInformation.restype = wintypes.BOOL
    k32.CreateProcessW.restype = wintypes.BOOL
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    si = _STARTUPINFOW()
    si.cb = ctypes.sizeof(si)
    pi = _PROCESS_INFORMATION()
    h_err = None
    if err_file:
        h_err = k32.CreateFileW(err_file, 0x40000000, 1, None,
                                4, 0x80, None)  # GENERIC_WRITE, FILE_SHARE_READ, CREATE_ALWAYS
    if h_err and h_err != wintypes.HANDLE(-1).value:
        k32.SetHandleInformation(h_err, 1, 1)  # HANDLE_FLAG_INHERIT
        si.dwFlags |= 0x100  # STARTF_USESTDHANDLES
        si.hStdOutput = h_err
        si.hStdError = h_err
        inherit = True
    else:
        h_err = None
        inherit = False
    # 用 list2cmdline 保证带空格/中文的参数正确加引号
    cmdline = subprocess.list2cmdline([str(a) for a in argv])
    ok = k32.CreateProcessW(None, ctypes.c_wchar_p(cmdline), None, None, inherit,
                            0x08000000, None, None, ctypes.byref(si), ctypes.byref(pi))
    if not ok:
        if h_err:
            k32.CloseHandle(h_err)
        raise OSError("CreateProcessW failed: %s" % ctypes.get_last_error())
    k32.WaitForSingleObject(pi.hProcess, timeout_ms)
    code = wintypes.DWORD()
    k32.GetExitCodeProcess(pi.hProcess, ctypes.byref(code))
    k32.CloseHandle(pi.hThread)
    k32.CloseHandle(pi.hProcess)
    if h_err:
        k32.CloseHandle(h_err)
    return code.value


def load_videometa():
    global _VMETA
    try:
        with open(VIDMETA, encoding="utf-8") as f:
            _VMETA = json.load(f)
    except Exception:
        _VMETA = {}


def save_videometa():
    try:
        tmp = VIDMETA + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_VMETA, f, ensure_ascii=False)
        os.replace(tmp, VIDMETA)
    except Exception:
        pass


def _ffprobe_text(path):
    """用 ffmpeg -i 探测信息（流信息写在 stderr）。返回 stderr 文本。"""
    ff = ffmpeg_exe()
    if not ff:
        return ""
    err_file = os.path.join(VIDCACHE or os.path.dirname(VIDMETA), "_probe.log")
    try:
        with _FFMPEG_LOCK:
            _win_create_process([ff, "-hide_banner", "-i", path],
                                timeout_ms=30000, err_file=err_file)
        return open(err_file, encoding="utf-8", errors="ignore").read()
    except Exception:
        return ""
    finally:
        try:
            if os.path.exists(err_file):
                os.remove(err_file)
        except Exception:
            pass


def video_color_info(path):
    """探测视频色彩标记：HDR(HLG/PQ)、广色域(P3/2020)、full-range。
    转码必须据此把像素归到标准 bt709 SDR，否则 Chromium 按错误色域显示 -> 泛白/偏色。"""
    s = _ffprobe_text(path)
    line = next((l for l in s.splitlines() if "Video:" in l), "")
    info = {}
    if "arib-std-b67" in line:
        info["hdr"] = "hlg"
    elif "smpte2084" in line or "dolby" in line.lower():
        info["hdr"] = "pq"
    if "smpte432" in line:
        info["prim"] = "smpte432"
    elif "bt2020" in line:
        info["prim"] = "bt2020"
    if "yuvj" in line or "(pc" in line:
        info["full"] = True
    return info


def _video_color_vf(path):
    """构造转码用的色彩标记归一：HDR/广色域 -> 标记 bt709 SDR，像素原样不动。
    HLG 本身兼容 SDR，PotPlayer 也是直接按信号值显示；Chromium 却会按 bt2020/HLG
    标记做色域转换而不做 tone map，导致泛白偏色。zscale 真转色域会偏暗，实测只改
    标记最贴近原片观感，故这里仅 setparams（不做像素变换）。"""
    c = video_color_info(path)
    if not (c.get("prim") or c.get("hdr") or c.get("full")):
        return ""
    return "setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709,"


def _video_thumb_vf(path):
    """视频缩略图（JPEG）的 HDR -> SDR 色调映射。
    预览转码靠 setparams 改标记、像素不动即可正常显示；但抽帧存 JPEG 会被当普通
    sRGB 读，10bit HLG/PQ 直接压出来发灰、颜色寡淡。这里按真实 transfer 做 tone map
    到 bt709。非 HDR 返回空字符串。"""
    c = video_color_info(path)
    hdr = c.get("hdr")
    if not hdr:
        return ""
    npl = 100 if hdr == "hlg" else 1000
    return ("zscale=t=linear:npl=%d,format=gbrpf32le,zscale=p=bt709,"
            "tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv,format=yuv420p" % npl)


def video_meta(path, refresh=False):
    """用 ffmpeg 探测时长/编码/分辨率；ffmpeg 输出的是 stderr，解析后落盘，一次扫描只用一次。"""
    key = fid(path)
    hit = _VMETA.get(key)
    if hit and not refresh:
        return hit
    info = {"dur": 0.0, "w": 0, "h": 0, "vc": "", "ac": ""}
    if ffmpeg_exe():
        try:
            s = _ffprobe_text(path)
            m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", s)
            if m:
                info["dur"] = round(int(m.group(1)) * 3600 + int(m.group(2)) * 60
                                    + float(m.group(3)), 2)
            m = re.search(r"Video:\s*([^,\n]+)", s)
            if m:
                info["vc"] = m.group(1).strip()
            m = re.search(r"Video:[^\n]*?\b(\d{2,5})x(\d{2,5})\b", s)
            if m:
                info["w"], info["h"] = int(m.group(1)), int(m.group(2))
            info["ac"] = "yes" if re.search(r"Audio:\s", s) else ""
            # HDR/广色域标记：这类视频浏览器直链会泛白，前端需强制走 bt709 转码
            vline = next((l for l in s.splitlines() if "Video:" in l), "")
            if "arib-std-b67" in vline or "smpte2084" in vline or \
               "bt2020" in vline or "smpte432" in vline:
                info["hdr"] = True
        except Exception:
            pass
    with _VLOCK:
        _VMETA[key] = info
        save_videometa()
    return info



# ---------- iOS Live Photo（实况照片）配对 ----------
# iPhone 导入后，HEIC 在 01_拍摄照片，配套的动态 MOV 落在 02_拍摄视频。
# MOV 携带 com.apple.quicktime.content.identifier，HEIC/JPEG 的元数据里也写着同一个 UUID；
# 用这个做配对，比只按文件名可靠（不同年份的 IMG_xxxx 会重号）。
LIVE = os.path.join(BASE_DIR, "live_cache.json")
LIVE_IMG_EXT = {".heic", ".heif", ".jpg", ".jpeg"}
LIVE_VID_EXT = {".mov", ".mp4", ".m4v"}
_live_lock = threading.Lock()
_live_busy = [False]
_live_scanned_sig = [""]
_live_s2v = {}       # 照片 fid -> 实况视频 fid
_live_v2s = {}       # 实况视频 fid -> 照片 fid


def load_live():
    global _live_s2v, _live_v2s
    try:
        with open(LIVE, encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        raw = {}
    s2v = raw.get("s2v") if isinstance(raw, dict) else {}
    if not isinstance(s2v, dict):
        s2v = {}
    _live_s2v = {str(k): str(v) for k, v in s2v.items() if k and v}
    _live_v2s = {}
    for k, v in _live_s2v.items():
        _live_v2s.setdefault(v, k)


def save_live():
    try:
        tmp = LIVE + ".tmp"
        with _live_lock:
            data = {"s2v": dict(_live_s2v)}
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, LIVE)
    except Exception:
        pass


def _parse_video_probe(s):
    """解析 ffmpeg -i 的 stderr，顺带取 Apple 实况内容标识。"""
    info = {"dur": 0.0, "w": 0, "h": 0, "vc": "", "ac": "",
            "ci": "", "probed": True}
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", s or "")
    if m:
        info["dur"] = round(int(m.group(1)) * 3600 + int(m.group(2)) * 60
                            + float(m.group(3)), 2)
    m = re.search(r"Video:\s*([^,\n]+)", s or "")
    if m:
        info["vc"] = m.group(1).strip()
    m = re.search(r"Video:[^\n]*?\b(\d{2,5})x(\d{2,5})\b", s or "")
    if m:
        info["w"], info["h"] = int(m.group(1)), int(m.group(2))
    info["ac"] = "yes" if re.search(r"Audio:\s", s or "") else ""
    vline = next((l for l in (s or "").splitlines() if "Video:" in l), "")
    if "arib-std-b67" in vline or "smpte2084" in vline or \
       "bt2020" in vline or "smpte432" in vline:
        info["hdr"] = True
    m = re.search(r"com\.apple\.quicktime\.content\.identifier:\s*([0-9A-Fa-f-]{36})", s or "")
    if m:
        info["ci"] = m.group(1).upper()
    return info


def _probe_video_raw(path):
    """独立探测一个视频（用唯一日志文件，允许线程池并发）。"""
    ff = ffmpeg_exe()
    if not ff:
        return ""
    ef = os.path.join(tempfile.gettempdir(),
                      "pw_probe_%d_%d.log" % (threading.get_ident(), time.time_ns()))
    try:
        _win_create_process([ff, "-hide_banner", "-i", path], timeout_ms=30000, err_file=ef)
        with open(ef, encoding="utf-8", errors="ignore") as f:
            return f.read()
    except Exception:
        return ""
    finally:
        try:
            if os.path.exists(ef):
                os.remove(ef)
        except Exception:
            pass


def _file_has_ci(path, ci):
    if not ci:
        return False
    try:
        with open(path, "rb") as f:
            data = f.read()
        return ci.upper().encode("ascii") in data.upper()
    except Exception:
        return False


def start_live_worker():
    """后台补齐视频时长并扫描实况配对；完成后 /api/files 会重新组装。"""
    with _live_lock:
        if _live_busy[0]:
            return
        _live_busy[0] = True

    def run():
        changed = False
        try:
            files, _ = snapshot()
            with _live_lock:
                _live_scanned_sig[0] = _files_sig()
            imgs, vids = {}, []
            for p in files:
                ext = os.path.splitext(p)[1].lower()
                if ext in LIVE_IMG_EXT:
                    imgs.setdefault(os.path.splitext(os.path.basename(p))[0].lower(), []).append(p)
                elif ext in LIVE_VID_EXT:
                    vids.append(p)
            todo = []
            for vp in vids:
                vk = fid(vp)
                with _VLOCK:
                    vm = _VMETA.get(vk) or {}
                if not vm.get("probed") or (not vm.get("dur") and not vm.get("vc")):
                    stem = os.path.splitext(os.path.basename(vp))[0].lower()
                    todo.append((vp, vk, imgs.get(stem) or []))
            if todo:
                def one(item):
                    vp, vk, cands = item
                    with _META_IO_GATE:
                        info = _parse_video_probe(_probe_video_raw(vp))
                    return vk, info
                with ThreadPoolExecutor(max_workers=4) as ex:
                    for i, (vk, info) in enumerate(ex.map(one, todo)):
                        with _VLOCK:
                            _VMETA[vk] = info
                        if (i + 1) % 200 == 0:
                            save_videometa()
                save_videometa()
                changed = True
            pairs_changed = False
            for vp in vids:
                vk = fid(vp)
                stem = os.path.splitext(os.path.basename(vp))[0].lower()
                cands = imgs.get(stem) or []
                if not cands:
                    continue
                with _VLOCK:
                    vm = _VMETA.get(vk) or {}
                ci = str(vm.get("ci") or "").upper()
                if not ci:
                    continue
                with _live_lock:
                    if _live_v2s.get(vk):
                        continue
                found = ""
                for im in cands:
                    ik = fid(im)
                    with _live_lock:
                        if _live_s2v.get(ik) == vk:
                            found = ik
                            break
                    if _file_has_ci(im, ci):
                        found = ik
                        break
                if found:
                    with _live_lock:
                        _live_s2v[found] = vk
                        _live_v2s[vk] = found
                    pairs_changed = True
            if pairs_changed:
                save_live()
                changed = True
        except Exception:
            traceback.print_exc()
        finally:
            with _live_lock:
                _live_busy[0] = False
            if changed:
                _invalidate_files()
    threading.Thread(target=run, daemon=True).start()


def live_json():
    files, _ = snapshot()
    vids = [p for p in files if os.path.splitext(p)[1].lower() in LIVE_VID_EXT]
    with _VLOCK:
        meta = dict(_VMETA)
    missing = sum(1 for p in vids
                  if not (meta.get(fid(p)) or {}).get("probed")
                  or (not (meta.get(fid(p)) or {}).get("dur")
                      and not (meta.get(fid(p)) or {}).get("vc")))
    with _live_lock:
        busy = bool(_live_busy[0])
        pairs = len(_live_s2v)
    # 文件索引变了（新导入/移动/删除）才重新检查一次配对；已有缓存时很快。
    sig = _files_sig()
    with _live_lock:
        scanned = _live_scanned_sig[0]
    if not busy and (missing > 0 or sig != scanned):
        _invalidate_files()
        start_live_worker()
        busy = True
    return {"ok": True, "total": len(vids), "missing": missing,
            "busy": busy, "done": missing == 0 and not busy, "pairs": pairs}


def _expand_live_paths(paths):
    """删实况照片时把配套的动态 MOV 一起删，避免留下孤立的短视频。"""
    out, seen = [], set()
    for p in paths or []:
        if p not in seen:
            out.append(p); seen.add(p)
    for p in list(out):
        with _live_lock:
            vk = _live_s2v.get(fid(p))
        if not vk:
            continue
        vp = IDMAP.get(vk)
        if vp and vp in PATHSET and os.path.isfile(vp) and vp not in seen:
            out.append(vp); seen.add(vp)
    return out


def video_thumb(path):
    """首帧缩略图：跳到 1 秒左右取一帧（避开开头黑帧），和图片共用 /thumb 通道。"""
    os.makedirs(THUMBS, exist_ok=True)
    tp = os.path.join(THUMBS, fid(path) + ".jpg")
    if os.path.exists(tp):
        return tp
    with _VTHUMB_LOCK:
        if os.path.exists(tp):
            return tp
        ff = ffmpeg_exe()
        tmp = "%s.%d.tmp" % (tp, threading.get_ident())
        ok = False
        if ff:
            m = video_meta(path)
            seek = min(2.0, max(0.5, m["dur"] / 10)) if m["dur"] else 1.0
            vf = _video_thumb_vf(path)
            tries = []
            if vf:
                tries.append((["-ss", str(seek), "-i", path], ["-vf", vf]))
            tries += [(["-ss", str(seek), "-i", path], []), (["-i", path], [])]
            for args, extra in tries:
                try:
                    with _FFMPEG_LOCK:
                        rc = _win_create_process(
                            [ff, "-hide_banner", "-loglevel", "error", *args, *extra,
                             "-frames:v", "1", "-f", "image2", "-c:v", "mjpeg",
                             "-q:v", "3", "-y", tmp], timeout_ms=90000)
                    if rc == 0 and os.path.exists(tmp) and os.path.getsize(tmp) > 0:
                        ok = True
                        break
                except Exception:
                    pass
        try:
            if not ok:
                raise Exception("视频首帧提取失败")
            os.replace(tmp, tp)
        except Exception:
            try:
                os.remove(tmp)
            except Exception:
                pass
            im = Image.new("RGB", (560, 315), (38, 42, 50))
            ImageDraw.Draw(im).text((250, 150), "VIDEO", fill=(180, 190, 210))
            im.save(tp, "JPEG", quality=70)
    return tp


_VF0_LOCKS = {}
_VF0_GUARD = threading.Lock()


def _vf0_lock(key):
    with _VF0_GUARD:
        lk = _VF0_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _VF0_LOCKS[key] = lk
        return lk


def video_first_frame(path):
    """视频 0 秒首帧（起播前 PosterOverlay 的封面）。
    主缩略图按 dur/10 取帧（通常 0.5~2s），而 mpv 从 0s 起播：开头手持移动时
    缩略图和首帧会差几像素，盖层收起时看起来像"第一帧抽搐/没对准"。
    这里另缓存一张真正的 0s 帧，颜色仍走同一套 HDR tone map。"""
    os.makedirs(THUMBS, exist_ok=True)
    key = fid(path)
    tp = os.path.join(THUMBS, key + "_f0.jpg")
    if os.path.exists(tp) and os.path.getsize(tp) > 0:
        return tp
    with _vf0_lock(key):
        if os.path.exists(tp) and os.path.getsize(tp) > 0:
            return tp
        ff = ffmpeg_exe()
        tmp = "%s.%d.tmp" % (tp, threading.get_ident())
        ok = False
        if ff:
            vf = _video_thumb_vf(path)
            tries = []
            if vf:
                tries.append((["-i", path], ["-vf", vf]))
            tries.append((["-i", path], []))
            for args, extra in tries:
                try:
                    with _FFMPEG_LOCK:
                        rc = _win_create_process(
                            [ff, "-hide_banner", "-loglevel", "error", *args, *extra,
                             "-frames:v", "1", "-f", "image2", "-c:v", "mjpeg",
                             "-q:v", "3", "-y", tmp], timeout_ms=90000)
                    if rc == 0 and os.path.exists(tmp) and os.path.getsize(tmp) > 0:
                        ok = True
                        break
                except Exception:
                    pass
        try:
            if ok:
                os.replace(tmp, tp)
                return tp
        except Exception:
            pass
        try:
            os.remove(tmp)
        except Exception:
            pass
    try:
        return video_thumb(path)     # 0s 帧提取失败时退回主缩略图，别黑屏
    except Exception:
        return ""


def purge_video_cache(path):
    key = fid(path)
    for p in (os.path.join(VIDCACHE, key + ".mp4"),
              os.path.join(THUMBS, key + "_f0.jpg")):
        try:
            if os.path.exists(p):
                os.remove(p)
        except Exception:
            pass
    with _VLOCK:
        _VMETA.pop(key, None)
        _VPREP.pop(key, None)
        save_videometa()


import urllib.request as _urlreq

HELPER_PORT = 8899  # 独立 helper 进程；主程序窗口起来后不能再创建子进程，转码和 mpv 都交给它
MPV_HOST = None     # 桌面窗口创建的内嵌播放面板；None 时退回独立窗口（源码调试用）
VOLUME_OVERLAY = None   # 浮在视频画面上的原生音量条（悬停喇叭显示）
PROG_OVERLAY = None     # 浮在视频画面底部的原生进度条（沉浸/全屏时显示，可拖动）
WIN_FULLSCREEN = [None]  # 桌面程序注册：把窗口切成无边框全屏 / 还原
WIN_TITLEBAR = [None]    # 桌面程序注册：沉浸模式收起 Windows 标题栏 / 还原
WIN_RADIUS = [None]      # 桌面程序注册：窗口四角圆角（Windows 11 DWM 三档：0 / 4 / 8）
VOL_FROM_NATIVE = [None, 0]   # 原生音量条拖动后的最新值 (volume, ts)，前端轮询同步图标
PROG_CMD = [None]             # 原生进度条按钮（沉浸/全屏/esc）的待执行命令，前端轮询取走即清

# ---------- 拖出到程序外（资源管理器 / 微信 / PS） ----------
DRAG_HOST = None      # 桌面窗口注入的原生拖放宿主；None（源码调试）时前端提示不支持
DRAG_TMP = os.path.join(tempfile.gettempdir(), "PhotoWall", "dragout")
DRAG_MAX = 50         # 一次最多拖多少个，防手上误拖整屏
DRAG_PRECOPY = 32 * 1024 * 1024   # 这个尺寸以下一定真复制；更大的优先硬链接（同盘秒成）


def _drag_session_dir():
    d = os.path.join(DRAG_TMP, "%d-%d" % (os.getpid(), int(time.time() * 1000)))
    os.makedirs(d, exist_ok=True)
    return d


def _unique_name(folder, name):
    base, ext = os.path.splitext(name)
    cand = name
    i = 2
    while os.path.exists(os.path.join(folder, cand)):
        cand = "%s (%d)%s" % (base, i, ext)
        i += 1
    return cand


def drag_tmp_cleanup(all_of_it=False):
    """清掉拖出留下的临时副本：启动时只清 1 天前的（可能还有别的实例在用），退出时全清。"""
    if not os.path.isdir(DRAG_TMP):
        return
    if all_of_it:
        shutil.rmtree(DRAG_TMP, ignore_errors=True)
        return
    now = time.time()
    try:
        for name in os.listdir(DRAG_TMP):
            p = os.path.join(DRAG_TMP, name)
            try:
                if now - os.path.getmtime(p) > 86400:
                    shutil.rmtree(p, ignore_errors=True)
            except OSError:
                pass
    except OSError:
        pass


def _drag_copy(src, folder):
    """做一份"拖出去用"的文件，源文件全程只读、不动。

    小文件（≤32MB）一律真复制，目标就算原地改写也只改到副本；
    大文件（多为视频）先试硬链接——同盘瞬间完成，拖出去不用等；
    跨盘硬链接失败才退回复制。
    """
    name = _unique_name(folder, os.path.basename(src))
    dst = os.path.join(folder, name)
    try:
        big = os.path.getsize(src) > DRAG_PRECOPY
    except OSError:
        return None
    if big:
        try:
            os.link(src, dst)
            return dst
        except OSError:
            pass
    try:
        shutil.copy2(src, dst)
        return dst
    except OSError:
        return None



def find_mpv():
    """mpv 放在程序目录的 mpv/ 下；打包后也可能在 _internal/mpv/。
    数据目录已与程序目录分离（BASE_DIR 指 data\），这里必须先看 exe 同目录。"""
    exe_dir = os.path.dirname(sys.executable)
    for d in (exe_dir, os.path.join(exe_dir, "_internal"), BASE_DIR,
              os.path.join(BASE_DIR, "_internal"), HERE):
        p = os.path.join(d, "mpv", "mpv.exe")
        if os.path.isfile(p):
            return p
    return None


def _idle_seconds():
    """距离上一次键鼠输入的秒数（全屏控制栏自动隐藏用）。取不到就返回 0。"""
    try:
        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]
        li = LASTINPUTINFO()
        li.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(li)):
            return 0.0
        return max(0.0, (ctypes.windll.kernel32.GetTickCount() - li.dwTime) / 1000.0)
    except Exception:
        return 0.0


def _helper_json(path, data=None, timeout=8):
    url = "http://127.0.0.1:%d%s" % (HELPER_PORT, path)
    try:
        if data is None:
            with _urlreq.urlopen(url, timeout=timeout) as r:
                return json.load(r)
        body = json.dumps(data).encode("utf-8")
        req = _urlreq.Request(url, data=body, headers={"Content-Type": "application/json"})
        with _urlreq.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except Exception as e:
        return {"ok": False, "error": str(e)}


def mpv_status_payload():
    r = _helper_json("/mpvstatus", timeout=3)
    if not isinstance(r, dict) or not r.get("ok"):
        r = {"ok": False, "running": False, "error": (r or {}).get("error", "helper 不可用")}
    r["available"] = bool(find_mpv())
    return r


def _helper_transcode(path, key, vf, out):
    """把转码任务交给独立 helper 进程，等它完成。"""
    body = json.dumps({"key": key, "src": path, "out": out, "vf": vf}).encode("utf-8")
    req = _urlreq.Request("http://127.0.0.1:%d/transcode" % HELPER_PORT, data=body,
                          headers={"Content-Type": "application/json"})
    _urlreq.urlopen(req, timeout=10).read()
    delay = 0.08
    for _ in range(3600):  # 最多约 24 分钟
        st = json.load(_urlreq.urlopen("http://127.0.0.1:%d/status/%s" % (HELPER_PORT, key),
                                       timeout=10))
        if st.get("status") != "preparing":
            if st.get("status") != "ready":
                raise Exception("helper 转码失败: %s" % st.get("err", ""))
            return
        time.sleep(delay)
        if delay < 0.4:
            delay = min(0.4, delay * 1.6)
    raise Exception("helper 转码超时")


def _video_source_ver(path):
    try:
        return "%d_%d" % (int(os.path.getmtime(path) * 1000), int(os.path.getsize(path)))
    except Exception:
        return str(int(time.time() * 1000))


def _build_video_preview(path, key):
    vp = os.path.join(VIDCACHE, key + ".mp4")
    ver = _video_source_ver(path)
    vout = os.path.join(VIDCACHE, "%s.%s.mp4" % (key, ver))
    try:
        os.makedirs(VIDCACHE, exist_ok=True)
        # 写独立版本文件，完成后再核对源视频版本：转码途中被旋转/替换的旧任务
        # 不能覆盖新方向的预览，也不能把 ready 错标到新版本上。
        for stale in glob.glob(os.path.join(VIDCACHE, "%s.*.mp4" % key)):
            if stale != vout:
                try:
                    os.remove(stale)
                except Exception:
                    pass
        # 色彩先归一到 bt709 SDR（HLG/P3 不处理会被 Chromium 当普通 sRGB 显示 -> 泛白偏色），
        # 上限提到 1080p，和 PotPlayer 看到的原片观感一致
        cvf = _video_color_vf(path)
        vf = cvf + "scale=w=1920:h=1080:force_original_aspect_ratio=decrease:force_divisible_by=2"
        # helper 的 JOBS 以 key 缓存结果；源视频被改写（如实况旋转）后需用带版本的新 key，
        # 否则 helper 会直接回旧的 ready、不真正重转，导致预览文件缺失或仍是旧方向。
        _helper_transcode(path, key + "_" + ver, vf, vout)
        if not os.path.exists(vout) or os.path.getsize(vout) == 0:
            raise Exception("转码输出文件缺失")
        if _video_source_ver(path) != ver:
            # 源视频在转码期间又变了：这版预览作废，让后续轮询按新版本重转。
            try:
                os.remove(vout)
            except Exception:
                pass
            return
        try:
            if os.path.exists(vp):
                os.remove(vp)
            os.replace(vout, vp)
        except Exception:
            os.replace(vout, vp)
        try:
            os.utime(vp, None)
        except Exception:
            pass
        with _VLOCK:
            _VPREP[key] = "ready"
            _VPREP.pop(key + "_err", None)
    except Exception as e:
        if _video_source_ver(path) != ver:
            try:
                if os.path.exists(vout):
                    os.remove(vout)
            except Exception:
                pass
            return
        with _VLOCK:
            _VPREP[key] = "failed"
            _VPREP[key + "_err"] = str(e)
        try:
            with open(os.path.join(VIDCACHE, key + ".err"), "w", encoding="utf-8") as f:
                f.write(traceback.format_exc())
        except Exception:
            pass
    finally:
        pass


def video_preview_status(path):
    """前端轮询这个接口：第一次调用就开始后台转码，好了再给 <video> 换源。"""
    key = fid(path)
    vp = os.path.join(VIDCACHE, key + ".mp4")
    # 源视频被重新写入（例如实况旋转改了方向）后，旧预览比源文件旧，必须丢弃重转
    try:
        if os.path.exists(vp) and os.path.getsize(vp) > 0:
            if os.path.getmtime(vp) + 0.001 < os.path.getmtime(path):
                try:
                    os.remove(vp)
                except Exception:
                    pass
                with _VLOCK:
                    _VPREP.pop(key, None)
                    _VPREP.pop(key + "_err", None)
    except Exception:
        pass
    if os.path.exists(vp) and os.path.getsize(vp) > 0:
        return {"status": "ready"}
    with _VLOCK:
        st = _VPREP.get(key)
        if st in ("preparing", "failed"):
            out = {"status": st}
            if st == "failed" and _VPREP.get(key + "_err"):
                out["err"] = _VPREP[key + "_err"]
            return out
        _VPREP[key] = "preparing"
    threading.Thread(target=_build_video_preview, args=(path, key), daemon=True).start()
    return {"status": "preparing"}


def _bf_running():
    try:
        import subprocess
        r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq Billfish.exe"],
                           capture_output=True, timeout=8)
        out = (r.stdout or b"").decode("utf-8", "ignore")
        return "Billfish.exe" in out
    except Exception:
        return False


# ---------- 宽高缓存：瀑布流要按真实比例一次排到位 ----------
_dims = {}
_dims_lock = threading.Lock()
_dims_busy = [False]


def load_dims():
    global _dims
    try:
        with open(DIMS, encoding="utf-8") as f:
            raw = json.load(f)
        _dims = {k: (int(v[0]), int(v[1])) for k, v in raw.items()
                 if isinstance(v, (list, tuple)) and len(v) >= 2}
    except Exception:
        _dims = {}


def save_dims():
    try:
        tmp = DIMS + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({k: list(v) for k, v in _dims.items()}, f)
        os.replace(tmp, DIMS)
    except Exception:
        pass


def dim_of(path):
    """读缩略图的像素尺寸即为原图比例（缩略图按比例缩，未裁切）。"""
    key = fid(path)
    with _dims_lock:
        hit = _dims.get(key)
    if hit:
        return hit
    if os.path.splitext(path)[1].lower() in VIDEO_EXT:
        video_thumb(path)          # 视频也从首帧缩略图量比例，转码后方向已经摆正
    tp = os.path.join(THUMBS, key + ".jpg")
    wh = (0, 0)
    try:
        with Image.open(tp if os.path.exists(tp) else path) as im:
            wh = (int(im.size[0]), int(im.size[1]))
    except Exception:
        wh = (0, 0)
    if not (wh[0] and wh[1]) and os.path.splitext(path)[1].lower() in RAW_EXTS:
        # 打包版没有 rawpy、PIL 也开不了 RAW：用 TIFF 头里的原始尺寸兜底（否则瀑布流按 4:3 排，卡片大小跟别人不一样）
        try:
            g = _tiff_exif_dict(path)
            w, h = int(g.get("w") or 0), int(g.get("h") or 0)
            if g.get("ori") in (5, 6, 7, 8):
                w, h = h, w            # 竖拍：TIFF 头里是未旋转的宽高，转过来才对得上缩略图
            wh = (w, h)
        except Exception:
            wh = (0, 0)
    if wh[0] and wh[1]:
        with _dims_lock:
            _dims[key] = wh
    return wh


def start_dims_worker():
    """后台把还没有尺寸记录的图补上，前端先按 4:3 排，补齐后重排一次。"""
    def run():
        _dims_busy[0] = True
        try:
            files, _ = snapshot()
            n = 0
            for p in files:
                if fid(p) in _dims:
                    continue
                with _META_IO_GATE:
                    dim_of(p)
                n += 1
                if n % 300 == 0:
                    save_dims()
            if n:
                save_dims()
        finally:
            _dims_busy[0] = False
    if _dims_busy[0]:
        return
    threading.Thread(target=run, daemon=True).start()


# ---------- 原图像素：排序/分组按"尺寸"时要的是真实像素 ----------
# dims 里存的是缩略图尺寸（长边 560），拿它当原图只有那几个值，按尺寸排等于没排。
# 这里另存一份 origdims.json（键=文件 id，值=[宽,高]，0 表示读不出来）。
ORIGD = os.path.join(BASE_DIR, "origdims.json")
_origd = {}
_origd_lock = threading.Lock()
_origd_busy = [False]


def load_origd():
    global _origd
    try:
        with open(ORIGD, encoding="utf-8") as f:
            raw = json.load(f)
        _origd = {k: (int(v[0]), int(v[1])) for k, v in raw.items()
                  if isinstance(v, (list, tuple)) and len(v) >= 2}
    except Exception:
        _origd = {}


def save_origd():
    try:
        tmp = ORIGD + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({k: list(v) for k, v in _origd.items()}, f)
        os.replace(tmp, ORIGD)
    except Exception:
        pass


def orig_wh(path):
    """原图像素宽高。RAW 只读 TIFF 头（打包版没有 rawpy）；视频取 ffprobe 记录的宽高。"""
    ext = os.path.splitext(path)[1].lower()
    if ext in VIDEO_EXT:
        vm = _VMETA.get(fid(path)) or {}
        return (int(vm.get("w") or 0), int(vm.get("h") or 0))
    if ext in RAW_EXTS:
        try:
            g = _tiff_exif_dict(path)
            w, h = int(g.get("w") or 0), int(g.get("h") or 0)
            if g.get("ori") in (5, 6, 7, 8):
                w, h = h, w            # 竖拍：头里是未旋转的宽高
            if w and h:
                return (w, h)
        except Exception:
            pass
        return (0, 0)
    try:
        with Image.open(path) as im:
            return (int(im.size[0]), int(im.size[1]))
    except Exception:
        return (0, 0)


def start_origd_worker():
    """后台把还没有原图尺寸的文件补上（整库一次约半分钟，跑完写盘）。"""
    def run():
        _origd_busy[0] = True
        try:
            files, _ = snapshot()
            n = 0
            for p in files:
                k = fid(p)
                if k in _origd:
                    continue
                with _META_IO_GATE:
                    wh = orig_wh(p)     # 读不出来也记 (0,0)，免得每次开机重试
                _origd[k] = wh
                n += 1
                if n % 300 == 0:
                    save_origd()
            if n:
                save_origd()
        finally:
            _origd_busy[0] = False
    if _origd_busy[0]:
        return
    threading.Thread(target=run, daemon=True).start()


# ---------- 设备（厂商/机型）缓存：筛选栏「设备」用 ----------
# 相机型号只在 EXIF 里，整库 7000 多张逐个现读太慢，也不该塞进 /api/files 的同步路径；
# 这里后台扫一遍写 devices.json（键=文件 id，值=机型字符串，空串=确实没有 EXIF 机型），
# /api/files 直接带出来，前端就能按设备筛。
DEVS = os.path.join(BASE_DIR, "devices.json")
_devs = {}
_devs_lock = threading.Lock()
_devs_busy = [False]


def load_devs():
    global _devs
    try:
        with open(DEVS, encoding="utf-8") as f:
            raw = json.load(f)
        _devs = {k: str(v or "") for k, v in raw.items() if isinstance(k, str)}
    except Exception:
        _devs = {}


def save_devs():
    try:
        tmp = DEVS + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_devs, f, ensure_ascii=False)
        os.replace(tmp, DEVS)
    except Exception:
        pass


def devs_remap(pairs):
    """移动/改名后把机型缓存跟着换键。缓存键是「路径哈希」，路径一变查不到就等于没扫过，
    筛选「设备」时这些图会凭空消失——同一台机器拍的东西，搬个文件夹不该丢掉机型。"""
    if not pairs:
        return
    hit = 0
    with _devs_lock:
        for old, new in pairs:
            k1, k2 = fid(old), fid(new)
            if k1 in _devs:
                _devs[k2] = _devs.pop(k1)
                hit += 1
    if hit:
        save_devs()


def _video_cam(path):
    """视频容器里的机型：iPhone/DJI 这类会在 moov 里写 make/model，
    ffmpeg -i 的 stderr 里就是 `make  : Apple` / `model  : iPhone 13 Pro`。"""
    txt = _probe_text_private(path)
    if not txt:
        return ""
    make = model = ""
    for line in txt.splitlines():
        low = line.strip().lower()
        if low.startswith("make") and ":" in line:
            make = line.split(":", 1)[1].strip()
        elif low.startswith("model") and ":" in line:
            model = line.split(":", 1)[1].strip()
    if make and model and not model.lower().startswith(make.lower()):
        return (make + " " + model).strip()
    return (model or make).strip()


def _probe_cam(path):
    """单张文件的机型；取不到就返回空串（也写进缓存，避免每次都白扫一遍）。"""
    try:
        ext = os.path.splitext(path)[1].lower()
        if ext in VIDEO_EXT:
            return _video_cam(path)
        cam, _shot = _image_cam_shot(path)
        return (cam or "").strip()
    except Exception:
        return ""


def devs_missing():
    """还有多少文件没算过机型（前端据此决定要不要轮询 /api/devices）。"""
    files, _ = snapshot()
    with _devs_lock:
        known = _devs
        return sum(1 for p in files if fid(p) not in known)


def start_devs_worker():
    """后台补齐设备缓存；扫完让 /api/files 重算一次，前端刷新就能筛设备了。

    以前只在启动时跑一遍、且只认当时那份文件快照：开机时库还没扫出来、或之后导入/移动改了路径，
    新路径就永远没有机型（筛选「设备」时那些图直接被漏掉，界面上却看不出少）。现在改成
    「谁来要就补」：忙标志先占住防重入，扫的过程中库再变就再补一轮，直到一个都不漏。"""
    with _devs_lock:
        if _devs_busy[0]:
            return
        _devs_busy[0] = True

    def run():
        changed = False
        try:
            for _round in range(4):
                files, _ = snapshot()
                todo = [p for p in files if fid(p) not in _devs]
                if not todo:
                    break
                n = 0
                for p in todo:
                    k = fid(p)
                    with _devs_lock:          # 探测本身读文件很慢，别把锁攥在手里
                        if k in _devs:
                            continue
                    with _META_IO_GATE:
                        cam = _probe_cam(p)
                    with _devs_lock:
                        _devs[k] = cam
                    changed = True
                    n += 1
                    if n % 200 == 0:
                        save_devs()
                save_devs()
        finally:
            _devs_busy[0] = False
            if changed:
                _invalidate_files()
    threading.Thread(target=run, daemon=True).start()


def devices_json():
    files, _ = snapshot()
    with _devs_lock:
        known = dict(_devs)
    cnt = {}
    miss = 0
    for p in files:
        cam = known.get(fid(p))
        if cam is None:
            # 还没扫到的先算进「无设备信息」：筛选和这份计数必须同一口径，
            # 否则这些图两头都不出现（选具体机型没有、选无设备信息也没有）。
            miss += 1
            cnt[""] = cnt.get("", 0) + 1
            continue
        cnt[cam] = cnt.get(cam, 0) + 1
    if miss:
        start_devs_worker()          # 有人来要设备列表就顺手把没扫的补上（重入有忙标志挡着）
    lst = [{"cam": k, "n": v} for k, v in cnt.items()]
    # 有型号的按张数多→少，空串（没 EXIF 机型）永远垫底
    lst.sort(key=lambda d: (d["cam"] == "", -d["n"], d["cam"]))
    return {"ok": True, "total": len(files), "missing": miss,
            "busy": bool(_devs_busy[0]), "done": miss == 0 and not _devs_busy[0],
            "devices": lst}


# ---------- 镜头缓存：搜索框「镜头」用 ----------
# 和机型一样，镜头只在 EXIF 里；单独存一份 lenses.json，按文件 id 记镜头型号（空串=确实没有）。
# 后台首次补齐后 /api/files 带 lens 字段，前端搜索就能直接匹配。
LENSES = os.path.join(BASE_DIR, "lenses.json")
_lenses = {}
_lenses_lock = threading.Lock()
_lenses_busy = [False]


def load_lenses():
    global _lenses
    try:
        with open(LENSES, encoding="utf-8") as f:
            raw = json.load(f)
        _lenses = {k: str(v or "") for k, v in raw.items() if isinstance(k, str)}
    except Exception:
        _lenses = {}


def save_lenses():
    try:
        tmp = LENSES + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_lenses, f, ensure_ascii=False)
        os.replace(tmp, LENSES)
    except Exception:
        pass


def lenses_remap(pairs):
    if not pairs:
        return
    hit = 0
    with _lenses_lock:
        for old, new in pairs:
            k1, k2 = fid(old), fid(new)
            if k1 in _lenses:
                _lenses[k2] = _lenses.pop(k1)
                hit += 1
    if hit:
        save_lenses()


def _probe_lens(path):
    """单张文件的镜头型号；视频/动图不参与，取不到也写空串避免反复读盘。"""
    try:
        ext = os.path.splitext(path)[1].lower()
        if ext in VIDEO_EXT or ext in (".gif", ".apng"):
            return ""
        info = {}
        if ext in RAW_EXTS:
            g = _tiff_exif_dict(path)
            if g:
                _apply_exif(g, info)
            else:
                b = arw_preview_bytes(path)
                if b:
                    with Image.open(io.BytesIO(b)) as im:
                        _fill_exif(im, info)
        else:
            with Image.open(path) as im:
                _fill_exif(im, info)
        return (info.get("lens") or "").strip()
    except Exception:
        return ""


def start_lens_worker():
    """后台补齐镜头缓存；扫完让 /api/files 重算一次，前端轮询到 done 后重拉搜索数据。"""
    with _lenses_lock:
        if _lenses_busy[0]:
            return
        _lenses_busy[0] = True

    def run():
        changed = False
        try:
            for _round in range(4):
                files, _ = snapshot()
                todo = [p for p in files if fid(p) not in _lenses]
                if not todo:
                    break
                n = 0
                for p in todo:
                    k = fid(p)
                    with _lenses_lock:
                        if k in _lenses:
                            continue
                    with _META_IO_GATE:
                        lens = _probe_lens(p)
                    with _lenses_lock:
                        _lenses[k] = lens
                    changed = True
                    n += 1
                    if n % 200 == 0:
                        save_lenses()
                save_lenses()
        finally:
            _lenses_busy[0] = False
            if changed:
                _invalidate_files()
    threading.Thread(target=run, daemon=True).start()


def lenses_json():
    files, _ = snapshot()
    with _lenses_lock:
        known = _lenses
        miss = sum(1 for p in files if fid(p) not in known)
    if miss:
        start_lens_worker()
    return {"ok": True, "total": len(files), "missing": miss,
            "busy": bool(_lenses_busy[0]), "done": miss == 0 and not _lenses_busy[0]}


# ---------- 拍摄时间缓存：分组用「真实拍摄日」，不是文件修改时间 ----------
# 01_拍摄照片/2026/ 这种只有年份的平铺目录里没有月份，以前只能拿 mtime 的月份补，
# 于是「2026年10月 2790 张」其实是导出/拷贝那天算出来的月份（光 10-08 一天就有 1412 张）。
# 机型那趟本来就要解 EXIF，这里把 DateTimeOriginal 一起留下；视频退容器 creation_time，
# 再退文件名里的日期（本库手改的命名都是 2026_10_03_... 这种）。
# 月内排序要精确到日、墙上日标签也按真实拍摄日，所以年月目录里的新文件同样要读 EXIF/容器时间；
# 已在 shots.json 缓存的不会重复读盘。
SHOTS = os.path.join(BASE_DIR, "shots.json")
_shots = {}
_shots_lock = threading.Lock()
_shots_busy = [False]
_MONDIR_RE = re.compile(r"^(?:19|20)\d{2}-\d{2}$")
# shots.json 的值格式（v2）：
#   "YYYY-MM-DD HH:MM:SS" 完整拍摄时刻（照片 EXIF / 视频容器本地时间）
#   "YYYY-MM-DD~"         只知道拍摄日、拿不到时刻（~ 表示已探测过，别再反复扫盘）
#   ""                   完全取不到日期（同样表示已探测过）
# v1 旧值是无后缀的 "YYYY-MM-DD"，启动后视为待补时刻，由后台 worker 重扫一次升级。
_SHOT_FULL_RE = re.compile(r"^((?:19|20)\d{2})-(\d{2})-(\d{2}) (\d{2}):(\d{2}):(\d{2})")
_SHOT_DATE_RE = re.compile(r"^((?:19|20)\d{2})-(\d{2})-(\d{2})")


def _is_legacy_shot_val(v):
    s = str(v or "")
    return bool(s) and len(s) == 10 and s[4:5] == "-" and s[7:8] == "-" and "~" not in s


def load_shots():
    global _shots
    try:
        with open(SHOTS, encoding="utf-8") as f:
            raw = json.load(f)
        _shots = {k: str(v or "") for k, v in raw.items() if isinstance(k, str)}
    except Exception:
        _shots = {}


def save_shots():
    try:
        tmp = SHOTS + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_shots, f, ensure_ascii=False)
        os.replace(tmp, SHOTS)
    except Exception:
        pass


def shots_remap(pairs):
    """移动/改名后拍摄日跟着换键，否则到了新路径还要重新读一遍 EXIF。"""
    if not pairs:
        return
    hit = 0
    with _shots_lock:
        for old, new in pairs:
            k1, k2 = fid(old), fid(new)
            if k1 in _shots:
                _shots[k2] = _shots.pop(k1)
                hit += 1
    if hit:
        save_shots()


def has_month_dir(path):
    """路径里已经有 2026-10 这种月份目录 → 月份本来就知道，不必读 EXIF。"""
    return bool(_MONDIR_RE.match(os.path.basename(os.path.dirname(path)) or ""))


def _parse_shot_text(shot):
    """把 EXIF/元数据里的拍摄时间文本解析成 (datetime, 是否精确到时分秒)。"""
    s = str(shot or "").strip()
    m = re.match(r"^((?:19|20)\d{2})[-:/](\d{1,2})[-:/](\d{1,2})(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?)?", s)
    if not m:
        return None, False
    try:
        if m.group(4) is not None:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                            int(m.group(4)), int(m.group(5)), int(m.group(6) or 0)), True
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))), False
    except ValueError:
        return None, False


def _probe_shot(path):
    """一张文件的拍摄时刻；完整时刻 'YYYY-MM-DD HH:MM:SS'，
    只有日期时 'YYYY-MM-DD~'，完全取不到返回空串（结果都会写进缓存，免得每次重扫）。"""
    try:
        ext = os.path.splitext(path)[1].lower()
        d = None
        has_time = False
        if ext in VIDEO_EXT:
            d, has_time = _video_shot_info(path)    # 容器本地拍摄时间 → 文件名日期/时刻
        else:
            _cam, shot = _image_cam_shot(path)      # EXIF DateTimeOriginal（优先原始拍摄时间）
            d, has_time = _parse_shot_text(shot)
            if d is None or not has_time:
                dn = _datetime_from_name(os.path.basename(path))
                if dn is not None and (d is None or dn.date() == d.date()):
                    d, has_time = dn, True
                elif d is None:
                    dd = _date_from_name(os.path.basename(path))
                    if dd is not None:
                        d, has_time = dd, False
        if d and 1990 <= d.year <= 2100:
            base = "%04d-%02d-%02d" % (d.year, d.month, d.day)
            if has_time:
                return "%s %02d:%02d:%02d" % (base, d.hour, d.minute, d.second)
            return base + "~"
    except Exception:
        pass
    return ""


def start_shots_worker():
    """后台补拍摄时刻；和机型缓存一样「谁来要就补」，扫完让 /api/files 重算一次。
    v1 旧缓存只有日期（无时刻），这里也视为待补，重扫一次升级成完整时刻。"""
    with _shots_lock:
        if _shots_busy[0]:
            return
        _shots_busy[0] = True

    def run():
        changed = False
        try:
            files, _ = snapshot()
            n = 0
            for p in files:
                k = fid(p)
                with _shots_lock:
                    cur = _shots.get(k, None)
                    if cur is not None and not _is_legacy_shot_val(cur):
                        continue
                with _META_IO_GATE:
                    sd = _probe_shot(p)
                with _shots_lock:
                    _shots[k] = sd
                changed = True
                n += 1
                if n % 200 == 0:
                    save_shots()
            if changed:
                save_shots()
        finally:
            _shots_busy[0] = False
            if changed:
                _invalidate_files()
    threading.Thread(target=run, daemon=True).start()


def init_db():
    os.makedirs(THUMBS, exist_ok=True)
    os.makedirs(VIDCACHE, exist_ok=True)
    load_dims()
    load_origd()
    load_devs()
    load_lenses()
    load_shots()
    load_gps()
    load_videometa()
    load_live()
    con = db_conn(20)
    # 持久化 WAL：并发读不挡写、写不挡读；连接级 busy_timeout/synchronous 见 db_conn()
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("""CREATE TABLE IF NOT EXISTS tags (
        path TEXT PRIMARY KEY,
        tags TEXT NOT NULL DEFAULT '[]',
        rating INTEGER NOT NULL DEFAULT 0,
        note TEXT NOT NULL DEFAULT '',
        updated TEXT NOT NULL DEFAULT ''
    )""")
    # 相册（集合）：手动归组，和标签是两条线——标签是属性，相册是一次事件/一个主题
    con.execute("""CREATE TABLE IF NOT EXISTS albums (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        note TEXT NOT NULL DEFAULT '',
        cover TEXT NOT NULL DEFAULT '',
        created TEXT NOT NULL DEFAULT ''
    )""")
    # 相册手动排序：老库补一列 ord（0 = 没排过，按名字兜底）
    _acols = [r[1] for r in con.execute("pragma table_info(albums)").fetchall()]
    if "ord" not in _acols:
        con.execute("alter table albums add column ord INTEGER NOT NULL DEFAULT 0")
    # 二级相册：parent_id=0 是顶层，子相册只挂到顶层相册下（最多两级）
    if "parent_id" not in _acols:
        con.execute("alter table albums add column parent_id INTEGER NOT NULL DEFAULT 0")
    con.execute("""CREATE TABLE IF NOT EXISTS album_items (
        album_id INTEGER NOT NULL,
        path TEXT NOT NULL,
        added TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (album_id, path)
    )""")
    con.execute("CREATE INDEX IF NOT EXISTS ix_album_items_path ON album_items(path)")
    # 一张图归到二级相册后，不再同时直接挂在一级相册里：否则侧栏会出现一级+二级两个相册标签
    con.execute("""DELETE FROM album_items WHERE EXISTS (
        SELECT 1 FROM albums parent JOIN albums child ON child.parent_id=parent.id
        JOIN album_items ci ON ci.album_id=child.id
        WHERE parent.id=album_items.album_id AND ci.path=album_items.path)""")
    # 文件身份：标签/评分/备注的主键是路径，路径一变就成孤儿。这张表记「这个文件是谁」——
    # NTFS 卷序号 + 文件索引（同卷改名/移动都不变）+ 内容指纹（大小 + 头尾各 64KB 的 sha1，
    # 跨卷、换盘符、程序外挪目录都能认回来）。path 只是"它现在在哪"。
    con.execute("""CREATE TABLE IF NOT EXISTS ident (
        path TEXT PRIMARY KEY,
        vol  TEXT NOT NULL DEFAULT '',
        idx  TEXT NOT NULL DEFAULT '',
        fp   TEXT NOT NULL DEFAULT '',
        size INTEGER NOT NULL DEFAULT 0,
        mtime REAL NOT NULL DEFAULT 0,
        state TEXT NOT NULL DEFAULT 'ok',
        updated TEXT NOT NULL DEFAULT ''
    )""")
    con.execute("CREATE INDEX IF NOT EXISTS ix_ident_fp ON ident(fp)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_ident_vidx ON ident(vol, idx)")
    # 老库补列：seen = 程序第一次见到这张图的时刻（ISO 字符串）。
    # 「导入时间」原本取 Windows 创建时间，可文件一搬（跨盘搬回、复制、部分工具另存）就会被重置；
    # 这里按文件身份记一次，之后移动/改名都跟着走，只有真·换文件才重新记。
    try:
        con.execute("ALTER TABLE ident ADD COLUMN seen TEXT NOT NULL DEFAULT ''")
    except Exception:
        pass
    # 回收站台账：删除时把标签抄一份，还原时能一起回来
    con.execute("""CREATE TABLE IF NOT EXISTS trash (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        path TEXT NOT NULL,
        name TEXT NOT NULL DEFAULT '',
        ts TEXT NOT NULL DEFAULT '',
        batch TEXT NOT NULL DEFAULT '',
        tags TEXT NOT NULL DEFAULT '[]',
        rating INTEGER NOT NULL DEFAULT 0,
        note TEXT NOT NULL DEFAULT '',
        size INTEGER NOT NULL DEFAULT 0,
        stage TEXT NOT NULL DEFAULT '',
        mode TEXT NOT NULL DEFAULT 'trash'
    )""")
    con.commit()
    con.close()
    # 缩略图由程序自己管：版本失效自动清、缺的在后台补齐
    ensure_thumb_version()
    start_thumb_worker()
    start_dims_worker()
    start_origd_worker()
    start_devs_worker()
    load_ident_last()
    # 开机后台补文件身份（新导入的、上次退出后加的），不占首屏；
    # 放在 init_db 里是因为 PhotoWall.exe 走 desktop_app → core.init_db()，不进 __main__
    try:
        threading.Timer(4.0, start_ident_build).start()
    except Exception:
        pass
    # 启动后拍一张库快照（同一小时里只拍一次），并把相似图哈希读进内存
    def _boot_extra():
        try:
            load_ph()
            snap_auto(1800)
        except Exception:
            traceback.print_exc()
    try:
        threading.Timer(12.0, _boot_extra).start()
    except Exception:
        pass


def fid(path):
    return hashlib.sha1(path.encode("utf-8")).hexdigest()[:16]


def _iso_ts(s):
    """ident.seen 这类 ISO 字符串 → epoch 秒；解析不了给 0（调用方回退到其它时间）。"""
    try:
        return int(datetime.fromisoformat(str(s)).timestamp())
    except Exception:
        return 0


def _seen_ts(st):
    """第一次见到这张图的时刻：老图按当下的创建时间回填一次，此后就冻在这里。"""
    try:
        return datetime.fromtimestamp(float(st.st_ctime)).isoformat(timespec="seconds")
    except Exception:
        return datetime.now().isoformat(timespec="seconds")


# ---------- 图库配置：支持多个图库（本机盘 / 移动硬盘），库根不再写死 ----------
DEFAULT_LIB = r"C:\Users\Jeff\Pictures\整理库"
LIB = DEFAULT_LIB
_lib_lock = threading.RLock()
_lib_gen = [0]        # 换库代号：后台任务发现代号变了就退出，交给新任务，避免进度写串
_libs = {"items": [{"name": "整理库", "path": DEFAULT_LIB}], "current": 0}
FILES = []
PATHSET = set()
IDMAP = {}


def _lib_name(path):
    return os.path.basename(os.path.normpath(path)) or path


def load_libs():
    """读图库清单；没有配置文件时退回默认目录，老用户开箱即用。"""
    global _libs
    d = {"items": [], "current": 0}
    try:
        if os.path.exists(LIBS_JSON):
            with open(LIBS_JSON, encoding="utf-8") as f:
                v = json.load(f)
            for it in (v.get("items") or []):
                p = str(it.get("path") or "").strip()
                if p:
                    d["items"].append({"name": str(it.get("name") or _lib_name(p)), "path": p})
            d["current"] = int(v.get("current") or 0)
    except Exception:
        pass
    if not d["items"]:
        d["items"] = [{"name": _lib_name(DEFAULT_LIB), "path": DEFAULT_LIB}]
    d["current"] = max(0, min(d["current"], len(d["items"]) - 1))
    _libs = d
    return d


def save_libs():
    tmp = LIBS_JSON + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(_libs, f, ensure_ascii=False, indent=2)
    os.replace(tmp, LIBS_JSON)


def lib_payload():
    cur = _libs["items"][_libs["current"]]
    online = os.path.isdir(cur["path"])
    items = []
    for i, it in enumerate(_libs["items"]):
        items.append({"name": it["name"], "path": it["path"],
                      "online": os.path.isdir(it["path"]),
                      "current": i == _libs["current"]})
    return {"ok": True, "items": items, "current": _libs["current"],
            "name": cur["name"], "path": cur["path"],
            "online": online, "files": len(FILES)}


def scan_lib():
    """重扫当前图库；库离线（移动硬盘没插、目录改名）时索引为空但不算错误。"""
    with _lib_lock:
        root = _libs["items"][_libs["current"]]["path"]
        files = []
        if os.path.isdir(root):
            for dp, _, fns in os.walk(root):
                for fn in fns:
                    if os.path.splitext(fn)[1].lower() in MEDIA_EXT:
                        files.append(os.path.join(dp, fn))
        files.sort()
        globals()["LIB"] = root
        globals()["FILES"] = files
        globals()["PATHSET"] = set(files)
        globals()["IDMAP"] = {fid(p): p for p in files}
        _lib_gen[0] += 1
        _invalidate_files()   # 库变了，/api/files 的响应缓存作废
        return len(files)


def remove_from_index(paths):
    """删除成功后同步内存索引；否则 /api/files 仍从旧 FILES 快照返回已删文件。"""
    gone = set(paths or [])
    if not gone:
        return
    with _lib_lock:
        globals()["FILES"] = [p for p in FILES if p not in gone]
        globals()["PATHSET"] = PATHSET - gone
        globals()["IDMAP"] = {fid(p): p for p in FILES}
    _prune_files_cache(gone)   # 只摘掉被删条目，不整库重算；否则删除后刷新会卡几十秒


# ---------- 批量删除：先暂存（8 秒内可撤销），窗口结束才送回收站 ----------
# 直接送回收站是不可撤的（还原要走 Shell，不靠谱），所以先在图库同盘挪个名字到暂存目录：
# 同盘 os.replace 是秒级改名，撤销就是改回去；用户没撤销、超时了才从原位送回收站
# （这样回收站里看到的「原位置」才是对的，从回收站还原也能回对地方）。
PEND_DEL_JSON = os.path.join(BASE_DIR, "pending_delete.json")
_pend_lock = threading.Lock()


def _pend_load():
    try:
        with io.open(PEND_DEL_JSON, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _pend_save(d):
    try:
        tmp = PEND_DEL_JSON + ".tmp"
        with io.open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, PEND_DEL_JSON)
    except Exception:
        traceback.print_exc()


def _pend_stage_root(token):
    # 暂存目录放在图库同盘、图库目录的隔壁：跨盘会退化成整份复制（几十 GB 的视频等不起）
    root = lib_root()
    drive, _ = os.path.splitdrive(root)
    parent = os.path.dirname(root.rstrip("\\/")) or (drive + os.sep)
    return os.path.join(parent, "_PhotoWall_待删", token)


def delete_stage(paths):
    """批量删除：文件立刻挪进内部回收站（同盘改名，秒级），台账里留着标签。
    页面上的「8 秒可撤销」和设置里的「最近删除」用的是同一份台账。"""
    snap_auto()
    batch = datetime.now().strftime("%Y%m%d-%H%M%S")
    moved, failed = trash_send(_expand_live_paths(paths), batch)
    return {"ok": True, "token": batch, "moved": moved, "failed": failed}


def _drop_meta(paths):
    # 真正删掉时清理标签行、缩略图、视频缓存（与 /api/delete 一致）
    for p in paths or []:
        try:
            con = db_conn()
            con.execute("delete from tags where path=?", (p,))
            con.execute("delete from ident where path=?", (p,))
            con.commit()
            con.close()
        except Exception:
            pass
        tp = os.path.join(THUMBS, fid(p) + ".jpg")
        if os.path.exists(tp):
            try:
                os.remove(tp)
            except Exception:
                pass
        purge_video_cache(p)


def delete_undo(token):
    """撤销这一批删除：按批次号从内部回收站全部挪回原位（标签一起回来）。"""
    con = db_conn(20)
    try:
        _trash_init(con)
        ids = [r[0] for r in con.execute("select id from trash where batch=?", (token,))]
        con.commit()
    finally:
        con.close()
    if not ids:
        return {"ok": False, "error": "这笔删除已经结束，不能再撤销"}
    r = trash_restore(ids)
    return {"ok": True, "back": r.get("back") or [], "failed": r.get("failed") or []}


def delete_purge(token):
    """8 秒窗口结束：文件已经在内部回收站里了，这里不用再动，
    留给「最近删除」里由用户决定什么时候彻底删。"""
    con = db_conn(20)
    try:
        _trash_init(con)
        n = con.execute("select count(*) from trash where batch=?", (token,)).fetchone()[0]
        con.commit()
    finally:
        con.close()
    return {"ok": True, "gone": 0, "kept": int(n or 0), "failed": []}


def delete_purge_all():
    """兼容老版本留下的 pending_delete.json：那些记录还指着 _PhotoWall_待删 里的文件，
    启动时把它们直接送系统回收站，别让暂存目录一直占盘。"""
    d = _pend_load()
    if not d:
        return
    for token in list(d.keys()):
        rec = d.pop(token, None) or {}
        for p, dst in rec.get("items") or []:
            try:
                target = p if not dst else dst
                if os.path.isfile(target):
                    to_recycle_bin(target)
            except Exception:
                traceback.print_exc()
        shutil.rmtree(rec.get("stage") or "", ignore_errors=True)
    _pend_save(d)


# ---------- 移动到文件夹：库内物理搬文件，标签 / 相册 / 缩略图一起跟着搬 ----------
def lib_root():
    return _libs["items"][_libs["current"]]["path"]


def folder_list():
    """库内所有目录（相对路径 + 层级 + 本层图片数），给「移动到文件夹」列目录用。
    只列真实存在的目录，最多 4 层——整理库就「01_拍摄照片 / 02_拍摄视频 / 03_网络素材」这几层。"""
    root = lib_root()
    out = []
    if not os.path.isdir(root):
        return out
    total = {}          # 相对路径 -> 含子目录在内的图片数
    try:
        for dp, dns, fns in os.walk(root):
            rel = os.path.relpath(dp, root)
            rel = "" if rel == "." else rel
            dns[:] = sorted(d for d in dns if not d.startswith("."))
            depth = 0 if not rel else rel.count(os.sep) + 1
            if depth >= 4:
                dns[:] = []
            n = sum(1 for f in fns if os.path.splitext(f)[1].lower() in MEDIA_EXT)
            out.append({"path": rel.replace(os.sep, "/"),
                        "name": _lib_name(root) if not rel else os.path.basename(dp),
                        "depth": depth, "count": 0})
            if n:
                node = rel
                while True:                      # 每张图给所有上层目录各记一次
                    total[node] = total.get(node, 0) + n
                    if not node:
                        break
                    node = os.path.dirname(node)
    except Exception:
        return []
    for it in out:
        it["count"] = total.get(it["path"].replace("/", os.sep), 0)
    out.sort(key=lambda x: (x["path"].count("/"), x["path"]))
    return out


def move_files(paths, target):
    """把库内的文件搬到库内的另一个目录（保持文件名，重名自动加 (2)）。
    搬完同步：标签/评分/备注（tags 表）、相册归属（album_items）、内存索引、缩略图缓存。
    只允许库内互搬：跨库或搬到库外一律拒绝，避免动到用户别处的文件。
    target 若是四个顶层分类之一，则按 `_smart_sub()` 自动落到日期/类型子目录里。"""
    root = lib_root()
    if not os.path.isdir(root):
        return {"ok": False, "error": "图库未连接"}
    tnorm = str(target or "").replace("\\", "/").strip("/")
    tgt = os.path.normpath(os.path.join(root, tnorm.replace("/", os.sep)))
    if os.path.normcase(tgt) != os.path.normcase(os.path.normpath(root)) and not _is_under(tgt, root):
        return {"ok": False, "error": "目标文件夹不在图库内"}
    if not os.path.isdir(tgt):
        return {"ok": False, "error": "目标文件夹不存在"}
    smart = tnorm in SMART_CATS

    moved, failed = [], []
    con = db_conn()
    try:
        for p in (paths or []):
            p = str(p)
            if p not in PATHSET or not os.path.isfile(p):
                failed.append([p, "文件不存在或不在图库中"])
                continue
            dest_dir = tgt
            if smart:
                dest_dir = os.path.join(tgt, *_smart_sub(p, tnorm))
                if not os.path.isdir(dest_dir):
                    try:
                        os.makedirs(dest_dir, exist_ok=True)
                    except Exception as e:
                        failed.append([p, "建目录失败：" + str(e)[:120]])
                        continue
            if os.path.normcase(os.path.dirname(os.path.normpath(p))) == os.path.normcase(dest_dir):
                failed.append([p, "已经在这个文件夹里"])
                continue
            dest = os.path.join(dest_dir, _unique_name(dest_dir, os.path.basename(p)))
            ok = False
            err = ""
            for _ in range(4):                 # 缩略图/尺寸的后台线程可能正读着它，等一会儿再试
                try:
                    shutil.move(p, dest)
                    ok = True
                    break
                except Exception as e:
                    err = str(e)
                    time.sleep(0.15)
            if not ok:
                failed.append([p, err])
                continue
            # 元数据跟着搬：tags 主键与 album_items 的外键都是路径
            try:
                con.execute("delete from tags where path=?", (dest,))
                con.execute("update or ignore tags set path=? where path=?", (dest, p))
                con.execute("delete from tags where path=?", (p,))
                con.execute("delete from album_items where path=?", (dest,))
                con.execute("update or ignore album_items set path=? where path=?", (dest, p))
                con.execute("delete from album_items where path=?", (p,))
                con.execute("update albums set cover=? where cover=?", (dest, p))
                con.execute("delete from ident where path=?", (dest,))
                con.execute("update or ignore ident set path=?, state='ok', updated=? where path=?",
                            (dest, datetime.now().isoformat(timespec="seconds"), p))
                con.commit()
            except Exception:
                pass
            # 缩略图/尺寸缓存按路径哈希存：旧键作废、新键交给后台补。
            # 尺寸这里当场重算一遍（就这几张，RAW 走 TIFF 头兜底），否则瀑布流会先按 4:3 摆，卡片跟邻居不一样大
            with _dims_lock:
                _dims.pop(fid(p), None)
            dp = os.path.join(THUMBS, fid(p) + ".jpg")
            if os.path.exists(dp):
                try:
                    os.remove(dp)
                except Exception:
                    pass
            wh = dim_of(dest)
            if wh[0] and wh[1]:
                with _dims_lock:
                    _dims[fid(dest)] = wh
            purge_video_cache(p)
            with _lib_lock:
                try:
                    FILES[FILES.index(p)] = dest
                except ValueError:
                    FILES.append(dest)
                PATHSET.discard(p)
                PATHSET.add(dest)
                IDMAP[fid(dest)] = dest
            moved.append([p, dest])
    finally:
        con.close()

    if moved:
        try:
            save_dims()
        except Exception:
            pass
        devs_remap(moved)     # 机型缓存跟着新路径走，搬完不用重扫
        lenses_remap(moved)   # 镜头缓存同理
        shots_remap(moved)    # 拍摄日同理，别让搬过的图重新读一遍 EXIF
        _invalidate_files()   # 路径变了，/api/files 的缓存必须重算
    return {"ok": True, "moved": moved, "failed": failed,
            "target": os.path.relpath(tgt, root)}


def move_back(pairs):
    """撤销一次移动。pairs = [[现在路径, 原路径], ...]（都是绝对路径）。
    逐个搬回原位：原位置已有同名文件就跳过，绝不覆盖；原来那层文件夹没了也跳过。
    元数据按 move_files 的反方向同步（tags / album_items / albums.cover / dims / 缩略图 / 内存索引）。"""
    root = lib_root()
    if not os.path.isdir(root):
        return {"ok": False, "error": "图库未连接"}
    moved, failed = [], []
    con = db_conn()
    try:
        for item in (pairs or []):
            try:
                cur, orig = str(item[0]), str(item[1])
            except Exception:
                continue
            if not _is_under(cur, root) or not _is_under(orig, root):
                failed.append([cur, "路径不在图库内"])
                continue
            if not os.path.isfile(cur):
                failed.append([cur, "文件不在了"])
                continue
            fol = os.path.dirname(os.path.normpath(orig))
            if not os.path.isdir(fol):
                failed.append([cur, "原来的文件夹已不存在"])
                continue
            if os.path.exists(orig):
                failed.append([cur, "原位置已有同名文件"])
                continue
            ok, err = False, ""
            for _ in range(4):
                try:
                    shutil.move(cur, orig)
                    ok = True
                    break
                except Exception as e:
                    err = str(e)
                    time.sleep(0.15)
            if not ok:
                failed.append([cur, err])
                continue
            try:
                con.execute("delete from tags where path=?", (orig,))
                con.execute("update or ignore tags set path=? where path=?", (orig, cur))
                con.execute("delete from tags where path=?", (cur,))
                con.execute("delete from album_items where path=?", (orig,))
                con.execute("update or ignore album_items set path=? where path=?", (orig, cur))
                con.execute("delete from album_items where path=?", (cur,))
                con.execute("update albums set cover=? where cover=?", (orig, cur))
                con.execute("delete from ident where path=?", (orig,))
                con.execute("update or ignore ident set path=?, state='ok', updated=? where path=?",
                            (orig, datetime.now().isoformat(timespec="seconds"), cur))
                con.commit()
            except Exception:
                pass
            with _dims_lock:
                _dims.pop(fid(cur), None)
            dp = os.path.join(THUMBS, fid(cur) + ".jpg")
            if os.path.exists(dp):
                try:
                    os.remove(dp)
                except Exception:
                    pass
            wh = dim_of(orig)      # 同 move_files：搬回后当场重新量一次比例
            if wh[0] and wh[1]:
                with _dims_lock:
                    _dims[fid(orig)] = wh
            purge_video_cache(cur)
            with _lib_lock:
                try:
                    FILES[FILES.index(cur)] = orig
                except ValueError:
                    FILES.append(orig)
                PATHSET.discard(cur)
                PATHSET.add(orig)
                IDMAP[fid(orig)] = orig
            moved.append([cur, orig])
    finally:
        con.close()
    if moved:
        try:
            save_dims()
        except Exception:
            pass
        devs_remap(moved)     # 搬回去也一样，机型缓存跟着路径换键
        lenses_remap(moved)   # 镜头缓存也换键
        shots_remap(moved)    # 拍摄日也换键
        _invalidate_files()
    return {"ok": True, "moved": moved, "failed": failed}


def snapshot():
    """取一致的文件索引快照，扫描与请求并发时不会读到半截列表。"""
    with _lib_lock:
        return list(FILES), LIB


_FILES_CACHE = {}          # scope -> (ts, items)；常驻内存，图库/标签/元数据变化时主动失效
_FILES_DISK = os.path.join(BASE_DIR, "files_cache.json")   # 上次退出前的文件列表
_FILES_DISK_VER = 3        # 条目字段有增改时递增，旧磁盘缓存直接作废重建（v3 增加完整拍摄时刻 st）
_FILES_DISK_TRIED = [False]    # 磁盘缓存只在第一次请求时读，不占启动时间
_FILES_BUILD_LOCK = threading.Lock()   # 预热线程与页面请求同时算同一份，别重复跑


def _invalidate_files():
    _FILES_CACHE.clear()
    # AI 搜索单独缓存了媒体元数据；图库/标签/删除变化时同步作废，避免搜索结果用旧数据
    _svc = globals().get("_AI_SERVICE")
    if _svc is not None:
        try:
            _svc.invalidate_media_cache()
        except Exception:
            pass


def _prune_files_cache(gone):
    """删除后从已缓存的列表里摘掉对应条目，不整库重算。
    整库 2.8 万条在 AI 索引抢 CPU 时重建一次要几十秒，删除本身只是同盘改名；
    缓存里已有的 scope 原位过滤并重新落盘，AI 媒体缓存仍需单独失效。"""
    gone = set(p for p in (gone or []) if p)
    if gone:
        gone_ids = {fid(p) for p in gone}
        now = time.time()
        for sc, hit in list(_FILES_CACHE.items()):
            try:
                items = hit[1]
                kept = [it for it in items if it.get("path") not in gone and it.get("id") not in gone_ids]
            except Exception:
                _FILES_CACHE.pop(sc, None)
                continue
            if len(kept) != len(items):
                _FILES_CACHE[sc] = (now, kept)
                _save_files_disk(sc, kept)
    _svc = globals().get("_AI_SERVICE")
    if _svc is not None:
        try:
            _svc.invalidate_media_cache()
        except Exception:
            pass


def _files_sig():
    """文件列表指纹：数量 + 库路径 + 首尾文件名。与 _lib_gen 无关——启动时 scan_lib
    会让 gen 自增，用 gen 做签名会导致磁盘缓存永远对不上。"""
    files, root = snapshot()
    return "%d|%s|%s|%s" % (len(files), root,
                            files[0] if files else "", files[-1] if files else "")


def _save_files_disk(scope, items):
    try:
        # 拍摄时刻后台补扫还没完成时，本轮 items 里 st 可能为空；不落盘，
        # 避免下次启动读到一份「有字段但没时刻」的缓存而不再触发补扫。
        if _shots_busy[0]:
            return
        data = {"ver": _FILES_DISK_VER, "sig": _files_sig(), "scope": scope, "items": items}
        tmp = _FILES_DISK + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, _FILES_DISK)
    except Exception:
        pass


def _load_files_disk():
    """启动时把上次的文件列表直接读回来当缓存用：整库 stat 一遍要 1.5 秒，
    磁盘读 5MB JSON 只要几十毫秒，首屏就能立刻满墙，不用先画"正在载入图库…"。"""
    try:
        with open(_FILES_DISK, "r", encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return False
    try:
        if not isinstance(d, dict) or d.get("ver") != _FILES_DISK_VER or d.get("sig") != _files_sig():
            return False
        items = d.get("items") or []
        if not items:
            return False
        _FILES_CACHE[d.get("scope") or "all"] = (time.time(), items)
        return True
    except Exception:
        return False


def _clipboard_set(text):
    """把文字写进系统剪贴板（右键菜单的「复制 / 剪切」用）。

    页面里 navigator.clipboard 在非用户手势下会被拒、execCommand('copy') 也可能返回 false，
    走外壳最稳。SetClipboardData 把数据所有权交给系统，程序关掉后剪贴板里那份还在。
    """
    try:
        import ctypes
        from ctypes import wintypes
        u, k = ctypes.windll.user32, ctypes.windll.kernel32
        CF_UNICODETEXT = 13
        data = (text + "\0").encode("utf-16-le")
        k.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        k.GlobalAlloc.restype = ctypes.c_void_p
        k.GlobalLock.argtypes = [ctypes.c_void_p]
        k.GlobalLock.restype = ctypes.c_void_p
        k.GlobalUnlock.argtypes = [ctypes.c_void_p]
        u.OpenClipboard.argtypes = [wintypes.HWND]
        u.OpenClipboard.restype = wintypes.BOOL
        u.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
        u.SetClipboardData.restype = ctypes.c_void_p
        h = k.GlobalAlloc(0x0002, len(data))          # GMEM_MOVEABLE
        if not h:
            return False
        p = k.GlobalLock(h)
        if not p:
            return False
        ctypes.memmove(p, data, len(data))
        k.GlobalUnlock(h)
        if not u.OpenClipboard(None):
            return False
        try:
            u.EmptyClipboard()
            return bool(u.SetClipboardData(CF_UNICODETEXT, h))
        finally:
            u.CloseClipboard()
    except Exception:
        return False


def _clipboard_json():
    """读系统剪贴板给页面用（输入框右键的「粘贴」）。

    页面自己读不到：navigator.clipboard.readText() 在非用户手势下抛 NotAllowedError，
    execCommand('paste') 直接 false。外壳进程读就没这些限制，还能顺手把
    从资源管理器复制的文件夹（CF_HDROP 文件列表）转成路径——那正是粘路径框最常用的情况。
    """
    text, files = "", []
    try:
        import ctypes
        from ctypes import wintypes
        u, k, sh = ctypes.windll.user32, ctypes.windll.kernel32, ctypes.windll.shell32
        CF_UNICODETEXT, CF_HDROP = 13, 15
        u.OpenClipboard.argtypes = [wintypes.HWND]
        u.OpenClipboard.restype = wintypes.BOOL
        # 句柄一律按 64 位取：默认 restype 是 c_int，会把指针砍掉一半，再 GlobalLock 就是野指针
        u.GetClipboardData.restype = ctypes.c_void_p
        k.GlobalLock.argtypes = [ctypes.c_void_p]
        k.GlobalLock.restype = ctypes.c_void_p
        k.GlobalUnlock.argtypes = [ctypes.c_void_p]
        sh.DragQueryFileW.argtypes = [ctypes.c_void_p, wintypes.UINT,
                                      ctypes.c_wchar_p, wintypes.UINT]
        sh.DragQueryFileW.restype = wintypes.UINT
        if not u.OpenClipboard(None):
            return {"ok": False, "text": "", "files": []}
        try:
            if u.IsClipboardFormatAvailable(CF_UNICODETEXT):
                h = u.GetClipboardData(CF_UNICODETEXT)
                if h:
                    p = k.GlobalLock(h)
                    if p:
                        try:
                            text = ctypes.wstring_at(p)
                        finally:
                            k.GlobalUnlock(h)
            if u.IsClipboardFormatAvailable(CF_HDROP):
                h = u.GetClipboardData(CF_HDROP)
                if h:
                    n = sh.DragQueryFileW(h, 0xFFFFFFFF, None, 0)
                    for i in range(n):
                        buf = ctypes.create_unicode_buffer(32768)
                        sh.DragQueryFileW(h, i, buf, 32768)
                        if buf.value:
                            files.append(buf.value)
        finally:
            u.CloseClipboard()
    except Exception:
        pass
    return {"ok": True, "text": text, "files": files}


def _files_json(scope):
    """按 scope 组装文件列表（常驻内存缓存 + 磁盘冷启动缓存）。

    整库三万多文件逐个 stat 一次要几十秒，页面首屏和刷新都等不起；磁盘缓存
    第一次请求时才读（不在模块导入时读，省掉启动路径上的大 JSON 解析），
    文件真变了的地方（删除、批量删除、导入、同步、换库、重扫、标签或元数据
    变化）都调 _invalidate_files() 主动失效。缓存不按时间自然过期——否则
    空闲 20 秒后再刷新会把同一份列表重新 stat 几十秒。
    """
    hit = _FILES_CACHE.get(scope)
    if hit:
        return hit[1]
    if not _FILES_DISK_TRIED[0]:
        _FILES_DISK_TRIED[0] = True
        _load_files_disk()
        hit = _FILES_CACHE.get(scope)
        if hit:
            return hit[1]
    with _FILES_BUILD_LOCK:
        hit = _FILES_CACHE.get(scope)      # 双检：等锁期间预热线程可能已经算好
        if hit:
            return hit[1]
        items = _build_files_json(scope)
        _FILES_CACHE[scope] = (time.time(), items)
        _save_files_disk(scope, items)
    return items


def _scan_stat_map(root):
    """目录遍历时用 os.scandir 顺带取 stat，避免逐文件 os.stat(path) 的路径解析。
    3 万多文件实测约 0.7 秒；逐个 os.stat 要 18 秒以上。"""
    out = {}
    if not root or not os.path.isdir(root):
        return out
    for dp, _, _ in os.walk(root):
        try:
            with os.scandir(dp) as it:
                for e in it:
                    try:
                        if not e.is_file():
                            continue
                        st = e.stat()
                        out[e.path] = (int(st.st_mtime), int(st.st_ctime), st.st_size)
                    except OSError:
                        continue
        except OSError:
            continue
    return out


def _build_files_json(scope):
    tg = get_tags()
    files, root = snapshot()
    stat_map = _scan_stat_map(root)
    # 「导入时间」用身份表里记的首次见到时刻（移动/改名都不变）；没记到的老记录回退文件创建时间
    seen = {}
    try:
        c2 = db_conn(5)
        try:
            seen = {r[0]: r[1] for r in c2.execute("select path,seen from ident where seen<>''")}
        finally:
            c2.close()
    except Exception:
        seen = {}
    items = []
    miss = 0
    miss_o = 0
    miss_cam = 0
    miss_lens = 0
    miss_sd = 0
    miss_geo = 0
    miss_live = 0
    present = {fid(x) for x in files}
    for p in files:
        rel = os.path.relpath(p, root).replace(os.sep, "/")
        top = rel.split("/")[0]
        if scope == "assets" and top != "03_网络素材":
            continue
        if scope == "photos" and top not in PHOTO_TOPS:
            continue
        t = tg.get(p, {"tags": [], "rating": 0, "note": ""})
        fk = fid(p)
        gv = _gps.get(fk) or {}
        if fk not in _gps:
            miss_geo += 1
        if fk not in _devs:
            miss_cam += 1
        if fk not in _lenses:
            miss_lens += 1
        dw, dh = _dims.get(fk, (0, 0))   # 只读缓存，不在这里读文件，列表要快
        vm = _VMETA.get(fk) or {}
        is_vid = os.path.splitext(p)[1].lower() in VIDEO_EXT
        if is_vid and (not vm.get("probed") or (not vm.get("dur") and not vm.get("vc"))):
            miss_live += 1
        with _live_lock:
            live_of = _live_v2s.get(fk) if is_vid else None
            live_id = "" if is_vid else _live_s2v.get(fk, "")
        if live_of and live_of in present:
            continue                     # 已配对的动态 MOV 不单独上墙/进视频目录
        if live_id and live_id not in present:
            live_id = ""
        if not dw:
            miss += 1
        ow, oh = _origd.get(fk, (0, 0))
        if not ow:
            miss_o += 1
        try:
            sm = stat_map.get(p)
            if sm is not None:
                mt, ct, sz = sm
            else:
                st = os.stat(p)
                mt = int(st.st_mtime)
                ct = int(st.st_ctime)     # Windows 上是“创建时间”，用于“导入时间”排序
                sz = st.st_size           # 和 stat 一起拿，省掉每文件一次 getsize
        except Exception:
            mt = ct = sz = 0
        add_ts = _iso_ts(seen.get(p, "")) or ct
        sd_raw = _shots.get(fk)
        if sd_raw is None or _is_legacy_shot_val(sd_raw):
            miss_sd += 1               # 还没读 EXIF/容器拍摄时刻（或旧缓存只有日期）：排序/日分组先拿 mtime 兜
        sd_raw = str(sd_raw or "")
        m_sd = _SHOT_DATE_RE.match(sd_raw)
        sd = m_sd.group(0) if m_sd else ""
        m_st = _SHOT_FULL_RE.match(sd_raw) if sd else None
        st = m_st.group(0) if m_st else ""
        _eh = _EDIT_HIST.get(fk) or []
        _edn = 0
        _omt = 0
        for _v in _eh:
            if (_v.get("kind") or "edit") == "edit":
                _edn += 1
            elif (_v.get("kind") or "") == "original" and not _omt:
                try:
                    _omt = int(_v.get("ts") or 0)
                except Exception:
                    _omt = 0
        _erev = len(_eh)
        items.append({
            "id": fk,
            "name": os.path.basename(p),
            "path": p,
            "rel": rel,
            "cat": cat_of(p, root),
            "ext": os.path.splitext(p)[1].lstrip(".").upper(),
            "mb": round(sz / 1048576, 2),
            "mt": mt, "ct": ct, "add": add_ts, "omt": _omt or mt,
            "tags": t["tags"],
            "rating": t["rating"],
            "note": t["note"],
            "w": dw, "h": dh,
            "ow": ow, "oh": oh,
            "video": is_vid,
            "dur": vm.get("dur", 0), "vc": vm.get("vc", ""),
            "hdr": bool(vm.get("hdr")),
            "liveId": live_id,
            "liveDur": ((_VMETA.get(live_id) or {}).get("dur", 0) if live_id else 0),
            "cam": _devs.get(fk, ""),
            "lens": _lenses.get(fk, ""),
            "sd": sd or "",
            "st": st,
            "place": (gv.get("area", "") if isinstance(gv, dict) else ""),
            "near": (gv.get("near", "") if isinstance(gv, dict) else ""),
            "edited": _edn > 0,
            "editN": _edn,
            "rev": _erev,
        })
    if miss:
        start_dims_worker()      # 有图还没量过比例，后台补，前端先按 4:3 排
    if miss_o:
        start_origd_worker()     # 有文件还没量过原图像素，后台补（排序/分组要按真实尺寸）
    if miss_cam:
        start_devs_worker()      # 有机型没扫到就补（导入/移动后的新路径全靠这条兜住）
    if miss_lens:
        start_lens_worker()      # 镜头同样后台补，供搜索框匹配
    if miss_sd:
        start_shots_worker()     # 有文件还没读拍摄日就补（拍摄时间分组全靠它准）
    if miss_geo:
        start_geo_worker()       # 有文件还没扫 GPS 地点就补（地点筛选靠它）
    if miss_live:
        start_live_worker()      # 视频时长/实况配对没齐就后台补
    return items


def set_lib(index=None, path=None):
    """切换或新增图库并立即重扫（新增已存在的路径视为切换）。"""
    with _lib_lock:
        items = _libs["items"]
        if path:
            path = os.path.abspath(path)
            idx = None
            for i, it in enumerate(items):
                if os.path.normcase(it["path"]) == os.path.normcase(path):
                    idx = i
                    break
            if idx is None:
                items.append({"name": _lib_name(path), "path": path})
                idx = len(items) - 1
        elif index is not None:
            idx = max(0, min(int(index), len(items) - 1))
        else:
            idx = _libs["current"]
        _libs["current"] = idx
    save_libs()
    n = scan_lib()
    start_thumb_worker()
    p = lib_payload()
    p["scanned"] = n
    return p


load_libs()
scan_lib()
try:
    delete_purge_all()   # 上次没归档的暂存删除，启动时补送回收站
except Exception:
    traceback.print_exc()


def cat_of(path, root=None):
    rel = os.path.relpath(path, root or LIB).replace("\\", "/")
    parts = rel.split("/")
    top = parts[0]
    if top == "03_网络素材":
        # 子目录才算分类；直接丢在 03_网络素材 根下的散文件归到「网络素材」本身，
        # 否则 categories 会变成「网络素材/文件名」，每张图自成一个分组（日期浮标会显示文件名）。
        return "网络素材/" + parts[1] if len(parts) > 2 else "网络素材"
    if top in ("01_拍摄照片", "02_拍摄视频", "04_其他视频") and len(parts) > 2:
        return top + "/" + parts[1]
    return top


DEFAULT_SETTINGS = {
    "thumbSize": 180, "confirmDelete": True, "hiddenTag": "隐藏",
    "showHidden": False, "theme": "system", "pinTree": False, "treeW": 298,
    "tagMode": "any", "winR": 8,
}

# 视图状态（布局/密度/日期/排序/信息列）以前只写在 WebView2 的 localStorage 里，
# 偶发写盘丢最后一次切换，于是"每次打开都像随机换了一种布局"。现在同步落
# settings.json，服务端只认白名单值，坏数据退回默认。
DEFAULT_VIEW = {
    "layout": "waterfall", "density": "cozy", "dateMode": "dynamic",
    "sortKey": "shot", "sortDesc": True,
    "info": {"name": True, "ext": False, "size": True, "dim": False},
    "listCols": {"dim": True, "ext": True, "rating": True, "album": False, "place": False},
}
VIEW_LAYOUTS = ("grid", "waterfall", "justified", "list")
VIEW_DENSITIES = ("cozy", "compact")
VIEW_DATE_MODES = ("dynamic", "inline")
VIEW_SORT_KEYS = ("shot", "name", "ext", "size", "dim", "rating", "mtime", "added")


def normalize_view(src):
    d = dict(DEFAULT_VIEW)
    if not isinstance(src, dict):
        return d
    for key, allowed in (("layout", VIEW_LAYOUTS), ("density", VIEW_DENSITIES),
                         ("dateMode", VIEW_DATE_MODES), ("sortKey", VIEW_SORT_KEYS)):
        val = src.get(key)
        d[key] = val if val in allowed else DEFAULT_VIEW[key]
    d["sortDesc"] = bool(src.get("sortDesc", DEFAULT_VIEW["sortDesc"]))
    inf = src.get("info") if isinstance(src.get("info"), dict) else {}
    d["info"] = {k: bool(inf.get(k, DEFAULT_VIEW["info"][k])) for k in DEFAULT_VIEW["info"]}
    lc = src.get("listCols") if isinstance(src.get("listCols"), dict) else {}
    d["listCols"] = {k: bool(lc.get(k, DEFAULT_VIEW["listCols"][k])) for k in DEFAULT_VIEW["listCols"]}
    return d


def get_settings():
    d = dict(DEFAULT_SETTINGS)
    raw = {}
    try:
        if os.path.exists(SETTINGS):
            with open(SETTINGS, encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                for k in DEFAULT_SETTINGS:
                    if k in raw:
                        d[k] = raw[k]
    except Exception:
        pass
    # 没有 view 键 = 还没从新前端写过，别用默认值盖掉老客户端的 localStorage。
    if isinstance(raw, dict) and isinstance(raw.get("view"), dict):
        d["view"] = normalize_view(raw["view"])
    return d


def save_settings(d):
    v = {}
    try:
        # 上限跟前端 THUMB_MAX 对齐（v1.4.1 布局缩放从 360 提到 720）：还按 360 夹会把用户
        # 拖到 720 的设置在落盘时悄悄缩回 360，重启就丢
        v["thumbSize"] = min(720, max(100, int(d.get("thumbSize", 180))))
    except Exception:
        v["thumbSize"] = 180
    v["confirmDelete"] = bool(d.get("confirmDelete", True))
    v["hiddenTag"] = str(d.get("hiddenTag", "隐藏"))[:40]
    v["showHidden"] = bool(d.get("showHidden", False))
    v["tagMode"] = d.get("tagMode") if d.get("tagMode") in ("any", "all") else "any"
    v["theme"] = d.get("theme") if d.get("theme") in ("system", "light", "dark") else "system"
    v["pinTree"] = bool(d.get("pinTree", False))
    # 窗口圆角只认 Windows 11 原生三档：0 直角 / 4 小圆角 / 8 标准；坏值回 8
    try:
        wr = int(float(d.get("winR", 8)))
    except Exception:
        wr = 8
    v["winR"] = 0 if wr <= 0 else (4 if wr <= 6 else 8)
    try:
        v["treeW"] = min(560, max(220, int(d.get("treeW", 298))))
    except Exception:
        v["treeW"] = 298
    if "view" in d:
        v["view"] = normalize_view(d["view"])
    else:
        # 老客户端只提交 settings 时保留已有布局，不要静默打回瀑布流。
        try:
            with open(SETTINGS, encoding="utf-8") as f:
                old = json.load(f)
            if isinstance(old, dict) and isinstance(old.get("view"), dict):
                v["view"] = normalize_view(old["view"])
        except Exception:
            pass
    tmp = SETTINGS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(v, f, ensure_ascii=False, indent=2)
    os.replace(tmp, SETTINGS)
    return v


def get_tags():
    con = db_conn()
    d = {}
    for path, tags, rating, note, updated in con.execute(
            "select path,tags,rating,note,updated from tags"):
        try:
            tl = json.loads(tags) if tags else []
        except Exception:
            tl = []
        d[path] = {"tags": tl, "rating": rating, "note": note, "updated": updated}
    con.close()
    return d


def album_list():
    """相册清单 + 每张图所属相册（id 索引，前端一次拿全）。
    支持两级：parent_id=0 为顶层；父相册的 total 把子相册里的图也并进来（同一张只算一次）。"""
    con = db_conn()
    con.row_factory = sqlite3.Row
    rows = con.execute("select id,name,note,cover,created,parent_id from albums order by ord, name, id").fetchall()
    own = {}
    cov = {}
    alive_cache = {}

    def _alive(p):
        if not p:
            return False
        v = alive_cache.get(p)
        if v is None:
            v = (p in PATHSET) or os.path.exists(p)
            alive_cache[p] = v
        return v

    items_all = con.execute("select album_id,path from album_items").fetchall()
    # 已删（进回收站/移走）的图不再计入相册张数、也不拿来当封面；album_items 行保留，回收站还原后还能回来
    items = [(aid, p) for aid, p in items_all if _alive(p)]
    for aid, p in items:
        own.setdefault(aid, set()).add(p)
        cov.setdefault(aid, p)
    ids = {r["id"] for r in rows}
    parents, kids = {}, {}
    for r in rows:
        pid = int(r["parent_id"] or 0)
        if pid == r["id"] or pid not in ids or pid == 0:
            pid = 0
        parents[r["id"]] = pid
        if pid:
            kids.setdefault(pid, []).append(r["id"])
    # 防御脏数据：父相册本身又是子相册时提回顶层，保证最多两级
    for r in rows:
        aid = r["id"]
        pid = parents[aid]
        if pid and parents.get(pid, 0):
            parents[aid] = 0
            if aid in kids.get(pid, []):
                kids[pid].remove(aid)
    albums = []
    rowmap = {r["id"]: r for r in rows}
    for r in rows:
        aid = r["id"]
        p = r["cover"] if (r["cover"] and _alive(r["cover"])) else ""
        if not p:
            p = cov.get(aid, "")
        # 父相册自己没有图/封面（或封面图已删）时，封面借用二级相册里的第一张存活图
        if (not p or not _alive(p)) and kids.get(aid):
            for kid in kids.get(aid, []):
                kr = rowmap.get(kid)
                kp = (kr["cover"] if kr and kr["cover"] else "")
                if not (kp and _alive(kp)):
                    kp = cov.get(kid, "")
                if kp and _alive(kp):
                    p = kp
                    break
        if not (p and _alive(p)):
            p = ""
        scope = set(own.get(aid, ()))
        for kid in kids.get(aid, []):
            scope |= own.get(kid, set())
        albums.append({"id": aid, "name": r["name"], "note": r["note"],
                       "parent_id": parents[aid],
                       "cover": fid(p) if p else "", "cover_ok": bool(p and os.path.exists(p)),
                       "count": len(own.get(aid, ())), "total": len(scope),
                       "created": r["created"]})
    imap = {}
    for aid, p in items:
        imap.setdefault(fid(p), []).append(aid)
    con.close()
    return {"ok": True, "albums": albums, "map": imap}


def album_action(d):
    """create / rename / delete / add / remove / cover / reorder / purge_empty。"""
    a = str(d.get("action") or "")
    ts = datetime.now().isoformat(timespec="seconds")
    con = db_conn()
    try:
        if a == "create":
            name = str(d.get("name") or "").strip()[:80]
            if not name:
                return {"ok": False, "error": "相册名不能为空"}
            try:
                pid = int(d.get("parent_id") or 0)
            except Exception:
                pid = 0
            if pid:
                pr = con.execute("select id,parent_id from albums where id=?", (pid,)).fetchone()
                if not pr:
                    return {"ok": False, "error": "父相册不存在"}
                if int(pr[1] or 0):
                    return {"ok": False, "error": "最多支持二级相册"}
            _mx = con.execute("select coalesce(max(ord),0) from albums").fetchone()
            _nord = int((_mx or [0])[0] or 0) + 1
            cur = con.execute("insert into albums(name,note,cover,created,ord,parent_id) values(?,?,?,?,?,?)",
                              (name, str(d.get("note") or ""), "", ts, _nord, pid))
            aid = cur.lastrowid
            paths = [p for p in (d.get("paths") or []) if p in PATHSET]
            con.executemany("insert or ignore into album_items(album_id,path,added) values(?,?,?)",
                            [(aid, p, ts) for p in paths])
            if paths:
                con.execute("update albums set cover=? where id=?", (paths[0], aid))
                if pid:
                    con.executemany("delete from album_items where album_id=? and path=?", [(pid, p) for p in paths])
                    pc = con.execute("select cover from albums where id=?", (pid,)).fetchone()
                    if pc and pc[0] in paths:
                        nxt = con.execute("select path from album_items where album_id=? limit 1", (pid,)).fetchone()
                        con.execute("update albums set cover=? where id=?", (nxt[0] if nxt else "", pid))
            con.commit()
            return {"ok": True, "id": aid, "added": len(paths), "parent_id": pid}
        if a == "purge_empty":
            # 清掉「一张图都没有」的相册：删图/移出后留下的空壳，只删分组，不碰文件。
            # 空父相册要等它的空子相册先删掉，所以最多跑三轮（两级树够用）。
            ids = []
            for _ in range(3):
                rows = con.execute(
                    "select id from albums a where not exists "
                    "(select 1 from album_items i where i.album_id=a.id) and not exists "
                    "(select 1 from albums b where b.parent_id=a.id)").fetchall()
                batch = [int(r[0]) for r in rows]
                if not batch:
                    break
                con.executemany("delete from albums where id=?", [(i,) for i in batch])
                ids.extend(batch)
            if ids:
                con.commit()
            return {"ok": True, "removed": ids}
        if a == "reorder":
            ids = []
            for v in d.get("ids") or []:
                try:
                    ids.append(int(v))
                except Exception:
                    pass
            if not ids:
                return {"ok": False, "error": "缺少相册顺序"}
            if "parent_id" in d:
                try:
                    pid = int(d.get("parent_id") or 0)
                except Exception:
                    pid = 0
                cur_ids = [int(r[0]) for r in con.execute(
                    "select id from albums where coalesce(parent_id,0)=?", (pid,)).fetchall()]
                if sorted(ids) != sorted(cur_ids):
                    return {"ok": False, "error": "相册列表已变化，请重试"}
                for i, aid0 in enumerate(ids, 1):
                    con.execute("update albums set ord=? where id=? and coalesce(parent_id,0)=?", (i, aid0, pid))
            else:
                cur_ids = [int(r[0]) for r in con.execute("select id from albums").fetchall()]
                if sorted(ids) != sorted(cur_ids):
                    return {"ok": False, "error": "相册列表已变化，请重试"}
                for i, aid0 in enumerate(ids, 1):
                    con.execute("update albums set ord=? where id=?", (i, aid0))
            con.commit()
            return {"ok": True}
        aid = int(d.get("id") or 0)
        if not aid:
            return {"ok": False, "error": "缺少相册 id"}
        if a == "rename":
            name = str(d.get("name") or "").strip()[:80]
            if not name:
                return {"ok": False, "error": "相册名不能为空"}
            con.execute("update albums set name=? where id=?", (name, aid))
            if "note" in d:
                con.execute("update albums set note=? where id=?", (str(d.get("note") or ""), aid))
            con.commit()
            return {"ok": True}
        if a == "delete":
            # 删父相册不连带删子相册：子相册升到顶层，图片和分组都保住
            con.execute("update albums set parent_id=0 where parent_id=?", (aid,))
            con.execute("delete from album_items where album_id=?", (aid,))
            con.execute("delete from albums where id=?", (aid,))
            con.commit()
            return {"ok": True}
        if a in ("add", "remove"):
            paths = [p for p in (d.get("paths") or []) if p in PATHSET]
            if a == "add":
                con.executemany("insert or ignore into album_items(album_id,path,added) values(?,?,?)",
                                [(aid, p, ts) for p in paths])
                cur = con.execute("select cover,parent_id from albums where id=?", (aid,)).fetchone()
                if cur and not cur[0] and paths:
                    con.execute("update albums set cover=? where id=?", (paths[0], aid))
                # 加到二级相册时，顺手把它从一级相册的直接成员里摘掉，避免出现两个相册标签
                pid = int(cur[1] or 0) if cur else 0
                if pid and paths:
                    con.executemany("delete from album_items where album_id=? and path=?", [(pid, p) for p in paths])
                    pc = con.execute("select cover from albums where id=?", (pid,)).fetchone()
                    if pc and pc[0] in paths:
                        nxt = con.execute("select path from album_items where album_id=? limit 1", (pid,)).fetchone()
                        con.execute("update albums set cover=? where id=?", (nxt[0] if nxt else "", pid))
            else:
                con.executemany("delete from album_items where album_id=? and path=?",
                                [(aid, p) for p in paths])
                # 封面被移出就换一张，别留空壳
                cur = con.execute("select cover from albums where id=?", (aid,)).fetchone()
                if cur and cur[0] in paths:
                    nxt = con.execute("select path from album_items where album_id=? limit 1", (aid,)).fetchone()
                    con.execute("update albums set cover=? where id=?", (nxt[0] if nxt else "", aid))
            con.commit()
            return {"ok": True, "n": len(paths)}
        if a == "cover":
            p = str(d.get("path") or "")
            if p not in PATHSET:
                return {"ok": False, "error": "文件不在图库中"}
            con.execute("update albums set cover=? where id=?", (p, aid))
            con.commit()
            return {"ok": True}
        return {"ok": False, "error": "未知操作"}
    finally:
        con.close()


def album_purge(paths):
    """删图时把它从所有相册里摘掉，避免相册里出现空条目。"""
    if not paths:
        return
    try:
        con = db_conn()
        con.executemany("delete from album_items where path=?", [(p,) for p in paths])
        con.commit()
        con.close()
    except Exception:
        pass


def _jpeg_segments(data):
    """扫描文件里所有 JPEG 段（SOI..EOI），返回 (start, end) 列表。"""
    out = []
    i = 0
    n = len(data)
    while i < n - 3:
        i = data.find(b"\xff\xd8\xff", i)
        if i < 0:
            break
        j = data.find(b"\xff\xd9", i)
        if j < 0:
            break
        out.append((i, j + 2))
        i = j + 2
    return out


def arw_preview_bytes(path):
    """从索尼 ARW 里抽出内嵌 JPEG 预览（通常 1616x1080），不解析 RAW 本身。
    少数机型预览用算术编码 JPEG，Pillow 解不了，则退到能解的最大一段（多为 160x120 缩略图）。"""
    try:
        with open(path, "rb") as f:
            data = f.read()
    except Exception:
        return None
    segs = _jpeg_segments(data)
    if not segs:
        return None
    # 体积从大到小试，取第一段能被 Pillow 打开的
    for a, b in sorted(segs, key=lambda s: s[1] - s[0], reverse=True)[:8]:
        blob = data[a:b]
        if not blob.startswith(b"\xff\xd8"):
            continue
        try:
            Image.open(io.BytesIO(blob))
            return blob
        except Exception:
            continue
    return None


def _raw_orientation(path):
    """RAW 容器 IFD0 里的 Orientation（1–8）。内嵌 JPEG 段常被厂商剥掉 EXIF，
    但方向仍记在 ARW/TIFF 头里；读不到就当 1（不转）。"""
    try:
        d = _tiff_exif(path)
        return int((d.get("main") or {}).get(274) or 1)
    except Exception:
        return 1


def _orient_image(im, ori):
    """按给定 EXIF 方向把图摆正；图自带方向优先，没有再用 ori。"""
    try:
        ex = im.getexif()
        own = ex.get(274) if ex else None
        if own:
            return ImageOps.exif_transpose(im)
        if ori in (2, 3, 4, 5, 6, 7, 8):
            ex[274] = ori
            im.info["exif"] = ex.tobytes()
            return ImageOps.exif_transpose(im)
    except Exception:
        pass
    return im


def arw_preview(path):
    """RAW 快速预览：优先 rawpy.extract_thumb()——相机内嵌 JPEG 连同方向标记一起取出；
    拿不到再退回扫文件里的 JPEG 段，同时用 RAW 容器的 Orientation 补转一次。
    两条路最后都保证是「摆正后的像素」（竖拍就是竖图，跟缩略图同向）。"""
    if RAW_OK:
        try:
            with _raw_sem:
                with rawpy.imread(path) as r:
                    th = r.extract_thumb()
            if th.format == rawpy.ThumbFormat.JPEG:
                im = Image.open(io.BytesIO(th.data))
                im.load()
                im = _orient_image(im, _raw_orientation(path))
                return im.convert("RGB")
        except Exception:
            pass
    b = arw_preview_bytes(path)
    if not b:
        return None
    try:
        im = Image.open(io.BytesIO(b))
        im.load()
        im = _orient_image(im, _raw_orientation(path))
        return im.convert("RGB")
    except Exception:
        return None


_TONE_QS = (2, 10, 25, 50, 75, 90, 98)


def _mono_curve(xs, ys, n=256):
    """Fritsch-Carlson 单调三次插值，出 256 级 LUT：过锚点、不回头、端点外线性拖尾。"""
    xs = [float(v) for v in xs]
    ys = [float(v) for v in ys]
    k = len(xs)
    for i in range(1, k):
        if xs[i] <= xs[i - 1] + 1e-3:
            xs[i] = xs[i - 1] + 1e-3
    m = [(ys[i + 1] - ys[i]) / (xs[i + 1] - xs[i]) for i in range(k - 1)]
    c = [0.0] * k
    c[0] = m[0]
    c[-1] = m[-1]
    for i in range(1, k - 1):
        c[i] = 0.0 if m[i - 1] * m[i] <= 0 else (m[i - 1] + m[i]) / 2.0
    out = []
    for g in range(n):
        if g <= xs[0]:
            v = ys[0] + (g - xs[0]) * 0.8
        elif g >= xs[-1]:
            v = ys[-1] + (g - xs[-1]) * 0.9
        else:
            i = 0
            while i < k - 2 and g > xs[i + 1]:
                i += 1
            h = xs[i + 1] - xs[i]
            t = (g - xs[i]) / h
            t2 = t * t
            t3 = t2 * t
            v = ((2 * t3 - 3 * t2 + 1) * ys[i] + (t3 - 2 * t2 + t) * h * c[i]
                 + (-2 * t3 + 3 * t2) * ys[i + 1] + (t3 - t2) * h * c[i + 1])
        out.append(0 if v < 0 else (255 if v > 255 else int(round(v))))
    return out


def _tone_match(im, ref):
    """把真解码的 RAW 拉回相机内嵌 JPEG 的明暗。
    解码出来的比内嵌 JPEG 暗约 0.6 倍（mean 90 vs 149），直接顶上去会在「预览→原图」时亮度跳一下。
    取两张图亮度分位点做一条单调曲线，整幅过同一 LUT：色平衡沿用相机白平衡，不会偏色。"""
    import numpy as np
    w = 256
    h = max(1, int(round(w * im.size[1] / float(im.size[0]))))
    a = np.asarray(im.convert("RGB").resize((w, h), Image.BILINEAR), dtype=np.float32).mean(2)
    b = np.asarray(ref.convert("RGB").resize((w, w), Image.BILINEAR), dtype=np.float32).mean(2)
    lut = np.asarray(_mono_curve(np.percentile(a, _TONE_QS), np.percentile(b, _TONE_QS)),
                     dtype=np.uint8)
    return Image.fromarray(lut[np.asarray(im.convert("RGB"), dtype=np.uint8)])


def raw_image(path, half=True):
    """用 LibRaw(rawpy) 真正解码 RAW。half=True 出半尺寸（约 3000px，0.1 秒级）。
    注意：rawpy.postprocess 已按 EXIF 方向旋转好输出，不要再转一次。
    解完顺手按内嵌 JPEG 对一遍明暗，否则切到 1:1 时画面会明显变暗。"""
    if not RAW_OK:
        return None
    try:
        ref = None
        with _raw_sem:
            with rawpy.imread(path) as r:
                rgb = r.postprocess(half_size=bool(half), use_camera_wb=True,
                                    no_auto_bright=True, output_bps=8)
                try:
                    th = r.extract_thumb()
                    if th.format == rawpy.ThumbFormat.JPEG:
                        ref = Image.open(io.BytesIO(th.data))
                        ref.load()
                except Exception:
                    ref = None
        im = Image.fromarray(rgb)
        if ref is not None:
            try:
                im = _tone_match(im, ref)
            except Exception:
                pass
        return im
    except Exception:
        return None


def raw_image_bytes(path, full=False):
    """大图：全尺寸解码后落盘缓存，二次打开秒开。
    full=False 按长边 2600 缩（大图默认用这份，够全屏看）；
    full=True  按原图像素出（1:1 看细节用，单独一份缓存，不动默认那张）。"""
    cache = os.path.join(RAWCACHE, fid(path) + "_tone" + ("_full" if full else "") + ".jpg")
    # 旧版缓存是未对色调的暗版，名字不同了就地清掉，不留双份
    if not full:
        for _old in (os.path.join(RAWCACHE, fid(path) + ".jpg"),
                     os.path.join(RAWCACHE, fid(path) + "_full.jpg")):
            try:
                if os.path.exists(_old):
                    os.remove(_old)
            except Exception:
                pass
    if os.path.exists(cache):
        try:
            with open(cache, "rb") as f:
                return f.read()
        except Exception:
            pass
    im = raw_image(path, half=False)
    if im is None:
        return None
    try:
        if not full:
            im = ImageOps.contain(im, (RAW_FULL_MAX, RAW_FULL_MAX))
        os.makedirs(RAWCACHE, exist_ok=True)
        tmp = "%s.%d.tmp" % (cache, threading.get_ident())
        im.save(tmp, "JPEG", quality=90)
        os.replace(tmp, cache)
    except Exception:
        pass
    try:
        with open(cache, "rb") as f:
            return f.read()
    except Exception:
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=90)
        return buf.getvalue()


def is_heif_file(path):
    """有些 iPhone 导出的 “.JPG” 其实是 HEIC 容器（ftypheic），浏览器和 PIL 都按扩展名放行会直接解不开。
    读前 12 字节认一下真正的品牌。"""
    try:
        with open(path, "rb") as f:
            h = f.read(12)
        return (len(h) >= 12 and h[4:8] == b"ftyp"
                and h[8:12] in (b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1", b"heim", b"heis"))
    except Exception:
        return False


def preview_bytes(path):
    """大图“能立刻显示”的预览。RAW 取内嵌 JPEG（1616×1080，几十毫秒，不做 demosaic），
    HEIC 转码后缩到长边 2200；两者都落盘缓存，第二次以后直接读文件。
    普通格式不在这里处理，直接给原图字节（浏览器本来就秒开）。"""
    ext = os.path.splitext(path)[1].lower()
    slow = ext in RAW_EXTS or ext in (".heic", ".heif") or is_heif_file(path)
    if not slow:
        try:
            with open(path, "rb") as f:
                return f.read(), mimetypes.guess_type(path)[0] or "image/jpeg"
        except Exception:
            return None
    cache = os.path.join(PREVIEWS, fid(path) + "_v" + PREVIEW_VER + ".jpg")
    if os.path.exists(cache):
        try:
            with open(cache, "rb") as f:
                return f.read(), "image/jpeg"      # 命中缓存：2ms
        except Exception:
            pass
    im = None
    with _prev_sem:
        if ext in RAW_EXTS:
            im = arw_preview(path)                 # 内嵌预览，已按 EXIF 摆正
            if im is None:
                im = raw_image(path, half=False)   # CR3 等没有标准 JPEG 段时才真解码
        else:
            try:
                im = Image.open(path)
                im = ImageOps.exif_transpose(im).convert("RGB")
            except Exception:
                return None
    if im is None:
        return None
    try:
        # 只缩不放：Pillow 13 的 ImageOps.contain 会把小图放大，内嵌预览本来就只有 1616 宽
        if max(im.size) > PREVIEW_MAX:
            im = im.copy()
            im.thumbnail((PREVIEW_MAX, PREVIEW_MAX), Image.LANCZOS)
    except Exception:
        pass
    try:
        os.makedirs(PREVIEWS, exist_ok=True)
        tmp = "%s.%d.tmp" % (cache, threading.get_ident())
        im.save(tmp, "JPEG", quality=88)
        os.replace(tmp, cache)
    except Exception:
        pass
    try:
        with open(cache, "rb") as f:
            return f.read(), "image/jpeg"
    except Exception:
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=88)
        return buf.getvalue(), "image/jpeg"


def make_thumb(path):
    os.makedirs(THUMBS, exist_ok=True)
    tp = os.path.join(THUMBS, fid(path) + ".jpg")
    if os.path.exists(tp):
        # 旧规格的长截图缩略图被 560 长边压成 6~100px 宽的一条，字全糊了：这种旧图重做，其余直接命中
        try:
            with Image.open(tp) as _t:
                _tw, _th = _t.size
            if not (_th == 560 and _tw < 200):
                return tp
        except Exception:
            return tp
    ext = os.path.splitext(path)[1].lower()
    if ext in VIDEO_EXT:
        return video_thumb(path)
    try:
        if ext in RAW_EXTS:
            im = raw_image(path, half=True) or arw_preview(path)
            if im is None:
                im = Image.new("RGB", (560, 420), (38, 42, 50))
                ImageDraw.Draw(im).text((250, 200), "RAW", fill=(180, 190, 210))
        elif ext == ".gif":
            im = Image.open(path)
            im.seek(0)
            im = ImageOps.exif_transpose(im).convert("RGB")
        else:
            im = Image.open(path)
            try:
                # JPEG 先让解码器按 1/2、1/4 缩放直出（DCT draft），几十 MP 的写真出小图快几倍；
                # 长截图不 draft：按长边缩会把宽度也压到 1/8，后面再想保宽度已经没细节了
                if im.format in ("JPEG", "MPO") and not (im.size[1] > im.size[0] * 2.8):
                    im.draft("RGB", (1120, 1120))
            except Exception:
                pass
            im = ImageOps.exif_transpose(im).convert("RGB")
        w0, h0 = im.size
        if h0 > w0 * 2.8:
            # 长截图 / 长条：不能按 560 长边等比缩（宽度会只剩几像素，瀑布流里字糊成一片）。
            # 改为优先保宽度（最多 560px，够在 180~300px 的栏宽里看清字），高度封顶 16000px 防解码爆内存。
            im.thumbnail((560, 16000), Image.LANCZOS)
        else:
            im = ImageOps.contain(im, (560, 560))
        tmp = "%s.%d.tmp" % (tp, threading.get_ident())
        im.save(tmp, "JPEG", quality=80)
        os.replace(tmp, tp)
    except Exception:
        im = Image.new("RGB", (560, 420), (190, 190, 190))
        tmp = "%s.%d.tmp" % (tp, threading.get_ident())
        im.save(tmp, "JPEG", quality=60)
        os.replace(tmp, tp)
    return tp


_small_inflight = {}
_small_lock = threading.Lock()


_large_inflight = {}
_large_lock = threading.Lock()


def large_thumb(path, w):
    """大卡片（网格缩放 360~720px）按需取大缩略图，落盘缓存，不影响 560 主缩略图。
    从原图按目标边长生成，避免把 560 小图硬放大后发糊；视频直接用首帧缩略图。"""
    w = max(600, min(1200, int(w or 0)))
    base = make_thumb(path)
    ext = os.path.splitext(path)[1].lower()
    if ext in VIDEO_EXT:
        return base
    os.makedirs(SMALLTHUMBS, exist_ok=True)
    tp = os.path.join(SMALLTHUMBS, fid(path) + "_L" + str(w) + ".jpg")
    try:
        if os.path.exists(tp) and os.path.getmtime(tp) >= os.path.getmtime(base):
            return tp
    except OSError:
        pass
    key = ("L", fid(path), w)
    with _large_lock:
        ev = _large_inflight.get(key)
        owner = ev is None
        if owner:
            ev = threading.Event()
            _large_inflight[key] = ev
    if not owner:
        ev.wait(15)
        return tp if os.path.exists(tp) else base
    ok = False
    try:
        if ext in RAW_EXTS:
            im = raw_image(path, half=True) or arw_preview(path)
        elif ext == ".gif":
            im = Image.open(path)
            im.seek(0)
            im = ImageOps.exif_transpose(im).convert("RGB")
        else:
            im = Image.open(path)
            try:
                if im.format in ("JPEG", "MPO") and not (im.size[1] > im.size[0] * 2.8):
                    im.draft("RGB", (w * 2, w * 2))
            except Exception:
                pass
            im = ImageOps.exif_transpose(im).convert("RGB")
        if im is not None:
            w0, h0 = im.size
            if h0 > w0 * 2.8:
                im.thumbnail((w, 16000), Image.LANCZOS)
            else:
                im = ImageOps.contain(im, (w, w))
            tmp = "%s.%d.tmp" % (tp, threading.get_ident())
            im.save(tmp, "JPEG", quality=82)
            os.replace(tmp, tp)
            ok = True
    except Exception:
        ok = False
    finally:
        with _large_lock:
            if _large_inflight.get(key) is ev:
                _large_inflight.pop(key, None)
            ev.set()
    return tp if ok and os.path.exists(tp) else base


def small_thumb(path, w):
    """按小格子宽度再缩一档（从已落盘的 560 主缩略图缩，不动主缓存）。
    小格子（160px 档）解码 320px 比 560px 少约 3/4 像素，滚动/搜索刷新时不再一帧解十几张大图。"""
    if w > 560:
        return large_thumb(path, w)
    if w >= 560 or w < 160:
        return make_thumb(path)
    base = make_thumb(path)
    os.makedirs(SMALLTHUMBS, exist_ok=True)
    tp = os.path.join(SMALLTHUMBS, fid(path) + "_" + str(w) + ".jpg")
    if os.path.exists(tp):
        try:
            # 小图是从主缩略图缩出来的：主图重建过（如 HDR 缩略图升级）后旧小图必须跟着作废，
            # 否则墙上看到的还是旧颜色，点开视频却是新颜色。
            if os.path.getmtime(tp) >= os.path.getmtime(base):
                return tp
        except OSError:
            pass
    key = tp
    with _small_lock:
        ev = _small_inflight.get(key)
        owner = ev is None
        if owner:
            ev = threading.Event()
            _small_inflight[key] = ev
    if not owner:
        ev.wait(5)
        return tp if os.path.exists(tp) else base
    try:
        im = Image.open(base)
        im = im.convert("RGB")
        bw, bh = im.size
        if bh > bw * 2.8:
            # 长截图的小图也按宽度缩，不能按长边缩回几像素宽
            if bw > w:
                im = im.resize((w, max(1, int(round(w * bh / bw)))), Image.BICUBIC)
        else:
            im.thumbnail((w, w), Image.BICUBIC)
        tmp = "%s.%d.tmp" % (tp, threading.get_ident())
        im.save(tmp, "JPEG", quality=78)
        os.replace(tmp, tp)
    except Exception:
        try:
            if os.path.exists(tp):
                os.remove(tp)
        except Exception:
            pass
        return base
    finally:
        with _small_lock:
            if _small_inflight.get(key) is ev:
                _small_inflight.pop(key, None)
            ev.set()
    return tp


def gif_thumb_path(path):
    os.makedirs(GIFTHUMBS, exist_ok=True)
    # 动图缩略用 WebP：同样的“限尺寸/限帧”下体积只有 GIF 的 1/4 左右（实测 490 个 961MB → 全库 1,113 个约 200MB）
    return os.path.join(GIFTHUMBS, fid(path) + ".webp")


WEBP_MIME = "image/webp"


_gif_build = set()
_gif_build_lock = threading.Lock()


def build_gif_thumb(path, max_side=320, max_frames=40, max_ms=4000, quality=55):
    """GIF/动图的“能播的缩略图”：限长边 + 只取开头几秒（≤40 帧 / ≤4s）、原速播放。
    原库里 20–30MB 的 GIF 有上千帧（实测 1314 帧 / 55 秒），直接给浏览器会把上千帧
    全解码进内存（1GB 级）。抽帧会让动画变卡或变速，所以改成“只播开头一段”，
    循环起来看着就是一段正常动画。
    输出用动图 WebP（WebView2 原生支持），同参数下体积约 GIF 的四分之一：
    320 长边 / 40 帧 / q55 实测平均 185KB，全库 1,113 个约 200MB（原来 490 个就 961MB）。
    注：前端悬停时会在它之后换成原图（完整帧），这里只负责“马上有动画”的首屏。"""
    dst = gif_thumb_path(path)
    if os.path.exists(dst):
        return dst
    im = Image.open(path)
    n = int(getattr(im, "n_frames", 1) or 1)
    frames, durs, acc = [], [], 0
    for i in range(n):
        if len(frames) >= max_frames or acc >= max_ms:
            break
        try:
            im.seek(i)
            fr = im.convert("RGB")
            fr.thumbnail((max_side, max_side), Image.LANCZOS)
            d = int(im.info.get("duration", 80) or 80)
            d = max(20, min(d, 500))
            frames.append(fr)
            durs.append(d)
            acc += d
        except Exception:
            continue
    if not frames:
        return None
    tmp = "%s.%d.tmp" % (dst, threading.get_ident())
    if len(frames) == 1:
        frames[0].save(tmp, "WEBP", quality=quality, method=4)
    else:
        frames[0].save(tmp, "WEBP", save_all=True, append_images=frames[1:], duration=durs,
                       loop=0, quality=quality, method=4, allow_mixed=True)
    os.replace(tmp, dst)
    return dst


def gif_thumb_bg(path):
    """后台生成：第一次悬停先给原图（马上能播），生成好了第二次就换成小的"""
    with _gif_build_lock:
        if path in _gif_build:
            return
        _gif_build.add(path)

    def run():
        try:
            build_gif_thumb(path)
        except Exception:
            pass
        finally:
            with _gif_build_lock:
                _gif_build.discard(path)

    threading.Thread(target=run, daemon=True).start()


def _thumb_ver_file():
    return os.path.join(THUMBS, ".ver")


def ensure_thumb_version():
    """缩略图规格版本变化时自动作废旧图，避免新旧混用；用户不需要手动清缓存。"""
    os.makedirs(THUMBS, exist_ok=True)
    vp = _thumb_ver_file()
    old = ""
    try:
        with open(vp, "r", encoding="utf-8") as f:
            old = f.read().strip()
    except Exception:
        pass
    if old == THUMB_VER:
        return 0
    has_jpg = any(fn.lower().endswith(".jpg") for fn in os.listdir(THUMBS))
    if not old and has_jpg:
        # 老缓存没有版本戳：直接认领，不浪费一次全量重建
        try:
            with open(vp, "w", encoding="utf-8") as f:
                f.write(THUMB_VER)
        except Exception:
            pass
        return 0
    # 2 -> 3 只改了视频缩略图的 HDR 色调映射：只清视频的，图片缩略图接着用
    if old == "2" and THUMB_VER == "3":
        n = 0
        for p in list(FILES):
            if os.path.splitext(p)[1].lower() not in VIDEO_EXT:
                continue
            fp = os.path.join(THUMBS, fid(p) + ".jpg")
            try:
                if os.path.exists(fp):
                    os.remove(fp)
                    n += 1
            except Exception:
                pass
        try:
            with open(vp, "w", encoding="utf-8") as f:
                f.write(THUMB_VER)
        except Exception:
            pass
        if n:
            print("THUMBS video invalidated:", n, flush=True)
        return n
    n = 0
    for fn in os.listdir(THUMBS):
        if fn.lower().endswith(".jpg"):
            try:
                os.remove(os.path.join(THUMBS, fn))
                n += 1
            except Exception:
                pass
    try:
        with open(vp, "w", encoding="utf-8") as f:
            f.write(THUMB_VER)
    except Exception:
        pass
    if n:
        print("THUMBS invalidated:", n, flush=True)
    return n


def thumb_stats():
    cached = 0
    try:
        cached = sum(1 for fn in os.listdir(THUMBS) if fn.lower().endswith(".jpg"))
    except Exception:
        pass
    st = dict(_thumb_state)
    st["cached"] = cached
    st["files"] = len(FILES)
    st["ver"] = THUMB_VER
    if st.get("t0"):
        st["elapsed"] = round(time.time() - st["t0"], 1)
    st.pop("t0", None)
    return st


def _low_priority_thread():
    """后台缩略图线程降到「低于正常」：补齐旧图时不跟界面滚动抢 CPU。"""
    try:
        if os.name == "nt":
            import ctypes
            ctypes.windll.kernel32.SetThreadPriority(ctypes.windll.kernel32.GetCurrentThread(), -1)
    except Exception:
        pass


THUMB_WORKERS = 3         # 缩略图并行线程数：实测 60 张 4.87s → 2.23s（2.2×）；4 线程 1.57s，但会跟界面抢 CPU


def _thumb_worker(gen):
    files = list(FILES)
    _thumb_state.update({"running": True, "gen": gen, "done": 0, "total": len(files),
                         "failed": 0, "stage": "working", "t0": time.time()})

    def bump(failed=False):
        with _thumb_lock:
            if failed:
                _thumb_state["failed"] = _thumb_state.get("failed", 0) + 1
            _thumb_state["done"] = _thumb_state.get("done", 0) + 1

    def run_part(part):
        _low_priority_thread()
        for p in part:
            if gen != _lib_gen[0]:
                return      # 已换库，交给新任务；别把旧库进度写进当前状态
            tp = os.path.join(THUMBS, fid(p) + ".jpg")
            if os.path.exists(tp):
                bump()
                continue
            # 用户正在看/点的时候让路，别抢 CPU（几条线程一起停，一起等）
            while time.time() - _LAST_ACT[0] < 1.2:
                if gen != _lib_gen[0]:
                    return
                time.sleep(0.4)
            try:
                make_thumb(p)
                bump()
            except Exception:
                bump(failed=True)

    n = max(1, min(THUMB_WORKERS, len(files) or 1))
    threads = [threading.Thread(target=run_part, args=(files[i::n],), daemon=True)
               for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    with _thumb_lock:
        if gen == _lib_gen[0]:
            _thumb_state["running"] = False
            _thumb_state["stage"] = "done"


def start_thumb_worker():
    gen = _lib_gen[0]
    with _thumb_lock:
        if _thumb_state["running"] and _thumb_state.get("gen") == gen:
            return thumb_stats()
        _thumb_state["running"] = True
    threading.Thread(target=_thumb_worker, args=(gen,), daemon=True).start()
    return thumb_stats()


def rebuild_thumbs():
    """清空当前版本缩略图并后台重建（界面上的「重建缩略图」）。"""
    for d in (THUMBS, SMALLTHUMBS):
        try:
            os.makedirs(d, exist_ok=True)
            for fn in os.listdir(d):
                if fn.lower().endswith(".jpg"):
                    try:
                        os.remove(os.path.join(d, fn))
                    except Exception:
                        pass
        except Exception:
            pass
    try:
        with open(_thumb_ver_file(), "w", encoding="utf-8") as f:
            f.write(THUMB_VER)
    except Exception:
        pass
    return start_thumb_worker()


# ---------- 孤儿缓存：图已经删了/挪了，缓存还留在盘上白占空间 ----------
# 各类缓存的名字都是「路径哈希」开头（thumbs/<id>.jpg、previews/<id>_v2.jpg、gifthumbs/<id>.webp、
# vidcache/<id>.mp4、rawcache/<id>_tone*.jpg）。文件一删，id 就对不上任何一张现存图片了。
# 这里拿「当前库里所有 id」当白名单反查，只删对不上的；顺手把 dims / origdims / devices / videometa
# 里同样对不上的键一起清掉。
_CACHE_DIRS = (("缩略图", THUMBS), ("小缩略图", SMALLTHUMBS), ("大图预览", PREVIEWS), ("GIF 动图", GIFTHUMBS),
               ("视频预览", VIDCACHE), ("RAW 解码", RAWCACHE))
_CACHE_ID_RE = re.compile(r"^([0-9a-f]{16})")
_CACHE_TMP_KEEP = 600.0     # 临时文件超过 10 分钟还在，就算写一半留下的残留


def _cache_orphan_names(d, ids, now):
    """某一类缓存目录里「对不上现存图片」的文件名列表（含大小）。"""
    out = []
    try:
        names = os.listdir(d)
    except Exception:
        return out
    for name in names:
        p = os.path.join(d, name)
        try:
            if not os.path.isfile(p):
                continue
        except Exception:
            continue
        if name == ".ver":
            continue
        m = _CACHE_ID_RE.match(name)
        orphan = False
        if m:
            orphan = m.group(1) not in ids
        elif name.endswith((".tmp", ".err")) or ".pending." in name:
            try:
                orphan = (now - os.path.getmtime(p)) > _CACHE_TMP_KEEP
            except Exception:
                orphan = False
        if not orphan:
            continue
        try:
            sz = os.path.getsize(p)
        except Exception:
            sz = 0
        out.append((p, name, sz))
    return out


def _json_orphans(ids):
    """dims / origdims / devices / videometa 里对不上现存图片的键数。"""
    n = 0
    for d in (_dims, _origd, _devs, _VMETA):
        try:
            n += sum(1 for k in list(d.keys()) if k not in ids)
        except Exception:
            pass
    return n


def cache_orphan_stat():
    """只看不删：各类孤儿缓存有多少个、占多大。"""
    ids = set(IDMAP)
    now = time.time()
    rows, total_n, total_b = [], 0, 0
    for label, d in _CACHE_DIRS:
        items = _cache_orphan_names(d, ids, now)
        if not items:
            continue
        n = len(items)
        b = sum(sz for _p, _nm, sz in items)
        rows.append({"name": label, "n": n, "bytes": b})
        total_n += n
        total_b += b
    return {"ok": True, "files": total_n, "bytes": total_b, "dirs": rows,
            "json": _json_orphans(ids), "total": len(ids)}


def cache_clean_orphans():
    """真删：清掉对不上现存图片的缓存文件，并修剪四份 JSON 缓存里的孤儿键。"""
    ids = set(IDMAP)
    now = time.time()
    rows, removed, freed = [], 0, 0
    for label, d in _CACHE_DIRS:
        n = b = 0
        for p, _name, sz in _cache_orphan_names(d, ids, now):
            try:
                os.remove(p)
                n += 1
                b += sz
            except Exception:
                pass
        if n:
            rows.append({"name": label, "n": n, "bytes": b})
            removed += n
            freed += b
    pruned = 0
    try:
        with _dims_lock:
            for k in [k for k in _dims if k not in ids]:
                _dims.pop(k, None)
                pruned += 1
        save_dims()
    except Exception:
        pass
    try:
        for k in [k for k in _origd if k not in ids]:
            _origd.pop(k, None)
            pruned += 1
        save_origd()
    except Exception:
        pass
    try:
        with _devs_lock:
            for k in [k for k in _devs if k not in ids]:
                _devs.pop(k, None)
                pruned += 1
        save_devs()
    except Exception:
        pass
    try:
        for k in [k for k in _VMETA if k not in ids]:
            _VMETA.pop(k, None)
            pruned += 1
        save_videometa()
    except Exception:
        pass
    if removed:
        _invalidate_files()      # 缩略图被清，下一次 /api/files 让页面按新缓存重取
    return {"ok": True, "files": removed, "bytes": freed, "json": pruned, "dirs": rows}


# ---------- 文件夹树：按库里的真实目录给导航用 ----------
def build_tree(scope="all"):
    """返回以库根为根的目录树，count 为该目录下（含子目录）的图片数。"""
    files, root = snapshot()
    top_of = {"photos": PHOTO_TOPS, "assets": ("03_网络素材",)}.get(scope)
    root_node = {"name": os.path.basename(os.path.normpath(root)) or root,
                 "path": "", "count": 0, "children": []}
    index = {"": root_node}
    for p in files:
        rel = os.path.relpath(p, root)
        parts = rel.split(os.sep)
        if top_of and (parts[0] not in top_of or len(parts) < 2):
            continue
        cur, parent = "", root_node
        root_node["count"] += 1
        for part in parts[:-1]:            # 只建目录层，文件名不进来
            cur = (cur + "/" + part) if cur else part
            node = index.get(cur)
            if node is None:
                node = {"name": part, "path": cur, "count": 0, "children": []}
                index[cur] = node
                parent["children"].append(node)
            node["count"] += 1
            parent = node

    def sort_node(n):
        # 年份 / 年月目录（照片、视频下的 2026、2026-12 等）从新到旧排；其它目录仍按名称正序
        def key(c):
            nm = c["name"]
            m = re.match(r"^(\d{4})(?:[-_](\d{1,2}))?$", nm)
            if m:
                return (0, -int(m.group(1)), -int(m.group(2) or 0), nm)
            return (1, nm)
        n["children"].sort(key=key)
        for c in n["children"]:
            sort_node(c)

    sort_node(root_node)
    return root_node


# ---------- EXIF ----------
_EXIF_CACHE = {}
_EXIF_TAGS = {271: "make", 272: "model", 36867: "shot", 306: "shot",
              33434: "exposure", 33437: "fnumber", 34855: "iso", 34867: "iso",
              37386: "focal", 42036: "lens"}


def _fmt_shot(v):
    s = str(v or "").strip()
    if len(s) >= 10 and s[4:5] == ":" and s[7:8] == ":":
        s = s[:4] + "-" + s[5:7] + "-" + s[8:]
    # 保留到秒：同一天内照片/视频要按真实拍摄时刻排序，不能只到分钟
    return s[:19]


def _exif_dict(im):
    """读主 IFD 与 Exif/GPS 子 IFD —— 曝光、光圈、ISO、焦距都在子 IFD 里。"""
    d = {}
    try:
        e = im.getexif()
    except Exception:
        return d
    for tag, key in _EXIF_TAGS.items():
        try:
            v = e.get(tag)
        except Exception:
            v = None
        if v not in (None, ""):
            d[key] = v
    for ptr in (0x8769, 0x8825):
        try:
            sub = e.get_ifd(ptr)
        except Exception:
            sub = None
        if not sub:
            continue
        for tag, key in _EXIF_TAGS.items():
            if key in d:
                continue
            try:
                v = sub.get(tag)
            except Exception:
                v = None
            if v not in (None, ""):
                d[key] = v
    return d


def _tiff_exif(path):
    """直接从 TIFF/RAW 容器读 EXIF：ARW / CR2 / NEF / DNG 本质都是 TIFF 结构。
    内嵌 JPEG 预览往往被厂商剥掉了 EXIF，所以 RAW 必须走这条路。"""
    try:
        with open(path, "rb") as f:
            head = f.read(8)
            if len(head) < 8 or head[:2] not in (b"II", b"MM"):
                return {}
            endian = "<" if head[:2] == b"II" else ">"
            if struct.unpack(endian + "H", head[2:4])[0] != 42:
                return {}
            first = struct.unpack(endian + "I", head[4:8])[0]

            def read_value(typ, cnt, val):
                size = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 7: 1, 9: 4, 10: 8}.get(typ, 1)
                total = size * cnt
                if total <= 4:
                    buf = val[:total]
                else:
                    f.seek(struct.unpack(endian + "I", val)[0])
                    buf = f.read(total)

                def one(off):
                    if typ == 3:
                        return struct.unpack(endian + "H", buf[off:off + 2])[0]
                    if typ == 4:
                        return struct.unpack(endian + "I", buf[off:off + 4])[0]
                    if typ == 5:
                        a, b = struct.unpack(endian + "II", buf[off:off + 8])
                        return (a / b) if b else 0.0
                    if typ == 9:
                        return struct.unpack(endian + "i", buf[off:off + 4])[0]
                    if typ == 10:                      # SRATIONAL：曝光补偿是负数就靠它
                        a, b = struct.unpack(endian + "ii", buf[off:off + 8])
                        return (a / b) if b else 0.0
                    return None

                if typ == 2:
                    return buf.split(b"\x00")[0].decode("utf-8", "ignore").strip()
                # GPS 经纬度是 3 个 RATIONAL，多值时给元组；单值仍旧给标量
                if cnt <= 1:
                    return one(0)
                return tuple(one(i * size) for i in range(cnt))

            def read_ifd(offset, want):
                f.seek(offset)
                raw = f.read(2)
                if len(raw) < 2:
                    return {}, {}
                n = struct.unpack(endian + "H", raw)[0]
                data = f.read(n * 12)
                found, ptrs = {}, {}
                for i in range(n):
                    e = data[i * 12:(i + 1) * 12]
                    if len(e) < 12:
                        break
                    tag, typ, cnt = struct.unpack(endian + "HHI", e[:8])
                    val = e[8:12]
                    if tag in (0x8769, 0x8825):
                        ptrs[tag] = struct.unpack(endian + "I", val)[0]
                    elif tag == 330:          # SubIFDs：RAW 的原图宽高藏在这层（IFD0 里没有）
                        if cnt <= 1:
                            subs = [struct.unpack(endian + "I", val)[0]]
                        else:
                            f.seek(struct.unpack(endian + "I", val)[0])
                            raw_subs = f.read(4 * cnt)
                            subs = list(struct.unpack(endian + "I" * cnt, raw_subs))
                        ptrs.setdefault(330, []).extend(subs)
                    elif tag in want:
                        found[tag] = read_value(typ, cnt, val)
                return found, ptrs

            main, ptrs = read_ifd(first, _TIFF_MAIN)
            exif, gps = {}, {}
            if 0x8769 in ptrs:
                exif, _ = read_ifd(ptrs[0x8769], _TIFF_EXIF)
            if 0x8825 in ptrs:
                gps, _ = read_ifd(ptrs[0x8825], _TIFF_GPS)
            out = {}
            out.update(main)
            # 尺寸：IFD0 里没有就下钻 SubIFD（索尼 ARW 就是这样），取面积最大的那层当原图
            if not (out.get(256) and out.get(257)):
                best = None
                for so in (ptrs.get(330) or []):
                    v2, _ = read_ifd(so, {256, 257})
                    w, h = v2.get(256), v2.get(257)
                    if not w or not h or not (64 <= w <= 40000 and 64 <= h <= 40000):
                        continue
                    if best is None or w * h > best[0]:
                        best = (w * h, w, h)
                if best:
                    out[256], out[257] = best[1], best[2]
                    main[256], main[257] = best[1], best[2]
            return {"main": main, "exif": exif, "gps": gps}
    except Exception:
        return {}


def _tiff_exif_dict(path):
    d = _tiff_exif(path)
    if not d:
        return {}
    main, exif, gps = d.get("main") or {}, d.get("exif") or {}, d.get("gps") or {}
    m = dict(main)
    m.update({k: v for k, v in exif.items() if k not in m})
    g = {}
    if 271 in m:
        g["make"] = m[271]
    if 272 in m:
        g["model"] = m[272]
    # TIFF 头里的 ImageWidth / ImageLength 就是原图尺寸：没装 rawpy 的打包版靠它补「尺寸」
    if m.get(256) and m.get(257):
        g["w"], g["h"] = m[256], m[257]
    if m.get(274):
        g["ori"] = m[274]
    if 36867 in m:
        g["shot"] = m[36867]
    elif 306 in m:
        g["shot"] = m[306]
    for tag, key in ((33434, "exposure"), (33437, "fnumber"), (37386, "focal"),
                     (42036, "lens")):
        if tag in m:
            g[key] = m[tag]
    for tag in (34855, 34867):
        if tag in m:
            g["iso"] = m[tag]
    g["gps"] = _gps_text(gps)
    g["mode"] = _mode_text(exif)
    g["extra"] = _extra_rows(main, exif, gps)
    return g


def _apply_exif(g, info):
    if not g:
        return
    make = str(g.get("make") or "").strip()
    model = str(g.get("model") or "").strip()
    if make and model and not model.lower().startswith(make.lower()):
        info["camera"] = make + " " + model
    else:
        info["camera"] = model or make
    info["shot"] = _fmt_shot(g.get("shot"))
    info["lens"] = str(g.get("lens") or "").strip()
    try:
        v = float(g.get("exposure"))
        info["shutter"] = ("1/%d s" % int(round(1 / v))) if 0 < v < 1 else ("%g s" % v)
    except Exception:
        pass
    try:
        v = float(g.get("fnumber"))
        info["aperture"] = "f/%.1f" % v
    except Exception:
        pass
    iso = g.get("iso")
    if iso:
        try:
            info["iso"] = str(int(float(iso)))
        except Exception:
            info["iso"] = str(iso)
    try:
        info["focal"] = "%.0f mm" % float(g.get("focal"))
    except Exception:
        pass


# ---------- GPS / 拍摄模式 / 其余 EXIF ----------
# 信息栏只放常用几行；其余字段全进「拍摄模式」后面那颗 i，点开才看，免得一屏塞满。
_TIFF_MAIN = {256, 257, 271, 272, 274, 296, 305, 315, 270, 282, 283, 306, 51220}
_TIFF_EXIF = {36867, 36868, 33434, 33437, 34855, 34867, 37386, 42036,
              0x9204, 0x9207, 0x9208, 0x9209, 0x8822, 0xA402, 0xA403, 0xA405,
              0xA001, 0x0128, 0xA406, 0xA408, 0xA409, 0xA40A, 0xA434}
_TIFF_GPS = {1, 2, 3, 4, 5, 6, 7, 12, 13, 17, 29, 31}

_METER_LBL = {0: "未知测光", 1: "平均测光", 2: "中央重点", 3: "点测光",
              4: "多点测光", 5: "多区评价", 6: "局部测光", 255: "其他测光"}
_FLASH_LBL = {0x00: "未闪光", 0x01: "闪光", 0x05: "闪光·未见回光", 0x07: "闪光·见回光",
              0x08: "强制闪光", 0x09: "强制闪光", 0x0d: "强制闪光·未见回光",
              0x0f: "强制闪光·见回光", 0x10: "关闭闪光", 0x14: "关闭闪光·未见回光",
              0x18: "未闪光", 0x19: "闪光", 0x1d: "闪光·未见回光", 0x1f: "闪光·见回光",
              0x20: "关闭闪光", 0x41: "闪光·红眼", 0x45: "闪光·红眼", 0x47: "闪光·红眼",
              0x49: "强制闪光·红眼", 0x4d: "强制闪光·红眼", 0x4f: "强制闪光·红眼",
              0x50: "关闭闪光", 0x58: "未闪光", 0x59: "闪光"}
_WB_LBL = {0: "自动白平衡", 1: "手动白平衡"}
_PROG_LBL = {0: "未定义", 1: "手动", 2: "程序自动", 3: "光圈优先", 4: "快门优先",
             5: "景深优先", 6: "运动", 7: "人像", 8: "风景", 9: "夜景"}
_EXPMODE_LBL = {0: "自动曝光", 1: "手动曝光", 2: "自动包围"}
_LIGHT_LBL = {0: "未知光源", 1: "日光", 2: "荧光灯", 3: "钨丝灯", 4: "闪光灯", 9: "晴天",
              10: "阴天", 11: "阴影", 12: "日光荧光灯", 13: "白炽灯", 14: "暖白荧光灯",
              15: "冷白荧光灯", 17: "标准光 A", 18: "标准光 B", 19: "标准光 C",
              20: "D55", 21: "D65", 22: "D75", 23: "D50", 24: "影棚钨丝", 255: "其他光源"}
_COLOR_LBL = {1: "sRGB", 2: "Adobe RGB", 65535: "未校准"}
_RESU_LBL = {1: "无单位", 2: "英寸", 3: "厘米"}
_TONE_LBL = {0: "标准", 1: "低", 2: "高"}
_SCENE_LBL = {0: "标准", 1: "风景", 2: "人像", 3: "夜景"}
_ORI_LBL = {1: "正常", 2: "水平镜像", 3: "旋转 180°", 4: "垂直镜像",
            5: "顺时针 90°+镜像", 6: "顺时针 90°", 7: "逆时针 90°+镜像", 8: "逆时针 90°"}
_YCBCR_LBL = {1: "居中", 2: "共址"}
_GPSSPEED_LBL = {"K": "公里/小时", "M": "英里/小时", "N": "节"}
_ENUM_TAGS = {0x0213: _YCBCR_LBL, 0x0128: _RESU_LBL, 0x0112: _ORI_LBL, 0x8822: _PROG_LBL,
              0xA001: _COLOR_LBL, 0xA402: _EXPMODE_LBL, 0xA403: _WB_LBL,
              0x9208: _LIGHT_LBL, 0x9207: _METER_LBL, 0x9209: _FLASH_LBL,
              0xA406: _SCENE_LBL, 0xA408: _TONE_LBL, 0xA409: _TONE_LBL, 0xA40A: _TONE_LBL}

# 已经显示在主信息栏里的字段（尺寸/拍摄/相机/镜头/曝光/模式/GPS），i 里不再重复
_SKIP_MAIN = {0x8769, 0x8825, 0x927C, 37500, 50341, 37121, 256, 257, 271, 272, 274, 306}
_SKIP_EXIF = {36867, 36868, 33434, 33437, 34855, 34867, 37386, 42036, 40962, 40963,
              0x9201, 0x9202,
              0xA002, 0xA003, 0x9204, 0x9207, 0x9209, 0xA403,
              37500, 0x927C, 40965, 0xA005, 37121}
_SKIP_GPS = {1, 2, 3, 4, 5, 6, 7, 16, 17, 29}

_EXTRA_LABELS = {
    "Orientation": "方向", "Software": "软件", "DateTimeDigitized": "数字化时间",
    "DateTime": "修改时间", "Artist": "作者", "Copyright": "版权",
    "ImageDescription": "图像描述", "XResolution": "横向分辨率", "YResolution": "纵向分辨率",
    "ResolutionUnit": "分辨率单位", "YCbCrPositioning": "色度位置", "WhitePoint": "白点",
    "PrimaryChromaticities": "原色坐标", "YCbCrCoefficients": "色度系数",
    "ReferenceBlackWhite": "黑白参考", "ExifVersion": "EXIF 版本",
    "FlashpixVersion": "FlashPix 版本", "FlashPixVersion": "FlashPix 版本",
    "ColorSpace": "色彩空间", "ExposureProgram": "拍摄程序", "ExposureMode": "曝光模式",
    "LightSource": "光源", "FocalLengthIn35mmFilm": "35mm 等效焦距",
    "DigitalZoomRatio": "数字变焦", "SubjectLocation": "主体位置",
    "BrightnessValue": "亮度值", "MaxApertureValue": "最大光圈",
    "ShutterSpeedValue": "快门速度(APEX)", "ApertureValue": "光圈(APEX)",
    "SubsecTimeOriginal": "拍摄秒的小数", "SubsecTimeDigitized": "数字化秒的小数",
    "OffsetTime": "时区", "OffsetTimeOriginal": "拍摄时区",
    "OffsetTimeDigitized": "数字化时区", "UserComment": "用户注释",
    "SensitivityType": "感光度类型", "RecommendedExposureIndex": "推荐曝光指数",
    "SceneCaptureType": "场景类型", "SceneType": "场景类型位", "Contrast": "对比度",
    "Saturation": "饱和度", "Sharpness": "锐度", "CustomRendered": "自定义处理",
    "SensingMethod": "传感方式", "FileSource": "文件来源", "LensMake": "镜头厂商",
    "LensSpecification": "镜头规格", "LensModel": "镜头", "Gamma": "伽马",
    "BodySerialNumber": "机身编号", "LensSerialNumber": "镜头编号",
    "SubjectDistance": "被摄距离", "SubjectDistanceRange": "被摄距离范围",
    "ExposureIndex": "曝光指数", "Sharpness": "锐度", "FocalPlaneXResolution": "焦平面横向分辨率",
    "FocalPlaneYResolution": "焦平面纵向分辨率", "FocalPlaneResolutionUnit": "焦平面单位",
    "GPSSpeed": "速度", "GPSSpeedRef": "速度单位", "GPSHPositioningError": "定位误差",
    "GPSImgDirection": "朝向", "GPSImgDirectionRef": "朝向参考", "GPSAltitude": "海拔",
    "GPSAltitudeRef": "海拔基准", "GPSDateStamp": "GPS 日期", "GPSTimeStamp": "GPS 时间",
    "GPSDOP": "精度因子", "GPSMapDatum": "坐标系", "GPSDestBearing": "目标方位",
}


def _txt(v):
    if isinstance(v, (bytes, bytearray)):
        v = bytes(v).decode("ascii", "ignore")
    return str(v if v is not None else "").strip()


def _fnum(v):
    try:
        if isinstance(v, (list, tuple)):
            return float(v[0])
        return float(v)
    except Exception:
        return None


def _int_or_none(v):
    if isinstance(v, (bytes, bytearray)):
        return v[0] if v else 0
    try:
        return int(v)
    except Exception:
        return None


def _fmt_val(v):
    if v is None:
        return ""
    if isinstance(v, str):
        s = v.strip()
        return (s[:80] + "…") if len(s) > 80 else s
    if isinstance(v, (bytes, bytearray)):
        try:
            s = bytes(v).decode("utf-8", "ignore").strip().strip("\x00").strip()
        except Exception:
            return ""
        if not s or any(ord(c) < 32 for c in s):
            return ""
        return (s[:80] + "…") if len(s) > 80 else s
    if isinstance(v, bool):
        return "是" if v else "否"
    if isinstance(v, (list, tuple)):
        parts = [x for x in (_fmt_val(i) for i in v) if x]
        if not parts:
            return ""
        return " · ".join(parts[:4]) + (" …" if len(parts) > 4 else "")
    try:                                          # int / float / IFDRational
        f = float(v)
    except Exception:
        s = str(v).strip()
        return (s[:80] + "…") if len(s) > 80 else s
    if abs(f - round(f)) < 1e-6:
        return str(int(round(f)))
    return ("%.4f" % f).rstrip("0").rstrip(".")


def _enum_val(tag, v):
    """枚举型字段换中文；闪光灯遇到表里没有的值按「有没有闪」兜底。"""
    if tag == 0x9214 and isinstance(v, (list, tuple)) and len(v) == 4:   # SubjectArea
        try:
            x, y, w, h = (int(round(float(i))) for i in v)
            return "%d, %d（%d×%d）" % (x, y, w, h)
        except Exception:
            return _fmt_val(v)
    if tag == 0xA432 and isinstance(v, (list, tuple)) and len(v) >= 4:   # LensSpecification
        try:
            f1, f2, a1, a2 = (float(v[i]) for i in range(4))
            dec = lambda x: ("%.2f" % x).rstrip("0").rstrip(".")
            fl = (dec(f1) + " mm") if abs(f1 - f2) < 0.05 else (dec(f1) + "-" + dec(f2) + " mm")
            ap = ("f/" + dec(a1)) if abs(a1 - a2) < 0.05 else ("f/" + dec(a1) + "-" + dec(a2))
            return fl + " · " + ap
        except Exception:
            return _fmt_val(v)
    if tag == 0x9205:                                  # MaxApertureValue：APEX → f/2.8
        n = _fnum(v)
        return "" if n is None else ("f/%.1f" % (2 ** (n / 2.0)))
    tbl = _ENUM_TAGS.get(tag)
    if tbl:
        n = _int_or_none(v)
        if n is not None:
            if n in tbl:
                return tbl[n]
            if tag == 0x9209:
                return "闪光" if (n & 1) else "未闪光"
    return _fmt_val(v)


GEO_CACHE = os.path.join(BASE_DIR, "geo_cache.json")
_geo_cache = None
_geo_lock = threading.Lock()


def _geo_load():
    global _geo_cache
    if _geo_cache is None:
        try:
            with open(GEO_CACHE, encoding="utf-8") as f:
                raw = json.load(f)
            _geo_cache = {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}
        except Exception:
            _geo_cache = {}
    return _geo_cache


def _geo_save(cache):
    try:
        tmp = GEO_CACHE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)
        os.replace(tmp, GEO_CACHE)
    except Exception:
        pass


def geo_place(lat, lon):
    """经纬度 → 中文地点名（高德网页端逆地理接口，本地按 4 位小数缓存，同类坐标只查一次）。"""
    try:
        la, lo = float(lat), float(lon)
    except Exception:
        return ""
    if not (-90 <= la <= 90 and -180 <= lo <= 180):
        return ""
    key = "%.4f,%.4f" % (la, lo)
    with _geo_lock:
        cache = _geo_load()
        if key in cache:
            return cache[key]
    place = ""
    try:
        url = "https://www.amap.com/service/regeo?longitude=%.6f&latitude=%.6f" % (lo, la)
        req = _urlreq.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
            "Referer": "https://www.amap.com/",
        })
        with _urlreq.urlopen(req, timeout=4) as r:
            j = json.loads(r.read().decode("utf-8", "replace"))
        d = j.get("data") if isinstance(j, dict) else None
        if isinstance(d, dict):
            parts = []
            for k in ("province", "city", "district"):
                s = str(d.get(k) or "").strip()
                if s and s not in parts:
                    parts.append(s)
            base = "".join(parts)
            road = ""
            rl = d.get("road_list")
            if isinstance(rl, list):
                for it in rl:
                    if isinstance(it, dict) and str(it.get("name") or "").strip():
                        road = str(it.get("name")).strip()
                        break
            if base and road:
                place = base + " · " + road
            elif base:
                place = base
            elif road:
                place = "靠近 " + road
    except Exception:
        place = ""
    if place:
        with _geo_lock:
            cache = _geo_load()
            cache[key] = place
            _geo_save(cache)
    return place

GPS_JSON = os.path.join(BASE_DIR, "gps_cache.json")
_gps = {}
_gps_lock = threading.Lock()
_gps_busy = [False]


def load_gps():
    global _gps
    try:
        with open(GPS_JSON, encoding="utf-8") as f:
            raw = json.load(f)
        _gps = {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, dict)} if isinstance(raw, dict) else {}
    except Exception:
        _gps = {}


def save_gps():
    try:
        tmp = GPS_JSON + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_gps, f, ensure_ascii=False)
        os.replace(tmp, GPS_JSON)
    except Exception:
        pass


def _probe_gps_coords(path):
    """只取经纬度；视频和 GIF 跳过，普通图走 PIL，RAW 走 TIFF IFD。"""
    ext = os.path.splitext(path)[1].lower()
    if ext in VIDEO_EXT or ext in (".gif", ".apng"):
        return None
    try:
        if ext in RAW_EXTS:
            d = _tiff_exif(path)
            gps = d.get("gps") if isinstance(d, dict) else None
            return _gps_text(gps) if gps else None
        with Image.open(path) as im:
            ex = im.getexif()
            gps = ex.get_ifd(0x8825) if ex else None
            return _gps_text(gps) if gps else None
    except Exception:
        return None


def start_geo_worker():
    """后台补全每张图的经纬度并解析成中文地点，结果写 gps_cache.json；扫完让 /api/files 重算。"""
    with _gps_lock:
        if _gps_busy[0]:
            return
        _gps_busy[0] = True

    def run():
        changed = False
        try:
            for _round in range(3):
                files, _ = snapshot()
                with _gps_lock:
                    todo = [p for p in files if fid(p) not in _gps]
                if not todo:
                    break
                for i, p in enumerate(todo):
                    k = fid(p)
                    with _META_IO_GATE:
                        g = _probe_gps_coords(p)
                    ent = {"lat": None, "lon": None, "place": "", "area": "", "near": ""}
                    if g and g.get("lat") is not None and g.get("lon") is not None:
                        ent["lat"] = g.get("lat")
                        ent["lon"] = g.get("lon")
                    with _gps_lock:
                        if k not in _gps:
                            _gps[k] = ent
                    changed = True
                    if (i + 1) % 200 == 0:
                        with _gps_lock:
                            save_gps()
            with _gps_lock:
                bykey = {}
                need = {}
                for k, v in _gps.items():
                    if not isinstance(v, dict) or v.get("lat") is None or v.get("area"):
                        continue
                    try:
                        key = "%.4f,%.4f" % (float(v["lat"]), float(v["lon"]))
                    except Exception:
                        continue
                    bykey.setdefault(key, []).append(k)
                    if key not in need:
                        need[key] = (float(v["lat"]), float(v["lon"]))
            if need:
                def resolve(key):
                    la, lo = need[key]
                    return key, geo_place(la, lo)
                with ThreadPoolExecutor(max_workers=4) as ex:
                    results = list(ex.map(resolve, list(need.keys())))
                with _gps_lock:
                    for key, full in results:
                        full = str(full or "").strip()
                        if " · " in full:
                            area, near = full.split(" · ", 1)
                        else:
                            area, near = full, ""
                        area = area.strip()
                        near = near.strip()
                        if not area:
                            continue
                        for k in bykey.get(key, []):
                            v = _gps.get(k)
                            if isinstance(v, dict):
                                v["place"] = full
                                v["area"] = area
                                v["near"] = near
                                changed = True
                    save_gps()
            elif changed:
                with _gps_lock:
                    save_gps()
        finally:
            if changed:
                _invalidate_files()
            with _gps_lock:
                _gps_busy[0] = False
    threading.Thread(target=run, daemon=True).start()


def locations_json():
    files, _ = snapshot()
    with _gps_lock:
        known = dict(_gps)
    cnt = {}
    miss = 0
    for p in files:
        k = fid(p)
        if k not in known:
            miss += 1
            cnt[""] = cnt.get("", 0) + 1
            continue
        v = known.get(k) or {}
        area = str(v.get("area") or "") if isinstance(v, dict) else ""
        cnt[area] = cnt.get(area, 0) + 1
    if miss:
        start_geo_worker()
    lst = [{"place": k, "n": v} for k, v in cnt.items()]
    lst.sort(key=lambda d: (d["place"] == "", -d["n"], d["place"]))
    with _gps_lock:
        busy = bool(_gps_busy[0])
    return {"ok": True, "total": len(files), "missing": miss,
            "busy": busy, "done": miss == 0 and not busy, "locations": lst}


def _gps_text(gps):
    """GPS 子 IFD（PIL 和自读 TIFF 用的是同一套 tag 号）→ 坐标文本 + 海拔/朝向。"""
    if not gps:
        return None

    def dms(v):
        try:
            a = list(v) if isinstance(v, (list, tuple)) else [v]
            d = float(a[0])
            m = float(a[1]) if len(a) > 1 else 0.0
            s = float(a[2]) if len(a) > 2 else 0.0
            return d + m / 60.0 + s / 3600.0
        except Exception:
            return None

    lat, lon = dms(gps.get(2)), dms(gps.get(4))
    if lat is None or lon is None:
        return None
    if _txt(gps.get(1)).upper().startswith("S"):
        lat = -lat
    if _txt(gps.get(3)).upper().startswith("W"):
        lon = -lon
    # 坐标带半球字母（用户：经纬度没有 N 和 S）：30.305917 N, 120.218994 E
    out = {"text": "%.6f %s, %.6f %s" % (abs(lat), "S" if lat < 0 else "N",
                                         abs(lon), "W" if lon < 0 else "E"),
           "lat": round(lat, 6), "lon": round(lon, 6)}
    alt = _fnum(gps.get(6))
    if alt is not None and abs(alt) < 20000:
        if _int_or_none(gps.get(5)) == 1:
            alt = -alt
        out["alt"] = int(round(alt))
    d = _fnum(gps.get(17))
    if d is not None:
        out["dir"] = int(round(d)) % 360
    return out


def _mode_text(exif):
    """「拍摄模式」一行：曝光补偿 · 测光 · 闪光 · 白平衡（0 EV 不显示）。"""
    if not exif:
        return ""
    parts = []
    b = _fnum(exif.get(0x9204))
    if b is not None and abs(b) >= 0.05:
        parts.append(("%+.2f" % b).rstrip("0").rstrip(".") + " EV")
    for tag in (0x9207, 0x9209, 0xA403):
        s = _enum_val(tag, exif.get(tag)) if exif.get(tag) is not None else ""
        if s:
            parts.append(s)
    return " · ".join(parts)


def _gps_val(tag, v):
    """GPS 里几个带单位的：速度、定位误差、速度单位。"""
    if tag == 12:
        return _GPSSPEED_LBL.get(_txt(v).upper(), _txt(v))
    if tag == 31:
        n = _fnum(v)
        return "" if n is None else "%.0f m" % n
    if tag == 13:
        n = _fnum(v)
        return "" if (n is None or n == 0) else ("%.1f" % n)
    return _fmt_val(v)


def _extra_rows(main, exif, gps):
    rows = []

    def add(tag, val, kind):
        if val is None or val == "" or val == b"":
            return
        if kind == "gps":
            name = ExifTags.GPSTAGS.get(tag) or ("GPS " + str(tag))
            lbl = _EXTRA_LABELS.get(name) or name
            s = _gps_val(tag, val)
        else:
            name = ExifTags.TAGS.get(tag) or str(tag)
            lbl = _EXTRA_LABELS.get(name) or name
            s = _enum_val(tag, val)
        if s:
            rows.append([lbl, s])

    for tag, val in (main or {}).items():
        if tag not in _SKIP_MAIN:
            add(tag, val, "main")
    for tag, val in (exif or {}).items():
        if tag not in _SKIP_EXIF:
            add(tag, val, "exif")
    for tag, val in (gps or {}).items():
        if tag not in _SKIP_GPS:
            add(tag, val, "gps")
    return rows


def _fill_exif(im, info):
    """从已打开的图片（JPEG/TIFF 或内嵌预览）读 EXIF。"""
    try:
        e = im.getexif()
    except Exception:
        e = None
    if not e:
        return
    _apply_exif(_exif_dict(im), info)
    try:
        exif = e.get_ifd(0x8769) or {}
    except Exception:
        exif = {}
    try:
        gps = e.get_ifd(0x8825) or {}
    except Exception:
        gps = {}
    try:
        main = dict(e.items())
    except Exception:
        main = {}
    info["gps"] = _gps_text(gps)
    info["mode"] = _mode_text(exif)
    info["extra"] = _extra_rows(main, exif, gps)


def _video_meta_line(txt, *keys):
    """从 ffmpeg -i 的 Metadata 段里按 key 取第一行非空值。"""
    for k in keys:
        m = re.search(r"(?mi)^\s*" + re.escape(k) + r"\s*:\s*([^\r\n]+?)\s*$", txt or "")
        if m and m.group(1).strip():
            return m.group(1).strip()
    return ""


def _iso6709_gps(v):
    """iPhone 视频里的 ISO6709 坐标：+30.2706+120.1983+014.265/ -> GPS 结构。"""
    m = re.match(r"^\s*([+-]\d+(?:\.\d+)?)([+-]\d+(?:\.\d+)?)(?:([+-]\d+(?:\.\d+)?))?", str(v or ""))
    if not m:
        return None
    try:
        lat, lon = float(m.group(1)), float(m.group(2))
    except Exception:
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    out = {"text": "%.6f %s, %.6f %s" % (abs(lat), "S" if lat < 0 else "N",
                                         abs(lon), "W" if lon < 0 else "E"),
           "lat": round(lat, 6), "lon": round(lon, 6)}
    if m.group(3):
        try:
            alt = float(m.group(3))
            if abs(alt) < 20000:
                out["alt"] = int(round(alt))
        except Exception:
            pass
    return out


def _video_exif_info(info, txt):
    """视频拍摄信息：iPhone MOV 的 QuickTime 元数据（时间、机型、GPS、系统版本）。
    视频没有照片那套 EXIF 曝光参数，能拿到什么填什么，不编造。"""
    if not txt:
        return
    make = _video_meta_line(txt, "com.apple.quicktime.make", "make")
    model = _video_meta_line(txt, "com.apple.quicktime.model", "model")
    if make or model:
        if make and model and not model.lower().startswith(make.lower()):
            info["camera"] = (make + " " + model).strip()
        else:
            info["camera"] = (model or make).strip()
    # com.apple.quicktime.creationdate 是拍摄地本地时间且带时区；creation_time 是 UTC，
    # 只有前者没有时才退回它并转本机时区，避免显示差 8 小时。
    shot = ""
    cd = _video_meta_line(txt, "com.apple.quicktime.creationdate")
    m = re.search(r"((?:19|20)\d{2})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})", cd)
    if m:
        shot = "%s-%s-%s %s:%s" % m.groups()
    if not shot:
        ct = _video_meta_line(txt, "creation_time")
        if ct:
            try:
                dt = datetime.fromisoformat(ct.replace("Z", "+00:00"))
                if dt.tzinfo is not None:
                    dt = dt.astimezone()
                shot = dt.strftime("%Y-%m-%d %H:%M")
            except Exception:
                m = re.search(r"((?:19|20)\d{2})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})", ct)
                if m:
                    shot = "%s-%s-%s %s:%s" % m.groups()
    if not shot:
        d = _date_from_name(info.get("name") or "")
        if d:
            shot = d.strftime("%Y-%m-%d")
    if shot:
        info["shot"] = shot
    g = _iso6709_gps(_video_meta_line(txt, "com.apple.quicktime.location.ISO6709", "location"))
    if g:
        info["gps"] = g
    rows = []
    sw = _video_meta_line(txt, "com.apple.quicktime.software", "software")
    if sw:
        rows.append(["软件", sw])
    info["extra"] = rows


def exif_info(path):
    """拍摄参数：RAW 走 TIFF IFD（内嵌预览常被剥掉 EXIF），普通图走 PIL，尺寸用 LibRaw。"""
    key = (path, os.path.getmtime(path))
    hit = _EXIF_CACHE.get(key)
    if hit:
        return hit
    ext = os.path.splitext(path)[1].lower()
    info = {"name": os.path.basename(path), "path": path,
            "ext": ext.lstrip(".").upper(), "raw": ext in RAW_EXTS,
            "mb": round(os.path.getsize(path) / 1048576, 2),
            "w": 0, "h": 0, "shot": "", "camera": "", "lens": "",
            "aperture": "", "shutter": "", "iso": "", "focal": "",
            "gps": None, "mode": "", "extra": []}
    if ext in VIDEO_EXT:
        m = video_meta(path)
        tp = os.path.join(THUMBS, fid(path) + ".jpg")
        try:
            with Image.open(tp) as im:
                info["w"], info["h"] = im.size
        except Exception:
            info["w"], info["h"] = m["w"], m["h"]
        info.update({"video": True, "dur": m["dur"], "vc": m["vc"]})
        try:
            _video_exif_info(info, _probe_text_private(path))
        except Exception:
            pass
        if len(_EXIF_CACHE) > 4000:
            _EXIF_CACHE.clear()
        _EXIF_CACHE[key] = info
        return info
    if ext in RAW_EXTS:
        g = _tiff_exif_dict(path)
        if g:
            _apply_exif(g, info)
            info["gps"] = g.get("gps")
            info["mode"] = g.get("mode") or ""
            info["extra"] = g.get("extra") or []
        else:
            b = arw_preview_bytes(path)      # 非 TIFF 容器（如 CR3）退回内嵌预览
            if b:
                try:
                    _fill_exif(Image.open(io.BytesIO(b)), info)
                except Exception:
                    pass
        if RAW_OK:
            try:
                with _raw_sem:
                    with rawpy.imread(path) as r:
                        w, h = int(r.sizes.width), int(r.sizes.height)
                        flip = int(getattr(r.sizes, "flip", 0) or 0)
                        if flip in (5, 6, 7, 8):
                            w, h = h, w
                        info["w"], info["h"] = w, h
            except Exception:
                pass
        # 打包版没有 rawpy：用 TIFF 头的 ImageWidth/ImageLength 补尺寸（都拿不到就留空，不猜）
        if (not info["w"] or not info["h"]) and g.get("w") and g.get("h"):
            gw, gh = int(g["w"]), int(g["h"])
            if int(g.get("ori") or 1) in (5, 6, 7, 8):
                gw, gh = gh, gw
            info["w"], info["h"] = gw, gh
    else:
        try:
            im = Image.open(path)
            info["w"], info["h"] = im.size
            _fill_exif(im, info)
        except Exception:
            pass
    if len(_EXIF_CACHE) > 4000:
        _EXIF_CACHE.clear()
    _EXIF_CACHE[key] = info
    return info


def image_bytes(path, full=False):
    ext = os.path.splitext(path)[1].lower()
    if ext in RAW_EXTS:
        b = raw_image_bytes(path, full=full)
        if b:
            return b, "image/jpeg"
        im = arw_preview(path)          # 解码失败时退回预览，也要按方向摆正
        if not im:
            return None
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=88)
        return buf.getvalue(), "image/jpeg"
    if ext == ".heic" or ext == ".heif" or is_heif_file(path):
        # 走预览通道：转码为 JPEG 并落盘缓存，第二次 2ms（伪装成 .JPG 的 HEIC 也在这里兜住）
        return preview_bytes(path)      # (bytes, ctype) 或 None
    with open(path, "rb") as f:
        return f.read(), mimetypes.guess_type(path)[0] or "application/octet-stream"


# ---------- 基础图片编辑：裁剪 / 校正（拉直 + 旋转 + 翻转）+ 可逆历史版本 ----------
# 前端编排参数，后端按同一顺序在原始分辨率上重做：
#   EXIF 摆正 -> 顺时针旋转 (rot + angle)°（expand 画布）-> 水平/垂直翻转 -> 按归一化裁剪框裁切
# 每次保存都把「当前结果」留一份到 edit_versions/<图片id>/，原始版本也永久保留；
# 所有版本记在 edit_history.json 里，前端可点「已编辑」查看并恢复任意版本（恢复会追加新版本，仍可回退）。
EDIT_EXT_FMT = {
    ".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG", ".webp": "WEBP",
    ".bmp": "BMP", ".tif": "TIFF", ".tiff": "TIFF", ".heic": "HEIF", ".heif": "HEIF",
}
_EDIT_HIST = {}                       # 图片 id -> [版本 dict, ...]（最后一个 = 当前版本）
_EDIT_HIST_LOCK = threading.RLock()
_EDIT_HIST_LOADED = [False]


def _replace_with_retry(src, dst, timeout=3.0):
    """Windows 上目标文件被缩略图/预览线程短暂打开时 os.replace 会报拒绝访问，短退避重试。"""
    end = time.time() + timeout
    while True:
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if time.time() >= end:
                raise
            time.sleep(0.04)


def _edit_remove_file(fp):
    try:
        if fp and os.path.exists(fp):
            os.remove(fp)
    except Exception:
        pass


def load_edit_history():
    global _EDIT_HIST
    with _EDIT_HIST_LOCK:
        d = {}
        try:
            if os.path.exists(EDIT_HISTORY):
                with open(EDIT_HISTORY, encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    for k, v in raw.items():
                        if isinstance(v, list):
                            d[str(k)] = [x for x in v if isinstance(x, dict)]
        except Exception:
            traceback.print_exc()
        _EDIT_HIST = d
        _EDIT_HIST_LOADED[0] = True
        return d


def _hist_ensure_loaded():
    if not _EDIT_HIST_LOADED[0]:
        load_edit_history()


def save_edit_history():
    try:
        with _EDIT_HIST_LOCK:
            os.makedirs(BASE_DIR, exist_ok=True)
            tmp = EDIT_HISTORY + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(_EDIT_HIST, f, ensure_ascii=False, indent=1)
            os.replace(tmp, EDIT_HISTORY)
    except Exception:
        traceback.print_exc()


def _hist_abs(rel):
    if not rel:
        return ""
    try:
        p = os.path.abspath(os.path.join(BASE_DIR, str(rel).replace("/", os.sep)))
        base = os.path.abspath(BASE_DIR)
        if os.path.normcase(p) != os.path.normcase(base) and not os.path.normcase(p).startswith(os.path.normcase(base) + os.sep):
            return ""
        return p
    except Exception:
        return ""


def _hist_store_copy(fk, idx, src):
    """把 src 当前状态复制进 edit_versions/<fk>/v<idx><ext>，返回相对 BASE_DIR 的路径。"""
    ext = os.path.splitext(src)[1].lower() or ".jpg"
    rel = "edit_versions/%s/v%d%s" % (fk, idx, ext)
    dst = _hist_abs(rel)
    if not dst:
        raise RuntimeError("invalid history path")
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = "%s.tmp.%d" % (dst, threading.get_ident())
    shutil.copy2(src, tmp)
    os.replace(tmp, dst)
    return rel


def _hist_file_mb(path):
    try:
        return round(os.path.getsize(path) / 1048576, 2)
    except Exception:
        return 0.0


def _hist_file_dims(path):
    try:
        with Image.open(path) as im:
            w, h = im.size
            try:
                ori = int(im.getexif().get(274) or 1)
            except Exception:
                ori = 1
            if ori in (5, 6, 7, 8):
                w, h = h, w
            return int(w), int(h)
    except Exception:
        return 0, 0


def _hist_summary(ops):
    if not isinstance(ops, dict):
        return "编辑"
    parts = []
    if ops.get("dist") and isinstance(ops.get("dist"), dict):
        parts.append("镜头畸变校正")
    persp = ops.get("persp")
    if isinstance(persp, dict) and isinstance(persp.get("lines"), list):
        nv = sum(1 for x in persp["lines"] if isinstance(x, dict) and x.get("kind") == "v")
        nh = sum(1 for x in persp["lines"] if isinstance(x, dict) and x.get("kind") == "h")
        bits = []
        if nv >= 2:
            bits.append("%d 竖线" % nv)
        if nh >= 2:
            bits.append("%d 横线" % nh)
        if bits:
            parts.append("透视校正（" + " + ".join(bits) + "）")
    try:
        rot = int(ops.get("rot") or 0) % 360
    except Exception:
        rot = 0
    if rot == 90:
        parts.append("右转 90°")
    elif rot == 180:
        parts.append("旋转 180°")
    elif rot == 270:
        parts.append("左转 90°")
    if ops.get("flipH"):
        parts.append("水平翻转")
    if ops.get("flipV"):
        parts.append("垂直翻转")
    try:
        ang = float(ops.get("angle") or 0)
        if abs(ang) >= 0.05:
            parts.append("拉直 %+.1f°" % ang)
    except Exception:
        pass
    tone = _norm_tone(ops.get("tone")) if isinstance(ops.get("tone"), dict) else None
    if tone:
        bits = []
        if abs(tone["exp"]) > 1e-4:
            bits.append("曝光 %+.2fEV" % tone["exp"])
        if abs(tone["con"]) > 1e-4:
            bits.append("对比 %+d" % round(tone["con"]))
        if abs(tone["temp"]) > 1e-4:
            bits.append("色温 %+d" % round(tone["temp"]))
        if abs(tone["sat"]) > 1e-4:
            bits.append("饱和 %+d" % round(tone["sat"]))
        if len(bits) > 2:
            bits = bits[:2] + ["等 %d 项" % sum(1 for k in TONE_KEYS if abs(tone[k]) > 1e-4)]
        parts.append("影调色彩（" + " / ".join(bits) + "）")
    curves = _norm_curves(ops.get("curves")) if isinstance(ops.get("curves"), dict) else None
    if curves:
        cbits = []
        if curves.get("rgb"):
            cbits.append("RGB")
        for ch, nm in (("r", "红"), ("g", "绿"), ("b", "蓝")):
            if curves.get(ch):
                cbits.append(nm)
        parts.append("曲线（" + "/".join(cbits) + "）")
    masks = ops.get("masks")
    if isinstance(masks, list) and masks:
        ml = sum(1 for m in masks if isinstance(m, dict) and m.get("kind") == "linear")
        mr = sum(1 for m in masks if isinstance(m, dict) and m.get("kind") == "radial")
        mb = []
        if ml:
            mb.append("%d 渐变" % ml)
        if mr:
            mb.append("%d 径向" % mr)
        if mb:
            parts.append("局部调整（" + " + ".join(mb) + "）")
    spots = ops.get("spots")
    if isinstance(spots, list) and spots:
        sh = sum(1 for s in spots if isinstance(s, dict) and str(s.get("mode") or "heal") != "red")
        sr = sum(1 for s in spots if isinstance(s, dict) and str(s.get("mode") or "heal") == "red")
        sb = []
        if sh:
            sb.append("修复 %d 处" % sh)
        if sr:
            sb.append("去红眼 %d 处" % sr)
        if sb:
            parts.append(" / ".join(sb))
    crop = ops.get("crop") or {}
    try:
        cx, cy = float(crop.get("x", 0)), float(crop.get("y", 0))
        cw, ch = float(crop.get("w", 1)), float(crop.get("h", 1))
        if cx > 0.0005 or cy > 0.0005 or cw < 0.9995 or ch < 0.9995:
            parts.append("裁剪")
    except Exception:
        pass
    return " · ".join(parts) if parts else "无变换"


def _hist_next_seq(hist):
    m = 0
    for v in hist or []:
        try:
            m = max(m, int(v.get("seq") or 0))
        except Exception:
            pass
    return m + 1


def _hist_legacy_files(fk):
    out = []
    try:
        if os.path.isdir(EDIT_BACKUP_DIR):
            for name in os.listdir(EDIT_BACKUP_DIR):
                if not name.startswith(fk + "_"):
                    continue
                fp = os.path.join(EDIT_BACKUP_DIR, name)
                if os.path.isfile(fp):
                    out.append(fp)
    except Exception:
        pass
    out.sort(key=lambda p: (os.path.getmtime(p), p))
    return out


def _hist_migrate_one(fk, path):
    """兼容上一版扁平 edit_backups 留下的记录：迁移成可查看/恢复的版本列表。"""
    with _EDIT_HIST_LOCK:
        if _EDIT_HIST.get(fk):
            return _EDIT_HIST[fk]
    fps = _hist_legacy_files(fk)
    if not fps:
        return None
    versions = []
    for i, bp in enumerate(fps):
        try:
            rel = _hist_store_copy(fk, i, bp)
        except Exception:
            continue
        w, h = _hist_file_dims(bp)
        mb = _hist_file_mb(bp)
        ts = int(os.path.getmtime(bp))
        if i == 0:
            versions.append({"kind": "original", "seq": 0, "label": "原始版本", "ts": ts,
                             "w": w, "h": h, "mb": mb, "summary": "原始版本", "file": rel})
        else:
            seq = len(versions)
            versions.append({"kind": "edit", "seq": seq, "label": "第%d次编辑" % seq, "ts": ts,
                             "w": w, "h": h, "mb": mb, "summary": "早先编辑（旧版记录）",
                             "ops": None, "file": rel})
    try:
        if os.path.isfile(path) and versions:
            same = False
            lastabs = _hist_abs(versions[-1].get("file"))
            if lastabs and os.path.isfile(lastabs):
                try:
                    if os.path.getsize(lastabs) == os.path.getsize(path):
                        with open(lastabs, "rb") as f1, open(path, "rb") as f2:
                            same = (f1.read() == f2.read())
                    else:
                        same = False
                except Exception:
                    same = False
            if not same:
                idx = len(versions)
                rel = _hist_store_copy(fk, idx, path)
                seq = _hist_next_seq(versions)
                w, h = _hist_file_dims(path)
                versions.append({"kind": "edit", "seq": seq, "label": "第%d次编辑" % seq,
                                 "ts": int(os.path.getmtime(path)), "w": w, "h": h,
                                 "mb": _hist_file_mb(path), "summary": "早先编辑（旧版记录）",
                                 "ops": None, "file": rel})
    except Exception:
        traceback.print_exc()
    if versions:
        with _EDIT_HIST_LOCK:
            _EDIT_HIST[fk] = versions
            save_edit_history()
        return versions
    return None


def _hist_keep_file(v):
    """只有「原始版本」和旧版没有参数（ops=None）的快照需要独立落盘；
    其余编辑/恢复都能按参数链从原始版本重算，不再保留完整版本副本。"""
    kind = v.get("kind") or "edit"
    if kind == "original":
        return True
    if kind == "restore":
        fi = v.get("from")
        return not (isinstance(fi, int) and fi >= 0)
    if isinstance(v.get("ops"), dict):
        return False
    return bool(v.get("file"))


def _hist_prune_files(fk, hist):
    """删掉不再需要的版本副本，只保留原始版本（以及无参数的旧版快照），返回是否有改动。"""
    changed = False
    keep = set()
    for v in hist or []:
        rel = v.get("file") or ""
        if _hist_keep_file(v) and rel:
            keep.add(os.path.basename(rel))
        elif rel:
            v["file"] = ""
            changed = True
    base = _hist_abs("edit_versions/%s" % fk)
    if base and os.path.isdir(base):
        try:
            for name in os.listdir(base):
                fp = os.path.join(base, name)
                if os.path.isfile(fp) and name not in keep:
                    try:
                        os.remove(fp)
                        changed = True
                    except Exception:
                        pass
        except Exception:
            pass
    return changed


def compact_edit_history():
    """启动时压缩历史：删掉可由参数重算的过程副本，只留原始版本和旧版必需快照。"""
    _hist_ensure_loaded()
    with _EDIT_HIST_LOCK:
        items = list(_EDIT_HIST.items())
    any_changed = False
    for fk, hist in items:
        try:
            if _hist_prune_files(fk, hist):
                any_changed = True
        except Exception:
            traceback.print_exc()
    if any_changed:
        save_edit_history()


def migrate_legacy_edit_backups():
    _hist_ensure_loaded()
    if not os.path.isdir(EDIT_BACKUP_DIR):
        return
    fids = set()
    try:
        for name in os.listdir(EDIT_BACKUP_DIR):
            fp = os.path.join(EDIT_BACKUP_DIR, name)
            if not os.path.isfile(fp) or "_" not in name:
                continue
            head = name.split("_", 1)[0]
            if len(head) == 16 and all(c in "0123456789abcdef" for c in head):
                fids.add(head)
    except Exception:
        pass
    for fk in fids:
        p = IDMAP.get(fk)
        if not p or not os.path.isfile(p):
            continue
        try:
            hist = _EDIT_HIST.get(fk)
            if not hist:
                hist = _hist_migrate_one(fk, p)
            if not hist:
                continue
            # 迁移完成后 edit_versions 里已有原始/旧版副本，扁平 edit_backups 就是重复文件，清掉省空间
            has_copy = False
            for v in hist:
                fp = _hist_abs(v.get("file")) if v.get("file") else ""
                if fp and os.path.isfile(fp):
                    has_copy = True
                    break
            if has_copy:
                for bp in _hist_legacy_files(fk):
                    try:
                        os.remove(bp)
                    except Exception:
                        pass
        except Exception:
            traceback.print_exc()


def _hist_current_state(hist, idx=None):
    """返回当前生效的历史状态索引：末尾若是恢复记录，沿 from 链追到它恢复到的版本。"""
    hist = hist or []
    if not hist:
        return -1
    cur = len(hist) - 1 if idx is None else int(idx)
    seen = set()
    while 0 <= cur < len(hist) and (hist[cur].get("kind") or "edit") == "restore":
        if cur in seen:
            break
        seen.add(cur)
        fi = hist[cur].get("from")
        if not isinstance(fi, int) or not (0 <= fi < cur):
            break
        cur = fi
    return cur


def edit_history_payload(fk):
    _hist_ensure_loaded()
    p = IDMAP.get(fk)
    if not p or not os.path.exists(p):
        return {"ok": False, "error": "图片不存在或不在图片库中"}
    hist = _EDIT_HIST.get(fk)
    if not hist:
        hist = _hist_migrate_one(fk, p)
    if not hist:
        return {"ok": True, "id": fk, "name": os.path.basename(p),
                "edited": False, "editN": 0, "versions": []}
    cur_idx = _hist_current_state(hist, len(hist) - 1)
    out = []
    editn = 0
    for i, v in enumerate(hist):
        kind = v.get("kind") or "edit"
        # 恢复记录只作为内部链节点保留（用于继续反向恢复和重算），不在版本列表里显示成重复版本
        if kind == "restore":
            continue
        if kind == "edit":
            editn += 1
        ts = int(v.get("ts") or 0)
        lbl = v.get("label") or ("原始版本" if kind == "original" else "第%d次编辑" % i)
        summ = v.get("summary") or ("原始版本" if kind == "original" else "编辑")
        out.append({
            "i": i, "kind": kind,
            "seq": int(v.get("seq") or (0 if kind == "original" else i)),
            "label": lbl,
            "summary": summ,
            "ts": ts, "w": int(v.get("w") or 0), "h": int(v.get("h") or 0),
            "mb": float(v.get("mb") or 0), "current": i == cur_idx,
            "from": v.get("from"), "ops": v.get("ops"),
            "url": "/editver/%s/%d?t=%d" % (fk, i, ts),
            "thumb": "/editver/%s/%d?t=%d&w=260" % (fk, i, ts),
        })
    return {"ok": True, "id": fk, "name": os.path.basename(p),
            "edited": editn > 0, "editN": editn, "versions": out}


# Lensfun 官方数据库的 ptlens 畸变系数（Sony E 卡口，35mm 全画幅）
LENS_PROFILES = [
    {"id": "tamron-28-200-a071", "name": "Tamron E 28-200mm F2.8-5.6 A071",
     "short": "Tamron 28–200mm", "kind": "zoom",
     "distortion": [
         (28.0, 0.00611142, -0.0180555, 0.00453851),
         (35.0, 0.00655527, -0.00664331, 0.00522778),
         (39.0, 0.00422728, 0.00322713, 0.00262266),
         (44.0, 0.00325735, 0.00841372, 0.000754529),
         (49.0, 0.00304066, 0.0097271, 0.00210334),
         (55.0, 0.00235919, 0.00995872, 0.00666616),
         (62.0, 0.00596533, -0.00125404, 0.0155999),
         (69.0, 0.00187538, 0.0106945, 0.00679627),
         (78.0, 0.0017016, 0.00989289, 0.00712686),
         (88.0, -0.00456898, 0.0372156, -0.0327783),
         (99.0, -0.00528264, 0.0326967, -0.0199605),
         (101.0, -0.00172726, 0.0207933, -0.00734779),
         (112.0, 0.00123386, 0.00587924, 0.0117576),
         (124.0, 0.00341514, 0.00650555, -0.00255335),
         (136.0, 0.00837061, -0.0107138, 0.014659),
         (148.0, 0.00582862, -0.000773847, 0.00144583),
         (160.0, -0.00627941, 0.0247027, -0.00487697),
         (176.0, 0.00296199, -0.00200734, 0.0175149),
         (200.0, 0.00959217, -0.0226824, 0.0320856),
     ]},
    {"id": "sony-fe-35-f18", "name": "Sony FE 35mm F1.8",
     "short": "Sony FE 35mm F1.8", "kind": "prime",
     "distortion": [(35.0, 0.0115112, -0.0238786, 0.0132066)]},
]


def _match_lens_profile(lens):
    s = re.sub(r"\s+", "", str(lens or "")).lower()
    if not s:
        return None
    if "28-200" in s and ("a071" in s or "tamron" in s or "f2.8-5.6" in s):
        return LENS_PROFILES[0]
    if "35mm" in s and "f1.8" in s and ("fe" in s or "sel35f18" in s or "sony" in s):
        return LENS_PROFILES[1]
    return None


def _hermite(y1, y2, y3, y4, t):
    """Lensfun _lf_interpolate 同款 Hermite 插值（缺失的邻点传 None）。"""
    t2 = t * t
    t3 = t2 * t
    tg2 = (y3 - y2) if y1 is None else (y3 - y1) * 0.5
    tg3 = (y3 - y2) if y4 is None else (y4 - y2) * 0.5
    return ((2 * t3 - 3 * t2 + 1) * y2 + (t3 - 2 * t2 + t) * tg2 +
            (-2 * t3 + 3 * t2) * y3 + (t3 - t2) * tg3)


def _lens_interp(pts, focal):
    """与 Lensfun InterpolateDistortion 一致：焦距区间内对 a/b/c 做 Hermite 插值。"""
    pts = sorted(pts or [], key=lambda p: p[0])
    if not pts:
        return None
    if not focal or focal <= 0:
        return pts[0] if len(pts) == 1 else None
    if focal <= pts[0][0]:
        return pts[0]
    if focal >= pts[-1][0]:
        return pts[-1]
    for i in range(len(pts) - 1):
        f1, a1, b1, c1 = pts[i]
        f2, a2, b2, c2 = pts[i + 1]
        if abs(focal - f1) < 1e-9:
            return pts[i]
        if abs(focal - f2) < 1e-9:
            return pts[i + 1]
        if f1 < focal < f2:
            prev = pts[i - 1] if i > 0 else None
            nxt = pts[i + 2] if i + 2 < len(pts) else None
            t = (focal - f1) / max(1e-9, f2 - f1)
            return (focal,
                    _hermite(prev[1] if prev else None, a1, a2, nxt[1] if nxt else None, t),
                    _hermite(prev[2] if prev else None, b1, b2, nxt[2] if nxt else None, t),
                    _hermite(prev[3] if prev else None, c1, c2, nxt[3] if nxt else None, t))
    return pts[-1]


def _lens_raw_exif(path):
    lens, focal = "", 0.0
    try:
        with Image.open(path) as im:
            g = _exif_dict(im)
            lens = str(g.get("lens") or "").strip()
            try:
                focal = float(g.get("focal") or 0)
            except Exception:
                focal = 0.0
    except Exception:
        pass
    if not lens or not focal:
        try:
            info = exif_info(path)
            if not lens:
                lens = str(info.get("lens") or "").strip()
            if not focal:
                m = re.search(r"(\d+(?:\.\d+)?)", str(info.get("focal") or ""))
                if m:
                    focal = float(m.group(1))
        except Exception:
            pass
    return lens, focal


# 与 Lensfun lfModifier 一致的全画幅（crop=1、3:2）归一化参数
_LENS_DIAG = math.hypot(36.0, 24.0)
_LENS_CROP = 1.0
_LENS_ASPECT = 1.5


def _lens_terms(focal, a, b, c):
    """把 ptlens 标定系数换算到 Lensfun 自然坐标（与 rescale_polynomial_coefficients 一致）。"""
    focal = max(1e-6, float(focal or 0))
    hugin_scale_mm = _LENS_DIAG / _LENS_CROP / math.hypot(_LENS_ASPECT, 1.0) / 2.0
    hs = focal / hugin_scale_mm
    d = 1.0 - a - b - c
    if abs(d) < 1e-12:
        return a, b, c
    return (a * hs ** 3 / d ** 4,
            b * hs ** 2 / d ** 3,
            c * hs / d ** 2)


def _lens_norm_scale(w, h, focal):
    return _LENS_DIAG / _LENS_CROP / math.hypot(float(w), float(h)) / max(1e-6, float(focal or 0))


def _lens_autoscale(w, h, focal, a, b, c):
    """Lensfun GetAutoScale 同款自动缩放：让四边/四角采样刚好贴住原图边界，不留黑边。"""
    if not w or not h or w < 2 or h < 2:
        return 1.0
    W, H = float(w - 1), float(h - 1)
    ns = _lens_norm_scale(w, h, focal)
    a_, b_, c_ = _lens_terms(focal, a, b, c)
    radii = {W / 2.0 * ns, H / 2.0 * ns, math.hypot(W, H) / 2.0 * ns}
    mx = 0.0
    for R in radii:
        ru = R
        for _ in range(20):
            r2 = ru * ru
            fv = ru * (1.0 + c_ * ru + b_ * r2 + a_ * r2 * ru) - R
            der = 1.0 + 2.0 * c_ * ru + 3.0 * b_ * r2 + 4.0 * a_ * ru * r2
            if abs(der) < 1e-12:
                break
            step = fv / der
            ru -= step
            if abs(step) < 1e-13:
                break
        if ru > 1e-9 and math.isfinite(ru):
            mx = max(mx, R / ru)
    if mx <= 0 or not math.isfinite(mx):
        return 1.0
    return 1.0 / (mx * 1.001)


def lens_profile_for_path(path):
    lens, focal = _lens_raw_exif(path)
    prof = _match_lens_profile(lens)
    if not prof:
        return {"ok": True, "supported": False, "lens": lens,
                "reason": ("未识别到支持畸变校正的镜头" if lens else "照片缺少镜头 EXIF")}
    pt = _lens_interp(prof["distortion"], focal)
    if not pt:
        return {"ok": True, "supported": False, "lens": lens, "reason": "缺少焦距信息"}
    fu, a, b, c = pt
    w = h = 0
    try:
        info = exif_info(path)
        w, h = int(info.get("w") or 0), int(info.get("h") or 0)
    except Exception:
        pass
    if not (w and h):
        try:
            with Image.open(path) as im:
                w, h = ImageOps.exif_transpose(im).size
        except Exception:
            w = h = 0
    scale = _lens_autoscale(w, h, fu, a, b, c) if (w and h) else 1.0
    na, nb, nc = _lens_terms(fu, a, b, c)
    return {"ok": True, "supported": True, "lens": prof["name"], "short": prof["short"],
            "kind": prof["kind"], "focal": round(fu, 4), "a": a, "b": b, "c": c,
            "na": na, "nb": nb, "nc": nc, "crop": _LENS_CROP,
            "scale": round(scale, 10)}


def _apply_lens_distortion(im, dist):
    """按 Lensfun lfModifier 的 ptlens 流程校正镜头桶形/枕形畸变。"""
    if not isinstance(dist, dict):
        return im
    try:
        a = float(dist.get("a") or 0)
        b = float(dist.get("b") or 0)
        c = float(dist.get("c") or 0)
        focal = float(dist.get("focal") or 0)
    except Exception:
        return im
    if not all(math.isfinite(v) for v in (a, b, c, focal)) or focal <= 0:
        return im
    if max(abs(a), abs(b), abs(c)) < 1e-9:
        return im
    try:
        import numpy as np
        w, h = im.size
        if w < 2 or h < 2:
            return im
        a_, b_, c_ = _lens_terms(focal, a, b, c)
        factor = _lens_autoscale(w, h, focal, a, b, c)
        ns = _lens_norm_scale(w, h, focal)
        k = ns * factor
        arr = np.asarray(im)
        if arr.ndim == 2:
            arr = arr[:, :, None]
            squeeze = True
        else:
            squeeze = False
        out = np.empty_like(arr)
        cx, cy = (w - 1) / 2.0, (h - 1) / 2.0
        xs = (np.arange(w, dtype=np.float32) - cx) * k
        tile = 128
        for y0 in range(0, h, tile):
            y1 = min(h, y0 + tile)
            ys = (np.arange(y0, y1, dtype=np.float32) - cy) * k
            X = xs[None, :]
            Y = ys[:, None]
            R2 = X * X + Y * Y
            R = np.sqrt(R2)
            fac = 1.0 + c_ * R + b_ * R2 + a_ * R2 * R
            sx = np.clip(X * fac / ns + cx, 0, w - 1)
            sy = np.clip(Y * fac / ns + cy, 0, h - 1)
            xi = np.floor(sx).astype(np.int32)
            yi = np.floor(sy).astype(np.int32)
            xi = np.minimum(xi, w - 1)
            yi = np.minimum(yi, h - 1)
            xj = np.minimum(xi + 1, w - 1)
            yj = np.minimum(yi + 1, h - 1)
            fx = (sx - xi).astype(np.float32)[..., None]
            fy = (sy - yi).astype(np.float32)[..., None]
            top = arr[yi, xi].astype(np.float32) * (1.0 - fx) + arr[yi, xj].astype(np.float32) * fx
            bot = arr[yj, xi].astype(np.float32) * (1.0 - fx) + arr[yj, xj].astype(np.float32) * fx
            out[y0:y1] = np.clip(top * (1.0 - fy) + bot * fy + 0.5, 0, 255).astype(arr.dtype)
        if squeeze:
            out = out[:, :, 0]
        return Image.fromarray(out, im.mode)
    except Exception:
        traceback.print_exc()
        return im


def _mat3_inv(m):
    a, b, c = m[0]
    d, e, f = m[1]
    g, h, i = m[2]
    A = e * i - f * h
    B = -(d * i - f * g)
    C = d * h - e * g
    det = a * A + b * B + c * C
    if not math.isfinite(det) or abs(det) < 1e-12:
        return None
    return [[A / det, (c * h - b * i) / det, (b * f - c * e) / det],
            [B / det, (a * i - c * g) / det, (c * d - a * f) / det],
            [C / det, (b * g - a * h) / det, (a * e - b * d) / det]]


def _persp_geom(lines, w, h):
    """由引导线算透视校正单应矩阵和自动裁切矩形。
    引导线坐标是旋转/翻转/拉直后画布上的归一化 0..1 坐标；竖线求竖直消失点，
    横线求水平消失点，把两个消失点分别送到竖直/水平无穷远，再把结果缩放到
    同宽高比的最大居中内接矩形（避免黑边）。与前端 edPerspGeom 保持同一套算法。"""
    if not isinstance(lines, list) or w < 2 or h < 2:
        return None
    s = 0.5 * math.hypot(float(w), float(h))
    vs, hs = [], []
    for ln in lines[:4]:
        if not isinstance(ln, dict):
            continue
        try:
            x1 = max(0.0, min(1.0, float(ln.get("x1"))))
            y1 = max(0.0, min(1.0, float(ln.get("y1"))))
            x2 = max(0.0, min(1.0, float(ln.get("x2"))))
            y2 = max(0.0, min(1.0, float(ln.get("y2"))))
        except Exception:
            continue
        if abs(x2 - x1) + abs(y2 - y1) < 1e-4:
            continue
        u1, v1 = (x1 - 0.5) * w / s, (y1 - 0.5) * h / s
        u2, v2 = (x2 - 0.5) * w / s, (y2 - 0.5) * h / s
        a, b, c = v1 - v2, u2 - u1, u1 * v2 - v1 * u2
        n = math.sqrt(a * a + b * b + c * c)
        if n < 1e-9:
            continue
        a, b, c = a / n, b / n, c / n
        if str(ln.get("kind") or "").lower() == "v":
            vs.append((a, b, c))
        else:
            hs.append((a, b, c))
    if len(vs) < 2 and len(hs) < 2:
        return None

    def cross(x, y):
        return (x[1] * y[2] - x[2] * y[1],
                x[2] * y[0] - x[0] * y[2],
                x[0] * y[1] - x[1] * y[0])

    def unit(v):
        n = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
        return (v[0] / n, v[1] / n, v[2] / n) if n > 1e-12 else None

    vv = unit(cross(vs[0], vs[1])) if len(vs) >= 2 else (0.0, 1.0, 0.0)
    vh = unit(cross(hs[0], hs[1])) if len(hs) >= 2 else (1.0, 0.0, 0.0)
    if not vv or not vh:
        return None
    a, b, c = vv
    d, e, f = vh
    # 两条线的先后顺序、端点方向都会翻转消失点齐次坐标的符号；先规范符号，
    # 避免 det0<0 时整矩阵翻号把 Wd 变负、被误判成无法计算。
    if b < 0 or (abs(b) < 1e-9 and -a < 0):
        a, b, c = -a, -b, -c
    det = a * e - b * d
    if abs(det) < 1e-9:
        return None
    if det < 0:
        d, e, f = -d, -e, -f
        det = -det
    r1 = [b, -a]
    r2 = [e, -d]
    h31 = (f * b - c * e) / det
    h32 = (c * d - a * f) / det
    mat = [[r1[0], r1[1], 0.0], [r2[0], r2[1], 0.0], [h31, h32, 1.0]]

    ax, ay = w / (2.0 * s), h / (2.0 * s)
    quad = []
    for u, v in ((-ax, -ay), (ax, -ay), (ax, ay), (-ax, ay)):
        U = mat[0][0] * u + mat[0][1] * v + mat[0][2]
        V = mat[1][0] * u + mat[1][1] * v + mat[1][2]
        Wd = mat[2][0] * u + mat[2][1] * v + mat[2][2]
        if Wd <= 1e-6:
            return None
        quad.append((U / Wd, V / Wd))
    cx = sum(p[0] for p in quad) / 4.0
    cy = sum(p[1] for p in quad) / 4.0
    ratio = float(w) / float(h)
    wmax = 1e100
    for i in range(4):
        p, q = quad[i], quad[(i + 1) % 4]
        nx, ny = -(q[1] - p[1]), q[0] - p[0]
        ln = math.hypot(nx, ny)
        if ln < 1e-9:
            return None
        nx, ny = nx / ln, ny / ln
        cc = -(nx * p[0] + ny * p[1])
        if nx * cx + ny * cy + cc < 0:
            nx, ny, cc = -nx, -ny, -cc
        if cc < 0:
            if cc > -1e-7:
                cc = 0.0
            else:
                return None
        den = abs(nx) + abs(ny) / ratio
        if den > 1e-9:
            wmax = min(wmax, 2.0 * cc / den)
    if not (wmax > 1e-6) or wmax < 0.06 * (w / s):
        return None
    inv = _mat3_inv(mat)
    if not inv:
        return None
    return {"mat": mat, "inv": inv, "s": s, "wmax": wmax, "r": ratio,
            "fit": max(0.0, min(1.0, wmax * s / float(w) * 0.995))}


def _apply_perspective_correction(im, persp):
    """把画好的垂直/水平引导线校正回平行（仰拍/俯拍的透视汇聚）。"""
    if not isinstance(persp, dict):
        return im
    lines = persp.get("lines")
    if not isinstance(lines, list):
        return im
    try:
        import numpy as np
        w, h = im.size
        if w < 2 or h < 2:
            return im
        g = _persp_geom(lines, w, h)
        if not g:
            return im
        inv = g["inv"]
        s = g["s"]
        # 输出画布用同一套居中坐标（像素中心在 (i+0.5)/W）；校正后画布外区域留黑，再由 crop 裁掉（前端会自动把 crop 设成无黑边矩形）
        xs = (np.arange(w, dtype=np.float32) + 0.5 - w / 2.0) / s
        ys = (np.arange(h, dtype=np.float32) + 0.5 - h / 2.0) / s
        arr = np.asarray(im)
        if arr.ndim == 2:
            arr = arr[:, :, None]
            squeeze = True
        else:
            squeeze = False
        out = np.zeros_like(arr)
        cx, cy = (w - 1) / 2.0, (h - 1) / 2.0
        tile = 128
        for y0 in range(0, h, tile):
            y1 = min(h, y0 + tile)
            X = xs[None, :]
            Y = ys[y0:y1, None]
            wd = inv[2][0] * X + inv[2][1] * Y + inv[2][2]
            wd = np.where(np.abs(wd) < 1e-9, 1e-9, wd)
            sx0 = (inv[0][0] * X + inv[0][1] * Y + inv[0][2]) / wd * s + cx
            sy0 = (inv[1][0] * X + inv[1][1] * Y + inv[1][2]) / wd * s + cy
            inside = (sx0 >= 0) & (sx0 <= w - 1) & (sy0 >= 0) & (sy0 <= h - 1)
            sx = np.clip(sx0, 0, w - 1)
            sy = np.clip(sy0, 0, h - 1)
            xi = np.minimum(np.floor(sx).astype(np.int32), w - 1)
            yi = np.minimum(np.floor(sy).astype(np.int32), h - 1)
            xj = np.minimum(xi + 1, w - 1)
            yj = np.minimum(yi + 1, h - 1)
            fx = (sx - xi).astype(np.float32)[..., None]
            fy = (sy - yi).astype(np.float32)[..., None]
            top = arr[yi, xi].astype(np.float32) * (1.0 - fx) + arr[yi, xj].astype(np.float32) * fx
            bot = arr[yj, xi].astype(np.float32) * (1.0 - fx) + arr[yj, xj].astype(np.float32) * fx
            tile_out = np.clip(top * (1.0 - fy) + bot * fy + 0.5, 0, 255).astype(arr.dtype)
            tile_out[~inside] = 0
            if arr.shape[2] >= 4:
                tile_out[~inside, 3] = 255
            out[y0:y1] = tile_out
        if squeeze:
            out = out[:, :, 0]
        return Image.fromarray(out, im.mode)
    except Exception:
        traceback.print_exc()
        return im


TONE_KEYS = ("exp", "con", "hi", "sh", "wh", "bl", "temp", "tint", "sat", "vib", "clar", "dehaze",
             "sharp", "nrL", "nrC", "ca", "vig", "grain")
_TONE_RANGE = {"exp": (-2.0, 2.0), "con": (-100.0, 100.0), "hi": (-100.0, 100.0), "sh": (-100.0, 100.0),
               "wh": (-100.0, 100.0), "bl": (-100.0, 100.0), "temp": (-100.0, 100.0), "tint": (-100.0, 100.0),
               "sat": (-100.0, 100.0), "vib": (-100.0, 100.0), "clar": (-100.0, 100.0), "dehaze": (-100.0, 100.0),
               "sharp": (0.0, 100.0), "nrL": (0.0, 100.0), "nrC": (0.0, 100.0), "ca": (0.0, 100.0),
               "vig": (-100.0, 100.0), "grain": (0.0, 100.0)}
HSL_BANDS = ("red", "orange", "yellow", "green", "aqua", "blue", "purple", "magenta")
GRADE_ZONES = ("sh", "mid", "hi")


def _norm_tone(t):
    """把前端影调/色彩参数收进固定范围，全 0 时返回 None。"""
    if not isinstance(t, dict):
        return None
    out = {}
    for k in TONE_KEYS:
        try:
            v = float(t.get(k) or 0)
        except Exception:
            v = 0.0
        if not math.isfinite(v):
            v = 0.0
        lo, hi = _TONE_RANGE[k]
        v = max(lo, min(hi, v))
        out[k] = round(v, 4)
    if all(abs(v) < 1e-4 for v in out.values()):
        return None
    return out


CURVE_CHANNELS = ("rgb", "r", "g", "b")


def _curve_lut_pts(points):
    """把控制点收成按 x 排序的 (0..255 -> 0..255) 查找表，单调三次 Hermite 插值。"""
    pts = []
    for p in (points or [])[:16]:
        if not isinstance(p, (list, tuple)) or len(p) < 2:
            continue
        try:
            x = float(p[0]); y = float(p[1])
        except Exception:
            continue
        if not (math.isfinite(x) and math.isfinite(y)):
            continue
        pts.append((max(0.0, min(255.0, x)), max(0.0, min(255.0, y))))
    if len(pts) < 2:
        return None
    pts.sort()
    dedup = []
    for x, y in pts:
        if dedup and abs(dedup[-1][0] - x) < 1e-6:
            dedup[-1] = (x, y)
        else:
            dedup.append((x, y))
    if dedup[0][0] > 1e-6:
        dedup.insert(0, (0.0, 0.0))
    else:
        dedup[0] = (0.0, dedup[0][1])
    if dedup[-1][0] < 255.0 - 1e-6:
        dedup.append((255.0, 255.0))
    else:
        dedup[-1] = (255.0, dedup[-1][1])
    if len(dedup) < 2:
        return None
    n = len(dedup)
    xs = [p[0] for p in dedup]; ys = [p[1] for p in dedup]
    hs = [max(1e-6, xs[i + 1] - xs[i]) for i in range(n - 1)]
    ds = [(ys[i + 1] - ys[i]) / hs[i] for i in range(n - 1)]
    ms = [0.0] * n
    ms[0] = ds[0]; ms[-1] = ds[-1]
    for i in range(1, n - 1):
        if ds[i - 1] * ds[i] <= 0:
            ms[i] = 0.0
        else:
            w1 = 2.0 * hs[i] + hs[i - 1]
            w2 = hs[i] + 2.0 * hs[i - 1]
            ms[i] = (w1 + w2) / (w1 / ds[i - 1] + w2 / ds[i])
    lut = [0] * 256
    j = 0
    for xi in range(256):
        while j < n - 2 and xi > xs[j + 1]:
            j += 1
        h = hs[j]
        t = max(0.0, min(1.0, (xi - xs[j]) / h))
        t2 = t * t; t3 = t2 * t
        h00 = 2 * t3 - 3 * t2 + 1; h10 = t3 - 2 * t2 + t
        h01 = -2 * t3 + 3 * t2; h11 = t3 - t2
        v = h00 * ys[j] + h10 * h * ms[j] + h01 * ys[j + 1] + h11 * h * ms[j + 1]
        lut[xi] = int(max(0.0, min(255.0, math.floor(v + 0.5))))
    return lut


def _norm_curves(c):
    """校验四通道曲线；全为默认对角线时返回 None。"""
    if not isinstance(c, dict):
        return None
    out = {}
    for ch in CURVE_CHANNELS:
        pts = c.get(ch)
        if not isinstance(pts, (list, tuple)) or len(pts) < 2:
            continue
        clean = []
        for p in pts[:16]:
            if not isinstance(p, (list, tuple)) or len(p) < 2:
                continue
            try:
                x = float(p[0]); y = float(p[1])
            except Exception:
                continue
            if math.isfinite(x) and math.isfinite(y):
                clean.append([int(max(0, min(255, round(x)))), int(max(0, min(255, round(y))))])
        if len(clean) < 2:
            continue
        clean.sort(key=lambda q: (q[0], q[1]))
        uniq = []
        for x, y in clean:
            if uniq and uniq[-1][0] == x:
                uniq[-1] = [x, y]
            else:
                uniq.append([x, y])
        if uniq[0][0] != 0:
            uniq.insert(0, [0, 0])
        if uniq[-1][0] != 255:
            uniq.append([255, 255])
        if len(uniq) < 2 or all(x == y for x, y in uniq):
            continue
        out[ch] = uniq[:16]
    return out or None


def _apply_curves(im, curves):
    """RGB 主曲线 + 红/绿/蓝分通道曲线，在光色调整之后、局部蒙版之前应用。"""
    curves = _norm_curves(curves)
    if not curves:
        return im
    try:
        import numpy as np
        luts = {}
        for ch, pts in curves.items():
            lut = _curve_lut_pts(pts)
            if lut:
                luts[ch] = np.array(lut, dtype=np.uint8)
        if not luts:
            return im
        has_a = im.mode == "RGBA"
        alpha = np.array(im.getchannel("A")) if has_a else None
        arr = np.asarray(im.convert("RGB"))
        h, w = arr.shape[:2]
        out = np.empty((h, w, 3), dtype=np.uint8)
        rgb_lut = luts.get("rgb"); r_lut = luts.get("r"); g_lut = luts.get("g"); b_lut = luts.get("b")
        for y0 in range(0, h, 256):
            y1 = min(h, y0 + 256)
            x = arr[y0:y1]
            copied = False
            if rgb_lut is not None:
                x = rgb_lut[x]; copied = True
            if r_lut is not None:
                if not copied:
                    x = x.copy(); copied = True
                x[..., 0] = r_lut[x[..., 0]]
            if g_lut is not None:
                if not copied:
                    x = x.copy(); copied = True
                x[..., 1] = g_lut[x[..., 1]]
            if b_lut is not None:
                if not copied:
                    x = x.copy(); copied = True
                x[..., 2] = b_lut[x[..., 2]]
            out[y0:y1] = x
        res = Image.fromarray(out, "RGB")
        if has_a:
            res.putalpha(Image.fromarray(alpha, "L"))
        return res
    except Exception:
        traceback.print_exc()
        return im


def _edit_blur_maps(im):
    """生成与前端 320px 预览同尺度的模糊亮度/最暗通道图（清晰度、去朦胧、锐化共用）。"""
    try:
        import numpy as np
        rgb = im.convert("RGB")
        W, H = rgb.size
        sc = min(1.0, 320.0 / max(1, W, H))
        sw = max(2, int(round(W * sc)))
        sh = max(2, int(round(H * sc)))
        sm = rgb.resize((sw, sh), Image.Resampling.BILINEAR)
        bs = sm.filter(ImageFilter.GaussianBlur(2.2))
        a = np.asarray(bs, dtype=np.float32) / 255.0
        blur_l = 0.2126 * a[..., 0] + 0.7152 * a[..., 1] + 0.0722 * a[..., 2]
        dark = a.min(axis=2)
        return blur_l, dark, sw, sh
    except Exception:
        traceback.print_exc()
        return None, None, 0, 0


def _hsl_lut_np(hsl):
    """按前端 edApplyLook 的 8 色相带权重生成 360 项 HSL 查找表；全 0 返回 None。"""
    import numpy as np
    if not isinstance(hsl, dict):
        return None
    bands = []
    any_v = False
    for b in HSL_BANDS:
        d = hsl.get(b) if isinstance(hsl.get(b), dict) else {}
        vals = []
        for k in ("h", "s", "l"):
            try:
                v = max(-100.0, min(100.0, float(d.get(k) or 0)))
            except Exception:
                v = 0.0
            if not math.isfinite(v):
                v = 0.0
            vals.append(v)
        if any(abs(v) > 1e-4 for v in vals):
            any_v = True
        bands.append(vals)
    if not any_v:
        return None
    centers = (0.0, 30.0, 60.0, 120.0, 180.0, 240.0, 270.0, 320.0)
    out = np.zeros((360, 3), dtype=np.float32)
    for hd in range(360):
        ah = as_ = al = 0.0
        for i, c in enumerate(centers):
            dd = abs(hd - c)
            dd = min(dd, 360.0 - dd)
            w = max(0.0, min(1.0, (45.0 - dd) / 45.0))
            w = w * w * (3.0 - 2.0 * w)
            if w > 0:
                ah += bands[i][0] * w
                as_ += bands[i][1] * w
                al += bands[i][2] * w
        out[hd, 0] = ah * 30.0 / 100.0 / 360.0
        out[hd, 1] = as_ * 0.009
        out[hd, 2] = al * 0.007
    return out


def _hsv_to_rgb_py(h, s, v):
    h = ((h % 1.0) + 1.0) % 1.0
    i = int(h * 6.0)
    f = h * 6.0 - i
    p = v * (1.0 - s); q = v * (1.0 - f * s); t = v * (1.0 - (1.0 - f) * s)
    k = i % 6
    if k == 0:
        return v, t, p
    if k == 1:
        return q, v, p
    if k == 2:
        return p, v, t
    if k == 3:
        return p, q, v
    if k == 4:
        return t, p, v
    return v, p, q


def _grade_tints_np(grade):
    """前端分级着色量：HSV(h,1,.5) 与中性灰的差乘 s*0.72；无分级返回 None。"""
    if not isinstance(grade, dict):
        return None
    out = []
    any_g = False
    for z in GRADE_ZONES:
        d = grade.get(z) if isinstance(grade.get(z), dict) else {}
        try:
            h = float(d.get("h") or 0)
            s = float(d.get("s") or 0)
        except Exception:
            h = s = 0.0
        if not (math.isfinite(h) and math.isfinite(s)):
            h = s = 0.0
        h = (h % 360.0) / 360.0
        s = max(0.0, min(100.0, s)) / 100.0
        if s > 1e-4:
            any_g = True
        rr, gg, bb = _hsv_to_rgb_py(h, 1.0, 0.5)
        out.append(((rr - 0.5) * s * 0.72, (gg - 0.5) * s * 0.72, (bb - 0.5) * s * 0.72))
    return out if any_g else None


def _curve_luts_np(curves):
    curves = _norm_curves(curves)
    if not curves:
        return None
    import numpy as np
    luts = {}
    for ch, pts in curves.items():
        lut = _curve_lut_pts(pts)
        if lut:
            luts[ch] = np.array(lut, dtype=np.int32)
    return luts or None


def _apply_ca_np(arr, ca):
    """色差校正：红/蓝通道围绕画面中心做轻微径向重采样（与前端一致）。"""
    import numpy as np
    H, W = arr.shape[:2]
    k = ca * 0.0015
    out = arr.copy()
    cx = (W - 1) / 2.0; cy = (H - 1) / 2.0
    xs = np.arange(W, dtype=np.float32)
    for y0 in range(0, H, 128):
        y1 = min(H, y0 + 128)
        Y = np.arange(y0, y1, dtype=np.float32)[:, None]
        dy = Y - cy
        for ch, sc in ((0, 1.0 - k), (2, 1.0 + k)):
            sx = np.clip(cx + (xs[None, :] - cx) * sc, 0.0, W - 1.0)
            sy = np.clip(cy + dy * sc, 0.0, H - 1.0)
            xi = np.floor(sx).astype(np.int32); yi = np.floor(sy).astype(np.int32)
            xj = np.minimum(xi + 1, W - 1); yj = np.minimum(yi + 1, H - 1)
            fx = (sx - xi).astype(np.float32); fy = (sy - yi).astype(np.float32)
            a00 = arr[yi, xi, ch].astype(np.float32); a01 = arr[yi, xj, ch].astype(np.float32)
            a10 = arr[yj, xi, ch].astype(np.float32); a11 = arr[yj, xj, ch].astype(np.float32)
            top = a00 * (1.0 - fx) + a01 * fx
            bot = a10 * (1.0 - fx) + a11 * fx
            v = top * (1.0 - fy) + bot * fy
            v = np.where(np.abs(sx - cx) + np.abs(sy - cy) > 0.5, v, arr[y0:y1, :, ch].astype(np.float32))
            out[y0:y1, :, ch] = np.clip(v + 0.5, 0, 255).astype(np.uint8)
    return out


def _apply_look_base(im, tone, hsl, grade, curves, blur_maps):
    """与前端 CPU 预览一致：曝光/对比/明暗 → 饱和度/清晰度/去朦胧 → 暗角/颗粒 → HSL → 分级 → 曲线。"""
    tn = _norm_tone(tone)
    hlut = _hsl_lut_np(hsl)
    gtints = _grade_tints_np(grade)
    luts = _curve_luts_np(curves)
    if not tn and hlut is None and gtints is None and luts is None:
        return im, False
    try:
        import numpy as np
        has_a = im.mode == "RGBA"
        alpha = np.array(im.getchannel("A")) if has_a else None
        arr = np.asarray(im.convert("RGB"))
        H, W = arr.shape[:2]
        t = tn or {k: 0.0 for k in TONE_KEYS}
        exp = t["exp"]; con = t["con"] / 100.0
        hi = t["hi"] / 100.0; sh = t["sh"] / 100.0
        wh = t["wh"] / 100.0; bl = t["bl"] / 100.0
        temp = t["temp"] / 100.0; tint = t["tint"] / 100.0
        sat = t["sat"] / 100.0; vib = t["vib"] / 100.0
        clar = t["clar"] / 100.0; dehaze = t["dehaze"] / 100.0
        ca = t["ca"] / 100.0; vig = t["vig"] / 100.0; grain = t["grain"] / 100.0
        doCA = abs(ca) > 1e-4
        if doCA:
            arr = _apply_ca_np(arr, ca)
        blur_l, dark, sw, sh_b = blur_maps
        gains = np.array((1.0 + 0.28 * temp + 0.10 * tint,
                          1.0 + 0.04 * temp - 0.22 * tint,
                          1.0 - 0.28 * temp + 0.10 * tint), dtype=np.float32)
        doWB = abs(temp) > 1e-4 or abs(tint) > 1e-4
        doEV = abs(exp) > 1e-4
        doCon = abs(con) > 1e-4
        doHS = any(abs(v) > 1e-4 for v in (hi, sh, wh, bl))
        doSV = abs(sat) > 1e-4 or abs(vib) > 1e-4
        doClar = abs(clar) > 1e-4
        doDH = abs(dehaze) > 1e-4
        doVig = abs(vig) > 1e-4
        doGrain = grain > 1e-4
        evMul = float(2.0 ** exp)
        conFac = float(1.0 + 0.75 * con)
        conA = float(2.4 * con)
        conT = float(math.tanh(conA)) if con > 0 else 1.0
        x_idx = (np.arange(W, dtype=np.float32) + 0.5) / max(1, W)
        vx = (x_idx - 0.5) * 2.0
        x_small = np.minimum(sw - 1, np.floor(x_idx * sw).astype(np.int32)) if sw else None
        out = np.empty((H, W, 3), dtype=np.uint8)
        for y0 in range(0, H, 128):
            y1 = min(H, y0 + 128)
            x = arr[y0:y1].astype(np.float32) / 255.0
            Lpre = None
            if tn:
                if doWB:
                    x = x * gains[None, None, :]
                if doEV:
                    x = x * evMul
                if doCon:
                    if con > 0:
                        x = 0.5 + 0.5 * np.tanh(conA * (2.0 * x - 1.0)) / conT
                    else:
                        x = 0.5 + (x - 0.5) * conFac
                Lraw = 0.2126 * x[..., 0] + 0.7152 * x[..., 1] + 0.0722 * x[..., 2]
                L = np.clip(Lraw, 0.0, 1.0)
                Lden = np.minimum(1.0, Lraw)
                if doHS:
                    if abs(hi) > 1e-4:
                        tt = np.clip((L - 0.55) / 0.45, 0.0, 1.0)
                        ww = tt * tt * (3.0 - 2.0 * tt)
                        if hi < 0:
                            L = L * (1.0 + hi * 0.16 * ww)
                        else:
                            L = L + hi * 0.16 * ww * (1.0 - L)
                    if abs(sh) > 1e-4:
                        tt = np.clip(L / 0.50, 0.0, 1.0)
                        ww = 1.0 - tt * tt * (3.0 - 2.0 * tt)
                        if sh < 0:
                            L = L * (1.0 + sh * 0.30 * ww)
                        else:
                            L = L + sh * 0.30 * ww * (1.0 - L)
                    if abs(wh) > 1e-4:
                        tt = np.clip((L - 0.65) / 0.35, 0.0, 1.0)
                        ww = tt * tt * (3.0 - 2.0 * tt)
                        if wh < 0:
                            L = L * (1.0 + wh * 0.35 * ww)
                        else:
                            L = L + wh * 0.35 * ww * (1.0 - L)
                    if abs(bl) > 1e-4:
                        tt = np.clip(L / 0.35, 0.0, 1.0)
                        ww = 1.0 - tt * tt * (3.0 - 2.0 * tt)
                        if bl < 0:
                            L = L * np.maximum(0.05, 1.0 + bl * 0.75 * ww)
                        else:
                            L = L + bl * 0.75 * ww * (1.0 - L)
                    L = np.clip(L, 0.0, 1.0)
                    dl = L - Lden
                    x = x + dl[..., None]
                if doEV or doCon or doHS:
                    m = x > 0.95
                    if m.any():
                        x = np.where(m, 0.95 + 0.045 * (1.0 - np.exp(-np.maximum(0.0, x - 0.95) / 0.045)), x)
                x = np.clip(x, 0.0, 1.0)
                Lpre = 0.2126 * x[..., 0] + 0.7152 * x[..., 1] + 0.0722 * x[..., 2]
                if doSV:
                    mx = x.max(axis=2); mn = x.min(axis=2)
                    cs = np.where(mx > 1e-4, (mx - mn) / np.maximum(mx, 1e-4), 0.0)
                    fac = 1.0 + 0.85 * sat + 0.90 * vib * (1.0 - cs)
                    fac = np.clip(fac, 0.0, 3.0)
                    if sat <= -0.999:
                        fac = np.zeros_like(fac)
                    x = Lpre[..., None] + (x - Lpre[..., None]) * fac[..., None]
                if (doClar or doDH) and blur_l is not None and sw and sh_b:
                    ys = np.minimum(sh_b - 1, np.floor((np.arange(y0, y1, dtype=np.float32) + 0.5) / max(1, H) * sh_b).astype(np.int32))[:, None]
                    blr = blur_l[ys, x_small[None, :]]
                    if doClar:
                        dd = (Lpre - blr) * (clar * 0.9)
                        x = x + dd[..., None]
                    if doDH:
                        dk = dark[ys, x_small[None, :]][..., None]
                        if dehaze > 0:
                            kk2 = np.clip(dehaze * 0.75 * dk, 0.0, 0.70)
                            x = (x - kk2) / (1.0 - kk2)
                        else:
                            x = x * (1.0 + dehaze * 0.40) + (-dehaze) * 0.10
                if doVig:
                    yn = (np.arange(y0, y1, dtype=np.float32) + 0.5) / max(1, H)
                    dy = (yn - 0.5) * 2.0
                    vd = np.sqrt(vx[None, :] ** 2 + dy[:, None] ** 2) / 1.41421356
                    sm = np.clip((vd - 0.35) / 0.65, 0.0, 1.0)
                    sm = sm * sm * (3.0 - 2.0 * sm)
                    vf = np.clip(1.0 - vig * 0.65 * sm, 0.3, 1.8)
                    x = x * vf[..., None]
                if doGrain:
                    yy = (np.arange(y0, y1, dtype=np.uint64)[:, None] + 1)
                    xx = (np.arange(W, dtype=np.uint64)[None, :] + 1)
                    hh = (xx * 374761393 + yy * 668265263) & 0xFFFFFFFF
                    hh = ((hh ^ (hh >> 13)) * 1274126177) & 0xFFFFFFFF
                    hh = (hh ^ (hh >> 16)) & 0xFFFFFFFF
                    nz = (hh.astype(np.float64) / 4294967295.0 - 0.5) * grain * 0.16
                    x = x + nz[..., None].astype(np.float32)
            if hlut is not None:
                r, g, b = x[..., 0], x[..., 1], x[..., 2]
                mx = np.maximum(np.maximum(r, g), b)
                mn = np.minimum(np.minimum(r, g), b)
                dd = mx - mn
                hh = np.zeros_like(mx)
                nz = dd > 1e-5
                rm = nz & (mx == r)
                gm = nz & (mx == g) & ~rm
                bm = nz & (mx == b) & ~rm & ~gm
                hh = np.where(rm, ((g - b) / np.maximum(dd, 1e-5)) % 6.0, hh)
                hh = np.where(gm, (b - r) / np.maximum(dd, 1e-5) + 2.0, hh)
                hh = np.where(bm, (r - g) / np.maximum(dd, 1e-5) + 4.0, hh)
                hh = hh / 6.0
                hh = np.where(hh < 0, hh + 1.0, hh)
                cwt = np.clip((dd - 0.045) / 0.175, 0.0, 1.0)
                cwt = cwt * cwt * (3.0 - 2.0 * cwt)
                hd = np.floor(hh * 360.0).astype(np.int32) % 360
                nh = hh + hlut[hd, 0] * cwt
                nh = nh - np.floor(nh)
                ns = np.where(mx > 1e-5, dd / np.maximum(mx, 1e-5), 0.0) * (1.0 + hlut[hd, 1] * cwt)
                ns = np.clip(ns, 0.0, 1.0)
                nv = np.clip(mx * (1.0 + hlut[hd, 2] * cwt), 0.0, 1.0)
                h6 = nh * 6.0
                ii = np.floor(h6).astype(np.int32)
                ff = h6 - ii
                pv = nv * (1.0 - ns); qv = nv * (1.0 - ff * ns); tv = nv * (1.0 - (1.0 - ff) * ns)
                k6 = ii % 6
                rr = np.select([k6 == 0, k6 == 1, k6 == 2, k6 == 3, k6 == 4, k6 == 5], [nv, qv, pv, pv, tv, nv], default=nv)
                gg = np.select([k6 == 0, k6 == 1, k6 == 2, k6 == 3, k6 == 4, k6 == 5], [tv, nv, nv, qv, pv, pv], default=nv)
                bb = np.select([k6 == 0, k6 == 1, k6 == 2, k6 == 3, k6 == 4, k6 == 5], [pv, pv, tv, nv, nv, qv], default=nv)
                x = np.stack([rr, gg, bb], axis=-1)
            if gtints is not None:
                lc = np.clip(0.2126 * x[..., 0] + 0.7152 * x[..., 1] + 0.0722 * x[..., 2], 0.0, 1.0)
                wsh = (1.0 - lc) * (1.0 - lc); whi = lc * lc; wmid = np.clip(4.0 * lc * (1.0 - lc), 0.0, 1.0)
                for zi, wgt in enumerate((wsh, wmid, whi)):
                    tr, tg, tb = gtints[zi]
                    if abs(tr) + abs(tg) + abs(tb) > 1e-12:
                        x[..., 0] += tr * wgt; x[..., 1] += tg * wgt; x[..., 2] += tb * wgt
            if luts is not None:
                x = np.clip(x, 0.0, 1.0)
                if "rgb" in luts:
                    idx = np.floor(x * 255.0 + 0.5).astype(np.int32)
                    x = luts["rgb"][idx] / 255.0
                for ch_i, ch in ((0, "r"), (1, "g"), (2, "b")):
                    if ch in luts:
                        idx = np.floor(np.clip(x[..., ch_i], 0.0, 1.0) * 255.0 + 0.5).astype(np.int32)
                        x[..., ch_i] = luts[ch][idx] / 255.0
            out[y0:y1] = np.clip(x * 255.0 + 0.5, 0.0, 255.0).astype(np.uint8)
        res = Image.fromarray(out, "RGB")
        if has_a:
            res.putalpha(Image.fromarray(alpha, "L"))
        return res, True
    except Exception:
        traceback.print_exc()
        return im, False


def _norm_hsl_grade(hsl, grade):
    """HSL 分色（8 个色相带 × 色相/饱和度/明度）与阴影/中间调/高光色彩分级。"""
    nh = {}
    if isinstance(hsl, dict):
        any_h = False
        for b in HSL_BANDS:
            d = hsl.get(b)
            if not isinstance(d, dict):
                continue
            vals = []
            for k in ("h", "s", "l"):
                try:
                    v = max(-100.0, min(100.0, float(d.get(k) or 0)))
                except Exception:
                    v = 0.0
                if not math.isfinite(v):
                    v = 0.0
                vals.append(round(v, 2))
            if any(abs(v) > 1e-3 for v in vals):
                any_h = True
                nh[b] = {"h": vals[0], "s": vals[1], "l": vals[2]}
        if not any_h:
            nh = {}
    ng = {}
    if isinstance(grade, dict):
        any_g = False
        for z in GRADE_ZONES:
            d = grade.get(z)
            if not isinstance(d, dict):
                continue
            try:
                h = float(d.get("h") or 0)
                s = float(d.get("s") or 0)
            except Exception:
                continue
            if not (math.isfinite(h) and math.isfinite(s)):
                continue
            h = h % 360.0
            s = max(0.0, min(100.0, s))
            if s > 1e-3:
                any_g = True
                ng[z] = {"h": round(h, 2), "s": round(s, 2)}
        if not any_g:
            ng = {}
    return (nh or None), (ng or None)


def _hue_rgb_np(hdeg):
    """0..360 色相 → RGB 三向量（向量化）。"""
    import numpy as np
    h = (np.asarray(hdeg, dtype=np.float32) % 360.0) / 60.0
    r = np.clip(np.abs(h - 3.0) - 1.0, 0.0, 1.0)
    g = np.clip(2.0 - np.abs(h - 2.0), 0.0, 1.0)
    b = np.clip(2.0 - np.abs(h - 4.0), 0.0, 1.0)
    return r, g, b


def _apply_detail_ops(im, tone, blur_maps=None):
    """明度/色彩降噪与锐化；与前端一致，使用输入图的 320px 模糊亮度。"""
    tone = _norm_tone(tone)
    if not tone:
        return im
    nrL = tone["nrL"] / 100.0; nrC = tone["nrC"] / 100.0; sharp = tone["sharp"] / 100.0
    if nrL < 1e-4 and nrC < 1e-4 and sharp < 1e-4:
        return im
    try:
        import numpy as np
        has_a = im.mode == "RGBA"
        alpha = np.array(im.getchannel("A")) if has_a else None
        arr = np.asarray(im.convert("RGB"))
        H, W = arr.shape[:2]
        if blur_maps is None or blur_maps[0] is None:
            blur_maps = _edit_blur_maps(im)
        blur_l, _dark, sw, sh = blur_maps
        if blur_l is None or not sw or not sh:
            return im
        xs = np.minimum(sw - 1, np.floor((np.arange(W, dtype=np.float32) + 0.5) / max(1, W) * sw).astype(np.int32))
        out = np.empty((H, W, 3), dtype=np.uint8)
        for y0 in range(0, H, 128):
            y1 = min(H, y0 + 128)
            ys = np.minimum(sh - 1, np.floor((np.arange(y0, y1, dtype=np.float32) + 0.5) / max(1, H) * sh).astype(np.int32))[:, None]
            blr = blur_l[ys, xs[None, :]]
            x = arr[y0:y1].astype(np.float32) / 255.0
            ll = 0.2126 * x[..., 0] + 0.7152 * x[..., 1] + 0.0722 * x[..., 2]
            if nrL > 1e-4:
                dd = (blr - ll) * (nrL * 0.8)
                x = x + dd[..., None]
                ll = 0.2126 * x[..., 0] + 0.7152 * x[..., 1] + 0.0722 * x[..., 2]
            if nrC > 1e-4:
                fc = max(0.0, min(1.0, 1.0 - nrC * 0.7))
                x = ll[..., None] + (x - ll[..., None]) * fc
                ll = 0.2126 * x[..., 0] + 0.7152 * x[..., 1] + 0.0722 * x[..., 2]
            if sharp > 1e-4:
                dd = (ll - blr) * (sharp * 1.1)
                x = x + dd[..., None]
            out[y0:y1] = np.clip(x * 255.0 + 0.5, 0.0, 255.0).astype(np.uint8)
        res = Image.fromarray(out, "RGB")
        if has_a:
            res.putalpha(Image.fromarray(alpha, "L"))
        return res
    except Exception:
        traceback.print_exc()
        return im


def _apply_filmic_knee(im):
    """前端最后一次高光肩部/暗部抬升：x>.95 或 x<.02 做平滑压缩后量化。"""
    try:
        import numpy as np
        has_a = im.mode == "RGBA"
        alpha = np.array(im.getchannel("A")) if has_a else None
        arr = np.asarray(im.convert("RGB"))
        H, W = arr.shape[:2]
        out = np.empty((H, W, 3), dtype=np.uint8)
        for y0 in range(0, H, 256):
            y1 = min(H, y0 + 256)
            x = arr[y0:y1].astype(np.float32) / 255.0
            hi = x > 0.95
            lo = x < 0.02
            if hi.any():
                x = np.where(hi, 0.95 + 0.045 * (1.0 - np.exp(-(x - 0.95) / 0.045)), x)
            if lo.any():
                x = np.where(lo, 0.02 * np.exp((x - 0.02) / 0.02), x)
            out[y0:y1] = np.clip(x * 255.0 + 0.5, 0.0, 255.0).astype(np.uint8)
        res = Image.fromarray(out, "RGB")
        if has_a:
            res.putalpha(Image.fromarray(alpha, "L"))
        return res
    except Exception:
        traceback.print_exc()
        return im


def _smoothstep_np(edge0, edge1, x):
    import numpy as np
    t = np.clip((x - edge0) / max(1e-6, edge1 - edge0), 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def _apply_local_masks(im, masks):
    """线性渐变 / 径向渐变 / 画笔局部调整（曝光/色温/饱和/清晰度/锐化，坐标相对裁剪后的成片）。"""
    if not isinstance(masks, list) or not masks:
        return im
    try:
        import numpy as np
        has_a = im.mode == "RGBA"
        alpha = np.array(im.getchannel("A")) if has_a else None
        arr = np.asarray(im.convert("RGB")).copy()
        h, w = arr.shape[:2]
        yy = (np.arange(h, dtype=np.float32) + 0.5) / max(1, h)
        xx = (np.arange(w, dtype=np.float32) + 0.5) / max(1, w)
        blur_l = None
        for m in masks[:8]:
            if not isinstance(m, dict):
                continue
            try:
                if abs(float(m.get("clar") or 0)) > 1e-4 or abs(float(m.get("sharp") or 0)) > 1e-4:
                    sm = im.convert("RGB").copy()
                    sm.thumbnail((512, 512), Image.Resampling.BILINEAR)
                    bs = sm.filter(ImageFilter.GaussianBlur(2.2))
                    blur_l = np.asarray(bs.convert("L").resize((w, h), Image.Resampling.BILINEAR),
                                        dtype=np.float32) / 255.0
                    break
            except Exception:
                pass
        for m in masks[:8]:
            if not isinstance(m, dict):
                continue
            kind = m.get("kind")
            invert = bool(m.get("invert"))
            try:
                ev = max(-2.0, min(2.0, float(m.get("exp") or 0)))
                mt = max(-100.0, min(100.0, float(m.get("temp") or 0))) / 100.0
                ms = max(-100.0, min(100.0, float(m.get("sat") or 0))) / 100.0
                mc = max(-100.0, min(100.0, float(m.get("clar") or 0))) / 100.0
                msh = max(0.0, min(100.0, float(m.get("sharp") or 0))) / 100.0
            except Exception:
                continue
            if all(abs(v) < 1e-4 for v in (ev, mt, ms, mc, msh)):
                continue
            mask_full = None
            if kind == "brush":
                strokes = m.get("strokes") if isinstance(m.get("strokes"), list) else []
                if not strokes:
                    continue
                try:
                    mask_im = Image.new("L", (w, h), 0)
                    drw = ImageDraw.Draw(mask_im)
                    sc = max(0.2, min(4.0, float(m.get("scale") or 1)))
                    mmin = min(w, h)
                    for st in strokes[:40]:
                        if not isinstance(st, dict):
                            continue
                        pts = st.get("points") if isinstance(st.get("points"), list) else []
                        rr = max(0.002, min(0.5, float(st.get("r") or 0.05) * sc)) * mmin
                        pxy = []
                        for p in pts[:200]:
                            if isinstance(p, (list, tuple)) and len(p) >= 2:
                                try:
                                    px = max(0, min(w - 1, int(round(float(p[0]) * w))))
                                    py = max(0, min(h - 1, int(round(float(p[1]) * h))))
                                    pxy.append((px, py))
                                except Exception:
                                    pass
                        if not pxy:
                            continue
                        wdt = max(2, int(round(rr * 2)))
                        if len(pxy) >= 2:
                            drw.line(pxy, fill=255, width=wdt, joint="curve")
                        for qx, qy in pxy:
                            drw.ellipse((qx - rr, qy - rr, qx + rr, qy + rr), fill=255)
                    fe = max(0.02, min(1.0, float(m.get("feather") or 0.35)))
                    mask_im = mask_im.filter(ImageFilter.GaussianBlur(max(0.6, fe * 2.0)))
                    mask_full = np.asarray(mask_im, dtype=np.float32) / 255.0
                    if invert:
                        mask_full = 1.0 - mask_full
                except Exception:
                    traceback.print_exc()
                    continue
            if kind == "linear":
                try:
                    ax = max(0.0, min(1.0, float(m.get("x1")))); ay = max(0.0, min(1.0, float(m.get("y1"))))
                    bx = max(0.0, min(1.0, float(m.get("x2")))); by = max(0.0, min(1.0, float(m.get("y2"))))
                except Exception:
                    continue
                dx = bx - ax; dy = by - ay; den = dx * dx + dy * dy
                if den < 1e-8:
                    continue
            elif kind == "radial":
                try:
                    cx = max(0.0, min(1.0, float(m.get("cx")))); cy = max(0.0, min(1.0, float(m.get("cy"))))
                    rx = max(0.004, min(1.0, float(m.get("rx")))); ry = max(0.004, min(1.0, float(m.get("ry"))))
                except Exception:
                    continue
                feather = max(0.02, min(1.0, float(m.get("feather") or 0.35)))
                rxi = max(0.01, 1.0 - feather)
            elif kind != "brush":
                continue
            tile = 160
            for y0 in range(0, h, tile):
                y1 = min(h, y0 + tile)
                if kind == "brush":
                    mask = mask_full[y0:y1]
                else:
                    Y = yy[y0:y1, None]
                    X = xx[None, :]
                    if kind == "linear":
                        t = np.clip(((X - ax) * dx + (Y - ay) * dy) / den, 0.0, 1.0)
                        mask = t * t * (3.0 - 2.0 * t)
                    else:
                        d = np.sqrt(((X - cx) / rx) ** 2 + ((Y - cy) / ry) ** 2)
                        mask = 1.0 - _smoothstep_np(rxi, 1.0, d)
                    if invert:
                        mask = 1.0 - mask
                x = arr[y0:y1].astype(np.float32) / 255.0
                if abs(ev) > 1e-4:
                    x = x * (2.0 ** (ev * mask))[..., None]
                if abs(mt) > 1e-4:
                    g = np.array((1.0 + 0.28 * mt, 1.0 + 0.04 * mt, 1.0 - 0.28 * mt), dtype=np.float32)
                    x = x * (1.0 + (g - 1.0)[None, None, :] * mask[..., None])
                if abs(ms) > 1e-4:
                    L = 0.2126 * x[..., 0] + 0.7152 * x[..., 1] + 0.0722 * x[..., 2]
                    fac = np.clip(1.0 + 0.85 * ms * mask, 0.0, 3.0)
                    x = L[..., None] + (x - L[..., None]) * fac[..., None]
                if (abs(mc) > 1e-4 or abs(msh) > 1e-4) and blur_l is not None:
                    L = 0.2126 * x[..., 0] + 0.7152 * x[..., 1] + 0.0722 * x[..., 2]
                    amt = (mc * 0.90 + msh * 0.85) * mask
                    x = x + ((L - blur_l[y0:y1]) * amt)[..., None]
                arr[y0:y1] = np.clip(x * 255.0 + 0.5, 0.0, 255.0).astype(np.uint8)
        res = Image.fromarray(arr, "RGB")
        if has_a:
            res.putalpha(Image.fromarray(alpha, "L"))
        return res
    except Exception:
        traceback.print_exc()
        return im


def _apply_spot_ops(im, spots):
    """污点修复（邻域扩散填补）与去红眼；坐标是裁剪后成片的归一化坐标。"""
    if not isinstance(spots, list) or not spots:
        return im
    try:
        import numpy as np
        arr = np.array(im)
        h, w = arr.shape[:2]
        for s in spots[:40]:
            if not isinstance(s, dict):
                continue
            try:
                sx = max(0.0, min(1.0, float(s.get("x")))); sy = max(0.0, min(1.0, float(s.get("y"))))
                sr = max(0.003, min(0.25, float(s.get("r") or 0.03)))
            except Exception:
                continue
            mode = "red" if str(s.get("mode") or "heal") == "red" else "heal"
            px, py = sx * w, sy * h
            rad = max(2.0, min(240.0, sr * min(w, h)))
            x0 = max(0, int(px - rad * 1.7)); x1 = min(w, int(px + rad * 1.7) + 1)
            y0 = max(0, int(py - rad * 1.7)); y1 = min(h, int(py + rad * 1.7) + 1)
            if x1 - x0 < 2 or y1 - y0 < 2:
                continue
            gy, gx = np.mgrid[y0:y1, x0:x1]
            dist = np.hypot(gx - px, gy - py)
            disk = dist <= rad
            if not disk.any():
                continue
            patch = arr[y0:y1, x0:x1, :3].astype(np.float32)
            if mode == "red":
                rm = disk & (patch[..., 0] > patch[..., 1] * 1.25) & (patch[..., 0] > patch[..., 2] * 1.25) & (patch[..., 0] > 55)
                if rm.any():
                    neutral = (patch[..., 1] + patch[..., 2]) * 0.42
                    patch[..., 0] = np.where(rm, neutral, patch[..., 0])
                    patch[..., 1] = np.where(rm, patch[..., 1] * 0.78, patch[..., 1])
                    patch[..., 2] = np.where(rm, patch[..., 2] * 0.78, patch[..., 2])
                    arr[y0:y1, x0:x1, :3] = np.clip(patch + 0.5, 0, 255).astype(np.uint8)
                continue
            p = patch.copy()
            inn = dist <= rad * 0.96
            ring = (dist > rad * 1.02) & (dist <= rad * 1.65)
            if ring.any():
                p[inn] = patch[ring].mean(axis=0)
            iters = max(12, min(80, int(rad * 1.2)))
            for _ in range(iters):
                nb = (np.roll(p, 1, 0) + np.roll(p, -1, 0) + np.roll(p, 1, 1) + np.roll(p, -1, 1)) * 0.25
                p[inn] = nb[inn]
            a = np.clip((rad - dist) / max(1.0, rad * 0.35), 0.0, 1.0)
            a = a * a * (3.0 - 2.0 * a)
            blended = patch * (1.0 - a[..., None]) + p * a[..., None]
            arr[y0:y1, x0:x1, :3] = np.clip(blended + 0.5, 0, 255).astype(np.uint8)
        return Image.fromarray(arr, im.mode)
    except Exception:
        traceback.print_exc()
        return im


def _apply_edit_ops(im, ops):
    """把一组归一化编辑参数作用到已摆正、已转成 RGB/RGBA 的图片上。"""
    ops = ops if isinstance(ops, dict) else {}
    if isinstance(ops.get("dist"), dict):
        im = _apply_lens_distortion(im, ops.get("dist"))
    try:
        rot = (int(round(float(ops.get("rot") or 0) / 90.0)) * 90) % 360
    except Exception:
        rot = 0
    try:
        angle = max(-15.0, min(15.0, float(ops.get("angle") or 0)))
    except Exception:
        angle = 0.0
    flip_h = bool(ops.get("flipH"))
    flip_v = bool(ops.get("flipV"))
    crop = ops.get("crop") or {}
    try:
        cx = max(0.0, min(1.0, float(crop.get("x", 0))))
        cy = max(0.0, min(1.0, float(crop.get("y", 0))))
        cw = max(0.001, min(1.0, float(crop.get("w", 1))))
        ch = max(0.001, min(1.0, float(crop.get("h", 1))))
    except Exception:
        cx, cy, cw, ch = 0.0, 0.0, 1.0, 1.0
    cx = min(cx, 1.0 - 0.001)
    cy = min(cy, 1.0 - 0.001)
    cw = min(cw, 1.0 - cx)
    ch = min(ch, 1.0 - cy)

    # 1) 旋转（顺时针 deg，Pillow 正角为逆时针）
    deg = (rot + angle) % 360.0
    if abs(angle) < 1e-6 and rot % 90 == 0:
        if rot == 90:
            im = im.transpose(Image.Transpose.ROTATE_270)
        elif rot == 180:
            im = im.transpose(Image.Transpose.ROTATE_180)
        elif rot == 270:
            im = im.transpose(Image.Transpose.ROTATE_90)
    elif abs(deg) > 1e-6:
        fill = (0, 0, 0, 0) if im.mode == "RGBA" else (0, 0, 0)
        im = im.rotate(-deg, resample=Image.Resampling.BICUBIC, expand=True, fillcolor=fill)

    # 2) 翻转（作用在旋转后的整张扩展画布上，和前端一致）
    if flip_h:
        im = ImageOps.mirror(im)
    if flip_v:
        im = ImageOps.flip(im)

    # 2.5) 引导线透视校正（镜头畸变后、裁剪前；与前端预览顺序一致）
    if isinstance(ops.get("persp"), dict):
        im = _apply_perspective_correction(im, ops.get("persp"))

    # 3) 按归一化坐标裁剪（相对校正后的扩展画布）
    wc, hc = im.size
    left = max(0, min(wc - 1, int(round(cx * wc))))
    top = max(0, min(hc - 1, int(round(cy * hc))))
    right = max(left + 1, min(wc, int(round((cx + cw) * wc))))
    bottom = max(top + 1, min(hc, int(round((cy + ch) * hc))))
    if (left, top, right, bottom) != (0, 0, wc, hc):
        im = im.crop((left, top, right, bottom))
    # 4) 与前端预览同一管线：光色/HSL/分级/曲线（浮点连续）→ 局部蒙版 → 污点修复 → 降噪/锐化 → 末端肩部压缩
    tone = ops.get("tone")
    tn = _norm_tone(tone) or {}
    need_blur = any(abs(tn.get(k, 0.0)) > 1e-4 for k in ("clar", "dehaze", "nrL", "nrC", "sharp"))
    blur_maps = _edit_blur_maps(im) if need_blur else (None, None, 0, 0)
    im, any_look = _apply_look_base(im, tone, ops.get("hsl"), ops.get("grade"), ops.get("curves"), blur_maps)
    masks = ops.get("masks") if isinstance(ops.get("masks"), list) else []
    spots = ops.get("spots") if isinstance(ops.get("spots"), list) else []
    if masks:
        im = _apply_local_masks(im, masks)
    if spots:
        im = _apply_spot_ops(im, spots)
    if tn:
        im = _apply_detail_ops(im, tone, blur_maps)
    if any_look or masks or spots:
        im = _apply_filmic_knee(im)
    return im


def _is_pure_rotate_ops(ops):
    """只做 90° 整倍旋转、没有裁剪/扶正/翻转/调色等其他编辑。"""
    try:
        if int(ops.get("rot") or 0) not in (90, 180, 270):
            return False
        if abs(float(ops.get("angle") or 0)) > 1e-6:
            return False
        if ops.get("flipH") or ops.get("flipV"):
            return False
        crop = ops.get("crop") or {}
        for k, dv in (("x", 0.0), ("y", 0.0), ("w", 1.0), ("h", 1.0)):
            if abs(float(crop.get(k, dv)) - dv) > 1e-5:
                return False
        return not (set(ops.keys()) - {"rot", "angle", "flipH", "flipV", "crop"})
    except Exception:
        return False


def _heif_boxes(buf, start, end):
    """遍历 ISO BMFF box，返回 [(起始偏移, 大小, 类型, 头长度), ...]。"""
    res = []
    p = start
    while p + 8 <= end:
        sz, typ = struct.unpack_from(">I4s", buf, p)
        hdr = 8
        if sz == 1:
            if p + 16 > end:
                raise ValueError("heif box header truncated")
            sz = struct.unpack_from(">Q", buf, p + 8)[0]
            hdr = 16
        elif sz == 0:
            sz = end - p
        if sz < hdr or p + sz > end:
            raise ValueError("heif box size invalid")
        res.append((p, sz, typ, hdr))
        p += sz
    return res


def _heif_find(boxes, typ):
    for b in boxes:
        if b[2] == typ:
            return b
    return None


def _heif_parse_meta(buf):
    top = _heif_boxes(buf, 0, len(buf))
    meta = _heif_find(top, b"meta")
    if not meta:
        raise ValueError("heif meta missing")
    mo, msz, _, mh = meta
    if mh != 8:
        raise ValueError("heif meta header invalid")
    kids = _heif_boxes(buf, mo + 12, mo + msz)
    pitm = _heif_find(kids, b"pitm")
    iprp = _heif_find(kids, b"iprp")
    iloc = _heif_find(kids, b"iloc")
    if not (pitm and iprp and iloc):
        raise ValueError("heif meta boxes missing")
    pv = buf[pitm[0] + 8]
    pid = struct.unpack_from(">H" if pv == 0 else ">I", buf, pitm[0] + 12)[0]
    iprp_kids = _heif_boxes(buf, iprp[0] + 8, iprp[0] + iprp[1])
    ipco = _heif_find(iprp_kids, b"ipco")
    ipma = _heif_find(iprp_kids, b"ipma")
    if not (ipco and ipma):
        raise ValueError("heif iprp boxes missing")
    return top, meta, kids, pid, iprp, ipco, ipma, iloc


def _heif_ipma_read(buf, ipma):
    """解析 ipma，返回 (version, flags, [(item_id, [association word...])], 结构信息)。"""
    o, sz, _, _ = ipma
    q = o + 8
    if q + 8 > o + sz:
        raise ValueError("ipma truncated")
    vf = buf[q]
    flags = int.from_bytes(buf[q + 1:q + 4], "big")
    q += 4
    cnt = struct.unpack_from(">I", buf, q)[0]
    q += 4
    entries = []
    assoc_bytes = 2 if (flags & 1) else 1
    for _ in range(cnt):
        iid = struct.unpack_from(">H" if vf < 1 else ">I", buf, q)[0]
        q += 2 if vf < 1 else 4
        acp = q
        ac = buf[q]
        q += 1
        acs = []
        for _k in range(ac):
            if assoc_bytes == 2:
                v = struct.unpack_from(">H", buf, q)[0]
            else:
                v = buf[q]
            acs.append(v)
            q += assoc_bytes
        entries.append((iid, acs, acp, q))
    if q != o + sz:
        raise ValueError("ipma length mismatch")
    return vf, flags, entries, assoc_bytes


def _heif_props(buf, ipco):
    props = []
    p = ipco[0] + 8
    end = ipco[0] + ipco[1]
    while p < end:
        if p + 8 > end:
            raise ValueError("ipco truncated")
        sz, typ = struct.unpack_from(">I4s", buf, p)
        if sz < 8 or p + sz > end:
            raise ValueError("ipco property invalid")
        props.append((typ, p, sz))
        p += sz
    return props


def _heif_irot_angle(buf):
    """读取主图 irot 的逆时针 90° 步数（0..3）；没有 irot 返回 None。"""
    _top, _meta, _kids, pid, _iprp, ipco, ipma, _iloc = _heif_parse_meta(buf)
    props = _heif_props(buf, ipco)
    vf, flags, entries, _ab = _heif_ipma_read(buf, ipma)
    wordmask = 0x7fff if (flags & 1) else 0x7f
    for iid, acs, _acp, _end in entries:
        if iid != pid:
            continue
        for v in acs:
            pi = v & wordmask
            if 1 <= pi <= len(props) and props[pi - 1][0] == b"irot":
                return buf[props[pi - 1][1] + 8] & 3
    return None


def _heif_irot_rotate_inplace(path, rot_cw):
    """HEIF 纯旋转：不改像素编码，只给主图写入/更新 irot 旋转属性（毫秒级，无损）。
    rot_cw 为顺时针 90/180/270；已有 irot 时在其基础上叠加。"""
    with open(path, "rb") as f:
        buf = bytearray(f.read())
    _top, meta, kids, pid, iprp, ipco, ipma, iloc = _heif_parse_meta(buf)
    props = _heif_props(buf, ipco)
    vf, flags, entries, ab = _heif_ipma_read(buf, ipma)
    wordmask = 0x7fff if (flags & 1) else 0x7f
    cur = None
    cur_pos = None
    for iid, acs, _acp, _end in entries:
        if iid != pid:
            continue
        for v in acs:
            pi = v & wordmask
            if 1 <= pi <= len(props) and props[pi - 1][0] == b"irot":
                cur = buf[props[pi - 1][1] + 8] & 3
                cur_pos = props[pi - 1][1] + 8
        break
    step = (int(rot_cw) // 90) % 4
    if step not in (1, 3, 2):
        raise ValueError("invalid rotation")
    if cur is not None:
        new_angle = (cur - step) % 4
        if new_angle == cur:
            return new_angle
        if cur_pos is None:
            raise ValueError("irot position missing")
        buf[cur_pos] = (buf[cur_pos] & 0xfc) | (new_angle & 3)
        with open(path, "wb") as f:
            f.write(buf)
        return new_angle
    # 没有 irot：在 ipco 末尾追加一个 irot 属性，并给主图在 ipma 里补一条关联
    new_pi = len(props) + 1
    if new_pi > wordmask:
        raise ValueError("too many heif properties")
    new_angle = (-step) % 4
    irot_box = struct.pack(">I4sB", 9, b"irot", new_angle & 3)
    ipco_end = ipco[0] + ipco[1]
    if ipco_end != ipma[0]:
        raise ValueError("unexpected iprp layout")
    prim = None
    for iid, acs, acp, end in entries:
        if iid == pid:
            prim = (acp, end)
            break
    if prim is None:
        raise ValueError("primary item not in ipma")
    acp, ins = prim
    # 1) 在 ipco 末尾插入 irot；2) 在主图 ipma 关联列表末尾插入新关联
    out = bytearray()
    out += buf[:ipco_end]
    out += irot_box
    out += buf[ipco_end:ins]
    if ab == 2:
        out += struct.pack(">H", (1 << 15) | new_pi)
    else:
        out += bytes([(1 << 7) | new_pi])
    out += buf[ins:]
    delta = 10
    # 更新 ipma / ipco / iprp / meta 的 size 与主图关联计数（插入点整体偏移 9）
    ipma_new = ipma[0] + 9
    struct.pack_into(">I", out, ipma_new, ipma[1] + 1)
    acp_new = acp + 9
    out[acp_new] = out[acp_new] + 1
    struct.pack_into(">I", out, ipco[0], ipco[1] + 9)
    struct.pack_into(">I", out, iprp[0], iprp[1] + delta)
    struct.pack_into(">I", out, meta[0], meta[1] + delta)
    # meta 变长 10 字节：iloc 中位于 meta 之后的绝对偏移全部 +10
    q = iloc[0] + 8
    _vf = buf[q]
    q += 4
    b0 = buf[q]
    b1 = buf[q + 1]
    q += 2
    osz = b0 >> 4
    lsz = b0 & 15
    bsz = b1 >> 4
    isz = b1 & 15
    cnt = struct.unpack_from(">H" if _vf < 2 else ">I", buf, q)[0]
    q += 2 if _vf < 2 else 4
    old_end = meta[0] + meta[1]

    def _shift(pos, nbytes):
        if nbytes and pos + nbytes <= len(out):
            v = int.from_bytes(out[pos:pos + nbytes], "big")
            if v >= old_end:
                out[pos:pos + nbytes] = (v + delta).to_bytes(nbytes, "big")

    for _ in range(cnt):
        if _vf < 2:
            iid = struct.unpack_from(">H", buf, q)[0]
            q += 2
        else:
            iid = struct.unpack_from(">I", buf, q)[0]
            q += 4
        cm = 0
        if _vf in (1, 2):
            cm = struct.unpack_from(">H", buf, q)[0] & 15
            q += 2
        dref = struct.unpack_from(">H", buf, q)[0]
        q += 2
        bo_pos = q
        q += bsz
        ec = struct.unpack_from(">H", buf, q)[0]
        q += 2
        if cm == 0:
            if bsz:
                _shift(bo_pos, bsz)
            for _k in range(ec):
                if _vf in (1, 2) and isz:
                    q += isz
                op = q
                q += osz
                lp = q
                q += lsz
                _shift(op, osz)
        else:
            for _k in range(ec):
                if _vf in (1, 2) and isz:
                    q += isz
                q += osz + lsz
    with open(path, "wb") as f:
        f.write(out)
    return new_angle


def _save_edit_pil(im, ext, tmp, exif=None, icc=None):
    """按原文件格式把图片写到临时文件（JPEG 高质量保存，EXIF Orientation 重置为 1）。"""
    fmt = EDIT_EXT_FMT.get(ext)
    if not fmt:
        raise ValueError("unsupported ext: %s" % ext)
    fmt_kw = {}
    if fmt == "JPEG":
        if im.mode != "RGB":
            im = im.convert("RGB")
        fmt_kw = {"quality": 95, "subsampling": 0, "optimize": True}
    elif fmt == "PNG":
        fmt_kw = {"compress_level": 6}
    elif fmt == "WEBP":
        fmt_kw = {"quality": 95, "method": 4}
    elif fmt == "HEIF":
        if im.mode not in ("RGB", "RGBA"):
            im = im.convert("RGB")
        fmt_kw = {"quality": 92}
    elif fmt == "TIFF":
        fmt_kw = {"compression": "tiff_lzw"}
    save_kw = dict(fmt_kw)
    if exif is not None:
        try:
            exif[274] = 1           # 像素已摆正，Orientation 必须重置，否则会被再转一次
            save_kw["exif"] = exif.tobytes()
        except Exception:
            pass
    if icc:
        save_kw["icc_profile"] = icc
    try:
        im.save(tmp, fmt, **save_kw)
    except Exception:
        # 个别格式不接受 exif/icc，退回不带元数据保存
        im.save(tmp, fmt, **fmt_kw)


_CS_INFO = {
    "srgb": {"desc": "sRGB IEC61966-2.1", "rx": 0.64, "ry": 0.33, "gx": 0.30, "gy": 0.60,
             "bx": 0.15, "by": 0.06, "gamma": 2.2, "enc": "srgb"},
    "p3": {"desc": "Display P3", "rx": 0.680, "ry": 0.320, "gx": 0.265, "gy": 0.690,
           "bx": 0.150, "by": 0.060, "gamma": 2.2, "enc": "gamma"},
    "adobe": {"desc": "Adobe RGB (1998)", "rx": 0.640, "ry": 0.330, "gx": 0.210, "gy": 0.710,
              "bx": 0.150, "by": 0.060, "gamma": 563.0 / 256.0, "enc": "gamma"},
}
_ICC_CACHE = {}


def _cs_matrix(info):
    import numpy as np
    p = np.array([[info["rx"], info["gx"], info["bx"]],
                  [info["ry"], info["gy"], info["by"]],
                  [1 - info["rx"] - info["ry"], 1 - info["gx"] - info["gy"], 1 - info["bx"] - info["by"]]],
                 dtype=np.float64)
    s = np.linalg.solve(p, np.array([0.95047, 1.0, 1.08883], dtype=np.float64))
    return p * s[None, :]


def _icc_bytes(cs):
    """生成目标色彩空间的最小 ICC v2 矩阵配置（sRGB / Display P3 / Adobe RGB）。"""
    cs = cs if cs in _CS_INFO else "srgb"
    if cs in _ICC_CACHE:
        return _ICC_CACHE[cs]
    try:
        import struct
        import numpy as np
        info = _CS_INFO[cs]
        brad = np.array([[1.0478112, 0.0228866, -0.0501270],
                         [0.0295424, 0.9904844, -0.0170491],
                         [-0.0092345, 0.0150436, 0.7521316]], dtype=np.float64)
        m50 = brad @ _cs_matrix(info)

        def xyz(v):
            return b"XYZ " + b"\0\0\0\0" + struct.pack(">iii", *[int(round(float(t) * 65536)) for t in v])
        desc = info["desc"].encode("ascii", "replace") + b"\0"
        desc_data = (b"desc" + b"\0\0\0\0" + struct.pack(">I", len(desc)) + desc +
                     b"\0\0\0\0" + b"\0\0\0\0" + b"\0\0" + b"\0" + b"\0" * 67)
        cprt = b"text" + b"\0" * 4 + b"PhotoWall export\0"
        gamma = int(round(info["gamma"] * 256))
        curv = b"curv" + b"\0" * 4 + struct.pack(">IH", 1, gamma)
        tags = [(b"desc", desc_data), (b"cprt", cprt),
                (b"wtpt", xyz([0.9642, 1.0, 0.8249])),
                (b"rXYZ", xyz(m50[:, 0])), (b"gXYZ", xyz(m50[:, 1])), (b"bXYZ", xyz(m50[:, 2])),
                (b"rTRC", curv), (b"gTRC", curv), (b"bTRC", curv)]
        offset = 128 + 4 + 12 * len(tags)
        offset = (offset + 3) // 4 * 4
        table = struct.pack(">I", len(tags))
        chunks = []
        cur = offset
        for sig, data in tags:
            table += sig + struct.pack(">II", cur, len(data))
            pad = (-len(data)) % 4
            chunks.append(data + b"\0" * pad)
            cur += len(data) + pad
        header = bytearray(128)
        struct.pack_into(">I", header, 0, cur)
        header[4:8] = b"lcms"
        header[8:12] = struct.pack(">I", 0x02100000)
        header[12:16] = b"mntr"
        header[16:20] = b"RGB "
        header[20:24] = b"XYZ "
        struct.pack_into(">HHHHHH", header, 24, 2026, 1, 1, 0, 0, 0)
        header[36:40] = b"acsp"
        header[40:44] = b"MSFT"
        header[68:80] = struct.pack(">iii", int(round(0.9642 * 65536)), 65536, int(round(0.8249 * 65536)))
        header[80:84] = b"PWEM"
        icc = bytes(header) + table + b"".join(chunks)
        _ICC_CACHE[cs] = icc
        return icc
    except Exception:
        traceback.print_exc()
        return None


def _convert_colorspace(im, cs):
    """把按 sRGB 解码的成片转换到目标色彩空间（仅像素值转换，ICC 由保存阶段嵌入）。"""
    if cs not in _CS_INFO or cs == "srgb":
        return im
    try:
        import numpy as np
        info = _CS_INFO[cs]
        T = np.linalg.inv(_cs_matrix(info)) @ _cs_matrix(_CS_INFO["srgb"])
        has_a = im.mode == "RGBA"
        alpha = np.array(im.getchannel("A")) if has_a else None
        arr = np.asarray(im.convert("RGB"))
        h, w = arr.shape[:2]
        out = np.empty_like(arr)
        for y0 in range(0, h, 256):
            y1 = min(h, y0 + 256)
            x = arr[y0:y1].astype(np.float32) / 255.0
            lin = np.where(x <= 0.04045, x / 12.92, ((x + 0.055) / 1.055) ** 2.4)
            y = np.clip(lin @ T.astype(np.float32).T, 0.0, 1.0)
            if info["enc"] == "srgb":
                enc = np.where(y <= 0.0031308, y * 12.92, 1.055 * np.power(y, 1.0 / 2.4) - 0.055)
            else:
                enc = np.power(y, 1.0 / info["gamma"])
            out[y0:y1] = np.clip(enc * 255.0 + 0.5, 0, 255).astype(np.uint8)
        res = Image.fromarray(out, "RGB")
        if has_a:
            res.putalpha(Image.fromarray(alpha, "L"))
        return res
    except Exception:
        traceback.print_exc()
        return im


def _export_opts_norm(o):
    o = o if isinstance(o, dict) else {}
    fmt = str(o.get("format") or "jpg").lower()
    if fmt in ("jpeg", "jpg"):
        fmt = "jpg"
    elif fmt not in ("png", "webp"):
        fmt = "jpg"
    try:
        quality = int(round(float(o.get("quality") or 92)))
    except Exception:
        quality = 92
    quality = max(1, min(100, quality))
    try:
        max_side = int(float(o.get("maxSide") or 0))
    except Exception:
        max_side = 0
    if max_side < 0:
        max_side = 0
    keep_exif = o.get("keepExif")
    keep_exif = True if keep_exif is None else bool(keep_exif)
    wm = str(o.get("watermark") or "").strip()[:60]
    cs = str(o.get("colorSpace") or "srgb").lower()
    if cs in ("p3", "display-p3", "displayp3"):
        cs = "p3"
    elif cs in ("adobe", "adobergb", "adobe-rgb"):
        cs = "adobe"
    elif cs != "srgb":
        cs = "srgb"
    wpos = str(o.get("watermarkPos") or "br").lower()
    if wpos not in ("br", "bl", "tr", "tl", "center"):
        wpos = "br"
    wfont = str(o.get("watermarkFont") or "yahei").lower()
    if wfont not in ("yahei", "simhei", "simsun", "arial"):
        wfont = "yahei"
    return {"format": fmt, "quality": quality, "maxSide": max_side, "keepExif": keep_exif,
            "watermark": wm, "colorSpace": cs, "watermarkPos": wpos, "watermarkFont": wfont}


_EXPORT_FONTS = {
    "yahei": ("msyh.ttc", "msyhbd.ttc", "simhei.ttf", "arial.ttf"),
    "simhei": ("simhei.ttf", "msyh.ttc", "arial.ttf"),
    "simsun": ("simsun.ttc", "simhei.ttf", "msyh.ttc", "arial.ttf"),
    "arial": ("arial.ttf", "msyh.ttc", "simhei.ttf"),
}


def _export_font(size, family="yahei"):
    names = _EXPORT_FONTS.get(family if family in _EXPORT_FONTS else "yahei", _EXPORT_FONTS["yahei"])
    for name in names:
        fp = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", name)
        try:
            if os.path.isfile(fp):
                return ImageFont.truetype(fp, int(size))
        except Exception:
            pass
    try:
        return ImageFont.load_default(size=int(size))
    except Exception:
        return ImageFont.load_default()


def _draw_export_watermark(im, text, pos="br", family="yahei"):
    if not text:
        return im
    try:
        im = im.convert("RGBA")
        layer = Image.new("RGBA", im.size, (0, 0, 0, 0))
        dr = ImageDraw.Draw(layer)
        w, h = im.size
        fs = max(14, int(min(w, h) * 0.032))
        font = _export_font(fs, family)
        pad = max(10, int(fs * 0.45))
        bb = dr.textbbox((0, 0), text, font=font, stroke_width=1)
        tw, th = bb[2] - bb[0], bb[3] - bb[1]
        if pos == "bl":
            x, y = pad, h - th - pad
        elif pos == "tr":
            x, y = w - tw - pad, pad
        elif pos == "tl":
            x, y = pad, pad
        elif pos == "center":
            x, y = (w - tw) // 2, (h - th) // 2
        else:
            x, y = w - tw - pad, h - th - pad
        x = max(0, x); y = max(0, y)
        dr.text((x, y), text, font=font, fill=(255, 255, 255, 210), stroke_width=max(1, fs // 24),
                stroke_fill=(0, 0, 0, 150))
        return Image.alpha_composite(im, layer)
    except Exception:
        traceback.print_exc()
        return im


def export_image_bytes(path, ops, opts):
    """把图片按导出选项渲染成字节流；不修改整理库原文件。"""
    o = _export_opts_norm(opts)
    im, exif, icc = _load_hist_source(path)
    if isinstance(ops, dict):
        im = _apply_edit_ops(im, ops)
    if o["maxSide"] and max(im.size) > o["maxSide"]:
        im = im.copy()
        im.thumbnail((o["maxSide"], o["maxSide"]), Image.Resampling.LANCZOS)
    if o["colorSpace"] != "srgb":
        im = _convert_colorspace(im, o["colorSpace"])
    if o["watermark"]:
        im = _draw_export_watermark(im, o["watermark"], o["watermarkPos"], o["watermarkFont"])
    fmt_key = o["format"]
    fmt = {"jpg": "JPEG", "png": "PNG", "webp": "WEBP"}[fmt_key]
    if fmt == "JPEG":
        if im.mode != "RGB":
            if im.mode == "RGBA":
                bg = Image.new("RGB", im.size, (255, 255, 255))
                bg.paste(im, mask=im.getchannel("A"))
                im = bg
            else:
                im = im.convert("RGB")
    kw = {}
    if fmt == "JPEG":
        kw.update(quality=o["quality"], subsampling=0, optimize=True)
    elif fmt == "WEBP":
        kw.update(quality=o["quality"], method=4)
    elif fmt == "PNG":
        kw.update(compress_level=6)
    if o["keepExif"] and exif is not None:
        try:
            exif[274] = 1
            kw["exif"] = exif.tobytes()
        except Exception:
            pass
    if o["keepExif"] and icc:
        kw["icc_profile"] = icc
    # 色彩空间：非 sRGB 始终嵌目标 ICC；sRGB 在保留元数据时也嵌标准 sRGB ICC
    if o["colorSpace"] != "srgb" or o["keepExif"]:
        out_icc = _icc_bytes(o["colorSpace"])
        if out_icc:
            kw["icc_profile"] = out_icc
    buf = io.BytesIO()
    try:
        im.save(buf, fmt, **kw)
    except Exception:
        kw.pop("exif", None); kw.pop("icc_profile", None)
        im.save(buf, fmt, **kw)
    mime = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}[fmt_key]
    return buf.getvalue(), fmt_key, mime


def export_display_name(path, fmt_key):
    stem = os.path.splitext(os.path.basename(path))[0]
    return stem + "-导出." + ("jpg" if fmt_key == "jpg" else fmt_key)


def export_batch_zip(items, opts):
    """批量导出为 zip；items 为 [(path, ops_or_None)]。返回 (bytes, filename)。"""
    o = _export_opts_norm(opts)
    fmt_key = o["format"]
    zbuf = io.BytesIO()
    used = set()
    with zipfile.ZipFile(zbuf, "w", zipfile.ZIP_DEFLATED) as zf:
        for path, ops in items:
            try:
                data, fk, _mime = export_image_bytes(path, ops, o)
            except Exception:
                traceback.print_exc()
                continue
            base = os.path.splitext(os.path.basename(path))[0]
            ext = "." + ("jpg" if fk == "jpg" else fk)
            name = base + ext
            n = 2
            while name.lower() in used:
                name = base + "_" + str(n) + ext
                n += 1
            used.add(name.lower())
            zf.writestr(name, data)
    return zbuf.getvalue(), "PhotoWall-导出-" + time.strftime("%Y%m%d-%H%M%S") + ".zip"


def _load_hist_source(path, max_side=None):
    """读一个原始/旧版快照文件：EXIF 摆正、统一色彩模式，可顺便缩到预览尺寸。"""
    src = Image.open(path)
    try:
        try:
            exif = src.getexif()
        except Exception:
            exif = None
        try:
            icc = src.info.get("icc_profile")
        except Exception:
            icc = None
        im = ImageOps.exif_transpose(src)
        im.load()
        has_alpha = "A" in im.getbands() or (im.mode == "P" and "transparency" in im.info)
        ext = os.path.splitext(path)[1].lower()
        im = im.convert("RGBA" if (has_alpha and ext in (".png", ".webp")) else "RGB")
    finally:
        try:
            src.close()
        except Exception:
            pass
    if max_side and max(im.size) > max_side:
        im.thumbnail((max_side, max_side), Image.LANCZOS)
    return im, exif, icc


def _render_history_state(fk, idx, max_side=None):
    """按历史记录和 ops 参数链，从原始版本重算出第 idx 个版本的状态。
    返回 (PIL.Image, exif, icc) 或 None；max_side 用于预览，不改变原文件分辨率。"""
    _hist_ensure_loaded()
    hist = _EDIT_HIST.get(fk) or []
    if idx < 0 or idx >= len(hist):
        return None
    prefix = hist[:idx + 1]
    needed = set()
    for j, v in enumerate(prefix):
        if (v.get("kind") or "edit") == "restore":
            fi = v.get("from")
            if isinstance(fi, int) and 0 <= fi < j:
                needed.add(fi)
    snapshots = {}
    cur = None
    exif = None
    icc = None
    for i, v in enumerate(prefix):
        kind = v.get("kind") or "edit"
        if kind == "original":
            src = _hist_abs(v.get("file")) if v.get("file") else ""
            if not src or not os.path.isfile(src):
                return None
            cur, exif, icc = _load_hist_source(src, max_side)
        elif kind == "restore":
            fi = v.get("from")
            if isinstance(fi, int) and fi in snapshots:
                cur, exif, icc = snapshots[fi]
            else:
                src = _hist_abs(v.get("file")) if v.get("file") else ""
                if not (src and os.path.isfile(src)):
                    return None
                cur, exif, icc = _load_hist_source(src, max_side)
        else:
            ops = v.get("ops")
            if isinstance(ops, dict):
                if cur is None:
                    return None
                cur = _apply_edit_ops(cur, ops)
            else:
                src = _hist_abs(v.get("file")) if v.get("file") else ""
                if not (src and os.path.isfile(src)):
                    return None
                cur, exif, icc = _load_hist_source(src, max_side)
        if i in needed:
            snapshots[i] = (cur, exif, icc)
    if cur is None:
        return None
    return cur, exif, icc


def _encode_preview_jpeg(im, quality=86):
    if im.mode == "RGBA":
        bg = Image.new("RGB", im.size, (255, 255, 255))
        bg.paste(im, mask=im.split()[3])
        im = bg
    elif im.mode != "RGB":
        im = im.convert("RGB")
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=quality)
    return buf.getvalue(), "image/jpeg"


def _path_media_bytes(fp):
    """磁盘上的图片文件给浏览器的字节流；HEIC/TIFF 这类浏览器不好直接显示的转成 JPEG。"""
    if not fp or not os.path.isfile(fp):
        return None
    ext = os.path.splitext(fp)[1].lower()
    if ext in (".heic", ".heif", ".tif", ".tiff"):
        try:
            im, _, _ = _load_hist_source(fp, 1400)
            return _encode_preview_jpeg(im, 86)
        except Exception:
            return None
    try:
        with open(fp, "rb") as f:
            b = f.read()
        return b, mimetypes.guess_type(fp)[0] or "application/octet-stream"
    except Exception:
        return None


def _scaled_preview_bytes(fp, max_side):
    try:
        im, _, _ = _load_hist_source(fp, max_side)
        return _encode_preview_jpeg(im, 82)
    except Exception:
        return None


def version_media_bytes(rel):
    return _path_media_bytes(_hist_abs(rel))


def edit_version_media(fk, idx, max_side=0):
    """取第 idx 个历史版本的展示图片：
    原始/旧版快照直接读盘；当前版本读整理库里的当前文件；中间版本按 ops 参数链从原始版本即时重算。"""
    _hist_ensure_loaded()
    hist = _EDIT_HIST.get(fk) or []
    if idx < 0 or idx >= len(hist):
        return None
    v = hist[idx]
    src = _hist_abs(v.get("file")) if v.get("file") else ""
    if src and os.path.isfile(src):
        if max_side:
            return _scaled_preview_bytes(src, max_side)
        return _path_media_bytes(src)
    # 当前版本就是整理库里正在用的文件，不用再存副本
    if idx == len(hist) - 1:
        p = IDMAP.get(fk)
        if p and os.path.isfile(p):
            if max_side:
                return _scaled_preview_bytes(p, max_side)
            return _path_media_bytes(p)
    try:
        lim = int(max_side) if max_side else 1400
        r = _render_history_state(fk, idx, max_side=lim)
        if not r:
            return None
        return _encode_preview_jpeg(r[0], 82 if max_side else 88)
    except Exception:
        traceback.print_exc()
        return None


def _edit_refresh_caches(path, fk, w, h):
    """编辑/恢复写盘后清掉缩略图、HEIC 预览、尺寸/EXIF 缓存与文件列表 JSON 缓存。"""
    try:
        _edit_remove_file(os.path.join(THUMBS, fk + ".jpg"))
        make_thumb(path)
        with _dims_lock:
            _dims.pop(fk, None)
        dim_of(path)
        save_dims()
    except Exception:
        pass
    try:
        _origd[fk] = (int(w), int(h))
        save_origd()
    except Exception:
        pass
    try:
        for fp in glob.glob(os.path.join(PREVIEWS, fk + "_v*.jpg")):
            _edit_remove_file(fp)
    except Exception:
        pass
    try:
        stale = [k for k in list(_EXIF_CACHE.keys()) if k and k[0] == path]
        for k in stale:
            _EXIF_CACHE.pop(k, None)
    except Exception:
        pass
    try:
        _invalidate_files()
    except Exception:
        pass


def _live_video_for_image(fk):
    """返回图片配对的实况视频 (vk, path)；不是实况或视频不存在时返回 ("", "")。"""
    with _live_lock:
        vk = _live_s2v.get(fk) or ""
    vp = IDMAP.get(vk) if vk else ""
    if not (vk and vp and os.path.isfile(vp)):
        return "", ""
    if os.path.splitext(vp)[1].lower() not in LIVE_VID_EXT:
        return "", ""
    return vk, vp


def _video_display_rotation_cw(path):
    """读取视频当前显示方向（顺时针 0/90/180/270）。ffmpeg 的 Display Matrix 正角是逆时针。"""
    s = _probe_video_raw(path)
    m = re.search(r"Display Matrix:\s*rotation of\s*(-?\d+(?:\.\d+)?)\s*degrees", s or "", re.I)
    if not m:
        return 0
    try:
        return int(round((-float(m.group(1))) % 360)) % 360
    except Exception:
        return 0


def _prepare_live_video_rotation(fk, rot):
    """为实况视频准备按 rot 顺时针旋转后的临时文件；无配对/无需旋转返回 None。
    只改视频显示方向元数据（-c copy 无损），不重编码，方向与主图 90° 旋转保持同步。"""
    try:
        rot = (int(round(float(rot or 0) / 90.0)) * 90) % 360
    except Exception:
        rot = 0
    if not rot:
        return None
    vk, vp = _live_video_for_image(fk)
    if not vk:
        return None
    cur = _video_display_rotation_cw(vp)
    new_cw = (cur + rot) % 360
    if new_cw == cur:
        return None
    ff = ffmpeg_exe()
    if not ff:
        raise RuntimeError("未找到 ffmpeg，无法同步旋转实况视频")
    ext = os.path.splitext(vp)[1].lower() or ".mov"
    tmp = "%s.pwlive.%d.%d%s" % (os.path.splitext(vp)[0], os.getpid(), threading.get_ident(), ext)
    errf = os.path.join(tempfile.gettempdir(),
                        "pw_vrot_%d_%d.log" % (threading.get_ident(), time.time_ns()))
    try:
        base = [ff, "-hide_banner", "-loglevel", "error", "-y",
                "-display_rotation", str((360 - new_cw) % 360), "-i", vp]
        maps = [["-map", "0"], ["-map", "0:v:0", "-map", "0:a?"]]
        rc = -1
        last_err = ""
        for mi, ma in enumerate(maps):
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
                with _FFMPEG_LOCK:
                    rc = _win_create_process(
                        base + ma + ["-map_metadata", "0", "-c", "copy",
                                     "-movflags", "use_metadata_tags", tmp],
                        timeout_ms=120000, err_file=errf)
                if rc == 0 and os.path.exists(tmp) and os.path.getsize(tmp) > 0:
                    break
                if mi == 0 and os.path.exists(tmp):
                    try:
                        os.remove(tmp)
                    except Exception:
                        pass
            except Exception as e:
                last_err = str(e)
                break
        if rc != 0 or not os.path.exists(tmp) or os.path.getsize(tmp) == 0:
            try:
                with open(errf, encoding="utf-8", errors="ignore") as f:
                    last_err = (f.read() or last_err).strip()
            except Exception:
                pass
            raise RuntimeError(last_err or "ffmpeg 复制视频失败")
        return vk, vp, tmp, new_cw
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        raise
    finally:
        try:
            if os.path.exists(errf):
                os.remove(errf)
        except Exception:
            pass


def _rotate_live_preview_fast(vk, rot):
    """把已缓存的实况预览直接改显示矩阵（-c copy，毫秒级），避免旋转后重转整个视频。"""
    try:
        rot = (int(round(float(rot or 0) / 90.0)) * 90) % 360
    except Exception:
        rot = 0
    if not rot:
        return False
    prev = os.path.join(VIDCACHE, vk + ".mp4")
    if not (os.path.isfile(prev) and os.path.getsize(prev) > 0):
        return False
    ff = ffmpeg_exe()
    if not ff:
        return False
    tmp = ""
    errf = os.path.join(tempfile.gettempdir(),
                        "pw_vprot_%d_%d.log" % (threading.get_ident(), time.time_ns()))
    try:
        new_cw = (_video_display_rotation_cw(prev) + rot) % 360
        tmp = "%s.pwrot.%d.%d.mp4" % (prev[:-4], os.getpid(), threading.get_ident())
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        argv = [ff, "-hide_banner", "-loglevel", "error", "-y",
                "-display_rotation", str((360 - new_cw) % 360), "-i", prev,
                "-map", "0:v:0", "-map", "0:a?",
                "-c", "copy", "-movflags", "+faststart", tmp]
        with _FFMPEG_LOCK:
            rc = _win_create_process(argv, timeout_ms=30000, err_file=errf)
        if rc != 0 or not os.path.exists(tmp) or os.path.getsize(tmp) == 0:
            raise RuntimeError("ffmpeg rc=%s" % rc)
        os.replace(tmp, prev)
        tmp = ""
        try:
            os.utime(prev, None)
        except Exception:
            pass
        return True
    except Exception:
        if tmp:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except Exception:
                pass
        return False
    finally:
        try:
            if os.path.exists(errf):
                os.remove(errf)
        except Exception:
            pass


def _refresh_live_video_after_rotate(vk, vp, rot=0):
    """视频方向元数据改变后，清掉旧缩略图/尺寸缓存，并让预览跟上新方向。
    已有预览走快速显示矩阵重封装（几十毫秒）；没有预览或重封装失败才丢弃重转。"""
    kept_preview = False
    if rot:
        kept_preview = _rotate_live_preview_fast(vk, rot)
    try:
        for name in (vk + ".jpg", vk + "_f0.jpg"):
            _edit_remove_file(os.path.join(THUMBS, name))
    except Exception:
        pass
    try:
        if not kept_preview:
            for name in (vk + ".mp4", vk + ".pending.mp4", vk + ".err"):
                _edit_remove_file(os.path.join(VIDCACHE, name))
        else:
            _edit_remove_file(os.path.join(VIDCACHE, vk + ".err"))
        # 清掉版本化临时/旧预览文件（正在生成的旧版本任务完成时会自行丢弃）
        for fp in glob.glob(os.path.join(VIDCACHE, vk + ".*.mp4")):
            _edit_remove_file(fp)
    except Exception:
        pass
    try:
        with _VLOCK:
            _VPREP.pop(vk, None)
            _VPREP.pop(vk + "_err", None)
            if kept_preview:
                _VPREP[vk] = "ready"
    except Exception:
        pass
    try:
        with _VLOCK:
            _VMETA.pop(vk, None)
        video_meta(vp, refresh=True)
    except Exception:
        pass
    try:
        with _dims_lock:
            _dims.pop(vk, None)
        _origd.pop(vk, None)
        save_origd()
    except Exception:
        pass
    try:
        _invalidate_files()
    except Exception:
        pass


def _parse_edit_ops(d):
    """把前端提交的裁剪/校正/光色/局部/修复参数收成可写入历史的 ops 字典。"""
    if not isinstance(d, dict):
        return None, "编辑参数无效"
    try:
        rot = (int(round(float(d.get("rot") or 0) / 90.0)) * 90) % 360
    except Exception:
        rot = 0
    try:
        angle = max(-15.0, min(15.0, float(d.get("angle") or 0)))
    except Exception:
        angle = 0.0
    flip_h = bool(d.get("flipH"))
    flip_v = bool(d.get("flipV"))
    crop = d.get("crop") or {}
    try:
        cx = max(0.0, min(1.0, float(crop.get("x", 0))))
        cy = max(0.0, min(1.0, float(crop.get("y", 0))))
        cw = max(0.001, min(1.0, float(crop.get("w", 1))))
        ch = max(0.001, min(1.0, float(crop.get("h", 1))))
    except Exception:
        return None, "裁剪参数无效"
    cx = min(cx, 1.0 - 0.001)
    cy = min(cy, 1.0 - 0.001)
    cw = min(cw, 1.0 - cx)
    ch = min(ch, 1.0 - cy)
    ops = {"rot": rot, "angle": round(angle, 1), "flipH": flip_h, "flipV": flip_v,
           "crop": {"x": round(cx, 6), "y": round(cy, 6), "w": round(cw, 6), "h": round(ch, 6)}}
    dd = d.get("dist")
    if isinstance(dd, dict):
        try:
            da, db, dc = float(dd.get("a") or 0), float(dd.get("b") or 0), float(dd.get("c") or 0)
            if all(math.isfinite(v) for v in (da, db, dc)) and 1e-8 < max(abs(da), abs(db), abs(dc)) < 0.2:
                dist_ops = {"a": round(da, 8), "b": round(db, 8), "c": round(dc, 8)}
                for k in ("lens", "short", "label"):
                    if dd.get(k):
                        dist_ops[k] = str(dd.get(k))[:120]
                try:
                    df = float(dd.get("focal") or 0)
                    if math.isfinite(df) and df > 0:
                        dist_ops["focal"] = round(df, 4)
                except Exception:
                    pass
                ops["dist"] = dist_ops
        except Exception:
            pass
    pp = d.get("persp")
    if isinstance(pp, dict) and isinstance(pp.get("lines"), list):
        plines = []
        for ln in pp["lines"][:4]:
            if not isinstance(ln, dict):
                continue
            try:
                x1 = max(0.0, min(1.0, float(ln.get("x1")))); y1 = max(0.0, min(1.0, float(ln.get("y1"))))
                x2 = max(0.0, min(1.0, float(ln.get("x2")))); y2 = max(0.0, min(1.0, float(ln.get("y2"))))
            except Exception:
                continue
            if abs(x2 - x1) + abs(y2 - y1) < 1e-4:
                continue
            plines.append({"x1": round(x1, 5), "y1": round(y1, 5),
                           "x2": round(x2, 5), "y2": round(y2, 5),
                           "kind": "v" if str(ln.get("kind") or "").lower() == "v" else "h"})
        nv = sum(1 for ln in plines if ln["kind"] == "v")
        nh = sum(1 for ln in plines if ln["kind"] == "h")
        if nv >= 2 or nh >= 2:
            ops["persp"] = {"lines": plines}
    tone = _norm_tone(d.get("tone"))
    if tone:
        ops["tone"] = tone
    nh, ng = _norm_hsl_grade(d.get("hsl"), d.get("grade"))
    if nh:
        ops["hsl"] = nh
    if ng:
        ops["grade"] = ng
    curves = _norm_curves(d.get("curves"))
    if curves:
        ops["curves"] = curves
    masks = d.get("masks")
    if isinstance(masks, list):
        nm = []
        for m in masks[:8]:
            if not isinstance(m, dict):
                continue
            kind = m.get("kind")
            try:
                me = max(-2.0, min(2.0, float(m.get("exp") or 0)))
                mt = max(-100.0, min(100.0, float(m.get("temp") or 0)))
                ms = max(-100.0, min(100.0, float(m.get("sat") or 0)))
                mc = max(-100.0, min(100.0, float(m.get("clar") or 0)))
                msh = max(0.0, min(100.0, float(m.get("sharp") or 0)))
            except Exception:
                continue
            inv = bool(m.get("invert"))
            if all(abs(v) < 1e-4 for v in (me, mt, ms, mc, msh)):
                continue
            base = {"exp": round(me, 3), "temp": round(mt, 2), "sat": round(ms, 2),
                    "clar": round(mc, 2), "sharp": round(msh, 2)}
            if inv:
                base["invert"] = True
            if kind == "linear":
                try:
                    x1 = max(0.0, min(1.0, float(m.get("x1")))); y1 = max(0.0, min(1.0, float(m.get("y1"))))
                    x2 = max(0.0, min(1.0, float(m.get("x2")))); y2 = max(0.0, min(1.0, float(m.get("y2"))))
                except Exception:
                    continue
                if (x2 - x1) ** 2 + (y2 - y1) ** 2 < 1e-6:
                    continue
                nm.append(dict(base, kind="linear", x1=round(x1, 5), y1=round(y1, 5),
                               x2=round(x2, 5), y2=round(y2, 5)))
            elif kind == "radial":
                try:
                    cx2 = max(0.0, min(1.0, float(m.get("cx")))); cy2 = max(0.0, min(1.0, float(m.get("cy"))))
                    rx = max(0.004, min(1.0, float(m.get("rx")))); ry = max(0.004, min(1.0, float(m.get("ry"))))
                    fe = max(0.02, min(1.0, float(m.get("feather") or 0.35)))
                except Exception:
                    continue
                nm.append(dict(base, kind="radial", cx=round(cx2, 5), cy=round(cy2, 5),
                               rx=round(rx, 5), ry=round(ry, 5), feather=round(fe, 3)))
            elif kind == "brush":
                strokes = m.get("strokes") if isinstance(m.get("strokes"), list) else []
                clean = []
                for st in strokes[:40]:
                    if not isinstance(st, dict):
                        continue
                    pts = st.get("points") if isinstance(st.get("points"), list) else []
                    pp = []
                    for p in pts[:200]:
                        if isinstance(p, (list, tuple)) and len(p) >= 2:
                            try:
                                pp.append([round(max(0.0, min(1.0, float(p[0]))), 5),
                                           round(max(0.0, min(1.0, float(p[1]))), 5)])
                            except Exception:
                                pass
                    try:
                        rr = max(0.002, min(0.5, float(st.get("r") or 0.05)))
                    except Exception:
                        rr = 0.05
                    if pp:
                        clean.append({"points": pp, "r": round(rr, 5)})
                if not clean:
                    continue
                try:
                    sc = max(0.2, min(4.0, float(m.get("scale") or 1)))
                    fe = max(0.02, min(1.0, float(m.get("feather") or 0.35)))
                except Exception:
                    sc, fe = 1.0, 0.35
                nm.append(dict(base, kind="brush", strokes=clean, scale=round(sc, 3), feather=round(fe, 3)))
        if nm:
            ops["masks"] = nm
    spots = d.get("spots")
    if isinstance(spots, list):
        ns = []
        for s in spots[:40]:
            if not isinstance(s, dict):
                continue
            try:
                sx = max(0.0, min(1.0, float(s.get("x")))); sy = max(0.0, min(1.0, float(s.get("y"))))
                sr = max(0.003, min(0.25, float(s.get("r") or 0.03)))
            except Exception:
                continue
            ns.append({"x": round(sx, 5), "y": round(sy, 5), "r": round(sr, 5),
                       "mode": "red" if str(s.get("mode") or "heal") == "red" else "heal"})
        if ns:
            ops["spots"] = ns
    return ops, None


def edit_image_file(path, d):
    """按前端参数裁剪/校正图片并写回原文件，同时追加一条可恢复的编辑历史。"""
    ext = os.path.splitext(path)[1].lower()
    if ext in VIDEO_EXT:
        return {"ok": False, "error": "视频不支持图片编辑"}
    if ext in RAW_EXTS:
        return {"ok": False, "error": "RAW 原片暂不支持直接编辑，请切到同名 JPEG（按 W）后再编辑"}
    if ext == ".gif":
        return {"ok": False, "error": "动图暂不支持裁剪/校正"}
    if ext not in EDIT_EXT_FMT:
        return {"ok": False, "error": "这种图片格式暂不支持编辑"}
    tmp = None
    fk = fid(path)
    try:
        ops, oerr = _parse_edit_ops(d)
        if oerr:
            return {"ok": False, "error": oerr}
        fmt = EDIT_EXT_FMT.get(ext)
        pure_heif = False
        if fmt == "HEIF" and _is_pure_rotate_ops(ops):
            # HEIC/HEIF 在灯箱/编辑器里只做 90° 旋转时，不重新编码 12MP 像素：
            # 复制一份临时文件，只改 HEIF 的 irot 方向属性（无损、毫秒级，外部读图器按标准识别）。
            try:
                with Image.open(path) as _ho:
                    orig_w, orig_h = int(_ho.size[0]), int(_ho.size[1])
                tmp = "%s.pwedit.%d.%d.tmp" % (path, os.getpid(), threading.get_ident())
                shutil.copyfile(path, tmp)
                _heif_irot_rotate_inplace(tmp, int(ops.get("rot") or 0))
                pure_heif = True
            except Exception:
                if tmp:
                    _edit_remove_file(tmp)
                    tmp = None
        if not pure_heif:
            im, exif, icc = _load_hist_source(path)
            orig_w, orig_h = int(im.size[0]), int(im.size[1])
            im = _apply_edit_ops(im, ops)

        # 写盘前先把历史准备好：没有历史时把当前（编辑前）文件留作「原始版本」
        _hist_ensure_loaded()
        hist = _EDIT_HIST.get(fk)
        if hist is None:
            hist = _hist_migrate_one(fk, path)
        if hist is None:
            rel0 = _hist_store_copy(fk, 0, path)
            hist = [{"kind": "original", "seq": 0, "label": "原始版本",
                     "ts": int(os.path.getmtime(path)), "w": orig_w, "h": orig_h,
                     "mb": _hist_file_mb(path), "summary": "原始版本", "file": rel0}]

        if pure_heif:
            rot0 = int(ops.get("rot") or 0)
            out_w, out_h = (orig_h, orig_w) if rot0 in (90, 270) else (orig_w, orig_h)
        else:
            tmp = "%s.pwedit.%d.%d.tmp" % (path, os.getpid(), threading.get_ident())
            _save_edit_pil(im, ext, tmp, exif, icc)
            out_w, out_h = int(im.size[0]), int(im.size[1])
        vprep = None
        try:
            # 实况照片旋转：配套 MOV 同步按同一角度转方向（无损复制，仅改显示矩阵）
            try:
                if ops.get("rot"):
                    vprep = _prepare_live_video_rotation(fk, ops.get("rot"))
            except Exception as ve:
                raise RuntimeError("实况视频同步旋转失败：%s" % ve)
            if vprep:
                _vk, _vp, _vtmp, _ncw = vprep
                _replace_with_retry(_vtmp, _vp)
                vprep = None
                _refresh_live_video_after_rotate(_vk, _vp, ops.get("rot"))
            _replace_with_retry(tmp, path)
            tmp = None
        except Exception:
            if vprep:
                _edit_remove_file(vprep[2])
            raise

        # 新架构：编辑过程只记参数；中间版本不再存整张图副本，当前版本就是整理库里的文件
        mb = _hist_file_mb(path)
        seq = sum(1 for v in hist if (v.get("kind") or "edit") == "edit") + 1
        summary = _hist_summary(ops)
        hist.append({"kind": "edit", "seq": seq, "label": "第%d次编辑" % seq,
                     "ts": int(time.time()), "w": out_w, "h": out_h, "mb": mb,
                     "summary": summary, "ops": ops, "file": ""})
        _hist_prune_files(fk, hist)
        with _EDIT_HIST_LOCK:
            _EDIT_HIST[fk] = hist
            save_edit_history()

        _edit_refresh_caches(path, fk, out_w, out_h)
        editn = sum(1 for v in hist if (v.get("kind") or "edit") == "edit")
        vcnt = sum(1 for v in hist if (v.get("kind") or "edit") != "restore")
        return {"ok": True, "id": fk, "w": out_w, "h": out_h, "mb": mb,
                "mt": int(os.path.getmtime(path)), "edited": True, "editN": editn,
                "versions": vcnt}
    except Exception as e:
        if tmp:
            _edit_remove_file(tmp)
        traceback.print_exc()
        return {"ok": False, "error": "保存失败：%s" % e}


def edit_restore_version(path, index):
    """把某张图恢复到历史里的第 index 个版本；恢复本身也追加为新版本，仍可再回退。"""
    fk = fid(path)
    if not os.path.isfile(path):
        return {"ok": False, "error": "图片不存在"}
    _hist_ensure_loaded()
    hist = _EDIT_HIST.get(fk)
    if not hist:
        hist = _hist_migrate_one(fk, path)
    if not hist:
        return {"ok": False, "error": "这张图还没有编辑历史"}
    try:
        idx = int(index)
    except Exception:
        return {"ok": False, "error": "版本参数无效"}
    if idx < 0 or idx >= len(hist):
        return {"ok": False, "error": "版本不存在"}
    if _hist_current_state(hist, len(hist) - 1) == _hist_current_state(hist, idx):
        return {"ok": False, "error": "已经是当前版本"}
    v = hist[idx]
    src = _hist_abs(v.get("file")) if v.get("file") else ""
    tmp = None
    try:
        tmp = "%s.pwrestore.%d.%d.tmp" % (path, os.getpid(), threading.get_ident())
        if src and os.path.isfile(src):
            shutil.copy2(src, tmp)
        else:
            # 中间版本没有独立副本：按编辑参数链从原始版本重算到全分辨率
            r = _render_history_state(fk, idx, max_side=None)
            if not r:
                return {"ok": False, "error": "这个历史版本无法重算，可能原始版本缺失"}
            im, exif, icc = r
            ext = os.path.splitext(path)[1].lower()
            if ext not in EDIT_EXT_FMT:
                return {"ok": False, "error": "这种图片格式暂不支持恢复"}
            _save_edit_pil(im, ext, tmp, exif, icc)
        os.replace(tmp, path)
        tmp = None
        seq = _hist_next_seq(hist)
        from_label = v.get("label") or ("原始版本" if v.get("kind") == "original" else "第%d次编辑" % idx)
        w, h = _hist_file_dims(path)
        if not (w and h):
            w, h = int(v.get("w") or 0), int(v.get("h") or 0)
        mb = _hist_file_mb(path)
        summary = "恢复为「%s」的内容" % from_label
        hist.append({"kind": "restore", "seq": seq, "from": idx, "fromLabel": from_label,
                     "label": "恢复到「%s」" % from_label, "ts": int(time.time()), "w": w, "h": h, "mb": mb,
                     "summary": summary, "file": ""})
        _hist_prune_files(fk, hist)
        with _EDIT_HIST_LOCK:
            _EDIT_HIST[fk] = hist
            save_edit_history()
        _edit_refresh_caches(path, fk, w, h)
        editn = sum(1 for x in hist if (x.get("kind") or "edit") == "edit")
        vcnt = sum(1 for x in hist if (x.get("kind") or "edit") != "restore")
        return {"ok": True, "id": fk, "w": w, "h": h, "mb": mb,
                "mt": int(os.path.getmtime(path)), "edited": True, "editN": editn,
                "from": idx, "versions": vcnt}
    except Exception as e:
        if tmp:
            _edit_remove_file(tmp)
        traceback.print_exc()
        return {"ok": False, "error": "恢复失败：%s" % e}


def live_pick_cover(path, t):
    """从实况照片配对的视频里抽一帧，替换主图（原主图保留在编辑历史中，可恢复）。
    抽帧使用视频原始分辨率；方向自动跟随视频显示矩阵，与当前主图方向一致。"""
    ext = os.path.splitext(path)[1].lower()
    fk = fid(path)
    if not os.path.isfile(path):
        return {"ok": False, "error": "图片不存在"}
    if ext in RAW_EXTS:
        return {"ok": False, "error": "RAW 原片暂不支持挑选实况主图"}
    if ext not in EDIT_EXT_FMT:
        return {"ok": False, "error": "这种图片格式暂不支持挑选实况主图"}
    vk, vp = _live_video_for_image(fk)
    if not vk or not vp:
        return {"ok": False, "error": "这张照片不是实况照片（未找到配对的实况视频）"}
    ff = ffmpeg_exe()
    if not ff:
        return {"ok": False, "error": "未找到 ffmpeg，无法从实况视频抽帧"}
    try:
        tt = float(t)
        if not math.isfinite(tt):
            tt = 0.0
    except Exception:
        return {"ok": False, "error": "帧时间参数无效"}
    tt = max(0.0, tt)
    dur = 0.0
    try:
        with _VLOCK:
            vm = _VMETA.get(vk) or {}
        if not vm.get("dur"):
            vm = video_meta(vp, refresh=True)
        dur = float(vm.get("dur") or 0)
    except Exception:
        dur = 0.0
    if dur > 0:
        tt = min(tt, max(0.0, dur - 0.05))
    frame_tmp = os.path.join(tempfile.gettempdir(),
                            "pw_livecover_%s_%d_%d.jpg" % (fk[:10], os.getpid(), threading.get_ident()))
    errf = os.path.join(tempfile.gettempdir(),
                        "pw_livecover_%d_%d.log" % (threading.get_ident(), time.time_ns()))
    tmp = None
    try:
        args = [ff, "-hide_banner", "-loglevel", "error", "-y",
                "-ss", "%.3f" % tt, "-i", vp, "-frames:v", "1", "-an"]
        vf = _video_thumb_vf(vp)
        if vf:
            args += ["-vf", vf]
        args += ["-f", "image2", "-c:v", "mjpeg", "-q:v", "2", frame_tmp]
        with _FFMPEG_LOCK:
            rc = _win_create_process(args, timeout_ms=90000, err_file=errf)
        if rc != 0 or not os.path.exists(frame_tmp) or os.path.getsize(frame_tmp) == 0:
            e = ""
            try:
                with open(errf, encoding="utf-8", errors="ignore") as f:
                    e = (f.read() or "").strip()
            except Exception:
                pass
            raise RuntimeError("视频抽帧失败" + ("：" + e if e else ""))
        with Image.open(frame_tmp) as fi:
            im = fi.convert("RGB")
            im.load()
        exif = None
        icc = None
        try:
            with Image.open(path) as src:
                exif = src.getexif()
                icc = src.info.get("icc_profile")
        except Exception:
            exif = None
            icc = None

        _hist_ensure_loaded()
        hist = _EDIT_HIST.get(fk)
        if hist is None:
            hist = _hist_migrate_one(fk, path)
        if hist is None:
            ow, oh = _hist_file_dims(path)
            rel0 = _hist_store_copy(fk, 0, path)
            hist = [{"kind": "original", "seq": 0, "label": "原始版本",
                     "ts": int(os.path.getmtime(path)), "w": ow, "h": oh,
                     "mb": _hist_file_mb(path), "summary": "原始版本", "file": rel0}]

        tmp = "%s.pwcover.%d.%d.tmp" % (path, os.getpid(), threading.get_ident())
        _save_edit_pil(im, ext, tmp, exif, icc)
        os.replace(tmp, path)
        tmp = None

        idx = len(hist)
        rel_new = _hist_store_copy(fk, idx, path)
        out_w, out_h = int(im.size[0]), int(im.size[1])
        mb = _hist_file_mb(path)
        seq = sum(1 for v in hist if (v.get("kind") or "edit") == "edit") + 1
        hist.append({"kind": "edit", "seq": seq, "label": "挑选实况主图",
                     "ts": int(time.time()), "w": out_w, "h": out_h, "mb": mb,
                     "summary": "从实况视频 %.2f 秒处选帧" % tt,
                     "ops": None, "file": rel_new,
                     "liveCover": {"t": round(tt, 3), "video": vk}})
        _hist_prune_files(fk, hist)
        with _EDIT_HIST_LOCK:
            _EDIT_HIST[fk] = hist
            save_edit_history()
        try:
            save_live()
        except Exception:
            pass
        _edit_refresh_caches(path, fk, out_w, out_h)
        editn = sum(1 for v in hist if (v.get("kind") or "edit") == "edit")
        vcnt = sum(1 for v in hist if (v.get("kind") or "edit") != "restore")
        return {"ok": True, "id": fk, "w": out_w, "h": out_h, "mb": mb,
                "mt": int(os.path.getmtime(path)), "edited": True, "editN": editn,
                "versions": vcnt, "liveCover": True, "t": round(tt, 3)}
    except Exception as e:
        traceback.print_exc()
        return {"ok": False, "error": "挑选主图失败：%s" % e}
    finally:
        try:
            if tmp and os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        try:
            if os.path.exists(frame_tmp):
                os.remove(frame_tmp)
        except Exception:
            pass
        try:
            if os.path.exists(errf):
                os.remove(errf)
        except Exception:
            pass


# ---------- 导入照片：外部文件夹 → 整理库的四个目录 ----------
# 归类规则（界面上的说明与这里一一对应）：
#   图片带相机 EXIF（厂商/机型）      -> 01_拍摄照片/<年>/<年-月>
#   图片不带相机 EXIF                -> 03_网络素材/<GIF动图|表情与段子图|网络图片>
#   视频有拍摄时间（元数据或文件名）   -> 02_拍摄视频/<年>/<年-月>
#   视频没有拍摄时间                 -> 04_其他视频/<年-月>
# "有没有拍摄时间"取自文件自身，缺了才退回文件修改时间，不猜。
_IMP = {"job": None}
_IMP_LOCK = threading.RLock()
_IMP_STOP = [False]
_IMP_BUSY = [False]       # 正在遍历/建任务，挡住第二次点击起两个线程


def _norm_path(p):
    return os.path.normcase(os.path.abspath(p)).rstrip("\\/")


def _is_under(child, parent):
    """child 是否在 parent 里（含相等）。跨盘时 commonpath 会抛，这里用前缀比。"""
    try:
        c, p = _norm_path(child), _norm_path(parent)
        return c == p or c.startswith(p + os.sep)
    except Exception:
        return False


FP_EDGE = 64 * 1024          # 内容指纹只读头尾各 64KB
FP_CACHE = {}                # (路径, 大小, 修改时间) -> 指纹；同一次运行内反复导入不用重算
FP_CACHE_MAX = 200000
FP_GROUP_MAX = 400           # 一个大小分组最多比这么多份，防病态情况把导入拖住
_FP_LOCK = threading.Lock()


def _file_fp(p, st=None):
    """内容指纹：文件大小 + 头 64KB + 尾 64KB 的 sha1。

    照片、视频这类文件头尾就带着各自的元数据（EXIF、moov），
    头尾一样基本就是同一个文件，比全量哈希省掉几十 GB 的读盘。
    读不到（权限、文件正在被写）返回 None，调用方当"没法判断"处理。

    注意：这个指纹对"写元数据"是敏感的——Lightroom/PS 往文件头写关键字会把大小和头部都改掉，
    而且插入几 KB 会把后面所有字节的偏移整体平移，所以改成只取中段也躲不开（实测过）。
    因此**不要用它判断"是不是同一个文件"**，那是 vol+idx 的活；它只负责"内容是不是这份"。
    """
    try:
        if st is None:
            st = os.stat(p)
        key = (p, st.st_size, int(st.st_mtime))
        with _FP_LOCK:
            hit = FP_CACHE.get(key)
        if hit:
            return hit
        n = st.st_size
        h = hashlib.sha1(str(n).encode("ascii"))
        with open(p, "rb") as f:
            h.update(f.read(FP_EDGE))
            if n > 2 * FP_EDGE:
                f.seek(-FP_EDGE, os.SEEK_END)
                h.update(f.read(FP_EDGE))
        v = h.hexdigest()
        with _FP_LOCK:
            if len(FP_CACHE) > FP_CACHE_MAX:
                FP_CACHE.clear()      # 库换了/删了很多文件时会留下死键，简单粗暴清一次
            FP_CACHE[key] = v
        return v
    except OSError:
        return None


DUP_FP_CACHE = {}
DUP_FP_MID = 65536            # 中段每处读 64KB


def _dup_fp(p, st=None):
    """查重专用强指纹：大小 + 头尾各 64KB + 中段 1/4·1/2·3/4 各 64KB 的 sha1。

    没有直接给 `_file_fp` 加料：那个是导入时逐张算的，每多读一块就多一份 I/O。
    查重只在「大小已经撞上」的候选上算，多读 192KB 换掉一类假阳性很划算 ——
    有些录屏 MP4 的容器头（moov）和尾部索引完全一样、大小也一样，中间内容却不同，
    只比头尾会把两份不同的视频判成同一份。
    """
    try:
        if st is None:
            st = os.stat(p)
        key = (p, st.st_size, int(st.st_mtime))
        hit = DUP_FP_CACHE.get(key)
        if hit:
            return hit
        n = st.st_size
        h = hashlib.sha1(str(n).encode("ascii"))
        with open(p, "rb") as f:
            h.update(f.read(FP_EDGE))
            if n > 2 * FP_EDGE:
                f.seek(-FP_EDGE, os.SEEK_END)
                h.update(f.read(FP_EDGE))
            for frac in (0.25, 0.5, 0.75):
                off = int(n * frac)
                if 0 < off < n - DUP_FP_MID:
                    f.seek(off)
                    h.update(f.read(DUP_FP_MID))
        v = h.hexdigest()
        if len(DUP_FP_CACHE) > FP_CACHE_MAX:
            DUP_FP_CACHE.clear()
        DUP_FP_CACHE[key] = v
        return v
    except OSError:
        return None


# ---------- 文件身份（ident）：让标签跟着文件走，而不是跟着路径走 ----------
# 背景：tags / album_items 的主键都是路径。程序里搬文件时会成对改路径，但用户在资源管理器
# 改名、挪目录、换盘符之后路径就断了，标签变成无主的孤儿记录；反过来同一路径换了一张新图，
# 旧标签还会粘到新文件上。这里给每个文件记两种身份：
#   · vol + idx：NTFS 卷序号 + 文件索引，同卷改名/移动完全不变（不用读内容，最便宜）
#   · fp：文件中段取样的 sha1，跨卷、换盘符、程序外挪目录都能认回来（对元数据编辑免疫）
# path 只当"当前位置"的缓存，对不上时把记录标成 lost，交给对账去接，而不是当成新图。
IDENT_LAST = os.path.join(BASE_DIR, "ident_last.json")
_ident_lock = threading.Lock()
_IDENT_BUSY = [False]
IDENT_PROG = {"running": False, "phase": "", "done": 0, "total": 0, "msg": ""}
_IDENT_LAST = {"at": "", "moved": [], "lost": [], "changed": [], "suspect": [], "stats": {}}


def load_ident_last():
    global _IDENT_LAST
    try:
        with open(IDENT_LAST, encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            d = dict(_IDENT_LAST)
            d.update(raw)
            _IDENT_LAST = d
    except Exception:
        pass


def save_ident_last():
    try:
        tmp = IDENT_LAST + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_IDENT_LAST, f, ensure_ascii=False)
        os.replace(tmp, IDENT_LAST)
    except Exception:
        pass




if os.name == "nt":
    try:
        from ctypes import wintypes as _wt

        class _FILETIME(ctypes.Structure):
            _fields_ = [("dwLowDateTime", _wt.DWORD), ("dwHighDateTime", _wt.DWORD)]

        class _BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
            _fields_ = [("dwFileAttributes", _wt.DWORD),
                        ("ftCreationTime", _FILETIME),
                        ("ftLastAccessTime", _FILETIME),
                        ("ftLastWriteTime", _FILETIME),
                        ("dwVolumeSerialNumber", _wt.DWORD),
                        ("nFileSizeHigh", _wt.DWORD),
                        ("nFileSizeLow", _wt.DWORD),
                        ("nNumberOfLinks", _wt.DWORD),
                        ("nFileIndexHigh", _wt.DWORD),
                        ("nFileIndexLow", _wt.DWORD)]

        _K32 = ctypes.WinDLL("kernel32", use_last_error=True)
        _K32.CreateFileW.restype = _wt.HANDLE
        _K32.CreateFileW.argtypes = [_wt.LPCWSTR, _wt.DWORD, _wt.DWORD, ctypes.c_void_p,
                                     _wt.DWORD, _wt.DWORD, _wt.HANDLE]
        _K32.GetFileInformationByHandle.restype = _wt.BOOL
        _K32.GetFileInformationByHandle.argtypes = [_wt.HANDLE,
                                                    ctypes.POINTER(_BY_HANDLE_FILE_INFORMATION)]
        _K32.CloseHandle.argtypes = [_wt.HANDLE]
        _NTFS_OK = [True]
    except Exception:
        _NTFS_OK = [False]
else:
    _NTFS_OK = [False]


def _ntfs_id(path):
    """NTFS 卷序号 + 文件索引，同卷改名/移动不变。拿不到（非 NTFS、网络盘、被独占）返回 ("","")。"""
    if not _NTFS_OK[0]:
        return "", ""
    h = None
    try:
        # FILE_READ_ATTRIBUTES=0x80, 共享读/写/删=7, OPEN_EXISTING=3, 不跟随重解析点以外无特殊标志
        h = _K32.CreateFileW(str(path), 0x80, 7, None, 3, 0, None)
        if not h or h == ctypes.c_void_p(-1).value:
            return "", ""
        info = _BY_HANDLE_FILE_INFORMATION()
        if not _K32.GetFileInformationByHandle(h, ctypes.byref(info)):
            return "", ""
        idx = (int(info.nFileIndexHigh) << 32) | int(info.nFileIndexLow)
        return "%08x" % int(info.dwVolumeSerialNumber), "%016x" % idx
    except Exception:
        return "", ""
    finally:
        if h and h != ctypes.c_void_p(-1).value:
            try:
                _K32.CloseHandle(h)
            except Exception:
                pass


def _ident_row(path):
    try:
        con = db_conn(10)
        r = con.execute("select vol,idx,fp,size,mtime,state from ident where path=?",
                        (path,)).fetchone()
        con.close()
        return r
    except Exception:
        return None


def ident_touch(path, st=None, fp=None, state="ok"):
    """记/更新一个文件的身份。size+mtime 变了也照写（那是"同一路径换了文件"，由调用方先判断）。"""
    try:
        if st is None:
            st = os.stat(path)
        if fp is None:
            fp = _file_fp(path, st) or ""
        vol, idx = _ntfs_id(path)
        con = db_conn(10)
        con.execute("insert into ident(path,vol,idx,fp,size,mtime,state,updated,seen)"
                    " values(?,?,?,?,?,?,?,?,?)"
                    " on conflict(path) do update set vol=excluded.vol,idx=excluded.idx,fp=excluded.fp,"
                    " size=excluded.size,mtime=excluded.mtime,state=excluded.state,updated=excluded.updated,"
                    # seen 只在原来空着时补一次：已有值代表「第一次见到」，之后任何刷新都不许改写
                    " seen=case when ident.seen='' then excluded.seen else ident.seen end",
                    (path, vol, idx, fp, int(st.st_size), float(st.st_mtime), state,
                     datetime.now().isoformat(timespec="seconds"), _seen_ts(st)))
        con.commit()
        con.close()
        return True
    except Exception:
        return False


def ident_relocate(old, new):
    """文件换了位置：把 ident 与 tags / album_items / 相册封面里的路径一起迁过去。"""
    con = db_conn(10)
    try:
        con.execute("delete from ident where path=?", (new,))
        con.execute("update or ignore ident set path=? where path=?", (new, old))
        con.execute("update ident set state='ok' where path=?", (new,))
        con.execute("delete from tags where path=?", (new,))
        con.execute("update or ignore tags set path=? where path=?", (new, old))
        con.execute("delete from tags where path=?", (old,))
        con.execute("delete from album_items where path=?", (new,))
        con.execute("update or ignore album_items set path=? where path=?", (new, old))
        con.execute("delete from album_items where path=?", (old,))
        con.execute("update albums set cover=? where cover=?", (new, old))
        con.commit()
        return True
    except Exception:
        return False
    finally:
        con.close()


def ident_forget(paths):
    """失联记录彻底丢弃：ident + tags + 相册归属一起删（文件确实不在了才用）。"""
    paths = [str(p) for p in (paths or [])]
    if not paths:
        return 0
    con = db_conn(10)
    try:
        n = 0
        for p in paths:
            n += con.execute("delete from ident where path=?", (p,)).rowcount or 0
            con.execute("delete from tags where path=?", (p,))
            con.execute("delete from album_items where path=?", (p,))
        con.commit()
        return n
    except Exception:
        return 0
    finally:
        con.close()


def _ident_files_build(files, limit=None):
    """给还没身份记录（或 size+mtime 已变）的文件补 ident；返回 (补齐数, 换文件列表)。
    整趟只开一个连接、每 100 个提交一次——一个文件一次 connect+commit 会让 7000 张的
    首轮建库从半分钟拖到三分钟以上。"""
    changed = []
    con = db_conn(20)
    try:
        rows = {r[0]: (r[1], r[2], r[3], r[4], r[5], r[6])
                for r in con.execute("select path,vol,idx,fp,size,mtime,seen from ident")}
        todo = []
        for p in files:
            try:
                st = os.stat(p)
            except OSError:
                continue
            row = rows.get(p)
            # 已有身份且大小/时间都没变 → 本来可以跳过；但 seen（首次见到时刻）还空着的老库要补一次，
            # 不然「导入时间」永远走回退分支，等于没改。
            if (row and row[3]
                    and int(row[3]) == int(st.st_size)
                    and abs(float(row[4]) - st.st_mtime) < 0.001):
                if row[5]:
                    continue
                todo.append((p, st, row))
                continue
            todo.append((p, st, row))
        if limit:
            todo = todo[:limit]
        IDENT_PROG["total"] = len(todo)
        now = datetime.now().isoformat(timespec="seconds")
        for i, (p, st, row) in enumerate(todo, 1):
            fp = _file_fp(p, st) or ""
            vol, idx = _ntfs_id(p)
            state = "ok"
            if row and row[2] and fp and row[2] != fp:
                # 内容变了，先分清是"原地改写"还是"换了文件"：
                #   NTFS 编号没变、大小变化也在几 KB 量级 → 还是同一个文件：Lightroom/PS 往
                #     文件里写关键字、原地修图、改时间戳都会这样，标签照旧有效，不提示；
                #   编号变了，或同一编号但大小差一大截（原地被另一张图覆盖）→ 才提示"换图"；
                #   拿不到编号（网络盘、exFAT）→ 只看大小变化判断。
                old_size = int(row[3] or 0)
                delta = abs(int(st.st_size) - old_size)
                if row[0] and row[1] and vol and idx:
                    same_file = (row[0] == vol and row[1] == idx
                                 and delta <= max(65536, old_size * 0.10))
                else:
                    same_file = delta <= max(4096, old_size * 0.12)
                if not same_file:
                    changed.append({"path": p, "old_fp": row[2], "new_fp": fp})
                    state = "changed"
            con.execute(
                "insert into ident(path,vol,idx,fp,size,mtime,state,updated,seen)"
                " values(?,?,?,?,?,?,?,?,?)"
                " on conflict(path) do update set vol=excluded.vol,idx=excluded.idx,fp=excluded.fp,"
                " size=excluded.size,mtime=excluded.mtime,state=excluded.state,updated=excluded.updated,"
                " seen=case when ident.seen='' then excluded.seen else ident.seen end",
                (p, vol, idx, fp, int(st.st_size), float(st.st_mtime), state, now,
                 (row[5] if row and len(row) > 5 and row[5] else _seen_ts(st))))
            if i % 100 == 0:
                con.commit()
                IDENT_PROG["done"] = i
        con.commit()
        IDENT_PROG["done"] = len(todo)
        return len(todo), changed
    finally:
        con.close()


def _ident_build_job():
    try:
        IDENT_PROG.update({"running": True, "phase": "build", "done": 0, "total": 0,
                           "msg": "正在给库里的文件记身份…"})
        files, _ = snapshot()
        IDENT_PROG["total"] = len(files)
        n, changed = _ident_files_build(files)
        _IDENT_LAST["changed"] = changed[:200]
        _IDENT_LAST["at"] = datetime.now().isoformat(timespec="seconds")
        _IDENT_LAST["stats"] = dict(_IDENT_LAST.get("stats") or {}, built=n)
        save_ident_last()
        IDENT_PROG["msg"] = "身份已就绪：%d 张" % n
        # 身份表刚补上 seen（首次见到时刻），文件列表缓存得重算一次，导入时间才会切到新口径
        try:
            _invalidate_files()
        except Exception:
            pass
    except Exception as e:
        IDENT_PROG["msg"] = "建立身份失败：%s" % e
    finally:
        IDENT_PROG.update({"running": False, "phase": ""})
        _IDENT_BUSY[0] = False


def start_ident_build():
    if _IDENT_BUSY[0]:
        return False
    _IDENT_BUSY[0] = True
    threading.Thread(target=_ident_build_job, daemon=True).start()
    return True


def _ident_reconcile_job():
    """对账：库里现在有哪些文件 vs ident 记的位置，靠 vol+idx → fp → 同名同大小 三级匹配找回。"""
    try:
        IDENT_PROG.update({"running": True, "phase": "scan", "done": 0, "total": 0,
                           "msg": "正在重扫图库…"})
        scan_lib()
        # 新出现的文件先补身份（老库第一次对账时这一步把整库指纹建起来）
        files, _ = snapshot()
        IDENT_PROG.update({"phase": "build", "done": 0, "total": len(files),
                           "msg": "正在核对文件身份…"})
        _ident_files_build(files, limit=None)
        con = db_conn(10)
        rows = con.execute("select path,vol,idx,fp,size,mtime,state from ident").fetchall()
        con.close()
        cur = set(PATHSET)
        # 候选池必须是"现在库里的**所有**文件"，不能只挑没有身份记录的那批：
        # 被搬走的文件会以新路径重新入库、当场就有了自己的身份记录，
        # 只认"没记录的文件"的话永远匹配不到它，改名就永远找不回来。
        cur_rows = [r for r in rows if r[0] in cur]
        lost = [r for r in rows if r[0] not in cur]
        # 目标路径自己已经有标签的，不能悄悄覆盖，退回到"疑似"让人决定
        con = db_conn(10)
        try:
            tagged = {r[0] for r in con.execute("select path from tags")}
        finally:
            con.close()
        by_vidx, by_fp, by_seen = {}, {}, {}
        for p, vol, idx, fp, size, mt, _st in cur_rows:
            if vol and idx:
                by_vidx[(vol, idx)] = p
            if fp:
                by_fp.setdefault(fp, []).append(p)
            by_seen.setdefault((os.path.basename(p).lower(), int(size or 0)), []).append(p)
        IDENT_PROG.update({"phase": "match", "done": 0, "total": len(lost),
                           "msg": "正在比对 %d 条断掉的记录…" % len(lost)})
        moved, unresolved, suspect = [], [], []
        used = set()
        for r in lost:
            p0, vol, idx, fp, size, mt, _state = r
            hit, how = None, ""
            if vol and idx and by_vidx.get((vol, idx)):
                hit, how = by_vidx[(vol, idx)], "文件编号"
            elif fp and by_fp.get(fp):
                # 内容指纹只认「库里只有这一份」的情况。同一内容有多份（复制出来的副本、
                # 原图与备份）时无法判断哪一份才是原来那张，硬认会把标签贴到别人身上，
                # 这种一律降级成"疑似"，让人自己决定。
                cand = [p for p in by_fp[fp] if p not in used and p not in tagged]
                if len(by_fp[fp]) == 1 and cand:
                    hit, how = cand[0], "内容指纹"
                elif len(by_fp[fp]) > 1:
                    same_name = [p for p in cand
                                 if os.path.basename(p).lower() == os.path.basename(p0).lower()]
                    suspect.append({"from": p0, "to": (same_name or cand or [""])[0],
                                    "how": "内容相同 %d 份" % len(by_fp[fp])})
                    continue
            if hit and hit not in used and hit not in tagged:
                if ident_relocate(p0, hit):
                    used.add(hit)
                    moved.append({"from": p0, "to": hit, "how": how})
                continue
            # 弱匹配：同名同大小，内容读不出来时也留个线索，但不自动改
            cand = [p for p in by_seen.get((os.path.basename(p0).lower(), int(size or 0)), [])
                    if p not in used]
            if cand and cand[0] in tagged:
                suspect.append({"from": p0, "to": cand[0], "how": "同名同大小（目标已有标签）"})
            elif cand:
                suspect.append({"from": p0, "to": cand[0], "how": "同名同大小"})
            else:
                unresolved.append({"path": p0, "size": int(size or 0),
                                   "mtime": float(mt or 0)})
        # 落库：找不回的标 lost，下次还能继续接
        con = db_conn(10)
        try:
            con.executemany("update ident set state='lost' where path=?",
                            [(u["path"],) for u in unresolved])
            con.commit()
        finally:
            con.close()
        _IDENT_LAST.update({"at": datetime.now().isoformat(timespec="seconds"),
                            "moved": moved[:200], "lost": unresolved[:500],
                            "suspect": suspect[:200]})
        _IDENT_LAST["stats"] = dict(_IDENT_LAST.get("stats") or {},
                                    moved=len(moved), lost=len(unresolved),
                                    suspect=len(suspect))
        save_ident_last()
        IDENT_PROG["msg"] = "对账完成：找回 %d，失联 %d" % (len(moved), len(unresolved))
        if moved:
            _invalidate_files()
    except Exception as e:
        IDENT_PROG["msg"] = "对账失败：%s" % e
    finally:
        IDENT_PROG.update({"running": False, "phase": ""})
        _IDENT_BUSY[0] = False


def start_ident_reconcile():
    if _IDENT_BUSY[0]:
        return False
    _IDENT_BUSY[0] = True
    threading.Thread(target=_ident_reconcile_job, daemon=True).start()
    return True


def ident_status():
    with _ident_lock:
        try:
            con = db_conn(10)
            total = con.execute("select count(*) from ident").fetchone()[0]
            lost = con.execute("select count(*) from ident where state='lost'").fetchone()[0]
            con.close()
        except Exception:
            total = lost = 0
    return {"ok": True, "prog": dict(IDENT_PROG), "last": _IDENT_LAST,
            "count": {"total": total, "lost": lost}}


def _media_walk(root, only_new=False):
    """列出 root 下所有图片/视频，按需过滤掉「库里已经有一份」的。

    两级口径，先快后准：
      1. 同名 + 同大小 → 直接当已导入（只 stat，不读内容）。这就是"同一个文件夹导入两遍"，
         也是最常见的情况，必须瞬间返回。
      2. 大小撞上但名字不同 → 比内容（`_file_fp`：大小 + 头尾各 64KB 的 sha1）。
         改过名的同一张照片、同一个 GIF 换个名字再存一遍，都能认出来。
    所以：
      · 改名的重复不再多导一份（旧口径的漏判）；
      · 名字和大小都撞上的不同文件，仍按快路径跳过（概率极低，且内容比对要多读几十 GB 换这点准确度不值）；
      · 重新压缩/导出导致大小变了，按新文件处理——那本来就是另一份文件。
      · 云文件（iCloud/OneDrive 只留了索引、内容还在云端）单独计数、不进导入列表：
        本地一个字节都没有，硬拷只会得到空壳或直接报错。
    """
    items, skip, stub, dup_src = [], 0, 0, []
    keys, by_size = {}, {}
    if only_new:
        files, _ = snapshot()
        for p in files:
            try:
                st = os.stat(p)
            except OSError:
                continue
            keys.setdefault((os.path.basename(p).lower(), st.st_size), p)
            by_size.setdefault(st.st_size, []).append(p)
    lib = LIB
    # 可以一次选好几个根（用户在浏览框里勾了几个文件夹）；互相包含的只走外层一遍
    roots = [root] if isinstance(root, str) else [r for r in (root or []) if r]
    picked = []
    for r in roots:
        r = os.path.abspath(r)
        if any(_norm_path(r) == _norm_path(q) or _is_under(r, q) for q in picked):
            continue
        picked.append(r)
    batch = {}         # 本批已收的（名字+大小）-> 它的内容指纹：几个选中目录互为副本时只导一份
    for base in picked:
        for dp, dns, fns in os.walk(base):
            # 隐藏目录、系统目录、以及库自身（选了个包含整理库的大目录时别把库倒进库）
            dns[:] = [d for d in dns
                      if not d.startswith(".") and d not in ("$RECYCLE.BIN", "System Volume Information")
                      and not _is_under(os.path.join(dp, d), lib)]
            for fn in fns:
                if os.path.splitext(fn)[1].lower() not in MEDIA_EXT:
                    continue
                p = os.path.join(dp, fn)
                if _is_under(p, lib):
                    continue
                if _is_cloud_stub(p):
                    stub += 1
                    continue
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                bk = (fn.lower(), st.st_size)
                if bk in batch:
                    # 本批里已经收过同名同大小的：仍然要比内容，撞名撞大小不等于同一份
                    fp0 = _dup_fp(p, st)
                    if fp0 and fp0 == batch[bk]:
                        skip += 1
                        continue
                if keys:
                    if bk in keys:
                        # 同名同大小：库里可能已经有同一份，也可能只是撞名撞大小（不同相机各自的
                        # IMG_0001、同一尺寸导出）。跳过之前必须比一次内容——只按名字+大小跳过，
                        # 撞上的那份真文件就永远进不了库，而且没有任何提示。
                        # 内容一致 → 判重跳过（抄下库内那一份的路径，删之前还要再比一次强指纹）；
                        # 内容不同 → 当新文件导，落盘时 _unique_name 会自动改名，不会覆盖。
                        twin = keys[bk]
                        fp = _dup_fp(p, st)
                        if fp and _dup_fp(twin) == fp:
                            dup_src.append((p, twin))
                            skip += 1
                            continue
                        batch[bk] = _dup_fp(p, st)
                        items.append(p)
                        continue
                    same = by_size.get(st.st_size)
                    if same:
                        fp = _dup_fp(p, st)
                        hit = None
                        if fp:
                            for q in same[:FP_GROUP_MAX]:
                                if _dup_fp(q) == fp:
                                    hit = q
                                    break
                        if hit:
                            dup_src.append((p, hit))    # 改了名的同一份，也一样处理
                            skip += 1
                            continue
                batch.setdefault(bk, _dup_fp(p, st))
                items.append(p)
    return items, skip, stub, dup_src


def _date_from_name(name):
    """文件名里的日期：20230501 / 2023-05-01 / 2023_05_01_12_00_00 都认。"""
    m = re.search(r"((?:19|20)\d{2})[-_.]?([01]\d)[-_.]?([0-3]\d)", name)
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    return None


def _datetime_from_name(name):
    """文件名里的完整时刻：2023_05_01_12_00_00 / 20230501_120000 / 2023-05-01 12-00-00 等。"""
    m = re.search(r"((?:19|20)\d{2})[-_.]?([01]\d)[-_.]?([0-3]\d)[ _\-T.]"
                  r"([0-2]\d)[-_.:]?([0-5]\d)(?:[-_.:]?([0-5]\d))?", name)
    if not m:
        return None
    try:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                        int(m.group(4)), int(m.group(5)), int(m.group(6) or 0))
    except ValueError:
        return None


def _probe_text_private(path):
    """ffmpeg -i 的 stderr（视频元数据都在这里）。

    走 subprocess 把 stderr 直接接到临时文件：`_win_create_process` 那条路 CreateFileW
    没给可继承的 SECURITY_ATTRIBUTES，子进程拿到的句柄无效，stderr 会整段丢掉
    （实测 err 文件 0 字节，于是视频永远"没有拍摄时间"）。
    CREATE_NO_WINDOW 保证 GUI 进程里不闪黑框。
    """
    ff = ffmpeg_exe()
    if not ff:
        return ""
    tmp = ""
    try:
        # 落系统临时目录：程序可能装在只读位置（Program Files / 只读盘），
        # 那一刻 mkstemp 失败会让所有视频都判成「没有拍摄时间」而落进 04。
        fd, tmp = tempfile.mkstemp(prefix="pwprobe_", suffix=".log")
        os.close(fd)
        with open(tmp, "wb") as f:
            p = subprocess.Popen([ff, "-hide_banner", "-i", path], stdout=f, stderr=f,
                                 creationflags=0x08000000)
            try:
                p.wait(timeout=20)
            except subprocess.TimeoutExpired:
                # 坏文件会把 ffmpeg 卡住，超时必须杀掉，否则进程一直留在后台
                try:
                    p.kill()
                    p.wait(timeout=3)
                except Exception:
                    pass
        with open(tmp, encoding="utf-8", errors="ignore") as f:
            return f.read()
    except Exception:
        return ""
    finally:
        if tmp:
            try:
                os.remove(tmp)
            except Exception:
                pass


def _video_shot_info(path):
    """视频拍摄时刻 (datetime, 是否精确到时刻)。
    优先 QuickTime 本地拍摄时间 creationdate（和照片 EXIF 一样是现场墙上时间），
    其次容器 creation_time（UTC，转本机时区），最后文件名里的日期/时刻。"""
    txt = _probe_text_private(path)
    if txt:
        cd = re.search(r"com\.apple\.quicktime\.creationdate\s*:\s*"
                       r"((?:19|20)\d{2})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?", txt)
        if cd:
            try:
                return datetime(int(cd.group(1)), int(cd.group(2)), int(cd.group(3)),
                                int(cd.group(4)), int(cd.group(5)), int(cd.group(6) or 0)), True
            except ValueError:
                pass
        m = re.search(r"creation_time\s*:\s*((?:19|20)\d{2}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}"
                      r"(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)", txt)
        if m:
            s = m.group(1).strip()
            try:
                dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
                if dt.tzinfo is not None:
                    dt = dt.astimezone().replace(tzinfo=None)
                return dt, True
            except ValueError:
                pass
    dn = _datetime_from_name(os.path.basename(path))
    if dn is not None:
        return dn, True
    dd = _date_from_name(os.path.basename(path))
    if dd is not None:
        return dd, False
    return None, False


def _video_shot(path):
    """视频拍摄时间：优先容器元数据拍摄时间，没有再从文件名里取日期。"""
    d, _t = _video_shot_info(path)
    return d


def _image_cam_shot(path):
    """只取「厂商/机型 + 拍摄时间」，不为了尺寸去解 RAW（导入要快）。"""
    info = {}
    ext = os.path.splitext(path)[1].lower()
    try:
        if ext in RAW_EXTS:
            g = _tiff_exif_dict(path)
            if g:
                _apply_exif(g, info)
            else:
                b = arw_preview_bytes(path)      # 非 TIFF 容器（CR3 之类）才走内嵌预览
                if b:
                    with Image.open(io.BytesIO(b)) as im:
                        _fill_exif(im, info)
        else:
            with Image.open(path) as im:
                _fill_exif(im, info)
    except Exception:
        return "", ""
    return (info.get("camera") or "").strip(), (info.get("shot") or "").strip()


CJK_RE = re.compile(r"[\u4e00-\u9fff]")

# 「移动到文件夹」弹层只列这四个顶层分类；选中后由 _smart_sub() 决定落到哪一层
SMART_CATS = ("01_拍摄照片", "02_拍摄视频", "03_网络素材", "04_其他视频")


def _shot_dt(path, ext):
    """拍摄时间，按可靠性依次退：容器元数据/EXIF → 文件名里的日期 → 所在文件夹名（2015-12 / 2015）
    → 文件 mtime。打包版没有 ffprobe 时很多视频（和老图）都取不到元数据，靠后两级兜住。"""
    try:
        if ext in VIDEO_EXT:
            d = _video_shot(path)
            if d:
                return d
        else:
            _cam, shot = _image_cam_shot(path)
            m = re.match(r"^((?:19|20)\d{2})-(\d{2})-(\d{2})", shot or "")
            if m:
                return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except Exception:
        pass
    try:
        d = _date_from_name(os.path.basename(path))
        if d:
            return d
    except Exception:
        pass
    try:
        m = re.match(r"^((?:19|20)\d{2})(?:-(\d{2}))?$", os.path.basename(os.path.dirname(path)) or "")
        if m:
            return datetime(int(m.group(1)), int(m.group(2) or 1), 1)
    except Exception:
        pass
    try:
        return datetime.fromtimestamp(os.path.getmtime(path))
    except OSError:
        return datetime.now()


def _smart_sub(path, cat):
    """选中四个顶层分类后，这张图该落到它下面的哪一层（按本库既有的目录习惯）：
    01 拍摄照片 / 02 拍摄视频 → 「年 / 年-月」；03 网络素材 → 三个类型目录；
    04 其他视频 → 这个目录本来就是平的，只有「年-月」。"""
    ext = os.path.splitext(path)[1].lower()
    d = _shot_dt(path, ext)
    y, ym = "%04d" % d.year, "%04d-%02d" % (d.year, d.month)
    if cat == "03_网络素材":
        if ext in (".gif", ".apng"):
            return ["GIF动图"]
        # 与导入同一套习惯：中文名的图文段子进「表情与段子图」，其余随机英文名进「网络图片」
        if CJK_RE.search(os.path.splitext(os.path.basename(path))[0]):
            return ["表情与段子图"]
        return ["网络图片"]
    if cat == "04_其他视频":
        return [ym]
    return [y, ym]


def _import_target(path):
    """算目标相对目录与分类键。分类键 01/02/03/04 与整理库四个顶层目录对应。"""
    ext = os.path.splitext(path)[1].lower()
    name = os.path.basename(path)
    try:
        mt = datetime.fromtimestamp(os.path.getmtime(path))
    except OSError:
        mt = datetime.now()
    if ext in VIDEO_EXT:
        d = _video_shot(path)
        if d:
            return os.path.join("02_拍摄视频", "%04d" % d.year, "%04d-%02d" % (d.year, d.month)), "02"
        return os.path.join("04_其他视频", "%04d-%02d" % (mt.year, mt.month)), "04"
    cam, shot = _image_cam_shot(path)
    if cam:
        m = re.match(r"^((?:19|20)\d{2})[-:/](\d{1,2})", shot or "")
        d = None
        if m:
            try:
                d = datetime(int(m.group(1)), int(m.group(2)), 1)
            except ValueError:
                d = None
        if d is None:
            d = mt
        return os.path.join("01_拍摄照片", "%04d" % d.year, "%04d-%02d" % (d.year, d.month)), "01"
    # 网络素材：动图单独一桶；中文名的图文段子（本库的习惯命名）进「表情与段子图」；
    # 其余（微博/推特这类随机英文名）进「网络图片」。
    if ext in (".gif", ".apng"):
        sub = "GIF动图"
    elif CJK_RE.search(os.path.splitext(name)[0]):
        sub = "表情与段子图"
    else:
        sub = "网络图片"
    return os.path.join("03_网络素材", sub), "03"


# 导入目标（相对目录 + 分类键）的结果缓存：浏览框里的分类计数已经按同样的判定算过一遍，
# 导入时直接取，别让 EXIF / ffprobe 白跑第二遍——实测视频一个 ffprobe 就 80ms。
_TGT_CACHE = {}
_TGT_CACHE_MAX = 60000
_TGT_CACHE_LOCK = threading.Lock()


def _import_target_cached(path, st=None):
    """带缓存的 `_import_target`。键里带 size 与 mtime，文件被换过就自然失效；
    超过 6 万条整体清空（一张重算也就几毫秒，不如省下字典本身的开销）。"""
    if st is None:
        try:
            st = os.stat(path)
        except OSError:
            st = None
    key = (path, st.st_size, st.st_mtime_ns) if st is not None else (path, -1, -1)
    with _TGT_CACHE_LOCK:
        hit = _TGT_CACHE.get(key)
    if hit is not None:
        return hit
    val = _import_target(path)
    with _TGT_CACHE_LOCK:
        if len(_TGT_CACHE) >= _TGT_CACHE_MAX:
            _TGT_CACHE.clear()
        _TGT_CACHE[key] = val
    return val


def _imp_snapshot():
    with _IMP_LOCK:
        job = _IMP["job"]
        if not job:
            return {"ok": True, "state": "idle"}
        out = {k: job.get(k) for k in
               ("id", "state", "dir", "total", "done", "current", "counts",
                "skipped", "dups", "failed", "deleted", "deleted_dups", "dup_mismatch",
                "only_new", "delete_src", "delete_dup", "retry_notice")}
        out["errors"] = list(job.get("errors") or [])[-5:]
        out["error_count"] = len(job.get("errors") or [])
        t1 = job.get("t1") or time.time()
        out["elapsed"] = round(t1 - (job.get("t0") or t1), 1)
        out["ok"] = True
    return out


IMP_PREFETCH = 6          # 复制前预算目标目录的线程数：EXIF / ffprobe 是 I/O，6 条约 4 倍（流水线实测 3.1–4.2×）
IMP_LOOKAHEAD = 192       # 一次最多预取这么多条，用户点停止时不用把剩下的都算完


def _imp_probe(p):
    """复制前要的两样东西：去重键 + 目标目录。都在这里算好，主线程只管落盘。
    目标走 `_import_target_cached`：浏览框分类计数时算过就直接命中。"""
    try:
        st = os.stat(p)
        # 去重键带上内容指纹：同名同大小但内容不同的是两份东西，不能算「本批重复」
        key = (os.path.basename(p).lower(), st.st_size, _file_fp(p, st) or "")
    except OSError:
        st, key = None, None
    try:
        rel, cat = _import_target_cached(p, st)
    except Exception:
        rel, cat = os.path.join("03_网络素材", "网络图片"), "03"
    return rel, cat, key


def _imp_worker(job):
    lib = job["lib"]
    seen = set()          # 本批已经复制过的 (文件名, 大小)：源里同一份东西出现两次只留一份
    items = job["items"]
    ex = ThreadPoolExecutor(max_workers=IMP_PREFETCH)
    try:
        for start in range(0, len(items), IMP_LOOKAHEAD):
            if _IMP_STOP[0]:
                job["state"] = "stopped"
                break
            span = items[start:start + IMP_LOOKAHEAD]
            futs = [ex.submit(_imp_probe, p) for p in span]
            for p, fut in zip(span, futs):
                if _IMP_STOP[0]:
                    job["state"] = "stopped"
                    break
                name = os.path.basename(p)
                try:
                    rel, cat, key = fut.result()
                except Exception as e:
                    job["failed"] += 1
                    if len(job["errors"]) < 40:
                        job["errors"].append([name, str(e)[:200]])
                    job["done"] += 1
                    continue
                if key and key in seen:
                    job["dups"] += 1
                    job["done"] += 1
                    continue
                dst_dir = os.path.join(lib, rel)
                try:
                    os.makedirs(dst_dir, exist_ok=True)
                    dst = os.path.join(dst_dir, _unique_name(dst_dir, name))
                    shutil.copy2(p, dst)          # copy2 保留 mtime，日期排序才不会全变今天
                except Exception as e:
                    job["failed"] += 1
                    if len(job["errors"]) < 40:
                        job["errors"].append([name, str(e)[:200]])
                    job["done"] += 1
                    continue
                if key:
                    seen.add(key)
                job["counts"][cat] = job["counts"].get(cat, 0) + 1
                if job["delete_src"]:
                    ok, msg = to_recycle_bin(p)
                    if ok:
                        job["deleted"] += 1
                    elif len(job["errors"]) < 40:
                        job["errors"].append([name, "原文件删除失败：" + msg])
                job["done"] += 1
                job["current"] = name
        # 判重跳过的原件：库里已经有同一份，勾了「送回收站」就一并清掉，
        # 否则用户导完一批，源目录里那些「其实已经在库里」的原件还得手工收拾
        if job.get("delete_dup") and job.get("dups_src"):
            for p, twin in job["dups_src"]:
                if _IMP_STOP[0]:
                    break
                job["current"] = "复核并清理重复：" + os.path.basename(p)
                # 「名字+大小相同」只是疑似：删之前再拿库内那一份比一次内容指纹
                # （大小 + 头尾各 64KB + 中段 1/4·1/2·3/4 各 64KB），不一致就不删，只记一笔
                try:
                    a = _dup_fp(p)
                    b = _dup_fp(twin)
                except OSError:
                    a = b = None
                if not a or a != b:
                    job["dup_mismatch"] += 1
                    if len(job["errors"]) < 40:
                        job["errors"].append([os.path.basename(p), "内容和库里那份不一致，没删"])
                    continue
                ok, msg = to_recycle_bin(p)
                if ok:
                    job["deleted_dups"] += 1
                elif len(job["errors"]) < 40:
                    job["errors"].append([os.path.basename(p), "重复件删除失败：" + msg])
            job["current"] = ""
    except Exception as e:
        job["state"] = "error"
        job["errors"].append(["-", str(e)[:300]])
    finally:
        job["current"] = ""
        try:
            ex.shutdown(wait=False, cancel_futures=True)
        except TypeError:
            ex.shutdown(wait=False)
        try:
            scan_lib()                         # 新文件进索引，缩略图/尺寸后台补
            start_thumb_worker()
            start_dims_worker()
        except Exception:
            pass
        _invalidate_files()
        try:
            rn = _imp_finish_issue(job)
            if rn:
                job["retry_notice"] = rn
        except Exception:
            pass
        job["t1"] = time.time()
        # 索引建完才置 done：前端一看到 done 就立刻拉 /api/files，
        # 早置会让「导入完成」弹出来而列表里还没有新图。
        if job["state"] == "running":
            job["state"] = "done"


def _imp_finish_issue(job):
    """导入结束时把失败落盘（软件关掉/闪退后再开也能看到），
    手机补导时对比上一次失败：补齐了返回 resolved，还缺的返回 still / partial_retry。"""
    now = time.time()
    errs = job.get("errors") or []
    failed = int(job.get("failed") or 0)
    pc = job.get("phone_ctx")
    if pc:
        try:
            st = phone_pick_state()
            cur = phone_issue_from_state(st) or {}
        except Exception:
            st, cur = {}, {}
        prev = pc.get("prev") or {}
        try:
            if os.path.exists(PHONE_PREV_ISSUE):
                os.remove(PHONE_PREV_ISSUE)
        except Exception:
            pass
        if cur.get("note"):
            d = dict(cur)
            d["at"] = now
            d["sig"] = "phone|done|" + d.get("note", "")
            d["dismissed"] = False
            import_issue_write(d)
            return {"kind": "still", "folders": d.get("folders") or [],
                    "note": d.get("note", ""), "failed": failed}
        if failed > 0:
            note = "导入 %d 个文件失败" % failed
            if errs:
                note += "（示例：" + "；".join("%s：%s" % (n, e) for n, e in errs[:3]) + "）"
            d = {"at": now, "kind": "import", "note": note,
                 "folders": [str(x) for x in (st.get("selectedFolders") or [])],
                 "dismissed": False, "sig": "imp|phone|%d" % (now * 1000)}
            import_issue_write(d)
            return {"kind": "import_failed", "failed": failed}
        selected = [str(x) for x in (st.get("selectedFolders") or [])]
        prev_folders = [str(x) for x in (prev.get("folders") or []) if x]
        if prev:
            if not prev_folders:
                import_issue_clear(only_sig=prev.get("sig"))
                return {"kind": "resolved", "folders": [], "remaining": []}
            resolved = [f for f in prev_folders if f in selected]
            remaining = [f for f in prev_folders if f not in selected]
            if remaining:
                d = dict(prev)
                d["folders"] = remaining
                d["dismissed"] = False
                d["sig"] = "phone|remaining|" + ",".join(remaining)
                import_issue_write(d)
            else:
                import_issue_clear(only_sig=prev.get("sig"))
                old = import_issue_read()
                if old and old.get("kind") == "phone" and not old.get("dismissed"):
                    import_issue_clear()
            return {"kind": "resolved" if not remaining else "partial_retry",
                    "folders": resolved, "remaining": remaining}
        return None
    if failed > 0 or job.get("state") == "error":
        note = ("导入 %d 个文件失败" % failed) if failed else "导入出错停下"
        if errs:
            note += "（示例：" + "；".join("%s：%s" % (n, e) for n, e in errs[:3]) + "）"
        d = {"at": now, "kind": "import", "note": note, "source": job.get("dir", ""),
             "folders": [], "dismissed": False, "sig": "imp|%d" % (now * 1000)}
        import_issue_write(d)
        return {"kind": "import_failed", "failed": failed}
    return None


def _is_drive_root(p):
    r"""盘符根（D:\ 这种）不算能导入的文件夹：整盘遍历几分钟起步，还容易把系统目录拖进来。"""
    try:
        drive, tail = os.path.splitdrive(os.path.abspath(p))
        return bool(drive) and tail.strip("\\/") == ""
    except Exception:
        return False


def _imp_roots(src):
    """把前端传来的 dir / dirs 规整成一个根列表，顺手挡掉不该导的（磁盘根、整理库自己）。"""
    cand = [src] if isinstance(src, str) else [x for x in (src or []) if isinstance(x, str)]
    roots, err = [], ""
    for raw in cand:
        raw = (raw or "").strip()
        if not raw:
            continue
        r = os.path.abspath(raw)
        if not os.path.isdir(r):
            err = err or ("文件夹不存在或不可访问：%s" % raw)
            continue
        if _is_drive_root(r):
            err = err or "这是整个磁盘的根目录，请选里面的具体文件夹"
            continue
        if _norm_path(r) == _norm_path(LIB) or _is_under(r, LIB):
            err = err or "不能导入整理库自己（请选库外的文件夹）"
            continue
        roots.append(r)
    return roots, err


def imp_start(src, only_new, delete_src, delete_dup=False):
    roots, err = _imp_roots(src)
    if err:
        return {"ok": False, "error": err}
    if not roots:
        return {"ok": False, "error": "请先选一个文件夹"}
    with _IMP_LOCK:
        if _IMP_BUSY[0] or (_IMP["job"] and _IMP["job"].get("state") == "running"):
            return {"ok": False, "error": "已经有一个导入任务在跑，等它结束或先停止"}
        _IMP_BUSY[0] = True        # 遍历要几秒，这期间再点一次不能起第二个线程
    try:
        items, skip, stub, dup_src = _media_walk(roots, only_new=bool(only_new))
        if not items and not (delete_dup and dup_src):
            return {"ok": False, "error": "这个文件夹里没有可导入的图片或视频（或都已导入）",
                    "skipped": skip, "stub": stub}
        job = {"id": "%d" % int(time.time() * 1000), "state": "running",
               "dir": roots[0] if len(roots) == 1 else ("、".join(roots[:2]) + ("等 %d 个文件夹" % len(roots) if len(roots) > 2 else "")),
               "dirs": roots,
               "lib": LIB, "items": items, "total": len(items), "done": 0, "current": "",
               "counts": {"01": 0, "02": 0, "03": 0, "04": 0},
               "skipped": skip, "stub": stub, "dups": 0, "failed": 0, "deleted": 0, "errors": [],
               "dups_src": dup_src, "deleted_dups": 0, "dup_mismatch": 0,
               "delete_dup": bool(delete_dup),
               "only_new": bool(only_new), "delete_src": bool(delete_src), "t0": time.time()}
        # 手机暂存区导入：记下这次拷贝有没有报问题，以及上一次要补导的失败记录
        try:
            if any(_norm_path(r) == _norm_path(PHONE_STAGE) or _is_under(r, PHONE_STAGE) for r in roots):
                prev = None
                try:
                    with io.open(PHONE_PREV_ISSUE, encoding="utf-8") as f:
                        prev = (json.load(f) or {}).get("prev")
                except Exception:
                    pass
                if not prev:
                    old = import_issue_read()
                    if old and old.get("kind") == "phone" and not old.get("dismissed"):
                        prev = old
                job["phone_ctx"] = {"prev": prev}
        except Exception:
            pass
        _IMP_STOP[0] = False
        with _IMP_LOCK:
            _IMP["job"] = job
        threading.Thread(target=_imp_worker, args=(job,), daemon=True).start()
        return _imp_snapshot()
    finally:
        _IMP_BUSY[0] = False


CAM_SAMPLE_MAX = 200      # 打开对话框时先抽这么多张给个初值；精确统计交给后台逐张跑
# 云占位（iCloud / OneDrive 没下载）：本地只有索引，open 直接 EINVAL，读不到 EXIF 也不算"没相机信息"
CLOUD_STUB_ATTR = 0x400000
_CAMSCAN = {"tok": 0, "running": False, "done": 0, "total": 0, "nocam": 0, "withcam": 0, "at": ""}
_CAMSCAN_LOCK = threading.Lock()


def _is_cloud_stub(path, st=None):
    try:
        st = st or os.stat(path)
        return bool(getattr(st, "st_file_attributes", 0) & CLOUD_STUB_ATTR)
    except OSError:
        return False


CAMSCAN_WORKERS = 6       # 分类计数也并行：视频 ffprobe 一个 80ms，单线程一批就差几倍


def _cam_probe(p):
    """分类计数的单张：先判云占位，再按导入同一套判定算目标目录（结果顺带进缓存给导入用）。"""
    try:
        st = os.stat(p)
    except OSError:
        st = None
    if _is_cloud_stub(p, st):
        return "c03", True          # 云占位读不到元数据，导入时会按普通图片落到 03
    _rel, cat = _import_target_cached(p, st)
    return "c" + str(cat), False


def _cam_scan_start(items, skip=0):
    """后台逐张按「导入时真正用的那个判定」跑一遍（`_import_target`），把每一类会落多少张数清。
    打开对话框不能等这个：单张几毫秒、视频还要 ffprobe，所以先给个总览再刷数字；
    判定按 6 线程并行跑，结果同时留在 `_import_target_cached` 里，导入时不再重算。"""
    # 图片先跑、视频后跑：前者的数字十几秒就能出来，后者要等 ffprobe
    ordered = sorted(items, key=lambda p: 0 if os.path.splitext(p)[1].lower() in IMAGE_EXT else 1)
    with _CAMSCAN_LOCK:
        tok = int(_CAMSCAN.get("tok") or 0) + 1
        _CAMSCAN.update({"tok": tok, "running": True, "done": 0, "total": len(ordered),
                         "c01": 0, "c02": 0, "c03": 0, "c04": 0, "stub": 0, "skip": int(skip or 0),
                         "at": datetime.now().isoformat(timespec="seconds")})

    def work():
        tally = {"c01": 0, "c02": 0, "c03": 0, "c04": 0, "stub": 0}
        ex = ThreadPoolExecutor(max_workers=CAMSCAN_WORKERS)
        try:
            futs = [ex.submit(_cam_probe, p) for p in ordered]
            for i, fut in enumerate(futs, 1):
                if _CAMSCAN.get("tok") != tok:      # 又点了一次浏览，这一轮作废
                    return
                try:
                    k, stub = fut.result()
                except Exception:
                    k, stub = "c03", False
                tally[k] = tally.get(k, 0) + 1
                if stub:
                    tally["stub"] += 1
                if i % 20 == 0 or i == len(ordered):
                    upd = {"done": i}
                    upd.update(tally)
                    _CAMSCAN.update(upd)
            upd = {"running": False, "done": len(ordered)}
            upd.update(tally)
            _CAMSCAN.update(upd)
        finally:
            try:
                ex.shutdown(wait=False, cancel_futures=True)
            except TypeError:
                ex.shutdown(wait=False)

    try:
        threading.Thread(target=work, daemon=True).start()
    except Exception:
        _CAMSCAN.update({"running": False})


# ---------- 查找相同文件（内容相同、名字不同）----------
# 只按大小分桶，再对同大小的文件算 `_dup_fp`（大小 + 头尾 + 中段三处各 64KB 的 sha1），
# 不读整份文件：两万张的库扫一遍是「两万次 stat + 几千次 128KB 读」，几秒量级。
# 不用全量哈希：同一个文件被改名存两份时头尾一定一致，而全量要读几十上百 GB。
_DUPS = {"running": False, "tok": 0, "scanned": 0, "total": 0, "groups": [],
         "err": "", "t0": 0.0, "elapsed": 0.0, "bytes": 0, "files": 0}
_DUPS_LOCK = threading.Lock()
DUP_MAX_GROUPS = 2000        # 组数上限：真到这一步说明库已经很乱了，先让人处理一批


def dup_status():
    with _DUPS_LOCK:
        d = {k: _DUPS.get(k) for k in ("running", "scanned", "total", "err", "elapsed",
                                       "bytes", "files")}
        d["groups"] = list(_DUPS.get("groups") or [])
    d["ok"] = True
    return d


def dup_stop():
    with _DUPS_LOCK:
        _DUPS["tok"] = int(_DUPS.get("tok") or 0) + 1
        _DUPS.update({"running": False, "elapsed": round(time.time() - (_DUPS.get("t0") or time.time()), 1)})
    return dup_status()


def dup_scan_start():
    with _DUPS_LOCK:
        if _DUPS.get("running"):
            return dup_status()          # 已经在扫，再来一次就当查询
        tok = int(_DUPS.get("tok") or 0) + 1
        _DUPS.update({"running": True, "tok": tok, "scanned": 0, "total": 0, "groups": [],
                      "err": "", "t0": time.time(), "elapsed": 0.0, "bytes": 0, "files": 0})
    threading.Thread(target=_dup_scan_worker, args=(tok,), daemon=True).start()
    return dup_status()


def _dup_scan_worker(tok):
    try:
        files, _lib = snapshot()
        buckets = {}
        for p in files:
            try:
                st = os.stat(p)
            except OSError:
                continue
            if st.st_size < 1024:        # 0 字节 / 极小文件（占位、空壳）不参与
                continue
            buckets.setdefault(st.st_size, []).append((p, st))
        # 同大小候选：大的组先算（用户最想回收的是大文件）
        cand = [kv for kv in buckets.items() if len(kv[1]) > 1]
        cand.sort(key=lambda kv: -kv[0] * len(kv[1]))
        with _DUPS_LOCK:
            _DUPS["total"] = sum(len(lst) for _sz, lst in cand)
        groups, done, wasted = [], 0, 0
        for sz, lst in cand:
            if _DUPS.get("tok") != tok:
                return
            by_fp = {}
            for p, st in lst:
                fp = _dup_fp(p, st)
                done += 1
                if fp:
                    by_fp.setdefault(fp, []).append((p, st))
                if done % 20 == 0:
                    with _DUPS_LOCK:
                        _DUPS["scanned"] = done
            for ps in by_fp.values():
                if len(ps) < 2:
                    continue
                ps.sort(key=lambda q: (q[1].st_mtime, q[0]))      # 最早那张排第一，默认留它
                groups.append({"size": sz, "items": [
                    {"id": fid(q), "path": q, "name": os.path.basename(q),
                     "mb": round(st2.st_size / 1048576.0, 2), "mt": int(st2.st_mtime)}
                    for q, st2 in ps]})
                wasted += sz * (len(ps) - 1)
                if len(groups) >= DUP_MAX_GROUPS:
                    break
            with _DUPS_LOCK:
                _DUPS["scanned"] = done
                _DUPS["groups"] = groups
        with _DUPS_LOCK:
            _DUPS["groups"] = groups
            _DUPS.update({"running": False, "scanned": done, "bytes": wasted,
                          "files": sum(len(g["items"]) - 1 for g in groups),
                          "elapsed": round(time.time() - (_DUPS.get("t0") or time.time()), 1)})
    except Exception as e:
        with _DUPS_LOCK:
            _DUPS.update({"running": False, "err": str(e)[:200],
                          "elapsed": round(time.time() - (_DUPS.get("t0") or time.time()), 1)})


def imp_scan(src, only_new):
    roots, err = _imp_roots(src)
    if err:
        return {"ok": False, "error": err}
    if not roots:
        return {"ok": False, "error": "请先选一个文件夹"}
    items, skip, stub, dup_src = _media_walk(roots, only_new=bool(only_new))
    imgs = [p for p in items if os.path.splitext(p)[1].lower() in IMAGE_EXT]
    if items:
        _cam_scan_start(items, skip=skip)
    return {"ok": True, "total": len(items), "images": len(imgs),
            "videos": len(items) - len(imgs), "skipped": skip, "dup_src": len(dup_src),
            "cam_stub": stub, "dirs": roots}


def phone_inbox_scan(root):
    """中转夹里现有多少个文件夹/文件/字节。"""
    dirs = files = total = 0
    try:
        with os.scandir(root) as it:
            dirs = sum(1 for e in it if e.is_dir())
    except OSError:
        pass
    for dp, _dns, fns in os.walk(root):
        for fn in fns:
            try:
                total += os.path.getsize(os.path.join(dp, fn))
            except OSError:
                continue
            files += 1
    return dirs, files, total


def phone_state():
    """中转夹状态。stable=文件数/字节数连续 3 秒没变，说明资源管理器那头已经拷完了。"""
    p = PHONE_INBOX
    if not os.path.isdir(p):
        return {"ok": True, "path": p, "exists": False, "dirs": 0, "files": 0, "bytes": 0, "stable": False}
    dirs, files, total = phone_inbox_scan(p)
    key = (dirs, files, total)
    now = time.time()
    if key != _PHONE["key"]:
        _PHONE["key"] = key
        _PHONE["since"] = now
    stable = files > 0 and (now - _PHONE["since"]) >= 3.0
    return {"ok": True, "path": p, "exists": True, "dirs": dirs, "files": files,
            "bytes": total, "stable": stable}


def phone_open(what):
    p = PHONE_INBOX
    if what == "inbox":
        try:
            os.makedirs(p, exist_ok=True)
        except OSError as e:
            return {"ok": False, "error": str(e)}
        try:
            os.startfile(p)
        except Exception as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "path": p}
    try:
        os.startfile("shell:MyComputerFolder")   # 手机就挂在「此电脑」下面
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True}


def _phone_kill_active():
    """结束上一个手机中转脚本及其弹出的系统框：旧脚本还活着会和新请求抢 MTP，还会把错误框越堆越多。"""
    p = _PHONE_PROC.get("p")
    _PHONE_PROC["p"] = None
    if p is None:
        return
    try:
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=2)
            except Exception:
                subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        pass


def phone_stage_clean():
    """清掉手机暂存区：导入框关掉、或下一次重新选手机时调。"""
    with _PHONE_START_LOCK:
        _phone_kill_active()
        try:
            if os.path.isdir(PHONE_STAGE):
                shutil.rmtree(PHONE_STAGE, ignore_errors=True)
        except OSError:
            pass
    return {"ok": True}


def phone_pick_start(mode="pick", names=""):
    """起一个 STA 的 PowerShell 弹系统文件夹选择框：里面能选到手机（MTP 设备）。
    选到设备（:: 开头的 shell 路径）就让 Shell 自己 CopyHere 拷进暂存区，
    进度/完成都写进 phone_pick.json，页面轮询这个文件——服务端不碰 MTP 枚举。"""
    with _PHONE_START_LOCK:
        try:
            phone_stage_clean()
            os.makedirs(PHONE_STAGE, exist_ok=True)
            # 上一次遗留的勾选文件先删掉，不然新脚本一起床就当成已经选好了
            try:
                os.remove(PHONE_SEL)
            except OSError:
                pass
            io.open(PHONE_PICK_PS, "w", encoding="utf-8-sig", newline="").write(PHONE_PICK_PS_TEXT)
            io.open(PHONE_PICK, "w", encoding="utf-8").write(
                json.dumps({"stage": "picking", "src": "", "sig": "", "dest": PHONE_STAGE}, ensure_ascii=False))
        except OSError as e:
            return {"ok": False, "error": str(e)}
    # 用系统自带的 Windows PowerShell 5.1：它一定在、且是完整桌面进程；
    # 之前优先找 pwsh，PATH 里可能只有沙箱那份，弹不出窗口（实测脚本秒退、状态卡在 picking）。
    cand = [r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
            shutil.which("powershell"), shutil.which("pwsh")]
    exe = next((c for c in cand if c and os.path.isfile(c)), None)
    if not exe:
        return {"ok": False, "error": "找不到 PowerShell"}
    try:
        log = io.open(PHONE_PICK_LOG, "w", encoding="utf-8", errors="replace")
        proc = subprocess.Popen([exe, "-NoProfile", "-Sta", "-ExecutionPolicy", "Bypass", "-File", PHONE_PICK_PS,
                                 "-Out", PHONE_PICK, "-Dest", PHONE_STAGE, "-Mode", mode, "-Names", names],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        _PHONE_PROC["p"] = proc
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True}


def phone_folders():
    """不弹系统框，直接问手机：Internal Storage 里有哪些文件夹。
    走的是同一条 PowerShell（Mode=list），它只列文件夹、不点进去数文件，几秒就回来。"""
    with _PHONE_START_LOCK:
        if _PHONE_LIST_BUSY["v"]:
            return {"ok": False, "error": "正在读取手机文件夹，请稍候…"}
        _PHONE_LIST_BUSY["v"] = True
    try:
        r = phone_pick_start("list")
        if not r.get("ok"):
            return r
        proc = _PHONE_PROC.get("p")
        end = time.time() + 40
        while time.time() < end:
            st = phone_pick_state()
            if st.get("stage") == "folders":
                return {"ok": True, "list": st.get("list") or []}
            if st.get("stage") in ("error", "cancelled"):
                return {"ok": False, "error": st.get("src") or "没读到手机里的文件夹"}
            if proc is None or proc.poll() is not None:
                time.sleep(0.2)
                st = phone_pick_state()
                if st.get("stage") == "folders":
                    return {"ok": True, "list": st.get("list") or []}
                if st.get("stage") in ("error", "cancelled"):
                    return {"ok": False, "error": st.get("src") or "没读到手机里的文件夹"}
                return {"ok": False, "error": "读取手机文件夹的脚本异常退出，请重试"}
            time.sleep(0.4)
        return {"ok": False, "error": "手机没响应（40 秒没读到文件夹列表），拔插一次再试"}
    finally:
        with _PHONE_START_LOCK:
            _PHONE_LIST_BUSY["v"] = False


def phone_copy(names):
    """按名字让 PowerShell 去手机上拷这几个文件夹（Mode=copy），进度照旧写 phone_pick.json。"""
    names = [str(n) for n in (names or []) if n]
    if not names:
        return {"ok": False, "error": "没有选中文件夹"}
    # 覆盖 phone_pick.json 之前先把上一次的失败问题存下来，这次补导成功后才好对比提示
    try:
        old_st = phone_pick_state()
        prev = import_issue_read()
        if not prev:
            prev = phone_issue_from_state(old_st)
        with _ISSUE_LOCK:
            if prev and not prev.get("dismissed") and prev.get("kind") == "phone":
                with io.open(PHONE_PREV_ISSUE, "w", encoding="utf-8") as f:
                    json.dump({"prev": prev, "selected": names, "at": time.time()}, f, ensure_ascii=False)
            elif os.path.exists(PHONE_PREV_ISSUE):
                os.remove(PHONE_PREV_ISSUE)
    except Exception:
        pass
    return phone_pick_start("copy", ",".join(names))


def phone_select(names):
    """页面勾完 Internal Storage 里的文件夹后调这里：把名字写给还在等的那个 PowerShell。
    空列表＝当作取消（脚本会写 cancelled 退出）。"""
    try:
        io.open(PHONE_SEL, "w", encoding="utf-8").write(
            json.dumps({"names": [str(n) for n in (names or [])]}, ensure_ascii=False))
    except OSError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "count": len(names or [])}


def _stage_tally():
    """暂存区现在落了多少文件、多大。Shell 的拷贝是阻塞的，脚本这时候没法写进度文件，
    所以页面的「已落盘 N 个 / X MB」由这边现算（只看本地盘，不碰手机）。"""
    n = 0
    b = 0
    try:
        for root, _dirs, files in os.walk(PHONE_STAGE):
            for fn in files:
                try:
                    b += os.path.getsize(os.path.join(root, fn))
                    n += 1
                except OSError:
                    pass
    except OSError:
        pass
    return n, b


def phone_pick_state():
    st = {"stage": "none", "src": "", "sig": "", "dest": PHONE_STAGE}
    try:
        with io.open(PHONE_PICK, encoding="utf-8") as f:
            st.update(json.load(f))
    except Exception:
        pass
    if st.get("stage") == "copying":
        n, b = _stage_tally()
        st["got"] = n
        st["bytes"] = b
    st["ok"] = True
    st.setdefault("dest", PHONE_STAGE)
    try:
        _phone_issue_sync(st)
    except Exception:
        pass
    return st


def _quick_dirs():
    home = os.path.expanduser("~")
    out = []
    for name, sub in (("桌面", "Desktop"), ("图片", "Pictures"), ("下载", "Downloads"), ("文档", "Documents")):
        p = os.path.join(home, sub)
        if os.path.isdir(p):
            out.append({"name": name, "path": p})
    return out

def imp_fs_listing(p):
    p = (p or "").strip()
    drives = []
    for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
        d = letter + ":\\"
        try:
            if os.path.isdir(d):
                drives.append({"name": letter + ":", "path": d})
        except OSError:
            pass
    quick = _quick_dirs()
    if not p:
        p = quick[1]["path"] if len(quick) > 1 else (drives[0]["path"] if drives else "C:\\")
    p = os.path.abspath(p)
    if not os.path.isdir(p):
        return {"ok": False, "error": "目录不可访问", "path": p,
                "quick": quick, "drives": drives, "dirs": [], "parent": ""}
    parent = os.path.dirname(os.path.normpath(p))
    if _norm_path(parent) == _norm_path(p):
        parent = ""
    dirs = []
    try:
        with os.scandir(p) as it:
            for e in it:
                try:
                    if not e.is_dir():
                        continue
                except OSError:
                    continue
                if e.name.startswith(".") or e.name in ("$RECYCLE.BIN", "System Volume Information"):
                    continue
                dirs.append({"name": e.name, "path": e.path})
    except OSError as e:
        return {"ok": False, "error": "读取失败：%s" % e, "path": p,
                "quick": quick, "drives": drives, "dirs": [], "parent": parent}
    dirs.sort(key=lambda x: x["name"].lower())
    return {"ok": True, "path": p, "parent": parent, "quick": quick,
            "drives": drives, "dirs": dirs}


# ==================== 数据安全与整理辅助 ====================
# 四块互不相干的能力，都只读写自己的文件，不碰原有标签逻辑：
#   1) 快照：tags.db 定时/操作前拍一张，回滚用
#   2) 回收站：删除先进内部回收站，台账里留着标签，可以连标签一起还原
#   3) 整理进度：多少张还没打标
#   4) 相似图：拿缩略图算差分哈希，把近似的一组一张挑
SNAPS = os.path.join(BASE_DIR, "snapshots")
SNAP_KEEP = 12
_snap_lock = threading.Lock()
_snap_last = [0.0]


def snap_dir():
    os.makedirs(SNAPS, exist_ok=True)
    return SNAPS


def snap_make(tag="auto"):
    """用 SQLite 在线备份接口拍快照：别的线程正在写也不影响一致性。"""
    with _snap_lock:
        d = snap_dir()
        name = "tags-%s-%s.db" % (datetime.now().strftime("%Y%m%d-%H%M%S"), tag)
        dst = os.path.join(d, name)
        try:
            src = db_conn(20)
            out = sqlite3.connect(dst)
            try:
                src.backup(out)
            finally:
                out.close()
                src.close()
        except Exception:
            traceback.print_exc()
            try:
                os.remove(dst)
            except Exception:
                pass
            return None
        names = sorted((n for n in os.listdir(d) if n.endswith(".db")),
                       key=lambda n: os.path.getmtime(os.path.join(d, n)))
        for old in names[:-SNAP_KEEP]:
            try:
                os.remove(os.path.join(d, old))
            except Exception:
                pass
        _snap_last[0] = time.time()
        return name


def snap_auto(gap=1800):
    """距上次快照超过 gap 秒才拍，避免每次小改动都写盘。"""
    if time.time() - _snap_last[0] < gap:
        return None
    return snap_make("auto")


def snap_list():
    out = []
    d = snap_dir()
    for n in os.listdir(d):
        if not n.endswith(".db"):
            continue
        p = os.path.join(d, n)
        try:
            st = os.stat(p)
        except Exception:
            continue
        out.append({"name": n,
                    "at": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
                    "bytes": st.st_size})
    out.sort(key=lambda x: x["at"], reverse=True)
    return out


def snap_restore(name):
    safe = os.path.basename(name or "")
    p = os.path.join(snap_dir(), safe)
    if not safe.endswith(".db") or not os.path.isfile(p):
        return {"ok": False, "error": "没有这张快照"}
    snap_make("before-restore")      # 回滚本身也要能反悔
    try:
        src = sqlite3.connect(p, timeout=20)
        dst = db_conn(20)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
    except Exception as e:
        return {"ok": False, "error": str(e)}
    _invalidate_files()
    return {"ok": True}


def snap_delete(name):
    safe = os.path.basename(name or "")
    p = os.path.join(snap_dir(), safe)
    if not safe.endswith(".db") or not os.path.isfile(p):
        return {"ok": False, "error": "没有这张快照"}
    try:
        os.remove(p)
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True}


TRASH_DIRNAME = "_PhotoWall_回收站"


def trash_root():
    """回收站放在图库同盘、图库目录的隔壁：同盘 os.replace 是秒级改名。"""
    root = lib_root()
    drive, _ = os.path.splitdrive(root)
    parent = os.path.dirname(root.rstrip("\\/")) or (drive + os.sep)
    return os.path.join(parent, TRASH_DIRNAME)


def _trash_init(con):
    con.execute("""CREATE TABLE IF NOT EXISTS trash (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        path TEXT NOT NULL,
        name TEXT NOT NULL DEFAULT '',
        ts TEXT NOT NULL DEFAULT '',
        batch TEXT NOT NULL DEFAULT '',
        tags TEXT NOT NULL DEFAULT '[]',
        rating INTEGER NOT NULL DEFAULT 0,
        note TEXT NOT NULL DEFAULT '',
        size INTEGER NOT NULL DEFAULT 0,
        stage TEXT NOT NULL DEFAULT '',
        mode TEXT NOT NULL DEFAULT 'trash'
    )""")


def trash_send(paths, batch=""):
    """删除：文件挪进内部回收站，标签/评分/备注抄进台账，原 tags 行删掉。
    这样从回收站还原时，标签能一起回来（系统回收站做不到这一点）。"""
    batch = batch or datetime.now().strftime("%Y%m%d-%H%M%S")
    moved, failed = [], []
    root = trash_root()
    con = db_conn(20)
    try:
        _trash_init(con)
        for p in paths or []:
            if p not in PATHSET or not os.path.isfile(p):
                failed.append([p, "文件不存在"])
                continue
            row = con.execute("select tags,rating,note from tags where path=?", (p,)).fetchone()
            tags, rating, note = (row if row else ("[]", 0, ""))
            try:
                sz = os.path.getsize(p)
            except Exception:
                sz = 0
            con.execute("insert into trash(path,name,ts,batch,tags,rating,note,size) "
                        "values(?,?,?,?,?,?,?,?)",
                        (p, os.path.basename(p), datetime.now().isoformat(timespec="seconds"),
                         batch, tags, int(rating or 0), note or "", sz))
            rid = con.execute("select last_insert_rowid()").fetchone()[0]
            dst = os.path.join(root, "%06d" % rid, os.path.basename(p))
            try:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                os.replace(p, dst)
                con.execute("update trash set stage=? where id=?", (dst, rid))
                con.commit()
                moved.append(p)
            except Exception as e:
                # 挪不动（被别的程序独占）：退回系统回收站，标签仍留在台账里
                ok, msg = to_recycle_bin(p)
                if ok:
                    con.execute("update trash set stage='', mode='recycle' where id=?", (rid,))
                    con.commit()
                    moved.append(p)
                else:
                    con.execute("delete from trash where id=?", (rid,))
                    con.commit()
                    failed.append([p, msg or str(e)])
        for p in moved:
            con.execute("delete from tags where path=?", (p,))
            con.execute("delete from ident where path=?", (p,))
        con.commit()
    finally:
        con.close()
    if moved:
        # 先算配对 RAW（此时 PATHSET 还含被删路径）；再从索引移除并隐藏旧相似组成员
        hide = set(moved)
        for p in moved:
            try:
                hide.update(pair_siblings(p))
            except Exception:
                pass
        remove_from_index(moved)
        try:
            sim_hide_paths(hide)
        except Exception:
            app_log_exc("相似组删除过滤失败")
    return moved, failed


def trash_list():
    con = db_conn(20)
    try:
        _trash_init(con)
        rows = con.execute("select id,path,name,ts,batch,tags,rating,note,size,stage,mode "
                           "from trash order by id desc").fetchall()
        con.commit()
    finally:
        con.close()
    items, total = [], 0
    for r in rows:
        total += int(r[8] or 0)
        items.append({"id": r[0], "path": r[1], "name": r[2], "at": r[3], "batch": r[4],
                      "tags": json.loads(r[5] or "[]"), "rating": r[6], "note": r[7],
                      "bytes": r[8], "mode": r[10],
                      "alive": bool(r[9]) and os.path.isfile(r[9])})
    return {"ok": True, "items": items, "count": len(items), "bytes": total,
            "root": trash_root()}


def trash_restore(ids):
    ids = [int(i) for i in (ids or [])]
    back, failed = [], []
    con = db_conn(20)
    try:
        _trash_init(con)
        for rid in ids:
            row = con.execute("select path,stage,mode,tags,rating,note from trash where id=?",
                              (rid,)).fetchone()
            if not row:
                failed.append([str(rid), "记录不存在"])
                continue
            p, stage, mode, tags, rating, note = row
            if mode == "recycle" or not stage:
                failed.append([p, "这张已进系统回收站，请从回收站还原"])
                continue
            if not os.path.isfile(stage):
                failed.append([p, "暂存文件已不在"])
                continue
            target = p
            if os.path.exists(target):
                base, ext = os.path.splitext(target)
                n = 1
                while os.path.exists("%s_还原%d%s" % (base, n, ext)):
                    n += 1
                target = "%s_还原%d%s" % (base, n, ext)
            try:
                os.makedirs(os.path.dirname(target), exist_ok=True)
                os.replace(stage, target)
            except Exception as e:
                failed.append([p, str(e)])
                continue
            con.execute("insert into tags(path,tags,rating,note,updated) values(?,?,?,?,?) "
                        "on conflict(path) do update set tags=excluded.tags,rating=excluded.rating,"
                        "note=excluded.note,updated=excluded.updated",
                        (target, tags, int(rating or 0), note or "",
                         datetime.now().isoformat(timespec="seconds")))
            con.execute("delete from trash where id=?", (rid,))
            con.commit()
            shutil.rmtree(os.path.dirname(stage), ignore_errors=True)
            back.append(target)
    finally:
        con.close()
    if back:
        scan_lib()
        _invalidate_files()
        un = set(back)
        for p in back:
            try:
                un.update(pair_siblings(p))
            except Exception:
                pass
        try:
            sim_unhide_paths(un)
        except Exception:
            app_log_exc("相似组撤销恢复失败")
    return {"ok": True, "back": back, "failed": failed}


def trash_purge(ids):
    """彻底删除：从内部回收站再送系统回收站（仍可捞回），台账行随之删掉。
    同一批活文件合并成一次 Shell 操作，避免清空回收站时逐文件调用很慢；
    合并失败（比如某个文件被占用）再逐个回退，保证其余文件照样清掉。"""
    ids = [int(i) for i in (ids or [])]
    gone, failed = [], []
    con = db_conn(20)
    try:
        _trash_init(con)
        live = []          # (rid, 原路径, 暂存文件)
        for rid in ids:
            row = con.execute("select path,stage from trash where id=?", (rid,)).fetchone()
            if not row:
                continue
            p, stage = row
            if stage and os.path.isfile(stage):
                live.append((rid, p, stage))
            else:
                # 文件已经不在了（或已进系统回收站）：只需清台账 / 缩略图
                con.execute("delete from trash where id=?", (rid,))
                gone.append(p)
        ok_ids = set()
        if live:
            ok, msg = to_recycle_bin_many([s for _, _, s in live])
            if ok:
                ok_ids = {rid for rid, _, _ in live}
            else:
                for rid, p, stage in live:
                    ok1, msg1 = to_recycle_bin(stage)
                    if ok1:
                        ok_ids.add(rid)
                    else:
                        failed.append([p, msg1 or msg or "送回收站失败"])
        for rid, p, stage in live:
            if rid not in ok_ids:
                continue
            shutil.rmtree(os.path.dirname(stage), ignore_errors=True)
            con.execute("delete from trash where id=?", (rid,))
            gone.append(p)
        con.commit()
    finally:
        con.close()
    for p in gone:
        for d in (THUMBS, PREVIEWS, GIFTHUMBS):
            fp = os.path.join(d, fid(p) + ".jpg" if d != GIFTHUMBS else fid(p) + ".webp")
            if os.path.exists(fp):
                try:
                    os.remove(fp)
                except Exception:
                    pass
        purge_video_cache(p)
    return {"ok": True, "purged": gone, "failed": failed}


def trash_empty():
    r = trash_list()
    return trash_purge([i["id"] for i in r.get("items") or []])


def progress_stats():
    """整理进度：按标签行统计已打标 / 已评分 / 有备注，并按年份拆开。
    年份只认「路径里的年份目录」和 shots.json 里的 EXIF 拍摄日——文件名里
    IMG_2097 这种数字不能当年份（否则统计里会冒出 2097 年）。"""
    con = db_conn(20)
    try:
        rows = {r[0]: (r[1], r[2], r[3])
                for r in con.execute("select path,tags,rating,note from tags")}
    finally:
        con.close()
    year_re = re.compile(r"[\\/]((?:19|20)\d\d)[\\/]")
    total = len(FILES)
    tagged = rated = noted = 0
    by_year = {}
    for p in FILES:
        t, r, n = rows.get(p, ("[]", 0, ""))
        has = bool(t) and t not in ("[]", "")
        if has:
            tagged += 1
        if r:
            rated += 1
        if n:
            noted += 1
        m = year_re.search(p)
        y = m.group(1) if m else ""
        if not y:
            sd = _shots.get(fid(p)) or ""
            if len(sd) >= 4 and sd[:4].isdigit():
                y = sd[:4]
        if not y:
            y = "未标年份"
        d = by_year.setdefault(y, [0, 0])
        d[0] += 1
        if has:
            d[1] += 1
    years = [{"year": k, "total": v[0], "tagged": v[1]}
             for k, v in sorted(by_year.items(), reverse=True)]
    return {"ok": True, "total": total, "tagged": tagged, "untagged": total - tagged,
            "rated": rated, "noted": noted, "years": years}


PHASH = os.path.join(BASE_DIR, "phashes.json")
SIM_GROUPS = os.path.join(BASE_DIR, "sim_groups.json")
_ph = {}
_ph_loaded = [False]
SIM = {"running": False, "done": 0, "total": 0, "msg": "", "at": "", "groups": [], "hidden": set()}


def load_ph():
    global _ph
    if _ph_loaded[0]:
        return
    _ph_loaded[0] = True
    try:
        with io.open(PHASH, "r", encoding="utf-8") as f:
            d = json.load(f)
        _ph = d if isinstance(d, dict) else {}
    except Exception:
        _ph = {}
    try:
        with io.open(SIM_GROUPS, "r", encoding="utf-8") as f:
            g = json.load(f)
        if isinstance(g, dict):
            SIM["groups"] = g.get("groups") or []
            SIM["at"] = g.get("at") or ""
            SIM["hidden"] = set(g.get("hidden") or [])
            # 迁移旧结果：旧组同时记了 JPEG 和配对 RAW；若 JPEG 已被删掉，
            # RAW 不能顶上来继续占着这个组，自动把这类配对 RAW 隐去。
            allp = set()
            for gg in SIM["groups"]:
                allp.update(gg or [])
            dead_jpg = {}
            for p in allp:
                if os.path.splitext(p)[1].lower() in (".jpg", ".jpeg"):
                    dead_jpg[(os.path.dirname(p), _stem_key(p))] = p
            for p in allp:
                if os.path.splitext(p)[1].lower() not in RAW_EXTS:
                    continue
                jp = dead_jpg.get((os.path.dirname(p), _stem_key(p)))
                if jp and not os.path.isfile(jp):
                    SIM["hidden"].add(p)
    except Exception:
        pass


def save_ph():
    tmp = PHASH + ".tmp"
    try:
        with io.open(tmp, "w", encoding="utf-8") as f:
            json.dump(_ph, f, ensure_ascii=False)
        os.replace(tmp, PHASH)
    except Exception:
        traceback.print_exc()


def save_sim_groups():
    tmp = SIM_GROUPS + ".tmp"
    try:
        with io.open(tmp, "w", encoding="utf-8") as f:
            json.dump({"at": SIM.get("at") or "", "groups": SIM.get("groups") or [],
                       "hidden": sorted(SIM.get("hidden") or ())},
                      f, ensure_ascii=False)
        os.replace(tmp, SIM_GROUPS)
    except Exception:
        traceback.print_exc()


def _dh64(thumb_path):
    """8×8 差分哈希：64 位，比较的是相邻像素明暗关系，抗缩放和轻微曝光差。"""
    im = Image.open(thumb_path).convert("L").resize((9, 8), Image.LANCZOS)
    px = list(im.getdata())
    bits = 0
    for y in range(8):
        base = y * 9
        for x in range(8):
            bits = (bits << 1) | (1 if px[base + x] > px[base + x + 1] else 0)
    return "%016x" % bits


# 相似组二次校验：单看横向 dHash 时，竖条纹/大色块截图（游戏界面、纯色背景）会撞哈希；
# 再比纵向差分、均值哈希和宽高比，只有同时在结构上也接近的才算同组。
SIM_MAX_V = 20
SIM_MAX_A = 24
SIM_MAX_AR = 1.2


def _sim_extra(thumb_path):
    """从已生成的缩略图算二次签名：纵向 dHash 64 位、均值哈希 64 位、宽高比。"""
    with Image.open(thumb_path) as src:
        w, h = src.size
        ar = (w / h) if h else 1.0
        g = src.convert("L")
    px = list(g.resize((8, 9), Image.LANCZOS).getdata())
    vb = 0
    for y in range(8):
        for x in range(8):
            vb = (vb << 1) | (1 if px[y * 8 + x] > px[(y + 1) * 8 + x] else 0)
    px = list(g.resize((8, 8), Image.LANCZOS).getdata())
    avg = sum(px) / len(px) if px else 0
    ab = 0
    for v in px:
        ab = (ab << 1) | (1 if v > avg else 0)
    return vb, ab, ar


def _stem_key(p):
    """同一张片的 RAW/JPEG 副本共用一个 stem（iOS 导出的 xxx_1_100_o.jpeg 也算同 stem），
    这类"同源副本"交给 RAW+JPEG 配对开关管，不进相似组，免得相似面板全是配对噪音。"""
    s = os.path.splitext(os.path.basename(p))[0]
    s = re.sub(r"_\d+_\d+_[a-z]$", "", s)
    return s.lower()


RAW_PAIR_RES_TOL = 1.25


def _pair_res_ok(p_raw, p_jpg):
    """同名 RAW 和 JPEG 还要分辨率接近才算同源；低分辨率预览 JPG（如 1616×1080）
    不能把 6048×4024 的 RAW 合并掉。按短边/长边比较，旋转过的同尺寸也认。"""
    a = _origd.get(fid(p_raw))
    b = _origd.get(fid(p_jpg))
    if not (a and b and a[0] and a[1] and b[0] and b[1]):
        return True        # 尺寸缓存未齐时不改变旧配对行为
    a = sorted(a)
    b = sorted(b)
    return (b[0] / RAW_PAIR_RES_TOL <= a[0] <= b[0] * RAW_PAIR_RES_TOL and
            b[1] / RAW_PAIR_RES_TOL <= a[1] <= b[1] * RAW_PAIR_RES_TOL)


def pair_siblings(path):
    """同目录里和这张同源的另一份（JPEG ↔ RAW）。和前端配对开关同一套规则：
    去扩展名、小写、去掉 iOS 导出的 _1_100_o 尾巴，完全相同且分辨率接近才算一对。
    只用于元数据同步——文件本身一个字节都不动。"""
    ext = os.path.splitext(path)[1].lower()
    if ext in RAW_EXTS:
        want = (".jpg", ".jpeg")
    elif ext in (".jpg", ".jpeg"):
        want = RAW_EXTS
    else:
        return []
    d = os.path.dirname(path)
    stem = _stem_key(path)
    try:
        names = os.listdir(d)
    except OSError:
        return []
    out = []
    for n in names:
        if os.path.splitext(n)[1].lower() not in want:
            continue
        p2 = os.path.join(d, n)
        if p2 == path or p2 not in PATHSET:
            continue
        if _stem_key(p2) == stem:
            raw_p, jpg_p = (path, p2) if ext in RAW_EXTS else (p2, path)
            if _pair_res_ok(raw_p, jpg_p):
                out.append(p2)
    return out


def _meta_row(con, path):
    """读一条元数据（tags 列表 / 评分 / 备注），没有记录就当空。"""
    r = con.execute("select tags,rating,note from tags where path=?", (path,)).fetchone()
    if not r:
        return [], 0, ""
    try:
        tags = [str(v) for v in (json.loads(r[0]) if r[0] else [])]
    except Exception:
        tags = []
    try:
        rating = int(r[1] or 0)
    except (TypeError, ValueError):
        rating = 0
    return tags, rating, str(r[2] or "")


def sim_visible_paths():
    """相似组参与文件：排除视频，以及同目录存在同名、分辨率接近 JPEG 的 RAW。
    前端 RAW+JPEG 配对开启时会把这类 RAW 合成到 JPEG 一格；不排除的话
    相似组缩略图按 ids 显示 2 张，点「只看这组」照片墙过滤掉 RAW 后只剩 1 张。"""
    jpg_map = {}
    for p in FILES:
        if os.path.splitext(p)[1].lower() in (".jpg", ".jpeg"):
            jpg_map.setdefault((os.path.dirname(p), _stem_key(p)), []).append(p)
    out = []
    for p in FILES:
        ext = os.path.splitext(p)[1].lower()
        if ext in VIDEO_EXT:
            continue
        if ext in RAW_EXTS:
            cand = jpg_map.get((os.path.dirname(p), _stem_key(p)))
            if cand and any(_pair_res_ok(p, j) for j in cand):
                continue
        out.append(p)
    return out


def sim_groups(maxdiff=3):
    """按差分哈希归组。64 位切成 8 段，两图差异 ≤maxdiff 时必有一段完全相同（抽屉原理），
    所以只在同段同值的桶里两两比，17k 张也不用做全量平方级比较。
    maxdiff 实测取 3：7 会把同一场景的不同夜景糊成一大坨，3 基本只留真连拍/真副本。
    候选对再用纵向差分/均值哈希/宽高比二次校验，挡掉纯色、条纹、截图撞横向哈希的假相似。"""
    paths = sim_visible_paths()
    items = [(p, _ph.get(p)) for p in paths if _ph.get(p)]
    buckets = {}
    for p, h in items:
        try:
            v = int(h, 16)
        except Exception:
            continue
        for b in range(8):
            buckets.setdefault((b, (v >> (b * 8)) & 0xFF), []).append((p, v))
    parent = {}
    extra = {}

    def extra_of(p):
        if p in extra:
            return extra[p]
        e = None
        try:
            tp = os.path.join(THUMBS, fid(p) + ".jpg")
            if not os.path.isfile(tp):
                tp = make_thumb(p) or ""
            if tp and os.path.isfile(tp):
                e = _sim_extra(tp)
        except Exception:
            e = None
        extra[p] = e
        return e

    def pair_ok(pi, vi, pj, vj):
        if bin(vi ^ vj).count("1") > maxdiff:
            return False
        ei, ej = extra_of(pi), extra_of(pj)
        if ei and ej:
            if bin(ei[0] ^ ej[0]).count("1") > SIM_MAX_V:
                return False
            if bin(ei[1] ^ ej[1]).count("1") > SIM_MAX_A:
                return False
            ar = ei[2] / ej[2] if ej[2] else 1.0
            if ar > SIM_MAX_AR or ar < 1.0 / SIM_MAX_AR:
                return False
        return True

    def find(a):
        r = a
        while parent.get(r, r) != r:
            r = parent[r]
        while parent.get(a, a) != a:
            parent[a], a = r, parent[a]
        return r

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for lst in buckets.values():
        if len(lst) < 2 or len(lst) > 400:
            continue                      # 400+ 张同段（纯色/截图）跳过，免得平方级爆掉
        for i in range(len(lst)):
            pi, vi = lst[i]
            for j in range(i + 1, len(lst)):
                pj, vj = lst[j]
                if pair_ok(pi, vi, pj, vj):
                    union(pi, pj)
    groups = {}
    for p, _h in items:
        groups.setdefault(find(p), []).append(p)
    out = [g for g in groups.values() if 2 <= len(g) <= 40]
    out = [g for g in out if len({_stem_key(p) for p in g}) > 1]
    out.sort(key=len, reverse=True)
    return out


def sim_hide_paths(paths):
    """删图后把被删路径及其配对 RAW 从旧相似组结果里隐去（不删文件）。
    否则删掉 JPEG 后，同名 RAW 会突然变成可见成员，组看起来一张没少。"""
    load_ph()
    gone = set(p for p in (paths or []) if p)
    if not gone:
        return
    before = len(SIM.get("hidden") or ())
    SIM["hidden"] = set(SIM.get("hidden") or ()) | gone
    if len(SIM["hidden"]) != before:
        save_sim_groups()


def sim_unhide_paths(paths):
    """撤销删除时恢复这些路径（及配对 RAW）在旧相似组里的显示。"""
    load_ph()
    back = set(p for p in (paths or []) if p)
    hidden = set(SIM.get("hidden") or ())
    if not hidden or not back:
        return
    left = hidden - back
    if len(left) != len(hidden):
        SIM["hidden"] = left
        save_sim_groups()


def sim_status():
    load_ph()
    hidden = SIM.get("hidden") or set()
    paths = [p for p in sim_visible_paths() if p not in hidden]
    id_of = {}
    for p in paths:
        id_of[p] = fid(p)
    gs = []
    for g in SIM.get("groups") or []:
        ids = [id_of[p] for p in g if p in id_of]
        if len(ids) >= 2:
            gs.append({"ids": ids, "n": len(ids)})
    scanned = sum(1 for p in paths if _ph.get(p))
    return {"ok": True, "running": SIM["running"], "done": SIM["done"], "total": SIM["total"],
            "msg": SIM["msg"], "at": SIM["at"], "scanned": scanned,
            "groups": gs}


def sim_start():
    if SIM["running"]:
        return sim_status()
    load_ph()
    paths = sim_visible_paths()
    SIM.update(running=True, done=0, total=len(paths), msg="正在读缩略图…")
    if not paths:
        SIM["running"] = False
        return sim_status()

    def run():
        try:
            for i, p in enumerate(paths):
                SIM["done"] = i + 1
                if _ph.get(p):
                    continue
                try:
                    tp = make_thumb(p)
                    _ph[p] = _dh64(tp) if tp else ""
                except Exception:
                    _ph[p] = ""
                if (i + 1) % 400 == 0:
                    save_ph()
                    SIM["msg"] = "已算 %d / %d" % (i + 1, len(paths))
            save_ph()
            SIM["msg"] = "正在归组…"
            SIM["groups"] = sim_groups()
            SIM["hidden"] = set()
            SIM["at"] = datetime.now().isoformat(timespec="seconds")
            save_sim_groups()
            SIM["msg"] = "完成"
        except Exception:
            traceback.print_exc()
            SIM["msg"] = "出错了"
        finally:
            SIM.update(running=False, done=SIM["total"])

    threading.Thread(target=run, daemon=True).start()
    return sim_status()


# ---------- 局域网临时分享（只读） ----------
# 选中一批照片 → 生成带随机 token 的只读网址，独立端口监听 0.0.0.0：
# 只提供页面、缩略图、预览、单文件下载和打包下载，不暴露本机任何写接口/本机操作。
SHARE_TTL = 24 * 3600
_SHARE_MAX_FILES = 500
_SHARE_MAX_TOKENS = 16
_SHARE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_shares = {}
_shares_lock = threading.Lock()
_share_srv = None
_share_port = None
SHARE_TMP = os.path.join(BASE_DIR, "share_tmp")


def lan_ip():
    """选一个局域网可访问的本机 IPv4：优先按出网路由，再退网卡枚举。"""
    ip = ""
    s = None
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.5)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0] or ""
    except Exception:
        ip = ""
    finally:
        try:
            if s:
                s.close()
        except Exception:
            pass
    if ip and not ip.startswith("127.") and not ip.startswith("169.254."):
        return ip
    cand = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            a = info[4][0]
            if a and not a.startswith("127.") and not a.startswith("169.254.") and a not in cand:
                cand.append(a)
    except Exception:
        pass
    cand.sort(key=lambda a: (0 if a.startswith("192.168.") else 1 if a.startswith("10.") else 2))
    return cand[0] if cand else ""


def _share_qr(url):
    """生成二维码 SVG 的 data URI；前端直接 <img> 显示，不依赖外网。"""
    try:
        if segno is None:
            return ""
        q = segno.make(url, error="m")
        buf = io.BytesIO()
        q.save(buf, kind="svg", scale=6, border=2, xmldecl=False)
        return "data:image/svg+xml;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return ""


def _prune_shares():
    now = time.time()
    dead = [k for k, v in _shares.items() if v.get("expires", 0) <= now]
    for k in dead:
        _shares.pop(k, None)


def _get_share(token):
    if not token or not _SHARE_TOKEN_RE.match(token):
        return None
    now = time.time()
    with _shares_lock:
        sh = _shares.get(token)
        if not sh:
            return None
        if sh.get("expires", 0) <= now:
            _shares.pop(token, None)
            return None
        return sh


class _ShareHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    block_on_close = False


def _share_ensure_server():
    global _share_srv, _share_port
    if _share_srv is not None:
        return True
    with _shares_lock:
        if _share_srv is not None:
            return True
        for port in range(8766, 8786):
            try:
                srv = _ShareHTTPServer(("0.0.0.0", port), ShareHandler)
            except OSError:
                continue
            _share_srv = srv
            _share_port = port
            threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.4},
                             daemon=True, name="pw-share").start()
            return True
    return False


def share_create(paths):
    if not isinstance(paths, list) or not paths:
        return {"ok": False, "error": "没有选中可分享的文件"}
    if len(paths) > _SHARE_MAX_FILES:
        return {"ok": False, "error": "一次最多分享 %d 个文件" % _SHARE_MAX_FILES}
    files, _root = snapshot()
    allowed = {os.path.normcase(os.path.abspath(p)): p for p in files}
    picked, seen = [], set()
    for p in paths:
        if not isinstance(p, str) or not p:
            continue
        k = os.path.normcase(os.path.abspath(p))
        if k in seen or k not in allowed:
            continue
        real = allowed[k]
        if os.path.isfile(real):
            seen.add(k)
            picked.append(real)
    if not picked:
        return {"ok": False, "error": "所选文件不在当前图库里，或已经被移走"}
    ip = lan_ip()
    if not ip:
        return {"ok": False, "error": "没有检测到局域网 IP，请确认电脑已连上 Wi‑Fi 或网线"}
    if not _share_ensure_server() or _share_port is None:
        return {"ok": False, "error": "局域网分享端口 8766–8785 都被占用了"}
    now = time.time()
    token = secrets.token_urlsafe(12)
    with _shares_lock:
        _prune_shares()
        while token in _shares:
            token = secrets.token_urlsafe(12)
        if len(_shares) >= _SHARE_MAX_TOKENS:
            oldest = min(_shares.items(), key=lambda kv: kv[1].get("created", 0))[0]
            _shares.pop(oldest, None)
        sh = {"token": token, "paths": picked, "created": now, "expires": now + SHARE_TTL}
        _shares[token] = sh
    url = "http://%s:%d/s/%s" % (ip, _share_port, token)
    return {"ok": True, "token": token, "url": url, "qr": _share_qr(url),
            "count": len(picked), "expires": int(sh["expires"]),
            "expires_text": time.strftime("%m-%d %H:%M", time.localtime(sh["expires"])),
            "ip": ip, "port": _share_port}


def share_stop(token):
    if isinstance(token, str) and token:
        with _shares_lock:
            _shares.pop(token, None)
    return {"ok": True}


def share_page_source():
    cands = [os.path.join(os.path.dirname(HTML), "share_page.html"),
             os.path.join(HERE, "share_page.html"),
             os.path.join(WS, "app", "share_page.html")]
    for p in cands:
        try:
            if os.path.isfile(p):
                with open(p, encoding="utf-8") as f:
                    return f.read()
        except Exception:
            pass
    return ""


_SHARE_410 = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>分享已失效</title><style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#f5f5f7;color:#1d1d1f;font:15px/1.6 -apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif}.b{text-align:center;padding:24px}.b h1{font-size:19px;margin:0 0 8px}.b p{margin:0;color:#6e6e73;font-size:13px}</style></head><body><div class="b"><h1>分享链接已失效</h1><p>链接已过期，或分享者已停止分享。</p></div></body></html>"""


class ShareHandler(BaseHTTPRequestHandler):
    server_version = "PhotoWallShare/1.0"

    def log_message(self, *args):
        pass

    def _headers(self, code, ctype, length, extra=None, cache="no-store, no-cache, must-revalidate"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()

    def _send_bytes(self, code, body, ctype, extra=None, cache="no-store, no-cache, must-revalidate"):
        try:
            self._headers(code, ctype, len(body), extra, cache)
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _gone(self):
        self._send_bytes(410, _SHARE_410.encode("utf-8"), "text/html; charset=utf-8")

    def _notfound(self):
        self._send_bytes(404, b"Not Found", "text/plain; charset=utf-8")

    def _serve_file(self, p, ctype, cache, extra=None):
        try:
            size = os.path.getsize(p)
            self._headers(200, ctype, size, extra, cache)
            if self.command == "HEAD":
                return
            with open(p, "rb") as f:
                while True:
                    b = f.read(1 << 20)
                    if not b:
                        break
                    self.wfile.write(b)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            self._notfound()

    def _serve_range(self, p, ctype):
        size = os.path.getsize(p)
        start, end, status = 0, size - 1, 200
        m = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range", "") or "")
        if m:
            s, e = m.group(1), m.group(2)
            if s:
                start = int(s)
                end = int(e) if e else size - 1
            elif e:
                start = max(0, size - int(e))
            if start >= size or end < start:
                self._headers(416, "text/plain", 0, {"Content-Range": "bytes */%d" % size})
                return
            end = min(end, size - 1)
            status = 206
        length = end - start + 1
        extra = {"Accept-Ranges": "bytes"}
        if status == 206:
            extra["Content-Range"] = "bytes %d-%d/%d" % (start, end, size)
        try:
            self._headers(status, ctype, length, extra, "private, max-age=3600")
            if self.command == "HEAD":
                return
            with open(p, "rb") as f:
                f.seek(start)
                left = length
                while left > 0:
                    b = f.read(min(1 << 20, left))
                    if not b:
                        break
                    self.wfile.write(b)
                    left -= len(b)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _serve_zip(self, sh):
        os.makedirs(SHARE_TMP, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="pwshare_", suffix=".zip", dir=SHARE_TMP)
        os.close(fd)
        try:
            n = 0
            used = set()
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED, allowZip64=True) as z:
                for p in sh["paths"]:
                    if not os.path.isfile(p):
                        continue
                    name = os.path.basename(p) or ("file_%d" % (n + 1))
                    base, ext = os.path.splitext(name)
                    cand, k = name, 2
                    while cand.lower() in used:
                        cand = "%s (%d)%s" % (base, k, ext)
                        k += 1
                    used.add(cand.lower())
                    try:
                        z.write(p, cand)
                        n += 1
                    except Exception:
                        pass
            if not n:
                self._send_bytes(404, b"No files", "text/plain; charset=utf-8")
                return
            size = os.path.getsize(tmp)
            extra = {"Content-Disposition": 'attachment; filename="PhotoWall_share.zip"'}
            try:
                self._headers(200, "application/zip", size, extra, "private, max-age=0")
                if self.command != "HEAD":
                    with open(tmp, "rb") as f:
                        while True:
                            b = f.read(1 << 20)
                            if not b:
                                break
                            self.wfile.write(b)
            except (BrokenPipeError, ConnectionResetError):
                pass
        finally:
            try:
                os.remove(tmp)
            except Exception:
                pass

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        try:
            path = urlparse(self.path).path
            m = re.match(r"^/s/([A-Za-z0-9_-]{8,64})(/.*)?$", path)
            if not m:
                self._notfound()
                return
            sh = _get_share(m.group(1))
            if not sh:
                self._gone()
                return
            sub = m.group(2) or "/"
            tok = sh["token"]
            if sub == "/" or sub == "":
                page = share_page_source()
                if not page:
                    self._send_bytes(500, b"share page missing", "text/plain; charset=utf-8")
                    return
                files = sh["paths"]
                items = [{"name": os.path.basename(p),
                          "video": os.path.splitext(p)[1].lower() in VIDEO_EXT} for p in files]
                data = {"token": tok, "expires": int(sh["expires"]), "items": items}
                js = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
                html = page.replace("__SHARE_DATA__", js).encode("utf-8")
                extra = {"Content-Security-Policy":
                         "default-src 'self' data: blob:; img-src 'self' data: blob:; "
                         "media-src 'self' blob:; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                         "base-uri 'none'; form-action 'none'"}
                self._send_bytes(200, html, "text/html; charset=utf-8", extra)
                return
            if sub == "/favicon.ico":
                self._send_bytes(204, b"", "image/x-icon")
                return
            if sub == "/zip":
                self._serve_zip(sh)
                return
            m2 = re.match(r"^/(thumb|preview|video|download)/(\d+)$", sub)
            if not m2:
                self._notfound()
                return
            action, idx = m2.group(1), int(m2.group(2))
            if idx < 0 or idx >= len(sh["paths"]):
                self._notfound()
                return
            p = sh["paths"][idx]
            if not os.path.isfile(p):
                self._notfound()
                return
            if action == "thumb":
                tp = make_thumb(p)
                if not tp or not os.path.exists(tp):
                    self._notfound()
                    return
                self._serve_file(tp, "image/jpeg", "private, max-age=3600")
                return
            if action == "preview":
                r = preview_bytes(p)
                if not r:
                    self._notfound()
                    return
                b, ctype = r
                self._send_bytes(200, b, ctype, cache="private, max-age=600")
                return
            if action == "video":
                ctype = mimetypes.guess_type(p)[0] or "video/mp4"
                self._serve_range(p, ctype)
                return
            if action == "download":
                name = os.path.basename(p)
                ctype = mimetypes.guess_type(p)[0] or "application/octet-stream"
                fallback = re.sub(r'[^\x20-\x7e]', "_", name).replace('"', "_") or "file"
                disp = "attachment; filename=\"%s\"; filename*=UTF-8''%s" % (fallback, quote(name))
                self._serve_file(p, ctype, "private, max-age=0", {"Content-Disposition": disp})
                return
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            traceback.print_exc()
            try:
                self._send_bytes(500, b"Server Error", "text/plain; charset=utf-8")
            except Exception:
                pass


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"   # 长连接复用：缩略图/接口连发少建 TCP；所有响应都带 Content-Length

    def log_message(self, *args):
        pass

    def send_json(self, obj, code=200):
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        if len(b) > 65536 and "gzip" in (self.headers.get("Accept-Encoding") or "").lower():
            b = gzip.compress(b, compresslevel=3)
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def send_blob(self, body, ctype, extra=None):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_file(self, p, ctype, cache=True, etag=None):
        with open(p, "rb") as f:
            b = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        if etag:
            self.send_header("ETag", etag)
            # 可缓存但每次回源校验：命中 If-None-Match 时走 304，不重传 1MB 页面
            self.send_header("Cache-Control", "no-cache, must-revalidate")
        elif cache:
            # 缩略图内容不会变，长缓存提速
            self.send_header("Cache-Control", "max-age=86400")
        else:
            # 界面文件必须每次取最新，避免程序重启后仍显示旧页面
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
        self.end_headers()
        self.wfile.write(b)

    def send_range_file(self, p, ctype):
        """视频必须支持 Range，否则 <video> 拖动进度条会从头缓冲。"""
        size = os.path.getsize(p)
        start, end, status = 0, size - 1, 200
        rng = self.headers.get("Range", "")
        m = re.match(r"bytes=(\d*)-(\d*)", rng)
        if m:
            s, e = m.group(1), m.group(2)
            if s:
                start = int(s)
                end = int(e) if e else size - 1
            elif e:
                start = max(0, size - int(e))
            if start >= size or end < start:
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % size)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            end = min(end, size - 1)
            status = 206
        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.send_header("Cache-Control", "max-age=86400")
        self.end_headers()
        try:
            with open(p, "rb") as f:
                f.seek(start)
                left = length
                while left > 0:
                    chunk = f.read(min(1 << 20, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass                      # 用户拖进度条/切图会中断旧连接，属正常

    def do_GET(self):
        u = urlparse(self.path)
        path = u.path
        if path not in _PASSIVE_PATHS:          # 页面定时轮询不算用户活动，别把缩略图补齐饿死
            _LAST_ACT[0] = time.time()
        q = parse_qs(u.query)
        if path in ("/", "/index.html"):
            try:
                stt = os.stat(HTML)
                etag = '"%s"' % hashlib.sha1(("%d-%d" % (stt.st_mtime_ns, stt.st_size)).encode()).hexdigest()
                inm = self.headers.get("If-None-Match") or ""
                if etag in inm:
                    self.send_response(304)
                    self.send_header("ETag", etag)
                    self.send_header("Cache-Control", "no-cache, must-revalidate")
                    self.end_headers()
                    return
            except Exception:
                etag = None
            self.send_file(HTML, "text/html; charset=utf-8", cache=False, etag=etag)
            return
        if path == "/api/folders":
            self.send_json({"ok": True, "root": os.path.basename(os.path.normpath(lib_root())),
                            "path": lib_root(), "folders": folder_list()})
            return
        if path == "/api/files":
            scope = q.get("scope", ["assets"])[0]
            self.send_json(_files_json(scope))
            return
        if path == "/api/devices":
            self.send_json(devices_json())
            return
        if path == "/api/lens":
            self.send_json(lenses_json())
            return
        if path == "/api/live":
            self.send_json(live_json())
            return
        if path == "/api/locations":
            self.send_json(locations_json())
            return
        if path == "/api/ident":
            self.send_json(ident_status())
            return
        if path == "/api/snapshots":
            self.send_json({"ok": True, "items": snap_list()})
            return
        if path == "/api/trash":
            self.send_json(trash_list())
            return
        if path == "/api/progress":
            self.send_json(progress_stats())
            return
        if path == "/api/similar":
            self.send_json(sim_status())
            return
        if path.startswith("/trashthumb/"):
            # 回收站里的图已经不在图库里，IDMAP 查不到；按台账路径取当初那张缩略图
            rid = path.split("/")[-1]
            tp = ""
            try:
                con = db_conn(10)
                _trash_init(con)
                row = con.execute("select path from trash where id=?", (int(rid),)).fetchone()
                con.commit()
                con.close()
                if row:
                    tp = os.path.join(THUMBS, fid(row[0]) + ".jpg")
            except Exception:
                tp = ""
            if tp and os.path.isfile(tp):
                self.send_file(tp, "image/jpeg")
            else:
                self.send_error(404)
            return
        if path.startswith("/trashprev/"):
            # 回收站里的大图：优先拿暂存文件（还活着），否则拿台账里记的原路径
            rid = path.split("/")[-1].split("?")[0]
            fp = ""
            try:
                con = db_conn(10)
                _trash_init(con)
                row = con.execute("select path,stage from trash where id=?", (int(rid),)).fetchone()
                con.commit()
                con.close()
                if row:
                    for cand in (row[1], row[0]):
                        if cand and os.path.isfile(cand):
                            fp = cand
                            break
            except Exception:
                fp = ""
            if not fp:
                self.send_error(404)
                return
            r = preview_bytes(fp)
            if not r:
                self.send_error(404)
                return
            b, ctype = r
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(b)
            return
        if path == "/api/import_plan":     # 导入对话框轮询「逐张按归类规则跑一遍」的后台进度
            self.send_json(dict(_CAMSCAN))
            return
        if path == "/api/clipboard":
            self.send_json(_clipboard_json())
            return
        if path.startswith("/thumb/"):
            p = IDMAP.get(path.split("/")[-1])
            if not p:
                self.send_error(404)
                return
            try:
                w = int(q.get("w", ["0"])[0] or 0)
            except Exception:
                w = 0
            self.send_file(small_thumb(p, w) if w else make_thumb(p), "image/jpeg")
            return
        if path.startswith("/firstframe/"):
            p = IDMAP.get(path.split("/")[-1])
            if not p or not os.path.isfile(p):
                self.send_error(404)
                return
            tp = video_first_frame(p)
            if not tp or not os.path.exists(tp):
                self.send_error(404)
                return
            self.send_file(tp, "image/jpeg")
            return
        if path.startswith("/gifthumb/"):
            p = IDMAP.get(path.split("/")[-1])
            if not p or not os.path.exists(p):
                self.send_error(404)
                return
            tp = gif_thumb_path(p)
            if os.path.exists(tp):
                self.send_file(tp, WEBP_MIME)
                return
            gif_thumb_bg(p)          # 生成中：这次先给原图（马上能播），下次就换成小动图
            with open(p, "rb") as f:
                b = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "image/gif")
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(b)
            return
        if path.startswith("/preview/"):
            p = IDMAP.get(path.split("/")[-1])
            if not p or not os.path.exists(p):
                self.send_error(404)
                return
            r = preview_bytes(p)
            if not r:
                self.send_error(404)
                return
            b, ctype = r
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Cache-Control", "max-age=86400")
            self.end_headers()
            self.wfile.write(b)
            return
        if path.startswith("/video/"):
            p = IDMAP.get(path.split("/")[-1])
            if not p or not os.path.exists(p):
                self.send_error(404)
                return
            self.send_range_file(p, mimetypes.guess_type(p)[0] or "video/mp4")
            return
        if path.startswith("/videopreview/"):
            p = IDMAP.get(path.split("/")[-1])
            if not p or not os.path.exists(p):
                self.send_error(404)
                return
            vp = os.path.join(VIDCACHE, fid(p) + ".mp4")
            if not os.path.exists(vp) or os.path.getsize(vp) == 0:
                self.send_error(404)
                return
            self.send_range_file(vp, "video/mp4")
            return
        if path == "/api/mpvstatus":
            self.send_json(mpv_status_payload())
            return
        if path == "/api/mpvpos":
            j = _helper_json("/mpvpos", timeout=3)
            # 原生进度条按钮按下的命令（沉浸/全屏/esc）：随这次轮询带回页面执行一次
            try:
                c = PROG_CMD[0]
                if c and isinstance(j, dict):
                    j["cmd"] = c
                PROG_CMD[0] = None
            except Exception:
                pass
            self.send_json(j)
            return
        if path == "/api/cursor":
            # 全屏播放时鼠标多半停在 mpv 的原生面板上，WebView2 收不到 mousemove，
            # 只能由后端回报全局光标位置，前端据此判断"鼠标动了"再让控制栏升起。
            # inside/fg 由外壳（v1.1 的进程内播放器）算；v1.0.1 路线没有外壳，
            # 取不到就退回 True（旧行为），前端不会因此误判"鼠标在窗口外"。
            pt = wintypes.POINT()
            ok = bool(ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)))
            inside = True
            fg = True
            try:
                r = _helper_json("/shell/cursor", {}, timeout=1) or {}
                if r.get("ok"):
                    inside = bool(r.get("inside", True))
                    fg = bool(r.get("fg", True))
                    pt.x = int(r.get("x", pt.x))
                    pt.y = int(r.get("y", pt.y))
            except Exception:
                pass
            # down：左键是否按下。全屏时进度条画在 mpv 自己身上（网页收不到点击），
            # 只能靠"全局光标位置 + 左键状态"在前端重建拖拽：按在底部那条上就算拖进度。
            try:
                down = bool(ctypes.windll.user32.GetAsyncKeyState(0x01) & 0x8000)
            except Exception:
                down = False
            self.send_json({"ok": ok, "x": pt.x, "y": pt.y,
                            "inside": inside, "fg": fg, "down": down,
                            "idle": round(_idle_seconds(), 2)})
            return
        if path == "/api/volnative":
            # 原生音量条拖动后的值；前端轮询到就同步喇叭图标，取走即清
            v, ts = VOL_FROM_NATIVE
            if v is not None and time.time() - ts < 5:
                VOL_FROM_NATIVE[0] = None
                self.send_json({"volume": v})
            else:
                self.send_json({"volume": None})
            return
        if path.startswith("/api/videostat/"):
            p = IDMAP.get(path.split("/")[-1])
            if not p or not os.path.exists(p):
                self.send_error(404)
                return
            self.send_json(video_preview_status(p))
            return
        if path.startswith("/image/"):
            p = IDMAP.get(path.split("/")[-1])
            if not p or not os.path.exists(p):
                self.send_error(404)
                return
            r = image_bytes(p, full=(q.get("full", ["0"])[0] in ("1", "true")))
            if not r:
                self.send_error(404)
                return
            b, ctype = r
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            # 原图按 id 不会变（id 由路径+大小+mtime 派生），让悬停播 GIF 时走内存/磁盘缓存
            self.send_header("Cache-Control", "max-age=604800")
            self.end_headers()
            self.wfile.write(b)
            return
        if path.startswith("/api/edit_history/"):
            fk = path[len("/api/edit_history/"):].strip("/")
            try:
                self.send_json(edit_history_payload(fk))
            except Exception as e:
                traceback.print_exc()
                self.send_json({"ok": False, "error": str(e)})
            return
        if path.startswith("/editver/"):
            rest = path[len("/editver/"):].strip("/").split("/")
            if len(rest) != 2:
                self.send_error(404)
                return
            fk, idxs = rest[0], rest[1]
            _hist_ensure_loaded()
            hist = _EDIT_HIST.get(fk) or []
            try:
                idx = int(idxs)
            except Exception:
                self.send_error(404)
                return
            if idx < 0 or idx >= len(hist):
                self.send_error(404)
                return
            try:
                wq = int(q.get("w", ["0"])[0] or 0)
            except Exception:
                wq = 0
            wq = max(0, min(2000, wq))
            r = edit_version_media(fk, idx, wq)
            if not r:
                self.send_error(404)
                return
            b, ctype = r
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Cache-Control", "max-age=86400")
            self.end_headers()
            self.wfile.write(b)
            return
        if path == "/api/export":
            self.send_json(get_tags())
            return
        if path == "/api/geo":
            lat = q.get("lat", [""])[0]
            lon = q.get("lon", [""])[0]
            self.send_json({"ok": True, "place": geo_place(lat, lon)})
            return
        if path == "/api/openmap":
            try:
                la = float(q.get("lat", [""])[0])
                lo = float(q.get("lon", [""])[0])
                url = ("https://uri.amap.com/marker?position=%.6f,%.6f&name=%s&callnative=0"
                       % (lo, la, quote("拍摄位置")))
                webbrowser.open(url)
                self.send_json({"ok": True})
            except Exception as e:
                self.send_json({"ok": False, "error": str(e)})
            return
        if path.startswith("/api/exif/"):
            p = IDMAP.get(path.split("/")[-1])
            if not p or not os.path.exists(p):
                self.send_error(404)
                return
            try:
                self.send_json(exif_info(p))
            except Exception as e:
                self.send_json({"error": str(e)})
            return
        if path.startswith("/api/lens_profile/"):
            p = IDMAP.get(path.split("/")[-1])
            if not p or not os.path.exists(p):
                self.send_error(404)
                return
            try:
                self.send_json(lens_profile_for_path(p))
            except Exception as e:
                self.send_json({"ok": False, "supported": False, "error": str(e)})
            return
        if path == "/api/tree":
            scope = q.get("scope", ["all"])[0]
            self.send_json(build_tree(scope if scope in ("photos", "assets") else "all"))
            return
        if path == "/api/thumbstat":
            self.send_json(thumb_stats())
            return
        if path == "/api/cache_orphans":
            self.send_json(cache_orphan_stat())
            return
        if path == "/api/dups":
            self.send_json(dup_status())
            return
        if path == "/api/dimstat":
            files, _ = snapshot()
            have = sum(1 for p in files if fid(p) in _dims)
            self.send_json({"ok": True, "have": have, "total": len(files),
                            "busy": _dims_busy[0]})
            return
        if path == "/api/sync_preview":
            try:
                import sync_billfish as sb
                self.send_json(sb.sync(DB, dry_run=True))
            except Exception as e:
                self.send_json({"ok": False, "error": str(e)})
            return
        if path == "/api/lr_preview":
            try:
                import lr_xmp_sync as lx
                self.send_json(lx.sync(DB, backup_dir=XMP_BACKUP, dry_run=True))
            except Exception as e:
                self.send_json({"ok": False, "error": str(e)})
            return
        if path == "/api/settings":
            self.send_json(get_settings())
            return
        if path == "/api/ai/status":
            self.send_json(get_ai().status())
            return
        if path == "/api/ai/search":
            try:
                qq = q.get("q", [""])[0]
                qs = q.get("scope", ["all"])[0]
                lim_raw = q.get("limit", [""])[0]
                ql = None
                if lim_raw not in ("", None):
                    try:
                        ql = int(lim_raw)
                    except Exception:
                        ql = None
                self.send_json(get_ai().search(qq, qs, ql))
            except Exception as e:
                app_log_exc("AI 搜索失败")
                self.send_json({"ok": False, "error": str(e), "results": []})
            return
        if path == "/api/ai/people":
            try:
                self.send_json({"ok": True, "people": get_ai().list_people()})
            except Exception as e:
                self.send_json({"ok": False, "error": str(e), "people": []})
            return
        if path == "/api/ai/pets":
            try:
                self.send_json({"ok": True, "pets": get_ai().list_pets()})
            except Exception as e:
                self.send_json({"ok": False, "error": str(e), "pets": []})
            return
        if path == "/api/import_progress":
            self.send_json(_imp_snapshot())
            return
        if path == "/api/import_fs":
            self.send_json(imp_fs_listing(q.get("path", [""])[0]))
            return
        if path == "/api/albums":
            self.send_json(album_list())
            return
        if path == "/api/lib":
            self.send_json(lib_payload())
            return
        if path == "/api/phone/folders":
            self.send_json(phone_folders())
            return
        if path == "/api/phone/pick_state":
            self.send_json(phone_pick_state())
            return
        if path == "/api/phone/state":
            self.send_json(phone_state())
            return
        if path == "/api/import_issue":
            try:
                phone_pick_state()      # 先把 phone_pick.json 里可能还没落盘的问题同步进 import_issue.json
            except Exception:
                pass
            issue = import_issue_read()
            if issue and issue.get("dismissed"):
                issue = None
            self.send_json({"ok": True, "issue": issue})
            return
        if path == "/api/health":
            self.send_json({"ok": True, "db": DB, "html": HTML, "files": len(FILES),
                            "raw_decode": RAW_OK, "thumb_ver": THUMB_VER,
                            "ffmpeg": bool(ffmpeg_exe()),
                            "videos": sum(1 for p in FILES
                                          if os.path.splitext(p)[1].lower() in VIDEO_EXT),
                            "lib": lib_payload(),
                            "thumb": thumb_stats(), "billfish_running": _bf_running()})
            return
        self.send_error(404)

    def do_POST(self):
        u = urlparse(self.path)
        # 只认本程序页面发来的 JSON 请求。浏览器里别处开的网页想打本机 127.0.0.1 的接口，
        # 受同源策略限制只能发"简单请求"（表单/纯文本），Content-Type 一定不是 application/json，
        # 这里直接拒掉；带 Origin 的再核一次来源，双保险。
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            self.send_error(403)
            return
        origin = self.headers.get("Origin")
        if origin:
            host = self.headers.get("Host") or ""
            port = self.server.server_port
            if origin not in ("http://" + host,
                              "http://127.0.0.1:%d" % port,
                              "http://localhost:%d" % port):
                self.send_error(403)
                return
        if u.path not in _PASSIVE_PATHS:         # 同上：mpvrect 这类跟随轮询不算用户活动
            _LAST_ACT[0] = time.time()
        n = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(n).decode("utf-8")
        now = datetime.now().isoformat(timespec="seconds")
        if u.path == "/api/client_log":
            try:
                d = json.loads(body) if body.strip() else {}
            except Exception:
                d = {}
            if not isinstance(d, dict):
                d = {}
            lvl = str(d.get("level") or "error")[:20]
            msg = str(d.get("msg") or "")[:1000]
            stack = str(d.get("stack") or "")[:6000]
            src = str(d.get("src") or self.headers.get("Referer") or "")[:500]
            app_log("前端[%s] %s @ %s" % (lvl, msg, src), stack)
            self.send_json({"ok": True})
            return
        if u.path in ("/api/ai/enable", "/api/ai/disable", "/api/ai/pause", "/api/ai/resume",
                      "/api/ai/retry", "/api/ai/rebuild", "/api/ai/person_rename",
                      "/api/ai/pet_rename", "/api/ai/feedback"):
            try:
                d = json.loads(body) if body.strip() else {}
            except Exception:
                d = {}
            if not isinstance(d, dict):
                d = {}
            try:
                ai = get_ai()
                if u.path == "/api/ai/enable":
                    self.send_json({"ok": True, "status": ai.enable()})
                elif u.path == "/api/ai/disable":
                    self.send_json({"ok": True, "status": ai.disable()})
                elif u.path == "/api/ai/pause":
                    self.send_json({"ok": True, "status": ai.pause()})
                elif u.path == "/api/ai/resume":
                    self.send_json({"ok": True, "status": ai.resume()})
                elif u.path == "/api/ai/retry":
                    self.send_json({"ok": True, "status": ai.retry()})
                elif u.path == "/api/ai/rebuild":
                    self.send_json({"ok": True, "status": ai.rebuild()})
                elif u.path == "/api/ai/person_rename":
                    try:
                        pid = int(d.get("id") or 0)
                    except Exception:
                        pid = 0
                    if pid <= 0:
                        self.send_json({"ok": False, "error": "人物不存在"})
                    else:
                        ai.rename_person(pid, d.get("name") or "")
                        self.send_json({"ok": True, "people": ai.list_people()})
                elif u.path == "/api/ai/pet_rename":
                    try:
                        pid = int(d.get("id") or 0)
                    except Exception:
                        pid = 0
                    if pid <= 0:
                        self.send_json({"ok": False, "error": "宠物不存在"})
                    else:
                        ai.rename_pet(pid, d.get("name") or "")
                        self.send_json({"ok": True, "pets": ai.list_pets()})
                elif u.path == "/api/ai/feedback":
                    ok = ai.record_feedback(
                        d.get("q") or "", d.get("path") or "",
                        d.get("action") or "click", d.get("dwell_ms") or 0,
                    )
                    self.send_json({"ok": bool(ok)})
            except Exception as e:
                app_log_exc("AI 控制接口失败 %s" % u.path)
                self.send_json({"ok": False, "error": str(e)})
            return
        if u.path in ("/api/mpvopen", "/api/mpvclose", "/api/mpvcmd", "/api/mpvrect", "/api/volpopup", "/api/prog", "/api/progcmd"):
            try:
                d = json.loads(body) if body.strip() else {}
            except Exception:
                d = {}
            if u.path == "/api/mpvopen":
                # 前端每次开视频带单调递增 seq；晚到的旧请求直接忽略，
                # 否则 helper 会被旧请求重新拉起上一部，页面却停在新缩略图。
                try:
                    seq = int(d.get("seq") or 0)
                except Exception:
                    seq = 0
                with MPV_OPEN_LOCK:
                    if seq and seq <= MPV_OPEN_SEQ[0]:
                        self.send_json({"ok": True, "stale": True})
                        return
                    if seq:
                        MPV_OPEN_SEQ[0] = seq
                p = IDMAP.get(d.get("id", ""))
                exe = find_mpv()
                if not p or not os.path.isfile(p):
                    self.send_json({"ok": False, "error": "视频文件不存在"})
                elif not exe:
                    self.send_json({"ok": False, "error": "没有找到 mpv.exe"})
                else:
                    payload = {"src": p, "mpv": exe,
                               "title": d.get("name") or os.path.basename(p),
                               "volume": d.get("volume", 100),
                               "mode": d.get("mode") or "stop"}
                    if MPV_HOST is not None:
                        try:
                            payload["wid"] = int(MPV_HOST.hwnd)
                        except Exception:
                            pass
                    r = _helper_json("/mpvopen", payload, timeout=10)
                    if MPV_HOST is not None:
                        if r.get("ok"):
                            # helper 已暂停在 0s 首帧：先让封面淡出，再恢复播放，
                            # 淡出期间画面不动，不会出现"切了一下"。
                            MPV_HOST.poster_done()

                            def _resume_after_poster(open_seq=seq):
                                time.sleep(0.26)   # 等封面淡出彻底跑完再恢复播放
                                if open_seq and MPV_OPEN_SEQ[0] != open_seq:
                                    return
                                try:
                                    _helper_json("/mpvcmd", {"cmd": "play"}, timeout=2)
                                except Exception:
                                    pass
                            threading.Thread(target=_resume_after_poster,
                                             daemon=True).start()
                        else:
                            MPV_HOST.hide()
                    elif r.get("ok"):
                        _helper_json("/mpvcmd", {"cmd": "play"}, timeout=2)
                    self.send_json(r)
                return
            if u.path == "/api/mpvclose":
                if MPV_HOST is not None:
                    MPV_HOST.hide()
                self.send_json(_helper_json("/mpvclose", {}))
                return
            if u.path == "/api/mpvrect":
                if MPV_HOST is not None:
                    try:
                        poster = d.get("poster")
                        poster_path = None
                        if poster:
                            src = IDMAP.get(str(poster))
                            if src:
                                try:
                                    if os.path.splitext(src)[1].lower() in VIDEO_EXT:
                                        poster_path = video_first_frame(src)
                                    else:
                                        poster_path = make_thumb(src)
                                except Exception:
                                    poster_path = ""
                        MPV_HOST.set_rect(float(d.get("x", 0)), float(d.get("y", 0)),
                                          float(d.get("w", 0)), float(d.get("h", 0)),
                                          float(d.get("vw", 0)), float(d.get("vh", 0)),
                                          poster=poster_path)
                        self.send_json({"ok": True, "embedded": True})
                    except Exception as e:
                        self.send_json({"ok": False, "error": str(e)})
                else:
                    self.send_json({"ok": True, "embedded": False})
                return
            # 原生音量浮层：前端只在悬停喇叭时通知显示/隐藏并给锚点坐标
            if u.path == "/api/volpopup":
                try:
                    if d.get("show") and VOLUME_OVERLAY is not None:
                        VOLUME_OVERLAY.show(float(d.get("x", 0)), float(d.get("y", 0)),
                                            float(d.get("vw", 1)), float(d.get("vh", 1)),
                                            float(d.get("volume", 100)),
                                            float(d.get("ax", 0)), float(d.get("ay", 0)))
                    elif VOLUME_OVERLAY is not None:
                        VOLUME_OVERLAY.hide()
                    self.send_json({"ok": True, "native": VOLUME_OVERLAY is not None})
                except Exception as e:
                    self.send_json({"ok": False, "error": str(e)})
                return
            # 原生进度条：沉浸/全屏时贴在视频画面底部，位置由前端算、拖动由原生控件自己收
            if u.path == "/api/prog":
                try:
                    if d.get("show") and PROG_OVERLAY is not None:
                        PROG_OVERLAY.update(float(d.get("x", 0)), float(d.get("y", 0)),
                                            float(d.get("w", 0)), float(d.get("h", 0)),
                                            float(d.get("vw", 1)), float(d.get("vh", 1)),
                                            float(d.get("pos", 0)), float(d.get("dur", 0)),
                                            bool(d.get("paused")), d.get("vol"),
                                            bool(d.get("wake")), d.get("pal"),
                                            d.get("mode") or "stop", d.get("rate"))
                    elif PROG_OVERLAY is not None:
                        PROG_OVERLAY.hide()
                    self.send_json({"ok": True, "native": PROG_OVERLAY is not None})
                except Exception as e:
                    self.send_json({"ok": False, "error": str(e)})
                return
            # 原生进度条上的模式按钮：只入队，等页面轮询 /api/mpvpos 时取走执行
            if u.path == "/api/progcmd":
                c = str(d.get("cmd") or "")
                if c in ("immersive", "fullscreen", "esc") or c.startswith("playmode:"):
                    PROG_CMD[0] = c
                self.send_json({"ok": True, "queued": PROG_CMD[0]})
                return
            self.send_json(_helper_json("/mpvcmd", d))
            return
        if u.path == "/api/wintitlebar":
            # 清单第37条：沉浸模式连标题栏一起收掉（只去边框，窗口位置/大小不变，也不置顶）
            try:
                d = json.loads(body) if body.strip() else {}
                fn = WIN_TITLEBAR[0]
                if fn is None:
                    self.send_json({"ok": True, "native": False, "on": False})
                else:
                    on = bool(fn(bool(d.get("on"))))
                    self.send_json({"ok": True, "native": True, "on": on})
            except Exception as e:
                self.send_json({"ok": False, "error": str(e)})
            return
        if u.path == "/api/winradius":
            # 窗口四角圆角：Windows 11 原生 DWM 三档（0 直角 / 4 小圆角 / 8 标准）。
            # 浏览器里 native=False，前端静默忽略。
            try:
                d = json.loads(body) if body.strip() else {}
                fn = WIN_RADIUS[0]
                if fn is None:
                    self.send_json({"ok": True, "native": False, "applied": False})
                else:
                    r = float(d.get("radius", 8))
                    corner = fn(r)
                    self.send_json({"ok": True, "native": True, "applied": corner is not None,
                                    "corner": corner})
            except Exception as e:
                self.send_json({"ok": False, "error": str(e)})
            return
        if u.path == "/api/winfullscreen":
            # 屏幕全屏：由桌面程序把主窗口变成无边框 + 铺满显示器；浏览器里 native=False，
            # 前端会退回 HTML5 requestFullscreen。
            try:
                d = json.loads(body) if body.strip() else {}
                fn = WIN_FULLSCREEN[0]
                if fn is None:
                    self.send_json({"ok": True, "native": False, "on": False})
                else:
                    on = bool(fn(bool(d.get("on"))))
                    self.send_json({"ok": True, "native": True, "on": on})
            except Exception as e:
                self.send_json({"ok": False, "error": str(e)})
            return
        if u.path == "/api/rebuild_thumbs":
            self.send_json({"ok": True, "state": rebuild_thumbs()})
            return
        if u.path == "/api/cache_orphans":        # 只看：孤儿缓存有多少个、多大
            self.send_json(cache_orphan_stat())
            return
        if u.path == "/api/cache_clean_orphans":  # 真删
            self.send_json(cache_clean_orphans())
            return
        if u.path == "/api/settings":
            try:
                self.send_json({"ok": True, "settings": save_settings(json.loads(body))})
            except Exception as e:
                self.send_json({"ok": False, "error": str(e)})
            return
        if u.path == "/api/boot_log":
            try:
                d = json.loads(body) if body.strip() else {}
                ev = str(d.get("event") or "")
                if ev in ("data: ready", "ui: first_paint"):
                    fresh = False
                    with _BOOT_LOG_LOCK:
                        if ev not in _BOOT_EVENTS_LOGGED:
                            _BOOT_EVENTS_LOGGED.add(ev)
                            fresh = True
                    if fresh:
                        boot_log(ev)   # 每次启动只记第一次，刷新页面/自检不再追加
                    self.send_json({"ok": True, "logged": fresh})
                else:
                    self.send_json({"ok": False, "error": "unknown event"})
            except Exception as e:
                self.send_json({"ok": False, "error": str(e)})
            return
        if u.path == "/api/album":
            try:
                self.send_json(album_action(json.loads(body)))
            except Exception as e:
                self.send_json({"ok": False, "error": str(e)})
            return
        if u.path == "/api/lib":
            try:
                d = json.loads(body) if body.strip() else {}
            except Exception:
                d = {}
            try:
                act = d.get("action") or "switch"
                if act == "rescan":
                    n = scan_lib()
                    start_thumb_worker()
                    p = lib_payload()
                    p["scanned"] = n
                    self.send_json(p)
                    return
                self.send_json(set_lib(index=d.get("index"), path=d.get("path")))
            except Exception as e:
                self.send_json({"ok": False, "error": str(e)})
            return
        if u.path == "/api/tag":
            # 畸形 JSON、字段类型不对，一律只回 400：以前直接抛异常把连接掐断，
            # 页面侧只看到"断连"、没有任何可读的错误（见 03:30 那条基线）。
            try:
                d = json.loads(body) if body.strip() else {}
                if not isinstance(d, dict):
                    raise ValueError("body 不是 JSON 对象")
            except Exception:
                self.send_json({"ok": False, "error": "bad json"}, code=400)
                return
            p = d.get("path", "")
            if p not in PATHSET:
                self.send_json({"ok": False, "error": "unknown path"})
                return
            try:
                rating = int(d.get("rating") or 0)
            except (TypeError, ValueError):
                self.send_json({"ok": False, "error": "rating 必须是数字"}, code=400)
                return
            tags_new = d.get("tags", [])
            if not isinstance(tags_new, list):
                tags_new = []
            tags_new = [str(t).strip() for t in tags_new if str(t or "").strip()]
            note_new = str(d.get("note") or "")
            sibs = pair_siblings(p)
            con = db_conn()
            synced = []
            try:
                # 按"差异"同步到同源的另一份（JPEG ↔ RAW）：这次新加的标签两边都加，
                # 这次去掉的标签两边都去，各自独有的标签保留——不做整份覆盖，
                # 免得把 RAW 上早先单独打过的标一起抹掉。
                old_tags, old_rating, old_note = _meta_row(con, p)
                added = [t for t in tags_new if t not in old_tags]
                removed = {t for t in old_tags if t not in tags_new}
                rating_changed = rating != old_rating
                note_changed = note_new != old_note
                con.execute(
                    "insert into tags(path,tags,rating,note,updated) values(?,?,?,?,?) "
                    "on conflict(path) do update set tags=excluded.tags,rating=excluded.rating,"
                    "note=excluded.note,updated=excluded.updated",
                    (p, json.dumps(tags_new, ensure_ascii=False), rating, note_new, now))
                for sp in sibs:
                    s_tags, s_rating, s_note = _meta_row(con, sp)
                    merged = [t for t in s_tags if t not in removed]
                    for t in added:
                        if t not in merged:
                            merged.append(t)
                    merged_rating = rating if rating_changed else s_rating
                    merged_note = note_new if note_changed else s_note
                    con.execute(
                        "insert into tags(path,tags,rating,note,updated) values(?,?,?,?,?) "
                        "on conflict(path) do update set tags=excluded.tags,rating=excluded.rating,"
                        "note=excluded.note,updated=excluded.updated",
                        (sp, json.dumps(merged, ensure_ascii=False), merged_rating, merged_note, now))
                    synced.append({"path": sp, "tags": merged,
                                   "rating": merged_rating, "note": merged_note})
                con.commit()
            finally:
                con.close()
            _invalidate_files()   # 标签变了，缓存里的 items 还带着旧 tags
            self.send_json({"ok": True, "siblings": synced})
            return
        if u.path == "/api/clear_tags":
            # 一键清除所有图片标签：只清 tags 列，评分与备注保留；清空前强制拍快照，失败则不清。
            try:
                d = json.loads(body) if body.strip() else {}
                if not isinstance(d, dict):
                    raise ValueError("body 不是 JSON 对象")
            except Exception:
                self.send_json({"ok": False, "error": "bad json"}, code=400)
                return
            if str(d.get("confirm") or "") != "CLEAR_ALL_TAGS":
                self.send_json({"ok": False, "error": "缺少确认标记"}, code=400)
                return
            snap = snap_make("before-clear-tags")
            if not snap:
                self.send_json({"ok": False, "error": "清除前快照失败，已取消"})
                return
            con = db_conn(20)
            try:
                rows = con.execute("select tags from tags").fetchall()
                n = 0
                for (tg,) in rows:
                    try:
                        if json.loads(tg) if tg else False:
                            n += 1
                    except Exception:
                        if tg and tg.strip() not in ("", "[]"):
                            n += 1
                con.execute(
                    "update tags set tags='[]', updated=case when tags is not null and tags not in ('','[]') "
                    "then ? else updated end",
                    (now,))
                con.commit()
            finally:
                con.close()
            _invalidate_files()
            self.send_json({"ok": True, "cleared": n, "snapshot": snap})
            return
        if u.path == "/api/copypath":
            d = json.loads(body)
            ok, msg = copy_text_to_clipboard(d.get("path", ""))
            self.send_json({"ok": ok, "error": "" if ok else msg})
            return
        if u.path == "/api/copyfile":
            d = json.loads(body)
            ok, msg = copy_files_to_clipboard([d.get("path", "")])
            self.send_json({"ok": ok, "msg": msg, "error": "" if ok else msg})
            return
        if u.path == "/api/clipboard":
            d = json.loads(body)
            ok = _clipboard_set(str(d.get("text") or ""))
            self.send_json({"ok": ok})
            return
        if u.path == "/api/reveal":
            d = json.loads(body)
            ok, msg = reveal_in_explorer(d.get("path", ""))
            self.send_json({"ok": ok, "error": "" if ok else msg})
            return
        if u.path == "/api/move":
            try:
                d = json.loads(body) if body.strip() else {}
                if not isinstance(d, dict):
                    raise ValueError("body 不是 JSON 对象")
            except Exception:
                self.send_json({"ok": False, "error": "bad json"}, code=400)
                return
            self.send_json(move_files(d.get("paths") or [], d.get("target") or ""))
            return
        if u.path == "/api/move_undo":
            try:
                d = json.loads(body) if body.strip() else {}
                if not isinstance(d, dict):
                    raise ValueError("body 不是 JSON 对象")
            except Exception:
                self.send_json({"ok": False, "error": "bad json"}, code=400)
                return
            self.send_json(move_back(d.get("pairs") or []))
            return
        if u.path == "/api/edit_restore":
            try:
                d = json.loads(body) if body.strip() else {}
            except Exception:
                d = {}
            p = IDMAP.get(str(d.get("id") or ""))
            if not p or p not in PATHSET or not os.path.isfile(p):
                self.send_json({"ok": False, "error": "图片不存在或不在图片库中"})
                return
            self.send_json(edit_restore_version(p, d.get("index")))
            return
        if u.path == "/api/edit_sync":
            try:
                d = json.loads(body) if body.strip() else {}
            except Exception:
                d = {}
            if not isinstance(d, dict):
                self.send_json({"ok": False, "error": "bad json"}, code=400)
                return
            ids = d.get("ids") if isinstance(d.get("ids"), list) else []
            ids = [str(x) for x in ids[:200]]
            edit = d.get("edit") if isinstance(d.get("edit"), dict) else None
            if not ids:
                self.send_json({"ok": False, "error": "没有选择要同步的照片"})
                return
            if not edit:
                self.send_json({"ok": False, "error": "缺少要同步的调整参数"})
                return
            try:
                _hist_ensure_loaded()
            except Exception:
                pass
            done = 0
            failed = []
            look_keys = ("tone", "hsl", "grade", "curves", "masks", "spots")
            for rawid in ids:
                p = IDMAP.get(str(rawid))
                if not p or p not in PATHSET or not os.path.isfile(p):
                    failed.append({"id": rawid, "error": "图片不存在或不在图片库中"})
                    continue
                base = {}
                try:
                    hist = _EDIT_HIST.get(fid(p)) or []
                    for v in reversed(hist):
                        if isinstance(v, dict) and isinstance(v.get("ops"), dict):
                            base = dict(v["ops"])
                            break
                except Exception:
                    base = {}
                merged = dict(base)
                for k in look_keys:
                    if k in edit:
                        merged[k] = edit[k]
                    else:
                        merged.pop(k, None)
                try:
                    r = edit_image_file(p, merged)
                except Exception as e:
                    r = {"ok": False, "error": str(e)}
                if isinstance(r, dict) and r.get("ok"):
                    done += 1
                else:
                    failed.append({"id": rawid, "error": (r or {}).get("error") or "同步失败"})
            self.send_json({"ok": True, "done": done, "failed": failed})
            return
        if u.path == "/api/edit_image":
            try:
                d = json.loads(body) if body.strip() else {}
            except Exception:
                d = {}
            p = IDMAP.get(str(d.get("id") or ""))
            if not p or p not in PATHSET or not os.path.isfile(p):
                self.send_json({"ok": False, "error": "图片不存在或不在图片库中"})
                return
            self.send_json(edit_image_file(p, d))
            return
        if u.path == "/api/live_cover":
            try:
                d = json.loads(body) if body.strip() else {}
            except Exception:
                d = {}
            if not isinstance(d, dict):
                self.send_json({"ok": False, "error": "bad json"}, code=400)
                return
            p = IDMAP.get(str(d.get("id") or ""))
            if not p or p not in PATHSET or not os.path.isfile(p):
                self.send_json({"ok": False, "error": "图片不存在或不在图片库中"})
                return
            self.send_json(live_pick_cover(p, d.get("t")))
            return
        if u.path in ("/api/export_image", "/api/export_batch"):
            try:
                d = json.loads(body) if body.strip() else {}
            except Exception:
                d = {}
            if not isinstance(d, dict):
                self.send_json({"ok": False, "error": "bad json"}, code=400)
                return
            opts = d.get("opts") if isinstance(d.get("opts"), dict) else {}
            if u.path == "/api/export_image":
                p = IDMAP.get(str(d.get("id") or ""))
                if not p or p not in PATHSET or not os.path.isfile(p):
                    self.send_json({"ok": False, "error": "图片不存在或不在图片库中"})
                    return
                if os.path.splitext(p)[1].lower() in RAW_EXTS:
                    self.send_json({"ok": False, "error": "RAW 原片暂不支持直接编辑或导出，请切到同名 JPEG（按 W）后再试"})
                    return
                ops = None
                if isinstance(d.get("edit"), dict):
                    ops, oerr = _parse_edit_ops(d["edit"])
                    if oerr:
                        self.send_json({"ok": False, "error": oerr})
                        return
                try:
                    data, fk, mime = export_image_bytes(p, ops, opts)
                except Exception as e:
                    traceback.print_exc()
                    self.send_json({"ok": False, "error": "导出失败：%s" % e}, code=500)
                    return
                fname = export_display_name(p, fk)
                disp = "attachment; filename=\"photo.%s\"; filename*=UTF-8''%s" % (fk, quote(fname))
                self.send_blob(data, mime, {"Content-Disposition": disp})
                return
            ids = d.get("ids") if isinstance(d.get("ids"), list) else []
            ids = [str(x) for x in ids[:200]]
            if not ids:
                self.send_json({"ok": False, "error": "没有选择要导出的图片"})
                return
            items = []
            for x in ids:
                p = IDMAP.get(x)
                if p and p in PATHSET and os.path.isfile(p):
                    items.append((p, None))
            if not items:
                self.send_json({"ok": False, "error": "没有可导出的图片"})
                return
            try:
                zdata, zname = export_batch_zip(items, opts)
            except Exception as e:
                traceback.print_exc()
                self.send_json({"ok": False, "error": "批量导出失败：%s" % e}, code=500)
                return
            disp = "attachment; filename=\"PhotoWall-export.zip\"; filename*=UTF-8''%s" % quote(zname)
            self.send_blob(zdata, "application/zip", {"Content-Disposition": disp})
            return
        if u.path == "/api/delete":
            d = json.loads(body)
            p = d.get("path", "")
            if p not in PATHSET or not os.path.isfile(p):
                self.send_json({"ok": False, "error": "文件不存在或不在图片库中"})
                return
            snap_auto()
            moved, failed = trash_send(_expand_live_paths([p]))
            if not moved:
                self.send_json({"ok": False, "error": (failed[0][1] if failed else "删除失败")})
                return
            self.send_json({"ok": True, "path": p})
            return
        if u.path == "/api/phone/pick":
            self.send_json(phone_pick_start())
            return
        if u.path == "/api/phone/open":
            try:
                d = json.loads(body) if body.strip() else {}
            except Exception:
                d = {}
            self.send_json(phone_open(str(d.get("what") or "phone")))
            return
        if u.path == "/api/phone/folders":
            self.send_json(phone_folders())
            return
        if u.path == "/api/phone/copy":
            try:
                d = json.loads(body) if body.strip() else {}
            except Exception:
                d = {}
            self.send_json(phone_copy(d.get("names") if isinstance(d, dict) else None))
            return
        if u.path == "/api/phone/select":
            try:
                d = json.loads(body) if body.strip() else {}
            except Exception:
                d = {}
            self.send_json(phone_select(d.get("names") if isinstance(d, dict) else None))
            return
        if u.path == "/api/import_issue":
            try:
                d = json.loads(body) if body.strip() else {}
            except Exception:
                d = {}
            act = str((d or {}).get("action") or "") if isinstance(d, dict) else ""
            if act == "dismiss":
                old = import_issue_read()
                if old:
                    old["dismissed"] = True
                    old["dismissedAt"] = time.time()
                    import_issue_write(old)
                self.send_json({"ok": True})
            else:
                self.send_json({"ok": False, "error": "未知操作"})
            return
        if u.path == "/api/phone/stage_clean":
            self.send_json(phone_stage_clean())
            return
        if u.path == "/api/dups":
            act = "status"
            try:
                d = json.loads(body) if body.strip() else {}
                act = (d.get("action") or "status") if isinstance(d, dict) else "status"
            except Exception:
                act = "status"
            if act == "start":
                self.send_json(dup_scan_start())
            elif act == "stop":
                self.send_json(dup_stop())
            else:
                self.send_json(dup_status())
            return
        if u.path == "/api/delete_stage":     # 批量条删除：先暂存，页面上给 8 秒可撤销窗口
            try:
                d = json.loads(body) if body.strip() else {}
            except Exception:
                d = {}
            self.send_json(delete_stage(d.get("paths") or []))
            return
        if u.path == "/api/delete_undo":
            try:
                d = json.loads(body) if body.strip() else {}
            except Exception:
                d = {}
            self.send_json(delete_undo(str(d.get("token") or "")))
            return
        if u.path == "/api/delete_purge":
            try:
                d = json.loads(body) if body.strip() else {}
            except Exception:
                d = {}
            self.send_json(delete_purge(str(d.get("token") or "")))
            return
        if u.path == "/api/delete_batch":
            d = json.loads(body)
            paths = d.get("paths", [])[:10]   # 每批最多处理 10 个（小批量原则；页面侧 i+=10 分批）
            if paths:
                snap_auto()
            moved, failed = trash_send(_expand_live_paths(paths))
            self.send_json({"ok": True, "deleted": moved, "count": len(moved), "failed": failed})
            return
        if u.path == "/api/sync":
            try:
                import sync_billfish as sb
                r = sb.sync(DB, dry_run=False)
                _invalidate_files()   # 同步会改标签，缓存作废
                self.send_json(r)
            except Exception as e:
                self.send_json({"ok": False, "error": str(e)})
            return
        if u.path == "/api/lr_sync":
            try:
                import lr_xmp_sync as lx
                if lx.lr_running():
                    self.send_json({"ok": False,
                                    "error": "Lightroom 正在运行，请先退出再同步 XMP（避免双方同时写侧车文件）"})
                    return
                r = lx.sync(DB, backup_dir=XMP_BACKUP, dry_run=False)
                _invalidate_files()   # 从 XMP 读回的标签会让列表变化
                self.send_json(r)
            except Exception as e:
                self.send_json({"ok": False, "error": str(e)})
            return
        if u.path == "/api/import_scan":
            try:
                d = json.loads(body) if body.strip() else {}
            except Exception:
                d = {}
            self.send_json(imp_scan(d.get("dirs") or d.get("dir", ""), d.get("only_new", True)))
            return
        if u.path == "/api/import_plan":
            self.send_json(dict(_CAMSCAN))
            return
        if u.path == "/api/import_start":
            try:
                d = json.loads(body) if body.strip() else {}
            except Exception:
                d = {}
            self.send_json(imp_start(d.get("dirs") or d.get("dir", ""), d.get("only_new", True),
                                     d.get("delete_src", False), d.get("delete_dup", False)))
            return
        if u.path == "/api/import_stop":
            _IMP_STOP[0] = True
            self.send_json({"ok": True})
            return
        if u.path == "/api/import":
            d = json.loads(body)
            con = db_conn()
            cnt = 0
            for p, v in d.items():
                if p in PATHSET:
                    con.execute(
                        "insert into tags(path,tags,rating,note,updated) values(?,?,?,?,?) "
                        "on conflict(path) do update set tags=excluded.tags,rating=excluded.rating,"
                        "note=excluded.note,updated=excluded.updated",
                        (p, json.dumps(v.get("tags", []), ensure_ascii=False),
                         int(v.get("rating", 0)), v.get("note", ""), now))
                    cnt += 1
            con.commit()
            con.close()
            _invalidate_files()   # 导入的标签要立刻体现在列表里
            self.send_json({"ok": True, "imported": cnt})
            return
        if u.path == "/api/dragout":
            # 把卡片拖到资源管理器/微信/PS：先把文件做成副本，再交给原生拖放。
            # 给目标的永远不是图库里的真实路径——同盘拖放资源管理器默认是"移动"，
            # 给了真路径就等于把照片搬走（tags.db 里那行会指向空）。
            try:
                d = json.loads(body) if body.strip() else {}
            except Exception:
                d = {}
            ids = d.get("ids") or []
            if not isinstance(ids, list) or not ids:
                self.send_json({"ok": False, "error": "没有选中文件"})
                return
            if len(ids) > DRAG_MAX:
                self.send_json({"ok": False, "error": "一次最多拖 %d 个" % DRAG_MAX})
                return
            if DRAG_HOST is None:
                self.send_json({"ok": False, "error": "当前窗口不支持拖出"})
                return
            folder = _drag_session_dir()
            out, failed, busy = [], 0, 0
            for i in ids[:DRAG_MAX]:
                p = IDMAP.get(i)
                if not p or p not in PATHSET or not os.path.isfile(p):
                    failed += 1
                    continue
                dst = _drag_copy(p, folder)
                if not dst:
                    # 复制失败几乎都是文件正被别的程序独占（比如 mpv 正在放这段视频）
                    busy += 1
                    continue
                out.append(dst)
            if not out:
                self.send_json({"ok": False,
                                "error": "文件被其他程序占用，先关掉再拖" if busy else "文件不在了"})
                return
            try:
                DRAG_HOST.drag(out)
            except Exception as e:
                self.send_json({"ok": False, "error": "拖出失败：%s" % e})
                return
            self.send_json({"ok": True, "count": len(out), "failed": failed, "busy": busy})
            return
        if u.path == "/api/ident_build":
            self.send_json({"ok": start_ident_build()})
            return
        if u.path == "/api/ident_reconcile":
            self.send_json({"ok": start_ident_reconcile()})
            return
        if u.path == "/api/ident_forget":
            try:
                d = json.loads(body) if body.strip() else {}
            except Exception:
                d = {}
            paths = d.get("paths") if isinstance(d.get("paths"), list) else None
            if not paths:
                # 不传就清所有失联记录（文件确实不在了的那批）
                con = db_conn(10)
                try:
                    paths = [r[0] for r in con.execute("select path from ident where state='lost'")]
                finally:
                    con.close()
            n = ident_forget(paths)
            _IDENT_LAST["lost"] = []
            _IDENT_LAST["stats"] = dict(_IDENT_LAST.get("stats") or {}, lost=0)
            save_ident_last()
            self.send_json({"ok": True, "forgot": n})
            return
        if u.path == "/api/snapshots":
            try:
                d = json.loads(body) if body.strip() else {}
            except Exception:
                d = {}
            act = (d.get("action") or "list") if isinstance(d, dict) else "list"
            if act == "create":
                name = snap_make("manual")
                self.send_json({"ok": bool(name), "name": name or "",
                                "error": "" if name else "快照失败", "items": snap_list()})
            elif act == "restore":
                r = snap_restore(d.get("name"))
                r["items"] = snap_list()
                self.send_json(r)
            elif act == "delete":
                r = snap_delete(d.get("name"))
                r["items"] = snap_list()
                self.send_json(r)
            else:
                self.send_json({"ok": True, "items": snap_list()})
            return
        if u.path == "/api/trash":
            try:
                d = json.loads(body) if body.strip() else {}
            except Exception:
                d = {}
            act = (d.get("action") or "list") if isinstance(d, dict) else "list"
            if act == "restore":
                r = trash_restore(d.get("ids") or [])
                r.update(trash_list())
                r["ok"] = True
                self.send_json(r)
            elif act == "purge":
                r = trash_purge(d.get("ids") or [])
                r.update(trash_list())
                r["ok"] = True
                self.send_json(r)
            elif act == "empty":
                r = trash_empty()
                r.update(trash_list())
                r["ok"] = True
                self.send_json(r)
            else:
                self.send_json(trash_list())
            return
        if u.path == "/api/share_create":
            try:
                d = json.loads(body) if body.strip() else {}
            except Exception:
                d = {}
            self.send_json(share_create((d or {}).get("paths") or []))
            return
        if u.path == "/api/share_stop":
            try:
                d = json.loads(body) if body.strip() else {}
            except Exception:
                d = {}
            self.send_json(share_stop((d or {}).get("token") or ""))
            return
        if u.path == "/api/similar":
            try:
                d = json.loads(body) if body.strip() else {}
            except Exception:
                d = {}
            act = (d.get("action") or "status") if isinstance(d, dict) else "status"
            self.send_json(sim_start() if act == "start" else sim_status())
            return
        self.send_error(404)


_AI_SERVICE = None
_AI_SERVICE_LOCK = threading.Lock()


def get_ai():
    """懒加载本地 AI 搜索服务；首次访问 /api/ai/* 时才导入重依赖。"""
    global _AI_SERVICE
    if _AI_SERVICE is None:
        with _AI_SERVICE_LOCK:
            if _AI_SERVICE is None:
                import ai_search

                def _ai_files():
                    files, _root = snapshot()
                    return files

                def _ai_media():
                    return _files_json("all")

                _AI_SERVICE = ai_search.AISearchService(
                    BASE_DIR, _ai_files, _ai_media, fid, log_fn=app_log
                )
                # 后台预热 AI 搜索用的媒体元数据缓存，避免用户首次搜索时现组装 2 万多条文件信息
                try:
                    threading.Thread(target=_AI_SERVICE._media_rows, name="photowall-ai-media-warm", daemon=True).start()
                except Exception:
                    pass
    return _AI_SERVICE


try:
    load_edit_history()
    migrate_legacy_edit_backups()
    compact_edit_history()
except Exception:
    traceback.print_exc()


class PhotoWallHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        app_log_exc("HTTP 请求异常 %s" % (client_address,))


if __name__ == "__main__":
    init_db()
    srv = PhotoWallHTTPServer(("127.0.0.1", PORT), Handler)
    url = "http://127.0.0.1:%d" % PORT
    print("FILES", len(FILES), flush=True)
    print("OPEN", url, flush=True)
    threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.shutdown()
