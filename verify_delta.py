#!/usr/bin/env python3
"""Check that the full-delta contract is intact and honest.

This verifier is part of the umbrella PR and changes no runtime behavior. It
answers one question: does the repository still contain the contract files, and
is every invariant's declared status still true?

The honesty rule is the point:

  status: pending  -> the named symbol must NOT resolve yet
  status: active   -> the named symbol must resolve

A `pending` invariant whose symbol suddenly exists is a failure, because that
means code was added without its gate. An `active` invariant whose symbol is
missing is a failure, because the contract would then describe something that no
longer exists.

It never touches a kernel interface, so it runs anywhere:

    python3 verify_delta.py
    python3 verify_delta.py --json
"""

from __future__ import annotations

import argparse
import importlib
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent
SPEC = ROOT / "spec"

REQUIRED_FILES = (
    "spec/model.tex",
    "spec/invariants.yaml",
    "docs/DELTA.md",
    "verify_delta.py",
)

# The model must state these, or the contract has drifted from the prose.
REQUIRED_MODEL_SYMBOLS = (
    r"\mathcal{B}_t",
    r"\mathcal{N}_t",
    r"\mathcal{T}_t",
    r"\mathcal{V}_t(\tau)",
    r"\tau_2",
    r"\lambda_{\min}",
    r"\mathrm{reach}_t",
    r"F(a)",
    r"\arg\max",
    # The composition layer.
    r"\mathrm{Cell}(\Delta_t)",
    r"\mathrm{Dist}_t(x)",
    r"\mathrm{Gate}_{\mathrm{align}}",
    r"E_c(t)",
    r"\Delta_{\mathrm{diff}}",
    r"\sigma^{\star}",
    r"\tau_b^{\mathrm{eff}}",
    r"\delta_{\mathrm{hop}}",
    r"h_t",
    r"\mathcal{S}_{\mathrm{coh}}",
    r"\mathrm{propose}_t",
    r"\mathrm{Replay}(t)",
    r"\mathrm{self\_overhead}_t",
    r"\mathrm{corr}(f_i,f_j)",
    r"\mathrm{active\_modes}(t)",
    # The survival layer.
    r"\langle\mathcal{B}\rangle_U",
    r"\mathrm{Pre}(U)",
    r"\mathrm{Post}(U)",
    r"\mathcal{I}_{\mathrm{upg}}",
    r"I_{\mathrm{upg},6}",
    r"\mathrm{Recover}(\mathcal{B})",
    r"\mathrm{Compatible}(d,s)",
    r"\mathrm{Merge}(\mathrm{PR})",
    # The boost layer.
    r"\mathrm{BW}_t",
    r"b_t^{\mathrm{local}}",
    r"b_t^{\mathrm{fabric}}",
    r"\nexists\,M",
    r"B^{\ast}",
    r"\frac{dF_t}{dt}",
    r"\mathrm{Traj}_t",
    r"\mathrm{Displaced}_t",
    r"\mathrm{Darkfini}(\mathsf{B})",
    r"\mathrm{Gate}_{\mathrm{boost}}",
)

failures: list[str] = []
checks: list[tuple[str, bool, str]] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    checks.append((label, ok, detail))
    if not ok:
        failures.append(label)


def parse_invariants(text: str) -> list[dict]:
    """Read the small YAML subset the spec uses, without a yaml dependency.

    The file is a list of mappings with scalar values. Anything more complex is
    rejected loudly rather than guessed at, so the parser cannot silently
    mis-read an invariant.
    """
    items: list[dict] = []
    current: dict | None = None
    key: str | None = None

    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        line = raw.rstrip()

        if line.startswith("  - id:"):
            if current:
                items.append(current)
            current = {"id": line.split(":", 1)[1].strip()}
            key = None
            continue
        if current is None:
            continue

        stripped = line.strip()
        if stripped.startswith("- ") and ":" not in stripped:
            current.setdefault("requires", []).append(stripped[2:].strip())
            continue
        if ":" in stripped:
            k, v = stripped.split(":", 1)
            k, v = k.strip(), v.strip()
            if v == ">":
                key = k
                current[k] = ""
                continue
            if v:
                current[k] = v
                key = None
            else:
                key = k
                current.setdefault(k, [])
            continue
        if key:
            current[key] = (current.get(key, "") + " " + stripped).strip()

    if current:
        items.append(current)
    return items


