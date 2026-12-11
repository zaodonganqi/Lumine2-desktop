//! Pieces shared by the desktop host and its installer: messages, raw Windows helpers and the
//! failure type both of them log.
pub mod failure;
pub mod text;
pub mod win;

pub use failure::{Failure, Result};
