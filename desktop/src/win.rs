//! Raw Windows pieces the desktop programs need around Tauri: wide strings, message boxes,
//! the message pump that keeps windows alive while startup blocks, label text as the old
//! host's text renderer wrote it, elevation and the single-instance mutex.
use std::{
    ffi::OsStr,
    fs::{self, OpenOptions},
    os::windows::ffi::OsStrExt,
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicBool, Ordering},
        mpsc::{self, Receiver},
    },
    time::{Duration, Instant},
};
use windows::{
    core::{w, PCWSTR, PWSTR},
    Win32::{
        Foundation::{
            CloseHandle, ERROR_ACCESS_DENIED, ERROR_ALREADY_EXISTS, HANDLE, HWND, LPARAM, LRESULT, POINT, RECT, WAIT_ABANDONED, WAIT_FAILED,
            WAIT_OBJECT_0, WAIT_TIMEOUT, WPARAM,
        },
        Graphics::Gdi::{
            ClientToScreen, CreateFontIndirectW, DeleteObject, DrawTextExW, SelectObject, DEFAULT_CHARSET, DRAW_TEXT_FORMAT,
            DRAWTEXTPARAMS, FW_NORMAL, HDC, HGDIOBJ, LOGFONTW,
        },
        Security::{GetTokenInformation, TokenElevation, TOKEN_ELEVATION, TOKEN_QUERY},
        System::{
            Diagnostics::Debug::{FormatMessageW, FORMAT_MESSAGE_FROM_SYSTEM, FORMAT_MESSAGE_IGNORE_INSERTS},
            LibraryLoader::GetModuleFileNameW,
            SystemInformation::GetLocalTime,
            Threading::{CreateMutexW, GetCurrentProcess, OpenProcessToken, ReleaseMutex},
        },
        UI::{
            Shell::{DefSubclassProc, ShellExecuteExW, SEE_MASK_NOASYNC, SHELLEXECUTEINFOW, SetWindowSubclass},
            WindowsAndMessaging::{
                DispatchMessageW, GetClientRect, MessageBoxW, MsgWaitForMultipleObjects, PeekMessageW, SW_SHOWNORMAL,
                TranslateMessage, IDYES, MB_ICONERROR, MB_ICONQUESTION, MB_YESNO, MSG, PM_REMOVE, QS_ALLINPUT, WM_QUIT, WM_STYLECHANGED,
            },
        },
    },
};

/// A wide, NUL-terminated copy of `text` for Win32 calls.
pub fn wide(text: &str) -> Vec<u16> {
    OsStr::new(text).encode_wide().chain(std::iter::once(0)).collect()
}

/// The system's own words for a Windows error code, as a `Win32Exception` reported them.
pub fn system_message(code: u32) -> String {
    let mut buffer = [0u16; 1024];
    let length = unsafe {
        FormatMessageW(
            FORMAT_MESSAGE_FROM_SYSTEM | FORMAT_MESSAGE_IGNORE_INSERTS,
            None,
            code,
            0,
            PWSTR(buffer.as_mut_ptr()),
            buffer.len() as u32,
            None,
        )
    };
    if length == 0 {
        return format!("Unknown error (0x{code:08X})");
    }
    let message = String::from_utf16_lossy(&buffer[..length as usize]);
    message.trim_end().to_owned()
}

/// The font the old text renderer asked GDI for to draw a label of `points` points in `face`: its
/// height is the points in pixels at the window's dpi, rounded up, and the rest is left to GDI.
pub fn font(face: &str, points: i32, dpi: u32) -> LOGFONTW {
    let mut name = [0u16; 32];
    for (slot, unit) in name.iter_mut().zip(face.encode_utf16()) {
        *slot = unit;
    }
    LOGFONTW {
        lfHeight: -(points * dpi as i32 + 71) / 72,
        lfWeight: FW_NORMAL.0 as i32,
        lfCharSet: DEFAULT_CHARSET,
        lfFaceName: name,
        ..Default::default()
    }
}

