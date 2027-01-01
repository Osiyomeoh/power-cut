#!/usr/bin/env bash
# Kill tests on a two-worker cluster: the power-cut evacuation rounds, and off-wake for "quiet servers off".
# Each round starts six machines on worker-0, lets them run for WARM seconds, then makes them safe one way and
# records when each one became safe:
#
#   drain       vx node drain worker-0 while worker-1 is empty                     (docs: setup/workers)
#   hib-par     vx machine hibernate on all six at once, then wake all six        (docs: build/hibernate)
#   full        worker-1 is already full: drain for DRAIN_WINDOW s, then hibernate what is left
#   uplink-par  worker-0's link to the pool held to RATE, as with an off-site pool, or with both workers on one
#               power feed so there is nowhere to move to: hibernate all six at once
#   uplink-seq  the same link: hibernate one at a time, smallest first
#   off-wake    kill test 1 for "quiet servers off": empty worker-0 (hibernate its four idle machines, drain its two
#               busy ones to worker-1), power worker-0 off, wake the four while it is off, check that each woke with
#               the memory it had, then power worker-0 back on and time its return
#
# A machine is safe once it runs on another worker (moved), or is hibernated: hibernate's docs say the worker
# stops the machine's process "once the memory is in the pool". Only off-wake turns anything off: worker-0, with a
# clean shutdown once it is empty. The deadlines are applied afterwards to the recorded times, by summarize.py.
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
# off-wake: how long to wait for the counters to be ready before the trigger, and for a hash after the wake
READY=${READY:-420}
AFTER=${AFTER:-240}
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
# counter: fills 192 MiB with random-looking bytes once, then each second prints a line: a tag made at its start, a
# count that grows only while it runs, the hash of the 192 MiB taken at the start and, every tenth line, the hash
# taken now. A machine that wakes with its memory has the same tag, a count that goes on, and the same hash. A
# machine that started again from its disk has a new tag and counts from 1. The busy one also rewrites 384 MiB more
# without pause, so its memory changes while it moves.
# It also keeps, in /dev/shm/counter (memory, as virtax's own nightly stress test keeps its marker), its last line,
# its last line with a hash, and how its start went: "TAG 0 started", "TAG 0 filled N/192 MiB at S s", then
# "TAG 0 ready after S s", each with whether the kernel's random pool was ready (rng=).
# In run 52967911501 no counter wrote a line in the 59-80 s it ran before the trigger: init took 49-77 s to begin
# each machine's command, and each hibernated machine carried 135-163 MiB to worker-1, less than the 192 MiB its
# counter fills (in run 52964502901, 152-188 MiB of a 256 MiB fill, and no counter line could be read either).
# Those machines run three levels of virtualisation deep, where touching fresh memory is slow, and os.urandom waits
# for the guest's random pool; the logs do not say whether either also held the counters up. So the tag no longer waits for the pool (it is made from the time, the process id, and
# the pool's bytes only if it is ready), the 192 MiB comes from a generator seeded by the tag (0.6 s here, and it does
# not compress), the start reports how far it got, and run.sh waits for every counter to be ready before the
# trigger. Run 52964502901's counter, bytearray(os.urandom(256 MiB)), also peaked at 480 MiB, more than 512M.
COUNTER=$(cat <<'PY'
import hashlib, os, random, sys, time
BUSY = @BUSY@
SIZE, MIB = 192 << 20, 1 << 20
OUT = "/dev/shm/counter"
t0 = time.monotonic()
try:
    extra, rng = os.getrandom(8, os.GRND_NONBLOCK), "ready"
except BlockingIOError:
    extra, rng = b"", "not-ready"
tag = hashlib.sha256(f"{time.time_ns()} {os.getpid()}".encode() + extra).hexdigest()[:8]
info, failed = f"{tag} 0 started rng={rng}", False


def put(*lines):
    global failed
    print(lines[0], flush=True)
    try:
        with open(OUT + ".new", "w") as f:
            f.write("".join(x + "\n" for x in dict.fromkeys(lines + (info,)) if x))
        os.replace(OUT + ".new", OUT)
    except OSError as e:
        if not failed:
            print(f"{tag} cannot write {OUT}: {e}", file=sys.stderr, flush=True)
        failed = True


put(info)
gen = random.Random(tag)
keep = bytearray(SIZE)
for i in range(0, SIZE, MIB):
    keep[i:i + MIB] = gen.randbytes(MIB)
    if (i + MIB) % (32 * MIB) == 0:
        info = f"{tag} 0 filled {(i + MIB) // MIB}/{SIZE // MIB} MiB at {time.monotonic() - t0:.1f} s rng={rng}"
        put(info)
first = hashlib.sha256(keep).hexdigest()[:16]
info = f"{tag} 0 ready after {time.monotonic() - t0:.1f} s rng={rng}"
spin = bytearray(384 << 20) if BUSY else None
n, k, hashed = 0, 0, None
while True:
    n += 1
    now = hashlib.sha256(keep).hexdigest()[:16] if n % 10 == 0 else "-"
    line = f"{tag} {n} {first} {now}"
    hashed = line if now != "-" else hashed
    put(line, hashed if hashed != line else None)
    end = time.monotonic() + 1
    while BUSY and time.monotonic() < end:
        k = (k + 1) & 255
        for i in range(0, len(spin), 4096):
            spin[i] = k
    time.sleep(max(0.0, end - time.monotonic()))
PY
)
# shellcheck disable=SC2034
COUNTER_IDLE=${COUNTER/@BUSY@/False}
# shellcheck disable=SC2034
COUNTER_BUSY=${COUNTER/@BUSY@/True}

