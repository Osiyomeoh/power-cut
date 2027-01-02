"""Switches quiet virtax workers off, and has them on again before the load that needs them comes back.

An outside controller. It reads the cluster with vx and changes it only through vx and each worker's power
switch. Every tick (Controller.tick) it:

  1. reads the workers (vx node list --json) and machines (vx machine list --json) and adds the demand, the
     shape CPUs and memory of every machine wanted running (wakes still under way included), to its history;
  2. forecasts Need(t, H), the larger of the peak over the last `window` seconds and the peak over the same H
     seconds one `day` ago, times `margin` (Forecast.need);
  3. brings back a booting worker once its power driver says it is up and the cluster calls it alive:
     undrain, include. The time from power-on to serving and included is measured: that is L, the boot;
  4. if the workers on and booting can't hold Need over the wake horizon (lead x L + tick), stops emptying a
     worker (undrain, include) or, if none is emptying, powers on as many switched-off workers as it takes;
  5. otherwise, with no worker emptying or booting, empties one: the one with the least memory given, if the
     others hold Need over the off horizon (hold x the wake horizon), it has been on min_on x L, and more than
     min_workers stay on. Emptying is: exclude; hibernate its idle machines; move each busy one, best fit, to
     another worker with room under the budget; drain. A refusal stops it (include again), and the worker then
     stays on min_on x L before it is tried again;
  6. powers an emptying worker off only once the cluster calls it drained, no machine runs on it, and no other
     worker still sends a moved machine's connections out through it, or carry_wait has passed since it drained.

A drain waits for machines and disks, not for connections. When virtax moves a machine live, each connection the
machine opened to the outside through the old worker's card is carried: the new worker sends that flow back
through the old worker until the flow ends, or for up to the cluster's left_behind (3600 s unless set). A worker the
cluster calls drained can still be carrying them, and powering it off cuts them. Before a power-off the controller
reads virtax's own record of them, the VIRTAX_LEFT map on every other worker (left_flows.py), and holds while any
entry there names this worker. At carry_wait it powers off anyway and notes the connections that cuts; carry_wait 0
is the power-off as a drain alone allows it, with the same note.

A worker's capacity is its CPUs x cpu_budget and its memory x memory_budget. Moves and wakes go best fit (the
fullest worker that still has room), so load gathers on few workers and the rest empty out: virtax's own
placement spreads by memory given / total (cluster/src/apply/place.rs), which leaves every worker part full.

Reactive is the same code with lead 0 and no day-ago look (--reactive): it acts only once Need is already
here. Sample, test and replay modes don't exist in this file: every port here is the live one, or the caller's.
"""

import argparse
import bisect
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field

ON, EMPTYING, OFF, BOOTING, LEFT = "on", "emptying", "off", "booting", "left"
# LEFT: a worker the controller found not in use (excluded, draining or dead) and never touches.


class Refused(Exception):
    """vx or a power driver refused or failed an action."""


@dataclass
class Load:
    cpus: float = 0.0
    memory: float = 0.0

    def __add__(self, o):
        return Load(self.cpus + o.cpus, self.memory + o.memory)

    def __sub__(self, o):
        return Load(self.cpus - o.cpus, self.memory - o.memory)

    def holds(self, need):
        return self.cpus >= need.cpus - 1e-9 and self.memory >= need.memory - 1e-9


@dataclass
class Worker:
    name: str
    cpus: float
    memory: float
    given: float
    health: str
    membership: str
    placement: str

    @property
    def alive(self):
        return self.health == "alive"

    @property
    def serving(self):
        return self.membership == "serving"

    @property
    def usable(self):
        return self.alive and self.serving and self.placement == "included"


@dataclass
class Machine:
    id: str
    name: str
    on: str
    phase: str
    wanted: str
    cpus: float
    memory: float
    moving: bool = False

    @property
    def runs(self):
        return self.phase == "running"

    @property
    def wants(self):
        return self.wanted == "running"

    @property
    def holds_room(self):
        """It takes room on its worker: running, or on its way to running."""
        return self.runs or self.wants

    @property
    def settled(self):
        return self.phase == self.wanted and not self.moving

    @property
    def load(self):
        return Load(self.cpus, self.memory)


