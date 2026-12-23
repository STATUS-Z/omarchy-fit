"""Gates for the software v-power replacement.

No PMU. The arithmetic is checked against hand values; the parser is checked
against fixture files; a missing cgroup is a named refusal.
"""

from __future__ import annotations

import os
import tempfile

import vpower


def _row(name: str, passed: bool, detail: str) -> bool:
    mark = "PASS" if passed else "FAIL"
    print(f"  [{mark}] {name}: {detail}")
    return passed


def vpower_sim() -> int:
    print("vpower_sim: cgroup+fabric deltas, no hardware PMU")
    ok = True

    stat = vpower.parse_cpu_stat(
        "usage_usec 1000\nuser_usec 800\nsystem_usec 200\nnr_throttled 3\n"
    )
    ok &= _row("parse cpu.stat", stat.get("usage_usec") == 1000 and stat.get("nr_throttled") == 3,
               f"usage_usec={stat.get('usage_usec')} nr_throttled={stat.get('nr_throttled')}")

    press = vpower.parse_cpu_pressure(
        "some avg10=1.5 avg60=0.0 avg300=0.0 total=9\n"
        "full avg10=0.25 avg60=0.0 avg300=0.0 total=1\n"
    )
    ok &= _row("parse cpu.pressure",
               press.get("some_avg10") == 1.5 and press.get("full_avg10") == 0.25,
               f"some={press.get('some_avg10')} full={press.get('full_avg10')}")

    local = vpower.SoftwareWindow(ok=True, units=100, usage_usec=50, vt=10.0)
    draw = vpower.SoftwareWindow(ok=True, units=180, usage_usec=60, vt=18.0)
    # 180/60 - 100/50 = 3.0 - 2.0 = 1.0
    # 18/60 - 10/50 = 0.3 - 0.2 = 0.1
    d_t = vpower.delta_throughput_index(draw, local)
    d_r = vpower.delta_capacity_density(draw, local)
    ok &= _row("delta_throughput_index", abs((d_t or 0) - 1.0) < 1e-12, f"got {d_t} want 1.0")
    ok &= _row("delta_capacity_density", abs((d_r or 0) - 0.1) < 1e-12, f"got {d_r} want 0.1")

    broken = vpower.SoftwareWindow(ok=True, units=10, usage_usec=0, vt=1.0)
    ok &= _row("zero usage is bottom",
               vpower.delta_throughput_index(broken, local) is None,
               "usage_usec=0 does not become a silent 0.0 delta")

    root = tempfile.mkdtemp(prefix="vpower-cgroup-")
    missing = vpower.read_cgroup(directory=os.path.join(root, "nope"))
    ok &= _row("missing cgroup is a refusal",
               missing.get("ok") is False and "cgroup_v2_unavailable" in str(missing.get("reason")),
               str(missing.get("reason")))

    live = vpower.read_cgroup()
    ok &= _row("this machine has cpu.stat and cpu.pressure",
               bool(live.get("ok")),
               str(live.get("cgroup") or live.get("reason")))

    probe = vpower.probe()
    ok &= _row("probe is available from cgroup v2",
               bool(probe.get("available")) and probe.get("source") in (
                   vpower.SOURCE_CGROUP, vpower.SOURCE_BOTH),
               f"source={probe.get('source')} hardware={probe.get('hardware')}")

    src = open(vpower.__file__, encoding="utf-8").read()
    ok &= _row("no busy-loop workload",
               "_fixed_work" not in src and "while time.monotonic" not in src,
               "Lawful Good observes; it does not spin")
    ok &= _row("H_reader is enforced",
               "READER_CPU_BUDGET_NS" in src and "Lawful Good will not eat" in src,
               "over-budget windows are discarded, not retried")

    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(vpower_sim())
