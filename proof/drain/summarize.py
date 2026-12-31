#!/usr/bin/env python3
"""Turns run.sh's logs into a table: for each round, when each machine became safe, and how many of the six
were safe 30, 60 and 120 seconds after the trigger. Usage: summarize.py RESULTS_DIR"""
import json
import statistics
import sys
from pathlib import Path

DEADLINES = (30, 60, 120)
FROM = "worker-0"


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


def spread(values):
    if not values:
        return "–"
    if len(values) == 1:
        return f"{values[0]:g}"
    return f"{statistics.mean(values):.1f} ({min(values):g}–{max(values):g}, n={len(values)})"


def main():
    res = Path(sys.argv[1])
    rounds = [r for r in (round_summary(d) for d in sorted(p for p in res.iterdir() if p.is_dir())) if r]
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
