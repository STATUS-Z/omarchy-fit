"""NPC state: a kernel-resident population with identities that outlive the daemon.

The whole point of this module is one invariant: an NPC keeps the same identity,
generation, and memory record across a daemon restart. That is only true if the
state lives in the kernel, so it lives in a pinned eBPF map rather than in this
process's dictionaries.

Three consequences drive the design:

  * The map is pinned to bpffs. If it were not, it would die with the process
    that created it and "identity persists" would be a lie.
  * Retirement is explicit. An NPC leaves the population through `retire`, never
    by being absent from a snapshot. Absence is what a snapshot cannot see, so
    treating it as death would make identity ambiguous.
  * Generation is bumped on reload, so a consumer can tell "same identity,
    reattached after restart" from "a new NPC that reused the number".

The bpf syscall is used directly rather than through libbpf, because libbpf is
not a dependency of this repository and adding one to observe a map would be a
poor trade. Loading the *program* still needs libbpf or bpftool; this module
loads only the map, which is all the identity invariant requires.

Step 3 is observation only. It does not steer scheduling; that is Step 4.
"""

from __future__ import annotations

import ctypes
import errno
import os
import struct
import time
from dataclasses import dataclass

import config

# bpf syscall number, x86_64 and aarch64.
_BPF_SYSCALL = {"x86_64": 321, "aarch64": 280}.get(os.uname().machine, 321)

BPF_MAP_CREATE = 0
BPF_MAP_LOOKUP_ELEM = 1
BPF_MAP_UPDATE_ELEM = 2
BPF_MAP_DELETE_ELEM = 3
BPF_MAP_GET_NEXT_KEY = 4
BPF_OBJ_GET = 7
BPF_OBJ_PIN = 6

BPF_MAP_TYPE_HASH = 1
BPF_ANY = 0

# struct npc_record from bpf/npc.bpf.c, in the same field order.
# id, born_ns, last_seen_ns, class_id, policy_id, generation, pad
RECORD = struct.Struct("<QQQIIII")
RECORD_SIZE = RECORD.size  # 40 bytes

_libc = ctypes.CDLL("libc.so.6", use_errno=True)


class _ElemAttr(ctypes.Structure):
    """union bpf_attr for map element operations.

    The kernel reads this as one struct. Passing `key` and `value` as separate
    syscall arguments makes it read the key pointer as the struct, which fails
    with E2BIG — the size it thinks it was given is nonsense.
    """

    _fields_ = [
        ("map_fd", ctypes.c_uint32),
        ("pad", ctypes.c_uint32),
        ("key", ctypes.c_uint64),
        ("value", ctypes.c_uint64),
        ("flags", ctypes.c_uint64),
    ]


class _GetNextAttr(ctypes.Structure):
    _fields_ = [
        ("map_fd", ctypes.c_uint32),
        ("pad", ctypes.c_uint32),
        ("key", ctypes.c_uint64),
        ("next_key", ctypes.c_uint64),
    ]


def _elem_call(cmd: int, map_fd: int, key_buf, value_buf=None, flags: int = 0) -> int:
    """Issue a map element syscall with a correctly shaped union bpf_attr."""
    attr = _ElemAttr()
    attr.map_fd = map_fd
    attr.key = ctypes.cast(key_buf, ctypes.c_void_p).value if key_buf is not None else 0
    attr.value = ctypes.cast(value_buf, ctypes.c_void_p).value if value_buf is not None else 0
    attr.flags = flags
    buf = ctypes.create_string_buffer(ctypes.sizeof(attr))
    ctypes.memmove(buf, ctypes.byref(attr), ctypes.sizeof(attr))
    ctypes.set_errno(0)
    return _libc.syscall(
        ctypes.c_long(_BPF_SYSCALL),
        ctypes.c_int(cmd),
        buf,
        ctypes.sizeof(attr),
    )


