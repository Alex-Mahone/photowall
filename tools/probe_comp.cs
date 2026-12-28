// v1.2 承载层探针：验证本机能否把视频内容直接放进 DComp 视觉树
//  A. CreateSwapChainForComposition（正统参数 FLIP_SEQUENTIAL + STRETCH + R10G10B10A2）
//  B. IDCompositionDevice4::CheckCompositionTextureSupport / CreateCompositionTexture
//  C. DCompositionCreateDevice3 直接请求 v4
// 编译：csc /target:exe /platform:x64 /out:build\probe\probe_comp.exe tools\probe_comp.cs
using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;

static class Probe
{
    [DllImport("d3d11.dll")]
    static extern int D3D11CreateDevice(IntPtr a, int dt, IntPtr sw, uint f,
        int[] fls, uint n, uint sdk, out IntPtr dev, out int fl, out IntPtr ctx);
    [DllImport("dxgi.dll")]
    static extern int CreateDXGIFactory1(ref Guid riid, out IntPtr factory);
    [DllImport("dcomp.dll")]
    static extern int DCompositionCreateDevice2(IntPtr renderingDevice, ref Guid iid, out IntPtr dev);
    [DllImport("dcomp.dll")]
    static extern int DCompositionCreateDevice3(IntPtr renderingDevice, ref Guid iid, out IntPtr dev);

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

    delegate int CreateSwapChainComp_t(IntPtr self, IntPtr dev, ref SwapChainDesc1 d, IntPtr restrict, out IntPtr sc);
    delegate int CheckCompTex_t(IntPtr self, IntPtr renderingDevice, out int supports);
    delegate int CreateCompTex_t(IntPtr self, IntPtr texture, out IntPtr compTex);
    delegate int CreateTex2D_t(IntPtr self, ref Tex2DDesc d, IntPtr init, out IntPtr tex);

    static readonly Guid IID_IDXGIFactory2 = new Guid("50c83a1c-e072-4c48-87b0-3630fa36a6d0");
    static readonly Guid IID_IDXGIDevice = new Guid("54ec77fa-1377-44e6-8c32-88fd5f44c84c");
    static readonly Guid IID_IDCompositionDevice2 = new Guid("75f6468d-1b8e-447c-9bc6-75fea80b5b25");
    static readonly Guid IID_IDCompositionDevice3 = new Guid("0987cb06-f916-48bf-8d35-ce7641781bd9");
    static readonly Guid IID_IDCompositionDevice4 = new Guid("85fc5cca-2da6-494c-86b6-4a775c049b8a");

    static StringBuilder LOG = new StringBuilder();

    static void L(string s)
    {
        Console.WriteLine(s);
        LOG.AppendLine(s);
    }

    static IntPtr Slot(IntPtr self, int idx)
    {
        IntPtr vt = Marshal.ReadIntPtr(self);
        return Marshal.ReadIntPtr(vt, idx * IntPtr.Size);
    }

