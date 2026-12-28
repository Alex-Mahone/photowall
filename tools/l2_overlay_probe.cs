// 探针 L2：验证「10bit 独立窗口 + 无边框透明置顶 WebView2 覆盖窗」能否真正叠住视频
// 结构：
//   窗口 A = 普通顶层窗 + CreateSwapChainForHwnd + R10G10B10A2 flip 交换链 + libmpv 渲染
//   窗口 B = WS_EX_NOREDIRECTIONBITMAP | WS_EX_TOPMOST 弹出窗，DComp 视觉树 + WebView2 CompositionController
// 要验证的三件事：
//   1. 透明是否真透明（视频能透过网页的空白区域看到）
//   2. 网页是否真的压在视频之上（层级由 DWM 按顶层窗口处理）
//   3. 点击是否还能进到网页（覆盖窗自己的消息 → SendMouseInput）
// 编译：csc /nologo /platform:x64 /r:System.Drawing.dll /r:System.Core.dll ^
//        "/r:<repo>\build\wv2probe\lib\net462\Microsoft.Web.WebView2.Core.dll" ^
//        /out:<repo>\build\tb\l2.exe <repo>\tools\l2_overlay_probe.cs

using System;
using System.Drawing;
using System.Drawing.Imaging;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Web.WebView2.Core;

static class L2
{
    const string MPV = "libmpv-2.dll";

    // ---------------- libmpv ----------------
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern IntPtr mpv_create();
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern int mpv_initialize(IntPtr ctx);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern int mpv_set_option_string(IntPtr ctx, string k, string v);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern int mpv_command(IntPtr ctx, IntPtr args);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern IntPtr mpv_wait_event(IntPtr ctx, double t);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern IntPtr mpv_get_property_string(IntPtr ctx, string n);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern void mpv_free(IntPtr p);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern int mpv_render_context_create(out IntPtr r, IntPtr ctx, IntPtr prm);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern int mpv_render_context_render(IntPtr r, IntPtr prm);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern ulong mpv_render_context_update(IntPtr r);

    [StructLayout(LayoutKind.Sequential)] struct RenderParam { public int type; public IntPtr data; }
    [StructLayout(LayoutKind.Sequential)] struct MpvEvent { public int eventId; public int error; public ulong reply; public IntPtr data; }

    // ---------------- d3d / dxgi / dcomp ----------------
    [DllImport("d3d11.dll")] static extern int D3D11CreateDevice(IntPtr a, int dt, IntPtr sw, uint f,
        int[] fls, uint n, uint sdk, out IntPtr dev, out int fl, out IntPtr ctx);
    [DllImport("dxgi.dll")] static extern int CreateDXGIFactory1(ref Guid riid, out IntPtr factory);
    [DllImport("dcomp.dll")] static extern int DCompositionCreateDevice(IntPtr dxgiDev, ref Guid iid, out IntPtr dcomp);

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

    delegate int QueryIface_t(IntPtr self, ref Guid iid, out IntPtr p);
    delegate int CreateTex2D_t(IntPtr self, ref Tex2DDesc d, IntPtr init, out IntPtr tex);
    delegate void CopyRes_t(IntPtr self, IntPtr dst, IntPtr src);
    delegate int CreateSwapChainForHwnd_t(IntPtr self, IntPtr dev, IntPtr hwnd, ref SwapChainDesc1 d, IntPtr fs, IntPtr restrict, out IntPtr sc);
    delegate int Present_t(IntPtr self, uint sync, uint flags);
    delegate int GetBuffer_t(IntPtr self, uint index, ref Guid iid, out IntPtr surface);
    delegate int DcCreateTargetForHwnd_t(IntPtr self, IntPtr hwnd, int topmost, out IntPtr target);
    delegate int DcCreateVisual_t(IntPtr self, out IntPtr visual);
    delegate int Commit_t(IntPtr self);
    delegate int SetRoot_t(IntPtr self, IntPtr visual);
    delegate int AddVisual_t(IntPtr self, IntPtr visual, int insertAbove, IntPtr reference);

