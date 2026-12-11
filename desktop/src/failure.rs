//! A failure with the exception type the C# programs would have raised, kept for the log.
use std::fmt;

#[derive(Clone)]
pub struct Failure {
    kind: &'static str,
    message: String,
    cause: Option<String>,
}

pub type Result<T> = std::result::Result<T, Failure>;

impl Failure {
    const CANCELLED: &str = "System.OperationCanceledException";
    /// The installer asks to be elevated when it cannot close a desktop host that runs elevated.
    pub const ELEVATION: &str = "UpdateElevationRequired";

    pub fn new(kind: &'static str, message: impl Into<String>) -> Failure {
        Failure { kind, message: message.into(), cause: None }
    }

    pub fn io(message: impl Into<String>) -> Failure {
        Failure::new("System.IO.IOException", message)
    }

    pub fn http(message: impl Into<String>) -> Failure {
        Failure::new("System.Net.Http.HttpRequestException", message)
    }

    pub fn not_found(message: impl Into<String>) -> Failure {
        Failure::new("System.IO.FileNotFoundException", message)
    }

    pub fn invalid(message: impl Into<String>) -> Failure {
        Failure::new("System.InvalidOperationException", message)
    }

    pub fn invalid_data(message: impl Into<String>) -> Failure {
        Failure::new("System.IO.InvalidDataException", message)
    }

    pub fn timeout(message: impl Into<String>) -> Failure {
        Failure::new("System.TimeoutException", message)
    }

    pub fn cancelled() -> Failure {
        Failure::new(Failure::CANCELLED, "The operation was canceled.")
    }

    /// The WebView2 download message, with what went wrong kept for the log.
    pub fn download_failed(cause: impl Into<String>) -> Failure {
        Failure {
            kind: "System.IO.IOException",
            message: crate::text::get("native.webviewDownloadFailed", &[]),
            cause: Some(cause.into()),
        }
    }

    pub fn runtime_missing() -> Failure {
        Failure::new(
            "Microsoft.Web.WebView2.Core.WebView2RuntimeNotFoundException",
            "Couldn't find a compatible Webview2 Runtime installation to host WebViews. (0x8007139F)",
        )
    }

    /// The exception type this failure stands for.
    pub fn kind(&self) -> &'static str {
        self.kind
    }

    /// What the programs showed for it, as an exception's `Message`.
    pub fn message(&self) -> &str {
        &self.message
    }

    pub fn is_cancelled(&self) -> bool {
        self.kind == Failure::CANCELLED
    }
}

impl fmt::Display for Failure {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(formatter, "{}: {}", self.kind, self.message)?;
        if let Some(cause) = &self.cause {
            write!(formatter, "\n   ---> {cause}")?;
        }
        Ok(())
    }
}

impl fmt::Debug for Failure {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        fmt::Display::fmt(self, formatter)
    }
}

impl From<std::io::Error> for Failure {
    fn from(error: std::io::Error) -> Failure {
        Failure::io(error.to_string())
    }
}

impl From<reqwest::Error> for Failure {
    fn from(error: reqwest::Error) -> Failure {
        Failure::http(error.to_string())
    }
}

impl From<serde_json::Error> for Failure {
    fn from(error: serde_json::Error) -> Failure {
        Failure::new("System.ArgumentException", error.to_string())
    }
}

impl From<windows::core::Error> for Failure {
    fn from(error: windows::core::Error) -> Failure {
        Failure::new("System.Runtime.InteropServices.COMException", error.to_string())
    }
}

impl From<tauri::Error> for Failure {
    fn from(error: tauri::Error) -> Failure {
        Failure::new("Tauri.Error", error.to_string())
    }
}

impl From<webview2_com::Error> for Failure {
    fn from(error: webview2_com::Error) -> Failure {
        match error {
            webview2_com::Error::WindowsError(error) => Failure::from(error),
            error => Failure::new("Microsoft.Web.WebView2.Core", error.to_string()),
        }
    }
}
