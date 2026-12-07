using System;
using System.Drawing;
using System.Runtime.InteropServices;
using System.Text;

namespace AssistBar
{
    // All rectangles passed to the shell are physical screen coordinates.
    internal sealed class DesktopDock
    {
        internal const int Callback = 0x8000 + 61;
        internal static readonly int TaskbarCreated = RegisterWindowMessage("TaskbarCreated");
        private const int ABM_NEW = 0, ABM_REMOVE = 1, ABM_QUERYPOS = 2, ABM_SETPOS = 3,
            ABM_ACTIVATE = 6, ABM_WINDOWPOSCHANGED = 9;
        private const int SWP_NOSIZE = 1, SWP_NOMOVE = 2, SWP_NOZORDER = 4, SWP_NOACTIVATE = 16;
        private readonly IntPtr window;
        private readonly Settings config;
        private Rectangle last;
        private bool positioning, shellFullscreen, foregroundFullscreen, lowered;
        internal bool Registered { get; private set; }
        internal int Dpi { get; private set; }

        [StructLayout(LayoutKind.Sequential)]
        private struct Rect { public int Left, Top, Right, Bottom; }
        [StructLayout(LayoutKind.Sequential)]
        private struct AppBarData
        {
            public int Size; public IntPtr Window; public int Callback, Edge; public Rect Bounds; public IntPtr Param;
        }
        [StructLayout(LayoutKind.Sequential)]
        private struct MonitorInfo { public int Size; public Rect Monitor, Work; public int Flags; }
        [DllImport("shell32.dll")] private static extern UIntPtr SHAppBarMessage(int message, ref AppBarData data);
        [DllImport("user32.dll")] private static extern IntPtr MonitorFromPoint(Point point, int flags);
        [DllImport("user32.dll", CharSet=CharSet.Unicode)] private static extern bool GetMonitorInfo(IntPtr monitor, ref MonitorInfo info);
        [DllImport("shcore.dll")] private static extern int GetDpiForMonitor(IntPtr monitor, int kind, out uint x, out uint y);
        [DllImport("user32.dll", SetLastError=true)] private static extern bool SetWindowPos(IntPtr window, IntPtr after, int x, int y, int w, int h, int flags);
        [DllImport("user32.dll", CharSet=CharSet.Unicode)] private static extern int RegisterWindowMessage(string name);
        [DllImport("user32.dll")] private static extern bool GetWindowRect(IntPtr window, out Rect rect);
        [DllImport("user32.dll")] private static extern IntPtr GetForegroundWindow();
        [DllImport("user32.dll", CharSet=CharSet.Unicode)] private static extern int GetClassName(IntPtr window, StringBuilder name, int size);

        internal DesktopDock(IntPtr handle, Settings settings) { window = handle; config = settings; Dpi = 96; }
        private AppBarData Data() { return new AppBarData { Size = Marshal.SizeOf(typeof(AppBarData)), Window = window }; }

        internal void ShellRestarted() { Registered = false; last = Rectangle.Empty; shellFullscreen = false; }

