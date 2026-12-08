// 探针③：resize / 全屏 / 多屏 DPI 状态机（在探针② 同树叠加基础上）
using System;
using System.Drawing;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Web.WebView2.Core;

static class D3P
{
    const string MPV = "libmpv-2.dll";
    const uint FMT_BGRA8 = 87;

    [DllImport("d3d11.dll")] static extern int D3D11CreateDevice(IntPtr a, int dt, IntPtr sw, uint f,
        int[] fls, uint n, uint sdk, out IntPtr dev, out int fl, out IntPtr ctx);
    [DllImport("dcomp.dll")] static extern int DCompositionCreateDevice(IntPtr dxgiDev, ref Guid iid, out IntPtr dcomp);

    [StructLayout(LayoutKind.Sequential)] struct SampleDesc { public uint Count; public int Quality; }
    [StructLayout(LayoutKind.Sequential)]
    struct Tex2DDesc
    {
        public uint Width, Height, MipLevels, ArraySize, Format;
        public SampleDesc Sample;
        public uint Usage, BindFlags, CPUAccessFlags, MiscFlags;
    }
    [StructLayout(LayoutKind.Sequential)] struct RECT { public int left, top, right, bottom; }
    [StructLayout(LayoutKind.Sequential)] struct WRECT { public int l, t, r, b; }
    [StructLayout(LayoutKind.Sequential)] struct POINT { public int x, y; }
    [StructLayout(LayoutKind.Sequential)]
    struct MSG { public IntPtr hwnd; public uint message; public IntPtr wParam, lParam; public uint time; public POINT pt; public uint lPrivate; }
    [StructLayout(LayoutKind.Sequential)]
    struct MONITORINFO { public uint cbSize; public RECT rcMonitor; public RECT rcWork; public uint dwFlags; }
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
    [DllImport("user32.dll")] static extern bool AdjustWindowRectEx(ref RECT r, int style, bool menu, int ex);
    [DllImport("user32.dll")] static extern bool ClientToScreen(IntPtr h, ref POINT p);
    [DllImport("user32.dll")] static extern bool SetCursorPos(int x, int y);
    [DllImport("user32.dll")] static extern void mouse_event(uint f, int dx, int dy, uint d, IntPtr e);
    [DllImport("user32.dll")] static extern bool SetForegroundWindow(IntPtr h);
    [DllImport("user32.dll")] static extern bool PostMessageW(IntPtr h, uint m, IntPtr w, IntPtr l);
    [DllImport("user32.dll")] static extern IntPtr MonitorFromWindow(IntPtr h, uint flags);
    [DllImport("user32.dll")] static extern bool GetMonitorInfoW(IntPtr mon, ref MONITORINFO mi);
    [DllImport("user32.dll")] static extern int GetDpiForWindow(IntPtr h);
    [DllImport("user32.dll")] static extern bool SetWindowPos(IntPtr h, IntPtr after, int x, int y, int cx, int cy, uint fl);
    [DllImport("user32.dll")] static extern int GetWindowLongW(IntPtr h, int idx);
    [DllImport("user32.dll")] static extern int SetWindowLongW(IntPtr h, int idx, int val);
    [DllImport("user32.dll")] static extern bool SetProcessDpiAwarenessContext(IntPtr ctx);
    [DllImport("user32.dll", EntryPoint = "GetWindowRect")] static extern bool GetWindowRectRaw(IntPtr h, ref WRECT r);
    [DllImport("ole32.dll")] static extern int CoInitializeEx(IntPtr p, int flags);

    delegate int QueryIface_t(IntPtr self, ref Guid iid, out IntPtr p);
    delegate int CreateTex2D_t(IntPtr self, ref Tex2DDesc d, IntPtr init, out IntPtr tex);
    delegate void CopySub_t(IntPtr self, IntPtr dst, uint dstSub, int dx, int dy, int dz, IntPtr src, uint srcSub, IntPtr srcBox);
    delegate uint Release_t(IntPtr self);

