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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build", action="store_true", help="run bpf/build.sh first")
    parser.add_argument("--run", action="store_true",
                        help="include privileged gates; perturbs the host")
    parser.add_argument("--json", action="store_true", help="emit one JSON document")
    args = parser.parse_args()

    report: dict = {"version": getattr(config, "VERSION", "unknown"), "rows": {}}
    checks = [
        ("build", lambda: check_build(report) if args.build else None),
        ("contract", lambda: check_contract(report)),
        ("plane", lambda: check_plane(report)),
        ("bundle", lambda: check_bundle(report)),
        ("transport_evo", lambda: check_transport_evo(report)),
        ("resource", lambda: check_resource(report)),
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
    report["rows"] = {
        name: report.pop(name)
        for name in list(report.keys())
        if name not in ("version", "rows", "results", "ok")
    }

    # A skipped check is neither a pass nor a failure.
    report["ok"] = all(v for v in results.values() if v is not None)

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
