//! The page bridge: the WebView2 setup the C# host did by hand, and the four messages the panel
//! page sends: open the folder picker, the language changed, check for a release, install it.
use std::sync::{atomic::AtomicBool, Arc};

use serde_json::json;
use webview2_com::{
    Microsoft::Web::WebView2::Win32::{
        ICoreWebView2, ICoreWebView2_13, ICoreWebView2NavigationCompletedEventArgs, ICoreWebView2NewWindowRequestedEventArgs,
        ICoreWebView2Settings4, ICoreWebView2Settings5, ICoreWebView2Settings6, ICoreWebView2Settings9, ICoreWebView2WebMessageReceivedEventArgs,
        COREWEBVIEW2_PREFERRED_COLOR_SCHEME_LIGHT, COREWEBVIEW2_WEB_ERROR_STATUS,
    },
    NavigationCompletedEventHandler, NewWindowRequestedEventHandler, WebMessageReceivedEventHandler,
};
use windows::{
    core::{HSTRING, Interface, PCWSTR, PWSTR},
    Win32::{
        System::Com::CoTaskMemFree,
        UI::{Shell::ShellExecuteW, WindowsAndMessaging::SW_SHOWNORMAL},
    },
};

use crate::{browse, lock, text, update, verify, win, Failure, MAIN, Result};

/// Creates the webview over the main window and wires the host side of the panel page.
pub fn attach(app: &tauri::AppHandle, window: &tauri::Window) -> Result<()> {
    let (origin, data) = {
        let state = lock(app);
        (state.panel.origin.clone(), state.data.clone())
    };
    let verification = lock(app).verification.is_some();
    let address = format!("{origin}/");
    // The webview fills the window and keeps doing so when the window is resized.
    let page = window.add_child(
        tauri::WebviewBuilder::new(MAIN, blank()?)
            .data_directory(data.join("webview2-profile"))
            // The unattended check runs off the screen and must never take the keyboard focus.
            .focused(!verification)
            .devtools(false)
            .background_color(tauri::window::Color(255, 255, 255, 255))
            // The WebView2 control came with neither: no framework drop target, no extra Chromium switches.
            .disable_drag_drop_handler()
            .additional_browser_args("")
            // Only the panel's own pages may load into this window.
            .on_navigation(move |url| authority(url.as_str()).as_deref() == Some(origin.as_str()))
            .auto_resize(),
        tauri::PhysicalPosition::new(0, 0),
        window.inner_size()?,
    )?;
    lock(app).page = Some(page.clone());

    let handle = app.clone();
    crate::script::on(&page, move |core| {
        let mut token = Default::default();

        // Drawn for a light page whatever the system theme, as before.
        if let Ok(profile) = core.cast::<ICoreWebView2_13>().and_then(|webview| unsafe { webview.Profile() }) {
            let _ = unsafe { profile.SetPreferredColorScheme(COREWEBVIEW2_PREFERRED_COLOR_SCHEME_LIGHT) };
        }
        defaults(core, true)?;

        // Links that open a new window go to the default browser, and only when the user asked.
        unsafe {
            core.add_NewWindowRequested(
                &NewWindowRequestedEventHandler::create(Box::new(|_, request| {
                    request.map_or(Ok(()), |request| new_window(&request))
                })),
                &mut token,
            )?;

            core.add_WebMessageReceived(
                &WebMessageReceivedEventHandler::create(Box::new(move |_, message| {
                    if let Some(message) = message {
                        receive(&handle, &message);
                    }
                    Ok(())
                })),
                &mut token,
            )?;

            if verification {
                // The check starts once the first page has loaded.
                core.add_NavigationCompleted(
                    &NavigationCompletedEventHandler::create(Box::new(|_, completed| {
                        completed.map_or(Ok(()), |completed| navigated(&completed))
                    })),
                    &mut token,
                )?;
            }
            core.Navigate(&HSTRING::from(address))?;
        }
        Ok(())
    })
}

/// An empty page. The C# host wired its webview first and navigated last; a webview that starts
/// with its address navigates before anything can be attached.
pub fn blank() -> Result<tauri::WebviewUrl> {
    Ok(tauri::WebviewUrl::External("about:blank".parse().map_err(tauri::Error::InvalidUrl)?))
}

/// Puts back the WebView2 Runtime's own values for every setting the framework changes when it
/// creates a webview, keeps the status bar and the developer tools off as the C# host did, and
/// leaves default context menus on only for the panel page.
pub fn defaults(core: &ICoreWebView2, context_menus: bool) -> windows::core::Result<()> {
    unsafe {
        let settings = core.Settings()?;
        settings.SetIsStatusBarEnabled(false)?;
        settings.SetAreDevToolsEnabled(false)?;
        settings.SetAreDefaultContextMenusEnabled(context_menus)?;
        settings.SetIsZoomControlEnabled(true)?;
        settings.cast::<ICoreWebView2Settings4>()?.SetIsGeneralAutofillEnabled(false)?;
        settings.cast::<ICoreWebView2Settings5>()?.SetIsPinchZoomEnabled(true)?;
        settings.cast::<ICoreWebView2Settings6>()?.SetIsSwipeNavigationEnabled(true)?;
        settings.cast::<ICoreWebView2Settings9>()?.SetIsNonClientRegionSupportEnabled(false)?;
    }
    Ok(())
}