    delegate int DcCreateTargetForHwnd_t(IntPtr self, IntPtr hwnd, int topmost, out IntPtr target);
    delegate int DcCreateVisual_t(IntPtr self, out IntPtr visual);
    delegate int DcCreateSurface_t(IntPtr self, uint w, uint h, uint fmt, uint alphaMode, out IntPtr surface);
    delegate int Commit_t(IntPtr self);
    delegate int SetRoot_t(IntPtr self, IntPtr visual);
    delegate int SetContent_t(IntPtr self, IntPtr content);
    delegate int AddVisual_t(IntPtr self, IntPtr visual, int insertAbove, IntPtr reference);
    delegate int SurfaceBeginDraw_t(IntPtr self, IntPtr updateRect, ref Guid iid, out IntPtr updateObject, out POINT offset);
    delegate int SurfaceEndDraw_t(IntPtr self);

    static readonly Guid IID_IDXGIDevice = new Guid("54ec77fa-1377-44e6-8c32-88fd5f44c84c");
    static readonly Guid IID_ID3D11Texture2D = new Guid("6f15aaf2-d208-4e89-9ab4-489535d34f9c");
    static readonly Guid IID_IDCompositionDevice = new Guid("c37ea93a-e7aa-450d-b16f-9746cb0407f3");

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

    static bool quit = false;
    static CoreWebView2CompositionController web;
    static WndProc_t procKeepAlive;
    static IntPtr hwndMain, dcomp, dev, devCtx, surface, texRT, videoVis, fboParam;
    static SurfaceBeginDraw_t beginDraw;
    static SurfaceEndDraw_t endDraw;
    static CopySub_t copySub;
    static Commit_t commit;
    static int cw, ch, dpi = 96;
    static int pendingW, pendingH;
    static bool wantRebuild, fullscreen;
    static RECT savedRect;
    static int savedStyle;
    static int nMove, nDown, nUp, nWheel, nErr, nRebuild, nDpi;
    static string lastGeom = "";
    static IntPtr mpvCtx = IntPtr.Zero;

    static double Scale { get { return dpi / 96.0; } }

    static IntPtr WndProc(IntPtr h, uint m, IntPtr w, IntPtr l)
    {
        switch (m)
        {
            case 0x0002: quit = true; PostMessageW(h, 0x0010, IntPtr.Zero, IntPtr.Zero); return IntPtr.Zero;
            case 0x0010: quit = true; return IntPtr.Zero;
            case 0x0005: // WM_SIZE
                pendingW = (int)(l.ToInt64() & 0xFFFF);
                pendingH = (int)((l.ToInt64() >> 16) & 0xFFFF);
                if (pendingW > 0 && pendingH > 0 && (pendingW != cw || pendingH != ch)) wantRebuild = true;
                return IntPtr.Zero;
            case 0x02E0: // WM_DPICHANGED
                {
                    int nd = (int)(w.ToInt64() & 0xFFFF);
                    nDpi++;
                    Console.WriteLine("[dpi] {0} -> {1} scale={2:F2}", dpi, nd, nd / 96.0);
                    dpi = nd;
                    RECT rc = (RECT)Marshal.PtrToStructure(l, typeof(RECT));
                    SetWindowPos(h, IntPtr.Zero, rc.left, rc.top, rc.right - rc.left, rc.bottom - rc.top, 0x0004 | 0x0010);
                    if (web != null) web.RasterizationScale = Scale;
                    return IntPtr.Zero;
                }
            case 0x0200: case 0x0201: case 0x0202: case 0x020A:
                ForwardMouse(m, w, l);
                return IntPtr.Zero;
            case 0x0100:
                if ((uint)w.ToInt64() == 0x7A) { ToggleFullscreen(h); return IntPtr.Zero; }
                return IntPtr.Zero;
        }
        return DefWindowProcW(h, m, w, l);
    }

    static void GetWindowRect2(IntPtr h, out RECT r)
    {
        var wr = new WRECT();
        GetWindowRectRaw(h, ref wr);
        r = new RECT { left = wr.l, top = wr.t, right = wr.r, bottom = wr.b };
    }

