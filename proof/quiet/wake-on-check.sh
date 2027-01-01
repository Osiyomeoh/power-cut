#!/usr/bin/env bash
# Checks vx machine wake --on WORKER (proof/quiet/wake-on.patch) on a cluster cluster.sh brought up from a
# release mirror that carries the patched control program and vx.
#
# A control program without the patch reads no "on" in a wake (protobuf skips a field it doesn't know) and wakes
# the machine where the cluster picks. So the check first wakes a machine with no worker named, to see where the
# cluster picks, then names the other worker. It lands there only if the running control program has the patch.
#
#   version    vx says it was built from the patched source, and offers --on
#   program    ctl-0 runs the control program built from the patched source (its sha256 is CONTROL_SHA256)
#   picked     a wake with no worker named: where the cluster puts the machine
#   named      a wake on the other worker puts it there
#   excluded   a wake on an excluded worker is refused, and the machine stays hibernated
#   unknown    a wake on a worker the cluster doesn't have is refused, and the machine stays hibernated
#   again      once the worker is included again, a wake on it puts the machine there
#
# Writes $OUT/wake-on/results.tsv (check, result, detail), summary.md and the vx output; exits 1 if a check fails.
set -euo pipefail

OUT=${OUT:-$HOME/drain-test}
# shellcheck source=/dev/null
. "$OUT/env.sh"
RES=$OUT/wake-on
mkdir -p "$RES"
exec > >(tee -a "$RES/run.log") 2>&1

IMAGE=${IMAGE:-docker.io/library/python:3.12-alpine}
CONTROL_SHA256=${CONTROL_SHA256:-}
read -r -a WORKERS <<< "${DRAIN_WORKERS:-worker-0 worker-1}"
[ "${#WORKERS[@]}" -ge 2 ] || { echo "the check needs two workers"; exit 1; }
W0=${WORKERS[0]}
W1=${WORKERS[1]}
SLEEPER='import time
while True:
    time.sleep(60)'

now() { date +%s%3N; }
say() { echo "[$(date -u +%H:%M:%S)] $*"; }
FAILED=0
: > "$RES/results.tsv"
record() {  # CHECK pass|fail DETAIL
  printf '%s\t%s\t%s\n' "$1" "$2" "$3" >> "$RES/results.tsv"
  say "  $1: $2 ($3)"
  [ "$2" = pass ] || FAILED=1
}

# machine ID: its phase (lower case) and the worker it is on, tab-separated
machine() {
  vx machine list --json | jq -r --arg id "$1" \
    '.machines[] | select(.id == $id) | [((.phase // "") | tostring | ascii_downcase), (.on // "")] | @tsv'
}
phase() { machine "$1" | cut -f1; }
on() { machine "$1" | cut -f2; }

hibernate() {
  vx machine hibernate "$1" --wait >> "$RES/vx.log" 2>&1
  [ "$(phase "$1")" = hibernated ] || { say "  $1 did not hibernate: $(machine "$1")"; return 1; }
}

# wake ID [WORKER]: wakes and waits; prints how long it took in ms. Its output goes to vx.log.
wake() {
  local s; s=$(now)
  vx machine wake "$1" ${2:+--on "$2"} --wait >> "$RES/vx.log" 2>&1
  echo $(( $(now) - s ))
}

# refused CHECK ID WORKER: a wake on WORKER must fail and leave the machine hibernated
refused() {
  local err=$RES/$1.err
  if vx machine wake "$2" --on "$3" --wait > "$RES/$1.out" 2> "$err"; then
    record "$1" fail "the wake on $3 was taken: $(machine "$2")"
    return
  fi
  sleep 5
  local said; said=$(grep -m1 . "$err" | cut -c1-200)
  if [ "$(phase "$2")" = hibernated ]; then
    record "$1" pass "refused: $said"
  else
    record "$1" fail "refused ($said) but the machine is $(machine "$2")"
  fi
}

placement() { vx node get "$1" 2>/dev/null | awk -F': *' 'tolower($1) ~ /placement/ {print tolower($2); exit}'; }

