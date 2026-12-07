// C2'：libmpv(D3D11 硬解) → 纹理 → 每帧回读 → WPF WriteableBitmap → 上层 WebView2 网页 UI
// 不经过 D3D9（实测：shared surface 不支持 StretchRect，D3DImage 也不收共享面）。
// 目标：证明「同一个窗口里，真视频画面 + HTML 控制栏」可控，并量 CPU/帧率/内存。
using System;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Media.Imaging;
using System.Windows.Threading;
using Microsoft.Web.WebView2.Wpf;

public class TB3
{
    const string MPV = @"C:\Users\Jeff\Code\projects\photowall\build\libmpv\libmpv-2.dll";
    const int W = 1280, H = 720;
    const string LOG = @"C:\Users\Jeff\Code\projects\photowall\build\tb\log3.txt";

    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern IntPtr mpv_create();
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern int mpv_initialize(IntPtr c);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern int mpv_set_option_string(IntPtr c, string n, string v);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern int mpv_command(IntPtr c, IntPtr a);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern IntPtr mpv_get_property_string(IntPtr c, string n);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern void mpv_free(IntPtr p);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern int mpv_render_context_create(out IntPtr r, IntPtr c, IntPtr p);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern int mpv_render_context_render(IntPtr r, IntPtr p);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern ulong mpv_render_context_update(IntPtr r);
    [DllImport("d3d11.dll")] static extern int D3D11CreateDevice(IntPtr a, int dt, IntPtr sw, uint fl, int[] lv, uint n, uint sdk, out IntPtr dev, out int fle, out IntPtr ctx);
    [DllImport("kernel32.dll", EntryPoint = "RtlMoveMemory")] static extern void CopyMem(IntPtr d, IntPtr s, int n);

    [StructLayout(LayoutKind.Sequential)] struct RParam { public int type; public IntPtr data; }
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

    static IntPtr Sl(IntPtr o, int i) { IntPtr v = Marshal.ReadIntPtr(o); return Marshal.ReadIntPtr(v, i * IntPtr.Size); }
    static T F<T>(IntPtr o, int i) where T : class { return (T)(object)Marshal.GetDelegateForFunctionPointer(Sl(o, i), typeof(T)); }
    static void Log(string s) { try { File.AppendAllText(LOG, s + "\r\n"); } catch { } }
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

