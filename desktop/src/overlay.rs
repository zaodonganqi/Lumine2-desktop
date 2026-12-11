//! The game log overlay: a borderless, click-through window that never takes the focus, follows the
//! bottom-left corner of the game window and is clipped to the panels the page draws.
//!
//! It runs in two ways. The game client starts it with `--game-overlay <window>` and feeds it log
//! lines over stdin. The unattended UI check opens a second one inside its own process to look at it.

use std::{
    cell::RefCell,
    io::{self, BufRead, Write},
    path::{Path, PathBuf},
    process::ExitCode,
    sync::{
        atomic::{AtomicBool, AtomicI32, Ordering},
        Arc, Mutex,
    },
    time::Duration,
};

use serde::Deserialize;
use webview2_com::{
    Microsoft::Web::WebView2::Win32::{
        ICoreWebView2NavigationCompletedEventArgs, ICoreWebView2WebMessageReceivedEventArgs, COREWEBVIEW2_HOST_RESOURCE_ACCESS_KIND_DENY, ICoreWebView2_4,
    },
    NavigationCompletedEventHandler, NewWindowRequestedEventHandler, WebMessageReceivedEventHandler,
};
use windows::{
    core::{HSTRING, Interface},
    Win32::{
        Foundation::{COLORREF, RECT},
        Graphics::Gdi::{ClientToScreen, CombineRgn, CreateRectRgn, CreateRoundRectRgn, DeleteObject, GetWindowRgn, PtInRegion,
            RedrawWindow, SetWindowRgn, HGDIOBJ, RDW_ERASE, RDW_INVALIDATE, RDW_UPDATENOW, RGN_OR},
        UI::{
            HiDpi::{GetDpiForWindow, SetThreadDpiAwarenessContext, DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2},
            WindowsAndMessaging::{
                GetClientRect, GetForegroundWindow, GetLayeredWindowAttributes, GetWindowLongW, IsWindow, IsWindowVisible,
                SetLayeredWindowAttributes, SetWindowLongW, SetWindowPos, SetTimer, GWL_EXSTYLE, HWND_TOPMOST,
                LWA_ALPHA, SWP_DEFERERASE, SWP_FRAMECHANGED, SWP_NOACTIVATE, SWP_NOMOVE, SWP_NOSIZE,
                SWP_NOZORDER, SWP_SHOWWINDOW, WS_EX_ACCEPTFILES, WS_EX_APPWINDOW, WS_EX_LAYERED,
                WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW, WS_EX_TRANSPARENT,
            },
        },
    },
};

use crate::{bridge, panel, runtime, script, text, win, Failure, Result};
use crate::win::Rect;

const LABEL: &str = "overlay";
const HOST: &str = "lumine2-overlay.local";
/// Written to stdout once the page is up; the game client waits for it.
pub const READY: &str = "Game log overlay ready.";
const OBJECTS_AS_TEXT: &str = "(() => { const host = window.chrome && window.chrome.webview; if (!host) return; \
    const post = host.postMessage.bind(host); \
    host.postMessage = message => post(typeof message === 'string' ? message : JSON.stringify(message)); })()";
// 520 wide and 4px from the game window edge follow the OneDragon HUD defaults.
const WIDTH: i32 = 520;
const HEIGHT: i32 = 460;
const INSET: i32 = 4;
const VALUES: usize = 5;
const MAX_PANELS: usize = 4;
const MAX_LINE: usize = 128 * 1024;
/// Click-through, no focus, no taskbar or Alt-Tab entry: what the game needs from the overlay.
pub const REQUIRED: u32 = WS_EX_LAYERED.0 | WS_EX_TRANSPARENT.0 | WS_EX_NOACTIVATE.0 | WS_EX_TOOLWINDOW.0;

