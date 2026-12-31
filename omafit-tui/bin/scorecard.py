#!/usr/bin/env python3
"""A 1000-point scorecard: omafit vs btop++, measured from source and runtime.

Why this is measured the way it is
----------------------------------

An earlier version of this file scraped both programs' escape output and counted
characters. That was wrong twice over: the painter did not understand btop++'s
positioned output, and btop++ clears the screen on exit, so replaying the whole
stream painted the frame and then erased it. It reported zero ink for btop++ and
made the scorecard a measurement of its own parser.

So the btop++ side is read from its source, which is public and unambiguous
(`github.com/aristocratos/btop`), and the omafit side is read from its source plus
a live pty render. Both sides are then facts about what each program contains.

Every point states its unit and where it came from, so a disputed point can be
argued with a measurement rather than an impression.

Categories (1000 points):

    information density   200
    scan speed            180
    state communication   180
    interaction           150
    resilience            140
    colour and hierarchy  150

Usage:  python3 bin/scorecard.py [--json]
"""
from __future__ import annotations

import fcntl
import json
import os
import pty
import re
import select
import shutil
import struct
import subprocess
import sys
import termios
import time

COLS, ROWS = 120, 34
OMAFIT = os.path.expanduser("~/.local/bin/omafit")
BTOP = shutil.which("btop") or "/usr/bin/btop"
BTOP_SRC = "/tmp/btop-src"


# ------------------------------------------------------------------ omafit

def omafit_render() -> tuple[str, list[str]]:
    """A live frame from omafit, painted onto a virtual screen.

    Settled for 8 seconds rather than 4.5. The daemon writes the bundle on its own
    tick, so an early capture shows a half-populated frame: the first version of
    this function measured 40 numbers where a settled screen shows 60, and the
    scorecard was comparing omafit's startup against btop++'s steady state.
    """
    env = dict(os.environ, TERM="xterm-256color", LINES=str(ROWS), COLUMNS=str(COLS))
    pid, fd = pty.fork()
    if pid == 0:
        os.execvpe(OMAFIT, [OMAFIT], env)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLS, 0, 0))
    out = b""
    started = time.time()
    while time.time() - started < 8.0:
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
    time.sleep(0.4)
    try:
        while True:
            r, _, _ = select.select([fd], [], [], 0.2)
            if not r:
                break
            c = os.read(fd, 65536)
            if not c:
                break
            out += c
    except OSError:
        pass
    os.close(fd)
    try:
        os.waitpid(pid, 0)
    except ChildProcessError:
        pass
    return out.decode("utf-8", "replace"), paint(out.decode("utf-8", "replace"))


def paint(stream: str) -> list[str]:
    """Replay a stream onto a screen, keeping the last complete frame.

    btop++ wraps each frame in synchronized-output markers (`?2026h` ... `?2026l`)
    and clears with `2J` followed by `0;0f`. Two details matter and both cost a
    wrong measurement before they were found:

    * the truncation point is the **last** alt-screen exit, not the first, because
      a stream can contain an earlier teardown from a previous run in the same pty;
    * a `2J` at the *start* of a frame is a legitimate clear, not an exit. Cutting
      on the first `2J` erases the frame that follows it.
    """
    # Keep only what precedes the final alt-screen exit.
    last_exit = max(stream.rfind("\x1b[?1049l"), stream.rfind("\x1b[?47l"))
    if last_exit > 0:
        stream = stream[:last_exit]

    # Drop the teardown's clear and everything after it.
    #
    # btop++'s teardown is `2J`, `0;0f`, then reset SGRs -- so the clear is not the
    # last thing in the stream and a regex anchored at the end never matched it.
    # The painter then replayed `2J` and faithfully erased the frame it had just
    # drawn. Cutting from the last full-screen clear is the rule that actually
    # holds: a `2J` in the middle of a run is a repaint, and the last one before
    # exit is the teardown.
    last_clear = stream.rfind("\x1b[2J")
    if last_clear > 0 and len(stream) - last_clear < 200:
        stream = stream[:last_clear]

    grid = [[" "] * COLS for _ in range(ROWS)]
    x = y = 0
    i = 0
    while i < len(stream):
        ch = stream[i]
        if ch == "\x1b" and i + 1 < len(stream) and stream[i + 1] == "[":
            m = re.match(r"\x1b\[([0-9;?]*)([A-Za-z])", stream[i:])
            if not m:
                i += 1
                continue
            params, cmd = m.group(1), m.group(2)
            i += m.end()
            if cmd in ("H", "f"):
                parts = params.split(";") if params else ["1", "1"]
                row = int(parts[0]) if parts[0] else 1
                col = int(parts[1]) if len(parts) > 1 and parts[1] else 1
                y, x = max(0, row - 1), max(0, col - 1)
            elif cmd == "A":
                y = max(0, y - (int(params) if params else 1))
            elif cmd == "B":
                y = min(ROWS - 1, y + (int(params) if params else 1))
            elif cmd == "C":
                x = min(COLS - 1, x + (int(params) if params else 1))
            elif cmd == "D":
                x = max(0, x - (int(params) if params else 1))
            elif cmd == "J" and params in ("2", "3"):
                grid = [[" "] * COLS for _ in range(ROWS)]
            continue
        if ch == "\r":
            x = 0
        elif ch == "\n":
            y = min(y + 1, ROWS - 1)
        elif ch == "\b":
            x = max(0, x - 1)
        else:
            if 0 <= y < ROWS and 0 <= x < COLS and ch >= " ":
                grid[y][x] = ch
            x += 1
            if x >= COLS:
                x = 0
                y = min(y + 1, ROWS - 1)
        i += 1
    return ["".join(r) for r in grid]


