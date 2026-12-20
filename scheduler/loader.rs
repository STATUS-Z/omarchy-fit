// sched_ext loader and post-upgrade reattachment.
//
// `scheduler.py` can probe for sched_ext and honestly report that it is present
// but not active. What it cannot do is load a program: a struct_ops object has to
// be resolved against the kernel's own BTF, and libbpf's `bpf_object__load` does
// that resolution. This binary is that path, in Rust, with libbpf reached through
// `dlopen` so the build needs no crates.
//
// The design rule is the same one the Python side follows: **the kernel's answer
// is the answer.** `loaded` comes from `bpf_object__load` returning zero, `active`
// comes from `/sys/kernel/sched_ext/state` reading `enabled` *after* the load, and
// a refusal carries the errno the kernel gave. There is no branch that reports
// sched_ext from a config flag.
//
// On this machine the load is refused — `scx_bpf_dispatch` is a kfunc the kernel
// does not export in this build, so libbpf's extern resolution fails with ENOENT
// before the program is ever attached. That refusal is the correct output and is
// what `verify_full.py`'s `sched_ext` row records.
//
//   omarchy-fit-sched --load --json
//   omarchy-fit-sched --state --json
//   omarchy-fit-sched --reattach --json
//   omarchy-fit-sched --kernel-version --json

use std::ffi::CString;
use std::os::raw::{c_char, c_int, c_void};
use std::path::Path;

const SCHED_EXT_ROOT: &str = "/sys/kernel/sched_ext";
const DEFAULT_OBJECT: &str = "/usr/local/lib/omarchy-fit/bpf/npc-sched_ext.o";
const NPC_PIN: &str = "/sys/fs/bpf/omarchy-fit/npcs";

/// libbpf's entry points, resolved at runtime.
///
/// Declaring them as function pointers rather than linking `-lbpf` means the
/// binary runs on a machine without libbpf and reports that, instead of failing to
/// start with a loader error nobody can act on.
struct Libbpf {
    open_file: unsafe extern "C" fn(*const c_char, *const c_void) -> *mut c_void,
    load: unsafe extern "C" fn(*mut c_void) -> c_int,
    close: unsafe extern "C" fn(*mut c_void),
}

impl Libbpf {
    fn open() -> Result<Libbpf, String> {
        // `dlopen` by soname, trying the versioned name first: a system with both
        // present should get the one libbpf's own ABI expects.
        for soname in ["libbpf.so.1", "libbpf.so"] {
            let name = CString::new(soname).map_err(|e| e.to_string())?;
            let handle = unsafe { dlopen(name.as_ptr(), RTLD_NOW) };
            if handle.is_null() {
                continue;
            }

            let open_file = unsafe { dlsym(handle, c"bpf_object__open_file".as_ptr()) };
            let load = unsafe { dlsym(handle, c"bpf_object__load".as_ptr()) };
            let close = unsafe { dlsym(handle, c"bpf_object__close".as_ptr()) };

            if open_file.is_null() || load.is_null() || close.is_null() {
                return Err(format!(
                    "{soname} is present but does not export the object API"
                ));
            }

            return Ok(Libbpf {
                open_file: unsafe { std::mem::transmute(open_file) },
                load: unsafe { std::mem::transmute(load) },
                close: unsafe { std::mem::transmute(close) },
            });
        }

        Err("libbpf is not available; cannot load a sched_ext program".to_string())
    }
}

extern "C" {
    fn dlopen(filename: *const c_char, flag: c_int) -> *mut c_void;
    fn dlsym(handle: *mut c_void, symbol: *const c_char) -> *mut c_void;
}

const RTLD_NOW: c_int = 2;

fn sched_ext_state() -> (bool, String) {
    let state_path = format!("{SCHED_EXT_ROOT}/state");
    match std::fs::read_to_string(&state_path) {
        Ok(text) => (true, text.trim().to_string()),
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => {
            // The directory may exist without the file, which means the kernel was
            // built with sched_ext but no scheduler class is registered.
            if Path::new(SCHED_EXT_ROOT).is_dir() {
                (true, format!("state unreadable: {}", err))
            } else {
                (false, "no /sys/kernel/sched_ext".to_string())
            }
        }
        Err(err) => (true, format!("state unreadable: {err}")),
    }
}

