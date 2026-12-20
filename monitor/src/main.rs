// vpower: a hardware performance monitor, with no external crates.
//
// The plan called for a PyO3 extension built with maturin. That cannot be built
// in this environment: crates.io is unreachable (403) and the local registry has
// no pyo3. A monitor that only exists as an unbuildable Cargo.toml would be worse
// than no monitor, so this is a standalone Rust binary that Python runs as a
// subprocess. Same measured counters, no dependency I cannot fetch.
//
// What it measures, in order of preference:
//
//   1. PERF_TYPE_HARDWARE instructions, cycles, cache-misses
//   2. PERF_TYPE_RAW cpu/ref-cycles, when the PMU exposes it
//   3. PERF_TYPE_SOFTWARE cpu-clock, which always works
//
// The point of the preference order is honesty, not convenience. On this VMware
// guest the hardware counters are absent (ENOENT) and ref-cycles opens but counts
// zero, so a monitor that reported "instructions = 0" would be reporting a stub
// as a measurement. This one reports which source it actually used and refuses
// to claim a hardware signal it did not observe.
//
// Usage:
//   vpower --run-ms 300 --json
//   vpower --probe --json
//
// Exit codes: 0 measured, 2 no counter available.

use std::fmt::Write as _;
use std::time::{Duration, Instant};

const SYS_PERF_EVENT_OPEN: i64 = 298;
const PERF_TYPE_HARDWARE: u32 = 0;
const PERF_TYPE_SOFTWARE: u32 = 1;
const PERF_TYPE_RAW: u32 = 4;

const PERF_COUNT_HW_CPU_CYCLES: u64 = 0;
const PERF_COUNT_HW_INSTRUCTIONS: u64 = 1;
const PERF_COUNT_HW_CACHE_MISSES: u64 = 3;
const PERF_COUNT_SW_CPU_CLOCK: u64 = 0;

const PERF_EVENT_IOC_ENABLE: u64 = 0x2400;
const PERF_EVENT_IOC_DISABLE: u64 = 0x2401;
const PERF_EVENT_IOC_RESET: u64 = 0x2403;

/// struct perf_event_attr, 136 bytes. Only the fields this monitor sets are
/// named; the rest stay zero, which is what the kernel expects for an unused
/// field.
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
    fn syscall(num: i64, ...) -> i64;
    fn ioctl(fd: i32, request: u64, ...) -> i32;
    #[link_name = "read"]
    fn sys_read(fd: i32, buf: *mut std::ffi::c_void, count: usize) -> isize;
    fn close(fd: i32) -> i32;
}

/// One counter, either open or carrying the errno that refused it.
struct Counter {
    label: &'static str,
    kind: &'static str,
    fd: i32,
    errno: i32,
}