/// Writes `text` into `bounds` with `font` the way the text renderer wrote a label's text, leaving
/// `margins` free on the left and the right of it. Returns the height of what was written or, with
/// `DT_CALCRECT`, measured.
///
/// # Safety
///
/// `dc` must be a device context that is alive for the call.
pub unsafe fn draw_text(
    dc: HDC,
    text: &mut [u16],
    bounds: &mut RECT,
    description: &LOGFONTW,
    flags: DRAW_TEXT_FORMAT,
    margins: (i32, i32),
) -> i32 {
    let font = unsafe { CreateFontIndirectW(description) };
    if font.is_invalid() {
        return 0;
    }
    let parameters = DRAWTEXTPARAMS {
        cbSize: std::mem::size_of::<DRAWTEXTPARAMS>() as u32,
        iTabLength: 0,
        iLeftMargin: margins.0,
        iRightMargin: margins.1,
        uiLengthDrawn: 0,
    };
    let previous = unsafe { SelectObject(dc, HGDIOBJ(font.0)) };
    let height = unsafe { DrawTextExW(dc, text, bounds, flags, Some(&parameters)) }.max(0);
    unsafe {
        SelectObject(dc, previous);
        let _ = DeleteObject(HGDIOBJ(font.0));
    }
    height
}

/// A window handle as a plain number. `HWND` itself may not cross threads; this can.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Window(pub isize);

impl Window {
    pub fn from(window: HWND) -> Window {
        Window(window.0 as isize)
    }

    pub fn get(self) -> HWND {
        HWND(self.0 as *mut _)
    }

    pub fn is_none(self) -> bool {
        self.0 == 0
    }
}

/// Dispatches window messages for up to `pause`, so windows stay responsive while the main thread
/// waits for work that ran on a worker thread. Returns false once the thread is told to quit.
pub fn pump(pause: Duration) -> bool {
    unsafe {
        let end = Instant::now() + pause;
        loop {
            let mut message = MSG::default();
            while PeekMessageW(&mut message, None, 0, 0, PM_REMOVE).as_bool() {
                if message.message == WM_QUIT {
                    return false;
                }
                let _ = TranslateMessage(&message);
                DispatchMessageW(&message);
            }
            let left = end.saturating_duration_since(Instant::now());
            if left.is_zero() {
                return true;
            }
            let _ = MsgWaitForMultipleObjects(None, false, left.as_millis().min(u32::MAX as u128) as u32, QS_ALLINPUT);
        }
    }
}

/// Waits for a worker thread's result while keeping the windows alive.
pub fn receive<T>(result: Receiver<T>) -> Option<T> {
    loop {
        match result.try_recv() {
            Ok(value) => return Some(value),
            Err(mpsc::TryRecvError::Disconnected) => return None,
            Err(mpsc::TryRecvError::Empty) => {}
        }
        if !pump(Duration::from_millis(40)) {
            return None;
        }
    }
}

/// How waiting for a mutex ended.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Wait {
    /// The mutex is this thread's.
    Acquired,
    /// The mutex is this thread's; the process that held it did not let go.
    Abandoned,
    /// The time passed and it is still held elsewhere.
    Timeout,
    /// The system refused the wait: the mutex belongs to a process with more rights.
    Denied,
    /// The thread was told to quit.
    Quit,
}

/// Waits for a mutex for up to `timeout`, keeping the windows on this thread alive meanwhile.
pub fn wait(mutex: HANDLE, timeout: Duration) -> Wait {
    let end = Instant::now() + timeout;
    loop {
        // No time at all is still one look, as `WaitOne(0)` takes one.
        let left = end.saturating_duration_since(Instant::now());
        let outcome = unsafe {
            MsgWaitForMultipleObjects(Some(&[mutex]), false, left.as_millis().min(u32::MAX as u128) as u32, QS_ALLINPUT)
        };
        match outcome {
            WAIT_OBJECT_0 => return Wait::Acquired,
            WAIT_ABANDONED => return Wait::Abandoned,
            WAIT_TIMEOUT => return Wait::Timeout,
            // The mutex belongs to a process this one may not wait on.
            WAIT_FAILED => {
                let code = windows::core::Error::from_thread().code();
                return if code == windows::core::HRESULT::from_win32(ERROR_ACCESS_DENIED.0) { Wait::Denied } else { Wait::Quit };
            }
            // Otherwise a message came. The windows are served and the wait goes on.
            _ => {
                if !pump(Duration::ZERO) {
                    return Wait::Quit;
                }
            }
        }
    }
}

