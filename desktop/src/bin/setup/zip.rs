//! Reading the payload: the zip's table of files and each file's content. Only what an installer
//! needs, read from the central directory the way .NET's archive class reads it.
use std::{io::{Cursor, Read}, ops::Range};

use flate2::{read::DeflateDecoder, CrcReader};
use lumine2_desktop::failure::{Failure, Result};
use windows::Win32::Globalization::{MultiByteToWideChar, CP_ACP};

/// One file of the payload. `name` is its path with forward slashes.
pub struct Entry {
    pub name: String,
    /// Its length once unpacked.
    pub length: u64,
    /// Everything the zip records about the file outside of the zip's own fields.
    pub attributes: u32,
    method: u16,
    /// The checksum the zip recorded for the content.
    check: u32,
    data: Range<u64>,
}

pub struct Archive<'a> {
    bytes: &'a [u8],
    pub entries: Vec<Entry>,
}

/// A zip field of 32 bits that stood for "look in the extra field" because the value was too big.
const TOO_BIG: u32 = 0xFFFF_FFFF;

fn broken() -> Failure {
    Failure::invalid_data("Central Directory is invalid, either the archive is corrupt or its format is not supported.")
}

fn u16_at(bytes: &[u8], offset: usize) -> u16 {
    u16::from_le_bytes(bytes[offset..offset + 2].try_into().expect("two bytes"))
}

fn u32_at(bytes: &[u8], offset: usize) -> u32 {
    u32::from_le_bytes(bytes[offset..offset + 4].try_into().expect("four bytes"))
}

fn u64_at(bytes: &[u8], offset: usize) -> u64 {
    u64::from_le_bytes(bytes[offset..offset + 8].try_into().expect("eight bytes"))
}

/// A slice of `bytes` that must exist; `None` where the zip points outside itself.
fn part(bytes: &[u8], start: usize, length: usize) -> Option<&[u8]> {
    bytes.get(start..start.checked_add(length)?)
}

