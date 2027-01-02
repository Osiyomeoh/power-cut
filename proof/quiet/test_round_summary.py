"""Tests for round_summary.py, on rounds built here. good() is a wake-ahead round over two days that passes every
check; each test breaks one thing in it. As in the controller's record, every row of one tick carries that tick's
time."""
import contextlib
import copy
import io
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import round_summary as rs  # noqa: E402

T0 = 10_000.0
W0, W1 = "worker-0", "worker-1"
IDS = {"b0": "mch_b0", "b1": "mch_b1", "r0": "mch_r0", "r1": "mch_r1", "r2": "mch_r2"}
WORKER = {"usable": ("alive", "serving", "included"), "excluded": ("alive", "serving", "excluded"),
          "drained": ("alive", "drained", "excluded"), "dead": ("dead", "drained", "excluded")}
HASH = "1111222233334444"


def snapshots(steps):
    """steps: (t, {worker: shorthand}, {name: (on, phase)}), each carrying the state before it forward."""
    workers = {W0: "usable", W1: "usable"}
    machines = {n: ("", "hibernated") for n in IDS}
    out = []
    for t, w, m in steps:
        workers.update(w)
        machines.update(m)
        members = [{"kind": "control", "name": "ctl-0", "health": "alive"}]
        for name, s in sorted(workers.items()):
            health, membership, placement = WORKER[s]
            members.append({"kind": "worker", "name": name, "health": health, "membership": membership,
                            "placement": placement, "cpus": 4, "memoryTotal": 6 << 30})
        listed = [{"id": IDS[n], "name": n, "on": on, "phase": phase, "wanted": phase,
                   "shape": {"cpus": 1, "memory": (1 << 30) if n.startswith("b") else (512 << 20)}}
                  for n, (on, phase) in sorted(machines.items())]
        out.append({"t": T0 + t, "nodes": {"members": members}, "machines": {"machines": listed}})
    return out


def good():
    ev = []

    def e(t, event, **kw):
        ev.append({"t": T0 + t, "event": event, **kw})

    def vx(t, verb, *args):
        e(t, "vx", verb=verb, args=list(args))

    def off(t, moves):              # one tick empties it, a later one switches it off
        e(t, "empty", worker=W0, idle=[], moves=moves, need={"cpus": 2.4, "memory": 0})
        vx(t, "exclude", W0)
        for m, k in moves:
            vx(t, "move", m, k)
        vx(t, "drain", W0)
        e(t + 30, "power-off", worker=W0, membership="drained", machines=0)

    def on(t):                      # a tick powers it on, one finds it up and puts it back, one finds it serving
        e(t, "power-on", worker=W0, need={"cpus": 3.6, "memory": 0})
        e(t + 18, "up", worker=W0, seconds=18)
        vx(t + 18, "undrain", W0)
        vx(t + 18, "include", W0)
        e(t + 28, "serving", worker=W0, seconds=28)

    e(0, "start", config={"lead": 2, "day": 900})
    off(90, [["mch_b0", W1]])
    on(430)
    off(770, [])
    on(1255)
    off(1670, [])

    def wake(day, name, requested, waited, on_, room=True):
        return {"day": day, "name": name, "rc": 0, "machine": IDS[name], "on": on_, "room": room,
                "requested": T0 + requested, "waited": waited, "took": 3.0}

    wakes = [wake(0, "r0", 420, 1.0, W1), wake(0, "r1", 424, 41.0, W0), wake(0, "r2", 468, 1.0, W0),
             wake(1, "r0", 1320, 1.0, W1), wake(1, "r1", 1324, 1.0, W0), wake(1, "r2", 1328, 1.0, W0)]
    snaps = snapshots([
        (80, {}, {"b0": (W0, "running"), "b1": (W1, "running")}),
        (119, {W0: "drained"}, {"b0": (W1, "running")}),
        (122, {}, {}),
        (200, {W0: "dead"}, {}),
        (419, {}, {}),
        (423, {}, {"r0": (W1, "running")}),
        (440, {}, {}),
        (464, {W0: "usable"}, {}),
        (467, {}, {"r1": (W0, "running")}),
        (500, {}, {"r2": (W0, "running")}),
        (700, {}, {"r0": (W1, "hibernated"), "r1": (W0, "hibernated"), "r2": (W0, "hibernated")}),
        (799, {W0: "drained"}, {}),
        (802, {}, {}),
        (900, {W0: "dead"}, {}),
        (1200, {}, {}),
        (1290, {W0: "usable"}, {}),
        (1319, {}, {}),
        (1330, {}, {"r0": (W1, "running"), "r1": (W0, "running"), "r2": (W0, "running")}),
        (1600, {}, {"r0": (W1, "hibernated"), "r1": (W0, "hibernated"), "r2": (W0, "hibernated")}),
        (1699, {W0: "drained"}, {}),
        (1702, {}, {}),
        (1750, {W0: "dead"}, {}),
    ])
    before = {n: [("0a0b0c0d", 11, HASH, HASH), ("0a0b0c0d", 12, HASH, "-")] for n in IDS}
    after = {n: [("0a0b0c0d", 400, HASH, HASH)] for n in IDS}
    meta = {"arm": "ahead", "t0": T0, "day": 900, "rise": 420, "fall": 660, "days": 2,
            "machines": dict(IDS), "steady": ["b0", "b1"], "busy": ["b0"], "rising": ["r0", "r1", "r2"],
            "workers": [W0, W1],
            "controller": {"tick": 10, "boot": 30, "window": 120, "lead": 2, "hold": 2, "min_on": 3, "for": 1800,
                           "cpu_budget": 2.0}}
    return rs.Round(meta, ev, wakes, snaps, before, after)


