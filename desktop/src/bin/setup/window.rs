//! The small window the installer shows while it prepares an installation: a line of text over a
//! progress bar, as the WinForms dialog it replaces. Both are the system's own controls; nothing
//! is drawn beyond the text, which is written the way the old label's text renderer wrote it.
use std::cell::Cell;

use lumine2_desktop::{text, win};
use windows::{
    core::{w, PCWSTR},
    Win32::{
        Foundation::{COLORREF, HWND, LPARAM, LRESULT, POINT, RECT, WPARAM},
        Graphics::Gdi::{
            BeginPaint, BitBlt, CreateCompatibleBitmap, CreateCompatibleDC, DeleteDC, DeleteObject, EndPaint, FillRect, GetMonitorInfoW,
            GetSysColor, GetSysColorBrush, MonitorFromPoint, RedrawWindow, SelectObject, SetBkMode, SetTextColor, COLOR_BTNFACE,
            COLOR_WINDOWTEXT, DT_CALCRECT, DT_EDITCONTROL, DT_HIDEPREFIX, DT_WORDBREAK, HBRUSH, HGDIOBJ, MONITORINFO,
            MONITOR_DEFAULTTONEAREST, PAINTSTRUCT, RDW_INVALIDATE, RDW_UPDATENOW, SRCCOPY, TRANSPARENT,
        },
        System::LibraryLoader::GetModuleHandleW,
        UI::{
            Controls::{PBM_SETMARQUEE, PBM_SETPOS, PBM_SETRANGE32, PBS_MARQUEE},
            HiDpi::GetDpiForWindow,
            Shell::{DefSubclassProc, SetWindowSubclass},
            WindowsAndMessaging::{
                CreateWindowExW, DefWindowProcW, DestroyWindow, GetClientRect, GetCursorPos, GetSystemMetrics, GetWindowTextLengthW,
                GetWindowTextW, IsZoomed, LoadCursorW, RegisterClassExW, SendMessageW, SetWindowTextW, ShowWindow, CS_DBLCLKS,
                IDC_ARROW, NCCALCSIZE_PARAMS, SM_CYCAPTION, SM_CXDLGFRAME, SW_HIDE, SW_SHOW, SW_SHOWNOACTIVATE, WINDOW_STYLE,
                WM_CLOSE, WM_NCCALCSIZE, WM_PAINT, WNDCLASSEXW, WS_CAPTION, WS_CHILD, WS_CLIPCHILDREN, WS_MAXIMIZEBOX, WS_MINIMIZEBOX,
                WS_VISIBLE, WS_EX_APPWINDOW, WS_EX_CONTROLPARENT, WS_EX_DLGMODALFRAME, WS_EX_NOACTIVATE, WS_EX_WINDOWEDGE,
            },
        },
    },
};

/// The dialog's client size in pixels. The process is not DPI aware, so Windows scales it as a
/// picture, as it did the form's.
const WIDTH: i32 = 388;
const HEIGHT: i32 = 96;
const FACE: &str = "Microsoft YaHei UI";
const POINTS: i32 = 10;
/// Where the text sits and where the bar fills, from the form's padding.
const PADDING: (i32, i32, i32, i32) = (20, 12, 20, 24);
const TEXT_HEIGHT: i32 = 40;
/// The room the text renderer left around a label's text: a quarter of the font's line height,
/// which is 17 for this font, on the left and two pixels on the right.
const TEXT_MARGINS: (i32, i32) = (4, 2);
/// Where a window for the unattended check is put: on no screen.
const OFF_SCREEN: (i32, i32) = (-2400, -1200);

thread_local! {
    /// Set once the window has been closed. The form was disposed by a close, and the installer's
    /// later calls on it did nothing; so from then on nothing is shown.
    static CLOSED: Cell<bool> = const { Cell::new(false) };
}

