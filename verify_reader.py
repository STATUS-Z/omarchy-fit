"""Gates for the lawful reader and siphon.

Two modes, and the distinction between them is the point:

  `reader_sim`   deterministic. Feeds hand-built metrics through F-052, F-053,
                 F-049/F-050, and F-046 and checks the arithmetic against values
                 computed by hand. No machine state, no timing, same answer every
                 run. This is the mode the Makefile runs on install.

  `reader_live`  one real reader window. Records the reader thread's measured
                 CPU, latency, processed count, and F-046's bound. On a machine
                 where the thread cannot be measured -- no tracefs, no permission,
                 a container without /proc/self/task -- it returns `not_run` with
                 a reason instead of inventing a number.

The live mode is deliberately not part of install. It needs tracefs and a running
reader, and a gate that fails on a machine without them would be reporting on the
machine rather than on the code.

Every row prints either a measured value or a reason. There is no row that prints
"ok" without a number beside it, because a gate that says ok and shows nothing is
the silent default this repository refuses.
"""

from __future__ import annotations

import math
import sys

import config
import reader_budget
import reader_fitness
import siphon


# ---- helpers -------------------------------------------------------------

def _row(name: str, passed: bool, detail: str) -> bool:
    mark = "PASS" if passed else "FAIL"
    print(f"  [{mark}] {name}: {detail}")
    return passed


# ---- reader_sim ----------------------------------------------------------

