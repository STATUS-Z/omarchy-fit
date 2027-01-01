# Changelog

## 0.21.0 — the fabric was measuring a read-only directory

The headline fix is not a feature. `fabric.usable` had been `0.0` on every tick for
several sessions, with `transport_unreachable` set, and the measurement code was
correct the whole time.

### Fixed

- **The fabric was measuring a directory it could not write.** `LocalBackend` binds its
  sockets under `/tmp/omarchy-fit-fabric-{uid}`, and the unit runs
  `ProtectSystem=strict` with `PrivateTmp=no`, which remounts `/tmp` read-only inside
  the service namespace. `bind()` raised `EROFS`, `_socket_for` caught it and returned
  `None`, and `measure()` honestly reported zero capacity for every bucket — while
  still publishing `peers: 3` and 24 curve points, so the bundle looked like a
  measurement of a machine with no capacity rather than a socket that was never
  created. Verified from the running process's own namespace: `/tmp` READ-ONLY,
  `/home` READ-ONLY, `/run/omarchy-fit` WRITABLE. The socket directory is now resolved
  by probing for a writable location, `/run/omarchy-fit` first.
- **The instrumentation could not report.** It appended to a log under `/home`, also
  read-only under `ProtectHome=read-only`, so the live daemon could never write there.
  Four rounds of debugging concluded "the module is not executing" when it was
  executing and unable to say so. It writes to stderr now, which the journal captures
  and a read-only mount cannot drop.
- **The curve's latencies were a formula.** `measure()` emitted
  `100_000 + index * 900_000 + overhead`, so the step between buckets was 900,000 ns by
  construction. Only the units were measured. Each bucket now runs its own timed echo,
  and the diffs are the machine's rather than a constant's.
- **Clipping never fired.** The configured deadline is 1500 ms and loopback delivers in
  single-digit milliseconds, so `usable` equalled the sum of *every* unit and invariant
  I6 had never run once. The bundle now publishes `fabric.total`, `fabric.clipped`, and
  a `fabric.derived_tau_ns` taken at a stated percentile of the measured latencies, so
  "the bound bit" and "the bound was irrelevant" are distinguishable.
- **The policy path was dead code.** Nothing ever called `NPCMap.spawn`, so the map held
  no records, `_tick_npc` returned early, and `apply_all_weighted` never executed in the
  live daemon. An NPC is now spawned per tracked class and retired when its class goes
  away. First live run: `npc.resident: 1`.
- **A single class could not discriminate.** The polytope normalises to the largest
  demand, so with one class the weight was always 10000 — a constant that arbitrates
  nothing. A lone class now sits at the midpoint of the range (5050), and the policy is
  derived from the class's own measured mix rather than left at the default.
- **Conservation was comparing an offer against a capacity.** `resource.units` is what a
  provider *offers* (a standing 4.0), not work the transport completed, so `work_out`
  was a constant 4.0 no matter what the siphon did. Refusals also recorded the requested
  batch size as if it had moved. Both are fixed: `work_out` counts only what the siphon
  carried, a refusal records `units: 0` with `requested_units` beside it, and the
  siphon reads the same capacity figure the bundle publishes, so `work_out <=
  capacity_in` holds by construction rather than by coincidence.
- **`apply.sh` did not install `contract.json`**, so every consumer silently fell back
  to its compiled defaults — the drift the contract exists to prevent.

### Added

- **The bar plugin shows the calm claim.** `policy.weights` and `policy.arbitration`
  were in the bundle and reached neither the bar nor the tooltip.
- **omafit2 separates the startup experiment from the live reading.** The arbitration
  figure is a one-shot bounded experiment, deliberately not run per tick — a monitor
  that manufactures contention while measuring the machine would be measuring itself.
  It is labelled `arbitration (startup)`, and a new `policy (live)` row shows the weight
  the kernel actually holds plus the resident NPC count.

### Removed

- Four zero-byte files tracked at the repository root: `1667`, `3333`, `10000`, `cgroup`.
  They were named after cgroup weight values and were artifacts of a shell redirect.

## 0.20.0 — omafit 2.0, and the chain that was starved

omafit 2.0 is btop++ with the execution plane added. The from-scratch ratatui UI
stays as the fallback.

### Added

