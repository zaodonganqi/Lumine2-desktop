//! Lumine 2 desktop host: the window around the Python control panel, the release updater and the
//! game log overlay.
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod bridge;
mod browse;
mod label;
mod overlay;
mod panel;
mod runtime;
mod script;
mod update;
mod verify;

use std::{
    fs,
    path::{Path, PathBuf},
    process::ExitCode,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex,
    },
};

use lumine2_desktop::{failure::{Failure, Result}, text, win};
use tauri::Manager;
use windows::Win32::UI::{Shell::ShellExecuteW, WindowsAndMessaging::SW_SHOWNORMAL};

pub const MAIN: &str = "main";

/// Everything the window and its worker threads share. COM pointers stay out of it: they belong to
/// the window thread and are taken from the webview when needed.
struct Lumine {
    root: PathBuf,
    data: PathBuf,
    verification: Option<PathBuf>,
    handle: win::Window,
    /// The window, and the webview once the runtime is in place and the panel is up.
    window: Option<tauri::Window>,
    page: Option<tauri::Webview>,
    panel: panel::Panel,
    /// Start-up cannot be interrupted by closing the window.
    starting: bool,
    closing: bool,
    complete: bool,
    /// Stops the WebView2 installer download when the window is asked to close while starting.
    cancel_startup: Arc<AtomicBool>,
    /// Stops a release check; the five-minute budget lives in its worker.
    cancel_check: Arc<AtomicBool>,
    checking: bool,
    updater: Option<Arc<update::Updater>>,
    downloaded: Option<update::Available>,
    /// Set once an update is ready: the installer starts after the window is gone.
    installer: Option<PathBuf>,
    exit_code: i32,
}

fn lock(app: &tauri::AppHandle) -> std::sync::MutexGuard<'_, Lumine> {
    app.state::<Mutex<Lumine>>().inner().lock().unwrap_or_else(|error| error.into_inner())
}

fn main() -> ExitCode {
    let root = win::root();
    text::use_saved_locale(&panel::data_folder(&root));
    // Program arguments only, like `string[] args`: the executable's own path is not one of them.
    let arguments: Vec<String> = std::env::args_os().skip(1).map(|argument| argument.to_string_lossy().into_owned()).collect();
    if arguments.len() == 2 && arguments[0] == "--game-overlay" {
        return match arguments[1].parse::<i64>() {
            Ok(target) if target != 0 => overlay::run(&root, target),
            _ => ExitCode::from(2),
        };
    }
    let verification = (arguments.len() == 2 && arguments[0] == "--verify-ui").then(|| PathBuf::from(&arguments[1]));
    // The unattended UI check does not run the game client.
    if verification.is_none() && !elevate(&root) {
        return ExitCode::SUCCESS;
    }
    let Some(_instance) = win::Instance::acquire(&win::instance_key(&root)) else {
        win::inform(None, &text::get("native.alreadyOpen", &[]), &text::name(), false);
        return ExitCode::SUCCESS;
    };
    application(root, verification)
}

/// Runs the window as administrator. False means this process should exit: it either handed over to
/// the elevated copy, or the user declined.
fn elevate(root: &Path) -> bool {
    if win::is_admin() {
        return true;
    }
    let executable = std::env::current_exe().unwrap_or_else(|_| root.join("Lumine2.exe"));
    match win::elevate(&executable, root) {
        Ok(()) => {}
        Err(message) if message.is_empty() => {}
        Err(message) => win::inform(
            None,
            &format!("{}\n{message}", text::get("native.elevationFailed", &[])),
            &text::name(),
            true,
        ),
    }
    false
}

fn application(root: PathBuf, verification: Option<PathBuf>) -> ExitCode {
    let data = panel::data_folder(&root);
    let state = Lumine {
        panel: panel::Panel::new(panel::port(verification.is_some())),
        data: data.clone(),
        verification: verification.clone(),
        root,
        handle: win::Window::default(),
        window: None,
        page: None,
        starting: false,
        closing: false,
        complete: false,
        cancel_startup: Arc::new(AtomicBool::new(false)),
        cancel_check: Arc::new(AtomicBool::new(false)),
        checking: false,
        updater: None,
        downloaded: None,
        installer: None,
        exit_code: 0,
    };
    let app = tauri::Builder::default()
        .manage(Mutex::new(state))
        .build(tauri::generate_context!())
        .expect("build the Tauri application");
    let handle = app.handle().clone();

    if let Flow::Run = start(&handle) {
        if verification.is_some() {
            // The unattended check drives the window itself and leaves nothing open.
            verify::run(&handle);
        }
        // `run_return`, not `run`: `run` ends the process inside the loop, before the exit code is read
        // or an update installer can be started.
        app.run_return(|handle, event| {
            if let tauri::RunEvent::WindowEvent { label, event: tauri::WindowEvent::CloseRequested { api, .. }, .. } = event {
                if label == MAIN {
                    requested(handle, &api);
                }
            }
        });
    }
    let (code, installer, root) = {
        let state = lock(&handle);
        (state.exit_code, state.installer.clone(), state.root.clone())
    };
    if let Some(installer) = installer {
        launch(&installer, &root);
    }
    ExitCode::from(code as u8)
}

