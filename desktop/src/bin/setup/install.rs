//! Preparing the installation folder: choosing it, reading what is installed, and publishing the
//! payload's files into it so that a file is never left half replaced.
use std::{
    collections::{HashMap, HashSet},
    fmt,
    fs::{self, OpenOptions},
    os::windows::fs::{MetadataExt, OpenOptionsExt},
    io::{Read, Write},
    path::{Path, PathBuf},
    thread,
    time::Duration,
};

use lumine2_desktop::{failure::{Failure, Result}, text, win};
use sha2::{Digest, Sha256};
use windows::{
    core::PCWSTR,
    Win32::Storage::FileSystem::{
        MoveFileExW, FILE_SHARE_DELETE, FILE_SHARE_READ, MOVE_FILE_FLAGS, MOVEFILE_REPLACE_EXISTING, MOVEFILE_WRITE_THROUGH,
    },
};

use super::{acquire, zip::{Archive, Damaged}, Progress};

pub const DESKTOP: &str = "Lumine2.exe";
const STATE_DIRECTORY: &str = ".lumine2-install";
const STATE_SIGNATURE: &str = "Lumine2 online installation v2";
const LEGACY_SIGNATURE: &str = "Lumine2 online installation v1";
const LEGACY_PACKAGES: [&str; 2] = ["Lumine2-1.0-windows-x64", "Lumine2-1.0-windows-x64-online"];
const DEVICES: [&str; 30] = [
    "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$", "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9", "COM¹", "COM²", "COM³", "LPT¹", "LPT²", "LPT³",
];
const DIRECTORY: u32 = 0x10;
const REPARSE: u32 = 0x400;
const BLOCK: usize = 64 * 1024;

/// A three-part version, as the package's files are versioned.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub struct Version(i32, i32, i32);

impl Version {
    /// This installer's version, from the same file the build reads.
    pub fn current() -> Version {
        Version::parse(env!("LUMINE_VERSION")).expect("LUMINE_VERSION")
    }

    fn parse(text: &str) -> Option<Version> {
        let mut parts = text.split('.');
        let major = parts.next()?.parse().ok()?;
        let minor = parts.next()?.parse().ok()?;
        let build = parts.next()?.parse().ok()?;
        (parts.next().is_none() && build >= 0).then_some(Version(major, minor, build))
    }
}

impl fmt::Display for Version {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(formatter, "{}.{}.{}", self.0, self.1, self.2)
    }
}

/// What is installed in a folder, from the journal the last installer left there.
#[derive(Default)]
struct Installation {
    ready: bool,
    digest: Option<String>,
    version: Option<Version>,
    /// Paths this installation owns, by the name they are compared under.
    owned: HashMap<String, String>,
}

/// The payload's files, in the order the zip lists them and by name ignoring case.
#[derive(Default)]
struct Files {
    names: Vec<String>,
    lengths: Vec<u64>,
    index: HashMap<String, usize>,
    parents: HashSet<String>,
}

impl Files {
    fn len(&self) -> usize {
        self.names.len()
    }

    fn contains(&self, name: &str) -> bool {
        self.index.contains_key(&win::fold(name))
    }

    fn insert(&mut self, name: String, length: u64) {
        self.index.insert(win::fold(&name), self.names.len());
        self.names.push(name);
        self.lengths.push(length);
    }

    fn iter(&self) -> impl Iterator<Item = (&str, u64)> {
        self.names.iter().map(String::as_str).zip(self.lengths.iter().copied())
    }
}

fn show(path: &Path) -> String {
    path.to_string_lossy().into_owned()
}

fn invalid(key: &str, argument: &str) -> Failure {
    Failure::invalid_data(text::get(key, &[argument]))
}

fn attributes(path: &Path) -> Result<Option<u32>> {
    match fs::symlink_metadata(path) {
        Ok(metadata) => Ok(Some(metadata.file_attributes())),
        // Nothing is there; every other failure is reported, as it was.
        Err(error) if matches!(error.raw_os_error(), Some(2) | Some(3)) => Ok(None),
        Err(error) => Err(Failure::io(error.to_string())),
    }
}

