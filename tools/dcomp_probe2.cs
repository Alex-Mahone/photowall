// 探针②：libmpv 视频 + WebView2 挂进同一棵 DirectComposition 树（零拷贝叠加）+ 鼠标输入转发
// 结构：DComp target(hwnd) → root visual → [videoVisual(swapchain), webVisual(WebView2 RootVisualTarget)]
using System;
using System.Drawing;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Web.WebView2.Core;

static class D2
{
    // ---------------- 常量 ----------------
    const string MPV = "libmpv-2.dll";
    const uint DXGI_FORMAT_R10G10B10A2_UNORM = 24;
    const uint DXGI_FORMAT_B8G8R8A8_UNORM = 87;
    const uint DXGI_USAGE_RENDER_TARGET_OUTPUT = 0x20;
    const int SWAP_EFFECT_FLIP_SEQUENTIAL = 3;

    const int FACTORY2_FOR_HWND = 15;
    const int FACTORY2_FOR_COMPOSITION = 17;
    const int SC_PRESENT = 8, SC_GETBUFFER = 9;

    const int DC_COMMIT = 3, DC_CREATE_TARGET_FOR_HWND = 6, DC_CREATE_VISUAL = 7;
    const int TG_SET_ROOT = 3;
    const int VIS_SET_CONTENT = 17, VIS_ADD_VISUAL = 18;

    static readonly Guid IID_IDXGIFactory2 = new Guid("50c83a1c-e072-4c48-87b0-3630fa36a6d0");
    static readonly Guid IID_IDXGIDevice = new Guid("54ec77fa-1377-44e6-8c32-88fd5f44c84c");
    static readonly Guid IID_IDCompositionDevice = new Guid("c37ea93a-e7aa-450d-b16f-9746cb0407f3");
    static readonly Guid IID_ID3D11Texture2D = new Guid("6f15aaf2-d208-4e89-9ab4-489535d34f9c");

    // ---------------- Win32 ----------------
    [StructLayout(LayoutKind.Sequential)]
    struct RECT { public int left, top, right, bottom; }
    [StructLayout(LayoutKind.Sequential)]
    struct POINT { public int x, y; }
    [StructLayout(LayoutKind.Sequential)]
    struct MSG
    {
        public IntPtr hwnd; public uint message; public IntPtr wParam, lParam;
        public uint time; public POINT pt; public uint lPrivate;
    }

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    static extern IntPtr CreateWindowExW(int exStyle, string cls, string name, int style,
        int x, int y, int w, int h, IntPtr parent, IntPtr menu, IntPtr inst, IntPtr param);
    [DllImport("user32.dll")] static extern bool ShowWindow(IntPtr h, int c);
    [DllImport("user32.dll")] static extern bool UpdateWindow(IntPtr h);
    [DllImport("user32.dll")] static extern bool PeekMessageW(out MSG m, IntPtr h, uint a, uint b, uint r);
    [DllImport("user32.dll")] static extern bool TranslateMessage(ref MSG m);
    [DllImport("user32.dll")] static extern IntPtr DispatchMessageW(ref MSG m);
    [DllImport("user32.dll")] static extern bool IsWindow(IntPtr h);
    [DllImport("user32.dll")] static extern bool DestroyWindow(IntPtr h);
    [DllImport("user32.dll")] static extern bool GetClientRect(IntPtr h, out RECT r);
    [DllImport("user32.dll")] static extern bool AdjustWindowRectEx(ref RECT r, int style, bool menu, int ex);
    [DllImport("user32.dll")] static extern bool SetFocus(IntPtr h);
    [DllImport("user32.dll")] static extern IntPtr SetCursor(IntPtr h);
    [DllImport("user32.dll")] static extern int GetSystemMetrics(int i);
    [DllImport("user32.dll")] static extern bool ScreenToClient(IntPtr h, ref POINT p);
    [DllImport("ole32.dll")] static extern int CoInitializeEx(IntPtr p, int flags);