def read_workers(doc):
    """The workers in vx node list --json (its members of kind worker)."""
    out = {}
    for m in doc.get("members", []):
        if m.get("kind") != "worker":
            continue
        out[m["name"]] = Worker(m["name"], float(m.get("cpus") or 0), float(m.get("memoryTotal") or 0),
                                float(m.get("memoryGiven") or 0), str(m.get("health") or "").lower(),
                                str(m.get("membership") or "").lower(), str(m.get("placement") or "").lower())
    return out


def read_machines(doc):
    """The machines in vx machine list --json."""
    out = {}
    for m in doc.get("machines", []):
        shape = m.get("shape") or {}
        out[m["id"]] = Machine(m["id"], m.get("name") or "", m.get("on") or "", str(m.get("phase") or "").lower(),
                               str(m.get("wanted") or "").lower(), float(shape.get("cpus") or 0),
                               float(shape.get("memory") or 0), bool(m.get("moving") or m.get("arriving")))
    return out


class Forecast:
    """The demand history and Need(t, H). day None: no day-ago look (reactive)."""

    def __init__(self, window, day, margin):
        self.window, self.day, self.margin = window, day, margin
        self.history = []  # (t, cpus, memory), in time order

    def add(self, t, load):
        sample = (t, load.cpus, load.memory)
        if self.history and t < self.history[-1][0]:
            bisect.insort(self.history, sample)
        else:
            self.history.append(sample)
        keep = t - self.window - (self.day or 0)
        if self.history[0][0] < keep:
            self.history = self.history[bisect.bisect_left(self.history, (keep,)):]

    def peak(self, start, end, closed):
        """The largest CPUs and memory sampled in [start, end] (closed) or [start, end)."""
        i = bisect.bisect_left(self.history, (start,))
        got = Load()
        for t, cpus, memory in self.history[i:]:
            if t > end or (t == end and not closed):
                break
            got = Load(max(got.cpus, cpus), max(got.memory, memory))
        return got

    def need(self, t, horizon):
        recent = self.peak(t - self.window, t, closed=True)
        ahead = Load() if self.day is None else self.peak(t - self.day, t - self.day + horizon, closed=False)
        return Load(max(recent.cpus, ahead.cpus) * self.margin, max(recent.memory, ahead.memory) * self.margin)


@dataclass
class Config:
    tick: float = 10            # seconds between ticks
    boot: float = 60            # L, power-on to serving and included, until one is measured
    window: float = 1800        # the recent peak's window
    day: float = 86400          # how far back the same time is; None for no day-ago look
    margin: float = 1.2
    cpu_budget: float = 0.8
    memory_budget: float = 0.9
    min_workers: int = 1
    wake_on: bool = True        # the cluster's vx has wake --on (proof/quiet/wake-on.patch)
    lead: float = 2             # the wake horizon is lead x L + tick; 0 is reactive
    hold: float = 2             # the off horizon is hold x the wake horizon
    min_on: float = 3           # a worker stays on min_on x L before it is emptied
    learn_boot: bool = True     # L is the longest boot measured, if longer than `boot`
    drain_timeout: float = 900  # an emptying worker not drained by then is brought back
    carry_wait: float = 600     # the longest a drained worker is held on for the connections it still carries


@dataclass
class Held:
    """What the controller keeps about one worker."""
    state: str
    since: float
    powered_at: float = 0.0
    drain_sent: bool = False
    stop: bool = False          # emptying is being stopped; an include or undrain failed and is retried
    up: bool = False            # booting, and seen alive and up: noted once
    drained_at: float = 0.0     # emptying: when it was first seen drained with nothing on it
    carrying: str = ""          # emptying: the connections last read as carried for it ("unknown" if unread)


