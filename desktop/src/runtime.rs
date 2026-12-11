//! Finding the WebView2 Runtime and installing the Microsoft runtime when it is missing.
//!
//! Only the full one-click package can install it: either from the offline installer under
//! `runtime\webview2`, or by resuming the download from Microsoft when the package is the online
//! variant. The unattended UI check never installs anything.
use std::{
    fs::{self, File, OpenOptions},
    io::{Read, Seek, SeekFrom, Write},
    os::windows::process::CommandExt,
    path::Path,
    process::Command,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex,
    },
    time::{Duration, Instant},
};
use reqwest::{
    blocking::Client,
    header::{CONTENT_LENGTH, CONTENT_RANGE, RANGE},
};
use sha2::{Digest, Sha256};
use webview2_com::Microsoft::Web::WebView2::Win32::GetAvailableCoreWebView2BrowserVersionString;

use crate::{text, win, Failure};

const INSTALLER_NAME: &str = "MicrosoftEdgeWebView2RuntimeInstallerX64.exe";
// Keep the URL, byte count and digest in sync with tools/build_package.py.
const INSTALLER_URL: &str = "https://msedge.sf.dl.delivery.mp.microsoft.com/filestreamingservice/files/58f85fae-b5f5-4443-9b8d-6d4cf627d6f6/MicrosoftEdgeWebView2RuntimeInstallerX64.exe";
const INSTALLER_SHA256: &str = "45769d66809a9652050f8a91ab5329881b65cc4123fe7c733841deefbef91bf6";
const INSTALLER_SIZE: u64 = 294302984;
const BLOCK: u64 = 4 * 1024 * 1024;

/// Whether a WebView2 Runtime is registered for this user, before any webview asks for one.
pub fn installed() -> bool {
    let mut version = windows::core::PWSTR::null();
    let found = unsafe { GetAvailableCoreWebView2BrowserVersionString(windows::core::PCWSTR::null(), &mut version) };
    if !version.is_null() {
        unsafe { windows::Win32::System::Com::CoTaskMemFree(Some(version.as_ptr() as *const _)) };
    }
    found.is_ok()
}

/// Brings the runtime in place. `status` paints the start-up label; it only runs on the window thread.
pub fn open(
    root: &Path,
    data: &Path,
    scratch: &Path,
    owner: Option<windows::Win32::Foundation::HWND>,
    verification: bool,
    cancel: &Arc<AtomicBool>,
    status: &mut dyn FnMut(String),
) -> Result<(), Failure> {
    if installed() {
        return Ok(());
    }

    let installer = root.join("runtime").join("webview2").join(INSTALLER_NAME);
    let bundled = installer.is_file();
    let online = root.join("launcher").join("runtime_manifest.json").is_file();
    if (!bundled && !online) || verification {
        return Err(Failure::not_found(text::get("native.webviewMissing", &[])));
    }

    let prompt = text::get(
        if bundled { "native.webviewPromptBundled" } else { "native.webviewPromptDownload" },
        &[],
    );
    if !win::ask(owner, &prompt, &text::get("native.webviewTitle", &[])) {
        return Err(Failure::cancelled());
    }

    if !bundled {
        download(data, scratch, cancel, status)?;
    }

    status(text::get("native.webviewInstalling", &[]));
    let mut command = Command::new(&installer);
    command
        .args(["/silent", "/install"])
        .creation_flags(windows::Win32::System::Threading::CREATE_NO_WINDOW.0);
    let code = match win::offload(move || command.status()) {
        Some(Ok(status)) => status.code().unwrap_or(1),
        Some(Err(error)) => return Err(Failure::from(error)),
        None => return Err(Failure::cancelled()),
    };
    if code != 0 {
        return Err(Failure::invalid(text::get(
            "native.webviewInstallFailed",
            &[&code.to_string(), &installer.to_string_lossy()],
        )));
    }
    // The installer claimed success. Ask again, the way the C# host created its environment a second time.
    if !installed() {
        return Err(Failure::runtime_missing());
    }
    Ok(())
}

fn download(
    data: &Path,
    scratch: &Path,
    cancel: &Arc<AtomicBool>,
    status: &mut dyn FnMut(String),
) -> Result<(), Failure> {
    status(text::get("native.webviewChecking", &[]));
    let installer = data.join("webview2").join(INSTALLER_NAME);
    if matches(&installer) {
        return Ok(());
    }
    fs::create_dir_all(installer.parent().unwrap())?;

    let progress = Arc::new(Mutex::new(String::new()));
    let worker = {
        let (installer, partial, cancel, progress) = (
            installer.clone(),
            scratch.join(format!("{INSTALLER_NAME}.part")),
            cancel.clone(),
            progress.clone(),
        );
        std::thread::spawn(move || pull(&installer, &partial, &cancel, &progress))
    };

    // Keep the window answering while the worker pulls 4 MiB blocks, and repaint the label on change.
    let latest = || progress.lock().unwrap_or_else(|error| error.into_inner()).clone();
    let mut shown = latest();
    let mut alive = true;
    while !worker.is_finished() {
        let next = latest();
        if next != shown {
            shown = next.clone();
            status(next);
        }
        // Closing the window stops the download where it is; the worker ends with its current block.
        if cancel.load(Ordering::SeqCst) || !win::pump(Duration::from_millis(40)) {
            cancel.store(true, Ordering::SeqCst);
            alive = false;
            break;
        }
    }
    if !alive {
        return Err(Failure::cancelled());
    }
    status(latest());
    worker.join().unwrap_or_else(|_| Err(Failure::new("System.InvalidOperationException", "WebView2 下载线程意外结束。")))
}