# ---------------------------------------------------------------- version and program
say "vx version: $(vx version 2>&1)"
vx version --json > "$RES/vx-version.json" 2>&1 || true
commit=$(jq -r '.commit // ""' "$RES/vx-version.json" 2>/dev/null || true)
if [[ "$commit" == *+wake-on* ]] && grep -q -- '--on' <<< "$(vx machine wake --help 2>&1)"; then
  record version pass "vx built from $commit, and wake offers --on"
else
  record version fail "vx built from '${commit:-?}'; wake --help: $(vx machine wake --help 2>&1 | grep -c -- '--on') lines name --on"
fi

running=$(sha256sum /usr/local/bin/virtax-control 2>/dev/null | awk '{print $1}')
if [ -z "$CONTROL_SHA256" ]; then
  record program fail "no CONTROL_SHA256 given to compare ctl-0's program ($running) with"
elif [ "$running" = "$CONTROL_SHA256" ] && systemctl is-active --quiet virtax-control; then
  record program pass "ctl-0 runs virtax-control $running"
else
  record program fail "ctl-0 runs virtax-control ${running:-none} ($(systemctl is-active virtax-control || true)), built was $CONTROL_SHA256"
fi

# ---------------------------------------------------------------- machines
say "machines from $IMAGE"
BASE=$(vx disk from-image "$IMAGE" --name wake-on-base --json | jq -r .id)
vx disk wait "$BASE" >/dev/null
create() {  # NAME WORKER: prints the machine's id
  local disk
  disk=$(vx disk copy "$BASE" --name "$1" --json | jq -r .id)
  vx disk wait "$disk" >/dev/null
  vx machine create "$disk" --name "$1" --on "$2" --memory 512M --command python3 --wait --json -- -c "$SLEEPER" |
    jq -r .id
}
# A machine left running on the second worker, so the cluster, which places by memory given, picks the first.
FILL=$(create wake-on-fill "$W1")
M=$(create wake-on-m "$W0")
say "  $M on $(on "$M"), $FILL on $(on "$FILL")"

# ---------------------------------------------------------------- picked, then named
hibernate "$M"
ms=$(wake "$M")
PICKED=$(on "$M")
if [ "$(phase "$M")" = running ] && [ -n "$PICKED" ]; then
  record picked pass "with no worker named the cluster put it on $PICKED, in $ms ms"
else
  record picked fail "with no worker named: $(machine "$M")"
fi
OTHER=$W1
[ "$PICKED" != "$W1" ] || OTHER=$W0

hibernate "$M"
if ms=$(wake "$M" "$OTHER") && [ "$(on "$M")" = "$OTHER" ] && [ "$(phase "$M")" = running ]; then
  record named pass "named $OTHER, the cluster's pick being $PICKED: it is on $OTHER, running, in $ms ms"
else
  record named fail "named $OTHER, the cluster's pick being $PICKED: it is $(machine "$M")"
fi

# ---------------------------------------------------------------- refused
hibernate "$M"
vx node exclude "$OTHER" >> "$RES/vx.log" 2>&1
for _ in $(seq 30); do [[ "$(placement "$OTHER")" == exclud* ]] && break; sleep 1; done
say "  $OTHER placement: $(placement "$OTHER")"
refused excluded "$M" "$OTHER"
refused unknown "$M" worker-9
vx node include "$OTHER" >> "$RES/vx.log" 2>&1
for _ in $(seq 30); do [[ "$(placement "$OTHER")" == includ* ]] && break; sleep 1; done
say "  $OTHER placement: $(placement "$OTHER")"

if ms=$(wake "$M" "$OTHER") && [ "$(on "$M")" = "$OTHER" ]; then
  record again pass "included again, the wake on $OTHER put it there in $ms ms"
else
  record again fail "included again, the wake on $OTHER: $(machine "$M")"
fi

# ---------------------------------------------------------------- summary
{
  echo "## vx machine wake --on"
  echo
  echo "virtax $(jq -r '.release // "?"' "$RES/vx-version.json" 2>/dev/null) with proof/quiet/wake-on.patch; one run on nested virtual servers, so the times are this runner's only."
  echo
  echo "| Check | Result | Detail |"
  echo "|---|---|---|"
  awk -F'\t' '{ gsub(/\|/, "\\|", $3); printf "| %s | %s | %s |\n", $1, $2, $3 }' "$RES/results.tsv"
} > "$RES/summary.md"
cat "$RES/summary.md"
exit "$FAILED"