/// Runs `work` on a worker thread and pumps messages until it returns.
pub fn offload<T: Send + 'static>(work: impl FnOnce() -> T + Send + 'static) -> Option<T> {
    let (send, result) = mpsc::channel();
    std::thread::spawn(move || {
        let _ = send.send(work());
    });
    receive(result)
}

/// The pause the C# host took with `Task.Delay`, during which its window kept answering messages.
pub fn delay(duration: Duration) -> bool {
    let end = Instant::now() + duration;
    while end.saturating_duration_since(Instant::now()) > Duration::from_millis(20) {
        if !pump(Duration::from_millis(20)) {
            return false;
        }
    }
    true
}

pub fn ask(owner: Option<HWND>, text: &str, caption: &str) -> bool {
    let (text, caption) = (wide(text), wide(caption));
    unsafe { MessageBoxW(owner, PCWSTR::from_raw(text.as_ptr()), PCWSTR::from_raw(caption.as_ptr()), MB_YESNO | MB_ICONQUESTION) == IDYES }
}

pub fn inform(owner: Option<HWND>, text: &str, caption: &str, error: bool) {
    let (text, caption) = (wide(text), wide(caption));
    unsafe {
        let (text, caption) = (PCWSTR::from_raw(text.as_ptr()), PCWSTR::from_raw(caption.as_ptr()));
        let _ = MessageBoxW(owner, text, caption, if error { MB_ICONERROR } else { Default::default() });
    }
}

/// Two style bits a WinForms form had and a tao window lacks: its children are never painted over,
/// and the frame itself takes no dropped files (the page inside handles those).
pub fn formed(window: HWND) {
    const WS_CLIPCHILDREN: u32 = 0x0200_0000;
    const WS_EX_ACCEPTFILES: u32 = 0x0000_0010;
    restyle(window, 0x4c53, |style, extended| {
        *style |= WS_CLIPCHILDREN;
        *extended &= !WS_EX_ACCEPTFILES;
    });
}

/// Puts style bits back every time Tauri rebuilds a window's styles, which it does from its own
/// flags whenever they change (when the window is shown, for instance). `edit` receives the style
/// and the extended style as they are then and corrects them.
pub fn restyle(window: HWND, identifier: usize, edit: fn(&mut u32, &mut u32)) {
    use windows::Win32::UI::WindowsAndMessaging::{GetWindowLongW, SetWindowLongW, GWL_EXSTYLE, GWL_STYLE};
    static RESTYLING: AtomicBool = AtomicBool::new(false);

    fn apply(window: HWND, edit: fn(&mut u32, &mut u32)) {
        unsafe {
            let (mut style, mut extended) = (GetWindowLongW(window, GWL_STYLE) as u32, GetWindowLongW(window, GWL_EXSTYLE) as u32);
            (edit)(&mut style, &mut extended);
            let _ = SetWindowLongW(window, GWL_STYLE, style as i32);
            let _ = SetWindowLongW(window, GWL_EXSTYLE, extended as i32);
        }
    }

    unsafe extern "system" fn styled(window: HWND, message: u32, wparam: WPARAM, lparam: LPARAM, _: usize, edit: usize) -> LRESULT {
        let result = unsafe { DefSubclassProc(window, message, wparam, lparam) };
        // Changing the style again sends this message once more; that one is left alone.
        if message == WM_STYLECHANGED && !RESTYLING.swap(true, Ordering::SeqCst) {
            // The reference data carries the correction this window was given.
            apply(window, unsafe { std::mem::transmute::<usize, fn(&mut u32, &mut u32)>(edit) });
            RESTYLING.store(false, Ordering::SeqCst);
        }
        result
    }

    unsafe {
        let _ = SetWindowSubclass(window, Some(styled), identifier, edit as usize);
    }
    apply(window, edit);
}

