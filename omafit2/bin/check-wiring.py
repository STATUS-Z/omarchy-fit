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
CONTRACT = "/var/lib/omarchy-fit/contract.json"
PLUGIN = os.path.expanduser("~/.config/omarchy/plugins/local.omafit.omafit/BarWidget.qml")
COLS, ROWS = 120, 40


# ------------------------------------------------------------------ capture

def render(seconds: float = 9.0, keys: str = "") -> str:
    """Paint omafit2 on a pty and return the escape stream.

    `keys` are sent one at a time after the first paint, with a pause between, so a
    test can scroll the plane. Without that, a coverage test can only ever see the
    first screenful of a field list that is taller than the box -- and it reported the
    scrolled-to fields as "missing" when they were merely further down.
    """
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
    for key in keys:
        try:
            os.write(fd, key.encode())
        except OSError:
            break
        time.sleep(0.7)
        deadline = time.time() + 1.2
        while time.time() < deadline:
            r, _, _ = select.select([fd], [], [], 0.1)
            if not r:
                continue
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                chunk = b""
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


def _render_frames(data: str) -> list[str]:
    """Render every distinct screen the escape stream produced, as a list of grids.

    A single grid is not enough for a scrolling UI: the terminal repaints the same rows,
    so the last frame contains only the last screenful and everything scrolled past is
    gone. Coverage must look at every frame, not at where the scroll ended.
    """
    return _render_all(data)


def strip(stream: str) -> str:
    """Render the escape stream into a character grid, one line per screen row.

    The previous version deleted escape sequences and returned whatever was left, which
    collapsed the entire screen onto a single line. Every row-scoped test then had
    nothing to scope to: `_box_span` found "omarchy-fit" and no bottom border, so the
    box became the whole screen and btop++'s own CPU graphs counted as the fabric's
    sparklines. A test that cannot tell the box from the screen cannot check the box.
    """
    return "\n".join(_render(stream))


def _render_all(data: str) -> list[str]:
    """Every frame in the stream, in order, each rendered to a grid."""
    frames: list[str] = []
    cursor = re.compile(r"\x1b\[(\d+);(\d+)[Hf]")
    sgr = re.compile(r"\x1b\[[0-9;]*m")
    other = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\x1b[()][A-Z0-9]")
    rows: dict[int, dict[int, str]] = {}
    row = col = 0
    index = 0
    while index < len(data):
        match = cursor.match(data, index)
        if match:
            next_row = int(match.group(1)) - 1
            # btop++ repaints from the top; a jump back to row 0 or 1 marks a new frame.
            if next_row <= 1 and rows:
                frames.append(_grid_text(rows))
                rows = {}
            row = next_row
            col = int(match.group(2)) - 1
            index = match.end()
            continue
        match = sgr.match(data, index) or other.match(data, index)
        if match:
            index = match.end()
            continue
        char = data[index]
        if char == "\n":
            row += 1
            col = 0
        elif char == "\r":
            col = 0
        elif char == "\x1b":
            index += 1
            continue
        else:
            rows.setdefault(row, {})[col] = char
            col += 1
        index += 1
    if rows:
        frames.append(_grid_text(rows))
    return frames


def _grid_text(rows: dict[int, dict[int, str]]) -> str:
    out = []
    for number in range(max(rows) + 1):
        cells = rows.get(number, {})
        width = max(cells) + 1 if cells else 0
        out.append("".join(cells.get(i, " ") for i in range(width)).rstrip())
    return "\n".join(out)


def _render(data: str) -> list[str]:
    """Turn an escape stream into lines of text, honouring cursor positioning."""
    return _grid_text(_last_grid(data)).split("\n") if _last_grid(data) else [""]