    static void ToggleFullscreen(IntPtr h)
    {
        if (!fullscreen)
        {
            savedStyle = GetWindowLongW(h, -16);
            GetWindowRect2(h, out savedRect);
            IntPtr mon = MonitorFromWindow(h, 2);
            var mi = new MONITORINFO(); mi.cbSize = (uint)Marshal.SizeOf(typeof(MONITORINFO));
            GetMonitorInfoW(mon, ref mi);
            SetWindowLongW(h, -16, unchecked((int)0x80000000));
            SetWindowPos(h, IntPtr.Zero, mi.rcMonitor.left, mi.rcMonitor.top,
                mi.rcMonitor.right - mi.rcMonitor.left, mi.rcMonitor.bottom - mi.rcMonitor.top, 0x0020 | 0x0040);
            fullscreen = true;
            Console.WriteLine("[fs] 进入全屏 {0}x{1} @{2},{3}", mi.rcMonitor.right - mi.rcMonitor.left,
                mi.rcMonitor.bottom - mi.rcMonitor.top, mi.rcMonitor.left, mi.rcMonitor.top);
        }
        else
        {
            SetWindowLongW(h, -16, savedStyle);
            SetWindowPos(h, IntPtr.Zero, savedRect.left, savedRect.top,
                savedRect.right - savedRect.left, savedRect.bottom - savedRect.top, 0x0020 | 0x0040);
            fullscreen = false;
            Console.WriteLine("[fs] 退出全屏");
        }
    }

    static void PumpMessages()
    {
        MSG m;
        while (PeekMessageW(out m, IntPtr.Zero, 0, 0, 1))
        {
            TranslateMessage(ref m);
            DispatchMessageW(ref m);
        }
        if (!IsWindow(hwndMain)) quit = true;
    }

    static void ForwardMouse(uint msg, IntPtr w, IntPtr l)
    {
        if (web == null) return;
        try
        {
            double s = Scale;
            int x = (int)Math.Round((short)(l.ToInt64() & 0xFFFF) / s);
            int y = (int)Math.Round((short)((l.ToInt64() >> 16) & 0xFFFF) / s);
            var pt = new Point(x, y);
            var k = CoreWebView2MouseEventVirtualKeys.None;
            switch (msg)
            {
                case 0x0200: nMove++; web.SendMouseInput(CoreWebView2MouseEventKind.Move, k, 0, pt); break;
                case 0x0201: nDown++; web.SendMouseInput(CoreWebView2MouseEventKind.LeftButtonDown, k, 0, pt); break;
                case 0x0202: nUp++; web.SendMouseInput(CoreWebView2MouseEventKind.LeftButtonUp, k, 0, pt); break;
                case 0x020A:
                    {
                        nWheel++;
                        int delta = (short)((w.ToInt64() >> 16) & 0xFFFF);
                        web.SendMouseInput(CoreWebView2MouseEventKind.Wheel, k, unchecked((uint)delta), pt);
                        break;
                    }
            }
        }
        catch (Exception ex) { nErr++; Console.WriteLine("fwd err {0}: {1}", msg.ToString("X"), ex.Message); }
    }

    static void Release(IntPtr o)
    {
        if (o != IntPtr.Zero) Fn<Release_t>(o, 2)(o);
    }

    // 重建 surface / 纹理 / mpv FBO / web bounds
    static bool Rebuild(int w, int h)
    {
        if (w <= 0 || h <= 0) return false;
        bool paused = mpvCtx != IntPtr.Zero;
        if (paused) { RunMpv(mpvCtx, "set", "pause", "yes"); Thread.Sleep(150); }
        Release(surface); surface = IntPtr.Zero;
        Release(texRT); texRT = IntPtr.Zero;

        int hr = Fn<DcCreateSurface_t>(dcomp, 8)(dcomp, (uint)w, (uint)h, FMT_BGRA8, 3, out surface);
        if (hr < 0) { Console.WriteLine("[rebuild] surface 失败 0x{0:X8}", hr); return false; }
        Fn<SetContent_t>(videoVis, 15)(videoVis, surface);

        var d = new Tex2DDesc
        {
            Width = (uint)w, Height = (uint)h, MipLevels = 1, ArraySize = 1, Format = FMT_BGRA8,
            Sample = new SampleDesc { Count = 1, Quality = 0 },
            Usage = 0, BindFlags = 0x20 | 0x8, CPUAccessFlags = 0, MiscFlags = 0
        };
        hr = Fn<CreateTex2D_t>(dev, 5)(dev, ref d, IntPtr.Zero, out texRT);
        if (hr < 0) { Console.WriteLine("[rebuild] tex 失败 0x{0:X8}", hr); return false; }
        Marshal.WriteIntPtr(fboParam, texRT);

        beginDraw = Fn<SurfaceBeginDraw_t>(surface, 3);
        endDraw = Fn<SurfaceEndDraw_t>(surface, 4);

        cw = w; ch = h;
        if (web != null)
        {
            if (Math.Abs(web.RasterizationScale - Scale) > 0.001) web.RasterizationScale = Scale;
            web.Bounds = new Rectangle(0, 0, (int)Math.Round(w / Scale), (int)Math.Round(h / Scale));
        }
        commit(dcomp);
        nRebuild++;
        if (paused) RunMpv(mpvCtx, "set", "pause", "no");
        var wb = web == null ? "-" : web.Bounds.ToString();
        Console.WriteLine("[rebuild] {0}x{1} dpi={2} scale={3:F2} webBounds={4}", w, h, dpi, Scale, wb);
        return true;
    }

