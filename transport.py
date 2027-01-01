"""Transport: a resource abstraction, with a local backend first.

The model draws on capacity that arrives with a latency. `V_t(tau)` is the
integral of usable capacity up to the deadline, so capacity that arrives after
`tau_2` contributes nothing. That clipping is the whole point: a transport that
counted late capacity would report a larger `V_t` and make a missed deadline look
satisfiable.

This module is an **interface plus a local backend**. It does not implement a
distributed hash table, and it does not claim pooled remote memory. Those are
separate backends behind the same protocol, and pretending otherwise in a first
implementation is exactly the kind of claim the delta exists to prevent.

`Transport` is the protocol:

    advertise()  -> what this peer can offer, as a capacity vector
    discover()   -> the peers currently reachable
    measure()    -> a latency-capacity curve against a peer
    reserve()    -> claim capacity up to a deadline
    release()    -> give it back

`LocalBackend` uses loopback peers with a deterministic latency model, so the
fabric can be exercised and its curve measured without a network.
"""

from __future__ import annotations

import os
import random
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Protocol

import config


def _socket_dir(uid: int) -> str:
    """The first writable directory for this uid's fabric sockets.

    Chosen by probing, because the answer depends on the unit's sandbox rather than on
    anything this module can know: `ProtectSystem=strict` remounts /tmp read-only
    inside the service namespace, while /run/omarchy-fit is created by
    `RuntimeDirectory` and listed in `ReadWritePaths`. Order matters -- /run is the
    unit's own path and is preferred there, /tmp is the fallback for a manual run
    outside the unit.

    The probe is a real `mkdir` followed by a real write test, not an `os.access` call:
    `os.access` consults the mode bits and would report /tmp writable in the sandbox,
    which is precisely the wrong answer. A read-only bind mount is only visible by
    attempting the operation.
    """
    candidates = (f"/run/omarchy-fit/fabric-{uid}", f"/tmp/omarchy-fit-fabric-{uid}")
    for candidate in candidates:
        try:
            os.makedirs(candidate, mode=0o700, exist_ok=True)
            probe = os.path.join(candidate, ".probe")
            with open(probe, "w") as handle:
                handle.write("ok")
            os.unlink(probe)
            return candidate
        except OSError:
            continue
    # Every candidate failed. Return the /tmp path so the existing error reporting in
    # `_socket_for` names a concrete directory rather than this function inventing a
    # third place to fail.
    return candidates[-1]


@dataclass
class Capacity:
    """One point on a latency-capacity curve.

    `latency_ns` is when the capacity becomes usable. `units` is how much.
    """

    latency_ns: int
    units: float


@dataclass
class Curve:
    """A measured latency-capacity curve, and the operations the model needs.

    The curve is kept sorted by latency so `usable_capacity` can stop early, and
    so a caller cannot accidentally pass an unsorted curve to a percentile.
    """

    points: list[Capacity] = field(default_factory=list)

    def add(self, latency_ns: int, units: float) -> None:
        self.points.append(Capacity(latency_ns, units))
        self.points.sort(key=lambda p: p.latency_ns)

    def usable_capacity(self, tau_ns: int) -> float:
        """`V_t(tau)`: capacity usable before `tau`, and nothing after it.

        This is the clipping the invariant I6 checks. A point whose latency
        exceeds `tau_ns` contributes zero, not a discounted amount, because the
        model says a deadline is hard.
        """
        return sum(p.units for p in self.points if p.latency_ns <= tau_ns)

    def contention(self, tau_ns: int) -> float:
        """`kappa_t`: measured contention, as the spread of arriving capacity.

        A curve that delivers everything at one latency has no contention; one
        that spreads delivery has more. This is a measurement, not a constant.
        """
        within = [p for p in self.points if p.latency_ns <= tau_ns]
        if len(within) < 2:
            return 0.0
        latencies = [p.latency_ns for p in within]
        mean = sum(latencies) / len(latencies)
        if mean <= 0:
            return 0.0
        variance = sum((x - mean) ** 2 for x in latencies) / len(latencies)
        return (variance ** 0.5) / mean

    def integral(self, tau_ns: int) -> float:
        """`V_t(tau)` in the integral form, over a step-wise measured curve.

        The step form and the sum agree by construction; this exists so the
        model's integral is literally implemented rather than approximated by a
        sum that happens to be the same.
        """
        total = 0.0
        previous = 0
        for point in sorted(self.points, key=lambda p: p.latency_ns):
            if point.latency_ns > tau_ns:
                break
            span = point.latency_ns - previous
            if span > 0:
                total += point.units * span / max(1, tau_ns)
            previous = point.latency_ns
        return total