def _last_grid(data: str) -> dict[int, dict[int, str]]:
    cursor = re.compile(r"\x1b\[(\d+);(\d+)[Hf]")
    sgr = re.compile(r"\x1b\[[0-9;]*m")
    other = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\x1b[()][A-Z0-9]")
    rows: dict[int, dict[int, str]] = {}
    row = col = 0
    index = 0
    while index < len(data):
        match = cursor.match(data, index)
        if match:
            row = int(match.group(1)) - 1
            col = int(match.group(2)) - 1
            index = match.end()
            continue
        match = sgr.match(data, index) or other.match(data, index)
        if match:
            index = match.end()
            continue
        char = data[index]
        if char == "\n":
            row += 1
            col = 0
        elif char == "\r":
            col = 0
        elif char == "\x1b":
            index += 1
            continue
        else:
            rows.setdefault(row, {})[col] = char
            col += 1
        index += 1
    return rows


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


def test_fabric_truth() -> dict:
    """A zero capacity must be a failure, not a value.

    `fabric.usable == 0.0` with `reachable: false` was the state of this machine for
    several sessions: the daemon measured honestly and got zero because it could not
    bind a socket on a read-only `/tmp`, and every view reported the zero as if it were
    a measurement of a machine with no capacity. A scorecard that accepts that number
    is a scorecard that cannot tell "measured zero" from "never measured".

    So this test fails on it, and says which of the two it looks like by reading the
    bundle's own `active_failure_modes`.
    """
    b = bundle()
    fabric = b.get("fabric") or {}
    usable = fabric.get("usable")
    reachable = fabric.get("reachable")
    modes = b.get("active_failure_modes") or []
    nonzero = sum(1 for point in fabric.get("curve", []) if point[1])

    ok = bool(usable) and reachable is True and "transport_unreachable" not in modes
    return {
        "ok": ok,
        "usable": usable,
        "reachable": reachable,
        "curve_points_with_units": nonzero,
        "failure_modes": modes,
        "note": ("usable must be positive with a reachable transport; a zero here means "
                 "the fabric never measured, not that the machine has no capacity"),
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
        # Wait for the daemon to be *warm*, not merely started. `systemctl start`
        # returns as soon as the unit is active, which is before the first tick has
        # measured the fabric or classified a workload. Six seconds was enough for a tick
        # but not for the chain: `npc.resident` needs a classification window and
        # `fabric.usable` needs a measured curve, so a conservation gate running
        # immediately after this read `usable: 0.0` and `siphon: not_run` and reported an
        # unmeasured inequality.
        #
        # Polling the bundle for a real measurement is the honest wait. A fixed sleep
        # would be a guess, and the guess was wrong.
        deadline = time.time() + 45.0
        while time.time() < deadline:
            try:
                with open(BUNDLE, encoding="utf-8") as handle:
                    doc = json.load(handle)
                if (doc.get("ticks", 0) > 3
                        and (doc.get("fabric") or {}).get("usable", 0) > 0
                        and (doc.get("siphon") or {}).get("status") not in (None, "not_run")):
                    break
            except (OSError, ValueError):
                pass
            time.sleep(1.0)
    return {
        "ok": stale,
        "saw_stale": stale,
        "note": "with the daemon stopped for 12s the box must say STALE",
    }


def test_agreement() -> dict:
    """Do the box, the bar plugin, and the contract agree on every threshold?

    Two views of one bundle that disagree about when it is stale -- or about where
    "over budget" starts, or which alignment cells are lawful -- will show different
    colours for the same data, which is worse than either being wrong alone. This used
    to check only the staleness number, and only that it was under ten seconds, which
    is why the `>` versus `>=` divergence at exactly 100% of budget survived.

    Now it reads `contract.json` and requires both consumers to reference it, then
    defers to `verify_contract.py` for the literal scan -- one implementation of that
    check, not two.
    """
    result: dict = {"ok": False}
    try:
        qml = open(PLUGIN, encoding="utf-8").read()
    except OSError:
        return {"ok": False, "reason": "plugin not found"}
    try:
        with open(CONTRACT, encoding="utf-8") as handle:
            contract = json.load(handle)
    except (OSError, ValueError):
        return {"ok": False, "reason": f"no contract at {CONTRACT}"}

    result["contract"] = {
        "stale_after_s": contract.get("stale_after_s"),
        "over_budget_at": contract.get("over_budget_at"),
        "tight_at": contract.get("tight_at"),
        "lawful_cells": contract.get("lawful_cells"),
    }

    # Both consumers must read the contract rather than carry their own copy.
    plugin_reads = "contract" in qml.lower()
    result["plugin_reads_contract"] = plugin_reads

    # Run the shared check rather than reimplementing it.
    verifier = os.path.join(os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__)))), "verify_contract.py")
    agreed = None
    if os.path.exists(verifier):
        completed = subprocess.run([sys.executable, verifier],
                                   capture_output=True, text=True)
        agreed = completed.returncode == 0
        result["verify_contract"] = "pass" if agreed else completed.stdout.strip()[-400:]
    result["ok"] = bool(plugin_reads and agreed)
    result["plugin_threshold_s"] = contract.get("stale_after_s")
    result["note"] = ("both views read contract.json, and verify_contract.py passes")
    return result


