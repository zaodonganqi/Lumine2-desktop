using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.Drawing;
using System.Globalization;
using System.IO;
using System.IO.Compression;
using System.Linq;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Security.Principal;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows.Forms;

internal static class OnlineBootstrap
{
    private const string Payload = "Lumine2.Payload.zip";
    private const string StateDirectory = ".lumine2-install";
    private const string LegacyStateSignature = "Lumine2 online installation v1";
    private const string StateSignature = "Lumine2 online installation v2";
    private const string Desktop = "Lumine2.exe";
    private const int DefaultPanelPort = 8765;
    private const int ErrorCancelled = 1223;
    private const int MoveReplaceExisting = 0x01;
    private const int MoveWriteThrough = 0x08;
    private static readonly StringComparer Paths = StringComparer.OrdinalIgnoreCase;
    private static readonly string[] LegacyPackages = { "Lumine2-1.0-windows-x64", "Lumine2-1.0-windows-x64-online" };
    private static readonly Version LegacyVersion = new Version(1, 0, 0);
    private static readonly HashSet<string> Devices = new HashSet<string>(Paths)
    {
        "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
        "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
        "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
        "COM¹", "COM²", "COM³", "LPT¹", "LPT²", "LPT³"
    };

    private sealed class Installation
    {
        public bool Ready;
        public string Digest;
        public Version Version;
        public readonly HashSet<string> Owned = new HashSet<string>(Paths);
    }

    [STAThread]
    private static int Main(string[] args)
    {
        bool prepareOnly = args.Length == 1 && args[0] == "--prepare-only";
        bool verify = args.Length == 2 && args[0] == "--verify-ui" && Path.IsPathRooted(args[1]);
        bool verifyUpdate = verify && Environment.GetEnvironmentVariable("LUMINE_VERIFY_AUTO_UPDATE") == "1";
        if (args.Length != 0 && !prepareOnly && !verify) return 2;

        bool interactive = args.Length == 0;
        PreparationWindow progress = null;
        try
        {
            if (interactive)
            {
                Application.EnableVisualStyles();
                Application.SetCompatibleTextRenderingDefault(false);
            }
            string root = SelectInstallRoot(AppDomain.CurrentDomain.BaseDirectory);
            DesktopText.UseSavedLocale(Environment.GetEnvironmentVariable("LUMINE_DATA") ?? Path.Combine(root, "data"));
            string key = MutexKey(root);
            int panelPort = DefaultPanelPort;
            int requestedPort;
            if (verify && Int32.TryParse(Environment.GetEnvironmentVariable("LUMINE_PANEL_PORT"), out requestedPort) &&
                requestedPort >= 1024 && requestedPort <= 65535)
                panelPort = requestedPort;
            string origin = "http://127.0.0.1:" + panelPort.ToString(CultureInfo.InvariantCulture);
            bool acquired;
            using (var single = new Mutex(true, @"Local\Lumine2-Bootstrap-" + key, out acquired))
            {
                if (!acquired) throw new IOException(DesktopText.Get("native.install.alreadyPreparing"));
                try
                {
                    Prepare(root, key, interactive || verifyUpdate, origin, () =>
                    {
                        if (!interactive) return;
                        if (progress == null)
                        {
                            progress = new PreparationWindow();
                            progress.Show();
                        }
                        progress.ShowClosing();
                    }, (done, total) =>
                    {
                        if (!interactive) return;
                        if (progress == null)
                        {
                            progress = new PreparationWindow();
                            progress.Show();
                        }
                        progress.UpdateProgress(done, total);
                    });
                    if (progress != null) progress.Hide();
                    if (prepareOnly) return 0;

                    var start = new ProcessStartInfo(Path.Combine(root, Desktop))
                    {
                        WorkingDirectory = root,
                        UseShellExecute = false,
                        Arguments = verify ? "--verify-ui \"" + Path.GetFullPath(args[1]) + "\"" : ""
                    };
                    using (var process = Process.Start(start))
                    {
                        if (process == null) throw new IOException(DesktopText.Get("native.install.cannotStart"));
                        if (!verify) return 0;
                        process.WaitForExit();
                        return process.ExitCode;
                    }
                }
                finally
                {
                    single.ReleaseMutex();
                }
            }
        }
        catch (Exception error)
        {
            if (progress != null) progress.Hide();
            Exception failure = error;
            if (interactive && error is UpdateElevationRequired && !IsAdministrator())
            {
                try
                {
                    using (var elevated = Process.Start(new ProcessStartInfo(Application.ExecutablePath) {
                        Verb = "runas", UseShellExecute = true, WorkingDirectory = AppDomain.CurrentDomain.BaseDirectory,
                    }))
                        if (elevated != null) return 0;
                }
                catch (Win32Exception elevationError)
                {
                    if (elevationError.NativeErrorCode == ErrorCancelled) return 1;
                    failure = elevationError;
                }
            }
            if (interactive)
            {
                MessageBox.Show(failure.Message, DesktopText.Name, MessageBoxButtons.OK, MessageBoxIcon.Error);
            }
            else Console.Error.WriteLine(failure);
            return 1;
        }
        finally
        {
            if (progress != null) progress.Dispose();
        }
    }

