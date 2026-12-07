// C2 纹理桥 PoC：libmpv(D3D11 硬解) → 我们自建 D3D11 共享纹理 → D3D9Ex 共享纹理
//                → D3DImage → WPF 窗口 → 上层 WebView2CompositionControl(网页 UI)
// 验收：截图里必须同时看到【真视频画面】+【网页 HTML 控制条】。
// 编译：csc /platform:x64 /target:exe /out:build\tb\tbwpf.exe
//        /r:PresentationCore.dll /r:PresentationFramework.dll /r:WindowsBase.dll /r:System.Xaml.dll
//        /r:build\wv2probe\lib\net462\Microsoft.Web.WebView2.Core.dll /r:...\Microsoft.Web.WebView2.Wpf.dll
using System;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Media.Imaging;
using System.Windows.Interop;
using System.Windows.Threading;
using System.Runtime.InteropServices;
using Microsoft.Web.WebView2.Wpf;

public class TexBridge
{
    const string MPV = @"C:\Users\Jeff\Code\projects\photowall\build\libmpv\libmpv-2.dll";
    const int W = 1280, H = 720;

    // ---------- libmpv ----------
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern IntPtr mpv_create();
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern int mpv_initialize(IntPtr c);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern int mpv_set_option_string(IntPtr c, string n, string v);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern int mpv_command(IntPtr c, IntPtr a);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern IntPtr mpv_get_property_string(IntPtr c, string n);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern void mpv_free(IntPtr p);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern int mpv_render_context_create(out IntPtr r, IntPtr c, IntPtr p);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern int mpv_render_context_render(IntPtr r, IntPtr p);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern ulong mpv_render_context_update(IntPtr r);

    [StructLayout(LayoutKind.Sequential)] struct RParam { public int type; public IntPtr data; }
    [StructLayout(LayoutKind.Sequential)] struct SampleDesc { public uint Count; public int Quality; }
    [StructLayout(LayoutKind.Sequential)] struct Tex2DDesc
    {
        public uint Width, Height, MipLevels, ArraySize, Format;
        public SampleDesc Sample;
        public uint Usage, BindFlags, CPUAccessFlags, MiscFlags;
    }
    [StructLayout(LayoutKind.Sequential)] struct PresentParams
    {
        public uint BackBufferWidth, BackBufferHeight, BackBufferFormat, BackBufferCount;
        public int MultiSampleType, MultiSampleQuality, SwapEffect;
        public IntPtr hDeviceWindow;
        public int Windowed, EnableAutoDepthStencil, AutoDepthStencilFormat, Flags;
        public uint FullScreen_RefreshRateInHz, PresentationInterval;
    }

    delegate int DropC(IntPtr s, ref Guid iid, out IntPtr ppv);
    delegate int CreateTex2D_t(IntPtr s, ref Tex2DDesc d, IntPtr i, out IntPtr t);
    delegate int GetSharedHandle_t(IntPtr s, out IntPtr h);
    delegate int D3D9Create9Ex_t(uint sdk, out IntPtr d);
    delegate int CreateDeviceEx_t(IntPtr s, uint adapter, int type, IntPtr hwnd, uint flags, ref PresentParams pp, IntPtr dm, out IntPtr dev);
    delegate int D3D9CreateTexture_t(IntPtr s, uint w, uint h, uint levels, uint usage, uint fmt, uint pool, out IntPtr tex, ref IntPtr shared);
    delegate int GetSurfaceLevel_t(IntPtr s, uint level, out IntPtr surf);

    [DllImport("d3d11.dll")] static extern int D3D11CreateDevice(IntPtr a, int dt, IntPtr sw, uint fl, int[] lv, uint n, uint sdk, out IntPtr dev, out int fle, out IntPtr ctx);
    [DllImport("d3d9.dll")] static extern int Direct3DCreate9Ex(uint sdk, out IntPtr d3d9ex);

    static IntPtr Slot(IntPtr o, int i) { IntPtr v = Marshal.ReadIntPtr(o); return Marshal.ReadIntPtr(v, i * IntPtr.Size); }
    static T Fn<T>(IntPtr o, int i) where T : class { return (T)(object)Marshal.GetDelegateForFunctionPointer(Slot(o, i), typeof(T)); }
    static IntPtr Utf8(string s)
    {
        byte[] b = System.Text.Encoding.UTF8.GetBytes(s);
        IntPtr p = Marshal.AllocHGlobal(b.Length + 1);
        Marshal.Copy(b, 0, p, b.Length); Marshal.WriteByte(p, b.Length, 0); return p;
    }
    static string Prop(IntPtr mpv, string n)
    {
        IntPtr p = mpv_get_property_string(mpv, n); if (p == IntPtr.Zero) return null;
        string s = Marshal.PtrToStringAnsi(p); mpv_free(p); return s;
    }