    // ---------------- D3D11 ----------------
    [DllImport("d3d11.dll")] static extern int D3D11CreateDevice(IntPtr adapter, int driverType, IntPtr software,
        uint flags, int[] featureLevels, uint numLevels, uint sdkVersion, out IntPtr device, out int featureLevel, out IntPtr context);
    [DllImport("dxgi.dll")] static extern int CreateDXGIFactory1(ref Guid riid, out IntPtr factory);
    [DllImport("dcomp.dll")] static extern int DCompositionCreateDevice(IntPtr dxgiDevice, ref Guid iid, out IntPtr dcomp);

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
        public uint Width, Height, Format, Stereo, SampleCount, SampleQuality;
        public uint BufferUsage, BufferCount, Scaling, SwapEffect, AlphaMode, Flags;
    }

    delegate int CreateTex2D_t(IntPtr self, ref Tex2DDesc d, IntPtr init, out IntPtr tex);
    delegate void CopyRes_t(IntPtr self, IntPtr dst, IntPtr src);
    delegate int GetBuffer_t(IntPtr self, uint idx, ref Guid iid, out IntPtr surface);
    delegate int Present_t(IntPtr self, uint sync, uint flags);
    delegate int QueryInterface_t(IntPtr self, ref Guid iid, out IntPtr ppv);
    delegate int GetAdapter_t(IntPtr self, out IntPtr adapter);
    delegate int GetParent_t(IntPtr self, ref Guid iid, out IntPtr parent);
    delegate int CreateSwapChainForHwnd_t(IntPtr self, IntPtr dev, IntPtr hwnd, ref SwapChainDesc1 d, IntPtr fs, IntPtr out_, out IntPtr sc);
    delegate int CreateSwapChainForComposition_t(IntPtr self, IntPtr dev, ref SwapChainDesc1 d, IntPtr restrict, IntPtr out_, out IntPtr sc);

    // DComp
    delegate int CreateTargetForHwnd_t(IntPtr self, IntPtr hwnd, int topmost, out IntPtr target);
    delegate int CreateVisual_t(IntPtr self, out IntPtr visual);
    delegate int SetRoot_t(IntPtr self, IntPtr visual);
    delegate int SetContent_t(IntPtr self, IntPtr content);
    delegate int AddVisual_t(IntPtr self, IntPtr visual, int insertAbove, IntPtr referenceVisual);
    delegate int Commit_t(IntPtr self);

    // ---------------- mpv ----------------
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern IntPtr mpv_create();
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern int mpv_initialize(IntPtr ctx);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern int mpv_set_option_string(IntPtr ctx, string k, string v);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern int mpv_command(IntPtr ctx, IntPtr args);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern IntPtr mpv_wait_event(IntPtr ctx, double timeout);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern IntPtr mpv_get_property_string(IntPtr ctx, string name);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern void mpv_free(IntPtr p);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern int mpv_render_context_create(out IntPtr res, IntPtr ctx, IntPtr prm);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern int mpv_render_context_render(IntPtr rctx, IntPtr prm);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern ulong mpv_render_context_update(IntPtr rctx);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern void mpv_render_context_set_parameter(IntPtr rctx, IntPtr prm);

    [StructLayout(LayoutKind.Sequential)] struct RenderParam { public int type; public IntPtr data; }
    [StructLayout(LayoutKind.Sequential)] struct MpvEvent { public int eventId; public int error; public ulong replyUserdata; public IntPtr data; }

    // ---------------- 工具 ----------------
    static IntPtr Slot(IntPtr obj, int i) { return Marshal.ReadIntPtr(Marshal.ReadIntPtr(obj), i * IntPtr.Size); }
    static T Fn<T>(IntPtr obj, int i) where T : class { return (T)(object)Marshal.GetDelegateForFunctionPointer(Slot(obj, i), typeof(T)); }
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

    // ---------------- 主流程 ----------------
    static bool quit = false;
    static CoreWebView2CompositionController web;
    static string statusLine = "WebView2 初始化中…";
    static bool keyHeld = false;

    static void PumpMessages(IntPtr hwnd)
    {
        MSG m;
        while (PeekMessageW(out m, IntPtr.Zero, 0, 0, 1))
        {
            uint msg = m.message;
            if (msg == 0x0012 && m.hwnd == hwnd) quit = true;
            if (msg == 0x0010) quit = true;   // WM_CLOSE
            if (web != null) ForwardInput(msg, m.wParam, m.lParam);
            TranslateMessage(ref m);
            DispatchMessageW(ref m);
        }
        if (!IsWindow(hwnd)) quit = true;
    }

    // 鼠标事件转发给 WebView2（composition 模式必须宿主自己转发）
    static void ForwardInput(uint msg, IntPtr w, IntPtr l)
    {
        try
        {
            int x = (short)(l.ToInt64() & 0xFFFF);
            int y = (short)((l.ToInt64() >> 16) & 0xFFFF);
            var pt = new Point(x, y);
            var keys = CoreWebView2MouseEventVirtualKeys.None;
            switch (msg)
            {
                case 0x0200: // WM_MOUSEMOVE
                    web.SendMouseInput(CoreWebView2MouseEventKind.Move, keys, 0, pt);
                    break;
                case 0x0201: // WM_LBUTTONDOWN
                    SetFocus(IntPtr.Zero);
                    web.SendMouseInput(CoreWebView2MouseEventKind.LeftButtonDown, keys, 0, pt);
                    break;
                case 0x0202: // WM_LBUTTONUP
                    web.SendMouseInput(CoreWebView2MouseEventKind.LeftButtonUp, keys, 0, pt);
                    break;
                case 0x0204: // WM_RBUTTONDOWN
                    web.SendMouseInput(CoreWebView2MouseEventKind.RightButtonDown, keys, 0, pt);
                    break;
                case 0x0205:
                    web.SendMouseInput(CoreWebView2MouseEventKind.RightButtonUp, keys, 0, pt);
                    break;
                case 0x020A: // WM_MOUSEWHEEL
                    {
                        int delta = (short)((w.ToInt64() >> 16) & 0xFFFF);
                        POINT sp; sp.x = x; sp.y = y;
                        web.SendMouseInput(CoreWebView2MouseEventKind.Wheel, keys, unchecked((uint)(uint)(delta * 120 / 120 * 120)), new Point(sp.x, sp.y));
                        break;
                    }
                case 0x0100: // WM_KEYDOWN
                    keyHeld = true;
                    break;
                case 0x0101:
                    keyHeld = false;
                    break;
            }
        }
        catch (Exception ex) { Console.WriteLine("[input] {0}", ex.GetType().Name); }
    }

    [STAThread]
    static int Main(string[] argv)
    {
        string file = argv.Length > 0 ? argv[0] :
            @"C:\Users\Jeff\Pictures\整理库\02_拍摄视频\2015\2015-12\IMG_E0085.MOV";
        int W = argv.Length > 2 ? int.Parse(argv[1]) : 1280;
        int H = argv.Length > 2 ? int.Parse(argv[2]) : 720;
        double secs = argv.Length > 3 ? double.Parse(argv[3]) : 30.0;
        string udf = argv.Length > 4 ? argv[4] : @"C:\Users\Jeff\Code\projects\photowall\build\wv2probe\udf2";

        int cohr = CoInitializeEx(IntPtr.Zero, 2 /*APARTMENTTHREADED*/);
        Console.WriteLine("CoInitializeEx hr=0x{0:X8}", cohr);

        // 1) 窗口
        int style = unchecked((int)0x00CF0000);
        RECT rc = new RECT { left = 0, top = 0, right = W, bottom = H };
        AdjustWindowRectEx(ref rc, style, false, 0);
        IntPtr hwnd = CreateWindowExW(0, "STATIC", "Probe2 · DComp 同树：libmpv + WebView2",
            style | 0x10000000, 80, 60, rc.right - rc.left, rc.bottom - rc.top,
            IntPtr.Zero, IntPtr.Zero, IntPtr.Zero, IntPtr.Zero);
        Console.WriteLine("hwnd={0}", hwnd);
        if (hwnd == IntPtr.Zero) return 2;
        ShowWindow(hwnd, 5); UpdateWindow(hwnd);
        RECT cr; GetClientRect(hwnd, out cr);
        int cw = cr.right - cr.left, ch = cr.bottom - cr.top;
        Console.WriteLine("client={0}x{1}", cw, ch);

        // 2) D3D11
        IntPtr dev, devCtx; int fl;
        int hr = D3D11CreateDevice(IntPtr.Zero, 1, IntPtr.Zero, 0x20,
            new int[] { 0xB100, 0xB000, 0xA100, 0xA000 }, 4, 7, out dev, out fl, out devCtx);
        Console.WriteLine("D3D11CreateDevice hr=0x{0:X8} fl=0x{1:X}", hr, fl);
        if (hr < 0) return 3;

        // 3) DComp 设备
        Guid giid = IID_IDXGIDevice;
        IntPtr dxgiDev;
        int qhr = Fn<QueryInterface_t>(dev, 0)(dev, ref giid, out dxgiDev);
        Console.WriteLine("QI IDXGIDevice hr=0x{0:X8} p={1}", qhr, dxgiDev);
        if (qhr < 0) return 4;

        Guid dcid = IID_IDCompositionDevice;
        IntPtr dcomp;
        hr = DCompositionCreateDevice(dxgiDev, ref dcid, out dcomp);
        Console.WriteLine("DCompositionCreateDevice hr=0x{0:X8} p={1}", hr, dcomp);
        if (hr < 0) return 5;

        IntPtr target, rootVis, videoVis, webVis;
        hr = Fn<CreateTargetForHwnd_t>(dcomp, DC_CREATE_TARGET_FOR_HWND)(dcomp, hwnd, 1, out target);
        Console.WriteLine("CreateTargetForHwnd hr=0x{0:X8} p={1}", hr, target);
        hr = Fn<CreateVisual_t>(dcomp, DC_CREATE_VISUAL)(dcomp, out rootVis);
        hr = Fn<CreateVisual_t>(dcomp, DC_CREATE_VISUAL)(dcomp, out videoVis);
        hr = Fn<CreateVisual_t>(dcomp, DC_CREATE_VISUAL)(dcomp, out webVis);
        Console.WriteLine("create visuals root={0} video={1} web={2}", rootVis, videoVis, webVis);

        Fn<SetRoot_t>(target, TG_SET_ROOT)(target, rootVis);
        // root 下：video 在下，web 在上
        Fn<AddVisual_t>(rootVis, VIS_ADD_VISUAL)(rootVis, videoVis, 0, IntPtr.Zero);
        Fn<AddVisual_t>(rootVis, VIS_ADD_VISUAL)(rootVis, webVis, 1, IntPtr.Zero);

        // 4) composition 交换链（10bit，失败回退 BGRA8）
        // 工厂必须来自设备所在适配器，否则 create 会失败（本机双 GPU）
        IntPtr adapter;
        int ahr = Fn<GetAdapter_t>(dxgiDev, 7)(dxgiDev, out adapter);
        Console.WriteLine("IDXGIDevice::GetAdapter hr=0x{0:X8} p={1}", ahr, adapter);

        IntPtr factory = IntPtr.Zero;
        Guid f2 = IID_IDXGIFactory2;
        if (ahr >= 0)
        {
            hr = Fn<GetParent_t>(adapter, 6)(adapter, ref f2, out factory);
            Console.WriteLine("Adapter::GetParent(IDXGIFactory2) hr=0x{0:X8} p={1}", hr, factory);
        }
        if (factory == IntPtr.Zero)
        {
            hr = CreateDXGIFactory1(ref f2, out factory);
            Console.WriteLine("CreateDXGIFactory1 hr=0x{0:X8}", hr);
        }
        if (factory == IntPtr.Zero) return 6;

        IntPtr sc = IntPtr.Zero;
        uint useFormat = DXGI_FORMAT_R10G10B10A2_UNORM;
        for (int attempt = 0; attempt < 2 && sc == IntPtr.Zero; attempt++)
        {
            var sd = new SwapChainDesc1
            {
                Width = (uint)cw, Height = (uint)ch,
                Format = attempt == 0 ? DXGI_FORMAT_R10G10B10A2_UNORM : DXGI_FORMAT_B8G8R8A8_UNORM,
                Stereo = 0, SampleCount = 1, SampleQuality = 0,
                BufferUsage = DXGI_USAGE_RENDER_TARGET_OUTPUT, BufferCount = 2,
                Scaling = 0, SwapEffect = SWAP_EFFECT_FLIP_SEQUENTIAL,
                AlphaMode = 1 /*PREMULTIPLIED*/, Flags = 0
            };
            hr = Fn<CreateSwapChainForComposition_t>(factory, FACTORY2_FOR_COMPOSITION)(factory, dev, ref sd, IntPtr.Zero, IntPtr.Zero, out sc);
            Console.WriteLine("CreateSwapChainForComposition(fmt={0}) hr=0x{1:X8} sc={2}",
                attempt == 0 ? "R10G10B10A2" : "BGRA8", hr, sc);
            if (hr < 0) sc = IntPtr.Zero;
            else useFormat = attempt == 0 ? DXGI_FORMAT_R10G10B10A2_UNORM : DXGI_FORMAT_B8G8R8A8_UNORM;
        }
        if (sc == IntPtr.Zero) return 6;

        // 视频 visual 的内容 = 交换链
        hr = Fn<SetContent_t>(videoVis, VIS_SET_CONTENT)(videoVis, sc);
        Console.WriteLine("SetContent(videoVis, swapchain) hr=0x{0:X8}", hr);

        // 5) 渲染纹理 + Present
        var rtDesc = new Tex2DDesc
        {
            Width = (uint)cw, Height = (uint)ch, MipLevels = 1, ArraySize = 1,
            Format = useFormat, Sample = new SampleDesc { Count = 1, Quality = 0 },
            Usage = 0, BindFlags = 0x20 | 0x8, CPUAccessFlags = 0, MiscFlags = 0
        };
        IntPtr texRT;
        hr = Fn<CreateTex2D_t>(dev, 5)(dev, ref rtDesc, IntPtr.Zero, out texRT);
        Console.WriteLine("CreateTexture2D(rt) hr=0x{0:X8} tex={1}", hr, texRT);

        var copyRes = Fn<CopyRes_t>(devCtx, 47);
        var getBuffer = Fn<GetBuffer_t>(sc, SC_GETBUFFER);
        var present = Fn<Present_t>(sc, SC_PRESENT);
        var commit = Fn<Commit_t>(dcomp, DC_COMMIT);

        // 6) WebView2 composition controller
        var envTask = CoreWebView2Environment.CreateAsync(null, udf, null);
        WaitWithPump(envTask, hwnd, 20000, "CreateEnvironment");
        if (!envTask.IsCompleted || envTask.IsFaulted)
        {
            Console.WriteLine("环境创建失败: {0}", envTask.Exception == null ? "timeout" : envTask.Exception.GetBaseException().Message);
            return 7;
        }
        var env = envTask.Result;
        Console.WriteLine("WebView2 runtime={0}", env.BrowserVersionString);

        var ctlTask = env.CreateCoreWebView2CompositionControllerAsync(hwnd);
        WaitWithPump(ctlTask, hwnd, 20000, "CreateCompositionController");
        if (!ctlTask.IsCompleted || ctlTask.IsFaulted)
        {
            Console.WriteLine("composition controller 失败: {0}", ctlTask.Exception == null ? "timeout" : ctlTask.Exception.GetBaseException().Message);
            return 8;
        }
        web = ctlTask.Result;
        Console.WriteLine("composition controller ok, parent={0}", web.ParentWindow);

        // 把我们的 DComp visual 交给 WebView2 当根视觉
        try
        {
            web.RootVisualTarget = Marshal.GetObjectForIUnknown(webVis);
            Console.WriteLine("RootVisualTarget 设置成功");
        }
        catch (Exception ex)
        {
            Console.WriteLine("RootVisualTarget 设置失败: {0}: {1}", ex.GetType().Name, ex.Message);
            return 9;
        }

        web.Bounds = new Rectangle(0, 0, cw, ch);
        web.RasterizationScale = 1.0;
        web.ShouldDetectMonitorScaleChanges = false;
        web.DefaultBackgroundColor = Color.FromArgb(0, 0, 0, 0); // 透明，视频透出来
        web.IsVisible = true;

        hr = commit(dcomp);
        Console.WriteLine("Commit hr=0x{0:X8}", hr);

        // 页面：证明"同窗叠加"——半透明底部控制条 + 角标 + 可点击按钮
        string html = @"<!doctype html><html><head><meta charset='utf-8'><style>
html,body{margin:0;height:100%;background:transparent;font:13px/1.5 'Segoe UI','Microsoft YaHei',sans-serif;color:#fff;overflow:hidden;-webkit-user-select:none}
#badge{position:absolute;left:16px;top:14px;padding:6px 12px;border-radius:8px;background:rgba(0,0,0,.55);font-size:12px;letter-spacing:.4px}
#bar{position:absolute;left:0;right:0;bottom:0;height:64px;display:flex;align-items:center;gap:14px;padding:0 18px;
     background:linear-gradient(to top,rgba(0,0,0,.78),rgba(0,0,0,.30) 70%,rgba(0,0,0,0));box-sizing:border-box}
#play{width:34px;height:34px;border-radius:50%;border:0;background:rgba(255,255,255,.92);color:#111;font-size:13px;cursor:pointer}
#play:hover{background:#fff;transform:scale(1.06)}
#track{flex:1;height:4px;border-radius:2px;background:rgba(255,255,255,.28);position:relative;cursor:pointer}
#fill{position:absolute;left:0;top:0;bottom:0;width:32%;border-radius:2px;background:#e8b64c}
#t{font-variant-numeric:tabular-nums;opacity:.85}
#msg{position:absolute;left:50%;top:44%;transform:translate(-50%,-50%);font-size:20px;font-weight:600;
     text-shadow:0 2px 12px rgba(0,0,0,.7);opacity:.0;transition:opacity .25s}
