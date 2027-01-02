#!/usr/bin/env python3
"""Judges one quiet round (proof/quiet/live-round.sh) from its records, and writes results.tsv and summary.md.
Usage: round_summary.py ROUND_DIR. Exits 1 if a check fails.

The round's records: round.json (its settings), controller.jsonl (the controller's record), wakes.jsonl (the
requester's wakes), snapshots.jsonl (vx node list and vx machine list every few seconds, taken by the round, not the
controller), before.tsv and after.tsv (each machine's counter, read before the first day and on the last day before
its machines are hibernated).

Every row one tick of the controller writes carries that tick's time, so the order of the controller's own steps is
read from the record's line order, never from its times. Times compare it with the wakes and the snapshots, which
come from other processes on the same host.

  switched-off  each power-off came after an exclude, the moves and hibernations the controller planned, and a
                drain, in that order, with the worker drained and no machine on it as the controller read it
  off-seen      the cluster agrees: the first snapshot after each power-off shows the worker drained with no machine
                on it, and no snapshot shows a machine on it until the controller includes it again
  switched-on   each power-on was followed by up, then undrain and include, then serving, in that order, and the
                controller moved nothing onto it before it was serving
  kept-only     no wake and no move went to a worker between its power-off and the include that put it back, and
                for each the cluster showed the worker alive, serving and included in the snapshot just before or
                just after it (a wake a second after an include can fall between two snapshots)
  wakes-done    every wake the requester asked for ended, once each, with the machine woken
  memory        every machine's counter kept its tag, counted on, and hashed its memory to the same value
  boot          at least one boot was measured: power-on to serving and included, which is the controller's L
  ahead         (wake-ahead) on each day after the first, a worker switched off since the last rise was back and
                serving before the rise, and every wake had room at once
  reactive      (reactive) on some day after the first, a wake waited on a boot
  connections   (ahead, reactive: the controller waits up to carry_wait for carried connections) a steady machine's
                connection to the far end (far_end.py, outside the cluster) was carried: it went on leaving through
                the old worker's card after the cluster showed its machine on the new worker; every connection through
                a worker closed before that worker's power-off; the controller read the carried connections from the
                new worker's map and cut none; and every connection ended in bye (or was open when the round ended)
  cut           (drain-only: carry_wait 0, the power-off as virtax's drain alone allows it) the contrast: a carried
                connection was open through the worker when it was powered off and went quiet then, the controller's
                power-off noted the cut, and every connection that was not carried ended in bye or was open at the end

The far end's record is far.jsonl. A round without one (before the far end was added) gets a note, not a check.
"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "drain"))
sys.path.insert(0, str(HERE))
from summarize import counter_lines  # noqa: E402  the counter's lines are read in one place
from controller import read_machines, read_workers  # noqa: E402  and vx's lists in one place

NEAR = 30        # a snapshot this many seconds from a moment stands for the cluster at that moment
NO_WAIT = 5      # a wake asked within this many seconds of being requested had room at once
WAITED = 10      # a wake that waited this long waited on a boot
INF = float("inf")


BROKEN = ("eof", "reset", "silent", "wrong", "unknown")    # a connection's end other than bye, or open at the end


class Round:
    def __init__(self, meta, events, wakes, snapshots, before, after, ticks=None, unreadable=None, far=None):
        self.meta, self.events, self.wakes, self.snapshots = meta, events, wakes, snapshots
        self.before, self.after = before, after
        self.ticks = ticks or []
        self.unreadable = unreadable or {}
        self.far = far or []


def jsonl(path, unreadable):
    out = []
    if not path.exists():
        return out
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            unreadable[path.name] = unreadable.get(path.name, 0) + 1
    return out


def load(d):
    d = Path(d)
    unreadable = {}
    meta = json.loads((d / "round.json").read_text())
    rows = jsonl(d / "controller.jsonl", unreadable)
    events = [r for r in rows if r.get("event") != "tick"]      # in the record's order, not sorted
    ticks = [r for r in rows if r.get("event") == "tick"]
    wakes = jsonl(d / "wakes.jsonl", unreadable)
    snapshots = sorted(jsonl(d / "snapshots.jsonl", unreadable), key=lambda s: s["t"])
    far = jsonl(d / "far.jsonl", unreadable)
    return Round(meta, events, wakes, snapshots, counter_lines(d / "before.tsv"), counter_lines(d / "after.tsv"),
                 ticks, unreadable, far)


# -------------------------------------------------------------------- the snapshots
def workers_in(snap):
    return read_workers(snap.get("nodes") or {})


def usable(snap, w):
    got = workers_in(snap).get(w)
    return bool(got and got.usable)


def state(snap, w):
    if snap is None:
        return "no snapshot"
    got = workers_in(snap).get(w)
    return f"{got.health}, {got.membership}, {got.placement}" if got else "not listed"


def machines_on(snap, w):
    """The machines the snapshot shows taking room on w: running, or on their way to running."""
    return sorted(m.name or m.id for m in read_machines(snap.get("machines") or {}).values()
                  if m.on == w and m.holds_room)


def snapshot_before(rnd, t):
    got = None
    for s in rnd.snapshots:
        if s["t"] > t:
            break
        got = s
    return got if got is not None and t - got["t"] <= NEAR else None


def snapshot_after(rnd, t):
    got = next((s for s in rnd.snapshots if s["t"] >= t), None)
    return got if got is not None and got["t"] - t <= NEAR else None


# -------------------------------------------------------------------- the controller's record
def rel(rnd, t):
    return f"+{t - rnd.meta['t0']:.0f} s"


def rows(rnd, event, w=None, start=0, end=None):
    """(position, row) for the controller's rows of this kind from start up to end, in the record's order."""
    end = len(rnd.events) if end is None else end
    return [(i, e) for i, e in enumerate(rnd.events[start:end], start)
            if e["event"] == event and (w is None or e.get("worker") == w)]


def acts(rnd, verb, args=None, start=0, end=None):
    return [(i, e) for i, e in rows(rnd, "vx", None, start, end)
            if e.get("verb") == verb and (args is None or e.get("args") == args)]


def moves_onto(rnd, w, start=0, end=None):
    return [(i, e) for i, e in acts(rnd, "move", None, start, end) if e["args"][1:2] == [w]]


def first(found):
    return found[0] if found else None


def offs(rnd):
    """Each time a worker was switched off: its worker, power-off, the next power-on and the include after that
    (when it was back in use), each (position, row) or None."""
    out = []
    for i, off in rows(rnd, "power-off"):
        w = off["worker"]
        on = first(rows(rnd, "power-on", w, i + 1))
        back = first(acts(rnd, "include", [w], on[0] + 1)) if on else None
        out.append({"worker": w, "off": (i, off), "on": on, "back": back})
    return out


def out_of_use(rnd, w, t):
    """The switch-off of w that t falls in, from its power-off to the include that put it back, or None."""
    for s in offs(rnd):
        if s["worker"] == w and s["off"][1]["t"] <= t < (s["back"][1]["t"] if s["back"] else INF):
            return s
    return None


def boots(rnd):
    """(worker, (position, power-on), (position, serving) or None) for every power-on."""
    return [(on["worker"], (i, on), first(rows(rnd, "serving", on["worker"], i + 1)))
            for i, on in rows(rnd, "power-on")]


def asked(wake):
    return wake["requested"] + wake["waited"]


def done(rnd):
    return [w for w in rnd.wakes if w.get("rc") == 0 and "requested" in w]


def rise(rnd, day):
    return rnd.meta["t0"] + day * rnd.meta["day"] + rnd.meta["rise"]


# -------------------------------------------------------------------- the checks
def check_switched_off(rnd):
    if not offs(rnd):
        return "fail", "no worker was switched off"
    bad, seen = [], []
    for s in offs(rnd):
        w, (j, off) = s["worker"], s["off"]
        where = f"{w} at {rel(rnd, off['t'])}"
        empty = first(rows(rnd, "empty", w, 0, j)[-1:])
        if empty is None:
            bad.append(f"{where}: no emptying before it")
            continue
        i, e = empty
        why = []
        if rows(rnd, "stopped", w, i, j):
            why.append("its emptying was stopped")
        ex, dr = first(acts(rnd, "exclude", [w], i, j)), first(acts(rnd, "drain", [w], i, j))
        if ex is None:
            why.append("no exclude")
        if dr is None:
            why.append("no drain")
        if ex and dr:
            x, d = ex[0], dr[0]
            if d < x:
                why.append("drained before it was excluded")
            for mid, k in e.get("moves", []):
                if not acts(rnd, "move", [mid, k], x, d):
                    why.append(f"the move of {mid} to {k} not done between the exclude and the drain")
            for mid in e.get("idle", []):
                if not acts(rnd, "hibernate", [mid], x, d):
                    why.append(f"{mid} not hibernated between the exclude and the drain")
            if moves_onto(rnd, w, x, j):
                why.append("a machine moved onto it while it was emptying")
        if off.get("membership") != "drained":
            why.append(f"membership {off.get('membership')!r}")
        if off.get("machines") != 0:
            why.append(f"{off.get('machines')} machines on it")
        if why:
            bad.append(f"{where}: " + "; ".join(why))
        else:
            seen.append((w, len(e.get("moves", [])), len(e.get("idle", []))))
    if bad:
        return "fail", " | ".join(bad)
    names = sorted({w for w, _, _ in seen})
    counts = ", ".join(f"{m} moves" + (f" and {h} hibernations" if h else "") for _, m, h in seen)
    return "pass", (f"{' and '.join(names)} switched off {len(seen)} times, each after exclude, its moves "
                    f"({counts}) and drain, drained and with no machine on it")


def check_off_seen(rnd):
    if not offs(rnd):
        return "fail", "no worker was switched off"
    bad, during = [], 0
    for s in offs(rnd):
        w, off = s["worker"], s["off"][1]
        where = f"{w} at {rel(rnd, off['t'])}"
        snap = snapshot_after(rnd, off["t"])
        if snap is None:
            bad.append(f"{where}: no snapshot in the {NEAR} s after the power-off")
        else:
            got = workers_in(snap).get(w)
            if not got or got.membership != "drained":
                bad.append(f"{where}: the cluster showed it {state(snap, w)}")
            if machines_on(snap, w):
                bad.append(f"{where}: the cluster showed {', '.join(machines_on(snap, w))} on it")
        end = s["back"][1]["t"] if s["back"] else INF
        for snap in rnd.snapshots:
            if off["t"] < snap["t"] < end:
                during += 1
                if machines_on(snap, w):
                    bad.append(f"{w} out of use, at {rel(rnd, snap['t'])}: {', '.join(machines_on(snap, w))} on it")
    if bad:
        return "fail", " | ".join(dict.fromkeys(bad))
    return "pass", (f"{len(offs(rnd))} power-offs, each with the cluster showing the worker drained and empty "
                    f"just after; {during} snapshots until it was back in use, none with a machine on it")


def check_switched_on(rnd):
    bad = []
    for w, (i, on), serving in boots(rnd):
        where = f"{w} powered on at {rel(rnd, on['t'])}"
        if serving is None:
            bad.append(f"{where}: never serving and included")
            continue
        j = serving[0]
        up = first(rows(rnd, "up", w, i, j))
        un, inc = acts(rnd, "undrain", [w], i, j), acts(rnd, "include", [w], i, j)
        why = []
        if up is None:
            why.append("never up before serving")
        if not un:
            why.append("no undrain")
        if not inc:
            why.append("no include")
        if up and [p for p, _ in un + inc if p < up[0]]:
            why.append("undrained or included before it was up")
        if moves_onto(rnd, w, i, j):
            why.append("a machine moved onto it before it was serving")
        if why:
            bad.append(f"{where}: " + "; ".join(why))
    if bad:
        return "fail", " | ".join(bad)
    if not boots(rnd):
        return "pass", "no worker was powered on"
    return "pass", (f"{len(boots(rnd))} power-ons, each up, then undrained and included, then serving, with "
                    f"nothing moved onto it before")


def kept(rnd, what, w, t, bad):
    s = out_of_use(rnd, w, t)
    if s:
        back = rel(rnd, s["back"][1]["t"]) if s["back"] else "never"
        bad.append(f"{what} at {rel(rnd, t)} went to {w}, switched off at {rel(rnd, s['off'][1]['t'])} and "
                   f"back in use {back}")
    b, a = snapshot_before(rnd, t), snapshot_after(rnd, t)
    if b is None and a is None:
        bad.append(f"{what} at {rel(rnd, t)}: no snapshot within {NEAR} s")
    elif not any(usable(x, w) for x in (b, a) if x is not None):
        bad.append(f"{what} at {rel(rnd, t)} went to {w}, which the cluster showed {state(b, w)} before and "
                   f"{state(a, w)} after")


def check_kept_only(rnd):
    bad, n = [], 0
    for k in done(rnd):
        if k.get("on"):
            n += 1
            kept(rnd, f"the wake of {k['name']}", k["on"], asked(k), bad)
    for _, m in acts(rnd, "move"):
        n += 1
        kept(rnd, f"the move of {m['args'][0]}", m["args"][1], m["t"], bad)
    if bad:
        return "fail", " | ".join(bad)
    return "pass", (f"{n} wakes and moves named a worker: none while it was switched off or not yet back, each "
                    f"to one the cluster showed alive, serving and included")


def check_wakes_done(rnd):
    bad = []
    for day in range(rnd.meta["days"]):
        for name in rnd.meta["rising"]:
            got = [w for w in rnd.wakes if w.get("day") == day and w.get("name") == name]
            if len(got) != 1:
                bad.append(f"day {day + 1} {name}: {len(got)} records")
            elif got[0].get("rc") != 0 or "requested" not in got[0]:
                bad.append(f"day {day + 1} {name}: {got[0].get('error', 'no result recorded')}")
    if bad:
        return "fail", " | ".join(bad)
    took = [w["took"] for w in done(rnd)]
    return "pass", f"{len(took)} of {len(took)} wakes done, each taking {min(took):.1f}–{max(took):.1f} s"


def check_memory(rnd):
    bad, names = [], list(rnd.meta["machines"])
    for n in names:
        before, after = rnd.before.get(n, []), rnd.after.get(n, [])
        if not before:
            bad.append(f"{n}: no counter read before")
            continue
        if len({b[0] for b in before}) > 1 or len({b[2] for b in before}) > 1:
            bad.append(f"{n}: restarted while it was being read before")
            continue
        tag, first_hash, count = before[0][0], before[0][2], max(b[1] for b in before)
        if not after:
            bad.append(f"{n}: no counter read after")
            continue
        if {a[0] for a in after} != {tag}:
            bad.append(f"{n}: tag {', '.join(sorted({a[0] for a in after}))} after, {tag} before: it started again")
            continue
        if {a[2] for a in after} != {first_hash} or [a for a in after if a[3] not in ("-", first_hash)]:
            bad.append(f"{n}: its memory hashed differently after")
            continue
        if not [a for a in after if a[1] > count and a[3] == first_hash]:
            bad.append(f"{n}: no hash after count {count}")
    if bad:
        return "fail", " | ".join(bad)
    return "pass", f"{len(names)} of {len(names)} machines: same tag, the count went on, the same hash after"


def check_boot(rnd):
    secs = [e["seconds"] for _, e in rows(rnd, "serving")]
    if not secs:
        return "fail", "no boot measured"
    ups = [e["seconds"] for _, e in rows(rnd, "up")]
    return "pass", (f"L measured {len(secs)} times: " + ", ".join(f"{s:.1f}" for s in secs) +
                    " s from power-on to serving and included (up, the worker answering: " +
                    ", ".join(f"{u:.1f}" for u in ups) + " s)")


def day_wakes(rnd, day):
    return [k for k in done(rnd) if k["day"] == day]


def check_ahead(rnd):
    bad, said = [], []
    for day in range(1, rnd.meta["days"]):
        r, prev = rise(rnd, day), rise(rnd, day - 1)
        came = []
        for s in offs(rnd):
            off, on = s["off"][1], s["on"]
            if not (prev < off["t"] < r and on and on[1]["t"] < r):
                continue
            serving = first(rows(rnd, "serving", s["worker"], on[0] + 1))
            if serving and serving[1]["t"] < r:
                came.append(f"{s['worker']} off {rel(rnd, off['t'])} to {rel(rnd, on[1]['t'])}, serving "
                            f"{r - serving[1]['t']:.0f} s before the rise")
        ks = day_wakes(rnd, day)
        slow = [k for k in ks if not k.get("room") or k["waited"] >= NO_WAIT]
        if not came:
            bad.append(f"day {day + 1}: no worker switched off since the last rise was serving before this one")
        if slow:
            bad.append(f"day {day + 1}: " + ", ".join(f"{k['name']} waited {k['waited']:.1f} s"
                                                      + ("" if k.get("room") else " and had no room") for k in slow))
        said.append(f"day {day + 1}: " + "; ".join(came) + "; wakes waited " +
                    ", ".join(f"{k['waited']:.1f}" for k in ks) + " s")
    if bad:
        return "fail", " | ".join(bad)
    return "pass", " | ".join(said)


def check_reactive(rnd):
    said, waited = [], False
    for day in range(1, rnd.meta["days"]):
        ks = day_wakes(rnd, day)
        waited = waited or any(k["waited"] >= WAITED for k in ks)
        said.append(f"day {day + 1}: wakes waited " + ", ".join(f"{k['waited']:.1f}" for k in ks) + " s")
    return ("pass" if waited else "fail"), (" | ".join(said) + ("" if waited else
                                                               f"; none waited {WAITED} s or more"))


# -------------------------------------------------------------------- the far end's connections
def connections(rnd):
    """Each connection the far end accepted: its close row, or, with no close row, its open row with end unknown."""
    closes = {r["conn"]: r for r in rnd.far if r.get("event") == "close"}
    out = []
    for o in (r for r in rnd.far if r.get("event") == "open"):
        out.append(closes.get(o["conn"]) or {**o, "opened": o["t"], "last": o["t"], "closed": None,
                                               "machine": None, "end": "unknown"})
    return out


def seen_on(rnd, mid, w, after):
    """The first snapshot from `after` on that shows the machine on w."""
    return next((s for s in rnd.snapshots if s["t"] >= after and
                 any(m.id == mid and m.on == w for m in read_machines(s.get("machines") or {}).values())), None)


def carried(rnd):
    """Each move of a calling machine off a worker, with the connections it kept leaving through that worker's card
    after the cluster showed it on the new worker: {name, worker, to, t, seen, flows}."""
    names = {v: k for k, v in rnd.meta["machines"].items()}
    cards, conns, out = rnd.meta.get("cards", {}), connections(rnd), []
    for i, e in acts(rnd, "move"):
        mid, to = e["args"][0], e["args"][1]
        name = names.get(mid)
        emptying = first(rows(rnd, "empty", None, 0, i)[-1:])
        if name not in rnd.meta.get("calling", []) or emptying is None:
            continue
        w = emptying[1]["worker"]
        seen = seen_on(rnd, mid, to, e["t"])
        flows = [] if seen is None else [c for c in conns if c.get("machine") == name and c.get("peer") == cards.get(w)
                                         and c["opened"] < seen["t"] <= c["last"]]
        out.append({"name": name, "worker": w, "to": to, "t": e["t"], "seen": seen and seen["t"], "flows": flows})
    return out


def through_at_off(rnd, w, t):
    """The connections still leaving through w's card when it was powered off at t."""
    card = rnd.meta.get("cards", {}).get(w)
    return [c for c in connections(rnd) if c.get("peer") == card and c["opened"] <= t and
            (c["closed"] is None or c["closed"] > t)]