    static void MouseDown() { mouse_event(0x0002, 0, 0, 0, IntPtr.Zero); }
    static void MouseUp() { mouse_event(0x0004, 0, 0, 0, IntPtr.Zero); }

    [STAThread]
    static int Main(string[] argv)
    {
        string file = argv.Length > 0 ? argv[0] :
            @"C:\Users\Jeff\Pictures\整理库\02_拍摄视频\2015\2015-12\IMG_E0085.MOV";
        int W = argv.Length > 2 ? int.Parse(argv[1]) : 1280;
        int H = argv.Length > 2 ? int.Parse(argv[2]) : 720;
        double secs = argv.Length > 3 ? double.Parse(argv[3]) : 20.0;
        string udf = argv.Length > 4 ? argv[4] : @"C:\Users\Jeff\Code\projects\photowall\build\wv2probe\udf2";
        bool auto = argv.Length > 5 && argv[5] == "auto";
        bool rsTest = argv.Length > 5 && argv[5] == "rs";

        SetProcessDpiAwarenessContext((IntPtr)(-4)); // PER_MONITOR_AWARE_V2
        Console.WriteLine("CoInitializeEx hr=0x{0:X8}", CoInitializeEx(IntPtr.Zero, 2));

        var wc = new WNDCLASSEX();
        wc.cbSize = (uint)Marshal.SizeOf(typeof(WNDCLASSEX));
        wc.style = 0x0002;
        procKeepAlive = new WndProc_t(WndProc);
        wc.lpfnWndProc = Marshal.GetFunctionPointerForDelegate(procKeepAlive);
        wc.hInstance = GetModuleHandleW(null);
        wc.hCursor = LoadCursorW(IntPtr.Zero, (IntPtr)32512);
        wc.hbrBackground = (IntPtr)6;
        wc.lpszClassName = "PhotoWallProbe3";
        Console.WriteLine("RegisterClass atom={0}", RegisterClassExW(ref wc));

        int style = unchecked((int)0x00CF0000);
        RECT rc = new RECT { left = 0, top = 0, right = W, bottom = H };
        AdjustWindowRectEx(ref rc, style, false, 0);
        IntPtr hwnd = CreateWindowExW(0, "PhotoWallProbe3", "Probe3 · resize / 全屏 / DPI",
            style | 0x10000000, 80, 60, rc.right - rc.left, rc.bottom - rc.top,
            IntPtr.Zero, IntPtr.Zero, GetModuleHandleW(null), IntPtr.Zero);
        if (hwnd == IntPtr.Zero) { Console.WriteLine("CreateWindowEx 失败 {0}", Marshal.GetLastWin32Error()); return 2; }
        hwndMain = hwnd;
        ShowWindow(hwnd, 5); UpdateWindow(hwnd);
        RECT cr; GetClientRect(hwnd, out cr);
        cw = cr.right - cr.left; ch = cr.bottom - cr.top;
        dpi = GetDpiForWindow(hwnd);
        Console.WriteLine("hwnd={0} client={1}x{2} dpi={3} scale={4:F2}", hwnd, cw, ch, dpi, Scale);

        IntPtr devL, ctxL; int fl;
        int hr = D3D11CreateDevice(IntPtr.Zero, 1, IntPtr.Zero, 0x20,
            new int[] { 0xB100, 0xB000, 0xA100 }, 3, 7, out devL, out fl, out ctxL);
        dev = devL; devCtx = ctxL;
        Console.WriteLine("D3D11CreateDevice hr=0x{0:X8} fl=0x{1:X}", hr, fl);
        if (hr < 0) return 3;

        Guid git = IID_IDXGIDevice;
        IntPtr dxgiDev;
        if (Fn<QueryIface_t>(dev, 0)(dev, ref git, out dxgiDev) < 0) return 4;

        Guid dci = IID_IDCompositionDevice;
        hr = DCompositionCreateDevice(dxgiDev, ref dci, out dcomp);
        Console.WriteLine("DCompositionCreateDevice hr=0x{0:X8}", hr);
        if (hr < 0) return 5;

        IntPtr target, rootVis, webVis;
        Fn<DcCreateTargetForHwnd_t>(dcomp, 6)(dcomp, hwnd, 1, out target);
        Fn<DcCreateVisual_t>(dcomp, 7)(dcomp, out rootVis);
        Fn<DcCreateVisual_t>(dcomp, 7)(dcomp, out videoVis);
        Fn<DcCreateVisual_t>(dcomp, 7)(dcomp, out webVis);
        Fn<SetRoot_t>(target, 3)(target, rootVis);
        Fn<AddVisual_t>(rootVis, 16)(rootVis, videoVis, 0, IntPtr.Zero);
        Fn<AddVisual_t>(rootVis, 16)(rootVis, webVis, 1, videoVis);

        copySub = Fn<CopySub_t>(devCtx, 46);
        commit = Fn<Commit_t>(dcomp, 3);
        fboParam = Marshal.AllocHGlobal(IntPtr.Size);
        if (!Rebuild(cw, ch)) return 6;

        var envTask = CoreWebView2Environment.CreateAsync(null, udf, null);
        WaitPump(envTask, 20000, "env");
        if (!envTask.IsCompleted || envTask.IsFaulted) { Console.WriteLine("env fail"); return 8; }
        var env = envTask.Result;
        Console.WriteLine("runtime={0}", env.BrowserVersionString);

        var ctlTask = env.CreateCoreWebView2CompositionControllerAsync(hwnd);
        WaitPump(ctlTask, 20000, "controller");
        if (!ctlTask.IsCompleted || ctlTask.IsFaulted) { Console.WriteLine("controller fail"); return 9; }
        web = ctlTask.Result;
        web.RootVisualTarget = Marshal.GetObjectForIUnknown(webVis);
        web.RasterizationScale = Scale;
        web.Bounds = new Rectangle(0, 0, (int)Math.Round(cw / Scale), (int)Math.Round(ch / Scale));
        web.ShouldDetectMonitorScaleChanges = false;
        web.DefaultBackgroundColor = Color.FromArgb(0, 0, 0, 0);
        web.IsVisible = true;
        Console.WriteLine("web attached bounds={0} scale={1:F2}", web.Bounds, web.RasterizationScale);

        string html = @"<!doctype html><html><head><meta charset='utf-8'><style>
*{box-sizing:border-box}
html,body{margin:0;height:100%;background:transparent;font-family:'Segoe UI',system-ui,sans-serif;overflow:hidden}
.badge{position:fixed;left:28px;top:26px;display:flex;align-items:center;gap:14px;padding:12px 22px;
 border-radius:14px;background:rgba(18,20,24,.72);color:#fff;font-size:26px;font-weight:600}
.dot{width:12px;height:12px;border-radius:50%;background:#4ade80}
.bar{position:fixed;left:0;right:0;bottom:0;height:96px;display:flex;align-items:center;gap:18px;
 padding:0 32px;background:linear-gradient(to top,rgba(10,12,16,.92),rgba(10,12,16,.55) 70%,rgba(10,12,16,0))}
.btn{cursor:pointer;border:0;padding:14px 30px;border-radius:10px;font-size:22px;font-weight:600;
 background:rgba(255,255,255,.18);color:#fff}
.btn:hover{background:rgba(255,255,255,.3)}
.btn.on{background:#22c55e}
.time{color:#e8e8ea;font-size:20px;font-variant-numeric:tabular-nums}
.stick{flex:1}
#vp{position:fixed;left:50%;top:50%;transform:translate(-50%,-50%);color:#fff;font:600 16px/1.5 monospace;
 text-shadow:0 2px 8px rgba(0,0,0,.8);pointer-events:none;text-align:center}
</style></head><body>
<div class='badge'><span class='dot'></span>PhotoWall · resize / DPI</div>
<div id='vp'></div>
<div class='bar'><button class='btn' id='b'>点击测试 · 已点 0 次</button>
<div class='time'>00:12 / 03:40</div><div class='stick'></div>
<button class='btn' id='f'>全屏</button></div>
<script>var n=0;document.getElementById('b').onclick=function(){n++;
this.textContent='点击测试 · 已点 '+n+' 次';this.classList.add('on');document.title='CLICK'+n;};
function vm(){document.getElementById('vp').textContent='viewport '+innerWidth+'x'+innerHeight+'  dpr '+devicePixelRatio;}
vm();addEventListener('resize',vm);</script>
</body></html>";
        web.CoreWebView2.NavigateToString(html);
        var swNav = System.Diagnostics.Stopwatch.StartNew();
        while (swNav.ElapsedMilliseconds < 2600) { PumpMessages(); Thread.Sleep(10); }
        web.MoveFocus(CoreWebView2MoveFocusReason.Programmatic);
        commit(dcomp);
        if (rsTest)
        {
            Console.WriteLine("[rs] before innerWidth={0}", Js("innerWidth+'x'+innerHeight"));
            web.Bounds = new Rectangle(0, 0, 700, 400);
            var swt = System.Diagnostics.Stopwatch.StartNew();
            while (swt.ElapsedMilliseconds < 1500) { PumpMessages(); Thread.Sleep(10); }
            Console.WriteLine("[rs] after bounds=700x400 innerWidth={0}", Js("innerWidth+'x'+innerHeight"));
            web.SetBoundsAndZoomFactor(new Rectangle(0, 0, 900, 500), 1.0);
            Thread.Sleep(300);
            while (swt.ElapsedMilliseconds < 3000) { PumpMessages(); Thread.Sleep(10); }
            Console.WriteLine("[rs] after SetBoundsAndZoomFactor innerWidth={0}", Js("innerWidth+'x'+innerHeight"));
            return 0;
        }

        IntPtr mpv = mpv_create();
        mpv_set_option_string(mpv, "config", "no");
        mpv_set_option_string(mpv, "terminal", "no");
        mpv_set_option_string(mpv, "audio", "no");
        mpv_set_option_string(mpv, "vo", "libmpv");
        mpv_set_option_string(mpv, "gpu-api", "d3d11");
        mpv_set_option_string(mpv, "hwdec", "auto-safe");
        mpv_set_option_string(mpv, "keep-open", "yes");
        if (mpv_initialize(mpv) < 0) return 11;
        mpvCtx = mpv;

        IntPtr a0 = StrPtr("d3d11");
        int rpSize = Marshal.SizeOf(typeof(RenderParam));
        IntPtr initParams = Marshal.AllocHGlobal(IntPtr.Size);
        Marshal.WriteIntPtr(initParams, dev);
        IntPtr prm = Marshal.AllocHGlobal(rpSize * 3);
        Marshal.StructureToPtr(new RenderParam { type = 1, data = a0 }, prm, false);
        Marshal.StructureToPtr(new RenderParam { type = 21, data = initParams }, (IntPtr)(prm.ToInt64() + rpSize), false);
        Marshal.StructureToPtr(new RenderParam { type = 0, data = IntPtr.Zero }, (IntPtr)(prm.ToInt64() + rpSize * 2), false);
        IntPtr rctx;
        int rhr = mpv_render_context_create(out rctx, mpv, prm);
        Console.WriteLine("render_context_create hr={0}", rhr);
        if (rhr < 0) return 12;

        IntPtr fboParams = Marshal.AllocHGlobal(rpSize * 2);
        Marshal.StructureToPtr(new RenderParam { type = 22, data = fboParam }, fboParams, false);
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
        Console.WriteLine("params: {0}x{1} hwdec={2}", GetProp(mpv, "width"), GetProp(mpv, "height"), GetProp(mpv, "hwdec-current"));

        var sw = System.Diagnostics.Stopwatch.StartNew();
        int frames = 0, errs = 0, beginFail = 0, endFail = 0;
        Guid texIid = IID_ID3D11Texture2D;
        bool t1 = false, t2 = false, t3 = false, t4 = false;

        while (sw.Elapsed.TotalSeconds < secs && !quit)
        {
            PumpMessages();
            if (wantRebuild) { wantRebuild = false; Rebuild(pendingW, pendingH); }

            if (auto && !t1 && sw.Elapsed.TotalSeconds > 2.5)
            {
                t1 = true; Console.WriteLine("[t1] 窗口改成 1000x600");
                SetWindowPos(hwnd, IntPtr.Zero, 80, 60, 1000, 600, 0);
            }
            if (auto && !t2 && sw.Elapsed.TotalSeconds > 5.0)
            {
                t2 = true; Console.WriteLine("[t2] 窗口改成 620x900（竖屏）");
                SetWindowPos(hwnd, IntPtr.Zero, 80, 60, 620, 900, 0);
            }
            if (auto && !t3 && sw.Elapsed.TotalSeconds > 7.5)
            {
                t3 = true; Console.WriteLine("[t3] 进入全屏");
                ToggleFullscreen(hwnd);
            }
            if (auto && !t4 && sw.Elapsed.TotalSeconds > 11.0)
            {
                t4 = true; Console.WriteLine("[t4] 退出全屏");
                ToggleFullscreen(hwnd);
            }

            ulong upd = mpv_render_context_update(rctx);
            if ((upd & 1) == 0) { Thread.Sleep(1); continue; }

            int r = mpv_render_context_render(rctx, fboParams);
            if (r < 0) { errs++; if (errs <= 3) Console.WriteLine("[render] hr={0} size={1}x{2}", r, cw, ch); continue; }

            POINT off; IntPtr dst;
            int bh = beginDraw(surface, IntPtr.Zero, ref texIid, out dst, out off);
            if (bh < 0) { beginFail++; continue; }
            copySub(devCtx, dst, 0, off.x, off.y, 0, texRT, 0, IntPtr.Zero);
            int eh = endDraw(surface);
            if (eh < 0) { endFail++; continue; }
            commit(dcomp);
            frames++;

            string g = string.Format("{0}x{1}@{2}", cw, ch, dpi);
            if (g != lastGeom && frames > 5)
            {
                lastGeom = g;
                Console.WriteLine("[geom] {0} webScale={1:F2} webBounds={2}", g, web.RasterizationScale, web.Bounds);
            }
        }

        var pi = System.Diagnostics.Process.GetCurrentProcess();
        Console.WriteLine("RESULT: {0:F1}s 帧={1} ({2:F1} fps) err={3} beginFail={4} endFail={5} rebuild={6}",
            sw.Elapsed.TotalSeconds, frames, frames / sw.Elapsed.TotalSeconds, errs, beginFail, endFail, nRebuild);
        Console.WriteLine("输入 move={0} down={1} up={2} wheel={3} dpi变更={4}", nMove, nDown, nUp, nWheel, nDpi);
        Console.WriteLine("CPU单核={0:F1}%  WS={1}MB  hwdec-current={2}",
            pi.TotalProcessorTime.TotalMilliseconds / sw.Elapsed.TotalMilliseconds * 100.0,
            pi.WorkingSet64 / (1024 * 1024), GetProp(mpv, "hwdec-current"));
        return 0;
    }

    static string Js(string script)
    {
        var t = web.CoreWebView2.ExecuteScriptAsync(script);
        WaitPump(t, 5000, "js");
        if (!t.IsCompleted || t.IsFaulted) return "ERR";
        return t.Result;
    }

    static void WaitPump<Task_t>(Task<Task_t> t, int ms, string label)
    {
        var swc = System.Diagnostics.Stopwatch.StartNew();
        while (!t.IsCompleted && swc.ElapsedMilliseconds < ms) { PumpMessages(); Thread.Sleep(10); }
        Console.WriteLine("{0}: done={1} fault={2} {3}ms", label, t.IsCompleted, t.IsFaulted, swc.ElapsedMilliseconds);
    }
}
