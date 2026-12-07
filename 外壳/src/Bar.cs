using System;
using System.Drawing;
using System.IO;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows.Forms;

namespace AssistBar
{
    internal sealed partial class Bar : Form
    {
        private readonly Settings config;
        private readonly EventWaitHandle expandEvent;
        private RegisteredWaitHandle expandWatcher;
        private readonly System.Windows.Forms.Timer retry = new System.Windows.Forms.Timer { Interval = 2000 };
        private readonly System.Windows.Forms.Timer fullscreenCheck = new System.Windows.Forms.Timer { Interval = 400 };
        private readonly ContextMenuStrip menu = new ContextMenuStrip();
        private readonly NotifyIcon tray;
        private readonly Icon appIcon;
        private readonly ToolStripMenuItem sizeItem;
        private DesktopDock dock;
        private bool collapsed, desired, layoutPosted, closing;

        internal Bar(Settings settings, EventWaitHandle expand)
        {
            config = settings; expandEvent = expand;
            collapsed = desired = config.start_collapsed;
            Text = "坐席辅助栏";
            AutoScaleMode = AutoScaleMode.None;
            FormBorderStyle = FormBorderStyle.None;
            ShowInTaskbar = false;
            StartPosition = FormStartPosition.Manual;
            DoubleBuffered = true;
            BackColor = Color.FromArgb(246, 248, 251);
            appIcon = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
            Icon = appIcon;
            sizeItem = new ToolStripMenuItem();
            sizeItem.Click += delegate { RequestWidth(!desired); };
            menu.Opening += delegate { sizeItem.Text = desired ? "展开" : "收起"; };
            menu.Items.Add(sizeItem);
            menu.Items.Add("重新加载", null, delegate { Reload(); });
            menu.Items.Add("打开管理页", null, delegate { Settings.OpenBrowser(new Uri(config.Hub, "admin").AbsoluteUri); });
            menu.Items.Add(new ToolStripSeparator());
            menu.Items.Add("退出", null, delegate { Close(); });
            tray = new NotifyIcon { Text = "坐席辅助栏", Icon = appIcon, ContextMenuStrip = menu };
            tray.DoubleClick += delegate { RequestWidth(false); };
            retry.Tick += delegate {
                if (!dock.Registered) dock.Place(collapsed);
                ConnectionTick();
            };
        }

        protected override bool ShowWithoutActivation { get { return true; } }
        [DllImport("user32.dll", EntryPoint="GetWindowLongW")] private static extern int GetWindowLong(IntPtr window, int index);
        [DllImport("user32.dll", EntryPoint="SetWindowLongW")] private static extern int SetWindowLong(IntPtr window, int index, int value);
        private void EnableMouseActivation(bool enabled)
        {
            // Suppress activation during browser creation, navigation and reveal. Once visible, let
            // the embedded browser's child HWND handle ordinary clicks, keyboard focus and the IME.
            const int noActivate = 0x08000000;
            int style = GetWindowLong(Handle, -20);
            int next = enabled ? style & ~noActivate : style | noActivate;
            if (next != style) SetWindowLong(Handle, -20, next);
        }
        protected override CreateParams CreateParams
        {
            get { var cp = base.CreateParams; cp.ExStyle |= 0x08000080; return cp; } // WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
        }

        protected override void OnLoad(EventArgs e)
        {
            base.OnLoad(e);
            dock = new DesktopDock(Handle, config);
            dock.Place(collapsed);
            tray.Visible = true;
            expandWatcher = ThreadPool.RegisterWaitForSingleObject(expandEvent, delegate {
                try { BeginInvoke((Action)delegate { if (!closing) RequestWidth(false); }); }
                catch (InvalidOperationException) { }
            }, null, Timeout.Infinite, false);
            retry.Start();
            fullscreenCheck.Tick += delegate { dock.CheckForeground(); };
            fullscreenCheck.Start();
            InitializeBrowser();
        }

