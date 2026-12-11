//! Release checks and installer downloads from the project's GitHub Releases.
use std::{
    fmt,
    fs::{self, File},
    io::{Read, Write},
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
    time::{Duration, Instant},
};

use reqwest::{
    blocking::{Client, Response},
    header::ACCEPT,
    Url,
};
use serde::Deserialize;
use sha2::{Digest, Sha256};

use crate::{text, Failure};

const REPOSITORY: &str = "zaodonganqi/Lumine2-desktop";
const RELEASES: &str = "https://api.github.com/repos/zaodonganqi/Lumine2-desktop/releases";
const INSTALLER_NAME: &str = ".lumine2-update.exe";
const PAGE_SIZE: usize = 30;
/// GitHub sends release downloads to its own storage hosts. A redirect chain may only end there.
const DOWNLOAD_HOSTS: [&str; 4] = [
    "github.com",
    "release-assets.githubusercontent.com",
    "objects.githubusercontent.com",
    "github-releases.githubusercontent.com",
];

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub struct Version([u32; 3]);

impl Version {
    /// The version in `launcher/version.txt`, baked in by `build.rs`.
    pub fn current() -> Version {
        Version::parse(env!("LUMINE_VERSION")).expect("LUMINE_VERSION")
    }

    fn parse(text: &str) -> Option<Version> {
        let parts: Vec<&str> = text.split('.').collect();
        if parts.len() != 3 {
            return None;
        }
        let mut numbers = [0; 3];
        for (slot, part) in numbers.iter_mut().zip(parts) {
            if part.is_empty() || !part.bytes().all(|byte| byte.is_ascii_digit()) {
                return None;
            }
            *slot = part.parse().ok()?;
        }
        Some(Version(numbers))
    }

    /// The release right above this one, as the unattended check pretends to find.
    pub fn next_patch(self) -> Version {
        Version([self.0[0], self.0[1], self.0[2] + 1])
    }

    /// Release tags look like `v1.2.3`. Drafts, pre-releases and anything else are ignored.
    fn from_tag(tag: &str) -> Option<Version> {
        Version::parse(tag.strip_prefix('v').unwrap_or(tag))
    }
}

impl fmt::Display for Version {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(formatter, "{}.{}.{}", self.0[0], self.0[1], self.0[2])
    }
}

/// A release whose Windows x64 installer can be downloaded and verified.
#[derive(Clone, Debug)]
pub struct Available {
    pub version: Version,
    pub url: Url,
    pub sha256: String,
    pub size: u64,
}

pub struct Updater {
    http: Client,
    installer: PathBuf,
    temporary: PathBuf,
}

impl Available {
    /// A stand-in for the unattended check, which drives the progress bar without a download.
    pub fn sample(version: Version, size: u64) -> Available {
        Available {
            version,
            url: Url::parse("https://github.com/zaodonganqi/Lumine2-desktop/releases/download/sample/Lumine2-Desktop-windows-x64.exe")
                .expect("static URL"),
            sha256: String::new(),
            size,
        }
    }
}

/// The five minutes a check may take. The window ends it early when it closes.
pub struct Budget {
    cancel: Arc<AtomicBool>,
    until: Instant,
}

impl Budget {
    pub fn new(cancel: Arc<AtomicBool>) -> Budget {
        Budget { cancel, until: Instant::now() + Duration::from_secs(5 * 60) }
    }

    fn check(&self) -> Result<(), Failure> {
        if self.cancel.load(Ordering::SeqCst) || Instant::now() > self.until {
            return Err(Failure::cancelled());
        }
        Ok(())
    }
}

#[derive(Deserialize, Default)]
struct Release {
    #[serde(rename = "tag_name", default)]
    tag: String,
    #[serde(rename = "published_at", default)]
    published: String,
    #[serde(default)]
    draft: bool,
    #[serde(default)]
    assets: Vec<Asset>,
}

#[derive(Deserialize, Default)]
struct Asset {
    #[serde(default)]
    name: String,
    #[serde(default)]
    size: i64,
    #[serde(default)]
    digest: String,
    #[serde(rename = "browser_download_url", default)]
    url: String,
}

