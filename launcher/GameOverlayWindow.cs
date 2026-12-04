using System;
using System.Diagnostics;
using System.Drawing;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

internal sealed class GameOverlayWindow : Form
{
    private const string Host = "lumine2-overlay.local";
    private const string Page = "https://" + Host + "/index.html?view=game-overlay&locale=";
    private const string ReadyMessage = "Game log overlay ready.";
    private const int Layered = 0x80000, Transparent = 0x20, NoActivate = 0x8000000, ToolWindow = 0x80;
    private const uint ShowWithoutFocus = 0x10 | 0x40 | 0x200;
    private static readonly IntPtr TopmostWindow = new IntPtr(-1);
    private readonly string root, data, page;
    private readonly IntPtr target;
    private readonly WebView2 view = new WebView2 { Dock = DockStyle.Fill, DefaultBackgroundColor = Color.White };
    private readonly System.Windows.Forms.Timer timer = new System.Windows.Forms.Timer { Interval = 75 };
    private volatile bool feedEnded;
    private string pending, pageLocale;
    private bool pageReady;
    private Rectangle? lastBounds;

    internal static void Run(string root, IntPtr target)
    {
        var utf8 = new UTF8Encoding(false);
        Console.SetOut(new StreamWriter(Console.OpenStandardOutput(), utf8) { AutoFlush = true });
        Console.SetError(new StreamWriter(Console.OpenStandardError(), utf8) { AutoFlush = true });
        SetThreadDpiAwarenessContext(new IntPtr(-4)); // per-monitor DPI aware v2
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        using (var window = new GameOverlayWindow(root, target))
            Application.Run(window);
    }

    internal GameOverlayWindow(string root, IntPtr target)
    {
        this.root = root;
        this.target = target;
        data = Environment.GetEnvironmentVariable("LUMINE_DATA") ?? Path.Combine(root, "data");
        DesktopText.UseSavedLocale(data);
        pageLocale = DesktopText.Locale;
        page = Page + pageLocale;
        Text = DesktopText.Get("native.overlayTitle");
        FormBorderStyle = FormBorderStyle.None;
        ShowInTaskbar = false;
        StartPosition = FormStartPosition.Manual;
        Location = new Point(-2400, -1200);
        ClientSize = new Size(650, 296);
        Controls.Add(view);
        timer.Tick += (_, args) => UpdateFrame();
    }

    protected override bool ShowWithoutActivation { get { return true; } }

    protected override CreateParams CreateParams
    {
        get
        {
            var attributes = base.CreateParams;
            attributes.ExStyle |= Layered | Transparent | NoActivate | ToolWindow;
            return attributes;
        }
    }

    protected override void OnHandleCreated(EventArgs args)
    {
        base.OnHandleCreated(args);
        SetLayeredWindowAttributes(Handle, 0, 235, 2);
    }

    protected override async void OnShown(EventArgs args)
    {
        base.OnShown(args);
        // The game client is the pipe owner. Its exit closes the overlay even if
        // the game window still exists.
        if (target != IntPtr.Zero)
        {
            new Thread(ReadFeed) { IsBackground = true }.Start();
            timer.Start();
        }
        try
        {
            // Only the in-process visual check can share the main panel's profile.
            string profile = target == IntPtr.Zero ? "webview2-profile" : "webview2-overlay-profile";
            var environment = await CoreWebView2Environment.CreateAsync(null, Path.Combine(data, profile));
            if (IsDisposed) return;
            await view.EnsureCoreWebView2Async(environment);
            if (IsDisposed) return;
            var core = view.CoreWebView2;
            core.Settings.AreDevToolsEnabled = false;
            core.Settings.AreDefaultContextMenusEnabled = false;
            core.Settings.IsStatusBarEnabled = false;
            core.SetVirtualHostNameToFolderMapping(Host, Path.Combine(root, "panel", "web"),
                CoreWebView2HostResourceAccessKind.Deny);
            core.NavigationStarting += (_, navigation) => navigation.Cancel = navigation.Uri != page;
            core.NewWindowRequested += (_, request) => request.Handled = true;
            core.NavigationCompleted += (_, result) => {
                if (!result.IsSuccess) Fail(DesktopText.Get("native.overlayLoadFailed", result.WebErrorStatus));
            };
            core.WebMessageReceived += (_, message) => {
                if (!pageReady && message.Source == page && message.TryGetWebMessageAsString() == "overlay:ready")
                {
                    pageReady = true;
                    if (target != IntPtr.Zero) Console.WriteLine(ReadyMessage);
                }
            };
            core.Navigate(page);
        }
        catch (Exception error)
        {
            if (!IsDisposed && !Disposing && !feedEnded) Fail(error.Message);
        }
    }

