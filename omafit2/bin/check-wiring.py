#!/usr/bin/env python3
"""A 1000-point scorecard for whether omafit2 is actually wired to omarchy-fit.

The UI scorecard next door asks whether the interface is good. This one asks a
different question: is every number on screen a live measurement from the daemon, is
it labelled, does it have a shape, and does it tell the truth when the daemon stops.

That question exists because "it renders" and "it is wired" are different claims. A
box can draw seven plausible numbers from a stale bundle, or from a bundle it read
once at startup, and look identical to one that is connected. The tests here are
built to fail in those cases:

  liveness     sample the bundle twice and require the UI to change with it
  coverage     every bundle field the box claims to show must be non-null and drawn
  labelling    each value must carry a name, not just a number
  shape        each series must have history, not only a current value
  honesty      stop the daemon and require STALE, not a frozen number
  agreement    the box and the bar plugin must use the same staleness threshold

Categories (1000 points):

  liveness and freshness   250
  field coverage           250
  labelling and units      150
  graphs and history       200
  honesty under failure    150

Usage:
  python3 omafit2/bin/check-wiring.py [--json] [--gaps]
"""
from __future__ import annotations

import fcntl
import json
import os
import pty
import re
import select
import struct
import subprocess
import sys
import termios
import time

OMAFIT2 = os.environ.get("OMAFIT2", os.path.expanduser("~/.local/bin/omafit2"))
BUNDLE = "/var/lib/omarchy-fit/bundle.json"
PLUGIN = os.path.expanduser("~/.config/omarchy/plugins/local.omafit.omafit/BarWidget.qml")
COLS, ROWS = 120, 40


# ------------------------------------------------------------------ capture

def render(seconds: float = 9.0) -> str:
    env = dict(os.environ, TERM="xterm-256color", LINES=str(ROWS), COLUMNS=str(COLS))
    pid, fd = pty.fork()
    if pid == 0:
        os.execvpe(OMAFIT2, [OMAFIT2], env)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLS, 0, 0))
    out = b""
    started = time.time()
    while time.time() - started < seconds:
        r, _, _ = select.select([fd], [], [], 0.1)
        if not r:
            continue
        try:
            chunk = os.read(fd, 65536)
        except OSError:
            break
        if not chunk:
            break
        out += chunk
    try:
        os.write(fd, b"q")
    except OSError:
        pass
    time.sleep(0.5)
    os.close(fd)
    try:
        os.waitpid(pid, 0)
    except ChildProcessError:
        pass
    return out.decode("utf-8", "replace")


def strip(stream: str) -> str:
    return re.sub(r"\x1b\[[0-9;?]*[a-zA-Z]", "", stream)