    static Window _win; static WebView2CompositionControl _web; static D3DImage _img;
    static IntPtr _rctx, _fboParams, _mpv, _surf;
    static long _frames, _renders;
    static string _file, _out;
    static DateTime _t0;
    static bool _shot;

    [STAThread]
    public static void Main(string[] argv)
    {
        AppDomain.CurrentDomain.UnhandledException += delegate(object s, UnhandledExceptionEventArgs e) {
            Exception ex = e.ExceptionObject as Exception;
            System.IO.File.WriteAllText(@"C:\Users\Jeff\Code\projects\photowall\build\tb\err.txt",
                ex != null ? ex.ToString() : "null");
        };
        try
        {
            string file = argv.Length > 0 ? argv[0] :
                @"C:\Users\Jeff\Pictures\整理库\02_拍摄视频\2015\2015-12\IMG_E0085.MOV";
            string outPng = argv.Length > 1 ? argv[1] :
                @"C:\Users\Jeff\Code\projects\photowall\build\tb\texbridge.png";
            Run(file, outPng);
        }
        catch (Exception ex) { System.IO.File.WriteAllText(@"C:\Users\Jeff\Code\projects\photowall\build\tb\err.txt", ex.ToString()); }
    }

    public static void Run(string file, string outPng)
    {
        _file = file; _out = outPng;
        var app = new Application();
        app.Startup += delegate { Build(); };
        app.Run();
    }

    static void Build()
    {
        _win = new Window
        {
            Title = "C2 texture bridge probe",
            Width = W + 16,
            Height = H + 39,
            Left = 120,
            Top = 100,
            Topmost = true,
            Background = Brushes.Black,
            WindowStartupLocation = WindowStartupLocation.Manual
        };
        var root = new Grid();

        _img = new D3DImage();
        root.Children.Add(new Image { Source = _img, Stretch = Stretch.Uniform });

        _web = new WebView2CompositionControl { DefaultBackgroundColor = System.Drawing.Color.Transparent };
        root.Children.Add(_web);

        _win.Content = root;
        _win.Show();

        // 等 HWND 就绪后建 D3D11/D3D9/mpv
        _win.Dispatcher.BeginInvoke(new Action(InitAll), DispatcherPriority.ApplicationIdle);
    }

