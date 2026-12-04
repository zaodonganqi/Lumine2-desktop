using System;
using System.ComponentModel;
using System.Diagnostics;
using System.Drawing;
using System.Globalization;
using System.IO;
using System.Net;
using System.Net.Http;
using System.Net.Http.Headers;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Security.Principal;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

internal static class EntryPoint
{
    private const int ErrorCancelled = 1223;

    [STAThread]
    private static void Main(string[] args)
    {
        string root = Path.GetFullPath(AppDomain.CurrentDomain.BaseDirectory).TrimEnd(Path.DirectorySeparatorChar);
        DesktopText.UseSavedLocale(Environment.GetEnvironmentVariable("LUMINE_DATA") ?? Path.Combine(root, "data"));
        if (args.Length == 2 && args[0] == "--game-overlay")
        {
            long target;
            if (!Int64.TryParse(args[1], out target) || target == 0) { Environment.ExitCode = 2; return; }
            GameOverlayWindow.Run(root, new IntPtr(target));
            return;
        }
        string verification = args.Length == 2 && args[0] == "--verify-ui" ? args[1] : null;
        // The unattended UI check does not run the game client.
        if (verification == null && !EnsureAdministrator(root)) return;

        string key;
        using (var sha = SHA256.Create())
            key = BitConverter.ToString(sha.ComputeHash(Encoding.UTF8.GetBytes(root.ToUpperInvariant())));
        bool acquired;
        string installer = null;
        using (var single = new Mutex(true, @"Local\Lumine2-" + key, out acquired))
        {
            if (!acquired)
            {
                MessageBox.Show(DesktopText.Get("native.alreadyOpen"), DesktopText.Name);
                return;
            }
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            try
            {
                using (var window = new LumineWindow(root, verification))
                {
                    Application.Run(window);
                    installer = window.UpdateInstaller;
                }
            }
            finally { single.ReleaseMutex(); }
        }
        if (installer != null)
        {
            try
            {
                using (var update = Process.Start(new ProcessStartInfo(installer) {
                    WorkingDirectory = root, UseShellExecute = true,
                }))
                    if (update == null) throw new IOException(DesktopText.Get("native.updateStartFailed"));
            }
            catch (Exception error)
            {
                MessageBox.Show(DesktopText.Get("native.updateStartFailed") + "\n" + error.Message, DesktopText.Name,
                                MessageBoxButtons.OK, MessageBoxIcon.Error);
            }
        }
    }

    private static bool EnsureAdministrator(string root)
    {
        using (var identity = WindowsIdentity.GetCurrent())
        {
            if (new WindowsPrincipal(identity).IsInRole(WindowsBuiltInRole.Administrator))
                return true;
        }

        try
        {
            var start = new ProcessStartInfo(Application.ExecutablePath)
            {
                Verb = "runas",
                UseShellExecute = true,
                WorkingDirectory = root,
            };
            using (var elevated = Process.Start(start))
            {
                if (elevated == null)
                    MessageBox.Show(DesktopText.Get("native.elevationFailed"), DesktopText.Name,
                                    MessageBoxButtons.OK, MessageBoxIcon.Error);
            }
        }
        catch (Win32Exception error)
        {
            if (error.NativeErrorCode != ErrorCancelled)
                MessageBox.Show(DesktopText.Get("native.elevationFailed") + "\n" + error.Message, DesktopText.Name,
                                MessageBoxButtons.OK, MessageBoxIcon.Error);
        }
        return false;
    }
}

internal sealed class LumineWindow : Form
{
    private const int DefaultPanelPort = 8765;
    private const string Protocol = "lumine2-windows-panel/1";
    private const string WebViewInstallerName = "MicrosoftEdgeWebView2RuntimeInstallerX64.exe";
    // Keep the URL, byte count and digest in sync with tools/build_package.py.
    private const string WebViewInstallerUrl = "https://msedge.sf.dl.delivery.mp.microsoft.com/filestreamingservice/files/58f85fae-b5f5-4443-9b8d-6d4cf627d6f6/" + WebViewInstallerName;
    private const string WebViewInstallerSha256 = "45769d66809a9652050f8a91ab5329881b65cc4123fe7c733841deefbef91bf6";
    private const long WebViewInstallerSize = 294302984;
    private const int DownloadBlockSize = 4 * 1024 * 1024;
    private readonly string root, data, scratch, verification, origin;
    private readonly int panelPort;
    private readonly HttpClient http = new HttpClient(new HttpClientHandler { UseProxy = false });
    private readonly WebView2 view = new WebView2 { Dock = DockStyle.Fill };
    private readonly Label status = new Label { Dock = DockStyle.Fill, TextAlign = ContentAlignment.MiddleCenter,
                                                Text = DesktopText.Get("native.starting", DesktopText.Name), Font = new Font("Microsoft YaHei UI", 13) };
    private Process panelProcess;
    private CancellationTokenSource installerDownload;
    private CancellationTokenSource releaseCheck;
    private ReleaseUpdate releaseUpdater;
    private ReleaseUpdate.Available downloadedUpdate;
    internal string UpdateInstaller { get; private set; }
    private bool cancelStartup;
    private bool identified, starting = true, closing, complete;

    public LumineWindow(string root, string verification)
    {
        this.root = root;
        this.verification = verification;
        int requestedPort;
        panelPort = verification != null
            && Int32.TryParse(Environment.GetEnvironmentVariable("LUMINE_PANEL_PORT"), out requestedPort)
            && requestedPort >= 1024 && requestedPort <= 65535
            ? requestedPort : DefaultPanelPort;
        origin = "http://127.0.0.1:" + panelPort.ToString(CultureInfo.InvariantCulture);
        data = Environment.GetEnvironmentVariable("LUMINE_DATA") ?? Path.Combine(root, "data");
        scratch = Path.Combine(data, "tmp");
        http.Timeout = TimeSpan.FromSeconds(20);
        Text = DesktopText.Name;
        Icon = System.Drawing.Icon.ExtractAssociatedIcon(Application.ExecutablePath);
        AutoScaleMode = AutoScaleMode.Dpi;
        ClientSize = new Size(1120, 770);
        MinimumSize = new Size(660, 590);
        StartPosition = FormStartPosition.CenterScreen;
        BackColor = Color.White;
        view.DefaultBackgroundColor = Color.White;
        view.Visible = false;
        Controls.Add(view);
        Controls.Add(status);
        if (verification != null)
        {
            StartPosition = FormStartPosition.Manual;
            Location = new Point(-2400, -1200);
            ShowInTaskbar = false;
        }
    }

    protected override bool ShowWithoutActivation { get { return verification != null; } }

    protected override void OnHandleCreated(EventArgs args)
    {
        base.OnHandleCreated(args);
        const int immersiveDarkMode = 20;
        int disabled = 0;
        DwmSetWindowAttribute(Handle, immersiveDarkMode, ref disabled, sizeof(int));
    }

