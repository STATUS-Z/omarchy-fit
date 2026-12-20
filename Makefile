.PHONY: check full-delta install readme clean

PYTHON ?= python3
# The harness needs root for the BPF map, the cgroup writes, and the privileged
# gates. `make full-delta` therefore re-executes itself under sudo rather than
# running the harness unprivileged and reporting a dozen spurious failures.
SUDO ?= sudo

# The gate. Unprivileged, so it runs anywhere; `full-delta` is the CI variant.
check:
	$(PYTHON) verify_full.py

# The full delta: build the BPF object, run every privileged check, and refuse if
# any row is a value of null without a reason beside it.
#
# The null check is the merge condition from the model:
#
#     Merge(PR) = 1  <=>  Gate_upg = 1  and  NoSilentDefaults = 1
#
# A row whose value is null and whose reason is also null is a silent default: the
# harness produced nothing and said nothing about it. That is the one failure mode
# this repository exists to make impossible, so it fails the build rather than
# printing a warning nobody reads.
full-delta:
	$(SUDO) -E env "PATH=$(PATH)" $(PYTHON) verify_full.py --build --run --json > full_delta_report.json
	$(PYTHON) - <<'PY'
	import json, sys

	report = json.load(open("full_delta_report.json"))
	problems = []

	for name, row in (report.get("rows") or {}).items():
	    if not isinstance(row, dict):
	        continue
	    if row.get("ok") is False:
	        problems.append(f"{name}: ok=false" + (
	            f" ({row.get('reason') or row.get('exception')})"
	            if row.get("reason") or row.get("exception") else " with no reason"
	        ))
	    # A null value is allowed only when a reason explains it.
	    for key, value in row.items():
	        if value is None and not row.get("reason") and key not in ("exception",):
	            problems.append(f"{name}.{key}: null with no reason")

	if problems:
	    print("silent defaults or failures:", file=sys.stderr)
	    for problem in problems:
	        print("  " + problem, file=sys.stderr)
	    sys.exit(1)

	print(f"full delta: {len(report.get('rows') or {})} rows, no silent defaults")
	PY

# Regenerate the measured block in the README from a real run.
readme:
	$(SUDO) -E env "PATH=$(PATH)" $(PYTHON) verify_full.py --build --run --readme

# Verify the README is not stale relative to this run.
readme-check:
	$(SUDO) -E env "PATH=$(PATH)" $(PYTHON) verify_full.py --check-readme

# The boost layer: build the probe, then run the deterministic simulation.
#
# Deliberately no live gate here. `boost_live` spawns the probe and evaluates a real
# window, which perturbs the host; making that a side effect of a build target is
# how a "just build it" command ends up measuring the machine.
boost:
	cd monitor && cargo build --release --offline
	$(PYTHON) verify_boost.py
	$(PYTHON) verify_all.py boost

install:
	$(SUDO) ./apply.sh

clean:
	rm -f full_delta_report.json bpf/npc.o bpf/sched_ext.bpf.o
	rm -rf monitor/target scheduler/target
