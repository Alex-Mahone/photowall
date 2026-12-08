// 隐藏桌面工具：在一个独立的 Win32 桌面（CreateDesktop）里跑窗口程序，
// 再用 PrintWindow 直接抓那个桌面的窗口位图 —— 全程不碰用户当前屏幕。
// 用法：
//   desk.exe run  <desktop> <exe> [args...]
//   desk.exe list <desktop>
//   desk.exe shot <desktop> <titleContains> <out.png>
using System;
using System.Collections.Generic;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;

static class Desk
{
    const uint GENERIC_ALL = 0x10000000;
    const uint DESKTOP_ENUMERATE = 0x0040;
    const uint DESKTOP_READOBJECTS = 0x0001;
    const int PW_RENDERFULLCONTENT = 2;

    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern IntPtr CreateDesktopW(string name, IntPtr dev, IntPtr dm, int flags, uint access, IntPtr sa);

    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern IntPtr OpenDesktopW(string name, int flags, bool inherit, uint access);

    [DllImport("user32.dll", SetLastError = true)]
    static extern bool CloseDesktop(IntPtr h);

    [DllImport("user32.dll", SetLastError = true)]
    static extern bool EnumDesktopWindows(IntPtr hDesk, EnumProc cb, IntPtr lp);

    delegate bool EnumProc(IntPtr hwnd, IntPtr lParam);

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    static extern int GetWindowTextW(IntPtr h, StringBuilder s, int n);

    [DllImport("user32.dll")]
    static extern bool IsWindowVisible(IntPtr h);

    [DllImport("user32.dll")]
    static extern bool GetWindowRect(IntPtr h, out RECT r);

    [DllImport("user32.dll")]
    static extern bool PrintWindow(IntPtr h, IntPtr hdc, uint flags);

    [DllImport("user32.dll")]
    static extern IntPtr GetWindowDC(IntPtr h);

    [DllImport("gdi32.dll")]
    static extern int ReleaseDC(IntPtr h, IntPtr dc);

    [StructLayout(LayoutKind.Sequential)]
    public struct RECT { public int left, top, right, bottom; }

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    public struct STARTUPINFO
    {
        public int cb;
        public string lpReserved; public string lpDesktop; public string lpTitle;
        public int dwX, dwY, dwXSize, dwYSize, dwXCountChars, dwYCountChars, dwFillAttribute, dwFlags;
        public short wShowWindow, cbReserved2;
        public IntPtr lpReserved2, hStdInput, hStdOutput, hStdError;
    }

    [StructLayout(LayoutKind.Sequential)]
    public struct PROCESS_INFORMATION
    {
        public IntPtr hProcess, hThread;
        public int dwProcessId, dwThreadId;
    }

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool CreateProcessW(string app, StringBuilder cmd, IntPtr pa, IntPtr ta,
        bool inherit, uint flags, IntPtr env, string cwd, ref STARTUPINFO si, out PROCESS_INFORMATION pi);

    [DllImport("kernel32.dll")]
    static extern bool CloseHandle(IntPtr h);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool SetHandleInformation(IntPtr h, uint mask, uint flags);

    [DllImport("kernel32.dll")]
    static extern uint WaitForSingleObject(IntPtr h, uint ms);

    [DllImport("kernel32.dll")]
    static extern bool GetExitCodeProcess(IntPtr h, out uint code);

    static IntPtr EnsureDesktop(string name)
    {
        IntPtr d = OpenDesktopW(name, 0, false, DESKTOP_ENUMERATE | DESKTOP_READOBJECTS);
        if (d != IntPtr.Zero) return d;
        d = CreateDesktopW(name, IntPtr.Zero, IntPtr.Zero, 0, GENERIC_ALL, IntPtr.Zero);
        if (d == IntPtr.Zero)
            Console.WriteLine("CreateDesktop failed err=" + Marshal.GetLastWin32Error());
        return d;
    }

