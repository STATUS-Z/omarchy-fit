"""Sparse inter-process tracking.

The kernel already tells us who ran after whom.  What does not scale is keeping
every pair.  Each process keeps at most K_NEIGHBOURS partners, evicting the
least coupled one when a new partner arrives, so memory is O(K * n) and the
update is O(K) per switch instead of O(n) or O(n^2).
"""

from __future__ import annotations

import config

# Kernel-thread names, by prefix. A kernel thread has no `/proc/<pid>/exe` and no
# workload identity, so it cannot be a coupling partner in any meaningful sense.
_KERNEL_PREFIXES = (
    "kworker", "rcu_", "ksoftirq", "migration", "kcompactd", "kswapd",
    "kthreadd", "kdevtmpfs", "kblockd", "kdmflush", "kdm", "scsi_", "irq/",
    "jbd2", "ext4-", "btrfs-", "xfsaild", "kauditd", "khungtaskd",
    "ksmd", "kintegrityd", "kpsmoused", "watchdog/", "cpuhp/",
)


def _is_kernel_thread(pid: int) -> bool:
    """Whether `pid` is a kernel thread.

    Read from `comm` rather than from `stat`'s kernel-thread flag because `comm` is
    what the trace line carries, and the two can be checked against each other
    without parsing a 50-field line on every context switch.

    A pid that cannot be read is treated as *not* a kernel thread: the trace can
    name a task that exited microseconds earlier, and dropping real work because it
    raced an exit would be worse than recording one stale edge.
    """
    try:
        with open(f"/proc/{pid}/comm", encoding="utf-8") as handle:
            name = handle.read().strip()
    except OSError:
        return False
    return name.startswith(_KERNEL_PREFIXES)


class Coupling:
    def __init__(self, k=config.K_NEIGHBOURS):
        self.k = k
        self.edges = {}
        self.switches = 0

    def switch(self, prev, nxt):
        """Record one context switch as a coupling edge.

        Kernel threads are skipped. A `sched_switch` pairs *any* two tasks, so a
        btrfs kworker that happens to wake the focused process becomes an "edge",
        then a tracked partner, then an entry in the trace filter — where it
        generates more events about filesystem work that has nothing to do with the
        workload being classified. Measured on this host: two of the five filtered
        pids were `rcu_preempt` and a `btrfs-endio` kworker.

        Coupling is a claim about *work*, and a kernel thread has no workload
        identity to couple. Excluding them keeps the graph about processes.
        """
        if prev <= 0 or nxt <= 0 or prev == nxt:
            return
        if _is_kernel_thread(prev) or _is_kernel_thread(nxt):
            return
        self.switches += 1
        self._bump(prev, nxt)
        self._bump(nxt, prev)

    def _bump(self, a, b):
        row = self.edges.get(a)
        if row is None:
            row = self.edges[a] = {}
        row[b] = row.get(b, 0) + 1
        if len(row) > self.k:
            weakest = min(row, key=row.get)
            del row[weakest]

    def partners(self, pid):
        row = self.edges.get(pid) or {}
        return sorted(row.items(), key=lambda kv: (-kv[1], kv[0]))

    def forget(self, live):
        """Drop rows for processes that exited so the table cannot grow."""
        live = set(live)
        for pid in [p for p in self.edges if p not in live]:
            del self.edges[pid]

    def density(self):
        n = max(1, len(self.edges))
        tracked = sum(len(row) for row in self.edges.values())
        return tracked / n, tracked

    def export(self, pids):
        return {p: self.partners(p)[: self.k] for p in pids if p in self.edges}
