//! The start-up label. Until the WebView2 Runtime is ready the window has no webview, so the
//! status text is painted natively, centred on white like the WinForms label the C# host used.
use std::sync::{
    atomic::{AtomicBool, Ordering},
    Arc, Mutex,
};
use lumine2_desktop::win;
use windows::{
    Win32::{
        Foundation::{COLORREF, HWND, LPARAM, LRESULT, RECT, WPARAM},
        Graphics::Gdi::{
            BeginPaint, EndPaint, FillRect, GetStockObject, InvalidateRect, RedrawWindow, SetBkColor, SetBkMode, SetTextColor,
            UpdateWindow, DT_CALCRECT, DT_CENTER, DT_NOPREFIX, DT_WORDBREAK, HBRUSH, OPAQUE, PAINTSTRUCT, RDW_INVALIDATE, RDW_UPDATENOW,
            WHITE_BRUSH,
        },
        UI::{
            HiDpi::GetDpiForWindow,
            Shell::{DefSubclassProc, RemoveWindowSubclass, SetWindowSubclass},
            WindowsAndMessaging::{GetClientRect, WM_CLOSE, WM_PAINT},
        },
    },
};

const IDENTIFIER: usize = 0x4c49; // "LI"
const FACE: &str = "Microsoft YaHei UI";

struct Label {
    text: Vec<u16>,
    /// Stops the WebView2 download; the start-up itself always runs to its end.
    cancel: Arc<AtomicBool>,
}

static LABEL: Mutex<Option<Label>> = Mutex::new(None);

pub fn install(window: HWND, text: String, cancel: Arc<AtomicBool>) {
    let text = text.encode_utf16().collect();
    *LABEL.lock().unwrap_or_else(|error| error.into_inner()) = Some(Label { text, cancel });
    unsafe {
        let _ = SetWindowSubclass(window, Some(procedure), IDENTIFIER, 0);
    }
}

pub fn show(window: HWND, text: String) {
    let text = text.encode_utf16().collect();
    LABEL.lock().unwrap_or_else(|error| error.into_inner()).as_mut().expect("start-up label").text = text;
    unsafe {
        let _ = InvalidateRect(Some(window), None, false);
        let _ = UpdateWindow(window);
    }
}

/// Paints the text at once, so the first frame on screen already carries it instead of waiting
/// for the first turn of the message loop.
pub fn paint_now(window: HWND) {
    unsafe {
        let _ = RedrawWindow(Some(window), None, None, RDW_INVALIDATE | RDW_UPDATENOW);
    }
}

pub fn remove(window: HWND) {
    *LABEL.lock().unwrap_or_else(|error| error.into_inner()) = None;
    unsafe {
        let _ = RemoveWindowSubclass(window, Some(procedure), IDENTIFIER);
    }
}

unsafe extern "system" fn procedure(window: HWND, message: u32, wparam: WPARAM, lparam: LPARAM, _: usize, _: usize) -> LRESULT {
    // Only copies leave this statement: the window procedure is entered again while a message is
    // passed on, so the lock must not be held by then.
    let (mut text, cancel) = match LABEL.lock().unwrap_or_else(|error| error.into_inner()).as_ref() {
        Some(label) => (label.text.clone(), label.cancel.clone()),
        None => return unsafe { DefSubclassProc(window, message, wparam, lparam) },
    };
    match message {
        // Closing is only accepted once the window is up, as before.
        WM_CLOSE => {
            cancel.store(true, Ordering::SeqCst);
            LRESULT(0)
        }
        WM_PAINT => {
            unsafe { paint(window, &mut text) };
            LRESULT(0)
        }
        _ => unsafe { DefSubclassProc(window, message, wparam, lparam) },
    }
}

/// Draws the text the way the label's text renderer did. This was matched against it call by
/// call: the same description, the same margins and the same centring reproduce its output byte
/// for byte.
unsafe fn paint(window: HWND, text: &mut [u16]) {
    let mut paint = PAINTSTRUCT::default();
    let dc = unsafe { BeginPaint(window, &mut paint) };
    let mut bounds = RECT::default();
    unsafe {
        let _ = GetClientRect(window, &mut bounds);
        FillRect(dc, &bounds, HBRUSH(GetStockObject(WHITE_BRUSH).0));
        SetBkMode(dc, OPAQUE);
        SetBkColor(dc, COLORREF(0xFFFFFF));
        SetTextColor(dc, COLORREF(0));
        // 13 point Microsoft YaHei UI: 17.3 pixels at 96 dpi, which the text renderer rounded up.
        let font = win::font(FACE, 13, GetDpiForWindow(window).max(96));
        // A label that wraps is centred as a block: the lines are measured first, then the
        // block is placed in the middle of the window.
        let measure = RECT { left: bounds.left, top: bounds.top, right: bounds.right, bottom: bounds.top };
        let height = win::draw_text(dc, text, &mut measure.clone(), &font, DT_CALCRECT | DT_WORDBREAK | DT_NOPREFIX, (0, 2));
        let mut block = RECT { top: bounds.top + ((bounds.bottom - bounds.top) - height) / 2, bottom: 0, ..bounds };
        block.bottom = block.top + height + 8;
        win::draw_text(dc, text, &mut block, &font, DT_CENTER | DT_WORDBREAK | DT_NOPREFIX, (0, 2));
        let _ = EndPaint(window, &mut paint);
    }
}
