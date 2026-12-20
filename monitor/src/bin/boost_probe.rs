// The local boost probe.
//
// The boost layer needs four local facts and nothing else:
//
//   T_t              package temperature, for thermal headroom
//   freq_t           the core's current frequency, for whether turbo is left
//   cycles_t         reference cycles, when the PMU exposes them
//   instructions_t   retired instructions, when the PMU exposes them
//
// It measures headroom; it does not impose a ceiling. That distinction is the
// whole point: the boost's *local* portion is bounded by physics, and this binary
// reports what the physics currently allows rather than deciding how much of it to
// grant.
//
// On a machine with no thermal zone and no hardware PMU — which is what a VMware
// guest is — the probe returns `hardware: false` with a reason and a source of
// `none` or `software`. The Python side records that refusal and sets the local
// rate to zero *with a reason*; it never substitutes a silent zero.
//
//   boost_probe --json
//   boost_probe --thermal-only --json
//
// No external crates, for the same reason the other binaries here have none:
// crates.io is not reachable from this machine, and a probe that only exists as an
// unbuildable manifest is worse than no probe.

use std::io::Write;
use std::os::raw::{c_int, c_long, c_ulong, c_void};
use std::path::Path;

// perf_event_open's syscall number on x86_64. Read from the architecture rather
// than hardcoded so the file states where the number comes from.
#[cfg(target_arch = "x86_64")]
const SYS_PERF_EVENT_OPEN: c_long = 298;
#[cfg(target_arch = "aarch64")]
const SYS_PERF_EVENT_OPEN: c_long = 241;

const PERF_TYPE_HARDWARE: u32 = 0;
const PERF_TYPE_SOFTWARE: u32 = 1;
const PERF_COUNT_HW_CPU_CYCLES: u64 = 0;
const PERF_COUNT_HW_INSTRUCTIONS: u64 = 1;
const PERF_COUNT_SW_CPU_CLOCK: u64 = 0;

const PERF_EVENT_IOC_ENABLE: c_ulong = 0x2400;
const PERF_EVENT_IOC_DISABLE: c_ulong = 0x2401;
const PERF_EVENT_IOC_RESET: c_ulong = 0x2403;

/// `struct perf_event_attr`, in the kernel's own layout.
///
/// The `size` field tells the kernel how many bytes to copy, and a value *below*
/// the kernel's minimum is rejected with E2BIG rather than being tolerated. A
/// truncated struct therefore fails to open every counter — which is what happened
/// on the first attempt at this probe: 56 bytes, errno 7 on all three events. The
/// full prefix is declared here so `size` matches what the kernel expects.
#[repr(C)]
#[derive(Default)]
struct PerfEventAttr {
    type_: u32,
    size: u32,
    config: u64,
    sample_period_or_freq: u64,
    sample_type: u64,
    read_format: u64,
    flags: u64,
    wakeup_events: u32,
    bp_type: u32,
    config1: u64,
    config2: u64,
    branch_sample_type: u64,
    sample_regs_user: u64,
    sample_stack_user: u32,
    clockid: i32,
    sample_regs_intr: u64,
    aux_watermark: u32,
    sample_max_stack: u16,
    __reserved_2: u16,
    aux_sample_size: u32,
    __reserved_3: u32,
}

extern "C" {
    fn syscall(number: c_long, ...) -> c_long;
    fn ioctl(fd: c_int, request: c_ulong, ...) -> c_int;
    fn read(fd: c_int, buf: *mut c_void, count: usize) -> isize;
    fn close(fd: c_int) -> c_int;
}

struct Counter {
    fd: c_int,
    errno: i32,
}

impl Counter {
    fn open(type_: u32, config: u64) -> Counter {
        let mut attr = PerfEventAttr::default();
        attr.type_ = type_;
        attr.size = std::mem::size_of::<PerfEventAttr>() as u32;
        attr.config = config;
        // disabled = 1, exclude_kernel = 1, exclude_hv = 1. Documented bit
        // positions: disabled is bit 0, exclude_kernel bit 5, exclude_hv bit 6.
        attr.flags = 1 | (1 << 5) | (1 << 6);

        let fd = unsafe {
            syscall(
                SYS_PERF_EVENT_OPEN,
                &attr as *const PerfEventAttr,
                0i32,   // pid: 0 means this process
                -1i32,  // cpu: -1 means any
                -1i32,  // group_fd
                0u64,   // flags
            )
        } as c_int;

        let errno = if fd < 0 {
            std::io::Error::last_os_error().raw_os_error().unwrap_or(0)
        } else {
            0
        };
        Counter { fd, errno }
    }

    fn usable(&self) -> bool {
        self.fd >= 0
    }

    fn reset(&self) {
        if self.usable() {
            unsafe { ioctl(self.fd, PERF_EVENT_IOC_RESET, 0u64) };
        }
    }

