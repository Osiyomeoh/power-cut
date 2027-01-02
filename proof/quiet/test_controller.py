"""Tests for controller.py, run with: python3 -m unittest proof/quiet/test_controller.py

The cluster is a fake that keeps the state vx would report (members and machines) and changes it the way the
calls the controller makes would: exclude, drain (drained once nothing is left on the worker), move, hibernate,
power off (the worker goes dead), power on (alive after a boot time). A machine marked as calling out has a
connection open through its worker's card; a move carries it, so the new worker sends it back through the old one
for carry_life seconds, and powering the old one off before then cuts it (virtax's VIRTAX_LEFT). Every check is on what the controller did
to that fake, never on its own account of what it did.
"""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import controller as c  # noqa: E402

GIB = 1 << 30
MIB = 1 << 20


class Fake:
    """A cluster as vx reports it, changed by the controller's calls."""

    def __init__(self, workers, machines, boot=60):
        self.t = 0.0
        self.boot = boot
        self.members = {
            name: {"name": name, "kind": "worker", "cpus": cpus, "memoryTotal": mem, "memoryGiven": 0,
                   "health": "alive", "membership": "serving", "placement": "included"}
            for name, cpus, mem in workers
        }
        self.machines = {}
        for mid, on, cpus, mem, phase in machines:
            self.machines[mid] = {"id": mid, "name": mid, "on": on, "phase": phase, "wanted": phase,
                                  "shape": {"cpus": cpus, "memory": mem}}
        self.calls = []
        self.moves = []  # (t, machine, from, to)
        self.powered = {name: True for name in self.members}
        self.booting = {}
        self.refuse_moves = False
        self.drain_delay = 0
        self.draining_since = {}
        self.pending = set()        # machines a waiting wake has named
        self.calling = set()        # machines with a connection open to the outside
        self.carry_life = 150       # how long a carried connection lasts after the move (its end + virtax's 120 s)
        self.flows = []             # carried: {"machine", "on" (the new worker), "worker" (the old), "until"}
        self.cut = []               # carried connections a power-off cut: (t, flow)
        self.unreadable = False     # carried() can't read the workers
        self.given()

    def given(self):
        for m in self.members.values():
            m["memoryGiven"] = sum(x["shape"]["memory"] for x in self.machines.values()
                                   if x["on"] == m["name"] and x["phase"] == "running")

    # ---- what vx reads
    def nodes(self):
        return {"members": [dict(m) for m in self.members.values()]}

    def listed(self):
        return {"machines": [json.loads(json.dumps(x)) for x in self.machines.values()]}

    # ---- what vx does
    def run(self, verb, *args):
        self.calls.append((self.t, verb) + args)
        if verb == "exclude":
            self.members[args[0]]["placement"] = "excluded"
        elif verb == "include":
            self.members[args[0]]["placement"] = "included"
        elif verb == "drain":
            self.members[args[0]]["membership"] = "draining"
            self.draining_since[args[0]] = self.t
        elif verb == "undrain":
            self.members[args[0]]["membership"] = "serving"
            self.draining_since.pop(args[0], None)
        elif verb == "hibernate":
            x = self.machines[args[0]]
            x["phase"] = x["wanted"] = "hibernated"
        elif verb == "move":
            x, to = self.machines[args[0]], args[1]
            w = self.members[to]
            if self.refuse_moves or w["placement"] != "included" or w["membership"] != "serving" or \
                    w["health"] != "alive":
                raise c.Refused(f"no room on {to}")
            self.moves.append((self.t, args[0], x["on"], to))
            if args[0] in self.calling:
                self.flows.append({"machine": args[0], "on": to, "worker": x["on"], "until": self.t + self.carry_life})
            x["on"] = to
        elif verb == "wake":
            x = self.machines[args[0]]
            on = args[1] if len(args) > 1 and args[1] else self.pick()
            x["phase"] = x["wanted"] = "running"
            x["on"] = on
        else:
            raise AssertionError(f"unknown verb {verb}")
        self.given()
        self.settle()

    def pick(self):
        serving = [m for m in self.members.values() if m["placement"] == "included" and
                   m["membership"] == "serving" and m["health"] == "alive"]
        return min(serving, key=lambda m: m["memoryGiven"] / m["memoryTotal"])["name"]

    def settle(self):
        for m in self.members.values():
            held = [x for x in self.machines.values() if x["on"] == m["name"] and x["phase"] == "running"]
            since = self.draining_since.get(m["name"], self.t)
            if m["membership"] == "draining" and not held and self.t >= since + self.drain_delay:
                m["membership"] = "drained"

    # ---- power
    def off(self, name):
        self.calls.append((self.t, "power-off", name))
        self.powered[name] = False
        self.members[name]["health"] = "dead"
        for f in self.live_flows():
            if name in (f["worker"], f["on"]):
                self.cut.append((self.t, f))
        self.flows = [f for f in self.live_flows() if name not in (f["worker"], f["on"])]

    def live_flows(self):
        return [f for f in self.flows if f["until"] > self.t]

    def on(self, name):
        self.calls.append((self.t, "power-on", name))
        self.powered[name] = True
        self.booting[name] = self.t + self.boot

    def advance(self, seconds):
        self.t += seconds
        for name, at in list(self.booting.items()):
            if self.t >= at:
                self.members[name]["health"] = "alive"
                del self.booting[name]
        self.settle()


