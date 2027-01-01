#!/usr/bin/env python3
"""Turns run.sh's logs into a table: for each round, when each machine became safe, and how many of the six
were safe 30, 60 and 120 seconds after the trigger. Usage: summarize.py RESULTS_DIR"""
import json
import re
import statistics
import sys
from pathlib import Path

DEADLINES = (30, 60, 120)
FROM = "worker-0"
# a line of run.sh's counter program: tag, count, hash at the start, hash now or "-"
COUNTER = re.compile(r"\b([0-9a-f]{8}) (\d+) ([0-9a-f]{16}) (-|[0-9a-f]{16})\s*$")


def lines(path):
    if not path.exists():
        return []
    return [line for line in path.read_text().splitlines() if line.strip()]


def jsonl(path):
    out = []
    for line in lines(path):
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return out


def safe_in(m):
    phase = str(m.get("phase") or "").lower()
    if phase == "hibernated":
        return "hibernated"
    on = m.get("on")
    if phase == "running" and on and on != FROM and not m.get("moving") and not m.get("arriving"):
        return f"moved to {on}"
    return None


def round_summary(d):
    machines = [line.split("\t") for line in lines(d / "machines.tsv")]
    events = jsonl(d / "events.jsonl")
    trigger = next((e["t"] for e in events if e["event"].startswith("trigger")), None)
    if not machines or trigger is None:
        return None
    ids = {m[1]: m[0] for m in machines}
    safe = {name: None for name, _, _ in machines}
    how = {name: "" for name, _, _ in machines}
    called_off = {name: "" for name, _, _ in machines}
    for snap in jsonl(d / "snapshots.jsonl"):
        for m in ((snap.get("list") or {}).get("machines") or []):
            name = ids.get(m.get("id"))
            if not name:
                continue
            if m.get("called_off") and not called_off[name]:
                called_off[name] = str(m["called_off"].get("why", m["called_off"]))[:80]
            way = safe_in(m)
            if way and snap["t"] >= trigger and safe[name] is None:
                safe[name], how[name] = (snap["t"] - trigger) / 1000, way
    acts = [line.split("\t") for line in lines(d / "actions.tsv")]
    for verb, name, start, end, result in acts:
        if verb == "hibernate" and result == "ok" and name in safe:
            t = (int(end) - trigger) / 1000
            if safe[name] is None or t < safe[name]:
                safe[name], how[name] = t, "hibernated"
    # run.sh stops the poller as soon as its own check sees every machine safe, so the last machine to finish
    # can be missing from the snapshots. That check is the ground truth: use its time as an upper bound.
    all_safe_t = next((e["t"] for e in events if e["event"] == "all-safe"), None)
    if all_safe_t is not None:
        for name in safe:
            if safe[name] is None:
                safe[name], how[name] = (all_safe_t - trigger) / 1000, "safe by the all-safe check (upper bound)"
    wakes = [(name, (int(end) - int(start)) / 1000, result) for verb, name, start, end, result in acts if verb == "wake"]
    counts = {t: sum(1 for v in safe.values() if v is not None and v <= t) for t in DEADLINES}
    done = [v for v in safe.values() if v is not None]
    return {
        "round": d.name,
        "kind": d.name.split("-", 1)[1],
        "machines": [(n, mem, safe[n], how[n], called_off[n]) for n, _, mem in machines],
        "counts": counts,
        "all_safe": max(done) if len(done) == len(machines) else None,
        "events": [(round((e["t"] - trigger) / 1000, 1), e["event"]) for e in events],
        "wakes": wakes,
    }


def counter_lines(path):
    """NAME<tab>line files written by run.sh's counter_lines: {name: [(tag, count, first hash, hash now)]}"""
    out = {}
    for line in lines(path):
        name, _, text = line.partition("\t")
        m = COUNTER.search(text)
        if m:
            out.setdefault(name, []).append((m[1], int(m[2]), m[3], m[4]))
    return out


# run.sh's trace after each read: "# logs: exit 0, 1 lines" or "# exec: exit 0, 1 lines"
READ = re.compile(r"^# (logs|exec): exit (\d+), (\d+) lines$")