#msg.on{opacity:1}
</style></head><body>
<div id='badge'>WebView2 · DirectComposition 同树叠加</div>
<div id='msg'></div>
<div id='bar'>
  <button id='play'>▶</button>
  <div id='track'><div id='fill'></div></div>
  <div id='t'>00:00 / 00:00</div>
</div>
<script>
const m=document.getElementById('msg'),p=document.getElementById('play');
let on=false;
p.onclick=()=>{on=!on;p.textContent=on?'❚❚':'▶';m.textContent=on?'HTML 控制条点击生效 → 视频区仍在同一视觉树':'暂停状态';m.classList.add('on');setTimeout(()=>m.classList.remove('on'),1200)};
document.getElementById('track').onclick=e=>{const r=e.currentTarget.getBoundingClientRect();document.getElementById('fill').style.width=((e.clientX-r.left)/r.width*100)+'%'};
</script></body></html>";
        web.CoreWebView2.NavigateToString(html);
        web.MoveFocus(CoreWebView2MoveFocusReason.Programmatic);
        commit(dcomp);

        // 7) mpv
        IntPtr mpv = mpv_create();
        mpv_set_option_string(mpv, "config", "no");
        mpv_set_option_string(mpv, "terminal", "no");
        mpv_set_option_string(mpv, "audio", "no");
        mpv_set_option_string(mpv, "vo", "libmpv");
        mpv_set_option_string(mpv, "gpu-api", "d3d11");
        mpv_set_option_string(mpv, "hwdec", "auto-safe");
        mpv_set_option_string(mpv, "keep-open", "yes");
        if (mpv_initialize(mpv) < 0) { Console.WriteLine("mpv_initialize 失败"); return 10; }

        IntPtr a0 = StrPtr("d3d11");
        var initPrm = new RenderParam[] { new RenderParam { type = 1, data = a0 } };
        IntPtr prmArr = Marshal.AllocHGlobal(Marshal.SizeOf(typeof(RenderParam)) * 2);
        Marshal.StructureToPtr(initPrm[0], prmArr, false);
        Marshal.StructureToPtr(new RenderParam { type = 0, data = IntPtr.Zero }, (IntPtr)(prmArr.ToInt64() + Marshal.SizeOf(typeof(RenderParam))), false);

        IntPtr rctx;
        int rhr = mpv_render_context_create(out rctx, mpv, prmArr);
        Console.WriteLine("mpv_render_context_create hr={0}", rhr);
        if (rhr < 0) return 11;

        // swapchain 尺寸
        var sp = new RenderParam { type = 22 /*D3D11_FBO*/, data = texRT };
        IntPtr fbo = Marshal.AllocHGlobal(Marshal.SizeOf(typeof(RenderParam)));
        Marshal.StructureToPtr(sp, fbo, false);
        IntPtr fboParams = Marshal.AllocHGlobal(Marshal.SizeOf(typeof(RenderParam)) * 2);
        Marshal.StructureToPtr(sp, fboParams, false);
        Marshal.StructureToPtr(new RenderParam { type = 0, data = IntPtr.Zero }, (IntPtr)(fboParams.ToInt64() + Marshal.SizeOf(typeof(RenderParam))), false);

        RunMpv(mpv, "loadfile", file);
        Console.WriteLine("loadfile -> {0}", file);

        // 等加载
        var swLoad = System.Diagnostics.Stopwatch.StartNew();
        while (swLoad.ElapsedMilliseconds < 15000 && !quit)
        {
            PumpMessages(hwnd);
            IntPtr ev = mpv_wait_event(mpv, 0.05);
            var e = (MpvEvent)Marshal.PtrToStructure(ev, typeof(MpvEvent));
            if (e.eventId == 6) break;          // FILE_LOADED
            if (e.eventId == 7) { Console.WriteLine("播放错误 {0}", e.error); break; }
        }
        Console.WriteLine("params: {0}x{1} hwdec={2} vo-configured={3}",
            GetProp(mpv, "width"), GetProp(mpv, "height"), GetProp(mpv, "hwdec"), GetProp(mpv, "vo-configured"));

        // 8) 主循环：渲染 → 拷进 backbuffer → Present
        var sw = System.Diagnostics.Stopwatch.StartNew();
        int presents = 0, newFrames = 0, getBufErr = 0, renderErr = 0;
        while (sw.Elapsed.TotalSeconds < secs && !quit)
        {
            PumpMessages(hwnd);
            ulong upd = mpv_render_context_update(rctx);
            if ((upd & 1) == 0) { Thread.Sleep(2); continue; }
            newFrames++;

            int r = mpv_render_context_render(rctx, fboParams);
            if (r < 0) { renderErr++; if (renderErr < 4) Console.WriteLine("render err {0}", r); }

            IntPtr buf;
            Guid iid = IID_ID3D11Texture2D;
            if (getBuffer(sc, 0, ref iid, out buf) < 0) { getBufErr++; Thread.Sleep(2); continue; }
            copyRes(devCtx, buf, texRT);
            Marshal.Release(buf);

            int phr = present(sc, 1, 0);
            if (phr >= 0) presents++;
            else if (presents + getBufErr == 0) Console.WriteLine("Present hr=0x{0:X8}", phr);
        }

        var pi = System.Diagnostics.Process.GetCurrentProcess();
        Console.WriteLine("RESULT: 时长 {0:F1}s  Present={1} 新帧={2} ({3:F1} fps) GetBuffer失败={4} render错误={5}",
            sw.Elapsed.TotalSeconds, presents, newFrames, presents / sw.Elapsed.TotalSeconds, getBufErr, renderErr);
        Console.WriteLine("CPU单核={0:F1}%  WS={1}MB  hwdec-current={2}",
            pi.TotalProcessorTime.TotalMilliseconds / sw.Elapsed.TotalMilliseconds * 100.0,
            pi.WorkingSet64 / (1024 * 1024), GetProp(mpv, "hwdec-current"));
        return 0;
    }

    static void WaitWithPump<T>(Task<T> task, IntPtr hwnd, int timeoutMs, string label)
    {
        var swc = System.Diagnostics.Stopwatch.StartNew();
        while (!task.IsCompleted && swc.ElapsedMilliseconds < timeoutMs)
        {
            PumpMessages(hwnd);
            Thread.Sleep(10);
        }
        Console.WriteLine("{0}: completed={1} faulted={2} {3}ms", label, task.IsCompleted, task.IsFaulted, swc.ElapsedMilliseconds);
    }
}