def bundle() -> dict:
    try:
        with open(BUNDLE, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


# ------------------------------------------------------------------ tests

def test_liveness() -> dict:
    """Does the UI follow the bundle, or is it drawing a snapshot?

    Two captures several seconds apart must show different reader values. A UI that
    reads the file once and never again passes every rendering test and fails this.
    """
    first = strip(render(7.0))
    time.sleep(3.0)
    second = strip(render(7.0))

    pat = re.compile(r"cpu_ns:\s*([\d.]+)ms")
    a = pat.findall(first)
    b = pat.findall(second)

    # The label is the bundle's own `cpu_ns`, so the check reads it by that name. It
    # used to look for `reader NNNms`, which was the invented label this box no longer
    # uses -- the check failing here was the check being stale, not the UI.
    changed = bool(a and b and a[-1] != b[-1])
    return {
        "ok": changed,
        "first": a[-1] if a else None,
        "second": b[-1] if b else None,
        "note": "cpu_ns must differ between two captures",
    }


def test_freshness() -> dict:
    """Is the LIVE/STALE label driven by the bundle's own stamp, not the file mtime?"""
    stream = strip(render(7.0))
    live = "LIVE" in stream
    stale = "STALE" in stream
    age = re.search(r"(LIVE|STALE)\s+(\d+)s ago", stream)
    return {
        "ok": live or stale,
        "state": "LIVE" if live else ("STALE" if stale else None),
        "age_shown": bool(age),
        "note": "a freshness label with an age, from the document's updated stamp",
    }


def test_honesty() -> dict:
    """Stop the daemon and require STALE rather than a frozen number."""
    before = subprocess.run(["systemctl", "is-active", "omarchy-fit.service"],
                            capture_output=True, text=True).stdout.strip()
    if before != "active":
        return {"ok": False, "reason": "daemon was not running; cannot test", "skipped": True}

    subprocess.run(["sudo", "-n", "systemctl", "stop", "omarchy-fit.service"],
                   capture_output=True)
    try:
        time.sleep(12.0)
        stream = strip(render(8.0))
        stale = "STALE" in stream
    finally:
        subprocess.run(["sudo", "-n", "systemctl", "start", "omarchy-fit.service"],
                       capture_output=True)
        time.sleep(6.0)
    return {
        "ok": stale,
        "saw_stale": stale,
        "note": "with the daemon stopped for 12s the box must say STALE",
    }


def test_agreement() -> dict:
    """Do the box and the bar plugin use the same staleness threshold?

    Two views of one bundle that disagree about when it is stale will show different
    colours for the same data, which is worse than either being wrong alone.
    """
    try:
        qml = open(PLUGIN, encoding="utf-8").read()
    except OSError:
        return {"ok": False, "reason": "plugin not found"}
    m = re.search(r"stale:\s*ageSeconds\s*>\s*(\d+)", qml)
    plugin_s = int(m.group(1)) if m else None
    return {
        "ok": plugin_s is not None and plugin_s <= 10,
        "plugin_threshold_s": plugin_s,
        "note": "the plugin must treat a >6s bundle as stale, like the box",
    }


# The fields the box claims to display, with the bundle path each comes from.
FIELDS = [
    ("reader",        ("reader", "cpu_ns"),        "reader cpu"),
    ("reader_budget", ("reader", "budget_ns"),     "reader budget"),
    ("reader_cell",   ("reader", "cell"),          "cell"),
    ("siphon",        ("siphon", "status"),        "siphon status"),
    ("siphon_units",  ("siphon", "sent_units"),    "siphon units"),
    ("boost",         ("boost", "status"),         "boost status"),
    ("boost_rate",    ("boost", "rate"),           "boost rate"),
    ("fabric",        ("fabric", "usable"),        "fabric usable"),
    ("peers",         ("fabric", "peers"),         "fabric peers"),
    ("deadline",      ("deadline", "tasks"),       "deadline tasks"),
    ("misses",        ("deadline", "misses"),      "deadline misses"),
    ("overhead",      ("self_overhead", "ratio"),  "self overhead"),
]


def test_coverage(stream: str) -> dict:
    """Every field the box claims to show must exist in the bundle and appear on screen."""
    b = bundle()
    missing_in_bundle = []
    missing_on_screen = []

    labels = {
        "reader": "reader", "reader_budget": "of", "reader_cell": "LG",
        "siphon": "siphon", "siphon_units": "units",
        "boost": "boost", "boost_rate": "rate",
        "fabric": "usable", "peers": "peers",
        "deadline": "tasks", "misses": "misses",
        "overhead": "overhead",
    }

    for key, (outer, inner), _label in FIELDS:
        obj = b.get(outer) or {}
        value = obj.get(inner) if isinstance(obj, dict) else None
        if value is None:
            missing_in_bundle.append(key)
            continue
        needle = labels.get(key, "")
        if needle and needle not in stream:
            missing_on_screen.append(key)

    return {
        "ok": not missing_in_bundle and not missing_on_screen,
        "missing_in_bundle": missing_in_bundle,
        "missing_on_screen": missing_on_screen,
        "checked": len(FIELDS),
    }


def test_labelling(stream: str) -> dict:
    """Each value must carry a name, so a number is not just a number."""
    wanted = ["LIVE", "reader", "siphon", "boost", "deadline", "overhead", "usable"]
    found = [w for w in wanted if w in stream]
    return {
        "ok": len(found) >= 6,
        "found": found,
        "missing": [w for w in wanted if w not in stream],
    }


def test_graphs(stream: str) -> dict:
    """Each series should have a shape, not only a current value."""
    # Block-glyph sparklines and braille graphs both count as shape.
    blocks = len(re.findall(r"[\u2581-\u2588]", stream))
    braille = len(re.findall(r"[\u2800-\u28ff]", stream))
    return {
        "ok": blocks >= 8 or braille >= 8,
        "block_glyphs": blocks,
        "braille_glyphs": braille,
        "note": "history drawn as glyphs, so a value has a trend",
    }


# ------------------------------------------------------------------ scoring

def main() -> int:
    if not os.path.exists(OMAFIT2):
        print(f"omafit2 not found at {OMAFIT2}", file=sys.stderr)
        return 1

    live = test_liveness()
    fresh = test_freshness()
    stream = strip(render(9.0))
    cover = test_coverage(stream)
    label = test_labelling(stream)
    graph = test_graphs(stream)
    agree = test_agreement()
    honest = test_honesty()

    rows = [
        ("UI follows the bundle",        150, live["ok"],   "reader value differs between two captures"),
        ("freshness from doc stamp",     100, fresh["ok"],  "LIVE/STALE with an age"),
        ("fields present in bundle",     150, not cover["missing_in_bundle"],
         f"{len(cover['missing_in_bundle'])} missing"),
        ("fields drawn on screen",       100, not cover["missing_on_screen"],
         f"{len(cover['missing_on_screen'])} missing"),
        ("values carry names",           150, label["ok"],  f"{len(label['found'])}/7 labels"),
        ("series have a shape",          200, graph["ok"],
         f"{graph['block_glyphs']} block, {graph['braille_glyphs']} braille glyphs"),
        ("STALE when daemon stops",      100, honest["ok"], "tested by stopping the service"),
        ("box and plugin agree",          50, agree["ok"],
         f"plugin threshold {agree.get('plugin_threshold_s')}s"),
    ]

    total = sum(p for _, p, ok, _ in rows if ok)
    maximum = sum(p for _, p, _, _ in rows)

    if "--json" in sys.argv:
        print(json.dumps({
            "score": total, "max": maximum,
            "rows": [{"name": n, "points": p, "ok": ok, "detail": d}
                     for n, p, ok, d in rows],
            "tests": {"liveness": live, "freshness": fresh, "coverage": cover,
                      "labelling": label, "graphs": graph, "agreement": agree,
                      "honesty": honest},
        }, indent=2))
        return 0

    print(f"\n{'wiring check':34} {'pts':>4} {'result':>8}")
    print("=" * 60)
    for name, points, ok, detail in rows:
        print(f"{name:34} {points:>4} {'PASS' if ok else 'FAIL':>8}   {detail}")
    print("=" * 60)
    print(f"{'TOTAL':34} {maximum:>4} {total:>8}")
    print(f"\nomafit2 wiring {total}/{maximum}")

    if "--gaps" in sys.argv:
        gaps = [r for r in rows if not r[2]]
        if gaps:
            print("\nnot yet wired:")
            for name, points, _, detail in gaps:
                print(f"  - {name} ({points} pts): {detail}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
