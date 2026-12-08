using System;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;

class GrabAnim
{
    delegate bool Cb(IntPtr h, IntPtr l);
    [DllImport("user32.dll")] static extern bool EnumWindows(Cb cb, IntPtr l);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetWindowTextW(IntPtr h, StringBuilder s, int n);
    [DllImport("user32.dll")] static extern bool PostMessageW(IntPtr h, uint m, IntPtr w, IntPtr l);
    [DllImport("user32.dll")] static extern bool SetWindowPos(IntPtr h, IntPtr after, int x, int y, int cx, int cy, uint f);
    [DllImport("user32.dll")] static extern bool IsZoomed(IntPtr h);
    [DllImport("user32.dll")] static extern int GetSystemMetrics(int i);
    [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr h, out RECT r);
    [StructLayout(LayoutKind.Sequential)] struct RECT { public int left, top, right, bottom; }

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
        string dir = @"C:\Users\Jeff\Code\apps\photowall\src\build\animtest2";
        Directory.CreateDirectory(dir);
        foreach (var f in Directory.GetFiles(dir, "*.jpg")) File.Delete(f);

        IntPtr h = Find("v1.2");
        if (h == IntPtr.Zero) { Console.WriteLine("no window"); return; }
        SetWindowPos(h, (IntPtr)(-1), 0, 0, 0, 0, 0x0001 | 0x0010);
        Thread.Sleep(400);
        if (mode == "max" && IsZoomed(h))
        {
            PostMessageW(h, 0x0112, (IntPtr)0xF120, IntPtr.Zero);   // restore first
            Thread.Sleep(800);
        }
        RECT wr; GetWindowRect(h, out wr);
        Console.WriteLine("before rect={0},{1} {2}x{3} zoom={4}", wr.left, wr.top, wr.right - wr.left, wr.bottom - wr.top, IsZoomed(h));

        int sw = GetSystemMetrics(0), sh = GetSystemMetrics(1);
        Console.WriteLine("screen {0}x{1}", sw, sh);
        var jpg = ImageCodecInfo.GetImageEncoders()[1];
        var ep = new EncoderParameters(1);
        ep.Param[0] = new EncoderParameter(System.Drawing.Imaging.Encoder.Quality, 60L);

        uint cmd = mode == "max" ? 0xF030u : (mode == "min" ? 0xF020u : 0xF120u);
        PostMessageW(h, 0x0112, (IntPtr)(int)cmd, IntPtr.Zero);
        var swt = Stopwatch.StartNew();
        var log = new StringBuilder();
        for (int i = 0; i < 30; i++)
        {
            long t = swt.ElapsedMilliseconds;
            using (var bmp = new Bitmap(sw, sh))
            {
                using (var g = Graphics.FromImage(bmp))
                    g.CopyFromScreen(0, 0, 0, 0, bmp.Size);
                bmp.Save(Path.Combine(dir, string.Format("g{0:D2}.jpg", i)), jpg, ep);
            }
            log.AppendFormat("{0}\tt={1}ms\n", i, t);
        }
        File.WriteAllText(Path.Combine(dir, "timing.txt"), log.ToString());
        Console.WriteLine(log.ToString());
        Console.WriteLine("done");
    }
}