class NPCMap:
    """A handle to the pinned NPC map.

    `open_or_create` is the entry point. It tries to open the existing pinned
    map first, and only creates one when none exists. That order is what makes a
    restart reattach to the same kernel object instead of starting fresh.
    """

    def __init__(self, fd: int, created: bool, pin: str) -> None:
        self.fd = fd
        self.created = created
        self.pin = pin

    # ---- kernel calls ----------------------------------------------------

    def _lookup(self, npc_id: int) -> bytes | None:
        key = ctypes.create_string_buffer(struct.pack("<Q", npc_id), 8)
        value = ctypes.create_string_buffer(RECORD_SIZE)
        rc = _elem_call(BPF_MAP_LOOKUP_ELEM, self.fd, key, value)
        if rc != 0:
            err = ctypes.get_errno()
            if err == errno.ENOENT:
                return None
            raise OSError(err, f"bpf map lookup failed: {errno.errorcode.get(err, '?')}")
        return value.raw

    def _update(self, npc_id: int, record: bytes) -> None:
        key = ctypes.create_string_buffer(struct.pack("<Q", npc_id), 8)
        value = ctypes.create_string_buffer(record, RECORD_SIZE)
        rc = _elem_call(BPF_MAP_UPDATE_ELEM, self.fd, key, value, BPF_ANY)
        if rc != 0:
            err = ctypes.get_errno()
            raise OSError(err, f"bpf map update failed: {errno.errorcode.get(err, '?')}")

    def _delete(self, npc_id: int) -> bool:
        key = ctypes.create_string_buffer(struct.pack("<Q", npc_id), 8)
        rc = _elem_call(BPF_MAP_DELETE_ELEM, self.fd, key)
        if rc != 0:
            err = ctypes.get_errno()
            if err == errno.ENOENT:
                return False
            raise OSError(err, f"bpf map delete failed: {errno.errorcode.get(err, '?')}")
        return True

    # ---- public surface --------------------------------------------------

    def spawn(self, npc_id: int, class_id: int = 0, policy_id: int = 0) -> dict:
        """Create an NPC. Re-spawning an existing id is refused, not overwritten.

        Overwriting would silently reset `born_ns`, which is the field that
        proves the identity is the same object.
        """
        if self._lookup(npc_id) is not None:
            raise ValueError(f"NPC {npc_id} already exists; use retire first")
        now = time.monotonic_ns()
        record = RECORD.pack(npc_id, now, now, class_id, policy_id, config.NPC_GENERATION_START, 0)
        self._update(npc_id, record)
        return self.snapshot(npc_id)

    def retire(self, npc_id: int) -> bool:
        """Remove an NPC explicitly. The only way out of the population."""
        return self._delete(npc_id)

    def snapshot(self, npc_id: int) -> dict:
        raw = self._lookup(npc_id)
        if raw is None:
            raise KeyError(f"no NPC {npc_id}")
        return self._decode(raw)

    @staticmethod
    def _decode(raw: bytes) -> dict:
        npc_id, born, seen, class_id, policy_id, generation, _pad = RECORD.unpack(raw)
        return {
            "id": npc_id,
            "born_ns": born,
            "last_seen_ns": seen,
            "class_id": class_id,
            "policy_id": policy_id,
            "generation": generation,
        }

    def all(self) -> list[dict]:
        """Every NPC currently resident, read by walking keys.

        The walk is bounded by `max_entries` so a corrupt map cannot spin here.
        """
        out: list[dict] = []
        key = ctypes.create_string_buffer(8)
        next_key = ctypes.create_string_buffer(8)
        have_key = False
        guard = 0

        while guard <= config.NPC_MAP_MAX:
            guard += 1
            attr = _GetNextAttr()
            attr.map_fd = self.fd
            attr.key = ctypes.cast(key, ctypes.c_void_p).value if have_key else 0
            attr.next_key = ctypes.cast(next_key, ctypes.c_void_p).value
            buf = ctypes.create_string_buffer(ctypes.sizeof(attr))
            ctypes.memmove(buf, ctypes.byref(attr), ctypes.sizeof(attr))
            ctypes.set_errno(0)
            rc = _libc.syscall(
                ctypes.c_long(_BPF_SYSCALL),
                ctypes.c_int(BPF_MAP_GET_NEXT_KEY),
                buf,
                ctypes.sizeof(attr),
            )
            if rc != 0:
                break

            npc_id = struct.unpack("<Q", next_key.raw)[0]
            raw = self._lookup(npc_id)
            if raw is not None:
                out.append(self._decode(raw))
            ctypes.memmove(key, next_key, 8)
            have_key = True
        return out

    def reload(self) -> "NPCMap":
        """Reopen the pinned map, as a restarting daemon would.

        Returns a new handle and bumps every generation, so a consumer can tell
        that the identity was reattached rather than freshly created.
        """
        os.close(self.fd)
        fresh = open_or_create()
        for record in fresh.all():
            updated = dict(record)
            updated["generation"] += 1
            raw = RECORD.pack(
                updated["id"],
                updated["born_ns"],
                updated["last_seen_ns"],
                updated["class_id"],
                updated["policy_id"],
                updated["generation"],
                0,
            )
            fresh._update(updated["id"], raw)
        return fresh

    def close(self) -> None:
        try:
            os.close(self.fd)
        except OSError:
            pass


def _pin_dir() -> str:
    return os.path.dirname(config.NPC_MAP_PIN)


