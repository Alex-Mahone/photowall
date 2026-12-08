using System;
using System.Runtime.InteropServices;

class PwClick
{
    [DllImport("user32.dll", SetLastError = true)] static extern bool PostMessageW(IntPtr h, uint m, IntPtr w, IntPtr l);

    // 用法: pwclick <hwndP> <x> <y> [moveOnly]
    static int Main(string[] a)
    {
        if (a.Length < 3) { Console.WriteLine("usage: pwclick <hwnd> <x> <y> [move]"); return 2; }
        IntPtr h = (IntPtr)long.Parse(a[0]);
        int x = int.Parse(a[1]), y = int.Parse(a[2]);
        bool moveOnly = a.Length > 3 && a[3] == "move";
        IntPtr lp = (IntPtr)((y << 16) | (x & 0xFFFF));

        bool m1 = PostMessageW(h, 0x0200, IntPtr.Zero, lp);
        System.Threading.Thread.Sleep(50);
        bool m2 = true, m3 = true;
        if (!moveOnly)
        {
            m2 = PostMessageW(h, 0x0201, (IntPtr)1, lp);
            System.Threading.Thread.Sleep(50);
            m3 = PostMessageW(h, 0x0202, IntPtr.Zero, lp);
        }
        Console.WriteLine("post move=" + m1 + " down=" + m2 + " up=" + m3 + " err=" + Marshal.GetLastWin32Error());
        return 0;
    }
}