    static Window _win; static WebView2CompositionControl _web; static Image _imgCtl; static WriteableBitmap _wb;
    static IntPtr _mpv, _rctx, _fboParams, _ctx11, _tex, _stage;
    static long _frames; static bool _shot; static DateTime _t0;
    static string _file, _out; static double _secs = 10;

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
        _out = argv.Length > 1 ? argv[1] : @"C:\Users\Jeff\Code\projects\photowall\build\tb\tb3.png";
        if (argv.Length > 2) _secs = double.Parse(argv[2]);
        var app = new Application();
        app.Startup += delegate { Build(); };
        try { app.Run(); } catch (Exception ex) { Log("MAIN EX " + ex.GetType().Name + ": " + ex.Message); }
    }

    static void Build()
    {
        _win = new Window
        {
            Title = "C2' readback bridge",
            Width = W + 16,
            Height = H + 39,
            Left = 100,
            Top = 80,
            Topmost = true,
            Background = Brushes.Black,
            WindowStartupLocation = WindowStartupLocation.Manual
        };
        var root = new Grid();
        _wb = new WriteableBitmap(W, H, 96, 96, PixelFormats.Bgr32, null);
        _imgCtl = new Image { Source = _wb, Stretch = Stretch.Uniform };
        root.Children.Add(_imgCtl);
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
            IntPtr dev11; int fle;
            int hr = D3D11CreateDevice(IntPtr.Zero, 1, IntPtr.Zero, 0x20,
                new int[] { 0xB100, 0xB000, 0xA100, 0xA000 }, 4, 7, out dev11, out fle, out _ctx11);
            Log(string.Format("D3D11CreateDevice hr=0x{0:X8}", hr));

            var d = new T2D
            {
                Width = W, Height = H, MipLevels = 1, ArraySize = 1, Format = 87,
                Sample = new SDesc { Count = 1, Quality = 0 },
                Usage = 0, Bind = 0x20, CPU = 0, Misc = 0
            };
            hr = F<FnCreateTex2D>(dev11, 5)(dev11, ref d, IntPtr.Zero, out _tex);
            Log("render tex hr=0x" + hr.ToString("X8"));
            d.Usage = 3; d.Bind = 0; d.CPU = 0x20000;
            hr = F<FnCreateTex2D>(dev11, 5)(dev11, ref d, IntPtr.Zero, out _stage);
            Log("stage tex hr=0x" + hr.ToString("X8"));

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
            int rps = Marshal.SizeOf(typeof(RParam));
            IntPtr prm = Marshal.AllocHGlobal(rps * 3);
            var rp = new RParam { type = 1, data = Utf8("d3d11") };
            Marshal.StructureToPtr(rp, prm, false);
            rp = new RParam { type = 21, data = ip };
            Marshal.StructureToPtr(rp, (IntPtr)((long)prm + rps), false);
            rp = new RParam { type = 0, data = IntPtr.Zero };
            Marshal.StructureToPtr(rp, (IntPtr)((long)prm + rps * 2), false);
            hr = mpv_render_context_create(out _rctx, _mpv, prm);
            Log("render ctx hr=" + hr);

            IntPtr fbo = Marshal.AllocHGlobal(IntPtr.Size);
            Marshal.WriteIntPtr(fbo, _tex);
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
            var proc = Process.GetCurrentProcess();
            proc.Refresh();
            TimeSpan cpu0 = proc.TotalProcessorTime;
            var sw = Stopwatch.StartNew();
            long renders = 0, tReadback = 0;

            var timer = new DispatcherTimer(DispatcherPriority.Render) { Interval = TimeSpan.FromMilliseconds(8) };
            timer.Tick += delegate
            {
                ulong upd = mpv_render_context_update(_rctx);
                if ((upd & 1) != 0) _frames++;
                mpv_render_context_render(_rctx, _fboParams);
                renders++;
                long t0 = Stopwatch.GetTimestamp();
                F<FnCopyRes>(_ctx11, 47)(_ctx11, _stage, _tex);
                Mapped m;
                int mh = F<FnMap>(_ctx11, 14)(_ctx11, _stage, 0, 1, 0, out m);
                if (mh >= 0)
                {
                    _wb.WritePixels(new Int32Rect(0, 0, W, H), m.pData, (int)(m.RowPitch * H), (int)m.RowPitch);
                    F<FnUnmap>(_ctx11, 15)(_ctx11, _stage, 0);
                }
                tReadback += Stopwatch.GetTimestamp() - t0;

                if (!_shot && sw.Elapsed.TotalSeconds > _secs)
                {
                    _shot = true;
                    proc.Refresh();
                    double wall = sw.Elapsed.TotalSeconds;
                    double cpuPct = (proc.TotalProcessorTime - cpu0).TotalSeconds / wall * 100.0;
                    Log(string.Format(
                        "hwdec={0} 新帧={1} ({2:F1}fps) renders={3} 回读平均={4:F2}ms 帧 CPU单核={5:F1}% WS={6}MB Private={7}MB",
                        Prop(_mpv, "hwdec-current"), _frames, _frames / wall, renders,
                        tReadback * 1000.0 / Stopwatch.Frequency / renders,
                        cpuPct, proc.WorkingSet64 / 1048576, proc.PrivateMemorySize64 / 1048576));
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
            ".meta{position:absolute;left:20px;top:16px;background:rgba(20,22,26,.62);padding:8px 14px;" +
            "border-radius:10px;backdrop-filter:blur(6px)}" +
            ".bar{position:absolute;left:0;right:0;bottom:0;height:60px;display:flex;align-items:center;" +
            "gap:10px;padding:0 18px;background:linear-gradient(transparent,rgba(20,22,26,.9))}" +
            ".dot{width:34px;height:34px;border-radius:50%;background:#4cc2ff;display:grid;" +
            "place-items:center;color:#06202c;font-weight:700}" +
            ".track{flex:1;height:4px;border-radius:4px;background:#ffffff2e;position:relative}" +
            ".track i{position:absolute;left:0;top:0;bottom:0;width:32%;border-radius:4px;background:#4cc2ff}" +
            ".t{font-variant-numeric:tabular-nums;font-size:12px;opacity:.85}" +
            "@keyframes up{from{transform:translateY(24px);opacity:0}to{transform:translateY(0);opacity:1}}" +
            ".bar{animation:up .6s ease both}</style></head><body>" +
            "<div class='meta'><b>libmpv 硬解 + 网页 UI 同窗叠加</b></div>" +
            "<div class='bar'><div class='dot'>▶</div><span class='t'>00:32</span>" +
            "<div class='track'><i></i></div><span class='t'>-01:18</span></div></body></html>";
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
            Log("shot=" + _out);
        }
        catch (Exception ex) { Log("capture 失败: " + ex.Message); }
    }
}