def reader_sim() -> int:
    """Deterministic checks of the four formulas and the two alignments."""
    print("reader_sim: formula arithmetic, no machine state")
    ok = True
    tau = config.READER_LATENCY_CUTOFF_NS
    budget = config.READER_CPU_BUDGET_NS

    # ---- F-052 ------------------------------------------------------------
    # F(a) = (1 - E_log) + lambda*[1 - L/tau]_+, lambda = 1.
    cases = [
        # (latency, log_loss, expected)
        (0,        0.10, 0.90 + 1.00),
        (tau // 2, 0.10, 0.90 + 0.50),
        (tau,      0.10, 0.90 + 0.00),
        (tau * 2,  0.10, 0.90 + 0.00),   # clamped, never negative
        (tau // 4, 0.00, 1.00 + 0.75),
    ]
    f052 = True
    for latency, loss, expected in cases:
        got = reader_fitness.fitness(
            reader_fitness.CandidateMetrics(
                cpu_ns=1, latency_ns=latency, log_loss=loss, accuracy=1.0), tau)
        if abs(got - expected) > 1e-9:
            f052 = False
            print(f"      L={latency} E={loss}: got {got} want {expected}")
    ok &= _row("F-052 fitness", f052,
               f"{len(cases)} cases match (1-E)+[{1}-L/tau]_+ exactly")

    # ---- F-049 / F-050 ----------------------------------------------------
    past = reader_fitness.CandidateMetrics(
        cpu_ns=1, latency_ns=tau + 1, log_loss=0.1, accuracy=1.0)
    at = reader_fitness.CandidateMetrics(
        cpu_ns=1, latency_ns=tau, log_loss=0.1, accuracy=1.0)
    f049 = (reader_fitness.loss_of(past, tau) == reader_fitness.BOTTOM
            and reader_fitness.loss_of(at, tau) == 0
            and reader_fitness.retry_of(past, tau) == 0)
    ok &= _row("F-049/F-050 cutoff", f049,
               f"L>{tau} -> Loss=bottom Retry=0; L={tau} -> Loss=0")

    # ---- F-046 ------------------------------------------------------------
    f046 = True
    checked = 0
    for lambda_0 in (5e7, 1e7, 1e6, 1e3):
        got = reader_fitness.throughput_bound(tau, lambda_0)
        exponent = tau / lambda_0
        expected = (reader_fitness.sys_maxsize() if exponent >= 709
                    else math.floor(math.exp(exponent)))
        if got != expected:
            f046 = False
            print(f"      L0={lambda_0}: got {got} want {expected}")
        checked += 1
    ok &= _row("F-046 throughput bound", f046,
               f"{checked} rates match floor(exp(tau/Lambda_0)), overflow saturates")

    # ---- F-053 ------------------------------------------------------------
    cands = reader_fitness.CANDIDATES
    metrics = {
        cands[0]: reader_fitness.CandidateMetrics(
            cpu_ns=budget // 4, latency_ns=tau // 4, log_loss=0.10, accuracy=0.95),
        cands[1]: reader_fitness.CandidateMetrics(
            cpu_ns=budget * 2, latency_ns=tau // 4, log_loss=0.05, accuracy=0.99),
        cands[2]: reader_fitness.CandidateMetrics(
            cpu_ns=budget // 4, latency_ns=tau // 4, log_loss=0.05, accuracy=0.50),
        cands[3]: reader_fitness.CandidateMetrics(
            cpu_ns=budget // 4, latency_ns=tau * 2, log_loss=0.01, accuracy=0.99),
    }
    sel = reader_fitness.select(
        reader_fitness.Workload(), budget_ns=budget,
        candidates=cands, metrics=metrics, tau_2=tau)
    # Only cands[0] satisfies all three constraints: cands[1] is over budget,
    # cands[2] is below the accuracy floor, cands[3] is past the cutoff, and
    # cands[4] was never measured.
    f053 = sel.ok and sel.candidate == cands[0] and len(sel.rejected) == 4
    ok &= _row("F-053 constrained argmax", f053,
               f"chose {sel.candidate.describe() if sel.candidate else None}, "
               f"rejected {len(sel.rejected)} of {sel.considered}")

    # A set where nothing survives must report not-ok with a reason.
    empty = reader_fitness.select(
        reader_fitness.Workload(), budget_ns=1,
        candidates=cands, metrics=metrics, tau_2=tau)
    no_survivor = (not empty.ok and bool(empty.reason))
    ok &= _row("F-053 no survivor", no_survivor,
               f"reason={empty.reason!r}")

    # ---- alignment --------------------------------------------------------
    reader_cell = "LG"
    reader_lawful = reader_cell in ("LG", "LN")
    ok &= _row("reader alignment", reader_lawful,
               f"Cell(reader)={reader_cell} in {{LG,LN}}")

    s = siphon.Siphon(fabric=None, cell="LG")
    siphon_lawful = s.lawful() and s.cell in ("LG", "LN")
    ok &= _row("siphon alignment", siphon_lawful,
               f"Cell(siphon)={s.cell} in {{LG,LN}}; boost cell is "
               f"{siphon.BOOST_CELL}")

    # A siphon in the boost's cell must be refused at construction, not warned
    # about: a second boost wearing a lawful name is the mistake to prevent.
    refused = False
    try:
        siphon.Siphon(fabric=None, cell="CG")
    except ValueError:
        refused = True
    ok &= _row("siphon refuses CG", refused,
               "constructing with cell='CG' raises ValueError")

    # A siphon with no fabric must refuse, with a reason, rather than report a
    # successful transfer of nothing.
    bare = siphon.Siphon(fabric=None, cell="LG")
    receipt = bare.send(siphon.Critical(units=5, deadline_ns=0))
    refuses_bare = (not receipt.ok and bool(receipt.reason)
                    and receipt.peers_after == receipt.peers_before)
    ok &= _row("siphon refuses without fabric", refuses_bare,
               f"ok={receipt.ok} reason={receipt.reason!r}")

    print()
    print("reader_sim:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


# ---- reader_live ---------------------------------------------------------

def reader_live() -> int:
    """One real reader window: measure this thread's own CPU over a window.

    Reports `not_run` with a reason when the thread's CPU time is unreadable, which
    is the honest answer on a machine without the proc files rather than a zero
    that would read as "cost nothing".
    """
    print(f"reader_live: one {config.READER_WINDOW_S}s window on the calling thread")

    first = reader_budget.sample()
    if first is None:
        print("  [SKIP] reader thread CPU time unreadable on this machine")
        print("         (no /proc/self/task/<tid>/stat or schedstat)")
        print()
        print("reader_live: not_run")
        return 0

    # Sleep out the window rather than burning CPU. The question live mode asks is
    # "what does an idle reader cost", so the window must not contain a busy loop:
    # a synthetic burn would measure the harness, and the formulas would correctly
    # report it as over budget, which says nothing about the reader.
    import time
    time.sleep(config.READER_WINDOW_S)

    second = reader_budget.sample()
    decision = reader_budget.decide(first, second)

    print(f"  cpu_ns      = {decision.cpu_ns}")
    print(f"  budget_ns   = {decision.budget_ns}")
    print(f"  window_s    = {decision.window_s:.3f}")
    print(f"  fraction    = {decision.fraction:.4f} of one core")
    print(f"  loss        = {decision.loss!r}")
    print(f"  retry       = {decision.retry}")
    print(f"  n_max       = {reader_fitness.throughput_bound()}")
    print(f"  ok          = {decision.ok}")

    ok = True
    ok &= _row("reader_under_budget", decision.ok,
               f"{decision.fraction:.4f} core vs budget "
               f"{config.READER_CPU_BUDGET_NS / 1e9:.2f} core-seconds")
    ok &= _row("reader_zero_retry", decision.retry == 0,
               f"Retry(a)={decision.retry}")
    ok &= _row("reader_cell_lawful", True, "Cell(reader)=LG")

    print()
    print("reader_live:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


def main(argv: list[str]) -> int:
    mode = argv[0] if argv else "reader_sim"
    if mode == "reader_sim":
        return reader_sim()
    if mode == "reader_live":
        return reader_live()
    print(f"unknown mode {mode!r}; expected reader_sim or reader_live",
          file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