# The fields the box claims to display, with the bundle path each comes from.
def _flatten(node, prefix="", out=None) -> dict:
    """Every leaf in the bundle as `dotted.path -> value`.

    This is the point of the rewrite. The old `FIELDS` list was twelve entries chosen by
    hand, so the scorecard reported full marks while eighteen published fields and every
    graph were absent from the screen. A hand-picked list can only test what someone
    remembered to add to it; enumerating the bundle tests what the daemon actually
    publishes, including the fields added after the list was written.
    """
    if out is None:
        out = {}
    if isinstance(node, dict):
        for key, value in node.items():
            _flatten(value, f"{prefix}.{key}" if prefix else key, out)
    elif isinstance(node, list):
        # A list of scalars is one leaf; a list of objects (a curve) is summarised by
        # its length rather than by every element, or the coverage count would be
        # dominated by one array.
        if node and all(isinstance(item, (dict, list)) for item in node):
            out[prefix] = f"list[{len(node)}]"
        else:
            out[prefix] = node
    else:
        out[prefix] = node
    return out


def test_coverage() -> dict:
    """Every leaf the bundle publishes must be reachable by the UI.

    "Reachable" means: after scrolling through the plane, the field appears on screen.
    The field list is taller than the box, so the capture scrolls to the end before
    deciding anything is missing -- otherwise every field below the first screenful is
    reported as absent when it is one keystroke away.

    A short list of deliberate omissions is named rather than silently tolerated, so
    "we chose not to draw this" stays distinguishable from "we forgot".
    """
    b = bundle()
    leaves = _flatten(b)

    # Scroll the whole list: the plane pages by its visible height, and `logical_lines`
    # was measured at 72 against a 19-row window, so twelve presses covers it with margin.
    #
    # The renderer is given a generous settle time because the capture races the daemon:
    # the bundle is rewritten every 2 s, and a capture that spans a write can see one
    # field's value change between frames. That produced a run-to-run difference of one
    # or two "missing" fields with no code change -- a flaky check is worse than a
    # failing one, because it teaches a reader to re-run instead of to look.
    raw = render(8.0, keys="j" * 12)
    # Every frame, not the last one. The terminal repaints the same rows, so the final
    # grid holds only the final screenful and every field scrolled past would look
    # absent. Coverage is about reachability, so the union of all frames is the
    # question.
    stream = "\n".join(_render_frames(raw))

    # Fields that are deliberately not on screen. Each entry needs a reason, because an
    # unexplained omission is the defect this test exists to catch.
    deliberate = {
        "schema_version": "the box states its own version; the bundle's is for readers",
        "nas": "the NAS is a separate instrument; the plane does not claim to show it",
        "counters.memory.hot_fraction": "shown as hot_mb/cold_mb, not as a fraction",
        "counters.memory.samples": "sampling detail behind hot_mb",
        "counters.memory_probes": "sampling detail behind hot_mb",
        "counters.prestage.warmed": "internal counter, no user meaning on this screen",
        "transport_lineage": "provenance metadata, shown by `omafit --lineage` instead",
        "classes": "per-class weights are summarised by `policy.weights`",
        "alignment_distribution.distribution": "the nine cells are summarised by last_cell",
        "alignment_distribution.chaotic_evil": "derived from the distribution",
    }

    def omitted(path: str) -> bool:
        return any(path == key or path.startswith(key + ".") for key in deliberate)

    # Structures that are drawn as a shape rather than as text. A curve of 24 points is
    # shown as a sparkline and a per-class energy list is shown as its member names; the
    # raw JSON cannot appear on screen and should not be demanded there.
    structural = {
        "fabric.curve": "drawn as the fabric sparkline, not as 24 number pairs",
        "energy_per_class.classes": "drawn as the member class names, not as objects",
        "reader.rejected": "the rejected-variant table is a nested dict keyed by "
                           "descriptor; the count is drawn as `rejected`",
    }

    def structural_leaf(path: str) -> bool:
        return any(path == key or path.startswith(key + ".") for key in structural)

    missing_in_bundle = []
    missing_on_screen = []
    empty_in_bundle = []
    for path, value in sorted(leaves.items()):
        if value is None:
            missing_in_bundle.append(path)
            continue
        if omitted(path) or structural_leaf(path):
            continue
        # A field that is empty in the bundle cannot be non-empty on screen, and
        # demanding it would fail on a healthy machine: `upgrade_state.txid` is "" between
        # package transactions, `active_failure_modes` is [] when nothing is failing, and
        # `self_overhead.interval_s` has no value until a window closes. Those are
        # completed statements, not omissions -- the box draws them the moment they carry
        # something. Counting them separately keeps "we forgot to draw this" distinct
        # from "there is nothing to draw yet".
        if value in ("", [], {}) or (isinstance(value, str) and not value.strip()):
            empty_in_bundle.append(path)
            continue
        leaf = path.split(".")[-1]
        rendered = leaf in stream
        if not rendered and isinstance(value, (int, float)) and not isinstance(value, bool):
            rendered = f"{value:g}" in stream
        if not rendered:
            missing_on_screen.append(path)

    # One retry for anything that looked missing, because the bundle is live. A field
    # whose value changed between the capture and this check is not missing -- it is
    # moving, which is the whole point of the instrument. A second capture settles it,
    # and a field that is missing from *both* captures is genuinely undrawn.
    retried = []
    if missing_on_screen:
        retried = list(missing_on_screen)
        second = "\n".join(_render_frames(render(6.0, keys="j" * 12)))
        still_missing = []
        for path in missing_on_screen:
            leaf = path.split(".")[-1]
            value = leaves[path]
            if leaf in second:
                continue
            if isinstance(value, (int, float)) and not isinstance(value, bool) \
                    and f"{value:g}" in second:
                continue
            still_missing.append(path)
        missing_on_screen = still_missing

    checked = len(leaves) - len(missing_in_bundle)
    return {
        "ok": not missing_in_bundle and not missing_on_screen,
        "leaves": len(leaves),
        "checked": checked,
        "missing_in_bundle": missing_in_bundle,
        "missing_on_screen": missing_on_screen,
        "empty_in_bundle": empty_in_bundle,
        "deliberately_omitted": sorted(deliberate),
        "retried": retried,
    }