    protected override async void OnShown(EventArgs args)
    {
        base.OnShown(args);
        try
        {
            Directory.CreateDirectory(scratch);
            Environment.SetEnvironmentVariable("TEMP", scratch);
            Environment.SetEnvironmentVariable("TMP", scratch);
            var environment = await OpenRuntime();
            await StartPanel();
            await view.EnsureCoreWebView2Async(environment);
            var core = view.CoreWebView2;
            core.Profile.PreferredColorScheme = CoreWebView2PreferredColorScheme.Light;
            core.Settings.IsStatusBarEnabled = false;
            core.Settings.AreDevToolsEnabled = false;
            core.NavigationStarting += (_, navigation) => {
                if (!IsLocal(navigation.Uri)) navigation.Cancel = true;
            };
            core.NewWindowRequested += (_, request) => {
                request.Handled = true;
                Uri link;
                if (request.IsUserInitiated && Uri.TryCreate(request.Uri, UriKind.Absolute, out link) && link.Scheme == "https")
                    Process.Start(new ProcessStartInfo(link.AbsoluteUri) { UseShellExecute = true });
            };
            core.WebMessageReceived += Receive;
            if (verification != null) core.NavigationCompleted += Verify;
            view.Visible = true;
            status.Visible = false;
            core.Navigate(origin + "/");
        }
        catch (Exception error)
        {
            if (!cancelStartup)
            {
                Report(error);
                if (verification != null) Environment.ExitCode = 1;
                if (verification == null)
                    MessageBox.Show(this, error.Message + "\n\n" + DesktopText.Get("native.seeLogs"),
                        DesktopText.Name, MessageBoxButtons.OK, MessageBoxIcon.Error);
            }
        }
        finally
        {
            starting = false;
            if (!view.Visible) Close();
        }
    }

    private async Task<CoreWebView2Environment> OpenRuntime()
    {
        string profile = Path.Combine(data, "webview2-profile");
        try { return await CoreWebView2Environment.CreateAsync(null, profile); }
        catch (WebView2RuntimeNotFoundException) { }

        string installer = Path.Combine(root, "runtime", "webview2", WebViewInstallerName);
        bool bundled = File.Exists(installer);
        bool online = File.Exists(Path.Combine(root, "launcher", "runtime_manifest.json"));
        if ((!bundled && !online) || verification != null)
            throw new FileNotFoundException(DesktopText.Get("native.webviewMissing"), installer);

        string message = DesktopText.Get(bundled ? "native.webviewPromptBundled" : "native.webviewPromptDownload");
        if (MessageBox.Show(this, message, DesktopText.Get("native.webviewTitle"),
            MessageBoxButtons.YesNo, MessageBoxIcon.Question) != DialogResult.Yes)
        {
            cancelStartup = true;
            throw new OperationCanceledException();
        }

        if (!bundled)
        {
            using (var download = new CancellationTokenSource())
            {
                installerDownload = download;
                try { installer = await DownloadWebViewInstaller(download.Token); }
                finally { installerDownload = null; }
                download.Token.ThrowIfCancellationRequested();
            }
        }

        status.Text = DesktopText.Get("native.webviewInstalling");
        using (var process = Process.Start(new ProcessStartInfo(installer, "/silent /install") { UseShellExecute = false, CreateNoWindow = true }))
        {
            await Task.Run(() => process.WaitForExit());
            if (process.ExitCode != 0)
                throw new InvalidOperationException(DesktopText.Get("native.webviewInstallFailed", process.ExitCode, installer));
        }
        return await CoreWebView2Environment.CreateAsync(null, profile);
    }

    private async Task<string> DownloadWebViewInstaller(CancellationToken token)
    {
        string folder = Path.Combine(data, "webview2");
        string installer = Path.Combine(folder, WebViewInstallerName);
        string partial = Path.Combine(scratch, WebViewInstallerName + ".part");
        Directory.CreateDirectory(folder);
        status.Text = DesktopText.Get("native.webviewChecking");
        if (await Task.Run(() => InstallerMatches(installer), token)) return installer;

        // The host can be running on a .NET Framework version that defaults to legacy TLS.
        ServicePointManager.SecurityProtocol |= SecurityProtocolType.Tls12;
        try
        {
            using (var client = new HttpClient { Timeout = TimeSpan.FromSeconds(45), MaxResponseContentBufferSize = DownloadBlockSize })
            using (var output = new FileStream(partial, FileMode.OpenOrCreate, FileAccess.Write, FileShare.None, 65536, true))
            {
                long offset = output.Length;
                if (offset != WebViewInstallerSize)
                {
                    // The last write might have been interrupted. Resume at the last complete block.
                    offset = offset > WebViewInstallerSize ? 0 : offset - offset % DownloadBlockSize;
                    output.SetLength(offset);
                }
                output.Position = offset;
                while (offset < WebViewInstallerSize)
                {
                    status.Text = DesktopText.Get("native.webviewDownloading", offset * 100 / WebViewInstallerSize);
                    byte[] chunk = await DownloadWebViewBlock(client, offset, token);
                    await output.WriteAsync(chunk, 0, chunk.Length, token);
                    offset += chunk.Length;
                }
            }
        }
        catch (Exception error)
        {
            token.ThrowIfCancellationRequested();
            if (error is HttpRequestException || error is OperationCanceledException || error is IOException || error is InvalidDataException)
                throw new IOException(DesktopText.Get("native.webviewDownloadFailed"), error);
            throw;
        }

        status.Text = DesktopText.Get("native.webviewVerifying");
        if (!await Task.Run(() => InstallerMatches(partial), token))
        {
            using (var invalid = new FileStream(partial, FileMode.Truncate, FileAccess.Write)) { }
            throw new InvalidDataException(DesktopText.Get("native.webviewBadHash"));
        }
        token.ThrowIfCancellationRequested();
        if (File.Exists(installer)) File.Replace(partial, installer, null);
        else File.Move(partial, installer);
        return installer;
    }

    private static async Task<byte[]> DownloadWebViewBlock(HttpClient client, long offset, CancellationToken token)
    {
        long end = Math.Min(offset + DownloadBlockSize, WebViewInstallerSize) - 1;
        for (int attempt = 0; ; attempt++)
        {
            try
            {
                using (var request = new HttpRequestMessage(HttpMethod.Get, WebViewInstallerUrl))
                {
                    request.Headers.Range = new RangeHeaderValue(offset, end);
                    using (var response = await client.SendAsync(request, token))
                    {
                        response.EnsureSuccessStatusCode();
                        var range = response.Content.Headers.ContentRange;
                        if (response.StatusCode != HttpStatusCode.PartialContent || range == null || range.From != offset
                            || range.To != end || range.Length != WebViewInstallerSize)
                            throw new InvalidDataException(DesktopText.Get("native.webviewRange"));
                        byte[] bytes = await response.Content.ReadAsByteArrayAsync();
                        if (bytes.LongLength != end - offset + 1) throw new IOException(DesktopText.Get("native.webviewShortRange"));
                        return bytes;
                    }
                }
            }
            catch (Exception error)
            {
                token.ThrowIfCancellationRequested();
                if (attempt >= 2 || !(error is HttpRequestException || error is OperationCanceledException || error is IOException)) throw;
            }
            await Task.Delay(1000 << attempt, token);
        }
    }

    private static bool InstallerMatches(string installer)
    {
        var file = new FileInfo(installer);
        if (!file.Exists || file.Length != WebViewInstallerSize) return false;
        using (var input = file.OpenRead())
        using (var sha = SHA256.Create())
        {
            string digest = BitConverter.ToString(sha.ComputeHash(input)).Replace("-", "");
            return String.Equals(digest, WebViewInstallerSha256, StringComparison.OrdinalIgnoreCase);
        }
    }