        protected override void OnPaint(PaintEventArgs e)
        {
            base.OnPaint(e);
            float scale = (dock == null ? 96 : dock.Dpi) / 96f;
            var g = e.Graphics;
            float width = ClientSize.Width / scale, height = ClientSize.Height / scale;
            bool narrow = width < 180;
            float mid = height * 0.44f;
            g.DrawIcon(appIcon, Rectangle.Round(new RectangleF((width / 2 - 18) * scale,
                (mid - 42) * scale, 36 * scale, 36 * scale)));
            g.ScaleTransform(scale, scale);
            // GDI+ text follows the logical coordinate transform at every monitor scale.
            using (var title = new Font("Microsoft YaHei UI", narrow ? 13 : 19, FontStyle.Bold, GraphicsUnit.Pixel))
            using (var note = new Font("Microsoft YaHei UI", 13, GraphicsUnit.Pixel))
            using (var ink = new SolidBrush(Color.FromArgb(33, 52, 76)))
            using (var muted = new SolidBrush(Color.FromArgb(78, 97, 119)))
            using (var format = new StringFormat { Alignment = StringAlignment.Center, LineAlignment = StringAlignment.Center })
            {
                g.DrawString(narrow ? "正在连接\n中枢 …" : "正在连接中枢 …", title, ink,
                    new RectangleF(0, mid, width, narrow ? 52 : 36), format);
                if (!narrow) g.DrawString("连接成功后会自动打开坐席侧边栏", note, muted,
                    new RectangleF(0, mid + 38, width, 27), format);
            }
        }

        private void ApplyWidth(bool value)
        {
            if (collapsed == value) return;
            collapsed = value;
            dock.Place(collapsed);
            Invalidate();
        }
        private void ScheduleLayout()
        {
            if (layoutPosted || closing || dock == null) return;
            layoutPosted = true;
            BeginInvoke((Action)delegate {
                layoutPosted = false;
                if (!closing) { dock.Place(collapsed); Invalidate(); }
            });
        }
        protected override void WndProc(ref Message m)
        {
            if (!closing && dock != null)
            {
                if (m.Msg == DesktopDock.Callback)
                {
                    switch (m.WParam.ToInt32())
                    {
                        case 0: case 1: ScheduleLayout(); break; // ABN_STATECHANGE / POSCHANGED
                        case 2: dock.SetFullscreen(m.LParam != IntPtr.Zero); break;
                    }
                    return;
                }
                if (m.Msg == DesktopDock.TaskbarCreated) { dock.ShellRestarted(); ScheduleLayout(); }
                switch (m.Msg)
                {
                    case 0x007e: case 0x001a: case 0x02e0: ScheduleLayout(); break; // display / settings / DPI
                    case 0x0006: dock.Notify(true); break; // WM_ACTIVATE
                    case 0x0047: dock.Notify(false); break; // WM_WINDOWPOSCHANGED
                }
            }
            base.WndProc(ref m);
        }
        protected override void OnResize(EventArgs e)
        {
            base.OnResize(e);
            if (controller != null && !closing) controller.Bounds = ClientRectangle;
            Invalidate();
        }
        protected override void OnLocationChanged(EventArgs e)
        {
            base.OnLocationChanged(e);
            if (controller != null && !closing) controller.NotifyParentWindowPositionChanged();
        }
        protected override void OnFormClosing(FormClosingEventArgs e)
        {
            base.OnFormClosing(e);
            if (!e.Cancel) CleanUp();
        }
        private void CleanUp()
        {
            if (closing) return;
            closing = true;
            retry.Dispose();
            fullscreenCheck.Dispose();
            if (expandWatcher != null) expandWatcher.Unregister(null);
            if (dock != null) dock.Remove();
            tray.Visible = false;
            tray.Dispose(); menu.Dispose();
            CloseBrowser();
            Program.Log("退出");
        }
        protected override void Dispose(bool disposing)
        {
            if (disposing) CleanUp();
            base.Dispose(disposing);
            if (disposing && appIcon != null) appIcon.Dispose();
        }
    }
}
