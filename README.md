# Quiet servers off

A controller for [virtax](https://github.com/boxd-sh/virtax) that switches physical workers off while demand is low, and powers them back on before demand returns.

Before a worker goes off, the controller excludes it, moves its busy machines live onto the workers that stay on, hibernates its idle ones, and waits for the cluster to call it drained. It powers the worker back on early enough to allow for the measured time to boot and rejoin. The forecast is the larger of two peaks, the recent one and the one at the same time yesterday, times a margin. A patch to virtax adds `vx machine wake --on WORKER`, so the controller can choose the worker a hibernated machine wakes on.

## Result

A two-worker virtax 0.1.30 cluster ran two days of 900 s each. Each day three machines woke at 420 s and hibernated at 660 s. Each arm ran once, on its own GitHub runner, with nested virtual servers.

| | with the forecast | without it |
|---|---|---|
| run | [53168832127](https://github.com/Osiyomeoh/power-cut/actions/runs/53168832127) | [53168836874](https://github.com/Osiyomeoh/power-cut/actions/runs/53168836874) |
| times worker-0 was switched off | 3 | 3 |
| time worker-0 was off | 890 s of 1800 | 990 s of 1800 |
| day 2: worker-0 powered on | 80 s before the machines woke | 10 s after |
| day 2: time each wake waited for room | 0.0, 0.0, 0.0 s | 0.0, 0.0, 30.4 s |
| machines that kept their memory | 5 of 5 | 5 of 5 |
| power-on to serving, measured | 40 s, then 30 s | 40 s, then 30 s |

With one day of history, the controller saw yesterday's peak coming. It powered worker-0 on at +1240 s, and the worker was serving from +1270 s, 50 s before the wakes at +1320 s. The same controller without the forecast powered on only once a wake was already waiting, so the third wake waited 30.4 s. The forecast cost 100 s of off-time in this run. On day 1 neither arm has a history, so both react, and the third wake waited about 40 s in each.

On real demand the forecast did not beat reacting. Replayed on a held-out week of the Azure Functions trace 2019 (48 apps, scored once), it kept workers off longer than the reactive controller, 37.8% of worker-hours against 33.5%. But 1.48% of its wakes waited, against 0.39%, which is over the 1% it was fitted to. The details are under "Forecast test on real demand".

These times come from nested virtual servers that boot with no firmware delay. A physical server takes longer to boot, so the controller measures that time on every power-on instead of assuming it.

## The problem

You run virtax on your own servers, and many of your machines sit idle most of the time: preview environments, sandboxes between jobs, agents waiting for work. These are virtax's own examples. virtax already lets such a machine give up its worker. A hibernated machine holds no processors or memory on any worker, and with a `--wakes` host the next request wakes it on any worker with room.

virtax leaves the decision to you ("you decide what counts as idle"), and hibernating idle machines only frees room. A physical server can be switched off only when nothing at all runs on it, so servers stay on even when their work could have moved elsewhere.

An idle server still draws power. Across ten SPECpower® results from 2021 to 2025, median idle power was 22.3% of full-load power (range 17.4% to 33.5%). Those are benchmark results, not measurements of a virtax worker. In Lagos, where a generator carries the load when the grid fails, that draw burns diesel.

<details><summary>The ten SPECpower_ssj®2008 results (retrieved from www.spec.org on 1 January 2027)</summary>

| Result (licensee) | CPU, sockets | overall ssj_ops/watt | ssj_ops at 100% | W at 100% | W at active idle |
|---|---|---|---|---|---|
| [20210221-01065](https://www.spec.org/power_ssj2008/results/res2021q1/power_ssj2008-20210221-01065.html) (HPE) | AMD EPYC 7763, 1 | 18,260 | 6,319,281 | 272 | 58.0 |
| [20210221-01063](https://www.spec.org/power_ssj2008/results/res2021q1/power_ssj2008-20210221-01063.html) (HPE) | AMD EPYC 7763, 2 | 18,329 | 12,550,024 | 546 | 120 |
| [20221020-01187](https://www.spec.org/power_ssj2008/results/res2022q4/power_ssj2008-20221020-01187.html) (HPE) | AMD EPYC 9654P, 1 | 25,537 | 11,804,168 | 373 | 72.2 |
| [20221020-01185](https://www.spec.org/power_ssj2008/results/res2022q4/power_ssj2008-20221020-01185.html) (HPE) | AMD EPYC 9654, 2 | 26,228 | 23,277,226 | 720 | 125 |
| [20240923-01454](https://www.spec.org/power_ssj2008/results/res2024q4/power_ssj2008-20240923-01454.html) (Lenovo Global Technology) | AMD EPYC 9655, 1 | 33,183 | 16,013,455 | 380 | 71.9 |
| [20210407-01092](https://www.spec.org/power_ssj2008/results/res2021q2/power_ssj2008-20210407-01092.html) (Fujitsu) | Xeon Platinum 8380, 2 | 11,533 | 7,573,884 | 580 | 131 |
| [20230314-01233](https://www.spec.org/power_ssj2008/results/res2023q2/power_ssj2008-20230314-01233.html) (HPE) | Xeon Gold 6454S, 1 | 8,832 | 3,801,129 | 331 | 111 |
| [20221202-01197](https://www.spec.org/power_ssj2008/results/res2023q1/power_ssj2008-20221202-01197.html) (HPE) | Xeon Platinum 8480+, 2 | 13,061 | 11,483,604 | 704 | 208 |
| [20250207-01485](https://www.spec.org/power_ssj2008/results/res2025q1/power_ssj2008-20250207-01485.html) (HPE) | Xeon 6787P, 1 | 20,454 | 11,443,968 | 491 | 123 |
| [20250207-01481](https://www.spec.org/power_ssj2008/results/res2025q1/power_ssj2008-20250207-01481.html) (HPE) | Xeon 6787P, 2 | 22,312 | 22,184,000 | 891 | 227 |

Overall ssj_ops/watt is the benchmark's metric. The idle share (W at active idle ÷ W at 100%) is worked out here from the published figures; it is not a SPEC metric.

</details>

Switching a server off is only half the job. When demand comes back, a switched-off server has to be powered on early enough to be serving when the machines need its room.

## How it works

```
                  vx node list --json, vx machine list --json
    virtax     ───────────────────────────────────────────────►   proof/quiet/controller.py
    cluster    ◄───────────────────────────────────────────────     every 10 s: read, forecast,
               exclude, move --to, hibernate, drain,                power on or empty a worker
               undrain, include, wake --on (the patch)                     │
                                                                           │ power_off, power_on, ready
                                                                           ▼
                                                          power driver: in the test bed, each worker's
                                                          QEMU; at a site, a BMC or PDU (not built)
```

The controller runs outside virtax. It reads the cluster with `vx`, changes it only through `vx` and the power switch, and keeps its own state file and a JSON-lines record of every tick. Every tick it:

1. Adds the demand to its history: the processors and memory of every machine wanted running, including wakes still waiting for room.
2. Forecasts the need over a horizon H: the larger of the peak over the last `window` seconds and the peak over the same H seconds one day ago, times `margin`.
3. Brings back a worker that is booting once its power driver says it is up and the cluster calls it alive: undrain, then include. The time from power-on to serving is L, measured each time, and the longest seen so far is kept.
4. Powers on switched-off workers if the workers on can't hold the need over the wake horizon (`lead` × L + one tick). If a worker is being emptied, it stops emptying that worker first (undrain, include).
5. Otherwise empties one worker, if the others hold the need over the off horizon (`hold` × the wake horizon) and the worker has been on for at least `min_on` × L. Emptying means: exclude it; hibernate its idle machines; move each busy one, best fit, to another worker with room; drain it. A refused step puts the worker back in use.
6. Powers a worker off only once the cluster calls it drained and no machine runs on it.

Without the forecast (`--reactive`), the same code runs with `lead` 0 and no day-ago look, so it acts only once the need is already here.

Two things virtax doesn't do for this:

- **Where a machine wakes.** Of the workers with room, virtax places a machine on the one with the least memory given as a share of its total (`cluster/src/apply/place.rs`), which leaves every worker partly full. To empty one worker, load has to gather on the others, so the controller places moves and wakes best fit: the fullest worker that still has room. `vx machine move --to` already names a worker. Wake didn't, so `proof/quiet/wake-on.patch` adds `--on`: a wake that was waiting for room lands on the worker just powered on for it.
- **Processors.** virtax checks that one machine's processors fit a worker, but doesn't add up the processors of the machines on it. The controller keeps each worker's machines within a processor budget (`--cpu-budget`, 2.0 times its processors in the live round).

The patch changes 10 files of virtax 0.1.30 (228 lines added, 27 removed; 148 of the added lines are tests). With it, `vx machine wake --on worker-1` wakes the machine on worker-1. An excluded worker is refused ("no worker has room for the machine"), so is an unknown one ("no such node"), and after a refusal the machine stays hibernated.

## What's new, and what was made during the hackathon

Everything in this repository was written during the hackathon (21 December 2026 to 2 January 2027), from the first commit on 30 December 2026. `git log` shows each step.

- `proof/quiet/controller.py`: the controller (Python standard library only), and `test_controller.py`, which drives it against a fake cluster.
- `proof/quiet/wake-on.patch`: `vx machine wake --on WORKER` for virtax 0.1.30, with its tests.
- `proof/quiet/release-mirror.sh`: serves the 0.1.30 release on the runner with the patched control program and `vx` swapped in. Every other file is checked against the release's SHA256SUMS.
- `proof/quiet/live-round.sh` and `round_summary.py`: the live round above, and the checks that judge it from the controller's record and the cluster's own snapshots.
- `proof/forecast/`: the forecast test on real demand (below).
- `proof/drain/`: a two-worker cluster of nested QEMU virtual servers on one throwaway Linux host, and a drain test. It was built on 30–31 December for a first idea (moving machines off a server before a power cut), which was dropped. The cluster is kept as the test bed.

## Checks

| What | Where | Result |
|---|---|---|
| The patch's tests, and every test in the four suites it touches (debug profile) | run 53149791365, `build/summary.md` | control `--bins` 337 + 1, `not_given` 9, SDK `requests` 11, CLI `machine` 58; 0 failed |
| `wake --on` on a live cluster | run 53149791365, `wake-on/summary.md` | 7 of 7 checks pass |
| The patched control program runs with the 0.1.30 release's nodes | run 53149791365 | cluster build dba406df9d07b3d9, the same as the release's manifest |
| Controller | `proof/quiet/test_controller.py` | 42 tests (1 needs a run's snapshots and is skipped without them) |
| Round checks | `proof/quiet/test_round_summary.py` | 57 tests |
| Forecast test | `proof/forecast/test_forecast.py` | 27 tests |
| Energy model | `proof/forecast/test_energy.py` | 10 tests |

Safety checks in the controller's tests:

- 9 on switching off. A worker is excluded before any machine leaves it, and powered off only once the cluster calls it drained and no machine is on it. Machines move only to workers kept on, and the last workers stay on. No worker goes off while a machine on it could not be moved.
- 2 on the processor budget.
- 1 on a rise in demand while a worker is being emptied: the worker is put back in use.
- 2 on names from outside. Four worker names that would reach `ssh` (`worker-10`, `ctl-0`, `worker-x`, `../worker-1`) are refused, and so are four machine ids that would become file names (`../x`, `a/b`, `.hidden`, the empty name).
- 2 on a wake with nowhere to say it is waiting: refused.

`vx` is always run with an argument list, never through a shell. No language model is used anywhere.

## Forecast test on real demand

The held-out week (days 8–14: 12,810 wakes on 13 simulated workers), scored once after the `eval-freeze` tag:

| 30 s boot (the test bed's measured boot) | wakes that waited | worker-hours off | power-ons per worker per day |
|---|---|---|---|
| always on | 0 | 0% | 0 |
| reactive | 50 (0.39%) | 33.5% | 0.5 |
| same time yesterday alone | 107 (0.84%) | 45.2% | 26.8 |
| the forecast as built | 190 (1.48%) | 37.8% | 4.0 |

| 300 s boot (assumed) | wakes that waited | waited the full 180 s | worker-hours off | power-ons per worker per day | modelled kWh not drawn: median (range) of 10 servers |
|---|---|---|---|---|---|
| always on | 0 | 0 | 0% | 0 | 0 |
| reactive | 95 (0.74%) | 16 | 33.5% | 0.5 | 87 (42–163) |
| same time yesterday alone | 181 (1.41%) | 26 | 39.4% | 10.6 | 63 (28–124) |
| the forecast as built | 242 (1.89%) | 43 | 37.8% | 4.0 | 82 (40–161) |

The forecast as built lost to the reactive controller. It kept workers off longer, but it let more wakes wait, and with either boot it went over the 1% limit it was fitted to. With a 30 s boot its fitted setting sat close to that limit on the training week (0.85% waited), and on the new week it went over. The reactive controller's setting waited 0.39% in both weeks.

Same time yesterday alone kept workers off longest and stayed within 1% with a 30 s boot. It did that by switching each worker on about 27 times a day. With a 30 s boot every wait was 40 s or less. With a 300 s boot, some wakes in every arm except always on waited the full 180 s and then woke wherever the simulated cluster placed them.

`proof/forecast/PROTOCOL.md` was written and hashed before the trace was opened. It sets the design:

- **Data.** 48 apps from the Azure Functions trace 2019, chosen from the first week only. Each app is one virtax machine (1 processor, 512 MiB), wanted in a minute if it had an invocation in that minute or the nine before.
- **Cluster.** The controller runs on a simulated cluster (`test_controller.Fake`) with a 30 s boot, the measured power-on-to-up time. The whole test is repeated with an assumed 300 s boot.
- **Arms.** Four: always on; reactive; same time yesterday alone; and the forecast as built.
- **Fitting.** Each arm's settings are fitted on days 1–7, allowing at most 1% of wakes to wait. The fitted settings are committed and tagged `eval-freeze`.
- **Scoring.** Days 8–14 are scored once, and the score script refuses to run unless `fitted.json` matches the tagged commit.

The kWh column is a model, not a measurement (`proof/forecast/energy.py`). It takes the 13-worker cluster over the held-out week and treats each worker as one of the ten servers listed under "The problem". Each hour a worker is off counts as an hour of that server's active-idle draw not drawn, and each power-on is charged 300 s at full load. In this model the reactive controller comes out ahead on eight of the ten servers. The forecast as built is ahead on the other two, the two whose idle draw is the largest share of their full-load draw. Same time yesterday alone comes last on all ten, because its boots cost more than its extra off-time saves.

## How to run

Tests only (no virtax needed):

```
for f in proof/drain/*.sh proof/quiet/*.sh; do bash -n "$f"; done
shellcheck proof/drain/*.sh proof/quiet/*.sh
python3 -m py_compile proof/drain/*.py proof/quiet/*.py proof/forecast/*.py
(cd proof/quiet && python3 -m unittest test_controller test_round_summary)
(cd proof/forecast && python3 -m unittest test_forecast test_energy)
```

The live round, on a free GitHub runner: fork the repository, then

```
gh workflow run quiet-test.yml -f round=ahead       # or round=reactive
```

The run builds virtax 0.1.30 with the patch and runs the patch's tests. It then brings up the cluster, checks `wake --on`, and runs the round. The round's checks are in the job summary and the `quiet-test-<run id>` artifact. The two runs above took 53 and 66 minutes.

`proof/drain/cluster.sh` changes `~/.ssh`, iptables and the kernel's NVMe target, so run it only on a throwaway host such as a CI runner.

The forecast test:

```
curl -fLO https://github.com/Azure/AzurePublicDataset/releases/download/dataset-functions-2019/azurefunctions_dataset2019_azurefunctions-dataset2019.tar.xz
echo 'aff8b3ca7240a41a109e4ee598e0a96e45fcb92e7b8395ac19cb3748cd260d89  azurefunctions_dataset2019_azurefunctions-dataset2019.tar.xz' | shasum -a 256 -c -
mkdir trace && tar -xJf azurefunctions_dataset2019_azurefunctions-dataset2019.tar.xz -C trace
python3 -I proof/forecast/demand.py derive trace proof/forecast/slice.csv
python3 proof/forecast/replay.py fit proof/forecast/slice.csv proof/forecast/fitted.json
python3 proof/forecast/replay.py score proof/forecast/slice.csv proof/forecast/fitted.json proof/forecast/results.json
```

The same with a 300 s boot, an assumption rather than a measurement:

```
python3 proof/forecast/replay.py fit proof/forecast/slice.csv proof/forecast/fitted-300.json --boot 300
python3 proof/forecast/replay.py score proof/forecast/slice.csv proof/forecast/fitted-300.json proof/forecast/results-300.json
python3 proof/forecast/energy.py proof/forecast/results-300.json
```

`slice.csv`, both fitted files and both results files are committed, so the score can be run again without the download. The 30 s fit took 42 minutes on an 8-core laptop.

## Limits

- Every live time here comes from nested virtual servers on a shared CI runner, one run per arm. None of them is a time measured on physical hardware.
- The test bed's workers boot in 20–30 s with no firmware delay. A physical server takes longer. The controller measures L and scales its lead to it, but no run here used a physical server's boot.
- The power switch in the test bed is QEMU: `systemctl poweroff` in the worker, then starting its virtual server again. A driver for a BMC or PDU would have the same three calls (`power_off`, `power_on`, `ready`) and is not written.
- Energy was not measured. `proof/forecast/energy.py` is a model built from ten published servers' power figures. It leaves out a switched-off server's standby draw (its BMC) and the extra draw of the workers that take the moved load.
- On real demand the forecast as built did not beat the reactive controller (see "Forecast test on real demand"). The live round's days repeat exactly, so there yesterday is a perfect guide to today.
- The forecast looks back one day and one window only. It knows no weekly pattern, and a peak that wasn't there yesterday is met only when it arrives, as in the reactive arm.
- The live round has two days of 900 s and two workers. The controller empties one worker at a time.
- The controller counts machines' processors and memory only, not disk or network.
- virtax leaves "idle" to you, and so does the controller: it hibernates only machines listed in its `--idle` file.
- The forecast test runs the controller on a simulated cluster, not live virtax. Treating one app as one machine with a 10-minute keep-alive is this test's assumption.

## Services used

- GitHub Actions: runs the checks on every push (`ci.yml`), and runs the live cluster tests (`quiet-test.yml`, `drain-test.yml`) only when started by hand, on free `ubuntu-26.04` runners.
- Google Cloud Storage: virtax's own release bucket (`storage.googleapis.com/virtax-releases`), which the runner downloads the 0.1.30 release from.

## Licences and credits

- This repository's code: MIT (`LICENSE`).
- `proof/quiet/wake-on.patch` changes virtax and stays under the licences virtax gives those files: Apache-2.0 for `cli/`, `sdk/` and `control/api/`, and PolyForm Noncommercial 1.0.0 with the Virtax Small Company Exception for `control/bin/`. See `proof/quiet/NOTICE`.
- The forecast test uses the Azure Functions trace 2019 (Azure Public Dataset, CC BY 4.0): M. Shahrad, R. Fonseca, Í. Goiri, G. Chaudhry, P. Batum, J. Cooke, E. Laureano, C. Tresness, M. Russinovich and R. Bianchini, "Serverless in the Wild: Characterizing and Optimizing the Serverless Workload at a Large Cloud Provider", USENIX ATC 2020. `proof/forecast/slice.csv` is derived from it (48 apps' invocations per minute, summed over each app's functions) and stays under CC BY 4.0; `proof/forecast/NOTICE` lists the changes.
- Power figures (`proof/forecast/spec-results.csv`) from the SPECpower_ssj®2008 results listed under "The problem", as published at www.spec.org as of 1 January 2027. SPEC®, SPECpower® and SPECpower_ssj® are registered trademarks of the Standard Performance Evaluation Corporation; see www.spec.org/power_ssj2008/. The idle shares and the energy model's kWh are worked out from those published figures. They are not SPEC metrics, and SPEC has not reviewed or endorsed them.
