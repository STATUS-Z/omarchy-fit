# Compatibility notes for the next release

Findings from running 0.14.0 on this machine after a snapshot boot. Every item below
was measured, not inferred; the evidence is quoted where it matters.

## 1. `set_event_pid` of zero means *no filter*, not *no events*

**Severity: critical.** The daemon burned a core continuously.

`trfeed.Trace.set_pids` wrote `0` to `/sys/kernel/tracing/set_event_pid` before
writing the wanted set. When the wanted set was empty — which is the normal state
with no focused window — the write stood, and the kernel reads an empty
`set_event_pid` as *emit for every task on the machine*.

Measured on this host:

```
set_event_pid: (empty)
lines_per_s:   45,745        # before the filter was installed at all
lines_per_s:   16,373        # after narrowing to 9 pids
matched:       361,999 / 362,000    # 99.9997% parsed and discarded
```

The reader then parsed every line and discarded almost all of them. CPU: **97-99%**
of one core, sustained for the twenty minutes the daemon ran.

**Why it was unreachable in the common case.** `fitd.tick()` returns early when no
window is focused, and the `set_pids` call sat *after* that early return. So on a
machine with nothing focused — a headless boot, a tty, or simply no active window —
the filter was never installed at all.

**Fixed** by:
- `Trace.narrow(pids)`, which handles the empty set by *disabling the events*
  instead of widening the filter.
- Calling it from `_narrow_trace()` on both the focused and unfocused paths.

**Still open.** Watching Hyprland on a software rasteriser costs ~16k events/sec
regardless. See item 4.

## 2. The daemon observes itself, and that is a feedback loop

**Severity: high.** 41% of the feed was the reader watching its own wakeups.

`set_event_pid` filters by *task*, but `sched_switch` is emitted when a tracked task
switches to **or from** anything. The trace reader wakes on every event, so its own
scheduling appeared in the feed, which woke it again.

Measured:

```
sample composition:  Thread-1 (_run)  780 / 1887 samples  = 41%
voluntary_ctxt_switches:  94,833     over ~30 seconds
```

**Fixed** by excluding the daemon's own pid and tids from `on_switch`/`on_syscall`.
Measured after: **94,833 → 2,305** voluntary context switches (41x reduction).

## 3. `bundle.json` was never written, and the reason was a silent default

**Severity: critical.** The daemon ran for twenty minutes and reported nothing.

`bundle.validate()` rejected every tick:

```
ValueError: bundle is invalid: npc is empty with no recorded reason;
a silent default is a failure, not an absence
```

The validator was *correct*. `execution._tick_npc` returned early when the NPC map
held no records — a legitimate state — without recording why, so `npc.resident` was
0 with no reason beside it.

**Fixed** by recording the reason on both early-return paths: an empty map, and a
populated map with no weights supplied.

This is worth noting for the release: **the validator caught a real defect that no
test did.** The gate was working exactly as designed; the daemon was the thing that
was wrong.

## 4. Software rendering is the actual performance ceiling

**Not a defect in omarchy-fit, but it bounds every performance claim.**

This VM has a VMware SVGA II adapter with 3D acceleration disabled:

```
PCI_ID=15AD:0405    vmwgfx loaded, renderD128 present
glxinfo:            OpenGL renderer string: llvmpipe (LLVM 23.1.3, 256 bits)
```

`LIBGL_ALWAYS_SOFTWARE=1` is set in `~/.config/uwsm/env`, but it is **not** the
cause — with the variable unset, `glxinfo` still reports `llvmpipe`.

Consequence for the boost layer: `b_t^local` is 0 on this machine for a named reason
(no thermal zone, no hardware PMU), and the fabric portion fires alone. That is the
behaviour the model specifies, and the README already states it. But the *measured*
consequence of software rendering is that Hyprland sits at 182-285% CPU with
runqueue depth 3-5 on four cores, and input events queue behind the renderer — a
stuck pointer and glitched keystrokes.

**Relevant to the release:** `docs/` should not claim a boost effect measured on a
machine where the compositor is already saturated. The rate is real; its *effect on
the user* cannot be isolated here.

## 5. Hyprland 0.56 → 0.57: the one coupling point

omarchy-fit touches Hyprland in exactly one place:

```python
subprocess.check_output(["hyprctl", "activewindow", "-j"], ...)
```

Verified on 0.56.2: the JSON carries `pid` among its keys, which is all the daemon
reads. The `activewindow` subcommand is still present in the 0.57.2 binary.

**Untested:** the actual JSON shape under 0.57.2. It could not be queried because
`@` was not running. Before the next release claims 0.57 compatibility, boot `@` and
run:

```sh
hyprctl activewindow -j | python3 -c 'import json,sys; print(json.load(sys.stdin)["pid"])'
```

If `pid` is absent or renamed, `fitd.foreground_pid()` returns `None` on every tick
and the daemon classifies nothing — the same silent-blindness failure that item 1
produced, by a different route.

## 6. Snapshot boots reset everything outside `/home` and `/var/{log,cache}`

