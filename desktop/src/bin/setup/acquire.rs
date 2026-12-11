//! Closing the running desktop host and keeping it out while its files are replaced.
use std::{
    path::Path,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
    thread::{self, JoinHandle},
    time::{Duration, Instant},
};

use lumine2_desktop::{
    failure::{Failure, Result},
    text, win,
};
use windows::{
    core::{BOOL, HRESULT},
    Win32::{
        Foundation::{CloseHandle, ERROR_ACCESS_DENIED, HWND, LPARAM, WPARAM},
        System::{
            ProcessStatus::EnumProcesses,
            RemoteDesktop::ProcessIdToSessionId,
            Threading::{GetCurrentProcessId, OpenProcess, PROCESS_QUERY_LIMITED_INFORMATION, PROCESS_NAME_FORMAT, QueryFullProcessImageNameW},
        },
        UI::WindowsAndMessaging::{
            EnumWindows, GetWindowTextW, GetWindowThreadProcessId, IsWindowVisible, PostMessageW, WM_CLOSE,
        },
    },
};

use super::Progress;

/// How long the installer waits for the old host to leave.
const WAIT: Duration = Duration::from_millis(45_000);
const PROTOCOL: &str = "lumine2-windows-panel/1";

/// The desktop host's mutex, held: while this lives, the host of this installation cannot start.
pub struct Locked {
    /// Held for what dropping it does.
    _held: win::Instance,
}

/// Marks the end of the task that stops an old host's panel, however it ends.
struct Finished(Arc<AtomicBool>);

impl Drop for Finished {
    fn drop(&mut self) {
        self.0.store(true, Ordering::SeqCst);
    }
}

fn elevation() -> Failure {
    Failure::new(Failure::ELEVATION, text::get("native.install.closeElevation", &[]))
}

fn denied(error: &windows::core::Error) -> bool {
    error.code() == HRESULT::from_win32(ERROR_ACCESS_DENIED.0)
}

/// Asks the desktop host of this installation to leave when `may_close` allows it, then holds its
/// mutex. Without that permission a running host is reported and nothing is touched.
pub fn close_and_lock(name: &str, executable: &Path, may_close: bool, origin: &str, progress: &mut dyn Progress) -> Result<Locked> {
    // What refuses an ordinary process here is a host that runs elevated.
    let mutex = match win::Instance::open_or_create(name) {
        Ok(mutex) => mutex,
        Err(error) if denied(&error) && may_close => return Err(elevation()),
        Err(error) => return Err(Failure::new("System.UnauthorizedAccessException", error.to_string())),
    };
    if try_acquire(&mutex, Duration::ZERO)? {
        return Ok(Locked { _held: mutex });
    }
    if !may_close {
        return Err(Failure::io(text::get("native.install.closeFirst", &[])));
    }

    progress.waiting();
    let start = Instant::now();
    let mut next_request = 0;
    let mut acquired = false;
    let cancel = Arc::new(AtomicBool::new(false));
    let mut panel_shutdown: Option<(JoinHandle<()>, Arc<AtomicBool>)> = None;
    let outcome = (|| -> Result<()> {
        while start.elapsed() < WAIT {
            let processes = find_desktop_processes(executable);
            if !acquired && start.elapsed().as_millis() >= next_request {
                let requested = request_window_close(&processes)?;
                // Older desktops may omit the Origin header on exit. Give their window a
                // chance first, then use the same panel's normal shutdown endpoint.
                if requested && panel_shutdown.is_none() && start.elapsed().as_millis() >= 1200 {
                    panel_shutdown = Some(stop_legacy_panel(executable.parent().unwrap_or(Path::new("")), origin, &cancel));
                }
                next_request = start.elapsed().as_millis() + 1000;
            }
            let stopped = panel_shutdown.as_ref().map_or(true, |(_, done)| done.load(Ordering::SeqCst));
            if acquired && processes.is_empty() && stopped {
                return Ok(());
            }
            if !acquired {
                acquired = try_acquire(&mutex, Duration::from_millis(200))?;
            } else {
                win::pump(Duration::from_millis(120));
            }
            progress.waiting();
        }
        Err(Failure::timeout(text::get("native.install.closeTimeout", &[])))
    })();
    cancel.store(true, Ordering::SeqCst);
    outcome.map(|()| Locked { _held: mutex })
}

/// `WaitOne` on the mutex: abandoned counts as acquired, a refusal asks for elevation.
fn try_acquire(mutex: &win::Instance, timeout: Duration) -> Result<bool> {
    match win::wait(mutex.handle(), timeout) {
        win::Wait::Acquired | win::Wait::Abandoned => Ok(true),
        win::Wait::Denied => Err(elevation()),
        win::Wait::Timeout | win::Wait::Quit => Ok(false),
    }
}