# -------------------------------------------------------------------- calling machines and the far end
CARDS = {W0: "10.10.0.20", W1: "10.10.0.21"}


def conn(k, name, slot, n, peer, opened, last, end, closed=None):
    return {"t": T0 + (closed if closed is not None else last + 0.2), "event": "close", "conn": k, "peer": CARDS[peer],
            "peer_port": 40000 + k, "machine": name, "slot": str(slot), "n": str(n), "opened": T0 + opened,
            "beats": int(last - opened), "gap": 1.0, "last": T0 + last,
            "closed": T0 + (closed if closed is not None else last + 0.2), "end": end}


def calling(arm="ahead"):
    """good() with b0 and b1 calling the far end. b0 moves off worker-0 at +90 and the cluster shows it on worker-1
    at +100; its connections 1.1 and 0.2, opened through worker-0 before that, end in bye at +110 and +111, and the
    controller reads 2 then 0 carried on worker-1 before it powers worker-0 off at +120. Its later connections, and
    all of b1's, leave through worker-1."""
    rnd = good()
    rnd.meta.update(arm=arm, calling=["b0", "b1"], cards=dict(CARDS),
                    far={"address": "198.18.0.1", "port": 7070, "hold": 60, "silent": 30})
    rnd.meta["controller"]["carry_wait"] = 0 if arm == "drain-only" else 600
    moved = copy.deepcopy(snap(rnd, 80))
    moved["t"] = T0 + 100
    listed(moved, "b0")["on"] = W1
    rnd.snapshots = sorted(rnd.snapshots + [moved], key=lambda x: x["t"])
    for e in rnd.events:
        if e["event"] == "power-off":
            e.update(cut=0, waited=30)
    for t, count in ((100, "2"), (120, "0")):
        row = {"t": T0 + t, "event": "carried", "worker": W0, "count": count, "waited": t - 90}
        rnd.events.insert(next(i for i, e in enumerate(rnd.events) if e["t"] >= T0 + t), row)
    closes = [conn(1, "b0", 0, 1, W0, 20, 79, "bye"), conn(2, "b0", 1, 1, W0, 50, 110, "bye"),
              conn(3, "b0", 0, 2, W0, 81, 111, "bye"), conn(4, "b0", 0, 3, W1, 112, 1800, "open", 1805),
              conn(5, "b0", 1, 2, W1, 111, 1800, "open", 1805), conn(6, "b1", 0, 1, W1, 10, 70, "bye"),
              conn(7, "b1", 0, 2, W1, 71, 1800, "open", 1805), conn(8, "b1", 1, 1, W1, 40, 1800, "open", 1805)]
    opens = [{"t": c["opened"], "event": "open", "conn": c["conn"], "peer": c["peer"], "peer_port": c["peer_port"]}
             for c in closes]
    rnd.far = ([{"t": T0 - 50, "event": "start", "listen": "198.18.0.1", "port": 7070, "silent": 30}] +
               sorted(opens + closes, key=lambda r: r["t"]) + [{"t": T0 + 1806, "event": "stop"}])
    return rnd