unsafe fn new_window(request: &ICoreWebView2NewWindowRequestedEventArgs) -> windows::core::Result<()> {
    unsafe {
        request.SetHandled(true)?;
        let mut initiated = windows::core::BOOL::default();
        request.IsUserInitiated(&mut initiated)?;
        if initiated.as_bool() {
            if let Some(link) = string(|out| request.Uri(out)).and_then(|link| tauri::Url::parse(&link).ok()) {
                if link.scheme() == "https" {
                    open(&link.to_string());
                }
            }
        }
        Ok(())
    }
}

unsafe fn navigated(completed: &ICoreWebView2NavigationCompletedEventArgs) -> windows::core::Result<()> {
    unsafe {
        let mut success = windows::core::BOOL::default();
        completed.IsSuccess(&mut success)?;
        if success.as_bool() {
            verify::navigated(Ok(()));
        } else {
            let mut status = COREWEBVIEW2_WEB_ERROR_STATUS::default();
            completed.WebErrorStatus(&mut status)?;
            verify::navigated(Err(Failure::invalid(error_name(status))));
        }
        Ok(())
    }
}

/// Runs `work` with the page's WebView2 object on the window thread.
pub fn with_core<R: Send + 'static>(
    app: &tauri::AppHandle,
    work: impl FnOnce(&ICoreWebView2) -> Result<R> + Send + 'static,
) -> Result<R> {
    let Some(page) = lock(app).page.clone() else {
        return Err(Failure::new("Tauri.Error", "The page is not up yet."));
    };
    crate::script::on(&page, work)
}

/// Posts a message to the panel page the way `PostWebMessageAsString` did.
pub fn post(app: &tauri::AppHandle, text: String) -> Result<()> {
    with_core(app, move |core| {
        unsafe { core.PostWebMessageAsString(&HSTRING::from(text)) }.map_err(Failure::from)
    })
}

/// Tells the page where a release check stands. `detail_key` is a key in the page's own catalog.
pub fn publish(
    app: &tauri::AppHandle,
    phase: &str,
    detail_key: Option<&str>,
    release: Option<&update::Available>,
    done: u64,
    detail: Option<String>,
) {
    let message = json!({
        "channel": "release-update",
        "phase": phase,
        "detailKey": detail_key,
        "detail": detail,
        "version": release.map(|release| release.version.to_string()),
        "total": release.map_or(0, |release| release.size),
        "done": done,
    })
    .to_string();
    let _ = with_core(app, move |core| {
        unsafe { core.PostWebMessageAsJson(&HSTRING::from(message)) }.map_err(Failure::from)
    });
}

/// The `scheme://host:port` part of an address, which is how the C# host told its own pages apart.
fn authority(address: &str) -> Option<String> {
    let url = tauri::Url::parse(address).ok()?;
    url.origin().is_tuple().then(|| url.origin().ascii_serialization())
}

/// Reads a string that WebView2 allocated through an out-parameter, and frees the original.
pub unsafe fn string(get: impl FnOnce(*mut PWSTR) -> windows::core::Result<()>) -> Option<String> {
    let mut value = PWSTR::null();
    get(&mut value).ok()?;
    if value.is_null() {
        return None;
    }
    let text = value.to_string().ok()?;
    CoTaskMemFree(Some(value.as_ptr() as *const _));
    Some(text)
}

/// The name the page shows for a failed load, spelled the way `WebErrorStatus` printed it.
pub fn error_name(status: COREWEBVIEW2_WEB_ERROR_STATUS) -> String {
    const NAMES: [&str; 17] = [
        "Unknown",
        "CertCommonNameIsIncorrect",
        "CertExpired",
        "CertClientCertExpired",
        "CertRevoked",
        "CertIsInvalid",
        "ServerUnreachable",
        "Timeout",
        "ErrorCodeInvalid",
        "ConnectionAborted",
        "ConnectionRefused",
        "CannotConnect",
        "HostNameNotResolved",
        "OperationCanceled",
        "RedirectFailed",
        "UnexpectedError",
        "ValidAuthenticationCredentialsRequired",
    ];
    NAMES.get(status.0 as usize).copied().unwrap_or("Unknown").to_string()
}