/// The processes of this session that run this executable.
fn find_desktop_processes(executable: &Path) -> Vec<u32> {
    let mut matches = Vec::new();
    let mut session = 0u32;
    if unsafe { ProcessIdToSessionId(GetCurrentProcessId(), &mut session) }.is_err() {
        return matches;
    }
    let mut ids = vec![0u32; 4096];
    let mut listed = 0u32;
    loop {
        // SAFETY: the list is as long as its size in bytes says, and only written to.
        let listed_ok = unsafe { EnumProcesses(ids.as_mut_ptr(), (ids.len() * 4) as u32, &mut listed).is_ok() };
        if !listed_ok {
            return matches;
        }
        if (listed as usize) < ids.len() * 4 {
            break;
        }
        ids.resize(ids.len() * 2, 0);
    }
    let executable = win::fold(&executable.to_string_lossy());
    for &process in &ids[..listed as usize / 4] {
        let mut owner = 0u32;
        if unsafe { ProcessIdToSessionId(process, &mut owner) }.is_err() || owner != session {
            continue;
        }
        let opened = unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, false, process) };
        let Ok(handle) = opened else { continue };
        let mut path = vec![0u16; 32768];
        let mut length = path.len() as u32;
        // SAFETY: the buffer is sized by its own length, and only written to.
        let found = unsafe {
            QueryFullProcessImageNameW(handle, PROCESS_NAME_FORMAT(0), windows::core::PWSTR(path.as_mut_ptr()), &mut length).is_ok()
        };
        unsafe {
            let _ = CloseHandle(handle);
        }
        if found && win::fold(&String::from_utf16_lossy(&path[..length as usize])) == executable {
            matches.push(process);
        }
    }
    matches
}

/// Asks each of the host's windows to close, as the close button would.
fn request_window_close(processes: &[u32]) -> Result<bool> {
    struct Seen {
        processes: Vec<u32>,
        requested: bool,
        denied: bool,
    }
    unsafe extern "system" fn visit(window: HWND, state: LPARAM) -> BOOL {
        let seen = &mut *(state.0 as *mut Seen);
        let mut process = 0u32;
        GetWindowThreadProcessId(window, Some(&mut process));
        // Game overlays are a separate window and shut down with their client process.
        if !seen.processes.contains(&process) || !IsWindowVisible(window).as_bool() {
            return BOOL(1);
        }
        let mut title = [0u16; 128];
        let length = GetWindowTextW(window, &mut title) as usize;
        // The product's fixed name, which is what the window was looked up under before; a host
        // whose window carries the translated name is not found by this.
        if length == 0 || String::from_utf16_lossy(&title[..length]) != text::BRAND {
            return BOOL(1);
        }
        match unsafe { PostMessageW(Some(window), WM_CLOSE, WPARAM(0), LPARAM(0)) } {
            Ok(()) => seen.requested = true,
            Err(error) => {
                if denied(&error) {
                    seen.denied = true;
                }
            }
        }
        BOOL(1)
    }
    if processes.is_empty() {
        return Ok(false);
    }
    let mut seen = Seen { processes: processes.to_vec(), requested: false, denied: false };
    let _ = unsafe { EnumWindows(Some(visit), LPARAM(&mut seen as *mut Seen as isize)) };
    if seen.denied && !seen.requested {
        return Err(elevation());
    }
    Ok(seen.requested)
}

/// Stops the panel of a host that is too old to stop it itself. Whatever goes wrong here is not
/// reported: the host may already have stopped its panel.
fn stop_legacy_panel(root: &Path, origin: &str, cancel: &Arc<AtomicBool>) -> (JoinHandle<()>, Arc<AtomicBool>) {
    let done = Arc::new(AtomicBool::new(false));
    let (cancel, finished, root, origin) = (cancel.clone(), done.clone(), root.to_path_buf(), origin.to_owned());
    let handle = thread::spawn(move || {
        let _finished = Finished(finished);
        let client = |seconds| {
            reqwest::blocking::Client::builder()
                .no_proxy()
                .redirect(reqwest::redirect::Policy::none())
                .timeout(Duration::from_secs(seconds))
                .build()
        };
        let Ok(http) = client(2) else { return };
        let Ok(response) = http.get(format!("{origin}/api/identity")).send() else { return };
        let Ok(body) = response.text() else { return };
        // A longer answer than this is not one of ours.
        if body.chars().count() >= 4096 || cancel.load(Ordering::SeqCst) {
            return;
        }
        let Ok(identity) = serde_json::from_str::<serde_json::Value>(&body) else { return };
        let field = |key: &str| identity.get(key).and_then(serde_json::Value::as_str);
        if !field("package").is_some_and(|package| win::fold(package) == win::fold(&root.to_string_lossy()))
            || field("protocol") != Some(PROTOCOL)
            || cancel.load(Ordering::SeqCst)
        {
            return;
        }
        let Ok(http) = client(30) else { return };
        let _ = http
            .post(format!("{origin}/api/panel/shutdown"))
            .header("Origin", &origin)
            .header("X-Lumine2-Panel", PROTOCOL)
            .header("Content-Type", "application/json")
            .body("{}")
            .send();
    });
    (handle, done)
}