class Controller:
    """The controller. ports: now(), nodes(), machines(), act(verb, *args), power_on(w), power_off(w),
    ready(w) (the power driver says the worker is up), carried(w, others) (the connections the workers named in
    others still send out through w: a list, or Refused when they can't be read), is_idle(machine id)."""

    def __init__(self, ports, config, log=None):
        self.ports, self.config, self.log = ports, config, log
        self.forecast = Forecast(config.window, config.day, config.margin)
        self.held = {}
        self.boots = []            # {"worker", "at", "seconds"}
        self.events = []
        self.workers, self.machines = {}, {}
        self.fresh = set()         # workers this tick brought back into use, which the last read shows excluded
        self.pending = set()       # machines a wake is waiting to wake, for want of room: demand too
        self.now = 0.0

    # ---------------------------------------------------------------- reading
    def read(self):
        self.now = self.ports.now()
        self.workers = read_workers(self.ports.nodes())
        self.machines = read_machines(self.ports.machines())
        self.pending = {m for m in self.ports.pending() if m in self.machines}
        self.fresh = set()
        for name, w in self.workers.items():
            if name not in self.held:
                self.held[name] = Held(ON if w.usable else LEFT, self.now)
            elif self.held[name].state == LEFT and w.usable:
                self.held[name] = Held(ON, self.now)    # someone put it back into use
                self.note("taken-on", worker=name)

    def adopt_off(self, name):
        """Takes a worker that is already switched off, excluded and drained as one of the controller's."""
        self.held[name] = Held(OFF, self.ports.now())

    def demand(self):
        """The machines wanted running, and those a wake is waiting for room to wake."""
        total = Load()
        for m in self.machines.values():
            if m.wants or m.id in self.pending:
                total += m.load
        return total

    def used(self, name):
        total = Load()
        for m in self.machines.values():
            if m.on == name and m.holds_room:
                total += m.load
        return total

    def cap(self, name):
        w = self.workers[name]
        return Load(w.cpus * self.config.cpu_budget, w.memory * self.config.memory_budget)

    def in_state(self, *states):
        return sorted(n for n, h in self.held.items() if h.state in states and n in self.workers)

    def kept(self):
        """Workers on and in use: where machines may go."""
        return [n for n in self.in_state(ON) if self.workers[n].usable or
                (n in self.fresh and self.workers[n].alive)]

    def capacity(self):
        """The workers on and in use, and those booting."""
        total = Load()
        for n in self.kept() + self.in_state(BOOTING):
            total += self.cap(n)
        return total

    def boot(self):
        measured = max((b["seconds"] for b in self.boots), default=0)
        return max(self.config.boot, measured) if self.config.learn_boot else self.config.boot

    def wake_horizon(self):
        return self.config.lead * self.boot() + self.config.tick

    def off_horizon(self):
        return self.config.hold * self.wake_horizon()

    # ---------------------------------------------------------------- the tick
    def tick(self):
        self.read()
        self.forecast.add(self.now, self.demand())
        self.retry_stops()
        self.bring_back()
        need = self.forecast.need(self.now, self.wake_horizon())
        short = not self.capacity().holds(need)
        if short:
            self.make_room(need)
        else:
            self.finish_emptying()
            self.maybe_empty()
        self.note("tick", demand=vars(self.demand()), need=vars(need), capacity=vars(self.capacity()),
                  short=short, boot=self.boot(), pending=sorted(self.pending),
                  workers={n: h.state for n, h in sorted(self.held.items())})

    def retry_stops(self):
        for n in self.in_state(EMPTYING):
            if self.held[n].stop:
                self.stop_emptying(n, "retry")

    def bring_back(self):
        for n in self.in_state(BOOTING):
            w, h = self.workers[n], self.held[n]
            if not (w.alive and self.ports.ready(n)):
                continue
            if not h.up:
                h.up = True
                self.note("up", worker=n, seconds=self.now - h.powered_at)
            if w.serving and w.placement == "included":
                seconds = self.now - h.powered_at
                self.boots.append({"worker": n, "at": self.now, "seconds": seconds})
                self.held[n] = Held(ON, self.now)
                self.note("serving", worker=n, seconds=seconds)
                continue
            try:
                if not w.serving:
                    self.act("undrain", n)
                if w.placement != "included":
                    self.act("include", n)
            except Refused as e:
                self.note("refused", worker=n, detail=str(e))

    def make_room(self, need):
        for n in self.in_state(EMPTYING):
            self.stop_emptying(n, "need")
        if self.capacity().holds(need):
            return
        off = sorted(self.in_state(OFF), key=lambda n: (-self.cap(n).cpus, -self.cap(n).memory, n))
        for n in off:
            try:
                self.ports.power_on(n)
            except Refused as e:
                self.note("refused", worker=n, detail=f"power on: {e}")
                continue
            self.held[n] = Held(BOOTING, self.now, powered_at=self.now)
            self.note("power-on", worker=n, need=vars(need))
            if self.capacity().holds(need):
                return
        self.note("short", need=vars(need), capacity=vars(self.capacity()))

    def finish_emptying(self):
        for n in self.in_state(EMPTYING):
            w, h = self.workers[n], self.held[n]
            if h.stop:
                continue
            on_it = [m.id for m in self.machines.values() if m.on == n and m.holds_room]
            if w.membership == "drained" and not on_it:
                if not h.drained_at:
                    h.drained_at = self.now
                flows = self.carried(n)
                waited = self.now - h.drained_at
                if (flows is None or flows) and waited < self.config.carry_wait:
                    continue
                try:
                    self.ports.power_off(n)
                except Refused as e:
                    self.note("refused", worker=n, detail=f"power off: {e}")
                    self.stop_emptying(n, "power off failed")
                    continue
                self.held[n] = Held(OFF, self.now)
                self.note("power-off", worker=n, membership=w.membership, machines=len(on_it), waited=waited,
                          cut="unknown" if flows is None else len(flows), flows=(flows or [])[:16])
            elif self.now - h.since > self.config.drain_timeout:
                self.stop_emptying(n, f"not drained after {self.config.drain_timeout:.0f} s ({w.membership}, "
                                      f"{len(on_it)} machines)")

    def carried(self, n):
        """The connections the other workers on still send out through n, as virtax records them; None when any
        of them can't be read. A change is noted."""
        others = [k for k in sorted(self.workers) if k != n and self.workers[k].alive and
                  self.held[k].state not in (OFF, BOOTING)]
        h = self.held[n]
        try:
            flows = list(self.ports.carried(n, others))
            seen, detail = str(len(flows)), None
        except Refused as e:
            flows, seen, detail = None, "unknown", str(e)
        if seen != h.carrying:
            h.carrying = seen
            self.note("carried", worker=n, count=seen, waited=self.now - h.drained_at, asked=others,
                      flows=(flows or [])[:16], **({"detail": detail} if detail else {}))
        return flows

    def maybe_empty(self):
        if self.in_state(EMPTYING, BOOTING):
            return
        kept = self.kept()
        if len(kept) <= self.config.min_workers:
            return
        need = self.forecast.need(self.now, self.off_horizon())
        for n in sorted(kept, key=lambda k: (self.workers[k].given, k)):
            if self.now - self.held[n].since < self.config.min_on * self.boot():
                continue
            rest = [k for k in kept if k != n]
            room = Load()
            for k in rest:
                room += self.cap(k)
            if not room.holds(need):
                continue
            plan = self.plan(n, rest)
            if plan is None:
                continue
            self.empty(n, *plan, need=need)
            return

    def plan(self, n, rest):
        """The idle machines to hibernate and the (machine, worker) moves that empty n, or None."""
        on_it = [m for m in self.machines.values() if m.on == n and (m.holds_room or m.moving)]
        if any(not m.settled for m in on_it):
            return None     # a machine changing phase or moving: not this tick
        room = {k: self.cap(k) - self.used(k) for k in rest}
        idle, moves = [], []
        for m in sorted(on_it, key=lambda m: (-m.cpus, -m.memory, m.id)):
            if self.ports.is_idle(m.id):
                idle.append(m.id)
                continue
            fits = [k for k in rest if room[k].holds(m.load)]
            if not fits:
                return None
            k = min(fits, key=lambda k: (room[k].cpus - m.cpus, room[k].memory - m.memory, k))
            room[k] = room[k] - m.load
            moves.append((m.id, k))
        return idle, moves

    def empty(self, n, idle, moves, need):
        self.held[n] = Held(EMPTYING, self.now)
        self.note("empty", worker=n, idle=idle, moves=moves, need=vars(need))
        try:
            self.act("exclude", n)
            for mid in idle:
                self.act("hibernate", mid)
            for mid, k in moves:
                self.act("move", mid, k)
            self.act("drain", n)
            self.held[n].drain_sent = True
        except Refused as e:
            self.stop_emptying(n, f"refused: {e}")

    def stop_emptying(self, n, why):
        h = self.held[n]
        try:
            if h.drain_sent or not self.workers[n].serving:
                self.act("undrain", n)
            self.act("include", n)
        except Refused as e:
            h.stop = True
            self.note("refused", worker=n, detail=f"stopping ({why}): {e}")
            return
        self.held[n] = Held(ON, self.now)
        self.fresh.add(n)
        self.note("stopped", worker=n, why=why)

    # ---------------------------------------------------------------- wakes
    def room_for(self, machine_id):
        """The kept workers with room under the budget for the machine, fullest first (best fit)."""
        m = self.machines[machine_id]
        room = {k: self.cap(k) - self.used(k) for k in self.kept()}
        fits = [k for k in room if room[k].holds(m.load)]
        return sorted(fits, key=lambda k: (room[k].cpus - m.cpus, room[k].memory - m.memory, k))

    def wake_target(self, machine_id):
        """The worker to wake a machine on: the fullest kept one with room. None: leave it to the cluster (no
        room, or vx without wake --on)."""
        fits = self.room_for(machine_id)
        return fits[0] if fits and self.config.wake_on else None

    def wake(self, machine_id):
        self.read()
        on = self.wake_target(machine_id)
        self.act("wake", machine_id, on)
        return on

    def wake_when_room(self, machine_id, wait, pause):
        """Wakes the machine on a kept worker with room under the budget. With none, it waits up to `wait`
        seconds, calling pause() between looks, with the machine named as pending so the controller counts it in
        demand and powers a worker on for it. Past `wait` it wakes where the cluster puts it, and says so."""
        start = self.ports.now()
        named = False
        try:
            self.read()
            while not self.room_for(machine_id) and self.ports.now() - start < wait:
                if not named:
                    self.ports.set_pending(machine_id, True)
                    named = True
                pause()
                self.read()
            room = bool(self.room_for(machine_id))
            on = self.wake_target(machine_id)
            asked = self.ports.now()
            self.act("wake", machine_id, on)
        finally:
            if named:
                self.ports.set_pending(machine_id, False)
        return {"machine": machine_id, "on": on, "room": room, "requested": start, "waited": asked - start,
                "took": self.ports.now() - asked}

    # ---------------------------------------------------------------- acting and the record
    def act(self, verb, *args):
        self.ports.act(verb, *args)
        self.note("vx", verb=verb, args=list(args))

    def note(self, event, **detail):
        row = {"t": self.now, "event": event, **detail}
        if event != "tick":
            self.events.append(row)
        if self.log:
            self.log.write(json.dumps(row) + "\n")
            self.log.flush()

    # ---------------------------------------------------------------- the state file
    def save(self, path):
        doc = {"forecast": self.forecast.history, "boots": self.boots,
               "held": {n: vars(h) for n, h in self.held.items()}}
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(doc, f)
        os.replace(tmp, path)

    def load(self, path):
        with open(path) as f:
            doc = json.load(f)
        self.forecast.history = [tuple(s) for s in doc.get("forecast", [])]
        self.boots = doc.get("boots", [])
        self.held = {n: Held(**h) for n, h in doc.get("held", {}).items()}