def far(rnd, k):
    return next(r for r in rnd.far if r.get("conn") == k and r["event"] == "close")


def cut_at_power_off(rnd):
    """b0's two carried connections still open when worker-0 is powered off at +120, heard last at +121 and then
    silent, and the power-off noting cut 2: what a drain-only power-off does."""
    for k, last in ((2, 121), (3, 121.5)):
        far(rnd, k).update(end="silent", last=T0 + last, closed=T0 + last + 30, t=T0 + last + 30)
    event(rnd, lambda e: e["event"] == "power-off").update(cut=2, waited=0)
    return rnd


def results(rnd):
    return {check: (result, detail) for check, result, detail in rs.checks(rnd)}


def failed(rnd):
    return sorted(c for c, (r, _) in results(rnd).items() if r == "fail")


def without(rnd, pred):
    rnd.events = [e for e in rnd.events if not pred(e)]
    return rnd


def event(rnd, pred):
    return next(e for e in rnd.events if pred(e))


def is_vx(verb, arg=None):
    return lambda e: e["event"] == "vx" and e["verb"] == verb and (arg is None or arg in e["args"])


def at(t, pred):
    return lambda e: e["t"] == T0 + t and pred(e)


def put_after(rnd, row, pred):
    """Moves row to just after the first row pred picks, in the record's order."""
    rnd.events.remove(row)
    rnd.events.insert(rnd.events.index(event(rnd, pred)) + 1, row)


def snap(rnd, t):
    return next(s for s in rnd.snapshots if s["t"] == T0 + t)


def member(s, name):
    return next(m for m in s["nodes"]["members"] if m["name"] == name)


def listed(s, name):
    return next(m for m in s["machines"]["machines"] if m["name"] == name)


class Good(unittest.TestCase):
    def test_the_good_round_passes_every_check(self):
        r = results(good())
        self.assertEqual(failed(good()), [])
        for check in ("switched-off", "off-seen", "switched-on", "kept-only", "wakes-done", "memory", "boot",
                      "ahead"):
            self.assertEqual(r[check][0], "pass", check)

    def test_a_ticks_rows_share_its_time_as_in_the_controllers_record(self):
        rnd = good()
        first_off = [e["t"] for e in rnd.events if T0 + 80 <= e["t"] < T0 + 110]
        self.assertEqual(len(first_off), 4)
        self.assertEqual(len(set(first_off)), 1)

    def test_the_details_say_what_happened(self):
        r = results(good())
        self.assertIn("3 times", r["switched-off"][1])
        self.assertIn("28", r["boot"][1])
        self.assertIn("5 of 5", r["memory"][1])

    def test_the_summary_says_the_processor_budget_the_controller_judged_room_by(self):
        rnd = good()
        self.assertIn("up to 2.0 times its processors", rs.markdown(rnd, rs.checks(rnd)))

    def test_a_round_that_recorded_no_processor_budget_says_so(self):
        rnd = good()
        del rnd.meta["controller"]["cpu_budget"]
        self.assertIn("processor budget was not recorded", rs.markdown(rnd, rs.checks(rnd)))