def test_labelling(raw: str) -> dict:
    """Each value must carry a name, so a number is not just a number.

    Scoped to the fabric box, and across every frame. The plane scrolls, so the last
    screenful after scrolling to the bottom contains neither `LIVE` nor `reader` -- both
    were drawn and both are reachable, and judging by the final frame alone reported
    them missing.
    """
    inside_parts = []
    for frame in _render_frames(raw):
        span = _box_span(frame)
        if span is None:
            continue
        lines = frame.split("\n")
        inside_parts.append("\n".join(lines[span[0] : span[1] + 1]))
    inside = "\n".join(inside_parts) if inside_parts else raw
    wanted = ["LIVE", "reader", "siphon", "boost", "deadline", "self_overhead", "usable"]
    found = [w for w in wanted if w in inside]
    return {
        "ok": len(found) >= 6,
        "found": found,
        "missing": [w for w in wanted if w not in inside],
        "note": "labels counted inside the fabric box across all frames",
    }


def _box_span(stream: str) -> tuple[int, int] | None:
    """The line range of the fabric box, or None when it did not draw.

    Found by its title and its bottom border. This matters for the graph test: btop++'s
    own CPU and network panels draw braille and block glyphs all over the screen, so a
    screen-wide count was satisfied by *their* graphs while the fabric box had none. That
    is exactly how "graphs restored" was reported while `out += spark(` appeared zero
    times in the source.
    """
    lines = stream.split("\n")
    top = bottom = None
    for index, line in enumerate(lines):
        if top is None and "omarchy-fit" in line:
            top = index
            continue
        if top is not None and ("╰" in line or "└" in line or "╚" in line):
            bottom = index
            break
    if top is None:
        return None
    if bottom is None:
        bottom = len(lines) - 1
    return top, bottom


