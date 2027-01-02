#!/usr/bin/env python3
"""The far end of the quiet round's outside connections: a TCP server outside the cluster, on the runner, that the
steady machines keep connections open to, and the record of how each connection ended.

Each steady machine runs caller.py beside its counter. A machine's connection leaves its worker from that worker's
card address, so the peer address here says which worker it leaves through. A connection still open when its
machine is moved live keeps the old worker's address: virtax carries it back out through the old worker
(left_flows.py). If the old worker is powered off first, the connection goes quiet here.

Usage: far_end.py --listen ADDRESS --port PORT --log FILE [--silent SECONDS]
The record, one JSON line per event, each with t (the runner's clock):
  start   listen, port, silent
  open    conn, peer, peer_port                                   a connection was accepted
  close   conn, peer, peer_port, machine, slot, n, opened, last, closed, beats, gap, end
          last: when the last line came; gap: the longest time between two reads, from the open on
  stop                                                            SIGTERM: the far end stopped
end is one of
  bye     the caller said bye, was answered, and the connection closed
  eof     the caller closed without bye (it gave up: an answer it waited for did not come)
  reset   a socket error (ECONNRESET, EPIPE)
  silent  nothing for --silent s: the path to the caller is gone
  wrong   a line that is not the protocol's
  open    still open when the far end was stopped
The protocol, one line each way: hello NAME SLOT N, then beat SEQ answered ok SEQ, then bye answered bye.
"""
import argparse
import json
import signal
import socket
import sys
import threading
import time


class Record:
    def __init__(self, path):
        self.f = open(path, "a", buffering=1)
        self.lock = threading.Lock()

    def write(self, event, **row):
        with self.lock:
            self.f.write(json.dumps({"t": round(time.time(), 3), "event": event, **row}) + "\n")

    def close(self):
        self.f.close()


def talk(sock, peer, conn, record, silent, stopping):
    """Serves one caller until its connection ends, then records the close."""
    opened = last = time.time()
    row = {"conn": conn, "peer": peer[0], "peer_port": peer[1], "machine": None, "slot": None, "n": None,
           "opened": round(opened, 3), "beats": 0, "gap": 0.0}
    record.write("open", conn=conn, peer=peer[0], peer_port=peer[1])
    sock.settimeout(silent)
    buf, end = b"", None
    try:
        while end is None:
            try:
                chunk = sock.recv(4096)
            except socket.timeout:
                end = "silent"
                break
            if not chunk:
                end = "eof"
                break
            now = time.time()
            row["gap"] = round(max(row["gap"], now - last), 3)
            last = now
            buf += chunk
            while b"\n" in buf and end is None:
                line, buf = buf.split(b"\n", 1)
                words = line.decode("ascii", "replace").split()
                if words[:1] == ["hello"] and len(words) == 4 and row["machine"] is None:
                    row["machine"], row["slot"], row["n"] = words[1], words[2], words[3]
                elif words[:1] == ["beat"] and len(words) == 2 and row["machine"] is not None:
                    row["beats"] += 1
                    sock.sendall(f"ok {words[1]}\n".encode())
                elif words == ["bye"] and row["machine"] is not None:
                    sock.sendall(b"bye\n")
                    end = "bye"
                else:
                    end, row["line"] = "wrong", line[:80].decode("ascii", "replace")
    except OSError:
        end = "reset"
    finally:
        sock.close()
    if stopping.is_set() and end != "bye":
        end = "open"
    record.write("close", **row, last=round(last, 3), closed=round(time.time(), 3), end=end)


def serve(srv, record, silent, stopping):
    """Accepts callers on srv, each in its own thread, until stopping is set (by SIGTERM). Then shuts each
    connection still open, so its thread records it as open, and returns."""
    live, lock, threads, conn = {}, threading.Lock(), [], 0
    srv.settimeout(0.5)

    def run(sock, peer, k):
        try:
            talk(sock, peer, k, record, silent, stopping)
        finally:
            with lock:
                live.pop(k, None)

    while not stopping.is_set():
        try:
            sock, peer = srv.accept()
        except socket.timeout:
            continue
        conn += 1
        with lock:
            live[conn] = sock
        t = threading.Thread(target=run, args=(sock, peer, conn), daemon=True)
        t.start()
        threads = [x for x in threads if x.is_alive()] + [t]
    with lock:
        for sock in live.values():
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
    for t in threads:
        t.join(timeout=5)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--listen", required=True)
    p.add_argument("--port", type=int, required=True)
    p.add_argument("--log", required=True)
    p.add_argument("--silent", type=float, default=30, help="seconds without a line before a connection is silent")
    a = p.parse_args(argv)

    stopping = threading.Event()
    srv = socket.create_server((a.listen, a.port), backlog=64)
    record = Record(a.log)
    record.write("start", listen=a.listen, port=a.port, silent=a.silent)
    signal.signal(signal.SIGTERM, lambda signum, frame: stopping.set())
    try:
        serve(srv, record, a.silent, stopping)
    finally:
        srv.close()
        record.write("stop")
        record.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
