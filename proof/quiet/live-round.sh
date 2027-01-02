#!/usr/bin/env bash
# One quiet round: proof/quiet/controller.py runs a two-worker cluster over DAYS short days of DAY seconds,
# switching a worker off while the machines don't need it and bringing it back for them. It runs on a cluster
# that proof/drain/cluster.sh brought up with two workers of 2 processors from a release mirror whose vx has
# machine wake --on (proof/quiet/wake-on.patch).
#
# The machines, each a counter (proof/drain/counter.py) with 1 processor and 1G:
#   steady  b0 on worker-0 and b1 on worker-1, running throughout; b0 rewrites memory as it runs (busy)
#   rising  r0 on worker-0, r1 and r2 on worker-1. They are hibernated once their counters are read,
#           then woken in turn RISE s into each day by controller.py wake, which names a kept worker with room
#           and waits for one if none has room. They are hibernated again FALL s into the day.
# The controller and its wakes run with --cpu-budget CPU_BUDGET (2.0): a worker's machines may have twice its
# processors in their shapes. virtax itself sums only memory: it refuses a worker only a machine with more
# processors than the worker has (takes(), cluster/src/apply/place.rs:499 at v0.1.30). With that budget, the
# workers' memory (90% of about 5.8G) and the 1.2 margin, the two steady machines fit on one worker; with the
# rising ones, they need two, and one worker has room for only two of the three. So the controller can switch a
# worker off between a day's fall and the next rise, and must bring it back by the rise for every wake to find
# room at once.
# Workers of 2 processors, not 4: two of 4 on the runner's 4 processors starved the machines (run 53156717877).
#
# ARM=ahead runs the controller as built, looking a day back and LEAD boots ahead. ARM=reactive runs it with
# --reactive: lead 0 and no look back, so it powers a worker on only once a wake is waiting. ARM=drain-only runs it
# as ahead but with --carry-wait 0, so it powers a worker off as soon as virtax calls it drained: the contrast below.
#
# The outside connections: b0 and b1 also run proof/quiet/caller.py, which keeps two connections open to
# proof/quiet/far_end.py on FAR_ADDRESS (198.18.0.1), a dummy link on this host, outside the cluster (the workers'
# default route is this host; virtax keeps machines from reaching node addresses such as 10.10.0.1, and 198.18.0.1
# is not one). A connection leaves from its worker's card address, so the far end sees which worker it goes out
# through. When b0 is moved live off worker-0, virtax carries its open connections on out through worker-0
# (proof/quiet/left_flows.py). ARM=ahead and reactive hold the worker on up to CARRY_WAIT (600) s after its drain
# for them to end; ARM=drain-only does not, and the power-off cuts them.
#
# Records, in $OUT/quiet-$ARM:
#   round.json                  the settings
#   controller.jsonl            the controller's record
#   wakes.jsonl                 the wakes
#   snapshots.jsonl             vx node list and vx machine list every SNAP s, taken here, not by the controller
#   far.jsonl                   the far end's record of each connection (far_end.py)
#   caller.tsv                  each calling machine's own counts from /dev/shm/caller, read with exec at the end
#   before.tsv, after.tsv       each machine's counter, before the first day and on the last day before the fall
#   summary.md, results.tsv     round_summary.py's
# Exits 1 if a check fails.
set -euo pipefail

ARM=${ARM:-}
case $ARM in ahead | reactive | drain-only) ;; *) echo "ARM must be ahead, reactive or drain-only, not '$ARM'"; exit 2 ;; esac
OUT=${OUT:-$HOME/drain-test}
# shellcheck source=/dev/null
. "$OUT/env.sh"
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
RES=$OUT/quiet-$ARM
PENDING=$RES/pending
mkdir -p "$RES" "$PENDING"
exec > >(tee -a "$RES/run.log") 2>&1