/// Panel skeleton copied from OneDragon: 80% near-black body, 4px dark-gray border, 8px corners,
/// 34px signature-yellow title bar, INFO green bar and Consolas text.
pub const PANEL_STYLE: &str = "(() => { const panel = document.querySelector('.overlay-thoughts'); if (!panel) return false; \
    const frame = getComputedStyle(panel), heading = getComputedStyle(panel.querySelector('.overlay-heading'));\
    return frame.borderTopWidth === '4px' && frame.borderTopColor === 'rgb(50, 50, 50)' && \
    frame.backgroundColor === 'rgba(13, 13, 13, 0.8)' && frame.borderTopLeftRadius === '8px' && \
    heading.backgroundColor === 'rgb(255, 212, 0)' && heading.color === 'rgb(13, 13, 13)' && \
    panel.querySelector('.overlay-heading').getBoundingClientRect().height === 34 && \
    getComputedStyle(panel.querySelector('.overlay-bar')).backgroundColor === 'rgb(106, 209, 146)' && \
    getComputedStyle(panel.querySelector('p')).fontFamily.startsWith('Consolas'); })()";

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct Panel {
    left: i32,
    top: i32,
    right: i32,
    bottom: i32,
    diameter: i32,
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct Layout {
    /// The page's viewport, in CSS pixels.
    width: i32,
    height: i32,
    panels: Vec<Panel>,
}

/// What the page, the frame timer and the stdin reader share.
struct Shared {
    /// The game window, or none for the in-process check.
    target: win::Window,
    page: String,
    data: PathBuf,
    hwnd: Mutex<Option<win::Window>>,
    window: Mutex<Option<tauri::Window>>,
    web: Mutex<Option<tauri::Webview>>,
    page_ready: AtomicBool,
    feed_ended: AtomicBool,
    exit_code: AtomicI32,
    pending: Mutex<Option<String>>,
    layout: Mutex<Option<Layout>>,
    /// `None` until the overlay is first placed.
    last: Mutex<Option<Rect>>,
    /// Set when the game window is gone or the feed ended: the frame timer has nothing left to do.
    stopped: AtomicBool,
    page_locale: Mutex<String>,
}

pub struct Overlay {
    shared: Arc<Shared>,
    window: tauri::Window,
    page: tauri::Webview,
    hwnd: win::Window,
}

/// The overlay as its own process, attached to the game window `target`.
pub fn run(root: &Path, target: i64) -> ExitCode {
    // The overlay measures and places its window in real pixels at every display scale, as the
    // thread of the C# host did; the rest of the process stays as unaware as the main window.
    unsafe { SetThreadDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2) };
    let data = panel::data_folder(root);
    // Tauri would put up its own dialog; a game must never see one.
    if !runtime::installed() {
        return give_up(&Failure::runtime_missing());
    }
    let app = match tauri::Builder::default().build(tauri::generate_context!()) {
        Ok(app) => app,
        Err(error) => return give_up(&error.into()),
    };
    let overlay = match open(app.handle(), root, &data, win::Window(target as isize)) {
        Ok(overlay) => overlay,
        Err(error) => return give_up(&error),
    };

    let fed = overlay.shared.clone();
    std::thread::spawn(move || feed(fed));
    let (shared, window, hwnd) = (overlay.shared.clone(), overlay.window.clone(), overlay.hwnd.get());
    TIMER.with(|slot| {
        *slot.borrow_mut() = Some(Box::new(move || {
            if !shared.stopped.load(Ordering::SeqCst) {
                let _ = place(&shared, &window, hwnd);
            }
        }))
    });
    if unsafe { SetTimer(None, 0, 75, Some(tick)) } == 0 {
        return give_up(&Failure::new("System.ComponentModel.Win32Exception", "SetTimer"));
    }

    app.run(|_, _| {});
    ExitCode::from(overlay.shared.exit_code.load(Ordering::SeqCst) as u8)
}

fn give_up(error: &Failure) -> ExitCode {
    say(
        &mut io::stderr(),
        &text::get("native.overlayError", &[error.message()]),
    );
    ExitCode::from(1)
}