    [STAThread]
    static int Main()
    {
        try
        {
            L("OS = " + Environment.OSVersion.Version.ToString());

            int[] fls = { 0xb100, 0xb000, 0xa100, 0xa000 };
            IntPtr dev; int fl; IntPtr ctx;
            int hr = D3D11CreateDevice(IntPtr.Zero, 1, IntPtr.Zero, 0x20, fls, 4, 7, out dev, out fl, out ctx);
            L("D3D11CreateDevice hr=0x" + hr.ToString("X8") + " fl=0x" + fl.ToString("X") + " dev=" + (dev != IntPtr.Zero));
            if (hr < 0) { Finish(); return 1; }

            Tex2DDesc td;
            td.Width = 1920; td.Height = 1080; td.MipLevels = 1; td.ArraySize = 1; td.Format = 24;
            td.Sample.Count = 1; td.Sample.Quality = 0;
            td.Usage = 0; td.BindFlags = 0x8 | 0x20; td.CPUAccessFlags = 0; td.MiscFlags = 0;
            IntPtr tex;
            CreateTex2D_t fnTex = (CreateTex2D_t)Marshal.GetDelegateForFunctionPointer(Slot(dev, 5), typeof(CreateTex2D_t));
            hr = fnTex(dev, ref td, IntPtr.Zero, out tex);
            L("CreateTexture2D R10G10B10A2 1920x1080 hr=0x" + hr.ToString("X8"));

            Guid f2 = IID_IDXGIFactory2;
            IntPtr factory;
            hr = CreateDXGIFactory1(ref f2, out factory);
            L("CreateDXGIFactory1 hr=0x" + hr.ToString("X8"));

            Guid gi = IID_IDXGIDevice;
            IntPtr gidev;
            hr = Marshal.QueryInterface(dev, ref gi, out gidev);
            L("QI IDXGIDevice hr=0x" + hr.ToString("X8"));

            // ---------- A. 组合交换链 ----------
            if (factory != IntPtr.Zero && gidev != IntPtr.Zero)
            {
                CreateSwapChainComp_t fnSC = (CreateSwapChainComp_t)Marshal.GetDelegateForFunctionPointer(Slot(factory, 17), typeof(CreateSwapChainComp_t));
                SwapChainDesc1 sd;
                sd.Width = 1920; sd.Height = 1080; sd.Format = 24; sd.Stereo = 0;
                sd.Sample.Count = 1; sd.Sample.Quality = 0;
                sd.BufferUsage = 0x20; sd.BufferCount = 2; sd.Scaling = 0; sd.SwapEffect = 2; sd.AlphaMode = 0; sd.Flags = 0;
                IntPtr sc;
                hr = fnSC(factory, gidev, ref sd, IntPtr.Zero, out sc);
                L("[A1] comp swapchain FLIP_SEQUENTIAL R10G10B10A2 hr=0x" + hr.ToString("X8"));

                sd.SwapEffect = 3;
                IntPtr sc2;
                hr = fnSC(factory, gidev, ref sd, IntPtr.Zero, out sc2);
                L("[A2] comp swapchain FLIP_DISCARD     R10G10B10A2 hr=0x" + hr.ToString("X8"));

                sd.SwapEffect = 2; sd.Format = 87;
                IntPtr sc3;
                hr = fnSC(factory, gidev, ref sd, IntPtr.Zero, out sc3);
                L("[A3] comp swapchain FLIP_SEQUENTIAL B8G8R8A8   hr=0x" + hr.ToString("X8"));
            }

            // ---------- B. IDCompositionDevice4 ----------
            Guid d2 = IID_IDCompositionDevice2;
            IntPtr dcomp2;
            hr = DCompositionCreateDevice2(gidev, ref d2, out dcomp2);
            L("[B0] DCompositionCreateDevice2 hr=0x" + hr.ToString("X8"));
            if (hr >= 0)
            {
                Guid d4 = IID_IDCompositionDevice4;
                IntPtr dcomp4;
                hr = Marshal.QueryInterface(dcomp2, ref d4, out dcomp4);
                L("[B1] QI IDCompositionDevice4 hr=0x" + hr.ToString("X8"));
                if (hr >= 0)
                {
                    CheckCompTex_t fnCheck = (CheckCompTex_t)Marshal.GetDelegateForFunctionPointer(Slot(dcomp4, 37), typeof(CheckCompTex_t));
                    int sup;
                    hr = fnCheck(dcomp4, dev, out sup);
                    L("[B2] CheckCompositionTextureSupport hr=0x" + hr.ToString("X8") + " supports=" + sup);
                    if (hr >= 0 && tex != IntPtr.Zero)
                    {
                        CreateCompTex_t fnCT = (CreateCompTex_t)Marshal.GetDelegateForFunctionPointer(Slot(dcomp4, 38), typeof(CreateCompTex_t));
                        IntPtr ct;
                        hr = fnCT(dcomp4, tex, out ct);
                        L("[B3] CreateCompositionTexture hr=0x" + hr.ToString("X8") + " obj=" + (ct != IntPtr.Zero));
                    }
                }
            }

            // ---------- C. CreateDevice3 直接要 v4 ----------
            Guid dv4 = IID_IDCompositionDevice4;
            IntPtr dd4;
            hr = DCompositionCreateDevice3(gidev, ref dv4, out dd4);
            L("[C1] DCompositionCreateDevice3(IID_v4) hr=0x" + hr.ToString("X8") + " obj=" + (dd4 != IntPtr.Zero));

            // ---------- D. 用 v4 实测合成纹理 ----------
            if (dd4 != IntPtr.Zero)
            {
                CheckCompTex_t fnCheck2 = (CheckCompTex_t)Marshal.GetDelegateForFunctionPointer(Slot(dd4, 37), typeof(CheckCompTex_t));
                int sup2;
                hr = fnCheck2(dd4, dev, out sup2);
                L("[D1] v4.CheckCompositionTextureSupport hr=0x" + hr.ToString("X8") + " supports=" + sup2);

                CreateCompTex_t fnCT2 = (CreateCompTex_t)Marshal.GetDelegateForFunctionPointer(Slot(dd4, 38), typeof(CreateCompTex_t));
                uint[] miscs = { 0x0, 0x2, 0x802, 0x802 | 0x20, 0x2 | 0x20 };
                uint[] binds = { 0x8 | 0x20, 0x8 };
                for (int bi = 0; bi < binds.Length; bi++)
                {
                    for (int mi = 0; mi < miscs.Length; mi++)
                    {
                        Tex2DDesc td2;
                        td2.Width = 1920; td2.Height = 1080; td2.MipLevels = 1; td2.ArraySize = 1; td2.Format = 24;
                        td2.Sample.Count = 1; td2.Sample.Quality = 0;
                        td2.Usage = 0; td2.BindFlags = binds[bi]; td2.CPUAccessFlags = 0; td2.MiscFlags = miscs[mi];
                        IntPtr t2;
                        int hrc = fnTex(dev, ref td2, IntPtr.Zero, out t2);
                        if (hrc < 0)
                        {
                            L("[D2] bind=0x" + binds[bi].ToString("X") + " misc=0x" + miscs[mi].ToString("X") + " CreateTexture2D hr=0x" + hrc.ToString("X8"));
                            continue;
                        }
                        IntPtr ct2;
                        int hrc2 = fnCT2(dd4, t2, out ct2);
                        L("[D2] bind=0x" + binds[bi].ToString("X") + " misc=0x" + miscs[mi].ToString("X") + " CreateCompositionTexture hr=0x" + hrc2.ToString("X8") + " obj=" + (ct2 != IntPtr.Zero));
                        if (hrc2 >= 0) break;
                    }
                }
            }

            Finish();
            return 0;
        }
        catch (Exception ex)
        {
            L("EXCEPTION: " + ex.GetType().Name + ": " + ex.Message);
            Finish();
            return 2;
        }
    }

    static void Finish()
    {
        try
        {
            string dir = @"C:\Users\Jeff\Code\apps\photowall\build\probe";
            Directory.CreateDirectory(dir);
            File.WriteAllText(Path.Combine(dir, "result.txt"), LOG.ToString(), Encoding.UTF8);
        }
        catch (Exception) { }
        Console.WriteLine("DONE");
    }
}
