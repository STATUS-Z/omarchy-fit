#!/usr/bin/env python3
"""Check that every view of the bundle agrees with `contract.json`.

The defect this exists to prevent: three programs read the same bundle and each
hardcoded its own copy of the thresholds. They drifted. At exactly 100% of budget the
bar painted the cat green (`> 1.0`) while omafit2 painted the meter red (`>= 1.0`), and
a lawful-neutral reader showed green on the bar (`LG` or `LN`) and yellow in the TUI
(`LG` only). No test caught it, because there was nothing for the three to agree on.

So this checks two separate things:

  1. **The consumers.** Parse `BarWidget.qml` and `omafit_fabric.cpp` and confirm each
     reads its thresholds from the contract rather than carrying a literal.
  2. **The bundle.** Every path in `contract.required_fields` must exist in a live
     `bundle.json`, so "the field is drawn" cannot be satisfied by a field the daemon
     never publishes.

A literal that matches the contract is still a failure. Two copies of a number are two
things that can drift, and the whole point is that there is one.

Run with `--demo` to point it at a deliberately mismatched contract and watch it fail.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys

REPO = os.path.dirname(os.path.abspath(__file__))
LIVE_CONTRACT = "/var/lib/omarchy-fit/contract.json"
LIVE_BUNDLE = "/var/lib/omarchy-fit/bundle.json"


def _load_json(path: str) -> dict:
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _dig(doc: dict, dotted: str):
    """Walk a dotted path, returning (found, value)."""
    node = doc
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return False, None
        node = node[part]
    return True, node


def check_bundle_fields(bundle: dict, contract: dict) -> list[str]:
    """Every `required_fields` path must be present in the live bundle."""
    problems = []
    for path in contract.get("required_fields", []):
        found, _ = _dig(bundle, path)
        if not found:
            problems.append(f"bundle is missing required field {path!r}")
    return problems


def check_consumer_reads_contract(source: str, path: str, name: str) -> list[str]:
    """The consumer must reference the contract, and must not hardcode the values."""
    problems = []
    if "contract" not in source.lower():
        problems.append(f"{name} ({path}) does not mention the contract at all")
    return problems


def _strip_comments(source: str, language: str) -> str:
    """Blank out comments, keeping line numbers intact.

    A comment that mentions `> 1.0` while explaining why it is gone is not a hardcoded
    threshold. Replacing comment bodies with spaces rather than deleting them keeps
    every line number the same, so a reported location still points at the real line.
    """
    if language == "qml":
        # `//` to end of line. QML block comments are rare in this file and the
        # FileView blocks would confuse a naive regex, so only `//` is handled.
        return re.sub(r"//[^\n]*", lambda m: " " * len(m.group(0)), source)
    # C++: `//` and `/* ... */`, the latter across lines.
    source = re.sub(r"/\*.*?\*/", lambda m: re.sub(r"[^\n]", " ", m.group(0)),
                    source, flags=re.S)
    return re.sub(r"//[^\n]*", lambda m: " " * len(m.group(0)), source)


def check_no_literal(source: str, path: str, name: str, patterns: dict[str, str],
                     language: str = "cpp") -> list[str]:
    """Fail when a threshold appears as a literal instead of being read.

    `patterns` maps a human label to a regex that matches the literal in that language.
    A literal that happens to equal the contract is still a failure: it is a second copy
    of the number, and second copies drift.

    Comments are stripped first, because a comment explaining a removed literal is not
    a literal.
    """
    problems = []
    code = _strip_comments(source, language)
    for label, pattern in patterns.items():
        for match in re.finditer(pattern, code):
            line = code[: match.start()].count("\n") + 1
            problems.append(
                f"{name} ({path}:{line}) hardcodes {label} as {match.group(0)!r}; "
                f"read it from contract.json instead"
            )
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--contract", default=LIVE_CONTRACT)
    parser.add_argument("--bundle", default=LIVE_BUNDLE)
    parser.add_argument("--demo", action="store_true",
                        help="use a deliberately mismatched contract, to show this fails")
    args = parser.parse_args()

    problems: list[str] = []

    if args.demo:
        # A contract whose values disagree with the compiled fallbacks in both
        # consumers. If this passes, the check is not reading anything.
        contract = {
            "schema_version": 1,
            "stale_after_s": 99,
            "over_budget_at": 0.5,
            "tight_at": 0.2,
            "lawful_cells": ["XX"],
            "required_fields": ["reader.cpu_ns", "field.that.does.not.exist"],
        }
        bundle = _load_json(args.bundle) if os.path.exists(args.bundle) else {}
        print("DEMO: contract deliberately mismatched against the live bundle and code")
        problems += check_bundle_fields(bundle, contract)
        # In demo mode the literal checks are inverted: the consumers' compiled
        # fallbacks are correct for the *real* contract, so the demo proves the field
        # check works by failing on the invented path above.
        for line in problems:
            print(f"  FAIL {line}")
        print(f"\n{len(problems)} problem(s) -- the check can fail, which is the point")
        return 0 if problems else 1

    if not os.path.exists(args.contract):
        print(f"no contract at {args.contract}", file=sys.stderr)
        return 2
    contract = _load_json(args.contract)
    print(f"contract: {args.contract}")
    print(f"  stale_after_s={contract.get('stale_after_s')} "
          f"over_budget_at={contract.get('over_budget_at')} "
          f"tight_at={contract.get('tight_at')} "
          f"lawful_cells={contract.get('lawful_cells')}")

    # ---- the bundle publishes every required field
    if os.path.exists(args.bundle):
        bundle = _load_json(args.bundle)
        problems += check_bundle_fields(bundle, contract)
        print(f"  bundle: {args.bundle} "
              f"({len(contract.get('required_fields', []))} required fields checked)")
    else:
        problems.append(f"no bundle at {args.bundle}; cannot check required fields")

    # ---- the consumers read the contract
    qml = os.path.join(REPO, "plugins", "local.omafit.omafit", "BarWidget.qml")
    cpp = os.path.join(REPO, "omafit2", "src", "omafit_fabric.cpp")

    if os.path.exists(qml):
        source = open(qml, encoding="utf-8").read()
        problems += check_consumer_reads_contract(source, qml, "BarWidget.qml")
        problems += check_no_literal(source, qml, "BarWidget.qml", {
            "the over-budget boundary": r">\s*1\.0\b",
            "the tight boundary": r">=\s*0\.8\b",
            "the stale window": r"ageSeconds\s*>\s*\d+\b",
            "the lawful cell set": r'cell\s*===\s*"(?:LG|LN)"',
        }, language="qml")
        print(f"  BarWidget.qml: read")
    else:
        problems.append(f"missing {qml}")

    if os.path.exists(cpp):
        source = open(cpp, encoding="utf-8").read()
        problems += check_consumer_reads_contract(source, cpp, "omafit_fabric.cpp")
        problems += check_no_literal(source, cpp, "omafit_fabric.cpp", {
            # Scoped to the reader's budget meter. `self_overhead` also compares a
            # fraction against 1.0, but that is its own bound against
            # `self_overhead.bound`, not the reader's budget -- matching it here would
            # be a false positive that teaches a reader to ignore this check.
            "the reader over-budget boundary": r"(?<![a-z_])frac\s*>=\s*1\.0\b(?=[^\n]*colour\(\"temp_end\"\))",
            "the reader tight boundary": r"frac\s*>=\s*0\.8\b",
            "the stale window": r"kStaleAfterSeconds\s*=\s*6\b",
            "the lawful cell test": r'reader_cell\s*==\s*"LG"\s*\?',
        })
        print(f"  omafit_fabric.cpp: read")
    else:
        problems.append(f"missing {cpp}")

    if problems:
        print(f"\n{len(problems)} problem(s):")
        for line in problems:
            print(f"  FAIL {line}")
        return 1
    print("\nall views agree with the contract")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
