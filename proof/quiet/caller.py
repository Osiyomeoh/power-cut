# Keeps a steady machine calling out, for the quiet round: live-round.sh puts this before the machine's counter
# (proof/drain/counter.py) and runs it as python3 -c PROGRAM NAME ADDRESS PORT.
#
# Two threads each keep one connection open to far_end.py at ADDRESS:PORT, outside the cluster. A connection says
# hello NAME SLOT N, sends a beat a second and waits up to ANSWER s for each answer, and after HOLD s says bye, waits
# for bye back, closes and opens the next. The second thread starts HOLD/2 s after the first, so at any moment one of
# the machine's connections has at least HOLD/2 s to run. A connection whose answer doesn't come is closed and
# counted broken, and the next opens a second later. The counts go to /dev/shm/caller; nothing goes to stdout, which
# is the counter's.


def _caller_start(argv, hold=60.0, beat=1.0, answer=10.0, out="/dev/shm/caller", stop=None):
    import os
    import socket
    import threading
    import time

    if len(argv) != 4:
        return []
    name, host, port = argv[1], argv[2], int(argv[3])
    counts, lock = {"opened": 0, "bye": 0, "broken": 0, "unreached": 0}, threading.Lock()

    def note(what, why=""):
        with lock:
            counts[what] += 1
            try:
                with open(out + ".new", "w") as f:
                    f.write(" ".join(f"{k} {v}" for k, v in counts.items()) + (f" last: {why}" if why else "") + "\n")
                os.replace(out + ".new", out)
            except OSError:
                pass

    def one(slot, n, state):
        with socket.create_connection((host, port), timeout=answer) as s, s.makefile("rb") as r:
            state["opened"] = True
            note("opened")
            s.sendall(f"hello {name} {slot} {n}\n".encode())
            end, seq = time.monotonic() + hold, 0
            while time.monotonic() < end:
                seq += 1
                s.sendall(f"beat {seq}\n".encode())
                got = r.readline()
                if got != f"ok {seq}\n".encode():
                    raise OSError(f"beat {seq} answered {got[:40]!r}")
                time.sleep(beat)
            s.sendall(b"bye\n")
            got = r.readline()
            if got != b"bye\n":
                raise OSError(f"bye answered {got[:40]!r}")

    def call(slot):
        time.sleep(slot * hold / 2)
        n = 0
        while not (stop and stop.is_set()):
            n += 1
            state = {"opened": False}
            try:
                one(slot, n, state)
                note("bye")
            except OSError as e:
                note("broken" if state["opened"] else "unreached", f"{slot}.{n}: {e}"[:120])
                time.sleep(1 if state["opened"] else 2)

    threads = [threading.Thread(target=call, args=(slot,), daemon=True) for slot in (0, 1)]
    for t in threads:
        t.start()
    return threads


if __name__ == "__main__":
    import sys as _caller_sys
    _caller_start(_caller_sys.argv)