/// A folder that is a folder and not a link to one; created when asked and missing.
fn plain_directory(path: &Path, create: bool) -> Result<bool> {
    match attributes(path)? {
        None => {
            if create {
                fs::create_dir_all(path)?;
            }
            Ok(create)
        }
        Some(bits) => {
            if bits & DIRECTORY == 0 || bits & REPARSE != 0 {
                return Err(Failure::io(text::get("native.install.folderLink", &[&show(path)])));
            }
            Ok(true)
        }
    }
}

fn regular_file_exists(path: &Path) -> Result<bool> {
    match attributes(path)? {
        None => Ok(false),
        Some(bits) if bits & (DIRECTORY | REPARSE) != 0 => Err(Failure::io(text::get("native.install.fileLink", &[&show(path)]))),
        Some(_) => Ok(true),
    }
}

/// Where a payload path lands, with each folder on the way checked not to be a link.
fn target(root: &Path, name: &str, create: bool) -> Result<PathBuf> {
    let parts: Vec<&str> = name.split('/').collect();
    let mut parent = root.to_path_buf();
    for part in &parts[..parts.len() - 1] {
        parent.push(part);
        plain_directory(&parent, create)?;
    }
    parent.push(parts[parts.len() - 1]);
    Ok(parent)
}

/// The folder to install into: the one this executable sits in when that is an installation,
/// otherwise `Lumine2` beside it, or the one old package beside it.
pub fn select_root(directory: &Path) -> Result<PathBuf> {
    let here = directory.to_path_buf();
    // The folder itself is never taken for an installation when it is a drive's root.
    if here.parent().is_some() && is_installation_folder(&here)? {
        return Ok(here);
    }
    let normal = here.join("Lumine2");
    if attributes(&normal)?.is_some() {
        return Ok(normal);
    }
    let mut candidates = Vec::new();
    for name in LEGACY_PACKAGES {
        let candidate = here.join(name);
        if is_installation_folder(&candidate)? {
            candidates.push(candidate);
        }
    }
    if candidates.len() > 1 {
        return Err(Failure::io(text::get("native.install.multiple", &[])));
    }
    Ok(candidates.pop().unwrap_or(normal))
}

fn is_installation_folder(root: &Path) -> Result<bool> {
    if !plain_directory(root, false)? {
        return Ok(false);
    }
    let marker_root = root.join(STATE_DIRECTORY);
    if plain_directory(&marker_root, false)? {
        let marker = marker_root.join("state.txt");
        if let Some(bits) = attributes(&marker)? {
            if bits & (DIRECTORY | REPARSE) == 0 {
                if let Some(first) = lines(&marker)?.first() {
                    if first == STATE_SIGNATURE || first == LEGACY_SIGNATURE {
                        return Ok(true);
                    }
                }
            }
        }
    }
    Ok(read_package_version(root)?.is_some())
}

/// The version recorded by an installation that has no journal, when its files say it is one.
fn read_package_version(root: &Path) -> Result<Option<Version>> {
    if !plain_directory(root, false)? {
        return Ok(None);
    }
    let path = root.join("BUILD_INFO.json");
    let Some(bits) = attributes(&path)? else { return Ok(None) };
    if bits & (DIRECTORY | REPARSE) != 0 || fs::symlink_metadata(&path)?.len() > 64 * 1024 {
        return Ok(None);
    }
    let read = fs::read(&path)?;
    let info: serde_json::Value = match serde_json::from_str(&String::from_utf8_lossy(read.strip_prefix(&[0xEF, 0xBB, 0xBF][..]).unwrap_or(&read))) {
        Ok(info) => info,
        Err(_) => return Ok(None),
    };
    let field = |key: &str| info.get(key).and_then(serde_json::Value::as_str);
    if !field("package").is_some_and(|package| LEGACY_PACKAGES.iter().any(|legacy| win::fold(legacy) == win::fold(package)))
        || field("model") != Some("LumineResearch/Lumine2")
    {
        return Ok(None);
    }
    for name in [DESKTOP, "panel/app.py", "client/run.py", "launcher/model_manifest.json", "runtime/python/pythonw.exe"] {
        if !regular_file_exists(&target(root, name, false)?)? {
            return Ok(None);
        }
    }
    // A version that is there but is not a readable `x.y.z` is reported, not ignored.
    Ok(Some(match info.get("version") {
        Some(value) => parse_version(value.as_str(), &path)?,
        None => Version(1, 0, 0),
    }))
}

