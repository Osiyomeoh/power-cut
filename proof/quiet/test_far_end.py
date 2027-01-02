"""Tests for far_end.py and caller.py, run with: python3 -m unittest test_far_end (from proof/quiet)

Each test runs the far end on 127.0.0.1 at a free port, with a short silence, and talks to it through caller.py
(with a short hold) or a bare socket that breaks the protocol on purpose.
"""

import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import caller  # noqa: E402
import far_end as fe  # noqa: E402

SILENT = 1.0


def until(test, seconds=10.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        got = test()
        if got:
            return got
        time.sleep(0.05)
    return test()


class FarEnd(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)   # the caller may still be writing
        self.addCleanup(d.cleanup)
        self.dir, self.log = d.name, os.path.join(d.name, "far.jsonl")
        self.srv = socket.create_server(("127.0.0.1", 0))
        self.port = self.srv.getsockname()[1]
        self.record = fe.Record(self.log)
        self.stopping = threading.Event()
        self.server = threading.Thread(target=fe.serve, args=(self.srv, self.record, SILENT, self.stopping),
                                       daemon=True)
        self.server.start()
        self.addCleanup(self.stop)

    def stop(self):
        if not self.stopping.is_set():
            self.stopping.set()
            self.server.join(10)
            self.srv.close()
            self.record.close()

    def rows(self, event):
        with open(self.log) as f:
            return [r for r in map(json.loads, f) if r["event"] == event]

    def bare(self):
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        self.addCleanup(s.close)
        return s, s.makefile("rb")

    def test_a_caller_keeps_two_connections_each_ending_in_bye_and_the_live_ones_are_recorded_open_at_stop(self):
        out, done = os.path.join(self.dir, "caller"), threading.Event()
        threads = caller._caller_start(["-c", "b0", "127.0.0.1", str(self.port)], hold=0.4, beat=0.05, answer=2,
                                       out=out, stop=done)
        self.assertEqual(len(threads), 2)
        self.assertTrue(until(lambda: len([r for r in self.rows("close") if r["end"] == "bye"]) >= 4))
        self.stop()
        done.set()
        closes = self.rows("close")
        byes = [r for r in closes if r["end"] == "bye"]
        self.assertEqual({r["slot"] for r in byes}, {"0", "1"})
        self.assertTrue(all(r["machine"] == "b0" and r["peer"] == "127.0.0.1" and r["beats"] >= 3 for r in byes))
        self.assertEqual({r["end"] for r in closes} - {"bye", "open"}, set())
        self.assertEqual(len(closes), len(self.rows("open")))
        with open(out) as f:
            counts = f.read().split()
        self.assertEqual(counts[counts.index("broken") + 1], "0")

    def test_a_connection_that_goes_quiet_is_silent(self):
        s, r = self.bare()
        s.sendall(b"hello b0 0 1\nbeat 1\n")
        self.assertEqual(r.readline(), b"ok 1\n")
        got = until(lambda: self.rows("close"), SILENT + 5)
        self.assertEqual((got[0]["end"], got[0]["beats"], got[0]["machine"]), ("silent", 1, "b0"))
        self.assertGreaterEqual(got[0]["closed"] - got[0]["last"], SILENT - 0.1)

    def test_a_caller_that_closes_without_bye_is_eof(self):
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)   # no reader, so close closes it
        s.sendall(b"hello b1 1 3\n")     # no beat: an answer arriving after the close would draw a reset
        s.close()
        got = until(lambda: self.rows("close"))
        self.assertEqual((got[0]["end"], got[0]["slot"], got[0]["n"]), ("eof", "1", "3"))

    def test_a_line_outside_the_protocol_is_wrong(self):
        s, _ = self.bare()
        s.sendall(b"bye\n")           # bye before hello
        got = until(lambda: self.rows("close"))
        self.assertEqual((got[0]["end"], got[0]["line"]), ("wrong", "bye"))

    def test_the_longest_wait_between_lines_is_kept(self):
        s, r = self.bare()
        s.sendall(b"hello b0 0 1\nbeat 1\n")
        r.readline()
        time.sleep(0.6)
        s.sendall(b"beat 2\n")
        r.readline()
        s.sendall(b"bye\n")
        self.assertEqual(r.readline(), b"bye\n")
        got = until(lambda: self.rows("close"))
        self.assertEqual((got[0]["end"], got[0]["beats"]), ("bye", 2))
        self.assertGreaterEqual(got[0]["gap"], 0.55)


class Caller(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)   # the caller may still be writing
        self.addCleanup(d.cleanup)
        self.out = os.path.join(d.name, "caller")
        self.done = threading.Event()
        self.addCleanup(self.done.set)

    def counts(self):
        try:
            with open(self.out) as f:
                words = f.read().split()
        except OSError:
            return {}
        return {k: int(v) for k, v in zip(words[0:8:2], words[1:8:2])}

    def test_a_connection_whose_answer_does_not_come_is_counted_broken(self):
        srv = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(srv.close)
        held = []

        def mute():          # accepts and reads, never answers
            srv.settimeout(0.2)
            while not self.done.is_set():
                try:
                    held.append(srv.accept()[0])
                except socket.timeout:
                    pass
        threading.Thread(target=mute, daemon=True).start()
        self.addCleanup(lambda: [s.close() for s in held])
        caller._caller_start(["-c", "b0", "127.0.0.1", str(srv.getsockname()[1])], hold=0.4, beat=0.05,
                             answer=0.3, out=self.out, stop=self.done)
        got = until(lambda: self.counts().get("broken", 0) >= 2 and self.counts())
        self.assertGreaterEqual(got["opened"], 2)
        self.assertEqual(got["bye"], 0)

    def test_no_far_end_is_unreached_not_broken(self):
        s = socket.create_server(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        caller._caller_start(["-c", "b0", "127.0.0.1", str(port)], hold=0.4, beat=0.05, answer=0.3, out=self.out,
                             stop=self.done)
        got = until(lambda: self.counts().get("unreached", 0) >= 1 and self.counts())
        self.assertEqual((got["opened"], got["broken"]), (0, 0))

    def test_without_a_name_address_and_port_it_starts_nothing(self):
        self.assertEqual(caller._caller_start(["-c"]), [])


if __name__ == "__main__":
    unittest.main()
