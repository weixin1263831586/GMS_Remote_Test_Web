use std::process::Command;

#[test]
fn native_helpers_report_cargo_package_version() {
    for (name, binary) in [
        ("gms-process-inventory", env!("CARGO_BIN_EXE_gms-process-inventory")),
        ("gms-usbip-control", env!("CARGO_BIN_EXE_gms-usbip-control")),
    ] {
        let output = Command::new(binary).arg("--version").output().unwrap();
        assert!(output.status.success());
        assert_eq!(
            String::from_utf8(output.stdout).unwrap().trim(),
            format!("{} {}", name, env!("CARGO_PKG_VERSION"))
        );
    }
}