fn say(output: &mut impl Write, line: &str) {
    let _ = output.write_all(line.as_bytes());
    let _ = output.write_all(b"\n");
    let _ = output.flush();
}

/// Creates the overlay window and wires its page. It is up at once, off the screen; it moves to the
/// game window only while that is in front.
pub fn open(app: &tauri::AppHandle, root: &Path, data: &Path, target: win::Window) -> Result<Overlay> {
    // Only the in-process visual check can share the main panel's profile.
    let profile = if target.is_none() { "webview2-profile" } else { "webview2-overlay-profile" };
    let page = format!("https://{HOST}/index.html?view=game-overlay&locale={}", text::locale());
    let address: tauri::Url = page.parse().map_err(tauri::Error::InvalidUrl)?;
    let shared = Arc::new(Shared {
        target,
        page,
        data: data.to_path_buf(),
        hwnd: Mutex::new(None),
        window: Mutex::new(None),
        web: Mutex::new(None),
        page_ready: AtomicBool::new(false),
        feed_ended: AtomicBool::new(false),
        exit_code: AtomicI32::new(0),
        pending: Mutex::new(None),
        layout: Mutex::new(None),
        last: Mutex::new(None),
        stopped: AtomicBool::new(false),
        page_locale: Mutex::new(text::locale()),
    });

    // An opaque, dark window with a transparent page over it, as the form and its WebView2 control
    // were: the page paints its 80% panel body over the window's own colour, never over the game.
    let window = tauri::WindowBuilder::new(app, LABEL)
        .title(text::get("native.overlayTitle", &[]))
        .decorations(false)
        .shadow(false)
        .skip_taskbar(true)
        .visible(false)
        .focused(false)
        .focusable(false)
        .background_color(tauri::window::Color(13, 13, 13, 255))
        .resizable(false)
        .maximizable(false)
        .minimizable(false)
        .always_on_top(true)
        .build()?;
    // Real pixels: the thread of the overlay's own process is per-monitor DPI aware, so no scale applies.
    window.set_size(tauri::PhysicalSize::new(WIDTH as u32, HEIGHT as u32))?;
    window.set_position(tauri::PhysicalPosition::new(-2400, -1200))?;
    let hwnd = win::Window::from(window.hwnd()?);
    // The window colour has to lie under the page. The page's own windows keep the frame from
    // painting there once they exist, so it is painted now.
    unsafe { RedrawWindow(Some(hwnd.get()), None, None, RDW_INVALIDATE | RDW_ERASE | RDW_UPDATENOW) }.ok()?;

    let expected = address.clone();
    let page = window.add_child(
        tauri::WebviewBuilder::new(LABEL, bridge::blank()?)
            .data_directory(data.join(profile))
            .transparent(true)
            .devtools(false)
            .focused(false)
            // The framework's own message handler fails on anything but a string, and WebView2 then
            // stops before this host's handler. The page's one object message, the panel layout,
            // therefore travels as its JSON text.
            .initialization_script(OBJECTS_AS_TEXT)
            // The WebView2 control came with neither: no framework drop target, no extra Chromium switches.
            .disable_drag_drop_handler()
            .additional_browser_args("")
            // Nothing but the overlay page loads here.
            .on_navigation(move |url| *url == expected)
            .auto_resize(),
        tauri::PhysicalPosition::new(0, 0),
        window.inner_size()?,
    )?;
    {
        let mut placed = shared.hwnd.lock().unwrap_or_else(|error| error.into_inner());
        *placed = Some(hwnd);
    }
    *shared.window.lock().unwrap_or_else(|error| error.into_inner()) = Some(window.clone());
    *shared.web.lock().unwrap_or_else(|error| error.into_inner()) = Some(page.clone());

    // Up at once, off the screen, as the form was from `Application.Run`: a hidden window renders
    // nothing, so the page would never report where its panels are.
    window.show()?;

    // Clicks pass through to the game. Tauri adds the layered style for that but never switches it on.
    window.set_ignore_cursor_events(true)?;
    enforce(hwnd);

    let resized = shared.clone();
    window.on_window_event(move |event| {
        if let tauri::WindowEvent::Resized(_) = event {
            if let Err(message) = region(&resized) {
                fail(&resized, message);
            }
        }
    });

    let (wired, heard) = (shared.clone(), shared.clone());
    let (folder, address) = (root.join("panel").join("web"), shared.page.clone());
    script::on(&page, move |core| {
        let mut token = Default::default();
        unsafe {
            bridge::defaults(core, false)?;
            // The page is served straight from the package, like the C# host's folder mapping.
            core.cast::<ICoreWebView2_4>()?.SetVirtualHostNameToFolderMapping(
                &HSTRING::from(HOST),
                &HSTRING::from(folder.to_string_lossy().as_ref()),
                COREWEBVIEW2_HOST_RESOURCE_ACCESS_KIND_DENY,
            )?;

            core.add_NewWindowRequested(
                &NewWindowRequestedEventHandler::create(Box::new(|_, request| {
                    request.map_or(Ok(()), |request| request.SetHandled(true))
                })),
                &mut token,
            )?;
            core.add_NavigationCompleted(
                &NavigationCompletedEventHandler::create(Box::new(move |_, completed| {
                    completed.map_or(Ok(()), |completed| loaded(&wired, &completed))
                })),
                &mut token,
            )?;
            core.add_WebMessageReceived(
                &WebMessageReceivedEventHandler::create(Box::new(move |_, message| {
                    message.map_or(Ok(()), |message| received(&heard, &message))
                })),
                &mut token,
            )?;
            core.Navigate(&HSTRING::from(address))?;
        }
        Ok(())
    })?;

    Ok(Overlay { shared, window, page, hwnd })
}