    private async Task StartPanel()
    {
        string python = Path.Combine(root, @"runtime\python\pythonw.exe");
        string panel = Path.Combine(root, @"panel\app.py");
        if (!File.Exists(python) || !File.Exists(panel) || !File.Exists(Path.Combine(root, @"panel\web\assets\app.js")))
            throw new FileNotFoundException(DesktopText.Get("native.appFilesMissing", DesktopText.Name));
        if (await Identify())
        {
            if (verification != null)
                throw new InvalidOperationException("验收需要独立的控制服务，当前端口已在使用。");
            identified = true;
            return;
        }

        var start = new ProcessStartInfo(python, "-B \"" + panel + "\" --manual-start") {
            WorkingDirectory = root, UseShellExecute = false, CreateNoWindow = true,
        };
        start.EnvironmentVariables["LUMINE_DATA"] = data;
        start.EnvironmentVariables["LUMINE_PANEL_PORT"] = panelPort.ToString(CultureInfo.InvariantCulture);
        start.EnvironmentVariables["PYTHONUTF8"] = "1";
        panelProcess = Process.Start(start);
        for (int i = 0; i < 100; i++)
        {
            if (await Identify()) { identified = true; return; }
            if (panelProcess.HasExited) break;
            await Task.Delay(180);
        }
        throw new InvalidOperationException(DesktopText.Get("native.panelStartFailed", panelPort));
    }

    private async Task<bool> Identify()
    {
        string json;
        try { json = await http.GetStringAsync(origin + "/api/identity"); }
        catch (Exception ex)
        {
            if (ex is HttpRequestException || ex is TaskCanceledException) return false;
            throw;
        }
        var payload = new JavaScriptSerializer().Deserialize<PanelIdentity>(json);
        if (payload == null || payload.protocol != Protocol || !String.Equals(payload.package, root, StringComparison.OrdinalIgnoreCase))
            throw new InvalidOperationException(DesktopText.Get("native.panelPortBusy", panelPort));
        return true;
    }

    private sealed class PanelIdentity
    {
        public string protocol { get; set; }
        public string package { get; set; }
    }

    private bool IsLocal(string source)
    {
        Uri uri;
        return Uri.TryCreate(source, UriKind.Absolute, out uri) && uri.GetLeftPart(UriPartial.Authority) == origin;
    }

    private async void Receive(object sender, CoreWebView2WebMessageReceivedEventArgs args)
    {
        if (!IsLocal(args.Source)) return;
        string message = args.TryGetWebMessageAsString();
        if (message == "browse")
        {
            using (var picker = new FolderBrowserDialog { Description = DesktopText.Get("setup.folderPicker"), ShowNewFolderButton = false })
                if (picker.ShowDialog(this) == DialogResult.OK) view.CoreWebView2.PostWebMessageAsString(picker.SelectedPath);
        }
        else if (message == "locale:changed")
        {
            DesktopText.UseSavedLocale(data);
            Text = DesktopText.Name;
        }
        else if (message == "update:check") await CheckReleaseUpdate();
        else if (message == "update:install") InstallReleaseUpdate();
    }

    private async Task CheckReleaseUpdate()
    {
        if (releaseCheck != null || closing) return;
        using (var cancellation = new CancellationTokenSource(TimeSpan.FromMinutes(5)))
        {
            releaseCheck = cancellation;
            downloadedUpdate = null;
            PublishUpdate("checking", "update.checking");
            try
            {
                if (releaseUpdater == null) releaseUpdater = new ReleaseUpdate(root);
                var candidate = await releaseUpdater.FindAsync(LauncherBrand.Version, cancellation.Token);
                if (candidate == null)
                {
                    PublishUpdate("current", "update.current");
                    return;
                }
                PublishUpdate("downloading", "update.downloading", candidate);
                await releaseUpdater.DownloadAsync(candidate, done =>
                    PublishUpdate("downloading", "update.downloading", candidate, done), cancellation.Token);
                downloadedUpdate = candidate;
                PublishUpdate("ready", "update.ready", candidate, candidate.Size);
            }
            catch (OperationCanceledException)
            {
                if (!closing) PublishUpdate("error", "update.timeout");
            }
            catch (Exception error)
            {
                Report(error);
                PublishUpdate("error", "update.failed", detail: error.Message);
            }
            finally { releaseCheck = null; }
        }
    }

    private void InstallReleaseUpdate()
    {
        if (downloadedUpdate == null || releaseCheck != null || closing || UpdateInstaller != null) return;
        try
        {
            UpdateInstaller = releaseUpdater.GetInstaller(downloadedUpdate);
            PublishUpdate("installing", "update.installing", downloadedUpdate);
            Close();
        }
        catch (Exception error)
        {
            UpdateInstaller = null;
            Report(error);
            PublishUpdate("error", null, detail: error.Message);
        }
    }

    private void PublishUpdate(string phase, string detailKey, ReleaseUpdate.Available update = null,
        long done = 0, string detail = null)
    {
        if (IsDisposed || view.IsDisposed || view.CoreWebView2 == null) return;
        view.CoreWebView2.PostWebMessageAsJson(new JavaScriptSerializer().Serialize(new {
            channel = "release-update", phase, detailKey, detail,
            version = update == null ? null : update.Version.ToString(),
            total = update == null ? 0 : update.Size,
            done,
        }));
    }

    [DllImport("dwmapi.dll")]
    private static extern int DwmSetWindowAttribute(IntPtr hwnd, int attr, ref int attrValue, int attrSize);

