//! omafit — a terminal view of the omarchy-fit bundle.
//!
//! The daemon measures; this crate only displays. It reads
//! `/var/lib/omarchy-fit/bundle.json` and never re-implements the daemon's
//! selection or transport logic.

pub mod backend;
pub mod bundle;
pub mod collector;
pub mod config;
pub mod sparkline;
pub mod term;
pub mod theme;
pub mod ui;

#[cfg(test)]
mod tests;