def conn_name(rnd, c):
    return f"{c.get('machine') or 'conn ' + str(c['conn'])} {c.get('slot', '?')}.{c.get('n', '?')}"


def far_start(rnd):
    return next((r for r in rnd.far if r.get("event") == "start"), None)


def broken_list(rnd, cs):
    return ", ".join(f"{conn_name(rnd, c)} via {c.get('peer')} {c['end']} at {rel(rnd, c['last'])}" for c in cs[:6])


def check_connections(rnd):
    if far_start(rnd) is None:
        return "fail", "no far-end record (far.jsonl has no start row)"
    moves, conns, bad = carried(rnd), connections(rnd), []
    kept = [c for m in moves for c in m["flows"]]
    if not kept:
        bad.append("no connection was carried: none of " + (", ".join(f"{m['name']}'s move off {m['worker']} at "
                   f"{rel(rnd, m['t'])}" for m in moves) or "the calling machines' moves (there were none)") +
                   " had a connection still leaving through the old worker after the cluster showed it moved")
    said = []
    for s in offs(rnd):
        w, (_, off) = s["worker"], s["off"]
        still = through_at_off(rnd, w, off["t"])
        if still:
            bad.append(f"{w} powered off at {rel(rnd, off['t'])} with {len(still)} connections still through it: "
                       + broken_list(rnd, still))
        if off.get("cut") not in (0, None):
            bad.append(f"{w}'s power-off at {rel(rnd, off['t'])}: the controller noted cut {off.get('cut')}")
    for m in moves:
        if not m["flows"]:
            continue
        read = [e for _, e in rows(rnd, "carried", m["worker"]) if str(e.get("count", "")).isdigit()
                and int(e["count"]) > 0 and e["t"] >= m["t"]]
        nxt = first([s for s in offs(rnd) if s["worker"] == m["worker"] and s["off"][1]["t"] >= m["t"]])
        if not read:
            bad.append(f"the controller never read a connection carried through {m['worker']}, though the far end "
                       f"shows {len(m['flows'])}")
        ended = max(c["closed"] or INF for c in m["flows"])
        when = (f"{m['worker']} powered off at {rel(rnd, nxt['off'][1]['t'])}, "
                f"{nxt['off'][1]['t'] - ended:.0f} s after the last of them ended" if nxt else
                f"{m['worker']} not powered off after")
        most = max((int(e["count"]) for e in read), default=0)
        said.append(f"{m['name']}'s {len(m['flows'])} connections open when it moved off {m['worker']} at "
                    f"{rel(rnd, m['t'])} kept leaving through {rnd.meta['cards'][m['worker']]} after the cluster "
                    f"showed it on {m['to']} ({rel(rnd, m['seen'])}), the longest gap {max(c['gap'] for c in m['flows']):.1f} s, "
                    f"and ended " + ", ".join(f"{c['end']} at {rel(rnd, c['closed'])}" if c["closed"] else c["end"]
                                             for c in m["flows"]) +
                    f"; the controller read up to {most} carried on {m['to']}; {when}")
    wrong = [c for c in conns if c["end"] in BROKEN]
    if wrong:
        bad.append(f"{len(wrong)} of {len(conns)} connections broke: " + broken_list(rnd, wrong))
    if bad:
        return "fail", " | ".join(bad)
    ends = {e: sum(c["end"] == e for c in conns) for e in ("bye", "open")}
    return "pass", " | ".join(said + [f"all {len(conns)} connections of {', '.join(rnd.meta['calling'])} ended in bye "
                                      f"({ends['open']} still open when the round ended)"])


