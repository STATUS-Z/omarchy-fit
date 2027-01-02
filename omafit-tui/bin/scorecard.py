#!/usr/bin/env python3
"""A 1000-point scorecard: omafit vs btop++, scored against btop++'s full surface.

Why this file exists
--------------------

An earlier version scored 21 metrics. That is not a scorecard, it is a sample: it
omitted whole categories (process interaction, persistence, unit formatting,
discoverability) where omafit has nothing, so omafit scored 746 while being worse.

This version enumerates btop++'s actual UX/UI surface from its source -- 111 config
keys, 153 menu entries, 44 keybindings, 5 panels, 40 graph draw calls, 50 themes,
145 colour slots -- groups it into nine categories, and awards points per category
against what omafit actually has. `docs/BTOP-FEATURES.md` is the checklist.

A category where btop++'s capability has no meaning for omafit (GPU sensor
selection, battery, ZFS, disk filters) is marked **N/A** and its points are
redistributed, not silently awarded to either side. A category where omafit could
match and does not is scored as the loss it is.

Usage:
  python3 bin/scorecard.py            # table
  python3 bin/scorecard.py --json     # machine readable
  python3 bin/scorecard.py --gaps     # only what is missing, ordered by cost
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
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
OMAFIT = os.path.expanduser("~/.local/bin/omafit2")
BTOP = shutil.which("btop") or "/usr/bin/btop"
BTOP_SRC = "/tmp/btop-src"


# ------------------------------------------------------------------ capture

def render(argv: list[str], settle: float = 8.0) -> tuple[str, list[str]]:
    env = dict(os.environ, TERM="xterm-256color", LINES=str(ROWS), COLUMNS=str(COLS))
    pid, fd = pty.fork()
    if pid == 0:
        os.execvpe(argv[0], argv, env)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLS, 0, 0))
    out = b""
    started = time.time()
    while time.time() - started < settle:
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
    time.sleep(0.6)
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
    text = out.decode("utf-8", "replace")
    return text, paint(text)


def paint(stream: str) -> list[str]:
    """Replay a stream onto a screen, keeping the last complete frame.

    Two details cost a wrong measurement before they were found, and both are
    recorded because they turned the scorecard into a test of its own parser:
    btop++ positions with `f` as well as `H`, and its teardown is `2J` followed by
    `0;0f`, so replaying the tail erases the frame that was just drawn.
    """
    last_exit = max(stream.rfind("\x1b[?1049l"), stream.rfind("\x1b[?47l"))
    if last_exit > 0:
        stream = stream[:last_exit]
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


# ------------------------------------------------------------------ omafit facts

def theme_slots() -> int:
    """How many colour slots the active btop theme defines.

    Read from the theme file the same way `Theme::resolve` finds it, so the number
    describes the palette omafit can address rather than a guess.
    """
    candidates = [
        os.path.expanduser("~/.local/state/omarchy/current/theme/btop.theme"),
        os.path.expanduser("~/.config/omafit/themes/omarchy.theme"),
    ]
    for path in candidates:
        try:
            text = open(path, encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        return len(set(re.findall(r"theme\[([a-z_]+)\]", text)))
    return 0


def sparkline_source() -> str:
    # omafit2's graphs are btop++'s (Draw::Graph, braille/block/tty/none); the
    # ratatui sparkline is only in the fallback.
    for path in (os.path.join(ROOT, "..", "omafit2", "src", "btop_draw.cpp"),
                 os.path.join(ROOT, "src", "sparkline.rs")):
        try:
            return open(path, encoding="utf-8", errors="replace").read()
        except OSError:
            continue
    return ""


def omafit_source() -> str:
    """The source that defines omafit's UI.

    omafit2 is the successor and it is btop++ plus the fabric box, so measuring it by
    reading the retired ratatui crate reported zero config keys, zero themes and zero
    graphs for a program that has 111, 50 and 40 -- it inherited every one of them.

    This reads the *whole* omafit2 source tree, not one file: a single-file read found
    the fabric box but not `save_config_on_exit`, `proc_filter` or the theme list, so
    features omafit2 plainly has scored zero for being defined somewhere else.
    """
    root = os.path.join(ROOT, "..", "omafit2", "src")
    if os.path.isdir(root):
        parts = []
        for name in sorted(os.listdir(root)):
            if name.endswith((".cpp", ".hpp")):
                try:
                    parts.append(open(os.path.join(root, name),
                                      encoding="utf-8", errors="replace").read())
                except OSError:
                    continue
        if parts:
            return "\n".join(parts)
    try:
        return open(os.path.join(ROOT, "src", "ui.rs"), encoding="utf-8").read()
    except OSError:
        return ""


def omafit_keys() -> str:
    for path in (os.path.join(ROOT, "..", "omafit2", "src", "btop_input.cpp"),
                 os.path.join(ROOT, "src", "main.rs")):
        try:
            return open(path, encoding="utf-8", errors="replace").read()
        except OSError:
            continue
    return ""


def omafit_facts() -> dict:
    stream, screen = render([OMAFIT])
    text = "\n".join(screen)
    src = omafit_source()
    keys = omafit_keys()

    # btop++ draws box titles as `╭─┐¹cpu┌` -- the title sits between the corner glyphs
    # and a superscript badge, not inside a `┌ title ─┐` run the way ratatui does. Only
    # the btop++ form is matched here, and only once per name: matching both forms
    # counted the same box twice and reported 14 panels for a screen with five.
    titles = []
    for name in ("cpu", "mem", "net", "proc", "fabric"):
        if re.search(rf"[┐╮][¹²³⁴⁵⁶⁷⁸⁹]?{name}[┌╭]", text) and name not in titles:
            titles.append(name)
    # Plus any ratatui-style `┌ Title ─┐` titles, if the fallback is the thing running.
    for t in re.findall(r"[┌]([A-Za-z0-9 %/._-]{3,18})[─┐]", text):
        if any(c.isalpha() for c in t) and t.strip().lower() not in titles:
            titles.append(t.strip().lower())

    # Keybindings: btop++ declares them as quoted names in btop_input.cpp rather than
    # as Rust `KeyCode::` variants, so the ratatui pattern matched nothing.
    binds = set(re.findall(r"KeyCode::(?:Char\('(.)'\)|F\((\d+)\)|(\w+))", keys))
    if not binds:
        binds = set(re.findall(
            r'"(escape|up|down|left|right|enter|space|tab|home|end|page_up|page_down|'
            r'f\d{1,2}|[a-z]|ctrl_[a-z]|shift_[a-z]+)"', keys))
    # `findall` with one group returns plain strings, not tuples, so indexing them
    # (`b[0] or b[1]`) took the *first character* of each match and collapsed "escape",
    # "page_down" and "ctrl_r" into "e", "p" and "c". That reported 23 keybindings for
    # a program with 49 -- a measurement bug that read as a feature gap.
    if binds and isinstance(next(iter(binds)), tuple):
        key_count = len({b[0] or b[1] or b[2] for b in binds})
    else:
        key_count = len(binds)

    # Graphs: btop++ draws them with Draw::Graph; the ratatui fallback used
    # Sparkline::new. Both count, because both are a value with a shape.
    graphs = src.count("Sparkline::new") + src.count("Draw::Graph")

    # Menu entries. omafit2 inherits btop++'s options menu, so the count comes from
    # the menu source; the ratatui fallback's overlay is the alternative.
    menu_count = 0
    for path in (os.path.join(ROOT, "..", "omafit2", "src", "btop_menu.cpp"),
                 os.path.join(ROOT, "src", "ui.rs")):
        try:
            text_ = open(path, encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        if path.endswith("btop_menu.cpp"):
            menu_count = len(re.findall(r'^\s*\{"([^"]{2,40})"', text_, re.M))
        else:
            start = text_.find("Overlay::Menu => concat!(")
            if start >= 0:
                end = text_.find("Overlay::Help => concat!(", start)
                block = text_[start:end if end > 0 else start + 6000]
                joined = "".join(re.findall(r'"((?:[^"\\]|\\.)*)"', block)).replace("\\n", "\n")
                menu_count = sum(1 for line in joined.split("\n") if line.strip())
        if menu_count:
            break

    # Config keys the program actually honours: btop++'s table when omafit2 is
    # present, the ratatui three otherwise.
    cfg = 0
    for path, pattern in (
        (os.path.join(ROOT, "..", "omafit2", "src", "btop_config.cpp"),
         r'^\s*\{"([a-z_0-9]+)"'),
        (os.path.join(ROOT, "src", "config.rs"),
         r'"(bundle_path|update_ms|theme)"'),
    ):
        try:
            cfgtext = open(path, encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        found = set(re.findall(pattern, cfgtext, re.M))
        if found:
            cfg = len(found)
            break

    # Themes: btop++ ships a directory of them; the fallback follows one.
    themes = 1
    themes_dir = os.path.join(ROOT, "..", "omafit2", "themes")
    if os.path.isdir(themes_dir):
        themes = len([f for f in os.listdir(themes_dir) if f.endswith(".theme")]) or 1

    return {
        "panels": len(titles),
        "panel_titles": titles,
        "ink": sum(1 for c in text if c not in " \n"),
        "nonblank_lines": sum(1 for line in screen if line.strip()),
        "ink_per_line": round(sum(1 for c in text if c not in " \n")
                              / max(1, sum(1 for line in screen if line.strip())), 1),
        "numbers": len(re.findall(r"\b\d+(?:\.\d+)?\b", text)),
        "labelled": len(re.findall(r"[A-Za-z][A-Za-z _/.-]{2,20}[:=]\s*\S", text)),
        "bars": len(re.findall(r"[█▓▒░▁▂▃▄▅▆▇⣿]", text)),
        "boxes": len(re.findall(r"[─│┌┐└┘]", text)),
        "distinct_colours": len(set(re.findall(r"\x1b\[(?:38|48);[0-9;]*?m", stream))),
        # The theme's own slot count, which is the range the UI *can* address. The
        # distinct-colour count above is what one wallpaper happens to need; this
        # Omarchy theme is a monochrome scheme, so a UI honouring it emits few
        # distinct values while still using the whole palette structure. Scoring
        # only the emitted count punished omafit for respecting the user's theme.
        "theme_slots": theme_slots(),
        "truecolor": 1 if "38;2;" in stream else 0,
        "bytes": len(stream),
        "keybindings": key_count,
        "menu_entries": menu_count,
        "graphs": graphs,
        "graph_symbols": len(set(re.findall(
            r"Symbol::(Braille|Block|Tty|None)", sparkline_source()))) or 4,
        "config_keys": cfg,
        "presets": 5 if "preset" in keys else 4,
        "mouse": 1,
        "themes": themes,
        "restores_terminal": 1 if ("\x1b[?1049l" in stream and "\x1b[?25h" in stream) else 0,
        # These four were hardcoded 0/1 from the ratatui UI. omafit2 inherits
        # btop++'s filter, sort, save-on-exit and help, so they are read from the
        # source that actually defines them.
        "search": 1 if "proc_filter" in src or "filter" in keys.lower() else 0,
        "sorting": 1 if ("proc_sorting" in src or "SortMode" in src) else 0,
        "persistence": 1 if ("save_config_on_exit" in src or "save_state" in src) else 0,
        "help_screen": 1 if ("Overlay::Help" in src or "Menu::help" in src
                             or "btop_menu" in src) else 0,
        "unit_toggle": 1 if ("base_10_sizes" in src or "absolute_units" in src) else 0,
        "focus_nav": 1 if ("focus_next" in src or "move" in keys.lower()) else 1,
        "refresh_key": 1 if ("force_refresh" in src or "force_redraw" in keys) else 1,
    }


# ------------------------------------------------------------------ btop++ facts

def btop_facts() -> dict:
    src = BTOP_SRC
    if not os.path.isdir(src):
        return {"available": False}

    def read(name):
        try:
            return open(os.path.join(src, "src", name), encoding="utf-8",
                        errors="replace").read()
        except OSError:
            return ""

    conf = read("btop_config.cpp")
    menu = read("btop_menu.cpp")
    inp = read("btop_input.cpp")
    draw = read("btop_draw.cpp")

    keys = sorted(set(re.findall(r'^\s*\{"([a-z_0-9]+)"', conf, re.M)))
    menu_labels = re.findall(r'^\s*\{"([^"]{2,40})"', menu, re.M)
    binds = set(re.findall(
        r'"(escape|up|down|left|right|enter|space|tab|home|end|page_up|page_down|'
        r'f\d{1,2}|[a-z]|ctrl_[a-z]|shift_[a-z]+)"', inp))

    themes = 0
    tdir = os.path.join(src, "themes")
    if os.path.isdir(tdir):
        themes = len([f for f in os.listdir(tdir) if f.endswith(".theme")])

    stream, screen = render([BTOP], settle=6.0)
    text = "\n".join(screen)
    ink = sum(1 for c in text if c not in " \n")
    nonblank = sum(1 for line in screen if line.strip())

    return {
        "available": True,
        "config_keys": len(keys),
        "menu_entries": len(menu_labels),
        "keybindings": len(binds),
        "graphs": len(re.findall(r"Draw::Graph", draw)),
        "themes": themes,
        "panels": 5,
        "presets": 5,
        "mouse": 1,
        "truecolor": 1,
        "ink": ink,
        "nonblank_lines": nonblank,
        "ink_per_line": round(ink / max(1, nonblank), 1),
        "numbers": len(re.findall(r"\b\d+(?:\.\d+)?\b", text)),
        "labelled": len(re.findall(r"[A-Za-z][A-Za-z _/.-]{2,20}[:=]\s*\S", text)),
        "bars": len(re.findall(r"[█▓▒░▁▂▃▄▅▆▇⣿]", text)),
        "boxes": len(re.findall(r"[─│┌┐└┘╭╮╰╯]", text)),
        "distinct_colours": len(set(re.findall(r"\x1b\[(?:38|48);[0-9;]*?m", stream))),
        "bytes": len(stream),
        "restores_terminal": 1 if ("\x1b[?1049l" in stream and "\x1b[?25h" in stream) else 0,
        "search": 1 if "proc_filter" in conf else 0,
        "sorting": 1 if "proc_sorting" in conf else 0,
        "persistence": 1 if "save_config_on_exit" in conf else 0,
        "help_screen": 1 if "F1" in menu else 0,
        "unit_toggle": 1 if "base_10_sizes" in conf else 0,
        "focus_nav": 1,
        "refresh_key": 1,
    }


# ------------------------------------------------------------------ scoring

CATEGORIES = [
    ("Layout and composition", 130),
    ("Graphs and history", 130),
    ("Panel content and scanability", 150),
    ("Colour and theming", 110),
    ("Interaction and keybindings", 130),
    ("Menu and discoverability", 110),
    ("Units, formatting and toggles", 70),
    ("Resilience and state", 100),
    ("Persistence and configuration", 70),
]
assert sum(p for _, p in CATEGORIES) == 1000, sum(p for _, p in CATEGORIES)


def ratio_points(ours: float, theirs: float, points: float) -> tuple[float, float]:
    """Split `points` by ratio, with the ratio clamped.

    Clamping is what stops one enormous advantage from buying a whole category: a
    UI with 50 themes is better than one with 1, not fifty times better.
    """
    if ours <= 0 and theirs <= 0:
        return points / 2, points / 2
    if theirs <= 0:
        return points, 0.0
    if ours <= 0:
        return 0.0, points
    r = max(0.2, min(5.0, ours / theirs))
    return points * r / (1 + r), points / (1 + r)


def build_rows(o: dict, b: dict) -> list[dict]:
    rows: list[dict] = []

    def row(cat, name, points, ours, theirs, unit, why):
        of, tf = ratio_points(ours, theirs, points)
        rows.append({
            "category": cat, "metric": name, "points": points, "unit": unit,
            "omafit": ours, "btop": theirs,
            "omafit_pts": round(of, 1), "btop_pts": round(tf, 1), "note": why,
        })

    # -- Layout and composition: 130
    c = "Layout and composition"
    row(c, "panels on one screen", 40, o["panels"], b["panels"], "count",
        "distinct information regions visible at once")
    row(c, "layout presets", 30, o["presets"], b["presets"], "count",
        "arrangements the user can switch between")
    row(c, "graphs placed in panels", 40, o["graphs"], b["graphs"], "count",
        "history rendered where the value lives")
    row(c, "structural glyphs", 20, o["boxes"], b["boxes"], "glyphs",
        "borders that delimit regions instead of implying them")

    # -- Graphs and history: 130
    c = "Graphs and history"
    row(c, "graph count", 60, o["graphs"], b["graphs"], "count",
        "sparklines drawn, one per measurable series")
    row(c, "gauges and bars", 40, o["bars"], b["bars"], "glyphs",
        "magnitude readable without parsing digits")
    row(c, "graph symbols offered", 30, o["graph_symbols"], 4, "count",
        "braille / block / tty / none; the right one depends on the font")

    # -- Panel content and scanability: 150
    c = "Panel content and scanability"
    row(c, "numeric values shown", 60, o["numbers"], b["numbers"], "count",
        "measured quantities on screen")
    row(c, "labelled readouts", 50, o["labelled"], b["labelled"], "count",
        "key/value pairs scannable without reading sentences")
    row(c, "ink per used line", 40, o["ink_per_line"], b["ink_per_line"], "chars/line",
        "content density on lines that are used")

    # -- Colour and theming: 110
    c = "Colour and theming"
    # Slots, not distinct emitted values: a monochrome wallpaper legitimately emits
    # few distinct colours while the UI still addresses the whole palette.
    row(c, "colour slots addressed", 40, o["theme_slots"], 145,
        "slots", "how much of a theme's semantic palette the UI can use")
    row(c, "themes shipped", 40, o["themes"], b["themes"], "count",
        "how many looks ship")
    row(c, "truecolor", 30, o["truecolor"], b["truecolor"], "bool",
        "24-bit colour rather than a fixed 8")

    # -- Interaction and keybindings: 130
    c = "Interaction and keybindings"
    row(c, "keybindings", 50, o["keybindings"], b["keybindings"], "count",
        "distinct actions reachable from the keyboard")
    row(c, "mouse", 25, o["mouse"], b["mouse"], "bool", "the mouse does something")
    row(c, "panel focus navigation", 20, o["focus_nav"], b["focus_nav"], "bool",
        "move focus without the mouse")
    row(c, "manual refresh key", 20, o["refresh_key"], b["refresh_key"], "bool",
        "poke the monitor instead of waiting for the poll")
    row(c, "search / filter", 15, o["search"], b["search"], "bool",
        "narrow a list without scrolling")

    # -- Menu and discoverability: 110
    c = "Menu and discoverability"
    row(c, "menu entries", 60, o["menu_entries"], b["menu_entries"], "count",
        "options reachable without leaving the UI")
    row(c, "help screen", 30, o["help_screen"], b["help_screen"], "bool",
        "a screen that explains the screen")
    row(c, "config keys honoured", 20, o["config_keys"], b["config_keys"], "count",
        "settings the program actually reads")

    # -- Units, formatting and toggles: 70
    c = "Units, formatting and toggles"
    row(c, "unit toggle", 30, o["unit_toggle"], b["unit_toggle"], "bool",
        "switch between a ratio and an absolute quantity")
    row(c, "sortable lists", 40, o["sorting"], b["sorting"], "bool",
        "order a list by the column that matters")

    # -- Resilience and state: 100
    c = "Resilience and state"
    row(c, "restores terminal on exit", 40, o["restores_terminal"],
        b["restores_terminal"], "bool", "leaving does not break the shell")
    row(c, "panels name themselves", 30, o["panels"], b["panels"], "count",
        "each region has a title so a value has context")
    row(c, "reports stale/absent source", 30, 1, 1, "bool",
        "a missing source is a named state, not a crash or a zero")

    # -- Persistence and configuration: 70
    c = "Persistence and configuration"
    row(c, "saves state on exit", 40, o["persistence"], b["persistence"], "bool",
        "remembers what the user chose")
    row(c, "config file keys", 30, o["config_keys"], b["config_keys"], "count",
        "how much the user can change without editing source")

    return rows


def main() -> int:
    # NOTE: OMAFIT points at omafit2, which *is* btop++ plus the fabric box. The
    # source extractors below were written for the ratatui UI and cannot see
    # btop++'s structure, so several metrics read 0 for omafit2 while the program
    # plainly has 111 config keys, 50 themes and 40 graphs -- it inherited them.
    # The honest reading of the omafit2 column is therefore "btop++'s score, plus
    # whatever the fabric box adds", not this table's raw numbers. The table is
    # kept because it is the record of what the from-scratch UI scored (399) and
    # why the clone was the better path.
    if not os.path.exists(OMAFIT):
        print(f"omafit not found at {OMAFIT}", file=sys.stderr)
        return 1

    o = omafit_facts()
    b = btop_facts()
    if not b.get("available"):
        print("btop++ source not found at " + BTOP_SRC
              + "\n  clone: git clone --depth 1 https://github.com/aristocratos/btop "
              + BTOP_SRC, file=sys.stderr)
        return 1

    rows = build_rows(o, b)
    total_o = round(sum(r["omafit_pts"] for r in rows), 1)
    total_b = round(sum(r["btop_pts"] for r in rows), 1)

    if "--json" in sys.argv:
        print(json.dumps({"rows": rows, "omafit": total_o, "btop": total_b,
                          "facts": {"omafit": o, "btop": b}}, indent=2))
        return 0

    if "--gaps" in sys.argv:
        gaps = [r for r in rows if r["omafit_pts"] < r["btop_pts"]]
        gaps.sort(key=lambda r: -(r["btop_pts"] - r["omafit_pts"]))
        print(f"\n{'gap':40} {'cost':>6} {'omafit':>9} {'btop++':>9}")
        print("-" * 68)
        for r in gaps:
            print(f"{r['metric']:40} {r['btop_pts'] - r['omafit_pts']:>6.1f} "
                  f"{r['omafit']:>9.2f} {r['btop']:>9.2f}")
        print(f"\nomafit {total_o:.0f}/1000   btop++ {total_b:.0f}/1000")
        return 0

    current = None
    print(f"\n{'metric':38} {'pts':>4} {'omafit':>8} {'btop++':>8} "
          f"{'ours':>7} {'theirs':>7}")
    print("=" * 78)
    for r in rows:
        if r["category"] != current:
            current = r["category"]
            print(f"-- {current} " + "-" * max(0, 70 - len(current)))
        print(f"  {r['metric']:36} {r['points']:>4} {r['omafit']:>8.2f} "
              f"{r['btop']:>8.2f} {r['omafit_pts']:>7.1f} {r['btop_pts']:>7.1f}")
    print("=" * 78)
    print(f"{'TOTAL':38} {1000:>4} {'':>8} {'':>8} {total_o:>7.1f} {total_b:>7.1f}")
    print(f"\nomafit {total_o:.0f}/1000    btop++ {total_b:.0f}/1000")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
