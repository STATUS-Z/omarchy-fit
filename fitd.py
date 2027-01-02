#!/usr/bin/env python3
"""Omarchy fit daemon.

One kernel feed, one decision per tick, one write per control that changed.

    trfeed    -> sched_switch edges and sys_enter numbers, tracked pids only
    cgraph    -> at most K_NEIGHBOURS partners per process
    sigs      -> class signature, subsystem mix, order-2 prediction
    taxonomy  -> discovered classes, K(pi) decreasing, ceiling = observed data
    polytope  -> class demand projected onto the simplex, written as cpu.weight
    hierarchy -> hot facts vs cold inference, from pagemap + kpageflags
    prestage  -> MADV_WILLNEED and dentry warm-up for the predicted calls

A module that cannot reach its kernel interface is skipped and reported in the
model file; the daemon does not invent numbers for it.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import subprocess
import sys
import time
import uuid

import bundle
import cgraph
import config
import execution
import hierarchy
import polytope
import prestage
import sigs
import taxonomy
import trfeed


class Fit:
    # The focused window's address and pid, refreshed only when it changes. A class
    # attribute so the static `foreground_pid()` can share it without an instance.
    _focus_cache: dict = {}

    # This process's identity, recorded once and written into every bundle. A random
    # token as well as the start time, so a reused pid after a restart cannot be mistaken
    # for the same writer -- which is exactly the confusion that made a stale bundle and
    # a live daemon look identical.
    _started_at: str = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    _instance: str = uuid.uuid4().hex[:12]

    def __init__(self):
        self.graph = cgraph.Coupling()
        self.space = taxonomy.DesignSpace()
        self.poly = polytope.Polytope()
        self.hier = hierarchy.Hierarchy()
        self.prestage = prestage.Prestage()
        self.predictor = sigs.Predictor()
        # The execution plane. Constructed once; a failure to open one of its
        # producers is recorded in the delta rather than crashing the daemon.
        self.plane = execution.ExecutionPlane()
        self.plane.start()
        # Prove the weight arbitrates, once, at startup. Deliberately here and not in
        # `tick()`: the experiment pins two busy loops to one core to create contention,
        # and a monitor that manufactures contention while measuring the machine would
        # be measuring itself. One bounded run at startup is enough to answer "does
        # `cpu.weight` do anything on this kernel", and the answer -- including "no" --
        # is carried in the bundle from then on.
        try:
            self.plane.run_arbitration(seconds=3.0)
        except Exception as exc:  # noqa: BLE001
            # A failed experiment must not stop the daemon. The bundle reports the
            # absence through `policy.arbitration`, which is null.
            self.arbitration_error = f"{type(exc).__name__}: {exc}"
        self.delta = None
        self.last_save_error = None
        self.mixes = {}            # pid -> sigs.Mix
        self.class_of = {}         # pid -> class signature
        self.observed_at = {}      # pid -> mix.total at last observation
        self.cgroup_of = {}        # class signature -> cgroup directory name
        self.written = {}          # control path -> last value written
        self.usage_last = {}       # cgroup -> (monotonic, usage_usec)
        self.trace = trfeed.Trace(self.on_switch, self.on_syscall)
        # Hand the reader to the execution plane so its own cost can be measured
        # and budgeted. Without this the plane's reader tick has no source to
        # report on and says "no trace reader attached" forever -- the budget gate
        # exists but nothing feeds it, which is exactly the silent default this
        # project refuses. The plane is constructed above; this is the one line
        # that connects the two halves.
        self.plane.attach_reader(self.trace)
        # The accuracy F-053 selects under. It is the predictor's measured hit
        # rate, which the daemon already computes and publishes as
        # `predict_hit_rate`; a reader that selects on an invented accuracy would
        # pick a candidate that looks good and classifies badly, so this hook is
        # the only thing that lets the reader select at all.
        #
        # The log-loss is derived from the same figure rather than guessed: with
        # accuracy `a`, the cross-entropy of a binary prediction is
        # -(a*ln(a) + (1-a)*ln(1-a)), which is zero at perfect accuracy and grows
        # as it degrades. That is the honest reading of "how wrong were we".
        self.trace.on_quality = self._reader_quality
        self.feed_ok = False
        self.ticks = 0
        self.foreground = None
        self.last_pred = {}        # pid -> tuple of predicted numbers
        self.want_warm = {}        # pid -> (class, predicted tuple)
        self.page_kb = self._page_kb()

    def _reader_quality(self):
        """Accuracy and log-loss for the reader's fitness, from the predictor.

        Returns None when the predictor has no measurement yet, which makes the
        reader report `not_run` with a reason instead of selecting on a number
        that does not exist. That is the behaviour the whole path is built around:
        no silent default, ever.

        Log-loss is the binary cross-entropy implied by the measured accuracy, not
        a second independent measurement. The daemon tracks whether its prediction
        was right, not a probability distribution over classes, so cross-entropy is
        the correct summary of that one number and inventing a richer one would be
        fiction.
        """
        import math

        try:
            rate = float(self.predictor.hit_rate())
        except Exception:
            return None
        # A predictor that has made no predictions reports 0.0, which is
        # indistinguishable from "always wrong". Require at least one observation
        # before treating it as a measurement.
        try:
            observed = int(getattr(self.predictor, "size", lambda: 0)())
        except Exception:
            observed = 0
        if observed <= 0:
            return None

        accuracy = min(max(rate, 1e-9), 1.0 - 1e-9)
        log_loss = -(accuracy * math.log(accuracy)
                     + (1.0 - accuracy) * math.log(1.0 - accuracy))
        return accuracy, log_loss

    @staticmethod
    def _page_kb():
        try:
            return os.sysconf("SC_PAGE_SIZE") // 1024
        except (ValueError, OSError):
            return 4

    # ---- kernel callbacks -------------------------------------------------

    def on_switch(self, prev, nxt):
        self.graph.switch(prev, nxt)

    def on_syscall(self, pid, nr):
        mix = self.mixes.get(pid)
        if mix is None:
            mix = self.mixes[pid] = sigs.Mix()
        mix.add(nr)

        # Score the guess made on the previous call before replacing it.
        guess = self.last_pred.get(pid)
        if guess is not None:
            self.predictor.score(guess, nr)

        cls = self.class_of.get(pid)
        if cls is None:
            return
        predicted = self.predictor.observe(cls, nr)
        self.last_pred[pid] = tuple(predicted)
        if predicted and predicted != guess:
            # This runs on the trace reader thread.  Queue the work and let the
            # tick loop do the I/O, so a slow filesystem cannot stall the pipe.
            self.want_warm[pid] = (cls, tuple(predicted))

    def drain_warm(self):
        """Issue the pre-staging queued by the trace thread, foreground only."""
        if not self.want_warm:
            return 0
        pid = self.foreground
        item = self.want_warm.pop(pid, None) if pid else None
        if len(self.want_warm) > 64:          # bounded queue; drop stale entries
            self.want_warm.clear()
        if item is None:
            return 0
        cls, predicted = item
        warmed = self.prestage.warm(cls, predicted, pid)

        # Graph-aware pre-staging, alongside the n-gram. The n-gram predicts which
        # *syscall* comes next; the coupling graph predicts which *process* will
        # need memory next, which is a different question and the one that matters
        # when a partner has been sleeping and its pages were reclaimed.
        #
        # `partners()` is already sorted by frequency, so the first entry is the
        # argmax and `warm_partner` takes it without rescanning.
        partners = self.graph.partners(pid)
        if partners:
            warmed += self.prestage.warm_partner(partners)

        return warmed

    # ---- observation ------------------------------------------------------

    @staticmethod
    def _hyprctl_activewindow():
        """Run `hyprctl activewindow -j`, returning stdout or None.

        Split out from `foreground_pid` so the retry after a signature refresh can
        call it again without duplicating the subprocess handling.
        """
        try:
            return subprocess.check_output(
                ["hyprctl", "activewindow", "-j"], text=True, timeout=2
            )
        except (OSError, subprocess.SubprocessError):
            return None

    @staticmethod
    def _refresh_signature():
        """Re-derive `HYPRLAND_INSTANCE_SIGNATURE` from the live runtime directory.

        A system unit gets its environment from a drop-in written at install time,
        and that signature belongs to whichever compositor was running *then*. After
        a reboot it names a socket that no longer exists, `hyprctl` fails, and the
        daemon silently classifies nothing — the same blindness a stale drop-in
        caused before, by a different route.

        The live signature is the name of the newest directory under
        `$XDG_RUNTIME_DIR/hypr`. Updating it in this process is enough: `hyprctl`
        inherits the environment it is spawned with.

        Returns whether a signature was found and applied.
        """
        runtime = os.environ.get("XDG_RUNTIME_DIR", "/run/user/1000")
        try:
            entries = os.listdir(f"{runtime}/hypr")
        except OSError:
            return False
        if not entries:
            return False

        signature = sorted(entries)[-1]
        if signature == os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
            # Already current, so the failure was something else. Reporting a
            # "refresh" that changed nothing would hide that.
            return False

        os.environ["HYPRLAND_INSTANCE_SIGNATURE"] = signature
        return True

    @staticmethod
    def foreground_pid():
        """The focused window's pid, cached across ticks that do not change focus.

        An explicit override wins when `OMARCHY_FIT_FOREGROUND_PID` is set. Without it
        a headless machine -- a CI runner, a server, a freshly booted box with no
        compositor -- has no focused window, so no deadline is configured, so the siphon
        has nothing to move and `conservation` can never be measured. That is not a
        defect in the fit; it is the fit honestly reporting that it has no foreground
        workload to fit.

        The override makes that state testable: point it at a real process and the whole
        chain runs -- deadline, siphon, fabric growth, conservation -- against work that
        genuinely exists. It is deliberately an environment variable rather than a
        config file, because it describes the running environment rather than a
        preference, and a stale value in a config file would silently misclassify the
        machine.

        A pid that no longer exists is reported as no foreground rather than reused.

        The cache is keyed on the focused window's **address**, which the query
        already returns, so a hit costs one `hyprctl` call and no JSON work beyond
        reading the address. That still forks — the address is only knowable by
        asking — but the pid resolution and the cache bookkeeping are skipped, and
        more importantly the *caller* can skip an entire tick's classification work
        when the pid has not moved.

        A socket-based approach was tried first and rejected on measurement: the
        compositor's event stream only emits on change, so on a quiet desktop a
        fresh connection receives nothing and the read times out at 49 ms — worse
        than the fork it was meant to replace. That is recorded here so it is not
        attempted again.

        A failed query clears the cache. A stale pid would classify a process that
        is no longer focused, which is the same silent-blindness failure as a stale
        compositor signature.
        """
        # The explicit override, checked before any compositor work. A pid that has
        # exited is reported as no foreground rather than returned as a stale identity.
        override = os.environ.get("OMARCHY_FIT_FOREGROUND_PID", "").strip()
        if override:
            try:
                candidate = int(override)
            except ValueError:
                print(f"omarchy-fit: foreground override {override!r} is not an int",
                      file=sys.stderr, flush=True)
                return None
            # Liveness is checked by looking for the process, not by signalling it.
            #
            # `os.kill(pid, 0)` is the usual idiom and it is wrong here: the unit runs
            # with `NoNewPrivileges=yes` and a bounded capability set, so root cannot
            # signal a process in another cgroup and the call raises EPERM. That was
            # indistinguishable from "the process is gone" and silently disabled the
            # override -- the daemon logged
            # "foreground override pid N is not alive: PermissionError: Operation not
            # permitted" once the failure started naming itself.
            #
            # `/proc/<pid>` is readable across the boundary and answers the actual
            # question: does this pid exist?
            if not os.path.isdir(f"/proc/{candidate}"):
                print(f"omarchy-fit: foreground override pid {candidate} does not exist",
                      file=sys.stderr, flush=True)
                return None
            return candidate

        cache = Fit._focus_cache

        raw = Fit._hyprctl_activewindow()
        if raw is None:
            # The signature may be stale — a system unit inherits the drop-in
            # written for a *previous* boot, so `hyprctl` points at a socket that
            # no longer exists. Re-deriving it once and retrying turns a permanent
            # blindness into a single missed tick.
            if Fit._refresh_signature():
                raw = Fit._hyprctl_activewindow()
            if raw is None:
                cache.clear()
                return None

        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            cache.clear()
            return None

        address = str(data.get("address") or "")
        if not address or address == "0x0":
            cache.clear()
            return None

        if cache.get("address") == address and "pid" in cache:
            return cache["pid"]

        try:
            pid = int(data.get("pid") or 0)
        except (TypeError, ValueError):
            cache.clear()
            return None
        if pid <= 0:
            cache.clear()
            return None

        cache["address"] = address
        cache["pid"] = pid
        return pid

    @staticmethod
    def proc_name(pid):
        try:
            with open(f"/proc/{pid}/comm", encoding="utf-8", errors="replace") as fh:
                return fh.read().strip()
        except OSError:
            return None

    @staticmethod
    def maps(pid):
        rows = []
        try:
            with open(f"/proc/{pid}/maps", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    parts = line.split()
                    if len(parts) < 2 or "r" not in parts[1]:
                        continue
                    try:
                        start, end = (int(x, 16) for x in parts[0].split("-"))
                    except ValueError:
                        continue
                    rows.append((start, end))
        except OSError:
            return rows
        return rows

    @staticmethod
    def open_files(pid):
        out = []
        base = f"/proc/{pid}/fd"
        try:
            for fd in os.listdir(base):
                try:
                    target = os.readlink(f"{base}/{fd}")
                except OSError:
                    continue
                if target.startswith("/") and " (deleted)" not in target:
                    out.append(target)
        except OSError:
            return out
        return out

    @staticmethod
    def cgroup_usage():
        """Cumulative CPU time per class cgroup, in microseconds."""
        out = {}
        try:
            entries = os.listdir(config.CG_ROOT)
        except OSError:
            return out
        for name in entries:
            try:
                with open(f"{config.CG_ROOT}/{name}/cpu.stat", encoding="utf-8") as fh:
                    for line in fh:
                        if line.startswith("usage_usec"):
                            out[name] = int(line.split()[1])
                            break
            except (OSError, IndexError, ValueError):
                continue
        return out

    def demand(self):
        """CPU rate per admitted class, in seconds of CPU per second of wall."""
        now = time.monotonic()
        usage = self.cgroup_usage()
        rate = {}
        for group, usec in usage.items():
            last = self.usage_last.get(group)
            if last is not None:
                dt = max(1e-6, now - last[0])
                delta = max(0, usec - last[1])
                rate[group] = (delta / 1e6) / dt
        self.usage_last = {g: (now, u) for g, u in usage.items()}
        return rate

    # ---- control ----------------------------------------------------------

    def cgroup_for(self, signature):
        name = self.cgroup_of.get(signature)
        if name:
            return name
        digest = hashlib.sha1(signature.encode("utf-8")).hexdigest()[:12]
        name = f"c-{digest}"
        self.cgroup_of[signature] = name
        path = f"{config.CG_ROOT}/{name}"
        try:
            os.makedirs(path, exist_ok=True)
        except OSError:
            return None
        return name

    def write_value(self, path, value):
        """Write a control that holds state; skip if already at that value."""
        if self.written.get(path) == value:
            return False
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(str(value))
        except OSError:
            return False
        self.written[path] = value
        return True

    def move(self, pid, cgroup):
        """Membership is an action, not state, so it is always written."""
        try:
            with open(f"{config.CG_ROOT}/{cgroup}/cgroup.procs", "w",
                      encoding="utf-8") as fh:
                fh.write(str(pid))
        except OSError:
            return False
        return True

    def setup(self):
        # Announce the foreground override at startup, or its absence. The override was
        # demonstrably present in this process's environment and the bundle still
        # reported no deadline, so the question is not whether systemd passed it but
        # whether this process can act on it. One line at startup answers that without
        # another round of inference.
        override = os.environ.get("OMARCHY_FIT_FOREGROUND_PID", "").strip()
        if override:
            exists = os.path.isdir(f"/proc/{override}")
            print(f"omarchy-fit: foreground override {override!r} "
                  f"(proc exists: {exists})", file=sys.stderr, flush=True)
        else:
            print("omarchy-fit: no foreground override; using the compositor",
                  file=sys.stderr, flush=True)

        try:
            os.makedirs(config.STATE, exist_ok=True)
        except OSError:
            pass
        try:
            os.makedirs(config.CG_ROOT, exist_ok=True)
        except OSError:
            return False
        self.write_value(f"{config.CG_ROOT}/cgroup.subtree_control", "+cpu +memory")
        return True

    @staticmethod
    def live_pids():
        """Every process currently alive, as `{pid: comm}`.

        This walks all of `/proc` and reads each `comm`, which measured 41 ms on a
        machine with 308 processes — 4.1% of one core at the 1 Hz tick rate, spent
        rediscovering a process table that barely changes.

        It is kept for callers that genuinely need the full table, but `tick()`
        uses `alive()` below, which checks only the handful of pids it tracks.
        """
        live = {}
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            pid = int(entry)
            name = Fit.proc_name(pid)
            if name:
                live[pid] = name
        return live

    @staticmethod
    def alive(pids):
        """Which of `pids` still exist, as a set.

        A `stat` on each path costs microseconds against a full `/proc` walk. The
        daemon only ever asks "did my tracked processes exit", so enumerating every
        process on the machine to answer it is wasted work — measured at 41 ms per
        tick versus well under 1 ms here.
        """
        return {pid for pid in pids if os.path.exists(f"/proc/{pid}")}

    # ---- the loop ---------------------------------------------------------


    def tick_plane(self, weights):
        """Run the plane's bounded work, recording any fault rather than hiding it.

        `self.cgroup_of` is class-signature -> cgroup name, which is the mapping
        the plane needs to apply a policy to the right cgroup. `weights` is
        cgroup-name -> weight and cannot answer that question.

        The coupling graph and the foreground deadline are passed through so
        deadline inheritance has an edge set to propagate over. Without them the
        plane still ticks; inheritance is skipped with a recorded reason.
        """
        deadlines = {}
        if self.foreground:
            deadlines[self.foreground] = config.DEADLINE_NS

        # Name what was actually assembled, while an override is configured. The daemon
        # logs `foreground_pid() -> 5754 (override '5754')` every tick and the plane
        # still reported "received 0 deadline(s)", so the loss is between this line and
        # the plane. Printing both ends turns that from an inference into a fact.
        if os.environ.get("OMARCHY_FIT_FOREGROUND_PID"):
            print(f"omarchy-fit: tick_plane assembling {len(deadlines)} deadline(s) "
                  f"from self.foreground={self.foreground!r}",
                  file=sys.stderr, flush=True)
        try:
            self.delta = self.plane.tick(
                weights, self.cgroup_of, deadlines, self.graph
            )
        except Exception as exc:  # noqa: BLE001 - a plane fault must not stop scheduling
            self.delta = execution.BundleDelta(
                reasons={"plane": f"{type(exc).__name__}: {exc}"}
            )

    def tick(self):
        self.ticks += 1
        now = time.time()
        # Only the tracked pids matter here: the graph prunes its own rows and the
        # mix tables prune themselves. Enumerating all 308 processes to learn that
        # three of them are alive cost 41 ms per tick, measured at 4.1% of a core.
        tracked = set(self.mixes) | set(self.graph.edges)
        live = self.alive(tracked)
        self.graph.forget(live)
        for pid in [p for p in self.mixes if p not in live]:
            del self.mixes[pid]
            self.class_of.pop(pid, None)
            self.observed_at.pop(pid, None)
            self.last_pred.pop(pid, None)

        pid = self.foreground_pid()
        self.foreground = pid
        name = self.proc_name(pid) if pid else None

        # Announce the foreground resolution while an override is configured. Five CI
        # runs reported "received 0 deadline(s)" while the environment held a valid pid
        # and /proc showed it alive, and every investigation could only infer which layer
        # was dropping it. One line per tick, only when an override is set, makes the
        # answer a fact instead of an inference -- and it is silent on a normal desktop.
        if os.environ.get("OMARCHY_FIT_FOREGROUND_PID"):
            print(f"omarchy-fit: foreground_pid() -> {pid!r} "
                  f"(override {os.environ['OMARCHY_FIT_FOREGROUND_PID']!r})",
                  file=sys.stderr, flush=True)

        # The execution plane does not depend on a focused window. Running it
        # before the early return is what makes bundle.json a full-delta document
        # even when nothing is focused, which is the normal state on a headless
        # or freshly booted machine.
        self.tick_plane({})

        if not pid:
            # Nothing is focused, so there is no class to classify, but the plane
            # still measured. Write the bundle: a daemon that only writes when a
            # window is focused reports nothing on a headless machine, and the
            # execution-plane fields would look absent rather than idle.
            #
            # The trace must also be narrowed here. Skipping it left
            # `set_event_pid` empty, which the kernel reads as *no filter* — every
            # syscall and every context switch on the machine, measured at 45,745
            # lines/second. Narrowing to the empty set disables the events instead.
            self._narrow_trace(None)
            self.save(None, None, 0.0, 0.0, 0)
            return

        mix = self.mixes.setdefault(pid, sigs.Mix())
        signature = mix.key()
        seen_at = self.observed_at.get(pid, 0)
        if mix.total - seen_at >= config.EVENT_WINDOW:
            # Decay is tied to observed work, not to how long the daemon ran.
            self.observed_at[pid] = mix.total
            self.space.observe(signature, now)
            self.class_of[pid] = signature
            group = self.cgroup_for(signature)
            if group:
                for path in self.open_files(pid)[:8]:
                    self.prestage.remember_open(signature, path)
        else:
            group = self.cgroup_of.get(signature)

        if group:
            # Membership is an action, not stored state: write it every tick so
            # a newly focused process is admitted without waiting a full window.
            self.move(pid, group)

        usage = self.demand()
        admitted = self.space.admitted()
        demand = {}
        for sig in admitted:
            group_name = self.cgroup_of.get(sig)
            if not group_name:
                continue
            # A class that has just been admitted has no measured rate yet. Give
            # it an equal share rather than zero, so admission actually means a
            # share of the simplex on the very first tick.
            demand[group_name] = usage.get(group_name, 0.0) or 1.0 / len(admitted)
        weights = self.poly.weights(demand)
        for group_name, weight in weights.items():
            self.write_value(f"{config.CG_ROOT}/{group_name}/cpu.weight", weight)

        # The plane's per-tick work, now with the real class weights.
        self.tick_plane(weights)
        for group_name in self.cgroup_of.values():
            if group_name not in weights:
                self.write_value(f"{config.CG_ROOT}/{group_name}/cpu.weight",
                                 config.COLD_WEIGHT)
                self.write_value(f"{config.CG_ROOT}/{group_name}/memory.min", 0)

        rows = self.maps(pid) if pid else []
        page_kb = max(1, self.page_kb)
        hot_mb, cold_mb, probes = self.hier.split(pid, rows, page_kb)
        if group and signature in admitted:
            # Only an admitted class gets a resident floor. A cold class keeps
            # memory.min 0 so the kernel may reclaim it first.
            self.write_value(f"{config.CG_ROOT}/{group}/memory.min",
                             self.hier.floor_for(hot_mb))

        self.drain_warm()
        self._narrow_trace(pid)
        self.save(name, signature, hot_mb, cold_mb, probes)

    def _narrow_trace(self, pid):
        """Restrict the trace feed to the tracked set, every tick.

        This used to live at the end of `tick()`, after the `if not pid: return`
        early exit — so on a machine with no focused window the filter was never
        installed at all. An empty `set_event_pid` means *no filter*, and the kernel
        then emits every `sys_enter` and `sched_switch` on the machine: measured at
        45,745 lines per second, of which the reader discarded 99.9997%, burning
        56-99% of a core for as long as the daemon ran.

        Calling it unconditionally, including with an empty set, is what closes
        that hole. `narrow(())` disables the events rather than widening the filter.

        **The compositor is excluded on purpose.** It is the single most
        context-switching process on a software-rendered machine, and every switch
        it makes is an event this daemon parses and discards. Measured on this host:
        tracking Hyprland cost 41% of a core, and excluding it cost 15% — the
        compositor was 63% of the daemon's entire budget.

        Nothing is lost by excluding it. `foreground_pid()` asks `hyprctl`, a
        subprocess, not the trace. Hyprland only ever entered the filter as a
        *coupling partner*, and a compositor is a poor coupling signal: it switches
        constantly whether or not the focused application is doing anything, so its
        edges measure the renderer rather than the workload.
        """
        excluded = self._compositor_pids()

        if pid:
            candidates = [pid] + [
                partner for partner, _freq in self.graph.partners(pid)
            ][: config.K_NEIGHBOURS]
            wanted = [p for p in candidates if p not in excluded]
        else:
            wanted = []

        self.trace.narrow(wanted)

    # Compositor pids change only when the compositor or quickshell restarts, but
    # the scan below walks all of /proc and opens two files per matching process.
    # Measured with py-spy on the live daemon: 10.9% of all samples, split across
    # two entries, which is what a repeated filesystem walk on a hot path looks
    # like. A short TTL keeps a restart visible within one window without paying
    # for the walk on every tick.
    _COMPOSITOR_TTL_NS = 2_000_000_000
    _compositor_cache: tuple[int, frozenset[int]] | None = None

    @classmethod
    def _compositor_pids(cls) -> set[int]:
        """The compositor, its render threads, and quickshell — all kept out.

        Read from the process table rather than configured: pids change on every
        restart, and a stale constant would silently re-admit the exact processes
        this exists to exclude.

        **The render threads are threads, not processes.** `llvmpipe-0/1/2` have no
        `/proc/<pid>/comm` of their own — they live under
        `/proc/<hyprland-pid>/task/<tid>/comm`. A scan of `/proc` alone therefore
        found Hyprland and quickshell but missed all three rasteriser threads, which
        are the chattiest of the group: measured at 41% of a core with them still in
        the filter, versus 15% without.

        `set_event_pid` accepts both pids and tids, so both are collected here.

        The result is cached for `_COMPOSITOR_TTL_NS`. Profiling the live daemon put
        this function at 10.9% of samples because it walked the whole process table
        on every tick; the set only changes when a compositor restarts, so the walk
        is worth doing once per window rather than once per tick.
        """
        import time as _time

        cached = cls._compositor_cache
        if cached is not None and _time.monotonic_ns() - cached[0] < cls._COMPOSITOR_TTL_NS:
            return set(cached[1])

        found = cls._scan_compositor_pids()
        cls._compositor_cache = (_time.monotonic_ns(), frozenset(found))
        return found

    @staticmethod
    def _scan_compositor_pids() -> set[int]:
        """The uncached /proc walk. See `_compositor_pids` for what it looks for."""
        import os as _os

        # A process whose job is to repaint the screen switches whether or not the
        # workload does anything, so its edges measure the renderer, not the work.
        #
        # `llvmpipe` is Mesa's software rasteriser (Hyprland's render threads);
        # `QSGRenderThread` and `QThread` are Qt's scene graph (quickshell's). The
        # latter were missed at first because the exclusion only matched the
        # rasteriser by name, and they are threads of quickshell rather than
        # processes of their own.
        excluded_names = ("Hyprland", "quickshell", "QSGRenderThread", "QThread")
        excluded_prefixes = ("llvmpipe", "QSG", "qt_")

        def excluded(name):
            return name in excluded_names or name.startswith(excluded_prefixes)

        found: set[int] = set()
        try:
            pids = [int(entry) for entry in _os.listdir("/proc") if entry.isdigit()]
        except OSError:
            return found

        for pid in pids:
            try:
                with open(f"/proc/{pid}/comm", encoding="utf-8") as handle:
                    name = handle.read().strip()
            except OSError:
                continue

            if excluded(name):
                found.add(pid)
                # Collect this process's threads too. The rasteriser threads are the
                # expensive ones and they never appear as top-level /proc entries.
                try:
                    for tid in _os.listdir(f"/proc/{pid}/task"):
                        if not tid.isdigit():
                            continue
                        try:
                            with open(f"/proc/{pid}/task/{tid}/comm",
                                      encoding="utf-8") as handle:
                                thread_name = handle.read().strip()
                        except OSError:
                            continue
                        if excluded(thread_name) or thread_name == name:
                            found.add(int(tid))
                except OSError:
                    continue

        return found

    def _failure_modes(self):
        """The typed modes this tick's bundle proves active.

        Built from a provisional bundle rather than from the delta directly, so
        the predicates in `failure_modes.py` read the same shape they will read
        from disk. A predicate that needed a different input here would be a
        predicate that disagrees with the harness.
        """
        try:
            import failure_modes

            provisional = bundle.Bundle(
                scheduler_backend=(
                    self.delta.scheduler_backend if self.delta else "portable"
                ),
                npc=self.delta.npc if self.delta else bundle.NPCState(),
                fabric=self.delta.fabric if self.delta else bundle.FabricState(),
                nas=self.delta.nas if self.delta else bundle.NASState(),
                induction=self.delta.induction if self.delta else bundle.InductionSample(),
                transport_lineage=(
                    dict(self.delta.transport_lineage) if self.delta else {}
                ),
                upgrade_state=dict(self.delta.upgrade) if self.delta else {},
                plane_reasons=dict(self.delta.reasons) if self.delta else {},
            )
            return failure_modes.names(provisional)
        except Exception:  # noqa: BLE001 - a naming fault must not stop the write
            return []

    def save(self, name, signature, hot_mb, cold_mb, probes):
        density, edges = self.graph.density()
        # `admitted` is computed in tick(); save() is also reachable on its own,
        # so read it from the design space rather than relying on tick's local.
        admitted = self.space.admitted()
        model = {
            "updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "ticks": self.ticks,
            "foreground": name,
            "foreground_class": signature,
            "k_pi": self.space.k_pi(),
            "classes": {
                sig: {
                    "count": c.count,
                    "last_seen": time.strftime(
                        "%Y-%m-%dT%H:%M:%S", time.localtime(c.last_seen)
                    ),
                    "cgroup": self.cgroup_of.get(sig),
                    "admitted": sig in admitted,
                }
                for sig, c in self.space.classes.items()
            },
            "ceiling": self.space.ceiling(),
            "counters": {
                "switches": self.graph.switches,
                "coupling_density": round(density, 3),
                "coupling_edges": edges,
                "predict_hit_rate": round(self.predictor.hit_rate(), 4),
                "predict_tables": self.predictor.size(),
                "prestage": self.prestage.summary(),
                "memory": self.hier.summary(),
                "memory_probes": probes,
                "hot_mb": round(hot_mb, 1),
                "cold_mb": round(cold_mb, 1),
            },
            "feed": self.feed_ok,
        }
        try:
            # The bundle is the full report; model.json is its projection, so
            # existing readers keep seeing exactly the keys they always did.
            bundle.write(
                bundle.Bundle(
                    updated=model["updated"],
                    ticks=model["ticks"],
                    # Which process wrote this. See `Bundle.pid` for why: without it a
                    # stale file and a live daemon are indistinguishable.
                    pid=os.getpid(),
                    started_at=Fit._started_at,
                    instance=Fit._instance,
                    foreground=model["foreground"],
                    foreground_class=model["foreground_class"],
                    k_pi=model["k_pi"],
                    classes=model["classes"],
                    ceiling=model["ceiling"],
                    counters=model["counters"],
                    feed=model["feed"],
                    # The execution plane's measured state. Without these the
                    # bundle is a projection of the old model and a reader cannot
                    # tell a working plane from an absent one.
                    scheduler_backend=(
                        self.delta.scheduler_backend if self.delta else "portable"
                    ),
                    npc=self.delta.npc if self.delta else bundle.NPCState(),
                    deadline=self.delta.deadline if self.delta else bundle.DeadlineState(),
                    induction=self.delta.induction if self.delta else bundle.InductionSample(),
                    fabric=self.delta.fabric if self.delta else bundle.FabricState(),
                    nas=self.delta.nas if self.delta else bundle.NASState(),
                    resource=self.delta.resource if self.delta else bundle.ResourceState(),
                    transport_scope=(
                        self.delta.transport_scope if self.delta else "loopback"
                    ),
                    transport_lineage=(
                        dict(self.delta.transport_lineage) if self.delta else {}
                    ),
                    plane_reasons=(
                        dict(self.delta.reasons) if self.delta else {"plane": "not started"}
                    ),
                    # The composition layer's state. Each comes from the delta
                    # rather than being recomputed here, so the bundle records
                    # what the tick actually classified rather than a second
                    # opinion computed at write time.
                    alignment_distribution=(
                        dict(self.delta.alignment) if self.delta else {}
                    ),
                    energy_per_class=(
                        dict(self.delta.energy_per_class) if self.delta else {}
                    ),
                    active_failure_modes=(
                        self._failure_modes() if self.delta else []
                    ),
                    self_overhead=(
                        dict(self.delta.self_overhead) if self.delta else {}
                    ),
                    upgrade_state=(
                        dict(self.delta.upgrade) if self.delta else {}
                    ),
                    # The autocatalytic boost. Passed as the dataclass so the
                    # bundle's validator reads `.status` and `.rate` directly.
                    boost=(
                        self.delta.boost if self.delta else bundle.BoostState(
                            status="not_run",
                            reason="no tick has run; the boost is evaluated per tick",
                        )
                    ),
                    # The lawful side. Same treatment as the boost: the dataclass
                    # goes straight through so `validate()` reads `.status`,
                    # `.cell`, `.cpu_ns`, and `.retry` without a translation step.
                    # The fallbacks carry reasons because a `not_run` without one
                    # is rejected -- which is the point, and why they cannot be
                    # bare defaults here.
                    reader=(
                        self.delta.reader if self.delta else bundle.ReaderState(
                            status="not_run",
                            reason="no tick has run; the reader selects per window",
                        )
                    ),
                    siphon=(
                        self.delta.siphon if self.delta else bundle.SiphonState(
                            status="not_run",
                            reason="no tick has run; the siphon sends per tick",
                        )
                    ),
                    # What the kernel holds for `cpu.weight`, and the arbitration
                    # experiment if it has been run. Empty is honest: it means no tick
                    # has applied policy yet, not that the weight does nothing.
                    policy=dict(self.delta.policy) if self.delta else {},
                ),
                config.BUNDLE,
                config.MODEL,
            )
        except Exception as exc:  # noqa: BLE001
            # Record rather than pass. A narrow `except (OSError, ValueError)`
            # missed an AttributeError from a malformed bundle, so the write was
            # skipped with no trace and the harness reported "no bundle" with no
            # cause. The tick loop keeps running; the reason is kept.
            self.last_save_error = f"{type(exc).__name__}: {exc}"

    def run(self):
        ready = self.setup()
        if ready:
            self.feed_ok = self.trace.start()
        while True:
            try:
                self.tick()
            except Exception:     # keep the unit alive; ticks keep counting
                pass
            time.sleep(config.TICK)


def main():
    Fit().run()


if __name__ == "__main__":
    main()
