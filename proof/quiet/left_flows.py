"""Lists the connections a virtax worker still sends out through another worker's card: the live entries of its
VIRTAX_LEFT map.

When virtax 0.1.30 moves a machine live, each outside connection the machine had opened through the old worker's
card is carried: the new worker writes the flow into its pinned eBPF map VIRTAX_LEFT with the old worker's
address and a deadline, and sends that flow's packets back through the old worker, whose address the far end
knows (worker/network/src/network.rs, carry_for). The deadline is now + the smaller of the flow's own time left and
the cluster's left_behind (3600 s unless set). A FIN on the flow brings it down to 120 s ahead, an RST removes the
entry, and an entry past its deadline is removed at its next packet (worker/ebpf/src/maps.rs, left_behind).

A drain waits for machines and disks, not for these flows, so a worker the cluster calls drained can still be
carrying connections for machines that left it. Powering it off then cuts them. The controller runs this on every
other worker before it powers one off (controller.py, Testbed.carried).

Run as root on the worker whose map it is, since the deadlines are that worker's CLOCK_MONOTONIC:
    sudo python3 -I left_flows.py [--worker ADDRESS] [--pin PATH]
It opens the map read-only through the bpf system call (the standard library's ctypes, no bpftool), prints one
JSON object and exits 0, or prints why not on stderr and exits 1.
"""

import argparse
import ctypes
import errno
import ipaddress
import json
import os
import platform
import struct
import sys
import time

PIN = "/sys/fs/bpf/virtax-net/VIRTAX_LEFT"     # virtax_network_maps::PIN_DIRECTORY + names::LEFT

# worker/network/maps/src/lib.rs, both #[repr(C)], 16 bytes
KEY = struct.Struct("=4s4s2s2sB3x")    # FlowKey: machine, caller, machine_port, caller_port (big-endian), protocol
VALUE = struct.Struct("=4s4xQ")        # Left: worker (the old worker's card address), until (ns, CLOCK_MONOTONIC)
PROTOCOLS = {0: "any", 1: "icmp", 6: "tcp", 17: "udp"}

BPF_MAP_LOOKUP_ELEM, BPF_MAP_GET_NEXT_KEY, BPF_OBJ_GET, BPF_OBJ_GET_INFO_BY_FD = 1, 4, 7, 15
BPF_F_RDONLY = 1 << 3
BPF_MAP_TYPE_LRU_HASH = 9
SYSCALL = {"x86_64": 321, "aarch64": 280}      # __NR_bpf


class Unreadable(Exception):
    pass


def decode(key, value, now):
    """One map entry as a row, with the seconds left to its deadline (negative once past it)."""
    machine, caller, machine_port, caller_port, protocol = KEY.unpack(key)
    worker, until = VALUE.unpack(value)
    return {
        "worker": str(ipaddress.IPv4Address(worker)),
        "machine": str(ipaddress.IPv4Address(machine)),
        "machine_port": int.from_bytes(machine_port, "big"),
        "caller": str(ipaddress.IPv4Address(caller)),
        "caller_port": int.from_bytes(caller_port, "big"),
        "protocol": PROTOCOLS.get(protocol, str(protocol)),
        "left": round((until - now) / 1e9, 3),
        "live": until > now,
    }


def report(entries, now, worker=None):
    """The live entries (deadline not yet past), those for `worker` only when it is given, counted by worker."""
    rows = [decode(k, v, now) for k, v in entries]
    live = [r for r in rows if r["live"]]
    by_worker = {}
    for r in live:
        by_worker[r["worker"]] = by_worker.get(r["worker"], 0) + 1
    flows = [r for r in live if worker is None or r["worker"] == worker]
    for r in flows:
        del r["live"]
    return {"entries": len(rows), "live": len(live), "by_worker": by_worker, "flows": flows}


# -------------------------------------------------------------------- the bpf system call
class ObjGet(ctypes.Structure):
    _fields_ = [("pathname", ctypes.c_uint64), ("bpf_fd", ctypes.c_uint32), ("file_flags", ctypes.c_uint32),
                ("rest", ctypes.c_uint8 * 112)]


class Elem(ctypes.Structure):
    _fields_ = [("map_fd", ctypes.c_uint32), ("pad", ctypes.c_uint32), ("key", ctypes.c_uint64),
                ("value", ctypes.c_uint64), ("flags", ctypes.c_uint64), ("rest", ctypes.c_uint8 * 96)]