impl<'a> Archive<'a> {
    pub fn parse(bytes: &'a [u8]) -> Result<Archive<'a>> {
        // The directory's own record is at the end, after the last file and before any comment.
        let first = bytes.len().saturating_sub(22 + 0xFFFF);
        let mut end = None;
        for at in (first..bytes.len().saturating_sub(21)).rev() {
            if let Some(record) = part(bytes, at, 22) {
                if &record[..4] == b"PK\x05\x06" && at + 22 + u16_at(record, 20) as usize == bytes.len() {
                    end = Some(at);
                    break;
                }
            }
        }
        let end = end.ok_or_else(broken)?;
        let (mut count, mut directory) = (u16_at(bytes, end + 10) as u64, u32_at(bytes, end + 16) as u64);
        if count == 0xFFFF || directory == TOO_BIG as u64 {
            // Large archives say so and keep the real numbers in a record of their own.
            let locator = end.checked_sub(20).ok_or_else(broken)?;
            if part(bytes, locator, 20).ok_or_else(broken)?[..4] != *b"PK\x06\x07" {
                return Err(broken());
            }
            let large = u64_at(bytes, locator + 8) as usize;
            count = u64_at(part(bytes, large, 56).ok_or_else(broken)?, 32);
            directory = u64_at(bytes, large + 48);
        }

        let mut entries = Vec::with_capacity(count.min(1 << 20) as usize);
        let mut at = directory as usize;
        for _ in 0..count {
            let head = part(bytes, at, 46).ok_or_else(broken)?;
            if &head[..4] != b"PK\x01\x02" {
                return Err(broken());
            }
            let name_length = u16_at(head, 28) as usize;
            let extra_length = u16_at(head, 30) as usize;
            let comment_length = u16_at(head, 32) as usize;
            let name_start = at + 46;
            let extra = part(bytes, name_start + name_length, extra_length).ok_or_else(broken)?;
            let mut packed = u32_at(head, 20) as u64;
            let mut length = u32_at(head, 24) as u64;
            let mut local = u32_at(head, 42) as u64;
            // Values too large for their fields are spelt out in the extra field.
            let mut following = 0;
            let mut field = extra;
            while field.len() >= 4 {
                let (kind, size) = (u16_at(field, 0), u16_at(field, 2) as usize);
                let value = field.get(4..4 + size).ok_or_else(broken)?;
                if kind == 0x0001 {
                    for slot in [&mut packed, &mut length, &mut local] {
                        if *slot == TOO_BIG as u64 && following + 8 <= value.len() {
                            *slot = u64_at(value, following);
                            following += 8;
                        }
                    }
                    break;
                }
                field = &field[4 + size..];
            }
            let header = part(bytes, local as usize, 30).ok_or_else(broken)?;
            if &header[..4] != b"PK\x03\x04" {
                return Err(broken());
            }
            let start = local as usize + 30 + u16_at(header, 26) as usize + u16_at(header, 28) as usize;
            let name = part(bytes, name_start, name_length).ok_or_else(broken)?;
            part(bytes, start, packed as usize).ok_or_else(broken)?;
            entries.push(Entry {
                name: text(name, u16_at(head, 8)),
                length,
                attributes: u32_at(head, 38),
                method: u16_at(head, 10),
                check: u32_at(head, 16),
                data: start as u64..start as u64 + packed,
            });
            at = name_start + name_length + extra_length + comment_length;
        }
        Ok(Archive { bytes, entries })
    }

    /// Opens the file's content for reading, unpacked. It fails now when the zip says the file is
    /// packed in a way nothing here reads, and on the last read when what came out is not what the
    /// zip recorded.
    pub fn open(&self, index: usize) -> std::io::Result<Box<dyn Read + 'a>> {
        let entry = &self.entries[index];
        let packed = &self.bytes[entry.data.start as usize..entry.data.end as usize];
        let content: Box<dyn Read + 'a> = match entry.method {
            8 => Box::new(DeflateDecoder::new(packed)),
            0 => Box::new(Cursor::new(packed)),
            _ => return Err(std::io::Error::new(std::io::ErrorKind::InvalidData, Damaged)),
        };
        Ok(Box::new(Checked { content: CrcReader::new(content), expected: entry.check, remaining: entry.length }))
    }
}

/// Why a file's content could not be read as recorded: an unreadable way of packing, or content
/// that is not what the zip's checksum and length say it is.
#[derive(Debug)]
pub struct Damaged;

impl std::fmt::Display for Damaged {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter.write_str("The archive entry is not the content the archive records.")
    }
}

impl std::error::Error for Damaged {}

/// A file's content on its way out. When it ends, the checksum and the length the zip recorded
/// must be those of everything that went through.
struct Checked<R: Read> {
    content: CrcReader<R>,
    expected: u32,
    remaining: u64,
}

impl<R: Read> Read for Checked<R> {
    fn read(&mut self, into: &mut [u8]) -> std::io::Result<usize> {
        let count = self.content.read(into)?;
        let spoiled = count == 0 && (self.remaining != 0 || self.content.crc().sum() != self.expected)
            || count as u64 > self.remaining;
        if spoiled {
            return Err(std::io::Error::new(std::io::ErrorKind::InvalidData, Damaged));
        }
        self.remaining -= count as u64;
        Ok(count)
    }
}

/// An entry's name as it was stored: UTF-8 when the zip says so, otherwise the system's own
/// character set, with what cannot be read replaced.
fn text(raw: &[u8], flags: u16) -> String {
    let wide = if flags & 0x800 != 0 || raw.is_ascii() {
        String::from_utf8_lossy(raw).into_owned()
    } else {
        // SAFETY: the buffer is sized by the call that reports the name's length, and the input
        // is only read.
        unsafe {
            let units = MultiByteToWideChar(CP_ACP, Default::default(), raw, None).max(0) as usize;
            let mut buffer = vec![0u16; units];
            MultiByteToWideChar(CP_ACP, Default::default(), raw, Some(&mut buffer));
            String::from_utf16_lossy(&buffer)
        }
    };
    wide.chars().map(|unit| if unit == '\0' { '\u{FFFD}' } else { unit }).collect()
}
