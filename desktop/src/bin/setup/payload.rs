//! The payload: the package's files as one zip, appended to this executable when the package is
//! built. The build writes the zip and then a sixteen-byte footer: its length and a mark.
use std::{
    fs::File,
    io::{Read, Seek, SeekFrom},
    path::Path,
};

use lumine2_desktop::{failure::{Failure, Result}, text};

/// The footer at the end of the executable: the zip's length, then this mark.
const MARK: [u8; 8] = *b"L2PYLD01";

/// The zip this executable carries.
pub fn load(executable: &Path) -> Result<Vec<u8>> {
    let mut file = File::open(executable)?;
    let length = file.metadata()?.len();
    let mut found = None;
    if length >= MARK.len() as u64 + 8 {
        file.seek(SeekFrom::End(-(footer_len() as i64)))?;
        let mut footer = [0u8; 16];
        if file.read_exact(&mut footer).is_ok() && footer[8..] == MARK {
            let size = u64::from_le_bytes(footer[..8].try_into().expect("eight bytes"));
            if size <= length - footer.len() as u64 {
                found = Some(size);
            }
        }
    }
    let Some(size) = found else {
        // What the C# installer raised when its embedded resource was missing.
        return Err(Failure::invalid_data(text::get("native.install.noPayload", &[&text::name()])));
    };
    file.seek(SeekFrom::Start(length - footer_len() - size))?;
    let mut bytes = vec![0u8; size as usize];
    file.read_exact(&mut bytes)?;
    Ok(bytes)
}

fn footer_len() -> u64 {
    MARK.len() as u64 + 8
}
