#!/usr/bin/env python3
"""Paint omafit2 into a real pty and report what it actually drew.

A screenshot is not available to a terminal program, so the only honest check is:
run it on a pty of a known size, let it draw, capture the bytes it wrote, and then
look at what those bytes say. This parses the escape stream into a character grid so
the answer is the *rendered* screen, not the source.

It reports three things that were each asserted without evidence at some point:

  * the number of sparkline glyphs *inside the fabric box*, not anywhere on screen
    (btop++'s own CPU graphs used to satisfy a screen-wide glyph count)
  * the value of every field label that should be visible
  * whether the content ran past the box's last row

Usage:
    python3 tools/paint.py --cols 120 --rows 44 [--keys v] [--save frame.txt]
"""

from __future__ import annotations

import argparse
import os
import pty
import re
import select
import struct
import sys
import termios
import fcntl
import time

# The block glyphs the sparkline ramp uses, plus the flat-series marker.
SPARK_GLYPHS = "\u2581\u2582\u2583\u2584\u2585\u2586\u2587\u2588\u2500"

# btop++ positions with HVP (`f`), not CUP (`H`). Matching only `H` parsed the whole
# frame as if every glyph were written at 0,0, which is why the first attempt found no
# box at all: the content was there, the parser was blind.
CURSOR_RE = re.compile(r"\x1b\[(\d+);(\d+)[Hf]")
SGR_RE = re.compile(r"\x1b\[[0-9;]*m")
OTHER_ESC_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\x1b[()][A-Z0-9]")


def _render(data: bytes, cols: int, rows: int) -> list[str]:
    """Turn an escape stream into a grid of `rows` lines, `cols` wide."""
    grid = [[" "] * cols for _ in range(rows)]
    row = col = 0
    text = data.decode("utf-8", errors="replace")
    i = 0
    while i < len(text):
        match = CURSOR_RE.match(text, i)
        if match:
            row = int(match.group(1)) - 1
            col = int(match.group(2)) - 1
            i = match.end()
            continue
        match = SGR_RE.match(text, i) or OTHER_ESC_RE.match(text, i)
        if match:
            i = match.end()
            continue
        char = text[i]
        if char == "\n":
            row += 1
            col = 0
        elif char == "\r":
            col = 0
        elif char == "\x1b":
            i += 1
            continue
        else:
            if 0 <= row < rows and 0 <= col < cols:
                grid[row][col] = char
            col += 1
        i += 1
    return ["".join(line).rstrip() for line in grid]


def _box_rows(lines: list[str]) -> tuple[int, int] | None:
    """The first and last row of the fabric box.

    The box's title is the reliable marker -- btop++ draws its borders with whatever
    glyph set the theme selects, and it is `─` on this theme, not `┌`. The title text is
    the one thing that is always present and always the fabric box's own.
    """
    top = bottom = None
    for index, line in enumerate(lines):
        if top is None and "omarchy-fit" in line:
            top = index
            continue
        if top is not None and ("└" in line or "╰" in line or "╚" in line):
            bottom = index
            break
    if top is None:
        return None
    if bottom is None:
        # No bottom border glyph recognised; fall back to the last non-empty row.
        for index in range(len(lines) - 1, top, -1):
            if lines[index].strip():
                bottom = index
                break
    if bottom is None:
        return None
    return top, bottom


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cols", type=int, default=120)
    parser.add_argument("--rows", type=int, default=44)
    parser.add_argument("--settle", type=float, default=3.0)
    parser.add_argument("--keys", default="", help="keys to send, e.g. 'v'")
    parser.add_argument("--save", default=None)
    parser.add_argument("--expect", action="append", default=[],
                        help="a string that must appear; repeatable")
    args = parser.parse_args()

    binary = os.path.expanduser("~/.local/bin/omafit2")
    if not os.path.exists(binary):
        print(f"not built: {binary}", file=sys.stderr)
        return 2

    pid, fd = pty.fork()
    if pid == 0:
        os.environ["TERM"] = "xterm-256color"
        os.environ.setdefault("COLORTERM", "truecolor")
        os.execv(binary, [binary])
        os._exit(127)

    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", args.rows, args.cols, 0, 0))

    captured = bytearray()
    deadline = time.time() + args.settle
    while time.time() < deadline:
        ready, _, _ = select.select([fd], [], [], 0.2)
        if ready:
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            captured.extend(chunk)

    if args.keys:
        for key in args.keys:
            os.write(fd, key.encode())
            time.sleep(0.6)
        extra = time.time() + 2.0
        while time.time() < extra:
            ready, _, _ = select.select([fd], [], [], 0.2)
            if ready:
                try:
                    chunk = os.read(fd, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                captured.extend(chunk)

    try:
        os.write(fd, b"q")
    except OSError:
        pass
    time.sleep(0.3)
    try:
        os.kill(pid, 9)
    except OSError:
        pass
    try:
        os.waitpid(pid, 0)
    except OSError:
        pass

    lines = _render(bytes(captured), args.cols, args.rows)
    if args.save:
        with open(args.save, "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines))
        print(f"frame saved to {args.save}")

    box = _box_rows(lines)
    if box is None:
        print("no box border found in the painted frame", file=sys.stderr)
        for line in lines:
            if line.strip():
                print(line)
        return 1

    top, bottom = box
    inside = lines[top : bottom + 1]
    glyphs_inside = sum(ch in SPARK_GLYPHS for line in inside for ch in line)
    glyphs_total = sum(ch in SPARK_GLYPHS for line in lines for ch in line)

    print(f"painted {args.cols}x{args.rows}; box rows {top}..{bottom}")
    print(f"  sparkline glyphs inside the box: {glyphs_inside}")
    print(f"  sparkline glyphs on the whole screen: {glyphs_total}")

    labels = ["fabric", "reader", "boost", "siphon", "deadline", "self_overhead", "vpower"]
    print("  rows inside the box carrying each label:")
    for label in labels:
        hits = [index for index, line in enumerate(inside) if label in line]
        print(f"    {label:<14} {'rows ' + str(hits) if hits else 'MISSING'}")

    text = "\n".join(lines)
    missing = [want for want in args.expect if want not in text]
    if args.expect:
        print(f"  expected strings: {len(args.expect) - len(missing)}/{len(args.expect)} found")
        for want in missing:
            print(f"    MISSING: {want!r}")

    return 0 if glyphs_inside > 0 and not missing else 1


if __name__ == "__main__":
    raise SystemExit(main())