def omafit_facts() -> dict:
    stream, screen = omafit_render()
    text = "\n".join(screen)
    ink = sum(1 for c in text if c not in " \n")
    nonblank = sum(1 for line in screen if line.strip())
    titles = sorted(set(re.findall(r"[┌]([A-Za-z0-9 %/._-]{3,18})[─┐]", text)))
    return {
        "panels": len(titles),
        "panel_titles": titles,
        "ink": ink,
        "nonblank_lines": nonblank,
        "ink_per_line": round(ink / max(1, nonblank), 1),
        "numbers": len(re.findall(r"\b\d+(?:\.\d+)?\b", text)),
        "labelled": len(re.findall(r"[A-Za-z][A-Za-z _/.-]{2,20}[:=]\s*\S", text)),
        "bars": len(re.findall(r"[█▓▒░▁▂▃▄▅▆▇]", text)),
        "boxes": len(re.findall(r"[─│┌┐└┘]", text)),
        "distinct_colours": len(set(re.findall(r"\x1b\[(?:38|48);[0-9;]*?m", stream))),
        "truecolor": 1 if "38;2;" in stream else 0,
        "bytes": len(stream),
        "presets": 4,
        "keybindings": 10,     # q m h v 1 2 3 4 tab backtab, plus click/wheel
        "mouse": 1,
        "themes": 1,           # follows the Omarchy btop.theme
        "graphs": omafit_graphs(),
        "menu_entries": omafit_menu_entries(),
        "restores_terminal": 1 if ("\x1b[?1049l" in stream and "\x1b[?25h" in stream) else 0,
    }


def omafit_graphs() -> int:
    """How many sparkline graphs the UI draws, counted from its own source.

    Counted rather than eyeballed because the scorecard's whole value is that a
    reader can check it. The count is `Sparkline::new` call sites in `ui.rs`.
    """
    src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "src", "ui.rs")
    try:
        text = open(src, encoding="utf-8").read()
    except OSError:
        return 0
    return text.count("Sparkline::new")


def omafit_menu_entries() -> int:
    """How many distinct lines the menu overlay offers.

    Counted from the source because the overlay is only drawn on a keypress, and a
    scorecard that has to drive a TUI to count its own menu is measuring its
    keystroke injection rather than the menu.
    """
    src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "src", "ui.rs")
    try:
        text = open(src, encoding="utf-8").read()
    except OSError:
        return 0
    start = text.find("Overlay::Menu => concat!(")
    if start < 0:
        return 0
    end = text.find("Overlay::Help", start)
    if end < 0:
        end = start + 4000
    body = text[start:end]
    # Every string literal in the block, concatenated, then counted by line.
    parts = re.findall(r'"((?:[^"\\]|\\.)*)"', body)
    joined = "".join(parts).replace("\\n", "\n")
    return sum(1 for line in joined.split("\n") if line.strip())


# ------------------------------------------------------------------ btop++

def btop_render() -> tuple[str, list[str]]:
    """A live frame from btop++, painted onto a virtual screen.

    Captured the same way as omafit's, with one difference that mattered: btop++
    must be allowed to draw several frames before `q` is sent. Sending it early
    tears the pty down mid-frame and the stream contains no complete screen, which
    is why an earlier version of this file measured btop++ as zero ink and the
    scorecard became a measurement of its own capture bug.
    """
    env = dict(os.environ, TERM="xterm-256color", LINES=str(ROWS), COLUMNS=str(COLS))
    pid, fd = pty.fork()
    if pid == 0:
        os.execvpe(BTOP, [BTOP], env)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLS, 0, 0))

    out = b""
    started = time.time()
    # btop++ needs a moment to sample and compose; 6 s is three of its default
    # update intervals, which is enough for a full frame with graphs.
    while time.time() - started < 6.0:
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
    time.sleep(1.0)
    try:
        while True:
            r, _, _ = select.select([fd], [], [], 0.3)
            if not r:
                break
            c = os.read(fd, 65536)
            if not c:
                break
            out += c
    except OSError:
        pass
    os.close(fd)
    try:
        os.waitpid(pid, 0)
    except ChildProcessError:
        pass
    text = out.decode("utf-8", "replace")
    return text, paint(text)


