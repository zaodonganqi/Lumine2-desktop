//! Desktop messages. The catalogs in `launcher/locales` are shared with the Python panel,
//! which reads the same files at runtime.
use std::{
    collections::HashMap,
    fs,
    path::Path,
    sync::{Mutex, OnceLock},
};

const DEFAULT_LOCALE: &str = "zh-CN";
const ENGLISH: &str = "en-US";

struct Catalogs {
    locale: String,
    chinese: HashMap<String, String>,
    english: HashMap<String, String>,
}

static TEXT: OnceLock<Mutex<Catalogs>> = OnceLock::new();

fn catalogs<T>(read: impl FnOnce(&mut Catalogs) -> T) -> T {
    let text = TEXT.get_or_init(|| {
        Mutex::new(Catalogs {
            locale: DEFAULT_LOCALE.to_string(),
            chinese: serde_json::from_str(include_str!("../../launcher/locales/zh-CN.json"))
                .expect("zh-CN catalog"),
            english: serde_json::from_str(include_str!("../../launcher/locales/en-US.json"))
                .expect("en-US catalog"),
        })
    });
    let mut text = text.lock().unwrap_or_else(|error| error.into_inner());
    read(&mut text)
}

/// Reads the language the panel last saved, as the Python side stores it.
pub fn use_saved_locale(data: &Path) {
    let mut locale = DEFAULT_LOCALE.to_string();
    let settings = fs::read_to_string(data.join("logs").join("settings.json")).map(|file| serde_json::from_str(&file));
    if let Ok(Ok(serde_json::Value::Object(values))) = settings {
        if values.get("locale").and_then(|value| value.as_str()) == Some(ENGLISH) {
            locale = ENGLISH.to_string();
        }
    }
    catalogs(|text| text.locale = locale);
}

pub fn locale() -> String {
    catalogs(|text| text.locale.clone())
}

/// The product name the panel shows in fixed places, whatever the language.
pub const BRAND: &str = "Lumine 2 一键包";

pub fn name() -> String {
    get("app.name", &[])
}

pub fn get(key: &str, args: &[&str]) -> String {
    catalogs(|text| {
        let format = if text.locale == ENGLISH {
            text.english.get(key)
        } else {
            None
        }
        .unwrap_or_else(|| &text.chinese[key]);
        expand(format, args)
    })
}

/// Expands the `{0}` placeholders of the .NET composite strings the catalogs were written for.
fn expand(format: &str, args: &[&str]) -> String {
    let mut expanded = String::with_capacity(format.len());
    let mut rest = format;
    while let Some(start) = rest.find('{') {
        expanded.push_str(&rest[..start]);
        let after = &rest[start + 1..];
        let placeholder = after.find('}').filter(|end| {
            let index = &after[..*end];
            !index.is_empty() && index.bytes().all(|byte| byte.is_ascii_digit())
        });
        match placeholder {
            Some(end) => {
                let index: usize = after[..end].parse().unwrap();
                expanded.push_str(args.get(index).copied().unwrap_or(&after[..=end]));
                rest = &after[end + 1..];
            }
            None => {
                expanded.push('{');
                rest = after;
            }
        }
    }
    expanded.push_str(rest);
    expanded
}
