"""Tests for demand.py and replay.py: python3 -m unittest test_forecast (from proof/forecast)."""
import csv
import hashlib
import json
import os
import subprocess
import tempfile
import unittest

import replay as r
import demand as tr

HEAD = ["HashOwner", "HashApp", "HashFunction", "Trigger"] + [str(i) for i in range(1, 1441)]


def day_rows(folder, d, rows, head=HEAD):
    """Writes one day file: rows of (app, function, trigger, {minute (0-based): count})."""
    path = os.path.join(folder, f"invocations_per_function_md.anon.d{d:02d}.csv")
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(head)
        for app, fn, trigger, hits in rows:
            counts = [0] * 1440
            for m, n in hits.items():
                counts[m] = n
            w.writerow(["owner", app, fn, trigger] + counts)
    return path


def every(step, n=1440):
    """An invocation every `step` minutes."""
    return {m: 1 for m in range(0, n, step)}


def half_day():
    """Invoked through the first half of the day: wanted about 50% of minutes."""
    return {m: 1 for m in range(0, 720, 5)}


class Wanted(unittest.TestCase):
    def test_keep_alive_covers_the_invocation_minute_and_the_nine_after(self):
        flags, since = tr.wanted([0, 0, 0, 1, 0] + [0] * 15, keep=10)
        self.assertEqual([i for i, x in enumerate(flags) if x], list(range(3, 13)))
        self.assertEqual(since, 16)

    def test_keep_alive_carries_across_days(self):
        _, since = tr.wanted([0] * 1439 + [1], keep=10)
        flags, _ = tr.wanted([0] * 20, keep=10, since=since)
        self.assertEqual([i for i, x in enumerate(flags) if x], list(range(0, 9)))

    def test_never_invoked_is_never_wanted(self):
        flags, since = tr.wanted([0] * 30, keep=10)
        self.assertFalse(any(flags))
        self.assertIsNone(since)


class ReadDay(unittest.TestCase):
    def test_sums_an_apps_functions_and_notes_http(self):
        with tempfile.TemporaryDirectory() as d:
            path = day_rows(d, 1, [("a", "f1", "http", {0: 2, 5: 1}), ("a", "f2", "timer", {0: 3}),
                                   ("b", "f3", "queue", {7: 4})])
            day = tr.read_day(path)
        self.assertEqual(day["a"][0], True)
        self.assertEqual(day["a"][1][0], 5)
        self.assertEqual(day["a"][1][5], 1)
        self.assertEqual(day["b"][0], False)
        self.assertEqual(sum(day["b"][1]), 4)

    def test_only_keeps_the_named_apps(self):
        with tempfile.TemporaryDirectory() as d:
            path = day_rows(d, 1, [("a", "f1", "http", {0: 1}), ("b", "f2", "http", {0: 1})])
            self.assertEqual(set(tr.read_day(path, only={"b"})), {"b"})

    def test_refuses_a_file_with_another_header(self):
        with tempfile.TemporaryDirectory() as d:
            path = day_rows(d, 1, [], head=HEAD[:-1])
            with self.assertRaises(ValueError):
                tr.read_day(path)


class Choose(unittest.TestCase):
    def test_needs_http_and_every_training_day_between_10_and_90_percent(self):
        ok = [0.5] * 7
        stats = {"http-ok": {"http": True, "shares": ok},
                 "no-http": {"http": False, "shares": ok},
                 "one-day-asleep": {"http": True, "shares": [0.5] * 6 + [0.05]},
                 "one-day-always": {"http": True, "shares": [0.95] + [0.5] * 6},
                 "edges": {"http": True, "shares": [0.10, 0.90] + [0.5] * 5}}
        self.assertEqual(sorted(tr.choose(stats, 48)), ["edges", "http-ok"])

    def test_orders_by_sha256_of_the_app_and_takes_the_first_n(self):
        stats = {f"app{i}": {"http": True, "shares": [0.5] * 7} for i in range(10)}
        want = sorted(stats, key=lambda a: hashlib.sha256(a.encode()).hexdigest())[:3]
        self.assertEqual(tr.choose(stats, 3), want)