/// What the installer shows. It comes up the first time there is something to say, as the form
/// did, and does nothing at all when nobody is watching.
pub struct Preparation {
    watched: bool,
    /// Whether the window has been made.
    shown: bool,
    /// For the unattended check: off the screen, and never the active window.
    off_screen: bool,
    window: HWND,
    text: HWND,
    /// The progress bar and whether it is the one that rolls by itself.
    bar: (HWND, bool),
    /// Where the bar sits in the client area, for when it is made anew.
    bar_place: (i32, i32, i32, i32),
}

impl Preparation {
    pub fn new(watched: bool) -> Preparation {
        Preparation {
            watched,
            shown: false,
            off_screen: false,
            window: HWND::default(),
            text: HWND::default(),
            bar: (HWND::default(), false),
            bar_place: (0, 0, 0, 0),
        }
    }

    /// For the unattended check: shown although nobody is watching, off the screen, never focused.
    pub fn off_screen(mut self) -> Preparation {
        (self.watched, self.off_screen) = (true, true);
        self
    }

    fn alive(&self) -> bool {
        self.shown && !CLOSED.with(Cell::get)
    }

    pub fn hide(&mut self) {
        if self.alive() {
            unsafe {
                let _ = ShowWindow(self.window, SW_HIDE);
            }
        }
    }

    /// Paints what changed and serves the window's messages, as the form's loop did after each change.
    fn refresh(&self) {
        unsafe {
            let _ = RedrawWindow(Some(self.text), None, None, RDW_INVALIDATE | RDW_UPDATENOW);
            let _ = RedrawWindow(Some(self.bar.0), None, None, RDW_INVALIDATE | RDW_UPDATENOW);
        }
        win::pump(std::time::Duration::ZERO);
    }

    /// The progress bar for a style. The control does not take a change of its style while it
    /// lives, so it is made anew, as the WinForms control was; one that rolls by itself is started
    /// rolling as it is made, at the form's own speed. Returns whether it is new.
    unsafe fn bar(&mut self, rolling: bool) -> bool {
        if self.bar.1 == rolling {
            return false;
        }
        unsafe {
            let _ = DestroyWindow(self.bar.0);
            let (x, y, width, height) = self.bar_place;
            let style = WS_CHILD | WS_VISIBLE | if rolling { WINDOW_STYLE(PBS_MARQUEE) } else { Default::default() };
            self.bar = (control(self.window, w!("msctls_progress32"), style, x, y, width, height), rolling);
            if rolling {
                let _ = SendMessageW(self.bar.0, PBM_SETMARQUEE, Some(WPARAM(1)), Some(LPARAM(100)));
            }
        }
        true
    }

    /// The window, the first time it is needed.
    fn bring_up(&mut self) {
        if self.shown {
            return;
        }
        self.shown = true;
        let title = win::wide(&text::name());
        // The form's styles: a fixed window without a control box, so there is no system menu and
        // no close button, that kept the bits for minimising and maximising, which do nothing
        // without that menu; its children paint without flicker, its frame takes no dropped files,
        // and it has its button in the taskbar.
        let style = WS_CAPTION | WS_MINIMIZEBOX | WS_MAXIMIZEBOX | WS_CLIPCHILDREN;
        let mut extended = WS_EX_WINDOWEDGE | WS_EX_DLGMODALFRAME | WS_EX_CONTROLPARENT | WS_EX_APPWINDOW;
        if self.off_screen {
            extended |= WS_EX_NOACTIVATE;
        }
        let side = frame_side();
        let size = (WIDTH + 2 * side.0, HEIGHT + side.0 * 2 + side.1);
        let place = if self.off_screen { OFF_SCREEN } else { centred(size) };
        let window = unsafe {
            let instance = GetModuleHandleW(None).expect("the program's own module");
            RegisterClassExW(&WNDCLASSEXW {
                cbSize: std::mem::size_of::<WNDCLASSEXW>() as u32,
                style: CS_DBLCLKS,
                lpfnWndProc: Some(frame),
                hInstance: instance.into(),
                hCursor: LoadCursorW(None, IDC_ARROW).unwrap_or_default(),
                // The system erases whatever is behind the controls with the form's own colour.
                hbrBackground: GetSysColorBrush(COLOR_BTNFACE),
                lpszClassName: w!("Lumine2.Preparation"),
                ..Default::default()
            });
            CreateWindowExW(
                extended,
                w!("Lumine2.Preparation"),
                PCWSTR::from_raw(title.as_ptr()),
                style,
                place.0,
                place.1,
                size.0,
                size.1,
                None,
                None,
                Some(instance.into()),
                None,
            )
        }
        .expect("create the preparation window");
        self.window = window;
        win::icons(window);
        unsafe {
            let (left, top, right, bottom) = PADDING;
            let width = WIDTH - left - right;
            self.text = control(window, w!("STATIC"), WS_CHILD | WS_VISIBLE, left, top, width, TEXT_HEIGHT);
            self.bar_place = (left, top + TEXT_HEIGHT, width, HEIGHT - top - TEXT_HEIGHT - bottom);
            self.bar(true);
            // The label's text is painted here, not by the control: it would write it in the
            // system font, level with the middle.
            let _ = SetWindowSubclass(self.text, Some(text_proc), TEXT, 0);
            let _ = ShowWindow(window, if self.off_screen { SW_SHOWNOACTIVATE } else { SW_SHOW });
        }
    }
}

