"""Tests for left_flows.py, run with: python3 -m unittest test_left_flows (from proof/quiet)

The decoding is checked against entries packed the way virtax 0.1.30's FlowKey and Left are laid out. The walk of a
real pinned map needs root on Linux with a bpf file system: that test makes its own map named VIRTAX_LEFT, fills it
and reads it back, and is skipped anywhere else (it runs in the dry-run container, not on the CI runner).
"""

import contextlib
import ctypes
import io
import ipaddress
import json
import os
import platform
import struct
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import left_flows as lf  # noqa: E402

S = 1_000_000_000


def key(machine, caller, machine_port, caller_port, protocol=6):
    return struct.pack("=4s4s2s2sB3x", ipaddress.IPv4Address(machine).packed, ipaddress.IPv4Address(caller).packed,
                       machine_port.to_bytes(2, "big"), caller_port.to_bytes(2, "big"), protocol)


def value(worker, until):
    return struct.pack("=4s4xQ", ipaddress.IPv4Address(worker).packed, until)


class Layout(unittest.TestCase):
    def test_key_and_value_are_16_bytes_as_in_virtax(self):
        self.assertEqual((lf.KEY.size, lf.VALUE.size), (16, 16))

    def test_an_entry_decodes_to_its_addresses_ports_protocol_and_time_left(self):
        now = 1000 * S
        row = lf.decode(key("10.42.0.5", "198.18.0.1", 40001, 7070), value("10.10.0.21", now + 90 * S), now)
        self.assertEqual(row, {"worker": "10.10.0.21", "machine": "10.42.0.5", "machine_port": 40001,
                               "caller": "198.18.0.1", "caller_port": 7070, "protocol": "tcp", "left": 90.0,
                               "live": True})

    def test_ports_are_read_big_endian(self):
        row = lf.decode(key("10.0.0.1", "10.0.0.2", 0x1234, 0xABCD, 17), value("10.0.0.3", 1), 0)
        self.assertEqual((row["machine_port"], row["caller_port"], row["protocol"]), (0x1234, 0xABCD, "udp"))


class Report(unittest.TestCase):
    def setUp(self):
        self.now = 5000 * S
        self.entries = [
            (key("10.42.0.5", "198.18.0.1", 40001, 7070), value("10.10.0.21", self.now + 30 * S)),
            (key("10.42.0.5", "198.18.0.1", 40002, 7070), value("10.10.0.21", self.now + 2 * S)),
            (key("10.42.0.6", "198.18.0.1", 40003, 7070), value("10.10.0.20", self.now + 600 * S)),
            (key("10.42.0.5", "198.18.0.1", 40004, 7070), value("10.10.0.21", self.now)),        # due now: gone
            (key("10.42.0.5", "198.18.0.1", 40005, 7070), value("10.10.0.21", self.now - S)),    # past
        ]

    def test_only_entries_whose_deadline_is_ahead_count(self):
        r = lf.report(self.entries, self.now)
        self.assertEqual((r["entries"], r["live"]), (5, 3))
        self.assertEqual(r["by_worker"], {"10.10.0.21": 2, "10.10.0.20": 1})

    def test_flows_are_those_carried_for_the_worker_asked_about(self):
        r = lf.report(self.entries, self.now, "10.10.0.21")
        self.assertEqual(sorted(f["machine_port"] for f in r["flows"]), [40001, 40002])
        self.assertTrue(all("live" not in f for f in r["flows"]))

    def test_an_empty_map_carries_nothing(self):
        self.assertEqual(lf.report([], self.now, "10.10.0.21"),
                         {"entries": 0, "live": 0, "by_worker": {}, "flows": []})