    fn enable(&self) {
        if self.usable() {
            unsafe { ioctl(self.fd, PERF_EVENT_IOC_ENABLE, 0u64) };
        }
    }

    fn disable(&self) {
        if self.usable() {
            unsafe { ioctl(self.fd, PERF_EVENT_IOC_DISABLE, 0u64) };
        }
    }

    fn value(&self) -> u64 {
        if !self.usable() {
            return 0;
        }
        let mut buf = [0u8; 8];
        let n = unsafe { read(self.fd, buf.as_mut_ptr() as *mut c_void, 8) };
        if n == 8 {
            u64::from_ne_bytes(buf)
        } else {
            0
        }
    }
}

impl Drop for Counter {
    fn drop(&mut self) {
        if self.fd >= 0 {
            unsafe { close(self.fd) };
        }
    }
}

/// The hottest readable thermal zone, in degrees Celsius.
///
/// Zone values are millidegrees on most drivers and degrees on a few, so the
/// magnitude decides the unit. The hottest zone is used rather than the first: a
/// package is limited by its hottest sensor, and reporting a cool one would grant
/// thermal headroom the silicon does not have.
fn thermal() -> (Option<f64>, String) {
    let mut hottest: Option<(f64, String)> = None;
    let mut checked = 0;

    let entries = match std::fs::read_dir("/sys/class/thermal") {
        Ok(entries) => entries,
        Err(err) => {
            return (None, format!("could not read /sys/class/thermal: {err}"));
        }
    };

    for entry in entries.flatten() {
        let name = entry.file_name().to_string_lossy().to_string();
        if !name.starts_with("thermal_zone") {
            continue;
        }
        let temp_path = entry.path().join("temp");
        let text = match std::fs::read_to_string(&temp_path) {
            Ok(text) => text,
            Err(_) => continue,
        };
        let raw: f64 = match text.trim().parse() {
            Ok(value) => value,
            Err(_) => continue,
        };
        checked += 1;
        let celsius = if raw.abs() > 1000.0 { raw / 1000.0 } else { raw };
        if hottest.as_ref().map(|(t, _)| celsius > *t).unwrap_or(true) {
            hottest = Some((celsius, name));
        }
    }

    match hottest {
        Some((celsius, zone)) => (Some(celsius), format!("{zone} at {celsius:.1}C")),
        None => (
            None,
            format!(
                "no readable temp under /sys/class/thermal ({checked} zones checked); \
                 a virtual machine usually exposes no thermal zone"
            ),
        ),
    }
}

/// The first core's current frequency in MHz, and its maximum.
///
/// `scaling_cur_freq` is in kHz. The maximum comes from
/// `cpuinfo_max_freq` when present, so the probe can say whether turbo headroom
/// remains rather than only what the clock currently is.
fn frequency() -> (u64, u64, String) {
    let mut current = 0u64;
    let mut maximum = 0u64;

    for cpu in 0..64 {
        let base = format!("/sys/devices/system/cpu/cpu{cpu}/cpufreq");
        if !Path::new(&base).is_dir() {
            continue;
        }
        if let Ok(text) = std::fs::read_to_string(format!("{base}/scaling_cur_freq")) {
            if let Ok(khz) = text.trim().parse::<u64>() {
                current = khz / 1000;
            }
        }
        if let Ok(text) = std::fs::read_to_string(format!("{base}/cpuinfo_max_freq")) {
            if let Ok(khz) = text.trim().parse::<u64>() {
                maximum = khz / 1000;
            }
        }
        if current > 0 {
            return (current, maximum, format!("cpu{cpu} at {current}MHz of {maximum}MHz"));
        }
    }

    (
        0,
        0,
        "no cpufreq scaling_cur_freq readable; a virtual machine often exposes none"
            .to_string(),
    )
}

/// Thermal headroom as a fraction: 1.0 when cool, 0.0 at the critical point.
///
/// The same shape `deadline_inheritance.thermal()` uses, so the boost's local rate
/// and the deadline's thermal scaling agree about how hot the machine is. Two
/// different margins computed two different ways would let the deadline tighten
/// while the boost still claimed full headroom.
fn margin(celsius: Option<f64>) -> (f64, String) {
    const CRIT: f64 = 100.0;
    const IDLE: f64 = 45.0;

    match celsius {
        None => (0.0, "no temperature; local headroom is 0 by definition".to_string()),
        Some(value) => {
            let span = CRIT - IDLE;
            if span <= 0.0 {
                return (0.0, "critical is not above idle; no margin is defined".to_string());
            }
            let raw = (CRIT - value) / span;
            let clamped = raw.clamp(0.0, 1.0);
            (
                clamped,
                format!("{value:.1}C gives headroom {clamped:.3} of the {IDLE:.0}-{CRIT:.0}C span"),
            )
        }
    }
}