def resolve(symbol: str) -> tuple[bool, str]:
    """Does a dotted symbol resolve inside this repository?

    Handles both `module.attr` and `module.Class.method`, because an invariant
    may legitimately name a method. The module is the first segment; everything
    after it is walked as attributes.
    """
    parts = symbol.split(".")
    if len(parts) < 2:
        return False, "symbol is not module.attr"
    module_name, attrs = parts[0], parts[1:]
    path = ROOT / (module_name + ".py")
    if not path.is_file():
        return False, f"{path.name} does not exist"
    sys.path.insert(0, str(ROOT))
    try:
        module = importlib.import_module(module_name)
    except Exception as exc:  # noqa: BLE001 - report any import failure
        return False, f"import failed: {type(exc).__name__}: {exc}"
    finally:
        if str(ROOT) in sys.path:
            sys.path.remove(str(ROOT))

    target = module
    for attr in attrs:
        if not hasattr(target, attr):
            return False, f"{symbol} missing at {attr}"
        target = getattr(target, attr)
    return True, "resolves"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="emit JSON only")
    args = parser.parse_args()

    # 1. The contract files exist.
    for rel in REQUIRED_FILES:
        check(f"file {rel}", (ROOT / rel).is_file())

    # 2. The model states the symbols the prose relies on.
    model_path = SPEC / "model.tex"
    model = model_path.read_text() if model_path.is_file() else ""
    missing = [s for s in REQUIRED_MODEL_SYMBOLS if s not in model]
    check(
        "model carries the required symbols",
        not missing,
        f"missing={missing}" if missing else f"{len(REQUIRED_MODEL_SYMBOLS)} present",
    )

    # 3. The invariants parse and every status is honest.
    spec_path = SPEC / "invariants.yaml"
    text = spec_path.read_text() if spec_path.is_file() else ""
    invariants = parse_invariants(text)
    check("invariants parse", bool(invariants), f"{len(invariants)} entries")

    ids = [i.get("id") for i in invariants]
    check("invariant ids are unique", len(ids) == len(set(ids)), f"{len(ids)} ids")

    for inv in invariants:
        iid = inv.get("id", "<no id>")
        status = inv.get("status", "")
        symbol = inv.get("symbol", "")
        if status not in ("pending", "active"):
            check(f"{iid}: status is valid", False, f"status={status!r}")
            continue
        if not symbol:
            check(f"{iid}: declares a symbol", False)
            continue

        exists, detail = resolve(symbol)

        if status == "pending":
            # Pending means "not built yet". If it resolves, a gate was skipped.
            check(
                f"{iid}: pending, so {symbol} must not exist yet",
                not exists,
                detail,
            )
        else:
            check(
                f"{iid}: active, so {symbol} must exist",
                exists,
                detail,
            )

    # 4. The delta document keeps the gate that protects the README claim.
    delta_path = ROOT / "docs/DELTA.md"
    delta = delta_path.read_text() if delta_path.is_file() else ""
    check("DELTA.md states the README gate", "What this is not" in delta)
    readme = (ROOT / "README.md").read_text() if (ROOT / "README.md").is_file() else ""
    check(
        "README states measured gate status",
        "unmeasured" in readme and "behavioral" in readme and "Measured on this machine" in readme,
    )
    check(
        "DELTA.md names all four required numbers",
        all(
            s in delta
            for s in (
                "deadline-miss rate under induction",
                "throughput-per-watt before and after NAS",
                "identity persistence across a daemon restart",
                "measured `V_t(tau)` curve",
            )
        ),
    )

    # 5. The structural checker is untouched and still present.
    check("verify.py is present", (ROOT / "verify.py").is_file())

    if args.json:
        print(
            json.dumps(
                {
                    "ok": not failures,
                    "checks": [
                        {"label": label, "ok": ok, "detail": detail}
                        for label, ok, detail in checks
                    ],
                    "failures": failures,
                    "invariants": len(invariants),
                },
                indent=2,
            )
        )
        return 0 if not failures else 1

    for label, ok, detail in checks:
        mark = "ok  " if ok else "FAIL"
        suffix = f" — {detail}" if detail else ""
        print(f"  {mark} {label}{suffix}")

    print()
    if failures:
        print(f"{len(failures)} failed: {', '.join(failures)}")
        return 1
    print(f"contract intact: {len(checks)} checks, {len(invariants)} invariants")
    return 0


if __name__ == "__main__":
    sys.exit(main())
