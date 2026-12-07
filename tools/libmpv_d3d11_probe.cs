// libmpv D3D11 render-target probe
// 目的：验证 libmpv 能把硬解后的画面直接渲染进【我们自己创建的 D3D11 纹理】，
//       并回读一帧存 PNG 作为真实性证据；同时测 CPU / 帧率。
// 编译（.NET Framework 4.x，无需 SDK）：
//   csc.exe /platform:x64 /out:build\tb\probe.exe tools\libmpv_d3d11_probe.cs
using System;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;

static class P
{
    const string MPV = @"C:\Users\Jeff\Code\projects\photowall\build\libmpv\libmpv-2.dll";

    // ---------------- libmpv ----------------
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern IntPtr mpv_create();
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern int mpv_initialize(IntPtr ctx);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern int mpv_set_option_string(IntPtr ctx, string name, string val);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern int mpv_command(IntPtr ctx, IntPtr args);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern IntPtr mpv_wait_event(IntPtr ctx, double timeout);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern IntPtr mpv_get_property_string(IntPtr ctx, string name);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern void mpv_free(IntPtr data);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern int mpv_render_context_create(out IntPtr res, IntPtr ctx, IntPtr prm);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern int mpv_render_context_render(IntPtr rctx, IntPtr prm);
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern ulong mpv_render_context_update(IntPtr rctx);

    [StructLayout(LayoutKind.Sequential)] struct RenderParam { public int type; public IntPtr data; }

    // ---------------- D3D11 ----------------
    [DllImport("d3d11.dll")] static extern int D3D11CreateDevice(IntPtr adapter, int driverType, IntPtr software,
        uint flags, int[] featureLevels, uint numLevels, uint sdkVersion, out IntPtr device, out int featureLevel, out IntPtr context);

    [StructLayout(LayoutKind.Sequential)]
    struct SampleDesc { public uint Count; public int Quality; }

    [StructLayout(LayoutKind.Sequential)]
    struct Tex2DDesc
    {
        public uint Width, Height, MipLevels, ArraySize;
        public uint Format;
        public SampleDesc Sample;
        public uint Usage, BindFlags, CPUAccessFlags, MiscFlags;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct MappedSub { public IntPtr pData; public uint RowPitch; public uint DepthPitch; }

    delegate int CreateTex2D_t(IntPtr self, ref Tex2DDesc desc, IntPtr init, out IntPtr tex);
    delegate void GetCtx_t(IntPtr self, out IntPtr ctx);
    delegate void CopyRes_t(IntPtr self, IntPtr dst, IntPtr src);
    delegate int Map_t(IntPtr self, IntPtr res, uint sub, int mapType, uint mapFlags, out MappedSub mapped);
    delegate void Unmap_t(IntPtr self, IntPtr res, uint sub);
    delegate void Flush_t(IntPtr self);

    static IntPtr Slot(IntPtr obj, int i)
    {
        IntPtr vt = Marshal.ReadIntPtr(obj);
        return Marshal.ReadIntPtr(vt, i * IntPtr.Size);
    }
    static T Fn<T>(IntPtr obj, int i) where T : class
    {
        return (T)(object)Marshal.GetDelegateForFunctionPointer(Slot(obj, i), typeof(T));
    }

    static IntPtr StrPtr(string s)
    {
        // mpv 一律要求 UTF-8
        byte[] b = Encoding.UTF8.GetBytes(s);
        IntPtr p = Marshal.AllocHGlobal(b.Length + 1);
        Marshal.Copy(b, 0, p, b.Length);
        Marshal.WriteByte(p, b.Length, 0);
        return p;
    }

    static int RunMpvCommand(IntPtr mpv, params string[] parts)
    {
        IntPtr[] arr = new IntPtr[parts.Length + 1];
        for (int i = 0; i < parts.Length; i++) arr[i] = StrPtr(parts[i]);
        arr[parts.Length] = IntPtr.Zero;
        GCHandle g = GCHandle.Alloc(arr, GCHandleType.Pinned);
        int r = mpv_command(mpv, g.AddrOfPinnedObject());
        g.Free();
        foreach (var p in arr) if (p != IntPtr.Zero) Marshal.FreeHGlobal(p);
        return r;
    }

    static string GetProp(IntPtr mpv, string name)
    {
        IntPtr p = mpv_get_property_string(mpv, name);
        if (p == IntPtr.Zero) return null;
        string s = Marshal.PtrToStringAnsi(p);
        mpv_free(p);
        return s;
    }