- **`omafit2/`** — btop++ 1.4.8 (Apache-2.0, commit `90b0b43`) with two new files.
  `omafit_bundle.cpp` reads the bundle without a JSON dependency, and every accessor
  returns `std::optional` so an absent measurement cannot be mistaken for a zero.
  `omafit_fabric.cpp` draws the execution-plane box in btop++'s own conventions:
  reader budget with a meter, siphon units, boost rate, deadline tasks and misses,
  self-overhead against its bound, and the reason for whatever is not right.
- **The box is shown by default.** A build that ships it switched off looks identical
  to btop++ and the difference would have to be found in a menu.

### Fixed

- **The siphon compared units to nanoseconds.** `send()` checked
  `capacity_before + units > budget_ns`, so nine units passed a check written for
  nanoseconds and transport could outrun the fabric indefinitely. It now compares
  units against usable capacity and moves the part that fits rather than refusing the
  whole tick — refusing everything starved the chain, because the deadline layer
  always has nine tasks and this fabric never has nine units of capacity.
- **Capacity read as 0.00 from three wrong sources.** `usable_capacity()` was called
  with no argument; a bare `capacity` attribute was tried, which does not exist; and
  `usable_capacity` was looked up on `LocalBackend`, which has no such method. The
  real API is `advertise()`. A capacity of zero reads as a verdict, not an absence.
- **Conservation compared the wrong quantities.** `sent_units` is cumulative since
  daemon start and `deadline.tasks` is work *waiting*, not work done. It now counts
  units the transport actually carried this tick: 4.0 ≤ 8.15.
- **`delta.deadline` was never assigned**, so `deadline.tasks` was always 0 and the
  siphon reported "no critical work" forever. `_last_deadlines` was read through
  `getattr(..., None)` and never written.
- **The siphon compared a duration to an absolute monotonic clock**, so every send
  refused with "deadline already passed".
- **`DEADLINE_NS` was 2 ms against a 1 Hz tick**, so a deadline set this tick had
  always expired before the siphon looked.
- **The reader's intake cap closed its own window**, so the rate-scaled budget shrank
  with it and the reader was compared against 20 ms while spending 134 ms. The cap now
  stops parsing and lets the wall clock close the window.
- **Debug instrumentation was shipping**: `_dbg` opened, serialized, appended and
  closed a 590 MB log every 500 trace lines.
- **The reader paid to drain a backlog it never parsed.** Sleeping accumulated events
  the next window read and discarded. Reader fell from 120–152% of its bound to
  26–62%.

### Removed

- The Qt app, and the tick fallback in `reader_budget.py` / `self_overhead.py`.

## 0.19.0 — the proof-bearing gate

The reader's budget was nanosecond-native only when `schedstat` was readable, and
the gate rows reported measurements without saying which formula they implemented
or whether it was proved. Both are fixed.

### Removed

- **The tick fallback.** `reader_budget.py` no longer reads
  `/proc/self/task/<tid>/stat` fields 14 and 15, and `_TICKS_PER_S` /
  `_read_proc_stat()` are gone. Those fields are in `USER_HZ` ticks, so at 100 Hz
  every reading was rounded to 10 ms — 10% of a 100 ms budget. The source order is
  now `schedstat` ns, then `CLOCK_THREAD_CPUTIME_ID` ns for the calling thread, then
  a refusal with a reason. `ThreadSample.source` is only `schedstat` or
  `thread_clock`.
- **The tick numerator in `self_overhead.py`.** The daemon's CPU is now a nanosecond
  sum over `/proc/self/task/*/schedstat`. The `/proc/stat` denominator stays
  tick-sourced, because it is a denominator: a tick there scales both sides of a
  long interval rather than quantizing the measured quantity.
- **`ticks` as a displayed budget unit.** The plugin hover and the omafit header
  show `cpu_ns` against `budget_ns`, or `unmeasured` with the reason.

### Added

- **`proofs.py`** — the single source of the `proof` field. F-046, F-049, F-050,
  F-052, F-053, F-094, F-095, F-097 and F-100 are `proof missing` in
  `darkfini-math`, so their rows are evidence 3 and say so. F-identity is proved by
  `spec/identity.lean` and reaches evidence 4.