enum Flow {
    /// The window is up: hand it to the event loop.
    Run,
    /// Start-up ended; nothing is left to show.
    Exit,
}

/// Brings the window up in the order the C# host used: window, runtime, panel, webview. Everything
/// here runs on the window thread before its event loop starts, pumping messages while it waits.
fn start(app: &tauri::AppHandle) -> Flow {
    let (data, verification) = {
        let state = lock(app);
        (state.data.clone(), state.verification.is_some())
    };
    let builder = tauri::WindowBuilder::new(app, MAIN)
        .title(text::name())
        .inner_size(1120., 770.)
        .theme(Some(tauri::Theme::Light))
        .background_color(tauri::window::Color(255, 255, 255, 255));
    let window = if verification {
        // Out of the taskbar and never activated: the check must not get in the way.
        builder.skip_taskbar(true).visible(false).focused(false).focusable(false).build()
    } else {
        builder.center().build()
    };
    let (window, handle) = match window.and_then(|window| {
        let handle = win::Window::from(window.hwnd()?);
        // The text goes on before anything else is done to the window, so the first frame on
        // screen already carries it.
        {
            let state = &mut *lock(app);
            state.starting = true;
            label::install(handle.get(), text::get("native.starting", &[&text::name()]), state.cancel_startup.clone());
        }
        if verification {
            // Off the screen, where the C# form was put. The position is set after creation: a
            // creation position that lies on no monitor is dropped for the system's cascade
            // place, which is on the screen.
            let _ = window.set_position(tauri::PhysicalPosition::new(-2400, -1200));
            let _ = window.show();
        }
        label::paint_now(handle.get());
        minimum(&window)?;
        win::formed(handle.get());
        win::icons(handle.get());
        let mut state = lock(app);
        state.handle = handle;
        state.window = Some(window.clone());
        drop(state);
        Ok((window, handle))
    }) {
        Ok(built) => built,
        Err(error) => return failed(app, &data, verification, error.into()),
    };

    let outcome = startup(app, &window, handle, &data);
    lock(app).starting = false;
    label::remove(handle.get());
    match outcome {
        Ok(()) => Flow::Run,
        Err(error) => {
            // Declining the WebView2 prompt, or closing during its download, ends quietly.
            if !error.is_cancelled() {
                win::report(&data, &error);
                if verification {
                    lock(app).exit_code = 1;
                } else {
                    win::inform(
                        Some(handle.get()),
                        &format!("{}\n\n{}", error.message(), text::get("native.seeLogs", &[])),
                        &text::name(),
                        true,
                    );
                }
            }
            close_now(app);
            Flow::Exit
        }
    }
}

fn failed(app: &tauri::AppHandle, data: &Path, verification: bool, error: Failure) -> Flow {
    win::report(data, &error);
    if verification {
        lock(app).exit_code = 1;
    } else {
        win::inform(None, error.message(), &text::name(), true);
    }
    Flow::Exit
}

/// The smallest window the C# form allowed: 660x590 including its frame.
fn minimum(window: &tauri::Window) -> tauri::Result<()> {
    use windows::Win32::{
        Foundation::RECT,
        UI::WindowsAndMessaging::{AdjustWindowRectEx, GetWindowLongW, GWL_EXSTYLE, GWL_STYLE, WINDOW_EX_STYLE, WINDOW_STYLE},
    };
    let handle = window.hwnd()?;
    let scale = window.scale_factor()?;
    let mut frame = RECT::default();
    let adjusted = unsafe {
        let style = WINDOW_STYLE(GetWindowLongW(handle, GWL_STYLE) as u32);
        let extended = WINDOW_EX_STYLE(GetWindowLongW(handle, GWL_EXSTYLE) as u32);
        AdjustWindowRectEx(&mut frame, style, false, extended)
    };
    // Windows 10 measures the invisible resize border too, exactly like WinForms did.
    if adjusted.is_ok() {
        let width = (660. * scale) as u32 - (frame.right - frame.left) as u32;
        let height = (590. * scale) as u32 - (frame.bottom - frame.top) as u32;
        window.set_min_size(Some(tauri::PhysicalSize::new(width, height)))?;
    }
    Ok(())
}