def reads(paths):
    """How the reads went, by way: {"logs": [reads, reads that gave a counter line], ...}, from the traces. A read's
    lines come just before its trace, and a line of the counter's start report is not a counter line."""
    out = {"logs": [0, 0], "exec": [0, 0]}
    for path in paths:
        got = {}
        for line in lines(path):
            name, _, text = line.partition("\t")
            m = READ.match(text.strip())
            if m:
                out[m[1]][0] += 1
                out[m[1]][1] += bool(got.pop(name, False))
            else:
                got[name] = got.get(name, False) or bool(COUNTER.search(text))
    return out


# the counter's report of its start, kept in /dev/shm/counter: "TAG 0 started rng=ready", then
# "TAG 0 filled 32/192 MiB at 4.1 s rng=ready", then "TAG 0 ready after 5.0 s rng=ready"
START = re.compile(r"\b[0-9a-f]{8} 0 (started|filled \d+/\d+ MiB at [\d.]+ s|ready after ([\d.]+) s) rng=(\S+)")


def start_up(paths):
    """{name: (seconds to ready or None, the last thing its start said, rng)} from ready.tsv and before.tsv"""
    out = {}
    for path in paths:
        for line in lines(path):
            parts = line.split("\t")
            name, text = parts[-2] if len(parts) == 3 else parts[0], parts[-1]
            for m in START.finditer(text):
                said = m[0].split(" ", 2)[2].rsplit(" rng=", 1)[0]
                out[name] = (float(m[2]) if m[2] else None, said, m[3])
    return out


def memory_check(name, before, woke, after):
    """Did the machine come back with the memory it had? Returns (verdict, count before, last count after)."""
    if not before.get(name):
        return "no line before", None, None
    # A read can give lines out of order (the file keeps the last line, then the last line with a hash), so the
    # count a read saw is the highest it gave, never its last line's.
    tag, n0, first, _ = max(before[name], key=lambda x: x[1])
    seen = after.get(name, [])
    # A machine that started again from its disk counts from 1 under a new tag, so look at every line first.
    if any(x[0] != tag for x in seen):
        return "started again (new tag)", n0, max(x[1] for x in seen)
    nw = max(x[1] for x in woke[name]) if woke.get(name) else n0
    new = [x for x in seen if x[1] > nw]  # written after the wake was seen
    if not new:
        return "no line after the wake", n0, None
    n1 = max(x[1] for x in new)
    hashes = [x[3] for x in new if x[3] != "-"]
    if not hashes:
        return "no hash after the wake", n0, n1
    if any(x[2] != first for x in new) or any(h != first for h in hashes):
        return "memory changed", n0, n1
    return "kept", n0, n1


def off_wake(d, r):
    """Extra facts for an off-wake round, from the files only that round writes."""
    names = [m[0] for m in r["machines"]]
    before, woke, after = (counter_lines(d / f) for f in ("before.tsv", "woke.tsv", "after.tsv"))
    # run.sh names a machine ROUND-NAME, such as off-wake-idle-a
    prefix = r["kind"] + "-"
    where = {}
    for line in lines(d / "after-wake.tsv"):
        full, phase, on = (line.split("\t") + ["", ""])[:3]
        where[full[len(prefix):] if full.startswith(prefix) else full] = [phase, on]
    ev = {e: t for t, e in r["events"]}

    def at(prefix):
        return next((t for t, e in r["events"] if e.startswith(prefix)), None)

    rows = []
    for name in names:
        verdict, n0, n1 = memory_check(name, before, woke, after)
        wake = next((s for n, s, res in r["wakes"] if n == name and res == "ok"), None)
        phase, on = where.get(name, ["", ""])[:2]
        rows.append({"machine": name, "how": next((m[3] for m in r["machines"] if m[0] == name), ""),
                     "phase_after": phase, "on_after": on, "wake_s": wake, "count": (n0, n1), "memory": verdict})
    off, on_at, alive, ssh = at("worker-0-off"), at("power-on"), at("worker-0-alive"), at("worker-0-ssh")
    seen = at("worker-0-seen-")
    since = (lambda a, b: round(a - b, 1) if a is not None and b is not None else None)
    return {
        "rows": rows,
        "all_off_w0": ev.get("all-safe"),
        "w0_off": off,
        "woken": ev.get("woken"),
        # how long the cluster went on calling worker-0 alive after it was off
        "w0_seen_gone": since(seen, off),
        "w0_ssh": since(ssh, on_at),
        # "alive" is a new reading only if the cluster had seen worker-0 gone before the power-on
        "w0_back": since(alive, on_at) if seen is not None else None,
        "health_while_off": next((e[len("worker-0-health-"):] for _, e in r["events"] if e.startswith("worker-0-health-")), ""),
        "reads": reads(d / f for f in ("before.tsv", "woke.tsv", "after.tsv")),
        "start": start_up([d / "ready.tsv", d / "before.tsv"]),
        "ready_event": next((e for _, e in r["events"] if e.startswith("counters-")), None),
        "hashed_event": next((e for _, e in r["events"] if e == "hashed-after-wake" or e.startswith("not-hashed-")), None),
    }