- **Gate rows carry `(id, formula, value, evidence, proof, reason)`.** The emitter
  rejects a row with neither a value nor a reason, because a silent row reads as a
  pass.
- **`life.py`** — `dead(B)` / `alive(S)` from a measured boundary and activity.
  `dead` on an idle machine is a result, not a failure.
- **`alignment_tensor.py`** — `Cell(x . y) = T_align(Cell(x), Cell(y))` over 81
  pairs, monotone, with a planted `LG . CE -> LG` refused.
- **`conservation.py`** — `work_out <= capacity_in` and `source(S) = 0`, refused
  when either term is unmeasured.
- **`witness.py`** — `Discovery = mu X. X | Enum | LeanProve | Witness`. Promotion
  requires replay; the proof decides the evidence level. `lean_prove` returns a
  proof obligation or `not_run`, never a fabricated theorem name.
- **`formula_bindings.py`** — `ADOPTIONS`, checked in both directions so a cited
  formula bound by nothing fails, and a renamed function fails as drift.
- **`bottom.py`** — one `⊥` sentinel. Six modules each declared their own, so
  `x is BOTTOM` was False across module boundaries and every proof check read an
  unproved formula as proved.

### Fixed

- **The daemon crash-looped for 17 hours after a reboot.**
  `ReadWritePaths=/run/omarchy-fit` named a tmpfs path that nothing created on boot,
  so systemd failed the unit with `226/NAMESPACE` and reported
  `activating (auto-restart)` forever. The bundle went stale while the service
  looked healthy. The unit now declares `RuntimeDirectory=omarchy-fit`, and
  `apply.sh` creates the path on every install.

## 0.18.0 — terminal omafit

**omafit** is no longer a Qt window. It is a ratatui TUI: alternate screen, raw
mode, background polling of `bundle.json`, btop-style panels. The bar plugin and
daemon channel are unchanged.

### Added

- **`omafit-tui/`** — Rust + ratatui. `~/.config/omafit/omafit.conf`, optional
  btop-style `.theme` files.
- **Theme follows Omarchy.** omafit reads the `btop.theme` Omarchy already
  generates for the active wallpaper, so a theme change needs no omafit work.
  Panels use btop's box keys (`cpu_box`, `net_box`, `proc_box`, `mem_box`).
  `omafit --theme-info` reports which file won and why.
- **Terminal guard** — `Drop` plus a panic hook restore raw mode, the alternate
  screen, and the cursor on every exit path. `bin/test` asserts this under a real
  pty: raw during a draw, restored after a panic.
- **`bin/check-presets`** — drives all four layouts through a pty, replays the
  escape sequences onto a virtual screen, and asserts the box geometry differs
  for each. A preset key that draws the same thing as another is a dead key, and
  no unit test can see it.
- **`--theme-info`** — answers "my theme is ignored" from the shell, because a
  TUI cannot show you a bug in its own drawing.

### Fixed

- **Colour was silently dropped.** crossterm treats `NO_COLOR` as a reason to
  emit an empty colour, while ratatui still writes the escape wrapper, so the
  terminal received `ESC [ ; m` and the entire UI rendered monochrome. omafit now
  formats cell colours itself instead of letting crossterm decide.
- **`theme[key] = "..."` with a space before `=`** was dropped by the theme
  parser, which made half a hand-written theme look ignored.

### Changed

- `apply.sh` installs `omafit-tui` (Rust + ratatui) into `~/.local/bin`, builds
  as the invoking user so `target/` is never left root-owned, and writes a
  `Terminal=true` launcher entry.
- The Qt tree `omafit/` is removed.

## 0.17.0 — the lawful view

The daemon already measured. This release shows it, and it stops inventing a
hardware counter the machine does not have.

v-power no longer refuses the whole gate because a VMware guest has no PMU.
The evidence is cgroup v2 `cpu.stat` / `cpu.pressure` plus fabric `V_t(tau_2)`:
`delta_throughput_index` and `delta_capacity_density`. The optional PMU is
enrichment. The gate is Lawful Good: it observes; it does not spin a busy loop
or burn a core confirming `ENOENT`. A window over `H_reader` is discarded with
no retry — it will not eat the performance it is meant to empower.

