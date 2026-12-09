// PhotoWallShell.exe —— PhotoWall 的新外壳（替换 app/desktop_app.py 的 pywebview 方案）
//
// 结构（一次验证定下来的）：
//   窗口 W = 主窗口，D3D11 + CreateSwapChainForHwnd + R10G10B10A2 flip 交换链，
//            libmpv 直接渲染进自建 10bit 纹理，再按容器矩形拷进后备缓冲 —— 视频始终 10bit 管道。
//   窗口 P = W 的 owned 弹出窗，WS_EX_NOREDIRECTIONBITMAP + DirectComposition + WebView2
//            CompositionController，承载真正的 tag_gallery.html。
//            P 盖在 W 上面，页面在视频容器处透明 -> 露出下面的视频，其余由页面自己画。
//            因为是页面本身在上层，HTML 的任何浮层（控制栏、字幕菜单、toast）都天然压在视频上。
//   8899   = 本进程监听，顶替 transcode_helper.exe 的位置：tag_server.py 的 /mpv* 全部打到这里。
//
// 编译：
//   csc /nologo /platform:x64 /target:winexe /r:System.Drawing.dll /r:System.Core.dll ^
//       "/r:<repo>\build\wv2probe\lib\net462\Microsoft.Web.WebView2.Core.dll" ^
//       /out:<repo>\build\tb\PhotoWallShell.exe <repo>\tools\photo_shell.cs

using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Net;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using Microsoft.Web.WebView2.Core;

// 版本资源：csc 会据此生成 exe 的「属性 → 详细信息」，图标用 /win32icon 单独给。
// 数字跟 app/tag_server.py 的 VERSION 走（1.2.0），改版本时两处一起改。
[assembly: System.Reflection.AssemblyTitle("照片墙 · 标签管理")]
[assembly: System.Reflection.AssemblyProduct("PhotoWall")]
[assembly: System.Reflection.AssemblyCompany("PhotoWall")]
[assembly: System.Reflection.AssemblyDescription("PhotoWall 照片墙（libmpv + D3D11 自建交换链 + WebView2 合成外壳）")]
[assembly: System.Reflection.AssemblyVersion("1.2.0.0")]
[assembly: System.Reflection.AssemblyFileVersion("1.2.0.0")]

static class Shell
{
    const string MPV = "libmpv-2.dll";

    // ---------------- libmpv ----------------
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern IntPtr mpv_create();
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern int mpv_initialize(IntPtr ctx);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern int mpv_set_option_string(IntPtr ctx, IntPtr k, IntPtr v);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern int mpv_command(IntPtr ctx, IntPtr args);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern IntPtr mpv_wait_event(IntPtr ctx, double t);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern IntPtr mpv_get_property_string(IntPtr ctx, IntPtr n);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern void mpv_free(IntPtr p);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern int mpv_render_context_create(out IntPtr r, IntPtr ctx, IntPtr prm);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern int mpv_render_context_render(IntPtr r, IntPtr prm);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern ulong mpv_render_context_update(IntPtr r);

    [StructLayout(LayoutKind.Sequential)] struct RenderParam { public int type; public IntPtr data; }

    // ---------------- d3d / dxgi / dcomp ----------------
    [DllImport("d3d11.dll")] static extern int D3D11CreateDevice(IntPtr a, int dt, IntPtr sw, uint f,
        int[] fls, uint n, uint sdk, out IntPtr dev, out int fl, out IntPtr ctx);
    [DllImport("dxgi.dll")] static extern int CreateDXGIFactory1(ref Guid riid, out IntPtr factory);
    [DllImport("dcomp.dll")] static extern int DCompositionCreateDevice(IntPtr dxgiDev, ref Guid iid, out IntPtr dcomp);
    [DllImport("d3d11.dll")] static extern int GetDeviceRemovedReason(IntPtr dev);

    [StructLayout(LayoutKind.Sequential)] struct SampleDesc { public uint Count; public int Quality; }
    [StructLayout(LayoutKind.Sequential)]
    struct Tex2DDesc
    {
        public uint Width, Height, MipLevels, ArraySize, Format;
        public SampleDesc Sample;
        public uint Usage, BindFlags, CPUAccessFlags, MiscFlags;
    }
    [StructLayout(LayoutKind.Sequential)]
    struct SwapChainDesc1
    {
        public uint Width, Height, Format;
        public int Stereo;
        public SampleDesc Sample;
        public uint BufferUsage, BufferCount, Scaling, SwapEffect, AlphaMode, Flags;
    }
    [StructLayout(LayoutKind.Sequential)] struct RECT { public int left, top, right, bottom; }
    [StructLayout(LayoutKind.Sequential)] struct POINT { public int x, y; }
    [StructLayout(LayoutKind.Sequential)] struct SIZE { public int cx, cy; }
    [StructLayout(LayoutKind.Sequential)]
    struct BITMAPINFOHEADER
    {
        public uint biSize; public int biWidth, biHeight;
        public ushort biPlanes, biBitCount;
        public uint biCompression, biSizeImage;
        public int biXPelsPerMeter, biYPelsPerMeter;
        public uint biClrUsed, biClrImportant;
    }
    [StructLayout(LayoutKind.Sequential)]
    struct BITMAPINFO { public BITMAPINFOHEADER bmiHeader; public uint bmiColors; }
    // UpdateLayeredWindow 的混合参数（Pack=1，与 Windows 结构体一致）
    [StructLayout(LayoutKind.Sequential, Pack = 1)]
    struct BLENDFUNCTION { public byte BlendOp, BlendFlags, SourceConstantAlpha, AlphaFormat; }
    [StructLayout(LayoutKind.Sequential)]
    struct MSG { public IntPtr hwnd; public uint message; public IntPtr wParam, lParam; public uint time; public POINT pt; public uint lPrivate; }
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    struct WNDCLASSEX
    {
        public uint cbSize, style;
        public IntPtr lpfnWndProc;
        public int cbClsExtra, cbWndExtra;
        public IntPtr hInstance, hIcon, hCursor, hbrBackground;
        public string lpszMenuName, lpszClassName;
        public IntPtr hIconSm;
    }

    delegate IntPtr WndProc_t(IntPtr h, uint m, IntPtr w, IntPtr l);
    delegate int QueryIface_t(IntPtr self, ref Guid iid, out IntPtr p);
    delegate int CreateTex2D_t(IntPtr self, ref Tex2DDesc d, IntPtr init, out IntPtr tex);
    delegate void CopySub_t(IntPtr self, IntPtr dst, uint dstSub, int dx, int dy, int dz, IntPtr src, uint srcSub, IntPtr box);
    delegate void Release_t(IntPtr self);
    delegate int CreateSwapChainForHwnd_t(IntPtr self, IntPtr dev, IntPtr hwnd, ref SwapChainDesc1 d, IntPtr fs, IntPtr restrict, out IntPtr sc);
    delegate int Present_t(IntPtr self, uint sync, uint flags);
    delegate int GetBuffer_t(IntPtr self, uint index, ref Guid iid, out IntPtr surface);
    delegate int CreateRTV_t(IntPtr self, IntPtr res, IntPtr desc, out IntPtr rtv);
    delegate void ClearRTV_t(IntPtr self, IntPtr rtv, float[] rgba);
    delegate int ResizeBuffers_t(IntPtr self, uint count, uint w, uint h, uint fmt, uint flags);
    [StructLayout(LayoutKind.Sequential)] struct MappedSub { public IntPtr pData; public uint RowPitch, DepthPitch; }
    delegate int Map_t(IntPtr self, IntPtr res, uint sub, int maptype, uint mapflags, out MappedSub m);
    delegate void Unmap_t(IntPtr self, IntPtr res, uint sub);
    delegate void CopyRes_t(IntPtr self, IntPtr dst, IntPtr src);
    delegate int DcCreateTargetForHwnd_t(IntPtr self, IntPtr hwnd, int topmost, out IntPtr target);
    delegate int DcCreateVisual_t(IntPtr self, out IntPtr visual);
    delegate int Commit_t(IntPtr self);
    delegate int SetRoot_t(IntPtr self, IntPtr visual);
    delegate int AddVisual_t(IntPtr self, IntPtr visual, int insertAbove, IntPtr reference);
    delegate int RemoveVisual_t(IntPtr self, IntPtr visual);

    static readonly Guid IID_IDXGIFactory2 = new Guid("50c83a1c-e072-4c48-87b0-3630fa36a6d0");
    static readonly Guid IID_ID3D11Texture2D = new Guid("6f15aaf2-d208-4e89-9ab4-489535d34f9c");
    static readonly Guid IID_IDXGIDevice = new Guid("54ec77fa-1377-44e6-8c32-88fd5f44c84c");
    static readonly Guid IID_IDCompositionDevice = new Guid("c37ea93a-e7aa-450d-b16f-9746cb0407f3");