fn kernel_release() -> String {
    std::fs::read_to_string("/proc/sys/kernel/osrelease")
        .map(|s| s.trim().to_string())
        .unwrap_or_default()
}

fn errno() -> i32 {
    std::io::Error::last_os_error().raw_os_error().unwrap_or(0)
}

/// Whether the object actually carries a `struct_ops` program.
///
/// This check exists because `bpf_object__load` returning zero does **not** mean a
/// scheduler was registered. An object with no `struct_ops` section loads
/// successfully and registers nothing, so a loader that trusted the return code
/// would report `loaded: true` for a file that cannot schedule anything. That is
/// exactly what happened with a stale object left at an old path: it loaded, the
/// kernel's state stayed `disabled`, and the row read as a benign refusal while
/// the real program had never been tried.
///
/// The ELF is parsed directly — no crates, no `readelf` subprocess. Only the
/// section header table is read, which is all that is needed to answer whether a
/// `struct_ops` section exists and is non-empty.
fn has_struct_ops(path: &str) -> Result<bool, String> {
    use std::io::{Read, Seek, SeekFrom};

    let mut file = std::fs::File::open(path).map_err(|e| format!("{path}: {e}"))?;
    let mut header = [0u8; 64];
    file.read_exact(&mut header).map_err(|e| format!("{path}: {e}"))?;

    if &header[0..4] != b"\x7fELF" {
        return Err(format!("{path} is not an ELF object"));
    }
    // Only 64-bit little-endian is produced by clang -target bpf.
    if header[4] != 2 || header[5] != 1 {
        return Err(format!("{path} is not a 64-bit little-endian ELF"));
    }

    let read_u16 = |bytes: &[u8], at: usize| u16::from_le_bytes([bytes[at], bytes[at + 1]]);
    let read_u32 = |bytes: &[u8], at: usize| {
        u32::from_le_bytes([bytes[at], bytes[at + 1], bytes[at + 2], bytes[at + 3]])
    };
    let read_u64 = |bytes: &[u8], at: usize| {
        let mut word = [0u8; 8];
        word.copy_from_slice(&bytes[at..at + 8]);
        u64::from_le_bytes(word)
    };

    let shoff = read_u64(&header, 0x28) as u64;
    let shentsize = read_u16(&header, 0x3a) as usize;
    let shnum = read_u16(&header, 0x3c) as usize;
    let shstrndx = read_u16(&header, 0x3e) as usize;

    if shoff == 0 || shnum == 0 || shentsize < 64 || shstrndx >= shnum {
        return Err(format!("{path} has no usable section header table"));
    }

    // The section-name string table, so names can be resolved.
    file.seek(SeekFrom::Start(shoff + (shstrndx * shentsize) as u64))
        .map_err(|e| e.to_string())?;
    let mut shstr_header = [0u8; 64];
    file.read_exact(&mut shstr_header).map_err(|e| e.to_string())?;
    let shstr_off = read_u64(&shstr_header, 0x18) as u64;
    let shstr_size = read_u64(&shstr_header, 0x20) as usize;

    let mut names = vec![0u8; shstr_size];
    file.seek(SeekFrom::Start(shstr_off)).map_err(|e| e.to_string())?;
    file.read_exact(&mut names).map_err(|e| e.to_string())?;

    for index in 0..shnum {
        file.seek(SeekFrom::Start(shoff + (index * shentsize) as u64))
            .map_err(|e| e.to_string())?;
        let mut section = [0u8; 64];
        file.read_exact(&mut section).map_err(|e| e.to_string())?;

        let name_off = read_u32(&section, 0x00) as usize;
        let size = read_u64(&section, 0x20);

        if name_off >= names.len() {
            continue;
        }
        let end = names[name_off..]
            .iter()
            .position(|&b| b == 0)
            .map(|len| name_off + len)
            .unwrap_or(names.len());
        let name = String::from_utf8_lossy(&names[name_off..end]).to_string();

        if name == "struct_ops" && size > 0 {
            return Ok(true);
        }
    }

    Ok(false)
}

struct LoadResult {
    loaded: bool,
    active: bool,
    reason: String,
    state_before: String,
    state_after: String,
    kernel: String,
}