class Select(unittest.TestCase):
    def training_days(self, d):
        for day in tr.TRAIN:
            day_rows(d, day, [("good", "f", "http", half_day()), ("timer", "f", "timer", half_day()),
                              ("busy", "f", "http", every(1))])

    def test_reads_the_training_days_only(self):
        with tempfile.TemporaryDirectory() as d:
            self.training_days(d)   # days 8 to 14 are not there at all
            self.assertEqual(tr.select(d), ["good"])

    def test_held_out_days_do_not_change_the_choice(self):
        with tempfile.TemporaryDirectory() as d:
            self.training_days(d)
            for day in tr.HELD:
                day_rows(d, day, [("timer", "f", "http", half_day()), ("busy", "f", "http", half_day())])
            self.assertEqual(tr.select(d), ["good"])

    def test_derive_writes_every_day_for_the_chosen_apps(self):
        with tempfile.TemporaryDirectory() as d:
            self.training_days(d)
            for day in tr.HELD:
                day_rows(d, day, [("good", "f", "http", {3: 7})])
            out = os.path.join(d, "slice.csv")
            self.assertEqual(tr.derive(d, out), ["good"])
            with open(out, newline="") as f:
                rows = list(csv.reader(f))
        self.assertEqual(rows[0][:3], ["HashApp", "day", "1"])
        self.assertEqual(len(rows), 1 + 14)
        self.assertEqual(rows[8][:2], ["good", "8"])
        self.assertEqual(rows[8][2 + 3], "7")


def slice_file(folder, apps, days=range(1, 15), held_garbage=False):
    """A slice: apps {app: {day: {minute: count}}}."""
    path = os.path.join(folder, "slice.csv")
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["HashApp", "day"] + [str(i) for i in range(1, 1441)])
        for d in days:
            for app, by_day in apps.items():
                if held_garbage and d in tr.HELD:
                    w.writerow([app, d, "not a number"])
                    continue
                counts = [0] * 1440
                for m, n in by_day.get(d, {}).items():
                    counts[m] = n
                w.writerow([app, d] + counts)
    return path


class LoadSlice(unittest.TestCase):
    def test_reads_only_the_days_asked_for(self):
        with tempfile.TemporaryDirectory() as d:
            path = slice_file(d, {"a": {1: {0: 1}, 2: {5: 1}}}, held_garbage=True)
            apps, series = r.load(path, tr.TRAIN)
        self.assertEqual(apps, ["a"])
        self.assertEqual(len(series["a"]), 7 * 1440)
        self.assertTrue(series["a"][0] and series["a"][9] and not series["a"][10])
        self.assertTrue(series["a"][1440 + 5])

    def test_keeps_the_slice_order(self):
        with tempfile.TemporaryDirectory() as d:
            path = slice_file(d, {"z": {}, "a": {}})
            apps, _ = r.load(path, [1])
        self.assertEqual(apps, ["z", "a"])


def steady_then_rise(minutes, day_minutes, rise, fall, steady=2, extra=4):
    """`steady` machines always wanted; `extra` more wanted from minute `rise` to `fall` of every day."""
    series = {}
    for i in range(steady + extra):
        series[f"app{i}"] = [i < steady or rise <= m % day_minutes < fall for m in range(minutes)]
    return series


class Replay(unittest.TestCase):
    DAY = 30   # minutes in a test day

    def run_arm(self, arm, setting, workers=2, series=None, count_from=DAY, boot=30):
        series = series or steady_then_rise(2 * self.DAY, self.DAY, 20, 25)
        config = r.config_for(arm, setting, workers, boot=boot, day=self.DAY * 60)
        return r.replay(series, config, workers, boot=boot, count_from=count_from)

    def test_always_on_never_switches_off_and_never_waits(self):
        got = self.run_arm("always on", {})
        self.assertEqual(got["off_seconds"], 0)
        self.assertEqual(got["waited"], 0)
        self.assertEqual(got["power_ons"], 0)

    def test_reactive_waits_for_a_worker_to_boot_on_the_rise(self):
        got = self.run_arm("reactive", {"margin": 1.2, "window": 600, "hold": 2})
        self.assertEqual(got["wakes"], 4)
        self.assertEqual(got["waited"], 2)             # two fit on the worker left on
        self.assertEqual(got["wait_max"], 40)          # up 30 s after power-on, undrained and included at that
                                                       # tick, kept from the next: the live rounds' 40 s
        self.assertEqual(got["over_budget"], 0)
        self.assertGreater(got["off_seconds"], 0)

    def test_ahead_has_the_worker_back_before_yesterdays_rise(self):
        got = self.run_arm("ahead", {"margin": 1.2, "window": 600, "lead": 2, "hold": 2})
        self.assertEqual(got["wakes"], 4)
        self.assertEqual(got["waited"], 0)
        self.assertGreater(got["off_seconds"], 0)
        self.assertEqual(got["power_ons"], 1)

    def test_counts_only_from_the_minute_given(self):
        setting = {"margin": 1.2, "window": 600, "lead": 2, "hold": 2}
        got = self.run_arm("ahead", setting)
        whole = self.run_arm("ahead", setting, count_from=0)
        self.assertEqual(got["worker_seconds"], 2 * self.DAY * 60)
        self.assertEqual(whole["worker_seconds"], 2 * 2 * self.DAY * 60)
        self.assertLess(got["off_seconds"], whole["off_seconds"])   # day 1 had a worker off too
        self.assertGreater(got["off_seconds"], 0)
        self.assertEqual(whole["wakes"], 2 + 4 + 4)   # the steady two at minute 0, then both rises

    def test_a_wake_with_no_room_anywhere_waits_180_s_then_goes_over_budget(self):
        series = {f"app{i}": [True] * 10 for i in range(5)}   # five machines, one worker of four
        got = self.run_arm("always on", {}, workers=1, series=series, count_from=0)
        self.assertEqual(got["wakes"], 5)
        self.assertEqual(got["over_budget"], 1)
        self.assertEqual(got["wait_max"], 180)

    def test_workers_hold_the_training_peak_times_1_25(self):
        series = {f"app{i}": [i < 7] * 5 for i in range(9)}    # peak 7 machines, 4 a worker
        self.assertEqual(r.workers_for(series), 3)             # 7 * 1.25 = 8.75 -> 3 workers