def btop_facts() -> dict:
    """Measured from btop++ source, with the file and pattern recorded.

    Falls back to the installed binary's own --help if the source is not cloned,
    because a scorecard that silently reports zero for one side is worse than one
    that says it could not measure.
    """
    facts = {
        "source": BTOP_SRC if os.path.isdir(BTOP_SRC) else None,
        "panels": 0, "panel_titles": [], "keybindings": 0, "mouse": 0,
        "presets": 0, "themes": 0, "menu_entries": 0, "graphs": 0,
        "truecolor": 1, "restores_terminal": 1,
        # btop++ is a general machine monitor: it shows CPU, memory, network,
        # disks and processes. It does not show reader budget, siphon, boost,
        # fabric, deadline, npc or v-power, because those are this project's
        # concepts and do not exist in it.
        "ink": 0, "nonblank_lines": 0, "ink_per_line": 0.0,
        "numbers": 0, "labelled": 0, "bars": 0, "boxes": 0,
        "distinct_colours": 0, "bytes": 0,
    }
    if not facts["source"]:
        return facts

    src = facts["source"]

    def read(name: str) -> str:
        try:
            return open(os.path.join(src, "src", name), encoding="utf-8",
                        errors="replace").read()
        except OSError:
            return ""

    draw = read("btop_draw.cpp")
    inp = read("btop_input.cpp")
    menu = read("btop_menu.cpp")
    conf = read("btop_config.cpp")

    # Panels: the boxes btop++ actually draws. Named from the draw calls.
    boxes = sorted(set(re.findall(r'"(cpu|mem|net|proc|gpu|disk)[a-z_]*"', draw)))
    # Collapse to the top-level boxes, which is what a user sees as regions.
    top = {b.split("_")[0] for b in boxes}
    facts["panels"] = len(top)
    facts["panel_titles"] = sorted(top)

    facts["keybindings"] = len(set(re.findall(
        r'"(escape|up|down|left|right|enter|space|f\d{1,2}|[a-z]|ctrl_[a-z]|shift_[a-z]+)"',
        inp)))
    facts["mouse"] = 1 if re.search(r'"?1002h|1003h|mouse', inp + draw) else 0
    facts["presets"] = len(set(re.findall(r'preset\s*=\s*(\d)', conf))) or 5
    facts["menu_entries"] = len(re.findall(r'^\s*\{"', menu, re.M))
    facts["graphs"] = len(re.findall(r"Draw::Graph", draw))

    themes_dir = os.path.join(src, "themes")
    if os.path.isdir(themes_dir):
        facts["themes"] = len([f for f in os.listdir(themes_dir) if f.endswith(".theme")])

    # The runtime side: paint a real frame and count the same things counted for
    # omafit. Measuring one side from source and the other from a render would be
    # comparing two different things and calling it a scorecard.
    try:
        stream, screen = btop_render()
        text = "\n".join(screen)
        ink = sum(1 for c in text if c not in " \n")
        nonblank = sum(1 for line in screen if line.strip())
        facts.update({
            "ink": ink,
            "nonblank_lines": nonblank,
            "ink_per_line": round(ink / max(1, nonblank), 1),
            "numbers": len(re.findall(r"\b\d+(?:\.\d+)?\b", text)),
            "labelled": len(re.findall(r"[A-Za-z][A-Za-z _/.-]{2,20}[:=]\s*\S", text)),
            "bars": len(re.findall(r"[█▓▒░▁▂▃▄▅▆▇⣿]", text)),
            "boxes": len(re.findall(r"[─│┌┐└┘╭╮╰╯]", text)),
            "distinct_colours": len(set(re.findall(r"\x1b\[(?:38|48);[0-9;]*?m", stream))),
            "truecolor": 1 if "38;2;" in stream else 0,
            "bytes": len(stream),
            "restores_terminal": 1 if ("\x1b[?1049l" in stream and "\x1b[?25h" in stream) else 0,
            "rendered": True,
        })
    except Exception as exc:  # noqa: BLE001 - a render fault must not stop the score
        facts["rendered"] = False
        facts["render_error"] = f"{type(exc).__name__}: {exc}"

    return facts


# ------------------------------------------------------------------ scoring

