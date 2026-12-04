using System;
using System.IO;
using System.Net;
using System.Net.Http;
using System.Security.Cryptography;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;

internal sealed class ReleaseUpdate : IDisposable
{
    private const string Repository = "zaodonganqi/Lumine2-desktop";
    private const string Releases = "https://api.github.com/repos/" + Repository + "/releases";
    private const string InstallerName = ".lumine2-update.exe";
    private const int PageSize = 30;
    private readonly HttpClient http;
    private readonly string installer, temporary;

    internal sealed class Asset
    {
        public string name { get; set; }
        public long size { get; set; }
        public string digest { get; set; }
        public string browser_download_url { get; set; }
    }

    private sealed class Release
    {
        public string tag_name { get; set; }
        public string published_at { get; set; }
        public bool draft { get; set; }
        public Asset[] assets { get; set; }
    }

    internal sealed class Available
    {
        public Version Version;
        public Uri Url;
        public string Sha256;
        public long Size;
    }

    internal ReleaseUpdate(string root, HttpMessageHandler handler = null)
    {
        installer = Path.Combine(root, InstallerName);
        temporary = Path.Combine(root, "data", "tmp", InstallerName + ".part");
        ServicePointManager.SecurityProtocol |= SecurityProtocolType.Tls12;
        http = handler == null ? new HttpClient() : new HttpClient(handler);
        http.Timeout = TimeSpan.FromSeconds(45);
        http.DefaultRequestHeaders.UserAgent.ParseAdd("Lumine2-Desktop/" + LauncherBrand.Version);
    }

    internal async Task<Available> FindAsync(Version current, CancellationToken token)
    {
        Available best = null;
        Version newest = current;
        var json = new JavaScriptSerializer();
        for (int page = 1; ; page++)
        {
            Release[] releases;
            using (var request = new HttpRequestMessage(HttpMethod.Get, Releases + "?per_page=" + PageSize + "&page=" + page))
            {
                request.Headers.Add("Accept", "application/vnd.github+json");
                request.Headers.Add("X-GitHub-Api-Version", "2022-11-28");
                using (var response = await http.SendAsync(request, token))
                {
                    response.EnsureSuccessStatusCode();
                    releases = json.Deserialize<Release[]>(await response.Content.ReadAsStringAsync());
                }
            }
            if (releases == null) throw new IOException(DesktopText.Get("native.updater.invalidReleases"));

            foreach (var release in releases)
            {
                Version version;
                if (release.draft || String.IsNullOrEmpty(release.published_at) ||
                    !Regex.IsMatch(release.tag_name ?? "", @"^v?\d+\.\d+\.\d+$") ||
                    !Version.TryParse(release.tag_name.TrimStart('v'), out version) || version <= current)
                    continue;
                if (version > newest) newest = version;
                if (best != null && version <= best.Version) continue;
                foreach (var asset in release.assets ?? new Asset[0])
                {
                    var candidate = WindowsAsset(version, release.tag_name, asset);
                    if (candidate == null) continue;
                    best = candidate;
                    break;
                }
            }
            if (releases.Length < PageSize) break;
        }
        if (best == null && newest > current)
            throw new IOException(DesktopText.Get("native.updater.assetMissing", newest));
        return best;
    }

    private static Available WindowsAsset(Version version, string tag, Asset asset)
    {
        if (asset.size <= 0 || !Regex.IsMatch(asset.digest ?? "", @"^sha256:[a-fA-F0-9]{64}$") ||
            !Regex.IsMatch(asset.name ?? "", @"^Lumine2-Desktop(?:-\d+\.\d+\.\d+)?-windows-x64\.exe$"))
            return null;
        Uri uri;
        string path = "/" + Repository + "/releases/download/" + tag + "/" + asset.name;
        if (!Uri.TryCreate(asset.browser_download_url, UriKind.Absolute, out uri) ||
            uri.Scheme != Uri.UriSchemeHttps || uri.Host != "github.com" || !uri.IsDefaultPort ||
            uri.UserInfo.Length != 0 || uri.Query.Length != 0 || uri.Fragment.Length != 0 ||
            Uri.UnescapeDataString(uri.AbsolutePath) != path)
            return null;
        return new Available { Version = version, Url = uri, Sha256 = asset.digest.Substring(7), Size = asset.size };
    }

    internal async Task DownloadAsync(Available update, Action<long> progress, CancellationToken token)
    {
        if (await Task.Run(() => Matches(installer, update), token))
        {
            progress(update.Size);
            return;
        }
        Directory.CreateDirectory(Path.GetDirectoryName(temporary));
        try
        {
            using (var response = await http.GetAsync(update.Url, HttpCompletionOption.ResponseHeadersRead, token))
            {
                response.EnsureSuccessStatusCode();
                Uri source = response.RequestMessage.RequestUri;
                if (source.Scheme != Uri.UriSchemeHttps || !source.IsDefaultPort ||
                    (source.Host != "github.com" && source.Host != "release-assets.githubusercontent.com" &&
                     source.Host != "objects.githubusercontent.com" && source.Host != "github-releases.githubusercontent.com"))
                    throw new IOException(DesktopText.Get("native.updater.invalidUrl"));
                if (response.Content.Headers.ContentLength.HasValue &&
                    response.Content.Headers.ContentLength.Value != update.Size)
                    throw new IOException(DesktopText.Get("native.updater.sizeMismatch"));

                using (var input = await response.Content.ReadAsStreamAsync())
                using (var file = new FileStream(temporary, FileMode.Create, FileAccess.Write, FileShare.None, 65536, true))
                {
                    var buffer = new byte[128 * 1024];
                    long done = 0, percent = -1;
                    int count;
                    while ((count = await input.ReadAsync(buffer, 0, buffer.Length, token)) > 0)
                    {
                        done += count;
                        if (done > update.Size) throw new IOException(DesktopText.Get("native.updater.sizeMismatch"));
                        await file.WriteAsync(buffer, 0, count, token);
                        long nextPercent = 100 * done / update.Size;
                        if (nextPercent == percent) continue;
                        percent = nextPercent;
                        progress(done);
                    }
                }
            }
            if (!await Task.Run(() => Matches(temporary, update), token))
                throw new IOException(DesktopText.Get("native.updater.badDigest"));
            token.ThrowIfCancellationRequested();
            if (File.Exists(installer)) File.Replace(temporary, installer, null);
            else File.Move(temporary, installer);
        }
        finally
        {
            if (File.Exists(temporary)) File.Delete(temporary);
        }
    }

    internal string GetInstaller(Available update)
    {
        if (!Matches(installer, update))
            throw new IOException(DesktopText.Get("native.updater.badFile"));
        return installer;
    }

    private static bool Matches(string path, Available update)
    {
        if (!File.Exists(path)) return false;
        using (var file = File.OpenRead(path))
        using (var sha = SHA256.Create())
        {
            return file.Length == update.Size &&
                String.Equals(BitConverter.ToString(sha.ComputeHash(file)).Replace("-", ""),
                              update.Sha256, StringComparison.OrdinalIgnoreCase);
        }
    }

    public void Dispose()
    {
        http.Dispose();
    }
}
