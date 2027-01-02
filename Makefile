.PHONY: check full-delta install readme clean dist build

PYTHON ?= python3
# Turborepo caches the two expensive artifacts: the eBPF objects (~75 s of clang) and
# omafit2 (~5 min of btop++). Both are keyed on their *inputs*, so editing the BPF
# program rebuilds only that and leaves btop++ cached.
TURBO ?= npx turbo

# Build both cacheable artifacts through turbo.
build:
	$(TURBO) run build
# The harness needs root for the BPF map, the cgroup writes, and the privileged
# gates. `make full-delta` therefore re-executes itself under sudo rather than
# running the harness unprivileged and reporting a dozen spurious failures.
SUDO ?= sudo

# `sudo` resets PATH to a minimal set, so the invoking shell's PATH is passed
# through explicitly. Two details, both learned by breaking it:
#
#   * `$$PATH` is the *shell's* variable. `$(PATH)` is a Make variable that is
#     empty here, so `env "PATH=$(PATH)"` set PATH to nothing — and the recipe then
#     resolved `sys` to ImageMagick's `import` and tried to take a screenshot.
#   * The quotes matter for the same reason: an unquoted expansion lets the shell
#     split on colons and treat fragments as arguments.
SUDO_ENV = $(SUDO) -E env "PATH=$$PATH"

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
	$(SUDO_ENV) $(PYTHON) verify_full.py --build --run --json > full_delta_report.json
	@$(PYTHON) verify_no_silent_defaults.py full_delta_report.json

# Regenerate the measured block in the README from a real run.
readme:
	$(SUDO_ENV) $(PYTHON) verify_full.py --build --run --readme

# Verify the README is not stale relative to this run.
readme-check:
	$(SUDO_ENV) $(PYTHON) verify_full.py --check-readme

# The boost layer: build the probe, then run the deterministic simulation.
#
# Deliberately no live gate here. `boost_live` spawns the probe and evaluates a real
# window, which perturbs the host; making that a side effect of a build target is
# how a "just build it" command ends up measuring the machine.
boost:
	cd monitor && cargo build --release --offline
	$(PYTHON) verify_boost.py
	$(PYTHON) verify_all.py boost

reader:
	$(PYTHON) verify_reader.py reader_sim

install:
	$(SUDO) ./apply.sh

# Build the release tarball from tracked files. Refuses to run when the gate is red:
# a tarball is a claim that this tree is releasable, and publishing one from a tree
# whose own gate fails is how a broken release gets a version number.
dist: check
	@./tools/make-dist.sh

clean:
	rm -f full_delta_report.json bpf/npc.o bpf/sched_ext.bpf.o
	rm -rf monitor/target scheduler/target