/// The large window icon the C# form took from its executable, which the taskbar and Alt+Tab show.
/// A tao window has none of that size unless it is set; the small one comes from the system.
pub fn icons(window: HWND) {
    use std::os::windows::ffi::OsStrExt;
    use windows::Win32::{
        Foundation::{LPARAM, WPARAM},
        UI::{
            Shell::ExtractAssociatedIconW,
            WindowsAndMessaging::{SendMessageW, ICON_BIG, WM_SETICON},
        },
    };
    // The call takes a path buffer of this exact length, as its binding says.
    let name: Vec<u16> = match std::env::current_exe() {
        Ok(executable) => executable.as_os_str().encode_wide().take(127).collect(),
        Err(_) => return,
    };
    let mut path = [0u16; 128];
    path[..name.len()].copy_from_slice(&name);
    let mut index = 0;
    let large = unsafe { ExtractAssociatedIconW(None, &mut path, &mut index) };
    if !large.is_invalid() {
        // The window shows it until it is gone, so it is never freed.
        unsafe { SendMessageW(window, WM_SETICON, Some(WPARAM(ICON_BIG as usize)), Some(LPARAM(large.0 as isize))) };
    }
}

pub fn is_admin() -> bool {
    unsafe {
        let mut token = HANDLE::default();
        if OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &mut token).is_err() {
            return false;
        }
        let mut elevation = TOKEN_ELEVATION::default();
        let mut size = 0u32;
        let elevated = GetTokenInformation(
            token,
            TokenElevation,
            Some(&mut elevation as *mut TOKEN_ELEVATION as *mut _),
            std::mem::size_of::<TOKEN_ELEVATION>() as u32,
            &mut size,
        )
        .is_ok();
        let _ = CloseHandle(token);
        elevated && elevation.TokenIsElevated != 0
    }
}

/// Restarts this executable through UAC. `Err` carries the text to show; an empty text means the
/// user declined the prompt.
pub fn elevate(executable: &Path, root: &Path) -> Result<(), String> {
    let file = wide(&executable.to_string_lossy());
    let directory = wide(&root.to_string_lossy());
    let mut info = SHELLEXECUTEINFOW {
        cbSize: std::mem::size_of::<SHELLEXECUTEINFOW>() as u32,
        fMask: SEE_MASK_NOASYNC,
        lpVerb: w!("runas"),
        lpFile: PCWSTR::from_raw(file.as_ptr()),
        lpDirectory: PCWSTR::from_raw(directory.as_ptr()),
        nShow: SW_SHOWNORMAL.0,
        ..Default::default()
    };
    unsafe {
        if ShellExecuteExW(&mut info).is_ok() {
            return Ok(());
        }
        let error = windows::core::Error::from_thread();
        // ERROR_CANCELLED: the user closed the UAC prompt.
        if error.code() == windows::core::HRESULT::from_win32(1223) {
            return Err(String::new());
        }
        Err(system_message(error.code().0 as u32 & 0xFFFF))
    }
}

/// The running executable's folder, without a trailing separator, as the C# host resolved it.
pub fn root() -> PathBuf {
    let mut buffer = vec![0u16; 32768];
    let length = unsafe { GetModuleFileNameW(None, &mut buffer) } as usize;
    let file = String::from_utf16_lossy(&buffer[..length]);
    Path::new(&file).parent().map(|parent| parent.to_path_buf()).unwrap_or_default()
}

/// Owns the named mutex that marks one installation as open. Dropping it lets the next start through.
pub struct Instance(HANDLE);