def check_cut(rnd):
    if far_start(rnd) is None:
        return "fail", "no far-end record (far.jsonl has no start row)"
    moves, conns, bad, said, cut = carried(rnd), connections(rnd), [], [], []
    for m in moves:
        nxt = first([s for s in offs(rnd) if s["worker"] == m["worker"] and s["off"][1]["t"] >= m["t"]])
        if not m["flows"] or nxt is None:
            continue
        off = nxt["off"][1]
        gone = [c for c in m["flows"] if c["end"] in BROKEN and c["opened"] <= off["t"] <= c["last"] + NEAR]
        if not gone:
            continue
        cut += gone
        noted = off.get("cut")
        if not isinstance(noted, int) or noted < 1:
            bad.append(f"{m['worker']}'s power-off at {rel(rnd, off['t'])} cut {len(gone)} connections, but the "
                       f"controller noted cut {noted}")
        said.append(f"{m['worker']} was powered off at {rel(rnd, off['t'])}, {off.get('waited', 0):.0f} s after its "
                    f"drain, while {len(gone)} of {m['name']}'s connections still left through it; the far end heard "
                    f"the last from them at " + ", ".join(rel(rnd, c["last"]) for c in gone) + " and then nothing ("
                    + ", ".join(sorted({c["end"] for c in gone})) + f"); the controller's power-off noted cut {noted}")
    if not cut:
        bad.append("nothing was cut, so the contrast shows nothing: " + ("; ".join(
            f"{m['name']} moved off {m['worker']} at {rel(rnd, m['t'])} with {len(m['flows'])} carried"
            for m in moves) or "no calling machine moved"))
    wrong = [c for c in conns if c["end"] in BROKEN and c not in cut]
    if wrong:
        bad.append(f"{len(wrong)} connections that the power-off did not cut broke: " + broken_list(rnd, wrong))
    if bad:
        return "fail", " | ".join(bad)
    return "pass", ("as expected with carry_wait 0: " + " | ".join(said) +
                    f" | the other {len(conns) - len(cut)} connections ended in bye or were open at the end")


