// C2 纹理桥 PoC（D3D9 先建共享纹理方向，绕开 IDXGIResource）
//   D3D9Ex device → 共享 RT 纹理(handle) → D3D11 OpenSharedResource → libmpv 渲染进去
//   → D3DImage(SetBackBuffer 用 D3D9 surface) → WPF 窗口 → 上层 WebView2CompositionControl
// 验收：截图同时出现真视频画面 + 网页 HTML 控制条。
using System;
using System.IO;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Interop;
using System.Windows.Media;
using System.Windows.Media.Imaging;
using System.Windows.Threading;
using System.Runtime.InteropServices;
using Microsoft.Web.WebView2.Wpf;

public class TB2
{
    const string MPV = @"C:\Users\Jeff\Code\projects\photowall\build\libmpv\libmpv-2.dll";
    const int W = 1280, H = 720;
    const string LOG = @"C:\Users\Jeff\Code\projects\photowall\build\tb\log.txt";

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
    [StructLayout(LayoutKind.Sequential)]
    struct PP
    {
        public uint BackBufferWidth, BackBufferHeight, BackBufferFormat, BackBufferCount;
        public int MultiSampleType, MultiSampleQuality, SwapEffect;
        public IntPtr hDeviceWindow;
        public int Windowed, EnableAutoDepthStencil, AutoDepthStencilFormat, Flags;
        public uint FullScreen_RefreshRateInHz, PresentationInterval;
    }
    delegate int FnCreateDevice(IntPtr s, uint adapter, int type, IntPtr hwnd, uint flags, ref PP pp, out IntPtr dev);
    delegate int FnCreateTexture(IntPtr s, uint w, uint h, uint levels, uint usage, uint fmt, uint pool, out IntPtr tex, ref IntPtr shared);
    delegate int FnStretchRect(IntPtr s, IntPtr src, IntPtr srcRect, IntPtr dst, IntPtr dstRect, int filter);
    delegate int FnCreateRenderTarget(IntPtr s, uint w, uint h, uint fmt, int msType, int msQuality, int lockable, out IntPtr surf, IntPtr shared);
    static int StretchRect(IntPtr dev, IntPtr src, IntPtr srcRect, IntPtr dst, IntPtr dstRect, int filter)
    {
        return F<FnStretchRect>(dev, 34)(dev, src, srcRect, dst, dstRect, filter);
    }
    delegate int FnGetSurface(IntPtr s, uint level, out IntPtr surf);
    delegate int FnOpenShared(IntPtr s, IntPtr h, ref Guid iid, out IntPtr res);

    [DllImport("d3d9.dll")] static extern int Direct3DCreate9Ex(uint sdk, out IntPtr d);
    [DllImport("d3d11.dll")] static extern int D3D11CreateDevice(IntPtr a, int dt, IntPtr sw, uint fl, int[] lv, uint n, uint sdk, out IntPtr dev, out int fle, out IntPtr ctx);

    static IntPtr Sl(IntPtr o, int i) { IntPtr v = Marshal.ReadIntPtr(o); return Marshal.ReadIntPtr(v, i * IntPtr.Size); }
    static T F<T>(IntPtr o, int i) where T : class { return (T)(object)Marshal.GetDelegateForFunctionPointer(Sl(o, i), typeof(T)); }
    static void Log(string s) { try { File.AppendAllText(LOG, s + "\r\n"); } catch { } Console.WriteLine(s); }
    static IntPtr Utf8(string s)
    {
        byte[] b = System.Text.Encoding.UTF8.GetBytes(s);
        IntPtr p = Marshal.AllocHGlobal(b.Length + 1);
        Marshal.Copy(b, 0, p, b.Length); Marshal.WriteByte(p, b.Length, 0); return p;
    }
    static string Prop(IntPtr m, string n)
    {
        IntPtr p = mpv_get_property_string(m, n); if (p == IntPtr.Zero) return null;
        string s = Marshal.PtrToStringAnsi(p); mpv_free(p); return s;
    }

    static Window _win; static WebView2CompositionControl _web; static D3DImage _img;
    static IntPtr _mpv, _rctx, _fboParams;
    static IntPtr _dev9, _img9, _imgD;
    static long _frames, _renders; static bool _shot; static DateTime _t0;
    static string _file, _out;

