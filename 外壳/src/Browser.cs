using System;
using System.Collections.Generic;
using System.IO;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;

namespace AssistBar
{
    internal sealed partial class Bar
    {
        private CoreWebView2Controller controller;
        private CoreWebView2 web;
        private CoreWebView2DevToolsProtocolEventReceiver socketCreated, socketClosed;
        private readonly JavaScriptSerializer json = new JavaScriptSerializer();
        private bool initializing, online, acceptMessages;
        private bool? command;
        private string seatSocket;
        private string lastNavigationError;
        private ulong navigationId;
        private DateTime nextAttempt;

        private async void InitializeBrowser()
        {
            if (closing || initializing) return;
            initializing = true;
            try
            {
                var env = await CoreWebView2Environment.CreateAsync(null, Path.Combine(Program.Folder, "data"));
                if (closing) return;
                var newController = await env.CreateCoreWebView2ControllerAsync(Handle);
                if (closing) { newController.Close(); return; }
                controller = newController;
                controller.IsVisible = false;
                controller.BoundsMode = CoreWebView2BoundsMode.UseRawPixels;
                controller.ShouldDetectMonitorScaleChanges = true;
                controller.Bounds = ClientRectangle;
                controller.AllowExternalDrop = false;
                web = controller.CoreWebView2;
                var settings = web.Settings;
                settings.AreDefaultContextMenusEnabled = false;
                settings.AreDevToolsEnabled = false;
                settings.AreBrowserAcceleratorKeysEnabled = false;
                settings.IsZoomControlEnabled = false;
                settings.IsPinchZoomEnabled = false;
                settings.IsStatusBarEnabled = false;
                settings.IsBuiltInErrorPageEnabled = false;
                settings.IsSwipeNavigationEnabled = false;
                settings.IsWebMessageEnabled = true;
                web.NavigationStarting += NavigationStarting;
                web.AddWebResourceRequestedFilter("*", CoreWebView2WebResourceContext.Document, CoreWebView2WebResourceRequestSourceKinds.All);
                web.WebResourceRequested += (s, e) => {
                    if (!config.IsSeat(e.Request.Uri))
                        e.Response = env.CreateWebResourceResponse(null, 403, "Forbidden", "Content-Length: 0");
                };
                web.ContentLoading += (s, e) => { if (e.NavigationId == navigationId) acceptMessages = !e.IsErrorPage; };
                web.NavigationCompleted += NavigationCompleted;
                web.FrameNavigationStarting += (s, e) => { e.Cancel = true; };
                web.NewWindowRequested += (s, e) => {
                    e.Handled = true;
                    if (e.IsUserInitiated && config.IsSeat(web.Source)) Settings.OpenBrowser(e.Uri);
                };
                web.LaunchingExternalUriScheme += (s, e) => { e.Cancel = true; };
                web.DownloadStarting += (s, e) => { e.Cancel = true; };
                web.WebMessageReceived += MessageReceived;
                web.ProcessFailed += (s, e) => {
                    var kind = e.ProcessFailedKind;
                    Program.Log("网页组件进程异常 " + kind);
                    if (kind == CoreWebView2ProcessFailedKind.BrowserProcessExited || kind == CoreWebView2ProcessFailedKind.RenderProcessExited)
                        BeginInvoke((Action)delegate { if (!closing && Object.ReferenceEquals(web, s)) { CloseBrowser(); InitializeBrowser(); } });
                };
                // The existing page reports ready after its WebSocket hello, but doesn't post a disconnect.
                // Watch only the creation/closure of its seat socket. Never subscribe to traffic payloads.
                socketCreated = web.GetDevToolsProtocolEventReceiver("Network.webSocketCreated");
                socketClosed = web.GetDevToolsProtocolEventReceiver("Network.webSocketClosed");
                socketCreated.DevToolsProtocolEventReceived += SocketCreated;
                socketClosed.DevToolsProtocolEventReceived += SocketClosed;
                await web.CallDevToolsProtocolMethodAsync("Network.enable", "{}");
                if (!closing) Navigate();
            }
            catch (Exception ex)
            {
                if (closing) return;
                Program.Error("网页组件初始化失败", ex);
                Program.Alert("无法初始化 WebView2。请确认常青版运行时可用，并检查程序旁的 data 文件夹是否可写。");
                Close();
            }
            finally { initializing = false; }
        }