    static int Main(string[] argv)
    {
        string file = argv.Length > 0 ? argv[0] :
            @"C:\Users\Jeff\Pictures\整理库\02_拍摄视频\2025\2025-05\A006C123_250520OD.MP4";
        int W = argv.Length > 2 ? int.Parse(argv[1]) : 1920;
        int H = argv.Length > 2 ? int.Parse(argv[2]) : 1080;
        double secs = argv.Length > 3 ? double.Parse(argv[3]) : 7.0;
        string outPng = argv.Length > 4 ? argv[4] : @"C:\Users\Jeff\Code\projects\photowall\build\tb\frame.png";

        Directory.CreateDirectory(Path.GetDirectoryName(outPng));

        // ---- 1. D3D11 device（不可用 SINGLETHREADED，否则 d3d11va 硬解不工作）----
        IntPtr dev, devCtx;
        int fl;
        int hr = D3D11CreateDevice(IntPtr.Zero, 1 /*HARDWARE*/, IntPtr.Zero, 0x20 /*BGRA_SUPPORT*/,
            new int[] { 0xB100, 0xB000, 0xA100, 0xA000 }, 4, 7, out dev, out fl, out devCtx);
        Console.WriteLine("D3D11CreateDevice hr=0x{0:X8} featureLevel=0x{1:X}", hr, fl);
        if (hr < 0) return 2;

        var createTex = Fn<CreateTex2D_t>(dev, 5);
        Fn<GetCtx_t>(dev, 40)(dev, out devCtx);

        var d = new Tex2DDesc
        {
            Width = (uint)W,
            Height = (uint)H,
            MipLevels = 1,
            ArraySize = 1,
            Format = 87,      // DXGI_FORMAT_B8G8R8A8_UNORM
            Sample = new SampleDesc { Count = 1, Quality = 0 },
            Usage = 0,        // DEFAULT
            BindFlags = 0x20 | 0x8,  // RENDER_TARGET | SHADER_RESOURCE
            CPUAccessFlags = 0,
            MiscFlags = 0x2   // SHARED（后面给 D3D9Ex / DComp 用）
        };
        IntPtr tex;
        hr = createTex(dev, ref d, IntPtr.Zero, out tex);
        Console.WriteLine("CreateTexture2D(render) hr=0x{0:X8} tex={1}", hr, tex);
        if (hr < 0) return 3;

        var ds = d;
        ds.Format = 87;
        ds.Usage = 3;            // STAGING
        ds.BindFlags = 0;
        ds.CPUAccessFlags = 0x20000;  // READ
        ds.MiscFlags = 0;
        IntPtr stage;
        hr = createTex(dev, ref ds, IntPtr.Zero, out stage);
        Console.WriteLine("CreateTexture2D(staging) hr=0x{0:X8}", hr);

        // ---- 2. mpv ----
        IntPtr mpv = mpv_create();
        mpv_set_option_string(mpv, "config", "no");
        mpv_set_option_string(mpv, "terminal", "no");
        mpv_set_option_string(mpv, "audio", "no");
        mpv_set_option_string(mpv, "gpu-api", "d3d11");
        mpv_set_option_string(mpv, "vo", "libmpv");
        mpv_set_option_string(mpv, "hwdec", "auto-safe");
        mpv_set_option_string(mpv, "keep-open", "yes");
        mpv_set_option_string(mpv, "msg-level", "all=warn");
        hr = mpv_initialize(mpv);
        Console.WriteLine("mpv_initialize hr={0}", hr);
        if (hr < 0) return 4;

        // render context: {API_TYPE:"d3d11"}, {D3D11_INIT_PARAMS:&{device}}
        IntPtr initParams = Marshal.AllocHGlobal(IntPtr.Size);
        Marshal.WriteIntPtr(initParams, dev);
        IntPtr prm = Marshal.AllocHGlobal(Marshal.SizeOf(typeof(RenderParam)) * 3);
        var rp = new RenderParam { type = 1 /*API_TYPE*/, data = StrPtr("d3d11") };
        Marshal.StructureToPtr(rp, prm, false);
        rp = new RenderParam { type = 21 /*D3D11_INIT_PARAMS*/, data = initParams };
        Marshal.StructureToPtr(rp, (IntPtr)((long)prm + Marshal.SizeOf(typeof(RenderParam))), false);
        rp = new RenderParam { type = 0, data = IntPtr.Zero };
        Marshal.StructureToPtr(rp, (IntPtr)((long)prm + Marshal.SizeOf(typeof(RenderParam)) * 2), false);

        IntPtr rctx;
        hr = mpv_render_context_create(out rctx, mpv, prm);
        Console.WriteLine("mpv_render_context_create hr={0} ctx={1} ({2})", hr, rctx, hr < 0 ? "失败" : "ok");
        if (hr < 0) return 5;

        int cr = RunMpvCommand(mpv, "loadfile", file);
        Console.WriteLine("loadfile -> {0}", cr);

        // 等 file-loaded（或超时）
        var swLoad = Stopwatch.StartNew();
        while (swLoad.ElapsedMilliseconds < 15000)
        {
            IntPtr ev = mpv_wait_event(mpv, 0.1);
            int id = Marshal.ReadInt32(ev);
            if (id == 8) { Console.WriteLine("FILE_LOADED after {0} ms", swLoad.ElapsedMilliseconds); break; }
            if (id == 7) { Console.WriteLine("END_FILE after {0} ms", swLoad.ElapsedMilliseconds); break; }
            if (id == 2)
            {
                // LOG_MESSAGE: {prefix:char*, level:char*, text:char*, log_level:int}
                IntPtr dp = Marshal.ReadIntPtr(ev, 16);
                if (dp != IntPtr.Zero)
                {
                    string prefix = Marshal.PtrToStringAnsi(Marshal.ReadIntPtr(dp, 0));
                    string text = Marshal.PtrToStringAnsi(Marshal.ReadIntPtr(dp, 16));
                    Console.WriteLine("[mpv {0}] {1}", prefix, text);
                }
            }
        }
        Console.WriteLine("video-params: {0}x{1}  hwdec-current={2}  codec={3}  vo-configured={4}",
            GetProp(mpv, "width"), GetProp(mpv, "height"), GetProp(mpv, "hwdec-current"), GetProp(mpv, "video-codec"),
            GetProp(mpv, "vo-configured"));

        // fbo 参数
        IntPtr fboParams = Marshal.AllocHGlobal(Marshal.SizeOf(typeof(RenderParam)) * 2);
        IntPtr fbo = Marshal.AllocHGlobal(IntPtr.Size);
        Marshal.WriteIntPtr(fbo, tex);
        rp = new RenderParam { type = 22 /*D3D11_FBO*/, data = fbo };
        Marshal.StructureToPtr(rp, fboParams, false);
        rp = new RenderParam { type = 0, data = IntPtr.Zero };
        Marshal.StructureToPtr(rp, (IntPtr)((long)fboParams + Marshal.SizeOf(typeof(RenderParam))), false);

        var proc = Process.GetCurrentProcess();
        proc.Refresh();
        TimeSpan cpu0 = proc.TotalProcessorTime;
        var sw = Stopwatch.StartNew();
        long renders = 0, newFrames = 0, updHits = 0;
        bool saved = false;
        while (sw.Elapsed.TotalSeconds < secs)
        {
            ulong upd = mpv_render_context_update(rctx);
            if (upd != 0) updHits++;
            if ((upd & 1) != 0) newFrames++;
            int r = mpv_render_context_render(rctx, fboParams);
            renders++;
            if (renders < 4) Console.WriteLine("render#{0} -> {1}", renders, r);
            if (r < 0 && renders < 5) Console.WriteLine("render err {0}", r);
            if (!saved && sw.Elapsed.TotalSeconds > 3.0)
            {
                Console.WriteLine("step1 copy");
                Fn<CopyRes_t>(devCtx, 47)(devCtx, stage, tex);
                Console.WriteLine("step2 map");
                MappedSub m;
                int mh = Fn<Map_t>(devCtx, 14)(devCtx, stage, 0, 1 /*READ*/, 0, out m);
                Console.WriteLine("step3 mh=0x{0:X8} pData={1} pitch={2}", mh, m.pData, m.RowPitch);
                if (mh >= 0)
                {
                    Console.WriteLine("step4 bitmap");
                    using (var bmp = new Bitmap(W, H, PixelFormat.Format32bppArgb))
                    {
                        var bd = bmp.LockBits(new Rectangle(0, 0, W, H), ImageLockMode.WriteOnly, PixelFormat.Format32bppArgb);
                        for (int y = 0; y < H; y++)
                            CopyMemory((IntPtr)((long)bd.Scan0 + (long)y * bd.Stride), (IntPtr)((long)m.pData + (long)y * m.RowPitch), W * 4);
                        bmp.UnlockBits(bd);
                        bmp.Save(outPng, ImageFormat.Png);
                    }
                    Console.WriteLine("step5 unmap");
                    Fn<Unmap_t>(devCtx, 15)(devCtx, stage, 0);
                    saved = true;
                    Console.WriteLine("frame saved -> {0}", outPng);
                }
                else Console.WriteLine("Map hr=0x{0:X8}", mh);
            }
            Thread.Sleep(4);
        }
        sw.Stop();
        proc.Refresh();
        double cpuPct = (proc.TotalProcessorTime - cpu0).TotalSeconds / sw.Elapsed.TotalSeconds * 100.0;
        Console.WriteLine("updHits={0} RESULT: 时长 {1:F1}s  render调用={2}  新帧={3} ({4:F1} fps)  CPU单核占用={5:F1}%  WS={6}MB  Private={7}MB",
            updHits, sw.Elapsed.TotalSeconds, renders, newFrames, newFrames / sw.Elapsed.TotalSeconds,
            cpuPct, proc.WorkingSet64 / 1048576, proc.PrivateMemorySize64 / 1048576);
        return 0;
    }

    [DllImport("kernel32.dll", EntryPoint = "RtlMoveMemory")]
    static extern void CopyMemory(IntPtr dst, IntPtr src, int len);
}