    static void InitAll()
    {
        IntPtr dev, ctx; int fle;
        int hr = D3D11CreateDevice(IntPtr.Zero, 1, IntPtr.Zero, 0x20,
            new int[] { 0xB100, 0xB000, 0xA100, 0xA000 }, 4, 7, out dev, out fle, out ctx);
        Console.WriteLine("D3D11CreateDevice hr=0x{0:X8} fl=0x{1:X}", hr, fle);

        var d = new Tex2DDesc
        {
            Width = W, Height = H, MipLevels = 1, ArraySize = 1, Format = 87,
            Sample = new SampleDesc { Count = 1, Quality = 0 },
            Usage = 0, BindFlags = 0x20 | 0x8, CPUAccessFlags = 0, MiscFlags = 0x2
        };
        IntPtr tex;
        hr = Fn<CreateTex2D_t>(dev, 5)(dev, ref d, IntPtr.Zero, out tex);
        Console.WriteLine("d3d11 tex hr=0x{0:X8}", hr);

        // 共享句柄
        Guid iidResource = new Guid("035f3ab4-482e-4e50-b41f-8a7f8bd8960b");
        IntPtr dxgiRes;
        hr = Fn<DropC>(tex, 0)(tex, ref iidResource, out dxgiRes);
        Console.WriteLine("QI IDXGIResource hr=0x{0:X8} p={1}", hr, dxgiRes);
        IntPtr shared;
        hr = Fn<GetSharedHandle_t>(dxgiRes, 7)(dxgiRes, out shared);
        Console.WriteLine("GetSharedHandle hr=0x{0:X8} handle=0x{1:X}", hr, shared.ToInt64());

        // D3D9Ex
        IntPtr d3d9;
        hr = Direct3DCreate9Ex(32, out d3d9);
        Console.WriteLine("Direct3DCreate9Ex hr=0x{0:X8}", hr);
        IntPtr hwnd = new System.Windows.Interop.WindowInteropHelper(_win).Handle;
        var pp = new PresentParams
        {
            BackBufferWidth = (uint)W,
            BackBufferHeight = (uint)H,
            BackBufferFormat = 0,   // D3DFMT_UNKNOWN
            BackBufferCount = 0,
            MultiSampleType = 0,
            MultiSampleQuality = 0,
            SwapEffect = 1,         // DISCARD
            hDeviceWindow = hwnd,
            Windowed = 1,
            EnableAutoDepthStencil = 0,
            AutoDepthStencilFormat = 0,
            Flags = 0,
            FullScreen_RefreshRateInHz = 0,
            PresentationInterval = 0
        };
        IntPtr d3ddev;
        hr = Fn<CreateDeviceEx_t>(d3d9, 18)(d3d9, 0, 1 /*HAL*/, hwnd, 0x44 /*HARDWARE_VP|MULTITHREADED*/, ref pp, IntPtr.Zero, out d3ddev);
        Console.WriteLine("CreateDeviceEx hr=0x{0:X8} dev={1}", hr, d3ddev);
        if (hr < 0) { Console.WriteLine("D3D9 失败，终止"); Application.Current.Shutdown(); return; }

        IntPtr surfTex;
        IntPtr sh = shared;
        hr = Fn<D3D9CreateTexture_t>(d3ddev, 23)(d3ddev, W, H, 1, 1 /*RENDERTARGET*/, 21 /*A8R8G8B8*/, 0 /*DEFAULT*/, out surfTex, ref sh);
        Console.WriteLine("D3D9 CreateTexture(shared) hr=0x{0:X8} tex={1}", hr, surfTex);
        if (hr < 0) { Console.WriteLine("共享纹理打开失败，终止"); Application.Current.Shutdown(); return; }

        hr = Fn<GetSurfaceLevel_t>(surfTex, 16)(surfTex, 0, out _surf);
        Console.WriteLine("GetSurfaceLevel hr=0x{0:X8} surf={1}", hr, _surf);

        _img.Lock();
        try
        {
            _img.SetBackBuffer(D3DResourceType.IDirect3DSurface9, _surf);
            _img.AddDirtyRect(new Int32Rect(0, 0, W, H));
        }
        catch (Exception ex) { Console.WriteLine("SetBackBuffer 失败: " + ex.Message); }
        _img.Unlock();
        Console.WriteLine("IsFrontBufferAvailable={0}", _img.IsFrontBufferAvailable);

        // mpv
        _mpv = mpv_create();
        mpv_set_option_string(_mpv, "config", "no");
        mpv_set_option_string(_mpv, "terminal", "no");
        mpv_set_option_string(_mpv, "audio", "no");
        mpv_set_option_string(_mpv, "gpu-api", "d3d11");
        mpv_set_option_string(_mpv, "vo", "libmpv");
        mpv_set_option_string(_mpv, "hwdec", "auto-safe");
        mpv_set_option_string(_mpv, "keep-open", "yes");
        mpv_set_option_string(_mpv, "loop", "yes");
        mpv_initialize(_mpv);

        IntPtr initP = Marshal.AllocHGlobal(IntPtr.Size);
        Marshal.WriteIntPtr(initP, dev);
        IntPtr prm = Marshal.AllocHGlobal(Marshal.SizeOf(typeof(RParam)) * 3);
        var rp = new RParam { type = 1, data = Utf8("d3d11") };
        Marshal.StructureToPtr(rp, prm, false);
        rp = new RParam { type = 21, data = initP };
        Marshal.StructureToPtr(rp, (IntPtr)((long)prm + Marshal.SizeOf(typeof(RParam))), false);
        rp = new RParam { type = 0, data = IntPtr.Zero };
        Marshal.StructureToPtr(rp, (IntPtr)((long)prm + Marshal.SizeOf(typeof(RParam)) * 2), false);
        hr = mpv_render_context_create(out _rctx, _mpv, prm);
        Console.WriteLine("render_context_create hr={0}", hr);

        IntPtr fbo = Marshal.AllocHGlobal(IntPtr.Size);
        Marshal.WriteIntPtr(fbo, tex);
        _fboParams = Marshal.AllocHGlobal(Marshal.SizeOf(typeof(RParam)) * 2);
        rp = new RParam { type = 22, data = fbo };
        Marshal.StructureToPtr(rp, _fboParams, false);
        rp = new RParam { type = 0, data = IntPtr.Zero };
        Marshal.StructureToPtr(rp, (IntPtr)((long)_fboParams + Marshal.SizeOf(typeof(RParam))), false);

        IntPtr[] arr = new IntPtr[] { Utf8("loadfile"), Utf8(_file), IntPtr.Zero };
        var gh = GCHandle.Alloc(arr, GCHandleType.Pinned);
        mpv_command(_mpv, gh.AddrOfPinnedObject());
        gh.Free();

        Go();

        // 渲染定时器（UI 线程：mpv 渲染 → D3DImage 标脏）
        _t0 = DateTime.UtcNow;
        var timer = new DispatcherTimer(DispatcherPriority.Render) { Interval = TimeSpan.FromMilliseconds(8) };
        timer.Tick += delegate
        {
            ulong upd = mpv_render_context_update(_rctx);
            if ((upd & 1) != 0) _frames++;
            mpv_render_context_render(_rctx, _fboParams);
            _renders++;
            if (_img.IsFrontBufferAvailable)
            {
                _img.Lock();
                _img.AddDirtyRect(new Int32Rect(0, 0, W, H));
                _img.Unlock();
            }
            double sec = (DateTime.UtcNow - _t0).TotalSeconds;
            if (!_shot && sec > 6.0)
            {
                _shot = true;
                string hwd = Prop(_mpv, "hwdec-current");
                Console.WriteLine("hwdec-current={0} 新帧={1} ({2:F1} fps) render调用={3}", hwd, _frames, _frames / sec, _renders);
                Capture();
                _win.Close();
                Application.Current.Shutdown();
            }
        };
        timer.Start();
    }