# A machine whose counter could not be read before the trigger shows nothing about its memory either way
UNCHECKED = "no line before"


def round_verdict(o):
    """pass, fail, or not decided (the harness could not read a counter before the trigger)"""
    idle = [x for x in o["rows"] if x["machine"].startswith("idle")]
    placed = (o["w0_off"] is not None and all(x["wake_s"] is not None for x in idle)
              and all(x["phase_after"] == "running" and x["on_after"] == "worker-1" for x in idle))
    if not placed:
        return "fail"
    if any(x["memory"] == UNCHECKED for x in o["rows"]):
        return "not decided"
    return "pass" if all(x["memory"] == "kept" for x in o["rows"]) else "fail"


def print_off_wake(rounds):
    ow = [r for r in rounds if r["kind"] == "off-wake" and r.get("off_wake")]
    if not ow:
        return
    print("\n## Quiet servers off: kill test 1 (off-wake)\n")
    print("Worker-0 is emptied (idle machines hibernated, busy ones drained to worker-1), powered off, and the idle")
    print("machines are woken while it is off. Memory kept = same tag, the count goes on, same hash of 192 MiB.\n")
    print("| Round | All off worker-0 at (s) | Worker-0 off at (s) | Idle woke on | Wake each (s) | Memory kept | "
          "Cluster saw worker-0 gone after (s) | Worker-0 ssh after power-on (s) | Worker-0 alive after power-on (s) | Round |")
    print("|---|---|---|---|---|---|---|---|---|---|")
    verdicts = []
    for r in ow:
        o = r["off_wake"]
        idle = [x for x in o["rows"] if x["machine"].startswith("idle")]
        ons = sorted({x["on_after"] or "?" for x in idle})
        wakes = [x["wake_s"] for x in idle if x["wake_s"] is not None]
        kept = sum(1 for x in o["rows"] if x["memory"] == "kept")
        verdicts.append(round_verdict(o))
        dash = (lambda v: "–" if v is None else v)
        print(f"| {r['round']} | {o['all_off_w0']} | {o['w0_off']} | {', '.join(ons)} | {spread(wakes)} | "
              f"{kept} of {len(o['rows'])} | {dash(o['w0_seen_gone'])} | {dash(o['w0_ssh'])} | {dash(o['w0_back'])} | "
              f"{verdicts[-1]} |")
    print("\n**Rule (GATES.md, set before the run):** pass if, in each of 3 rounds, every idle machine wakes on worker-1")
    print("while worker-0 is off, and all six keep their memory. Fail if a machine needs worker-0 to wake, or wakes")
    print("without its memory. A round where a counter could not be read before the trigger shows nothing about")
    print("memory, so it is not decided, and a pass needs 3 decided rounds.")
    checked = sum(1 for v in verdicts if v == "pass")
    if "fail" in verdicts:
        result = "FAIL"
    elif checked >= 3 and all(v == "pass" for v in verdicts):
        result = "PASS"
    else:
        result = f"NOT DECIDED ({checked} of 3 rounds passed with their memory checked)"
    print(f"\n**Result: {result}** over {len(ow)} round(s).")
    for r in ow:
        print(f"\n### {r['round']}: each machine\n")
        print("| Machine | Left worker-0 | After the wake | Wake (s) | Count before → after | Memory |")
        print("|---|---|---|---|---|---|")
        for x in r["off_wake"]["rows"]:
            n0, n1 = x["count"]
            wake = "–" if x["wake_s"] is None else f"{x['wake_s']:.1f}"
            print(f"| {x['machine']} | {x['how']} | {x['phase_after']} on {x['on_after'] or '?'} | "
                  f"{wake} | {'–' if n0 is None else n0} → {'–' if n1 is None else n1} | {x['memory']} |")
        print(f"\nWorker-0 health while off, at the memory check: {r['off_wake']['health_while_off'] or 'unknown'}")
        rd = r["off_wake"]["reads"]
        print(f"\nCounter reads that gave a line: by the log {rd['logs'][1]} of {rd['logs'][0]}, "
              f"by exec of the counter's file {rd['exec'][1]} of {rd['exec'][0]}")
        print_start(r["off_wake"])