fn startup(app: &tauri::AppHandle, window: &tauri::Window, handle: win::Window, data: &Path) -> Result<()> {
    let (root, verification, cancel) = {
        let state = lock(app);
        (state.root.clone(), state.verification.is_some(), state.cancel_startup.clone())
    };
    let scratch = data.join("tmp");
    fs::create_dir_all(&scratch)?;
    std::env::set_var("TEMP", &scratch);
    std::env::set_var("TMP", &scratch);

    runtime::open(&root, data, &scratch, Some(handle.get()), verification, &cancel, &mut |text| {
        label::show(handle.get(), text)
    })?;

    // The panel polls its port while the window keeps answering, so no lock is held across it.
    let mut panel = {
        let mut state = lock(app);
        let fresh = panel::Panel::new(state.panel.port);
        std::mem::replace(&mut state.panel, fresh)
    };
    let started = panel.start(&root, data, verification);
    lock(app).panel = panel;
    started?;

    bridge::attach(app, window)?;
    Ok(())
}

/// Closes the window from the window thread, between messages: after start-up failed, or when the
/// unattended check is done. Mirrors `OnFormClosing`.
pub fn close_now(app: &tauri::AppHandle) {
    let (identified, work) = {
        let state = lock(app);
        (state.panel.identified, state.panel.close_work())
    };
    if !identified {
        lock(app).panel.kill();
    } else {
        let outcome = win::offload(work).unwrap_or_else(|| Err(Failure::cancelled()));
        if let After::Keep = finish_close(app, outcome) {
            return;
        }
    }
    destroy(app);
}

enum After {
    /// The panel is gone: the window may close.
    Close,
    /// The panel is still running; the window stays.
    Keep,
}

/// Decides what follows a shutdown request. Runs on the window thread.
fn finish_close(app: &tauri::AppHandle, outcome: Result<()>) -> After {
    if outcome.is_ok() {
        lock(app).complete = true;
        return After::Close;
    }
    let (handle, update, verification) = {
        let mut state = lock(app);
        win::report(&state.data, &outcome.as_ref().expect_err("a failed shutdown"));
        if state.panel.started_and_exited() {
            state.complete = true;
            return After::Close;
        }
        // An update that cannot start yet goes back to "ready" for another try.
        let update = state.installer.take().map(|_| state.downloaded.clone());
        (state.handle, update, state.verification.is_some())
    };
    if let Some(update) = update {
        let total = update.as_ref().map_or(0, |update| update.size);
        bridge::publish(app, "ready", Some("update.waitForExit"), update.as_ref(), total, None);
    } else if !verification {
        win::inform(Some(handle.get()), &text::get("native.shutdownWait", &[]), &text::name(), false);
    }
    After::Keep
}

/// The user asked to close the window. Mirrors `OnFormClosing` on the running event loop.
fn requested(app: &tauri::AppHandle, api: &tauri::CloseRequestApi) {
    let mut state = lock(app);
    if state.complete {
        return;
    }
    if state.starting || state.closing {
        state.cancel_startup.store(true, Ordering::SeqCst);
        api.prevent_close();
        return;
    }
    state.cancel_check.store(true, Ordering::SeqCst);
    if !state.panel.identified {
        // A panel that never answered is not asked to leave.
        state.panel.kill();
        return;
    }
    api.prevent_close();
    state.closing = true;
    let work = state.panel.close_work();
    drop(state);

    let (thread, window) = (app.clone(), app.clone());
    std::thread::spawn(move || {
        let outcome = work();
        let _ = thread.run_on_main_thread(move || {
            lock(&window).closing = false;
            if let After::Close = finish_close(&window, outcome) {
                destroy(&window);
            }
        });
    });
}

fn destroy(app: &tauri::AppHandle) {
    if let Some(window) = lock(app).window.clone() {
        let _ = window.destroy();
    }
}

/// Starts the downloaded update installer once the window is gone.
fn launch(installer: &Path, root: &Path) {
    let file = win::wide(&installer.to_string_lossy());
    let directory = win::wide(&root.to_string_lossy());
    let started = unsafe {
        ShellExecuteW(
            None,
            None,
            windows::core::PCWSTR::from_raw(file.as_ptr()),
            None,
            windows::core::PCWSTR::from_raw(directory.as_ptr()),
            SW_SHOWNORMAL,
        )
    };
    if started.0 as isize <= 32 {
        let message = windows::core::Error::from_thread().to_string();
        win::inform(
            None,
            &format!("{}\n{message}", text::get("native.updateStartFailed", &[])),
            &text::name(),
            true,
        );
    }
}