    private void ReadFeed()
    {
        try
        {
            using (var input = new StreamReader(Console.OpenStandardInput(), Encoding.UTF8))
            {
                string line;
                while ((line = input.ReadLine()) != null)
                    if (line.Length <= 128 * 1024)
                        Interlocked.Exchange(ref pending, line);
            }
        }
        catch (IOException error) { Console.Error.WriteLine(error.Message); }
        finally { feedEnded = true; }
    }

    private void UpdateFrame()
    {
        if (feedEnded || !IsWindow(target)) { Close(); return; }
        if (!pageReady) return;

        var next = OverlayBounds();
        if (next != lastBounds)
        {
            if (!next.HasValue) ShowWindow(Handle, 0);
            else
            {
                if (!lastBounds.HasValue) RefreshLanguage();
                Rectangle bounds = next.Value;
                SetWindowPos(Handle, TopmostWindow, bounds.X, bounds.Y, bounds.Width, bounds.Height, ShowWithoutFocus);
            }
            lastBounds = next;
        }
        string newest = Interlocked.Exchange(ref pending, null);
        if (newest != null) view.CoreWebView2.PostWebMessageAsJson(newest);
    }

    private void RefreshLanguage()
    {
        // The user can change language while the overlay is hidden behind the control panel.
        DesktopText.UseSavedLocale(data);
        if (pageLocale == DesktopText.Locale) return;
        pageLocale = DesktopText.Locale;
        Text = DesktopText.Get("native.overlayTitle");
        view.CoreWebView2.PostWebMessageAsJson(new JavaScriptSerializer().Serialize(new {
            channel = "locale", locale = pageLocale,
        }));
    }

    private Rectangle? OverlayBounds()
    {
        NativeRect viewport;
        var origin = new NativePoint();
        if (GetForegroundWindow() != target || !GetClientRect(target, out viewport) || !ClientToScreen(target, ref origin))
            return null;
        int dpi = Math.Max(96, (int)GetDpiForWindow(target));
        int width = viewport.Right - viewport.Left, height = viewport.Bottom - viewport.Top;
        if (width < 240 * dpi / 96 || height < 200 * dpi / 96) return null;
        int inset = 12 * dpi / 96;
        int overlayHeight = Math.Min(296 * dpi / 96, height - 2 * inset);
        return new Rectangle(origin.X + inset, origin.Y + height - inset - overlayHeight,
            Math.Min(650 * dpi / 96, width - 2 * inset), overlayHeight);
    }

    private void Fail(string message)
    {
        Console.Error.WriteLine(DesktopText.Get("native.overlayError", message));
        Environment.ExitCode = 1;
        Close();
    }

    internal static async Task VerifyAsync(string root, string verification, IntPtr panel)
    {
        await VerifyStandaloneAsync(root, panel);
        using (var overlay = new GameOverlayWindow(root, IntPtr.Zero))
        {
            overlay.Show();
            int flags = GetWindowLong(overlay.Handle, -20);
            int required = Layered | Transparent | NoActivate | ToolWindow;
            if ((flags & required) != required)
                throw new InvalidOperationException("游戏浮窗未保留鼠标穿透和不抢焦点样式。");
            await overlay.WaitFor(
                "document.querySelectorAll('.game-overlay .tag').length === 2 && " +
                "document.querySelectorAll('.game-overlay .empty-state').length === 2");
            await overlay.CaptureOverlayFrame(verification, "-overlay-empty");

            var serializer = new JavaScriptSerializer();
            overlay.view.CoreWebView2.PostWebMessageAsJson(serializer.Serialize(new {
                thoughts = new[] { "#1  向前移动至测试标记。" },
                logs = new[] { "打包后的实时日志" },
            }));
            await overlay.WaitFor("document.querySelector('.game-overlay')?.innerText.includes('打包后的实时日志') === true && " +
                                  "document.querySelectorAll('.overlay-lines p').length === 2");
            await overlay.CaptureOverlayFrame(verification, "-overlay-feed");

            overlay.ClientSize = new Size(400, 296);
            string paragraph = new string('路', 160);
            overlay.view.CoreWebView2.PostWebMessageAsJson(serializer.Serialize(new {
                thoughts = new[] { "#2  " + paragraph, "#1  上一条推理" },
                logs = new[] { "长日志 " + paragraph, "上一条日志", "第三条日志" },
            }));
            await overlay.WaitFor("document.querySelectorAll('.overlay-lines p').length === 5 && " +
                "window.innerWidth <= 400 && Array.from(document.querySelectorAll('.overlay-feed')).every(x => x.scrollWidth <= x.clientWidth)");
            await overlay.CaptureOverlayFrame(verification, "-overlay-long");
            overlay.Close();
        }
    }