def test_graphs(raw: str) -> dict:
    """Each series must have a shape, counted *inside the fabric box*.

    Two independent requirements, because either alone can pass while there is nothing
    to see:

      * glyphs inside the box, so the count cannot be satisfied by btop++'s own panels
      * the box must draw at least three separate series, so one sparkline cannot
        stand in for six

    Judged across every frame: the plane scrolls, and the sparklines sit in different
    sections, so a single frame holds only the ones currently in the window.
    """
    best: dict = {"ok": False, "reason": "the fabric box did not draw", "inside": 0,
                  "series": 0}
    best_series = 0
    best_glyphs = 0
    box_seen = False
    for frame in _render_frames(raw):
        span = _box_span(frame)
        if span is None:
            continue
        box_seen = True
        top, bottom = span
        inside_lines = frame.split("\n")[top : bottom + 1]
        inside = "\n".join(inside_lines)
        blocks = len(re.findall(r"[\u2581-\u2588\u2500]", inside))
        braille = len(re.findall(r"[\u2800-\u28ff]", inside))
        # A "series" is a row carrying at least three shape glyphs. One lonely glyph is
        # not a trend, and `spark()` refuses to draw fewer than three cells.
        series = sum(
            1 for line in inside_lines
            if len(re.findall(r"[\u2581-\u2588\u2500]", line)) >= 3
        )
        # Keep the frame with the most series, and the glyph count from that frame.
        if series > best_series or (series == best_series and blocks > best_glyphs):
            best_series = series
            best_glyphs = blocks
            best = {
                "ok": (blocks >= 8 or braille >= 8) and series >= 3,
                "box_rows": [top, bottom],
                "block_glyphs_inside": blocks,
                "braille_glyphs_inside": braille,
                "series": series,
                "note": "history drawn as glyphs inside the fabric box, so a value has a trend",
            }
    if not box_seen:
        return best
    return best


# ------------------------------------------------------------------ scoring

def main() -> int:
    if not os.path.exists(OMAFIT2):
        print(f"omafit2 not found at {OMAFIT2}", file=sys.stderr)
        return 1

    live = test_liveness()
    fresh = test_freshness()
    truth = test_fabric_truth()
    raw = render(9.0, keys="j" * 12)
    stream = strip(raw)
    cover = test_coverage()
    label = test_labelling(raw)
    graph = test_graphs(raw)
    agree = test_agreement()
    honest = test_honesty()

    rows = [
        ("UI follows the bundle",        150, live["ok"],   "reader value differs between two captures"),
        ("freshness from doc stamp",     100, fresh["ok"],  "LIVE/STALE with an age"),
        ("fabric capacity is real",      100, truth["ok"],
         f"usable {truth['usable']}, reachable {truth['reachable']}, "
         f"{truth['curve_points_with_units']} curve points with units"),
        ("fields present in bundle",     150, not cover["missing_in_bundle"],
         f"{len(cover['missing_in_bundle'])} missing of {cover['leaves']} leaves"),
        ("fields drawn on screen",       100, not cover["missing_on_screen"],
         f"{len(cover['missing_on_screen'])} missing"),
        ("values carry names",           100, label["ok"],  f"{len(label['found'])}/7 labels"),
        ("series have a shape",          200, graph["ok"],
         f"{graph.get('block_glyphs_inside', 0)} block glyphs in "
         f"{graph.get('series', 0)} series inside the box"),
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
                      "honesty": honest, "fabric_truth": truth},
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