        internal void Place(bool collapsed)
        {
            if (positioning) return;
            positioning = true;
            try
            {
                var data = Data();
                if (!Registered)
                {
                    data.Callback = Callback;
                    Registered = !SHAppBarMessage(ABM_NEW, ref data).Equals(UIntPtr.Zero);
                    if (Registered) { last = Rectangle.Empty; UpdateZOrder(true); }
                }
                var monitor = MonitorFromPoint(Point.Empty, 1);
                var info = new MonitorInfo { Size = Marshal.SizeOf(typeof(MonitorInfo)) };
                if (!GetMonitorInfo(monitor, ref info)) return;
                uint dpi, y;
                Dpi = GetDpiForMonitor(monitor, 0, out dpi, out y) == 0 ? (int)dpi : 96;
                int logical = collapsed ? config.collapsed_width : config.width;
                int pixels = Math.Min((logical * Dpi + 48) / 96, info.Monitor.Right - info.Monitor.Left);
                bool left = config.edge == "left";
                data.Edge = left ? 0 : 2;
                data.Bounds = info.Monitor;
                data.Bounds.Top = info.Work.Top;
                data.Bounds.Bottom = info.Work.Bottom;
                if (left) data.Bounds.Right = data.Bounds.Left + pixels;
                else data.Bounds.Left = data.Bounds.Right - pixels;
                if (Registered) SHAppBarMessage(ABM_QUERYPOS, ref data);
                if (left) data.Bounds.Right = data.Bounds.Left + pixels;
                else data.Bounds.Left = data.Bounds.Right - pixels;
                var rect = ToRectangle(data.Bounds);
                // SETPOS can broadcast POSCHANGED back to us. Re-commit only when geometry changes.
                if (Registered && rect != last)
                {
                    SHAppBarMessage(ABM_SETPOS, ref data);
                    rect = ToRectangle(data.Bounds);
                }
                Rect current;
                if (!GetWindowRect(window, out current) || ToRectangle(current) != rect)
                    SetWindowPos(window, IntPtr.Zero, rect.X, rect.Y, rect.Width, rect.Height, SWP_NOACTIVATE | SWP_NOZORDER);
                if (rect != last)
                    Program.Log(String.Format("占位 {0} {1} DIP / {2} px，DPI {3}，区域 {4},{5}–{6},{7}，已登记 {8}",
                        config.edge, logical, rect.Width, Dpi, rect.Left, rect.Top, rect.Right, rect.Bottom, Registered));
                last = rect;
            }
            finally { positioning = false; }
        }

        private static Rectangle ToRectangle(Rect r) { return Rectangle.FromLTRB(r.Left, r.Top, r.Right, r.Bottom); }

        internal void SetFullscreen(bool active)
        {
            shellFullscreen = active;
            CheckForeground();
        }
        internal void CheckForeground()
        {
            // Borderless presentation windows can cover the monitor without a shell notification.
            IntPtr foreground = GetForegroundWindow();
            Rect bounds;
            var info = new MonitorInfo { Size = Marshal.SizeOf(typeof(MonitorInfo)) };
            foregroundFullscreen = foreground != IntPtr.Zero && foreground != window &&
                GetWindowRect(foreground, out bounds) && GetMonitorInfo(MonitorFromPoint(Point.Empty, 1), ref info) &&
                bounds.Left <= info.Monitor.Left && bounds.Top <= info.Monitor.Top &&
                bounds.Right >= info.Monitor.Right && bounds.Bottom >= info.Monitor.Bottom;
            if (foregroundFullscreen)
            {
                var name = new StringBuilder(64);
                GetClassName(foreground, name, name.Capacity);
                string type = name.ToString();
                foregroundFullscreen = type != "Progman" && type != "WorkerW" && type != "Shell_TrayWnd";
            }
            UpdateZOrder(false);
        }
        private void UpdateZOrder(bool force)
        {
            bool active = shellFullscreen || foregroundFullscreen;
            if (!force && active == lowered) return;
            lowered = active;
            // HWND_BOTTOM while a fullscreen application is active, HWND_TOPMOST otherwise.
            SetWindowPos(window, new IntPtr(active ? 1 : -1), 0, 0, 0, 0, SWP_NOACTIVATE | SWP_NOMOVE | SWP_NOSIZE);
        }
        internal void Notify(bool activation)
        {
            if (!Registered) return;
            var data = Data();
            SHAppBarMessage(activation ? ABM_ACTIVATE : ABM_WINDOWPOSCHANGED, ref data);
        }
        internal void Remove()
        {
            if (!Registered) return;
            Registered = false;
            var data = Data();
            SHAppBarMessage(ABM_REMOVE, ref data);
            Program.Log("占位已释放");
        }
    }
}