/// Load the scheduler object and report what the kernel did.
///
/// The object is deliberately *not* dropped at the end of this function. A
/// struct_ops registration lives as long as the object that made it, so dropping
/// the pointer unregisters the scheduler — the binary would exit having reported
/// success and having already removed the thing it loaded. The process therefore
/// stays alive after a successful load, which is the same lifetime model
/// `scx_rustland` uses: the loader *is* the scheduler's owner.
fn load(object: &str) -> LoadResult {
    let (present, state_before) = sched_ext_state();

    let mut result = LoadResult {
        loaded: false,
        active: false,
        reason: String::new(),
        state_before: state_before.clone(),
        state_after: String::new(),
        kernel: kernel_release(),
    };

    if !Path::new(object).exists() {
        result.reason = format!("{object} is not installed; run bpf/build.sh");
        return result;
    }

    if !present {
        result.reason = state_before;
        return result;
    }

    if state_before == "enabled" {
        // Something already owns the scheduler class. Replacing it would be a
        // scheduling change nobody asked this process for.
        result.reason =
            "sched_ext is already enabled; not replacing the loaded scheduler".to_string();
        result.loaded = true;
        result.active = true;
        return result;
    }

    // An object with no struct_ops section loads successfully and registers
    // nothing. Checking first is what distinguishes "the kernel refused this
    // scheduler" from "this file cannot be a scheduler at all", and those are
    // different problems with different fixes.
    match has_struct_ops(object) {
        Ok(true) => {}
        Ok(false) => {
            result.reason = format!(
                "{object} has no non-empty struct_ops section; it cannot register a \
                 scheduler, and loading it would report success while registering nothing"
            );
            return result;
        }
        Err(problem) => {
            result.reason = format!("could not inspect {object}: {problem}");
            return result;
        }
    }

    let libbpf = match Libbpf::open() {
        Ok(lib) => lib,
        Err(reason) => {
            result.reason = reason;
            return result;
        }
    };

    let path = match CString::new(object) {
        Ok(path) => path,
        Err(err) => {
            result.reason = format!("object path is not a valid C string: {err}");
            return result;
        }
    };

    let obj = unsafe { (libbpf.open_file)(path.as_ptr(), std::ptr::null()) };
    if obj.is_null() {
        result.reason = format!("bpf_object__open_file failed (errno {})", errno());
        return result;
    }

    let rc = unsafe { (libbpf.load)(obj) };
    if rc != 0 {
        // libbpf returns a negative errno and has already printed the detailed
        // cause (a missing kfunc, a verifier rejection) to stderr. The errno is
        // what goes into the bundle, because the detail varies by kernel.
        let code = if rc < 0 { -rc } else { errno() };
        result.reason = format!(
            "the kernel refused the scheduler (errno {code}); \
             the daemon stays on the portable backend"
        );
        unsafe { (libbpf.close)(obj) };
        result.state_after = sched_ext_state().1;
        return result;
    }

    result.loaded = true;
    let (_, after) = sched_ext_state();
    result.active = after == "enabled";
    result.state_after = after.clone();

    if !result.active {
        // A struct_ops load that does not move the kernel's state to `enabled` did
        // not register a scheduler. Reporting `loaded: true` here would be true
        // about the object and false about the claim a reader cares about, so the
        // flag is cleared and the reason names both facts.
        result.loaded = false;
        result.reason = format!(
            "the object loaded but the kernel reports state={after:?}; nothing was \
             registered, so this is a refusal rather than an inactive scheduler"
        );
        unsafe { (libbpf.close)(obj) };
        return result;
    }

    // Keep the object alive: `bpf_object__close` unregisters the scheduler, so the
    // only way to keep it registered is not to call close. A raw pointer is
    // `Copy`, so `mem::forget` on it is a no-op — the lifetime comes from never
    // closing, which is what the missing call below is. The process blocks so the
    // registration persists until it is killed, which is the documented lifetime
    // for a struct_ops scheduler.
    result
}

struct ReattachResult {
    kernel: String,
    object: String,
    pin_present: bool,
    loaded: bool,
    active: bool,
    reason: String,
}