impl Updater {
    pub fn new(root: &Path) -> Result<Updater, Failure> {
        let http = Client::builder()
            .timeout(Duration::from_secs(45))
            .user_agent(format!("Lumine2-Desktop/{}", Version::current()))
            .build()?;
        Ok(Updater {
            http,
            installer: root.join(INSTALLER_NAME),
            temporary: root.join("data").join("tmp").join(format!("{INSTALLER_NAME}.part")),
        })
    }

    /// The newest published release above `current` that carries a usable installer.
    pub fn find(&self, current: Version, budget: &Budget) -> Result<Option<Available>, Failure> {
        let mut best: Option<Available> = None;
        let mut newest = current;
        for page in 1.. {
            budget.check()?;
            let response = self
                .http
                .get(RELEASES)
                .query(&[("per_page", PAGE_SIZE.to_string()), ("page", page.to_string())])
                .header(ACCEPT, "application/vnd.github+json")
                .header("X-GitHub-Api-Version", "2022-11-28")
                .send()
                .map_err(http)?;
            ensure_success(&response)?;
            let body = response.text().map_err(http)?;
            let releases: Option<Vec<Release>> =
                serde_json::from_str(&body).map_err(|error| Failure::new("System.ArgumentException", error.to_string()))?;
            let releases = releases.ok_or_else(|| Failure::io(text::get("native.updater.invalidReleases", &[])))?;

            for release in &releases {
                if release.draft || release.published.is_empty() {
                    continue;
                }
                let Some(version) = Version::from_tag(&release.tag) else {
                    continue;
                };
                if version <= current {
                    continue;
                }
                if version > newest {
                    newest = version;
                }
                if best.as_ref().is_some_and(|best| version <= best.version) {
                    continue;
                }
                best = release
                    .assets
                    .iter()
                    .find_map(|asset| windows_asset(version, &release.tag, asset));
            }
            if releases.len() < PAGE_SIZE {
                break;
            }
        }
        if best.is_none() && newest > current {
            return Err(Failure::io(text::get("native.updater.assetMissing", &[&newest.to_string()])));
        }
        Ok(best)
    }

    /// Downloads the installer into the package folder, unless a verified copy is already there.
    pub fn download(&self, update: &Available, progress: &mut dyn FnMut(u64), budget: &Budget) -> Result<(), Failure> {
        if matches(&self.installer, update) {
            progress(update.size);
            return Ok(());
        }
        if let Some(folder) = self.temporary.parent() {
            fs::create_dir_all(folder)?;
        }
        let result = self.transfer(update, progress, budget);
        if self.temporary.exists() {
            let _ = fs::remove_file(&self.temporary);
        }
        result
    }

    fn transfer(&self, update: &Available, progress: &mut dyn FnMut(u64), budget: &Budget) -> Result<(), Failure> {
        let mut response = self.http.get(update.url.clone()).send().map_err(http)?;
        ensure_success(&response)?;
        let source = response.url();
        let trusted = source.scheme() == "https" && source.port().is_none()
            && source.host_str().is_some_and(|host| DOWNLOAD_HOSTS.contains(&host));
        if !trusted {
            return Err(Failure::io(text::get("native.updater.invalidUrl", &[])));
        }
        if response.content_length().is_some_and(|length| length != update.size) {
            return Err(Failure::io(text::get("native.updater.sizeMismatch", &[])));
        }

        let mut file = File::create(&self.temporary)?;
        let mut buffer = [0u8; 128 * 1024];
        let (mut done, mut percent) = (0u64, -1i64);
        loop {
            // The client's own timeout ends the five-minute budget as well, so it counts as a cancel.
            let count = response.read(&mut buffer).map_err(|error| {
                // The blocking client reports its own timeout through the stream.
                if error.kind() == std::io::ErrorKind::TimedOut {
                    Failure::cancelled()
                } else {
                    Failure::http(error.to_string())
                }
            })?;
            if count == 0 {
                break;
            }
            done += count as u64;
            if done > update.size {
                return Err(Failure::io(text::get("native.updater.sizeMismatch", &[])));
            }
            file.write_all(&buffer[..count])?;
            let next = (100 * done / update.size) as i64;
            if next == percent {
                continue;
            }
            percent = next;
            budget.check()?;
            progress(done);
        }
        drop(file);

        if !matches(&self.temporary, update) {
            return Err(Failure::io(text::get("native.updater.badDigest", &[])));
        }
        budget.check()?;
        // Replaces an older copy that no longer verifies.
        fs::rename(&self.temporary, &self.installer)?;
        Ok(())
    }