    static int Main(string[] a)
    {
        if (a.Length < 2) { Console.WriteLine("usage: desk run|list|shot ..."); return 2; }
        string mode = a[0], deskName = a[1];
        IntPtr hd = EnsureDesktop(deskName);
        if (hd == IntPtr.Zero) return 3;

        if (mode == "run")
        {
            // run <desk> <outfile|-> <exe> [args...]
            if (a.Length < 4) return 2;
            string outFile = a[2];
            string exe = a[3];
            var sb = new StringBuilder();
            for (int i = 4; i < a.Length; i++) sb.Append((i > 4 ? " " : "") + "\"" + a[i] + "\"");
            var si = new STARTUPINFO();
            si.cb = Marshal.SizeOf(typeof(STARTUPINFO));
            si.lpDesktop = deskName;           // 关键：把新进程放到这个隐藏桌面上

            FileStream fs = null;
            if (outFile != "-")
            {
                fs = new FileStream(outFile, FileMode.Create, FileAccess.Write, FileShare.ReadWrite);
                IntPtr hh = fs.SafeFileHandle.DangerousGetHandle();
                SetHandleInformation(hh, 1 /*HANDLE_FLAG_INHERIT*/, 1);
                si.dwFlags = 0x00000100;       // STARTF_USESTDHANDLES
                si.hStdOutput = hh;
                si.hStdError = hh;
                si.hStdInput = IntPtr.Zero;
            }

            PROCESS_INFORMATION pi;
            bool ok = CreateProcessW(exe, sb, IntPtr.Zero, IntPtr.Zero, fs != null, 0, IntPtr.Zero, null, ref si, out pi);
            if (!ok) { Console.WriteLine("CreateProcess failed err=" + Marshal.GetLastWin32Error()); return 4; }
            uint wr2 = WaitForSingleObject(pi.hProcess, 4000);
            if (wr2 == 0)
            {
                uint code; GetExitCodeProcess(pi.hProcess, out code);
                Console.WriteLine("pid=" + pi.dwProcessId + " exited code=" + code);
            }
            else Console.WriteLine("pid=" + pi.dwProcessId + " running");
            CloseHandle(pi.hThread); CloseHandle(pi.hProcess);
            if (fs != null) fs.Dispose();
            return 0;
        }

        if (mode == "list")
        {
            var found = new List<string>();
            EnumDesktopWindows(hd, delegate (IntPtr h, IntPtr l)
            {
                var t = new StringBuilder(512); GetWindowTextW(h, t, 512);
                if (t.Length > 0 && IsWindowVisible(h))
                {
                    RECT r; GetWindowRect(h, out r);
                    found.Add(h + " | " + (r.right - r.left) + "x" + (r.bottom - r.top) + " | " + t);
                }
                return true;
            }, IntPtr.Zero);
            foreach (var s in found) Console.WriteLine(s);
            return 0;
        }

        if (mode == "shot")
        {
            if (a.Length < 4) return 2;
            string want = a[2], outPath = a[3];
            IntPtr target = IntPtr.Zero; int bestArea = 0;
            EnumDesktopWindows(hd, delegate (IntPtr h, IntPtr l)
            {
                var t = new StringBuilder(512); GetWindowTextW(h, t, 512);
                if (!IsWindowVisible(h)) return true;
                if (t.ToString().IndexOf(want, StringComparison.OrdinalIgnoreCase) < 0) return true;
                RECT r; GetWindowRect(h, out r);
                int area = (r.right - r.left) * (r.bottom - r.top);
                if (area > bestArea) { bestArea = area; target = h; }
                return true;
            }, IntPtr.Zero);
            if (target == IntPtr.Zero) { Console.WriteLine("no window"); return 5; }

            RECT wr; GetWindowRect(target, out wr);
            int w = wr.right - wr.left, h2 = wr.bottom - wr.top;
            if (w <= 0 || h2 <= 0) { Console.WriteLine("bad rect"); return 6; }
            using (var bmp = new Bitmap(w, h2))
            using (var g = Graphics.FromImage(bmp))
            {
                IntPtr hdc = g.GetHdc();
                bool ok = PrintWindow(target, hdc, PW_RENDERFULLCONTENT);
                g.ReleaseHdc(hdc);
                if (!ok) PrintWindow(target, hdc, 0);
                bmp.Save(outPath, ImageFormat.Png);
            }
            Console.WriteLine("saved " + outPath + " " + w + "x" + h2 + " hwnd=" + target);
            return 0;
        }

        Console.WriteLine("unknown mode " + mode);
        return 2;
    }
}