IMAGE=${IMAGE:-docker.io/library/python:3.12-alpine}
DAYS=${DAYS:-2}
DAY=${DAY:-900}
RISE=${RISE:-420}
FALL=${FALL:-660}
TICK=${TICK:-10}
BOOT=${BOOT:-30}
WINDOW=${WINDOW:-120}
LEAD=${LEAD:-2}
HOLD=${HOLD:-2}
MIN_ON=${MIN_ON:-3}
SNAP=${SNAP:-3}
READY=${READY:-600}
WAKE_WAIT=${WAKE_WAIT:-180}
AFTER=${AFTER:-120}
CPU_BUDGET=${CPU_BUDGET:-2.0}
CARRY_WAIT=${CARRY_WAIT:-600}
[ "$ARM" != drain-only ] || CARRY_WAIT=0
FAR_ADDRESS=198.18.0.1
FAR_PORT=${FAR_PORT:-7070}
FAR_SILENT=${FAR_SILENT:-30}
FAR_HOLD=60      # caller.py's hold, checked below
[[ $CPU_BUDGET =~ ^[0-9]+(\.[0-9]+)?$ ]] || { echo "CPU_BUDGET must be a number, not '$CPU_BUDGET'"; exit 2; }
PROCESSORS=2
for v in DAYS DAY RISE FALL TICK BOOT WINDOW LEAD HOLD MIN_ON SNAP READY WAKE_WAIT AFTER CARRY_WAIT FAR_PORT FAR_SILENT; do
  case ${!v} in '' | *[!0-9]*) echo "$v must be whole seconds or a count, not '${!v}'"; exit 2 ;; esac
done
(( DAYS >= 2 )) || { echo "DAYS must be 2 or more: the first day is the one the controller looks back on"; exit 2; }
(( RISE < FALL && FALL < DAY )) || { echo "RISE < FALL < DAY, not $RISE, $FALL, $DAY"; exit 2; }
(( WAKE_WAIT < FALL - RISE )) || { echo "WAKE_WAIT must end before the fall: under $(( FALL - RISE )) s"; exit 2; }
read -r -a WORKERS <<< "${DRAIN_WORKERS:-worker-0 worker-1}"
[ "${#WORKERS[@]}" -eq 2 ] || { echo "the round is built for two workers, not ${#WORKERS[@]}"; exit 2; }
W0=${WORKERS[0]}
W1=${WORKERS[1]}
# name, worker, memory, program
# r2 on worker-1: while the counters fill, worker-0's 2 processors have b0 rewriting its memory as well
LOAD=(b0:"$W0":1G:busy b1:"$W1":1G:idle r0:"$W0":1G:idle r1:"$W1":1G:idle r2:"$W1":1G:idle)
RISING=(r0 r1 r2)
CALLING=(b0 b1)

COUNTER=$(cat "$HERE/../drain/counter.py")
case $COUNTER in *"BUSY = False"*) ;; *) echo "counter.py has no BUSY = False line"; exit 2 ;; esac
CALLER=$(cat "$HERE/caller.py")
case $CALLER in *"hold=60.0,"*) ;; *) echo "caller.py's hold is not the $FAR_HOLD s round.json records"; exit 2 ;; esac

now() { date +%s.%3N; }
say() { echo "[$(date -u +%H:%M:%S)] $*"; }
# at EPOCH: sleeps until then
at() { sleep "$(awk -v t="$1" -v n="$(now)" 'BEGIN { d = t - n; printf "%.3f", (d > 0) ? d : 0 }')"; }
plus() { awk -v t="$1" -v s="$2" 'BEGIN { printf "%.3f", t + s }'; }
id_of() { awk -F'\t' -v n="$1" '$1 == n {print $2}' "$RES/machines.tsv"; }
names() { cut -f1 "$RES/machines.tsv"; }
# card WORKER: its address on the bridge, as cluster.sh numbers them and VIRTAX_LEFT names them (controller.py)
card() { echo "$DRAIN_NET.2${1##*-}"; }