        private void SocketCreated(object sender, CoreWebView2DevToolsProtocolEventReceivedEventArgs e)
        {
            if (closing || sender != socketCreated) return;
            var msg = json.Deserialize<Dictionary<string, object>>(e.ParameterObjectAsJson);
            Uri uri;
            if (Uri.TryCreate(Field(msg, "url"), UriKind.Absolute, out uri) &&
                uri.Scheme == (config.Hub.Scheme == "https" ? "wss" : "ws") &&
                uri.Host == config.Hub.Host && uri.Port == config.Hub.Port && uri.AbsolutePath == "/ws/seat-ui")
                seatSocket = Field(msg, "requestId");
        }
        private void SocketClosed(object sender, CoreWebView2DevToolsProtocolEventReceivedEventArgs e)
        {
            if (closing || sender != socketClosed || seatSocket == null) return;
            var msg = json.Deserialize<Dictionary<string, object>>(e.ParameterObjectAsJson);
            if (Field(msg, "requestId") != seatSocket) return;
            seatSocket = null;
            Waiting();
            nextAttempt = DateTime.MinValue;
        }

        private void Waiting()
        {
            if (online) Program.Log("连接中断，等待重连");
            online = false;
            command = null;
            EnableMouseActivation(false);
            if (controller != null) controller.IsVisible = false;
            ApplyWidth(desired);
            Invalidate();
        }
        private void Navigate()
        {
            Waiting();
            acceptMessages = false;
            nextAttempt = DateTime.UtcNow.AddSeconds(20);
            web.Navigate(config.Seat.AbsoluteUri);
        }
        private void Reload() { if (web != null && !initializing) Navigate(); }
        private void ConnectionTick()
        {
            if (closing || web == null || initializing || DateTime.UtcNow < nextAttempt) return;
            if (!online || command.HasValue) Navigate();
        }
        private void NavigationStarting(object sender, CoreWebView2NavigationStartingEventArgs e)
        {
            if (!config.IsSeat(e.Uri)) { e.Cancel = true; return; }
            Waiting();
            navigationId = e.NavigationId;
            acceptMessages = false;
            seatSocket = null;
        }
        private void NavigationCompleted(object sender, CoreWebView2NavigationCompletedEventArgs e)
        {
            if (closing || e.NavigationId != navigationId) return;
            if (!e.IsSuccess || e.HttpStatusCode >= 400)
            {
                string error = e.HttpStatusCode >= 400 ? "HTTP " + e.HttpStatusCode : e.WebErrorStatus.ToString();
                if (error != lastNavigationError) Program.Log("连接未成功，等待重试 " + error);
                lastNavigationError = error;
                acceptMessages = false;
                Waiting();
                // Let the next 2-second tick retry, including refused loopback connections.
                nextAttempt = DateTime.MinValue;
            }
            else if (!online && seatSocket != null) nextAttempt = DateTime.UtcNow.AddSeconds(10);
        }
        private static string Field(Dictionary<string, object> message, string key)
        {
            object value;
            return message != null && message.TryGetValue(key, out value) ? value as string : null;
        }
        private void MessageReceived(object sender, CoreWebView2WebMessageReceivedEventArgs e)
        {
            if (closing || !acceptMessages || !config.IsSeat(e.Source)) return;
            Dictionary<string, object> msg;
            try { msg = json.Deserialize<Dictionary<string, object>>(e.WebMessageAsJson); }
            catch (ArgumentException) { return; }
            catch (InvalidOperationException) { return; }
            switch (Field(msg, "type"))
            {
                case "ready":
                    if (!online)
                    {
                        online = true;
                        lastNavigationError = null;
                        Program.Log("中枢已连接");
                        SendWidth();
                    }
                    break;
                case "collapsed":
                    object raw;
                    if (!online || !msg.TryGetValue("value", out raw) || !(raw is bool)) return;
                    bool value = (bool)raw;
                    bool awaiting = command.HasValue;
                    ApplyWidth(value);
                    if (awaiting && command.Value != value) return; // A local click preceded the pending reply.
                    command = null;
                    if (!awaiting) desired = value;
                    if (value != desired) SendWidth();
                    else if (!controller.IsVisible)
                    {
                        controller.IsVisible = true;
                        EnableMouseActivation(true);
                    }
                    break;
                case "line":
                    if (online && config.auto_expand_on_call && (collapsed || desired) && Field(msg, "state") == "incoming")
                        RequestWidth(false);
                    break;
            }
        }
        private void RequestWidth(bool value)
        {
            desired = value;
            if (!online) ApplyWidth(value);
            else if (!command.HasValue && collapsed != value) SendWidth();
        }
        private void SendWidth()
        {
            command = desired;
            nextAttempt = DateTime.UtcNow.AddSeconds(10);
            web.PostWebMessageAsJson(desired ? "{\"type\":\"set_collapsed\",\"value\":true}" : "{\"type\":\"set_collapsed\",\"value\":false}");
        }
        private void CloseBrowser()
        {
            online = false; acceptMessages = false; command = null; seatSocket = null;
            if (socketCreated != null) socketCreated.DevToolsProtocolEventReceived -= SocketCreated;
            if (socketClosed != null) socketClosed.DevToolsProtocolEventReceived -= SocketClosed;
            socketCreated = socketClosed = null;
            web = null;
            if (controller != null) { controller.Close(); controller = null; }
        }
    }
}
