using System;
using System.Text;
using System.Runtime.InteropServices;

class VDesk
{
    // ---- keyboard ----
    [DllImport("user32.dll")] static extern void keybd_event(byte bVk, byte bScan, uint dwFlags, UIntPtr dwExtraInfo);
    const byte VK_LWIN = 0x5B, VK_CONTROL = 0x11, VK_LEFT = 0x25, VK_RIGHT = 0x27, VK_D = 0x44;
    const uint KEYUP = 0x0002;

    static void Tap(byte a, byte b, byte c)
    {
        keybd_event(VK_LWIN, 0, 0, UIntPtr.Zero);
        keybd_event(VK_CONTROL, 0, 0, UIntPtr.Zero);
        if (b != 0) keybd_event(b, 0, 0, UIntPtr.Zero);
        if (c != 0) keybd_event(c, 0, 0, UIntPtr.Zero);
        System.Threading.Thread.Sleep(60);
        if (c != 0) keybd_event(c, 0, KEYUP, UIntPtr.Zero);
        if (b != 0) keybd_event(b, 0, KEYUP, UIntPtr.Zero);
        keybd_event(VK_CONTROL, 0, KEYUP, UIntPtr.Zero);
        keybd_event(VK_LWIN, 0, KEYUP, UIntPtr.Zero);
    }

    // ---- window ----
    [DllImport("user32.dll")] static extern bool EnumWindows(EnumProc cb, IntPtr l);
    delegate bool EnumProc(IntPtr h, IntPtr l);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetWindowTextW(IntPtr h, StringBuilder sb, int n);
    [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr h);
    [DllImport("user32.dll")] static extern bool SetWindowPos(IntPtr h, IntPtr after, int x, int y, int cx, int cy, uint f);
    [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr h, out RECT r);
    [StructLayout(LayoutKind.Sequential)] struct RECT { public int L, T, R, B; }

    // ---- IVirtualDesktopManager (documented) ----
    [ComImport, Guid("A5CD92FF-29BE-454C-8D04-D82879FB3F1B"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IVDM
    {
        [PreserveSig] int IsWindowOnCurrentVirtualDesktop(IntPtr h, out int onCurrent);
        [PreserveSig] int GetWindowDesktopId(IntPtr h, out Guid id);
        [PreserveSig] int MoveWindowToDesktop(IntPtr h, ref Guid id);
    }

    static IVDM Vdm()
    {
        Type t = Type.GetTypeFromCLSID(new Guid("AA509086-5CA9-4C25-8F95-589D3C07B48A"));
        return (IVDM)Activator.CreateInstance(t);
    }

    static string Title(IntPtr h)
    {
        StringBuilder sb = new StringBuilder(512);
        GetWindowTextW(h, sb, 512);
        return sb.ToString();
    }

    static void State(IntPtr h)
    {
        int on = -1;
        Guid g = Guid.Empty;
        try { IVDM v = Vdm(); v.IsWindowOnCurrentVirtualDesktop(h, out on); v.GetWindowDesktopId(h, out g); }
        catch (Exception e) { Console.WriteLine("vdm err " + e.GetType().Name); }
        RECT r; GetWindowRect(h, out r);
        Console.WriteLine("hwnd=" + h.ToInt64() + " onCurrent=" + on + " desktopId=" + g + " rect=" + r.L + "," + r.T + "," + (r.R - r.L) + "x" + (r.B - r.T) + " vis=" + IsWindowVisible(h));
    }

    static void Main(string[] a)
    {
        string cmd = a.Length > 0 ? a[0].ToLowerInvariant() : "state";

        if (cmd == "newdesk") { Tap(VK_LWIN, VK_CONTROL, VK_D); Console.WriteLine("sent win+ctrl+d"); return; }
        if (cmd == "back") { Tap(VK_LWIN, VK_CONTROL, VK_LEFT); Console.WriteLine("sent win+ctrl+left"); return; }
        if (cmd == "fwd") { Tap(VK_LWIN, VK_CONTROL, VK_RIGHT); Console.WriteLine("sent win+ctrl+right"); return; }

        if (cmd == "state")
        {
            if (a.Length > 1) { State((IntPtr)long.Parse(a[1])); return; }
            EnumWindows(delegate(IntPtr h, IntPtr l)
            {
                if (!IsWindowVisible(h)) return true;
                string t = Title(h);
                if (t.Length == 0) return true;
                State(h);
                return true;
            }, IntPtr.Zero);
            return;
        }

        if (cmd == "find")
        {
            string key = a.Length > 1 ? a[1] : "PhotoWall";
            EnumWindows(delegate(IntPtr h, IntPtr l)
            {
                string t = Title(h);
                if (t.IndexOf(key, StringComparison.OrdinalIgnoreCase) >= 0) State(h);
                return true;
            }, IntPtr.Zero);
            return;
        }

        if (cmd == "pos")
        {
            IntPtr h = (IntPtr)long.Parse(a[1]);
            int x = int.Parse(a[2]), y = int.Parse(a[3]), w = int.Parse(a[4]), ht = int.Parse(a[5]);
            Console.WriteLine("pos ok=" + SetWindowPos(h, IntPtr.Zero, x, y, w, ht, 0x0004 | 0x0010 | 0x0040) + " HWND_TOP");
            State(h);
            return;
        }

        if (cmd == "move")
        {
            IntPtr h = (IntPtr)long.Parse(a[1]);
            Guid g = new Guid(a[2]);
            int hr = Vdm().MoveWindowToDesktop(h, ref g);
            Console.WriteLine("move hr=0x" + hr.ToString("X8"));
            State(h);
            return;
        }

        if (cmd == "top")
        {
            IntPtr h = (IntPtr)long.Parse(a[1]);
            Console.WriteLine("top ok=" + SetWindowPos(h, (IntPtr)(-1), 0, 0, 0, 0, 0x0001 | 0x0002));
            return;
        }

        Console.WriteLine("usage: vdesk newdesk|back|fwd|state [hwnd]|find <title>|pos <hwnd> x y w h|top <hwnd>");
    }
}
