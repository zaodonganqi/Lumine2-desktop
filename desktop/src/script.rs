//! One-shot WebView2 calls that wait for their answer on the window thread while messages keep
//! flowing. Only the unattended check and the overlay use them: on the running event loop they
//! would nest one message loop inside another.
use std::{
    path::Path,
    sync::{Arc, Mutex},
};

use webview2_com::{
    Microsoft::Web::WebView2::Win32::{ICoreWebView2, COREWEBVIEW2_CAPTURE_PREVIEW_IMAGE_FORMAT_PNG},
    CallDevToolsProtocolMethodCompletedHandler, CapturePreviewCompletedHandler, ExecuteScriptCompletedHandler,
};
use windows::{
    core::{HSTRING, PCWSTR},
    Win32::{
        Storage::FileSystem::FILE_ATTRIBUTE_NORMAL,
        System::Com::{STGM_CREATE, STGM_SHARE_EXCLUSIVE, STGM_WRITE},
        UI::Shell::SHCreateStreamOnFileEx,
    },
};

use crate::{win, Failure, Result};

/// Runs `work` with the window's WebView2 object. On the window thread this is immediate.
pub fn on<R: Send + 'static>(
    window: &tauri::Webview,
    work: impl FnOnce(&ICoreWebView2) -> Result<R> + Send + 'static,
) -> Result<R> {
    let slot = Arc::new(Mutex::new(None));
    let filled = slot.clone();
    window.with_webview(move |platform| {
        let outcome = unsafe { platform.controller().CoreWebView2() }
            .map_err(Failure::from)
            .and_then(|core| work(&core));
        *filled.lock().unwrap_or_else(|error| error.into_inner()) = Some(outcome);
    })?;
    let outcome = slot.lock().unwrap_or_else(|error| error.into_inner()).take();
    outcome.unwrap_or(Err(Failure::new("Tauri.Error", "The webview is not ready.")))
}

/// Runs a script and returns its JSON-encoded result, such as `"true"` or `null`.
pub fn execute(window: &tauri::Webview, script: String) -> Result<String> {
    on(window, move |core| {
        let answer = Arc::new(Mutex::new(String::new()));
        let kept = answer.clone();
        let core = core.clone();
        unsafe {
            ExecuteScriptCompletedHandler::wait_for_async_operation(
                Box::new(move |handler| core.ExecuteScript(&HSTRING::from(script), &handler).map_err(webview2_com::Error::from)),
                Box::new(move |_, json| {
                    *kept.lock().unwrap_or_else(|error| error.into_inner()) = json;
                    Ok(())
                }),
            )
            .map_err(Failure::from)?;
        }
        let json = answer.lock().unwrap_or_else(|error| error.into_inner()).clone();
        Ok(json)
    })
}

/// Sends one Chrome DevTools Protocol command, for input the page must believe is real.
pub fn devtools(window: &tauri::Webview, method: &str, parameters: &str) -> Result<()> {
    let (method, parameters) = (method.to_string(), parameters.to_string());
    on(window, move |core| {
        let core = core.clone();
        unsafe {
            CallDevToolsProtocolMethodCompletedHandler::wait_for_async_operation(
                Box::new(move |handler| {
                    core.CallDevToolsProtocolMethod(&HSTRING::from(method), &HSTRING::from(parameters), &handler)
                        .map_err(webview2_com::Error::from)
                }),
                Box::new(|_, _| Ok(())),
            )
            .map_err(Failure::from)
        }
    })
}

/// Writes what the page currently shows to a PNG file.
pub fn capture(window: &tauri::Webview, file: &Path) -> Result<()> {
    let file = win::wide(&file.to_string_lossy());
    on(window, move |core| {
        let core = core.clone();
        unsafe {
            let stream = SHCreateStreamOnFileEx(
                PCWSTR::from_raw(file.as_ptr()),
                STGM_CREATE.0 | STGM_WRITE.0 | STGM_SHARE_EXCLUSIVE.0,
                FILE_ATTRIBUTE_NORMAL.0,
                true,
                None,
            )?;
            CapturePreviewCompletedHandler::wait_for_async_operation(
                Box::new(move |handler| {
                    core.CapturePreview(COREWEBVIEW2_CAPTURE_PREVIEW_IMAGE_FORMAT_PNG, &stream, &handler)
                        .map_err(webview2_com::Error::from)
                }),
                Box::new(|result| result),
            )
            .map_err(Failure::from)
        }
    })
}