impl Overlay {
    /// Brings the window up, off the screen, for the in-process visual check.
    pub fn show(&self) -> Result<()> {
        self.window.show()?;
        enforce(self.hwnd);
        Ok(())
    }

    pub fn close(&self) {
        let _ = self.window.destroy();
    }

    /// The ex-style bits the game relies on.
    pub fn styles(&self) -> u32 {
        unsafe { GetWindowLongW(self.hwnd.get(), GWL_EXSTYLE) as u32 }
    }

    /// Width of the page's viewport, in physical pixels.
    pub fn client_width(&self) -> Result<i32> {
        Ok(self.client()?.width())
    }

    /// The panels' bounding boxes in window pixels, page order.
    pub fn panels(&self) -> Result<Vec<Rect>> {
        let layout = self.shared.layout.lock().unwrap_or_else(|error| error.into_inner());
        let layout = layout.as_ref().ok_or_else(|| Failure::invalid("游戏浮窗还没有报告面板位置。"))?;
        let client = self.client()?;
        Ok(layout.panels.iter().map(|panel| scaled(panel, layout, client.width(), client.height())).collect())
    }

    /// Checks that the window is cut to the panels and nothing else, and that its alpha is whole.
    pub fn check_region(&self) -> Result<()> {
        let panels = self.panels()?;
        unsafe {
            let region = CreateRectRgn(0, 0, 0, 0);
            let inside = |x: i32, y: i32| PtInRegion(region, x, y).as_bool();
            let mut problem = if region.is_invalid() || GetWindowRgn(self.hwnd.get(), region).0 == 0 {
                Some(String::from("窗口区域不可读。"))
            } else {
                None
            };
            let mut previous: Option<Rect> = None;
            for (index, bounds) in panels.iter().enumerate() {
                // Each panel is kept; the row above it, its squared-off corner and the gap to the
                // panel above are not.
                let (x, y) = (bounds.left + bounds.width() / 2, bounds.top + bounds.height() / 2);
                let gap = previous.as_ref().filter(|previous| bounds.top - previous.bottom >= 2);
                let found = if !inside(x, y) {
                    "面板内部被裁掉"
                } else if inside(x, bounds.top - 1) {
                    "面板上方未裁掉"
                } else if inside(bounds.left, bounds.top) {
                    "面板圆角未裁掉"
                } else if inside(bounds.right, y) {
                    "面板右侧未裁掉"
                } else if gap.is_some_and(|gap| index > 0 && inside(x, (bounds.top + gap.bottom) / 2)) {
                    "面板之间未留缝"
                } else {
                    ""
                };
                if problem.is_none() && !found.is_empty() {
                    problem = Some(format!(
                        "{found}（面板 {index}，{{X={},Y={},Width={},Height={}}}）",
                        bounds.left,
                        bounds.top,
                        bounds.width(),
                        bounds.height()
                    ));
                }
                previous = Some(*bounds);
            }
            let _ = DeleteObject(HGDIOBJ(region.0));
            if let Some(problem) = problem {
                return Err(Failure::invalid(format!("游戏浮窗没有按面板的实际大小裁剪。{problem}")));
            }

            let (mut key, mut opacity, mut flags) = (COLORREF(0), 0u8, LWA_ALPHA);
            if !GetLayeredWindowAttributes(self.hwnd.get(), Some(&mut key), Some(&mut opacity), Some(&mut flags)).is_ok()
                || opacity != 255
                || !flags.contains(LWA_ALPHA)
            {
                return Err(Failure::invalid("游戏浮窗的半透明样式未生效。"));
            }
        }
        Ok(())
    }