impl super::Progress for Preparation {
    fn waiting(&mut self) {
        if !self.watched {
            return;
        }
        self.bring_up();
        if !self.alive() {
            return;
        }
        let message = win::wide(&text::get("native.install.closingOld", &[]));
        unsafe {
            let _ = SetWindowTextW(self.text, PCWSTR::from_raw(message.as_ptr()));
            // The bar rolls on its own while there is nothing to count.
            self.bar(true);
        }
        self.refresh();
    }

    fn advance(&mut self, done: usize, total: usize) {
        if !self.watched {
            return;
        }
        self.bring_up();
        if !self.alive() {
            return;
        }
        let message = win::wide(&text::get("native.install.preparing", &[&text::name()]));
        unsafe {
            let _ = SetWindowTextW(self.text, PCWSTR::from_raw(message.as_ptr()));
            self.bar(false);
            let _ = SendMessageW(self.bar.0, PBM_SETRANGE32, Some(WPARAM(0)), Some(LPARAM(total as isize)));
            let _ = SendMessageW(self.bar.0, PBM_SETPOS, Some(WPARAM(done)), Some(LPARAM(0)));
        }
        self.refresh();
    }
}

/// The frame of a window that cannot be resized: how far the system's own frame reaches in from
/// each side, and how tall the caption above it is.
fn frame_side() -> (i32, i32) {
    unsafe { (GetSystemMetrics(SM_CXDLGFRAME), GetSystemMetrics(SM_CYCAPTION)) }
}

/// Where the form placed itself: in the middle of the working area of the screen the pointer is
/// on, or of the nearest one.
fn centred(size: (i32, i32)) -> (i32, i32) {
    let mut pointer = POINT::default();
    let mut info = MONITORINFO { cbSize: std::mem::size_of::<MONITORINFO>() as u32, ..Default::default() };
    unsafe {
        let _ = GetCursorPos(&mut pointer);
        let _ = GetMonitorInfoW(MonitorFromPoint(pointer, MONITOR_DEFAULTTONEAREST), &mut info);
    }
    let work = info.rcWork;
    (
        (work.left + (work.right - work.left - size.0) / 2).max(work.left),
        (work.top + (work.bottom - work.top - size.1) / 2).max(work.top),
    )
}

/// A child control at a place in the window's client area.
unsafe fn control(parent: HWND, class: PCWSTR, style: WINDOW_STYLE, x: i32, y: i32, width: i32, height: i32) -> HWND {
    let created = unsafe { CreateWindowExW(Default::default(), class, PCWSTR::null(), style, x, y, width, height, Some(parent), None, None, None) };
    created.expect("create a control")
}