# name:memory:program. SEQ is smallest first, by memory the machine has written. start_load reads the loads by name.
# shellcheck disable=SC2034
LOAD=(hot:1G:HOT warm:1G:WARMDB writer:512M:WRITER idle-a:512M:IDLE idle-b:512M:IDLE idle-c:512M:IDLE)
SEQ=(writer idle-a idle-b idle-c warm hot)
# off-wake's load: two busy machines that move live, four idle ones that hibernate
# shellcheck disable=SC2034
LOAD_OFF=(busy-a:1G:COUNTER_BUSY busy-b:1G:COUNTER_BUSY idle-a:512M:COUNTER_IDLE idle-b:512M:COUNTER_IDLE
  idle-c:512M:COUNTER_IDLE idle-d:512M:COUNTER_IDLE)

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

start_load() {  # [LOAD array name], LOAD by default
  local -n load=${1:-LOAD}
  local spec name mem var pids=()
  : > "$DIR/machines.tsv"
  local s; s=$(now)
  for spec in "${load[@]}"; do
    IFS=: read -r name mem var <<< "$spec"
    ( id=$(create "$ROUND" "$name" "$mem" "${!var}" "$W0") && [ -n "$id" ] && [ "$id" != null ] &&
        printf '%s\t%s\t%s\n' "$name" "$id" "$mem" >> "$DIR/machines.tsv" ) 2>> "$DIR/errors.log" &
    pids+=($!)
  done
  wait "${pids[@]}" || true
  if [ "$(wc -l < "$DIR/machines.tsv")" -ne "${#load[@]}" ]; then
    say "  only $(wc -l < "$DIR/machines.tsv") of ${#load[@]} machines started (see $DIR/errors.log)"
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

# worker-0's power, for off-wake: power-on.sh is written by cluster.sh, and a guest poweroff ends its QEMU
W0_DIR=$DRAIN_WORK/worker-0
health() { vx node get "$1" 2>/dev/null | awk -F': *' 'tolower($1) ~ /health/ {print tolower($2); exit}'; }
w0_on() { [ -s "$W0_DIR/qemu.pid" ] && kill -0 "$(cat "$W0_DIR/qemu.pid")" 2>/dev/null; }
power_off_w0() {
  ssh "ubuntu@$W0_IP" 'sudo systemctl poweroff' >/dev/null 2>&1 || true
  local i; for i in $(seq 240); do w0_on || return 0; sleep 0.5; done
  return 1
}
power_on_w0() { w0_on || bash "$W0_DIR/power-on.sh"; }
wait_health() {  # NODE WANT SECONDS
  local i; for i in $(seq "$3"); do [ "$(health "$1")" = "$2" ] && return; sleep 1; done
  return 1
}
# The cluster can go on calling a powered-off worker alive for a while (still alive 26 s after the power-off in
# run 52964502901), so a later "alive" only means the worker came back once the cluster has seen it gone.
wait_not_alive() {  # NODE SECONDS
  local i; for i in $(seq "$2"); do [ "$(health "$1")" != alive ] && return; sleep 1; done
  return 1
}
# wait_ssh SECONDS: until worker-0's system answers ssh, a sign of its boot that does not go through the cluster
wait_ssh() {
  local i; for i in $(seq "$1"); do
    ssh -o ConnectTimeout=2 -o BatchMode=yes "ubuntu@$W0_IP" true >/dev/null 2>&1 && return; sleep 1
  done
  return 1
}
nonblank() { awk 'NF {n++} END {print n + 0}'; }
# counter_lines NAME LINES: the counter's last LINES lines from the machine's log, then its /dev/shm/counter read with
# exec, each as NAME<tab>line, and after each a NAME<tab># line with that read's exit code and line count. Run
# 52964502901 got nothing at all from the log, so each read leaves a trace either way.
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
# shm NAME: what the machine's counter keeps in /dev/shm/counter, read with exec
shm() { timeout 20 vx machine exec "$(id_of "$1")" -- cat /dev/shm/counter 2>&1; }
COUNTER_LINE='^[0-9a-f]{8} [0-9]+ [0-9a-f]{16} (-|[0-9a-f]{16})$'
HASH_LINE='^[0-9a-f]{8} [0-9]+ [0-9a-f]{16} [0-9a-f]{16}$'
# wait_counters SECONDS: until every machine's counter has filled and hashed its memory and written a line, keeping
# what each said on the way in ready.tsv (time, name, the file's lines joined by " | ")
wait_counters() {
  local end n left out
  end=$(( $(date +%s) + $1 ))
  while :; do
    left=0
    for n in $(names); do
      out=$(shm "$n") || true
      printf '%s\t%s\t%s\n' "$(now)" "$n" "$(paste -sd'|' - <<< "$out" | sed 's/|/ | /g')" >> "$DIR/ready.tsv"
      grep -Eq "$COUNTER_LINE" <<< "$out" || left=$((left + 1))
    done
    [ "$left" -eq 0 ] && return
    [ "$(date +%s)" -lt "$end" ] || return 1
    sleep 5
  done
}
# wait_hashed SECONDS: until every machine's counter has a hash taken after the wake (a line with a hash and a count
# past the highest read before the trigger or at the wake), or SECONDS pass. It only waits; summarize.py judges.
wait_hashed() {
  local end n c left out
  end=$(( $(date +%s) + $1 ))
  while :; do
    left=0
    for n in $(names); do
      c=$(cat "$DIR/before.tsv" "$DIR/woke.tsv" | awk -F'\t' -v n="$n" '$1 == n {print $2}' |
        grep -E "$COUNTER_LINE" | awk '$2 > m {m = $2} END {print m + 0}')
      out=$(shm "$n") || true
      grep -E "$HASH_LINE" <<< "$out" | awk -v c="$c" '$2 > c {f = 1} END {exit !f}' || left=$((left + 1))
    done
    [ "$left" -eq 0 ] && return
    [ "$(date +%s)" -lt "$end" ] || return 1
    sleep 3
  done
}
# power_on_w0_after_off: power worker-0 on once the cluster has seen it gone, and wait for ssh, then for alive
power_on_w0_after_off() {
  if wait_not_alive "$W0" 180; then event "worker-0-seen-$(health "$W0")"; else event worker-0-still-alive-after-180s; fi
  event power-on
  power_on_w0
  if wait_ssh 300; then event worker-0-ssh; else event worker-0-no-ssh-after-300s; fi
  if wait_health "$W0" alive 300; then event worker-0-alive; else event worker-0-not-alive-after-300s; fi
}

clean_one() {
  vx machine stop "$1" --force --wait >/dev/null 2>&1 || true
  vx machine remove "$1" --disks all >/dev/null 2>&1 || true
}
cleanup_round() {
  local id n pids=()
  stop_poll
  unshape
  if ! w0_on; then
    say "  worker-0 is off: powering it on"
    wait_not_alive "$W0" 180 || true
    power_on_w0
    wait_ssh 300 || say "  worker-0 has no ssh"
    wait_health "$W0" alive 300 || say "  worker-0 not alive"
  fi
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

IDLE_OFF=(idle-a idle-b idle-c idle-d)
round_off-wake() {
  start_load LOAD_OFF || return 1
  local n
  if wait_counters "$READY"; then event counters-ready; else event "counters-not-ready-after-${READY}s"; fi
  for n in $(names); do counter_lines "$n" 1; done > "$DIR/before.tsv"
  start_poll; local t0; t0=$(now); event trigger
  # Hibernate the idle machines first, so the drain has only the busy ones to move.
  act_all hibernate "${IDLE_OFF[@]}"
  event idle-hibernated
  vx node drain "$W0"
  wait_safe "$t0"
  wait_membership "$W0" drained
  event "membership-$(membership "$W0")"
  [ "$(membership "$W0")" = drained ] || { say "  worker-0 did not drain, so it stays on"; return 1; }
  # Power off, then wake at once: a drained worker gets no machines, whether or not the cluster has seen it go.
  power_off_w0 || { event power-off-timed-out; return 1; }
  event worker-0-off
  act_all wake "${IDLE_OFF[@]}"
  event woken
  vx machine list --json | jq -r --argjson ids "$(ids_json)" \
    '.machines[] | select(.id as $i | $ids | index($i)) | [.name, (.phase // ""), (.on // "")] | @tsv' > "$DIR/after-wake.tsv"
  for n in $(names); do counter_lines "$n" 1; done > "$DIR/woke.tsv"
  # wait, with worker-0 still off, until each machine has written a hash taken after the wake
  if wait_hashed "$AFTER"; then event hashed-after-wake; else event "not-hashed-after-${AFTER}s"; fi
  for n in $(names); do counter_lines "$n" 20; done > "$DIR/after.tsv"
  event "worker-0-health-$(health "$W0")"
  power_on_w0_after_off
  vx node undrain "$W0" >/dev/null
  wait_membership "$W0" serving
  event "worker-0-$(membership "$W0")"
}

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
