using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;

namespace AssistBar
{
    internal static class Program
    {
        internal static readonly string Folder = AppDomain.CurrentDomain.BaseDirectory;

        [STAThread]
        private static void Main()
        {
            bool first;
            using (var expand = new EventWaitHandle(false, EventResetMode.AutoReset, @"Local\AssistBar.Seat.Expand"))
            using (var mutex = new Mutex(false, @"Local\AssistBar.Seat.Instance", out first))
            {
                if (!first) { expand.Set(); return; }
                Application.EnableVisualStyles();
                Application.SetCompatibleTextRenderingDefault(false);
                try
                {
                    Log("启动");
                    var config = Settings.Load();
                    CoreWebView2Environment.SetLoaderDllFolderPath(Folder);
                    var version = CoreWebView2Environment.GetAvailableBrowserVersionString();
                    if (String.IsNullOrEmpty(version)) throw new WebView2RuntimeNotFoundException();
                    Log("WebView2 " + version);
                    using (var form = new Bar(config, expand)) Application.Run(form);
                }
                catch (WebView2RuntimeNotFoundException)
                {
                    Alert("找不到 Microsoft Edge WebView2 常青版运行时。请联系管理员安装后，再打开坐席辅助栏。");
                }
                catch (Exception ex)
                {
                    Error("启动失败", ex);
                    var message = ex is InvalidDataException ? ex.Message : "请检查程序文件是否齐全，当前文件夹是否可写。";
                    Alert("坐席辅助栏启动失败。" + Environment.NewLine + message);
                }
            }
        }

        internal static void Alert(string message)
        {
            Log("提示 " + message);
            MessageBox.Show(message, "坐席辅助栏", MessageBoxButtons.OK, MessageBoxIcon.Warning);
        }

        internal static void Error(string operation, Exception ex)
        {
            // Exception messages from the browser may contain addresses or page data.
            Log(operation + " " + ex.GetType().Name + " 0x" + ex.HResult.ToString("X8"));
        }

        internal static void Log(string message)
        {
            try { File.AppendAllText(Path.Combine(Folder, "assistbar.log"),
                    DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss.fff") + " " + message + Environment.NewLine, Encoding.UTF8); }
            catch (IOException) { }
            catch (UnauthorizedAccessException) { }
        }
    }

    internal sealed class Settings
    {
        public string hub_url { get; set; }
        public string seat_id { get; set; }
        public string edge { get; set; }
        public int width { get; set; }
        public int collapsed_width { get; set; }
        public bool auto_expand_on_call { get; set; }
        public bool start_collapsed { get; set; }

        public Settings()
        {
            hub_url = "http://127.0.0.1:8787"; seat_id = "A-01"; edge = "right";
            width = 420; collapsed_width = 78; auto_expand_on_call = true;
        }

        internal Uri Hub { get; private set; }
        internal Uri Seat { get; private set; }
        internal static Settings Load()
        {
            var file = Path.Combine(Program.Folder, "assistbar.json");
            Settings s;
            try { s = File.Exists(file) ? new JavaScriptSerializer().Deserialize<Settings>(File.ReadAllText(file)) : new Settings(); }
            catch (ArgumentException) { throw new InvalidDataException("请检查 assistbar.json 的 JSON 格式和字段类型。"); }
            catch (InvalidOperationException) { throw new InvalidDataException("请检查 assistbar.json 的字段类型。"); }
            Uri uri;
            if (s == null || !TryWebAddress(s.hub_url, out uri) || uri.Query.Length != 0 || uri.Fragment.Length != 0)
                throw new InvalidDataException("assistbar.json 的 hub_url 需要填写中枢的 HTTP 或 HTTPS 地址。");
            if ((s.edge != "left" && s.edge != "right") || s.collapsed_width < 1 || s.width <= s.collapsed_width ||
                s.width > 32767 || String.IsNullOrWhiteSpace(s.seat_id))
                throw new InvalidDataException("请检查 assistbar.json 的 edge、width、collapsed_width 和 seat_id。");
            s.Hub = new Uri(uri.AbsoluteUri.TrimEnd('/') + "/");
            s.Seat = new Uri(s.Hub, "seat?shell=1&seat=" + Uri.EscapeDataString(s.seat_id));
            return s;
        }

        internal static bool TryWebAddress(string text, out Uri uri)
        {
            return Uri.TryCreate(text, UriKind.Absolute, out uri) &&
                (uri.Scheme == Uri.UriSchemeHttp || uri.Scheme == Uri.UriSchemeHttps) && uri.UserInfo.Length == 0;
        }

        internal bool IsSeat(string address)
        {
            Uri uri;
            return TryWebAddress(address, out uri) && uri.GetLeftPart(UriPartial.Query) == Seat.GetLeftPart(UriPartial.Query);
        }

        internal static void OpenBrowser(string address)
        {
            Uri uri;
            if (!TryWebAddress(address, out uri)) return;
            try { using (Process.Start(new ProcessStartInfo(uri.AbsoluteUri) { UseShellExecute = true })) { } }
            catch (Exception ex) { Program.Error("打开默认浏览器失败", ex); }
        }
    }
}