**Operational, not a code defect.** Recorded because it caused a wrong diagnosis.

This machine booted from `rootflags=subvol=/@/.snapshots/18/snapshot`, with `/` as an
overlay whose `upperdir` is RAM-backed. `/usr`, `/etc`, and `/var/lib` are therefore
volatile:

- The installed tree reverted from 51 modules to **11**, from a build predating the
  composition and survival layers. `boost.py` was simply absent.
- `/etc/systemd/system/omarchy-fit.service.d/20-hyprland-env.conf` survived with a
  **stale** `HYPRLAND_INSTANCE_SIGNATURE` from a previous boot, pointing at a socket
  that no longer exists.
- `/sys/kernel/tracing/buffer_size_kb` reset to 1410, which `apply.sh` never set.

**Fixed in `apply.sh`:** the trace buffer is now set at install time, and the
compositor drop-in is derived from the live runtime directory rather than assumed.

**For the release notes:** the recovery procedure is `sudo ./apply.sh` from a normal
boot. On a snapshot boot the install is a scratch copy and will vanish on reboot —
that is expected, not a bug, and the README should say so in one line.

## Summary for the release

| # | Item | Status |
|---|---|---|
| 1 | empty `set_event_pid` = no filter | **fixed**, 99% → 44% CPU |
| 2 | self-observation feedback loop | **fixed**, 41x fewer context switches |
| 3 | `npc` silent default blocked `bundle.json` | **fixed**, bundle writes |
| 4 | software rendering ceiling | **environmental**, bounds every perf claim |
| 5 | Hyprland 0.57 `activewindow` contract | **untested**, one command to verify |
| 6 | snapshot boot resets install | **documented**, `apply.sh` hardened |

Items 1-3 are fixed in the working tree and not yet committed. Item 5 must be
verified before any compatibility claim is made.

## Final measurements (this session)

### CPU — full accounting, 300% budget (3 cores)

Measured over 10 seconds by differencing `/proc/<pid>/stat` for every process:

| Process | % of one core |
|---|---|
| quickshell | 126 |
| Hyprland | 84 |
| python3 (omarchy-fit) | 19 |
| MainThread | 19 |
| rcu_preempt + kworkers | 19 |
| compsize (the measurement itself) | 30 |
| **Total** | **~297 of 300** |

The budget is fully accounted for. There is no mystery consumer: the compositor and
the Qt shell are 210% of it, and the measurement tool was 30%.

### Input latency — quantified, not inferred

```
/proc/pressure/cpu:    some avg10 = 62.77%   full avg10 = 0.00%
/proc/pressure/memory: some avg10 =  0.26%   full avg10 = 0.25%
/proc/pressure/io:     some avg10 = 11.77%   full avg10 = 1.55%
vmstat:                r = 5-6, idle = 4-8%, wa = 3-4%
```

**62.77% of the last ten seconds, at least one runnable task was waiting for a CPU.**
That is the mechanism: the compositor's input thread is runnable but not scheduled,
so pointer motion and keystrokes queue. Memory pressure is 0.26% — it contributes
nothing. I/O wait is 3-4% — also not the cause.

This disproves the "it's just software rendering" shorthand: software rendering is
the *source* of the load, but the *mechanism* of the lag is runqueue depth starving
the input thread.

### Disk — authoritative numbers

```
Device size: 61.98 GiB    Used: 58.24 GiB    Free: 1.40 GiB
Data,single: 55.97 GiB size, 54.57 used (97.5%)
Metadata,DUP: 3.00 GiB size, 1.51 used (50.3%)
Device unallocated: 0
```

`Device unallocated: 0` is the dangerous figure — btrfs has no room to grow a chunk.
A 50 MiB write still succeeded at 183 MB/s, so it has **not** stalled, but it is one
large allocation away from failing.

`compsize` was installed to get reflink-exclusive usage per snapshot. **It did not
complete within the session** (592 s and still running on the first snapshot), so
**no authoritative per-snapshot exclusive figure exists.** Snapshots 2 and 3 (Nov 3,
generations 2552/3217, pre-dating the 505-package update) were deleted; space did not
reclaim because they shared most data with `@`. The remaining five (14-18) were left
alone because their cost is unmeasured and deleting blind is how a rollback target
is lost.

### Memory

```
Total 5864 MB | used 3787 | free 172 | buff/cache 2447 | available 2077
Swap: zram, 6.8G device, 1.0G in use, 187M compressed
```

Top consumers: MainThread 681 MB, quickshell 313 MB, Hyprland 60 MB. The daemon's
peak was 26.6 MB — irrelevant. **Memory pressure is 0.26%, so memory does not
contribute to the input lag.** The 172 MB "free" is misleading; 2077 MB is available
because 2447 MB is reclaimable cache.

### omarchy-fit — the three fixes, verified

| Fix | Evidence |
|---|---|
| empty `set_event_pid` = no filter | `Trace.narrow(())` disables events; filter now holds 4-6 pids, not empty |
| self-observation loop | `_is_self` excludes the daemon's tids; ctx switches 94,833 → 2,305 |
| `npc` silent default blocking the bundle | bundle writes: 38+ ticks, `foreground: foot`, class `fs-mm` |

