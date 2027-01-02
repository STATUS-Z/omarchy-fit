#!/usr/bin/env python3
"""Profile the reader's own hot loop against a synthetic trace, offline.

The live daemon cannot be profiled in place without stopping it, and stopping it
means the bundle goes stale and the bar goes red for the wrong reason. This replays
the same parse-and-dispatch path the reader uses over a trace file, so the profile
is of the real code with no daemon running.

Usage:  python3 tools/profile_reader.py [--lines N]
"""
from __future__ import annotations

import argparse
import cProfile
import io
import pstats
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import trfeed  # noqa: E402


def synth(count: int) -> list[str]:
    """Trace-shaped lines: a mix of sched_switch and sys_enter, as a real feed is."""
    out = []
    for i in range(count):
        pid = 1000 + (i % 50)
        if i % 3 == 0:
            out.append(
                f"  foot-{pid}    [00{i % 8}] d..2. 12345.{i:06d}: sys_enter: NR {i % 300} (1, 2, 3)"
            )
        else:
            nxt = 1000 + ((i + 7) % 50)
            out.append(
                f"  foot-{pid}    [00{i % 8}] d..2. 12345.{i:06d}: sched_switch: "
                f"prev_comm=foot prev_pid={pid} prev_prio=120 prev_state=S ==> "
                f"next_comm=node next_pid={nxt} next_prio=120"
            )
    return out


def parse_line(line: str):
    """The exact parse the reader performs, extracted so it can be timed alone."""
    colon = line.find(": ")
    if colon < 0:
        return None
    after = line[colon + 2:]
    event_end = after.find(": ")
    if event_end < 0:
        return None
    event = after[:event_end]
    if event != "sched_switch" and event != "sys_enter":
        return None
    rest = after[event_end + 2:]
    ts_start = line.rfind(" ", 0, colon)
    ts_field = line[ts_start + 1:colon].rstrip(":")
    if event == "sched_switch":
        return ("switch", trfeed._find_pid(rest, "prev_pid="),
                trfeed._find_pid(rest, "next_pid="), ts_field)
    return ("syscall", trfeed._find_int(rest, "NR "), ts_field)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--lines", type=int, default=6000,
                    help="events to replay; 6000 is one 2s window on this host")
    args = ap.parse_args()

    lines = synth(args.lines)

    # 1. Parse alone.
    t = time.perf_counter()
    parsed = [parse_line(line) for line in lines]
    parse_s = time.perf_counter() - t

    # 2. Dispatch alone, through the real graph.
    import cgraph
    graph = cgraph.Coupling(k=4)
    t = time.perf_counter()
    for item in parsed:
        if item and item[0] == "switch" and item[1] and item[2]:
            graph.switch(item[1], item[2])
    dispatch_s = time.perf_counter() - t

    # 3. Both together, profiled.
    prof = cProfile.Profile()
    prof.enable()
    graph2 = cgraph.Coupling(k=4)
    for line in lines:
        item = parse_line(line)
        if item and item[0] == "switch" and item[1] and item[2]:
            graph2.switch(item[1], item[2])
    prof.disable()

    total_s = parse_s + dispatch_s
    print(f"lines            {len(lines)}")
    print(f"parse alone      {parse_s * 1000:7.1f} ms  ({parse_s / len(lines) * 1e6:.2f} us/line)")
    print(f"dispatch alone   {dispatch_s * 1000:7.1f} ms  ({dispatch_s / max(len(lines), 1) * 1e6:.2f} us/line)")
    print(f"sum              {total_s * 1000:7.1f} ms")
    print(f"budget           {100.0:7.1f} ms")
    print(f"verdict          {'INSIDE' if total_s * 1000 <= 100 else 'OVER'} by {total_s * 1000 - 100:+.1f} ms")
    print()

    stream = io.StringIO()
    stats = pstats.Stats(prof, stream=stream).sort_stats("cumulative")
    stats.print_stats(14)
    print(stream.getvalue())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