    /// Waits until the page reports `condition` is true, as the C# host polled it.
    pub fn wait_for(&self, condition: &str) -> Result<()> {
        for _ in 0..40 {
            if self.shared.page_ready.load(Ordering::SeqCst)
                && self.shared.layout.lock().unwrap_or_else(|error| error.into_inner()).is_some()
                && matches!(script::execute(&self.page, condition.to_string()), Ok(answer) if answer == "true")
            {
                return Ok(());
            }
            if !win::delay(Duration::from_millis(100)) {
                return Err(Failure::cancelled());
            }
        }
        Err(Failure::invalid(format!("游戏浮窗验收未达到预期状态：{condition}")))
    }

    /// Sends a feed line to the page.
    pub fn post(&self, message: String) -> Result<()> {
        tell(&self.page, message)
    }

    /// Narrows the window for the long-content capture, and cuts it to the panels again.
    pub fn resize(&self, width: f64) -> Result<()> {
        self.window.set_size(tauri::PhysicalSize::new(width as u32, HEIGHT as u32))?;
        // The page follows only from inside the event loop, which the in-process check runs before.
        self.page.set_size(self.window.inner_size()?)?;
        region(&self.shared).map_err(Failure::invalid)
    }

    /// Waits for the panel entrance animation, then writes what the page shows.
    pub fn capture(&self, file: &Path) -> Result<()> {
        win::delay(Duration::from_millis(320)).then_some(()).ok_or_else(Failure::cancelled)?;
        script::capture(&self.page, file)
    }

    fn client(&self) -> Result<Rect> {
        win::client_rect(self.hwnd.get()).map(|(client, _)| client).ok_or_else(|| Failure::new("Tauri.Error", "The overlay window is gone."))
    }
}

/// Hands one JSON message to the page.
fn tell(page: &tauri::Webview, message: String) -> Result<()> {
    script::on(page, move |core| {
        unsafe { core.PostWebMessageAsJson(&HSTRING::from(message)) }.map_err(Failure::from)
    })
}

thread_local! {
    static TIMER: RefCell<Option<Box<dyn FnMut()>>> = const { RefCell::new(None) };
}