/// `x.y.z` and nothing else: the C# host accepted no other spelling.
fn parse_version(text: Option<&str>, location: &Path) -> Result<Version> {
    let version = text.and_then(Version::parse).filter(|version| version.to_string() == text.unwrap_or_default());
    version.ok_or_else(|| invalid("native.install.invalidVersion", &show(location)))
}

/// A path the payload may not contain: one that would land outside the installation or in a
/// folder that belongs to the user.
fn validate_name(name: &str) -> Result<()> {
    let parts: Vec<&str> = name.split('/').collect();
    let reserved = [STATE_DIRECTORY, "data", "models"].iter().any(|first| win::fold(first) == win::fold(parts[0]));
    let unsafe_part = parts.iter().any(|part| {
        part.is_empty()
            || part.ends_with('.')
            || part.ends_with(' ')
            || part.chars().any(|unit| unit < ' ' || "\"<>|:*?\\".contains(unit))
            || DEVICES.iter().any(|device| win::fold(device) == win::fold(part.split('.').next().unwrap_or_default().trim_end()))
    });
    if reserved || unsafe_part {
        return Err(invalid("native.install.unsafePath", name));
    }
    Ok(())
}

fn read_archive(archive: &Archive) -> Result<Files> {
    let mut files = Files::default();
    for entry in &archive.entries {
        let name = entry.name.as_str();
        validate_name(name)?;
        let attributes = entry.attributes as i32;
        if (attributes >> 16) & 0xf000 == 0xa000 || attributes & REPARSE as i32 != 0 {
            return Err(invalid("native.install.links", name));
        }
        if files.contains(name) || files.parents.contains(&win::fold(name)) {
            return Err(invalid("native.install.duplicate", name));
        }
        files.insert(entry.name.clone(), entry.length);
        let mut slash = name.rfind('/');
        while let Some(at) = slash {
            let parent = &name[..at];
            if files.contains(parent) {
                return Err(invalid("native.install.conflict", name));
            }
            files.parents.insert(win::fold(parent));
            slash = if at == 0 { None } else { name[..at].rfind('/') };
        }
    }
    if !files.contains(DESKTOP) || !files.contains("panel/web/assets/app.js") || !files.contains("runtime/python/pythonw.exe") {
        return Err(invalid("native.install.incomplete", &text::name()));
    }
    Ok(files)
}

fn read_installation(root: &Path, files: &Files) -> Result<Installation> {
    let mut result = Installation::default();
    if !plain_directory(root, false)? {
        return Ok(result);
    }
    let state_root = root.join(STATE_DIRECTORY);
    let state_path = state_root.join("state.txt");
    if !plain_directory(&state_root, false)? || !regular_file_exists(&state_path)? {
        if let Some(version) = read_package_version(root)? {
            // Before the EXE releases, archives lacked an ownership journal. Adopt only
            // overlapping package files and leave other paths alone.
            for (name, _) in files.iter() {
                if regular_file_exists(&target(root, name, false)?)? {
                    result.owned.insert(win::fold(name), name.to_owned());
                }
            }
            result.version = Some(version);
            return Ok(result);
        }
        let state = win::fold(&show(&state_root));
        for entry in fs::read_dir(root)? {
            if win::fold(&show(&entry?.path())) != state {
                return Err(Failure::io(text::get("native.install.folderOccupied", &[&show(root)])));
            }
        }
        return Ok(result);
    }

    let lines = lines(&state_path)?;
    let versioned = lines.first().is_some_and(|line| line == STATE_SIGNATURE);
    let first_owned = if versioned { 4 } else { 3 };
    let readable = lines.len() > first_owned
        && (versioned || lines[0] == LEGACY_SIGNATURE)
        && matches!(lines[1].as_str(), "ready" | "preparing")
        && lines[2].encode_utf16().count() == 64
        && lines[2].chars().all(|unit| unit.is_ascii_hexdigit());
    if !readable {
        return Err(invalid("native.install.badState", &show(&state_path)));
    }
    result.ready = lines[1] == "ready";
    result.digest = Some(lines[2].clone());
    result.version = Some(if versioned { parse_version(Some(&lines[3]), &state_path)? } else { Version(1, 0, 0) });
    for name in &lines[first_owned..] {
        validate_name(name)?;
        result.owned.insert(win::fold(name), name.clone());
    }
    Ok(result)
}