class SwitchedOff(unittest.TestCase):
    def test_a_worker_switched_off_before_the_cluster_calls_it_drained_fails(self):
        rnd = good()
        event(rnd, lambda e: e["event"] == "power-off")["membership"] = "draining"
        self.assertIn("switched-off", failed(rnd))

    def test_a_worker_switched_off_with_a_machine_on_it_fails(self):
        rnd = good()
        event(rnd, lambda e: e["event"] == "power-off")["machines"] = 1
        self.assertIn("switched-off", failed(rnd))

    def test_a_drain_before_the_exclude_fails(self):
        rnd = good()        # the second switch-off, which has no moves
        put_after(rnd, event(rnd, at(770, is_vx("exclude"))), at(770, is_vx("drain")))
        self.assertIn("switched-off", failed(rnd))

    def test_a_planned_move_not_done_fails(self):
        rnd = without(good(), is_vx("move"))
        self.assertIn("switched-off", failed(rnd))

    def test_a_planned_move_done_after_the_drain_fails(self):
        rnd = good()
        put_after(rnd, event(rnd, is_vx("move")), at(90, is_vx("drain")))
        self.assertIn("switched-off", failed(rnd))

    def test_a_machine_moved_onto_the_worker_while_it_empties_fails(self):
        rnd = good()
        rnd.events.insert(rnd.events.index(event(rnd, at(90, is_vx("drain")))) + 1,
                          {"t": T0 + 90, "event": "vx", "verb": "move", "args": ["mch_b1", W0]})
        self.assertIn("switched-off", failed(rnd))

    def test_an_emptying_stopped_before_the_power_off_fails(self):
        rnd = good()
        rnd.events.insert(rnd.events.index(event(rnd, at(770, is_vx("drain")))) + 1,
                          {"t": T0 + 780, "event": "stopped", "worker": W0, "why": "needed"})
        self.assertIn("switched-off", failed(rnd))

    def test_no_exclude_at_all_fails(self):
        rnd = without(good(), is_vx("exclude"))
        self.assertIn("switched-off", failed(rnd))

    def test_an_idle_machine_planned_for_hibernation_and_not_hibernated_fails(self):
        rnd = good()
        event(rnd, lambda e: e["event"] == "empty" and e["t"] == T0 + 770)["idle"] = ["mch_r1"]
        self.assertIn("switched-off", failed(rnd))

    def test_an_idle_machine_hibernated_between_the_exclude_and_the_drain_passes(self):
        rnd = good()
        event(rnd, lambda e: e["event"] == "empty" and e["t"] == T0 + 770)["idle"] = ["mch_r1"]
        i = rnd.events.index(event(rnd, lambda e: is_vx("drain")(e) and e["t"] == T0 + 770))
        rnd.events.insert(i, {"t": T0 + 770, "event": "vx", "verb": "hibernate", "args": ["mch_r1"]})
        self.assertEqual(failed(rnd), [])

    def test_an_idle_machine_hibernated_after_the_drain_fails(self):
        rnd = good()
        event(rnd, lambda e: e["event"] == "empty" and e["t"] == T0 + 770)["idle"] = ["mch_r1"]
        i = rnd.events.index(event(rnd, at(770, is_vx("drain"))))
        rnd.events.insert(i + 1, {"t": T0 + 770, "event": "vx", "verb": "hibernate", "args": ["mch_r1"]})
        self.assertIn("switched-off", failed(rnd))

    def test_a_round_that_switches_nothing_off_fails(self):
        rnd = without(good(), lambda e: e["event"] in ("power-off", "power-on", "up", "serving"))
        self.assertIn("switched-off", failed(rnd))
        self.assertIn("no worker was switched off", results(rnd)["switched-off"][1])


class OffSeen(unittest.TestCase):
    def test_the_cluster_showing_a_machine_on_it_just_after_the_power_off_fails(self):
        rnd = good()
        listed(snap(rnd, 122), "b0")["on"] = W0
        self.assertIn("off-seen", failed(rnd))

    def test_the_cluster_not_calling_it_drained_just_after_the_power_off_fails(self):
        rnd = good()
        member(snap(rnd, 802), W0)["membership"] = "draining"
        self.assertIn("off-seen", failed(rnd))

    def test_draining_in_the_snapshot_before_the_power_off_passes(self):
        rnd = good()        # drained between that snapshot and the tick that read it drained
        member(snap(rnd, 799), W0)["membership"] = "draining"
        self.assertEqual(failed(rnd), [])

    def test_a_machine_running_on_a_worker_while_it_is_off_fails(self):
        rnd = good()
        m = listed(snap(rnd, 1200), "r2")
        m["on"], m["phase"], m["wanted"] = W0, "running", "running"
        self.assertIn("off-seen", failed(rnd))

    def test_a_machine_on_a_worker_powered_on_and_not_yet_back_fails(self):
        rnd = good()
        m = listed(snap(rnd, 440), "r2")
        m["on"], m["phase"], m["wanted"] = W0, "running", "running"
        self.assertIn("off-seen", failed(rnd))

    def test_no_snapshot_near_the_power_off_fails(self):
        rnd = good()
        rnd.snapshots = [s for s in rnd.snapshots if s["t"] != T0 + 122]
        self.assertIn("off-seen", failed(rnd))
        self.assertIn("no snapshot", results(rnd)["off-seen"][1])


