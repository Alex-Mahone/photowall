// 探针②（干净版）：自注册窗口类 + libmpv → D3D11 纹理 → IDCompositionSurface → 视觉树 → WebView2 同树叠加 + 鼠标转发
using System;
using System.Drawing;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Web.WebView2.Core;

static class D2N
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
    [DllImport("user32.dll")] static extern bool AdjustWindowRectEx(ref RECT r, int style, bool menu, int ex);
    [DllImport("user32.dll")] static extern bool ClientToScreen(IntPtr h, ref POINT p);
    [DllImport("user32.dll")] static extern bool SetCursorPos(int x, int y);
    [DllImport("user32.dll")] static extern void mouse_event(uint f, int dx, int dy, uint d, IntPtr e);
    [DllImport("user32.dll")] static extern bool SetForegroundWindow(IntPtr h);
    [DllImport("user32.dll")] static extern bool PostMessageW(IntPtr h, uint m, IntPtr w, IntPtr l);
    [DllImport("ole32.dll")] static extern int CoInitializeEx(IntPtr p, int flags);

    delegate int QueryIface_t(IntPtr self, ref Guid iid, out IntPtr p);
    delegate int CreateTex2D_t(IntPtr self, ref Tex2DDesc d, IntPtr init, out IntPtr tex);
    delegate void CopySub_t(IntPtr self, IntPtr dst, uint dstSub, int dx, int dy, int dz, IntPtr src, uint srcSub, IntPtr srcBox);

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
    static int nMove, nDown, nUp, nWheel, nKey, nErr;
    static IntPtr hwndMain;

    static IntPtr WndProc(IntPtr h, uint m, IntPtr w, IntPtr l)
    {
        switch (m)
        {
            case 0x0002: quit = true; PostMessageW(h, 0x0010, IntPtr.Zero, IntPtr.Zero); return IntPtr.Zero;
            case 0x0010: quit = true; return IntPtr.Zero;
            case 0x0005: // WM_SIZE
                break;
            case 0x0200: case 0x0201: case 0x0202: case 0x020A:
                ForwardMouse(m, w, l);
                return IntPtr.Zero;
            case 0x0100: case 0x0101: // WM_KEYDOWN / WM_KEYUP
                ForwardKey(m, w);
                return IntPtr.Zero;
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
        if (!IsWindow(hwndMain)) quit = true;
    }

    static void ForwardMouse(uint msg, IntPtr w, IntPtr l)
    {
        if (web == null) return;
        try
        {
            int x = (short)(l.ToInt64() & 0xFFFF);
            int y = (short)((l.ToInt64() >> 16) & 0xFFFF);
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

    static void ForwardKey(uint msg, IntPtr w)
    {
        // 本 SDK 版本的 CoreWebView2CompositionController 未暴露 SendKeyInput，键盘转发留待外壳阶段另解
        nKey++;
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
        bool doClick = argv.Length > 5 && argv[5] == "click";

        Console.WriteLine("CoInitializeEx hr=0x{0:X8}", CoInitializeEx(IntPtr.Zero, 2));

        var wc = new WNDCLASSEX();
        wc.cbSize = (uint)Marshal.SizeOf(typeof(WNDCLASSEX));
        wc.style = 0x0002; // CS_HREDRAW|CS_VREDRAW
        procKeepAlive = new WndProc_t(WndProc);
        wc.lpfnWndProc = Marshal.GetFunctionPointerForDelegate(procKeepAlive);
        wc.hInstance = GetModuleHandleW(null);
        wc.hCursor = LoadCursorW(IntPtr.Zero, (IntPtr)32512);
        wc.hbrBackground = (IntPtr)6; // COLOR_WINDOW+1
        wc.lpszClassName = "PhotoWallProbe2N";
        ushort atom = RegisterClassExW(ref wc);
        Console.WriteLine("RegisterClassExW atom={0}", atom);

        int style = unchecked((int)0x00CF0000);
        RECT rc = new RECT { left = 0, top = 0, right = W, bottom = H };
        AdjustWindowRectEx(ref rc, style, false, 0);
        IntPtr hwnd = CreateWindowExW(0, "PhotoWallProbe2N", "Probe2N · DComp 同树：视频 surface + WebView2 叠加",
            style | 0x10000000, 80, 60, rc.right - rc.left, rc.bottom - rc.top,
            IntPtr.Zero, IntPtr.Zero, GetModuleHandleW(null), IntPtr.Zero);
        if (hwnd == IntPtr.Zero) { Console.WriteLine("CreateWindowEx 失败 {0}", Marshal.GetLastWin32Error()); return 2; }
        hwndMain = hwnd;
        ShowWindow(hwnd, 5); UpdateWindow(hwnd);
        RECT cr; GetClientRect(hwnd, out cr);
        int cw = cr.right - cr.left, ch = cr.bottom - cr.top;
        Console.WriteLine("hwnd={0} client={1}x{2}", hwnd, cw, ch);

        IntPtr dev, devCtx; int fl;
        int hr = D3D11CreateDevice(IntPtr.Zero, 1, IntPtr.Zero, 0x20,
            new int[] { 0xB100, 0xB000, 0xA100 }, 3, 7, out dev, out fl, out devCtx);
        Console.WriteLine("D3D11CreateDevice hr=0x{0:X8} fl=0x{1:X}", hr, fl);
        if (hr < 0) return 3;

        Guid git = IID_IDXGIDevice;
        IntPtr dxgiDev;
        if (Fn<QueryIface_t>(dev, 0)(dev, ref git, out dxgiDev) < 0) return 4;

        Guid dci = IID_IDCompositionDevice;
        IntPtr dcomp;
        hr = DCompositionCreateDevice(dxgiDev, ref dci, out dcomp);
        Console.WriteLine("DCompositionCreateDevice hr=0x{0:X8}", hr);
        if (hr < 0) return 5;

        IntPtr target, rootVis, videoVis, webVis;
        Console.WriteLine("target hr=0x{0:X8}", Fn<DcCreateTargetForHwnd_t>(dcomp, 6)(dcomp, hwnd, 1, out target));
        Console.WriteLine("visRoot hr=0x{0:X8}", Fn<DcCreateVisual_t>(dcomp, 7)(dcomp, out rootVis));
        Console.WriteLine("visVideo hr=0x{0:X8}", Fn<DcCreateVisual_t>(dcomp, 7)(dcomp, out videoVis));
        Console.WriteLine("visWeb hr=0x{0:X8}", Fn<DcCreateVisual_t>(dcomp, 7)(dcomp, out webVis));
        Fn<SetRoot_t>(target, 3)(target, rootVis);
        Console.WriteLine("addVideo(bottom) hr=0x{0:X8}", Fn<AddVisual_t>(rootVis, 16)(rootVis, videoVis, 0, IntPtr.Zero));
        Console.WriteLine("addWeb(above video) hr=0x{0:X8}", Fn<AddVisual_t>(rootVis, 16)(rootVis, webVis, 1, videoVis));

        IntPtr surface = IntPtr.Zero;
        hr = Fn<DcCreateSurface_t>(dcomp, 8)(dcomp, (uint)cw, (uint)ch, FMT_BGRA8, 3 /*IGNORE*/, out surface);
        Console.WriteLine("CreateSurface hr=0x{0:X8}", hr);
        if (hr < 0) return 6;
        Console.WriteLine("setContent hr=0x{0:X8}", Fn<SetContent_t>(videoVis, 15)(videoVis, surface));

        var rtDesc = new Tex2DDesc
        {
            Width = (uint)cw, Height = (uint)ch, MipLevels = 1, ArraySize = 1, Format = FMT_BGRA8,
            Sample = new SampleDesc { Count = 1, Quality = 0 },
            Usage = 0, BindFlags = 0x20 | 0x8, CPUAccessFlags = 0, MiscFlags = 0
        };
        IntPtr texRT;
        hr = Fn<CreateTex2D_t>(dev, 5)(dev, ref rtDesc, IntPtr.Zero, out texRT);
        Console.WriteLine("CreateTexture2D hr=0x{0:X8}", hr);
        if (hr < 0) return 7;

        var copySub = Fn<CopySub_t>(devCtx, 46);
        var commit = Fn<Commit_t>(dcomp, 3);
        commit(dcomp);

        var envTask = CoreWebView2Environment.CreateAsync(null, udf, null);
        WaitPump(envTask, 20000, "env");
        if (!envTask.IsCompleted || envTask.IsFaulted) { Console.WriteLine("env fail"); return 8; }
        var env = envTask.Result;
        Console.WriteLine("runtime={0}", env.BrowserVersionString);

        var ctlTask = env.CreateCoreWebView2CompositionControllerAsync(hwnd);
        WaitPump(ctlTask, 20000, "controller");
        if (!ctlTask.IsCompleted || ctlTask.IsFaulted) { Console.WriteLine("controller fail"); return 9; }
        web = ctlTask.Result;
        try
        {
            web.RootVisualTarget = Marshal.GetObjectForIUnknown(webVis);
            Console.WriteLine("RootVisualTarget ok");
        }
        catch (Exception ex) { Console.WriteLine("RootVisualTarget fail: {0}", ex.Message); return 10; }

        web.Bounds = new Rectangle(0, 0, cw, ch);
        web.RasterizationScale = 1.0;
        web.ShouldDetectMonitorScaleChanges = false;
        web.DefaultBackgroundColor = Color.FromArgb(0, 0, 0, 0);
        web.IsVisible = true;

        string html = @"<!doctype html><html><head><meta charset='utf-8'><style>
*{box-sizing:border-box}
html,body{margin:0;height:100%;background:transparent;font-family:'Segoe UI',system-ui,sans-serif}
.badge{position:fixed;left:28px;top:26px;display:flex;align-items:center;gap:14px;padding:12px 22px;
 border-radius:14px;background:rgba(18,20,24,.72);color:#fff;font-size:26px;font-weight:600;letter-spacing:.5px}
.dot{width:12px;height:12px;border-radius:50%;background:#4ade80}
.bar{position:fixed;left:0;right:0;bottom:0;height:96px;display:flex;align-items:center;gap:18px;
 padding:0 32px;background:linear-gradient(to top,rgba(10,12,16,.92),rgba(10,12,16,.55) 70%,rgba(10,12,16,0))}
.btn{cursor:pointer;border:0;padding:14px 30px;border-radius:10px;font-size:22px;font-weight:600;
 background:rgba(255,255,255,.18);color:#fff}
.btn:hover{background:rgba(255,255,255,.3)}
.btn.on{background:#22c55e}
.time{color:#e8e8ea;font-size:20px;font-variant-numeric:tabular-nums}
.stick{flex:1}
</style></head><body>
<div class='badge'><span class='dot'></span>PhotoWall · DComp 同树叠加</div>
<div class='bar'><button class='btn' id='b'>点击测试 · 已点 0 次</button>
<div class='time'>00:12 / 03:40</div><div class='stick'></div>
<button class='btn'>全屏</button></div>
<script>var n=0;document.getElementById('b').onclick=function(){n++;
this.textContent='点击测试 · 已点 '+n+' 次';this.classList.add('on');document.title='CLICK'+n;};</script>
</body></html>";
        web.CoreWebView2.NavigateToString(html);
        var swNav = System.Diagnostics.Stopwatch.StartNew();
        while (swNav.ElapsedMilliseconds < 2600) { PumpMessages(); Thread.Sleep(10); }
        Console.WriteLine("nav done bounds={0}", web.Bounds);
        web.MoveFocus(CoreWebView2MoveFocusReason.Programmatic);
        commit(dcomp);

        IntPtr mpv = mpv_create();
        mpv_set_option_string(mpv, "config", "no");
        mpv_set_option_string(mpv, "terminal", "no");
        mpv_set_option_string(mpv, "audio", "no");
        mpv_set_option_string(mpv, "vo", "libmpv");
        mpv_set_option_string(mpv, "gpu-api", "d3d11");
        mpv_set_option_string(mpv, "hwdec", "auto-safe");
        mpv_set_option_string(mpv, "keep-open", "yes");
        if (mpv_initialize(mpv) < 0) return 11;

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

        IntPtr fboParam = Marshal.AllocHGlobal(IntPtr.Size);
        Marshal.WriteIntPtr(fboParam, texRT);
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

        var beginDraw = Fn<SurfaceBeginDraw_t>(surface, 3);
        var endDraw = Fn<SurfaceEndDraw_t>(surface, 4);

        var sw = System.Diagnostics.Stopwatch.StartNew();
        int frames = 0, errs = 0, beginFail = 0, endFail = 0;
        Guid texIid = IID_ID3D11Texture2D;

        while (sw.Elapsed.TotalSeconds < secs && !quit)
        {
            PumpMessages();
            ulong upd = mpv_render_context_update(rctx);
            if ((upd & 1) == 0) { Thread.Sleep(1); continue; }

            int r = mpv_render_context_render(rctx, fboParams);
            if (r < 0) { errs++; continue; }

            POINT off; IntPtr dst;
            int bh = beginDraw(surface, IntPtr.Zero, ref texIid, out dst, out off);
            if (bh < 0) { beginFail++; continue; }
            copySub(devCtx, dst, 0, off.x, off.y, 0, texRT, 0, IntPtr.Zero);
            int eh = endDraw(surface);
            if (eh < 0) { endFail++; continue; }
            commit(dcomp);
            frames++;
            if (doClick && frames == 40)
            {
                SetForegroundWindow(hwnd);
                POINT o; o.x = 0; o.y = 0; ClientToScreen(hwnd, ref o);
                int bx = o.x + 32 + 100, by = o.y + ch - 96 + 48;
                Console.WriteLine("[click] at {0},{1}", bx, by);
                SetCursorPos(bx, by); Thread.Sleep(200);
                MouseDown(); Thread.Sleep(90); MouseUp();
            }
            if (doClick && frames == 120)
            {
                MouseDown(); Thread.Sleep(90); MouseUp();
            }
            if (doClick && frames == 200)
            {
                Console.WriteLine("[click] fwd move={0} down={1} up={2} err={3} title=[{4}]",
                    nMove, nDown, nUp, nErr, web.CoreWebView2.DocumentTitle);
            }
        }

        var pi = System.Diagnostics.Process.GetCurrentProcess();
        Console.WriteLine("RESULT: {0:F1}s 帧={1} ({2:F1} fps) render错={3} BeginDraw失败={4} EndDraw失败={5}",
            sw.Elapsed.TotalSeconds, frames, frames / sw.Elapsed.TotalSeconds, errs, beginFail, endFail);
        Console.WriteLine("输入统计 move={0} down={1} up={2} wheel={3} key={4} err={5}", nMove, nDown, nUp, nWheel, nKey, nErr);
        Console.WriteLine("CPU单核={0:F1}%  WS={1}MB  hwdec-current={2}",
            pi.TotalProcessorTime.TotalMilliseconds / sw.Elapsed.TotalMilliseconds * 100.0,
            pi.WorkingSet64 / (1024 * 1024), GetProp(mpv, "hwdec-current"));
        return 0;
    }

    static void WaitPump<Task_t>(Task<Task_t> t, int ms, string label)
    {
        var swc = System.Diagnostics.Stopwatch.StartNew();
        while (!t.IsCompleted && swc.ElapsedMilliseconds < ms) { PumpMessages(); Thread.Sleep(10); }
        Console.WriteLine("{0}: done={1} fault={2} {3}ms", label, t.IsCompleted, t.IsFaulted, swc.ElapsedMilliseconds);
    }
}
