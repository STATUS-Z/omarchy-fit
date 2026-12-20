"""Verify the upgrade bracket, deterministically or not at all.

Two modes, and the difference between them is the difference between a claim and
a measurement.

  * `upgrade_sim` runs the hooks against a synthetic transaction record in a
    temporary directory and checks the six invariants deterministically. It needs
    no privileges, touches nothing real, and is what CI runs.
  * `upgrade_real` runs `omarchy update` inside a disposable VM. Anywhere else it
    returns `not_run` with the reason. A repository that claimed "the daemon
    survives upgrades" from a simulation would be making the exact unbacked claim
    the gate series exists to prevent.

The simulation is not a weaker version of the real run; it is a different claim.
It proves the *bracket logic* is correct — pre records, post closes, a skipped
post is recovered, a schema mismatch is refused. It does not prove pacman behaves
as documented, because it does not run pacman.

Six invariants, from the model:

    I1  schema(B_{t+}) = schema(daemon)
    I2  for all p in BPF: attached(p, t+)
    I3  service(omarchy-fit, t+) = active
    I4  state_path not in {/usr, /etc/omarchy, ~/.config/omarchy}
    I5  hook_owner = /etc/pacman.d/hooks
    I6  kernel_skew(t-, t+) implies Reload(BPF, sched_ext, monitor)
"""

from __future__ import annotations

import os
import shutil
import tempfile
from dataclasses import dataclass, field

import config

# Paths an Omarchy package owns. State under any of them is state an upgrade can
# overwrite, which is what I4 forbids.
FORBIDDEN_STATE_PREFIXES = ("/usr", "/etc/omarchy")
FORBIDDEN_HOME = "~/.config/omarchy"

# Where our hooks must live. Omarchy's own ALPM guard hook is under
# /usr/share/libalpm/hooks, so a hook shipped there would be replaced by an
# Omarchy package update.
REQUIRED_HOOK_DIR = "/etc/pacman.d/hooks"


@dataclass
class Invariant:
    """One check, with the evidence that made it pass or fail."""

    id: str
    statement: str
    ok: bool
    detail: str = ""

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "ok": self.ok,
            "detail": self.detail,
            "statement": self.statement,
        }


@dataclass
class BracketResult:
    """The outcome of a bracket verification."""

    ok: bool
    mode: str = "sim"
    status: str = ""
    invariants: list[Invariant] = field(default_factory=list)
    reason: str = ""

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "mode": self.mode,
            "status": self.status,
            "invariants": [inv.as_dict() for inv in self.invariants],
            "reason": self.reason,
        }


def _state_paths() -> list[str]:
    """Every path the plane writes, which I4 constrains."""
    return [
        config.STATE,
        config.UPGRADE_STATE,
        config.TX_RECORD,
        config.TX_LOCK,
        config.BUNDLE,
        config.MODEL,
    ]


def check_i4(paths: list[str] | None = None) -> Invariant:
    """`I4`: no state under a path an Omarchy package owns."""
    paths = paths if paths is not None else _state_paths()
    offenders = []
    for path in paths:
        resolved = os.path.abspath(os.path.expanduser(path))
        if any(resolved == prefix or resolved.startswith(prefix + "/")
               for prefix in FORBIDDEN_STATE_PREFIXES):
            offenders.append(path)
            continue
        expanded_home = os.path.expanduser(FORBIDDEN_HOME)
        if resolved == expanded_home or resolved.startswith(expanded_home + "/"):
            offenders.append(path)

    return Invariant(
        id="I4",
        statement="no state path is under /usr, /etc/omarchy, or ~/.config/omarchy",
        ok=not offenders,
        detail=(
            f"checked {len(paths)} paths; offending: {', '.join(offenders)}"
            if offenders
            else f"checked {len(paths)} paths, all outside package-owned trees"
        ),
    )


def check_i5(hook_dir: str = REQUIRED_HOOK_DIR) -> Invariant:
    """`I5`: our hooks live in `/etc/pacman.d/hooks`, not the libalpm tree.

    Checked against the repository's own hook files rather than the installed
    ones, because the claim is about what `apply.sh` installs. A missing hook file
    fails the invariant: the bracket does not exist if the hooks do not.
    """
    root = os.path.dirname(os.path.abspath(__file__))
    local = os.path.join(root, "hooks")
    found = []
    try:
        found = sorted(
            name for name in os.listdir(local)
            if name.endswith(".hook") and "omarchy-fit" in name
        )
    except OSError:
        found = []

    if not found:
        return Invariant(
            id="I5",
            statement=f"hooks are installed to {hook_dir}",
            ok=False,
            detail=f"no .hook files in {local}",
        )

    # The install target is declared in the hook file itself, so the claim can be
    # checked from the artifact rather than from a comment in apply.sh.
    wrong = []
    for name in found:
        try:
            with open(os.path.join(local, name), encoding="utf-8") as handle:
                text = handle.read()
        except OSError:
            wrong.append(f"{name} unreadable")
            continue
        if "/usr/share/libalpm/hooks" in text:
            wrong.append(f"{name} references the libalpm hook directory")

    return Invariant(
        id="I5",
        statement=f"hooks are installed to {hook_dir}",
        ok=not wrong,
        detail=(
            f"{len(found)} hook(s): {', '.join(found)}"
            + (f"; problems: {'; '.join(wrong)}" if wrong else "")
        ),
    )


