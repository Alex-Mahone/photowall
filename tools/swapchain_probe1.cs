// 探针①：libmpv 硬解 → 自建 DXGI 交换链后备缓冲（R10G10B10A2）→ Present
// 目的：
//   1. 验证 mpv 可以直接渲染进【交换链后备缓冲】，做到零拷贝上屏
//   2. 验证 10bit（R10G10B10A2）链路可用，回读一帧转 8bit 存 PNG 做偏色检查
//   3. 测帧率 / CPU / 内存
// 编译（.NET Framework 4.x，无需 SDK）：
//   csc.exe /platform:x64 /out:build\tb\p1.exe tools\swapchain_probe1.cs
// 运行：
//   p1.exe <视频路径> [宽 高 秒数 输出png]

using System;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;

static class P1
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
    [DllImport(MPV, CallingConvention = CallingConvention.Cdecl)] static extern void mpv_render_context_set_parameter(IntPtr rctx, IntPtr prm);

    [StructLayout(LayoutKind.Sequential)] struct RenderParam { public int type; public IntPtr data; }

    // ---------------- user32 ----------------
    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern IntPtr CreateWindowExW(int exStyle, string cls, string name, int style,
        int x, int y, int w, int h, IntPtr parent, IntPtr menu, IntPtr inst, IntPtr param);
    [DllImport("user32.dll")] static extern bool ShowWindow(IntPtr hwnd, int cmd);
    [DllImport("user32.dll")] static extern bool UpdateWindow(IntPtr hwnd);
    [DllImport("user32.dll")] static extern bool PeekMessageW(out MSG msg, IntPtr hwnd, uint min, uint max, uint remove);
    [DllImport("user32.dll")] static extern bool TranslateMessage(ref MSG msg);
    [DllImport("user32.dll")] static extern IntPtr DispatchMessageW(ref MSG msg);
    [DllImport("user32.dll")] static extern bool IsWindow(IntPtr hwnd);
    [DllImport("user32.dll")] static extern bool DestroyWindow(IntPtr hwnd);
    [DllImport("user32.dll")] static extern bool GetClientRect(IntPtr hwnd, out RECT r);
    [DllImport("user32.dll")] static extern bool AdjustWindowRectEx(ref RECT r, int style, bool menu, int exStyle);
    [DllImport("user32.dll")] static extern IntPtr GetDC(IntPtr hwnd);
    [DllImport("user32.dll")] static extern int ReleaseDC(IntPtr hwnd, IntPtr dc);
    [DllImport("gdi32.dll")] static extern int GetDeviceCaps(IntPtr dc, int index);

    [StructLayout(LayoutKind.Sequential)] struct RECT { public int left, top, right, bottom; }
    [StructLayout(LayoutKind.Sequential)] struct POINT { public int x, y; }
    [StructLayout(LayoutKind.Sequential)] struct MSG
    {
        public IntPtr hwnd; public uint message; public IntPtr wParam; public IntPtr lParam;
        public uint time; public POINT pt; public uint lPrivate;
    }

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

    // ---------------- DXGI ----------------
    [DllImport("dxgi.dll")] static extern int CreateDXGIFactory1(ref Guid riid, out IntPtr factory);

    [StructLayout(LayoutKind.Sequential)]
    struct SwapChainDesc1
    {
        public uint Width, Height;
        public uint Format;
        public int Stereo;
        public SampleDesc Sample;
        public uint BufferUsage;
        public uint BufferCount;
        public uint Scaling;
        public uint SwapEffect;
        public uint AlphaMode;
        public uint Flags;
    }

    delegate int CreateSwapChainForHwnd_t(IntPtr self, IntPtr device, IntPtr hwndAttach,
        ref SwapChainDesc1 desc, IntPtr fullscreenDesc, IntPtr restrictTo, out IntPtr swapChain);
    delegate int Present_t(IntPtr self, uint syncInterval, uint flags);
    delegate int GetBuffer_t(IntPtr self, uint index, ref Guid riid, out IntPtr surface);
    delegate int QueryInterface_t(IntPtr self, ref Guid riid, out IntPtr ppv);
    delegate IntPtr AddRef_t(IntPtr self);
    delegate uint Release_t(IntPtr self);
    delegate int CreateTex2D_t(IntPtr self, ref Tex2DDesc desc, IntPtr init, out IntPtr tex);
    delegate void GetCtx_t(IntPtr self, out IntPtr ctx);
    delegate void CopyRes_t(IntPtr self, IntPtr dst, IntPtr src);
    delegate int Map_t(IntPtr self, IntPtr res, uint sub, int mapType, uint mapFlags, out MappedSub mapped);
    delegate void Unmap_t(IntPtr self, IntPtr res, uint sub);

    static readonly Guid IID_IDXGIFactory2 = new Guid("50c83a1c-e072-4c48-87b0-3630fa36a6d0");
    static readonly Guid IID_ID3D11Texture2D = new Guid("6f15aaf2-d208-4e89-9ab4-489535d34f9c");

    const uint DXGI_FORMAT_R10G10B10A2_UNORM = 24;
    const uint DXGI_FORMAT_B8G8R8A8_UNORM = 87;
    const uint DXGI_USAGE_RENDER_TARGET_OUTPUT = 0x20;
    const uint SWAP_EFFECT_FLIP_SEQUENTIAL = 3;

    // 交换链 vtable：IDXGISwapChain 8=Present 9=GetBuffer
    const int SC_PRESENT = 8, SC_GETBUFFER = 9;
    // IDXGIFactory2 vtable：17=CreateSwapChainForHwnd(注意：14 IsWindowedStereoEnabled,15 hwnd,16 corewindow,17 composition)
    const int FACTORY2_CREATE_FOR_HWND = 15;

    static IntPtr Slot(IntPtr obj, int i) { return Marshal.ReadIntPtr(Marshal.ReadIntPtr(obj), i * IntPtr.Size); }
    static T Fn<T>(IntPtr obj, int i) where T : class { return (T)(object)Marshal.GetDelegateForFunctionPointer(Slot(obj, i), typeof(T)); }

    [DllImport("kernel32.dll", EntryPoint = "RtlMoveMemory")] static extern void CopyMemory(IntPtr dst, IntPtr src, int len);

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
        arr[parts.Length] = IntPtr.Zero;
        GCHandle g = GCHandle.Alloc(arr, GCHandleType.Pinned);
        int r = mpv_command(mpv, g.AddrOfPinnedObject());
        g.Free();
        for (int i = 0; i < arr.Length - 1; i++) Marshal.FreeHGlobal(arr[i]);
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

    static void PumpMessages(IntPtr hwnd, ref bool quit)
    {
        MSG m;
        while (PeekMessageW(out m, IntPtr.Zero, 0, 0, 1))
        {
            if (m.message == 0x0012 && m.hwnd == hwnd) quit = true; // WM_QUIT
            if (m.message == 0x0010) quit = true;                    // WM_CLOSE
            TranslateMessage(ref m);
            DispatchMessageW(ref m);
        }
        if (!IsWindow(hwnd)) quit = true;
    }

    static int Main(string[] argv)
    {
        string file = argv.Length > 0 ? argv[0] :
            @"C:\Users\Jeff\Pictures\整理库\02_拍摄视频\2015\2015-12\IMG_E0085.MOV";
        int W = argv.Length > 2 ? int.Parse(argv[1]) : 1280;
        int H = argv.Length > 2 ? int.Parse(argv[2]) : 720;
        double secs = argv.Length > 3 ? double.Parse(argv[3]) : 6.0;
        string outPng = argv.Length > 4 ? argv[4] : @"C:\Users\Jeff\Code\projects\photowall\build\tb\p1.png";

        if (outPng != "none") Directory.CreateDirectory(Path.GetDirectoryName(outPng));

        // ---- 1. 窗口（用系统自带 STATIC 类，免注册窗口类；客户区 = 渲染尺寸）----
        int style = unchecked((int)0x00CF0000); // WS_OVERLAPPEDWINDOW
        RECT rc = new RECT { left = 0, top = 0, right = W, bottom = H };
        AdjustWindowRectEx(ref rc, style, false, 0);
        IntPtr hwnd = CreateWindowExW(0, "STATIC", "Probe1 · libmpv → swapchain (R10G10B10A2)",
            style | 0x10000000 /*WS_VISIBLE*/,
            80, 60, rc.right - rc.left, rc.bottom - rc.top, IntPtr.Zero, IntPtr.Zero, IntPtr.Zero, IntPtr.Zero);
        Console.WriteLine("hwnd={0}", hwnd);
        if (hwnd == IntPtr.Zero) return 2;
        ShowWindow(hwnd, 5);
        UpdateWindow(hwnd);
        RECT cr; GetClientRect(hwnd, out cr);
        int cw = cr.right - cr.left, ch = cr.bottom - cr.top;
        Console.WriteLine("client={0}x{1}", cw, ch);

        // ---- 2. D3D11 device ----
        IntPtr dev, devCtx; int fl;
        int hr = D3D11CreateDevice(IntPtr.Zero, 1, IntPtr.Zero, 0x20 /*BGRA*/,
            new int[] { 0xB100, 0xB000, 0xA100, 0xA000 }, 4, 7, out dev, out fl, out devCtx);
        Console.WriteLine("D3D11CreateDevice hr=0x{0:X8} fl=0x{1:X}", hr, fl);
        if (hr < 0) return 3;

        // ---- 3. 交换链（flip model，R10G10B10A2）----
        IntPtr factory;
        Guid f2iid = IID_IDXGIFactory2;
        hr = CreateDXGIFactory1(ref f2iid, out factory);
        Console.WriteLine("CreateDXGIFactory1 hr=0x{0:X8}", hr);
        if (hr < 0) return 4;

        var desc = new SwapChainDesc1
        {
            Width = (uint)cw,
            Height = (uint)ch,
            Format = DXGI_FORMAT_R10G10B10A2_UNORM,
            Stereo = 0,
            Sample = new SampleDesc { Count = 1, Quality = 0 },
            BufferUsage = DXGI_USAGE_RENDER_TARGET_OUTPUT,
            BufferCount = 2,
            Scaling = 0,               // STRETCH
            SwapEffect = SWAP_EFFECT_FLIP_SEQUENTIAL,
            AlphaMode = 0,             // IGNORE
            Flags = 0
        };
        IntPtr sc;
        hr = Fn<CreateSwapChainForHwnd_t>(factory, FACTORY2_CREATE_FOR_HWND)(factory, dev, hwnd, ref desc, IntPtr.Zero, IntPtr.Zero, out sc);
        Console.WriteLine("CreateSwapChainForHwnd hr=0x{0:X8} sc={1}", hr, sc);
        if (hr < 0) return 5;

        // ---- 4. 渲染纹理 + 回读 staging ----
        // 说明：交换链后备缓冲只有 RENDER_TARGET 绑定，mpv 需要可建 SRV 的纹理，
        //       所以先渲进自建纹理，再用 CopyResource 拷进后备缓冲（纯 GPU，不过 CPU）。
        var rtDesc = new Tex2DDesc
        {
            Width = (uint)cw, Height = (uint)ch, MipLevels = 1, ArraySize = 1,
            Format = DXGI_FORMAT_R10G10B10A2_UNORM,
            Sample = new SampleDesc { Count = 1, Quality = 0 },
            Usage = 0, BindFlags = 0x20 | 0x8 /*RENDER_TARGET|SHADER_RESOURCE*/, CPUAccessFlags = 0, MiscFlags = 0
        };
        IntPtr texRT;
        hr = Fn<CreateTex2D_t>(dev, 5)(dev, ref rtDesc, IntPtr.Zero, out texRT);
        Console.WriteLine("CreateTexture2D(render RT 10bit) hr=0x{0:X8} tex={1}", hr, texRT);
        if (hr < 0) return 8;

        var stgDesc = new Tex2DDesc
        {
            Width = (uint)cw, Height = (uint)ch, MipLevels = 1, ArraySize = 1,
            Format = DXGI_FORMAT_R10G10B10A2_UNORM,
            Sample = new SampleDesc { Count = 1, Quality = 0 },
            Usage = 3 /*STAGING*/, BindFlags = 0, CPUAccessFlags = 0x20000 /*READ*/, MiscFlags = 0
        };
        IntPtr staging;
        hr = Fn<CreateTex2D_t>(dev, 5)(dev, ref stgDesc, IntPtr.Zero, out staging);
        Console.WriteLine("CreateTexture2D(staging 10bit) hr=0x{0:X8}", hr);

        var copyRes = Fn<CopyRes_t>(devCtx, 47);
        var mapFn = Fn<Map_t>(devCtx, 14);
        var unmapFn = Fn<Unmap_t>(devCtx, 15);
        var getBuffer = Fn<GetBuffer_t>(sc, SC_GETBUFFER);
        var present = Fn<Present_t>(sc, SC_PRESENT);

        // ---- 5. mpv ----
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
        if (hr < 0) return 6;

        IntPtr initParams = Marshal.AllocHGlobal(IntPtr.Size);
        Marshal.WriteIntPtr(initParams, dev);
        int rpSize = Marshal.SizeOf(typeof(RenderParam));
        IntPtr prm = Marshal.AllocHGlobal(rpSize * 3);
        Marshal.StructureToPtr(new RenderParam { type = 1, data = StrPtr("d3d11") }, prm, false);
        Marshal.StructureToPtr(new RenderParam { type = 21, data = initParams }, (IntPtr)((long)prm + rpSize), false);
        Marshal.StructureToPtr(new RenderParam { type = 0, data = IntPtr.Zero }, (IntPtr)((long)prm + rpSize * 2), false);

        IntPtr rctx;
        hr = mpv_render_context_create(out rctx, mpv, prm);
        Console.WriteLine("mpv_render_context_create hr={0}", hr);
        if (hr < 0) return 7;

        Console.WriteLine("loadfile -> {0}", RunMpv(mpv, "loadfile", file));

        bool quit = false;
        var swLoad = Stopwatch.StartNew();
        while (swLoad.ElapsedMilliseconds < 15000 && !quit)
        {
            PumpMessages(hwnd, ref quit);
            IntPtr ev = mpv_wait_event(mpv, 0.05);
            int id = Marshal.ReadInt32(ev);
            if (id == 8) { Console.WriteLine("FILE_LOADED {0}ms", swLoad.ElapsedMilliseconds); break; }
            if (id == 7) { Console.WriteLine("END_FILE {0}ms", swLoad.ElapsedMilliseconds); break; }
        }
        Console.WriteLine("params: {0}x{1} hwdec={2} codec={3} vo-configured={4}",
            GetProp(mpv, "width"), GetProp(mpv, "height"), GetProp(mpv, "hwdec-current"),
            GetProp(mpv, "video-codec"), GetProp(mpv, "vo-configured"));

        // ---- 6. 渲染循环：mpv 直接画进当前后备缓冲 ----
        IntPtr fboParams = Marshal.AllocHGlobal(rpSize * 2);
        IntPtr fbo = Marshal.AllocHGlobal(IntPtr.Size);
        Marshal.StructureToPtr(new RenderParam { type = 22, data = fbo }, fboParams, false);
        Marshal.StructureToPtr(new RenderParam { type = 0, data = IntPtr.Zero }, (IntPtr)((long)fboParams + rpSize), false);

        var proc = Process.GetCurrentProcess();
        proc.Refresh();
        TimeSpan cpu0 = proc.TotalProcessorTime;
        var sw = Stopwatch.StartNew();
        long presents = 0, newFrames = 0, renderErr = 0, getBufErr = 0;
        bool saved = false;
        while (sw.Elapsed.TotalSeconds < secs && !quit)
        {
            bool trace = presents < 3;
            if (trace) Console.WriteLine("[trace] iter start presents={0}", presents);
            PumpMessages(hwnd, ref quit);
            if (trace) Console.WriteLine("[trace] pumped");

            ulong upd = mpv_render_context_update(rctx);
            if (trace) Console.WriteLine("[trace] update=0x{0:X}", upd);
            if ((upd & 1) == 0) { Thread.Sleep(2); continue; }
            newFrames++;

            Marshal.WriteIntPtr(fbo, texRT);
            if (trace) Console.WriteLine("[trace] render ->");
            int r = mpv_render_context_render(rctx, fboParams);
            if (trace) Console.WriteLine("[trace] render hr={0}", r);
            if (r < 0) { renderErr++; if (renderErr < 4) Console.WriteLine("render err {0}", r); }

            // 回读一帧做偏色检查
            if (!saved && outPng != "none" && sw.Elapsed.TotalSeconds > 3.0 && staging != IntPtr.Zero)
            {
                Console.WriteLine("[readback] copy");
                RunMpv(mpv, "set", "pause", "yes");
                Thread.Sleep(400);
                copyRes(devCtx, staging, texRT);
                MappedSub m;
                Console.WriteLine("[readback] map");
                int mh = mapFn(devCtx, staging, 0, 1, 0, out m);
                Console.WriteLine("[readback] map hr=0x{0:X8} pData={1} pitch={2} depth={3}", mh, m.pData, m.RowPitch, m.DepthPitch);
                if (mh >= 0 && (long)m.RowPitch > 64L * cw)
                {
                    Console.WriteLine("[readback] RowPitch 异常，放弃回读（Map 结构体可疑）");
                    unmapFn(devCtx, staging, 0);
                    saved = true;
                    mh = -1;
                }
                if (mh >= 0)
                {
                    using (var bmp = new Bitmap(cw, ch, PixelFormat.Format32bppArgb))
                    {
                        var bd = bmp.LockBits(new Rectangle(0, 0, cw, ch), ImageLockMode.WriteOnly, PixelFormat.Format32bppArgb);
                        byte[] row = new byte[cw * 4];
                        for (int y = 0; y < ch; y++)
                        {
                            IntPtr src = (IntPtr)((long)m.pData + (long)y * m.RowPitch);
                            Marshal.Copy(src, row, 0, row.Length);
                            for (int x = 0; x < cw; x++)
                            {
                                // 内存里一个像素是 32bit：R0-9 G10-19 B20-29 A30-31（小端）
                                uint v = (uint)(row[x * 4] | (row[x * 4 + 1] << 8) | (row[x * 4 + 2] << 16) | (row[x * 4 + 3] << 24));
                                uint r10 = v & 0x3FF, g10 = (v >> 10) & 0x3FF, b10 = (v >> 20) & 0x3FF;
                                row[x * 4 + 0] = (byte)((b10 * 255 + 511) / 1023);
                                row[x * 4 + 1] = (byte)((g10 * 255 + 511) / 1023);
                                row[x * 4 + 2] = (byte)((r10 * 255 + 511) / 1023);
                                row[x * 4 + 3] = 255;
                            }
                            Marshal.Copy(row, 0, (IntPtr)((long)bd.Scan0 + (long)y * bd.Stride), row.Length);
                        }
                        bmp.UnlockBits(bd);
                        bmp.Save(outPng, ImageFormat.Png);
                        Console.WriteLine("frame saved -> {0}", outPng);
                        saved = true;
                    }
                    unmapFn(devCtx, staging, 0);
                }
                else Console.WriteLine("Map hr=0x{0:X8}", mh);
            }

            // 拷进后备缓冲 → Present（纯 GPU 拷贝）
            IntPtr buf;
            Guid iid = IID_ID3D11Texture2D;
            if (trace) Console.WriteLine("[trace] GetBuffer ->");
            int gb = getBuffer(sc, 0, ref iid, out buf);
            if (trace) Console.WriteLine("[trace] GetBuffer hr=0x{0:X8} buf={1}", gb, buf);
            if (gb < 0) { getBufErr++; if (getBufErr < 4) Console.WriteLine("GetBuffer hr=0x{0:X8}", gb); Thread.Sleep(4); continue; }
            if (trace) Console.WriteLine("[trace] CopyResource ->");
            copyRes(devCtx, buf, texRT);
            if (trace) Console.WriteLine("[trace] CopyResource ok");
            Marshal.Release(buf);
            if (trace) Console.WriteLine("[trace] released");

            int pr = present(sc, 1, 0);
            if (trace) Console.WriteLine("[trace] present hr=0x{0:X8}", pr);
            if (pr < 0 && presents < 4) Console.WriteLine("Present hr=0x{0:X8}", pr);
            presents++;
        }
        sw.Stop();
        proc.Refresh();
        double cpuPct = (proc.TotalProcessorTime - cpu0).TotalSeconds / sw.Elapsed.TotalSeconds * 100.0;

        Console.WriteLine("RESULT: 时长 {0:F1}s  Present={1}  新帧={2} ({3:F1} fps)  Present失败={4}  render错误={5}  GetBuffer错误={6}",
            sw.Elapsed.TotalSeconds, presents, newFrames, newFrames / sw.Elapsed.TotalSeconds, presents - newFrames, renderErr, getBufErr);
        Console.WriteLine("CPU单核={0:F1}%  WS={1}MB  Private={2}MB", cpuPct, proc.WorkingSet64 / 1048576, proc.PrivateMemorySize64 / 1048576);
        Console.WriteLine("hwdec-current={0}  vo-configured={1}", GetProp(mpv, "hwdec-current"), GetProp(mpv, "vo-configured"));

        DestroyWindow(hwnd);
        return 0;
    }
}
