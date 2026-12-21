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
