//! Keeps `launcher/version.txt` the single version source: it feeds the executable's
//! version resource and the `LUMINE_VERSION` compile-time constant.
use std::{env, fs, path::Path};

fn valid(version: &str) -> bool {
    version.split('.').count() == 3
        && version.split('.').all(|part| {
            (part == "0" || !part.starts_with('0'))
                && part.len() <= 5
                && part.parse::<u32>().is_ok_and(|value| value <= 65534)
        })
}

fn main() {
    println!("cargo:rerun-if-changed=../launcher/version.txt");
    let file = fs::read_to_string(Path::new("../launcher/version.txt")).expect("launcher/version.txt");
    let version = file.trim().to_string();
    assert!(valid(&version), "launcher/version.txt must be a three-part Windows version, such as 1.0.1: {version}");

    // tauri-build merges TAURI_CONFIG over tauri.conf.json when this script calls it.
    let mut config: serde_json::Value = env::var("TAURI_CONFIG")
        .ok()
        .and_then(|value| serde_json::from_str(&value).ok())
        .unwrap_or_else(|| serde_json::json!({}));
    config["version"] = serde_json::Value::String(version.clone());
    env::set_var("TAURI_CONFIG", config.to_string());
    println!("cargo:rustc-env=LUMINE_VERSION={version}");

    // The application has no capabilities, and tauri-build then has cargo watch the `capabilities`
    // folder; cargo takes a watched folder that is missing as changed, which would compile this
    // crate anew on every build. `capabilities/.gitkeep` is there to keep the folder.
    // What the C# host had: themed controls, started as whoever launches it, and no DPI awareness.
    let windows = tauri_build::WindowsAttributes::new().app_manifest(include_str!("windows-app.manifest.xml"));
    tauri_build::try_build(tauri_build::Attributes::new().windows_attributes(windows)).expect("tauri build");
}