class InfoAttr(ctypes.Structure):
    _fields_ = [("bpf_fd", ctypes.c_uint32), ("info_len", ctypes.c_uint32), ("info", ctypes.c_uint64),
                ("rest", ctypes.c_uint8 * 112)]


class MapInfo(ctypes.Structure):
    _fields_ = [("type", ctypes.c_uint32), ("id", ctypes.c_uint32), ("key_size", ctypes.c_uint32),
                ("value_size", ctypes.c_uint32), ("max_entries", ctypes.c_uint32), ("map_flags", ctypes.c_uint32),
                ("name", ctypes.c_char * 16)]


def bpf(libc, number, command, attr):
    r = libc.syscall(ctypes.c_long(number), ctypes.c_int(command), ctypes.byref(attr),
                     ctypes.c_uint(ctypes.sizeof(attr)))
    if r < 0:
        e = ctypes.get_errno()
        raise OSError(e, os.strerror(e))
    return r


def read_map(path):
    """Every (key, value) of the pinned map, opened read-only, after checking it is VIRTAX_LEFT as 0.1.30 lays it
    out. An entry removed while the map is walked is skipped; the walk restarts when its place is removed, so a
    key seen twice is kept once."""
    number = SYSCALL.get(platform.machine())
    if number is None:
        raise Unreadable(f"no bpf system call number for {platform.machine()}")
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    name = ctypes.create_string_buffer(path.encode())
    try:
        fd = bpf(libc, number, BPF_OBJ_GET, ObjGet(pathname=ctypes.addressof(name), file_flags=BPF_F_RDONLY))
    except OSError as e:
        raise Unreadable(f"{path}: {e.strerror}" + (" (no virtax network on this worker?)"
                                                    if e.errno == errno.ENOENT else ""))
    try:
        info = MapInfo()
        bpf(libc, number, BPF_OBJ_GET_INFO_BY_FD,
            InfoAttr(bpf_fd=fd, info_len=ctypes.sizeof(info), info=ctypes.addressof(info)))
        shape = (info.type, info.key_size, info.value_size, info.name.decode(errors="replace"))
        if shape != (BPF_MAP_TYPE_LRU_HASH, KEY.size, VALUE.size, "VIRTAX_LEFT"):
            raise Unreadable(f"{path} is type {shape[0]}, key {shape[1]} B, value {shape[2]} B, named {shape[3]!r}: "
                             f"not VIRTAX_LEFT as virtax 0.1.30 lays it out")
        key, following, value = (ctypes.create_string_buffer(16) for _ in range(3))
        seen, out, first = set(), [], True
        for _ in range(2 * info.max_entries + 2):
            try:
                bpf(libc, number, BPF_MAP_GET_NEXT_KEY,
                    Elem(map_fd=fd, key=0 if first else ctypes.addressof(key), value=ctypes.addressof(following)))
            except OSError as e:
                if e.errno == errno.ENOENT:
                    return out
                raise Unreadable(f"{path}: next key: {e.strerror}")
            first = False
            ctypes.memmove(key, following, 16)
            if key.raw in seen:
                continue
            try:
                bpf(libc, number, BPF_MAP_LOOKUP_ELEM,
                    Elem(map_fd=fd, key=ctypes.addressof(key), value=ctypes.addressof(value)))
            except OSError as e:
                if e.errno == errno.ENOENT:
                    continue
                raise Unreadable(f"{path}: lookup: {e.strerror}")
            seen.add(key.raw)
            out.append((key.raw, value.raw))
        raise Unreadable(f"{path}: the walk did not end after {2 * info.max_entries + 2} steps")
    finally:
        os.close(fd)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--worker", help="list only the flows carried for this address (an old worker's card)")
    p.add_argument("--pin", default=PIN)
    a = p.parse_args(argv)
    if a.worker:
        try:
            ipaddress.IPv4Address(a.worker)
        except ValueError:
            p.error(f"--worker {a.worker!r} is not an IPv4 address")
    try:
        entries = read_map(a.pin)
    except Unreadable as e:
        print(f"left_flows: {e}", file=sys.stderr)
        return 1
    now = time.clock_gettime_ns(time.CLOCK_MONOTONIC)   # bpf_ktime_get_ns's clock
    print(json.dumps({"pin": a.pin, "now": now, **report(entries, now, a.worker)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