impl Counter {
    fn open(label: &'static str, kind: &'static str, type_: u32, config: u64) -> Counter {
        let mut attr = PerfEventAttr::default();
        attr.type_ = type_;
        attr.size = std::mem::size_of::<PerfEventAttr>() as u32;
        attr.config = config;
        // disabled = 1, exclude_kernel = 1, exclude_hv = 1. The bit positions are
        // the documented ones: disabled is bit 0, exclude_kernel bit 5,
        // exclude_hv bit 6.
        attr.flags = 1 | (1 << 5) | (1 << 6);

        let fd = unsafe {
            syscall(
                SYS_PERF_EVENT_OPEN,
                &attr as *const PerfEventAttr,
                0i32,
                -1i32,
                -1i32,
                0u64,
            )
        } as i32;

        let errno = if fd < 0 {
            std::io::Error::last_os_error().raw_os_error().unwrap_or(0)
        } else {
            0
        };
        Counter { label, kind, fd, errno }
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
        let n = unsafe { sys_read(self.fd, buf.as_mut_ptr() as *mut std::ffi::c_void, 8) };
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

/// A workload with a known shape, so two runs are comparable.
///
/// It must be CPU-bound and deterministic: if the work varied between runs, a
/// counter delta would measure the workload rather than the draw.
fn work(ms: u64) -> u64 {
    let deadline = Instant::now() + Duration::from_millis(ms);
    let mut acc: u64 = 0;
    while Instant::now() < deadline {
        for i in 0..10_000u64 {
            acc = acc.wrapping_add(i.wrapping_mul(2654435761));
        }
    }
    acc
}

struct Measurement {
    instructions: u64,
    cycles: u64,
    cache_misses: u64,
    cpu_clock_ns: u64,
    ref_cycles: u64,
    source: String,
    hardware: bool,
}

fn measure(ms: u64) -> Measurement {
    let instructions = Counter::open("instructions", "hardware", PERF_TYPE_HARDWARE, PERF_COUNT_HW_INSTRUCTIONS);
    let cycles = Counter::open("cycles", "hardware", PERF_TYPE_HARDWARE, PERF_COUNT_HW_CPU_CYCLES);
    let misses = Counter::open("cache-misses", "hardware", PERF_TYPE_HARDWARE, PERF_COUNT_HW_CACHE_MISSES);
    let refcycles = Counter::open("ref-cycles", "raw", PERF_TYPE_RAW, 0x0100);
    let clock = Counter::open("cpu-clock", "software", PERF_TYPE_SOFTWARE, PERF_COUNT_SW_CPU_CLOCK);

    let counters = [&instructions, &cycles, &misses, &refcycles, &clock];
    for c in counters.iter() {
        c.reset();
        c.enable();
    }

    let _ = work(ms);

    for c in counters.iter() {
        c.disable();
    }

    let insn = instructions.value();
    let cyc = cycles.value();
    let refc = refcycles.value();

    // A hardware source is only claimed when it produced a non-zero count. A
    // counter that opens and reads zero is a vPMU stub, and calling that a
    // measurement is the failure this monitor exists to avoid.
    let hardware = insn > 0 && cyc > 0;
    let source = if hardware {
        "hardware:instructions,cycles".to_string()
    } else if refc > 0 {
        "raw:ref-cycles".to_string()
    } else {
        "software:cpu-clock".to_string()
    };

    Measurement {
        instructions: insn,
        cycles: cyc,
        cache_misses: misses.value(),
        cpu_clock_ns: clock.value(),
        ref_cycles: refc,
        source,
        hardware,
    }
}

fn json_escape(s: &str) -> String {
    s.replace('\\', "\\\\").replace('"', "\\\"")
}

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let mut ms: u64 = 300;
    let mut json = false;
    let mut probe = false;

    let mut i = 1;
    while i < args.len() {
        match args[i].as_str() {
            "--json" => json = true,
            "--probe" => probe = true,
            "--run-ms" => {
                if i + 1 < args.len() {
                    ms = args[i + 1].parse().unwrap_or(300);
                    i += 1;
                }
            }
            _ => {}
        }
        i += 1;
    }

    if probe {
        let hw = Counter::open("instructions", "hardware", PERF_TYPE_HARDWARE, PERF_COUNT_HW_INSTRUCTIONS);
        let cyc = Counter::open("cycles", "hardware", PERF_TYPE_HARDWARE, PERF_COUNT_HW_CPU_CYCLES);
        let refc = Counter::open("ref-cycles", "raw", PERF_TYPE_RAW, 0x0100);
        let sw = Counter::open("cpu-clock", "software", PERF_TYPE_SOFTWARE, PERF_COUNT_SW_CPU_CLOCK);

        let mut out = String::new();
        let _ = write!(out, "{{\"instructions_open\":{},\"cycles_open\":{},\"ref_cycles_open\":{},\"cpu_clock_open\":{}",
            hw.usable(), cyc.usable(), refc.usable(), sw.usable());
        let _ = write!(out, ",\"instructions_errno\":{},\"cycles_errno\":{}}}", hw.errno, cyc.errno);
        println!("{}", out);
        return;
    }

    let m = measure(ms);
    if json {
        let mut out = String::new();
        let _ = write!(
            out,
            "{{\"instructions\":{},\"cycles\":{},\"cache_misses\":{},\"cpu_clock_ns\":{},\"ref_cycles\":{},\"source\":\"{}\",\"hardware\":{},\"run_ms\":{}}}",
            m.instructions,
            m.cycles,
            m.cache_misses,
            m.cpu_clock_ns,
            m.ref_cycles,
            json_escape(&m.source),
            m.hardware,
            ms
        );
        println!("{}", out);
    } else {
        println!("source        : {}", m.source);
        println!("instructions  : {}", m.instructions);
        println!("cycles        : {}", m.cycles);
        println!("cache-misses  : {}", m.cache_misses);
        println!("ref-cycles    : {}", m.ref_cycles);
        println!("cpu-clock ns  : {}", m.cpu_clock_ns);
    }

    if m.hardware || m.ref_cycles > 0 || m.cpu_clock_ns > 0 {
        std::process::exit(0);
    }
    std::process::exit(2);
}