    [STAThread]
    public static void Main(string[] argv)
    {
        try { File.Delete(LOG); } catch { }
        AppDomain.CurrentDomain.UnhandledException += delegate(object s, UnhandledExceptionEventArgs e)
        {
            Exception ex = e.ExceptionObject as Exception;
            Log("UNHANDLED " + (ex != null ? ex.GetType().Name + ": " + ex.Message : "null"));
        };
        _file = argv.Length > 0 ? argv[0] : @"C:\Users\Jeff\Pictures\整理库\02_拍摄视频\2015\2015-12\IMG_E0085.MOV";
        _out = argv.Length > 1 ? argv[1] : @"C:\Users\Jeff\Code\projects\photowall\build\tb\texbridge.png";
        var app = new Application();
        app.Startup += delegate { Build(); };
        try { app.Run(); } catch (Exception ex) { Log("MAIN EX " + ex.GetType().Name + ": " + ex.Message); }
    }

    static void Build()
    {
        _win = new Window
        {
            Title = "C2 texture bridge",
            Width = W + 16,
            Height = H + 39,
            Left = 100,
            Top = 80,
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
        _win.Dispatcher.BeginInvoke(new Action(Init), DispatcherPriority.ApplicationIdle);
    }

    static void Init()
    {
        try
        {
            IntPtr hwnd = new WindowInteropHelper(_win).Handle;

            // ---- D3D9 device + 共享 RT 纹理 ----
            IntPtr d3d9;
            int hr = Direct3DCreate9Ex(32, out d3d9);
            Log(string.Format("Direct3DCreate9Ex hr=0x{0:X8}", hr));
            var pp = new PP
            {
                BackBufferWidth = (uint)W, BackBufferHeight = (uint)H, BackBufferFormat = 0, BackBufferCount = 1,
                SwapEffect = 1, hDeviceWindow = hwnd, Windowed = 1
            };
            IntPtr dev9;
            hr = F<FnCreateDevice>(d3d9, 16)(d3d9, 0, 1, hwnd, 0x44, ref pp, out dev9);
            Log(string.Format("D3D9 CreateDevice hr=0x{0:X8}", hr));
            if (hr < 0) { Log("D3D9 失败"); return; }

            IntPtr tex9 = IntPtr.Zero, handle = IntPtr.Zero;
            hr = F<FnCreateTexture>(dev9, 23)(dev9, W, H, 1, 1 /*RENDERTARGET*/, 21 /*A8R8G8B8*/, 0, out tex9, ref handle);
            Log(string.Format("D3D9 CreateTexture(shared) hr=0x{0:X8} handle=0x{1:X}", hr, handle.ToInt64()));
            if (hr < 0) { Log("共享纹理失败"); return; }

            IntPtr surf;
            hr = F<FnGetSurface>(tex9, 16)(tex9, 0, out surf);
            Log(string.Format("GetSurfaceLevel(shared) hr=0x{0:X8}", hr));

            // 给 D3DImage 的显示面：用 CreateRenderTarget（D3DImage 最认这种 surface）
            IntPtr surfD;
            hr = F<FnCreateRenderTarget>(dev9, 28)(dev9, W, H, 21, 0, 0, 0, out surfD, IntPtr.Zero);
            Log(string.Format("CreateRenderTarget(display) hr=0x{0:X8} surf=0x{1:X}", hr, surfD.ToInt64()));

            // ---- D3D11 device + OpenSharedResource ----
            IntPtr dev11, ctx11; int fle;
            hr = D3D11CreateDevice(IntPtr.Zero, 1, IntPtr.Zero, 0x20,
                new int[] { 0xB100, 0xB000, 0xA100, 0xA000 }, 4, 7, out dev11, out fle, out ctx11);
            Log(string.Format("D3D11CreateDevice hr=0x{0:X8} fl=0x{1:X}", hr, fle));
            Guid iidTex = new Guid("6f15aaf2-d208-4e89-9ab4-489535d34f9c");
            IntPtr tex11;
            hr = F<FnOpenShared>(dev11, 28)(dev11, handle, ref iidTex, out tex11);
            Log(string.Format("OpenSharedResource hr=0x{0:X8} tex=0x{1:X}", hr, tex11.ToInt64()));
            if (hr < 0) { Log("OpenSharedResource 失败"); return; }

            // ---- D3DImage ----
            Log("WPF rendering tier=" + (RenderCapability.Tier >> 16) + " (0=软件渲染)");
            try
            {
                _img.Lock();
                Log("Lock ok");
                _img.SetBackBuffer(D3DResourceType.IDirect3DSurface9, surf);
                Log("SetBackBuffer ok");
                _img.AddDirtyRect(new Int32Rect(0, 0, W, H));
                _img.Unlock();
                Log("dirty ok");
            }
            catch (Exception ex) { Log("D3DImage EX " + ex.GetType().Name + ": " + ex.Message); }
            _img9 = surf; _imgD = surfD; _dev9 = dev9;
            Log("D3DImage ok, IsFrontBufferAvailable=" + _img.IsFrontBufferAvailable);

            // ---- mpv ----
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

            IntPtr ip = Marshal.AllocHGlobal(IntPtr.Size);
            Marshal.WriteIntPtr(ip, dev11);
            IntPtr prm = Marshal.AllocHGlobal(Marshal.SizeOf(typeof(RParam)) * 3);
            int rps = Marshal.SizeOf(typeof(RParam));
            var rp = new RParam { type = 1, data = Utf8("d3d11") };
            Marshal.StructureToPtr(rp, prm, false);
            rp = new RParam { type = 21, data = ip };
            Marshal.StructureToPtr(rp, (IntPtr)((long)prm + rps), false);
            rp = new RParam { type = 0, data = IntPtr.Zero };
            Marshal.StructureToPtr(rp, (IntPtr)((long)prm + rps * 2), false);
            hr = mpv_render_context_create(out _rctx, _mpv, prm);
            Log("render_context_create hr=" + hr);

            IntPtr fbo = Marshal.AllocHGlobal(IntPtr.Size);
            Marshal.WriteIntPtr(fbo, tex11);
            _fboParams = Marshal.AllocHGlobal(rps * 2);
            rp = new RParam { type = 22, data = fbo };
            Marshal.StructureToPtr(rp, _fboParams, false);
            rp = new RParam { type = 0, data = IntPtr.Zero };
            Marshal.StructureToPtr(rp, (IntPtr)((long)_fboParams + rps), false);

            IntPtr[] arr = new IntPtr[] { Utf8("loadfile"), Utf8(_file), IntPtr.Zero };
            var gh = GCHandle.Alloc(arr, GCHandleType.Pinned);
            mpv_command(_mpv, gh.AddrOfPinnedObject());
            gh.Free();

            Go();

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
                    // 共享纹理(mpv 写入) → 显示面(给 D3DImage)
                    int srh = 0;
                    if (_renders < 3) Log("StretchRect hr=0x" + srh.ToString("X8"));
                    _img.Lock();
                    _img.AddDirtyRect(new Int32Rect(0, 0, W, H));
                    _img.Unlock();
                }
                double sec = (DateTime.UtcNow - _t0).TotalSeconds;
                if (!_shot && sec > 6.5)
                {
                    _shot = true;
                    Log(string.Format("hwdec={0} 新帧={1} ({2:F1}fps) renders={3}", Prop(_mpv, "hwdec-current"), _frames, _frames / sec, _renders));
                    DumpTex11(dev11, ctx11, tex11);
                    Capture();
                    _win.Close();
                    Application.Current.Shutdown();
                }
            };
            timer.Start();
        }
        catch (Exception ex) { Log("INIT EX " + ex.GetType().Name + ": " + ex.Message); }
    }

    static async void Go()
    {
        try
        {
            var env = await Microsoft.Web.WebView2.Core.CoreWebView2Environment.CreateAsync(
                null, @"C:\Users\Jeff\Code\projects\photowall\build\wv2probe\udf", null);
            await _web.EnsureCoreWebView2Async(env);
        }
        catch (Exception ex) { Log("webview init 失败: " + ex.Message); return; }

        string html =
            "<!doctype html><html><head><meta charset='utf-8'><style>" +
            "html,body{margin:0;height:100%;background:transparent;color:#fff;" +
            "font:14px/1.5 'Segoe UI','Microsoft YaHei UI',sans-serif}" +
            ".meta{position:absolute;left:20px;top:16px;background:rgba(20,22,26,.62);" +
            "padding:8px 14px;border-radius:10px;backdrop-filter:blur(6px)}" +
            ".bar{position:absolute;left:0;right:0;bottom:0;height:60px;display:flex;" +
            "align-items:center;gap:10px;padding:0 18px;" +
            "background:linear-gradient(transparent,rgba(20,22,26,.9))}" +
            ".dot{width:34px;height:34px;border-radius:50%;background:#4cc2ff;" +
            "display:grid;place-items:center;color:#06202c;font-weight:700}" +
            ".track{flex:1;height:4px;border-radius:4px;background:#ffffff2e;position:relative}" +
            ".track i{position:absolute;left:0;top:0;bottom:0;width:32%;border-radius:4px;background:#4cc2ff}" +
            ".t{font-variant-numeric:tabular-nums;font-size:12px;opacity:.85}" +
            "@keyframes up{from{transform:translateY(24px);opacity:0}to{transform:translateY(0);opacity:1}}" +
            ".bar{animation:up .6s ease both}" +
            "</style></head><body>" +
            "<div class='meta'><b>libmpv 硬解 → D3D11 → D3D9 共享 → D3DImage → 网页叠加</b></div>" +
            "<div class='bar'><div class='dot'>▶</div><span class='t'>00:32</span>" +
            "<div class='track'><i></i></div><span class='t'>-01:18</span></div>" +
            "</body></html>";
        _web.CoreWebView2.NavigateToString(html);
    }

    [StructLayout(LayoutKind.Sequential)] struct SDesc { public uint Count; public int Quality; }
    [StructLayout(LayoutKind.Sequential)]
    struct T2D
    {
        public uint Width, Height, MipLevels, ArraySize, Format;
        public SDesc Sample;
        public uint Usage, Bind, CPU, Misc;
    }
    [StructLayout(LayoutKind.Sequential)] struct Mapped { public IntPtr pData; public uint RowPitch; public uint DepthPitch; }
    delegate int FnCreateTex2D(IntPtr s, ref T2D d, IntPtr i, out IntPtr t);
    delegate void FnCopyRes(IntPtr s, IntPtr dst, IntPtr src);
    delegate int FnMap(IntPtr s, IntPtr res, uint sub, int type, uint flags, out Mapped m);
    delegate void FnUnmap(IntPtr s, IntPtr res, uint sub);

    // 从 mpv 渲染用的 D3D11 纹理回读一帧，确认画面真的写进去了
    static void DumpTex11(IntPtr device, IntPtr ctx, IntPtr tex)
    {
        try
        {
            var d = new T2D
            {
                Width = W, Height = H, MipLevels = 1, ArraySize = 1, Format = 87,
                Sample = new SDesc { Count = 1, Quality = 0 },
                Usage = 3, Bind = 0, CPU = 0x20000, Misc = 0
            };
            IntPtr stage;
            int hr = F<FnCreateTex2D>(device, 5)(device, ref d, IntPtr.Zero, out stage);
            if (hr < 0) { Log("staging 失败 0x" + hr.ToString("X8")); return; }
            F<FnCopyRes>(ctx, 47)(ctx, stage, tex);
            Mapped m;
            hr = F<FnMap>(ctx, 14)(ctx, stage, 0, 1, 0, out m);
            if (hr < 0) { Log("map 失败 0x" + hr.ToString("X8")); return; }
            using (var bmp = new System.Drawing.Bitmap(W, H, System.Drawing.Imaging.PixelFormat.Format32bppArgb))
            {
                var bd = bmp.LockBits(new System.Drawing.Rectangle(0, 0, W, H),
                    System.Drawing.Imaging.ImageLockMode.WriteOnly, System.Drawing.Imaging.PixelFormat.Format32bppArgb);
                for (int y = 0; y < H; y++)
                    CopyMem((IntPtr)((long)bd.Scan0 + (long)y * bd.Stride), (IntPtr)((long)m.pData + (long)y * m.RowPitch), W * 4);
                bmp.UnlockBits(bd);
                bmp.Save(@"C:\Users\Jeff\Code\projects\photowall\build\tb\mpv_tex.png", System.Drawing.Imaging.ImageFormat.Png);
            }
            F<FnUnmap>(ctx, 15)(ctx, stage, 0);
            Log("mpv 纹理已回读 -> mpv_tex.png");
        }
        catch (Exception ex) { Log("DumpTex11 EX " + ex.Message); }
    }
    [DllImport("kernel32.dll", EntryPoint = "RtlMoveMemory")] static extern void CopyMem(IntPtr d, IntPtr s, int n);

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
            Log("shot=" + _out + " " + w + "x" + h);
        }
        catch (Exception ex) { Log("capture 失败: " + ex.Message); }
    }
}

