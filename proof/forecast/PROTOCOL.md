# Forecast test on demand the controller was not tuned on

Written before the trace was opened. Anything changed after the held-out score is listed at the end as a change.

## Question
Switching a worker off saves its power only if it is back, booted and serving, before the demand it is needed for.
On real demand it was not tuned on, does the controller's forecast (the larger of the recent peak and the same time
yesterday, times a margin, looked at far enough ahead to cover the measured boot time) keep wakes from waiting while
workers are off, compared with a reactive controller and with the same time yesterday alone?

## Data
Azure Functions trace 2019, revision 2: per-minute invocation counts for every function of a sample of apps, 14 days.
Licensed CC-BY 4.0. Cite: M. Shahrad, R. Fonseca, I. Goiri, G. Chaudhry, P. Batum, J. Cooke, E. Laureano,
C. Tresness, M. Russinovich, R. Bianchini, "Serverless in the Wild: Characterizing and Optimizing the Serverless
Workload at a Large Cloud Provider", USENIX ATC 2020. Download:
https://github.com/Azure/AzurePublicDataset/releases/download/dataset-functions-2019/azurefunctions_dataset2019_azurefunctions-dataset2019.tar.xz
(sha256 aff8b3ca7240a41a109e4ee598e0a96e45fcb92e7b8395ac19cb3748cd260d89, as GitHub lists it).

- One app is one virtax machine: 1 CPU, 512 MiB.
- The machine is wanted in minute m when its app had at least one invocation in minutes m-9 to m (a 10-minute
  keep-alive, our choice). Otherwise it is hibernated.
- Days 1 to 7 are training days. Days 8 to 14 are held out.

## Apps
Chosen from days 1 to 7 only:
1. at least one of the app's functions has the http trigger;
2. on each of days 1 to 7, the machine is wanted in at least 10% and at most 90% of the day's minutes (it sleeps
   and wakes every day);
3. the apps that pass are ordered by the sha256 of their HashApp, and the first 48 are taken (all of them if fewer
   pass).

## Cluster
- `proof/quiet/test_controller.py`'s Fake cluster, driven by the unchanged `proof/quiet/controller.py`.
- Workers as in the live round: 2 processors, 5.78 GiB, cpu budget 2.0, memory budget 0.9, so 4 machines a worker.
- As many workers as hold the largest training-day demand times 1.25, rounded up.
- A worker powered on is alive 30 s later: the longest power-on-to-up measured in the two live rounds (GitHub
  Actions runs 53168832127 and 53168836874, nested virtual servers on a CI runner). It serves once the controller
  undrains and includes it, at its next tick.
- Requests arrive at the start of their minute. A wake finds a kept worker with room under the budget and wakes
  there at once; with none, it is named pending (the controller counts it in demand) and waits, looked at after
  every tick, up to 180 s (the live round's wait), then wakes where the cluster puts it (counted as over budget).
- Every awake machine counts as busy: a worker being emptied has its machines moved live, none hibernated early.
- Wakes and moves take no time (live wakes took 0.3 to 1.1 s).

## Arms
Shared settings: tick 10 s, boot 30 s (raised by any longer measured boot), min-on 3, min-workers 1,
drain timeout 900 s, wake --on.

| Arm | Fixed | Fitted, over these values |
|---|---|---|
| always on | every worker on | none |
| reactive | lead 0, no day-ago look | margin, window, hold |
| same time yesterday alone | window 10 s (the current demand only) | margin, lead, hold |
| ahead | | margin, window, lead, hold |

margin: 1.0, 1.1, 1.2, 1.4, 1.6. window: 600, 1800, 3600 s. lead: 1, 2, 4. hold: 1, 2, 4.

## Fit
- Replay days 1 to 7 and count days 2 to 7 (day 1 gives the history its first day).
- For each arm, the setting with the most worker-off time among those whose waited wakes are at most 1% of all
  wakes. Ties: fewer power-ons, then less total wait. If none qualifies, the fewest waited wakes.
- A wake waited if it did not wake at the time its request arrived.

## Freeze
The fitted settings go in `fitted.json` with the trace and slice hashes. It is committed and tagged `eval-freeze`.
`replay.py score` refuses to run unless that tag exists and `fitted.json` is the tagged file.

## Score, once
Replay days 7 to 14 with the frozen settings (day 7, a training day, only gives the history its first day) and
count days 8 to 14: wakes, waited wakes, total and longest wait, worker-off hours and their share of worker-hours,
power-ons, over-budget wakes.

## Secondary, if time allows (reported either way)
The same fit, freeze and score with a 300 s boot, which is an assumption, not a measurement.

## Limits
A simulation on the Fake cluster, not a live cluster. The boot time comes from nested virtual servers on a CI
runner; physical servers boot slower, which is what the secondary run is for. Arrivals are placed at the start of
their minute. Each app is one machine. One trace, one sample of apps.

## Changes after the score
None yet.