class SwitchedOn(unittest.TestCase):
    def test_an_include_before_the_worker_is_up_fails(self):
        rnd = good()
        up = event(rnd, lambda e: e["event"] == "up")
        up["t"] = event(rnd, lambda e: e["event"] == "serving")["t"] - 0.1
        rnd.events.sort(key=lambda e: e["t"])
        self.assertIn("switched-on", failed(rnd))

    def test_a_worker_powered_on_and_never_serving_fails(self):
        rnd = good()
        last = max(e["t"] for e in rnd.events if e["event"] == "serving")
        rnd.events = [e for e in rnd.events if not (e["event"] == "serving" and e["t"] == last)]
        self.assertIn("switched-on", failed(rnd))

    def test_a_power_on_with_no_include_fails(self):
        rnd = without(good(), at(1273, is_vx("include")))
        self.assertIn("switched-on", failed(rnd))

    def test_a_move_onto_a_booting_worker_fails(self):
        rnd = good()
        rnd.events.append({"t": T0 + 440, "event": "vx", "verb": "move", "args": ["mch_b1", W0]})
        rnd.events.sort(key=lambda e: e["t"])
        self.assertIn("switched-on", failed(rnd))


class Wakes(unittest.TestCase):
    def test_a_wake_on_a_worker_powered_on_and_not_yet_back_fails(self):
        rnd = good()
        rnd.wakes[1]["waited"] = 17.0          # asked at +441: powered on at +430, included at +448
        self.assertIn("kept-only", failed(rnd))

    def test_a_wake_the_cluster_shows_out_of_use_on_both_sides_fails(self):
        rnd = good()
        for t in (419, 423):
            member(snap(rnd, t), W1)["placement"] = "excluded"
        self.assertIn("kept-only", failed(rnd))

    def test_a_wake_between_an_include_and_the_next_snapshot_passes(self):
        rnd = good()        # before it, worker-0 still dead at +440; included at +448; woken at +465
        rnd.snapshots = [s for s in rnd.snapshots if s["t"] != T0 + 464]
        self.assertEqual(failed(rnd), [])

    def test_a_wake_with_no_snapshot_near_it_fails(self):
        rnd = good()
        rnd.snapshots = [s for s in rnd.snapshots if not T0 + 400 < s["t"] < T0 + 460]
        self.assertIn("kept-only", failed(rnd))

    def test_a_move_to_a_worker_the_cluster_shows_out_of_use_on_both_sides_fails(self):
        rnd = good()
        for t in (80, 119):
            member(snap(rnd, t), W1)["placement"] = "excluded"
        self.assertIn("kept-only", failed(rnd))

    def test_a_wake_that_failed_fails(self):
        rnd = good()
        rnd.wakes[4] = {"day": 1, "name": "r1", "rc": 1, "error": "vx: no answer"}
        self.assertIn("wakes-done", failed(rnd))

    def test_a_wake_that_exited_0_with_no_result_fails(self):
        rnd = good()
        rnd.wakes[2] = {"day": 0, "name": "r2", "rc": 0}
        self.assertIn("wakes-done", failed(rnd))

    def test_a_wake_recorded_twice_fails(self):
        rnd = good()
        rnd.wakes.append(dict(rnd.wakes[3]))
        self.assertIn("wakes-done", failed(rnd))

    def test_a_requested_wake_with_no_record_fails(self):
        rnd = good()
        del rnd.wakes[5]
        self.assertIn("wakes-done", failed(rnd))