class Driven:
    """The controller's ports wired to a Fake."""

    def __init__(self, fake):
        self.fake = fake

    def now(self):
        return self.fake.t

    def nodes(self):
        return self.fake.nodes()

    def machines(self):
        return self.fake.listed()

    def act(self, verb, *args):
        self.fake.run(verb, *args)

    def power_off(self, worker):
        self.fake.off(worker)

    def power_on(self, worker):
        if getattr(self.fake, "refuse_power", False):
            raise c.Refused(f"{worker}: no power")
        self.fake.on(worker)

    def ready(self, worker):
        return self.fake.powered[worker] and worker not in self.fake.booting

    def carried(self, worker, others):
        if self.fake.unreadable:
            raise c.Refused("ssh: connect to host: Connection timed out")
        return [dict(f) for f in self.fake.live_flows() if f["worker"] == worker and f["on"] in others]

    def is_idle(self, machine_id):
        return self.fake.machines[machine_id].get("idle", False)

    def pending(self):
        return set(self.fake.pending)

    def set_pending(self, machine_id, waiting):
        (self.fake.pending.add if waiting else self.fake.pending.discard)(machine_id)


def config(**kw):
    base = dict(tick=10, boot=60, window=1800, day=86400, margin=1.2, cpu_budget=0.8, memory_budget=0.9,
                min_workers=1, wake_on=True)
    base.update(kw)
    return c.Config(**base)


def run(ctl, fake, seconds, step=10):
    """Ticks the controller every step seconds; checks the safety rules after every tick."""
    end = fake.t + seconds
    while fake.t < end:
        before = {n: dict(m) for n, m in fake.members.items()}
        ctl.tick()
        for call in fake.calls:
            if call[1] == "power-off" and call[0] == fake.t:
                name = call[2]
                held = [x for x in fake.machines.values() if x["on"] == name and x["phase"] == "running"]
                assert before[name]["membership"] == "drained" or fake.members[name]["membership"] == "drained", \
                    f"{name} powered off while {before[name]['membership']}"
                assert not held, f"{name} powered off holding {held}"
        fake.advance(step)


