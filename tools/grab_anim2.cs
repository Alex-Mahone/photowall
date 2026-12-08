using System;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;

class GrabAnim2
{
    delegate bool Cb(IntPtr h, IntPtr l);
    [DllImport("user32.dll")] static extern bool EnumWindows(Cb cb, IntPtr l);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetWindowTextW(IntPtr h, StringBuilder s, int n);
    [DllImport("user32.dll")] static extern bool PostMessageW(IntPtr h, uint m, IntPtr w, IntPtr l);
    [DllImport("user32.dll")] static extern bool IsZoomed(IntPtr h);
    [DllImport("user32.dll")] static extern bool IsIconic(IntPtr h);
    [DllImport("user32.dll")] static extern bool ShowWindow(IntPtr h, int c);
    [DllImport("user32.dll")] static extern bool SetForegroundWindow(IntPtr h);
    [DllImport("user32.dll")] static extern int GetSystemMetrics(int i);
    [DllImport("user32.dll")] static extern bool SetWindowPos(IntPtr h, IntPtr after, int x, int y, int cx, int cy, uint f);

    static IntPtr Find(string key)
    {
        IntPtr found = IntPtr.Zero;
        EnumWindows(delegate(IntPtr h, IntPtr l)
        {
            var sb = new StringBuilder(512);
            GetWindowTextW(h, sb, 512);
            if (sb.ToString().Contains(key)) { found = h; return false; }
            return true;
        }, IntPtr.Zero);
        return found;
    }

    static void Main(string[] args)
    {
        string mode = args.Length > 0 ? args[0] : "max";
        string dir = args.Length > 1 ? args[1] : @"C:\Users\Jeff\Code\apps\photowall\src\build\rec";
        Directory.CreateDirectory(dir);
        foreach (var f in Directory.GetFiles(dir, "*.jpg")) File.Delete(f);
        foreach (var f in Directory.GetFiles(dir, "*.txt")) File.Delete(f);

        IntPtr h = Find("v1.2");
        if (h == IntPtr.Zero) { Console.WriteLine("no window"); return; }
        ShowWindow(h, 9);
        SetForegroundWindow(h);
        SetWindowPos(h, (IntPtr)(-1), 0, 0, 0, 0, 0x0001 | 0x0010);   // 置顶，别让豆包挡着录
        Thread.Sleep(700);
        if (mode == "max" && IsZoomed(h)) { PostMessageW(h, 0x0112, (IntPtr)0xF120, IntPtr.Zero); Thread.Sleep(900); }
        if (mode == "restore" && !IsZoomed(h)) { PostMessageW(h, 0x0112, (IntPtr)0xF030, IntPtr.Zero); Thread.Sleep(900); }
        Console.WriteLine("zoom={0} min={1}", IsZoomed(h), IsIconic(h));

        int sw = GetSystemMetrics(0), sh = GetSystemMetrics(1);
        var jpg = ImageCodecInfo.GetImageEncoders()[1];
        var ep = new EncoderParameters(1);
        ep.Param[0] = new EncoderParameter(System.Drawing.Imaging.Encoder.Quality, 70L);

        uint cmd = mode == "max" ? 0xF030u : (mode == "min" ? 0xF020u : 0xF120u);
        PostMessageW(h, 0x0112, (IntPtr)(int)cmd, IntPtr.Zero);
        var swt = Stopwatch.StartNew();
        var log = new StringBuilder();
        int n = 40;
        for (int i = 0; i < n; i++)
        {
            long t = swt.ElapsedMilliseconds;
            using (var bmp = new Bitmap(sw, sh))
            {
                using (var g = Graphics.FromImage(bmp)) g.CopyFromScreen(0, 0, 0, 0, bmp.Size);
                using (var sm = new Bitmap(sw / 2, sh / 2))
                {
                    using (var g2 = Graphics.FromImage(sm))
                    {
                        g2.InterpolationMode = System.Drawing.Drawing2D.InterpolationMode.Bilinear;
                        g2.DrawImage(bmp, 0, 0, sw / 2, sh / 2);
                    }
                    sm.Save(Path.Combine(dir, string.Format("r{0:D2}.jpg", i)), jpg, ep);
                }
            }
            log.AppendFormat("{0}\tt={1}ms\n", i, t);
        }
        File.WriteAllText(Path.Combine(dir, "timing.txt"), log.ToString());
        Console.WriteLine(log.ToString());
    }
}