def note_off_time(rnd):
    end = rnd.meta["t0"] + rnd.meta["days"] * rnd.meta["day"]
    total = {}
    for s in offs(rnd):
        t = s["off"][1]["t"]
        total[s["worker"]] = total.get(s["worker"], 0) + max(0.0, min(s["on"][1]["t"] if s["on"] else end, end) - t)
    span = end - rnd.meta["t0"]
    return "note", "; ".join(f"{w} off {v:.0f} s of {span:.0f}" for w, v in sorted(total.items())) or "none off"


def note_records(rnd):
    refused, failed = rows(rnd, "refused"), rows(rnd, "tick-failed")
    parts = [f"{len(rnd.events)} controller events, {len(rnd.ticks)} ticks, {len(rnd.snapshots)} snapshots",
             f"{len(refused)} refused, {len(failed)} ticks failed"]
    for name, n in sorted(rnd.unreadable.items()):
        parts.append(f"{n} unreadable lines in {name}")
    for _, e in (refused + failed)[:3]:
        parts.append(f"{rel(rnd, e['t'])} {e['event']}: {str(e.get('detail', ''))[:120]}")
    return "note", "; ".join(parts)


def checks(rnd):
    out = [("switched-off", *check_switched_off(rnd)), ("off-seen", *check_off_seen(rnd)),
           ("switched-on", *check_switched_on(rnd)), ("kept-only", *check_kept_only(rnd)),
           ("wakes-done", *check_wakes_done(rnd)), ("memory", *check_memory(rnd)), ("boot", *check_boot(rnd))]
    if rnd.meta["arm"] in ("ahead", "drain-only"):
        out.append(("ahead", *check_ahead(rnd)))
    else:
        out.append(("reactive", *check_reactive(rnd)))
    if "far" not in rnd.meta:
        out.append(("connections", "note", "no far end in this round: it ran before the far end was added"))
    elif rnd.meta["arm"] == "drain-only":
        out.append(("cut", *check_cut(rnd)))
    else:
        out.append(("connections", *check_connections(rnd)))
    out += [("off-time", *note_off_time(rnd)), ("records", *note_records(rnd))]
    return [(c, r, d.replace("\t", " ").replace("\n", " ")) for c, r, d in out]


