"""The forecast test's demand, from the Azure Functions trace 2019 (CC-BY 4.0; PROTOCOL.md has the citation).

    tar -xJf azurefunctions_dataset2019_azurefunctions-dataset2019.tar.xz -C TRACE_DIR
    python3 -I demand.py derive TRACE_DIR slice.csv

One app is one virtax machine, wanted in a minute when the app had an invocation in that minute or the nine before it.
The apps are chosen from the training days (1 to 7) only; slice.csv then holds their invocations for all 14 days.
"""
import csv
import hashlib
import os
import sys

MINUTES = 1440
DAYS = range(1, 15)
TRAIN = range(1, 8)
HELD = range(8, 15)
KEEP = 10                  # minutes an app's machine stays wanted after an invocation, counting that minute
LOW, HIGH = 0.10, 0.90     # the share of each training day's minutes its machine must be wanted in
N_APPS = 48
HEAD = ["HashOwner", "HashApp", "HashFunction", "Trigger"] + [str(i) for i in range(1, MINUTES + 1)]
ZEROS = (0,) * MINUTES


def day_file(folder, d):
    return os.path.join(folder, f"invocations_per_function_md.anon.d{d:02d}.csv")


def wanted(invoked, keep=KEEP, since=None):
    """Per minute, whether the machine is wanted: an invocation within the last `keep` minutes, counting this one.
    since: minutes since the last invocation before this span (None: none). Returns the flags and the new since."""
    out = []
    for x in invoked:
        since = 0 if x else (None if since is None else since + 1)
        out.append(since is not None and since < keep)
    return out, since


def read_day(path, only=None):
    """{HashApp: (http, counts)} for one day file: invocations per minute, summed over the app's functions."""
    apps = {}
    with open(path, newline="") as f:
        rows = csv.reader(f)
        if next(rows, None) != HEAD:
            raise ValueError(f"{path}: not the trace's invocations header")
        for row in rows:
            app = row[1]
            if only is not None and app not in only:
                continue
            if len(row) != len(HEAD):
                raise ValueError(f"{path}: a row of {len(row)} fields")
            http, counts = apps.get(app) or (False, [0] * MINUTES)
            for i, v in enumerate(row[4:]):
                if v != "0":
                    counts[i] += int(v)
            apps[app] = (http or row[3] == "http", counts)
    return apps


def choose(stats, n=N_APPS):
    """The apps with an http function whose machine is wanted in LOW..HIGH of every training day's minutes,
    ordered by the sha256 of HashApp, the first n."""
    ok = [a for a, s in stats.items() if s["http"] and all(LOW <= x <= HIGH for x in s["shares"])]
    return sorted(ok, key=lambda a: hashlib.sha256(a.encode()).hexdigest())[:n]


def select(folder, n=N_APPS):
    """The chosen apps, read from the training days' files only."""
    since, http, shares = {}, set(), {}
    for d in TRAIN:
        day = read_day(day_file(folder, d))
        for app in set(day) | set(since):
            got = day.get(app)
            if got and got[0]:
                http.add(app)
            flags, since[app] = wanted(got[1] if got else ZEROS, KEEP, since.get(app))
            shares.setdefault(app, {})[d] = sum(flags) / MINUTES
    stats = {a: {"http": a in http, "shares": [s.get(d, 0.0) for d in TRAIN]} for a, s in shares.items()}
    return choose(stats, n)


def derive(folder, out, n=N_APPS):
    """Writes slice.csv: HashApp, day, then the invocations in each of the day's 1440 minutes."""
    chosen = select(folder, n)
    keep = set(chosen)
    with open(out, "w", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["HashApp", "day"] + [str(i) for i in range(1, MINUTES + 1)])
        for d in DAYS:
            day = read_day(day_file(folder, d), only=keep)
            for app in chosen:
                w.writerow([app, d] + list(day[app][1] if app in day else ZEROS))
    return chosen


def main(argv):
    if len(argv) != 4 or argv[1] != "derive":
        sys.exit("usage: demand.py derive TRACE_DIR slice.csv")
    chosen = derive(argv[2], argv[3])
    print(f"{len(chosen)} apps written to {argv[3]}")


if __name__ == "__main__":
    main(sys.argv)