    private static async Task VerifyStandaloneAsync(string root, IntPtr panel)
    {
        var start = new ProcessStartInfo(Path.Combine(root, "Lumine2.exe"),
            "--game-overlay " + panel.ToInt64().ToString(CultureInfo.InvariantCulture))
        {
            WorkingDirectory = root, UseShellExecute = false, CreateNoWindow = true,
            RedirectStandardInput = true, RedirectStandardOutput = true, RedirectStandardError = true,
            StandardOutputEncoding = Encoding.UTF8, StandardErrorEncoding = Encoding.UTF8,
        };
        using (var process = Process.Start(start))
        {
            if (process == null) throw new InvalidOperationException("无法启动独立游戏浮窗。");
            Task<string> ready = process.StandardOutput.ReadLineAsync();
            Task<string> error = process.StandardError.ReadToEndAsync();
            try
            {
                if (await Task.WhenAny(ready, Task.Delay(12000)) != ready || await ready != ReadyMessage)
                    throw new InvalidOperationException("独立游戏浮窗未就绪。" + (process.HasExited ? await error : ""));
                process.StandardInput.Close();
                if (!await Task.Run(() => process.WaitForExit(5000)) || process.ExitCode != 0)
                    throw new InvalidOperationException("关闭日志管道后，独立游戏浮窗未正常退出。");
            }
            finally
            {
                if (!process.HasExited)
                {
                    process.Kill();
                    process.WaitForExit(2000);
                }
            }
        }
    }

    private async Task WaitFor(string condition)
    {
        for (int n = 0; n < 40 && !IsDisposed; n++)
        {
            if (pageReady && await view.CoreWebView2.ExecuteScriptAsync(condition) == "true") return;
            await Task.Delay(100);
        }
        throw new InvalidOperationException("游戏浮窗验收未达到预期状态：" + condition);
    }

    private async Task CaptureOverlayFrame(string verification, string suffix)
    {
        await Task.Delay(320);
        string output = Path.Combine(Path.GetDirectoryName(verification),
            Path.GetFileNameWithoutExtension(verification) + suffix + ".png");
        using (var stream = File.Create(output))
            await view.CoreWebView2.CapturePreviewAsync(CoreWebView2CapturePreviewImageFormat.Png, stream);
    }

    protected override void OnFormClosed(FormClosedEventArgs args)
    {
        timer.Dispose();
        view.Dispose();
        base.OnFormClosed(args);
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct NativePoint { public int X, Y; }

    [StructLayout(LayoutKind.Sequential)]
    private struct NativeRect { public int Left, Top, Right, Bottom; }

    [DllImport("user32.dll")] private static extern bool IsWindow(IntPtr window);
    [DllImport("user32.dll", EntryPoint = "GetWindowLongW")] private static extern int GetWindowLong(IntPtr window, int index);
    [DllImport("user32.dll")] private static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] private static extern bool GetClientRect(IntPtr window, out NativeRect bounds);
    [DllImport("user32.dll")] private static extern bool ClientToScreen(IntPtr window, ref NativePoint point);
    [DllImport("user32.dll")] private static extern uint GetDpiForWindow(IntPtr window);
    [DllImport("user32.dll")] private static extern IntPtr SetThreadDpiAwarenessContext(IntPtr context);
    [DllImport("user32.dll")] private static extern bool ShowWindow(IntPtr window, int command);
    [DllImport("user32.dll")] private static extern bool SetLayeredWindowAttributes(IntPtr window, uint key, byte alpha, uint flags);
    [DllImport("user32.dll")] private static extern bool SetWindowPos(IntPtr window, IntPtr after, int x, int y, int width, int height, uint flags);
}