fn json_escape(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for ch in text.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => out.push(' '),
            c => out.push(c),
        }
    }
    out
}

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let mut json = false;
    let mut thermal_only = false;
    let mut run_ms: u64 = 50;

    let mut i = 1;
    while i < args.len() {
        match args[i].as_str() {
            "--json" => json = true,
            "--thermal-only" => thermal_only = true,
            "--run-ms" => {
                if i + 1 < args.len() {
                    run_ms = args[i + 1].parse().unwrap_or(50);
                    i += 1;
                }
            }
            _ => {}
        }
        i += 1;
    }

    let (celsius, thermal_note) = thermal();
    let (headroom, margin_note) = margin(celsius);
    let (freq_mhz, max_mhz, freq_note) = frequency();

    if thermal_only {
        if json {
            println!(
                "{{\"celsius\":{},\"thermal_margin\":{:.6},\"freq_mhz\":{},\"max_mhz\":{},\
                 \"hardware\":{},\"source\":\"thermal\",\"reason\":\"{}\"}}",
                celsius.map(|c| format!("{c:.2}")).unwrap_or("null".to_string()),
                headroom,
                freq_mhz,
                max_mhz,
                celsius.is_some(),
                json_escape(&format!("{thermal_note}; {margin_note}"))
            );
        } else {
            println!("thermal : {}", thermal_note);
            println!("margin  : {margin_note}");
            println!("freq    : {freq_note}");
        }
        return;
    }

    // The counters. A hardware counter that opens and reads zero is a vPMU stub,
    // and reporting it as a measurement is the failure this probe exists to avoid,
    // so `hardware` is only true when both a hardware counter opened *and* produced
    // a non-zero count.
    let cycles = Counter::open(PERF_TYPE_HARDWARE, PERF_COUNT_HW_CPU_CYCLES);
    let instructions = Counter::open(PERF_TYPE_HARDWARE, PERF_COUNT_HW_INSTRUCTIONS);
    let clock = Counter::open(PERF_TYPE_SOFTWARE, PERF_COUNT_SW_CPU_CLOCK);

    for counter in [&cycles, &instructions, &clock] {
        counter.reset();
        counter.enable();
    }

    // A short busy loop, so the counters have something to count. This is a
    // measurement window, not a delay used to sequence anything.
    let deadline = std::time::Instant::now() + std::time::Duration::from_millis(run_ms);
    let mut acc: u64 = 0;
    while std::time::Instant::now() < deadline {
        for i in 0..10_000u64 {
            acc = acc.wrapping_add(i.wrapping_mul(2654435761));
        }
    }

    for counter in [&cycles, &instructions, &clock] {
        counter.disable();
    }

    let cyc = cycles.value();
    let insn = instructions.value();
    let clock_ns = clock.value();

    let hardware = cyc > 0 && insn > 0;
    let source = if hardware {
        "hardware:cycles,instructions"
    } else if clock_ns > 0 {
        "software:cpu-clock"
    } else {
        "none"
    };

    let mut reasons = vec![thermal_note.clone(), margin_note.clone(), freq_note.clone()];
    if !hardware {
        reasons.push(format!(
            "no hardware PMU: cycles errno {}, instructions errno {}; the counters \
             available are {}",
            cycles.errno, instructions.errno, source
        ));
    }

    let reason = reasons.join("; ");
    // `hardware` describes the *probe*, not the temperature: a machine can expose
    // a thermal zone and no PMU, and the local rate still has thermal headroom.
    // The rate is what consumes this field, so it is true when either half is real.
    let usable = hardware || celsius.is_some();

    if json {
        println!(
            "{{\"celsius\":{},\"thermal_margin\":{:.6},\"freq_mhz\":{},\"max_mhz\":{},\
             \"cycles\":{},\"instructions\":{},\"cpu_clock_ns\":{},\
             \"hardware\":{},\"source\":\"{}\",\"run_ms\":{},\"reason\":\"{}\"}}",
            celsius.map(|c| format!("{c:.2}")).unwrap_or("null".to_string()),
            headroom,
            freq_mhz,
            max_mhz,
            cyc,
            insn,
            clock_ns,
            usable,
            source,
            run_ms,
            json_escape(&reason)
        );
    } else {
        println!("thermal    : {}", thermal_note);
        println!("margin     : {margin_note}");
        println!("freq       : {freq_note}");
        println!("cycles     : {cyc}");
        println!("instrs     : {insn}");
        println!("cpu-clock  : {clock_ns} ns");
        println!("source     : {source}");
        println!("reason     : {reason}");
    }

    let _ = std::io::stdout().flush();
    // Exit 2 when nothing at all could be measured, so a caller can distinguish a
    // refusal from a measurement without parsing the reason string.
    if usable {
        std::process::exit(0);
    }
    std::process::exit(2);
}