    private static bool IsAdministrator()
    {
        using (var identity = WindowsIdentity.GetCurrent())
            return new WindowsPrincipal(identity).IsInRole(WindowsBuiltInRole.Administrator);
    }

    private static string MutexKey(string root)
    {
        // The embedded desktop app uses this same key to protect its running installation.
        using (var sha = SHA256.Create())
            return BitConverter.ToString(sha.ComputeHash(Encoding.UTF8.GetBytes(root.ToUpperInvariant())));
    }

    private static string SelectInstallRoot(string directory)
    {
        string here = Path.GetFullPath(directory);
        if (!Paths.Equals(here, Path.GetPathRoot(here)))
        {
            here = here.TrimEnd(Path.DirectorySeparatorChar);
            if (IsInstallationFolder(here)) return here;
        }

        string normal = Path.Combine(here, "Lumine2");
        if (Attributes(normal).HasValue) return normal;

        string[] candidates = LegacyPackages.Select(name => Path.Combine(here, name)).Where(IsInstallationFolder).ToArray();
        if (candidates.Length > 1)
            throw new IOException(DesktopText.Get("native.install.multiple"));
        return candidates.Length == 1 ? candidates[0] : normal;
    }

    private static bool IsInstallationFolder(string root)
    {
        if (!IsPlainDirectory(root)) return false;
        string markerRoot = Path.Combine(root, StateDirectory);
        if (IsPlainDirectory(markerRoot))
        {
            string marker = Path.Combine(markerRoot, "state.txt");
            var markerAttributes = Attributes(marker);
            if (markerAttributes.HasValue && (markerAttributes.Value & (FileAttributes.Directory | FileAttributes.ReparsePoint)) == 0)
            {
                string signature = File.ReadLines(marker, Encoding.UTF8).FirstOrDefault();
                if (signature == StateSignature || signature == LegacyStateSignature) return true;
            }
        }
        return ReadPackageVersion(root) != null;
    }

    private static bool IsPlainDirectory(string path)
    {
        var attributes = Attributes(path);
        return attributes.HasValue &&
            (attributes.Value & (FileAttributes.Directory | FileAttributes.ReparsePoint)) == FileAttributes.Directory;
    }

    private static Version ReadPackageVersion(string root)
    {
        if (!IsPlainDirectory(root)) return null;

        string path = Path.Combine(root, "BUILD_INFO.json");
        var infoAttributes = Attributes(path);
        if (!infoAttributes.HasValue ||
            (infoAttributes.Value & (FileAttributes.Directory | FileAttributes.ReparsePoint)) != 0 ||
            new FileInfo(path).Length > 64 * 1024)
            return null;

        Dictionary<string, object> info;
        try { info = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(File.ReadAllText(path, Encoding.UTF8)); }
        catch (ArgumentException) { return null; }
        catch (InvalidOperationException) { return null; }

        object package, model;
        if (info == null || !info.TryGetValue("package", out package) || !LegacyPackages.Contains(package as string, Paths) ||
            !info.TryGetValue("model", out model) || (model as string) != "LumineResearch/Lumine2")
            return null;
        if (!new[] { Desktop, "panel/app.py", "client/run.py", "launcher/model_manifest.json", "runtime/python/pythonw.exe" }
            .All(name => RegularFileExists(Target(root, name, false))))
            return null;
        object version;
        return info.TryGetValue("version", out version) ? ParseVersion(version as string, path) : LegacyVersion;
    }