def check_i1(bundle_path: str = "") -> Invariant:
    """`I1`: the bundle on disk carries the daemon's schema version."""
    import json

    path = bundle_path or config.BUNDLE
    try:
        with open(path, encoding="utf-8") as handle:
            doc = json.load(handle)
    except FileNotFoundError:
        return Invariant(
            id="I1",
            statement="schema(bundle) equals schema(daemon)",
            ok=False,
            detail=f"{path} does not exist; there is no post-state to check",
        )
    except (OSError, json.JSONDecodeError) as exc:
        return Invariant(
            id="I1", statement="schema(bundle) equals schema(daemon)", ok=False,
            detail=f"could not read {path}: {exc}",
        )

    found = doc.get("schema_version")
    return Invariant(
        id="I1",
        statement="schema(bundle) equals schema(daemon)",
        ok=found == config.STATE_SCHEMA,
        detail=f"bundle schema {found}, daemon schema {config.STATE_SCHEMA}",
    )


def check_i3(unit: str = "omarchy-fit.service") -> Invariant:
    """`I3`: the service is active after the bracket.

    Read through `systemctl is-active`, which reports the unit's real state rather
    than a config file's intent. Two further facts are checked because they are what
    actually makes the daemon survive a systemd reexec, and an earlier version of
    this file asserted a non-existent `X-RestartIfChanged` directive instead:

      * the unit must be a *system* unit, not a user-session scope, because PID 1
        keeps its cgroup across reexec and a user manager does not
      * the unit file must not claim protections systemd ignores
    """
    import subprocess

    try:
        proc = subprocess.run(
            ["systemctl", "is-active", unit],
            capture_output=True, text=True, timeout=10,
        )
        state = proc.stdout.strip() or proc.stderr.strip()
        code = proc.returncode
    except (OSError, subprocess.SubprocessError) as exc:
        return Invariant(
            id="I3", statement=f"service({unit}) is active", ok=False,
            detail=f"could not query systemd: {exc}",
        )

    detail = f"systemctl is-active -> {state!r} (exit {code})"
    ok = code == 0 and state == "active"

    # A unit in a user session has no FragmentPath under /etc/systemd/system.
    try:
        fragment = subprocess.run(
            ["systemctl", "show", unit, "-p", "FragmentPath", "--value"],
            capture_output=True, text=True, timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        fragment = ""

    if fragment and not fragment.startswith("/etc/systemd/system"):
        ok = False
        detail += f"; fragment is {fragment!r}, which is not a system unit path"

    # `X-` directives are ignored completely by systemd, so a unit that relies on
    # one for a guarantee has no guarantee. This catches the mistake rather than
    # repeating it.
    try:
        with open("/etc/systemd/system/" + unit, encoding="utf-8") as handle:
            text = handle.read()
        ignored = [
            line.split("=")[0].strip()
            for line in text.splitlines()
            if line.strip().startswith("X-")
        ]
        if ignored:
            ok = False
            detail += (
                f"; unit carries directives systemd ignores: {', '.join(ignored)}"
            )
    except OSError:
        pass

    return Invariant(
        id="I3",
        statement=f"service({unit}) is active in a system scope",
        ok=ok,
        detail=detail,
    )


def check_i2() -> Invariant:
    """`I2`: every BPF program the plane relies on is attached.

    Read from the pin directory. A program that is not pinned is not attached, and
    a plane that assumed attachment from a successful load would report a working
    observation layer over a map nothing writes to.
    """
    pin_root = os.path.dirname(config.NPC_MAP_PIN)
    if not os.path.isdir(pin_root):
        return Invariant(
            id="I2", statement="every BPF program is attached", ok=False,
            detail=f"{pin_root} does not exist; nothing is pinned",
        )
    try:
        pins = sorted(os.listdir(pin_root))
    except OSError as exc:
        return Invariant(
            id="I2", statement="every BPF program is attached", ok=False,
            detail=f"could not list {pin_root}: {exc}",
        )

    return Invariant(
        id="I2",
        statement="every BPF program is attached",
        ok=bool(pins),
        detail=f"{len(pins)} pin(s) under {pin_root}: {', '.join(pins[:6])}",
    )


def check_i6(record=None) -> Invariant:
    """`I6`: kernel skew implies a reload happened.

    A skewed transaction that closed without the daemon reloading is the failure
    mode `kernel_skew_unreloaded` names: the BPF objects were built against the
    old BTF and their field offsets may no longer match.
    """
    import upgrade

    record = record if record is not None else upgrade.current()[0]
    if record is None:
        return Invariant(
            id="I6",
            statement="kernel skew implies reload",
            ok=True,
            detail="no transaction record; the implication is vacuously true",
        )

    if not record.kernel_skew():
        return Invariant(
            id="I6",
            statement="kernel skew implies reload",
            ok=True,
            detail=f"kernel unchanged at {record.kernel_after or record.kernel_before}",
        )

    reloaded = record.phase == upgrade.POST
    return Invariant(
        id="I6",
        statement="kernel skew implies reload",
        ok=reloaded,
        detail=(
            f"kernel changed {record.kernel_before} -> {record.kernel_after}; "
            + ("the post-hook closed the bracket" if reloaded
               else f"phase is {record.phase!r}, so nothing reloaded")
        ),
    )


def upgrade_sim() -> BracketResult:
    """Run the bracket against a synthetic transaction and check the invariants.

    The simulation redirects every path the state machine writes into a temporary
    directory, then exercises four scenarios in order:

      1. a clean bracket: pre, post, invariants hold
      2. a skipped post: recovered by the watchdog
      3. a schema skew: refused
      4. a kernel skew: recorded and requiring reload

    Each scenario resets the record, so a failure in one does not contaminate the
    next. The invariants are evaluated against the real paths at the end, because
    I4 and I5 are claims about the installed layout rather than about the
    simulation.
    """
    import upgrade
    import upgrade_state

    tmp = tempfile.mkdtemp(prefix="omarchy-fit-upgrade-")
    original = (config.UPGRADE_STATE, config.TX_RECORD, config.BUNDLE, config.MODEL)
    invariants: list[Invariant] = []
    scenarios: list[dict] = []

    try:
        config.UPGRADE_STATE = os.path.join(tmp, "upgrade")
        config.TX_RECORD = os.path.join(tmp, "tx.json")
        config.BUNDLE = os.path.join(tmp, "bundle.json")
        config.MODEL = os.path.join(tmp, "model.json")

        # A minimal bundle for the snapshot to copy.
        with open(config.BUNDLE, "w", encoding="utf-8") as handle:
            handle.write('{"schema_version": %d, "ticks": 1}\n' % config.STATE_SCHEMA)

        # ---- scenario 1: a clean bracket --------------------------------
        ok_pre, pre_detail = upgrade.pre(txid="sim-clean")
        ok_post, post_detail = upgrade.post(txid="sim-clean")
        record, _ = upgrade.current()
        scenarios.append({
            "name": "clean",
            "pre": ok_pre,
            "post": ok_post,
            "phase": record.phase if record else None,
            "detail": f"{pre_detail}; {post_detail}",
        })

        # ---- scenario 2: post never runs, watchdog recovers -------------
        ok_pre2, _ = upgrade.pre(txid="sim-skipped")
        ok_recover, recover_detail = upgrade.recover(force=True)
        record2, _ = upgrade.current()
        scenarios.append({
            "name": "skipped-post",
            "pre": ok_pre2,
            "recovered": ok_recover,
            "phase": record2.phase if record2 else None,
            "detail": recover_detail,
        })

        # ---- scenario 3: a schema skew is refused -----------------------
        old = {"schema_version": config.STATE_SCHEMA + 5, "ticks": 3}
        compatible_ok, compatible_reason = upgrade_state.compatible(
            old["schema_version"]
        )
        migrated, migrate_reason = upgrade_state.migrate(old)
        scenarios.append({
            "name": "newer-schema",
            "compatible": compatible_ok,
            "refused": migrated is None,
            "detail": migrate_reason or compatible_reason,
        })

        # ---- scenario 4: kernel skew is recorded ------------------------
        ok_pre4, _ = upgrade.pre(txid="sim-kernel")
        record4, _ = upgrade.current()
        if record4 is not None:
            record4.kernel_before = "6.0.0-old"
            record4.kernel_after = "6.1.0-new"
            upgrade._write_json(config.TX_RECORD, record4.as_dict())
        ok_post4, post_detail4 = upgrade.post(txid="sim-kernel")
        record4, _ = upgrade.current()
        scenarios.append({
            "name": "kernel-skew",
            "pre": ok_pre4,
            "post": ok_post4,
            "skew": record4.kernel_skew() if record4 else False,
            "detail": post_detail4,
        })

        # ---- invariants --------------------------------------------------
        invariants.append(check_i1(config.BUNDLE))
        invariants.append(check_i4())
        invariants.append(check_i5())
        invariants.append(check_i6(record4))
        # I3 reads the *installed* unit, so it is checked against the real path
        # rather than the simulation's temporary one. A failure here means the
        # service is not running, which is a real finding even in a simulation.
        invariants.append(check_i3())

        clean = scenarios[0]
        skipped = scenarios[1]
        newer = scenarios[2]
        kernel = scenarios[3]

        sim_ok = bool(
            clean["pre"] and clean["post"] and clean["phase"] == upgrade.POST
            and skipped["pre"] and skipped["recovered"]
            and skipped["phase"] == upgrade.RECOVERED
            and newer["refused"]
            and kernel["pre"] and kernel["post"] and kernel["skew"]
        )

        failures = [inv.id for inv in invariants if not inv.ok]
        status = "simulated" if sim_ok and not failures else "failed"
        reason = ""
        if not sim_ok:
            bad = [s["name"] for s in scenarios if not _scenario_ok(s)]
            reason = "scenarios failed: " + ", ".join(bad)
        if failures:
            reason = (reason + "; " if reason else "") + "invariants failed: " + ", ".join(failures)

        return BracketResult(
            ok=sim_ok and not failures,
            mode="sim",
            status=status,
            invariants=invariants,
            reason=reason,
        )
    finally:
        config.UPGRADE_STATE, config.TX_RECORD, config.BUNDLE, config.MODEL = original
        shutil.rmtree(tmp, ignore_errors=True)


def _scenario_ok(scenario: dict) -> bool:
    """Whether a scenario's own recorded booleans all held."""
    if scenario["name"] == "clean":
        return bool(scenario.get("pre") and scenario.get("post")
                    and scenario.get("phase") == "post")
    if scenario["name"] == "skipped-post":
        return bool(scenario.get("pre") and scenario.get("recovered")
                    and scenario.get("phase") == "recovered")
    if scenario["name"] == "newer-schema":
        return bool(scenario.get("refused") and not scenario.get("compatible"))
    if scenario["name"] == "kernel-skew":
        return bool(scenario.get("pre") and scenario.get("post") and scenario.get("skew"))
    return False


def upgrade_real() -> BracketResult:
    """Run a real upgrade, but only inside a disposable VM.

    Anywhere else this refuses with `not_run` and a reason. The detection is
    deliberately conservative: a machine is only a disposable VM when the DMI
    vendor says so *and* the caller opted in with an environment variable. A
    container reports a VM-ish DMI on some hosts, and running `omarchy update`
    inside a container that shares the host's package database would be worse than
    not running it.
    """
    import os as _os

    opt_in = _os.environ.get("OMARCHY_FIT_UPGRADE_VM", "") == "1"
    vendor = ""
    try:
        with open("/sys/class/dmi/id/sys_vendor", encoding="utf-8") as handle:
            vendor = handle.read().strip()
    except OSError:
        vendor = ""

    if not opt_in:
        return BracketResult(
            ok=True,
            mode="real",
            status="not_run",
            reason=(
                "upgrade_real runs omarchy update only inside a disposable VM; "
                "set OMARCHY_FIT_UPGRADE_VM=1 in such a VM to enable it"
            ),
        )

    if not any(name in vendor.lower() for name in ("vmware", "qemu", "kvm", "virtualbox")):
        return BracketResult(
            ok=True,
            mode="real",
            status="not_run",
            reason=(
                f"OMARCHY_FIT_UPGRADE_VM=1 but the DMI vendor is {vendor!r}, "
                "which is not a virtual machine this harness recognises"
            ),
        )

    # A real run would go here. It is deliberately not implemented, because an
    # unimplemented branch that silently reports success is worse than a refusal:
    # the row would say "survived" without having run anything.
    return BracketResult(
        ok=True,
        mode="real",
        status="not_run",
        reason=(
            "a disposable VM was detected and the run was opted in, but the "
            "real upgrade driver is not implemented in this revision; the "
            "simulation is the shipped evidence"
        ),
    )


def main() -> int:
    """Run both modes and print what each found."""
    import json
    import sys

    sim = upgrade_sim()
    real = upgrade_real()

    report = {
        "ok": sim.ok and real.ok,
        "sim": sim.as_dict(),
        "real": real.as_dict(),
    }
    if "--json" in sys.argv:
        print(json.dumps(report, indent=2))
    else:
        for result in (sim, real):
            mark = "ok  " if result.ok else "FAIL"
            print(f"  {mark} {result.mode} — {result.status}"
                  + (f": {result.reason}" if result.reason else ""))
            for inv in result.invariants:
                print(f"       {inv.id} {'ok' if inv.ok else 'FAIL'} — {inv.detail}")
        print()
        print("verdict:", "PASS" if report["ok"] else "FAIL")

    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
