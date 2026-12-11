//! The single-file installer: the desktop host and the package's files as one executable. It
//! writes them into an installation folder and starts the host from there, as the C# installer
//! did before it.
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod acquire;
mod install;
mod payload;
mod window;
mod zip;

use std::{
    io::{self, Write},
    path::{Path, PathBuf},
    process::{Command, Stdio},
};

use lumine2_desktop::{
    failure::{Failure, Result},
    text, win,
};

use window::Preparation;

/// The port the desktop host's panel answers on.
const DEFAULT_PANEL_PORT: u16 = 8765;

/// What the installer reports while it works.
trait Progress {
    /// The old desktop host has been asked to leave; its exit is awaited.
    fn waiting(&mut self);
    /// This many of a known number of files are in place.
    fn advance(&mut self, done: usize, total: usize);
}

fn main() {
    std::process::exit(run());
}

fn run() -> i32 {
    // The first argument is the program itself; the C# argument list did not have it.
    let arguments: Vec<String> = std::env::args_os().map(|argument| argument.to_string_lossy().into_owned()).collect();
    let prepare_only = arguments.len() == 2 && arguments[1] == "--prepare-only";
    let verify = arguments.len() == 3 && arguments[1] == "--verify-ui" && rooted(&arguments[2]);
    // Only a plain start has a person watching it.
    let interactive = arguments.len() == 1;
    if arguments.len() > 1 && !prepare_only && !verify {
        return 2;
    }
    let mut progress = Preparation::new(interactive);
    // The unattended check can watch the preparation window, off the screen.
    if verify && std::env::var_os("LUMINE_VERIFY_INSTALL_WINDOW").is_some() {
        progress = progress.off_screen();
    }
    let may_close = interactive || (verify && std::env::var("LUMINE_VERIFY_AUTO_UPDATE").as_deref() == Ok("1"));
    let base = win::root();
    match start(&arguments, &base, prepare_only, verify, may_close, &mut progress) {
        Ok(code) => code,
        Err(failure) => failed(failure, interactive, &base, &mut progress),
    }
}

/// Prepares the installation and, unless told not to, starts the desktop host from it. Returns
/// the installer's exit code.
fn start(arguments: &[String], base: &Path, prepare_only: bool, verify: bool, may_close: bool, progress: &mut Preparation) -> Result<i32> {
    let root = install::select_root(base)?;
    let data = std::env::var_os("LUMINE_DATA").map(PathBuf::from).unwrap_or_else(|| root.join("data"));
    text::use_saved_locale(&data);
    let key = win::instance_key(&root);
    let port = if verify { requested_port() } else { None }.unwrap_or(DEFAULT_PANEL_PORT);
    let origin = format!("http://127.0.0.1:{port}");
    // One installer at a time for an installation folder.
    let _single = match win::Instance::open(&format!("Local\\Lumine2-Bootstrap-{key}")) {
        Ok(Some(single)) => single,
        Ok(None) => return Err(Failure::io(text::get("native.install.alreadyPreparing", &[]))),
        Err(error) => return Err(Failure::new("System.UnauthorizedAccessException", error.to_string())),
    };
    install::prepare(&root, &key, may_close, &origin, progress)?;
    progress.hide();
    if prepare_only {
        return Ok(0);
    }

    let mut command = Command::new(root.join(install::DESKTOP));
    command.current_dir(&root);
    if verify {
        command.arg("--verify-ui").arg(full_path(&arguments[2]));
    }
    // The host is a window and nothing more: it takes no part in this process's input and output,
    // so whoever reads those sees the installer end when it ends.
    command.stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null());
    let mut host = match command.spawn() {
        Ok(host) => host,
        Err(error) => {
            let code = error.raw_os_error().unwrap_or(0) as u32;
            return Err(Failure::new("System.ComponentModel.Win32Exception", win::system_message(code)));
        }
    };
    if !verify {
        return Ok(0);
    }
    Ok(host.wait()?.code().unwrap_or(1))
}

/// What became of a run that failed, as the C# installer reported it.
fn failed(mut failure: Failure, interactive: bool, base: &Path, progress: &mut Preparation) -> i32 {
    progress.hide();
    // Closing an elevated host needs rights this process lacks: an elevated copy of this
    // installer is started instead, unless this is already that copy.
    if interactive && failure.kind() == Failure::ELEVATION && !win::is_admin() {
        let elevated = std::env::current_exe().map_err(|error| error.to_string()).and_then(|executable| win::elevate(&executable, base));
        match elevated {
            Ok(()) => return 0,
            // The user closed the prompt.
            Err(message) if message.is_empty() => return 1,
            Err(message) => failure = Failure::new("System.ComponentModel.Win32Exception", message),
        }
    }
    if interactive {
        win::inform(None, failure.message(), &text::name(), true);
    } else {
        let _ = writeln!(io::stderr(), "{failure}");
    }
    1
}

/// The port the verification's panel is to answer on, when the check named a usable one.
fn requested_port() -> Option<u16> {
    let number: i32 = std::env::var("LUMINE_PANEL_PORT").ok()?.trim().parse().ok()?;
    (1024..=65535).contains(&number).then_some(number as u16)
}

/// A path that starts from a root, as `C:\`, a bare `\` or `C:` does.
fn rooted(path: &str) -> bool {
    path.starts_with(['\\', '/']) || path.as_bytes().get(1) == Some(&b':')
}

/// The path made absolute and spelled plainly, as `Path.GetFullPath` spelled it.
fn full_path(path: &str) -> String {
    let full = std::path::absolute(path).unwrap_or_else(|_| PathBuf::from(path)).to_string_lossy().into_owned();
    match full.strip_prefix(r"\\?\") {
        // Rust spells a plain path with this prefix once it has made the path absolute.
        Some(plain) if plain.as_bytes().get(1) == Some(&b':') => plain.to_owned(),
        _ => full,
    }
}
