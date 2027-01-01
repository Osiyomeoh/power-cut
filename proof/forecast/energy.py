"""A model, not a measurement: what each forecast-test arm's off-time would be worth if every worker were one of ten
published servers (spec-results.csv: SPECpower_ssj®2008 results retrieved from www.spec.org on 1 January 2027).

    python3 energy.py results.json [--boot SECONDS]

For each arm and each server, over the days results.json counted:

    idle energy not drawn  = hours the arm had a worker off x the server's power at active idle
    power-on charge        = the arm's power-ons x SECONDS x the server's power at 100% load
    net                    = idle energy not drawn - power-on charge

Left out, so the net is not a saving measured on any server: a switched-off server's standby draw (its BMC) and the
extra draw of the workers that took the moved load. SPEC's active idle keeps an idle JVM running, so it is not a host
with hibernated machines on it. These kWh are this project's model from published curves, not SPEC metrics.
"""
import argparse
import csv
import json
import os
import statistics
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SPEC = os.path.join(HERE, "spec-results.csv")
COLUMNS = ["result", "licensee", "overall_ssj_ops_per_watt", "ssj_ops_100", "w_100", "w_idle", "url"]


def servers(path=SPEC):
    """The published results, each with the benchmark's metric (overall ssj_ops/watt) and its 100% point."""
    with open(path, newline="") as f:
        rows = list(csv.DictReader(f))
    missing = [c for c in COLUMNS if not rows or c not in rows[0]]
    if missing:
        raise ValueError(f"{path}: no {', '.join(missing)} column")
    return [dict(r, overall_ssj_ops_per_watt=int(r["overall_ssj_ops_per_watt"]), ssj_ops_100=int(r["ssj_ops_100"]),
                 w_100=float(r["w_100"]), w_idle=float(r["w_idle"])) for r in rows]


def model(metrics, server, boot):
    off_h = metrics["off_seconds"] / 3600
    idle = off_h * server["w_idle"] / 1000
    power_on = metrics["power_ons"] * boot * server["w_100"] / 3.6e6
    share = metrics["off_seconds"] / metrics["worker_seconds"] if metrics["worker_seconds"] else 0.0
    return {"off_hours": off_h, "off_share": share, "idle_kwh": idle, "power_on_kwh": power_on,
            "net_kwh": idle - power_on}


def rows(doc, servers, boot):
    """Per arm: hours off, the share of worker-hours off, power-ons, and the net kWh for the server that gives the
    lowest, the median over the ten, and the highest."""
    out = []
    for arm, got in doc["arms"].items():
        m = got["metrics"]
        nets = sorted(model(m, s, boot)["net_kwh"] for s in servers)
        first = model(m, servers[0], boot)
        out.append({"arm": arm, "off_hours": first["off_hours"], "off_share": first["off_share"],
                    "power_ons": m["power_ons"], "net_kwh": [nets[0], statistics.median(nets), nets[-1]]})
    return out


def table(rows, boot):
    lines = [f"Model, not measured: kWh per cluster over the days counted, if each worker were one of the ten servers in "
             f"spec-results.csv; each power-on charged {boot:g} s at full load. Standby draw and the other workers' "
             f"extra load are not counted.", "",
             "| arm | worker-hours off | share off | power-ons | net kWh (lowest, median, highest of 10) |",
             "|---|---|---|---|---|"]
    for r in rows:
        low, mid, high = r["net_kwh"]
        lines.append(f"| {r['arm']} | {r['off_hours']:.1f} | {r['off_share']:.1%} | {r['power_ons']} | "
                     f"{low:.1f}, {mid:.1f}, {high:.1f} |")
    return "\n".join(lines)


def main(argv=None):
    p = argparse.ArgumentParser(prog="energy.py", description=__doc__.splitlines()[0])
    p.add_argument("results")
    p.add_argument("--boot", type=float, help="seconds each power-on is charged at full load (default: results.json's)")
    a = p.parse_args((argv or sys.argv)[1:])
    with open(a.results) as f:
        doc = json.load(f)
    if not isinstance(doc.get("arms"), dict) or not doc["arms"]:
        sys.exit(f"{a.results}: no arms")
    boot = a.boot if a.boot is not None else doc["boot"]
    print(table(rows(doc, servers(), boot), boot))


if __name__ == "__main__":
    main()