def print_start(o):
    """How the counters' start went, by their own clock, and whether the harness saw a hash after the wake."""
    names = [x["machine"] for x in o["rows"]]
    st = o["start"]
    if not st:
        print("\nCounter start: no counter reported its start (a run before the start report, or none could be read)")
        return
    ready = [st[n][0] for n in names if n in st and st[n][0] is not None]
    pool = sum(1 for n in names if n in st and st[n][2] == "ready")
    late = [f"{n} (last said: {st[n][1]})" if n in st else f"{n} (said nothing)"
            for n in names if n not in st or st[n][0] is None]
    print(f"\nCounter start, by its own clock: ready on {len(ready)} of {len(names)}, after {spread(ready)} s; "
          f"the kernel's random pool was ready at its start on {pool} of {len(names)}"
          + (f". Not ready: {'; '.join(late)}" if late else ""))
    waited = {None: "not waited for", "hashed-after-wake": "every machine had one"}
    print(f"\nA hash taken after the wake: {waited.get(o['hashed_event'], o['hashed_event'])}"
          f"; before the trigger the harness saw {o['ready_event'] or 'no ready event'}")


def spread(values):
    if not values:
        return "–"
    if len(values) == 1:
        return f"{values[0]:g}"
    return f"{statistics.mean(values):.1f} ({min(values):g}–{max(values):g}, n={len(values)})"


def main():
    res = Path(sys.argv[1])
    rounds = []
    for d in sorted(p for p in res.iterdir() if p.is_dir()):
        r = round_summary(d)
        if r and r["kind"] == "off-wake":
            r["off_wake"] = off_wake(d, r)
        if r:
            rounds.append(r)
    print("# Drain kill test: results\n")
    print("Safe = running on another worker, or hibernated (memory in the pool). Times are seconds after the trigger.\n")
    print("## By kind of round\n")
    print("| Round | " + " | ".join(f"Safe by {t} s (of 6)" for t in DEADLINES) + " | All six safe at (s) |")
    print("|---|" + "---|" * (len(DEADLINES) + 1))
    for kind in dict.fromkeys(r["kind"] for r in rounds):
        rs = [r for r in rounds if r["kind"] == kind]
        cells = [spread([r["counts"][t] for r in rs]) for t in DEADLINES]
        alls = [r["all_safe"] for r in rs if r["all_safe"] is not None]
        missed = sum(1 for r in rs if r["all_safe"] is None)
        print(f"| {kind} | " + " | ".join(cells) + f" | {spread(alls)}" + (f", {missed} never" if missed else "") + " |")
    print_off_wake(rounds)
    for r in rounds:
        print(f"\n## {r['round']}\n")
        print("| Machine | Memory | Safe at (s) | How | Called off |")
        print("|---|---|---|---|---|")
        for name, mem, t, how, off in r["machines"]:
            print(f"| {name} | {mem} | {'not safe' if t is None else f'{t:.1f}'} | {how} | {off} |")
        print("\nEvents: " + "; ".join(f"{t} s {e}" for t, e in r["events"]))
        if r["wakes"]:
            print("\nWake after power back: " + "; ".join(f"{n} {s:.1f} s {res_}" for n, s, res_ in r["wakes"]))
    json.dump(rounds, open(res / "summary.json", "w"), indent=1, default=str)


if __name__ == "__main__":
    main()