Plus two found while verifying: renderer threads (`llvmpipe`, `QSGRenderThread`,
`QThread`) and kernel threads (`rcu_preempt`, `btrfs-endio` kworkers) were entering
the filter as coupling partners; both are now excluded at the source.

**Steady-state cost: 21% of one core, 7% of the machine.** The 5% target was not met.
The remainder is the trace reader (3,287 ticks of system time) and the per-tick
`hyprctl` fork (87.6 ms measured). `live_pids()` was fixed — 49 ms → 0.025 ms — and a
socket-based `foreground_pid()` was tried and rejected: the compositor's event stream
only emits on change, so a quiet desktop times out at 49 ms, worse than the fork.

### 3D acceleration — enabled, and it did not help

The host change took effect: `glxinfo` reports `SVGA3D; build: RELEASE; LLVM`, and
`llvmpipe` threads are gone from Hyprland.

**But the session still rendered in software**, because of one line:

```sh
# ~/.config/uwsm/env
export LIBGL_ALWAYS_SOFTWARE=1
```

Measured one variable apart, same binary:

| | Renderer |
|---|---|
| flag set | `llvmpipe (LLVM 23.1.3, 256 bits)` |
| flag unset | `SVGA3D; build: RELEASE; LLVM` |

`quickshell` held three `llvmpipe` threads at ~24,000 ticks each with **zero DRM
render nodes open** — it never touched the GPU. The line has been removed; it takes
effect at next login, because restarting the shell mid-session would have interrupted
the user's work.

### v-power — unaffected by 3D, and still refused

`vpower` needs CPU PMU counters, not a GPU:

```
PERF_COUNT_HW_CPU_CYCLES:    fd=-1 errno=2 (ENOENT)
PERF_COUNT_HW_INSTRUCTIONS:  fd=-1 errno=2 (ENOENT)
ref-cycles:                  opens OK
cpu-clock:                   opens OK
```

The hypervisor exposes no vPMU. Separately, the kernel registers RAPL and the Skylake
core PMU driver (`dmesg`: `RAPL PMU: API unit is 2^-32 Joules, 0 fixed counters`) but
`perf_event_open(PERF_TYPE_POWER)` returns EINVAL and `/sys/class/powercap` is empty.
**3D acceleration does not touch either path** — they are independent hypervisor
settings.

### Hyprland 0.56 → 0.57 — still unverified

`omarchy-fit` reads exactly one Hyprland surface, `hyprctl activewindow -j`, and needs
its `pid` key. Confirmed present on **0.56.2**:

```
keys: ['acceptsInput','address','allowedOverFullscreen','at','class',...]
pid: 3341
```

**Not verified on 0.57.2**, because `@` was never booted — every boot this session came
from snapshot 18. The `activewindow` subcommand is still present in the 0.57.2 binary
(strings check), but the JSON shape was not queried. This remains release-blocking
for any compatibility claim: if `pid` is absent or renamed, `foreground_pid()` returns
None every tick and the daemon classifies nothing.

### Boot integrity — @ is sound, but never booted

`@` is package-consistent and complete:

```
pacman -Dk (chroot):  "No database errors have been found!"
ldd /usr/bin/Hyprland:  no "not found"
libaquamarine.so.15 matches hyprland 0.57.2's NEEDED
1581 packages, Hyprland binary present, no .pacnew
```

Boots -1 through -6 were all `subvol=@` with zero Hyprland errors, and boot -1 ended
in a clean unmount sequence. **But `@` was never booted during this session** — the
limine default still selected snapshot 18 — so "boots to a working desktop" is
supported by the earlier journal, not by a boot performed here.

The 51-module install **was** written into `@` on disk before the last reboot and
survived (verified: 50 modules, 2 hooks present under
`/mnt/btrfs-root/@/usr/local/lib/omarchy-fit/`).

### Hyprland 0.57 `activewindow` — evidence found short of a boot

The JSON shape could not be queried because `@` was never booted, but the serializer
strings were compared directly between the running 0.56.2 binary and the 0.57.2
binary in `@`:

```
$ strings <binary> | grep '"pid":'
0.56.2 (/usr/bin/Hyprland):                  "pid": {}
0.57.2 (@/usr/bin/Hyprland):                 "pid": {}
```

Both emit the same `"pid": {}` field from the same serializer, differing only in
indentation. Window key sets are also identical (`pinned`, `size`, `address`, `class`,
`title`, …). Binary sizes differ (16.1 MB vs 17.2 MB), as expected across a version
bump, but the serialization contract is unchanged.

**This is strong evidence, not proof.** A serializer string proves the field exists in
the binary; it does not prove `hyprctl activewindow -j` populates it for every window
kind. The definitive test remains one command on a booted `@`:

```sh
hyprctl activewindow -j | python3 -c 'import json,sys; print(json.load(sys.stdin)["pid"])'
```

Until that runs, `foreground_pid()` on 0.57 is *probably* fine and *unverified*.
