pub mod command;
pub mod contract;
pub mod process_inventory;
pub mod usbip;

/// Cargo.toml owns the native package release identity, not the wire schema.
pub const PACKAGE_VERSION: &str = env!("CARGO_PKG_VERSION");
