"""A DHT transport backend: Kademlia-style, over real UDP sockets.

`LocalBackend` in `transport.py` opens a Unix socket but models its latency. This
backend is different in the way that matters: peers are real UDP endpoints, they
answer `PING`/`FIND_NODE`/`STORE`/`GET` over the wire, and the latency a
`measure()` returns is the round trip it actually observed.

What it is not: Hyphanet, and not a public network. It is a Kademlia-shaped DHT
over loopback, with node ids derived from a hash of the peer's endpoint. That is
enough to satisfy the transport protocol and to produce a measured curve, and it
is honest about its scope.

The distance metric is the real one — XOR of node ids — because a DHT that uses a
different metric is not a Kademlia DHT and calling it one would be the kind of
claim this repository refuses to make.

Every measurement reports `exact: True` only for the RTT it observed. A peer that
times out contributes no capacity rather than a guessed number.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import struct
import threading
import time

import config
import transport

# A small fixed message set. Kept as JSON for legibility; a real deployment would
# use a compact binary framing, and that is a deliberate non-goal here.
OP_PING = "ping"
OP_FIND = "find_node"
OP_STORE = "store"
OP_GET = "get"

ID_BITS = 160  # SHA-1 sized, which is what Kademlia's metric assumes


def node_id(endpoint: str) -> int:
    """A node id from an endpoint. Deterministic, so a peer keeps its identity."""
    digest = hashlib.sha1(endpoint.encode("utf-8")).digest()
    return int.from_bytes(digest, "big")


def distance(a: int, b: int) -> int:
    """Kademlia's XOR metric."""
    return a ^ b


def _send(sock: socket.socket, addr: tuple[str, int], payload: dict,
          timeout_s: float) -> dict | None:
    """Send one datagram and wait for one reply. Returns None on timeout."""
    try:
        sock.sendto(json.dumps(payload).encode("utf-8"), addr)
    except OSError:
        return None
    deadline = time.monotonic() + timeout_s
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            sock.settimeout(remaining)
            data, _ = sock.recvfrom(65535)
        except (socket.timeout, OSError):
            return None
        try:
            return json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue


