using System;
using System.Drawing;
using System.Drawing.Imaging;
using System.Runtime.InteropServices;

class WinCap
{
    [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr h, out RECT r);
    [DllImport("user32.dll")] static extern bool PrintWindow(IntPtr h, IntPtr hdc, uint flags);
    [StructLayout(LayoutKind.Sequential)] struct RECT { public int L, T, R, B; }

    static void Main(string[] a)
    {
        if (a.Length >= 6 && a[0] == "screen")
        {
            int x = int.Parse(a[1]), y = int.Parse(a[2]), w0 = int.Parse(a[3]), h0 = int.Parse(a[4]);
            using (var bmp = new Bitmap(w0, h0, PixelFormat.Format32bppArgb))
            {
                using (var g = Graphics.FromImage(bmp))
                    g.CopyFromScreen(x, y, 0, 0, new Size(w0, h0), CopyPixelOperation.SourceCopy);
                bmp.Save(a[5], ImageFormat.Png);
            }
            Console.WriteLine("ok screen " + w0 + "x" + h0 + " at " + x + "," + y);
            return;
        }
        if (a.Length < 3) { Console.WriteLine("usage: wincap <hwnd> <out.png> <flags> | wincap screen x y w h out.png"); return; }
        IntPtr h = (IntPtr)long.Parse(a[0]);
        uint flags = uint.Parse(a[2]);
        RECT r; GetWindowRect(h, out r);
        int w = r.R - r.L, ht = r.B - r.T;
        if (w <= 0 || ht <= 0) { Console.WriteLine("bad rect " + w + "x" + ht); return; }
        using (var bmp = new Bitmap(w, ht, PixelFormat.Format32bppArgb))
        {
            using (var g = Graphics.FromImage(bmp))
            {
                IntPtr hdc = g.GetHdc();
                bool ok = PrintWindow(h, hdc, flags);
                g.ReleaseHdc(hdc);
                if (!ok) { Console.WriteLine("PrintWindow false"); return; }
            }
            bmp.Save(a[1], ImageFormat.Png);
        }
        Console.WriteLine("ok " + w + "x" + ht + " flags=" + flags);
    }
}