# stop NAME DETAIL: the round can't go on. It writes the one failed row round_summary.py would have had no records
# for, so the job summary says why.
stop() {
  printf 'setup\tfail\t%s\n' "$2" > "$RES/results.tsv"
  printf '## Quiet round: %s\n\nStopped before the first day: %s (%s)\n' "$ARM" "$2" "$1" > "$RES/summary.md"
  say "stopped: $1: $2"
  exit 1
}

# ---------------------------------------------------------------- the counters (as in proof/drain/run.sh)
nonblank() { awk 'NF {n++} END {print n + 0}'; }
# shm NAME: what the machine's counter keeps in /dev/shm/counter, read with exec
shm() { timeout 20 vx machine exec "$(id_of "$1")" -- cat /dev/shm/counter 2>&1; }
# counter_lines NAME LINES: the counter's last LINES lines from its log, then /dev/shm/counter, each as NAME<tab>line,
# each read followed by a NAME<tab># line with its exit code and line count
counter_lines() {
  local id out rc
  id=$(id_of "$1")
  rc=0; out=$(timeout 20 vx machine logs "$id" --tail "$2" 2>&1) || rc=$?
  [ -z "$out" ] || printf '%s\n' "$out" | sed "s/^/$1\t/"
  printf '%s\t# logs: exit %s, %s lines\n' "$1" "$rc" "$(nonblank <<< "$out")"
  rc=0; out=$(shm "$1") || rc=$?
  [ -z "$out" ] || printf '%s\n' "$out" | sed "s/^/$1\t/"
  printf '%s\t# exec: exit %s, %s lines\n' "$1" "$rc" "$(nonblank <<< "$out")"
}
COUNTER_LINE='^[0-9a-f]{8} [0-9]+ [0-9a-f]{16} (-|[0-9a-f]{16})$'
HASH_LINE='^[0-9a-f]{8} [0-9]+ [0-9a-f]{16} [0-9a-f]{16}$'
# wait_counters SECONDS: until every counter has filled and hashed its memory and written a line
wait_counters() {
  local end n left out
  end=$(( $(date +%s) + $1 ))
  while :; do
    left=0
    for n in $(names); do
      out=$(shm "$n") || true
      printf '%s\t%s\t%s\n' "$(now)" "$n" "$(paste -sd'|' - <<< "$out" | sed 's/|/ | /g')" >> "$RES/ready.tsv"
      grep -Eq "$COUNTER_LINE" <<< "$out" || left=$((left + 1))
    done
    [ "$left" -eq 0 ] && return
    [ "$(date +%s)" -lt "$end" ] || return 1
    sleep 5
  done
}
# read_after UNTIL: reads each counter once it has a hash taken after this day's wakes, or at UNTIL (an epoch)
read_after() {
  local n c out left
  for n in $(names); do counter_lines "$n" 3; done > "$RES/woke.tsv"
  while :; do
    left=0
    for n in $(names); do
      c=$(awk -F'\t' -v n="$n" '$1 == n {print $2}' "$RES/woke.tsv" | grep -E "$COUNTER_LINE" |
        awk '$2 > m {m = $2} END {print m + 0}')
      out=$(shm "$n") || true
      grep -E "$HASH_LINE" <<< "$out" | awk -v c="$c" '$2 > c {f = 1} END {exit !f}' || left=$((left + 1))
    done
    [ "$left" -eq 0 ] && break
    if awk -v u="$1" -v n="$(now)" 'BEGIN {exit !(n >= u)}'; then
      say "  $left counters had no new hash by the deadline; read as they are"
      break
    fi
    sleep 3
  done
  for n in $(names); do counter_lines "$n" 12; done > "$RES/after.tsv"
}