/// The frame of the fixed dialog, set in from the window's edges. Windows gives a window of these
/// styles the frame of one that can be resized, with a margin of several pixels outside the
/// visible border, but not to the process the form ran in; the form's frame is restored here, and
/// the system then draws the border right round the client area.
unsafe extern "system" fn frame(window: HWND, message: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    match message {
        WM_NCCALCSIZE if !IsZoomed(window).as_bool() => unsafe {
            let place = if wparam.0 != 0 { &mut (*(lparam.0 as *mut NCCALCSIZE_PARAMS)).rgrc[0] } else { &mut *(lparam.0 as *mut RECT) };
            let (side, caption) = frame_side();
            place.left += side;
            place.top += side + caption;
            place.right -= side;
            place.bottom -= side;
            LRESULT(0)
        },
        // The form had no close button, but any window takes Alt+F4: it then went away for good and
        // the installation carried on behind it. So does this one.
        WM_CLOSE => {
            CLOSED.with(|closed| closed.set(true));
            unsafe {
                let _ = DestroyWindow(window);
            }
            LRESULT(0)
        }
        _ => unsafe { DefWindowProcW(window, message, wparam, lparam) },
    }
}

const TEXT: usize = 0x4c56; // "LV"

/// Paints the label's text as the label did: at the top left, in the form's colours and in its own
/// font, in one line when that holds it and broken at words when it does not.
unsafe extern "system" fn text_proc(window: HWND, message: u32, wparam: WPARAM, lparam: LPARAM, _: usize, _: usize) -> LRESULT {
    if message != WM_PAINT {
        return unsafe { DefSubclassProc(window, message, wparam, lparam) };
    }
    let mut paint = PAINTSTRUCT::default();
    let dc = unsafe { BeginPaint(window, &mut paint) };
    let (mut content, mut bounds) = (Vec::<u16>::new(), RECT::default());
    unsafe {
        // Reading the text ends it with a NUL, which needs a place of its own: given exactly the
        // text's length, the call leaves the last character out.
        let length = GetWindowTextLengthW(window) as usize;
        content.resize(length + 1, 0);
        let _ = GetWindowTextW(window, &mut content);
        let text = &mut content[..length];
        let _ = GetClientRect(window, &mut bounds);
        // The label kept each picture in a memory bitmap before it went to the screen, and the
        // letters come out a shade different when they are written to the screen directly: so the
        // picture is made the same way and copied over.
        let memory = CreateCompatibleDC(Some(dc));
        let bitmap = CreateCompatibleBitmap(dc, bounds.right, bounds.bottom);
        let previous = SelectObject(memory, HGDIOBJ(bitmap.0));
        // The label painted its background itself and left the text to stand on it, as here.
        FillRect(memory, &bounds, HBRUSH(GetSysColorBrush(COLOR_BTNFACE).0));
        SetBkMode(memory, TRANSPARENT);
        SetTextColor(memory, COLORREF(GetSysColor(COLOR_WINDOWTEXT) as u32));
        let font = win::font(FACE, POINTS, GetDpiForWindow(window).max(96));
        // The label had its line broken only when the text was too long for one.
        let mut line = RECT::default();
        win::draw_text(memory, text, &mut line, &font, DT_CALCRECT | DT_HIDEPREFIX, TEXT_MARGINS);
        let flags = if line.right > bounds.right {
            DT_WORDBREAK | DT_EDITCONTROL | DT_HIDEPREFIX
        } else {
            DT_HIDEPREFIX
        };
        win::draw_text(memory, text, &mut bounds, &font, flags, TEXT_MARGINS);
        let _ = BitBlt(dc, 0, 0, bounds.right, bounds.bottom, Some(memory), 0, 0, SRCCOPY);
        SelectObject(memory, previous);
        let _ = DeleteObject(HGDIOBJ(bitmap.0));
        let _ = DeleteDC(memory);
        let _ = EndPaint(window, &mut paint);
    }
    LRESULT(0)
}