/// The lines of a text file, split the way every kind of line ending is.
fn lines(path: &Path) -> Result<Vec<String>> {
    let bytes = fs::read(path)?;
    let text = String::from_utf8_lossy(bytes.strip_prefix(&[0xEF, 0xBB, 0xBF][..]).unwrap_or(&bytes));
    let (mut lines, mut current) = (Vec::new(), String::new());
    let mut units = text.chars().peekable();
    while let Some(unit) = units.next() {
        match unit {
            '\r' => {
                lines.push(std::mem::take(&mut current));
                if units.peek() == Some(&'\n') {
                    units.next();
                }
            }
            '\n' => lines.push(std::mem::take(&mut current)),
            unit => current.push(unit),
        }
    }
    if !current.is_empty() {
        lines.push(current);
    }
    Ok(lines)
}

/// Brings the installation folder up to date with this executable's payload. Nothing is written
/// when the folder already holds exactly this payload at this version.
pub fn prepare(root: &Path, key: &str, may_close: bool, origin: &str, progress: &mut dyn Progress) -> Result<()> {
    let payload = super::payload::load(&std::env::current_exe()?)?;
    let digest = Sha256::digest(&payload).iter().map(|byte| format!("{byte:02X}")).collect::<String>();
    let archive = Archive::parse(&payload)?;
    let files = read_archive(&archive)?;
    let installation = read_installation(root, &files)?;
    let current = Version::current();
    if let Some(version) = installation.version.filter(|version| *version > current) {
        return Err(Failure::io(text::get("native.install.downgrade", &[&version.to_string(), &current.to_string()])));
    }
    let mut ready = installation.ready
        && installation.version == Some(current)
        && installation.digest.as_deref() == Some(digest.as_str());
    for (name, length) in files.iter() {
        let target = target(root, name, false)?;
        if !regular_file_exists(&target)? {
            ready = false;
            continue;
        }
        if !installation.owned.contains_key(&win::fold(name)) {
            return Err(Failure::io(text::get("native.install.occupied", &[&show(&target)])));
        }
        ready = ready && fs::symlink_metadata(&target)?.len() == length;
    }
    if ready {
        return Ok(());
    }
    // The running desktop host is asked to leave and kept out until the files are in place.
    let running = acquire::close_and_lock(&format!("Local\\Lumine2-{key}"), &root.join(DESKTOP), may_close, origin, progress)?;
    write_installation(root, &archive, &files, &installation, &digest, progress)?;
    drop(running);
    Ok(())
}

fn write_installation(root: &Path, archive: &Archive, files: &Files, installation: &Installation, digest: &str, progress: &mut dyn Progress) -> Result<()> {
    plain_directory(root, true)?;
    let state_root = root.join(STATE_DIRECTORY);
    plain_directory(&state_root, true)?;
    let state = state_root.join("state.txt");
    let journal_part = state_root.join("state.part");
    let file_part = state_root.join("content.part");
    let mut owned = installation.owned.clone();
    for (name, _) in files.iter() {
        owned.entry(win::fold(name)).or_insert_with(|| name.to_owned());
    }
    save_state(&state, &journal_part, digest, false, owned.values())?;

    remove_part(&file_part)?;
    let total = files.len();
    let mut done = 0;
    progress.advance(done, total);
    for (index, (name, length)) in files.iter().enumerate() {
        let target = target(root, name, true)?;
        let exists = regular_file_exists(&target)?;
        if exists && !installation.owned.contains_key(&win::fold(name)) {
            return Err(Failure::io(text::get("native.install.occupied", &[&show(&target)])));
        }
        if !exists || !same_content(archive, index, name, length, &target)? {
            // A file that does not open is reported before anything is written for it.
            let mut content = archive.open(index).map_err(|error| unreadable(name, &error))?;
            let mut stream = OpenOptions::new().write(true).create_new(true).open(&file_part)?;
            // The part file is closed before it is moved, whatever happened to the copying.
            let copied = std::io::copy(&mut content, &mut stream);
            drop(stream);
            let written = copied.map_err(|error| unreadable(name, &error))?;
            if written != length {
                return Err(invalid("native.install.readFailed", name));
            }
            publish(&file_part, &target, name, exists)?;
        }
        done += 1;
        if done % 32 == 0 || done == total {
            progress.advance(done, total);
        }
    }

    // Files an earlier payload owned and this one no longer has.
    for (_, old) in &installation.owned {
        if files.contains(old) {
            continue;
        }
        let target = target(root, old, false)?;
        if regular_file_exists(&target)? {
            fs::remove_file(&target)?;
        }
    }
    save_state(&state, &journal_part, digest, true, files.names.iter())
}