    private async void Verify(object sender, CoreWebView2NavigationCompletedEventArgs args)
    {
        if (!args.IsSuccess)
        {
            FailVerification(new InvalidOperationException(args.WebErrorStatus.ToString()));
            return;
        }
        try
        {
            const string primaryFillReady = @"(() => {
                const buttons = Array.from(document.querySelectorAll('button.primary-action'))
                    .filter(button => button.offsetWidth > 0);
                return buttons.length > 0 && buttons.every(button => {
                    const layer = button.querySelector(':scope > .liquid-fill');
                    const svg = layer?.querySelector('svg');
                    if (!svg) return false;
                    const bounds = layer.getBoundingClientRect();
                    const pigment = svg.getBoundingClientRect();
                    return pigment.width >= bounds.width - 0.5 && pigment.height >= bounds.height - 0.5;
                });
            })()";
            const string creditReady = @"(() => {
                const credit = document.querySelector('.workspace-credit');
                const link = credit?.querySelector('a');
                const page = document.querySelector('.workspace-page');
                if (!credit || !link || !page) return false;
                const bounds = credit.getBoundingClientRect();
                return credit.textContent.trim() === 'made by 躁动的氨气'
                    && link.textContent.trim() === '躁动的氨气'
                    && link.href === 'https://github.com/zaodonganqi'
                    && link.target === '_blank'
                    && getComputedStyle(link).textDecorationLine.includes('underline')
                    && link.getBoundingClientRect().left < 120
                    && Math.abs(bounds.bottom - window.innerHeight) < 2
                    && page.getBoundingClientRect().bottom <= bounds.top + 1;
            })()";
            for (int i = 0; i < 120; i++)
            {
                string json = await view.CoreWebView2.ExecuteScriptAsync("document.body.textContent");
                string text = new JavaScriptSerializer().Deserialize<string>(json);
                bool onlineFirstRun = text != null && (text.Contains("首次使用需下载推理环境") || text.Contains("推理环境待下载"));
                if (text != null && text.Contains("一键启动") && (text.Contains("内置运行环境正常") || onlineFirstRun))
                {
                    if (onlineFirstRun && await view.CoreWebView2.ExecuteScriptAsync(
                        "Array.from(document.querySelectorAll('button')).some(x => x.textContent.trim() === '一键启动' && !x.disabled)") != "true")
                    {
                        await Task.Delay(350);
                        continue;
                    }
                    await WaitForWebCondition(
                        "!document.querySelector('.app-theme-switch') && " +
                        "!document.documentElement.hasAttribute('data-theme') && " +
                        "getComputedStyle(document.documentElement).colorScheme.includes('light')");
                    await WaitForWebCondition(
                        "document.title === " + new JavaScriptSerializer().Serialize(LauncherBrand.Name) +
                        " && document.querySelector('.brand img')?.naturalWidth > 0" +
                        " && document.querySelector('.brand-version')?.textContent === " +
                        new JavaScriptSerializer().Serialize("v" + LauncherBrand.Version));
                    await WaitForWebCondition(creditReady);
                    await WaitForWebCondition("document.activeElement === document.querySelector('.workspace')");
                    await view.CoreWebView2.CallDevToolsProtocolMethodAsync("Input.dispatchKeyEvent",
                        "{\"type\":\"rawKeyDown\",\"key\":\"Tab\",\"code\":\"Tab\",\"windowsVirtualKeyCode\":9}");
                    await view.CoreWebView2.CallDevToolsProtocolMethodAsync("Input.dispatchKeyEvent",
                        "{\"type\":\"keyUp\",\"key\":\"Tab\",\"code\":\"Tab\",\"windowsVirtualKeyCode\":9}");
                    string chrome = await view.CoreWebView2.ExecuteScriptAsync(@"(() => {
                        const workspace = document.querySelector('.workspace');
                        const tab = workspace.querySelector('.workspace-header [data-tab-id=setup]');
                        tab.focus({ preventScroll: true });
                        const tabFocused = document.activeElement === tab;
                        const tabFocusVisible = tab.matches(':focus-visible');
                        const tabStyle = getComputedStyle(tab);
                        const badge = workspace.querySelector('.badge');
                        return {
                            tabFocused, tabFocusVisible,
                            tabOutline: tabStyle.outlineStyle,
                            tabDecoration: tabStyle.textDecorationLine,
                            badgeRadius: badge && getComputedStyle(badge).borderRadius,
                            badgeDot: badge && getComputedStyle(badge, '::before').content,
                        };
                    })()");
                    var appearance = new JavaScriptSerializer().Deserialize<System.Collections.Generic.Dictionary<string, object>>(chrome);
                    if (!Object.Equals(appearance["tabFocused"], true) || !Object.Equals(appearance["tabFocusVisible"], true) ||
                        !Object.Equals(appearance["tabOutline"], "none") || !Object.Equals(appearance["tabDecoration"], "none") ||
                        !Object.Equals(appearance["badgeRadius"], "99px") || !Object.Equals(appearance["badgeDot"], "\"\""))
                        throw new InvalidOperationException("顶部焦点或状态徽标样式异常：" + chrome);
                    await WaitForWebCondition("getComputedStyle(document.activeElement).boxShadow.includes('inset')");
                    await CaptureView("-tab-focus");
                    await view.CoreWebView2.ExecuteScriptAsync("document.querySelector('.workspace').focus({ preventScroll: true })");
                    await WaitForWebCondition(primaryFillReady);
                    await CaptureView("");
                    const string cta = "document.querySelector('main .primary-action:not(:disabled)')";
                    await view.CoreWebView2.ExecuteScriptAsync(
                        cta + ".dispatchEvent(new PointerEvent('pointerenter', { pointerType: 'mouse' }))");
                    await WaitForWebCondition(cta + ".querySelector('feGaussianBlur').getAttribute('stdDeviation') === '3'");
                    await CaptureView("-primary-hover");
                    await view.CoreWebView2.ExecuteScriptAsync(
                        cta + ".dispatchEvent(new PointerEvent('pointerleave', { pointerType: 'mouse' }))");
                    await WaitForWebCondition(cta + ".querySelector('feGaussianBlur').getAttribute('stdDeviation') === '12'");
                    await OpenSettingsDialog();
                    await WaitForWebCondition(
                        "document.querySelector('.settings-dialog .update-settings .settings-row button:not(:disabled)')?.textContent.trim() === '检查更新'");
                    await WaitForWebCondition(primaryFillReady);
                    await Task.Delay(360);
                    await CaptureView("-settings");
                    await VerifyModelSettingsDialog();
                    await CloseSettingsDialog();
                    if (onlineFirstRun)
                    {
                        await ClickWebButton("一键启动");
                        await WaitForWebCondition("document.querySelector('.sd-dialog-layer[data-visible=true] [role=dialog]')?.innerText.includes('准备首次运行') === true");
                        await Task.Delay(360);
                        await CaptureView("-prepare");
                        await ClickWebButton("取消", ".sd-dialog-layer[data-visible=true] button");
                        await WaitForWebCondition("!document.querySelector('.sd-dialog-layer[data-visible=true]')");
                    }
                    await ClickWebButton("导入模型");
                    await WaitForWebCondition("document.querySelector('.sd-dialog-layer[data-visible=true] [role=dialog]') !== null");
                    await Task.Delay(360);
                    await CaptureView("-dialog");
                    await ClickWebButton("取消", ".sd-dialog-layer[data-visible=true] button");
                    await WaitForWebCondition("!document.querySelector('.sd-dialog-layer[data-visible=true]')");
                    await VerifyLogDialog("环境日志", "-environment-log");
                    await ClickWebButton("游戏控制");
                    await WaitForWebCondition(@"(() => {
                        function aligned(id, label) {
                            const actions = document.getElementById(id)?.closest('section').querySelector('form .actions');
                            if (!actions) return false;
                            const button = Array.from(actions.querySelectorAll('button')).find(x => x.textContent.trim() === label);
                            return !!button && Math.abs(button.getBoundingClientRect().top - actions.firstElementChild.getBoundingClientRect().top) <= 1;
                        }
                        return aligned('game-title', '客户端日志') && aligned('server-title', '模型服务日志');
                    })()");
                    await VerifyCardBadge("game-title", "待开始");
                    await VerifyCardBadge("server-title", "未启动");
                    await Task.Delay(360);
                    await CaptureView("-play-wide");
                    await VerifyModelAction();
                    await ClickWebButton("环境与模型");
                    ClientSize = new Size(690, 750);
                    await Task.Delay(420);
                    await CaptureView("-setup-narrow");
                    await VerifyRunModes();
                    await ClickWebButton("游戏控制");
                    await WaitForWebCondition("document.querySelector('[data-ui=select-trigger]') !== null");
                    await WaitForWebCondition(@"(() => {
                        const field = label => Array.from(document.querySelectorAll('label.field'))
                            .find(row => row.firstElementChild?.textContent === label)?.querySelector('input');
                        const port = field('监听端口');
                        const address = field('监听地址');
                        if (!port || !address?.readOnly || !address.value) return false;
                        const a = port.getBoundingClientRect(), b = address.getBoundingClientRect();
                        return Math.abs(a.top - b.top) <= 1 && Math.abs(a.height - b.height) <= 1 &&
                            Math.abs(a.width - b.width) <= 1;
                    })()");
                    await Task.Delay(420);
                    await WaitForWebCondition(creditReady);
                    await CaptureView("-play-narrow");
                    await view.CoreWebView2.ExecuteScriptAsync("document.querySelector('[data-ui=select-trigger]').click()");
                    await WaitForWebCondition("document.querySelector('[data-ui=select-trigger][aria-expanded=true]') !== null");
                    await Task.Delay(360);
                    await CaptureView("-select");
                    await view.CoreWebView2.ExecuteScriptAsync(
                        "document.querySelector('[data-ui=select-trigger]').click(); " +
                        "const page = document.querySelector('.workspace-page'); page.scrollTop = page.scrollHeight;");
                    await WaitForWebCondition("(() => { const page = document.querySelector('.workspace-page'); return page.scrollTop > 0 || page.scrollHeight <= page.clientHeight; })()");
                    await WaitForWebCondition(creditReady);
                    await Task.Delay(360);
                    await CaptureView("-play-scroll");
                    await VerifyLogDialog("客户端日志", "-client-log");
                    await VerifyLogDialog("模型服务日志", "-server-log");
                    await GameOverlayWindow.VerifyAsync(root, verification, Handle);
                    File.WriteAllText(verification, text, Encoding.UTF8);
                    Close();
                    return;
                }
                await Task.Delay(350);
            }
        }
        catch (Exception error) { FailVerification(error); return; }
        FailVerification(new TimeoutException("WebView2 did not reach the setup screen."));
    }

    private void FailVerification(Exception error)
    {
        Report(error);
        Environment.ExitCode = 1;
        Close();
    }

    private async Task VerifyModelAction()
    {
        const string buttons = "[aria-labelledby=server-title] form .actions button";
        const string action = "document.querySelector('" + buttons + "')";
        const string idle = action + "?.textContent === '启动模型' && " + action + ".type === 'submit' && !" + action + ".disabled";
        const string active = action + "?.textContent === '停止模型' && " + action + ".type === 'button' && !" + action + ".disabled";
        await view.CoreWebView2.ExecuteScriptAsync(@"(() => {
            const original = window.fetch;
            const sample = window.modelActionSample = { phase: 'stopped', calls: [] };
            sample.restore = () => { window.fetch = original; delete window.modelActionSample; };
            const json = value => new Response(JSON.stringify(value), { headers: { 'Content-Type': 'application/json' } });
            window.fetch = async (path, options) => {
                if (options?.method === 'POST' && path.startsWith('/api/server/')) {
                    sample.calls.push(path);
                    if (path === '/api/server/start') sample.phase = 'loading';
                    else if (path === '/api/server/stop') sample.phase = 'stopped';
                    return json({ ok: true });
                }
                const response = await original.call(window, path, options);
                if (!response.ok || (path !== '/api/state' && path !== '/api/setup')) return response;
                const next = await response.json();
                if (path === '/api/state') {
                    next.server.state = sample.phase;
                    next.server.pid = sample.phase === 'stopped' ? null : 1;
                } else {
                    if (next.runtime) next.runtime.state = 'ready';
                    next.model.state = 'ok';
                }
                return json(next);
            };
        })()");
        await WaitForWebCondition(idle + " && document.querySelectorAll('" + buttons + "').length === 3");
        await view.CoreWebView2.ExecuteScriptAsync("window.modelActionSample.button = " + action);
        await CaptureView("-model-start");
        await ClickWebButton("启动模型", buttons);
        await WaitForWebCondition(active + " && " + action + " === window.modelActionSample.button");
        await VerifyCardBadge("server-title", "加载中");
        await ClickWebButton("停止模型", buttons);
        await WaitForWebCondition(idle);
        await ClickWebButton("启动模型", buttons);
        await WaitForWebCondition(active);
        await view.CoreWebView2.ExecuteScriptAsync("window.modelActionSample.phase = 'ready'");
        await VerifyCardBadge("server-title", "就绪");
        await CaptureView("-model-stop");
        await ClickWebButton("停止模型", buttons);
        await WaitForWebCondition(idle + " && window.modelActionSample.calls.join(',') === " +
            "'/api/server/start,/api/server/stop,/api/server/start,/api/server/stop'");
        await view.CoreWebView2.ExecuteScriptAsync("window.modelActionSample.restore()");
    }

    private async Task VerifyRunModes()
    {
        const string modes = ".settings-dialog .run-mode .sd-tabs button";
        const string active = ".settings-dialog .run-mode [data-tab-active=true]";
        string selectedMode = "document.querySelector('" + active + "')?.dataset.tabId";
        const string tabs = ".workspace-header .sd-tabs button";
        await OpenSettingsDialog();
        await WaitForWebCondition(
            selectedMode + " === 'local' && Number(getComputedStyle(document.querySelector('main > .motion-switch')).opacity) === 1");
        await Task.Delay(360);
        await CaptureView("-settings-narrow");
        await VerifySettingsUpdateProgress();
        await view.CoreWebView2.ExecuteScriptAsync(@"(() => {
            const group = document.querySelector('.settings-dialog .run-mode');
            const panel = document.querySelector('main > .motion-switch');
            const indicator = group.querySelector('.sd-tabs-pill');
            const start = indicator.style.left;
            let flashed = false;
            const observer = new MutationObserver(() => {
                if (group.disabled || Number(getComputedStyle(panel).opacity) < 0.95) flashed = true;
            });
            observer.observe(group, { attributes: true, attributeFilter: ['disabled'] });
            observer.observe(panel, { attributes: true, attributeFilter: ['style'] });
            window.modeSwitchStayedVisible = () => {
                observer.disconnect();
                return !flashed && indicator.style.left !== start;
            };
        })()");
        await ClickWebButton("服务端", modes);
        await WaitForWebCondition(selectedMode + " === 'server'");
        await WaitForWebCondition("window.modeSwitchStayedVisible()");
        await CloseSettingsDialog();
        await ClickWebButton("模型服务", tabs);
        await WaitForWebCondition(
            "document.getElementById('server-title') !== null && !document.getElementById('game-title') && " +
            "Array.from(document.querySelectorAll('.field')).some(x => x.innerText.includes('监听端口'))");
        await VerifyCardBadge("server-title", "未启动");
        await Task.Delay(360);
        await CaptureView("-server-mode");
        await VerifyServerConnectionDialog();
        await VerifyLogDialog("模型服务日志", "-lan-server-log");
        await OpenSettingsDialog();
        await WaitForWebCondition(selectedMode + " === 'server'");
        await ClickWebButton("客户端", modes);
        await WaitForWebCondition(selectedMode + " === 'client'");
        await CloseSettingsDialog();
        await WaitForWebCondition(
            "document.getElementById('game-title') !== null && !document.getElementById('server-title') && " +
            "!document.querySelector('.sd-field[placeholder=\"192.168.1.20\"]') && " +
            "document.querySelector('.overlay-option .app-checkbox input') !== null");
        await VerifyCardBadge("game-title");
        await WaitForWebCondition(
            "(() => { const box = document.querySelector('.overlay-option .app-checkbox input'); " +
            "return box && !box.disabled && !box.checked; })()");
        await view.CoreWebView2.ExecuteScriptAsync("document.querySelector('.overlay-option .app-checkbox input').click()");
        await WaitForWebCondition("document.querySelector('.overlay-option .app-checkbox input')?.checked === true");
        await view.CoreWebView2.ExecuteScriptAsync("document.querySelector('.overlay-option .app-checkbox input').click()");
        await Task.Delay(360);
        await CaptureView("-client-mode");
        await VerifyClientConnectionDialog();
        await VerifyClientConnectionBadges();
        await VerifyLogDialog("客户端日志", "-lan-client-log");
        await ClickWebButton("环境与模型", tabs);
        await WaitForWebCondition("document.querySelector('main h1')?.textContent === '准备客户端'");
        await VerifyLogDialog("环境日志", "-client-environment-log");
        await OpenSettingsDialog();
        await WaitForWebCondition(selectedMode + " === 'client'");
        await ClickWebButton("本机一体", modes);
        await WaitForWebCondition(selectedMode + " === 'local'");
        await CloseSettingsDialog();
        await WaitForWebCondition(
            "document.querySelector('main h1')?.textContent === '环境与模型' && !document.querySelector('.run-mode')");
    }

    private async Task VerifyServerConnectionDialog()
    {
        const string modal = ".sd-dialog-layer[data-visible=true] .connection-dialog";
        await ClickWebButton("监听设置", "[aria-labelledby=server-title] button");
        await WaitForWebCondition(@"(() => {
            const modal = document.querySelector('" + modal + @"');
            return modal?.querySelector('h2')?.textContent === '服务端配置' &&
                Array.from(modal.querySelectorAll('.connection-fields input')).map(x => x.getAttribute('aria-label')).join(',') ===
                '设备名称,监听地址,服务端口,P2P 端口';
        })()");
        await Task.Delay(360);
        await CaptureView("-server-connection");
        await view.CoreWebView2.ExecuteScriptAsync("document.querySelector('" + modal + " .sd-dialog-head button').click()");
        await WaitForWebCondition("!document.querySelector('.connection-dialog')");
    }

    private async Task VerifyClientConnectionDialog()
    {
        const string modal = ".sd-dialog-layer[data-visible=true] .connection-dialog";
        const string list = modal + " .connection-device-list";
        const string chosen = list + " input[value=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb]";
        string discovered = "document.querySelectorAll('" + list + " input').length === 2";
        await view.CoreWebView2.ExecuteScriptAsync(@"(() => {
            const original = window.fetch;
            const devices = [
                { id: 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', name: '工作站', host: '192.0.2.10', port: 8000, links: ['quic', 'tcp'] },
                { id: 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb', name: '备用主机', host: '192.0.2.11', port: 8100, links: [] },
            ];
            const reply = (devices, searching) => Promise.resolve(new Response(JSON.stringify({ ok: true, devices, searching }),
                { headers: { 'Content-Type': 'application/json' } }));
            let reads = 0;
            let refreshed = false;
            window.lanDeviceReads = () => reads;
            window.restoreLanDiscoverySamples = () => {
                window.fetch = original;
                delete window.lanDeviceReads;
                delete window.restoreLanDiscoverySamples;
            };
            window.fetch = (path, options) => {
                if (path === '/api/lan/refresh') {
                    refreshed = true;
                    return reply(devices, true);
                }
                if (path === '/api/lan/devices') {
                    reads++;
                    return reply(refreshed ? [{ ...devices[0], name: '工作站（已刷新）' }, devices[1]] : devices, false);
                }
                return original.call(window, path, options);
            };
        })()");
        await ClickWebButton("连接设置", "[aria-labelledby=game-title] button");
        await WaitForWebCondition(discovered);
        await Task.Delay(1200);
        if (await view.CoreWebView2.ExecuteScriptAsync("window.lanDeviceReads() === 1") != "true")
            throw new InvalidOperationException("设备列表停止扫描后仍在轮询。");
        await ClickWebButton("刷新", modal + " .connection-devices button");
        await WaitForWebCondition("document.querySelector('" + list + "')?.innerText.includes('工作站（已刷新）') === true");
        await CaptureView("-client-connections");
        await ClickWebButton("手动地址", modal + " .sd-tabs button");
        await WaitForWebCondition(@"(() => {
            const modal = document.querySelector('" + modal + @"');
            return !!modal?.querySelector('input[aria-label=""服务端地址""]') && !!modal.querySelector('input[aria-label=""服务端口""]') &&
                Array.from(modal.querySelectorAll('button')).some(x => x.textContent.trim() === '测试连接');
        })()");
        await Task.Delay(360);
        await CaptureView("-client-manual-connection");

        string fixtureData = Path.Combine(Path.GetDirectoryName(verification), "native-ui-data");
        if (Environment.GetEnvironmentVariable("LUMINE_VERIFY_CONNECTION_SETTINGS") == "1" &&
            String.Equals(Path.GetFullPath(data), fixtureData, StringComparison.OrdinalIgnoreCase))
        {
            await ClickWebButton("局域网发现", modal + " .sd-tabs button");
            await WaitForWebCondition(discovered);
            await view.CoreWebView2.ExecuteScriptAsync("document.querySelector('" + chosen + "').click()");
            await WaitForWebCondition("document.querySelector('" + chosen + "')?.checked === true");
            await ClickWebButton("保存", modal + " .sd-dialog-foot button");
            await WaitForWebCondition("!document.querySelector('.connection-dialog')");
            await ClickWebButton("连接设置", "[aria-labelledby=game-title] button");
            await WaitForWebCondition("document.querySelector('" + chosen + "')?.checked === true");
            await view.CoreWebView2.ExecuteScriptAsync("Array.from(document.querySelectorAll('" + modal +
                " input[name=lan-device]')).find(x => x.value === '').click()");
            await ClickWebButton("保存", modal + " .sd-dialog-foot button");
        }
        else await view.CoreWebView2.ExecuteScriptAsync("document.querySelector('" + modal + " .sd-dialog-head button').click()");
        await WaitForWebCondition("!document.querySelector('.connection-dialog')");
        await view.CoreWebView2.ExecuteScriptAsync("window.restoreLanDiscoverySamples()");
    }

    private async Task OpenSettingsDialog()
    {
        await ClickWebButton("设置");
        await WaitForWebCondition(@"(() => {
            const dialog = document.querySelector('.sd-dialog-layer[data-visible=true] .settings-dialog');
            const mode = dialog?.querySelector('.run-mode');
            const tabs = mode?.querySelector('.sd-tabs');
            const modeTitle = mode?.querySelector('h2');
            const updateSummary = dialog?.querySelector('.update-summary');
            const updateTitle = updateSummary?.querySelector('h2');
            const currentVersion = updateSummary?.querySelector('p');
            const updateButton = dialog?.querySelector('.update-settings .settings-row button');
            if (!tabs || !modeTitle || !updateTitle || !currentVersion || !updateButton || dialog.querySelector('.sd-dialog-foot')) return false;
            if (document.querySelector('.workspace-page .run-mode') || tabs.querySelectorAll('button').length !== 3 ||
                !tabs.querySelector('.sd-tabs-pill[data-ready=true]')) return false;
            function inSameRow(title, control) {
                const a = title.getBoundingClientRect(), b = control.getBoundingClientRect();
                return b.left > a.right && Math.abs(a.top + a.height / 2 - b.top - b.height / 2) <= 1;
            }
            const tabsRight = tabs.getBoundingClientRect().right;
            const body = dialog.querySelector('.sd-dialog-body');
            return modeTitle.textContent === '运行模式' && updateTitle.textContent === '软件更新' &&
                currentVersion.getBoundingClientRect().top >= updateTitle.getBoundingClientRect().bottom &&
                inSameRow(modeTitle, tabs) && inSameRow(updateSummary, updateButton) &&
                Math.abs(tabsRight - updateButton.getBoundingClientRect().right) <= 1 &&
                Math.abs(tabsRight - mode.getBoundingClientRect().right) <= 1 && body.scrollWidth <= body.clientWidth;
        })()");
    }

    private async Task CloseSettingsDialog()
    {
        await view.CoreWebView2.ExecuteScriptAsync(
            "document.querySelector('.sd-dialog-layer[data-visible=true] .settings-dialog .sd-dialog-head button').click()");
        await WaitForWebCondition("!document.querySelector('.settings-dialog')");
    }

    private async Task VerifyModelSettingsDialog()
    {
        const string edit = ".sd-dialog-layer[data-visible=true] .settings-dialog .settings-model-row button";
        const string modal = ".sd-dialog-layer[data-visible=true] .model-settings-dialog";
        const string tabs = modal + " .model-profile-bar .sd-tabs button";
        const string fusion = "document.querySelector('" + modal + " [data-setting=FUSED_FP8_DECODE] [role=switch]')";
        const string returnToSettings = "!!document.querySelector('.sd-dialog-layer[data-visible=true] .settings-dialog') && !document.querySelector('.model-settings-dialog')";
        await ClickWebButton("编辑", edit);
        await WaitForWebCondition(@"(() => {
            const dialog = document.querySelector('" + modal + @"');
            const tabs = dialog?.querySelector('.model-profile-bar .sd-tabs');
            const list = dialog?.querySelector('.model-settings-list');
            const title = dialog?.querySelector('.sd-dialog-head h2');
            if (!tabs || !list || !title || tabs.querySelectorAll('button').length !== 2) return false;
            const a = tabs.getBoundingClientRect(), b = dialog.getBoundingClientRect();
            const titleGap = a.top - title.getBoundingClientRect().bottom;
            const row = list.querySelector('[data-setting=SASH_CUDA_GRAPHS]');
            const context = list.querySelector('[data-setting=MAX_LEN] .context-length-control');
            const contextInput = context?.querySelector('input[type=number]');
            const presets = context?.querySelector('[role=combobox]');
            return Math.abs(a.left + a.width / 2 - b.left - b.width / 2) <= 1 &&
                titleGap >= 4 && titleGap <= 20 &&
                row?.querySelector('.setting-row-copy strong')?.textContent === 'CUDA Graph' &&
                row.querySelector('.setting-row-hint')?.textContent.length > 0 &&
                contextInput?.getAttribute('aria-label') === '上下文长度' &&
                presets?.getAttribute('aria-label') === '上下文预设' &&
                list.scrollHeight > list.clientHeight && list.scrollWidth <= list.clientWidth;
        })()");
        await ClickWebButton("40 系", tabs);
        string selected = "document.querySelector('" + modal + " [data-tab-active=true]')?.dataset.tabId";
        await WaitForWebCondition(selected + " === '40'");
        await Task.Delay(360);
        await CaptureView("-model-settings-40");
        Size wide = ClientSize;
        ClientSize = new Size(690, 650);
        try
        {
            await ClickWebButton("50 系", tabs);
            await WaitForWebCondition(selected + " === '50' && window.innerWidth <= 700");
            await Task.Delay(360);
            await CaptureView("-model-settings-50");
            await view.CoreWebView2.ExecuteScriptAsync("(() => { const list = document.querySelector('" + modal + " .model-settings-list'); list.scrollTop = list.scrollHeight; })()");
            await WaitForWebCondition("document.querySelector('" + modal + " .model-settings-list').scrollTop > 0");
            await CaptureView("-model-settings-scroll");
        }
        finally { ClientSize = wide; }

        string fixtureData = Path.Combine(Path.GetDirectoryName(verification), "native-ui-data");
        if (Environment.GetEnvironmentVariable("LUMINE_VERIFY_MODEL_SETTINGS") == "1" &&
            String.Equals(Path.GetFullPath(data), fixtureData, StringComparison.OrdinalIgnoreCase))
        {
            await WaitForWebCondition(fusion + "?.getAttribute('aria-checked') === 'false'");
            await view.CoreWebView2.ExecuteScriptAsync(fusion + ".click()");
            await WaitForWebCondition(fusion + "?.getAttribute('aria-checked') === 'true'");
            await ClickWebButton("保存", modal + " .sd-dialog-foot button");
            await WaitForWebCondition(returnToSettings);
            await ClickWebButton("编辑", edit);
            await WaitForWebCondition("document.querySelectorAll('" + tabs + "').length === 2");
            await ClickWebButton("50 系", tabs);
            await WaitForWebCondition(selected + " === '50' && " + fusion + "?.getAttribute('aria-checked') === 'true'");
            await ClickWebButton("恢复默认", modal + " .sd-dialog-foot button");
            await WaitForWebCondition(fusion + "?.getAttribute('aria-checked') === 'false'");
            await ClickWebButton("保存", modal + " .sd-dialog-foot button");
        }
        else await view.CoreWebView2.ExecuteScriptAsync("document.querySelector('" + modal + " .sd-dialog-head button').click()");
        await WaitForWebCondition(returnToSettings);
    }

    private async Task VerifySettingsUpdateProgress()
    {
        const string update = "document.querySelector('.settings-dialog .update-settings')";
        const int downloaded = 16 * 1024 * 1024;
        Version version = LauncherBrand.Version;
        var sample = new ReleaseUpdate.Available {
            Version = new Version(version.Major, version.Minor, version.Build + 1), Size = 3L * downloaded,
        };
        PublishUpdate("downloading", "update.downloading", sample, downloaded);
        await WaitForWebCondition(update + ".querySelector('progress')?.value === " + downloaded + " && " +
            update + ".querySelector('.settings-row button').disabled");
        await CaptureView("-settings-progress");
        PublishUpdate("idle", "");
        await WaitForWebCondition("!" + update + ".querySelector('progress') && !" + update + ".querySelector('.settings-row button').disabled");
    }

    private Task VerifyCardBadge(string id, string label = null)
    {
        var json = new JavaScriptSerializer();
        return WaitForWebCondition(@"(() => {
            const title = document.getElementById(" + json.Serialize(id) + @");
            const heading = title?.parentElement;
            const badge = heading?.querySelector('.badge[role=status]');
            if (!badge || title.closest('section').querySelectorAll('.badge').length !== 1) return false;
            const expected = " + json.Serialize(label) + @";
            if (expected && badge.textContent !== expected) return false;
            const a = title.getBoundingClientRect(), b = badge.getBoundingClientRect(), h = heading.getBoundingClientRect();
            return b.width > 0 && b.left >= a.right && Math.abs(b.right - h.right) <= 1 &&
                Math.abs(a.top + a.height / 2 - b.top - b.height / 2) <= 1;
        })()");
    }

    private async Task VerifyClientConnectionBadges()
    {
        Size narrow = ClientSize;
        await view.CoreWebView2.ExecuteScriptAsync(@"(() => {
            const original = window.fetch;
            window.restoreStatusSamples = () => { window.fetch = original; delete window.statusSample; delete window.restoreStatusSamples; };
            const examples = [
                { state: 'idle', lan: { found: false, searching: true } },
                { state: 'idle', lan: { found: true } },
                { state: 'running', lan: { found: true, transport: 'p2p', link: 'quic' } },
                { state: 'running', lan: { found: true, transport: 'http' } },
                { state: 'error', exit_code: 1, lan: { found: false, searching: true } },
            ];
            window.statusSample = 0;
            window.fetch = async (path, options) => {
                const sample = examples[window.statusSample];
                const response = await original.call(window, path, options);
                if (!response.ok || (path !== '/api/state' && path !== '/api/setup')) return response;
                const next = await response.json();
                if (path === '/api/setup' && next.runtime) next.runtime.state = 'ready';
                if (path === '/api/state' && next.settings.mode === 'client') {
                    next.client.state = sample.state;
                    next.client.exit_code = sample.exit_code;
                    next.lan = sample.lan;
                }
                return new Response(JSON.stringify(next), { headers: { 'Content-Type': 'application/json' } });
            };
        })()");
        try
        {
            ClientSize = new Size(1120, 770);
            await WaitForWebCondition("window.innerWidth >= 1100");
            await VerifyCardBadge("game-title", "正在寻找服务端");
            await CaptureView("-client-searching");
            ClientSize = narrow;
            string[] labels = { "已找到服务端", "运行中 · P2P 直连 · QUIC", "运行中 · 局域网 HTTP", "异常退出" };
            for (int i = 0; i < labels.Length; i++)
            {
                await view.CoreWebView2.ExecuteScriptAsync("window.statusSample = " + (i + 1));
                await VerifyCardBadge("game-title", labels[i]);
                if (i == 1)
                {
                    await CaptureView("-client-connected");
                    await OpenSettingsDialog();
                    await WaitForWebCondition("Array.from(document.querySelectorAll('.settings-dialog .run-mode button')).every(button => button.matches(':disabled'))");
                    await Task.Delay(360);
                    await CaptureView("-settings-locked");
                    await CloseSettingsDialog();
                }
            }
        }
        finally
        {
            ClientSize = narrow;
        }
        await view.CoreWebView2.ExecuteScriptAsync("window.restoreStatusSamples()");
    }

    private async Task WaitForWebCondition(string expression)
    {
        for (int attempt = 0; attempt < 25; attempt++)
        {
            if (await view.CoreWebView2.ExecuteScriptAsync(expression) == "true") return;
            await Task.Delay(120);
        }
        throw new TimeoutException("WebView2 验收未达到预期界面状态：" + expression);
    }

    private async Task VerifyLogDialog(string title, string suffix)
    {
        const string layer = ".sd-dialog-layer[data-visible=true]";
        await ClickWebButton(title);
        string label = new JavaScriptSerializer().Serialize(title);
        await WaitForWebCondition(@"(() => {
            const dialog = document.querySelector('" + layer + @" .log-dialog');
            if (dialog?.querySelector('h2')?.textContent !== " + label + @") return false;
            const actions = Array.from(dialog.querySelectorAll('.sd-dialog-foot button'));
            if (!actions.length || actions.some(button => button.offsetHeight > 48 || button.scrollWidth > button.clientWidth)) return false;
            const output = dialog.querySelector('.log-output');
            return output ? output.clientHeight > 0 && output.scrollWidth <= output.clientWidth &&
                output.scrollHeight - output.clientHeight - output.scrollTop <= 2 &&
                output.querySelectorAll('[data-log-row]').length <= 48
                : dialog.querySelector('.log-empty')?.textContent === '暂无日志';
        })()");
        string fixtureData = Path.Combine(Path.GetDirectoryName(verification), "native-ui-data");
        if (suffix == "-server-log" && Environment.GetEnvironmentVariable("LUMINE_VERIFY_LOG_SCROLL") == "1" &&
            String.Equals(Path.GetFullPath(data), fixtureData, StringComparison.OrdinalIgnoreCase))
            await VerifyLogScrolling(layer, Path.Combine(fixtureData, "logs", "server.out.log"));
        await Task.Delay(360);
        await CaptureView(suffix);
        await ClickWebButton("关闭", layer + " button");
        await WaitForWebCondition("!document.querySelector('" + layer + "')");
    }

    private async Task VerifyLogScrolling(string layer, string file)
    {
        const string row = "[data-log-row]";
        string scroller = "document.querySelector('" + layer + " .log-output')";
        Func<string, string> check = code => "(() => { const root = " + scroller + "; " + code + " })()";
        string atBottom = "root.scrollHeight - root.clientHeight - root.scrollTop <= 2";
        string bounded = "root.querySelectorAll('" + row + "').length <= 48";
        await WaitForWebCondition(check("return root.scrollHeight > 200000 && " + bounded + " && " + atBottom +
            " && root.textContent.includes('验收日志 12000');"));

        var encoding = new UTF8Encoding(false);
        File.AppendAllText(file, "底部跟随测试\n", encoding);
        await WaitForWebCondition(check("return " + atBottom + " && root.textContent.includes('底部跟随测试');"));

        await view.CoreWebView2.ExecuteScriptAsync(scroller + ".scrollTop = 105000");
        string firstVisible = "Array.from(root.querySelectorAll('" + row + "')).find(x => " +
            "x.offsetTop + x.offsetHeight > root.scrollTop && x.offsetTop < root.scrollTop + root.clientHeight)";
        await WaitForWebCondition(check("const line = " + firstVisible + "; if (!line || root.scrollTop !== 105000) return false; " +
            "window.logReadingAnchor = { id: line.dataset.logRow, offset: line.offsetTop - root.scrollTop }; return true;"));
        var growth = new StringBuilder();
        for (int i = 0; i < 40; i++) growth.Append("阅读历史时追加日志\n");
        File.AppendAllText(file, growth.ToString(), encoding);
        await WaitForWebCondition(check("const line = " + firstVisible + "; const anchor = window.logReadingAnchor; " +
            "return root.scrollTop < 104500 && line?.dataset.logRow === anchor.id && " +
            "Math.abs(line.offsetTop - root.scrollTop - anchor.offset) <= 1 && " + bounded + ";"));
        await CaptureView("-log-reading-history");

        await view.CoreWebView2.ExecuteScriptAsync(check("root.scrollTop = root.scrollHeight;"));
        await WaitForWebCondition(check("return " + atBottom + " && root.textContent.includes('阅读历史时追加日志');"));
        File.AppendAllText(file, "回到底部后继续跟随\n", encoding);
        await WaitForWebCondition(check("return " + atBottom + " && " + bounded +
            " && root.textContent.includes('回到底部后继续跟随');"));
    }

    private Task<string> ClickWebButton(string label, string selector = "button")
    {
        var json = new JavaScriptSerializer();
        return view.CoreWebView2.ExecuteScriptAsync("Array.from(document.querySelectorAll(" + json.Serialize(selector)
            + ")).find(x => x.textContent.trim() === " + json.Serialize(label) + ").click()");
    }

    private async Task CaptureView(string suffix)
    {
        string filename = Path.Combine(Path.GetDirectoryName(verification), Path.GetFileNameWithoutExtension(verification) + suffix + ".png");
        using (var image = File.Create(filename))
            await view.CoreWebView2.CapturePreviewAsync(CoreWebView2CapturePreviewImageFormat.Png, image);
    }

    protected override async void OnFormClosing(FormClosingEventArgs args)
    {
        if (complete) { base.OnFormClosing(args); return; }
        if (starting || closing)
        {
            if (installerDownload != null)
            {
                cancelStartup = true;
                installerDownload.Cancel();
            }
            args.Cancel = true;
            return;
        }
        if (releaseCheck != null) releaseCheck.Cancel();
        if (!identified)
        {
            if (panelProcess != null && !panelProcess.HasExited) panelProcess.Kill();
            base.OnFormClosing(args);
            return;
        }
        args.Cancel = closing = true;
        try
        {
            using (var request = new HttpRequestMessage(HttpMethod.Post, origin + "/api/panel/shutdown"))
            {
                request.Headers.Add("Origin", origin);
                request.Headers.Add("X-Lumine2-Panel", Protocol);
                request.Content = new StringContent("{}", Encoding.UTF8, "application/json");
                using (var response = await http.SendAsync(request)) response.EnsureSuccessStatusCode();
            }
            var process = panelProcess;
            if (process != null && !await Task.Run(() => process.WaitForExit(5000)))
                throw new TimeoutException(DesktopText.Get("native.shutdownWait"));
            complete = true;
            BeginInvoke(new Action(Close));
        }
        catch (Exception error)
        {
            Report(error);
            if (panelProcess != null && panelProcess.HasExited) { complete = true; BeginInvoke(new Action(Close)); }
            else if (UpdateInstaller != null)
            {
                UpdateInstaller = null;
                PublishUpdate("ready", "update.waitForExit", downloadedUpdate, downloadedUpdate.Size);
            }
            else if (verification == null) MessageBox.Show(DesktopText.Get("native.shutdownWait"), DesktopText.Name);
        }
        finally { closing = false; }
    }

    protected override void OnFormClosed(FormClosedEventArgs args)
    {
        view.Dispose();
        http.Dispose();
        if (releaseUpdater != null) releaseUpdater.Dispose();
        if (panelProcess != null) panelProcess.Dispose();
        base.OnFormClosed(args);
    }

    private void Report(Exception error)
    {
        try
        {
            string folder = Path.Combine(data, "logs");
            Directory.CreateDirectory(folder);
            File.AppendAllText(Path.Combine(folder, "desktop.log"), DateTime.Now + " " + error + Environment.NewLine);
        }
        catch (IOException) { }
    }
}