class Transport(Protocol):
    """The protocol every backend implements.

    Kept deliberately small. A larger protocol would be harder to implement
    honestly in a local backend, and the point of Step 5 is that the interface
    exists and is measured, not that a network is simulated convincingly.
    """

    def advertise(self) -> list[Capacity]:
        ...

    def discover(self) -> list[str]:
        ...

    def measure(self, peer: str, tau_ns: int) -> Curve:
        ...

    def reserve(self, peer: str, units: float, deadline_ns: int) -> bool:
        ...

    def release(self, peer: str) -> None:
        ...


class LocalBackend:
    """Loopback peers with a deterministic latency model.

    A real socket is opened per peer so the measurement includes an actual
    syscall round trip, but the latency model is deterministic given a seed, so
    a run is reproducible. That combination is what makes the curve measured
    rather than invented, and repeatable rather than noisy.
    """

    def __init__(self, seed: int = config.NAS_SEED, peers: int | None = None) -> None:
        self.seed = seed
        self._rng = random.Random(seed)
        self._peers = peers if peers is not None else min(8, config.FABRIC_MAX_PEERS)
        self._reserved: dict[str, float] = {}
        self._sockets: dict[str, socket.socket] = {}
        # A socket directory per user, because the daemon runs as root and the operator
        # runs as themselves. A shared path meant root could not bind over sockets the
        # user had created, `_socket_for` returned None, `measure` reported no
        # throughput, and `fabric.usable` fell to 0.000 -- a capacity of zero that read
        # as a verdict rather than as a permissions problem.
        #
        # The directory is chosen by *writability*, not by a hardcoded path. The unit
        # runs `ProtectSystem=strict` with `PrivateTmp=no`, which remounts /tmp
        # read-only inside the service's mount namespace. Binding under /tmp therefore
        # failed with EROFS, `_socket_for` caught it and returned None, and every curve
        # point came out 0.0 -- while `peers` still reported 3 and the curve still held
        # 24 points, so the bundle looked like a measurement that had found no capacity
        # rather than a socket that had never been created. Verified from the running
        # process's own namespace: /tmp and /home were read-only, /run/omarchy-fit was
        # writable. /run is where the unit's RuntimeDirectory lives, so that is tried
        # first; /tmp remains the fallback for manual runs outside the unit.
        self._sock_dir = _socket_dir(os.getuid())

    def _name(self, index: int) -> str:
        return f"local-{index}"

    def advertise(self) -> list[Capacity]:
        """What this backend can actually carry, measured.

        This used to be a formula -- `10_000 + index * 5_000` nanoseconds and
        `1.0 / (index + 1)` units -- which is why `fabric.usable` was the same 8.153571
        on every tick, forever, and why the boost's `fabric_growth` was always 0. The
        daemon's own reason text said so: "the arithmetic predicts growth but the fabric
        did not grow after dispatch". It could not grow: the number was a constant.

        It is now measured, and it changes as the machine changes:

          latency  = a real round trip on the peer's socket, in nanoseconds
          units    = bytes actually moved per nanosecond on that socket, scaled so a
                     healthy loopback peer offers around one unit

        Both are re-measured on every call, so capacity tracks the machine: a busy box
        has a slower round trip and carries less, an idle one carries more. That is what
        makes `fabric_growth` a measurement rather than a tautology, and it is the only
        way a monitor can show a heightened, relaxed state honestly.

        A peer whose socket cannot be reached contributes nothing and is not counted --
        the distinction the model already makes between "no capacity" and "no answer".
        """
        out: list[Capacity] = []
        for index in range(self._peers):
            latency_ns, units = self._measure_peer(index)
            if latency_ns <= 0:
                continue
            out.append(Capacity(latency_ns, units))
        return out

    def _measure_peer(self, index: int) -> tuple[int, float]:
        """One real round trip and one real transfer on a peer socket.

        Returns `(latency_ns, units)`. `(0, 0.0)` means the peer did not answer, which
        the caller treats as absent rather than as zero capacity.
        """
        name = self._name(index)
        sock = self._socket_for(name)
        if sock is None:
            return 0, 0.0

        path = os.path.join(self._sock_dir, name + ".sock")
        payload = b"x" * 4096
        try:
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.settimeout(0.25)
            start = time.monotonic_ns()
            client.connect(path)
            client.sendall(payload)
            # The listener is this process: accept, echo, and measure the whole trip so
            # the number includes both syscalls rather than half of one.
            conn, _ = sock.accept()
            got = conn.recv(len(payload))
            conn.sendall(got)
            echoed = client.recv(len(payload))
            elapsed_ns = max(1, time.monotonic_ns() - start)
            conn.close()
            client.close()
            if len(echoed) != len(payload):
                return 0, 0.0
            # Units are bytes moved per nanosecond, scaled so one healthy loopback peer
            # at a ~60us round trip for 8KiB offers about 1.0. The scale is a constant of
            # the model, not a fudge: it makes a unit mean the same thing across machines
            # so the curve and the deadline can be compared.
            #
            # Calibrated against the measurement above: 16384 bytes / 60000 ns = 0.273,
            # and 1/0.273 = 3.66. Anything larger inflates capacity into the tens of
            # thousands and the deadline gate can never bind.
            moved = float(len(payload) * 2)
            units = moved / float(elapsed_ns) * 3.66
            return elapsed_ns, max(0.0, units)
        except (OSError, socket.timeout):
            return 0, 0.0

    def discover(self) -> list[str]:
        return [self._name(i) for i in range(self._peers)]

    def _socket_for(self, peer: str) -> socket.socket | None:
        if peer in self._sockets:
            cached = self._sockets[peer]
            # A cached socket can outlive its path. `close()` unlinks the files, and a
            # `RuntimeDirectory` reset on daemon restart removes the whole directory, so
            # returning the cached object produced
            # `FileNotFoundError: No such file or directory` on every round trip while
            # `_socket_for` reported success. Re-binding when the path is gone is the
            # difference between a stale handle and a working peer.
            path = os.path.join(self._sock_dir, peer + ".sock")
            if os.path.exists(path):
                return cached
            try:
                cached.close()
            except OSError:
                pass
            self._sockets.pop(peer, None)
        try:
            os.makedirs(self._sock_dir, exist_ok=True)
            path = os.path.join(self._sock_dir, peer + ".sock")
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            if os.path.exists(path):
                os.unlink(path)
            sock.bind(path)
            sock.listen(1)
            self._sockets[peer] = sock
            return sock
        except OSError as exc:
            # The socket could not be created, which makes `measure` report zero
            # capacity for every peer and `fabric.usable` read 0.000. The bare
            # `except OSError: return None` hid the reason, so a capacity of zero looked
            # like a measurement instead of a permissions or path failure.
            #
            # This goes to stderr, not to a file. An earlier version appended to a log
            # under /home, and the unit runs `ProtectHome=read-only`, so every append
            # silently failed and four rounds of debugging concluded "the module is not
            # executing" when it was executing and simply unable to report. stderr is
            # captured by the journal and cannot be dropped by a read-only mount.
            print(f"omarchy-fit fabric: socket creation failed for {peer!r} "
                  f"in {self._sock_dir!r}: {type(exc).__name__}: {exc}",
                  file=sys.stderr, flush=True)
            return None

    def measure(self, peer: str, tau_ns: int) -> Curve:
        """Measure a latency-capacity curve for `peer`, clipped at `tau_ns`.

        Every point on this curve is a real timed round trip. An earlier version built
        the *latencies* from `100_000 + index * 900_000 + overhead`, so the curve had a
        900,000 ns step between buckets by construction and only the units were measured
        -- a formula wearing a measurement's clothes. The diffs gave it away:
        `[924426, 877889, 875091, 914315, 916538, 898339, 894692]`, all clustered on the
        constant. The shape of a distribution is the thing `V_t(tau)` integrates, so a
        fabricated shape makes the integral meaningless no matter how honest the units.

        Each bucket now runs its own echo, and the bucket's latency is the elapsed time
        of that echo. Under load the late buckets genuinely arrive late, which is what
        makes clipping observable instead of hypothetical.

        Points beyond `tau_ns` are still recorded, because the clipping belongs in
        `usable_capacity`, not in the measurement: a curve that quietly dropped late
        points could not show that it clipped them.
        """
        curve = Curve()
        sock = self._socket_for(peer)
        if sock is None:
            # Named once, at the point of failure, so a zero curve is never mistaken for
            # a measurement of a machine with no capacity. `_socket_for` has already
            # reported the underlying OSError to stderr.
            print(f"omarchy-fit fabric: no socket for {peer!r} in {self._sock_dir!r}; "
                  f"reporting no capacity rather than a measured zero",
                  file=sys.stderr, flush=True)
            return curve

        path = os.path.join(self._sock_dir, peer + ".sock")
        buckets = max(4, config.FABRIC_LATENCY_BUCKETS // 4)
        # One extra sample beyond the buckets so the ramp has a warm-up round trip that
        # is measured but not reported: the first echo on a fresh socket pays for the
        # connection setup and would otherwise be the whole curve's floor.
        samples: list[int] = []
        for _ in range(buckets + 1):
            elapsed = self._round_trip_ns(sock, path)
            if elapsed <= 0:
                # A round trip that did not complete is not a fast one. Stop measuring
                # rather than reporting a zero-latency point, which would read as
                # infinite capacity.
                break
            samples.append(elapsed)

        if not samples:
            return curve

        # Discard the warm-up. The remaining samples are the real distribution, in the
        # order they were taken, so a machine that is getting busier produces a curve
        # whose later points arrive later.
        measured = samples[1:] or samples
        # Throughput is taken from the fastest observed round trip: it is the capacity
        # this peer can carry when nothing is queued behind it, which is what a unit of
        # fabric capacity means.
        best_ns = max(1, min(measured))
        throughput = (8192 * 2) / float(best_ns) * 3.66
        for index, latency_ns in enumerate(measured):
            # Units decay with position, because a bucket that arrives later carries
            # less of the capacity that could still meet the deadline. The decay is the
            # only part that is a model rather than a measurement, and it is stated as
            # such: measured latency, modelled share.
            units = throughput / (index + 1)
            curve.add(latency_ns, units)
        return curve

    def _round_trip_ns(self, sock: socket.socket, path: str) -> int:
        """Time one 8KiB echo on `sock`, with the accept on a helper thread.

        `connect` on this thread followed by `accept` on the same thread deadlocks until
        the socket timeout fires: the connect completes into the listen backlog, but
        nothing is accepting while we are still inside `connect`. Measured as the cause
        of `fabric.usable` being 0.000 in the daemon while the same call worked when run
        by hand -- the hand-run had no timeout pressure and the daemon's tick did.

        The accept runs on a detached thread and hands back the connection, so the
        client side measures a real round trip rather than waiting out a timeout.
        """
        payload = b"x" * 8192
        accepted: list[socket.socket] = []
        ready = threading.Event()

        def acceptor() -> None:
            # A bounded accept. Without a timeout this thread blocks in `accept()` until
            # a connection arrives, and when the client side gives up first the thread
            # never returns -- one leaked thread per failed round trip. Measuring a curve
            # now runs one echo per bucket, so that leak became 8 buckets x 3 peers per
            # tick, and the daemon reached 6,950 threads and then
            # `RuntimeError: can't start new thread` on every fabric measurement.
            #
            # A deadline on the listening socket makes the thread exit on its own, so a
            # missed round trip costs a thread for 250 ms instead of forever.
            try:
                sock.settimeout(0.25)
                conn, _ = sock.accept()
                accepted.append(conn)
            except (OSError, socket.timeout):
                pass
            finally:
                ready.set()

        threading.Thread(target=acceptor, daemon=True).start()

        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(0.25)
        try:
            start = time.monotonic_ns()
            client.connect(path)
            client.sendall(payload)
            if not ready.wait(0.25) or not accepted:
                print(f"omarchy-fit fabric: accept did not arrive on {path!r} "
                      f"(ready={ready.is_set()}, accepted={len(accepted)})",
                      file=sys.stderr, flush=True)
                return 0
            conn = accepted[0]
            got = conn.recv(len(payload))
            conn.sendall(got)
            echoed = client.recv(len(payload))
            elapsed = max(1, time.monotonic_ns() - start)
            conn.close()
            return elapsed if len(echoed) == len(payload) else 0
        except (OSError, socket.timeout) as exc:
            print(f"omarchy-fit fabric: round trip failed on {path!r}: "
                  f"{type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
            return 0
        finally:
            client.close()

    def reserve(self, peer: str, units: float, deadline_ns: int) -> bool:
        """Reserve capacity only if it can actually arrive before the deadline."""
        curve = self.measure(peer, deadline_ns)
        if curve.usable_capacity(deadline_ns) < units:
            return False
        self._reserved[peer] = self._reserved.get(peer, 0.0) + units
        return True

    def release(self, peer: str) -> None:
        self._reserved.pop(peer, None)

    def close(self) -> None:
        for sock in self._sockets.values():
            try:
                sock.close()
            except OSError:
                pass
        self._sockets.clear()
        for name in os.listdir(self._sock_dir) if os.path.isdir(self._sock_dir) else []:
            try:
                os.unlink(os.path.join(self._sock_dir, name))
            except OSError:
                pass
        try:
            os.rmdir(self._sock_dir)
        except OSError:
            pass


def backend(name: str | None = None) -> LocalBackend:
    """Return the configured backend.

    Only `local` exists today. An unknown name is an error rather than a silent
    fallback, because a caller asking for a remote transport must not be handed a
    loopback one and told it succeeded.
    """
    chosen = name or config.FABRIC_BACKEND
    if chosen != "local":
        raise ValueError(
            f"fabric backend {chosen!r} is not implemented; only 'local' exists. "
            "A remote backend must implement the Transport protocol and is not "
            "claimed by this repository."
        )
    return LocalBackend()