fn open(link: &str) {
    let link = win::wide(link);
    unsafe {
        let link = PCWSTR::from_raw(link.as_ptr());
        let _ = ShellExecuteW(None, PCWSTR::null(), link, PCWSTR::null(), PCWSTR::null(), SW_SHOWNORMAL);
    }
}

fn receive(app: &tauri::AppHandle, message: &ICoreWebView2WebMessageReceivedEventArgs) {
    let local = lock(app).panel.origin.clone();
    let own_page = unsafe { string(|out| message.Source(out)) }
        .and_then(|source| authority(&source))
        .is_some_and(|authority| authority == local);
    let Some(text) = own_page.then(|| unsafe { string(|out| message.TryGetWebMessageAsString(out)) }).flatten() else {
        return;
    };
    match text.as_str() {
        "browse" => browse(app),
        "locale:changed" => {
            let data = lock(app).data.clone();
            text::use_saved_locale(&data);
            if let Some(window) = lock(app).window.clone() {
                let _ = window.set_title(&text::name());
            }
        }
        "update:check" => check(app),
        "update:install" => install(app),
        _ => {}
    }
}

fn browse(app: &tauri::AppHandle) {
    let window = lock(app).window.clone();
    let Some(window) = window.and_then(|window| window.hwnd().ok()).map(win::Window::from) else {
        return;
    };
    // The dialog is modal on this thread, as `ShowDialog(this)` was; the page hears back once it is gone.
    if let Some(path) = browse::folder(window.get(), &text::get("setup.folderPicker", &[])) {
        let _ = post(app, path);
    }
}

/// Checks GitHub Releases in the background and downloads the installer if there is a newer one.
fn check(app: &tauri::AppHandle) {
    let (updater, cancel) = {
        let mut state = lock(app);
        if state.checking || state.closing {
            return;
        }
        state.checking = true;
        state.downloaded = None;
        state.cancel_check = Arc::new(AtomicBool::new(false));
        let updater = state
            .updater
            .clone()
            .map_or_else(|| update::Updater::new(&state.root).map(Arc::new), Ok);
        match updater {
            Ok(updater) => {
                state.updater = Some(updater.clone());
                (updater, state.cancel_check.clone())
            }
            Err(error) => {
                state.checking = false;
                drop(state);
                finished(app, Err(error));
                return;
            }
        }
    };
    publish(app, "checking", Some("update.checking"), None, 0, None);

    let handle = app.clone();
    std::thread::spawn(move || {
        let budget = update::Budget::new(cancel);
        let found = updater.find(update::Version::current(), &budget).and_then(|release| {
            if let Some(found) = &release {
                // The worker reports from its own thread; the page only hears from the window thread.
                let mut announce = |done: u64| {
                    let shown = found.clone();
                    let page = handle.clone();
                    let _ = handle.run_on_main_thread(move || {
                        publish(&page, "downloading", Some("update.downloading"), Some(&shown), done, None)
                    });
                };
                announce(0);
                updater.download(found, &mut announce, &budget)?;
            }
            Ok(release)
        });
        let page = handle.clone();
        let _ = handle.run_on_main_thread(move || finished(&page, found));
    });
}

/// Ends a release check on the window thread.
fn finished(app: &tauri::AppHandle, outcome: Result<Option<update::Available>>) {
    let closing = {
        let mut state = lock(app);
        state.checking = false;
        state.closing
    };
    match outcome {
        Ok(Some(release)) => {
            lock(app).downloaded = Some(release.clone());
            publish(app, "ready", Some("update.ready"), Some(&release), release.size, None);
        }
        Ok(None) => publish(app, "current", Some("update.current"), None, 0, None),
        // A timeout and the window closing both cancel; only the first is worth a message.
        Err(error) if error.is_cancelled() => {
            if !closing {
                publish(app, "error", Some("update.timeout"), None, 0, None);
            }
        }
        Err(error) => {
            let detail = error.message().to_owned();
            win::report(&lock(app).data, &error);
            publish(app, "error", Some("update.failed"), None, 0, Some(detail));
        }
    }
}

/// Checks the downloaded installer again and closes the window so it can be started.
fn install(app: &tauri::AppHandle) {
    let mut state = lock(app);
    let Some(release) = state.downloaded.clone() else {
        return;
    };
    if state.checking || state.closing || state.installer.is_some() {
        return;
    }
    let outcome = state.updater.as_ref().expect("the updater that downloaded the release").installer(&release);
    match outcome {
        Ok(installer) => {
            state.installer = Some(installer);
            drop(state);
            publish(app, "installing", Some("update.installing"), Some(&release), 0, None);
            if let Some(window) = lock(app).window.clone() {
                let _ = window.close();
            }
        }
        Err(error) => {
            let detail = error.message().to_owned();
            win::report(&state.data, &error);
            drop(state);
            publish(app, "error", None, None, 0, Some(detail));
        }
    }
}