    private static Version ParseVersion(string text, string location)
    {
        Version version;
        if (!Version.TryParse(text, out version) || version.Build < 0 || version.Revision >= 0 || version.ToString(3) != text)
            throw new InvalidDataException(DesktopText.Get("native.install.invalidVersion", location));
        return version;
    }

    private static void Prepare(string root, string key, bool mayClose, string origin, Action waiting, Action<int, int> progress)
    {
        using (var payload = Assembly.GetExecutingAssembly().GetManifestResourceStream(Payload))
        {
            if (payload == null) throw new InvalidDataException(DesktopText.Get("native.install.noPayload", DesktopText.Name));
            string digest;
            using (var sha = SHA256.Create()) digest = BitConverter.ToString(sha.ComputeHash(payload)).Replace("-", "");
            payload.Position = 0;
            using (var archive = new ZipArchive(payload, ZipArchiveMode.Read))
            {
                var files = ReadArchive(archive);
                var installation = ReadInstallation(root, files.Keys);
                if (installation.Version != null && installation.Version.CompareTo(LauncherBrand.Version) > 0)
                    throw new IOException(DesktopText.Get("native.install.downgrade", installation.Version, LauncherBrand.Version));
                bool ready = installation.Ready && LauncherBrand.Version.Equals(installation.Version) &&
                    StringComparer.Ordinal.Equals(digest, installation.Digest);
                foreach (var file in files)
                {
                    string target = Target(root, file.Key, false);
                    if (!RegularFileExists(target))
                    {
                        ready = false;
                        continue;
                    }
                    if (!installation.Owned.Contains(file.Key))
                        throw new IOException(DesktopText.Get("native.install.occupied", target));
                    ready = ready && new FileInfo(target).Length == file.Value.Length;
                }
                if (ready) return;

                using (var app = DesktopUpdate.Acquire(@"Local\Lumine2-" + key, Path.Combine(root, Desktop), mayClose, origin, waiting))
                {
                    try { WriteInstallation(root, files, installation, digest, progress); }
                    finally { app.ReleaseMutex(); }
                }
            }
        }
    }

    private static Dictionary<string, ZipArchiveEntry> ReadArchive(ZipArchive archive)
    {
        var files = new Dictionary<string, ZipArchiveEntry>(Paths);
        var parents = new HashSet<string>(Paths);
        foreach (var entry in archive.Entries)
        {
            string name = entry.FullName;
            ValidateName(name);
            int attributes = entry.ExternalAttributes;
            if (((attributes >> 16) & 0xf000) == 0xa000 || (attributes & (int)FileAttributes.ReparsePoint) != 0)
                throw new InvalidDataException(DesktopText.Get("native.install.links", name));
            if (files.ContainsKey(name) || parents.Contains(name))
                throw new InvalidDataException(DesktopText.Get("native.install.duplicate", name));
            files.Add(name, entry);
            for (int slash = name.LastIndexOf('/'); slash >= 0; slash = name.LastIndexOf('/', slash - 1))
            {
                string parent = name.Substring(0, slash);
                if (files.ContainsKey(parent)) throw new InvalidDataException(DesktopText.Get("native.install.conflict", name));
                parents.Add(parent);
            }
        }
        if (!files.ContainsKey(Desktop) || !files.ContainsKey("panel/web/assets/app.js") ||
            !files.ContainsKey("runtime/python/pythonw.exe"))
            throw new InvalidDataException(DesktopText.Get("native.install.incomplete", DesktopText.Name));
        return files;
    }

    private static void ValidateName(string name)
    {
        string[] parts = name.Split('/');
        char[] invalid = Path.GetInvalidFileNameChars();
        if (Paths.Equals(parts[0], StateDirectory) || Paths.Equals(parts[0], "data") || Paths.Equals(parts[0], "models") ||
            parts.Any(part => part.Length == 0 || part.EndsWith(".", StringComparison.Ordinal) ||
                part.EndsWith(" ", StringComparison.Ordinal) || part.IndexOfAny(invalid) >= 0 ||
                Devices.Contains(part.Split('.')[0].TrimEnd())))
            throw new InvalidDataException(DesktopText.Get("native.install.unsafePath", name));
    }

