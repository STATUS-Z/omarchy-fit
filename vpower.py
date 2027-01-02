"""The v-power test: does toggling the fabric draw move measured cost and capacity?

The Darkfini draw is throughput, not energy. Hardware IPC is optional enrichment.
The evidence that exists on every Linux machine (VM or bare metal) is:

  * `cpu.stat` / `cpu.pressure` on the class cgroup (cgroup v2)
  * `V_t(tau_2)` from `fabric.py`

Those become `delta_throughput_index` (units per usage_usec) and
`delta_capacity_density` (`V_t` per usage_usec). A missing PMU is no longer a
gate failure: it is recorded, and the software deltas stand. A missing
`cpu.stat` or `cpu.pressure`, or a fabric with no capacity at `tau_2`, is a
refusal with a reason. There is no threshold and no silent zero.

This gate is Lawful Good. It observes the fabric; it does not become a second
workload. There is no busy loop. Completed `units` are peer measurements and
reserved draw, not invented iterations. CPU across a window that exceeds
`H_reader` is discarded with no retry — the same F-049 rule as the reader —
because a probe that eats the performance it is meant to empower is in the
wrong cell. The optional PMU binary is not run unless a hardware PMU is
already known to exist and the caller asked for it.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
from dataclasses import dataclass, field

import config

BINARY = "/usr/local/lib/omarchy-fit/monitor/vpower"
SOURCE_TREE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "monitor", "target", "release", "vpower")

SOURCE_CGROUP = "cgroup_v2_software"
SOURCE_PMU = "hardware_pmu"
SOURCE_BOTH = "both"

# Tests redirect the cgroup filesystem here. Empty means the live /sys/fs/cgroup.
CGROUP_FS = os.environ.get("OMARCHY_FIT_CGROUP_FS", "/sys/fs/cgroup")
PROC_CGROUP = os.environ.get("OMARCHY_FIT_PROC_CGROUP", "/proc/self/cgroup")


def _binary() -> str | None:
    """The optional PMU monitor, from the install or from the build tree."""
    for path in (BINARY, SOURCE_TREE):
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


# ---- cgroup v2 -------------------------------------------------------------


def cgroup_relpath(proc_cgroup: str = PROC_CGROUP) -> str | None:
    """The unified cgroup v2 path for this process, or None."""
    try:
        with open(proc_cgroup, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line.startswith("0::"):
                    return line.split(":", 2)[2] or "/"
    except OSError:
        return None
    return None


def cgroup_dir(relpath: str | None = None, root: str = CGROUP_FS) -> str | None:
    rel = relpath if relpath is not None else cgroup_relpath()
    if rel is None:
        return None
    path = os.path.join(root, rel.lstrip("/"))
    return path if os.path.isdir(path) else None


def parse_cpu_stat(text: str) -> dict:
    """Key/value lines from cpu.stat. Missing keys stay absent, never zeroed."""
    out: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        key, raw = parts
        try:
            out[key] = int(raw)
        except ValueError:
            continue
    return out


def parse_cpu_pressure(text: str) -> dict:
    """some/full avg10 from cpu.pressure. Absent keys stay absent."""
    out: dict[str, float] = {}
    for line in text.splitlines():
        parts = line.split()
        if not parts or parts[0] not in ("some", "full"):
            continue
        kind = parts[0]
        for field in parts[1:]:
            if field.startswith("avg10="):
                try:
                    out[f"{kind}_avg10"] = float(field.split("=", 1)[1])
                except ValueError:
                    pass
    return out


def read_cgroup(directory: str | None = None) -> dict:
    """Live cpu.stat and cpu.pressure, or a reason they cannot be read."""
    path = directory or cgroup_dir()
    if not path:
        return {"ok": False, "reason": "cgroup_v2_unavailable: no unified cgroup path"}
    stat_path = os.path.join(path, "cpu.stat")
    pressure_path = os.path.join(path, "cpu.pressure")
    try:
        with open(stat_path, encoding="utf-8") as fh:
            stat = parse_cpu_stat(fh.read())
    except OSError as exc:
        return {
            "ok": False,
            "reason": f"cgroup_v2_unavailable: cpu.stat unreadable: {exc}",
            "cgroup": path,
        }
    try:
        with open(pressure_path, encoding="utf-8") as fh:
            pressure = parse_cpu_pressure(fh.read())
    except OSError as exc:
        return {
            "ok": False,
            "reason": f"cgroup_v2_unavailable: cpu.pressure unreadable: {exc}",
            "cgroup": path,
        }
    if "usage_usec" not in stat:
        return {
            "ok": False,
            "reason": "cgroup_v2_unavailable: cpu.stat has no usage_usec",
            "cgroup": path,
        }
    if "some_avg10" not in pressure or "full_avg10" not in pressure:
        return {
            "ok": False,
            "reason": "cgroup_v2_unavailable: cpu.pressure has no some/full avg10",
            "cgroup": path,
        }
    return {
        "ok": True,
        "cgroup": path,
        "usage_usec": stat["usage_usec"],
        "nr_throttled": stat.get("nr_throttled"),
        "some_avg10": pressure["some_avg10"],
        "full_avg10": pressure["full_avg10"],
    }


# ---- windows ---------------------------------------------------------------
#
# Lawful Good: observe the fabric. Do not spin. `units` is work the fabric
# actually completed (measured peers and reserved draw), never a loop count.


def _observe_fabric(provider=None) -> tuple[float | None, int, str]:
    """V_t(tau_2) and completed observation units, or a reason."""
    try:
        import fabric as fabric_mod
    except ImportError as exc:
        return None, 0, f"fabric.py could not be imported: {exc}"
    try:
        fab = fabric_mod.measure_peers(tau_ns=config.T2_NS)
        if provider is not None:
            fab.add_provider(provider)
        vt = fab.usable_capacity(config.T2_NS)
        units = sum(len(m.curve.points) for m in fab.measurements)
        if provider is not None:
            advertised = provider.advertise()
            units += max(0, int(getattr(advertised, "units", 0) or 0))
    except Exception as exc:  # noqa: BLE001 - reported, not raised
        return None, 0, f"{type(exc).__name__}: {exc}"
    if not vt:
        return None, 0, "fabric has no measured capacity at tau_2"
    if units <= 0:
        return None, 0, "no completed fabric work in the window"
    return float(vt), units, ""


@dataclass
class SoftwareWindow:
    """One cgroup+fabric window."""

    ok: bool = False
    units: int = 0
    usage_usec: int = 0
    nr_throttled: int | None = None
    some_avg10: float | None = None
    full_avg10: float | None = None
    vt: float | None = None
    cell: str = "LG"
    problem: str = ""

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "units": self.units,
            "usage_usec": self.usage_usec,
            "nr_throttled": self.nr_throttled,
            "some_avg10": self.some_avg10,
            "full_avg10": self.full_avg10,
            "vt": self.vt,
            "cell": self.cell,
            "problem": self.problem,
        }


def _software_window(provider=None, draw=None) -> SoftwareWindow:
    before = read_cgroup()
    if not before.get("ok"):
        return SoftwareWindow(problem=str(before.get("reason", "cgroup_v2_unavailable")))

    draw_problem = ""
    if draw is not None:
        try:
            draw()
        except Exception as exc:  # noqa: BLE001
            draw_problem = f"{type(exc).__name__}: {exc}"

    vt, units, vt_reason = _observe_fabric(provider)
    after = read_cgroup()
    if not after.get("ok"):
        return SoftwareWindow(problem=str(after.get("reason", "cgroup_v2_unavailable")))

    usage = int(after["usage_usec"]) - int(before["usage_usec"])
    if usage <= 0:
        return SoftwareWindow(problem="usage_usec did not advance across the window")
    if vt is None:
        return SoftwareWindow(problem=vt_reason)
    # F-049: over H_reader is discarded with no retry. A probe that burns a core
    # to "measure" the fabric is eating the performance it is meant to empower.
    usage_ns = usage * 1000
    if usage_ns > config.READER_CPU_BUDGET_NS:
        return SoftwareWindow(
            problem=(
                f"over H_reader ({usage_ns} ns > {config.READER_CPU_BUDGET_NS} ns); "
                "Lawful Good will not eat the performance it is meant to empower"
            ),
        )

    throttled = after.get("nr_throttled")
    if throttled is not None and before.get("nr_throttled") is not None:
        throttled = int(throttled) - int(before["nr_throttled"])

    window = SoftwareWindow(
        ok=True,
        units=units,
        usage_usec=usage,
        nr_throttled=throttled,
        some_avg10=after.get("some_avg10"),
        full_avg10=after.get("full_avg10"),
        vt=vt,
        cell="LG",
        problem=draw_problem,
    )
    return window


def throughput_index(units: int, usage_usec: int) -> float | None:
    if usage_usec <= 0:
        return None
    return units / usage_usec


def capacity_density(vt: float, usage_usec: int) -> float | None:
    if usage_usec <= 0:
        return None
    return vt / usage_usec


def delta_throughput_index(draw: SoftwareWindow, local: SoftwareWindow) -> float | None:
    a = throughput_index(draw.units, draw.usage_usec)
    b = throughput_index(local.units, local.usage_usec)
    if a is None or b is None:
        return None
    return a - b


def delta_capacity_density(draw: SoftwareWindow, local: SoftwareWindow) -> float | None:
    if draw.vt is None or local.vt is None:
        return None
    a = capacity_density(draw.vt, draw.usage_usec)
    b = capacity_density(local.vt, local.usage_usec)
    if a is None or b is None:
        return None
    return a - b


# ---- optional hardware PMU -------------------------------------------------


@dataclass
class Run:
    """One PMU window. Optional enrichment, never the gate by itself."""

    ok: bool = False
    instructions: int = 0
    cycles: int = 0
    cache_misses: int = 0
    cpu_clock_ns: int = 0
    ref_cycles: int = 0
    source: str = ""
    hardware: bool = False
    problem: str = ""

    @property
    def ipc(self) -> float:
        if not self.hardware or self.cycles <= 0:
            return 0.0
        return self.instructions / self.cycles

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "instructions": self.instructions,
            "cycles": self.cycles,
            "cache_misses": self.cache_misses,
            "cpu_clock_ns": self.cpu_clock_ns,
            "ref_cycles": self.ref_cycles,
            "source": self.source,
            "hardware": self.hardware,
            "ipc": round(self.ipc, 4) if self.hardware else None,
            "problem": self.problem,
        }


def _run_pmu(binary: str, run_ms: int) -> Run:
    try:
        proc = subprocess.run(
            [binary, "--run-ms", str(run_ms), "--json"],
            capture_output=True, text=True, timeout=run_ms / 1000.0 + 30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return Run(problem=f"{type(exc).__name__}: {exc}")

    line = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else ""
    if not line:
        return Run(problem=proc.stderr.strip()[:200] or "no output")
    try:
        parsed = json.loads(line)
    except json.JSONDecodeError:
        return Run(problem=f"unparseable output: {line[:80]}")
    return Run(
        ok=True,
        instructions=int(parsed.get("instructions", 0)),
        cycles=int(parsed.get("cycles", 0)),
        cache_misses=int(parsed.get("cache_misses", 0)),
        cpu_clock_ns=int(parsed.get("cpu_clock_ns", 0)),
        ref_cycles=int(parsed.get("ref_cycles", 0)),
        source=str(parsed.get("source", "")),
        hardware=bool(parsed.get("hardware")),
    )


@dataclass
class VPowerResult:
    measured: bool = False
    hardware: bool = False
    source: str = ""
    delta_throughput_index: float | None = None
    delta_capacity_density: float | None = None
    delta_ipc: float | None = None
    delta_bw: float | None = None
    local: SoftwareWindow = field(default_factory=SoftwareWindow)
    draw: SoftwareWindow = field(default_factory=SoftwareWindow)
    pmu_local: Run = field(default_factory=Run)
    pmu_draw: Run = field(default_factory=Run)
    cell: str = "LG"
    reason: str = ""

    def as_dict(self) -> dict:
        source = self.source
        if source == SOURCE_CGROUP:
            source_gate = "cgroup_v2"
        elif source == SOURCE_PMU:
            source_gate = "hardware_pmu"
        elif source == SOURCE_BOTH:
            source_gate = "both"
        else:
            source_gate = source
        at = int(
            source_gate in {"cgroup_v2", "hardware_pmu", "both"}
            and (self.delta_throughput_index is not None or bool(self.reason))
            and (self.delta_capacity_density is not None or bool(self.reason))
        )
        return {
            "measured": self.measured,
            "hardware": self.hardware,
            "source": self.source,
            "source_gate": source_gate,
            "AT_vpower": at,
            "delta_throughput_index": self.delta_throughput_index,
            "delta_capacity_density": self.delta_capacity_density,
            "delta_ipc": self.delta_ipc,
            "delta_bw": self.delta_bw,
            "reason": self.reason,
            "local": self.local.as_dict(),
            "draw": self.draw.as_dict(),
            "pmu_local": self.pmu_local.as_dict(),
            "pmu_draw": self.pmu_draw.as_dict(),
            "cell": self.cell,
        }


def probe() -> dict:
    """What this machine can see, without running a comparison."""
    cg = read_cgroup()
    out: dict = {
        "cgroup_v2": bool(cg.get("ok")),
        "cgroup": cg.get("cgroup"),
        "cpu_stat": bool(cg.get("ok")),
        "cpu_pressure": bool(cg.get("ok")),
        "hardware": False,
        "source": SOURCE_CGROUP if cg.get("ok") else "",
        "available": bool(cg.get("ok")),
    }
    if not cg.get("ok"):
        out["reason"] = cg.get("reason", "cgroup_v2_unavailable")
    binary = _binary()
    if binary is None:
        out["pmu"] = {"available": False, "reason": "the vpower binary is not built"}
        return out
    try:
        proc = subprocess.run([binary, "--probe", "--json"],
                              capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        out["pmu"] = {"available": False, "reason": f"{type(exc).__name__}: {exc}"}
        return out
    if proc.returncode != 0:
        out["pmu"] = {"available": False,
                      "reason": proc.stderr.strip()[:200] or "probe failed"}
        return out
    try:
        parsed = json.loads(proc.stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError):
        out["pmu"] = {"available": False, "reason": "probe produced no JSON"}
        return out
    parsed["available"] = True
    parsed["binary"] = binary
    out["pmu"] = parsed
    out["hardware"] = bool(parsed.get("hardware"))
    if out["cgroup_v2"] and out["hardware"]:
        out["source"] = SOURCE_BOTH
    elif out["hardware"]:
        out["source"] = SOURCE_PMU
        out["available"] = True
    return out


def measure(run_ms: int = 200, draw=None, provider=None, pmu: bool = False) -> VPowerResult:
    """Two observation windows: local fabric, then fabric with the draw.

    `run_ms` is accepted for callers that still pass it. It does not start a
    busy loop. The PMU binary is not run unless `pmu=True` and a hardware PMU
    already exists — otherwise the probe would spend cores proving a counter
    that is not there.
    """
    del run_ms  # kept on the signature; never a spin budget
    cg = read_cgroup()
    if not cg.get("ok"):
        return VPowerResult(reason=str(cg.get("reason", "cgroup_v2_unavailable")))

    local = _software_window()
    if not local.ok:
        return VPowerResult(local=local, reason=local.problem)

    drawn = _software_window(provider=provider, draw=draw)
    if not drawn.ok:
        return VPowerResult(local=local, draw=drawn, reason=drawn.problem)

    result = VPowerResult(local=local, draw=drawn, cell="LG")
    d_t = delta_throughput_index(drawn, local)
    d_rho = delta_capacity_density(drawn, local)
    if d_t is None or d_rho is None:
        result.reason = "software deltas could not be formed from the two windows"
        return result
    result.delta_throughput_index = round(d_t, 12)
    result.delta_capacity_density = round(d_rho, 12)

    result.measured = True
    result.source = SOURCE_CGROUP
    result.hardware = False
    if drawn.problem:
        result.reason = f"the draw reported: {drawn.problem}"

    if not pmu:
        # Say why the hardware deltas are absent. They were left null with no reason,
        # which is the silent default this project forbids: a reader could not tell
        # "no PMU was requested" from "the PMU ran and produced nothing".
        # `verify_no_silent_defaults` reported exactly that as
        # `vpower.delta_ipc: null with no reason`, and it was right to.
        if not result.reason:
            result.reason = ("PMU not requested, so delta_ipc and delta_bw are absent; "
                             "the software deltas above are the measurement")
        return result

    seen = probe()
    if not seen.get("hardware"):
        extra = "PMU not run: no hardware counters; Lawful Good will not burn CPU to confirm their absence"
        result.reason = (result.reason + "; " if result.reason else "") + extra
        return result

    binary = _binary()
    if binary is None:
        return result
    pmu_local = _run_pmu(binary, 50)
    pmu_draw = _run_pmu(binary, 50)
    result.pmu_local = pmu_local
    result.pmu_draw = pmu_draw
    if (
        pmu_local.ok and pmu_draw.ok
        and pmu_local.hardware and pmu_draw.hardware
        and pmu_local.source == pmu_draw.source
    ):
        result.delta_ipc = round(pmu_draw.ipc - pmu_local.ipc, 6)
        local_mpc = pmu_local.cache_misses / pmu_local.cycles if pmu_local.cycles else 0.0
        draw_mpc = pmu_draw.cache_misses / pmu_draw.cycles if pmu_draw.cycles else 0.0
        result.delta_bw = round(draw_mpc - local_mpc, 6)
        result.hardware = True
        result.source = SOURCE_BOTH
    else:
        # Say why the hardware deltas are absent. They were left null with no reason,
        # which is precisely the silent default this project forbids: a reader could not
        # tell "no PMU on this machine" from "the PMU ran and produced nothing".
        #
        # `verify_no_silent_defaults` caught it as `vpower.delta_ipc: null with no
        # reason`, and it was right to.
        if not (pmu_local.ok and pmu_draw.ok):
            why = pmu_local.problem or pmu_draw.problem or "the PMU counters did not open"
        elif not (pmu_local.hardware and pmu_draw.hardware):
            why = ("the PMU opened but is not counting hardware events; a virtual machine "
                   "usually exposes no architectural PMU to the guest")
        else:
            why = "the two windows used different PMU sources, so their IPC is not comparable"
        result.reason = (result.reason + "; " if result.reason else "") + why
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--run-ms", type=int, default=150)
    args = parser.parse_args()
    if args.probe:
        payload = probe()
        payload["ok"] = bool(payload.get("available"))
        payload["status"] = "measured" if payload.get("cgroup_v2") else "refused"
        payload["hardware"] = bool(payload.get("hardware"))
    else:
        payload = measure(run_ms=args.run_ms).as_dict()
        payload["ok"] = True
        payload["status"] = "measured" if payload.get("measured") else "refused"
    text = json.dumps(payload, indent=2 if not args.json else None)
    if args.json:
        print(json.dumps(payload))
    else:
        print(text)
    return 0 if payload.get("measured") or payload.get("available") or payload.get("reason") else 1


if __name__ == "__main__":
    raise SystemExit(main())