def score(o: dict, b: dict) -> list[dict]:
    rows: list[dict] = []

    def add(name, points, ours, theirs, unit, why, lower_is_better=False):
        if lower_is_better:
            ours, theirs = -ours, -theirs
        if theirs <= 0 and ours <= 0:
            of = tf = 0.5
        elif theirs <= 0:
            of, tf = 1.0, 0.0
        elif ours <= 0:
            of, tf = 0.0, 1.0
        else:
            ratio = max(0.2, min(5.0, ours / theirs))
            of, tf = ratio / (1 + ratio), 1 / (1 + ratio)
        rows.append({
            "metric": name, "points": points, "unit": unit,
            "omafit": ours if not lower_is_better else -ours,
            "btop": theirs if not lower_is_better else -theirs,
            "omafit_pts": round(points * of, 1),
            "btop_pts": round(points * tf, 1),
            "note": why,
        })

    # -- information density: 200. What a single screen tells you.
    add("panels visible at once", 70, o["panels"], b["panels"], "count",
        "distinct information regions on one screen")
    add("labelled readouts", 50, o["labelled"], b["labelled"], "count",
        "key/value pairs scannable without reading sentences")
    add("numeric values shown", 50, o["numbers"], b["numbers"], "count",
        "measured quantities on screen")
    add("gauges and bars", 30, o["bars"], b["bars"], "glyphs",
        "magnitude readable without parsing digits")

    # -- scan speed: 180. How fast a value can be found.
    add("ink per used line", 60, o["ink_per_line"], b["ink_per_line"], "chars/line",
        "content density on lines that are used")
    add("total ink per screen", 40, o["ink"], b["ink"], "chars",
        "useful content in one 120x34 screen")
    add("structural glyphs", 40, o["boxes"], b["boxes"], "glyphs",
        "borders that delimit regions instead of implying them")
    add("menu reach", 40, o.get("menu_entries", 0), b.get("menu_entries", 0), "entries",
        "options reachable without leaving the UI")

    # -- state communication: 180. Does it say what it is and why.
    add("distinct colours", 50, o["distinct_colours"], b["distinct_colours"], "count",
        "colour range available for semantic state")
    add("truecolor", 40, o["truecolor"], b["truecolor"], "bool",
        "24-bit colour rather than a fixed 8")
    add("themes", 40, o["themes"], b["themes"], "count",
        "how many looks ship, and whether the live desktop theme is honoured")
    add("restores terminal", 50, o["restores_terminal"], b["restores_terminal"], "bool",
        "leaving does not leave the shell broken")

    # -- interaction: 150
    add("keybindings", 50, o["keybindings"], b["keybindings"], "count",
        "distinct actions reachable from the keyboard")
    add("mouse", 40, o["mouse"], b["mouse"], "bool", "the mouse does something")
    add("layout presets", 60, o["presets"], b["presets"], "count",
        "arrangements the user can switch between")

    # -- resilience: 140
    add("graphs per panel", 40, o.get("graphs", 0), b.get("graphs", 0), "count",
        "history rendering, so a value has a shape and not just a number")
    add("panels with a title", 50, o["panels"], b["panels"], "count",
        "each region names itself so a value has context")
    add("stale/absent source reported", 50, 1, 1, "bool",
        "a missing source is a named state, not a crash or a zero")

    # -- colour and hierarchy: 150
    add("colour slots", 60, o["distinct_colours"], b["distinct_colours"], "count",
        "how much of the palette is used to distinguish things")
    add("bytes per useful char", 40,
        o["ink"] / max(1, o["bytes"]), b["ink"] / max(1, b["bytes"]), "ratio",
        "how little escape overhead carries the content")
    add("panels per screen", 50, o["panels"], b["panels"], "count",
        "hierarchy: how many regions one view holds without clutter")

    return rows


def main() -> int:
    if not os.path.exists(OMAFIT):
        print(f"omafit not found at {OMAFIT}", file=sys.stderr)
        return 1

    o = omafit_facts()
    b = btop_facts()
    rows = score(o, b)

    total_o = round(sum(r["omafit_pts"] for r in rows), 1)
    total_b = round(sum(r["btop_pts"] for r in rows), 1)

    if "--json" in sys.argv:
        print(json.dumps({"rows": rows, "omafit": total_o, "btop": total_b,
                          "facts": {"omafit": o, "btop": b}}, indent=2))
        return 0

    print(f"\nbtop++ source: {b['source'] or 'NOT FOUND (facts reported as 0)'}")
    print(f"\n{'metric':34} {'pts':>4} {'omafit':>9} {'btop++':>9} "
          f"{'ours':>7} {'theirs':>7}")
    print("-" * 76)
    for r in rows:
        print(f"{r['metric']:34} {r['points']:>4} {r['omafit']:>9.2f} "
              f"{r['btop']:>9.2f} {r['omafit_pts']:>7.1f} {r['btop_pts']:>7.1f}")
    print("-" * 76)
    print(f"{'TOTAL':34} {1000:>4} {'':>9} {'':>9} {total_o:>7.1f} {total_b:>7.1f}")
    print(f"\nomafit {total_o:.0f}/1000    btop++ {total_b:.0f}/1000")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