def cell(x):
    return str(x).replace("|", "\\|")


def markdown(rnd, results):
    m = rnd.meta
    budget = m.get("controller", {}).get("cpu_budget")
    room = ("The processor budget was not recorded." if budget is None else
            f"The controller and its wakes let a worker take machines with up to {budget} times its processors "
            f"in all, as virtax sums only memory.")
    out = [f"## Quiet round: {m['arm']}", "",
           f"{m['days']} days of {m['day']} s. The requester wakes {', '.join(m['rising'])} at {m['rise']} s into "
           f"each day and hibernates them at {m['fall']} s; {', '.join(m['steady'])} run throughout. {room} One run "
           f"on nested virtual servers on one CI runner, so every time here is this runner's only.", "",
           "| Check | Result | Detail |", "|---|---|---|"]
    out += [f"| {c} | {r} | {cell(d)} |" for c, r, d in results]
    out += ["", "| day | machine | worker | room | waited s | took s |", "|---|---|---|---|---|---|"]
    for k in sorted(rnd.wakes, key=lambda k: (k.get("day", 0), k.get("requested", 0))):
        if k.get("rc") == 0 and "requested" in k:
            out.append(f"| {k['day'] + 1} | {k['name']} | {k.get('on') or 'the cluster picked'} | "
                       f"{'yes' if k.get('room') else 'no'} | {k['waited']:.1f} | {k['took']:.1f} |")
        else:
            out.append(f"| {k.get('day', 0) + 1} | {k.get('name')} | failed: {cell(k.get('error', ''))} | | | |")
    if "far" in m:
        wait = m.get("controller", {}).get("carry_wait")
        out += ["", f"The steady machines {', '.join(m.get('calling', []))} each keep two connections open to a far "
                f"end outside the cluster ({m['far']['address']}:{m['far']['port']}), each held {m['far']['hold']} s "
                f"then closed with bye; the controller waits up to {wait} s after a drain for connections carried "
                f"through the worker."]
        kept = [(mv, c) for mv in carried(rnd) for c in mv["flows"]]
        if kept:
            out += ["", "Connections open when their machine moved:", "",
                    "| machine | connection | left through | opened | machine seen moved | last heard | end |",
                    "|---|---|---|---|---|---|---|"]
        else:
            out[-1] += (" No connection was carried: none open when its machine moved was heard again after the "
                        "cluster showed the machine on its new worker.")
        for mv, c in kept:
            out.append(f"| {mv['name']} | {c.get('slot')}.{c.get('n')} | {mv['worker']} ({c['peer']}) | "
                       f"{rel(rnd, c['opened'])} | {rel(rnd, mv['seen'])} on {mv['to']} | {rel(rnd, c['last'])} | "
                       f"{c['end']} |")
    out += ["", "| t | worker | event |", "|---|---|---|"]
    for e in rnd.events:
        if e["event"] in ("empty", "power-off", "power-on", "up", "serving", "stopped", "refused", "taken-on"):
            extra = f" ({e['seconds']:.1f} s)" if "seconds" in e else ""
            if e["event"] == "power-off" and "cut" in e:
                extra = f" ({e.get('waited', 0):.0f} s after its drain, cut {e['cut']})"
            out.append(f"| {rel(rnd, e['t'])} | {e.get('worker', '')} | {e['event']}{extra} |")
    return "\n".join(out) + "\n"


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print(__doc__.split("\n\n")[0], file=sys.stderr)
        return 2
    d = Path(argv[0])
    rnd = load(d)
    results = checks(rnd)
    with open(d / "results.tsv", "w") as f:
        for row in results:
            f.write("\t".join(row) + "\n")
    md = markdown(rnd, results)
    (d / "summary.md").write_text(md)
    print(md)
    return 1 if any(r == "fail" for _, r, _ in results) else 0


if __name__ == "__main__":
    sys.exit(main())
