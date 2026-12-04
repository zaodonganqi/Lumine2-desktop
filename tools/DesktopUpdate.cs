using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Net;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;

internal sealed class UpdateElevationRequired : Exception
{
    internal UpdateElevationRequired() : base(DesktopText.Get("native.install.closeElevation")) { }
}

internal static class DesktopUpdate
{
    private const uint QueryLimitedInformation = 0x1000;
    private const uint CloseMessage = 0x0010;
    private const int AccessDenied = 5;
    private const int WaitMilliseconds = 45000;
    private const string Protocol = "lumine2-windows-panel/1";

    internal static Mutex Acquire(string name, string executable, bool mayClose, string origin, Action waiting)
    {
        Mutex mutex;
        try { mutex = new Mutex(false, name); }
        catch (UnauthorizedAccessException)
        {
            if (mayClose) throw new UpdateElevationRequired();
            throw;
        }

        bool acquired = false;
        try
        {
            acquired = TryAcquire(mutex, 0);
            if (acquired) return mutex;
            if (!mayClose) throw new IOException(DesktopText.Get("native.install.closeFirst"));

            waiting();
            var elapsed = Stopwatch.StartNew();
            long nextRequest = 0;
            Task panelShutdown = null;
            using (var cancellation = new CancellationTokenSource())
            {
                try
                {
                    while (elapsed.ElapsedMilliseconds < WaitMilliseconds)
                    {
                        var processes = FindDesktopProcesses(executable);
                        if (!acquired && elapsed.ElapsedMilliseconds >= nextRequest)
                        {
                            bool requested = RequestWindowClose(processes);
                            // Older desktops may omit the Origin header on exit. Give their window
                            // a chance first, then use the same panel's normal shutdown endpoint.
                            if (requested && panelShutdown == null && elapsed.ElapsedMilliseconds >= 1200)
                            {
                                string root = Path.GetDirectoryName(executable);
                                panelShutdown = Task.Run(() => StopLegacyPanel(root, origin, cancellation.Token));
                            }
                            nextRequest = elapsed.ElapsedMilliseconds + 1000;
                        }

                        if (acquired && processes.Count == 0 && (panelShutdown == null || panelShutdown.IsCompleted))
                            return mutex;
                        if (!acquired) acquired = TryAcquire(mutex, 200);
                        else Thread.Sleep(120);
                        waiting();
                    }
                }
                finally { cancellation.Cancel(); }
            }
            throw new TimeoutException(DesktopText.Get("native.install.closeTimeout"));
        }
        catch
        {
            if (acquired) mutex.ReleaseMutex();
            mutex.Dispose();
            throw;
        }
    }

    private static bool TryAcquire(Mutex mutex, int timeout)
    {
        try { return mutex.WaitOne(timeout); }
        catch (AbandonedMutexException) { return true; }
        catch (UnauthorizedAccessException) { throw new UpdateElevationRequired(); }
    }

    private static HashSet<uint> FindDesktopProcesses(string executable)
    {
        int session;
        using (var current = Process.GetCurrentProcess()) session = current.SessionId;
        var matches = new HashSet<uint>();
        foreach (var process in Process.GetProcessesByName(Path.GetFileNameWithoutExtension(executable)))
        {
            using (process)
            {
                uint pid = (uint)process.Id;
                uint ownerSession;
                if (!ProcessIdToSessionId(pid, out ownerSession) || ownerSession != (uint)session) continue;
                IntPtr handle = OpenProcess(QueryLimitedInformation, false, pid);
                if (handle == IntPtr.Zero) continue;
                try
                {
                    var name = new StringBuilder(32768);
                    int size = name.Capacity;
                    if (QueryFullProcessImageName(handle, 0, name, ref size) &&
                        String.Equals(name.ToString(), executable, StringComparison.OrdinalIgnoreCase))
                        matches.Add(pid);
                }
                finally { CloseHandle(handle); }
            }
        }
        return matches;
    }

    private static bool RequestWindowClose(HashSet<uint> processes)
    {
        if (processes.Count == 0) return false;
        bool requested = false, denied = false;
        EnumWindows((window, unused) =>
        {
            uint pid;
            GetWindowThreadProcessId(window, out pid);
            if (!processes.Contains(pid) || !IsWindowVisible(window)) return true;
            var title = new StringBuilder(128);
            if (GetWindowText(window, title, title.Capacity) == 0 || title.ToString() != LauncherBrand.Name) return true;
            // Game overlays are a separate window and shut down with their client process.
            if (PostMessage(window, CloseMessage, IntPtr.Zero, IntPtr.Zero)) requested = true;
            else if (Marshal.GetLastWin32Error() == AccessDenied) denied = true;
            return true;
        }, IntPtr.Zero);
        if (denied && !requested) throw new UpdateElevationRequired();
        return requested;
    }

    private static void StopLegacyPanel(string root, string origin, CancellationToken token)
    {
        try
        {
            var identity = PanelRequest(origin + "/api/identity", 2000);
            Dictionary<string, object> result;
            using (token.Register(() => identity.Abort()))
            using (var response = identity.GetResponse())
            using (var reader = new StreamReader(response.GetResponseStream(), Encoding.UTF8))
            {
                var json = new char[4096];
                int count = reader.ReadBlock(json, 0, json.Length);
                if (count == json.Length) return;
                result = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(new string(json, 0, count));
            }
            object package, protocol;
            if (result == null || !result.TryGetValue("package", out package) ||
                !String.Equals(package as string, root, StringComparison.OrdinalIgnoreCase) ||
                !result.TryGetValue("protocol", out protocol) || (protocol as string) != Protocol || token.IsCancellationRequested)
                return;

            var stop = PanelRequest(origin + "/api/panel/shutdown", 30000);
            stop.Method = "POST";
            stop.Headers.Add("Origin", origin);
            stop.Headers.Add("X-Lumine2-Panel", Protocol);
            stop.ContentType = "application/json";
            byte[] body = Encoding.UTF8.GetBytes("{}");
            stop.ContentLength = body.Length;
            using (token.Register(() => stop.Abort()))
            {
                using (var stream = stop.GetRequestStream()) stream.Write(body, 0, body.Length);
                using (stop.GetResponse()) { }
            }
        }
        catch (WebException) { } // The desktop may already have stopped its panel.
        catch (IOException) { }
        catch (ArgumentException) { }
        catch (InvalidOperationException) { }
    }

    private static HttpWebRequest PanelRequest(string url, int timeout)
    {
        var request = (HttpWebRequest)WebRequest.Create(url);
        request.Proxy = null;
        request.AllowAutoRedirect = false;
        request.Timeout = timeout;
        request.ReadWriteTimeout = timeout;
        return request;
    }

    private delegate bool WindowCallback(IntPtr window, IntPtr state);
    [DllImport("user32.dll")] private static extern bool EnumWindows(WindowCallback callback, IntPtr state);
    [DllImport("user32.dll")] private static extern bool IsWindowVisible(IntPtr window);
    [DllImport("user32.dll")] private static extern uint GetWindowThreadProcessId(IntPtr window, out uint pid);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern int GetWindowText(IntPtr window, StringBuilder text, int count);
    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern bool PostMessage(IntPtr window, uint message, IntPtr wParam, IntPtr lParam);
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern IntPtr OpenProcess(uint access, bool inheritHandle, uint pid);
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool ProcessIdToSessionId(uint pid, out uint session);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern bool QueryFullProcessImageName(IntPtr process, uint flags, StringBuilder path, ref int size);
    [DllImport("kernel32.dll")] private static extern bool CloseHandle(IntPtr handle);
}
