import io
import json
import contextlib
import os
import tempfile
import unittest

import energy

HERE = os.path.dirname(os.path.abspath(__file__))


def results(arms, workers=3, boot=30):
    return {"workers": workers, "boot": boot, "counted": "days 8 to 14",
            "arms": {a: {"setting": {}, "metrics": m} for a, m in arms.items()}}


def metrics(off=0.0, worker=3 * 7 * 86400.0, ons=0):
    return {"off_seconds": off, "worker_seconds": worker, "power_ons": ons}


class Servers(unittest.TestCase):
    def test_reads_the_ten_results_with_the_metrics_spec_requires_beside_them(self):
        got = energy.servers(os.path.join(HERE, "spec-results.csv"))
        self.assertEqual(len(got), 10)
        first = got[0]
        self.assertEqual(first["result"], "power_ssj2008-20210221-01065")
        self.assertEqual((first["w_idle"], first["w_100"]), (58.0, 272.0))
        self.assertEqual((first["overall_ssj_ops_per_watt"], first["ssj_ops_100"]), (18260, 6319281))

    def test_a_file_without_a_required_column_is_refused(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "s.csv")
        with open(path, "w") as f:
            f.write("result,licensee,w_100,w_idle\nx,y,100,20\n")
        with self.assertRaises(ValueError):
            energy.servers(path)


class Model(unittest.TestCase):
    server = {"w_idle": 58.0, "w_100": 272.0}

    def test_an_hour_off_is_an_hour_of_idle_draw_not_drawn(self):
        got = energy.model(metrics(off=3600), self.server, boot=300)
        self.assertAlmostEqual(got["idle_kwh"], 0.058)
        self.assertEqual(got["power_on_kwh"], 0)
        self.assertAlmostEqual(got["net_kwh"], 0.058)

    def test_each_power_on_is_charged_the_full_load_draw_for_the_boot(self):
        got = energy.model(metrics(off=3600, ons=2), self.server, boot=300)
        self.assertAlmostEqual(got["power_on_kwh"], 2 * 300 * 272 / 3.6e6)
        self.assertAlmostEqual(got["net_kwh"], 0.058 - 2 * 300 * 272 / 3.6e6)

    def test_the_off_share_is_of_the_worker_hours_counted(self):
        got = energy.model(metrics(off=7 * 86400, worker=3 * 7 * 86400), self.server, boot=30)
        self.assertAlmostEqual(got["off_share"], 1 / 3)


class Table(unittest.TestCase):
    def setUp(self):
        self.servers = energy.servers(os.path.join(HERE, "spec-results.csv"))

    def test_always_on_saves_nothing_and_each_arm_gets_the_lowest_median_and_highest(self):
        doc = results({"always on": metrics(), "ahead": metrics(off=10 * 86400, ons=14)})
        rows = energy.rows(doc, self.servers, boot=300)
        self.assertEqual([r["arm"] for r in rows], ["always on", "ahead"])
        self.assertEqual(rows[0]["net_kwh"], [0.0, 0.0, 0.0])
        low, mid, high = rows[1]["net_kwh"]
        self.assertLess(low, mid)
        self.assertLess(mid, high)
        off_h = 10 * 24
        self.assertAlmostEqual(low, off_h * 58.0 / 1000 - 14 * 300 * 272 / 3.6e6)
        self.assertAlmostEqual(high, off_h * 227 / 1000 - 14 * 300 * 891 / 3.6e6)
        pairs = [(58.0, 272), (120, 546), (72.2, 373), (125, 720), (71.9, 380),
                 (131, 580), (111, 331), (208, 704), (123, 491), (227, 891)]
        nets = sorted(off_h * i / 1000 - 14 * 300 * w / 3.6e6 for i, w in pairs)
        self.assertAlmostEqual(mid, (nets[4] + nets[5]) / 2)

    def test_the_lowest_and_highest_do_not_hang_on_the_file_order(self):
        doc = results({"ahead": metrics(off=10 * 86400, ons=14)})
        forward = energy.rows(doc, self.servers, boot=300)[0]["net_kwh"]
        backward = energy.rows(doc, self.servers[::-1], boot=300)[0]["net_kwh"]
        for a, b in zip(forward, backward):
            self.assertAlmostEqual(a, b)

    def test_the_table_says_it_is_a_model(self):
        doc = results({"always on": metrics()})
        text = energy.table(energy.rows(doc, self.servers, boot=300), boot=300)
        self.assertIn("model", text.lower())
        self.assertIn("not measured", text.lower())


class Main(unittest.TestCase):
    def test_a_results_file_without_arms_is_refused(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "r.json")
        with open(path, "w") as f:
            json.dump({"workers": 3}, f)
        err = io.StringIO()
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(err):
            energy.main(["energy.py", path])

    def test_prints_the_table_for_a_results_file(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "r.json")
        with open(path, "w") as f:
            json.dump(results({"always on": metrics(), "reactive": metrics(off=86400, ons=3)}), f)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            energy.main(["energy.py", path, "--boot", "300"])
        self.assertIn("reactive", out.getvalue())


if __name__ == "__main__":
    unittest.main()