    /// The downloaded installer, checked again right before it is started.
    pub fn installer(&self, update: &Available) -> Result<PathBuf, Failure> {
        if !matches(&self.installer, update) {
            return Err(Failure::io(text::get("native.updater.badFile", &[])));
        }
        Ok(self.installer.clone())
    }
}

fn ensure_success(response: &Response) -> Result<(), Failure> {
    if !response.status().is_success() {
        return Err(Failure::http(format!("{} {}", response.status(), response.url())));
    }
    Ok(())
}

fn http(error: reqwest::Error) -> Failure {
    if error.is_timeout() {
        Failure::cancelled()
    } else {
        Failure::http(error.to_string())
    }
}

/// Accepts only the installer this project publishes, at the address GitHub documents for it.
fn windows_asset(version: Version, tag: &str, asset: &Asset) -> Option<Available> {
    if asset.size <= 0 || !is_digest(&asset.digest) || !is_installer_name(&asset.name) {
        return None;
    }
    let url = Url::parse(&asset.url).ok()?;
    if url.scheme() != "https"
        || !url.host_str().is_some_and(|host| host.eq_ignore_ascii_case("github.com"))
        || url.port().is_some()
        || !url.username().is_empty()
        || url.password().is_some()
        || url.query().is_some()
        || url.fragment().is_some()
    {
        return None;
    }
    let path = format!("/{REPOSITORY}/releases/download/{tag}/{}", asset.name);
    if unescape(url.path()) != path {
        return None;
    }
    Some(Available { version, url, sha256: asset.digest["sha256:".len()..].to_string(), size: asset.size as u64 })
}

/// `sha256:` followed by 64 hex digits, the digest GitHub records for every uploaded asset.
fn is_digest(digest: &str) -> bool {
    digest.strip_prefix("sha256:").is_some_and(|hex| hex.len() == 64 && hex.bytes().all(|byte| byte.is_ascii_hexdigit()))
}

/// `Lumine2-Desktop[-<version>]-windows-x64.exe`.
fn is_installer_name(name: &str) -> bool {
    let Some(rest) = name.strip_prefix("Lumine2-Desktop-") else {
        return false;
    };
    match rest.split_once("-windows-x64.exe") {
        None => rest == "windows-x64.exe",
        Some((version, suffix)) => suffix.is_empty() && Version::parse(version).is_some(),
    }
}

/// Decodes `%XX` escapes the way `Uri.UnescapeDataString` does before the path is compared.
fn unescape(text: &str) -> String {
    let bytes = text.as_bytes();
    let mut decoded = Vec::with_capacity(bytes.len());
    let mut index = 0;
    while index < bytes.len() {
        let pair = bytes.get(index + 1..index + 3).and_then(|pair| {
            let pair = std::str::from_utf8(pair).ok()?;
            u8::from_str_radix(pair, 16).ok()
        });
        match pair {
            Some(byte) if bytes[index] == b'%' => {
                decoded.push(byte);
                index += 3;
            }
            _ => {
                decoded.push(bytes[index]);
                index += 1;
            }
        }
    }
    String::from_utf8_lossy(&decoded).into_owned()
}

fn matches(path: &Path, update: &Available) -> bool {
    let Ok(mut file) = File::open(path) else {
        return false;
    };
    let Ok(meta) = file.metadata() else {
        return false;
    };
    if meta.len() != update.size {
        return false;
    }
    let mut sha = Sha256::new();
    let mut buffer = vec![0u8; 256 * 1024];
    loop {
        match file.read(&mut buffer) {
            Ok(0) => break,
            Ok(count) => sha.update(&buffer[..count]),
            Err(_) => return false,
        }
    }
    let digest: String = sha.finalize().iter().map(|byte| format!("{byte:02x}")).collect();
    digest.eq_ignore_ascii_case(&update.sha256)
}