    static readonly Guid IID_IDXGIFactory2 = new Guid("50c83a1c-e072-4c48-87b0-3630fa36a6d0");
    static readonly Guid IID_ID3D11Texture2D = new Guid("6f15aaf2-d208-4e89-9ab4-489535d34f9c");
    static readonly Guid IID_IDXGIDevice = new Guid("54ec77fa-1377-44e6-8c32-88fd5f44c84c");
    static readonly Guid IID_IDCompositionDevice = new Guid("c37ea93a-e7aa-450d-b16f-9746cb0407f3");

    const uint FMT_R10G10B10A2 = 24;
    const uint SWAP_EFFECT_FLIP_SEQUENTIAL = 3;

    // ---------------- user32 ----------------
    [StructLayout(LayoutKind.Sequential)] struct RECT { public int left, top, right, bottom; }
    [StructLayout(LayoutKind.Sequential)] struct POINT { public int x, y; }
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

    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern ushort RegisterClassExW(ref WNDCLASSEX c);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    static extern IntPtr CreateWindowExW(int ex, string cls, string name, int style, int x, int y, int w, int h,
        IntPtr parent, IntPtr menu, IntPtr inst, IntPtr prm);
    [DllImport("user32.dll")] static extern IntPtr DefWindowProcW(IntPtr h, uint m, IntPtr w, IntPtr l);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern IntPtr LoadCursorW(IntPtr inst, IntPtr name);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode)] static extern IntPtr GetModuleHandleW(string n);
    [DllImport("user32.dll")] static extern bool ShowWindow(IntPtr h, int c);
    [DllImport("user32.dll")] static extern bool UpdateWindow(IntPtr h);
    [DllImport("user32.dll")] static extern bool PeekMessageW(out MSG m, IntPtr h, uint a, uint b, uint r);
    [DllImport("user32.dll")] static extern bool TranslateMessage(ref MSG m);
    [DllImport("user32.dll")] static extern IntPtr DispatchMessageW(ref MSG m);
    [DllImport("user32.dll")] static extern bool IsWindow(IntPtr h);
    [DllImport("user32.dll")] static extern bool GetClientRect(IntPtr h, out RECT r);
    [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr h, out RECT r);
    [DllImport("user32.dll")] static extern bool AdjustWindowRectEx(ref RECT r, int style, bool menu, int ex);
    [DllImport("user32.dll")] static extern bool ClientToScreen(IntPtr h, ref POINT p);
    [DllImport("user32.dll")] static extern bool ScreenToClient(IntPtr h, ref POINT p);
    [DllImport("user32.dll")] static extern bool SetWindowPos(IntPtr h, IntPtr after, int x, int y, int cx, int cy, uint flags);
    [DllImport("user32.dll")] static extern bool SetForegroundWindow(IntPtr h);
    [DllImport("user32.dll")] static extern bool SetCursorPos(int x, int y);
    [DllImport("user32.dll")] static extern void mouse_event(uint f, int dx, int dy, uint d, IntPtr e);
    [DllImport("ole32.dll")] static extern int CoInitializeEx(IntPtr p, int flags);

    const int WM_DESTROY = 0x0002, WM_CLOSE = 0x0010, WM_NCHITTEST = 0x0084;
    const int WM_MOUSEMOVE = 0x0200, WM_LBUTTONDOWN = 0x0201, WM_LBUTTONUP = 0x0202, WM_MOUSEWHEEL = 0x020A;
    const int HTTRANSPARENT = -1, HTCLIENT = 1;

    // ---------------- 状态 ----------------
    static bool quit = false;
    static CoreWebView2CompositionController web;
    static WndProc_t procKeepAlive;
    static IntPtr hwndVideo, hwndOverlay;
    static int cw, ch;              // 视频客户区
    static int nMove, nDown, nUp, nErr;
    static int nVidDown, nVidMove;
    static int barH = 132, badgeX = 24, badgeY = 22, badgeW = 470, badgeH = 64;
    static string shotPath;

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
    static int RunMpv(IntPtr mpv, params string[] parts)
    {
        IntPtr[] arr = new IntPtr[parts.Length + 1];
        for (int i = 0; i < parts.Length; i++) arr[i] = StrPtr(parts[i]);
        GCHandle g = GCHandle.Alloc(arr, GCHandleType.Pinned);
        int r = mpv_command(mpv, g.AddrOfPinnedObject());
        g.Free();
        for (int i = 0; i < parts.Length; i++) Marshal.FreeHGlobal(arr[i]);
        return r;
    }
    static string GetProp(IntPtr mpv, string n)
    {
        IntPtr p = mpv_get_property_string(mpv, n);
        if (p == IntPtr.Zero) return null;
        string s = Marshal.PtrToStringAnsi(p);
        mpv_free(p);
        return s;
    }

    // 覆盖窗里"可点"的区域：底部控制条 + 左上角徽标，其余交给下层窗口
    static int HitTest(IntPtr h, IntPtr l)
    {
        long lp = l.ToInt64();
        POINT p; p.x = (short)(lp & 0xFFFF); p.y = (short)((lp >> 16) & 0xFFFF);
        ScreenToClient(h, ref p);
        RECT cr; GetClientRect(h, out cr);
        int w = cr.right, hh = cr.bottom;
        bool inBar = p.y >= hh - barH && p.y < hh && p.x >= 0 && p.x < w;
        bool inBadge = p.x >= badgeX && p.x < badgeX + badgeW && p.y >= badgeY && p.y < badgeY + badgeH;
        if (inBar || inBadge) return HTCLIENT;
        return HTTRANSPARENT;
    }

    static IntPtr WndProc(IntPtr h, uint m, IntPtr w, IntPtr l)
    {
        if (h == hwndOverlay)
        {
            switch (m)
            {
                case WM_NCHITTEST:
                    return (IntPtr)HitTest(h, l);
                case WM_MOUSEMOVE: case WM_LBUTTONDOWN: case WM_LBUTTONUP: case WM_MOUSEWHEEL:
                    ForwardMouse(m, w, l);
                    return IntPtr.Zero;
                case WM_CLOSE:
                    quit = true; return IntPtr.Zero;
            }
            return DefWindowProcW(h, m, w, l);
        }
        switch (m)
        {
            case WM_LBUTTONDOWN: nVidDown++; break;   // 统计：透明区点击是否穿透到了视频窗
            case WM_MOUSEMOVE: nVidMove++; break;
            case WM_DESTROY: case WM_CLOSE:
                quit = true; return IntPtr.Zero;
        }
        return DefWindowProcW(h, m, w, l);
    }

    [DllImport("user32.dll")] static extern IntPtr WindowFromPoint(POINT p);
    [DllImport("user32.dll")] static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] static extern bool GetCursorPos(out POINT p);

    static void PumpMessages()
    {
        MSG m;
        while (PeekMessageW(out m, IntPtr.Zero, 0, 0, 1))
        {
            TranslateMessage(ref m);
            DispatchMessageW(ref m);
        }
        if (!IsWindow(hwndVideo)) quit = true;
    }

    static void ForwardMouse(uint msg, IntPtr w, IntPtr l)
    {
        if (web == null) return;
        try
        {
            long lp = l.ToInt64();
            var pt = new Point((short)(lp & 0xFFFF), (short)((lp >> 16) & 0xFFFF));
            switch (msg)
            {
                case WM_MOUSEMOVE: nMove++; web.SendMouseInput(CoreWebView2MouseEventKind.Move, CoreWebView2MouseEventVirtualKeys.None, 0, pt); break;
                case WM_LBUTTONDOWN: nDown++; web.SendMouseInput(CoreWebView2MouseEventKind.LeftButtonDown, CoreWebView2MouseEventVirtualKeys.None, 0, pt); break;
                case WM_LBUTTONUP: nUp++; web.SendMouseInput(CoreWebView2MouseEventKind.LeftButtonUp, CoreWebView2MouseEventVirtualKeys.None, 0, pt); break;
                case WM_MOUSEWHEEL:
                    int delta = (short)((w.ToInt64() >> 16) & 0xFFFF);
                    web.SendMouseInput(CoreWebView2MouseEventKind.Wheel, CoreWebView2MouseEventVirtualKeys.None, unchecked((uint)delta), pt);
                    break;
            }
        }
        catch (Exception ex) { nErr++; Console.WriteLine("fwd err {0}: {1}", msg.ToString("X"), ex.Message); }
    }

    // 让覆盖窗跟随视频窗客户区（模拟外壳里必须做的窗口同步）
    static void SyncOverlay()
    {
        POINT p; p.x = 0; p.y = 0;
        ClientToScreen(hwndVideo, ref p);
        SetWindowPos(hwndOverlay, IntPtr.Zero, p.x, p.y, cw, ch, 0x0010 /*NOACTIVATE*/ | 0x0004 /*NOZORDER*/);
    }

    static void Shot(int x, int y, int w, int h, string path)
    {
        using (var bmp = new Bitmap(w, h))
        {
            using (var g = Graphics.FromImage(bmp)) g.CopyFromScreen(x, y, 0, 0, new Size(w, h));
            bmp.Save(path, ImageFormat.Png);
        }
        Console.WriteLine("shot -> {0}", path);
    }

    [STAThread]
    static int Main(string[] argv)
    {
        string file = argv.Length > 0 ? argv[0] :
            @"C:\Users\Jeff\Pictures\整理库\02_拍摄视频\2015\2015-12\IMG_E0085.MOV";
        double secs = argv.Length > 2 ? double.Parse(argv[1]) : 14.0;
        shotPath = argv.Length > 3 ? argv[2] : @"C:\Users\Jeff\Code\projects\photowall\build\tb\l2_shot.png";

        Console.WriteLine("CoInitializeEx hr=0x{0:X8}", CoInitializeEx(IntPtr.Zero, 2));

        var wc = new WNDCLASSEX();
        wc.cbSize = (uint)Marshal.SizeOf(typeof(WNDCLASSEX));
        wc.style = 0x0003;
        procKeepAlive = new WndProc_t(WndProc);
        wc.lpfnWndProc = Marshal.GetFunctionPointerForDelegate(procKeepAlive);
        wc.hInstance = GetModuleHandleW(null);
        wc.hCursor = LoadCursorW(IntPtr.Zero, (IntPtr)32512);
        wc.hbrBackground = (IntPtr)6;
        wc.lpszClassName = "PhotoWallProbeL2";
        Console.WriteLine("RegisterClassExW atom={0}", RegisterClassExW(ref wc));

        int W = 1280, H = 720;
        int style = unchecked((int)0x00CF0000);
        RECT rc = new RECT { left = 0, top = 0, right = W, bottom = H };
        AdjustWindowRectEx(ref rc, style, false, 0);
        hwndVideo = CreateWindowExW(0, "PhotoWallProbeL2", "L2 · 10bit 交换链 + 透明置顶 WebView2 覆盖窗",
            style | 0x10000000, 80, 60, rc.right - rc.left, rc.bottom - rc.top,
            IntPtr.Zero, IntPtr.Zero, GetModuleHandleW(null), IntPtr.Zero);
        if (hwndVideo == IntPtr.Zero) { Console.WriteLine("video window fail {0}", Marshal.GetLastWin32Error()); return 2; }
        ShowWindow(hwndVideo, 5); UpdateWindow(hwndVideo);
        RECT cr; GetClientRect(hwndVideo, out cr);
        cw = cr.right; ch = cr.bottom;
        Console.WriteLine("video hwnd={0} client={1}x{2}", hwndVideo, cw, ch);

        // ---- D3D11 ----
        IntPtr dev, devCtx; int fl;
        int hr = D3D11CreateDevice(IntPtr.Zero, 1, IntPtr.Zero, 0x20,
            new int[] { 0xB100, 0xB000, 0xA100, 0xA000 }, 4, 7, out dev, out fl, out devCtx);
        Console.WriteLine("D3D11CreateDevice hr=0x{0:X8} fl=0x{1:X}", hr, fl);
        if (hr < 0) return 3;

        // ---- 10bit 交换链（ForHwnd，flip）----
        IntPtr factory; Guid f2 = IID_IDXGIFactory2;
        hr = CreateDXGIFactory1(ref f2, out factory);
        Console.WriteLine("CreateDXGIFactory1 hr=0x{0:X8}", hr);
        if (hr < 0) return 4;
        var scd = new SwapChainDesc1
        {
            Width = (uint)cw, Height = (uint)ch, Format = FMT_R10G10B10A2, Stereo = 0,
            Sample = new SampleDesc { Count = 1, Quality = 0 },
            BufferUsage = 0x20, BufferCount = 2, Scaling = 0,
            SwapEffect = SWAP_EFFECT_FLIP_SEQUENTIAL, AlphaMode = 0, Flags = 0
        };
        IntPtr sc;
        hr = Fn<CreateSwapChainForHwnd_t>(factory, 15)(factory, dev, hwndVideo, ref scd, IntPtr.Zero, IntPtr.Zero, out sc);
        Console.WriteLine("CreateSwapChainForHwnd(R10G10B10A2) hr=0x{0:X8} sc={1}", hr, sc);
        if (hr < 0) return 5;
        var present = Fn<Present_t>(sc, 8);
        var getBuffer = Fn<GetBuffer_t>(sc, 9);
        var copyRes = Fn<CopyRes_t>(devCtx, 47);

        var rtDesc = new Tex2DDesc
        {
            Width = (uint)cw, Height = (uint)ch, MipLevels = 1, ArraySize = 1, Format = FMT_R10G10B10A2,
            Sample = new SampleDesc { Count = 1, Quality = 0 },
            Usage = 0, BindFlags = 0x20 | 0x8, CPUAccessFlags = 0, MiscFlags = 0
        };
        IntPtr texRT;
        hr = Fn<CreateTex2D_t>(dev, 5)(dev, ref rtDesc, IntPtr.Zero, out texRT);
        Console.WriteLine("CreateTexture2D(10bit RT) hr=0x{0:X8}", hr);
        if (hr < 0) return 6;

        // ---- 覆盖窗（透明、置顶、无重定向位图）----
        int exStyle = 0x00000008 /*TOPMOST*/ | 0x00200000 /*NOREDIRECTIONBITMAP*/ | 0x00000080 /*TOOLWINDOW*/;
        hwndOverlay = CreateWindowExW(exStyle, "PhotoWallProbeL2", "overlay",
            unchecked((int)0x80000000) /*WS_POPUP*/ | 0x10000000 /*WS_VISIBLE*/,
            80, 60, cw, ch, IntPtr.Zero, IntPtr.Zero, GetModuleHandleW(null), IntPtr.Zero);
        if (hwndOverlay == IntPtr.Zero) { Console.WriteLine("overlay window fail {0}", Marshal.GetLastWin32Error()); return 7; }
        SyncOverlay();
        ShowWindow(hwndOverlay, 8 /*SW_SHOWNA*/);

        Guid git = IID_IDXGIDevice;
        IntPtr dxgiDev;
        if (Fn<QueryIface_t>(dev, 0)(dev, ref git, out dxgiDev) < 0) return 8;
        Guid dci = IID_IDCompositionDevice;
        IntPtr dcomp;
        hr = DCompositionCreateDevice(dxgiDev, ref dci, out dcomp);
        Console.WriteLine("DCompositionCreateDevice hr=0x{0:X8}", hr);
        if (hr < 0) return 9;

        IntPtr target, rootVis, webVis;
        Fn<DcCreateTargetForHwnd_t>(dcomp, 6)(dcomp, hwndOverlay, 1, out target);
        Fn<DcCreateVisual_t>(dcomp, 7)(dcomp, out rootVis);
        Fn<DcCreateVisual_t>(dcomp, 7)(dcomp, out webVis);
        Fn<SetRoot_t>(target, 3)(target, rootVis);
        Fn<AddVisual_t>(rootVis, 16)(rootVis, webVis, 0, IntPtr.Zero);
        var commit = Fn<Commit_t>(dcomp, 3);
        commit(dcomp);

        var envTask = CoreWebView2Environment.CreateAsync(null, @"C:\Users\Jeff\Code\projects\photowall\build\wv2probe\udf2", null);
        WaitPump(envTask, 20000, "env");
        if (!envTask.IsCompleted || envTask.IsFaulted) { Console.WriteLine("env fail: {0}", envTask.Exception); return 10; }
        var env = envTask.Result;
        Console.WriteLine("runtime={0}", env.BrowserVersionString);

        var ctlTask = env.CreateCoreWebView2CompositionControllerAsync(hwndOverlay);
        WaitPump(ctlTask, 20000, "controller");
        if (!ctlTask.IsCompleted || ctlTask.IsFaulted) { Console.WriteLine("controller fail: {0}", ctlTask.Exception); return 11; }
        web = ctlTask.Result;
        try
        {
            web.RootVisualTarget = Marshal.GetObjectForIUnknown(webVis);
            Console.WriteLine("RootVisualTarget ok");
        }
        catch (Exception ex) { Console.WriteLine("RootVisualTarget fail: {0}", ex.Message); return 12; }

        web.Bounds = new Rectangle(0, 0, cw, ch);
        web.RasterizationScale = 1.0;
        web.ShouldDetectMonitorScaleChanges = false;
        web.DefaultBackgroundColor = Color.FromArgb(0, 0, 0, 0);
        web.IsVisible = true;

        string html = @"<!doctype html><html><head><meta charset='utf-8'><style>
*{box-sizing:border-box}
html,body{margin:0;height:100%;background:transparent;font-family:'Segoe UI',system-ui,sans-serif;overflow:hidden}
.badge{position:absolute;left:24px;top:22px;width:470px;height:64px;display:flex;align-items:center;gap:16px;
 padding:0 24px;border-radius:16px;background:rgba(12,14,18,.72);color:#fff;font-size:24px;font-weight:600;
 box-shadow:0 8px 28px rgba(0,0,0,.35)}
.dot{width:13px;height:13px;border-radius:50%;background:#4ade80;box-shadow:0 0 12px #4ade80}
.bar{position:absolute;left:0;right:0;bottom:0;height:132px;display:flex;align-items:center;gap:20px;padding:0 36px;
 background:linear-gradient(to top,rgba(8,10,14,.94),rgba(8,10,14,.62) 65%,rgba(8,10,14,0))}
.btn{cursor:pointer;border:0;padding:16px 34px;border-radius:12px;font-size:23px;font-weight:600;
 background:rgba(255,255,255,.18);color:#fff;transition:background .15s}
.btn:hover{background:rgba(255,255,255,.32)}
.btn.on{background:#22c55e}
.time{color:#e9e9ec;font-size:21px;font-variant-numeric:tabular-nums}
.stick{flex:1}
</style></head><body>
<div class='badge'><span class='dot'></span>L2 · 网页压在 10bit 视频上</div>
<div class='bar'><button class='btn' id='b'>点击测试 · 已点 0 次</button>
<div class='time'>00:12 / 03:40</div><div class='stick'></div>
<button class='btn'>全屏</button></div>
<script>var n=0;document.getElementById('b').onclick=function(){n++;this.textContent='点击测试 · 已点 '+n+' 次';this.classList.add('on');document.title='CLICK'+n;};</script>
</body></html>";
        web.CoreWebView2.NavigateToString(html);
        var swNav = System.Diagnostics.Stopwatch.StartNew();
        while (swNav.ElapsedMilliseconds < 2600) { PumpMessages(); Thread.Sleep(10); }
        web.MoveFocus(CoreWebView2MoveFocusReason.Programmatic);
        commit(dcomp);
        Console.WriteLine("nav done bounds={0}", web.Bounds);

        // ---- mpv ----
        IntPtr mpv = mpv_create();
        mpv_set_option_string(mpv, "config", "no");
        mpv_set_option_string(mpv, "terminal", "no");
        mpv_set_option_string(mpv, "audio", "no");
        mpv_set_option_string(mpv, "vo", "libmpv");
        mpv_set_option_string(mpv, "gpu-api", "d3d11");
        mpv_set_option_string(mpv, "hwdec", "auto-safe");
        mpv_set_option_string(mpv, "keep-open", "yes");
        mpv_set_option_string(mpv, "loop", "inf");
        if (mpv_initialize(mpv) < 0) return 13;

        int rpSize = Marshal.SizeOf(typeof(RenderParam));
        IntPtr initParams = Marshal.AllocHGlobal(IntPtr.Size);
        Marshal.WriteIntPtr(initParams, dev);
        IntPtr prm = Marshal.AllocHGlobal(rpSize * 3);
        Marshal.StructureToPtr(new RenderParam { type = 1, data = StrPtr("d3d11") }, prm, false);
        Marshal.StructureToPtr(new RenderParam { type = 21, data = initParams }, (IntPtr)(prm.ToInt64() + rpSize), false);
        Marshal.StructureToPtr(new RenderParam { type = 0, data = IntPtr.Zero }, (IntPtr)(prm.ToInt64() + rpSize * 2), false);
        IntPtr rctx;
        int rhr = mpv_render_context_create(out rctx, mpv, prm);
        Console.WriteLine("render_context_create hr={0}", rhr);
        if (rhr < 0) return 14;

        IntPtr fbo = Marshal.AllocHGlobal(IntPtr.Size);
        Marshal.WriteIntPtr(fbo, texRT);
        IntPtr fboParams = Marshal.AllocHGlobal(rpSize * 2);
        Marshal.StructureToPtr(new RenderParam { type = 22, data = fbo }, fboParams, false);
        Marshal.StructureToPtr(new RenderParam { type = 0, data = IntPtr.Zero }, (IntPtr)(fboParams.ToInt64() + rpSize), false);

        RunMpv(mpv, "loadfile", file);
        var swLoad = System.Diagnostics.Stopwatch.StartNew();
        while (swLoad.ElapsedMilliseconds < 15000 && !quit)
        {
            PumpMessages();
            var e = (MpvEvent)Marshal.PtrToStructure(mpv_wait_event(mpv, 0.05), typeof(MpvEvent));
            if (e.eventId == 8) break;
            if (e.eventId == 7) { Console.WriteLine("播放错误 {0}", e.error); break; }
        }
        Console.WriteLine("params: {0}x{1} hwdec={2} vo-configured={3}",
            GetProp(mpv, "width"), GetProp(mpv, "height"), GetProp(mpv, "hwdec-current"), GetProp(mpv, "vo-configured"));

        // ---- 渲染循环 ----
        var sw = System.Diagnostics.Stopwatch.StartNew();
        int frames = 0, presentErr = 0, renderErr = 0, getBufErr = 0;
        bool shotDone = false, clickDone = false, clickChecked = false;
        Guid texIid = IID_ID3D11Texture2D;
        POINT org; org.x = 0; org.y = 0; ClientToScreen(hwndVideo, ref org);

        while (sw.Elapsed.TotalSeconds < secs && !quit)
        {
            PumpMessages();
            if (frames % 30 == 0) SyncOverlay();

            ulong upd = mpv_render_context_update(rctx);
            if ((upd & 1) == 0) { Thread.Sleep(1); continue; }

            int r = mpv_render_context_render(rctx, fboParams);
            if (r < 0) { renderErr++; continue; }

            IntPtr buf;
            if (getBuffer(sc, 0, ref texIid, out buf) < 0) { getBufErr++; Thread.Sleep(2); continue; }
            copyRes(devCtx, buf, texRT);
            Marshal.Release(buf);
            if (present(sc, 1, 0) < 0) presentErr++;
            frames++;

            if (!clickDone && frames == 30)
            {
                clickDone = true;
                SetForegroundWindow(hwndVideo);
                POINT o; o.x = 0; o.y = 0; ClientToScreen(hwndVideo, ref o);
                int bx = o.x + 36 + 118, by = o.y + ch - 66;
                Console.WriteLine("[click] at {0},{1}", bx, by);
                SetCursorPos(bx, by); Thread.Sleep(220);
                mouse_event(0x0002, 0, 0, 0, IntPtr.Zero); Thread.Sleep(90);
                mouse_event(0x0004, 0, 0, 0, IntPtr.Zero);
            }
            if (!clickChecked && frames == 120)
            {
                clickChecked = true;
                Console.WriteLine("[click] fwd move={0} down={1} up={2} err={3} title=[{4}]",
                    nMove, nDown, nUp, nErr, web.CoreWebView2.DocumentTitle);
            }
            if (!shotDone && frames == 150)
            {
                shotDone = true;
                // 先测穿透：点在画面中央（覆盖窗的透明空白区），应该落到视频窗
                SetForegroundWindow(hwndVideo); Thread.Sleep(180);
                POINT o2; o2.x = 0; o2.y = 0; ClientToScreen(hwndVideo, ref o2);
                int tx = o2.x + cw / 2, ty = o2.y + ch / 2 - 60;
                SetCursorPos(tx, ty); Thread.Sleep(220);
                POINT cp; GetCursorPos(out cp);
                POINT hp; hp.x = cp.x; hp.y = cp.y;
                IntPtr under = WindowFromPoint(hp);
                RECT rv, ro; GetWindowRect(hwndVideo, out rv); GetWindowRect(hwndOverlay, out ro);
                Console.WriteLine("[diag] cursor={0},{1} under={2} (video={3} overlay={4}) fg={5}",
                    cp.x, cp.y, under, hwndVideo, hwndOverlay, GetForegroundWindow());
                Console.WriteLine("[diag] videoRect=({0},{1})-({2},{3}) overlayRect=({4},{5})-({6},{7}) client={8}x{9}",
                    rv.left, rv.top, rv.right, rv.bottom, ro.left, ro.top, ro.right, ro.bottom, cw, ch);
                for (int k = 0; k < 3; k++)
                {
                    mouse_event(0x0002, 0, 0, 0, IntPtr.Zero); Thread.Sleep(70);
                    mouse_event(0x0004, 0, 0, 0, IntPtr.Zero); Thread.Sleep(120);
                    PumpMessages();
                }
                for (int k = 0; k < 8; k++) { Thread.Sleep(30); PumpMessages(); }
                Console.WriteLine("[passthrough] 视频窗收到 down={0} move={1}（覆盖窗 down={2}）", nVidDown, nVidMove, nDown);
                SetForegroundWindow(hwndVideo); Thread.Sleep(260);
                Shot(org.x, org.y, cw, ch, shotPath);
            }
        }

        var pi = System.Diagnostics.Process.GetCurrentProcess();
        Console.WriteLine("RESULT: {0:F1}s 帧={1} ({2:F1} fps) present失败={3} render错误={4} getBuffer错误={5}",
            sw.Elapsed.TotalSeconds, frames, frames / sw.Elapsed.TotalSeconds, presentErr, renderErr, getBufErr);
        Console.WriteLine("输入统计 move={0} down={1} up={2} err={3}", nMove, nDown, nUp, nErr);
        Console.WriteLine("hwdec-current={0}", GetProp(mpv, "hwdec-current"));
        return 0;
    }

    static void WaitPump<T>(Task<T> t, int ms, string label)
    {
        var swc = System.Diagnostics.Stopwatch.StartNew();
        while (!t.IsCompleted && swc.ElapsedMilliseconds < ms) { PumpMessages(); Thread.Sleep(10); }
        Console.WriteLine("{0}: done={1} fault={2} {3}ms", label, t.IsCompleted, t.IsFaulted, swc.ElapsedMilliseconds);
    }
}