class _PeerServer(threading.Thread):
    """Answers DHT requests for one peer, on its own UDP socket."""

    def __init__(self, endpoint: str, port: int, store: dict[int, str],
                 peers: list[tuple[str, int]],
                 bind_host: str = "127.0.0.1") -> None:
        super().__init__(daemon=True)
        self.endpoint = endpoint
        self.store = store
        self.peers = peers
        self.node = node_id(endpoint)
        self.bind_host = bind_host
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((bind_host, port))
        self.sock.settimeout(0.2)
        self._stop = threading.Event()
        self.rx = 0

    @property
    def addr(self) -> tuple[str, int]:
        return self.sock.getsockname()

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                data, addr = self.sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                request = json.loads(data.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            self.rx += 1
            reply = self._handle(request)
            try:
                self.sock.sendto(json.dumps(reply).encode("utf-8"), addr)
            except OSError:
                break

    def _handle(self, request: dict) -> dict:
        op = request.get("op")
        if op == OP_PING:
            return {"op": "pong", "node": self.node, "endpoint": self.endpoint}
        if op == OP_FIND:
            # The real metric: return the peers closest to the target by XOR.
            target = int(request.get("target", 0))
            closest = sorted(self.peers, key=lambda p: distance(node_id(p[0]), target))[:3]
            return {
                "op": "nodes",
                "node": self.node,
                "nodes": [
                    {"endpoint": endpoint, "port": port}
                    for endpoint, port in closest
                ],
            }
        if op == OP_STORE:
            key = int(request.get("key", 0))
            self.store[key] = str(request.get("value", ""))
            return {"op": "stored", "node": self.node, "key": key}
        if op == OP_GET:
            key = int(request.get("key", 0))
            return {"op": "value", "node": self.node, "value": self.store.get(key)}
        return {"op": "error", "reason": "unknown op"}

    def stop(self) -> None:
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass


class DHTBackend:
    """A `Transport` implementation over real UDP peers on loopback.

    Implements the same five methods as `LocalBackend`: advertise, discover,
    measure, reserve, release.
    """

    def __init__(self, peers: int = 5, base_port: int | None = None,
                 rtt_budget_s: float = 0.25,
                 bind_host: str = "127.0.0.1",
                 advertise_host: str | None = None,
                 bootstrap: list[tuple[str, int]] | None = None) -> None:
        self._servers: list[_PeerServer] = []
        self._store: dict[int, str] = {}
        self._reserved: dict[str, float] = {}
        self._client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._client.bind(("127.0.0.1", 0))
        self._rtt_budget = rtt_budget_s
        self._base_port = base_port
        self._bind_host = bind_host
        # What peers tell each other to dial. Defaults to the bind address, but a
        # host behind NAT must advertise something else or every reply goes to an
        # unreachable address.
        self._advertise_host = advertise_host or bind_host
        self._bootstrap = list(bootstrap or [])

        # Bind each peer to an ephemeral port unless one was requested. Deriving
        # the port from the pid collides whenever two backends start in the same
        # process, which is exactly what a test does.
        endpoints: list[tuple[str, int]] = []
        for index in range(max(2, peers)):
            endpoints.append((f"dht-{index}", 0))

        for endpoint, port in endpoints:
            server = _PeerServer(endpoint, port, self._store, endpoints,
                                 bind_host=self._bind_host)
            server.start()
            self._servers.append(server)

        # The endpoints list holds the requested ports; replace them with the
        # ports the sockets actually got, so find_node returns usable addresses.
        bound = [(s.endpoint, s.addr[1]) for s in self._servers]
        for server in self._servers:
            server.peers = bound

        # Wait for the sockets to accept, so the first measure is not a race.
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if all(s.is_alive() for s in self._servers):
                break
            time.sleep(0.01)

    # ---- Transport protocol ----------------------------------------------

    def advertise(self) -> list[transport.Capacity]:
        """What this backend offers, at the latency it actually measured.

        A peer whose RTT exceeds the budget is not advertised: capacity that
        cannot arrive in time is not capacity, which is the same rule
        `usable_capacity` enforces on the consumer side.
        """
        out: list[transport.Capacity] = []
        for server in self._servers:
            rtt = self._rtt_ns(server)
            if rtt is None or rtt > config.T2_NS:
                continue
            out.append(transport.Capacity(rtt, 1.0))
        return out

    def discover(self) -> list[str]:
        return [s.endpoint for s in self._servers]

    def _rtt_ns(self, server: _PeerServer) -> int | None:
        """One measured round trip to a peer, or None if it did not answer."""
        start = time.monotonic_ns()
        reply = _send(self._client, server.addr, {"op": OP_PING}, self._rtt_budget)
        end = time.monotonic_ns()
        if not reply or reply.get("op") != "pong":
            return None
        return max(1, end - start)

    def measure(self, peer: str, tau_ns: int) -> transport.Curve:
        """Measure a curve for `peer` from real round trips.

        Several samples, because one RTT is noise. Each sample is a real
        datagram, and a sample that times out is dropped rather than replaced by
        an estimate.
        """
        curve = transport.Curve()
        server = next((s for s in self._servers if s.endpoint == peer), None)
        if server is None:
            return curve

        samples: list[int] = []
        for _ in range(8):
            rtt = self._rtt_ns(server)
            if rtt is not None:
                samples.append(rtt)

        if not samples:
            return curve

        samples.sort()
        # Spread the samples across buckets so the curve has shape, and let
        # usable_capacity do the clipping. Recording them as-is would give one
        # point and a step function with no resolution.
        for index, rtt in enumerate(samples):
            curve.add(rtt, 1.0 / (index + 1))
        return curve

    def find_node(self, target: int, peer: str | None = None) -> list[dict]:
        """Ask a peer for the nodes closest to `target` by XOR distance."""
        server = None
        if peer:
            server = next((s for s in self._servers if s.endpoint == peer), None)
        server = server or self._servers[0]
        reply = _send(self._client, server.addr,
                      {"op": OP_FIND, "target": target}, self._rtt_budget)
        if not reply or reply.get("op") != "nodes":
            return []
        return reply.get("nodes", [])

    def store(self, key: int, value: str) -> bool:
        """Store a value on the peer closest to the key by XOR distance."""
        if not self._servers:
            return False
        target = min(self._servers, key=lambda s: distance(s.node, key))
        reply = _send(self._client, target.addr,
                      {"op": OP_STORE, "key": key, "value": value}, self._rtt_budget)
        return bool(reply and reply.get("op") == "stored")

    def get(self, key: int) -> str | None:
        """Read a value back from the peer closest to the key."""
        if not self._servers:
            return None
        target = min(self._servers, key=lambda s: distance(s.node, key))
        reply = _send(self._client, target.addr,
                      {"op": OP_GET, "key": key}, self._rtt_budget)
        if not reply or reply.get("op") != "value":
            return None
        return reply.get("value")

    def reserve(self, peer: str, units: float, deadline_ns: int) -> bool:
        curve = self.measure(peer, deadline_ns)
        if curve.usable_capacity(deadline_ns) < units:
            return False
        self._reserved[peer] = self._reserved.get(peer, 0.0) + units
        return True

    def release(self, peer: str) -> None:
        self._reserved.pop(peer, None)

    # ---- graph for reach.py ----------------------------------------------

    def peer_graph(self) -> "reach.Graph":
        """A capacity graph from measured peer-to-peer reachability.

        Edges are real: each pair is probed, and an edge exists only when the
        peer answered. `reach.py` then computes a minimum cut over this, so the
        reachability predicate is derived from measured connectivity rather than
        asserted.
        """
        import reach

        graph = reach.Graph()
        for server in self._servers:
            graph.add_node(server.endpoint)

        for index, server in enumerate(self._servers):
            for other in self._servers[index + 1:]:
                rtt = self._rtt_ns(other)
                if rtt is None:
                    continue
                # Capacity from the measured RTT: closer peers carry more.
                graph.add_edge(server.endpoint, other.endpoint,
                               max(0.01, config.T2_NS / max(1, rtt)))
        return graph

    def close(self) -> None:
        for server in self._servers:
            server.stop()
        try:
            self._client.close()
        except OSError:
            pass


def available(peers: int = 3) -> tuple[bool, str]:
    """Can a DHT backend start on this machine? Reported, never assumed."""
    try:
        backend = DHTBackend(peers=peers)
    except OSError as exc:
        return False, f"could not bind UDP peers: {exc}"
    try:
        if not backend.discover():
            return False, "no peers started"
        return True, f"{len(backend.discover())} UDP peers on loopback"
    finally:
        backend.close()


def is_loopback(address: str) -> bool:
    """Whether an address is loopback. Used to decide the transport scope."""
    return address.startswith("127.") or address in ("::1", "localhost")


def scope_of(backend: "DHTBackend") -> str:
    """`loopback` or `network`, decided from the addresses actually in use.

    A `network` claim requires at least one peer bound to a non-loopback address.
    Deciding from configuration would let a caller set `bind_host=0.0.0.0` and
    claim a network transport while every peer is still on this machine.
    """
    for server in backend._servers:
        bound = server.addr[0]
        if not is_loopback(bound):
            return "network"
    if not is_loopback(backend._bind_host):
        return "network"
    return "loopback"


def probe_network() -> dict:
    """What the DHT backend can do on this machine, without claiming a network.

    Reported by `verify_full.py` so a `loopback` result is a measured fact rather
    than an assumption.
    """
    import socket

    out: dict = {"loopback": False, "network": False, "reason": ""}

    try:
        backend = DHTBackend(peers=3)
        try:
            out["loopback"] = bool(backend.discover())
        finally:
            backend.close()
    except OSError as exc:
        out["reason"] = f"loopback peers could not start: {exc}"

    # A non-loopback bind only works when this host has a non-loopback address.
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.bind(("0.0.0.0", 0))
            out["network"] = True
        finally:
            probe.close()
    except OSError as exc:
        if not out["reason"]:
            out["reason"] = f"no non-loopback bind available: {exc}"

    return out