# ---------------------------------------------------------------- the cluster as the round finds it
nodes=$(vx node list --json)
for w in "$W0" "$W1"; do
  got=$(jq -r --arg w "$w" '.members[] | select(.kind == "worker" and .name == $w) |
    [.health, .membership, .placement | tostring | ascii_downcase] + [.cpus | tostring] | join(" ")' <<< "$nodes")
  [ "$got" = "alive serving included $PROCESSORS" ] ||
    stop nodes "$w is '${got:-not listed}', not alive, serving and included with $PROCESSORS processors"
done
# Machines left running by earlier checks would count in the controller's demand: they are hibernated, and said.
vx machine list --json | jq -r '.machines[] | select(((.phase // "") | ascii_downcase) == "running" or
  ((.wanted // "") | ascii_downcase) == "running") | "\(.id)\t\(.name)"' | while IFS=$'\t' read -r id name; do
  say "  hibernating $name ($id), left running before the round"
  vx machine hibernate "$id" --wait >> "$RES/vx.log" 2>&1 || stop earlier "$name would not hibernate"
done

# ---------------------------------------------------------------- the far end, outside the cluster
POLL_PID=
CTL_PID=
FAR_PID=
trap 'kill ${POLL_PID:+"$POLL_PID"} ${CTL_PID:+"$CTL_PID"} ${FAR_PID:+"$FAR_PID"} 2> /dev/null || true' EXIT
if ! ip link show far-end0 > /dev/null 2>&1; then
  sudo ip link add far-end0 type dummy || stop far-end "could not add the dummy link far-end0"
fi
if ! { sudo ip addr replace "$FAR_ADDRESS/32" dev far-end0 && sudo ip link set far-end0 up; }; then
  stop far-end "could not put $FAR_ADDRESS on far-end0"
fi
: > "$RES/far.jsonl"
python3 "$HERE/far_end.py" --listen "$FAR_ADDRESS" --port "$FAR_PORT" --silent "$FAR_SILENT" \
  --log "$RES/far.jsonl" 2>> "$RES/far.err" &
FAR_PID=$!
for _ in $(seq 50); do
  grep -q '"event": "start"' "$RES/far.jsonl" && break
  sleep 0.2
done
grep -q '"event": "start"' "$RES/far.jsonl" || stop far-end "far_end.py did not start: $(tail -n 1 "$RES/far.err")"
say "far end listening on $FAR_ADDRESS:$FAR_PORT for ${CALLING[*]}"

# ---------------------------------------------------------------- the machines
say "quiet round $ARM: $DAYS days of $DAY s, rise at $RISE s, fall at $FALL s; machines from $IMAGE"
BASE=$(vx disk from-image "$IMAGE" --name quiet-base --json | jq -r .id)
vx disk wait "$BASE" > /dev/null
: > "$RES/machines.tsv"
for m in "${LOAD[@]}"; do
  IFS=: read -r name worker memory kind <<< "$m"
  prog=$COUNTER
  [ "$kind" = idle ] || prog=${COUNTER/"BUSY = False"/"BUSY = True"}
  args=()
  case " ${CALLING[*]} " in
    *" $name "*) prog=$CALLER$'\n\n'$prog; args=("$name" "$FAR_ADDRESS" "$FAR_PORT") ;;
  esac
  disk=$(vx disk copy "$BASE" --name "quiet-$name" --json | jq -r .id)
  vx disk wait "$disk" > /dev/null
  id=$(vx machine create "$disk" --name "$name" --on "$worker" --cpus 1 --memory "$memory" --command python3 \
    --wait --json -- -c "$prog" "${args[@]}" | jq -r .id)
  [ -n "$id" ] && [ "$id" != null ] || stop create "$name was not made"
  printf '%s\t%s\n' "$name" "$id" >> "$RES/machines.tsv"
  say "  $name ($id): $kind, $memory, on $worker"
done
s=$(date +%s)
wait_counters "$READY" || stop counters "not every counter was ready after $READY s (ready.tsv)"
say "  counters ready after $(( $(date +%s) - s )) s"
for n in "${CALLING[@]}"; do
  say "  $n calling: $(timeout 20 vx machine exec "$(id_of "$n")" -- cat /dev/shm/caller 2>&1 | head -n 1 | cut -c1-200)"
done
for n in $(names); do counter_lines "$n" 12; done > "$RES/before.tsv"
for n in "${RISING[@]}"; do
  vx machine hibernate "$(id_of "$n")" --wait >> "$RES/vx.log" 2>&1 || stop hibernate "$n would not hibernate"
done
say "  ${RISING[*]} hibernated"

# ---------------------------------------------------------------- the round
# the snapshots, each {t, nodes, machines}, with t read just before the two lists
poll() {
  local t
  while :; do
    t=$(now)
    if timeout 20 vx node list --json > "$RES/.nodes" 2>> "$RES/poll.err" &&
      timeout 20 vx machine list --json > "$RES/.machines" 2>> "$RES/poll.err"; then
      jq -cn --argjson t "$t" --slurpfile n "$RES/.nodes" --slurpfile m "$RES/.machines" \
        '{t: $t, nodes: $n[0], machines: $m[0]}' >> "$RES/snapshots.jsonl" 2>> "$RES/poll.err" ||
        echo "$t: unreadable lists" >> "$RES/poll.err"
    else
      echo "$t: a list failed" >> "$RES/poll.err"
    fi
    sleep "$SNAP"
  done
}

# wake DAY NAME: wakes the machine through the controller, and records how it went
wake() {
  local out rc=0 err
  # the same budget as the controller's, or the wake judges room by another
  out=$(python3 "$HERE/controller.py" wake "$(id_of "$2")" --wait "$WAKE_WAIT" --look 2 --pending "$PENDING" \
    --cpu-budget "$CPU_BUDGET" 2>> "$RES/wake.err") || rc=$?
  if [ "$rc" -eq 0 ] && jq -e '.requested' <<< "$out" > /dev/null 2>&1; then
    jq -c --argjson day "$1" --arg name "$2" '. + {day: $day, name: $name, rc: 0}' <<< "$out" >> "$RES/wakes.jsonl"
    say "  day $(( $1 + 1 )) $2: $(jq -r '"on \(.on // "the cluster pick"), room \(.room), waited \(.waited * 10 |
      floor / 10) s, took \(.took * 10 | floor / 10) s"' <<< "$out")"
  else
    [ "$rc" -ne 0 ] || rc=98
    err=$(tail -n 1 "$RES/wake.err" 2> /dev/null | cut -c1-300)
    [ "$rc" -ne 98 ] || err="exit 0, with output that is not a wake's: $(head -c 200 <<< "$out")"
    jq -cn --argjson day "$1" --arg name "$2" --argjson rc "$rc" --arg error "$err" \
      '{day: $day, name: $name, rc: $rc, error: $error}' >> "$RES/wakes.jsonl"
    say "  day $(( $1 + 1 )) $2: the wake failed ($rc): $err"
  fi
}

SPAN=$(( DAYS * DAY ))
REACTIVE=()
[ "$ARM" != reactive ] || REACTIVE=(--reactive)
poll &
POLL_PID=$!
T0=$(now)
python3 "$HERE/controller.py" run --tick "$TICK" --boot "$BOOT" --window "$WINDOW" --day "$DAY" --lead "$LEAD" \
  --hold "$HOLD" --min-on "$MIN_ON" --cpu-budget "$CPU_BUDGET" --carry-wait "$CARRY_WAIT" --state "$RES/state.json" \
  --log "$RES/controller.jsonl" --pending "$PENDING" \
  --for "$SPAN" "${REACTIVE[@]}" > "$RES/controller.out" 2>&1 &
CTL_PID=$!
ids=$(jq -Rn '[inputs | split("\t") | {(.[0]): .[1]}] | add' < "$RES/machines.tsv")
# Each value is its own variable, with no quote inside a ${...:-default}: bash 5.3 (ubuntu 26.04) misreads
# "${X:-it's}" followed by a $(...) in the same command, though bash -n passes it.
settings=$(jq -n --argjson tick "$TICK" --argjson boot "$BOOT" --argjson window "$WINDOW" \
  --argjson lead "$LEAD" --argjson hold "$HOLD" --argjson min_on "$MIN_ON" --argjson span "$SPAN" \
  --argjson cpu_budget "$CPU_BUDGET" --argjson carry_wait "$CARRY_WAIT" \
  '{tick: $tick, boot: $boot, window: $window, lead: $lead, hold: $hold, min_on: $min_on, for: $span,
    cpu_budget: $cpu_budget, carry_wait: $carry_wait}')
far=$(jq -n --arg address "$FAR_ADDRESS" --argjson port "$FAR_PORT" --argjson hold "$FAR_HOLD" \
  --argjson silent "$FAR_SILENT" '{address: $address, port: $port, hold: $hold, silent: $silent}')
card0=$(card "$W0")
card1=$(card "$W1")
cards=$(jq -n --arg w0 "$W0" --arg w1 "$W1" --arg c0 "$card0" --arg c1 "$card1" '{($w0): $c0, ($w1): $c1}')
calling=$(printf '%s\n' "${CALLING[@]}" | jq -R . | jq -sc .)
boot_delay=${BOOT_DELAY:-unset, so power-on.sh uses the delay cluster.sh wrote}
jq -n --arg arm "$ARM" --argjson t0 "$T0" --argjson day "$DAY" --argjson rise "$RISE" --argjson fall "$FALL" \
  --argjson days "$DAYS" --argjson machines "$ids" --arg w0 "$W0" --arg w1 "$W1" \
  --arg boot_delay "$boot_delay" --argjson controller "$settings" \
  --argjson far "$far" --argjson cards "$cards" --argjson calling "$calling" \
  '{arm: $arm, t0: $t0, day: $day, rise: $rise, fall: $fall, days: $days, machines: $machines,
    steady: ["b0", "b1"], busy: ["b0"], rising: ["r0", "r1", "r2"], workers: [$w0, $w1], boot_delay: $boot_delay,
    controller: $controller, far: $far, cards: $cards, calling: $calling}' > "$RES/round.json"
say "controller started (pid $CTL_PID) at $T0, for $SPAN s"

for (( d = 0; d < DAYS; d++ )); do
  at "$(plus "$T0" $(( d * DAY + RISE )))"
  kill -0 "$CTL_PID" 2> /dev/null || { say "the controller ended before day $(( d + 1 )): see controller.out"; break; }
  say "day $(( d + 1 )): the rise"
  for n in "${RISING[@]}"; do wake "$d" "$n"; done
  if (( d == DAYS - 1 )); then
    read_after "$(plus "$T0" $(( d * DAY + FALL - 20 )))"
    say "  counters read after the last rise"
  fi
  at "$(plus "$T0" $(( d * DAY + FALL )))"
  say "day $(( d + 1 )): the fall"
  for n in "${RISING[@]}"; do
    vx machine hibernate "$(id_of "$n")" --wait >> "$RES/vx.log" 2>&1 || say "  $n would not hibernate"
  done
done

rc=0
wait "$CTL_PID" || rc=$?
CTL_PID=
say "controller ended ($rc)"
sleep $(( SNAP * 3 ))
kill "$POLL_PID" 2> /dev/null || true
POLL_PID=
rm -f "$RES/.nodes" "$RES/.machines"
# the callers' own counts, then the far end, which records each connection still open as open
for n in "${CALLING[@]}"; do
  crc=0
  out=$(timeout 20 vx machine exec "$(id_of "$n")" -- cat /dev/shm/caller 2>&1) || crc=$?
  printf '%s\t%s\t%s\n' "$n" "$crc" "$(head -n 1 <<< "$out")"
done > "$RES/caller.tsv"
kill -TERM "$FAR_PID" 2> /dev/null || true
wait "$FAR_PID" || say "  the far end ended ($?)"
FAR_PID=
say "far end stopped after $(grep -c '"event": "open"' "$RES/far.jsonl") connections"

python3 "$HERE/round_summary.py" "$RES"