fn pull(installer: &Path, partial: &Path, cancel: &AtomicBool, progress: &Mutex<String>) -> Result<(), Failure> {
    let label = |value: String| *progress.lock().unwrap_or_else(|error| error.into_inner()) = value;

    let work = || -> Result<(), Failure> {
        let client = Client::builder().timeout(Duration::from_secs(45)).build()?;

        let mut output = OpenOptions::new().read(true).write(true).create(true).open(partial)?;
        // The last write might have been interrupted. Resume at the last complete block.
        let mut offset = output.metadata()?.len();
        if offset != INSTALLER_SIZE {
            offset = if offset > INSTALLER_SIZE { 0 } else { offset - offset % BLOCK };
            output.set_len(offset)?;
        }
        output.seek(SeekFrom::Start(offset))?;
        while offset < INSTALLER_SIZE {
            if cancel.load(Ordering::SeqCst) {
                return Err(Failure::cancelled());
            }
            label(text::get("native.webviewDownloading", &[&(offset * 100 / INSTALLER_SIZE).to_string()]));
            let chunk = block(&client, offset, cancel)?;
            output.write_all(&chunk)?;
            offset += chunk.len() as u64;
        }
        drop(output);

        label(text::get("native.webviewVerifying", &[]));
        if !matches(partial) {
            // Drop the damaged file so the next attempt starts over.
            File::create(partial)?;
            return Err(Failure::invalid_data(text::get("native.webviewBadHash", &[])));
        }
        if cancel.load(Ordering::SeqCst) {
            return Err(Failure::cancelled());
        }
        // Replaces an older damaged installer in one step.
        fs::rename(partial, installer)?;
        Ok(())
    };

    // Network, file and range failures all become the one message that says the download can be
    // resumed; only a cancelled download keeps its own kind.
    match work() {
        Err(error) if !error.is_cancelled() => Err(Failure::download_failed(error.to_string())),
        other => other,
    }
}

enum BlockError {
    /// The server answered, but not with the block that was asked for.
    Range(String),
    /// Everything that is worth retrying.
    Network(String),
}

fn block(client: &Client, offset: u64, cancel: &AtomicBool) -> Result<Vec<u8>, Failure> {
    let end = offset.saturating_add(BLOCK).min(INSTALLER_SIZE) - 1;
    let mut attempt = 0;
    loop {
        match fetch(client, offset, end) {
            Ok(bytes) => return Ok(bytes),
            Err(BlockError::Range(message)) => return Err(Failure::invalid_data(message)),
            Err(BlockError::Network(error)) if attempt >= 2 => return Err(Failure::io(error)),
            Err(BlockError::Network(_)) => {}
        }
        let wake = Instant::now() + Duration::from_millis(1000u64 << attempt);
        while Instant::now() < wake {
            if cancel.load(Ordering::SeqCst) {
                return Err(Failure::cancelled());
            }
            std::thread::sleep(Duration::from_millis(40));
        }
        attempt += 1;
    }
}

fn fetch(client: &Client, offset: u64, end: u64) -> Result<Vec<u8>, BlockError> {
    let response = client
        .get(INSTALLER_URL)
        .header(RANGE, format!("bytes={offset}-{end}"))
        .send()
        .map_err(|error| BlockError::Network(error.to_string()))?;
    if !response.status().is_success() {
        return Err(BlockError::Network(format!("{} {}", response.status(), INSTALLER_URL)));
    }
    let range_error = || BlockError::Range(text::get("native.webviewRange", &[]));
    if response.status().as_u16() != 206 {
        return Err(range_error());
    }
    let reported = response
        .headers()
        .get(CONTENT_RANGE)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.strip_prefix("bytes "))
        .and_then(|value| value.split_once('/'))
        .and_then(|(span, total)| Some((span.split_once('-')?, total.parse::<u64>().ok()?)));
    match reported {
        Some(((from, to), total)) if total == INSTALLER_SIZE && from.parse() == Ok(offset) && to.parse() == Ok(end) => {}
        _ => return Err(range_error()),
    }
    let expected = (end - offset + 1) as usize;
    let short = || BlockError::Network(text::get("native.webviewShortRange", &[]));
    if let Some(length) = response.headers().get(CONTENT_LENGTH).and_then(|value| value.to_str().ok()) {
        if length.parse::<u64>() != Ok(expected as u64) {
            return Err(short());
        }
    }
    let mut bytes = Vec::with_capacity(expected);
    // One byte past the block tells a server that ignores the range apart from a short transfer.
    response
        .take(expected as u64 + 1)
        .read_to_end(&mut bytes)
        .map_err(|error| BlockError::Network(error.to_string()))?;
    if bytes.len() != expected {
        return Err(short());
    }
    Ok(bytes)
}

fn matches(installer: &Path) -> bool {
    let Ok(file) = File::open(installer) else {
        return false;
    };
    let Ok(meta) = file.metadata() else {
        return false;
    };
    if meta.len() != INSTALLER_SIZE {
        return false;
    }
    let mut file = file;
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
    digest.eq_ignore_ascii_case(INSTALLER_SHA256)
}
