# Changelog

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