# -------------------------------------------------------------------- the live ports
VERBS = {
    "exclude": lambda w: ["node", "exclude", w],
    "include": lambda w: ["node", "include", w],
    "drain": lambda w: ["node", "drain", w],
    "undrain": lambda w: ["node", "undrain", w],
    "hibernate": lambda m: ["machine", "hibernate", m, "--wait"],
    "move": lambda m, to: ["machine", "move", m, "--to", to, "--wait"],
    "wake": lambda m, on=None: ["machine", "wake", m] + (["--on", on] if on else []) + ["--wait"],
}


PLAIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*\Z")


def run_quiet(argv, timeout):
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise Refused(f"{' '.join(argv)}: no answer in {timeout} s")
    if r.returncode:
        raise Refused(f"{' '.join(argv)}: {(r.stderr or r.stdout).strip()[:300]}")
    return r.stdout


class Testbed:
    """The power of proof/drain/cluster.sh's workers: worker-N is a QEMU virtual server at NET.2N, started by
    WORK/worker-N/power-on.sh, with its pid in WORK/worker-N/qemu.pid. A real site needs a driver with the same
    three calls for its own switch (a BMC, a PDU); none is built here. Carried connections are read over SSH, by
    running left_flows.py as root on each worker asked."""

    def __init__(self, work, net):
        self.work, self.net = work, net
        self.starting = {}      # worker: its power-on.sh, while it runs
        self.starts = 0
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "left_flows.py"), "rb") as f:
            self.left_flows = f.read()

    def index(self, w):
        head, _, n = w.rpartition("-")
        if head != "worker" or not n.isdigit() or int(n) > 9:
            raise Refused(f"{w} is not one of the testbed's workers")
        return int(n)

    def running(self, w):
        pid_file = os.path.join(self.work, w, "qemu.pid")
        try:
            with open(pid_file) as f:
                os.kill(int(f.read().strip()), 0)
            return True
        except (OSError, ValueError):
            return False

    def address(self, w):
        """The worker's card address: what VIRTAX_LEFT names as the old worker."""
        return f"{self.net}.2{self.index(w)}"

    def ssh(self, w, command, timeout):
        return ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={timeout}", f"ubuntu@{self.address(w)}",
                command]

    def carried(self, w, others):
        address, flows = self.address(w), []
        for k in others:
            argv = self.ssh(k, f"sudo -n python3 -I - --worker {address}", 5)
            try:
                r = subprocess.run(argv, input=self.left_flows, capture_output=True, timeout=30)
            except subprocess.TimeoutExpired:
                raise Refused(f"reading {k}'s carried connections: no answer in 30 s")
            if r.returncode:
                raise Refused(f"reading {k}'s carried connections: {r.stderr.decode(errors='replace').strip()[:300]}")
            try:
                flows += [dict(f, on=k) for f in json.loads(r.stdout)["flows"]]
            except (ValueError, KeyError, TypeError) as e:
                raise Refused(f"reading {k}'s carried connections: {e}")
        return flows

    def power_off(self, w):
        subprocess.run(self.ssh(w, "sudo systemctl poweroff", 5), capture_output=True, timeout=30)
        end = time.time() + 120
        while time.time() < end:
            if not self.running(w):
                return
            time.sleep(0.5)
        raise Refused(f"{w} still running 120 s after its poweroff")

    def power_on(self, w):
        """Starts power-on.sh and returns: it waits BOOT_DELAY (a physical server's firmware start) before QEMU
        starts, and the controller's tick goes on meanwhile. A worker running, or whose script hasn't ended, is
        left alone."""
        self.index(w)
        starting = self.starting.get(w)
        if self.running(w) or (starting and starting.poll() is None):
            return
        log = open(os.path.join(self.work, w, "power-on.log"), "a")
        try:
            self.starting[w] = subprocess.Popen(["bash", os.path.join(self.work, w, "power-on.sh")],
                                                stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                                start_new_session=True)
        except OSError as e:
            raise Refused(f"power-on.sh for {w}: {e}")
        finally:
            log.close()
        self.starts += 1

    def ready(self, w):
        if not self.running(w):
            return False
        r = subprocess.run(self.ssh(w, "systemctl is-active --quiet virtax-worker", 3), capture_output=True,
                           timeout=15)
        return r.returncode == 0


