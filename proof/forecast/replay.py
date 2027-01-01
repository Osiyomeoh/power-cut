"""Replays slice.csv's demand through the unchanged proof/quiet/controller.py on test_controller's Fake cluster, as
PROTOCOL.md sets out.

    python3 replay.py fit slice.csv fitted.json                  # days 1 to 7 only
    python3 replay.py score slice.csv fitted.json results.json   # days 7 to 14, only after the eval-freeze tag
"""
import argparse
import csv
import hashlib
import itertools
import json
import math
import os
import subprocess
import sys
from multiprocessing import Pool

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "quiet"))
import controller as c  # noqa: E402
import test_controller as tc  # noqa: E402
import demand  # noqa: E402

STEP = 10                   # seconds: the controller's tick, and how often waiting wakes are looked at
WAIT = 180                  # seconds a wake waits for room before it wakes where the cluster puts it
WORKER = (2, 5918)          # processors, MiB: the live round's workers
MACHINE = (1, 512)          # CPUs, MiB: one app
SHARED = dict(tick=STEP, boot=30, min_on=3, min_workers=1, drain_timeout=900, wake_on=True,
              cpu_budget=2.0, memory_budget=0.9)
PER_WORKER = int(min(WORKER[0] * SHARED["cpu_budget"] // MACHINE[0],
                     WORKER[1] * SHARED["memory_budget"] // MACHINE[1]))
HEADROOM = 1.25             # workers hold the largest training-day demand times this
WAITED_SHARE = 0.01         # the fit's bound on waited wakes
GRID = {"margin": [1.0, 1.1, 1.2, 1.4, 1.6], "window": [600, 1800, 3600], "lead": [1, 2, 4], "hold": [1, 2, 4]}
FITTED = {"always on": [], "reactive": ["margin", "window", "hold"], "yesterday": ["margin", "lead", "hold"],
          "ahead": ["margin", "window", "lead", "hold"]}
ARMS = list(FITTED)
DAY = 1440                  # minutes


def settings(arm):
    keys = FITTED[arm]
    return [dict(zip(keys, values)) for values in itertools.product(*(GRID[k] for k in keys))]


def config_for(arm, setting, workers, boot=30, day=86400):
    kw = dict(SHARED, boot=boot, day=day)
    if arm == "always on":
        kw["min_workers"] = workers
    elif arm == "reactive":
        kw.update(lead=0, day=None)
    elif arm == "yesterday":
        kw["window"] = STEP
    kw.update(setting)
    return c.Config(**kw)


# -------------------------------------------------------------------- demand
def load(path, days):
    """(apps in slice order, {app: wanted per minute over `days`}). Rows for other days are skipped unread."""
    days = list(days)
    counts, apps = {}, []
    with open(path, newline="") as f:
        rows = csv.reader(f)
        if next(rows, None) != ["HashApp", "day"] + [str(i) for i in range(1, demand.MINUTES + 1)]:
            raise ValueError(f"{path}: not a slice header")
        for row in rows:
            app, d = row[0], int(row[1])
            if app not in counts:
                apps.append(app)
                counts[app] = {}
            if d not in days:
                continue
            if len(row) != 2 + demand.MINUTES:
                raise ValueError(f"{path}: {app} day {d} has {len(row)} fields")
            counts[app][d] = [int(v) for v in row[2:]]
    series = {}
    for app in apps:
        missing = [d for d in days if d not in counts[app]]
        if missing:
            raise ValueError(f"{path}: {app} has no row for day(s) {missing}")
        series[app] = demand.wanted(itertools.chain.from_iterable(counts[app][d] for d in days))[0]
    return apps, series


def workers_for(series):
    peak = max(sum(minute) for minute in zip(*series.values()))
    return math.ceil(peak * HEADROOM / PER_WORKER)


# -------------------------------------------------------------------- the replay
class Cluster(tc.Fake):
    def listed(self):
        """The same document as Fake.listed, copied without a JSON round trip."""
        return {"machines": [dict(x, shape=dict(x["shape"])) for x in self.machines.values()]}


def wake_waiting(ctl, ports, waiting, t, wait, wakes):
    """controller.wake_when_room for every waiting wake at once: wake on a kept worker with room under the budget;
    with none, stay named pending until `wait` has passed, then wake where the cluster puts it."""
    if not waiting:
        return
    ctl.read()
    for mid in sorted(waiting, key=lambda k: (waiting[k], k)):
        asked = waiting[mid]
        room = bool(ctl.room_for(mid))
        if not room and t - asked < wait:
            ports.set_pending(mid, True)
            continue
        ctl.act("wake", mid, ctl.wake_target(mid))
        ports.set_pending(mid, False)
        del waiting[mid]
        wakes.append((asked, t - asked, room))
        ctl.read()


def replay(series, config, workers, boot=30, count_from=0, wait=WAIT):
    """Runs the controller over the demand; counts from minute `count_from`."""
    ids = [f"m{i:02d}" for i in range(len(series))]
    flags = list(series.values())
    minutes = len(flags[0])
    names = [f"w{i}" for i in range(workers)]
    fake = Cluster([(n, *WORKER) for n in names], [(mid, names[0], *MACHINE, "hibernated") for mid in ids],
                   boot=boot)
    ports = tc.Driven(fake)
    ctl = c.Controller(ports, config)
    start = count_from * 60
    waiting, wakes, off = {}, [], 0
    t = 0
    for m in range(minutes):
        for k in range(60 // STEP):
            t = m * 60 + k * STEP
            if t:
                fake.advance(STEP)
            if k == 0:
                for mid, f in zip(ids, flags):
                    runs = fake.machines[mid]["phase"] == "running"
                    if f[m] and not runs and mid not in waiting:
                        waiting[mid] = t
                    elif not f[m] and runs:
                        fake.run("hibernate", mid)
                wake_waiting(ctl, ports, waiting, t, wait, wakes)
            ctl.tick()
            wake_waiting(ctl, ports, waiting, t, wait, wakes)
            if t >= start:
                off += STEP * sum(1 for n in names if not fake.powered[n])
    counted = [w for w in wakes if w[0] >= start]
    waits = [w[1] for w in counted if w[1] > 0]
    return {"wakes": len(counted), "waited": len(waits), "wait_total": sum(waits), "wait_max": max(waits, default=0),
            "over_budget": sum(1 for w in counted if not w[2]),
            "unfinished": sum(1 for a in waiting.values() if a >= start),
            "off_seconds": off, "worker_seconds": workers * (minutes - count_from) * 60,
            "power_ons": sum(1 for call in fake.calls if call[1] == "power-on" and call[0] >= start),
            "boot_max": max((b["seconds"] for b in ctl.boots), default=None)}


def best(tried):
    """(setting, metrics, qualified): the most worker-off time among settings whose waited wakes are at most 1% of
    wakes; ties to fewer power-ons, then less total wait. With none qualifying, the fewest waited wakes (ties the same
    way, most off time first)."""
    def rank(sm):
        m = sm[1]
        return -m["off_seconds"], m["power_ons"], m["wait_total"]
    ok = [sm for sm in tried if sm[1]["waited"] <= WAITED_SHARE * sm[1]["wakes"]]
    if ok:
        s, m = min(ok, key=rank)
        return s, m, True
    s, m = min(tried, key=lambda sm: (sm[1]["waited"],) + rank(sm))
    return s, m, False


# -------------------------------------------------------------------- fit and score
JOB = {}


def _init(series, workers, boot, count_from):
    JOB.update(series=series, workers=workers, boot=boot, count_from=count_from)


def _run(task):
    arm, setting = task
    config = config_for(arm, setting, JOB["workers"], boot=JOB["boot"])
    return arm, setting, replay(JOB["series"], config, JOB["workers"], boot=JOB["boot"], count_from=JOB["count_from"])


def sha256(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def run_all(tasks, series, workers, boot, count_from, jobs):
    out = []
    with Pool(jobs, initializer=_init, initargs=(series, workers, boot, count_from)) as pool:
        for i, got in enumerate(pool.imap_unordered(_run, tasks), 1):
            out.append(got)
            print(f"{i}/{len(tasks)} {got[0]} {got[1]}", file=sys.stderr, flush=True)
    order = {json.dumps(t, sort_keys=True): i for i, t in enumerate(tasks)}
    return sorted(out, key=lambda g: order[json.dumps([g[0], g[1]], sort_keys=True)])


def fit(slice_path, out, boot, jobs):
    apps, series = load(slice_path, demand.TRAIN)
    workers = workers_for(series)
    tasks = [[arm, s] for arm in ARMS for s in settings(arm)]
    results = run_all(tasks, series, workers, boot, DAY, jobs)
    doc = {"protocol_sha256": sha256(os.path.join(HERE, "PROTOCOL.md")), "slice_sha256": sha256(slice_path),
           "apps": len(apps), "workers": workers, "boot": boot, "replayed": "days 1 to 7", "counted": "days 2 to 7",
           "arms": {}, "tried": {}}
    for arm in ARMS:
        tried = [(s, m) for a, s, m in results if a == arm]
        setting, metrics, qualified = best(tried)
        doc["arms"][arm] = {"setting": setting, "qualified": qualified, "metrics": metrics}
        doc["tried"][arm] = [{"setting": s, "metrics": m} for s, m in tried]
    with open(out, "w") as f:
        json.dump(doc, f, indent=1)
        f.write("\n")
    print(table(doc["arms"]))


def check_frozen(path, tag):
    """Exits unless `tag` exists and `path` is byte for byte the file it tags."""
    where = os.path.dirname(os.path.realpath(path))

    def git(*args):
        return subprocess.run(["git", "-C", where, *args], capture_output=True)
    top = git("rev-parse", "--show-toplevel")
    if top.returncode:
        sys.exit(f"{path} is not in a git repository")
    rel = os.path.relpath(os.path.realpath(path), os.path.realpath(top.stdout.decode().strip()))
    if git("rev-parse", "-q", "--verify", f"refs/tags/{tag}").returncode:
        sys.exit(f"no {tag} tag: fit, commit the fitted settings, tag that commit {tag}, then score")
    tagged = git("show", f"{tag}:{rel}")
    with open(path, "rb") as f:
        if tagged.returncode or tagged.stdout != f.read():
            sys.exit(f"{path} is not the file the {tag} tag holds")


def score(slice_path, fitted_path, out, tag, jobs):
    check_frozen(fitted_path, tag)
    with open(fitted_path) as f:
        fitted = json.load(f)
    if sha256(slice_path) != fitted["slice_sha256"]:
        sys.exit(f"{slice_path} is not the slice the settings were fitted on")
    _, series = load(slice_path, range(7, 15))
    tasks = [[arm, fitted["arms"][arm]["setting"]] for arm in ARMS]
    results = run_all(tasks, series, fitted["workers"], fitted["boot"], DAY, jobs)
    doc = {"fitted_sha256": sha256(fitted_path), "tag": tag, "replayed": "days 7 to 14", "counted": "days 8 to 14",
           "workers": fitted["workers"], "boot": fitted["boot"],
           "arms": {a: {"setting": s, "metrics": m} for a, s, m in results}}
    with open(out, "w") as f:
        json.dump(doc, f, indent=1)
        f.write("\n")
    print(table(doc["arms"]))


def table(arms):
    rows = ["| Arm | Setting | Wakes | Waited | Total wait | Longest wait | Worker-off | Power-ons | Over budget |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|"]
    for arm, got in arms.items():
        m = got["metrics"]
        setting = ", ".join(f"{k} {v}" for k, v in got["setting"].items()) or "none"
        share = m["waited"] / m["wakes"] if m["wakes"] else 0
        rows.append(f"| {arm} | {setting} | {m['wakes']} | {m['waited']} ({share:.2%}) | {m['wait_total']:.0f} s | "
                    f"{m['wait_max']:.0f} s | {m['off_seconds'] / 3600:.1f} h ({m['off_seconds'] / m['worker_seconds']:.1%})"
                    f" | {m['power_ons']} | {m['over_budget']} |")
    return "\n".join(rows)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fit")
    f.add_argument("slice")
    f.add_argument("fitted")
    f.add_argument("--boot", type=float, default=30, help="seconds from power-on to alive (PROTOCOL.md)")
    s = sub.add_parser("score")
    s.add_argument("slice")
    s.add_argument("fitted")
    s.add_argument("results")
    s.add_argument("--tag", default="eval-freeze")
    for x in (f, s):
        x.add_argument("--jobs", type=int, default=os.cpu_count())
    a = p.parse_args(argv)
    if a.cmd == "fit":
        fit(a.slice, a.fitted, a.boot, a.jobs)
    else:
        score(a.slice, a.fitted, a.results, a.tag, a.jobs)


if __name__ == "__main__":
    main()