    private static Installation ReadInstallation(string root, IEnumerable<string> incoming)
    {
        var result = new Installation();
        if (!PlainDirectory(root, false)) return result;

        string stateRoot = Path.Combine(root, StateDirectory);
        string statePath = Path.Combine(stateRoot, "state.txt");
        if (!PlainDirectory(stateRoot, false) || !RegularFileExists(statePath))
        {
            var version = ReadPackageVersion(root);
            if (version != null)
            {
                // Before the EXE releases, archives lacked an ownership journal.
                // Adopt only overlapping package files and leave other paths alone.
                foreach (string name in incoming)
                    if (RegularFileExists(Target(root, name, false))) result.Owned.Add(name);
                result.Version = version;
                return result;
            }
            if (Directory.EnumerateFileSystemEntries(root).Any(path => !Paths.Equals(path, stateRoot)))
                throw new IOException(DesktopText.Get("native.install.folderOccupied", root));
            return result;
        }

        string[] lines = File.ReadAllLines(statePath, Encoding.UTF8);
        bool versioned = lines.Length > 0 && lines[0] == StateSignature;
        int firstOwned = versioned ? 4 : 3;
        if (lines.Length <= firstOwned || (!versioned && lines[0] != LegacyStateSignature) ||
            (lines[1] != "ready" && lines[1] != "preparing") ||
            lines[2].Length != 64 || lines[2].Any(c => !Uri.IsHexDigit(c)))
            throw new InvalidDataException(DesktopText.Get("native.install.badState", statePath));
        result.Ready = lines[1] == "ready";
        result.Digest = lines[2];
        result.Version = versioned ? ParseVersion(lines[3], statePath) : LegacyVersion;
        foreach (string name in lines.Skip(firstOwned))
        {
            ValidateName(name);
            result.Owned.Add(name);
        }
        return result;
    }

    private static void WriteInstallation(string root, Dictionary<string, ZipArchiveEntry> files,
        Installation installation, string digest, Action<int, int> progress)
    {
        PlainDirectory(root, true);
        string stateRoot = Path.Combine(root, StateDirectory);
        PlainDirectory(stateRoot, true);
        string state = Path.Combine(stateRoot, "state.txt");
        string journalPart = Path.Combine(stateRoot, "state.part");
        string filePart = Path.Combine(stateRoot, "content.part");
        var owned = new HashSet<string>(installation.Owned, Paths);
        owned.UnionWith(files.Keys);
        SaveState(state, journalPart, digest, false, owned);

        RemovePart(filePart);
        var incoming = new byte[64 * 1024];
        var installed = new byte[incoming.Length];
        int done = 0;
        progress(done, files.Count);
        foreach (var file in files)
        {
            string target = Target(root, file.Key, true);
            bool exists = RegularFileExists(target);
            if (exists && !installation.Owned.Contains(file.Key))
                throw new IOException(DesktopText.Get("native.install.occupied", target));
            if (!exists || !SameContent(file.Value, target, incoming, installed))
            {
                using (var source = file.Value.Open())
                using (var stream = new FileStream(filePart, FileMode.CreateNew, FileAccess.Write, FileShare.None))
                {
                    source.CopyTo(stream);
                    if (stream.Length != file.Value.Length) throw new InvalidDataException(DesktopText.Get("native.install.readFailed", file.Key));
                }
                PublishFile(filePart, target, file.Key, exists);
            }
            done += 1;
            if (done % 32 == 0 || done == files.Count) progress(done, files.Count);
        }

        foreach (string old in installation.Owned.Where(name => !files.ContainsKey(name)))
        {
            string target = Target(root, old, false);
            if (RegularFileExists(target)) File.Delete(target);
        }
        SaveState(state, journalPart, digest, true, files.Keys);
    }

    private static void SaveState(string path, string part, string digest, bool ready, IEnumerable<string> files)
    {
        RemovePart(part);
        using (var stream = new FileStream(part, FileMode.CreateNew, FileAccess.Write, FileShare.None))
        using (var writer = new StreamWriter(stream, new UTF8Encoding(false)))
        {
            writer.WriteLine(StateSignature);
            writer.WriteLine(ready ? "ready" : "preparing");
            writer.WriteLine(digest);
            writer.WriteLine(LauncherBrand.Version.ToString(3));
            foreach (string file in files.OrderBy(name => name, Paths)) writer.WriteLine(file);
        }
        PublishFile(part, path, StateDirectory + "/state.txt", RegularFileExists(path));
    }