class Live:
    """vx for the cluster, a power driver for the switch (which also reads the carried connections), an idle list
    for the machines, and a directory where a waiting wake leaves an empty file named by its machine's id."""

    def __init__(self, power, idle_file, vx="vx", pending_dir=None):
        self.power, self.idle_file, self.vx, self.pending_dir = power, idle_file, vx, pending_dir

    def now(self):
        return time.time()

    def nodes(self):
        return json.loads(run_quiet([self.vx, "node", "list", "--json"], 60))

    def machines(self):
        return json.loads(run_quiet([self.vx, "machine", "list", "--json"], 60))

    def act(self, verb, *args):
        run_quiet([self.vx] + VERBS[verb](*args), 600)

    def power_on(self, w):
        self.power.power_on(w)

    def power_off(self, w):
        self.power.power_off(w)

    def ready(self, w):
        return self.power.ready(w)

    def carried(self, w, others):
        return self.power.carried(w, others)

    def pending(self):
        if not self.pending_dir:
            return set()
        try:
            return {n for n in os.listdir(self.pending_dir) if PLAIN.match(n)}
        except FileNotFoundError:
            return set()

    def set_pending(self, machine_id, waiting):
        if not self.pending_dir:
            raise Refused("no pending directory: the controller would not hear of this wake")
        if not PLAIN.match(machine_id):
            raise Refused(f"{machine_id!r} is not a machine id")
        path = os.path.join(self.pending_dir, machine_id)
        if waiting:
            os.makedirs(self.pending_dir, exist_ok=True)
            open(path, "w").close()
        else:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass

    def is_idle(self, machine_id):
        """Only a machine named in the idle file is idle: virtax reports no idleness of its own."""
        if not self.idle_file:
            return False
        try:
            with open(self.idle_file) as f:
                return machine_id in {line.strip() for line in f}
        except FileNotFoundError:
            return False


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run", help="tick until stopped, or for --for seconds")
    for name, default in [("tick", 10), ("boot", 60), ("window", 1800), ("day", 86400), ("margin", 1.2),
                          ("cpu-budget", 0.8), ("memory-budget", 0.9), ("lead", 2), ("hold", 2), ("min-on", 3),
                          ("drain-timeout", 900), ("carry-wait", 600)]:
        r.add_argument(f"--{name}", type=float, default=default)
    r.add_argument("--min-workers", type=int, default=1)
    r.add_argument("--reactive", action="store_true", help="lead 0 and no day-ago look")
    r.add_argument("--state", required=True, help="the state file, read at start if it is there")
    r.add_argument("--log", required=True, help="the JSON-lines record of every tick and action")
    r.add_argument("--idle", help="a file of machine ids the workload calls idle; without it none is")
    r.add_argument("--for", dest="seconds", type=float, help="stop after this long")
    r.add_argument("--adopt-off", nargs="*", default=[], help="workers already off, excluded and drained")
    w = sub.add_parser("wake", help="wake one machine on a kept worker with room, waiting --wait seconds for it")
    w.add_argument("machine")
    w.add_argument("--wait", type=float, default=0, help="seconds to wait for room under the budget")
    w.add_argument("--look", type=float, default=5, help="seconds between looks while waiting")
    for name, default in [("cpu-budget", 0.8), ("memory-budget", 0.9)]:
        w.add_argument(f"--{name}", type=float, default=default, help="the running controller's")
    for s in (r, w):
        s.add_argument("--pending", help="the directory of waiting wakes (the same for run and wake)")
        s.add_argument("--no-wake-on", action="store_true", help="the cluster's vx has no wake --on")
        s.add_argument("--power", choices=["testbed"], default="testbed")
        s.add_argument("--vx", default="vx")
    a = p.parse_args(argv)
    if a.command == "wake" and a.wait > 0 and not a.pending:
        p.error("a wake that waits needs --pending: the controller counts a waiting wake only from there")

    work, net = os.environ.get("DRAIN_WORK"), os.environ.get("DRAIN_NET")
    if not (work and net):
        p.error("the testbed's DRAIN_WORK and DRAIN_NET are not set: source cluster.sh's env.sh first")
    power = Testbed(work, net)

    if a.command == "wake":
        cfg = Config(wake_on=not a.no_wake_on, cpu_budget=a.cpu_budget, memory_budget=a.memory_budget)
        ctl = Controller(Live(power, None, a.vx, a.pending), cfg)
        print(json.dumps(ctl.wake_when_room(a.machine, a.wait, lambda: time.sleep(a.look))))
        return 0

    cfg = Config(tick=a.tick, boot=a.boot, window=a.window, day=None if a.reactive else a.day, margin=a.margin,
                 cpu_budget=a.cpu_budget, memory_budget=a.memory_budget, min_workers=a.min_workers,
                 wake_on=not a.no_wake_on, lead=0 if a.reactive else a.lead, hold=a.hold, min_on=a.min_on,
                 drain_timeout=a.drain_timeout, carry_wait=a.carry_wait)
    with open(a.log, "a") as log:
        ctl = Controller(Live(power, a.idle, a.vx, a.pending), cfg, log)
        if os.path.exists(a.state):
            ctl.load(a.state)
        for name in a.adopt_off:
            ctl.adopt_off(name)
        ctl.note("start", config=vars(cfg), idle=a.idle or "none given: every machine counts as busy")
        end = None if a.seconds is None else time.time() + a.seconds
        while end is None or time.time() < end:
            started = time.time()
            try:
                ctl.tick()
            except (Refused, OSError, ValueError) as e:
                ctl.note("tick-failed", detail=str(e))
            ctl.save(a.state)
            time.sleep(max(0.0, cfg.tick - (time.time() - started)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
