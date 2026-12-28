// Dev-only proof that the terminal is restored when omafit panics mid-draw.
// Not part of the installed binary: `cargo run --example panic_guard`.
//
// Prints the tty flags before and after the panic so the caller can see whether
// raw mode and the alternate screen were left behind.
//
// `stty` must be given the controlling terminal as stdin; `Command::output()`
// would hand it /dev/null and report nothing, which looks like "restored" when
// it only means "never looked".

use std::process::{Command, Stdio};

fn flags() -> String {
    let out = Command::new("stty")
        .arg("-a")
        .stdin(Stdio::inherit())
        .output()
        .expect("stty");
    let text = String::from_utf8_lossy(&out.stdout).to_string();
    let mut picked: Vec<&str> = text
        .split_whitespace()
        .filter(|f| matches!(*f, "-icanon" | "icanon" | "-echo" | "echo" | "-opost" | "opost"))
        .collect();
    picked.sort_unstable();
    picked.join(" ")
}

fn main() {
    let before = flags();
    println!("PROBE_BEFORE=[{before}]");
    let result = std::panic::catch_unwind(|| {
        let _guard = omafit::term::TerminalGuard::enter().expect("enter");
        println!("PROBE_RAW=[{}]", flags());
        panic!("intentional panic inside the alternate screen");
    });
    let after = flags();
    println!("PROBE_AFTER=[{after}]");
    println!("PROBE_PANICKED={}", result.is_err());
}