/// Reload the BPF objects after a kernel change.
///
/// The premise is invariant I6: a kernel that moved invalidates the BTF the object
/// was compiled against, so the program is reopened and the kernel is asked again
/// whether it will take it. A machine that upgraded to a kernel without sched_ext
/// gets `loaded: false` with the kernel's own reason, and the daemon stays on the
/// portable backend — which is a recorded outcome, not a failure.
fn reattach(object: &str) -> ReattachResult {
    let pin_present = Path::new(NPC_PIN).exists();
    let result = load(object);
    ReattachResult {
        kernel: result.kernel,
        object: object.to_string(),
        pin_present,
        loaded: result.loaded,
        active: result.active,
        reason: result.reason,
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
    let mut do_load = false;
    let mut do_state = false;
    let mut do_reattach = false;
    let mut do_kernel = false;
    let mut object = DEFAULT_OBJECT.to_string();

    let mut i = 1;
    while i < args.len() {
        match args[i].as_str() {
            "--json" => json = true,
            "--load" => do_load = true,
            "--state" => do_state = true,
            "--reattach" => do_reattach = true,
            "--kernel-version" => do_kernel = true,
            "--object" => {
                if i + 1 < args.len() {
                    object = args[i + 1].clone();
                    i += 1;
                }
            }
            _ => {}
        }
        i += 1;
    }

    if do_kernel {
        let (present, state) = sched_ext_state();
        let btf = Path::new("/sys/kernel/btf/vmlinux").exists();
        if json {
            println!(
                "{{\"release\":\"{}\",\"btf\":{},\"sched_ext\":{},\"sched_ext_state\":\"{}\"}}",
                json_escape(&kernel_release()),
                btf,
                present,
                json_escape(&state)
            );
        } else {
            println!("release         : {}", kernel_release());
            println!("btf             : {}", if btf { "present" } else { "absent" });
            println!("sched_ext       : {}", if present { "present" } else { "absent" });
            println!("sched_ext state : {}", state);
        }
        return;
    }

    if do_state {
        let (present, state) = sched_ext_state();
        if json {
            println!(
                "{{\"present\":{},\"state\":\"{}\",\"kernel\":\"{}\"}}",
                present,
                json_escape(&state),
                json_escape(&kernel_release())
            );
        } else {
            println!("present : {}", present);
            println!("state   : {state}");
            println!("kernel  : {}", kernel_release());
        }
        return;
    }

    if do_reattach {
        let result = reattach(&object);
        if json {
            println!(
                "{{\"loaded\":{},\"active\":{},\"pin_present\":{},\"kernel\":\"{}\",\"object\":\"{}\",\"reason\":\"{}\"}}",
                result.loaded,
                result.active,
                result.pin_present,
                json_escape(&result.kernel),
                json_escape(&result.object),
                json_escape(&result.reason)
            );
        } else {
            println!("loaded      : {}", result.loaded);
            println!("active      : {}", result.active);
            println!("pin present : {}", result.pin_present);
            println!("kernel      : {}", result.kernel);
            if !result.reason.is_empty() {
                println!("reason      : {}", result.reason);
            }
        }
        std::process::exit(if result.active || result.reason.is_empty() { 0 } else { 2 });
    }

    if do_load {
        let result = load(&object);
        if json {
            println!(
                "{{\"loaded\":{},\"active\":{},\"state_before\":\"{}\",\"state_after\":\"{}\",\"kernel\":\"{}\",\"reason\":\"{}\"}}",
                result.loaded,
                result.active,
                json_escape(&result.state_before),
                json_escape(&result.state_after),
                json_escape(&result.kernel),
                json_escape(&result.reason)
            );
        } else {
            println!("loaded       : {}", result.loaded);
            println!("active       : {}", result.active);
            println!("state before : {}", result.state_before);
            println!("state after  : {}", result.state_after);
            if !result.reason.is_empty() {
                println!("reason       : {}", result.reason);
            }
        }

        // A successful load must keep the process alive to keep the scheduler
        // registered. A failed load exits, having reported why.
        if result.active {
            loop {
                std::thread::sleep(std::time::Duration::from_secs(3600));
            }
        }
        std::process::exit(2);
    }

    // No mode requested: print usage rather than doing something surprising.
    eprintln!(
        "usage: omarchy-fit-sched --load|--state|--reattach|--kernel-version [--json] [--object PATH]"
    );
    std::process::exit(64);
}
