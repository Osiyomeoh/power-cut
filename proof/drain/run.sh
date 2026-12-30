#!/usr/bin/env bash
# Kill test for power-cut evacuation. Each round starts the same six machines on worker-0, lets them run for
# WARM seconds, then makes them safe one way and records when each one became safe:
#
#   drain       vx node drain worker-0 while worker-1 is empty                     (docs: setup/workers)
#   hib-par     vx machine hibernate on all six at once, then wake all six        (docs: build/hibernate)
#   full        worker-1 is already full: drain for DRAIN_WINDOW s, then hibernate what is left
#   uplink-par  worker-0's link to the pool held to RATE, as with an off-site pool, or with both workers on one
#               power feed so there is nowhere to move to: hibernate all six at once
#   uplink-seq  the same link: hibernate one at a time, smallest first
#
# A machine is safe once it runs on another worker (moved), or is hibernated: hibernate's docs say the worker
# stops the machine's process "once the memory is in the pool". Nothing here cuts power. The deadlines are
# applied afterwards to the recorded times, by summarize.py.
set -euo pipefail

OUT=${OUT:-$HOME/drain-test}
# shellcheck source=/dev/null
. "$OUT/env.sh"
RES=$OUT/results
mkdir -p "$RES"
exec > >(tee -a "$RES/run.log") 2>&1

IMAGE=${IMAGE:-docker.io/library/python:3.12-alpine}
WARM=${WARM:-40}
CAP=${CAP:-240}
DRAIN_WINDOW=${DRAIN_WINDOW:-60}
RATE=${RATE:-200mbit}
POLL=${POLL:-0.5}
read -r -a ROUNDS <<< "${ROUNDS:-drain hib-par full uplink-par uplink-seq drain hib-par uplink-par uplink-seq drain}"
W0=worker-0
W1=worker-1
W0_IP=$DRAIN_NET.20

# ---------------------------------------------------------------- the load
# hot: rewrites 768 MiB of memory without pause, faster than any link can carry it
# The four programs are passed by name through LOAD and read with ${!var}, which shellcheck can't follow.
# shellcheck disable=SC2034
HOT=$(cat <<'PY'
b = bytearray(768 << 20)
n = 0
while True:
    n = (n + 1) & 255
    for i in range(0, len(b), 4096):
        b[i] = n
PY
)
# warm: holds 768 MiB and rewrites 64 MiB of it each second, like a busy database's cache
# shellcheck disable=SC2034
WARMDB=$(cat <<'PY'
import time
b = bytearray(768 << 20)
for i in range(0, len(b), 4096):
    b[i] = 1
w, n = 64 << 20, 0
while True:
    s = (n * w) % len(b)
    for i in range(s, s + w, 4096):
        b[i] = n & 255
    n += 1
    time.sleep(1)
PY
)
# writer: writes 1 MiB to its disk four times a second, each with fsync, over a 64 MiB ring
# shellcheck disable=SC2034
WRITER=$(cat <<'PY'
import os, time
n = 0
try:
    with open("/root/ring.bin", "r+b" if os.path.exists("/root/ring.bin") else "w+b") as f:
        while True:
            f.seek((n % 64) << 20)
            f.write(os.urandom(1 << 20))
            f.flush()
            os.fsync(f.fileno())
            n += 1
            print(n, flush=True)
            time.sleep(0.25)
except Exception as e:
    print("writer stopped:", e, flush=True)
    time.sleep(10 ** 9)
PY
)
# idle: touches 256 MiB once, then sleeps
IDLE=$(cat <<'PY'
import time
b = bytearray(256 << 20)
for i in range(0, len(b), 4096):
    b[i] = 1
time.sleep(10 ** 9)
PY
)
# name:memory:program. SEQ is smallest first, by memory the machine has written.
LOAD=(hot:1G:HOT warm:1G:WARMDB writer:512M:WRITER idle-a:512M:IDLE idle-b:512M:IDLE idle-c:512M:IDLE)
SEQ=(writer idle-a idle-b idle-c warm hot)

# ---------------------------------------------------------------- helpers
now() { date +%s%3N; }
say() { echo "[$(date -u +%H:%M:%S)] $*"; }
die() { say "FAIL: $*"; exit 1; }
event() { printf '{"t":%s,"event":"%s"}\n' "$(now)" "$1" >> "$DIR/events.jsonl"; say "  $1"; }
id_of() { awk -F'\t' -v n="$1" '$1 == n {print $2}' "$DIR/machines.tsv"; }
ids_json() { cut -f2 "$DIR/machines.tsv" | jq -R . | jq -sc .; }
# the docs (setup/workers) read a node's state from the Membership line of vx node get
membership() { vx node get "$1" 2>/dev/null | awk -F': *' 'tolower($1) ~ /membership/ {print tolower($2); exit}'; }