    static async void Go()
    {
        try
        {
            var env = await Microsoft.Web.WebView2.Core.CoreWebView2Environment.CreateAsync(
                null, @"C:\Users\Jeff\Code\projects\photowall\build\wv2probe\udf", null);
            await _web.EnsureCoreWebView2Async(env);
        }
        catch (Exception ex) { Console.WriteLine("webview 初始化失败: " + ex.Message); return; }

        string html =
            "<!doctype html><html><head><meta charset='utf-8'><style>" +
            "html,body{margin:0;height:100%;background:transparent;color:#fff;" +
            "font:14px/1.5 'Segoe UI','Microsoft YaHei UI',sans-serif}" +
            ".meta{position:absolute;left:20px;top:16px;background:rgba(20,22,26,.62);" +
            "padding:8px 14px;border-radius:10px;backdrop-filter:blur(6px)}" +
            ".bar{position:absolute;left:0;right:0;bottom:0;height:56px;display:flex;" +
            "align-items:center;gap:10px;padding:0 16px;" +
            "background:linear-gradient(transparent,rgba(20,22,26,.88));}" +
            ".dot{width:34px;height:34px;border-radius:50%;background:#4cc2ff;" +
            "display:grid;place-items:center;color:#06202c;font-weight:700}" +
            ".track{flex:1;height:4px;border-radius:4px;background:#ffffff2e;position:relative}" +
            ".track i{position:absolute;left:0;top:0;bottom:0;width:32%;border-radius:4px;background:#4cc2ff}" +
            ".t{font-variant-numeric:tabular-nums;font-size:12px;opacity:.85}" +
            "@keyframes up{from{transform:translateY(20px);opacity:0}to{transform:translateY(0);opacity:1}}" +
            ".bar{animation:up .6s ease both}" +
            "</style></head><body>" +
            "<div class='meta'><b>C2 纹理桥：libmpv 硬解 → D3D11 → D3D9 → D3DImage</b></div>" +
            "<div class='bar'><div class='dot'>▶</div><span class='t'>00:32</span>" +
            "<div class='track'><i></i></div><span class='t'>-01:18</span></div>" +
            "</body></html>";
        _web.CoreWebView2.NavigateToString(html);
    }

    static void Capture()
    {
        try
        {
            Point p = _win.PointToScreen(new Point(0, 0));
            int w = (int)_win.ActualWidth, h = (int)_win.ActualHeight;
            using (var bmp = new System.Drawing.Bitmap(w, h))
            {
                using (var g = System.Drawing.Graphics.FromImage(bmp))
                    g.CopyFromScreen((int)p.X, (int)p.Y, 0, 0, new System.Drawing.Size(w, h));
                bmp.Save(_out, System.Drawing.Imaging.ImageFormat.Png);
            }
            Console.WriteLine("shot=" + _out + " " + w + "x" + h);
        }
        catch (Exception ex) { Console.WriteLine("capture failed: " + ex.Message); }
    }
}