class Forecast(unittest.TestCase):
    def test_need_is_the_larger_of_the_recent_peak_and_the_same_time_yesterday_with_the_margin(self):
        f = c.Forecast(window=1800, day=86400, margin=1.2)
        f.add(0, c.Load(2.0, 2 * GIB))
        f.add(86400 - 1800, c.Load(1.0, 1 * GIB))
        f.add(86400 + 600, c.Load(1.0, 1 * GIB))   # yesterday at 86400+600 is t=600: nothing recorded
        self.assertEqual(f.need(86400, horizon=0).cpus, 1.0 * 1.2)
        # looking 900 s ahead, yesterday at 0..900 had 2 CPUs
        self.assertAlmostEqual(f.need(86400, horizon=900).cpus, 2.0 * 1.2)

    def test_with_no_history_need_is_the_present_load(self):
        f = c.Forecast(window=1800, day=86400, margin=1.2)
        f.add(100, c.Load(3.0, 0))
        self.assertAlmostEqual(f.need(100, horizon=600).cpus, 3.6)

    def test_old_history_is_forgotten_after_a_day_and_the_horizon(self):
        f = c.Forecast(window=1800, day=86400, margin=1.2)
        for t in range(0, 3 * 86400, 300):
            f.add(t, c.Load(1.0, 0))
        self.assertLess(len(f.history), 2 * 86400 // 300)


class Safety(unittest.TestCase):
    def setUp(self):
        # 3 machines of 1 CPU: 3 x 1.2 = 3.6 CPUs fits one worker's 8 x 0.8 = 6.4
        self.fake = Fake([("w0", 8, 4 * GIB), ("w1", 8, 4 * GIB), ("w2", 8, 4 * GIB)],
                         [("a", "w0", 1, 256 * MIB, "running"), ("b", "w1", 1, 256 * MIB, "running"),
                          ("c", "w2", 1, 256 * MIB, "running")])
        self.ctl = c.Controller(Driven(self.fake), config())

    def test_a_quiet_cluster_is_packed_onto_fewer_workers_and_the_rest_are_powered_off(self):
        run(self.ctl, self.fake, 1800)
        off = [n for n, p in self.fake.powered.items() if not p]
        self.assertEqual(len(off), 2, self.fake.calls)
        kept = [n for n, p in self.fake.powered.items() if p]
        for x in self.fake.machines.values():
            self.assertEqual(x["on"], kept[0])
            self.assertEqual(x["phase"], "running")

    def test_a_worker_is_excluded_before_any_machine_leaves_it_and_drained_before_it_is_off(self):
        run(self.ctl, self.fake, 1800)
        off = [n for n, p in self.fake.powered.items() if not p]
        self.assertTrue(off)
        for name in off:
            times = {}
            for call in self.fake.calls:
                times.setdefault((call[1], call[2] if len(call) > 2 else None), call[0])
            self.assertLessEqual(times[("exclude", name)], times[("drain", name)])
            self.assertLessEqual(times[("drain", name)], times[("power-off", name)])
            for t, _, frm, _ in self.fake.moves:
                if frm == name:
                    self.assertLessEqual(times[("exclude", name)], t)

    def test_a_worker_is_powered_off_only_once_the_cluster_calls_it_drained(self):
        self.fake.drain_delay = 60      # run() fails on a power-off before then
        run(self.ctl, self.fake, 1800)
        off = [k for k in self.fake.calls if k[1] == "power-off"]
        self.assertEqual(len(off), 2)
        for t, _, name in off:
            drained_at = [k[0] for k in self.fake.calls if k[1] == "drain" and k[2] == name][-1]
            self.assertGreaterEqual(t, drained_at + 60)

    def test_a_worker_the_cluster_calls_drained_is_not_powered_off_while_a_machine_is_on_it(self):
        self.fake.drain_delay = 10 ** 6
        while self.fake.members["w0"]["placement"] == "included" and self.fake.t < 1000:
            run(self.ctl, self.fake, 10)
        self.fake.machines["a"]["on"] = "w0"            # a read that is behind, or a machine put back
        self.fake.members["w0"]["membership"] = "drained"
        run(self.ctl, self.fake, 120)   # run() fails on a power-off holding a machine
        self.assertTrue(self.fake.powered["w0"])

    def test_a_worker_first_seen_is_not_emptied_before_min_on_boots(self):
        run(self.ctl, self.fake, 600)
        first = min(k[0] for k in self.fake.calls if k[1] == "exclude")
        self.assertGreaterEqual(first, 3 * 60)

    def test_machines_move_only_to_kept_workers(self):
        # every move asked for, refused or not, in the order the calls were made
        run(self.ctl, self.fake, 1800)
        asked = [(i, k) for i, k in enumerate(self.fake.calls) if k[1] == "move"]
        self.assertTrue(asked)
        for i, (_, _, mid, to) in asked:
            changes = [k[1] for k in self.fake.calls[:i] if k[1] in ("exclude", "include") and k[2] == to]
            self.assertTrue(not changes or changes[-1] == "include", f"{mid} sent to excluded {to}: call {i}")
            self.assertFalse(self.fake.powered[to] is False and any(
                k[1] == "power-off" and k[2] == to for k in self.fake.calls[:i]), f"{mid} sent to off {to}")

    def test_the_last_workers_stay_on(self):
        self.fake.machines.clear()
        self.fake.given()
        run(self.ctl, self.fake, 3600)
        self.assertEqual(sum(self.fake.powered.values()), 1)

    def test_no_worker_is_powered_off_while_a_machine_could_not_be_moved(self):
        self.fake.refuse_moves = True
        run(self.ctl, self.fake, 1800)
        self.assertTrue(all(self.fake.powered.values()), self.fake.calls)
        # and the worker it tried to empty is back in use
        for m in self.fake.members.values():
            self.assertEqual(m["placement"], "included")
            self.assertEqual(m["membership"], "serving")

    def test_idle_machines_on_a_worker_being_emptied_are_hibernated_not_moved(self):
        for x in self.fake.machines.values():
            x["idle"] = True
        run(self.ctl, self.fake, 1800)
        moves = [k for k in self.fake.calls if k[1] == "move"]
        hibernated = [k for k in self.fake.calls if k[1] == "hibernate"]
        self.assertEqual(moves, [])
        self.assertEqual(len(hibernated), 2)


class Budget(unittest.TestCase):
    def test_workers_stay_on_while_the_load_needs_them_under_the_cpu_budget(self):
        # 3 machines of 1 CPU: 3 CPUs x 1.2 = 3.6 needs 3 workers' 2 x 0.8 = 1.6 CPUs each (4.8), not 2 (3.2)
        fake = Fake([("w0", 2, 4 * GIB), ("w1", 2, 4 * GIB), ("w2", 2, 4 * GIB)],
                    [("a", "w0", 1, 256 * MIB, "running"), ("b", "w1", 1, 256 * MIB, "running"),
                     ("c", "w2", 1, 256 * MIB, "running")])
        ctl = c.Controller(Driven(fake), config())
        run(ctl, fake, 1800)
        self.assertTrue(all(fake.powered.values()), fake.calls)

    def test_a_move_never_puts_a_worker_over_its_budget(self):
        fake = Fake([("w0", 2, 4 * GIB), ("w1", 2, 4 * GIB), ("w2", 4, 4 * GIB)],
                    [("a", "w0", 1, 256 * MIB, "running"), ("b", "w1", 1, 256 * MIB, "running"),
                     ("c", "w2", 1, 256 * MIB, "running")])
        ctl = c.Controller(Driven(fake), config(margin=1.0))
        for _ in range(180):            # after every tick, not only at the end
            run(ctl, fake, 10)
            for m in fake.members.values():
                cpus = sum(x["shape"]["cpus"] for x in fake.machines.values()
                           if x["on"] == m["name"] and x["phase"] == "running")
                self.assertLessEqual(cpus, m["cpus"] * 0.8 + 1e-9, (fake.t, m["name"], fake.calls))
        self.assertTrue(fake.moves)


class WakeAhead(unittest.TestCase):
    def ramp(self, boot, learnt):
        """One worker on, one off; a day (3600 s) ago the load rose at 3000 from 1 to 3 CPUs for 200 s."""
        fake = Fake([("w0", 2, 4 * GIB), ("w1", 2, 4 * GIB)],
                    [("a", "w0", 1, 256 * MIB, "running"), ("b", "w0", 1, 256 * MIB, "hibernated"),
                     ("d", "w0", 1, 256 * MIB, "hibernated")], boot=boot)
        cfg = config(day=3600, window=300, boot=learnt, margin=1.0, cpu_budget=1.0)
        ctl = c.Controller(Driven(fake), cfg)
        for t in range(0, 3600, 60):
            ctl.forecast.add(t, c.Load(3.0 if 3000 <= t < 3200 else 1.0, 768 * MIB))
        fake.t = 3600
        fake.off("w1")
        fake.members["w1"]["placement"] = "excluded"
        fake.members["w1"]["membership"] = "drained"
        ctl.adopt_off("w1")
        return fake, ctl

    def test_wake_ahead_has_the_worker_serving_before_the_load_comes_back(self):
        fake, ctl = self.ramp(boot=120, learnt=120)
        run(ctl, fake, 3000 - 60)       # to t = 6540: demand returns at 6600
        w1 = fake.members["w1"]
        self.assertEqual((w1["health"], w1["membership"], w1["placement"]), ("alive", "serving", "included"))
        on_at = [k[0] for k in fake.calls if k[1] == "power-on"][0]
        self.assertGreaterEqual(on_at, 6600 - 120 - 120 - 20)  # not woken hours early either

    def test_reactive_waits_for_the_load(self):
        fake, ctl = self.ramp(boot=120, learnt=0)
        ctl.forecast = c.Forecast(window=300, day=10 ** 9, margin=1.0)  # no yesterday: reactive
        run(ctl, fake, 3000 - 60)
        self.assertFalse([k for k in fake.calls if k[1] == "power-on"])

    def test_a_worker_the_cluster_still_calls_alive_is_not_put_back_until_its_power_driver_says_it_is_up(self):
        # run 52964502901: the cluster called a worker alive 26 s after it was powered off
        fake, ctl = self.ramp(boot=120, learnt=120)
        fake.members["w1"]["health"] = "alive"
        run(ctl, fake, 3000 - 60)
        on_at = [k[0] for k in fake.calls if k[1] == "power-on"][0]
        back = [k[0] for k in fake.calls if k[1] in ("undrain", "include") and k[2] == "w1"]
        self.assertTrue(back)
        self.assertGreaterEqual(min(back), on_at + 120)

    def test_a_worker_the_forecast_needs_within_the_off_horizon_is_not_emptied(self):
        # Both on. A day ago the load was 3 CPUs at 780, 840 and 900: today at 4380 to 4500, 420 s after the
        # first time a worker may be emptied (3600 + 3 x 120). The wake horizon is 250 s, the off horizon 500 s.
        fake = Fake([("w0", 2, 4 * GIB), ("w1", 2, 4 * GIB)], [("a", "w0", 1, 256 * MIB, "running")], boot=120)
        ctl = c.Controller(Driven(fake), config(day=3600, window=300, boot=120, margin=1.0, cpu_budget=1.0))
        for t in range(0, 3600, 60):
            ctl.forecast.add(t, c.Load(3.0 if 760 <= t < 960 else 1.0, 256 * MIB))
        fake.t = 3600
        run(ctl, fake, 900)             # to 4500
        self.assertEqual([k for k in fake.calls if k[1] in ("exclude", "power-off")], [])

    def test_a_worker_put_back_stays_on_min_on_boots_and_one_is_emptied_once_the_rise_has_passed(self):
        fake, ctl = self.ramp(boot=120, learnt=120)
        run(ctl, fake, 3600)            # to t = 7200; the rise a day ago was last sampled at 3180: 6780 today
        back = [k[0] for k in fake.calls if k[1] == "include" and k[2] == "w1"][0]
        for k in fake.calls:
            if k[1] == "exclude" and k[2] == "w1":
                self.assertGreaterEqual(k[0], back + 3 * fake.boot)
        out = [k[0] for k in fake.calls if k[1] == "exclude"]
        self.assertTrue(out, fake.calls)
        self.assertGreaterEqual(min(out), 6780)

    def test_the_boot_time_is_measured_and_the_longest_kept(self):
        fake, ctl = self.ramp(boot=200, learnt=120)
        run(ctl, fake, 3200)
        self.assertGreaterEqual(ctl.boot(), 200)
        self.assertTrue(ctl.boots and ctl.boots[0]["seconds"] >= 200)


class Abort(unittest.TestCase):
    def test_an_emptying_worker_is_put_back_when_the_load_rises_before_it_is_off(self):
        fake = Fake([("w0", 2, 4 * GIB), ("w1", 2, 4 * GIB)],
                    [("a", "w0", 1, 256 * MIB, "running"), ("b", "w0", 1, 256 * MIB, "hibernated")])
        fake.drain_delay = 120
        ctl = c.Controller(Driven(fake), config())
        while fake.members["w1"]["placement"] == "included" and fake.t < 1000:
            run(ctl, fake, 10)
        self.assertEqual(fake.members["w1"]["membership"], "draining")
        fake.run("wake", "b", "w0")     # 2 CPUs x 1.2 is more than w0's 1.6
        run(ctl, fake, 300)
        self.assertTrue(fake.powered["w1"], fake.calls)
        w1 = fake.members["w1"]
        self.assertEqual((w1["membership"], w1["placement"]), ("serving", "included"))


class Carried(unittest.TestCase):
    """A drain waits for machines, not for the connections virtax carries back through the worker they left."""

    def setUp(self):
        self.fake = Fake([("w0", 8, 4 * GIB), ("w1", 8, 4 * GIB)],
                         [("a", "w0", 1, 256 * MIB, "running"), ("b", "w1", 1, 256 * MIB, "running")])
        self.fake.calling = {"a", "b"}

    def events(self, ctl, name):
        return [e for e in ctl.events if e["event"] == name]

    def emptied(self, **kw):
        ctl = c.Controller(Driven(self.fake), config(**kw))
        run(ctl, self.fake, 1800)
        moves = [m for m in self.fake.moves if m[1] == "a"]
        self.assertEqual([m[2:] for m in moves], [("w0", "w1")], self.fake.calls)
        first = self.events(ctl, "carried")[0]
        self.assertEqual((first["worker"], first["count"], first["asked"]), ("w0", "1", ["w1"]))
        off = self.events(ctl, "power-off")
        self.assertEqual([e["worker"] for e in off], ["w0"])
        return ctl, moves[0][0], first["t"], off[0]

    def test_a_drained_worker_is_held_on_until_no_other_worker_carries_its_connections(self):
        ctl, moved, drained, off = self.emptied(carry_wait=600)
        self.assertEqual(self.fake.cut, [])
        self.assertGreaterEqual(off["t"], moved + self.fake.carry_life)
        self.assertLess(off["t"], moved + self.fake.carry_life + 20)
        self.assertEqual(off["cut"], 0)
        self.assertEqual([e["count"] for e in self.events(ctl, "carried")], ["1", "0"])

    def test_at_carry_wait_it_is_powered_off_anyway_and_the_connections_it_cuts_are_noted(self):
        self.fake.carry_life = 10 ** 6
        ctl, _, drained, off = self.emptied(carry_wait=120)
        self.assertEqual(off["t"], drained + 120)
        self.assertEqual((off["cut"], off["waited"]), (1, 120))
        self.assertEqual(off["flows"][0]["machine"], "a")
        self.assertEqual([(t, f["machine"]) for t, f in self.fake.cut], [(off["t"], "a")])

    def test_with_carry_wait_0_it_powers_off_as_soon_as_the_drain_allows_and_notes_the_cut(self):
        ctl, _, drained, off = self.emptied(carry_wait=0)
        self.assertEqual((off["t"], off["cut"]), (drained, 1))
        self.assertEqual(len(self.fake.cut), 1)

    def test_connections_that_cannot_be_read_hold_the_worker_until_carry_wait_and_are_noted_unknown(self):
        self.fake.unreadable = True
        ctl = c.Controller(Driven(self.fake), config(carry_wait=300))
        run(ctl, self.fake, 1800)
        first = self.events(ctl, "carried")[0]
        self.assertEqual(first["count"], "unknown")
        self.assertIn("timed out", first["detail"])
        off = self.events(ctl, "power-off")[0]
        self.assertEqual((off["t"], off["cut"]), (first["t"] + 300, "unknown"))

    def test_a_worker_held_for_its_connections_is_brought_back_when_the_load_rises(self):
        fake = Fake([("w0", 4, 4 * GIB), ("w1", 4, 4 * GIB)],
                    [("c", "w0", 1, 512 * MIB, "running"), ("a", "w1", 1, 256 * MIB, "running"),
                     ("d", None, 2, 256 * MIB, "hibernated")])
        fake.calling, fake.carry_life = {"a"}, 10 ** 6
        ctl = c.Controller(Driven(fake), config(carry_wait=10 ** 6))
        while fake.members["w1"]["membership"] != "drained" and fake.t < 1000:
            run(ctl, fake, 10)
        run(ctl, fake, 60)
        self.assertTrue(fake.powered["w1"])
        self.assertEqual(self.events(ctl, "carried")[-1]["count"], "1")
        fake.run("wake", "d", "w0")     # 4 CPUs x 1.2 is more than w0's 3.2
        run(ctl, fake, 60)
        self.assertTrue(fake.powered["w1"], fake.calls)
        w1 = fake.members["w1"]
        self.assertEqual((w1["membership"], w1["placement"]), ("serving", "included"))
        self.assertEqual(fake.cut, [])


class WakePlace(unittest.TestCase):
    def test_a_wake_is_sent_to_a_kept_worker_with_room(self):
        fake = Fake([("w0", 2, 4 * GIB), ("w1", 2, 4 * GIB)],
                    [("a", "w0", 1, 256 * MIB, "running"), ("b", "w0", 0.5, 256 * MIB, "hibernated")])
        fake.members["w1"]["placement"] = "excluded"
        ctl = c.Controller(Driven(fake), config())
        ctl.read()
        self.assertEqual(ctl.wake_target("b"), "w0")

    def test_no_worker_is_named_when_none_has_room(self):
        fake = Fake([("w0", 2, 4 * GIB)], [("a", "w0", 1.5, 256 * MIB, "running"),
                                           ("b", "w0", 1, 256 * MIB, "hibernated")])
        ctl = c.Controller(Driven(fake), config())
        ctl.read()
        self.assertIsNone(ctl.wake_target("b"))

    def test_without_wake_on_no_worker_is_named(self):
        fake = Fake([("w0", 2, 4 * GIB)], [("b", "w0", 0.5, 256 * MIB, "hibernated")])
        ctl = c.Controller(Driven(fake), config(wake_on=False))
        ctl.read()
        self.assertIsNone(ctl.wake_target("b"))


class Pending(unittest.TestCase):
    """A wake with no room under the budget waits. Its machine counts in demand meanwhile, so the controller
    powers a worker on for it, and the wake lands there once that worker serves."""

    def setUp(self):
        self.fake = Fake([("w0", 4, 6 * GIB), ("w1", 4, 6 * GIB)],
                         [("b0", "w1", 1, 1 * GIB, "running"), ("b1", "w1", 1, 1 * GIB, "running"),
                          ("r0", None, 1, 512 * MIB, "hibernated"), ("r1", None, 1, 512 * MIB, "hibernated")])
        self.fake.off("w0")
        self.fake.members["w0"].update(placement="excluded", membership="drained")
        # margin 1: with r0 woken, 3 CPUs on w1 fit its 3.2 budget; r1 waiting makes 4
        self.ctl = c.Controller(Driven(self.fake), config(window=120, day=None, lead=0, margin=1.0))
        self.ctl.adopt_off("w0")
        self.waker = c.Controller(Driven(self.fake), config())     # the wake command: no state of its own

    def room(self, machine_id):
        self.waker.read()           # as the wake command does, before each look
        return self.waker.room_for(machine_id)

    def test_a_waiting_wake_is_demand_and_lands_on_the_worker_powered_on_for_it(self):
        self.assertEqual(self.room("r0"), ["w1"])
        self.waker.wake("r0")
        run(self.ctl, self.fake, 30)
        self.assertEqual(self.room("r1"), [])     # 3 CPUs on w1, 3.2 its budget
        self.fake.pending.add("r1")
        asked = self.fake.t
        while not self.room("r1") and self.fake.t < asked + 600:
            run(self.ctl, self.fake, 10)
        on = self.waker.wake("r1")
        self.fake.pending.discard("r1")
        self.assertEqual(on, "w0")
        power_on = [k[0] for k in self.fake.calls if k[1] == "power-on" and k[2] == "w0"]
        self.assertEqual(len(power_on), 1)
        self.assertGreaterEqual(power_on[0], asked)
        self.assertGreaterEqual(self.fake.t, power_on[0] + self.fake.boot)
        for m in self.fake.members.values():
            cpus = sum(x["shape"]["cpus"] for x in self.fake.machines.values()
                       if x["on"] == m["name"] and x["phase"] == "running")
            self.assertLessEqual(cpus, m["cpus"] * 0.8 + 1e-9)

    def test_the_wake_command_waits_named_as_pending_and_wakes_on_the_worker_back_for_it(self):
        self.waker.wake("r0")
        run(self.ctl, self.fake, 30)
        seen = []
        got = self.waker.wake_when_room("r1", wait=600, pause=lambda: (seen.append(set(self.fake.pending)),
                                                                          run(self.ctl, self.fake, 10)))
        self.assertEqual(got["on"], "w0")
        self.assertTrue(got["room"])
        self.assertGreaterEqual(got["waited"], self.fake.boot)
        self.assertTrue(seen and all(p == {"r1"} for p in seen), seen)
        self.assertEqual(self.fake.pending, set())
        self.assertEqual(self.fake.machines["r1"]["on"], "w0")

    def test_the_wake_command_with_room_at_once_does_not_wait(self):
        got = self.waker.wake_when_room("r0", wait=600, pause=lambda: self.fail("paused"))
        self.assertEqual((got["on"], got["room"], got["waited"]), ("w1", True, 0))

    def test_the_wake_command_gives_up_after_wait_and_says_it_woke_with_no_room(self):
        self.fake.refuse_power = True
        self.waker.wake("r0")
        got = self.waker.wake_when_room("r1", wait=120, pause=lambda: run(self.ctl, self.fake, 10))
        self.assertEqual((got["on"], got["room"]), (None, False))
        self.assertGreaterEqual(got["waited"], 120)
        self.assertEqual(self.fake.machines["r1"]["phase"], "running")      # where the cluster put it
        self.assertEqual(self.fake.pending, set())

    def test_a_worker_found_out_of_use_is_taken_on_once_it_is_in_use(self):
        waker = c.Controller(Driven(self.fake), config())
        waker.read()
        self.assertEqual(waker.held["w0"].state, c.LEFT)
        self.fake.on("w0")
        self.fake.advance(self.fake.boot)
        self.fake.members["w0"].update(placement="included", membership="serving")
        waker.read()
        self.assertEqual(waker.held["w0"].state, c.ON)
        self.assertIn("w0", waker.kept())

    def test_a_named_machine_already_wanted_running_counts_once(self):
        self.fake.pending.add("b0")
        self.ctl.read()
        self.assertEqual(self.ctl.demand().cpus, 2)

    def test_a_named_machine_the_cluster_does_not_have_is_left_out(self):
        self.fake.pending.add("nope")
        self.ctl.read()
        self.assertEqual(self.ctl.demand().cpus, 2)

    def test_without_wake_on_there_is_room_but_no_worker_named(self):
        waker = c.Controller(Driven(self.fake), config(wake_on=False))
        waker.read()
        self.assertEqual(waker.room_for("r0"), ["w1"])
        self.assertIsNone(waker.wake_target("r0"))

    def test_the_power_on_and_the_way_back_are_in_the_record_in_order(self):
        self.fake.pending.update({"r0", "r1"})
        self.fake.machines["b1"]["shape"]["cpus"] = 2     # 3 on w1 and 2 waiting
        run(self.ctl, self.fake, 200)
        seen = [e["event"] if e["event"] != "vx" else e["verb"] for e in self.ctl.events
                if e.get("worker") == "w0" or (e["event"] == "vx" and e["args"][:1] == ["w0"])]
        self.assertEqual(seen, ["power-on", "up", "undrain", "include", "serving"])


class Reading(unittest.TestCase):
    def test_reads_the_json_vx_gave_in_run_53062503471(self):
        nodes = {"members": [{"name": "worker-0", "kind": "worker", "cpus": 2, "memoryTotal": 6208241664,
                              "memoryGiven": 0, "health": "alive", "membership": "serving",
                              "placement": "included"},
                             {"name": "ctl-0", "kind": "control"}]}
        machines = {"machines": [{"id": "mch_7471186758c8516a232c", "name": "off-wake-busy-b", "on": "worker-0",
                                  "phase": "running", "wanted": "running",
                                  "shape": {"cpus": 1, "memory": 1073741824, "kind": "oci"}},
                                 {"id": "mch_x", "name": "h", "on": None, "phase": "hibernated",
                                  "wanted": "hibernated", "shape": {"cpus": 1, "memory": 1073741824}}]}
        ws = c.read_workers(nodes)
        self.assertEqual(list(ws), ["worker-0"])
        self.assertTrue(ws["worker-0"].serving)
        ms = c.read_machines(machines)
        self.assertEqual(ms["mch_7471186758c8516a232c"].cpus, 1)
        self.assertTrue(ms["mch_7471186758c8516a232c"].runs)
        self.assertFalse(ms["mch_x"].runs)

    def test_replays_every_snapshot_of_run_53062503471_when_it_is_here(self):
        path = os.environ.get("QUIET_SNAPSHOTS")
        if not path:
            self.skipTest("QUIET_SNAPSHOTS not given")
        n = 0
        with open(path) as f:
            for line in f:
                doc = json.loads(line)
                ms = c.read_machines(doc["list"])
                for m in ms.values():
                    self.assertGreaterEqual(m.memory, 0)
                n += 1
        self.assertGreater(n, 0)


if __name__ == "__main__":
    unittest.main()


class TestbedPower(unittest.TestCase):
    """The testbed driver against a stand-in power-on.sh that waits BOOT_DELAY, as cluster.sh's does, then
    leaves a process behind with its pid in qemu.pid."""

    def setUp(self):
        self.work = tempfile.mkdtemp()
        self.dir = os.path.join(self.work, "worker-1")
        os.mkdir(self.dir)
        with open(os.path.join(self.dir, "power-on.sh"), "w") as f:
            f.write('set -eu\nsleep "${BOOT_DELAY:-2}"\nsleep 60 >/dev/null 2>&1 &\necho $! > "%s/qemu.pid"\n'
                    % self.dir)
        self.bed = c.Testbed(self.work, "10.255.255")

    def tearDown(self):
        try:
            with open(os.path.join(self.dir, "qemu.pid")) as f:
                os.kill(int(f.read()), 15)
        except (OSError, ValueError):
            pass

    def test_power_on_returns_before_the_boot_delay_and_the_worker_runs_after_it(self):
        start = time.time()
        self.bed.power_on("worker-1")
        self.assertLess(time.time() - start, 1.0)
        self.assertFalse(self.bed.running("worker-1"))
        self.assertFalse(self.bed.ready("worker-1"))
        end = time.time() + 10
        while not self.bed.running("worker-1") and time.time() < end:
            time.sleep(0.1)
        self.assertTrue(self.bed.running("worker-1"))

    def test_power_on_while_starting_or_running_starts_nothing_more(self):
        self.bed.power_on("worker-1")
        self.bed.power_on("worker-1")
        end = time.time() + 10
        while not self.bed.running("worker-1") and time.time() < end:
            time.sleep(0.1)
        time.sleep(2.5)     # a second script would have written its own pid by now
        out = subprocess.run(["pgrep", "-f", "sleep 60"], capture_output=True, text=True).stdout.split()
        with open(os.path.join(self.dir, "qemu.pid")) as f:
            mine = f.read().strip()
        self.assertIn(mine, out)
        self.assertEqual(len([p for p in out if p == mine]), 1)
        self.assertEqual(self.bed.starts, 1)

    def test_a_worker_name_outside_the_testbed_is_refused(self):
        for bad in ("worker-10", "ctl-0", "worker-x", "../worker-1"):
            with self.assertRaises(c.Refused):
                self.bed.index(bad)



class LivePending(unittest.TestCase):
    """The live port's pending directory: one empty file per waiting machine, named by its id."""

    def test_a_waiting_machine_is_listed_until_it_is_cleared(self):
        d = tempfile.mkdtemp()
        live = c.Live(None, None, pending_dir=d)
        self.assertEqual(live.pending(), set())
        live.set_pending("mch_7471186758c8516a232c", True)
        self.assertEqual(live.pending(), {"mch_7471186758c8516a232c"})
        live.set_pending("mch_7471186758c8516a232c", False)
        live.set_pending("mch_7471186758c8516a232c", False)
        self.assertEqual(live.pending(), set())

    def test_a_machine_id_that_is_not_a_plain_name_is_refused(self):
        live = c.Live(None, None, pending_dir=tempfile.mkdtemp())
        for bad in ("../x", "a/b", ".hidden", ""):
            with self.assertRaises(c.Refused):
                live.set_pending(bad, True)

    def test_with_no_directory_nothing_is_pending_and_a_wait_is_refused(self):
        live = c.Live(None, None)
        self.assertEqual(live.pending(), set())
        with self.assertRaises(c.Refused):
            live.set_pending("mch_1", True)

    def test_a_wake_that_waits_needs_the_directory(self):
        os.environ.setdefault("DRAIN_WORK", tempfile.mkdtemp())
        os.environ.setdefault("DRAIN_NET", "10.255.255")
        err = io.StringIO()
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(err):
            c.main(["wake", "mch_1", "--wait", "60"])
        self.assertIn("--pending", err.getvalue())