class Grids(unittest.TestCase):
    def test_the_protocols_grids(self):
        self.assertEqual(r.settings("always on"), [{}])
        self.assertEqual(len(r.settings("reactive")), 45)
        self.assertEqual(len(r.settings("yesterday")), 45)
        self.assertEqual(len(r.settings("ahead")), 135)

    def test_fixed_settings(self):
        rc = r.config_for("reactive", {"margin": 1.2, "window": 600, "hold": 2}, 4)
        self.assertEqual((rc.lead, rc.day), (0, None))
        yc = r.config_for("yesterday", {"margin": 1.2, "lead": 2, "hold": 2}, 4)
        self.assertEqual((yc.window, yc.day), (10, 86400))
        ac = r.config_for("always on", {}, 4)
        self.assertEqual(ac.min_workers, 4)
        for cfg in (rc, yc, ac):
            self.assertEqual((cfg.tick, cfg.boot, cfg.min_on, cfg.cpu_budget, cfg.memory_budget, cfg.wake_on),
                             (10, 30, 3, 2.0, 0.9, True))


def metrics(off, wakes=1000, waited=0, power_ons=1, wait_total=0):
    return {"off_seconds": off, "wakes": wakes, "waited": waited, "power_ons": power_ons, "wait_total": wait_total}


class Best(unittest.TestCase):
    def test_most_off_time_within_one_percent_waited(self):
        tried = [({"k": 1}, metrics(500, waited=10)), ({"k": 2}, metrics(900, waited=11)),
                 ({"k": 3}, metrics(300, waited=0))]
        setting, _, qualified = r.best(tried)
        self.assertEqual(setting, {"k": 1})     # exactly 1% qualifies; 1.1% does not
        self.assertTrue(qualified)

    def test_ties_go_to_fewer_power_ons_then_less_wait(self):
        tried = [({"k": 1}, metrics(300, power_ons=3)), ({"k": 2}, metrics(300, power_ons=2, wait_total=9)),
                 ({"k": 3}, metrics(300, power_ons=2, wait_total=5))]
        self.assertEqual(r.best(tried)[0], {"k": 3})

    def test_with_none_qualifying_the_fewest_waited(self):
        tried = [({"k": 1}, metrics(900, waited=50)), ({"k": 2}, metrics(100, waited=20))]
        setting, _, qualified = r.best(tried)
        self.assertEqual(setting, {"k": 2})
        self.assertFalse(qualified)


class Frozen(unittest.TestCase):
    def git(self, d, *args):
        subprocess.run(["git", "-C", d, *args], check=True, capture_output=True,
                       env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})

    def repo(self, d):
        self.git(d, "init", "-q")
        path = os.path.join(d, "fitted.json")
        with open(path, "w") as f:
            json.dump({"a": 1}, f)
        self.git(d, "add", "fitted.json")
        self.git(d, "commit", "-qm", "fit")
        return path

    def test_refuses_without_the_tag(self):
        with tempfile.TemporaryDirectory() as d:
            path = self.repo(d)
            with self.assertRaises(SystemExit):
                r.check_frozen(path, "eval-freeze")

    def test_accepts_the_tagged_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = self.repo(d)
            self.git(d, "tag", "eval-freeze")
            r.check_frozen(path, "eval-freeze")

    def test_refuses_a_file_changed_after_the_tag(self):
        with tempfile.TemporaryDirectory() as d:
            path = self.repo(d)
            self.git(d, "tag", "eval-freeze")
            with open(path, "w") as f:
                json.dump({"a": 2}, f)
            with self.assertRaises(SystemExit):
                r.check_frozen(path, "eval-freeze")


if __name__ == "__main__":
    unittest.main()