/// The journal: what is installed, whether that is complete, and every path it owns. It is
/// written beside its place and moved over it, so a cut-short run leaves a readable journal.
fn save_state(
    path: &Path,
    part: &Path,
    digest: &str,
    ready: bool,
    names: impl IntoIterator<Item = impl AsRef<str>>,
) -> Result<()> {
    remove_part(part)?;
    let mut sorted: Vec<String> = names.into_iter().map(|name| name.as_ref().to_owned()).collect();
    sorted.sort_by(|left, right| win::fold(left).cmp(&win::fold(right)));
    let mut lines = vec![
        STATE_SIGNATURE.to_owned(),
        if ready { "ready" } else { "preparing" }.to_owned(),
        digest.to_owned(),
        Version::current().to_string(),
    ];
    lines.extend(sorted);
    let mut journal = String::new();
    for line in &lines {
        journal.push_str(line);
        journal.push_str("\r\n");
    }
    OpenOptions::new().write(true).create_new(true).open(part)?.write_all(journal.as_bytes())?;
    publish(part, path, &format!("{STATE_DIRECTORY}/state.txt"), regular_file_exists(path)?)
}

fn remove_part(path: &Path) -> Result<()> {
    if regular_file_exists(path)? {
        fs::remove_file(path)?;
    }
    Ok(())
}

/// A file of the payload that could not be read as the zip records it. Nothing is written for it.
fn unreadable(name: &str, error: &std::io::Error) -> Failure {
    if error.get_ref().is_some_and(|cause| cause.is::<Damaged>()) {
        return invalid("native.install.readFailed", name);
    }
    // A packed stream that does not unpack; its reader says where it went wrong.
    Failure::invalid_data(error.to_string())
}

/// Whether the file on disk already is this entry's content.
fn same_content(archive: &Archive, index: usize, name: &str, length: u64, target: &Path) -> Result<bool> {
    // A scanner may hold the file briefly. The atomic publish retries sharing errors.
    let opened = OpenOptions::new().read(true).share_mode((FILE_SHARE_READ | FILE_SHARE_DELETE).0).open(target);
    let Ok(mut current) = opened else { return Ok(false) };
    if !current.metadata().map_or(false, |metadata| metadata.len() == length) {
        return Ok(false);
    }
    let mut content = archive.open(index).map_err(|error| unreadable(name, &error))?;
    let (mut incoming, mut installed) = (vec![0u8; BLOCK], vec![0u8; BLOCK]);
    loop {
        let count = match content.read(&mut incoming) {
            Ok(0) => break,
            Ok(count) => count,
            Err(error) => return Err(unreadable(name, &error)),
        };
        if current.read_exact(&mut installed[..count]).is_err() || incoming[..count] != installed[..count] {
            return Ok(false);
        }
    }
    Ok(current.read(&mut [0u8; 1]).unwrap_or(1) == 0)
}

/// Moves a finished file over its target. The staging file and the target share the install
/// volume, and the old file is never removed first.
fn publish(part: &Path, target: &Path, relative: &str, replace: bool) -> Result<()> {
    let flags = MOVEFILE_WRITE_THROUGH | if replace { MOVEFILE_REPLACE_EXISTING } else { MOVE_FILE_FLAGS(0) };
    let (part, target) = (win::wide(&show(part)), win::wide(&show(target)));
    for attempt in 0..=5u32 {
        let outcome = unsafe {
            MoveFileExW(PCWSTR::from_raw(part.as_ptr()), PCWSTR::from_raw(target.as_ptr()), flags)
        };
        if outcome.is_ok() {
            return Ok(());
        }
        // The code behind the failure, as `GetLastError` would have shown it.
        let code = outcome.unwrap_err().code().0 as u32 & 0xFFFF;
        let busy = matches!(code, 5 | 32 | 33 | 1224);
        if !busy || attempt == 5 {
            let hint = if busy { text::get("native.install.busyFile", &[]) } else { String::new() };
            return Err(Failure::io(text::get(
                "native.install.replaceFailed",
                &[relative, &hint, &code.to_string(), &win::system_message(code)],
            )));
        }
        thread::sleep(Duration::from_millis(50u64 << attempt));
    }
    unreachable!("the last attempt returns")
}