# safe_count: how many of this round's machines are safe right now
safe_count() {
  vx machine list --json | jq --argjson ids "$(ids_json)" --arg from "$W0" '
    [.machines[] | select(.id as $i | $ids | index($i))
     | ((.phase // "") | tostring | ascii_downcase) as $p
     | select($p == "hibernated" or ($p == "running" and .on != null and .on != $from and .moving == null and .arriving == null))]
    | length'
}

poll() {
  local l
  while :; do
    l=$(vx machine list --json 2>/dev/null | jq -c . 2>/dev/null) || l=null
    printf '{"t":%s,"list":%s}\n' "$(now)" "${l:-null}" >> "$DIR/snapshots.jsonl"
    sleep "$POLL"
  done
}
POLLER=
start_poll() { poll & POLLER=$!; }
stop_poll() { [ -z "$POLLER" ] || { kill "$POLLER" 2>/dev/null || true; wait "$POLLER" 2>/dev/null || true; POLLER=; }; }

BASE=
make_base() {
  BASE=$(vx disk from-image "$IMAGE" --name drain-base --json | jq -r .id)
  vx disk wait "$BASE" >/dev/null
  say "base disk $BASE from $IMAGE"
}

# create ROUND NAME MEMORY PROGRAM WORKER: prints the machine's id
create() {
  local disk
  disk=$(vx disk copy "$BASE" --name "$1-$2" --json | jq -r .id)
  vx disk wait "$disk" >/dev/null
  vx machine create "$disk" --name "$1-$2" --on "$5" --memory "$3" --command python3 --wait --json -- -c "$4" | jq -r .id
}

start_load() {
  local spec name mem var pids=()
  : > "$DIR/machines.tsv"
  local s; s=$(now)
  for spec in "${LOAD[@]}"; do
    IFS=: read -r name mem var <<< "$spec"
    ( id=$(create "$ROUND" "$name" "$mem" "${!var}" "$W0") && [ -n "$id" ] && [ "$id" != null ] &&
        printf '%s\t%s\t%s\n' "$name" "$id" "$mem" >> "$DIR/machines.tsv" ) 2>> "$DIR/errors.log" &
    pids+=($!)
  done
  wait "${pids[@]}" || true
  if [ "$(wc -l < "$DIR/machines.tsv")" -ne "${#LOAD[@]}" ]; then
    say "  only $(wc -l < "$DIR/machines.tsv") of ${#LOAD[@]} machines started (see $DIR/errors.log)"
    return 1
  fi
  say "  six machines running on $W0 after $(( ($(now) - s) / 1000 )) s; warming for $WARM s"
  sleep "$WARM"
}

# act VERB NAME: runs vx machine VERB --wait on one machine and logs when it started and ended
act() {
  local s r
  s=$(now)
  if vx machine "$1" "$(id_of "$2")" --wait >/dev/null 2>> "$DIR/errors.log"; then r=ok; else r="exit $?"; fi
  printf '%s\t%s\t%s\t%s\t%s\n' "$1" "$2" "$s" "$(now)" "$r" >> "$DIR/actions.tsv"
}
act_all() { local verb=$1 pids=() n; shift; for n in "$@"; do act "$verb" "$n" & pids+=($!); done; wait "${pids[@]}" || true; }
act_each() { local verb=$1 n; shift; for n in "$@"; do act "$verb" "$n"; done; }
names() { cut -f1 "$DIR/machines.tsv"; }

# wait_safe T0: until every machine is safe, or CAP seconds after T0
wait_safe() {
  local all; all=$(wc -l < "$DIR/machines.tsv")
  while :; do
    [ "$(safe_count 2>/dev/null || echo 0)" -ge "$all" ] && { event all-safe; return; }
    [ $(( $(now) - $1 )) -ge $(( CAP * 1000 )) ] && { event "cap-${CAP}s"; return; }
    sleep "$POLL"
  done
}

wait_membership() {  # NODE WANT
  local i; for i in $(seq 60); do [ "$(membership "$1")" = "$2" ] && return; sleep 1; done
  say "  $1 is still $(membership "$1"), not $2"
}

# RATE is meant to expand here, before the command goes to worker-0.
# shellcheck disable=SC2029
shape() { ssh "ubuntu@$W0_IP" "sudo tc qdisc replace dev eth0 root tbf rate $RATE burst 256kb latency 400ms"; }
unshape() { ssh "ubuntu@$W0_IP" "sudo tc qdisc del dev eth0 root" 2>/dev/null || true; }
tx_bytes() { ssh "ubuntu@$W0_IP" cat /sys/class/net/eth0/statistics/tx_bytes; }

FILLERS=()
fill_w1() {  # 512 MiB machines on worker-1 until one doesn't fit, so none of the load fits there either
  local i id disk
  for i in $(seq 1 16); do
    disk=$(vx disk copy "$BASE" --name "$ROUND-fill$i" --json | jq -r .id)
    vx disk wait "$disk" >/dev/null
    if id=$(timeout 90 vx machine create "$disk" --name "$ROUND-fill$i" --on "$W1" --memory 512M --command python3 \
        --wait --json -- -c "$IDLE" 2>> "$DIR/errors.log" | jq -r .id) && [ -n "$id" ] && [ "$id" != null ]; then
      FILLERS+=("$id")
    else
      say "  worker-1 full after $(( i - 1 )) fillers of 512M"
      break
    fi
  done
  vx machine list --json | jq -r --arg n "$ROUND-fill" '.machines[] | select((.name // "") | startswith($n)) | .id' |
    while read -r id; do grep -qxF "$id" <<<"$(printf '%s\n' "${FILLERS[@]}")" || clean_one "$id"; done
}

clean_one() {
  vx machine stop "$1" --force --wait >/dev/null 2>&1 || true
  vx machine remove "$1" --disks all >/dev/null 2>&1 || true
}
cleanup_round() {
  local id n pids=()
  stop_poll
  unshape
  for n in "$W0" "$W1"; do [ "$(membership "$n")" = serving ] || vx node undrain "$n" >/dev/null 2>&1 || true; done
  for id in $(cut -f2 "$DIR/machines.tsv" 2>/dev/null) "${FILLERS[@]}"; do clean_one "$id" & pids+=($!); done
  [ ${#pids[@]} -eq 0 ] || wait "${pids[@]}" || true
  FILLERS=()
  wait_membership "$W0" serving
  wait_membership "$W1" serving
}
trap '[ -z "${DIR:-}" ] || cleanup_round || true' EXIT

# ---------------------------------------------------------------- rounds
round_drain() {
  start_load || return 1
  start_poll; local t0; t0=$(now); event trigger
  vx node drain "$W0"
  wait_safe "$t0"
  event "membership-$(membership "$W0")"
}

round_hib-par() {
  start_load || return 1
  start_poll; local t0; t0=$(now); event trigger
  # shellcheck disable=SC2046
  act_all hibernate $(names)
  wait_safe "$t0"
  event power-back
  # shellcheck disable=SC2046
  act_all wake $(names)
  event woken
}

round_full() {
  fill_w1
  start_load || return 1
  start_poll; local t0; t0=$(now); event trigger
  vx node drain "$W0"
  while [ $(( $(now) - t0 )) -lt $(( DRAIN_WINDOW * 1000 )) ]; do sleep "$POLL"; done
  local left
  left=$(vx machine list --json | jq -r --argjson ids "$(ids_json)" --arg w "$W0" \
    '.machines[] | select(.id as $i | $ids | index($i)) | select(.on == $w) | .id')
  event "drain-window-over-$(printf '%s\n' "$left" | grep -c . || true)-left"
  local n id pids=()
  for n in $(names); do
    id=$(id_of "$n")
    [ -n "$id" ] && grep -qxF "$id" <<<"$left" && { act hibernate "$n" & pids+=($!); }
  done
  [ ${#pids[@]} -eq 0 ] || wait "${pids[@]}" || true
  wait_safe "$t0"
}

uplink() {  # par|seq
  start_load || return 1
  shape
  local tx0 t0; tx0=$(tx_bytes)
  start_poll; t0=$(now); event "trigger-rate-$RATE"
  if [ "$1" = par ]; then
    # shellcheck disable=SC2046
    act_all hibernate $(names)
  else
    act_each hibernate "${SEQ[@]}"
  fi
  wait_safe "$t0"
  event "tx-bytes-$(( $(tx_bytes) - tx0 ))"
  unshape
}
round_uplink-par() { uplink par; }
round_uplink-seq() { uplink seq; }

# ---------------------------------------------------------------- main
say "rounds: ${ROUNDS[*]}"
{ vx node list; vx node list --json; } > "$RES/nodes-before.txt" 2>&1 || true
make_base
i=0
for ROUND in "${ROUNDS[@]}"; do
  i=$((i + 1))
  DIR=$RES/$(printf '%02d' "$i")-$ROUND
  mkdir -p "$DIR"
  say "round $i: $ROUND"
  "round_$ROUND" || say "  round $ROUND ended with an error"
  cleanup_round
done
trap - EXIT
python3 "$(dirname "$0")/summarize.py" "$RES" | tee "$RES/summary.md"
