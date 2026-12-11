//! The Python control panel the window hosts: start it, recognise it on its port and stop it.
use std::{
    os::windows::{io::AsRawHandle, process::CommandExt},
    path::{Path, PathBuf},
    process::{Child, Command},
    time::Duration,
};

use reqwest::blocking::Client;
use serde::Deserialize;
use windows::Win32::{
    Foundation::{HANDLE, WAIT_OBJECT_0},
    System::Threading::{CREATE_NO_WINDOW, WaitForSingleObject},
};

use crate::{text, win, Failure};

pub const PROTOCOL: &str = "lumine2-windows-panel/1";
const DEFAULT_PORT: u16 = 8765;

/// The unattended UI check talks to a panel of its own; the normal window always uses the fixed port.
pub fn port(verification: bool) -> u16 {
    if verification {
        if let Some(port) = std::env::var("LUMINE_PANEL_PORT").ok().and_then(|value| value.parse().ok()) {
            if (1024..=65535).contains(&port) {
                return port;
            }
        }
    }
    DEFAULT_PORT
}

pub struct Panel {
    pub port: u16,
    pub origin: String,
    http: Client,
    pub process: Option<Child>,
    /// Whether the panel on the port proved to be the one from this package.
    pub identified: bool,
}

impl Panel {
    pub fn new(port: u16) -> Panel {
        Panel {
            port,
            origin: format!("http://127.0.0.1:{port}"),
            http: Client::builder().no_proxy().timeout(Duration::from_secs(20)).build().expect("loopback client"),
            process: None,
            identified: false,
        }
    }

    /// Starts the panel unless this package's panel already owns the port.
    pub fn start(&mut self, root: &Path, data: &Path, verification: bool) -> Result<(), Failure> {
        let python = root.join("runtime").join("python").join("pythonw.exe");
        let app = root.join("panel").join("app.py");
        if !python.is_file() || !app.is_file() || !root.join("panel").join("web").join("assets").join("app.js").is_file() {
            return Err(Failure::not_found(text::get("native.appFilesMissing", &[&text::name()])));
        }
        if self.identify_offloaded(root)? {
            if verification {
                return Err(Failure::invalid("验收需要独立的控制服务，当前端口已在使用。"));
            }
            self.identified = true;
            return Ok(());
        }

        let mut command = Command::new(python);
        command
            .arg("-B")
            .arg(&app)
            .arg("--manual-start")
            .current_dir(root)
            .env("LUMINE_DATA", data)
            .env("LUMINE_PANEL_PORT", self.port.to_string())
            .env("PYTHONUTF8", "1")
            .creation_flags(CREATE_NO_WINDOW.0);
        self.process = Some(command.spawn()?);
        for _ in 0..100 {
            if self.identify_offloaded(root)? {
                self.identified = true;
                return Ok(());
            }
            // HasExited: the panel gave up before it ever answered.
            if self.process.as_mut().is_some_and(|child| child.try_wait().map_or(true, |state| state.is_some())) {
                break;
            }
            if !win::delay(Duration::from_millis(180)) {
                return Err(Failure::cancelled());
            }
        }
        Err(Failure::invalid(text::get("native.panelStartFailed", &[&self.port.to_string()])))
    }

    fn identify_offloaded(&self, root: &Path) -> Result<bool, Failure> {
        let (http, origin, port, root) = (self.http.clone(), self.origin.clone(), self.port, root.to_path_buf());
        win::offload(move || identify(&http, &origin, port, &root)).unwrap_or_else(|| Err(Failure::cancelled()))
    }

    /// Whether a panel this window started has already gone away.
    pub fn started_and_exited(&mut self) -> bool {
        self.process.as_mut().is_some_and(|child| matches!(child.try_wait(), Ok(Some(_))))
    }

    /// Ends a panel that was started but never answered.
    pub fn kill(&mut self) {
        if let Some(child) = self.process.as_mut() {
            if !matches!(child.try_wait(), Ok(Some(_))) {
                let _ = child.kill();
                let _ = child.wait();
            }
        }
    }

    /// Asks the panel to shut its server down and waits up to five seconds for its process to go
    /// away. The closure is meant for a worker thread: the window keeps answering meanwhile.
    pub fn close_work(&self) -> impl FnOnce() -> Result<(), Failure> + Send + 'static {
        let (client, origin, process) = (
            self.http.clone(),
            self.origin.clone(),
            self.process.as_ref().map(|child| child.as_raw_handle() as isize),
        );
        move || {
            let response = client
                .post(format!("{origin}/api/panel/shutdown"))
                .header(reqwest::header::ORIGIN, &origin)
                .header("X-Lumine2-Panel", PROTOCOL)
                .json(&serde_json::json!({}))
                .send()?;
            if !response.status().is_success() {
                return Err(Failure::http(format!("{} {}", response.status(), response.url())));
            }
            if let Some(process) = process {
                let gone = unsafe { WaitForSingleObject(HANDLE(process as *mut _), 5000) };
                if gone != WAIT_OBJECT_0 {
                    return Err(Failure::timeout(text::get("native.shutdownWait", &[])));
                }
            }
            Ok(())
        }
    }
}

/// Asks the identity endpoint. `Ok(false)` means nobody answered; `Err` means the port is taken by
/// something that is not this package's panel, or answered garbage. Blocking: callers run it off
/// the window thread.
fn identify(http: &Client, origin: &str, port: u16, root: &Path) -> Result<bool, Failure> {
    let Ok(response) = http.get(format!("{origin}/api/identity")).send() else {
        return Ok(false);
    };
    let Ok(body) = response.text() else {
        return Ok(false);
    };
    let identity: Option<Identity> = serde_json::from_str(&body)?;
    let expected = root.to_string_lossy().to_uppercase();
    let foreign = identity.map_or(true, |identity| {
        identity.protocol.as_deref() != Some(PROTOCOL)
            || !identity.package.as_deref().is_some_and(|found| found.to_uppercase() == expected)
    });
    if foreign {
        return Err(Failure::invalid(text::get("native.panelPortBusy", &[&port.to_string()])));
    }
    Ok(true)
}

/// What `/api/identity` reports. Missing fields make the panel foreign, as they did for the C# host.
#[derive(Deserialize)]
struct Identity {
    #[serde(default)]
    protocol: Option<String>,
    #[serde(default)]
    package: Option<String>,
}

/// The folder the panel writes to, as the launcher passes it on.
pub fn data_folder(root: &Path) -> PathBuf {
    std::env::var_os("LUMINE_DATA").map(PathBuf::from).unwrap_or_else(|| root.join("data"))
}
