#!/usr/bin/env python3
"""The merge predicate, as an executable check.

    Merge(PR) = Gate_boost = 1  and  NoSilentDefaults = 1

`Gate_boost` is `verify_full.py`'s own verdict. `NoSilentDefaults` is what this
script adds: a row may be null, but only if a reason sits beside it. A row that is
null and silent is the one failure mode the whole repository exists to make
impossible, so it fails the build rather than printing a warning nobody reads.

This lives in a file rather than as a shell heredoc in the Makefile because a
heredoc in a recipe does not work. Make hands each line of a recipe to its own
shell, so `import json, sys` was executed as a *shell* command — and `import` is
ImageMagick's screenshot tool, which tried to grab the X root window. A one-line
`python -c` was tried next, and Make ate the single quotes around `'rows'`. A file
has neither problem, and it can be tested directly.

    python3 verify_no_silent_defaults.py [report.json]
"""

from __future__ import annotations

import json
import sys


def main(argv: list[str]) -> int:
    path = argv[1] if len(argv) > 1 else "full_delta_report.json"

    try:
        with open(path, encoding="utf-8") as handle:
            report = json.load(handle)
    except FileNotFoundError:
        print(f"{path} does not exist; run verify_full.py --json first", file=sys.stderr)
        return 1
    except (OSError, json.JSONDecodeError) as exc:
        print(f"could not read {path}: {exc}", file=sys.stderr)
        return 1

    rows = report.get("rows") or {}
    results = report.get("results") or {}
    problems: list[str] = []

    # A failed check is a failure even when its row carries a reason: the reason
    # explains a refusal, and a refusal is not a pass.
    for name, value in results.items():
        if value is False:
            problems.append(f"{name}: the check reported failure")

    for name, row in rows.items():
        if not isinstance(row, dict):
            continue
        if row.get("ok") is False:
            detail = row.get("reason") or row.get("exception") or "no reason given"
            problems.append(f"{name}: ok=false ({detail})")
        for key, value in row.items():
            if value is None and not row.get("reason") and key != "exception":
                problems.append(f"{name}.{key}: null with no reason")

    if problems:
        print("silent defaults or failures:", file=sys.stderr)
        for problem in problems:
            print(f"  {problem}", file=sys.stderr)
        return 1

    overall = report.get("ok")
    print(
        f"full delta: {len(rows)} rows, {len(results)} checks, "
        f"no silent defaults, overall={overall}"
    )
    # The harness's own verdict is the other half of the predicate. A report whose
    # rows are all explainable but whose `ok` is false is still a failed merge.
    return 0 if overall else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