The visualization layer reads the same `/var/lib/omarchy-fit/bundle.json`
channel. **omafit** is a btop-shaped Qt app (Esc/m menu, Options/Help/Quit,
gauges, v-power box). The bar plugin is the runcat sprite tinted as a traffic
light: full green is running perfect; full red is when running like shit.

### Added

- **`vpower.py` software path** — `cpu.stat`, `cpu.pressure`,
  `fabric.usable_capacity(tau_2)`. `source = cgroup_v2_software`,
  `hardware = False` on a VM. `cell = LG`.
- **`verify_vpower.py`** — parser, delta arithmetic, refusal, no busy loop.
- **`omafit/`** — Qt Quick TUI. Keyboard first, theme from `colors.toml`,
  language from Omarchy. Prefs in `~/.config/omafit/omafit.json`.
- **`plugins/local.omafit.omafit/`** — bar widget. Click opens
  `omarchy-launch-or-focus-tui omafit`. Installs to
  `~/.config/omarchy/plugins/`, never `/usr/share/omarchy/`.

### Changed

- v-power README row: measured on this VM, not refused for a missing PMU.
- `apply.sh` installs the plugin into the user's Omarchy plugin dir and, when
  cmake is present, omafit into `~/.local`.

## 0.16.0 — the lawful reader

The boost side was already here. This adds its opposite: the trace reader now
selects its own architecture under a hard budget, and the transport side gets a
lawful channel that moves work without pretending to grow the fabric.

The reader was consuming roughly one core continuously and `self_overhead` could
not see it. That gate samples the whole daemon's `RUSAGE_SELF` over a short
interval, so a busy reader is diluted by every idle thread and a sustained plateau
is hidden by a ratio recomputed before it shows.

### Added

- **`reader_fitness.py`** — F‑053's constrained argmax over a bounded candidate
  set, F‑052's fitness, F‑049/F‑050's irreversible cutoff with zero retry, and
  F‑046's `floor(exp(tau_2 / Lambda_0))` throughput bound. `size(a)` is the
  *measured* reader-thread CPU per window, so a candidate is only selected on
  evidence of what it actually cost.
- **`reader_budget.py`** — the reader thread's own CPU, from
  `/proc/self/task/<tid>/stat` and `schedstat`, over a sustained window rather than
  a 50 ms sample. Past the cutoff it sleeps to the next window boundary instead of
  looping inside the current one.
- **`siphon.py`** — the transport counterpart. Moves critical work under the same
  budget and cutoff. `peers_after == peers_before` with `ok=True` is the normal,
  correct outcome; constructing it in the boost's CG cell raises.
- **`verify_reader.py`** — `reader_sim` checks the four formulas against values
  computed by hand; `reader_live` measures one real window and reports `not_run`
  with a reason where the thread cannot be measured.
- Five gate rows: `reader_selection`, `reader_cutoff`, `reader_throughput`,
  `reader_alignment`, `siphon_alignment`. Each prints a measured value or a reason.
- Five invariants, I48–I52, in `spec/invariants.yaml`.

### Changed

- **`trfeed.py`** — the fixed reader loop is replaced by select, measure, cutoff,
  cap, record. Over-budget windows close with `Loss = ⊥` and `Retry = 0`.
- **`bundle.py`** — `ReaderState` and `SiphonState`. `validate()` rejects a `fired`
  reader with no measured CPU, a `not_run` reader with no reason, a non-zero
  `retry`, and a reader or siphon outside `{LG, LN}`.
- **`execution.py`** — `attach_reader()` and the two ticks, after the boost and
  before replay.
- **`config.py`** — the six reader constants and `SIPHON_CAPACITY_BUDGET_NS`.

### Fixed

- The reader path had two hooks that were read but never assigned, so the budget
  gate existed and nothing fed it. The daemon ran at 96% of a core with
  `reader.reason` stuck on "no trace reader attached". Measured after wiring: the
  reader reports 218 ms of CPU over a 2.08 s window against a 100 ms budget, so
  F‑049 sets `Loss = ⊥` and F‑050 sets `Retry = 0`. The daemon went from 96% of a
  core to 6.4%, and the reader thread from 83% to 5%.

### Alignment