def open_or_create(pin: str = config.NPC_MAP_PIN) -> NPCMap:
    """Open the pinned map, or create and pin it when it does not exist yet.

    This ordering is the invariant. Opening first means a restart reattaches to
    the kernel object that already holds the population.
    """
    os.makedirs(_pin_dir(), exist_ok=True)

    # Try to open an existing pinned map. BPF_OBJ_GET takes a union bpf_attr
    # { pathname, bpf_fd, file_flags }, so it needs the same shaped struct as
    # BPF_OBJ_PIN. Passing a bare path pointer fails silently and we would fall
    # through to create, which then races with EEXIST.
    class _ObjAttr(ctypes.Structure):
        _fields_ = [
            ("pathname", ctypes.c_uint64),
            ("bpf_fd", ctypes.c_uint32),
            ("file_flags", ctypes.c_uint32),
        ]

    pathname = ctypes.create_string_buffer(pin.encode())

    def _obj_get() -> int | None:
        attr = _ObjAttr()
        attr.pathname = ctypes.cast(pathname, ctypes.c_void_p).value
        attr.bpf_fd = 0
        attr.file_flags = 0
        buf = ctypes.create_string_buffer(ctypes.sizeof(attr))
        ctypes.memmove(buf, ctypes.byref(attr), ctypes.sizeof(attr))
        ctypes.set_errno(0)
        got = _libc.syscall(
            ctypes.c_long(_BPF_SYSCALL),
            ctypes.c_int(BPF_OBJ_GET),
            buf,
            ctypes.sizeof(attr),
        )
        return got if got >= 0 else None

    existing = _obj_get()
    if existing is not None:
        return NPCMap(existing, created=False, pin=pin)

    # Nothing pinned: create one and pin it.
    class _MapAttr(ctypes.Structure):
        _fields_ = [
            ("map_type", ctypes.c_uint32),
            ("key_size", ctypes.c_uint32),
            ("value_size", ctypes.c_uint32),
            ("max_entries", ctypes.c_uint32),
            ("map_flags", ctypes.c_uint32),
        ]

    attr = _MapAttr()
    attr.map_type = BPF_MAP_TYPE_HASH
    attr.key_size = 8
    attr.value_size = RECORD_SIZE
    attr.max_entries = config.NPC_MAP_MAX

    buf = ctypes.create_string_buffer(ctypes.sizeof(attr))
    ctypes.memmove(buf, ctypes.byref(attr), ctypes.sizeof(attr))
    ctypes.set_errno(0)
    new_fd = _libc.syscall(
        ctypes.c_long(_BPF_SYSCALL),
        ctypes.c_int(BPF_MAP_CREATE),
        buf,
        ctypes.sizeof(attr),
    )
    if new_fd < 0:
        err = ctypes.get_errno()
        raise OSError(err, f"bpf map create failed: {errno.errorcode.get(err, '?')}")

    handle = NPCMap(new_fd, created=True, pin=pin)

    # BPF_OBJ_PIN takes a union bpf_attr { pathname, bpf_fd, file_flags }, not
    # two loose arguments. Passing the path and fd as separate arguments is what
    # produced E2BIG: the kernel read the pathname pointer as the struct and
    # found a size it did not like.
    class _ObjAttr(ctypes.Structure):
        _fields_ = [
            ("pathname", ctypes.c_uint64),
            ("bpf_fd", ctypes.c_uint32),
            ("file_flags", ctypes.c_uint32),
        ]

    pathname = ctypes.create_string_buffer(pin.encode())
    obj = _ObjAttr()
    obj.pathname = ctypes.cast(pathname, ctypes.c_void_p).value
    obj.bpf_fd = new_fd
    obj.file_flags = 0
    obj_buf = ctypes.create_string_buffer(ctypes.sizeof(obj))
    ctypes.memmove(obj_buf, ctypes.byref(obj), ctypes.sizeof(obj))

    ctypes.set_errno(0)
    rc = _libc.syscall(
        ctypes.c_long(_BPF_SYSCALL),
        ctypes.c_int(BPF_OBJ_PIN),
        obj_buf,
        ctypes.sizeof(obj),
    )
    if rc != 0:
        err = ctypes.get_errno()
        if err == errno.EEXIST:
            # Another process pinned the map between our open and our create.
            # Reopen instead of failing: the invariant is "one pinned map", not
            # "the caller who creates it wins the race".
            handle.close()
            again = _obj_get()
            if again is not None:
                return NPCMap(again, created=False, pin=pin)
        handle.close()
        raise OSError(err, f"bpf map pin failed: {errno.errorcode.get(err, '?')}")
    return handle


def available() -> tuple[bool, str]:
    """Can this process use BPF maps? Reported honestly, never assumed."""
    if not os.path.isdir("/sys/fs/bpf"):
        return False, "bpffs is not mounted at /sys/fs/bpf"
    try:
        handle = open_or_create()
    except OSError as exc:
        return False, str(exc)
    handle.close()
    return True, "bpf map create and pin work"
