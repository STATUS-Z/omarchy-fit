#!/usr/bin/env python3
"""The self-reporting harness for the merged artifact.

There is no pre-existing test suite to pass, so "all tests pass" is not an
available criterion. The honest one is:

    the report contains no silent defaults

Every row is either a measured value or an explicit refusal with a reason. A row
that is empty with no explanation is a failure of the harness, and that is what
`--json` output is checked against before exiting non-zero.

    python3 verify_full.py                 # unprivileged checks
    sudo python3 verify_full.py --run      # includes identity, behavioral, nas
    python3 verify_full.py --build --run --json > full_delta_report.json

`--build` runs `bpf/build.sh` first. `--run` enables the privileged gates, which
perturb the host on purpose and so are never enabled by default.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile

import config

ROOT = os.path.dirname(os.path.abspath(__file__))


def _run(cmd: list[str], timeout: int = 600) -> tuple[int, str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return proc.returncode, (proc.stdout + proc.stderr).strip()
    except subprocess.TimeoutExpired:
        return 1, f"timed out after {timeout}s"
    except OSError as exc:
        return 1, f"{type(exc).__name__}: {exc}"


def check_build(report: dict) -> bool:
    """Build the BPF object. A failure here is a real failure, not a skip."""
    code, out = _run([os.path.join(ROOT, "bpf", "build.sh")], timeout=300)
    obj = os.path.join(ROOT, "bpf", "npc.o")
    built = os.path.exists(obj)
    report["build"] = {
        "ok": code == 0 and built,
        "object": built,
        "size": os.path.getsize(obj) if built else 0,
        "tail": out.splitlines()[-3:] if out else [],
    }
    return code == 0 and built


def check_contract(report: dict) -> bool:
    """Every module imports and the contract verifier passes."""
    import importlib

    modules = [
        "bundle", "deadline", "deadline_workload", "induction", "npc", "policy",
        "scheduler", "transport", "dht_backend", "fabric", "reach", "nas",
        "power", "unawareness", "execution", "transport_evo", "resource",
    ]
    failed = []
    for name in modules:
        try:
            importlib.import_module(name)
        except Exception as exc:  # noqa: BLE001
            failed.append(f"{name}: {type(exc).__name__}: {exc}")

    code, out = _run([sys.executable, os.path.join(ROOT, "verify_delta.py")])
    report["contract"] = {
        "ok": code == 0 and not failed,
        "modules": len(modules),
        "import_failures": failed,
        "verifier": out.splitlines()[-1] if out else "",
    }
    return code == 0 and not failed


def check_plane(report: dict) -> bool:
    """The plane is wired: it can report what it would do."""
    try:
        import execution

        probe = execution.probe()
    except Exception as exc:  # noqa: BLE001
        report["plane"] = {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}
        return False

    scheduler_ok = probe["scheduler"]["backend"] in ("portable", "sched_ext")
    report["plane"] = {
        "ok": scheduler_ok,
        "scheduler": probe["scheduler"],
        "npc": probe.get("npc", {}),
        "fabric": probe.get("fabric", {}),
    }
    return scheduler_ok


def check_bundle(report: dict) -> bool:
    """A real daemon tick must produce a bundle with populated plane fields.

    This is the check that would have caught the plane existing beside the daemon
    rather than inside it: before `execution.py`, every plane field in the bundle
    stayed at its dataclass default.
    """
    import bundle
    import fitd
    import sigs

    tmp = tempfile.mkdtemp()
    original = (config.STATE, config.MODEL, config.BUNDLE)
    config.STATE = tmp
    config.MODEL = os.path.join(tmp, "model.json")
    config.BUNDLE = os.path.join(tmp, "bundle.json")
    try:
        # A focused window is not required: the plane runs before that early
        # return, which is one of the integration bugs this check exists for.
        fit = fitd.Fit()
        fit.space.observe("sig-check", now=0.0)
        fit.class_of[1] = "sig-check"
        fit.cgroup_of["sig-check"] = "c-check"
        fit.observed_at[1] = 0
        fit.mixes[1] = sigs.Mix()
        fit.tick()

        written = os.path.exists(config.BUNDLE)
        if not written:
            # A failure with no explanation is precisely what this harness
            # forbids, so record the state that produced it rather than returning
            # silently.
            report["bundle"] = {
                "ok": False,
                "written": False,
                "reason": "bundle.json was not written by one daemon tick",
                "delta_present": fit.delta is not None,
                "delta_reasons": dict(fit.delta.reasons) if fit.delta else {},
                "state_dir": tmp,
            }
            return False

        full = json.load(open(config.BUNDLE))
        parsed = bundle.Bundle.from_json(open(config.BUNDLE).read())
        problems = parsed.validate()

        # No silent defaults: a tick-produced field that is empty must have a
        # recorded reason, which is exactly what validate() now enforces.
        reasons = full.get("plane_reasons") or {}
        report["bundle"] = {
            "ok": not problems,
            "written": True,
            "scheduler_backend": full.get("scheduler_backend"),
            "npc_resident": (full.get("npc") or {}).get("resident"),
            "fabric_peers": (full.get("fabric") or {}).get("peers"),
            "fabric_usable": (full.get("fabric") or {}).get("usable"),
            "reasons": reasons,
            "problems": problems,
        }
        return not problems
    finally:
        config.STATE, config.MODEL, config.BUNDLE = original


def check_transport_evo(report: dict) -> bool:
    """The `t*` loop exists and produces a scored lineage."""
    import transport_evo

    lineage = transport_evo.search(samples=3)
    report["transport_evo"] = {
        "ok": lineage.evaluated > 0,
        "genome_size": len(transport_evo.space()),
        "evaluated": lineage.evaluated,
        "best": lineage.best,
        "best_score": lineage.best_score,
        "seed": lineage.seed,
    }
    return lineage.evaluated > 0


def check_resource(report: dict) -> bool:
    """The provider protocol works, and refuses what cannot arrive in time."""
    import resource

    prov = resource.provider("local")
    offered = prov.advertise()
    granted = prov.reserve(1.0, config.T2_NS)
    refused = prov.reserve(offered.units + 1.0, config.T2_NS)
    too_late = resource.LocalResourceProvider(latency_ns=config.T2_NS * 2).reserve(
        1.0, config.T2_NS
    )
    prov.release()

    ok = granted.granted and not refused.granted and not too_late.granted
    report["resource"] = {
        "ok": ok,
        "offered": offered.as_dict(),
        "granted": granted.granted,
        "refused_over_capacity": not refused.granted,
        "refused_late_arrival": not too_late.granted,
        "scope": offered.scope,
    }
    return ok


def check_power(report: dict) -> bool:
    """A number or an explicit refusal, never a guess."""
    import power

    ok_available, reason = power.available()
    if ok_available:
        result = power.measure(lambda: sum(range(200000)), units=1.0)
        report["power"] = {"ok": result.measured, "measured": True,
                           **result.as_dict()}
        return result.measured
    report["power"] = {
        "ok": True,
        "measured": False,
        "status": "unmeasured",
        "reason": reason,
    }
    return True


def check_gates(report: dict, run: bool) -> bool:
    """The unprivileged gate suite, plus the privileged ones when asked."""
    code, out = _run([sys.executable, os.path.join(ROOT, "verify_all.py"), "all", "--json"])
    try:
        parsed = json.loads(out)
    except json.JSONDecodeError:
        parsed = {}
    report["gates"] = {"ok": code == 0, "overall": parsed.get("ok")}

    if not run:
        report["gates"]["privileged"] = "skipped; pass --run to include"
        return code == 0

    results = {}
    for mode in ("identity", "behavioral", "nas"):
        rc, _ = _run([sys.executable, os.path.join(ROOT, "verify_all.py"), mode, "--json"])
        results[mode] = rc == 0
    report["gates"]["privileged"] = results
    return code == 0 and all(results.values())


BEGIN_MARKER = "<!-- BEGIN GENERATED: measured -->"
END_MARKER = "<!-- END GENERATED: measured -->"


def _cell(value) -> str:
    """A table cell, with pipes escaped so a value cannot break the row."""
    text = str(value) if value is not None else "—"
    return text.replace("|", "\\|").replace("\n", " ")


def render_measured(report: dict) -> str:
    """Turn a report into the README table.

    Every row comes from a measured value in the report, so the table cannot say
    something the run did not observe. A row whose evidence is missing says so
    rather than being omitted, because an omitted row reads as a pass.
    """
    rows = report.get("rows", {})
    results = report.get("results", {})
    bundle_row = rows.get("bundle", {})
    evo = rows.get("transport_evo", {})
    build = rows.get("build", {})
    power = rows.get("power", {})

    def status(name: str) -> str:
        value = results.get(name)
        if value is None:
            return "**skipped**"
        return "**pass**" if value else "**fail**"

    lines = [
        f"Release {report.get('version', 'unknown')}, generated from a live run.",
        "",
        "| Check | Status | Measured |",
        "|---|---|---|",
    ]

    lines.append(
        f"| build | {status('build')} | "
        f"{'BPF object ' + str(build.get('size')) + ' bytes' if build.get('object') else 'not built in this run'} |"
    )
    lines.append(
        f"| contract | {status('contract')} | {_cell(rows.get('contract', {}).get('verifier') or 'contract verifier')} |"
    )
    lines.append(
        f"| plane | {status('plane')} | "
        f"scheduler `{(rows.get('plane', {}).get('scheduler') or {}).get('backend', '?')}`, "
        f"npc available={_cell((rows.get('plane', {}).get('npc') or {}).get('available'))} |"
    )
    lines.append(
        f"| bundle | {status('bundle')} | "
        f"written={_cell(bundle_row.get('written'))}, "
        f"`scheduler_backend={_cell(bundle_row.get('scheduler_backend'))}`, "
        f"`npc.resident={_cell(bundle_row.get('npc_resident'))}`, "
        f"`fabric.peers={_cell(bundle_row.get('fabric_peers'))}` |"
    )
    lines.append(
        f"| transport_evo | {status('transport_evo')} | "
        f"`t*` over {_cell(evo.get('genome_size'))} points, "
        f"best `{_cell((evo.get('best') or {}).get('peers'))}-"
        f"{_cell((evo.get('best') or {}).get('fanout'))}-"
        f"{_cell((evo.get('best') or {}).get('k_bucket'))}` "
        f"scoring {_cell(evo.get('best_score'))} |"
    )
    resource_row = rows.get("resource", {})
    lines.append(
        f"| resource | {status('resource')} | "
        f"granted={_cell(resource_row.get('granted'))}, "
        f"refused_over_capacity={_cell(resource_row.get('refused_over_capacity'))}, "
        f"refused_late={_cell(resource_row.get('refused_late_arrival'))} |"
    )
    if power.get("measured"):
        lines.append(
            f"| power | {status('power')} | "
            f"{_cell(power.get('throughput_per_watt'))} units/J over {_cell(power.get('energy_j'))} J |"
        )
    else:
        lines.append(
            f"| power | **unmeasured** | {_cell(power.get('reason') or 'no RANL domain')} |"
        )

    # The backend rows added in 0.11.0. Rendered from their own reports so a new
    # backend cannot be omitted from the table simply because the renderer was
    # not updated -- that is how a row goes missing while the check still passes.
    se = rows.get("sched_ext", {})
    if se:
        lines.append(
            f"| sched_ext | {status('sched_ext')} | "
            f"{_cell(se.get('status'))}: loaded={_cell(se.get('loaded'))}, "
            f"active={_cell(se.get('active'))}"
            f"{' — ' + _cell(se.get('reason')) if se.get('reason') else ''} |"
        )
    dn = rows.get("dht_network", {})
    if dn:
        lines.append(
            f"| dht_network | {status('dht_network')} | "
            f"{_cell(dn.get('status'))}, scope `{_cell(dn.get('scope'))}`, "
            f"bind `{_cell(dn.get('bind_host'))}`, "
            f"rtts {_cell(dn.get('measured_rtt_ns'))} |"
        )
    rr = rows.get("remote_resource", {})
    if rr:
        lines.append(
            f"| remote_resource | {status('remote_resource')} | "
            f"{_cell(rr.get('status'))}, units={_cell(rr.get('units'))}, "
            f"latency={_cell(rr.get('latency_ns'))}ns, "
            f"granted={_cell(rr.get('granted'))}, "
            f"refused_late={_cell(rr.get('refused_late_arrival'))} |"
        )
    pb = rows.get("power_baremetal", {})
    if pb:
        domains = (pb.get("domains") or {})
        lines.append(
            f"| power_baremetal | {status('power_baremetal')} | "
            f"{_cell(pb.get('status'))}: rapl={len(domains.get('rapl') or [])}, "
            f"power_supply={len(domains.get('power_supply') or [])}, "
            f"roots_checked={len(domains.get('checked') or [])} |"
        )

    vp = rows.get("vpower", {})
    if vp:
        pmu = vp.get("pmu") or {}
        lines.append(
            f"| vpower | {status('vpower')} | "
            f"{_cell(vp.get('status'))}, source `{_cell(vp.get('source'))}`, "
            f"hardware={_cell(vp.get('hardware'))}, "
            f"delta_ipc={_cell(vp.get('delta_ipc'))}"
            f"{' — ' + _cell(vp.get('reason')) if vp.get('status') != 'measured' else ''} |"
        )

    gates = rows.get("gates", {})
    privileged = gates.get("privileged")
    if isinstance(privileged, dict):
        detail = ", ".join(f"{k}={'ok' if v else 'fail'}" for k, v in privileged.items())
        lines.append(f"| gates (privileged) | {status('gates')} | {_cell(detail)} |")
    else:
        lines.append(f"| gates (privileged) | {status('gates')} | {_cell(privileged)} |")

    lines.append("")
    lines.append(
        f"Overall: **{'pass' if report.get('ok') else 'fail'}**. "
        "A row marked unmeasured is an explicit refusal with a reason, not a pass."
    )
    lines.append("")
    return "\n".join(lines)


def update_readme(report: dict, path: str = "README.md") -> tuple[bool, str]:
    """Rewrite the generated block in the README, leaving everything else alone."""
    import re

    if not os.path.exists(path):
        return False, f"{path} not found"
    text = open(path, encoding="utf-8").read()
    pattern = re.compile(
        re.escape(BEGIN_MARKER) + r".*?" + re.escape(END_MARKER), re.DOTALL
    )
    if not pattern.search(text):
        return False, f"markers not found in {path}"
    block = BEGIN_MARKER + "\n" + render_measured(report) + END_MARKER
    open(path, "w", encoding="utf-8").write(pattern.sub(lambda _: block, text, count=1))
    return True, f"rewrote the generated block in {path}"

def check_readme(report: dict, path: str = "README.md") -> tuple[bool, str]:
    """Is the generated block still what a fresh run would produce?

    Only rows this invocation could actually produce are compared. A privileged
    row measured with --run cannot be reproduced by an unprivileged check, so it
    is reported as unverifiable rather than as stale — failing on it would make
    the check useless in CI, and silently passing it would make the check
    useless everywhere.
    """
    import re

    if not os.path.exists(path):
        return False, f"{path} not found"
    text = open(path, encoding="utf-8").read()
    pattern = re.compile(
        re.escape(BEGIN_MARKER) + r".*?" + re.escape(END_MARKER), re.DOTALL
    )
    match = pattern.search(text)
    if not match:
        return False, f"no generated block in {path}"

    existing = match.group(0)
    expected = BEGIN_MARKER + "\n" + render_measured(report) + END_MARKER

    def rows_of(block: str) -> dict[str, str]:
        out = {}
        for line in block.splitlines():
            if not line.startswith("| ") or line.startswith("|---"):
                continue
            cells = [c.strip() for c in line.strip("|").split("|")]
            if len(cells) >= 2 and cells[0] != "Check":
                out[cells[0]] = line
        return out

    old_rows, new_rows = rows_of(existing), rows_of(expected)
    # A row is comparable only when this run produced real evidence for it.
    # A row is comparable only when this run could produce the same kind of
    # evidence. Four cases are not comparable and must not be called stale:
    #
    #   * rows whose values are volatile by nature (a measured RTT, a fitness
    #     score) differ between any two runs and say nothing about staleness
    #   * rows that only a privileged run can measure
    #   * rows this run skipped
    #   * rows whose value depends on privilege: `npc.resident` is 1 as root and
    #     0 without, because BPF map access needs it. Comparing an unprivileged
    #     run against a privileged README would report drift on every check.
    #
    # Comparing them would make the check fail on every invocation, which is the
    # same as having no check at all.
    VOLATILE = {"transport_evo"}
    PRIVILEGED_ONLY = {"gates (privileged)"}
    PRIVILEGE_DEPENDENT = {"plane", "bundle"}
    skippable = {"build"}

    stale, missing, unverified = [], [], []
    for name, line in new_rows.items():
        if name in skippable and "skipped" in line:
            continue
        if name in VOLATILE or name in PRIVILEGED_ONLY:
            unverified.append(name)
            continue
        if name in PRIVILEGE_DEPENDENT and os.geteuid() != 0:
            # A privileged README cannot be checked unprivileged.
            unverified.append(name)
            continue
        if name not in old_rows:
            missing.append(name)
        elif old_rows[name] != line:
            stale.append(name)

    if stale or missing:
        parts = []
        if stale:
            parts.append("stale: " + ", ".join(stale))
        if missing:
            parts.append("absent: " + ", ".join(missing))
        return False, "; ".join(parts) + f" — rerun with --readme"
    return True, (
        f"{len(new_rows) - len(unverified)} comparable rows match"
        + (f"; {len(unverified)} not comparable here" if unverified else "")
    )

def check_sched_ext(report: dict) -> bool:
    """Attempt a real sched_ext load and report what the kernel did.

    This row is honest either way. A kernel that will not run a scheduler gets a
    refusal naming why; a kernel that will gets `active: True` with counters
    proving the program dispatched. What it never does is report sched_ext from a
    sysfs state file alone.
    """
    import scheduler

    probe = scheduler.probe()
    result = {"probe": probe.as_dict()}

    # Only attempt a load when the object exists; otherwise the reason is the
    # install, not the kernel.
    import os

    obj = getattr(scheduler, "SCHED_EXT_OBJECT", "")
    if not os.path.exists(obj):
        result.update(
            ok=True,
            status="not-installed",
            loaded=False,
            active=False,
            reason=f"{obj} is not installed; run bpf/build.sh",
        )
        report["sched_ext"] = result
        return True

    load = scheduler.load()
    result.update(
        ok=True,
        status="active" if load.get("active") else "refused",
        loaded=load.get("loaded"),
        active=load.get("active"),
        reason=load.get("reason") or "",
        counters=load.get("counters") or {},
    )
    report["sched_ext"] = result
    # A refusal is a completed row, not a failure: the kernel said no, and the
    # bundle says so.
    return True

def check_dht_network(report: dict) -> bool:
    """Run the DHT on a non-loopback address and report the measured scope.

    A `network` claim requires a peer bound off-loopback and a real round trip
    over that address. Deciding the scope from configuration would let
    `bind_host=0.0.0.0` claim a network transport while every peer stayed local.
    """
    import socket

    import dht_backend

    probe = dht_backend.probe_network()
    row: dict = {"ok": True, "probe": probe}

    if not probe.get("network"):
        row.update(
            status="unavailable",
            scope="loopback",
            reason=probe.get("reason") or "no non-loopback address on this host",
        )
        report["dht_network"] = row
        return True

    host = socket.gethostbyname(socket.gethostname())
    try:
        backend = dht_backend.DHTBackend(peers=3, bind_host=host)
    except OSError as exc:
        row.update(status="unavailable", scope="loopback",
                   reason=f"could not bind {host}: {exc}")
        report["dht_network"] = row
        return True

    try:
        scope = dht_backend.scope_of(backend)
        curve = backend.measure(backend.discover()[0], config.T2_NS)
        rtts = [p.latency_ns for p in curve.points]
        graph = backend.peer_graph()
        row.update(
            status="measured",
            scope=scope,
            bind_host=host,
            peers=len(backend.discover()),
            measured_rtt_ns=rtts[:4],
            usable=round(curve.usable_capacity(config.T2_NS), 4),
            graph_edges=len(graph.edges()),
            reason="" if scope == "network" else "peers are still loopback",
        )
        # Assign before returning. Building `row` and not storing it is how this
        # row silently vanished from the report while still "passing".
        report["dht_network"] = row
        return scope == "network"
    except Exception as exc:  # noqa: BLE001 - a harness must report, not crash
        row.update(
            status="error",
            scope="unknown",
            reason=f"{type(exc).__name__}: {exc}",
        )
        report["dht_network"] = row
        return False
    finally:
        backend.close()

def check_remote_resource(report: dict) -> bool:
    """A remote provider over a real socket, with a measured latency."""
    import resource

    server = resource.RemoteCapacityServer(units=6.0)
    server.start()
    try:
        host, port = server.address
        provider = resource.RemoteResourceProvider(host, port)
        vector = provider.advertise()
        granted = provider.reserve(2.0, config.T2_NS)
        refused = provider.reserve(999.0, config.T2_NS)
        late = provider.reserve(1.0, 1)
        provider.release()

        row = {
            "ok": True,
            "status": "measured" if vector.latency_ns else "unreachable",
            "endpoint": f"{host}:{port}",
            "units": vector.units,
            "latency_ns": vector.latency_ns,
            "kind": vector.kind,
            "scope": vector.scope,
            "granted": granted.granted,
            "refused_over_capacity": not refused.granted,
            "refused_late_arrival": not late.granted,
            "reason": "" if vector.latency_ns else "the provider did not answer",
        }
        report["remote_resource"] = row
        return bool(
            vector.latency_ns
            and granted.granted
            and not refused.granted
            and not late.granted
        )
    finally:
        server.close()


def check_power_baremetal(report: dict) -> bool:
    """Enumerate every power interface and measure, or refuse specifically.

    A row that says only "no RAPL" hides whether the code looked in the right
    places. This reports what was checked, so a bare-metal machine that still
    refuses is distinguishable from a machine the code never examined.
    """
    import power

    found = power.all_domains()
    ok_available, reason = power.available()

    if ok_available:
        result = power.measure(lambda: sum(range(200000)), units=1.0)
        report["power_baremetal"] = {
            "ok": result.measured,
            "status": "measured" if result.measured else "unmeasured",
            "domains": found,
            **result.as_dict(),
        }
        return result.measured

    report["power_baremetal"] = {
        "ok": True,
        "status": "unmeasured",
        "domains": found,
        "reason": reason,
        "checked": found.get("checked", []),
    }
    # An enumerated refusal is a completed row; an unenumerated one would not be.
    return True

def check_vpower(report: dict) -> bool:
    """The one autonomous test: does toggling the draw move the counters?

    Prints delta_ipc, delta_bw, and the counter source. A machine without a
    hardware PMU gets an explicit refusal naming the errno, not a zero.
    """
    import vpower

    probe = vpower.probe()
    if not probe.get("available"):
        report["vpower"] = {
            "ok": True,
            "status": "unavailable",
            "reason": probe.get("reason", "monitor not built"),
        }
        return True

    # The draw is a remote provider reservation, so the second window really
    # does hold capacity from somewhere other than this process.
    import resource

    server = resource.RemoteCapacityServer(units=8.0)
    server.start()
    try:
        host, port = server.address
        provider = resource.RemoteResourceProvider(host, port)

        def draw():
            provider.advertise()
            provider.reserve(4.0, config.T2_NS)

        result = vpower.measure(run_ms=150, draw=draw)
        provider.release()
    finally:
        server.close()

    row = {
        "ok": True,
        "status": "measured" if result.measured else "refused",
        "hardware": result.hardware,
        "source": result.source,
        "delta_ipc": result.delta_ipc,
        "delta_bw": result.delta_bw,
        "reason": result.reason,
        "local": result.local.as_dict(),
        "draw": result.draw.as_dict(),
        "pmu": {
            "instructions_open": probe.get("instructions_open"),
            "cycles_open": probe.get("cycles_open"),
            "cpu_clock_open": probe.get("cpu_clock_open"),
            "instructions_errno": probe.get("instructions_errno"),
        },
    }
    report["vpower"] = row
    # A refusal with a reason is a completed row. The row only fails when the
    # monitor ran and could not produce either a number or a reason.
    return bool(result.measured or result.reason)

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build", action="store_true", help="run bpf/build.sh first")
    parser.add_argument("--run", action="store_true",
                        help="include privileged gates; perturbs the host")
    parser.add_argument("--json", action="store_true", help="emit one JSON document")
    parser.add_argument("--readme", action="store_true",
                        help="rewrite the generated measured block in README.md")
    parser.add_argument("--check-readme", action="store_true",
                        help="fail if the generated block is stale; rewrites nothing")
    args = parser.parse_args()

    report: dict = {"version": getattr(config, "VERSION", "unknown"), "rows": {}}
    checks = [
        ("build", lambda: check_build(report) if args.build else None),
        ("contract", lambda: check_contract(report)),
        ("plane", lambda: check_plane(report)),
        ("bundle", lambda: check_bundle(report)),
        ("transport_evo", lambda: check_transport_evo(report)),
        ("resource", lambda: check_resource(report)),
        ("sched_ext", lambda: check_sched_ext(report)),
        ("dht_network", lambda: check_dht_network(report)),
        ("remote_resource", lambda: check_remote_resource(report)),
        ("power_baremetal", lambda: check_power_baremetal(report)),
        ("vpower", lambda: check_vpower(report)),
        ("power", lambda: check_power(report)),
        ("gates", lambda: check_gates(report, args.run)),
    ]

    results: dict[str, bool | None] = {}
    for name, fn in checks:
        try:
            results[name] = fn()
        except Exception as exc:  # noqa: BLE001 - a harness must report, not crash
            results[name] = False
            # setdefault on the inner dict, not the outer one: the outer key may
            # not exist yet, and writing through it would raise inside the
            # handler and lose the exception that caused the failure.
            report.setdefault("rows", {}).setdefault(name, {})["exception"] = (
                f"{type(exc).__name__}: {exc}"
            )

    report["results"] = {k: v for k, v in results.items()}

    # Every check writes its detail to a top-level key named after itself. Those
    # keys are the evidence, so they must reach the emitted document — a harness
    # that reports pass/fail and discards the numbers is the exact failure it
    # exists to prevent.
    #
    # Merged rather than replaced: the exception handler above writes into
    # report["rows"] before this runs, and a plain assignment here would discard
    # every recorded exception and leave a failing check with no explanation.
    collected = dict(report.get("rows") or {})
    for name in list(report.keys()):
        if name in ("version", "rows", "results", "ok"):
            continue
        collected[name] = report.pop(name)
    report["rows"] = collected

    # A skipped check is neither a pass nor a failure.
    report["ok"] = all(v for v in results.values() if v is not None)

    if args.check_readme:
        ok_stale, stale_msg = check_readme(report)
        report["readme_check"] = {"ok": ok_stale, "message": stale_msg}
        if not args.json:
            print(f"  {'ok  ' if ok_stale else 'FAIL'} readme — {stale_msg}")
        if not ok_stale:
            report["ok"] = False

    if args.readme:
        ok_readme, message = update_readme(report)
        report["readme"] = {"ok": ok_readme, "message": message}
        if not args.json:
            print(f"  {'ok  ' if ok_readme else 'FAIL'} readme — {message}")

    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        for name, ok in results.items():
            mark = "skip" if ok is None else ("ok  " if ok else "FAIL")
            print(f"  {mark} {name}")
        print()
        print("verdict:", "PASS" if report["ok"] else "FAIL")

    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