`Cell(reader) ∈ {LG, LN}` and `Cell(siphon) ∈ {LG, LN}`; the boost stays
Chaotic Good. The reader enforces the budget and the cutoff and does not grow
itself, which is what distinguishes it from the boost.

## 0.8.0 — the gated execution plane

The daemon gains a second plane: kernel-resident state, a hard coherence
deadline, induced stress, a transport fabric, and a bounded evolutionary search.
Every piece is behind a gate, and each gate either produces a number or says it
does not.

### Added

- **`bundle.py`** — the full report schema. `bundle.json` carries the complete
  state; `model.json` becomes a projection of it with exactly the keys older
  readers expect, so existing consumers keep working.
- **`deadline.py`** — `runtime`/`deadline`/`period` through `sched_setattr` with
  `SCHED_DEADLINE`. Refusal is reported with its errno, never swallowed.
- **`induction.py`** — bounded perturbation inside a child cgroup with a
  watchdog, a hard duration cap, and a dry-run `plan()`. `measure()` refuses
  without `allow=True`.
- **`npc.py`**, **`bpf/npc.bpf.c`** — an NPC population in a pinned eBPF map at
  `/sys/fs/bpf/omarchy-fit/npcs`. Identity, generation, and `born_ns` survive a
  daemon restart. Retirement is explicit and idempotent.
- **`scheduler.py`** — backend selection with a real `sched_ext` probe. On a
  kernel where `sched_ext` is present but no program is loaded, the portable
  backend is reported active and `bundle.json` records why.
- **`transport.py`**, **`fabric.py`** — a `Transport` protocol and a local
  backend, aggregated into `rho`, `kappa`, and `V_t`. Capacity arriving after
  the deadline contributes zero.
- **`reach.py`** — minimum cut under a stated adversary. `node_removal` is exact;
  `edge_failure` is a seeded estimate and reports `exact: False`.
- **`nas.py`** — a bounded 432-point genome with constrained selection and a
  recorded lineage, so a result can be re-derived.
- **`unawareness.py`** — a closed allow-list for what the control plane may
  observe. Payload keys raise.
- **`verify_all.py`** — one gate at a time. Privileged gates are skipped by `all`
  rather than run silently.
- **`bpf/build.sh`** — generates `vmlinux.h` from the running kernel's BTF, then
  compiles. Verified to produce an `ELF 64-bit LSB relocatable, eBPF` object.
- **`systemd/omarchy-fit-induction.service`** — a `oneshot` with no `WantedBy`,
  so it is never enabled at boot, with its own `MemoryMax`, `TasksMax`, and
  `CPUQuota`.

### Fixed

- `prestage.py` gated its `MADV_WILLNEED` warm-up on a subsystem label that
  `sigs.py` never emits, so that branch had never run.
- The induction parent cgroup was left behind after a run, which would have let
  stale limits leak into the next one.
- `apply.sh` appended a `size=1G` fstab line unconditionally, which would shrink
  an existing larger tmpfs. It now only adds the line when `/tmp` is not tmpfs.
- `fitd.py` could not see the foreground window under systemd, because the unit
  had no `HYPRLAND_INSTANCE_SIGNATURE`. `apply.sh` writes the drop-in.

### Measured

| Gate | Status | Number |
|---|---|---|
| structural | pass | `verify.py`, no kernel interface |
| contract | pass | 25 checks over 14 invariants |
| identity | pass | `born_ns` recovered in a separate process |
| transport | pass | `V_t` 8.15 to 3.00 as `tau` shrinks; cut 1.507 to 0.507 |
| behavioral | **fail** | 5.96% miss rate vs 1% epsilon; p99 40.0 ms vs 2 ms |
| nas | pass | no admissible genome at 2 ms; 864 evaluated; seed 0 |
| throughput-per-watt | **not measured** | no power instrumentation |

The behavioural failure is the constraint being real: this machine cannot hold a
2 ms coherence deadline under a 20% CPU cap, and the best any genome in the
search space can scale to is about 27 ms.

## 0.7.x and earlier

The userspace daemon only: `fitd.py` with `sigs.py`, `cgraph.py`, `taxonomy.py`,
`polytope.py`, `hierarchy.py`, `prestage.py`, `trfeed.py`, and `verify.py`. It
observed, classified, projected, and wrote cgroup controls, and claimed nothing
beyond structure.