impl Instance {
    /// The mutex that marks one installation as open.
    pub fn acquire(key: &str) -> Option<Instance> {
        Instance::open(&format!("Local\\Lumine2-{key}")).ok().flatten()
    }

    /// The mutex called `name`, opened or created and owned by nobody, as the installer needs the
    /// host's mutex: a refusal to open it is reported to the caller.
    pub fn open_or_create(name: &str) -> windows::core::Result<Instance> {
        let wide_name = wide(name);
        let handle = unsafe { CreateMutexW(None, false, PCWSTR::from_raw(wide_name.as_ptr())) }?;
        Ok(Instance(handle))
    }

    pub fn handle(&self) -> HANDLE {
        self.0
    }

    /// The mutex called `name`, held from here on. `Ok(None)` means another process already holds
    /// it; an error means the system refused, which is what happens to a process that is not
    /// elevated when the holder is.
    pub fn open(name: &str) -> windows::core::Result<Option<Instance>> {
        let name = wide(name);
        let handle = unsafe { CreateMutexW(None, true, PCWSTR::from_raw(name.as_ptr())) }?;
        let taken = unsafe { windows::Win32::Foundation::GetLastError() } == ERROR_ALREADY_EXISTS;
        if taken {
            unsafe {
                let _ = CloseHandle(handle);
            }
            return Ok(None);
        }
        Ok(Some(Instance(handle)))
    }
}

impl Drop for Instance {
    fn drop(&mut self) {
        unsafe {
            let _ = ReleaseMutex(self.0);
            let _ = CloseHandle(self.0);
        }
    }
}

/// The SHA-256 of the upper-cased package path, printed the way .NET's BitConverter does: upper-case
/// bytes joined by dashes. The installer derives the same key to find and close this process.
pub fn instance_key(path: &Path) -> String {
    use sha2::{Digest, Sha256};
    let digest = Sha256::digest(fold(&path.to_string_lossy()).as_bytes());
    digest.iter().map(|byte| format!("{byte:02X}")).collect::<Vec<_>>().join("-")
}

/// A name as Windows compares names: upper-cased one character at a time. A character that becomes
/// several in upper case, as `ß` does, is left as it is; so did the C# programs' comparisons.
pub fn fold(name: &str) -> String {
    name.chars()
        .map(|unit| {
            let mut upper = unit.to_uppercase();
            match (upper.next(), upper.next()) {
                (Some(single), None) => single,
                _ => unit,
            }
        })
        .collect()
}

#[derive(Clone, Copy, Default, Debug, PartialEq, Eq)]
pub struct Rect {
    pub left: i32,
    pub top: i32,
    pub right: i32,
    pub bottom: i32,
}

impl Rect {
    pub fn width(&self) -> i32 {
        self.right - self.left
    }
    pub fn height(&self) -> i32 {
        self.bottom - self.top
    }
}

/// Screen rectangle of a window's client area and its origin, in physical pixels.
pub fn client_rect(window: HWND) -> Option<(Rect, POINT)> {
    let mut rect = RECT::default();
    let mut origin = POINT::default();
    unsafe {
        GetClientRect(window, &mut rect).ok()?;
        if !ClientToScreen(window, &mut origin).as_bool() {
            return None;
        }
    }
    Some((
        Rect { left: rect.left, top: rect.top, right: rect.right, bottom: rect.bottom },
        origin,
    ))
}

pub fn now() -> String {
    let time = unsafe { GetLocalTime() };
    format!(
        "{:04}-{:02}-{:02} {:02}:{:02}:{:02}",
        time.wYear, time.wMonth, time.wDay, time.wHour, time.wMinute, time.wSecond
    )
}

/// Appends a failure to the desktop log the way the C# host printed its exceptions.
pub fn report(data: &Path, failure: &crate::Failure) {
    use std::io::Write;
    let _ = fs::create_dir_all(data.join("logs"));
    let log = OpenOptions::new().create(true).append(true).open(data.join("logs").join("desktop.log"));
    if let Ok(mut log) = log {
        let _ = writeln!(log, "{} {}", now(), failure);
    }
}