class Memory(unittest.TestCase):
    def test_a_changed_hash_fails(self):
        rnd = good()
        rnd.after["r1"] = [("0a0b0c0d", 400, HASH, "9999222233334444")]
        self.assertIn("memory", failed(rnd))

    def test_a_line_with_another_first_hash_fails(self):
        rnd = good()
        rnd.after["r1"] = [("0a0b0c0d", 399, "9999222233334444", "-"), ("0a0b0c0d", 400, HASH, HASH)]
        self.assertIn("memory", failed(rnd))

    def test_a_second_tag_after_fails(self):
        rnd = good()
        rnd.after["b0"] = [("0a0b0c0d", 400, HASH, HASH), ("ffffffff", 401, HASH, HASH)]
        self.assertIn("memory", failed(rnd))

    def test_a_new_tag_a_restarted_counter_fails(self):
        rnd = good()
        rnd.after["b0"] = [("ffffffff", 400, HASH, HASH)]
        self.assertIn("memory", failed(rnd))

    def test_a_count_that_did_not_go_on_fails(self):
        rnd = good()
        rnd.after["b1"] = [("0a0b0c0d", 12, HASH, HASH)]
        self.assertIn("memory", failed(rnd))

    def test_a_machine_with_no_read_after_fails(self):
        rnd = good()
        del rnd.after["r2"]
        self.assertIn("memory", failed(rnd))

    def test_a_machine_with_no_hash_after_fails(self):
        rnd = good()
        rnd.after["r0"] = [("0a0b0c0d", 400, HASH, "-")]
        self.assertIn("memory", failed(rnd))

    def test_a_machine_never_read_before_fails(self):
        rnd = good()
        del rnd.before["b0"]
        self.assertIn("memory", failed(rnd))


class Boot(unittest.TestCase):
    def test_no_boot_measured_fails(self):
        rnd = without(good(), lambda e: e["event"] == "serving")
        self.assertIn("boot", failed(rnd))


class Arm(unittest.TestCase):
    def test_ahead_fails_when_a_day_two_wake_waited(self):
        rnd = good()
        rnd.wakes[4]["waited"] = 40.0
        self.assertIn("ahead", failed(rnd))

    def test_ahead_fails_when_a_day_two_wake_had_no_room(self):
        rnd = good()
        rnd.wakes[5]["room"] = False
        self.assertIn("ahead", failed(rnd))

    def test_ahead_fails_when_the_worker_came_on_only_after_the_rise(self):
        rnd = good()
        for e in rnd.events:
            if e["t"] >= T0 + 1255 and e["t"] < T0 + 1290 and e.get("worker", W0) == W0 \
                    and e["event"] in ("power-on", "up", "serving", "vx"):
                e["t"] += 70
        rnd.events.sort(key=lambda e: e["t"])
        self.assertIn("ahead", failed(rnd))

    def test_ahead_fails_when_the_worker_was_serving_only_after_the_rise(self):
        rnd = good()        # powered on at +1255, up at +1273, serving at +1322: the rise is at +1320
        event(rnd, at(1283, lambda e: e["event"] == "serving"))["t"] = T0 + 1322
        rnd.events.sort(key=lambda e: e["t"])
        self.assertIn("ahead", failed(rnd))

    def test_ahead_fails_when_no_worker_was_off_before_the_second_rise(self):
        rnd = good()
        rnd.events = [e for e in rnd.events if not (T0 + 700 < e["t"] < T0 + 1300)]
        self.assertIn("ahead", failed(rnd))

    def test_reactive_passes_when_a_day_two_wake_waited_on_a_boot(self):
        rnd = good()
        rnd.meta["arm"] = "reactive"
        rnd.wakes[4]["waited"] = 41.0
        r = results(rnd)
        self.assertEqual(r["reactive"][0], "pass")
        self.assertNotIn("ahead", r)

    def test_reactive_fails_when_no_day_two_wake_waited(self):
        rnd = good()
        rnd.meta["arm"] = "reactive"
        self.assertIn("reactive", failed(rnd))