class Command(unittest.TestCase):
    def test_a_map_that_is_not_there_is_an_error_not_zero_flows(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()) as out:
            code = lf.main(["--pin", os.path.join(tempfile.gettempdir(), "no-such-virtax-map")])
        self.assertEqual(code, 1)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("left_flows:", err.getvalue())

    def test_a_worker_that_is_not_an_address_is_refused(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            lf.main(["--worker", "worker-1"])


# -------------------------------------------------------------------- a real pinned map (root on Linux only)
BPF_MAP_CREATE, BPF_MAP_UPDATE_ELEM, BPF_OBJ_PIN = 0, 2, 6


class MapCreate(ctypes.Structure):
    _fields_ = [("map_type", ctypes.c_uint32), ("key_size", ctypes.c_uint32), ("value_size", ctypes.c_uint32),
                ("max_entries", ctypes.c_uint32), ("map_flags", ctypes.c_uint32), ("inner_map_fd", ctypes.c_uint32),
                ("numa_node", ctypes.c_uint32), ("map_name", ctypes.c_char * 16), ("rest", ctypes.c_uint8 * 84)]


def bpf_fs():
    """A bpf file system mount point this process can pin in, or None."""
    if platform.system() != "Linux" or os.geteuid() != 0 or platform.machine() not in lf.SYSCALL:
        return None
    try:
        with open("/proc/mounts") as f:
            mounts = [line.split()[1] for line in f if line.split()[2] == "bpf"]
    except OSError:
        return None
    return mounts[0] if mounts else None


@unittest.skipUnless(bpf_fs(), "needs root on Linux with a bpf file system mounted")
class PinnedMap(unittest.TestCase):
    def make(self, name, key_size=16, value_size=16, entries=()):
        libc = ctypes.CDLL(None, use_errno=True)
        libc.syscall.restype = ctypes.c_long
        number = lf.SYSCALL[platform.machine()]
        fd = lf.bpf(libc, number, BPF_MAP_CREATE,
                    MapCreate(map_type=lf.BPF_MAP_TYPE_LRU_HASH, key_size=key_size, value_size=value_size,
                              max_entries=64, map_name=name.encode()))
        try:
            for k, v in entries:
                kb, vb = ctypes.create_string_buffer(k, len(k)), ctypes.create_string_buffer(v, len(v))
                lf.bpf(libc, number, BPF_MAP_UPDATE_ELEM,
                       lf.Elem(map_fd=fd, key=ctypes.addressof(kb), value=ctypes.addressof(vb)))
            path = os.path.join(bpf_fs(), f"test-left-{os.getpid()}-{name}")
            p = ctypes.create_string_buffer(path.encode())
            lf.bpf(libc, number, BPF_OBJ_PIN, lf.ObjGet(pathname=ctypes.addressof(p), bpf_fd=fd))
        finally:
            os.close(fd)
        self.addCleanup(os.unlink, path)
        return path

    def test_a_pinned_map_is_read_back_whole_and_the_command_prints_the_flows_for_one_worker(self):
        now = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
        entries = [(key("10.42.0.5", "198.18.0.1", 40000 + i, 7070), value("10.10.0.21", max(0, now + (i - 2) * 60 * S)))
                   for i in range(10)]
        path = self.make("VIRTAX_LEFT", entries=entries)
        self.assertEqual(sorted(lf.read_map(path)), sorted(entries))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(lf.main(["--pin", path, "--worker", "10.10.0.21"]), 0)
        doc = json.loads(out.getvalue())
        self.assertEqual((doc["entries"], doc["live"]), (10, 7))     # i = 0, 1, 2 are due or past
        self.assertEqual(sorted(f["machine_port"] for f in doc["flows"]), list(range(40003, 40010)))

    def test_a_map_laid_out_otherwise_is_refused(self):
        path = self.make("VIRTAX_LEFT", value_size=24)
        with self.assertRaisesRegex(lf.Unreadable, "not VIRTAX_LEFT"):
            lf.read_map(path)
        other = self.make("VIRTAX_FLOWS")
        with self.assertRaisesRegex(lf.Unreadable, "not VIRTAX_LEFT"):
            lf.read_map(other)


if __name__ == "__main__":
    unittest.main()
