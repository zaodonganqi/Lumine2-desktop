using System;
using System.Diagnostics;
using System.Drawing;
using System.Globalization;
using System.IO;
using System.Net;
using System.Net.Http;
using System.Net.Http.Headers;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

internal static class EntryPoint
{
    [STAThread]
    private static void Main(string[] args)
    {
        string root = Path.GetFullPath(AppDomain.CurrentDomain.BaseDirectory).TrimEnd(Path.DirectorySeparatorChar);
        string key;
        using (var sha = SHA256.Create())
            key = BitConverter.ToString(sha.ComputeHash(Encoding.UTF8.GetBytes(root.ToUpperInvariant())));
        bool acquired;
        using (var single = new Mutex(true, @"Local\Lumine2-" + key, out acquired))
        {
            if (!acquired)
            {
                MessageBox.Show("桌面窗口已经打开。", LauncherBrand.Name);
                return;
            }
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            Application.Run(new LumineWindow(root, args.Length == 2 && args[0] == "--verify-ui" ? args[1] : null));
        }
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
                                                Text = "正在启动" + LauncherBrand.Name + "…", Font = new Font("Microsoft YaHei UI", 13) };
    private Process panelProcess;
    private CancellationTokenSource installerDownload;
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
        Text = LauncherBrand.Name;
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
                    MessageBox.Show(this, error.Message + "\n\n详细信息位于 data\\logs。", LauncherBrand.Name, MessageBoxButtons.OK, MessageBoxIcon.Error);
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
            throw new FileNotFoundException("找不到 Microsoft WebView2 运行时。请使用完整一键包内的离线安装程序。", installer);

        string message = bundled
            ? "此电脑需要 Microsoft WebView2 才能显示桌面界面。现在用包内的微软离线安装程序安装吗？"
            : "此电脑需要 Microsoft WebView2 才能显示桌面界面。现在从微软下载约 294 MB 的安装程序并安装吗？";
        if (MessageBox.Show(this, message, "安装 WebView2", MessageBoxButtons.YesNo, MessageBoxIcon.Question) != DialogResult.Yes)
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

        status.Text = "正在安装 Microsoft WebView2…";
        using (var process = Process.Start(new ProcessStartInfo(installer, "/silent /install") { UseShellExecute = false, CreateNoWindow = true }))
        {
            await Task.Run(() => process.WaitForExit());
            if (process.ExitCode != 0)
                throw new InvalidOperationException("WebView2 安装失败，退出代码 " + process.ExitCode + "。可以重新打开 Lumine2 重试，或手动运行安装程序。\n" + installer);
        }
        return await CoreWebView2Environment.CreateAsync(null, profile);
    }

    private async Task<string> DownloadWebViewInstaller(CancellationToken token)
    {
        string folder = Path.Combine(data, "webview2");
        string installer = Path.Combine(folder, WebViewInstallerName);
        string partial = Path.Combine(scratch, WebViewInstallerName + ".part");
        Directory.CreateDirectory(folder);
        status.Text = "正在检查 Microsoft WebView2 安装程序…";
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
                    status.Text = "正在从微软下载 WebView2… " + (offset * 100 / WebViewInstallerSize)
                        + "%\n关闭窗口后可以从进度断点继续";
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
                throw new IOException("WebView2 下载未完成。请确认网络和磁盘空间，再打开 Lumine2 继续下载。", error);
            throw;
        }

        status.Text = "正在校验 Microsoft WebView2 安装程序…";
        if (!await Task.Run(() => InstallerMatches(partial), token))
        {
            using (var invalid = new FileStream(partial, FileMode.Truncate, FileAccess.Write)) { }
            throw new InvalidDataException("WebView2 安装程序校验失败。请重新打开 Lumine2 下载。");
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
                            throw new InvalidDataException("微软下载服务返回了不匹配的文件范围。");
                        byte[] bytes = await response.Content.ReadAsByteArrayAsync();
                        if (bytes.LongLength != end - offset + 1) throw new IOException("WebView2 文件分块传输不完整。");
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
            throw new FileNotFoundException("应用文件缺失，请重新运行「" + LauncherBrand.Name + ".exe」。");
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
        throw new InvalidOperationException("本机控制服务无法启动。请检查端口 " + panelPort + " 和 data\\logs\\panel.log。");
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
            throw new InvalidOperationException("本机端口 " + panelPort + " 已被另一份控制面板或其他程序占用。");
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

    private void Receive(object sender, CoreWebView2WebMessageReceivedEventArgs args)
    {
        if (!IsLocal(args.Source)) return;
        string message = args.TryGetWebMessageAsString();
        if (message == "browse")
        {
            using (var picker = new FolderBrowserDialog { Description = "选择已下载的 Lumine2 模型目录", ShowNewFolderButton = false })
                if (picker.ShowDialog(this) == DialogResult.OK) view.CoreWebView2.PostWebMessageAsString(picker.SelectedPath);
        }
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
                    await CaptureView("");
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
                    ClientSize = new Size(690, 750);
                    await Task.Delay(420);
                    await CaptureView("-setup-narrow");
                    await ClickWebButton("游戏控制");
                    await WaitForWebCondition("document.querySelector('[data-ui=select-trigger]') !== null");
                    await Task.Delay(420);
                    await CaptureView("-play-narrow");
                    await view.CoreWebView2.ExecuteScriptAsync("document.querySelector('[data-ui=select-trigger]').click()");
                    await WaitForWebCondition("document.querySelector('[data-ui=select-trigger][aria-expanded=true]') !== null");
                    await Task.Delay(360);
                    await CaptureView("-select");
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

    private async Task WaitForWebCondition(string expression)
    {
        for (int attempt = 0; attempt < 25; attempt++)
        {
            if (await view.CoreWebView2.ExecuteScriptAsync(expression) == "true") return;
            await Task.Delay(120);
        }
        throw new TimeoutException("WebView2 验收未达到预期界面状态：" + expression);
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
                request.Headers.Add("X-Lumine2-Panel", Protocol);
                request.Content = new StringContent("{}", Encoding.UTF8, "application/json");
                using (var response = await http.SendAsync(request)) response.EnsureSuccessStatusCode();
            }
            var process = panelProcess;
            if (process != null && !await Task.Run(() => process.WaitForExit(5000)))
                throw new TimeoutException("后台服务仍在退出，请稍后重试。");
            complete = true;
            BeginInvoke(new Action(Close));
        }
        catch (Exception error)
        {
            Report(error);
            if (panelProcess != null && panelProcess.HasExited) { complete = true; BeginInvoke(new Action(Close)); }
            else if (verification == null) MessageBox.Show("后台服务仍在退出，请稍后重试。", LauncherBrand.Name);
        }
        finally { closing = false; }
    }

    protected override void OnFormClosed(FormClosedEventArgs args)
    {
        view.Dispose();
        http.Dispose();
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