class Files(unittest.TestCase):
    def tmp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        return d.name

    def main(self, d):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            rc = rs.main([d])
        self.assertIn("## Quiet round", out.getvalue())
        return rc

    def write(self, rnd, d, broken=0):
        with open(os.path.join(d, "round.json"), "w") as f:
            json.dump(rnd.meta, f)
        with open(os.path.join(d, "controller.jsonl"), "w") as f:
            for e in rnd.events + [{"t": T0 + 5, "event": "tick", "demand": {}}]:
                f.write(json.dumps(e) + "\n")
            f.write("{\"t\": 1" * broken + ("\n" if broken else ""))
        for name, rows in (("wakes.jsonl", rnd.wakes), ("snapshots.jsonl", rnd.snapshots)):
            with open(os.path.join(d, name), "w") as f:
                for row in rows:
                    f.write(json.dumps(row) + "\n")
        for name, counters in (("before.tsv", rnd.before), ("after.tsv", rnd.after)):
            with open(os.path.join(d, name), "w") as f:
                for n, lines in counters.items():
                    for line in lines:
                        f.write(f"{n}\t{' '.join(str(x) for x in line)}\n")
                    f.write(f"{n}\t# exec: exit 0, {len(lines)} lines\n")

    def test_main_reads_the_files_and_writes_the_table(self):
        d = self.tmp()
        self.write(good(), d)
        self.assertEqual(self.main(d), 0)
        with open(os.path.join(d, "summary.md")) as f:
            md = f.read()
        self.assertIn("| switched-off | pass |", md)
        self.assertIn("| day | machine |", md)
        with open(os.path.join(d, "results.tsv")) as f:
            self.assertTrue(all(len(line.split("\t")) == 3 for line in f))

    def test_main_fails_when_a_check_fails(self):
        d = self.tmp()
        rnd = good()
        rnd.after["r1"] = [("0a0b0c0d", 400, HASH, "9999222233334444")]
        self.write(rnd, d)
        self.assertEqual(self.main(d), 1)

    def test_an_unreadable_line_is_counted_not_dropped_quietly(self):
        d = self.tmp()
        self.write(good(), d, broken=1)
        rnd = rs.load(d)
        self.assertEqual(rnd.unreadable, {"controller.jsonl": 1})
        self.assertIn("1 unreadable", results(rnd)["records"][1])

    def test_the_records_line_order_not_its_times_orders_a_tick(self):
        d = self.tmp()
        rnd = good()
        ex = event(rnd, is_vx("exclude"))
        rnd.events.remove(ex)
        rnd.events.insert(rnd.events.index(event(rnd, is_vx("drain"))) + 1, ex)   # same time, after the drain
        self.write(rnd, d)
        self.assertIn("switched-off", failed(rs.load(d)))

    def test_the_good_round_is_not_changed_by_reading_it(self):
        a = good()
        b = copy.deepcopy(a)
        rs.checks(a)
        self.assertEqual(a.events, b.events)
        self.assertEqual(a.snapshots, b.snapshots)