unsafe extern "system" fn tick(_: windows::Win32::Foundation::HWND, _: u32, _: usize, _: u32) {
    TIMER.with(|slot| {
        if let Some(tick) = slot.borrow_mut().as_mut() {
            tick();
        }
    });
}

/// Reads the log lines the game client writes and keeps the newest one for the next frame.
fn feed(shared: Arc<Shared>) {
    let mut input = io::stdin().lock();
    let mut line = Vec::new();
    loop {
        line.clear();
        match input.read_until(b'\n', &mut line) {
            Ok(0) => break,
            Ok(_) => {
                let text = String::from_utf8_lossy(&line);
                let text = text.trim_end_matches(['\r', '\n']);
                if text.encode_utf16().count() <= MAX_LINE {
                    *shared.pending.lock().unwrap_or_else(|error| error.into_inner()) = Some(text.to_string());
                }
            }
            Err(error) => {
                say(&mut io::stderr(), &error.to_string());
                break;
            }
        }
    }
    shared.feed_ended.store(true, Ordering::SeqCst);
}

/// One frame of the overlay timer: follow the game window, hand the newest log line to the page.
fn place(shared: &Shared, window: &tauri::Window, hwnd: windows::Win32::Foundation::HWND) -> Result<()> {
    // The game client is the pipe owner. Its exit closes the overlay even if the game window still exists.
    if shared.feed_ended.load(Ordering::SeqCst) || !unsafe { IsWindow(Some(shared.target.get())) }.as_bool() {
        // The slot still holds the closure that is running, so it only learns to do nothing more.
        shared.stopped.store(true, Ordering::SeqCst);
        return Ok(window.close()?);
    }
    let layout_ready = shared.layout.lock().unwrap_or_else(|error| error.into_inner()).is_some();
    if !shared.page_ready.load(Ordering::SeqCst) || !layout_ready {
        return Ok(());
    }

    let next = bounds(shared.target);
    let page = shared.web.lock().unwrap_or_else(|error| error.into_inner()).clone();
    let Some(page) = page else {
        return Ok(());
    };
    let mut last = shared.last.lock().unwrap_or_else(|error| error.into_inner());
    if next != *last {
        match next {
            None => window.hide()?,
            Some(rect) => {
                if last.is_none() {
                    // The user can change language while the overlay is hidden behind the control panel.
                    refresh_language(shared, window, &page)?;
                }
                window.show()?;
                enforce(win::Window::from(hwnd));
                unsafe {
                    SetWindowPos(hwnd, Some(HWND_TOPMOST), rect.left, rect.top, rect.width(), rect.height(), SWP_NOACTIVATE | SWP_SHOWWINDOW | SWP_DEFERERASE)?;
                }
            }
        }
        *last = next;
    }
    drop(last);

    let newest = shared.pending.lock().unwrap_or_else(|error| error.into_inner()).take();
    if let Some(newest) = newest {
        tell(&page, newest)?;
    }
    Ok(())
}

/// Where the overlay belongs: the bottom-left of the game window's client area. `None` when another
/// window is in front, or the game window is too small to show it.
fn bounds(target: win::Window) -> Option<Rect> {
    let target = target.get();
    if unsafe { GetForegroundWindow() } != target {
        return None;
    }
    let (mut viewport, mut origin) = (RECT::default(), windows::Win32::Foundation::POINT::default());
    unsafe {
        GetClientRect(target, &mut viewport).ok()?;
        if !ClientToScreen(target, &mut origin).as_bool() {
            return None;
        }
    }
    let dpi = unsafe { GetDpiForWindow(target) }.max(96) as i32;
    let (width, height) = (viewport.right, viewport.bottom);
    if width < 240 * dpi / 96 || height < 200 * dpi / 96 {
        return None;
    }
    let inset = INSET * dpi / 96;
    let shown = (HEIGHT * dpi / 96).min(height - 2 * inset);
    Some(Rect {
        left: origin.x + inset,
        top: origin.y + height - inset - shown,
        right: origin.x + inset + (WIDTH * dpi / 96).min(width - 2 * inset),
        bottom: origin.y + height - inset,
    })
}