    const uint FMT_R10G10B10A2 = 24;

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    struct STARTUPINFO { public int cb; public string lpReserved, lpDesktop, lpTitle; public int dwX, dwY, dwXSize, dwYSize, dwXCountChars, dwYCountChars, dwFillAttribute, dwFlags; public short wShowWindow, cbReserved2; public IntPtr lpReserved2, hStdInput, hStdOutput, hStdError; }
    [StructLayout(LayoutKind.Sequential)]
    struct PROCESS_INFORMATION { public IntPtr hProcess, hThread; public int dwProcessId, dwThreadId; }
    [StructLayout(LayoutKind.Sequential)]
    struct SECURITY_ATTRIBUTES { public int nLength; public IntPtr lpSecurityDescriptor; public bool bInheritHandle; }

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool CreatePipe(out IntPtr rd, out IntPtr wr, ref SECURITY_ATTRIBUTES sa, int size);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool SetHandleInformation(IntPtr h, int mask, int flags);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool CreateProcessW(string app, string cmd, IntPtr pa, IntPtr ta, bool inherit,
        uint flags, IntPtr env, string dir, ref STARTUPINFO si, out PROCESS_INFORMATION pi);
    [DllImport("kernel32.dll")] static extern bool ReadFile(IntPtr h, byte[] buf, int n, out int read, IntPtr ov);
    [DllImport("kernel32.dll")] static extern bool TerminateProcess(IntPtr h, uint code);
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr h);

    // ---- Job Object：外壳一死，它拉起的 python 服务必须跟着死 ----
    // 否则强关/崩溃会留下占着 8765 的孤儿进程，下一次启动就"打不开"（实测已踩）。
    [StructLayout(LayoutKind.Sequential)]
    struct IO_COUNTERS
    {
        public ulong ReadOperationCount, WriteOperationCount, OtherOperationCount;
        public ulong ReadTransferCount, WriteTransferCount, OtherTransferCount;
    }
    [StructLayout(LayoutKind.Sequential)]
    struct JOBOBJECT_BASIC_LIMIT_INFORMATION
    {
        public long PerProcessUserTimeLimit, PerJobUserTimeLimit;
        public uint LimitFlags;
        public UIntPtr MinimumWorkingSetSize, MaximumWorkingSetSize;
        public uint ActiveProcessLimit;
        public UIntPtr Affinity;
        public uint PriorityClass, SchedulingClass;
    }
    [StructLayout(LayoutKind.Sequential)]
    struct JOBOBJECT_EXTENDED_LIMIT_INFORMATION
    {
        public JOBOBJECT_BASIC_LIMIT_INFORMATION BasicLimitInformation;
        public IO_COUNTERS IoInfo;
        public UIntPtr ProcessMemoryLimit, JobMemoryLimit;
        public UIntPtr PeakProcessMemoryUsed, PeakJobMemoryUsed;
    }
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern IntPtr CreateJobObjectW(IntPtr sa, string name);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool SetInformationJobObject(IntPtr job, int cls, IntPtr info, uint len);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool AssignProcessToJobObject(IntPtr job, IntPtr proc);
    static IntPtr jobKill = IntPtr.Zero;   // 故意不关闭：句柄关闭才触发全组终止

    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern ushort RegisterClassExW(ref WNDCLASSEX c);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    static extern IntPtr CreateWindowExW(int ex, string cls, string name, int style, int x, int y, int w, int h,
        IntPtr parent, IntPtr menu, IntPtr inst, IntPtr prm);
    [DllImport("user32.dll")] static extern IntPtr DefWindowProcW(IntPtr h, uint m, IntPtr w, IntPtr l);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern IntPtr LoadCursorW(IntPtr inst, IntPtr name);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode)] static extern IntPtr GetModuleHandleW(string n);
    [DllImport("user32.dll")] static extern bool ShowWindow(IntPtr h, int c);
    // 标题栏（系统非客户区）配色：Win11 起可以逐窗指定，否则会跟着系统深色模式变灰
    [DllImport("dwmapi.dll")] static extern int DwmSetWindowAttribute(IntPtr hwnd, int attr, ref int val, int size);
    [DllImport("user32.dll")] static extern bool SetForegroundWindow(IntPtr h);
    [DllImport("user32.dll")] static extern bool GetCursorPos(out POINT p);
    [DllImport("user32.dll")] static extern short GetAsyncKeyState(int vk);
    [DllImport("user32.dll")] static extern IntPtr SetCapture(IntPtr h);
    [DllImport("user32.dll")] static extern bool ReleaseCapture();
    [DllImport("user32.dll")] static extern bool UpdateWindow(IntPtr h);
    [DllImport("user32.dll")] static extern bool InvalidateRect(IntPtr h, IntPtr r, bool erase);
    [DllImport("gdi32.dll")] static extern IntPtr CreateSolidBrush(uint cr);
    [DllImport("user32.dll")] static extern bool PeekMessageW(out MSG m, IntPtr h, uint a, uint b, uint r);
    [DllImport("user32.dll")] static extern bool TranslateMessage(ref MSG m);
    [DllImport("user32.dll")] static extern IntPtr DispatchMessageW(ref MSG m);
    [DllImport("user32.dll")] static extern bool IsWindow(IntPtr h);
    [DllImport("user32.dll")] static extern bool GetClientRect(IntPtr h, out RECT r);
    [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr h, out RECT r);
    [DllImport("user32.dll")] static extern bool AdjustWindowRectEx(ref RECT r, int style, bool menu, int ex);
    [DllImport("user32.dll")] static extern bool ClientToScreen(IntPtr h, ref POINT p);
    [DllImport("user32.dll")] static extern bool SetWindowPos(IntPtr h, IntPtr after, int x, int y, int cx, int cy, uint flags);
    // 最大化/还原的"快照遮罩"：窗口一步到位的那 200ms 里，WebView2 还在按新尺寸重排，
    // 页面出不了帧就会露出主窗底色。这里先把当时的画面抓成一张图，用分层窗口盖住，
    // 等页面重新出帧再撤掉 —— 用户看到的就是"画面直接铺满"，中间不闪灰也不闪视频。
    [DllImport("user32.dll")] static extern IntPtr GetDC(IntPtr h);
    [DllImport("user32.dll")] static extern int ReleaseDC(IntPtr h, IntPtr dc);
    [DllImport("gdi32.dll")] static extern IntPtr CreateCompatibleDC(IntPtr hdc);
    [DllImport("gdi32.dll")] static extern IntPtr CreateDIBSection(IntPtr hdc, ref BITMAPINFO bmi, uint usage, out IntPtr bits, IntPtr hSection, uint offset);
    [DllImport("gdi32.dll")] static extern bool StretchBlt(IntPtr hdcD, int xD, int yD, int wD, int hD, IntPtr hdcS, int xS, int yS, int wS, int hS, uint rop);
    [DllImport("gdi32.dll")] static extern int SetStretchBltMode(IntPtr hdc, int mode);
    [DllImport("gdi32.dll")] static extern bool SetBrushOrgEx(IntPtr hdc, int x, int y, IntPtr pt);
    [DllImport("gdi32.dll")] static extern bool GdiFlush();
    [DllImport("gdi32.dll")] static extern bool DeleteDC(IntPtr hdc);
    [DllImport("gdi32.dll")] static extern IntPtr SelectObject(IntPtr hdc, IntPtr obj);
    [DllImport("gdi32.dll")] static extern bool DeleteObject(IntPtr obj);
    [DllImport("user32.dll", SetLastError = true)] static extern bool UpdateLayeredWindow(IntPtr h, IntPtr hdcDst, ref POINT pDst, ref SIZE size,
        IntPtr hdcSrc, ref POINT pSrc, int crKey, ref BLENDFUNCTION blend, int flags);
    [DllImport("user32.dll")] static extern bool ValidateRect(IntPtr h, IntPtr r);
    // 拖动时把主窗和页面窗放进同一批 DeferWindowPos 里一次提交：
    // 分两次 SetWindowPos 会有一帧的时间差，页面窗（视频就画在它上面）滞后一格，
    // 画面相对窗口偏移半格，上下快拖时就会看见多出来的黑边。
    [DllImport("user32.dll")] static extern IntPtr BeginDeferWindowPos(int n);
    [DllImport("user32.dll")] static extern IntPtr DeferWindowPos(IntPtr hdwp, IntPtr h, IntPtr after, int x, int y, int cx, int cy, uint flags);
    [DllImport("user32.dll")] static extern bool EndDeferWindowPos(IntPtr hdwp);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern bool SetWindowTextW(IntPtr h, string s);
    [DllImport("user32.dll")] static extern bool SetWindowLongPtrW(IntPtr h, int idx, IntPtr val);
    [DllImport("user32.dll", EntryPoint = "GetWindowLongPtrW")] static extern IntPtr GetWindowLongPtrW(IntPtr h, int idx);
    [DllImport("user32.dll")] static extern bool GetMonitorInfoW(IntPtr mon, ref MONITORINFO mi);
    [DllImport("user32.dll")] static extern IntPtr MonitorFromWindow(IntPtr h, uint flags);
    [DllImport("user32.dll")] static extern bool PostMessageW(IntPtr h, uint m, IntPtr w, IntPtr l);
    [DllImport("user32.dll")] static extern IntPtr GetForegroundWindow();
    // 自绘最大化/还原动画用：自己插值窗口矩形，主窗与页面层同一批 DeferWindowPos 提交，
    // 不再依赖 DWM 的"给主窗播快照"过渡（那套会和页面层各走各的，看着像两个窗口）。
    [DllImport("user32.dll")] static extern bool IsZoomed(IntPtr h);
    [DllImport("user32.dll")] static extern bool IsIconic(IntPtr h);
    [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr h);
    [DllImport("user32.dll")] static extern uint GetDpiForWindow(IntPtr h);
    [DllImport("user32.dll")] static extern int GetSystemMetricsForDpi(int idx, uint dpi);
    [DllImport("user32.dll")] static extern bool GetWindowPlacement(IntPtr h, ref WINDOWPLACEMENT wp);
    [DllImport("user32.dll")] static extern bool SetWindowPlacement(IntPtr h, ref WINDOWPLACEMENT wp);

    [StructLayout(LayoutKind.Sequential)]
    struct WINDOWPLACEMENT
    {
        public int length, flags, showCmd;
        public POINT ptMinPosition, ptMaxPosition;
        public RECT rcNormalPosition;
    }
    static IntPtr lastFg = IntPtr.Zero;
    [DllImport("ole32.dll")] static extern int CoInitializeEx(IntPtr p, int flags);

    [StructLayout(LayoutKind.Sequential)]
    struct MONITORINFO { public int cbSize; public RECT rcMonitor, rcWork; public int dwFlags; }

    const int WM_SIZE = 0x0005, WM_MOVE = 0x0003, WM_DESTROY = 0x0002, WM_CLOSE = 0x0010, WM_DPICHANGED = 0x02E0;
    const int GWLP_HWNDPARENT = -8;

    // ---------------- 全局状态 ----------------
    static IntPtr hwndW, hwndP;
    static int cw, ch;
    static bool pHidden = false;   // 最小化时页面窗被我们收起（它是独立 owned 窗，系统不会替它隐藏）
    /* 自绘最大化/最小化/还原动画开关。
       早先那一版是把 W 和 P 每帧 DeferWindowPos 一起搬，中间态会"黑块 → 半屏 → 白屏"：
       主窗是 flip-model 交换链（GDI 画不上去），页面是 NOREDIRECTION 的 DComp 窗，
       两条路都不可能在动画中途稳定出内容。
       现在的做法是"快照层"：动画一开始抓一张整窗像素，盖一个置顶 popup，
       每帧把这张图 StretchBlt 到插值矩形；真实窗口在动画结束时一步到位。
       系统自己的最大化/最小化动画缩放的就是一张位图，所以观感同源，
       而中间态不可能黑/白 —— 演的从来都是抓到的真实像素。 */
    static readonly bool SELF_ANIM = true;
    static bool quit = false;
    static WndProc_t procKeepAlive;
    static CoreWebView2CompositionController web;
    static string appDir, url, injectCss = "", injectJs = "";
    static string ver = "";   // 从 tag_server.py 的 VERSION 读，写进窗口标题
    static volatile bool navDone = false;
    static double autoClose = 1e9;

    // 诊断日志开关：设 PW_DEBUG=1 才输出按键/逐帧 resize/焦点变化等高频信息。
    static readonly bool DEBUG_LOG = Environment.GetEnvironmentVariable("PW_DEBUG") == "1";
    static void Dbg(string fmt, params object[] a) { if (DEBUG_LOG) Console.WriteLine(fmt, a); }
    static void Alog(string fmt, params object[] a)
    {
        if (Environment.GetEnvironmentVariable("PW_ANIMLOG") != "1") return;   // 排障用，默认零开销
        try
        {
            System.IO.File.AppendAllText(System.IO.Path.Combine(System.IO.Path.GetTempPath(), "pw_anim.log"),
                DateTime.Now.ToString("HH:mm:ss.fff ") + string.Format(fmt, a) + "\r\n");
        }
        catch (Exception) { }
    }

    // /shell/* 只给同目录的启动器调用，用一次性 token 挡住本机其它进程的误触。
    static string shellToken = "";

    // 拖动改尺寸时不要把每一次 1px 变化都丢给 ResizeBuffers（日志里一拖就是几十行）。
    // 拖完或隔 100ms 再统一改一次，页面层仍逐帧跟手。
    static bool resizePending = false;
    static int lastResizeTick = 0;
    // 最小化/最大化有 DWM 缩放动画：WebView2 的合成面会在动画中短暂掉成白板，
    // 混到主窗交换链的黑底上就是「白屏 + 右边黑边」。动画开始和结束各补一次强制重绘。
    static int lastSizeType = -1;
    static int repaintAt = 0;

    // 视频容器矩形（物理像素，相对客户区）
    static int vx, vy, vw, vh;
    static volatile bool videoActive = false;
    static volatile int fsRequest = 0;      // 1=进全屏 -1=退全屏
    static volatile int fsRequest2 = 0;     // 调试：伪全屏（只改尺寸）
    static int fsMode2 = 0;                 // 0=不动样式/不置顶  1=+TOPMOST
    static bool fsOn = false;
    static int lastCommitHr = 0, presentErrCount = 0, frameCount = 0;
    static IntPtr dcompG = IntPtr.Zero;
    static IntPtr rootVisV = IntPtr.Zero, webVisV = IntPtr.Zero;
    static RECT saveRect; static int saveStyle; static bool saveSaved;

    // d3d
    static IntPtr dev, devCtx, factory, sc, texRT, fboPtr, fboParams;
    static IntPtr lastBuf = IntPtr.Zero, backRtv = IntPtr.Zero;
    static int needCommitUntil = 0;
    static bool commitAlways = false;
    static int lastSyncW = -1, lastSyncH = -1;
    static int nudgePhase = 0, nudgeAt = 0;
    static int rpSize;
    static bool texDirty = true;
    static int texW, texH;

    // mpv
    static IntPtr mpv, rctx;
    static string curSrc = null;
    static int wantVolume = 100;

    static IntPtr Slot(IntPtr o, int i) { return Marshal.ReadIntPtr(Marshal.ReadIntPtr(o), i * IntPtr.Size); }
    static T Fn<T>(IntPtr o, int i) where T : class { return (T)(object)Marshal.GetDelegateForFunctionPointer(Slot(o, i), typeof(T)); }
    static IntPtr StrPtr(string s)
    {
        byte[] b = Encoding.UTF8.GetBytes(s);
        IntPtr p = Marshal.AllocHGlobal(b.Length + 1);
        Marshal.Copy(b, 0, p, b.Length);
        Marshal.WriteByte(p, b.Length, 0);
        return p;
    }
    static int RunMpv(params string[] parts)
    {
        if (mpv == IntPtr.Zero) return -1;
        IntPtr[] arr = new IntPtr[parts.Length + 1];
        for (int i = 0; i < parts.Length; i++) arr[i] = StrPtr(parts[i]);
        GCHandle g = GCHandle.Alloc(arr, GCHandleType.Pinned);
        int r = mpv_command(mpv, g.AddrOfPinnedObject());
        g.Free();
        for (int i = 0; i < parts.Length; i++) Marshal.FreeHGlobal(arr[i]);
        return r;
    }
    static string Prop(string n)
    {
        if (mpv == IntPtr.Zero) return null;
        IntPtr np = StrPtr(n);
        IntPtr p = mpv_get_property_string(mpv, np);
        Marshal.FreeHGlobal(np);
        if (p == IntPtr.Zero) return null;
        string s = Marshal.PtrToStringAnsi(p);
        mpv_free(p);
        return s;
    }
    static double PropD(string n, double dflt)
    {
        string s = Prop(n);
        double v;
        if (s != null && double.TryParse(s, System.Globalization.NumberStyles.Float,
                System.Globalization.CultureInfo.InvariantCulture, out v)) return v;
        return dflt;
    }

    // ---------------- 窗口 ----------------
    static IntPtr WndProc(IntPtr h, uint m, IntPtr w, IntPtr l)
    {
        try
        {
            return WndProcCore(h, m, w, l);
        }
        catch (Exception ex)
        {
            // 窗口过程里抛出去的异常会被系统判成致命（0xC000041D），整个进程直接消失，
            // 所以这里必须兜住：宁可少一次重绘，也不能让程序凭空没了。
            Console.WriteLine("wndproc err m=0x{0:X} {1}: {2}", m, ex.GetType().Name, ex.Message);
            return IntPtr.Zero;
        }
    }

    static IntPtr WndProcCore(IntPtr h, uint m, IntPtr w, IntPtr l)
    {
        if (h == hwndW)
        {
            switch (m)
            {
                case 0x000F: // WM_PAINT：动画期间主窗显示页面快照（DWM 缩放的就是这块）
                    if (animSnap != null) return AnimSnapPaint();
                    break;
                case WM_SIZE:
                    {
                        // 最小化：页面窗 P 是独立 owned 窗，系统不会替它隐藏；不显式收起的话
                        // 最小化之后页面还留在桌面上，从任务栏恢复时就能同时看到"两个窗口"。
                        // 还原时再放出来，后面的 SyncOverlay 负责摆回客户区。
                        int stSize = unchecked((int)w.ToInt64()) & 0xFFFF;
                        if (stSize == 1)
                        {
                            if (hwndP != IntPtr.Zero && !pHidden) { ShowWindow(hwndP, 0 /*SW_HIDE*/); pHidden = true; }
                        }
                        else if (hwndP != IntPtr.Zero)
                        {
                            /* 无条件放出来，不能只看 pHidden：
                               主窗最小化时系统也会连带隐藏 owned 窗，这时我们的 pHidden 还是 false，
                               恢复时按标志判断就会跳过 ShowWindow —— 页面窗一直藏着，整窗是主窗底色（白）。
                               这正是"最小化再恢复后窗口空白/不完整"的来源。 */
                            ShowWindow(hwndP, 8 /*SW_SHOWNA*/);
                            pHidden = false;
                            needCommitUntil = Environment.TickCount + 800;
                        }
                        // 自绘最大化/还原动画期间：只更新客户区尺寸并摆页面窗，
                        // 不重排页面、不动交换链（每帧重排/ResizeBuffers 就是卡顿来源）。
                        if (animOn)
                        {
                            if ((unchecked((int)w.ToInt64()) & 0xFFFF) == 1) animOn = false;  // 动画中被最小化，直接收手
                            else
                            {
                                RECT r0; GetClientRect(hwndW, out r0);
                                cw = r0.right; ch = r0.bottom;
                                MoveOverlayOnly();
                                return IntPtr.Zero;
                            }
                        }
                        // wParam: 0=RESTORE 1=MINIMIZE 2=MAXIMIZE。
                        // 只有「最大化」和「从最小/最大还原」才是会触发 DWM 缩放动画的路径；
                        // 拖边调整大小的 SIZE_RESTORED 不走这里，免得每帧抖 Bounds。
                        int sizeType = unchecked((int)w.ToInt64()) & 0xFFFF;
                        bool animMax = sizeType == 2;
                        bool animRestore = sizeType == 0 && (lastSizeType == 1 || lastSizeType == 2);
                        lastSizeType = sizeType;
                        RECT cr; GetClientRect(hwndW, out cr);
                        int nw = cr.right, nh = cr.bottom;
                        if (nw != cw || nh != ch)
                        {
                            cw = nw; ch = nh;
                            // 拖动边框时 WM_SIZE 每个像素都来一次，ResizeBuffers 不能跟着跑；
                            // 先记下来，主循环里节流到 100ms 一次，松手后再补最后一次。
                            if (Environment.TickCount - lastResizeTick < 100 || resizeActive)
                            {
                                resizePending = true;
                            }
                            else
                            {
                                lastResizeTick = Environment.TickCount;
                                RecreateSwapChain();
                            }
                            SyncOverlay();
                            if (animMax || animRestore)
                            {
                                ForceWebRepaint(animMax ? "maximize" : "restore");
                                repaintAt = Environment.TickCount + 380;  // 动画尾巴再补一次
                            }
                        }
                        return IntPtr.Zero;
                    }
                case 0x0100: // WM_KEYDOWN：全屏视频焦点常在 mpv 原生面板，页面收不到 Esc，外壳兜底
                    if (unchecked((int)w.ToInt64()) == 0x1B /*VK_ESCAPE*/ && fsOn) ShellEscFullscreen();
                    break;
                case WM_MOVE:
                    // 纯拖动（尺寸没变）时不要每帧跑整套 SyncOverlay：里面会重设
                    // web.Bounds 并拉长 commit 窗口，WebView2 每帧重排一次，肉眼就是
                    // "拖动时整个界面闪"。P 是 W 的 owned window，位置本来就会跟着走，
                    // 这里只做一次轻量的同尺寸定位兜底。
                    if (dragActive && cw == lastSyncW && ch == lastSyncH)
                    {
                        MoveOverlayOnly();
                        return IntPtr.Zero;
                    }
                    raiseFrames = 2;   // 跟手时把页面层压回主窗之上
                    SyncOverlay();
                    return IntPtr.Zero;
                case 0x00A1: // WM_NCLBUTTONDOWN
                    // 不用系统的模态拖动（DefWindowProc 那套）：模态循环期间 DWM 走 live-drag，
                    // 会把 NOREDIRECTIONBITMAP 的页面窗整层丢出合成，屏幕上只剩主窗自己的
                    // 白底 —— 就是"一拖动就整个界面变白"。改成自己搬窗口（见 PumpDrag），
                    // 每帧都走 WM_MOVE → SyncOverlay，页面层跟着一起动，不掉层。
                    if (unchecked((int)w.ToInt64()) == 2 /*HTCAPTION*/ &&
                        (GetWindowLongPtrW(hwndW, -16).ToInt64() & 0x01000000) == 0 /*未最大化*/)
                    {
                        POINT cp; GetCursorPos(out cp);
                        RECT wr; GetWindowRect(hwndW, out wr);
                        dragOffX = cp.x - wr.left; dragOffY = cp.y - wr.top;
                        dragActive = true;
                        dragHits++;
                        SetForegroundWindow(hwndW);
                        SetCapture(hwndW);
                        return IntPtr.Zero;
                    }
                    // 边框/角同理：系统模态 resize 一样会把页面层丢掉，且回来时不一定自动补回
                    if (unchecked((int)w.ToInt64()) >= 10 && unchecked((int)w.ToInt64()) <= 17)
                    {
                        POINT cp; GetCursorPos(out cp);
                        RECT wr; GetWindowRect(hwndW, out wr);
                        resizeEdge = unchecked((int)w.ToInt64());
                        resizeStart = wr; resizeStartPt = cp;
                        resizeActive = true;
                        SetForegroundWindow(hwndW);
                        SetCapture(hwndW);
                        return IntPtr.Zero;
                    }
                    break;
                case 0x0232: // WM_EXITSIZEMOVE：万一还有别的路径进了系统循环，出来时强制把页面层补回
                    if (hwndP != IntPtr.Zero) ShowWindow(hwndP, 8 /*SW_SHOWNA*/);
                    raiseFrames = 24;
                    if (resizePending) { resizePending = false; lastResizeTick = Environment.TickCount; RecreateSwapChain(); }
                    SyncOverlay();
                    return IntPtr.Zero;
                case 0x0112: // WM_SYSCOMMAND：最大化/还原/最小化全部走自绘动画
                    {
                        int sc = unchecked((int)w.ToInt64()) & 0xFFF0;
                        if (SELF_ANIM && !dragActive && !resizeActive && !fsOn)
                        {
                            if (sc == 0xF030 /*SC_MAXIMIZE*/ || sc == 0xF120 /*SC_RESTORE*/)
                            {
                                bool toMax = sc == 0xF030;
                                // 状态真的会变才动，避免"已最大化又点最大化"这种空转
                                if (toMax != IsZoomed(hwndW)) { StartMaxAnim(toMax); return IntPtr.Zero; }
                            }
                            else if (sc == 0xF020 /*SC_MINIMIZE*/)
                            {
                                if (!IsIconic(hwndW)) { StartMinAnim(); return IntPtr.Zero; }
                            }
                        }
                        /* 动画交回系统（要动画，就不能再像之前那样把过渡全禁掉）。
                           代价是 DWM 的缩放只作用于主窗 W：动画那几帧页面层 P 还在旧尺寸，
                           右/下会露出主窗底色 —— 这是 Composition 架构的硬限制，
                           GDI 画不到 W 的合成面上，遮不住。留给后续用自绘动画 + 预排版解决。 */
                        break;
                    }
                case WM_CLOSE:
                    quit = true;
                    return IntPtr.Zero;
                case WM_DESTROY:
                    quit = true;
                    return IntPtr.Zero;
            }
        }
        else if (h == hwndSnap && m == 0x0014 /*WM_ERASEBKGND*/)
        {
            return (IntPtr)1;   // 快照层自己画，别让类画刷先擦一遍（闪白）
        }
        else if (h == hwndSnap && m == 0x000F /*WM_PAINT*/)
        {
            return SnapPaint(h);
        }
        else if (h == hwndP && m == 0x0006 /*WM_ACTIVATE*/ && ((int)w & 0xFFFF) != 0)
        {
            // Composition 模式下 WebView2 不会自己去要键盘焦点：窗口一被激活就主动 MoveFocus，
            // 否则空格/方向键/Esc 这些页面快捷键全部失效（实测：不调时 document 收不到 keydown）。
            // 只在"激活"这一刻做，不挂在每次点击上 —— 否则会把用户刚点进输入框的焦点顶掉。
            PostUI(delegate ()
            {
                try { web.MoveFocus(CoreWebView2MoveFocusReason.Programmatic); }
                catch (Exception ex) { Console.WriteLine("movefocus err {0}", ex.Message); }
            });
        }
        else if (h == hwndP && (m == 0x0100 || m == 0x0101 || m == 0x0102))
        {
            // 诊断：看 P 窗有没有收到键盘消息（Composition 模式下 WebView2 不自己取）
            Dbg("pkey m=0x{0:X} vk={1}", m, (int)w);
            if (m == 0x0100 && unchecked((int)w.ToInt64()) == 0x1B /*VK_ESCAPE*/ && fsOn) ShellEscFullscreen();
        }
        else if (h == hwndP)
        {
            SendMouse(h, m, w, l);
        }
        return DefWindowProcW(h, m, w, l);
    }

    static void PumpMessages()
    {
        MSG m;
        while (PeekMessageW(out m, IntPtr.Zero, 0, 0, 1))
        {
            TranslateMessage(ref m);
            DispatchMessageW(ref m);
        }
        DrainUI();
    }

    // ---- 自己搬窗口（替代系统模态拖动）----
    // 起因：拖标题栏时整片白。P 的位置是对的（实测拖动中 page 与 W 客户区严格同步），
    // 是 DWM 在系统模态拖动期间不合成 NOREDIRECTIONBITMAP 子窗，页面层直接消失。
    // 自己搬就没有模态循环：SetWindowPos(W) → WM_MOVE → SyncOverlay 每帧跟一次。
    static bool dragActive = false;
    static int dragOffX = 0, dragOffY = 0;
    static int dragHits = 0;      // 诊断：收到几次 HTCAPTION 按下（/shell/dragstat）
    // 边角改尺寸同样不能走系统模态循环（一样会掉页面层），自己算新矩形。
    static bool resizeActive = false;
    static int resizeEdge = 0;
    static RECT resizeStart; static POINT resizeStartPt;
    static void PumpDrag()
    {
        if (dragActive)
        {
            bool lbtn = (GetAsyncKeyState(0x01) & 0x8000) != 0;   // VK_LBUTTON
            bool esc = (GetAsyncKeyState(0x1B) & 0x8000) != 0;    // VK_ESCAPE
            if (!lbtn || esc) { dragActive = false; ReleaseCapture(); EndManualMove(); return; }
            POINT cp; if (!GetCursorPos(out cp)) return;
            int nx = cp.x - dragOffX, ny = cp.y - dragOffY;
            // 主窗和页面窗同一批提交：页面窗里画着视频，晚一格就是"拖动时露黑边"。
            RECT wr; GetWindowRect(hwndW, out wr);
            POINT c0; c0.x = 0; c0.y = 0; ClientToScreen(hwndW, ref c0);
            int cdx = c0.x - wr.left, cdy = c0.y - wr.top;
            IntPtr hd = BeginDeferWindowPos(hwndP != IntPtr.Zero ? 2 : 1);
            bool moved = false;
            if (hd != IntPtr.Zero)
            {
                hd = DeferWindowPos(hd, hwndW, IntPtr.Zero, nx, ny, 0, 0,
                    0x0001 /*NOSIZE*/ | 0x0004 /*NOZORDER*/ | 0x0010 /*NOACTIVATE*/);
                if (hd != IntPtr.Zero && hwndP != IntPtr.Zero && cw > 0 && ch > 0)
                    hd = DeferWindowPos(hd, hwndP, IntPtr.Zero, nx + cdx, ny + cdy, cw, ch,
                        0x0004 /*NOZORDER*/ | 0x0010 /*NOACTIVATE*/);
                if (hd != IntPtr.Zero) moved = EndDeferWindowPos(hd);
            }
            if (!moved)
                SetWindowPos(hwndW, IntPtr.Zero, nx, ny, 0, 0,
                    0x0001 /*NOSIZE*/ | 0x0004 /*NOZORDER*/ | 0x0010 /*NOACTIVATE*/);
            return;
        }
        if (resizeActive)
        {
            bool lbtn = (GetAsyncKeyState(0x01) & 0x8000) != 0;
            bool esc = (GetAsyncKeyState(0x1B) & 0x8000) != 0;
            if (!lbtn || esc) { resizeActive = false; ReleaseCapture(); EndManualMove(); return; }
            POINT cp; if (!GetCursorPos(out cp)) return;
            int dx = cp.x - resizeStartPt.x, dy = cp.y - resizeStartPt.y;
            int l = resizeStart.left, t = resizeStart.top, r = resizeStart.right, b = resizeStart.bottom;
            switch (resizeEdge)
            {
                case 10: l += dx; break;                       // HTLEFT
                case 11: r += dx; break;                       // HTRIGHT
                case 12: t += dy; break;                       // HTTOP
                case 13: l += dx; t += dy; break;              // HTTOPLEFT
                case 14: r += dx; t += dy; break;              // HTTOPRIGHT
                case 15: b += dy; break;                       // HTBOTTOM
                case 16: l += dx; b += dy; break;              // HTBOTTOMLEFT
                case 17: r += dx; b += dy; break;              // HTBOTTOMRIGHT
            }
            if (r - l < 640) { if (resizeEdge == 10 || resizeEdge == 13 || resizeEdge == 16) l = r - 640; else r = l + 640; }
            if (b - t < 480) { if (resizeEdge == 12 || resizeEdge == 13 || resizeEdge == 14) t = b - 480; else b = t + 480; }
            SetWindowPos(hwndW, IntPtr.Zero, l, t, r - l, b - t,
                0x0004 /*NOZORDER*/ | 0x0010 /*NOACTIVATE*/);
        }
    }

    // 手动搬/改尺寸松手时收尾：拖动过程中 Bounds 赋值可能被异常吞掉（页面停在中间尺寸），
    // 这里按最终客户区重设一次，并把页面层重新压回主窗之上。
    static void EndManualMove()
    {
        RECT cr; GetClientRect(hwndW, out cr);
        cw = cr.right; ch = cr.bottom;
        if (web != null) { try { web.Bounds = new Rectangle(0, 0, cw, ch); webBoundsStr = cw + "x" + ch; } catch (Exception) { } }
        needCommitUntil = Environment.TickCount + 900;
        raiseFrames = 24;
        SyncOverlay();
    }

    // WebView2 是线程亲和的，HTTP 线程不能直接碰；统一派发到 UI 线程执行
    static readonly object uiLock = new object();
    static readonly Queue<Action> uiQueue = new Queue<Action>();
    static void PostUI(Action a) { lock (uiLock) { uiQueue.Enqueue(a); } }
    static void DrainUI()
    {
        while (true)
        {
            Action a = null;
            lock (uiLock) { if (uiQueue.Count > 0) a = uiQueue.Dequeue(); }
            if (a == null) break;
            try { a(); } catch (Exception ex) { Console.WriteLine("ui task err {0}", ex.Message); }
        }
    }

    // ---- 鼠标转发 ----
    // Composition 模式下 WebView2 不消费窗口消息，鼠标必须宿主显式 SendMouseInput 转发，
    // 否则网页看起来是"画上去的"，但任何元素都点不动（实测：命中在 P，页面毫无反应）。
    static bool trackLeave = false;

    // 滚轮增量在 wParam 的高字里，是"有符号短整数 × 120"。这里必须走 unchecked，
    // 否则 0xFF88xxxx 这类值转 int 会抛 OverflowException（实测每滚一次崩一次）。
    static uint WheelData(int mk)
    {
        // 高字就是 WHEEL_DELTA 的整数倍（一格鼠标滚轮 = 120），直接透传。
        // 之前这里多乘了一次 120，一格滚轮变成 14400/12000，页面就"滚一下跳一屏"。
        // 另外必须按 16 位有符号回写：向上滚是 -120，若直接 (uint) 转换会变成
        // 4294967176，WebView2 当成非法值把整个滚轮丢掉 —— 表现就是"只能往下滚"。
        short d = unchecked((short)(((mk >> 16) & 0xFFFF)));
        return unchecked((uint)(ushort)d);
    }
    [StructLayout(LayoutKind.Sequential)]
    struct TRACKMOUSEEVENT { public int cbSize; public int dwFlags; public IntPtr hwndTrack; public int dwHoverTime; }
    [DllImport("user32.dll")] static extern bool TrackMouseEvent(ref TRACKMOUSEEVENT tme);

    static void SendMouse(IntPtr h, uint m, IntPtr w, IntPtr l)
    {
        if (web == null || !webReady) return;
        // 不能 (int)l 硬转：x64 下 lParam 有时是个指针，> Int32.MaxValue 会抛 OverflowException。
        long lp = l.ToInt64();
        int x, y;
        unchecked
        {
            x = (short)(lp & 0xFFFF);
            y = (short)((lp >> 16) & 0xFFFF);
        }
        int mk = unchecked((int)w.ToInt64());
        int vk = 0;
        if ((mk & 0x0001) != 0) vk |= 1;    // MK_LBUTTON
        if ((mk & 0x0002) != 0) vk |= 2;    // MK_RBUTTON
        if ((mk & 0x0010) != 0) vk |= 16;   // MK_MBUTTON

        int kind = -1;
        uint data = 0;
        // 注意：CoreWebView2MouseEventKind 的值就是 Windows 消息号本身
        //（Move=512=WM_MOUSEMOVE、LeftButtonDown=513=WM_LBUTTONDOWN、Leave=675=WM_MOUSELEAVE），
        // 不是 0..15 的序号 —— 传序号会直接被判成"值不在预期范围内"。
        switch (m)
        {
            case 0x0200: case 0x0201: case 0x0202: case 0x0203:
            case 0x0204: case 0x0205: case 0x0206:
            case 0x0207: case 0x0208: case 0x0209:
            case 0x020B: case 0x020C: case 0x020D:
            case 0x02A3:
                kind = (int)m;
                break;
            case 0x020A:
                kind = 522;   // Wheel
                data = WheelData(mk);
                break;
            case 0x020E:
                kind = 526;   // HorizontalWheel
                data = WheelData(mk);
                break;
        }
        if (kind < 0) return;

        // SendMouseInput 要求坐标落在 WebView2 的 Bounds 内，越界会抛"值不在预期范围内"。
        // 鼠标拖到窗口边缘/外面时 lParam 可能是负数或 >=cw，先夹住。
        if (kind != 675)
        {
            if (x < 0) x = 0; if (y < 0) y = 0;
            if (x > cw - 1) x = cw - 1;
            if (y > ch - 1) y = ch - 1;
            if (x < 0 || y < 0) return;
        }
        else { x = 0; y = 0; }

        if (m == 0x0200 && !trackLeave)
        {
            trackLeave = true;
            try
            {
                var tme = new TRACKMOUSEEVENT();
                tme.cbSize = Marshal.SizeOf(typeof(TRACKMOUSEEVENT));
                tme.dwFlags = 0x00000002;
                tme.hwndTrack = h;
                TrackMouseEvent(ref tme);
            }
            catch (Exception) { }
        }

        try
        {
            web.SendMouseInput((CoreWebView2MouseEventKind)kind,
                               (CoreWebView2MouseEventVirtualKeys)vk,
                               data, new Point(x, y));
        }
        catch (Exception ex)
        {
            if (mouseErrLog++ < 5) Console.WriteLine("mouse err {0}: {1}", ex.GetType().Name, ex.Message);
        }
    }
    static int mouseErrLog = 0;
    static bool webReady = false;

    static void SyncOverlay()
    {
        if (hwndP == IntPtr.Zero) return;
        if (cw <= 0 || ch <= 0) return;   // 最小化/切桌面的 0 尺寸瞬间不摆窗口，否则会把页面窗摆成 0×0
        POINT p; p.x = 0; p.y = 0;
        ClientToScreen(hwndW, ref p);
        // hWndInsertAfter 给 hwndW（不是 HWND_TOP）：把 P 明确插在 W 的正上方。
        // NOREDIRECTIONBITMAP 窗的 DComp 内容会被 DWM 合成到上层，但"窗口本身"的 z 序
        // 并不会跟着上去 —— 不显式插队的话，点击/hit-test 会落到下面的 W 上（实测：
        // 点击后前台是 W，页面收不到 mouse/key）。插在 W 之上才让命中与视觉对上。
        SetWindowPos(hwndP, hwndW, p.x, p.y, cw, ch, 0x0010);
        if (web != null) { try { web.Bounds = new Rectangle(0, 0, cw, ch); } catch (Exception) { } }
        // 尺寸一变，WebView2 会换一张 composition surface 并重设 rootVis 的内容；
        // 但 webVis 挂在我们的 DComp 设备上，它自己提交不了，必须由我们 commit。
        // 只提交一次可能早于它完成换面，所以维持一段时间的提交窗口（见主循环）。
        needCommitUntil = Environment.TickCount + 900;

        // 尺寸变化真正的坑在这里：Windows 会把 P 排到 W 的下面（即使 insert-after 给的
        // 是 owner），于是页面整层被主窗盖住，屏幕上只剩主窗一块 1400×900 的白/黑矩形，
        // 看起来像"页面没重绘"，其实页面一直在正常渲染（实测：把 P 提到最前后立刻恢复）。
        // 做法：提到最前 → 再把"归属 W"钉回去；owner 关系没断，所以最小化时页面窗
        // 会跟着一起消失、切到别的应用也不会飘在最上面。
        // 只在尺寸变化后的一小段帧里持续纠正（换面期间系统会反复改 z 序），不每帧都调。
        if (cw != lastSyncW || ch != lastSyncH) { lastSyncW = cw; lastSyncH = ch; raiseFrames = 24; }
        if (raiseFrames > 0)
        {
            raiseFrames--;
            SetWindowPos(hwndP, IntPtr.Zero /*HWND_TOP*/, p.x, p.y, cw, ch, 0x0010);
            SetWindowLongPtrW(hwndP, -8 /*GWL_HWNDPARENT*/, hwndW);
        }
    }
    static int raiseFrames = 0;

    // 只搬位置、不改 Bounds：拖动跟手用，避免每帧重排页面。
    // z 序仍然要显式插到最前（实测光靠 owner 关系会掉层，整块变白）。
    static void MoveOverlayOnly()
    {
        if (hwndP == IntPtr.Zero || cw <= 0 || ch <= 0) return;
        POINT p; p.x = 0; p.y = 0;
        ClientToScreen(hwndW, ref p);
        SetWindowPos(hwndP, IntPtr.Zero /*HWND_TOP*/, p.x, p.y, cw, ch, 0x0010 /*NOACTIVATE*/);
        SetWindowLongPtrW(hwndP, -8 /*GWL_HWNDPARENT*/, hwndW);
        needCommitUntil = Environment.TickCount + 150;   // 每次摆位后仍要提交，否则整层空白
    }

    // 全屏切换后页面层不重绘（约 1400×900 的白块，DOM 还在）：
    // 换窗口样式/尺寸让 WebView2 换了一张 composition surface，但 webVis 挂在我们
    // 自己的 DComp 设备上，它既不会自己提交，也没有"整块失效"的通知。
    // 解法：把 Bounds 抖一次（逼它重建 surface）+ 让页面窗整块失效 + 拉长提交窗口。
    static void LogGeo(string tag)
    {
        RECT rw, rp; rw = new RECT(); rp = new RECT();
        GetWindowRect(hwndW, out rw);
        if (hwndP != IntPtr.Zero) GetWindowRect(hwndP, out rp);
        string wb = "n/a";
        try
        {
            if (web != null)
            {
                var b = web.Bounds;
                wb = string.Format("{0},{1} {2}x{3} scale={4}", b.X, b.Y, b.Width, b.Height, web.RasterizationScale);
            }
        }
        catch (Exception ex) { wb = "err " + ex.Message; }
        Dbg("geo {0}: cw/ch={1}x{2} W={3},{4} {5}x{6} P={7},{8} {9}x{10} web=[{11}]",
            tag, cw, ch, rw.left, rw.top, rw.right - rw.left, rw.bottom - rw.top,
            rp.left, rp.top, rp.right - rp.left, rp.bottom - rp.top, wb);
    }

    static void ForceWebRepaint(string why)
    {
        if (web == null || hwndP == IntPtr.Zero) return;
        PostUI(delegate ()
        {
            try
            {
                /* 只在新尺寸确实不一样时才改 Bounds。
                   原来这里固定写 cw-1 再写 cw：WebView2 会为 1399 和 1400 各建一张
                   合成面，页面也就按两个宽度各排一次版 —— 用户看到的就是
                   "最大化之后图片还抖一下"。尺寸本来就对的时候什么都不用做。 */
                var b = web.Bounds;
                if (b.X != 0 || b.Y != 0 || b.Width != cw || b.Height != ch)
                {
                    web.Bounds = new Rectangle(0, 0, cw, ch);
                    webBoundsStr = cw + "x" + ch;
                    Dbg("repaint {0} -> {1}x{2}", why, cw, ch);
                }
            }
            catch (Exception ex) { Console.WriteLine("repaint err {0}", ex.Message); }
            InvalidateRect(hwndP, IntPtr.Zero, true);
            /* 不再 UpdateWindow：DWM 最大化动画里它会同步重绘整个 WebView2 窗口，
               用户看到的就是“卡一下”；失效标记 + DComp 提交窗口已经够让页面重画。 */
            needCommitUntil = Environment.TickCount + 1500;
            LogGeo("repaint-" + why);
        });
    }

    /* 落地后的"硬重绘"：自绘动画一开始就把 web.Bounds 定死成最终尺寸（见 StartMaxAnim），
       等动画真正落地、WM_SIZE 进来时 Bounds 已经等于 cw×ch，ForceWebRepaint 的
       "变了才改"判断直接跳过 —— WebView2 不会重建 composition surface，页面就只贴在
       旧尺寸那一块里，右侧/下方露桌面（用户看到"两个窗口"和"视频窗口"就是这个）。
       这里无条件下凹到 1×1 再回到目标尺寸，逼它换面，然后把提交窗口拉长。 */
    static void HardRepaintWeb(string why)
    {
        if (web == null || hwndP == IntPtr.Zero) return;
        PostUI(delegate ()
        {
            try
            {
                RECT cr; GetClientRect(hwndW, out cr);
                int tw = Math.Max(1, cr.right), th = Math.Max(1, cr.bottom);
                if (tw <= 1 || th <= 1) return;      // 最小化瞬间别动
                cw = tw; ch = th;
                web.Bounds = new Rectangle(0, 0, 1, 1);
                web.Bounds = new Rectangle(0, 0, tw, th);
                webBoundsStr = tw + "x" + th;
                Dbg("hard-repaint {0} -> {1}x{2}", why, tw, th);
            }
            catch (Exception ex) { Console.WriteLine("hard repaint err {0}", ex.Message); }
            InvalidateRect(hwndP, IntPtr.Zero, true);
            needCommitUntil = Environment.TickCount + 2000;
            LogGeo("hardrepaint-" + why);
        });
    }

    // ---------------- 最大化/还原的快照遮罩 ----------------
    /* 窗口用 SetWindowPlacement 一步到位之后，WebView2 还要 150~250ms 按新尺寸重排才出帧；
       这段时间页面窗是空的，屏幕上就是主窗的浅灰底（实测 5~6 帧）。
       做法：动手前把窗口当前画面抓下来，贴到一个置顶分层窗口上（等比铺满目标矩形），
       等页面重新出帧再撤掉。用户看到的是"画面直接铺满 → 细节变锐"，中间不闪灰。 */
    static IntPtr hwndSnap = IntPtr.Zero;
    static int snapOffAt = 0;
    static Bitmap snapBmp = null;

    static void SnapShow(RECT target)
    {
        try
        {
            RECT wr; GetWindowRect(hwndW, out wr);
            int sw = wr.right - wr.left, sh = wr.bottom - wr.top;
            int tw = target.right - target.left, th = target.bottom - target.top;
            if (sw <= 0 || sh <= 0 || tw <= 0 || th <= 0) return;
            // 每次重建，尺寸可能变；24bpp 不含 alpha，GDI+ 直接拉伸画到窗口上最稳
            if (snapBmp != null) { snapBmp.Dispose(); snapBmp = null; }
            snapBmp = new Bitmap(sw, sh, System.Drawing.Imaging.PixelFormat.Format24bppRgb);
            using (var g = Graphics.FromImage(snapBmp))
                g.CopyFromScreen(wr.left, wr.top, 0, 0, new System.Drawing.Size(sw, sh), CopyPixelOperation.SourceCopy);
            if (hwndSnap == IntPtr.Zero)
            {
                // WS_POPUP | WS_EX_TOOLWINDOW | WS_EX_TOPMOST | WS_EX_NOACTIVATE
                hwndSnap = CreateWindowExW(0x00000080 | 0x00000008 | 0x08000000,
                    "PhotoWallShellWnd", "snap", unchecked((int)0x80000000),
                    0, 0, 1, 1, IntPtr.Zero, IntPtr.Zero, GetModuleHandleW(null), IntPtr.Zero);
                if (hwndSnap == IntPtr.Zero) { Console.WriteLine("snap: create failed"); return; }
            }
            SetWindowPos(hwndSnap, (IntPtr)(-1) /*HWND_TOPMOST*/, target.left, target.top, tw, th, 0x0010 /*NOACTIVATE*/);
            ShowWindow(hwndSnap, 4 /*SW_SHOWNOACTIVATE*/);
            // 同步画一次：靠 WM_PAINT 的话要等消息循环，实测有 ~100ms 的空白窗口期（正好被人眼看到）
            try
            {
                IntPtr dc = GetDC(hwndSnap);
                using (var g = Graphics.FromHdc(dc))
                {
                    g.InterpolationMode = System.Drawing.Drawing2D.InterpolationMode.HighQualityBilinear;
                    g.DrawImage(snapBmp, 0, 0, tw, th);
                }
                ReleaseDC(hwndSnap, dc);
            }
            catch (Exception ex) { Console.WriteLine("snap draw err {0}", ex.Message); }
            try { System.IO.File.AppendAllText(System.IO.Path.Combine(System.IO.Path.GetTempPath(), "pw_snap.log"),
                DateTime.Now.ToString("HH:mm:ss.fff") + " show " + tw + "x" + th + " src " + sw + "x" + sh + "\r\n"); }
            catch (Exception) { }
        }
        catch (Exception ex) { Console.WriteLine("snap show err {0}", ex.Message); }
    }

    // 遮罩窗口的 WM_PAINT：把抓到的旧画面按窗口大小拉伸铺满（GDI+ 高质量插值）
    static IntPtr SnapPaint(IntPtr h)
    {
        if (snapAnimating) { ValidateRect(h, IntPtr.Zero); return IntPtr.Zero; }   // 动画帧由 TickMaxAnim 主动画
        if (snapBmp != null)
        {
            IntPtr dc = GetDC(h);
            try
            {
                using (var g = Graphics.FromHdc(dc))
                {
                    g.InterpolationMode = System.Drawing.Drawing2D.InterpolationMode.HighQualityBilinear;
                    RECT cr0; GetClientRect(h, out cr0);
                    g.DrawImage(snapBmp, 0, 0, cr0.right, cr0.bottom);
                    try { System.IO.File.AppendAllText(System.IO.Path.Combine(System.IO.Path.GetTempPath(), "pw_snap.log"),
                        DateTime.Now.ToString("HH:mm:ss.fff") + " paint " + cr0.right + "x" + cr0.bottom + " src " + snapBmp.Width + "x" + snapBmp.Height + "\r\n"); }
                    catch (Exception) { }
                }
            }
            finally { ReleaseDC(h, dc); }
        }
        ValidateRect(h, IntPtr.Zero);
        return IntPtr.Zero;
    }

    static void SnapHide()
    {
        if (hwndSnap != IntPtr.Zero) ShowWindow(hwndSnap, 0);
        snapOffAt = 0;
        snapFadeT0 = 0;
        snapAnimating = false;
        ReleaseSnapSrc();
    }

    // ---------------- 系统动画期间的"页面快照" ----------------
    /* 系统最大化/还原/最小化的几何动画由 DWM 直接对窗口内容做缩放，这跟页面层是两回事：
       页面层（P）是独立窗，动画期间不参与 —— 于是屏幕上就是"窗口在长大、页面还停在原位"，
       右侧/下方露出主窗底色（没交换链时是浅灰，视频在播时是视频画面）。
       这里把动画期间的"窗口内容"换成页面本身的静态快照：
         1) 抓一张当前画面（CopyFromScreen，像素完全等于用户看到的页面）；
         2) 收起页面层，把快照画到主窗上（WM_PAINT 里按客户区拉伸）；
         3) 交给系统播原生动画 —— DWM 缩放的这张图，看起来就是"整个界面在缩放"；
         4) 动画落地、页面按新尺寸重排出帧后，撤快照、放回页面层。
       视频在播（wantSW）时不做 1~2：主窗交换链里本来就是视频，让它直接播反而是对的。 */
    static Bitmap animSnap = null;
    static int animShowPAt = 0;

    static void BeginNativeAnim(int sc)
    {
        try
        {
            bool minimized = sc == 0xF020;
            if (minimized)
            {
                // 最小化不抓图：回缩过程中让 W 自己的内容（视频或快照）跟着缩就行，
                // 页面层由 WM_SIZE 的 SIZE_MINIMIZED 收起。
                return;
            }
            RECT wr; GetWindowRect(hwndW, out wr);
            int sw = wr.right - wr.left, sh = wr.bottom - wr.top;
            bool videoOn = wantSW;
            if (!videoOn && hwndP != IntPtr.Zero && sw > 0 && sh > 0)
            {
                if (animSnap != null) { animSnap.Dispose(); animSnap = null; }
                animSnap = new Bitmap(sw, sh, System.Drawing.Imaging.PixelFormat.Format24bppRgb);
                using (var g = Graphics.FromImage(animSnap))
                    g.CopyFromScreen(wr.left, wr.top, 0, 0, new System.Drawing.Size(sw, sh), CopyPixelOperation.SourceCopy);
                if (!pHidden) { ShowWindow(hwndP, 0 /*SW_HIDE*/); pHidden = true; }
                InvalidateRect(hwndW, IntPtr.Zero, true);
                UpdateWindow(hwndW);      // 立刻把快照贴上去，别让系统动画抓到空白
            }
            else if (hwndP != IntPtr.Zero && !pHidden)
            {
                ShowWindow(hwndP, 0 /*SW_HIDE*/);
                pHidden = true;
            }
            animShowPAt = Environment.TickCount + 340;
        }
        catch (Exception ex) { Console.WriteLine("begin anim err {0}", ex.Message); }
    }

    // 主窗 WM_PAINT：动画期间把快照按客户区拉伸铺满（DWM 缩放的就是这块内容）
    static IntPtr AnimSnapPaint()
    {
        if (animSnap != null)
        {
            IntPtr dc = GetDC(hwndW);
            try
            {
                using (var g = Graphics.FromHdc(dc))
                {
                    g.InterpolationMode = System.Drawing.Drawing2D.InterpolationMode.HighQualityBilinear;
                    RECT cr0; GetClientRect(hwndW, out cr0);
                    if (cr0.right > 0 && cr0.bottom > 0)
                        g.DrawImage(animSnap, 0, 0, cr0.right, cr0.bottom);
                }
            }
            catch (Exception ex) { Console.WriteLine("anim paint err {0}", ex.Message); }
            finally { ReleaseDC(hwndW, dc); }
            ValidateRect(hwndW, IntPtr.Zero);
            return IntPtr.Zero;
        }
        return IntPtr.Zero;
    }

    // ---------------- 自绘最大化 / 最小化 / 还原动画（快照层） ----------------
    /* 为什么必须用快照层，而不是搬窗口：
       主窗 W 用 flip-model 交换链（DXGI 直接合成），GDI 画到 W 上完全不可见；
       页面层 P 是 NOREDIRECTIONBITMAP 的 DComp 窗，DWM 的系统过渡根本不含它。
       早先那版每帧 DeferWindowPos 搬 W+P，中间态就是"黑块 → 半屏 → 白屏"。
       所以这里换一条路：动的是图，不是窗 ——
         抓当前整窗像素 → 盖一个置顶 popup → 每帧 StretchBlt 到插值矩形 →
         动画结束时真实窗口一步到位、撤快照。
       系统自己的最大/最小化动画缩放的也是一张位图，观感同源；
       中间态不可能黑/白，因为演的始终是抓到的真实像素（视频在放也一起动）。 */
    static bool animOn = false, animMax = false, minAnim = false, snapAnimating = false;
    static RECT animFrom, animTo, animRestore;
    static int animT0 = 0, animDur = 190, transitionsOffUntil = 0;
    static int snapFadeT0 = 0;                 // 非 0 = 快照正在淡出
    static RECT snapCur; static int snapCurW = 0, snapCurH = 0;   // 最后一帧快照的位置尺寸

    static void SetTransitionsDisabled(bool off)
    {
        try
        {
            int v = off ? 1 : 0;
            DwmSetWindowAttribute(hwndW, 3 /*TRANSITIONS_FORCEDISABLED*/, ref v, 4);
        }
        catch (Exception) { }
    }

    // 最大化的窗口矩形 = 工作区四边外扩"边框厚度"（Win10/11 最大化后窗口边框留在工作区外，
    // 客户区正好等于工作区）。用 DPI 感知的系统度量算，多屏/缩放下才不会错位。
    static RECT MaxWindowRect()
    {
        var mi = new MONITORINFO(); mi.cbSize = Marshal.SizeOf(typeof(MONITORINFO));
        GetMonitorInfoW(MonitorFromWindow(hwndW, 2), ref mi);
        uint dpi = GetDpiForWindow(hwndW);
        int fx = GetSystemMetricsForDpi(32 /*SM_CXSIZEFRAME*/, dpi) + GetSystemMetricsForDpi(92 /*SM_CXPADDEDBORDER*/, dpi);
        int fy = GetSystemMetricsForDpi(33 /*SM_CYSIZEFRAME*/, dpi) + GetSystemMetricsForDpi(92, dpi);
        RECT t = mi.rcWork;
        t.left -= fx; t.right += fx; t.top -= fy; t.bottom += fy;
        return t;
    }

    // 抓当前整窗像素（= 用户此刻看到的画面，视频就在里面）
    static void ReleaseSnapSrc() { }   // 源图现在常驻一张 DIB，见 BuildSnapSrc

    static BITMAPINFO MakeBmi(int w, int h)
    {
        var bmi = new BITMAPINFO();
        bmi.bmiHeader.biSize = 40;
        bmi.bmiHeader.biWidth = w;
        bmi.bmiHeader.biHeight = -h;      // top-down
        bmi.bmiHeader.biPlanes = 1;
        bmi.bmiHeader.biBitCount = 32;
        bmi.bmiHeader.biCompression = 0;  // BI_RGB
        return bmi;
    }

    // 把抓到的 24bpp 图放进一张 32bpp DIB。每帧只做 StretchBlt(DIB→DIB)，
    // 比每帧 GetHbitmap / GDI+ 重采样快一个数量级（实测 25ms/帧 vs 160ms）。
    static IntPtr snapSrcDib = IntPtr.Zero, snapSrcDibDc = IntPtr.Zero, snapSrcOld = IntPtr.Zero;
    static int snapSrcDibW = 0, snapSrcDibH = 0;

    static void BuildSnapSrc()
    {
        if (snapBmp == null) return;
        int w = snapBmp.Width, h = snapBmp.Height;
        if (snapSrcDibDc == IntPtr.Zero || snapSrcDibW != w || snapSrcDibH != h)
        {
            if (snapSrcDibDc != IntPtr.Zero)
            {
                if (snapSrcOld != IntPtr.Zero) SelectObject(snapSrcDibDc, snapSrcOld);
                if (snapSrcDib != IntPtr.Zero) DeleteObject(snapSrcDib);
                DeleteDC(snapSrcDibDc);
                snapSrcDib = IntPtr.Zero; snapSrcDibDc = IntPtr.Zero; snapSrcOld = IntPtr.Zero;
            }
            var bmi = MakeBmi(w, h);
            IntPtr bits;
            IntPtr sdc = GetDC(IntPtr.Zero);
            snapSrcDib = CreateDIBSection(sdc, ref bmi, 0, out bits, IntPtr.Zero, 0);
            ReleaseDC(IntPtr.Zero, sdc);
            if (snapSrcDib == IntPtr.Zero) { Alog("src dib failed"); return; }
            snapSrcDibDc = CreateCompatibleDC(IntPtr.Zero);
            snapSrcOld = SelectObject(snapSrcDibDc, snapSrcDib);
            snapSrcDibW = w; snapSrcDibH = h;
        }
        using (var g = System.Drawing.Graphics.FromHdc(snapSrcDibDc))
            g.DrawImage(snapBmp, 0, 0, w, h);
        GdiFlush();
    }

    static bool GrabWindow(out RECT wr)
    {
        GetWindowRect(hwndW, out wr);
        int sw = wr.right - wr.left, sh = wr.bottom - wr.top;
        if (sw <= 0 || sh <= 0) return false;
        if (snapBmp != null) { snapBmp.Dispose(); snapBmp = null; }
        snapBmp = new Bitmap(sw, sh, System.Drawing.Imaging.PixelFormat.Format24bppRgb);
        using (var g = Graphics.FromImage(snapBmp))
            g.CopyFromScreen(wr.left, wr.top, 0, 0, new System.Drawing.Size(sw, sh), CopyPixelOperation.SourceCopy);
        BuildSnapSrc();
        return true;
    }

    // 快照层一帧：分层窗口 + DIB + GDI StretchBlt + UpdateLayeredWindow，整帧原子提交。
    // 不用 GDI+ DrawImage 到 ARGB 位图：2576×1408 上每帧要 150~190ms（实测 3 帧动画 500ms，
    // 看着是三步跳）。GDI StretchBlt + 32bpp DIB 在同一尺寸上约 10~20ms，能跑满 60fps。
    // AlphaFormat=0：GDI 拉伸不写 alpha 通道，必须让 ULW 忽略逐像素 alpha、用常量 alpha。
    static Bitmap snapLayerBmp = null;      // 兼容旧引用（不再使用）
    static IntPtr snapDib = IntPtr.Zero, snapDibDc = IntPtr.Zero, snapDibOld = IntPtr.Zero;
    static int snapDibW = 0, snapDibH = 0;

    static void EnsureSnapDib(int w, int h)
    {
        if (snapDibDc != IntPtr.Zero && snapDibW == w && snapDibH == h) return;
        if (snapDibDc != IntPtr.Zero)
        {
            if (snapDibOld != IntPtr.Zero) SelectObject(snapDibDc, snapDibOld);
            if (snapDib != IntPtr.Zero) DeleteObject(snapDib);
            DeleteDC(snapDibDc);
            snapDib = IntPtr.Zero; snapDibDc = IntPtr.Zero; snapDibOld = IntPtr.Zero;
        }
        var bmi = MakeBmi(w, h);
        IntPtr bits;
        IntPtr sdc = GetDC(IntPtr.Zero);
        snapDib = CreateDIBSection(sdc, ref bmi, 0, out bits, IntPtr.Zero, 0);
        ReleaseDC(IntPtr.Zero, sdc);
        if (snapDib == IntPtr.Zero) { Console.WriteLine("dib create failed"); return; }
        snapDibDc = CreateCompatibleDC(IntPtr.Zero);
        snapDibOld = SelectObject(snapDibDc, snapDib);
        snapDibW = w; snapDibH = h;
    }

    static void ShowSnapFrame(int x, int y, int w, int h)
    {
        if (snapBmp == null) return;
        w = Math.Max(1, w); h = Math.Max(1, h);
        if (hwndSnap == IntPtr.Zero)
        {
            hwndSnap = CreateWindowExW(0x00000080 | 0x00000008 | 0x08000000 | 0x00080000 /*WS_EX_LAYERED*/,
                "PhotoWallShellWnd", "snapanim", unchecked((int)0x80000000),
                0, 0, 1, 1, IntPtr.Zero, IntPtr.Zero, GetModuleHandleW(null), IntPtr.Zero);
            if (hwndSnap == IntPtr.Zero) return;
        }
        snapAnimating = true;
        EnsureSnapDib(w, h);
        if (snapDibDc == IntPtr.Zero || snapSrcDibDc == IntPtr.Zero) return;
        try
        {
            SetStretchBltMode(snapDibDc, 4 /*HALFTONE*/);
            SetBrushOrgEx(snapDibDc, 0, 0, IntPtr.Zero);
            bool sb = StretchBlt(snapDibDc, 0, 0, w, h, snapSrcDibDc, 0, 0, snapSrcDibW, snapSrcDibH, 0x00CC0020 /*SRCCOPY*/);
            GdiFlush();   // GDI 是批处理的，不刷的话 ULW 读到的是还没画的 DIB（整窗黑）
            IntPtr screenDc = GetDC(IntPtr.Zero);
            var dst = new POINT { x = x, y = y };
            var size = new SIZE { cx = w, cy = h };
            var src = new POINT { x = 0, y = 0 };
            var bf = new BLENDFUNCTION { BlendOp = 0, BlendFlags = 0, SourceConstantAlpha = 255, AlphaFormat = 0 };
            // 每帧把快照重新钉到 topmost 最前：落地时 ShowWindow(hwndW) 会把主窗提到前面，
            // 主窗若本身是 topmost（用户别的程序置顶过）就会盖住快照，露出没画完的页面。
            SetWindowPos(hwndSnap, (IntPtr)(-1), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010);
            bool ok = UpdateLayeredWindow(hwndSnap, screenDc, ref dst, ref size, snapDibDc, ref src, 0, ref bf, 2 /*ULW_ALPHA*/);
            ReleaseDC(IntPtr.Zero, screenDc);
            Alog("frame {0},{1} {2}x{3} sb={4} ulw={5} err={6} vis={7}", x, y, w, h, sb, ok, Marshal.GetLastWin32Error(), IsWindowVisible(hwndSnap));
            if (!IsWindowVisible(hwndSnap)) ShowWindow(hwndSnap, 4 /*SW_SHOWNOACTIVATE*/);
        }
        catch (Exception ex) { Console.WriteLine("snapframe err {0}", ex.Message); }
        snapCur = new RECT { left = x, top = y, right = x + w, bottom = y + h };
        snapCurW = w; snapCurH = h;
    }

    /* 落地后不能硬撤快照：页面按新尺寸出帧要 400~700ms（7000 张照片墙的重排 +
       WebView2 换组合面），硬切就是"整屏白一下再回来"，用户看到的就是露底。
       改成把快照留在最后一帧、160ms 内渐隐，页面在下面已经画好，视觉上是"落地后变清晰"。 */
    static void ShowSnapAlpha(int alpha)
    {
        if (snapDibDc == IntPtr.Zero || snapCurW <= 0) return;
        IntPtr screenDc = GetDC(IntPtr.Zero);
        var dst = new POINT { x = snapCur.left, y = snapCur.top };
        var size = new SIZE { cx = snapCurW, cy = snapCurH };
        var src = new POINT { x = 0, y = 0 };
        var bf = new BLENDFUNCTION
        {
            BlendOp = 0, BlendFlags = 0,
            SourceConstantAlpha = (byte)Math.Max(0, Math.Min(255, alpha)), AlphaFormat = 0
        };
        SetWindowPos(hwndSnap, (IntPtr)(-1), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010);
        UpdateLayeredWindow(hwndSnap, screenDc, ref dst, ref size, snapDibDc, ref src, 0, ref bf, 2 /*ULW_ALPHA*/);
        ReleaseDC(IntPtr.Zero, screenDc);
    }

    static void TickSnapFade()
    {
        if (snapFadeT0 == 0) return;
        int el = unchecked(Environment.TickCount - snapFadeT0);
        if (el >= 160) { snapFadeT0 = 0; SnapHide(); return; }
        ShowSnapAlpha(255 - (int)(255.0 * el / 160.0));
    }

    // 还原矩形得是个正常窗口：窗口在最小化态（GetWindowRect 是 -32000,160×28）时
    // 绝不能拿它当 animRestore —— SetWindowPlacement 会把这个尺寸记成"常规大小"，
    // 之后一还原窗口就剩 160×28（实测踩过）。
    static bool RectSane(RECT r)
    {
        return (r.right - r.left) >= 320 && (r.bottom - r.top) >= 240 &&
               r.left > -10000 && r.top > -10000;
    }

    static void StartMaxAnim(bool toMax)
    {
        Alog("StartMaxAnim toMax={0} animOn={1} fsOn={2} p={3} iconic={4}", toMax, animOn, fsOn, hwndP.ToInt64(), IsIconic(hwndW));
        if (animOn || fsOn || hwndP == IntPtr.Zero)
        {
            ShowWindow(hwndW, toMax ? 3 : 9);   // 全屏等特殊状态下退回系统行为
            return;
        }
        if (IsIconic(hwndW))
        {
            ShowWindow(hwndW, 9 /*SW_RESTORE*/);   // 最小化态没有可用的几何，先交给系统恢复
            return;
        }
        RECT wr;
        GetWindowRect(hwndW, out wr);
        if (!RectSane(wr))
        {
            ShowWindow(hwndW, toMax ? 3 : 9);
            return;
        }
        if (toMax)
        {
            if (IsZoomed(hwndW)) return;
            animRestore = wr;                    // 自己记还原矩形，别让系统记成最大化后的
            animTo = MaxWindowRect();
        }
        else
        {
            if (!IsZoomed(hwndW)) return;
            var gp = new WINDOWPLACEMENT(); gp.length = Marshal.SizeOf(typeof(WINDOWPLACEMENT));
            GetWindowPlacement(hwndW, ref gp);
            animTo = gp.rcNormalPosition;
            animRestore = animTo;
        }
        if (!GrabWindow(out wr))
        {
            ShowWindow(hwndW, toMax ? 3 : 9);
            return;
        }
        /* 不做页面预热：web.Bounds 换到全屏尺寸会在 UI 线程上同步重排 200~300ms
           （7000 张照片墙实测），放在动画前就是"点了没反应"，放在动画中就是掉帧。
           改成：动画全程只缩放快照，落地后快照再压 200ms 等页面出帧（见 FinishMaxAnim）。 */

        animFrom = wr;
        animMax = toMax;
        minAnim = false;
        animOn = true;
        animT0 = Environment.TickCount;
        animDur = 190;
        SetTransitionsDisabled(true);   // 落地那一下别再叠一段 DWM 过渡
        transitionsOffUntil = 0;
        /* 动画期间不能只靠"盖一张图"：主窗/页面窗如果还在正常 z 序上，DWM 会把它们
           自己的（还没按新尺寸出帧的）内容一起合成，跟快照叠出接缝就是露底。
           这里把它们压到 z 序最底（同时摘掉可能存在的 topmost），快照每帧钉在最前，
           屏幕上就只剩快照 —— 不 hide 是因为隐藏会让交换链和任务栏按钮状态都变，
           恢复时反而多一次白屏。 */
        SetWindowPos(hwndW, (IntPtr)(1) /*HWND_BOTTOM*/, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010);
        if (hwndP != IntPtr.Zero) SetWindowPos(hwndP, (IntPtr)(1), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010);
        ShowSnapFrame(wr.left, wr.top, wr.right - wr.left, wr.bottom - wr.top);
    }

    // 最小化：快照从当前位置缩向任务栏（观感同系统），真实窗口在动画末尾一步最小化
    static void StartMinAnim()
    {
        if (animOn || fsOn || hwndP == IntPtr.Zero) { ShowWindow(hwndW, 6 /*SW_MINIMIZE*/); return; }
        if (IsIconic(hwndW)) return;
        RECT wr;
        if (!GrabWindow(out wr) || !RectSane(wr)) { ShowWindow(hwndW, 6); return; }
        int sw = wr.right - wr.left, sh = wr.bottom - wr.top;
        var mi = new MONITORINFO(); mi.cbSize = Marshal.SizeOf(typeof(MONITORINFO));
        GetMonitorInfoW(MonitorFromWindow(hwndW, 2), ref mi);
        int tw = Math.Max(28, sw / 9), th = Math.Max(20, sh / 9);
        int tx = (wr.left + wr.right) / 2 - tw / 2;
        int ty = Math.Max(mi.rcMonitor.top, mi.rcMonitor.bottom - th);
        animFrom = wr;
        animTo = new RECT { left = tx, top = ty, right = tx + tw, bottom = ty + th };
        animMax = false;
        minAnim = true;
        animOn = true;
        animT0 = Environment.TickCount;
        animDur = 200;
        SetTransitionsDisabled(true);
        transitionsOffUntil = 0;
        SetWindowPos(hwndW, (IntPtr)(1) /*HWND_BOTTOM*/, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010);
        if (hwndP != IntPtr.Zero) SetWindowPos(hwndP, (IntPtr)(1), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010);
        ShowSnapFrame(wr.left, wr.top, sw, sh);
    }

    static void TickMaxAnim()
    {
        if (!animOn) return;
        int el = unchecked(Environment.TickCount - animT0);
        double t = animDur <= 0 ? 1.0 : (double)el / animDur;
        if (t < 0) t = 0;
        if (t > 1) t = 1;
        double e = 1 - Math.Pow(1 - t, 3);       // ease-out，接近系统最大化的手感
        int fw = animFrom.right - animFrom.left, fh = animFrom.bottom - animFrom.top;
        int tw = animTo.right - animTo.left, th = animTo.bottom - animTo.top;
        int x = animFrom.left + (int)Math.Round((animTo.left - animFrom.left) * e);
        int y = animFrom.top + (int)Math.Round((animTo.top - animFrom.top) * e);
        int w = Math.Max(1, fw + (int)Math.Round((tw - fw) * e));
        int h = Math.Max(1, fh + (int)Math.Round((th - fh) * e));
        ShowSnapFrame(x, y, w, h);
        if (t >= 1) FinishMaxAnim();
    }

    static void FinishMaxAnim()
    {
        bool wasMin = minAnim;
        animOn = false;
        minAnim = false;
        if (wasMin)
        {
            /* 顺序很重要：W 已经藏着，先最小化再撤快照。反过来的话撤快照那一下会露出
               还没最小化的空窗（实测一眼可见）。 */
            ShowWindow(hwndW, 6 /*SW_MINIMIZE*/);   // 过渡已关，这一步不再播系统动画
            snapAnimating = false;
            if (hwndSnap != IntPtr.Zero) ShowWindow(hwndSnap, 0 /*SW_HIDE*/);
            if (hwndP != IntPtr.Zero && !pHidden) { ShowWindow(hwndP, 0 /*SW_HIDE*/); pHidden = true; }
            transitionsOffUntil = Environment.TickCount + 250;
            return;
        }
        var wp = new WINDOWPLACEMENT();
        wp.length = Marshal.SizeOf(typeof(WINDOWPLACEMENT));
        wp.showCmd = animMax ? 3 /*SW_SHOWMAXIMIZED*/ : 1 /*SW_SHOWNORMAL*/;
        wp.rcNormalPosition = animRestore;
        wp.ptMinPosition.x = -1; wp.ptMinPosition.y = -1;
        wp.ptMaxPosition.x = -1; wp.ptMaxPosition.y = -1;
        if (RectSane(animRestore)) SetWindowPlacement(hwndW, ref wp);
        else ShowWindow(hwndW, animMax ? 3 /*SW_MAXIMIZE*/ : 9 /*SW_RESTORE*/);
        ShowWindow(hwndW, 8 /*SW_SHOWNA*/);
        // 动画期间把它压到了最底，落地后提回最前（不设 topmost，恢复原来的普通层级）
        SetWindowPos(hwndW, IntPtr.Zero /*HWND_TOP*/, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010);
        /* 这里不主动 Release 交换链：视频在播时 mpv 正渲染到我们给的纹理上，
           重建整条链会让它拿到的纹理失效（黑屏/丢帧）。尺寸变化由 WM_SIZE → ResizeBuffers 处理。 */
        RECT cr; GetClientRect(hwndW, out cr);
        cw = cr.right; ch = cr.bottom;
        lastSyncW = -1;                          // 逼 SyncOverlay 重新摆页面窗与 Bounds
        SyncOverlay();                           // 这里会按新尺寸排页面（阻塞 200~300ms，快照还盖着）
        if (hwndP != IntPtr.Zero) { ShowWindow(hwndP, 8 /*SW_SHOWNA*/); pHidden = false; }
        /* 1×1 抖动那条老路（HardRepaintWeb）会逼 WebView2 重建整张组合面，实测白屏 300ms；
           换成换一棵 visual 重挂 RootVisualTarget，页面直接按新尺寸出帧。 */
        Alog("finish reattach={0}", ReattachWebVisual());
        // 等页面按新尺寸出帧（实测 480ms 内画满），到点硬切
        snapOffAt = Environment.TickCount + 600;
        transitionsOffUntil = Environment.TickCount + 250;
    }

    // ---------------- 视频承载层（v1.2） ----------------
    /* 视频怎么"上屏"，是这个程序唯一真正换架构的地方。三条实现：
         forhwnd    独立 HWND 交换链（R10G10B10A2，10bit）—— 当前默认，探针① 实测通
         compsc     CreateSwapChainForComposition + DComp 视觉树（可 10bit，本机 0x88760873）
         dcompsfc   IDCompositionSurface（最多 BGRA8，8bit，可单窗）
       选哪条由 --surface= 或环境变量 PW_SURFACE 决定，默认 forhwnd。
       现在只有 forhwnd 实做；另两个是桩，接口先立起来，换机后填实现即可，
       窗口、页面、mpv 那一层都不用再动。 */
    interface IVideoSurface
    {
        string Name { get; }
        bool IsAvailable { get; }
        bool HasTarget { get; }
        void Ensure(int w, int h);
        void Release();
        IntPtr RenderTarget(int vw, int vh);
        bool PresentFrame(IntPtr rt, int x, int y);
        void PaintIdle();
    }

    sealed class HwndSurface : IVideoSurface
    {
        public string Name { get { return "forhwnd"; } }
        public bool IsAvailable { get { return true; } }
        public bool HasTarget { get { return sc != IntPtr.Zero; } }
        public void Ensure(int w, int h) { RecreateSwapChain(); }
        public void Release() { DestroySwapChain(); }
        public IntPtr RenderTarget(int vw, int vh) { EnsureTexture(vw, vh); return texRT; }
        public bool PresentFrame(IntPtr rt, int x, int y) { return PresentToSwapChain(rt, x, y); }
        public void PaintIdle() { PaintBackdrop(); }
    }

    sealed class CompositionSwapChainSurface : IVideoSurface
    {
        public string Name { get { return "compsc"; } }
        /* 本机实测：5 个适配器（含 WARP）全部 0x88760873；禁用 Easy&Light 虚拟显示、
           换 D3D12 队列、故意传非法参数，错误码都不变 —— DXGI 合成层直接拒绝。
           换机后先跑 build\tb\test_comp_only.py 复验，通了再在这里实现。 */
        public bool IsAvailable { get { return false; } }
        public bool HasTarget { get { return false; } }
        public void Ensure(int w, int h) { Console.WriteLine("surface compsc: stub, not implemented"); }
        public void Release() { }
        public IntPtr RenderTarget(int vw, int vh) { return IntPtr.Zero; }
        public bool PresentFrame(IntPtr rt, int x, int y) { return false; }
        public void PaintIdle() { }
    }

    sealed class DCompSurfaceSurface : IVideoSurface
    {
        public string Name { get { return "dcompsfc"; } }
        // 好处是能单窗（视频与页面同一棵 DComp 树），代价是 IDCompositionSurface 只收 BGRA8。
        public bool IsAvailable { get { return false; } }
        public bool HasTarget { get { return false; } }
        public void Ensure(int w, int h) { Console.WriteLine("surface dcompsfc: stub, not implemented"); }
        public void Release() { }
        public IntPtr RenderTarget(int vw, int vh) { return IntPtr.Zero; }
        public bool PresentFrame(IntPtr rt, int x, int y) { return false; }
        public void PaintIdle() { }
    }

    static IVideoSurface surface = new HwndSurface();

    static void SelectSurface(string name)
    {
        IVideoSurface pick = surface;
        switch ((name ?? "").Trim().ToLowerInvariant())
        {
            case "compsc":
            case "composition":
                pick = new CompositionSwapChainSurface(); break;
            case "dcompsfc":
            case "surface":
                pick = new DCompSurfaceSurface(); break;
            case "forhwnd":
            case "":
                pick = new HwndSurface(); break;
            default:
                Console.WriteLine("surface '{0}' 未知，仍用 {1}", name, surface.Name); return;
        }
        if (!pick.IsAvailable)
        {
            Console.WriteLine("surface '{0}' 本机不可用，仍用 {1}", pick.Name, surface.Name);
            return;
        }
        surface = pick;
        Console.WriteLine("surface = {0}", surface.Name);
    }

    // ---------------- DXGI ----------------
    /* 只有「真的在放视频」时才给主窗建交换链。
       以前一启动就建好、空闲时拿它刷底色，但页面层（P）整块盖住主窗，系统会把
       主窗的 Present 判成"被遮挡"直接丢帧 —— 交换链就一直停在创建时的黑，
       任务栏悬停预览抓到的是这块黑面，最大化/还原的过渡帧里露出来的也是它。
       现在空闲时主窗没有交换链，靠窗口类画刷画 #F5F5F5：预览、过渡帧都是浅灰。 */
    static bool wantSW = false;
    // /diag 是 HTTP 线程，直接读 web.Bounds 会报"只能从 UI 线程访问"；
    // 这里缓存最近一次真正写入的尺寸，供诊断用（也让回归脚本能核对）。
    static string webBoundsStr = "n/a";

    static void DestroySwapChain()
    {
        if (backRtv != IntPtr.Zero) { Fn<Release_t>(backRtv, 2)(backRtv); backRtv = IntPtr.Zero; }
        if (sc != IntPtr.Zero) { Fn<Release_t>(sc, 2)(sc); sc = IntPtr.Zero; }
        lastBuf = IntPtr.Zero;
        Console.WriteLine("swapchain released");
    }

    static void RecreateSwapChain()
    {
        if (!wantSW) return;
        if (dev == IntPtr.Zero) return;
        // 窗口被最小化/切虚拟桌面时客户区会瞬间变成 0×0。拿 0×0 去建交换链会直接
        // DXGI_ERROR_DEVICE_REMOVED(0x887A0005)，而且会把好的交换链指针冲掉 —— 整条
        // 渲染链就此报废（实测：之后 mpv 每帧 render err -18）。所以 0 尺寸直接不动。
        if (cw <= 0 || ch <= 0) return;

        // flip model 的规矩：同一个 HWND 只允许存在一个交换链，所以不能"先建新的再放老的"
        // （那样必然 E_ACCESSDENIED 0x80070005）。改尺寸正确做法就是 ResizeBuffers。
        // 后备缓冲尺寸一换，旧 RTV 就失效了；不清掉的话 PaintBackdrop 会拿悬空指针 Clear。
        if (backRtv != IntPtr.Zero) { Fn<Release_t>(backRtv, 2)(backRtv); backRtv = IntPtr.Zero; }
        if (sc != IntPtr.Zero)
        {
            int rhr = Fn<ResizeBuffers_t>(sc, 13)(sc, 2, (uint)cw, (uint)ch, FMT_R10G10B10A2, 0);
            if (rhr >= 0)
            {
                lastBuf = IntPtr.Zero;
                Dbg("swapchain resize {0}x{1} ok", cw, ch);
                PaintBackdrop();
                return;
            }
            Console.WriteLine("ResizeBuffers {0}x{1} hr=0x{2:X8}, rebuild", cw, ch, rhr);
            Fn<Release_t>(sc, 2)(sc); sc = IntPtr.Zero; lastBuf = IntPtr.Zero;
        }

        var d = new SwapChainDesc1
        {
            Width = (uint)cw, Height = (uint)ch,
            Format = FMT_R10G10B10A2, Stereo = 0,
            Sample = new SampleDesc { Count = 1, Quality = 0 },
            BufferUsage = 0x20, BufferCount = 2, Scaling = 0,
            SwapEffect = 3, AlphaMode = 0, Flags = 0
        };
        IntPtr created = IntPtr.Zero;
        int hr = Fn<CreateSwapChainForHwnd_t>(factory, 15)(factory, dev, hwndW, ref d, IntPtr.Zero, IntPtr.Zero, out created);
        if (hr < 0 || created == IntPtr.Zero)
        {
            Console.WriteLine("swapchain {0}x{1} FAILED hr=0x{2:X8}", cw, ch, hr);
            return;
        }
        sc = created;
        Console.WriteLine("swapchain {0}x{1} hr=0x{2:X8}", cw, ch, hr);
        PaintBackdrop();
    }

    // 空闲（没在放视频）时把主窗交换链刷成页面底色。
    // 原来不 Present，窗口客户区停在黑：最小化/最大化动画里页面层短暂缩窄，
    // 右边就露出一条黑边。刷成 #f5f5f5 后就算页面层滞后一帧也是同色，看不出缝。
    static void PaintBackdrop()
    {
        if (dev == IntPtr.Zero || sc == IntPtr.Zero || cw <= 0 || ch <= 0) return;
        if (curSrc != null) return;   // 视频在放时别盖白帧
        IntPtr buf;
        Guid tid = IID_ID3D11Texture2D;
        if (Fn<GetBuffer_t>(sc, 9)(sc, 0, ref tid, out buf) < 0) return;
        if (backRtv == IntPtr.Zero)
        {
            IntPtr made;
            if (Fn<CreateRTV_t>(dev, 13)(dev, buf, IntPtr.Zero, out made) >= 0) backRtv = made;
        }
        Marshal.Release(buf);
        if (backRtv == IntPtr.Zero) return;
        float[] bg = new float[] { 0.96f, 0.96f, 0.96f, 1f };
        try
        {
            Fn<ClearRTV_t>(devCtx, 44)(devCtx, backRtv, bg);
            Fn<Present_t>(sc, 8)(sc, 1, 0);
        }
        catch (Exception ex) { Console.WriteLine("paint backdrop err {0}", ex.Message); }
    }

    // 一帧上屏：取后备缓冲 → 把 mpv 渲染出的纹理贴到 (x,y) → 回读（可选）→ Present。
    static Guid texIid = IID_ID3D11Texture2D;
    static int presentErr = 0;
    static bool PresentToSwapChain(IntPtr rt, int x, int y)
    {
        if (sc == IntPtr.Zero) return false;
        IntPtr buf;
        if (Fn<GetBuffer_t>(sc, 9)(sc, 0, ref texIid, out buf) < 0) return false;
        var copySub = Fn<CopySub_t>(devCtx, 46);
        copySub(devCtx, buf, 0, x, y, 0, rt, 0, IntPtr.Zero);
        if (snapPath != null) { string sp = snapPath; snapPath = null; SaveBackBuffer(buf, cw, ch, sp); }
        Marshal.Release(buf);
        if (Fn<Present_t>(sc, 8)(sc, 1, 0) < 0) { presentErr++; return false; }
        return true;
    }

    // ---- 取证：把交换链后备缓冲（10bit）回读成 PNG ----
    // 用来在"窗口根本不在可见桌面上"时验证视频层到底有没有画对：不依赖 DWM/PrintWindow，
    // 直接读我们自己刚拷好的那块后备缓冲。
    static string snapPath = null;
    static string snapState = "idle";

    static void SaveBackBuffer(IntPtr buf, int w, int h, string file)
    {
        var d = new Tex2DDesc
        {
            Width = (uint)w, Height = (uint)h, MipLevels = 1, ArraySize = 1, Format = FMT_R10G10B10A2,
            Sample = new SampleDesc { Count = 1, Quality = 0 },
            Usage = 3, BindFlags = 0, CPUAccessFlags = 0x20000, MiscFlags = 0
        };
        IntPtr st;
        int hr = Fn<CreateTex2D_t>(dev, 5)(dev, ref d, IntPtr.Zero, out st);
        if (hr < 0) { snapState = "err CreateTexture2D 0x" + hr.ToString("X8"); return; }
        try
        {
            Fn<CopyRes_t>(devCtx, 47)(devCtx, st, buf);
            MappedSub m;
            // D3D11_MAP_READ = 1（READ_WRITE=3、WRITE_DISCARD=4 对 STAGING+CPU_READ 都是 E_INVALIDARG）
            hr = Fn<Map_t>(devCtx, 14)(devCtx, st, 0, 1, 0, out m);
            if (hr < 0) { snapState = "err Map 0x" + hr.ToString("X8"); return; }
            try
            {
                using (var bmp = new Bitmap(w, h, PixelFormat.Format32bppArgb))
                {
                    var bd = bmp.LockBits(new Rectangle(0, 0, w, h), ImageLockMode.WriteOnly, PixelFormat.Format32bppArgb);
                    byte[] src = new byte[w * 4];
                    byte[] dst = new byte[w * 4];
                    for (int y = 0; y < h; y++)
                    {
                        Marshal.Copy((IntPtr)(m.pData.ToInt64() + (long)y * m.RowPitch), src, 0, w * 4);
                        for (int x = 0; x < w; x++)
                        {
                            uint v = BitConverter.ToUInt32(src, x * 4);
                            int r = (int)(v & 0x3FF), g = (int)((v >> 10) & 0x3FF), b = (int)((v >> 20) & 0x3FF);
                            dst[x * 4 + 0] = (byte)(b >> 2);
                            dst[x * 4 + 1] = (byte)(g >> 2);
                            dst[x * 4 + 2] = (byte)(r >> 2);
                            dst[x * 4 + 3] = 255;
                        }
                        Marshal.Copy(dst, 0, (IntPtr)(bd.Scan0.ToInt64() + (long)y * bd.Stride), w * 4);
                    }
                    bmp.UnlockBits(bd);
                    bmp.Save(file, ImageFormat.Png);
                }
                snapState = "done " + file;
            }
            catch (Exception ex) { snapState = "err " + ex.Message; }
            finally { Fn<Unmap_t>(devCtx, 15)(devCtx, st, 0); }
        }
        finally { Fn<Release_t>(st, 2)(st); }
    }

    static void DisposeTexture()
    {
        if (texRT != IntPtr.Zero) { Fn<Release_t>(texRT, 2)(texRT); texRT = IntPtr.Zero; }
        texW = texH = 0;
    }

    static void EnsureTexture(int w, int h)    {
        if (w < 2) w = 2;
        if (h < 2) h = 2;
        if (texRT != IntPtr.Zero && texW == w && texH == h) return;
        DisposeTexture();
        var d = new Tex2DDesc
        {
            Width = (uint)w, Height = (uint)h, MipLevels = 1, ArraySize = 1, Format = FMT_R10G10B10A2,
            Sample = new SampleDesc { Count = 1, Quality = 0 },
            Usage = 0, BindFlags = 0x20 | 0x8, CPUAccessFlags = 0, MiscFlags = 0
        };
        IntPtr t;
        int hr = Fn<CreateTex2D_t>(dev, 5)(dev, ref d, IntPtr.Zero, out t);
        if (hr < 0) { Console.WriteLine("CreateTexture2D {0}x{1} hr=0x{2:X8}", w, h, hr); return; }
        texRT = t; texW = w; texH = h;
        Marshal.WriteIntPtr(fboPtr, texRT);
        /* 这里不要再调 mpv_render_context_update：外层渲染循环每帧已经调了一次。
           之前在这里多调一次，配合"每帧 EnsureTexture"，设备一丢就变成每帧
           重建纹理 + 每帧刷 CreateTexture2D 失败，最后直接崩掉。 */
    }

    // ---------------- mpv ----------------
    static bool InitMpv()
    {
        mpv = mpv_create();
        if (mpv == IntPtr.Zero) return false;
        SetOpt("config", "no");
        SetOpt("terminal", "no");
        SetOpt("vo", "libmpv");
        SetOpt("gpu-api", "d3d11");
        SetOpt("hwdec", "auto-safe");
        SetOpt("keep-open", "yes");
        SetOpt("idle", "yes");
        SetOpt("force-window", "no");
        // 默认「适配 / contain」：按视频比例缩放到容器里，多出来的那条边留黑，
        // 绝不裁画面（用户要的默认行为）。容器尺寸由页面 mpvFit 按比例算好，
        // panscan=0 时最多只有取整带来的 <1px 边缘，肉眼看不出来。
        SetOpt("panscan", "0");
        SetOpt("osc", "no");
        SetOpt("input-default-bindings", "no");
        SetOpt("cursor-autohide", "no");
        if (mpv_initialize(mpv) < 0) return false;

        rpSize = Marshal.SizeOf(typeof(RenderParam));
        IntPtr initParams = Marshal.AllocHGlobal(IntPtr.Size);
        Marshal.WriteIntPtr(initParams, dev);
        IntPtr prm = Marshal.AllocHGlobal(rpSize * 3);
        Marshal.StructureToPtr(new RenderParam { type = 1, data = StrPtr("d3d11") }, prm, false);
        Marshal.StructureToPtr(new RenderParam { type = 21, data = initParams }, (IntPtr)(prm.ToInt64() + rpSize), false);
        Marshal.StructureToPtr(new RenderParam { type = 0, data = IntPtr.Zero }, (IntPtr)(prm.ToInt64() + rpSize * 2), false);
        int hr = mpv_render_context_create(out rctx, mpv, prm);
        Console.WriteLine("render_context_create hr={0}", hr);
        if (hr < 0) return false;

        fboPtr = Marshal.AllocHGlobal(IntPtr.Size);
        fboParams = Marshal.AllocHGlobal(rpSize * 2);
        Marshal.StructureToPtr(new RenderParam { type = 22, data = fboPtr }, fboParams, false);
        Marshal.StructureToPtr(new RenderParam { type = 0, data = IntPtr.Zero }, (IntPtr)(fboParams.ToInt64() + rpSize), false);
        return true;
    }

    static void SetOpt(string k, string v)
    {
        IntPtr kp = StrPtr(k), vp = StrPtr(v);
        mpv_set_option_string(mpv, kp, vp);
        Marshal.FreeHGlobal(kp); Marshal.FreeHGlobal(vp);
    }

    // ---------------- 全屏 ----------------
    static void ApplyFullscreen(int want)
    {
        animOn = false;   // 动画没跑完就进/退全屏：交给全屏那套几何，收手
        int style = unchecked((int)0x00CF0000);
        if (want > 0 && !fsOn)
        {
            GetWindowRect(hwndW, out saveRect);
            saveStyle = style; saveSaved = true;
            SetWindowLongPtrW(hwndW, -16, (IntPtr)unchecked((long)0x80000000L)); // WS_POPUP
            IntPtr mon = MonitorFromWindow(hwndW, 2);
            MONITORINFO mi = new MONITORINFO(); mi.cbSize = Marshal.SizeOf(typeof(MONITORINFO));
            GetMonitorInfoW(mon, ref mi);
            SetWindowPos(hwndW, (IntPtr)(-1), mi.rcMonitor.left, mi.rcMonitor.top,
                mi.rcMonitor.right - mi.rcMonitor.left, mi.rcMonitor.bottom - mi.rcMonitor.top, 0x0040);
            fsOn = true;
        }
        else if (want < 0 && fsOn)
        {
            SetWindowLongPtrW(hwndW, -16, (IntPtr)style);
            // 关键：退出全屏必须把 W 从 TOPMOST 摘下来（HWND_NOTOPMOST=-2）。
            // 只恢复样式不摘 TOPMOST 的话，P 是普通窗口，永远压在视频下面：
            // 网页层整块消失、只剩黑底+视频，连鼠标点击都收不到（实测 lb 关不掉）。
            SetWindowPos(hwndW, (IntPtr)(-2), saveRect.left, saveRect.top,
                saveRect.right - saveRect.left, saveRect.bottom - saveRect.top, 0x0040);
            fsOn = false;
        }
        RECT cr; GetClientRect(hwndW, out cr);
        cw = cr.right; ch = cr.bottom;
        // 全屏是瞬时切换（没有 DWM 缩放动画），交换链必须同步重建：
        // 推给主循环节流那一帧会让 WM_SIZE 的 PaintBackdrop 拿到旧尺寸（黑屏一下）。
        RecreateSwapChain();
        raiseFrames = 24;   // 进出全屏这一段持续把 P 压回 W 之上（见 SyncOverlay）
        SyncOverlay();
        // 全屏时 W 已是 TOPMOST，P 必须也 TOPMOST 且晚于 W 设置，才压得住视频；
        // 退出全屏时两者一起摘掉 TOPMOST，恢复普通 z 序（P 在上，视频在下）。
        if (hwndP != IntPtr.Zero)
            SetWindowPos(hwndP, (IntPtr)(fsOn ? -1 : -2), 0, 0, 0, 0,
                0x0001 /*NOSIZE*/ | 0x0002 /*NOMOVE*/ | 0x0010 /*NOACTIVATE*/);
        raiseFrames = 24;   // 上面这次改 TOPMOST 也可能重排，再补一段纠正窗口
        LogGeo(fsOn ? "after-fs-on" : "after-fs-off");
    }

    // 全屏视频时焦点常在 libmpv 的原生面板上，WebView2 收不到 Esc（用户反馈）。
    // 窗口过程先在这里把 Esc 转成"退出全屏"，再给页面补发一个 keydown，
    // 让 scrFull / immersive / 按钮状态跟着一起回退，别只退了窗口不退界面状态。
    static void ShellEscFullscreen()
    {
        if (!fsOn) return;
        fsRequest = -1;
        try
        {
            if (web != null && web.CoreWebView2 != null)
                web.CoreWebView2.ExecuteScriptAsync(
                    "if(typeof document!=='undefined')document.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape'}))");
        }
        catch (Exception ex) { Dbg("esc js err {0}", ex.Message); }
    }

    // 把 WebView2 的 RootVisualTarget 换到一棵全新的视觉树上（旧视觉摘掉）。
    // 若白块是"旧组合面没换面"造成的，这一下会立刻恢复成新尺寸的正常画面。
    static string ReattachWebVisual()
    {
        if (web == null || dcompG == IntPtr.Zero || rootVisV == IntPtr.Zero) return "not-ready";
        try
        {
            IntPtr nv;
            int hr = Fn<DcCreateVisual_t>(dcompG, 7)(dcompG, out nv);
            if (hr < 0 || nv == IntPtr.Zero) return "create-visual hr=0x" + hr.ToString("X8");
            Fn<AddVisual_t>(rootVisV, 16)(rootVisV, nv, 0, IntPtr.Zero);
            if (webVisV != IntPtr.Zero) Fn<RemoveVisual_t>(rootVisV, 17)(rootVisV, webVisV);
            web.RootVisualTarget = Marshal.GetObjectForIUnknown(nv);
            webVisV = nv;
            web.Bounds = new Rectangle(0, 0, cw, ch);
            int chr = Fn<Commit_t>(dcompG, 3)(dcompG);
            lastCommitHr = chr;
            needCommitUntil = Environment.TickCount + 1500;
            Console.WriteLine("reattach ok vis={0} commit=0x{1:X8}", nv, chr);
            return "ok";
        }
        catch (Exception ex) { Console.WriteLine("reattach err {0}", ex.Message); return "err " + ex.Message; }
    }

    // 调试用伪全屏：只把窗口铺到显示器大小，不换 WS_POPUP、不动 TOPMOST。
    // 目的：把"变白"定位到 尺寸 / 样式 / 置顶 三者中的哪一个。
    static void PseudoFullscreen(bool on, bool topmost)
    {
        if (on)
        {
            GetWindowRect(hwndW, out saveRect);
            saveSaved = true;
            IntPtr mon = MonitorFromWindow(hwndW, 2);
            MONITORINFO mi = new MONITORINFO(); mi.cbSize = Marshal.SizeOf(typeof(MONITORINFO));
            GetMonitorInfoW(mon, ref mi);
            SetWindowPos(hwndW, topmost ? (IntPtr)(-1) : IntPtr.Zero, mi.rcMonitor.left, mi.rcMonitor.top,
                mi.rcMonitor.right - mi.rcMonitor.left, mi.rcMonitor.bottom - mi.rcMonitor.top,
                topmost ? 0x0040u : 0x0004u);
            fsOn = true;
        }
        else
        {
            SetWindowPos(hwndW, (IntPtr)(-2), saveRect.left, saveRect.top,
                saveRect.right - saveRect.left, saveRect.bottom - saveRect.top, 0x0040);
            fsOn = false;
        }
        RECT cr; GetClientRect(hwndW, out cr);
        cw = cr.right; ch = cr.bottom;
        RecreateSwapChain();
        SyncOverlay();
        LogGeo(on ? "after-pseudo-on" : "after-pseudo-off");
    }

    // ---------------- HTTP（顶替 helper） ----------------
    static string Num(string json, string key, string dflt)
    {
        var m = Regex.Match(json, "\"" + key + "\"\\s*:\\s*(-?[0-9]+(?:\\.[0-9]+)?)");
        return m.Success ? m.Groups[1].Value : dflt;
    }
    static string Str(string json, string key)
    {
        var m = Regex.Match(json, "\"" + key + "\"\\s*:\\s*\"((?:[^\"\\\\]|\\\\.)*)\"");
        if (!m.Success) return null;
        return Regex.Unescape(m.Groups[1].Value).Replace("\\/", "/");
    }
    static bool Has(string json, string key)
    {
        return Regex.IsMatch(json, "\"" + key + "\"\\s*:");
    }

    static void StartHttp()
    {
        var t = new Thread(delegate ()
        {
            var listener = new HttpListener();
            listener.Prefixes.Add("http://127.0.0.1:8899/");
            try { listener.Start(); }
            catch (Exception ex) { Console.WriteLine("http start fail: {0}", ex.Message); return; }
            Console.WriteLine("http listening 8899");
            while (!quit)
            {
                HttpListenerContext ctx;
                try { ctx = listener.GetContext(); }
                catch (Exception) { break; }
                string body = "";
                try
                {
                    using (var rd = new StreamReader(ctx.Request.InputStream, Encoding.UTF8)) body = rd.ReadToEnd();
                }
                catch (Exception) { }
                string path = ctx.Request.Url.AbsolutePath.ToLowerInvariant();
                string resp = "{\"ok\":false,\"error\":\"unknown\"}";
                try
                {
                    // /shell/* 只写给同目录的启动器；本机的其他进程没有 token 一律挡掉。
                    // /mpv* 仍不校验：保留与旧 helper 协议的兼容。
                    if (path.StartsWith("/shell/") && shellToken.Length > 0 &&
                        ctx.Request.Headers["X-PW-Token"] != shellToken)
                    {
                        ctx.Response.StatusCode = 403;
                        resp = "{\"ok\":false,\"error\":\"forbidden\"}";
                    }
                    else resp = Handle(path, body);
                }
                catch (Exception ex) { resp = "{\"ok\":false,\"error\":\"" + ex.Message.Replace("\"", "'") + "\"}"; }
                byte[] buf = Encoding.UTF8.GetBytes(resp);
                ctx.Response.ContentType = "application/json; charset=utf-8";
                ctx.Response.ContentLength64 = buf.Length;
                try { ctx.Response.OutputStream.Write(buf, 0, buf.Length); ctx.Response.Close(); } catch (Exception) { }
            }
        });
        t.IsBackground = true;
        t.Start();
    }

    [ComImport, Guid("A5CD92FF-29BE-454C-8D04-D82879FB3F1B"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IVDM
    {
        [PreserveSig] int IsWindowOnCurrentVirtualDesktop(IntPtr h, out int onCurrent);
        [PreserveSig] int GetWindowDesktopId(IntPtr h, out Guid id);
        [PreserveSig] int MoveWindowToDesktop(IntPtr h, ref Guid id);
    }

    static string Handle(string path, string body)
    {
        switch (path)
        {
            case "/ping":
                return "{\"ok\":true}";
            case "/shell/hwnd":
                return "{\"ok\":true,\"hwnd\":" + hwndW.ToInt64() + "}";
            case "/shell/dragstat":
                {
                    RECT wr, pr; wr = new RECT(); pr = new RECT();
                    GetWindowRect(hwndW, out wr);
                    if (hwndP != IntPtr.Zero) GetWindowRect(hwndP, out pr);
                    return "{\"ok\":true,\"hits\":" + dragHits + ",\"drag\":" + (dragActive ? "true" : "false") +
                           ",\"W\":[" + wr.left + "," + wr.top + "," + (wr.right - wr.left) + "," + (wr.bottom - wr.top) + "]" +
                           ",\"P\":[" + pr.left + "," + pr.top + "," + (pr.right - pr.left) + "," + (pr.bottom - pr.top) + "]" +
                           ",\"cw\":" + cw + ",\"ch\":" + ch + "}";
                }
            case "/shell/rect":
                {
                    double sx = double.Parse(Num(body, "x", "0"), System.Globalization.CultureInfo.InvariantCulture);
                    double sy = double.Parse(Num(body, "y", "0"), System.Globalization.CultureInfo.InvariantCulture);
                    double sw = double.Parse(Num(body, "w", "0"), System.Globalization.CultureInfo.InvariantCulture);
                    double sh = double.Parse(Num(body, "h", "0"), System.Globalization.CultureInfo.InvariantCulture);
                    double vpw = double.Parse(Num(body, "vw", "0"), System.Globalization.CultureInfo.InvariantCulture);
                    // 页面给的是 CSS 像素，交换链是物理像素：按同一比例换算（宽高必须同一个比，否则比例被搓歪）
                    double k = (vpw > 1 && cw > 1) ? (cw / vpw) : 1.0;
                    int nvx = (int)Math.Round(sx * k), nvy = (int)Math.Round(sy * k);
                    int nvw = (int)Math.Round(sw * k), nvh = (int)Math.Round(sh * k);
                    if (nvw <= 0 || nvh <= 0) return "{\"ok\":false}";
                    if (nvx != vx || nvy != vy || nvw != vw || nvh != vh)
                    {
                        vx = nvx; vy = nvy; vw = nvw; vh = nvh; texDirty = true;
                    }
                    return "{\"ok\":true,\"k\":" + k.ToString("F3", System.Globalization.CultureInfo.InvariantCulture) +
                           ",\"rect\":[" + nvx + "," + nvy + "," + nvw + "," + nvh + "]}";
                }
            case "/shell/eval":
                {
                    if (web == null) return "{\"ok\":false,\"error\":\"no webview\"}";
                    string res = null; bool done = false;
                    string js = body;
                    PostUI(delegate ()
                    {
                        try
                        {
                            var t = web.CoreWebView2.ExecuteScriptAsync(js);
                            t.ContinueWith(delegate (System.Threading.Tasks.Task<string> tt)
                            {
                                try { res = (tt.Status == System.Threading.Tasks.TaskStatus.RanToCompletion) ? tt.Result : ("ERR:" + tt.Exception.Message); }
                                catch (Exception e2) { res = "ERR:" + e2.Message; }
                                done = true;
                            });
                        }
                        catch (Exception ex) { res = "ERR:" + ex.Message; done = true; }
                    });
                    var swE = Stopwatch.StartNew();
                    while (!done && swE.ElapsedMilliseconds < 4000) Thread.Sleep(15);
                    if (!done) return "{\"ok\":false,\"error\":\"timeout\"}";
                    return "{\"ok\":true,\"result\":" + (res ?? "null") + "}";
                }
            case "/shell/movedesk":
                {
                    string gs = Str(body, "id");
                    string res = "{\"ok\":false}";
                    bool mdone = false;
                    PostUI(delegate ()
                    {
                        try
                        {
                            Type t = Type.GetTypeFromCLSID(new Guid("AA509086-5CA9-4C25-8F95-589D3C07B48A"));
                            IVDM v = (IVDM)Activator.CreateInstance(t);
                            Guid g = (gs == null || gs.Length == 0) ? Guid.Empty : new Guid(gs);
                            int mhr = 0;
                            if (!g.Equals(Guid.Empty)) { Guid gg = g; mhr = v.MoveWindowToDesktop(hwndW, ref gg); }
                            int on = -1; Guid cur = Guid.Empty;
                            v.IsWindowOnCurrentVirtualDesktop(hwndW, out on);
                            v.GetWindowDesktopId(hwndW, out cur);
                            res = "{\"ok\":true,\"moveHr\":" + mhr + ",\"onCurrent\":" + on + ",\"desktopId\":\"" + cur + "\"}";
                        }
                        catch (Exception ex) { res = "{\"ok\":false,\"error\":\"" + ex.Message.Replace("\"", "'") + "\"}"; }
                        mdone = true;
                    });
                    var swD = Stopwatch.StartNew();
                    while (!mdone && swD.ElapsedMilliseconds < 3000) Thread.Sleep(15);
                    return res;
                }
            case "/shell/focus":
                {
                    if (web == null) return "{\"ok\":false}";
                    PostUI(delegate ()
                    {
                        try { web.MoveFocus(CoreWebView2MoveFocusReason.Programmatic); }
                        catch (Exception ex) { Console.WriteLine("movefocus err {0}", ex.Message); }
                    });
                    return "{\"ok\":true}";
                }
            case "/shell/hide":
                return "{\"ok\":true}";
            case "/shell/snap":
                {
                    string p = Str(body, "path");
                    if (string.IsNullOrEmpty(p)) return "{\"ok\":false,\"error\":\"no path\"}";
                    snapState = "pending";
                    snapPath = p;
                    var swS = Stopwatch.StartNew();
                    while (snapState == "pending" && swS.ElapsedMilliseconds < 6000) Thread.Sleep(20);
                    return "{\"ok\":" + (snapState.StartsWith("done") ? "true" : "false") +
                           ",\"state\":\"" + snapState.Replace("\\", "/").Replace("\"", "'") + "\"}";
                }
            case "/shell/fullscreen":
                {
                    bool on = Has(body, "on") && Num(body, "on", "0") == "1";
                    fsRequest = on ? 1 : -1;
                    return "{\"ok\":true,\"on\":" + (on ? "true" : "false") + "}";
                }
            // ---- 调试专用：定位"全屏后页面层变白"到底是样式/置顶/尺寸哪一步弄坏的 ----
            case "/shell/fs2":      // 只改尺寸，不动窗口样式、不动 z 序
            case "/shell/fs3":      // 伪全屏 + TOPMOST
                {
                    bool on = Has(body, "on") && Num(body, "on", "0") == "1";
                    fsRequest2 = on ? 1 : -1;
                    fsMode2 = path == "/shell/fs3" ? 1 : 0;
                    return "{\"ok\":true,\"mode\":" + fsMode2 + ",\"on\":" + (on ? "true" : "false") + "}";
                }
            // ---- 调试：显示/隐藏页面层，用来分辨"黑的是主窗交换链还是页面层" ----
            case "/shell/showpage":
                {
                    bool on = !Has(body, "on") || Num(body, "on", "1") == "1";
                    if (hwndP != IntPtr.Zero) ShowWindow(hwndP, on ? 8 /*SW_SHOWNA*/ : 0 /*SW_HIDE*/);
                    return "{\"ok\":true,\"on\":" + (on ? "true" : "false") + "}";
                }
            // ---- 调试：从外壳内部触发最大化/还原（外部脚本不便操控窗口时用） ----
            case "/shell/max":
                {
                    // 走用户真正的路径（自绘动画），测试才能覆盖到动画落地后的状态
                    bool on = Has(body, "on") && Num(body, "on", "0") == "1";
                    PostUI(delegate () { if (on != IsZoomed(hwndW)) StartMaxAnim(on); });
                    return "{\"ok\":true}";
                }
            case "/diag":
                {
                    string wb = webBoundsStr;
                    int dr = 0;
                    try { if (dev != IntPtr.Zero) dr = GetDeviceRemovedReason(dev); } catch (Exception) { }
                    RECT pr = new RECT(), wr = new RECT();
                    if (hwndP != IntPtr.Zero) GetWindowRect(hwndP, out pr);
                    if (hwndW != IntPtr.Zero) GetWindowRect(hwndW, out wr);
                    return string.Format("{{\"ok\":true,\"cw\":{0},\"ch\":{1},\"web\":\"{2}\",\"webvis\":{3},\"dcomp\":{4},\"devremoved\":{5},\"commitHr\":{6},\"presentErr\":{7},\"frames\":{8},\"fs\":{9},\"zoom\":{10},\"anim\":{11},\"p\":\"{12}x{13}\",\"pxy\":\"{14},{15}\",\"wxy\":\"{16},{17}\",\"w\":\"{18}x{19}\",\"surf\":\"{20}\"}}",
                        cw, ch, wb, webReady ? "true" : "false", dcompG != IntPtr.Zero ? "true" : "false",
                        dr, lastCommitHr, presentErrCount, frameCount, fsOn ? "true" : "false",
                        IsZoomed(hwndW) ? "true" : "false", animOn ? "true" : "false",
                        pr.right - pr.left, pr.bottom - pr.top, pr.left, pr.top, wr.left, wr.top,
                        wr.right - wr.left, wr.bottom - wr.top, surface.Name);
                }
            // ---- 调试：把页面重新挂到一个全新的 DComp 视觉上 ----
            // 用来验证"白块 = WebView2 的组合面没跟着 resize 换面"，而不是页面真没画。
            case "/shell/reattach":
                {
                    string r = "skipped";
                    PostUI(delegate () { r = ReattachWebVisual(); });
                    var swR = Stopwatch.StartNew();
                    while (r == "skipped" && swR.ElapsedMilliseconds < 4000) Thread.Sleep(20);
                    return "{\"ok\":true,\"result\":\"" + r.Replace("\"", "'") + "\"}";
                }
            case "/shell/reload":
                {
                    string r = "skipped";
                    PostUI(delegate ()
                    {
                        try { web.CoreWebView2.Reload(); r = "reload-ok"; }
                        catch (Exception ex) { r = "err " + ex.Message; }
                    });
                    var swR = Stopwatch.StartNew();
                    while (r == "skipped" && swR.ElapsedMilliseconds < 4000) Thread.Sleep(20);
                    return "{\"ok\":true,\"result\":\"" + r.Replace("\"", "'") + "\"}";
                }
            // ---- 调试：把控制器藏一下再显示，逼 Chromium 重新产帧 ----
            case "/shell/vis":
                {
                    string r = "skipped";
                    PostUI(delegate ()
                    {
                        try
                        {
                            web.IsVisible = false;
                            web.Bounds = new Rectangle(0, 0, 1, 1);
                            web.Bounds = new Rectangle(0, 0, cw, ch);
                            web.IsVisible = true;
                            needCommitUntil = Environment.TickCount + 2000;
                            r = "vis-ok " + cw + "x" + ch;
                            Console.WriteLine("vis toggle -> {0}x{1}", cw, ch);
                        }
                        catch (Exception ex) { r = "err " + ex.Message; }
                    });
                    var swR = Stopwatch.StartNew();
                    while (r == "skipped" && swR.ElapsedMilliseconds < 4000) Thread.Sleep(20);
                    return "{\"ok\":true,\"result\":\"" + r.Replace("\"", "'") + "\"}";
                }
            // ---- 调试：只用页面侧 JS 逼一次重绘（比重载便宜） ----
            case "/shell/kick":
                {
                    string r = "skipped";
                    PostUI(delegate ()
                    {
                        try
                        {
                            string js = "(function(){var d=document.documentElement,s=d.style,o=s.transform;s.transform='translateZ(0)';" +
                                        "void d.offsetHeight;void document.body.offsetHeight;s.transform=o;" +
                                        "window.scrollBy(0,1);window.scrollBy(0,-1);" +
                                        "window.dispatchEvent(new Event('resize'));return window.innerWidth+'x'+window.innerHeight;})()";
                            web.CoreWebView2.ExecuteScriptAsync(js);
                            needCommitUntil = Environment.TickCount + 2000;
                            r = "kick-ok";
                            Console.WriteLine("kick js sent");
                        }
                        catch (Exception ex) { r = "err " + ex.Message; }
                    });
                    var swR = Stopwatch.StartNew();
                    while (r == "skipped" && swR.ElapsedMilliseconds < 4000) Thread.Sleep(20);
                    return "{\"ok\":true,\"result\":\"" + r.Replace("\"", "'") + "\"}";
                }
            // ---- 调试：改栅格化比例，逼 Chromium 重建 surface ----
            case "/shell/scale":
                {
                    string r = "skipped";
                    PostUI(delegate ()
                    {
                        try
                        {
                            web.RasterizationScale = 1.05;
                            web.Bounds = new Rectangle(0, 0, cw, ch);
                            web.RasterizationScale = 1.0;
                            needCommitUntil = Environment.TickCount + 2500;
                            r = "scale-ok " + cw + "x" + ch;
                            Console.WriteLine("scale bounce -> {0}x{1}", cw, ch);
                        }
                        catch (Exception ex) { r = "err " + ex.Message; }
                    });
                    var swR = Stopwatch.StartNew();
                    while (r == "skipped" && swR.ElapsedMilliseconds < 4000) Thread.Sleep(20);
                    return "{\"ok\":true,\"result\":\"" + r.Replace("\"", "'") + "\"}";
                }
            // ---- 调试：持续提交（验证"新 surface 出现得太晚，落在提交窗口之外"） ----
            case "/shell/commit":
                {
                    commitAlways = Has(body, "on") && Num(body, "on", "0") == "1";
                    Console.WriteLine("commitAlways={0}", commitAlways);
                    return "{\"ok\":true,\"commitAlways\":" + (commitAlways ? "true" : "false") + "}";
                }
            // ---- 调试：分两步、带延迟地藏一下再显示（Chromium 的可见性状态机需要分开两次） ----
            case "/shell/vis2":
                {
                    PostUI(delegate ()
                    {
                        try { web.IsVisible = false; Console.WriteLine("vis2 hide"); }
                        catch (Exception ex) { Console.WriteLine("vis2 hide err {0}", ex.Message); }
                    });
                    var t2 = new Thread(delegate ()
                    {
                        Thread.Sleep(500);
                        PostUI(delegate ()
                        {
                            try
                            {
                                web.Bounds = new Rectangle(0, 0, cw, ch);
                                web.IsVisible = true;
                                needCommitUntil = Environment.TickCount + 2500;
                                Console.WriteLine("vis2 show {0}x{1}", cw, ch);
                            }
                            catch (Exception ex) { Console.WriteLine("vis2 show err {0}", ex.Message); }
                        });
                    });
                    t2.IsBackground = true; t2.Start();
                    return "{\"ok\":true}";
                }
            // ---- 调试：通知控制器父窗口位置/尺寸变了（官方要求，很多"白块"就是漏了这句） ----
            case "/shell/notify":
                {
                    string r = "skipped";
                    PostUI(delegate ()
                    {
                        try
                        {
                            web.Bounds = new Rectangle(0, 0, cw, ch);
                            web.NotifyParentWindowPositionChanged();
                            needCommitUntil = Environment.TickCount + 2500;
                            r = "notify-ok " + cw + "x" + ch;
                            Console.WriteLine("notify -> {0}x{1}", cw, ch);
                        }
                        catch (Exception ex) { r = "err " + ex.Message; }
                    });
                    var swR = Stopwatch.StartNew();
                    while (r == "skipped" && swR.ElapsedMilliseconds < 4000) Thread.Sleep(20);
                    return "{\"ok\":true,\"result\":\"" + r.Replace("\"", "'") + "\"}";
                }
            case "/shutdown":
                quit = true;
                return "{\"ok\":true}";
            case "/mpvstatus":
                return "{\"ok\":true,\"running\":" + (curSrc != null ? "true" : "false") + ",\"paused\":" +
                       ((Prop("pause") == "yes") ? "true" : "false") + "}";
            case "/mpvpos":
                {
                    bool running = curSrc != null;
                    double pos = PropD("time-pos", 0), dur = PropD("duration", 0);
                    bool paused = Prop("pause") == "yes";
                    return string.Format(System.Globalization.CultureInfo.InvariantCulture,
                        "{{\"ok\":true,\"running\":{0},\"time\":{1:F3},\"duration\":{2:F3},\"paused\":{3}}}",
                        running ? "true" : "false", pos, dur, paused ? "true" : "false");
                }
            case "/mpvopen":
                {
                    string src = Str(body, "src");
                    double vol = double.Parse(Num(body, "volume", "100"), System.Globalization.CultureInfo.InvariantCulture);
                    if (string.IsNullOrEmpty(src) || !File.Exists(src))
                        return "{\"ok\":false,\"error\":\"文件不存在\"}";
                    RunMpv("stop");
                    curSrc = src;
                    wantSW = true;          // 主循环下一拍把交换链建出来（见 EnsureSwapChain）
                    SetVolume((int)vol);
                    int r = RunMpv("loadfile", src);
                    videoActive = true;
                    Dbg("mpvopen r={0} {1}", r, src);
                    return r < 0 ? "{\"ok\":false,\"error\":\"mpv 加载失败\"}" : "{\"ok\":true}";
                }
            case "/mpvclose":
                if (curSrc != null) RunMpv("stop");
                curSrc = null;
                videoActive = false;
                wantSW = false;     // 主循环会把交换链放掉，主窗回到画刷底色
                // 矩形归零：关掉视频后不再按旧矩形"占着一块视频区"。
                // 视频层的最后一帧本来就留在交换链上，只有页面视频态的洞才会把它露出来，
                // 洞由页面那侧控制；这里顺手把矩形清掉，避免任何路径下再按旧尺寸画。
                vw = 0; vh = 0; texDirty = true;
                return "{\"ok\":true}";
            case "/mpvcmd":
                {
                    string cmd = Str(body, "cmd");
                    if (cmd == "pause")
                        RunMpv("cycle", "pause");
                    else if (cmd == "seek")
                        RunMpv("seek", Num(body, "seconds", "0"), "relative");
                    else if (cmd == "seekabs")
                        RunMpv("seek", Num(body, "seconds", "0"), "absolute");
                    else if (cmd == "volume")
                        SetVolume((int)double.Parse(Num(body, "value", "100"), System.Globalization.CultureInfo.InvariantCulture));
                    return "{\"ok\":true}";
                }
            case "/mpvrect":
                return "{\"ok\":true,\"embedded\":true}";
            case "/shell/vrect":
                return "{\"ok\":true,\"vx\":" + vx + ",\"vy\":" + vy + ",\"vw\":" + vw + ",\"vh\":" + vh +
                       ",\"texW\":" + texW + ",\"texH\":" + texH + ",\"cw\":" + cw + ",\"ch\":" + ch + "}";
            case "/shell/cursor":
                {
                    /* 只用来回答"这次光标移动该不该算数"：光标不在窗口里、或窗口不在前台，
                       就不要让全屏控制栏冒出来。页面拿不到屏幕坐标与窗口矩形，只能由这边算。 */
                    POINT cp; GetCursorPos(out cp);
                    RECT wr; GetWindowRect(hwndW, out wr);
                    bool inside = cp.x >= wr.left && cp.x < wr.right && cp.y >= wr.top && cp.y < wr.bottom;
                    /* 点视频画面时焦点可能落在覆盖窗 P（它的句柄和 W 同类），
                       只认 W 的话控制栏永远出不来，所以两个都算"本程序在前台"。 */
                    IntPtr fgw = GetForegroundWindow();
                    bool fg = fgw == hwndW || (hwndP != IntPtr.Zero && fgw == hwndP);
                    return "{\"ok\":true,\"x\":" + cp.x + ",\"y\":" + cp.y +
                           ",\"inside\":" + (inside ? "true" : "false") +
                           ",\"fg\":" + (fg ? "true" : "false") + "}";
                }
            case "/mpvvolpopup":
                return "{\"ok\":true}";
            case "/mpvcursor":
                return "{\"ok\":true}";
            case "/mpvvolnative":
                return "{\"ok\":true,\"volume\":null}";
        }
        return "{\"ok\":false,\"error\":\"unknown path\"}";
    }

    static void SetVolume(int v)
    {
        wantVolume = Math.Max(0, Math.Min(100, v));
        RunMpv("set", "volume", wantVolume.ToString());
    }

    // ---------------- 启动 Python 服务 ----------------
    static string StartPython(string py, string launcher)
    {
        IntPtr rd, wr;
        var sa = new SECURITY_ATTRIBUTES();
        sa.nLength = Marshal.SizeOf(typeof(SECURITY_ATTRIBUTES));
        sa.bInheritHandle = true;
        if (!CreatePipe(out rd, out wr, ref sa, 0)) { Console.WriteLine("pipe fail"); return null; }
        SetHandleInformation(rd, 1, 0);

        var si = new STARTUPINFO();
        si.cb = Marshal.SizeOf(typeof(STARTUPINFO));
        si.dwFlags = 0x100;          // STARTF_USESTDHANDLES
        si.hStdOutput = wr;
        si.hStdError = wr;
        si.hStdInput = IntPtr.Zero;
        PROCESS_INFORMATION pi;
        string cmd = "\"" + py + "\" \"" + launcher + "\"";
        Dbg("spawn: {0}", cmd);
        if (!CreateProcessW(null, cmd, IntPtr.Zero, IntPtr.Zero, true, 0x08000000 /*CREATE_NO_WINDOW*/,
            IntPtr.Zero, Path.GetDirectoryName(launcher), ref si, out pi))
        {
            Console.WriteLine("spawn fail {0} (python={1})", Marshal.GetLastWin32Error(), py);
            return null;
        }
        CloseHandle(wr);
        // 把 python 服务挂进 Job：外壳正常退出、崩溃、被 taskkill，都会由内核连带杀掉它，
        // 不会再留一个占着 8765 的孤儿进程。
        try
        {
            if (jobKill == IntPtr.Zero) jobKill = CreateJobObjectW(IntPtr.Zero, null);
            if (jobKill != IntPtr.Zero)
            {
                var jl = new JOBOBJECT_EXTENDED_LIMIT_INFORMATION();
                jl.BasicLimitInformation.LimitFlags = 0x2000; // JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                int sz = Marshal.SizeOf(typeof(JOBOBJECT_EXTENDED_LIMIT_INFORMATION));
                IntPtr p = Marshal.AllocHGlobal(sz);
                try
                {
                    Marshal.StructureToPtr(jl, p, false);
                    bool okSet = SetInformationJobObject(jobKill, 9 /*ExtendedLimitInformation*/, p, (uint)sz);
                    bool okAsg = AssignProcessToJobObject(jobKill, pi.hProcess);
                    Console.WriteLine("job: set={0} assign={1} pid={2}", okSet, okAsg, pi.dwProcessId);
                }
                finally { Marshal.FreeHGlobal(p); }
            }
            else Console.WriteLine("job create fail {0}", Marshal.GetLastWin32Error());
        }
        catch (Exception ex) { Console.WriteLine("job err {0}", ex.Message); }
        var sb = new StringBuilder();
        var buf = new byte[4096];
        var sw = Stopwatch.StartNew();
        while (sw.ElapsedMilliseconds < 30000)
        {
            int n;
            if (!ReadFile(rd, buf, buf.Length, out n, IntPtr.Zero) || n <= 0) break;
            sb.Append(Encoding.UTF8.GetString(buf, 0, n));
            var m = Regex.Match(sb.ToString(), "PORT=(\\d+)");
            if (m.Success) return m.Groups[1].Value;
        }
        Console.WriteLine("python log: {0}", sb.ToString());
        return null;
    }

    [STAThread]
    static int Main(string[] argv)
    {
        string py = null, port = null;
        for (int i = 0; i < argv.Length; i++)
        {
            if (argv[i] == "--python" && i + 1 < argv.Length) py = argv[++i];
            else if (argv[i] == "--port" && i + 1 < argv.Length) port = argv[++i];
            else if (argv[i] == "--app" && i + 1 < argv.Length) appDir = argv[++i];
            else if (argv[i] == "--autoclose" && i + 1 < argv.Length) autoClose = double.Parse(argv[++i], System.Globalization.CultureInfo.InvariantCulture);
            else if (argv[i] == "--surface" && i + 1 < argv.Length) SelectSurface(argv[++i]);
        }
        // 环境变量兜底，方便不改启动脚本直接换实现试
        if (surface.Name == "forhwnd")
        {
            string env = Environment.GetEnvironmentVariable("PW_SURFACE");
            if (!string.IsNullOrEmpty(env)) SelectSurface(env);
        }
        // 不带参数双击也能跑：app 目录默认取 exe 的上一级（部署形态是 <PhotoWall>\shell\x.exe），
        // python 解释器默认读同目录 python_path.txt —— 让"双击 exe"和原来双击 PhotoWall.exe 一样省事。
        string exeDir = Path.GetDirectoryName(System.Reflection.Assembly.GetExecutingAssembly().Location);
        if (appDir == null || appDir.Length == 0)
        {
            string cand = Path.GetFullPath(Path.Combine(exeDir, ".."));
            appDir = cand;   // 部署形态：<app>\run\shell\x.exe → 上一级就是 run\
        }
        // 版本号仍以 tag_server.py 的 VERSION 为唯一来源（业务文件不改），
        // 外壳只在启动时读一次、拼进窗口标题，保持「标题带版本」的老习惯。
        try
        {
            string ts = Path.Combine(appDir, "tag_server.py");
            if (File.Exists(ts))
            {
                var vm = Regex.Match(File.ReadAllText(ts), "^VERSION\\s*=\\s*\"([^\"]+)\"", RegexOptions.Multiline);
                if (vm.Success) ver = vm.Groups[1].Value;
            }
        }
        catch (Exception) { }
        if (py == null)
        {
            string pf = Path.Combine(exeDir, "python_path.txt");
            if (File.Exists(pf))
            {
                string s = File.ReadAllText(pf).Trim();
                if (s.Length > 0)
                {
                    // 相对路径按 exe 所在目录解析（部署形态 run\shell\python_path.txt），
                    // 这样整个 PhotoWall 文件夹搬到哪都能跑，不绑某台机器的绝对路径。
                    if (!Path.IsPathRooted(s)) s = Path.GetFullPath(Path.Combine(exeDir, s));
                    if (File.Exists(s)) py = s;
                    else Console.WriteLine("python_path.txt 指向的解释器不存在: " + s);
                }
            }
        }
        var cssPath = Path.Combine(appDir, "shell_inject.css");
        var jsPath = Path.Combine(appDir, "shell_inject.js");
        if (File.Exists(cssPath)) injectCss = File.ReadAllText(cssPath, Encoding.UTF8);
        if (File.Exists(jsPath)) injectJs = File.ReadAllText(jsPath, Encoding.UTF8);

        // 启动时生成一次性 token，放到 app 目录给同目录的 Python 启动器读；
        // 每次启动都换，旧 token 自然失效。写不出来就不启用鉴权（不影响功能）。
        try
        {
            shellToken = Guid.NewGuid().ToString("N");
            File.WriteAllText(Path.Combine(appDir, ".shell_token"), shellToken, Encoding.ASCII);
        }
        catch (Exception ex) { Console.WriteLine("token write fail: " + ex.Message); shellToken = ""; }

        CoInitializeEx(IntPtr.Zero, 2);
        StartHttp();

        if (port == null)
        {
            // 最后兜底走 PATH（要求机器装了 Python）；缺失时下方 spawn fail 会报明确错误码。
            py = py ?? "pythonw.exe";
            port = StartPython(py, Path.Combine(appDir, "shell_launcher.py"));
        }
        if (port == null) { Console.WriteLine("拿不到服务端口，退出"); return 2; }
        url = "http://127.0.0.1:" + port + "/?v=" + DateTime.Now.Ticks;
        Console.WriteLine("url={0}", url);

        // ---- 主窗口 ----
        var wc = new WNDCLASSEX();
        wc.cbSize = (uint)Marshal.SizeOf(typeof(WNDCLASSEX));
        wc.style = 0x0023;
        procKeepAlive = new WndProc_t(WndProc);
        wc.lpfnWndProc = Marshal.GetFunctionPointerForDelegate(procKeepAlive);
        wc.hInstance = GetModuleHandleW(null);
        wc.hCursor = LoadCursorW(IntPtr.Zero, (IntPtr)32512);
        // 主窗自己要有底色：空闲时它没有交换链（见 EnsureSwapChain），整块靠这个画刷。
        // 没有画刷就是"未绘制"= 黑；任务栏悬停预览抓的正是这块，用户看到的就是预览窗全黑。
        wc.hbrBackground = CreateSolidBrush(0x00F3F3F3);   // 页面主背景同色：最大化换面的那 100 多毫秒里露出来的就是这块
        wc.lpszClassName = "PhotoWallShellWnd";
        Console.WriteLine("atom={0}", RegisterClassExW(ref wc));

        int style = unchecked((int)0x00CF0000);
        RECT rc = new RECT { left = 0, top = 0, right = 1400, bottom = 900 };
        AdjustWindowRectEx(ref rc, style, false, 0);
        hwndW = CreateWindowExW(0, "PhotoWallShellWnd", "照片墙 · 标签管理" + (ver.Length > 0 ? "  v" + ver : ""),
            style | 0x10000000, 90, 40, rc.right - rc.left, rc.bottom - rc.top,
            IntPtr.Zero, IntPtr.Zero, GetModuleHandleW(null), IntPtr.Zero);
        if (hwndW == IntPtr.Zero) { Console.WriteLine("window fail"); return 3; }
        // 标题栏要和页面里的白色面板一致（跟系统深色模式解耦），顺手把黑字和边框也定死，
        // 否则深色模式下会出现灰底 + 白字，和下面的浅色界面明显割裂。
        try
        {
            int dark = 0; DwmSetWindowAttribute(hwndW, 20 /*USE_IMMERSIVE_DARK_MODE*/, ref dark, 4);
            int capCol = 0x00FFFFFF; DwmSetWindowAttribute(hwndW, 35 /*CAPTION_COLOR*/, ref capCol, 4);
            int txtCol = 0x00000000; DwmSetWindowAttribute(hwndW, 36 /*TEXT_COLOR*/, ref txtCol, 4);
            int bdCol = 0x00FFFFFF; DwmSetWindowAttribute(hwndW, 34 /*BORDER_COLOR*/, ref bdCol, 4);
        }
        catch (Exception ex) { Console.WriteLine("dwm color err {0}", ex.Message); }
        // 这里先不显示窗口：D3D 设备、交换链、WebView2 环境初始化要一秒多，
        // 先把窗口显示出来，用户只能盯着一个还没有任何内容的空窗（观感就是"先空壳再加载"）。
        // 真正的 ShowWindow 挪到 Navigate 之后（见下面）：页面一开始加载才露面。
        UpdateWindow(hwndW);
        RECT cr; GetClientRect(hwndW, out cr); cw = cr.right; ch = cr.bottom;

        // ---- D3D + 10bit 交换链 ----
        IntPtr devCtxOut; int fl;
        int hr = D3D11CreateDevice(IntPtr.Zero, 1, IntPtr.Zero, 0x20,
            new int[] { 0xB100, 0xB000, 0xA100, 0xA000 }, 4, 7, out dev, out fl, out devCtxOut);
        devCtx = devCtxOut;
        Console.WriteLine("device hr=0x{0:X8} fl=0x{1:X}", hr, fl);
        Guid f2 = IID_IDXGIFactory2;
        CreateDXGIFactory1(ref f2, out factory);
        RecreateSwapChain();
        if (!InitMpv()) { Console.WriteLine("mpv init fail"); return 4; }

        // ---- 覆盖窗（owned by W，透明，无重定向位图）----
        int exP = 0x00200000 /*NOREDIRECTIONBITMAP*/ | 0x00000080 /*TOOLWINDOW*/;
        // owner 必须在 CreateWindowEx 的 hWndParent 里给，事后 SetWindowLongPtr 补是无效的：
        // 系统只在创建时建立 owned 关系并据此维持 z 序，事后补的 P 会被 W 压住。
        hwndP = CreateWindowExW(exP, "PhotoWallShellWnd", "page",
            unchecked((int)0x80000000) | 0x10000000, 0, 0, cw, ch,
            hwndW, IntPtr.Zero, GetModuleHandleW(null), IntPtr.Zero);
        SyncOverlay();
        ShowWindow(hwndP, 8);

        Guid git = IID_IDXGIDevice;
        IntPtr dxgiDev;
        Fn<QueryIface_t>(dev, 0)(dev, ref git, out dxgiDev);
        Guid dci = IID_IDCompositionDevice;
        IntPtr dcomp;
        hr = DCompositionCreateDevice(dxgiDev, ref dci, out dcomp);
        dcompG = dcomp;
        Console.WriteLine("dcomp hr=0x{0:X8}", hr);
        IntPtr target, rootVis, webVis;
        Fn<DcCreateTargetForHwnd_t>(dcomp, 6)(dcomp, hwndP, 1, out target);
        Fn<DcCreateVisual_t>(dcomp, 7)(dcomp, out rootVis);
        Fn<DcCreateVisual_t>(dcomp, 7)(dcomp, out webVis);
        Fn<SetRoot_t>(target, 3)(target, rootVis);
        Fn<AddVisual_t>(rootVis, 16)(rootVis, webVis, 0, IntPtr.Zero);
        rootVisV = rootVis; webVisV = webVis;
        var commit = Fn<Commit_t>(dcomp, 3);
        commit(dcomp);

        var envTask = CoreWebView2Environment.CreateAsync(null, Path.Combine(appDir, "..", "build", "wv2probe", "udf2"), null);
        WaitPump(envTask, 20000, "env");
        if (!envTask.IsCompleted || envTask.IsFaulted) { Console.WriteLine("env fail {0}", envTask.Exception); return 5; }
        var ctlTask = envTask.Result.CreateCoreWebView2CompositionControllerAsync(hwndP);
        WaitPump(ctlTask, 20000, "ctl");
        if (!ctlTask.IsCompleted || ctlTask.IsFaulted) { Console.WriteLine("ctl fail {0}", ctlTask.Exception); return 6; }
        web = ctlTask.Result;
        try { web.RootVisualTarget = Marshal.GetObjectForIUnknown(webVis); }
        catch (Exception ex) { Console.WriteLine("root visual fail {0}", ex.Message); return 7; }
        web.Bounds = new Rectangle(0, 0, cw, ch);
        webBoundsStr = cw + "x" + ch;
        web.RasterizationScale = 1.0;
        web.ShouldDetectMonitorScaleChanges = false;
        /* 必须是「完全透明」的页面底色 —— 这是 v1.1 视频链路的命门，别改成不透明：
           视频不在网页里，它是主窗 W 的那条 10bit 交换链；页面层 P 整块盖在 W 上面，
           靠 shell_inject.css 把 html/#lb/.lbmain/#mpvbox 让空 + js 给 #__pwback
           上 clip-path 挖洞，画面才从洞里透上来。一旦这里给不透明色（试过 #F5F5F5），
           整块网页面变成实心，洞就没了，视频只剩声音、画面全被盖掉。
           改尺寸时新合成面"透明 → 露出 W"不会发黑：W 空闲时没有交换链，画的是
           窗口类画刷 #F5F5F5（见 wantSW 注释），透出来本来就是浅灰。 */
        web.DefaultBackgroundColor = Color.FromArgb(0, 0, 0, 0);
        web.IsVisible = true;
        webReady = true;
        web.CoreWebView2.NavigationCompleted += delegate (object s, CoreWebView2NavigationCompletedEventArgs e)
        {
            navDone = true;
            Console.WriteLine("nav completed ok={0}", e.IsSuccess);
            // 首屏就绪后主动把键盘焦点交给网页，用户不必先点一下才能用快捷键
            PostUI(delegate ()
            {
                try { web.MoveFocus(CoreWebView2MoveFocusReason.Programmatic); }
                catch (Exception ex) { Console.WriteLine("movefocus err {0}", ex.Message); }
                // 每次导航完成都补注入：页面自己 reload / 跳转后注入不会跟着丢，
                // 否则底色、灯箱开洞、滚动步长这些都会在重载后失效。
                try
                {
                    if (injectCss.Length > 0)
                    {
                        string cssJs = "(function(){var s=document.getElementById('__pwstyle');if(!s){s=document.createElement('style');s.id='__pwstyle';(document.head||document.documentElement).appendChild(s);}s.textContent=" + JsonStr(injectCss) + ";})()";
                        web.CoreWebView2.ExecuteScriptAsync(cssJs);
                    }
                    if (injectJs.Length > 0) web.CoreWebView2.ExecuteScriptAsync(injectJs);
                    Console.WriteLine("injected css={0} js={1}", injectCss.Length, injectJs.Length);
                }
                catch (Exception ex) { Console.WriteLine("inject fail {0}", ex.Message); }
            });
        };
        web.CoreWebView2.Navigate(url);
        // 页面开始加载了才把窗口放出来：前面那段设备/交换链/WebView2 初始化的空白期，
        // 用户根本不会看到（窗口还藏着），露面的第一帧已经是页面骨架甚至首屏缩略图。
        ShowWindow(hwndW, 5 /*SW_SHOW*/);
        SetForegroundWindow(hwndW);   // 双击启动时抢前台；系统前台锁拦下也无害
        commit(dcomp);

        // ---- 主循环 ----
        var swRender = Stopwatch.StartNew();
        int frames = 0;

        while (!quit)
        {
            PumpMessages();
            PumpDrag();
            TickMaxAnim();
            /* 兜底：动画期间主窗是隐藏的，万一 TickMaxAnim 没走到 Finish（异常/消息循环卡住），
               窗口会一直看不见。超过 1.5s 还没落地就强制把它放出来。 */
            if (animOn && unchecked(Environment.TickCount - animT0) > 1500)
            {
                animOn = false; minAnim = false;
                if (hwndW != IntPtr.Zero) ShowWindow(hwndW, 8 /*SW_SHOWNA*/);
                if (hwndP != IntPtr.Zero && pHidden) { ShowWindow(hwndP, 8); pHidden = false; }
                SnapHide();
                SetTransitionsDisabled(false);
            }
            if (animShowPAt != 0 && unchecked(Environment.TickCount - animShowPAt) >= 0)
            {
                animShowPAt = 0;
                if (animSnap != null) { animSnap.Dispose(); animSnap = null; }
                if (hwndP != IntPtr.Zero && pHidden)
                {
                    ShowWindow(hwndP, 8 /*SW_SHOWNA*/);
                    pHidden = false;
                }
                InvalidateRect(hwndW, IntPtr.Zero, true);
                SyncOverlay();
                HardRepaintWeb("anim-snap-off");
                needCommitUntil = Environment.TickCount + 900;
            }
            if (snapOffAt != 0 && unchecked(Environment.TickCount - snapOffAt) >= 0)
            {
                /* 硬切而不是渐隐：快照是"旧布局被拉伸"，页面是"新布局"，两层内容位置对不上，
                   交叉淡化时网格线会叠出重影，比直接切脏得多。等页面出帧再切，视觉上就是"变清晰"。 */
                SnapHide();
            }
            // 快照在演或在等页面出帧的整段时间里，每帧把它钉回 topmost 最前：
            // 主窗一旦被显示（或本身是 topmost），就会把快照盖住，露出没画完的页面。
            if (hwndSnap != IntPtr.Zero && snapAnimating)
                SetWindowPos(hwndSnap, (IntPtr)(-1), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010);
            if (transitionsOffUntil != 0 && unchecked(Environment.TickCount - transitionsOffUntil) >= 0)
            {
                transitionsOffUntil = 0;
                SetTransitionsDisabled(false);   // 还回去：最小化回缩到任务栏的动画照常
            }
            // 视频开/关时增删主窗交换链（空闲时不要它，原因见 wantSW 注释）
            if (wantSW && !surface.HasTarget) surface.Ensure(cw, ch);
            else if (!wantSW && surface.HasTarget)
            {
                surface.Release();
                InvalidateRect(hwndW, IntPtr.Zero, true);   // 回到画刷底色
            }
            // 最小化/最大化动画结束后 WebView2 会再换一次合成面，这里补一次强制重绘，
            // 免得动画停在白板 + 右边一条黑底（用户第 8、9 项）。
            if (repaintAt != 0 && unchecked(Environment.TickCount - repaintAt) >= 0)
            {
                repaintAt = 0;
                ForceWebRepaint("anim-end");
            }
            if (resizePending && (Environment.TickCount - lastResizeTick) >= 100)
            {
                resizePending = false;
                lastResizeTick = Environment.TickCount;
                RecreateSwapChain();            }
            if (!IsWindow(hwndW)) break;
            if (swRender.Elapsed.TotalSeconds > autoClose) break;

            if (fsRequest != 0) { int w = fsRequest; fsRequest = 0; ApplyFullscreen(w); }
            if (fsRequest2 != 0) { int w2 = fsRequest2; fsRequest2 = 0; PseudoFullscreen(w2 > 0, fsMode2 == 1); }

            // 尺寸变化后的提交窗口：让 WebView2 换面完成后再提交，页面层才不会黑掉。
            if (commitAlways || (needCommitUntil != 0 && unchecked(Environment.TickCount - needCommitUntil) < 0))
            {
                if (dcomp != IntPtr.Zero) lastCommitHr = Fn<Commit_t>(dcomp, 3)(dcomp);
            }

            // 自愈：拖动改尺寸时 web.Bounds 的赋值可能被中途异常丢掉，页面就停在某个
            // 中间尺寸上（窗口边上一大片空）。主循环里发现不一致就补一次。
            if (web != null && webReady && hwndP != IntPtr.Zero)
            {
                try
                {
                    Rectangle wb = web.Bounds;
                    if (wb.Width != cw || wb.Height != ch)
                    {
                        web.Bounds = new Rectangle(0, 0, cw, ch);
                        needCommitUntil = Environment.TickCount + 600;
                        Dbg("bounds heal {0}x{1} -> {2}x{3}", wb.Width, wb.Height, cw, ch);
                    }
                }
                catch (Exception) { }
            }

            // Composition 模式下 WebView2 不会自己去要键盘焦点，页面就收不到 keydown。
            // 这里盯"前台窗口切到 P 的那一下"补一次 MoveFocus：用户点一下网页，键盘就活了。
            // 只在切换沿触发 —— 每次点击都调会把用户刚点进输入框的焦点顶掉。
            {
                IntPtr fg = GetForegroundWindow();
                if (fg != lastFg)
                {
                    Dbg("fg -> {0} (W={1} P={2})", fg, hwndW, hwndP);
                    lastFg = fg;
                    // W 一被激活就把 P 重新插回它上方，保证下一次点击落到网页而不是视频窗
                    SyncOverlay();
                    if (fg == hwndP && web != null)
                    {
                        PostUI(delegate ()
                        {
                                try { web.MoveFocus(CoreWebView2MoveFocusReason.Programmatic); Dbg("movefocus ok"); }
                            catch (Exception ex) { Console.WriteLine("movefocus err {0}", ex.Message); }
                        });
                    }
                }
            }

            bool rendered = false;
            if (curSrc != null)
            {
                /* 纹理尺寸要能跟上 vw/vh：视频暂停或播完后 mpv 不再推新帧，
                   只靠 (upd&1) 就永远停在旧尺寸（进出沉浸时画面边缘留黑）。
                   但也不能每帧无条件重建 —— 设备一丢会变成每帧失败重试直接崩。
                   折中：有帧、或 rect 真的变过（texDirty）时才重建一次。 */
                ulong upd = mpv_render_context_update(rctx);
                if ((upd & 1) != 0 || texDirty)
                {
                    texDirty = false;
                    IntPtr rt = surface.RenderTarget(vw, vh);
                    if (rt != IntPtr.Zero)
                    {
                        int r = mpv_render_context_render(rctx, fboParams);
                        if (r < 0) { Console.WriteLine("render err {0}", r); }
                        else if (surface.PresentFrame(rt, vx, vy))
                        {
                            frames++;
                            presentErrCount = presentErr; frameCount = frames;
                            rendered = true;
                        }
                    }
                }
            }
            // 空闲（看图/无视频）时没必要 250 次/秒地空转消息泵；16ms 足够跟手且省电。
            // 动画期间走 6ms，165ms 里能出 20 多帧，肉眼是连续放大而不是跳格。
            if (!rendered) Thread.Sleep(animOn ? 6 : 16);
            else if (frames % 120 == 0 && curSrc != null) Dbg("frames={0} {1:F1}s hwdec={2}", frames, swRender.Elapsed.TotalSeconds, Prop("hwdec-current"));
        }

        // 关闭体感：退出路径里 web.Close() 实测只要 8ms，用户感知到的「卡一下」是
        // WebView2 多进程树 + pythonw 子进程回收（约 0.45s）叠加在可见窗口上。
        // 先把两个窗口藏掉——界面立即消失，进程树回收转到后台不可见处进行。
        try { if (hwndW != IntPtr.Zero) ShowWindow(hwndW, 0 /*SW_HIDE*/); } catch (Exception) { }
        try { if (hwndP != IntPtr.Zero) ShowWindow(hwndP, 0 /*SW_HIDE*/); } catch (Exception) { }
        var swExit = Stopwatch.StartNew();
        try { if (web != null) web.Close(); } catch (Exception) { }
        Dbg("exit web.Close {0}ms", swExit.ElapsedMilliseconds);
        Console.WriteLine("exit frames={0} presentErr={1} total={2}ms", frames, presentErr, swExit.ElapsedMilliseconds);
        return 0;
    }

    static string JsonStr(string s)
    {
        var sb = new StringBuilder("\"");
        foreach (char c in s)
        {
            if (c == '"' || c == '\\') sb.Append('\\').Append(c);
            else if (c == '\n') sb.Append("\\n");
            else if (c == '\r') sb.Append("\\r");
            else if (c == '\t') sb.Append("\\t");
            else if (c < ' ') sb.Append(' ');
            else sb.Append(c);
        }
        return sb.Append('"').ToString();
    }

    static void WaitPump<T>(System.Threading.Tasks.Task<T> t, int ms, string label)
    {
        var sw = Stopwatch.StartNew();
        while (!t.IsCompleted && sw.ElapsedMilliseconds < ms) { PumpMessages(); Thread.Sleep(10); }
        Console.WriteLine("{0}: done={1} fault={2}", label, t.IsCompleted, t.IsFaulted);
    }
}
