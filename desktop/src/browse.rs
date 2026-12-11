//! The folder picker behind the panel page's "browse" message: the same dialog box WinForms
//! opened for `FolderBrowserDialog`, started at the desktop, with the same title and buttons.
use std::path::Path;

use windows::{
    core::{PCWSTR, PWSTR},
    Win32::{
        Foundation::{HWND, LPARAM, WPARAM},
        UI::Shell::Common::ITEMIDLIST,
        UI::Shell::{
            SHBrowseForFolderW, SHGetMalloc, SHGetPathFromIDListW, SHGetSpecialFolderLocation, BFFM_ENABLEOK, BFFM_SELCHANGED,
            BIF_NEWDIALOGSTYLE, BIF_NONEWFOLDERBUTTON, BROWSEINFOW, CSIDL_DESKTOP,
        },
        UI::WindowsAndMessaging::SendMessageW,
    },
};

use crate::win;

/// Asks for a folder, modally on top of `owner`. `None` when the user cancelled.
pub fn folder(owner: HWND, title: &str) -> Option<String> {
    let title = win::wide(title);
    let info = BROWSEINFOW {
        hwndOwner: owner,
        pidlRoot: unsafe { SHGetSpecialFolderLocation(Some(owner), CSIDL_DESKTOP as i32) }.ok()?,
        pszDisplayName: PWSTR::null(),
        lpszTitle: PCWSTR::from_raw(title.as_ptr()),
        // The resizable dialog, without a button that makes new folders.
        ulFlags: BIF_NEWDIALOGSTYLE | BIF_NONEWFOLDERBUTTON,
        lpfn: Some(selectable),
        lParam: LPARAM(0),
        iImage: 0,
    };
    let picked = unsafe { SHBrowseForFolderW(&info) };
    unsafe { release(info.pidlRoot) };
    if picked.is_null() {
        return None;
    }
    let mut path = [0u16; 260];
    let found = unsafe { SHGetPathFromIDListW(picked, &mut path) }.as_bool();
    unsafe { release(picked) };
    found.then(|| text(&path))
}

fn text(units: &[u16]) -> String {
    let end = units.iter().position(|&unit| unit == 0).unwrap_or(units.len());
    String::from_utf16_lossy(&units[..end])
}

/// Hands an item id list back to the shell, the way WinForms did.
unsafe fn release(list: *const ITEMIDLIST) {
    if let Ok(allocator) = unsafe { SHGetMalloc() } {
        unsafe { allocator.Free(Some(list.cast())) };
    }
}

/// Only something that really is a folder can be picked, as WinForms decided it.
unsafe extern "system" fn selectable(window: HWND, message: u32, selected: LPARAM, _: LPARAM) -> i32 {
    if message == BFFM_SELCHANGED {
        let mut path = [0u16; 260];
        let folder = unsafe { SHGetPathFromIDListW(selected.0 as *const _, &mut path) }.as_bool() && Path::new(&text(&path)).is_dir();
        unsafe { SendMessageW(window, BFFM_ENABLEOK, Some(WPARAM(0)), Some(LPARAM(folder as isize))) };
    }
    0
}