fn refresh_language(shared: &Shared, window: &tauri::Window, page: &tauri::Webview) -> Result<()> {
    text::use_saved_locale(&shared.data);
    let locale = text::locale();
    {
        let mut current = shared.page_locale.lock().unwrap_or_else(|error| error.into_inner());
        if *current == locale {
            return Ok(());
        }
        *current = locale.clone();
    }
    window.set_title(&text::get("native.overlayTitle", &[]))?;
    tell(page, serde_json::json!({ "channel": "locale", "locale": locale }).to_string())
}

/// Tauri rebuilds the ex-style from its own flags whenever they change, so the bits it does not
/// know are put back, the taskbar bit it does add is taken out again, and the layered window is
/// switched on. The frame takes no dropped files either.
///
/// The C# form also kept its children out of its own painting; that must not be copied here. The
/// colour under the page is this window's own painting, so it has to stay allowed everywhere.
fn enforce(hwnd: win::Window) {
    let hwnd = hwnd.get();
    unsafe {
        let extended = GetWindowLongW(hwnd, GWL_EXSTYLE) as u32;
        let wanted = (extended | REQUIRED) & !(WS_EX_APPWINDOW.0 | WS_EX_ACCEPTFILES.0);
        if extended != wanted {
            let _ = SetWindowLongW(hwnd, GWL_EXSTYLE, wanted as i32);
            let _ = SetWindowPos(
                hwnd,
                None,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
            );
        }
        // Without this call a layered window is never drawn.
        let _ = SetLayeredWindowAttributes(hwnd, COLORREF(0), 255, LWA_ALPHA);
    }
}

/// Cuts the window to the panels, so the gaps between them never cover the game.
fn region(shared: &Shared) -> std::result::Result<(), String> {
    let failed = || text::get("native.overlayShapeFailed", &[]);
    let layout = shared.layout.lock().unwrap_or_else(|error| error.into_inner()).clone();
    let Some(layout) = layout else {
        return Ok(());
    };
    let hwnd = shared.hwnd.lock().unwrap_or_else(|error| error.into_inner()).ok_or_else(failed)?;
    let mut client = RECT::default();
    unsafe {
        GetClientRect(hwnd.get(), &mut client).map_err(|_| failed())?;
    }
    if client.right < 1 || client.bottom < 1 {
        return Ok(());
    }
    let (width, height) = (client.right, client.bottom);

    unsafe {
        let union = CreateRectRgn(0, 0, 0, 0);
        if union.is_invalid() {
            return Err(failed());
        }
        let mut valid = true;
        for panel in &layout.panels {
            let bounds = scaled(panel, &layout, width, height);
            let diameter = panel.diameter * width / layout.width;
            let diameter = diameter.max(2).min(bounds.width().min(bounds.height()));
            let shape = CreateRoundRectRgn(bounds.left, bounds.top, bounds.right, bounds.bottom, diameter, diameter);
            valid = !shape.is_invalid() && CombineRgn(Some(union), Some(union), Some(shape), RGN_OR).0 != 0;
            if !shape.is_invalid() {
                let _ = DeleteObject(HGDIOBJ(shape.0));
            }
        }
        let visible = IsWindowVisible(hwnd.get()).as_bool();
        if valid && SetWindowRgn(hwnd.get(), Some(union), visible) != 0 {
            return Ok(());
        }
        let _ = DeleteObject(HGDIOBJ(union.0));
    }
    Err(failed())
}

/// A panel's box in window pixels. WebView2 reports CSS pixels; the actual client size scales them
/// at the target window's DPI.
fn scaled(panel: &Panel, layout: &Layout, width: i32, height: i32) -> Rect {
    Rect {
        left: panel.left * width / layout.width,
        top: panel.top * height / layout.height,
        right: (panel.right * width + layout.width - 1) / layout.width,
        bottom: (panel.bottom * height + layout.height - 1) / layout.height,
    }
}