class Connections(unittest.TestCase):
    def test_a_round_with_no_far_end_gets_a_note_not_a_check(self):
        self.assertEqual(results(good())["connections"][0], "note")

    def test_connections_carried_and_closed_before_the_power_off_pass(self):
        r = results(calling())
        self.assertEqual(failed(calling()), [])
        self.assertEqual(r["connections"][0], "pass")
        for said in ("b0's 2 connections", "10.10.0.20", "on worker-1 (+100 s)", "read up to 2 carried",
                     "9 s after the last of them ended", "all 8 connections", "4 still open"):
            self.assertIn(said, r["connections"][1])

    def test_a_carried_connection_still_open_at_the_power_off_fails(self):
        rnd = calling()
        far(rnd, 3).update(last=T0 + 124, closed=T0 + 124.2)
        self.assertIn("still through it", results(rnd)["connections"][1])
        self.assertIn("connections", failed(rnd))

    def test_a_carried_connection_that_broke_fails(self):
        rnd = calling()
        far(rnd, 2)["end"] = "eof"
        self.assertIn("connections", failed(rnd))
        self.assertIn("b0 1.1 via 10.10.0.20 eof", results(rnd)["connections"][1])

    def test_no_connection_carried_across_the_move_fails(self):
        rnd = calling()
        for k in (2, 3):
            far(rnd, k).update(last=T0 + 95, closed=T0 + 95.2)    # both ended before the cluster showed it moved
        self.assertIn("no connection was carried", results(rnd)["connections"][1])

    def test_the_controller_not_reading_the_carried_connections_fails(self):
        rnd = without(calling(), lambda e: e["event"] == "carried")
        self.assertIn("never read a connection carried through worker-0", results(rnd)["connections"][1])

    def test_a_power_off_that_noted_a_cut_fails(self):
        rnd = calling()
        event(rnd, lambda e: e["event"] == "power-off")["cut"] = 1
        self.assertIn("noted cut 1", results(rnd)["connections"][1])

    def test_a_connection_of_a_machine_that_never_moved_breaking_fails(self):
        rnd = calling()
        far(rnd, 6)["end"] = "reset"
        self.assertIn("b1 0.1 via 10.10.0.21 reset", results(rnd)["connections"][1])

    def test_a_connection_with_no_close_row_is_unknown_and_fails(self):
        rnd = calling()
        rnd.far.remove(far(rnd, 7))
        self.assertIn("unknown", results(rnd)["connections"][1])
        self.assertIn("connections", failed(rnd))

    def test_no_far_end_record_fails(self):
        rnd = calling()
        rnd.far = []
        self.assertIn("no far-end record", results(rnd)["connections"][1])

    def test_the_summary_lists_the_carried_connections(self):
        rnd = calling()
        md = rs.markdown(rnd, rs.checks(rnd))
        self.assertIn("| b0 | 1.1 | worker-0 (10.10.0.20) | +50 s | +100 s on worker-1 | +110 s | bye |", md)
        self.assertIn("waits up to 600 s", md)
        self.assertIn("power-off (30 s after its drain, cut 0)", md)

    def test_the_summary_says_so_when_nothing_was_carried(self):
        rnd = calling()
        for k in (2, 3):
            far(rnd, k).update(last=T0 + 95, closed=T0 + 95.2)
        md = rs.markdown(rnd, rs.checks(rnd))
        self.assertIn("No connection was carried", md)
        self.assertNotIn("| machine | connection |", md)

    def test_the_far_end_record_is_read_from_far_jsonl(self):
        rnd = calling()
        with tempfile.TemporaryDirectory() as d:
            Files.write(None, rnd, d)
            with open(os.path.join(d, "far.jsonl"), "w") as f:
                for row in rnd.far:
                    f.write(json.dumps(row) + "\n")
            self.assertEqual(results(rs.load(d))["connections"][0], "pass")


class Cut(unittest.TestCase):
    def test_the_drain_only_arm_passes_when_its_power_off_cut_the_carried_connections(self):
        rnd = cut_at_power_off(calling("drain-only"))
        r = results(rnd)
        self.assertEqual(failed(rnd), [])
        self.assertNotIn("connections", r)
        self.assertEqual(r["ahead"][0], "pass")
        for said in ("as expected with carry_wait 0", "2 of b0's connections", "+121 s, +122 s", "silent",
                     "noted cut 2", "the other 6 connections"):
            self.assertIn(said, r["cut"][1])

    def test_nothing_cut_fails_the_contrast(self):
        rnd = calling("drain-only")
        self.assertIn("nothing was cut", results(rnd)["cut"][1])
        self.assertIn("cut", failed(rnd))

    def test_a_cut_the_controller_did_not_note_fails(self):
        rnd = cut_at_power_off(calling("drain-only"))
        event(rnd, lambda e: e["event"] == "power-off")["cut"] = 0
        self.assertIn("but the controller noted cut 0", results(rnd)["cut"][1])

    def test_an_uncarried_connection_breaking_fails_the_contrast(self):
        rnd = cut_at_power_off(calling("drain-only"))
        far(rnd, 7)["end"] = "silent"
        self.assertIn("did not cut broke: b1 0.2", results(rnd)["cut"][1])


if __name__ == "__main__":
    unittest.main()