    private static bool SameContent(ZipArchiveEntry entry, string target, byte[] incoming, byte[] installed)
    {
        try
        {
            using (var current = new FileStream(target, FileMode.Open, FileAccess.Read, FileShare.Read | FileShare.Delete))
            {
                if (current.Length != entry.Length) return false;
                using (var content = entry.Open())
                {
                    int count;
                    while ((count = content.Read(incoming, 0, incoming.Length)) > 0)
                    {
                        int offset = 0;
                        while (offset < count)
                        {
                            int length = current.Read(installed, offset, count - offset);
                            if (length == 0) return false;
                            offset += length;
                        }
                        for (int i = 0; i < count; i++)
                            if (incoming[i] != installed[i]) return false;
                    }
                    return current.ReadByte() == -1;
                }
            }
        }
        catch (IOException)
        {
            // A scanner may hold the file briefly. The atomic publish retries sharing errors.
            return false;
        }
    }

    [DllImport("kernel32.dll", EntryPoint = "MoveFileExW", CharSet = CharSet.Unicode, SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool MoveFileEx(string source, string target, int flags);

    private static void PublishFile(string part, string target, string relative, bool replace)
    {
        // The staging file and target share the install volume. Never remove the old file first.
        int flags = MoveWriteThrough | (replace ? MoveReplaceExisting : 0);
        const int retries = 5;
        for (int attempt = 0; ; attempt++)
        {
            if (MoveFileEx(part, target, flags)) return;
            int error = Marshal.GetLastWin32Error();
            bool busy = error == 5 || error == 32 || error == 33 || error == 1224;
            if (!busy || attempt == retries)
            {
                var native = new Win32Exception(error);
                throw new IOException(DesktopText.Get("native.install.replaceFailed", relative,
                    busy ? DesktopText.Get("native.install.busyFile") : "", error, native.Message), native);
            }
            Thread.Sleep(50 << attempt);
        }
    }

    private static void RemovePart(string path)
    {
        if (RegularFileExists(path)) File.Delete(path);
    }

    private static string Target(string root, string name, bool create)
    {
        string[] parts = name.Split('/');
        string parent = root;
        for (int index = 0; index < parts.Length - 1; index++)
        {
            parent = Path.Combine(parent, parts[index]);
            PlainDirectory(parent, create);
        }
        return Path.Combine(parent, parts[parts.Length - 1]);
    }

    private static FileAttributes? Attributes(string path)
    {
        try { return File.GetAttributes(path); }
        catch (FileNotFoundException) { return null; }
        catch (DirectoryNotFoundException) { return null; }
    }

    private static bool PlainDirectory(string path, bool create)
    {
        var attributes = Attributes(path);
        if (!attributes.HasValue)
        {
            if (create) Directory.CreateDirectory(path);
            return create;
        }
        if ((attributes.Value & FileAttributes.Directory) == 0 || (attributes.Value & FileAttributes.ReparsePoint) != 0)
            throw new IOException(DesktopText.Get("native.install.folderLink", path));
        return true;
    }

    private static bool RegularFileExists(string path)
    {
        var attributes = Attributes(path);
        if (!attributes.HasValue) return false;
        if ((attributes.Value & (FileAttributes.Directory | FileAttributes.ReparsePoint)) != 0)
            throw new IOException(DesktopText.Get("native.install.fileLink", path));
        return true;
    }

    private sealed class PreparationWindow : Form
    {
        private readonly ProgressBar bar = new ProgressBar { Dock = DockStyle.Fill, Height = 10 };
        private readonly Label label = new Label { Dock = DockStyle.Top, Height = 40, Font = new Font("Microsoft YaHei UI", 10) };

        public PreparationWindow()
        {
            Text = DesktopText.Name;
            Icon = System.Drawing.Icon.ExtractAssociatedIcon(Application.ExecutablePath);
            ClientSize = new Size(388, 96);
            FormBorderStyle = FormBorderStyle.FixedDialog;
            StartPosition = FormStartPosition.CenterScreen;
            ControlBox = false;
            Padding = new Padding(20, 12, 20, 24);
            Controls.Add(bar);
            Controls.Add(label);
        }

        public void ShowClosing()
        {
            label.Text = DesktopText.Get("native.install.closingOld");
            bar.Style = ProgressBarStyle.Marquee;
            Application.DoEvents();
        }

        public void UpdateProgress(int done, int total)
        {
            label.Text = DesktopText.Get("native.install.preparing", DesktopText.Name);
            bar.Style = ProgressBarStyle.Blocks;
            bar.Maximum = total;
            bar.Value = done;
            Application.DoEvents();
        }
    }
}