unsafe fn loaded(shared: &Shared, completed: &ICoreWebView2NavigationCompletedEventArgs) -> windows::core::Result<()> {
    unsafe {
        let mut success = windows::core::BOOL::default();
        completed.IsSuccess(&mut success)?;
        if !success.as_bool() {
            let mut status = Default::default();
            completed.WebErrorStatus(&mut status)?;
            fail(shared, text::get("native.overlayLoadFailed", &[&bridge::error_name(status)]));
        }
        Ok(())
    }
}

unsafe fn received(shared: &Shared, message: &ICoreWebView2WebMessageReceivedEventArgs) -> windows::core::Result<()> {
    let own_page = unsafe { bridge::string(|out| message.Source(out)) }.as_deref() == Some(shared.page.as_str());
    if !own_page {
        return Ok(());
    }
    // The layout arrives as the text of its JSON (see `OBJECTS_AS_TEXT`); anything else is as WebView2 prints it.
    let json = unsafe { bridge::string(|out| message.TryGetWebMessageAsString(out)) }
        .filter(|text| text.starts_with('{'))
        .or_else(|| unsafe { bridge::string(|out| message.WebMessageAsJson(out)) })
        .unwrap_or_default();
    if json == "\"overlay:ready\"" {
        if !shared.page_ready.swap(true, Ordering::SeqCst) && !shared.target.is_none() {
            say(&mut io::stdout(), READY);
        }
        return Ok(());
    }
    if json.encode_utf16().count() > 512 || !json.starts_with('{') {
        return Ok(());
    }
    let Some(layout) = parse(&json) else {
        return Ok(());
    };
    *shared.layout.lock().unwrap_or_else(|error| error.into_inner()) = Some(layout);
    // WebView2 swallows errors raised by its event handlers, so fail visibly instead of keeping the
    // previous window shape.
    if let Err(message) = region(shared) {
        fail(shared, message);
    }
    Ok(())
}

/// The layout the page publishes: its viewport and, per panel, left, top, right, bottom and corner
/// diameter in CSS pixels. Anything that does not fit the contract is dropped.
fn parse(json: &str) -> Option<Layout> {
    #[derive(Deserialize)]
    struct Message {
        channel: String,
        width: i32,
        height: i32,
        panels: Option<Vec<i32>>,
    }
    let message: Message = serde_json::from_str(json).ok()?;
    if message.channel != "overlay:layout"
        || message.width <= 0
        || message.width > 4096
        || message.height <= 0
        || message.height > 4096
    {
        return None;
    }
    let values = message.panels?;
    if values.len() < VALUES || values.len() % VALUES != 0 || values.len() > VALUES * MAX_PANELS {
        return None;
    }
    let page = Layout {
        width: message.width,
        height: message.height,
        panels: values
            .chunks_exact(VALUES)
            .map(|values| Panel {
                left: values[0],
                top: values[1],
                right: values[2],
                bottom: values[3],
                diameter: values[4],
            })
            .collect(),
    };
    let fits = |panel: &Panel| {
        panel.left >= 0
            && panel.top >= 0
            && panel.left < panel.right
            && panel.top < panel.bottom
            && panel.right <= page.width
            && panel.bottom <= page.height
            && panel.diameter >= 2
    };
    page.panels.iter().all(fits).then_some(page)
}

/// Reports a dead overlay on stderr and closes it.
fn fail(shared: &Shared, message: String) {
    shared.exit_code.store(1, Ordering::SeqCst);
    say(&mut io::stderr(), &text::get("native.overlayError", &[&message]));
    if let Some(window) = shared.window.lock().unwrap_or_else(|error| error.into_inner()).as_ref() {
        let _ = window.destroy();
    }
}
