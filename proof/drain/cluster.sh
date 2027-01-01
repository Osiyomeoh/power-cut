#!/usr/bin/env bash
# Brings up a virtax cluster of two workers (or WORKER_COUNT) on one Linux host with nested KVM, such as a
# GitHub runner.
#
# Layout, following https://docs.virtax.dev/setup/install/servers:
#   this host     control node ctl-0 at 10.10.0.1, and the NVMe over TCP target that serves the shared pool
#   worker-N      small virtual servers on this host (Ubuntu 26.04 cloud image), at 10.10.0.2N: .20, .21, ...
# No ingress node: the docs say a cluster needs one "only once machines are reached from outside the
# cluster's network", and this test never reaches them from outside.
#
# RELEASE_DIR, if set, is a release laid out as the release bucket has it (DIR/releases/VERSION/...), such as
# proof/quiet/release-mirror.sh makes. It is served at http://10.10.0.1:$MIRROR_PORT and named as the cluster's
# [release] url, so the nodes, virtax-install and vx all come from it. Unset, they come from the release bucket.
#
# BOOT_DELAY, in seconds (0 unless given), is waited by each worker's power-on.sh before its virtual server
# starts. It stands in for the firmware start of a physical server, which a virtual one skips; a caller can give
# power-on.sh its own BOOT_DELAY.
#
# DEAD_AFTER and LEFT_BEHIND, in seconds, are the cluster's dead_after (how long a silent node takes to be found
# dead; virtax takes 30 at least) and left_behind (how long a moved machine's outbound connections still leave
# through its old worker). Unset, they are left out of cluster.toml and virtax's defaults, 30 and 3600, hold.
#
# Writes $OUT/env.sh, which run.sh sources. Needs sudo, /dev/kvm with nested virtualization, about 14 GiB of
# memory and 4 processors for two workers. Run it only on a throwaway host such as a CI runner: it changes
# ~/.ssh, iptables and the kernel's NVMe target.
set -euo pipefail

VERSION=${VIRTAX_VERSION:-0.1.28}
OUT=${OUT:-$HOME/drain-test}
WORK=${WORK:-/mnt/drain-test}
WORKER_COUNT=${WORKER_COUNT:-2}
WORKER_MEMORY=${WORKER_MEMORY:-6G}
WORKER_CPUS=${WORKER_CPUS:-2}
BOOT_DELAY=${BOOT_DELAY:-0}
DEAD_AFTER=${DEAD_AFTER:-}
LEFT_BEHIND=${LEFT_BEHIND:-}
POOL_SIZE=${POOL_SIZE:-256G}
IMAGE_URL=${IMAGE_URL:-https://cloud-images.ubuntu.com/resolute/current/resolute-server-cloudimg-amd64.img}
RELEASES=https://storage.googleapis.com/virtax-releases
RELEASE_DIR=${RELEASE_DIR:-}
MIRROR_PORT=${MIRROR_PORT:-18480}

NET=10.10.0
HOST_IP=$NET.1
SUBSYSTEM=nqn.2026-12.dev.drain-test:pool

mkdir -p "$OUT"
LOG=$OUT/cluster.log
exec > >(tee -a "$LOG") 2>&1

stamp() { date -u +%H:%M:%S; }
say() { echo "[$(stamp)] $*"; }
die() { say "FAIL: $*"; exit 1; }
START=$(date +%s)

# One address, MAC and tap per worker, numbered in the last digit: so at most nine.
case "$WORKER_COUNT" in [1-9]) ;; *) die "WORKER_COUNT must be 1 to 9, not '$WORKER_COUNT'" ;; esac
case "$BOOT_DELAY" in ''|*[!0-9]*) die "BOOT_DELAY must be whole seconds, not '$BOOT_DELAY'" ;; esac
case "$DEAD_AFTER$LEFT_BEHIND" in *[!0-9]*) die "DEAD_AFTER and LEFT_BEHIND must be whole seconds" ;; esac
WORKERS=()
for ((i = 0; i < WORKER_COUNT; i++)); do WORKERS+=("worker-$i"); done

# ---------------------------------------------------------------- host checks
say "virtax $VERSION, $WORKER_COUNT workers of ${WORKER_CPUS} CPUs / $WORKER_MEMORY each, boot delay ${BOOT_DELAY} s"
say "host: $(nproc) CPUs, $(free -g | awk '/^Mem:/ {print $2}') GiB, kernel $(uname -r)"
case "$WORKER_MEMORY" in
  *[Gg]) worker_mib=$(( ${WORKER_MEMORY%[Gg]} * 1024 )) ;;
  *[Mm]) worker_mib=${WORKER_MEMORY%[Mm]} ;;
  *) die "WORKER_MEMORY must end in G or M, not '$WORKER_MEMORY'" ;;
esac
host_mib=$(free -m | awk '/^Mem:/ {print $2}')
(( worker_mib * WORKER_COUNT < host_mib )) ||
  die "$WORKER_COUNT workers of $WORKER_MEMORY need more than this host's $host_mib MiB"
[ -e /dev/kvm ] || die "no /dev/kvm on this host"
sudo chmod 666 /dev/kvm
nested=$(cat /sys/module/kvm_amd/parameters/nested 2>/dev/null || cat /sys/module/kvm_intel/parameters/nested 2>/dev/null || echo unknown)
say "nested virtualization: $nested"
case "$nested" in 1|Y|y) ;; *) die "nested virtualization is off, so the workers would get no /dev/kvm" ;; esac

if ! sudo mkdir -p "$WORK" 2>/dev/null; then WORK=$HOME/drain-work; mkdir -p "$WORK"; fi
sudo chown "$(id -u):$(id -g)" "$WORK"
say "work directory: $WORK ($(df -h --output=avail "$WORK" | tail -1 | tr -d ' ') free)"

# ---------------------------------------------------------------- packages
say "installing qemu, cloud-image-utils, jq, openssh-server"
sudo DEBIAN_FRONTEND=noninteractive apt-get update -qq
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq qemu-system-x86 qemu-utils cloud-image-utils jq \
  openssh-server iproute2 iptables uuid-runtime >/dev/null
if ! sudo modprobe nvmet-tcp 2>/dev/null; then
  say "nvmet-tcp missing, installing linux-modules-extra-$(uname -r)"
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "linux-modules-extra-$(uname -r)" >/dev/null
  sudo modprobe nvmet-tcp
fi

# ---------------------------------------------------------------- network: a bridge, a tap per worker, NAT out
say "network: br-drain $HOST_IP/24 with NAT"
UPLINK=$(ip -o -4 route show to default | awk '{print $5; exit}')
sudo ip link add br-drain type bridge 2>/dev/null || true
sudo ip addr replace "$HOST_IP/24" dev br-drain
sudo ip link set br-drain up
for i in "${!WORKERS[@]}"; do
  sudo ip tuntap add dev "tap-drain$i" mode tap user "$(id -un)" 2>/dev/null || true
  sudo ip link set "tap-drain$i" master br-drain
  sudo ip link set "tap-drain$i" up
done
sudo sysctl -qw net.ipv4.ip_forward=1
sudo iptables -t nat -C POSTROUTING -s "$NET.0/24" -o "$UPLINK" -j MASQUERADE 2>/dev/null ||
  sudo iptables -t nat -A POSTROUTING -s "$NET.0/24" -o "$UPLINK" -j MASQUERADE
# Docker on the runner sets FORWARD to DROP; let the bridge's traffic through.
sudo iptables -C FORWARD -i br-drain -j ACCEPT 2>/dev/null || sudo iptables -I FORWARD -i br-drain -j ACCEPT
sudo iptables -C FORWARD -o br-drain -j ACCEPT 2>/dev/null || sudo iptables -I FORWARD -o br-drain -j ACCEPT

# ---------------------------------------------------------------- the release: the bucket, or RELEASE_DIR served here
if [ -n "$RELEASE_DIR" ]; then
  [ -s "$RELEASE_DIR/releases/$VERSION/SHA256SUMS" ] || die "RELEASE_DIR $RELEASE_DIR has no releases/$VERSION/SHA256SUMS"
  RELEASE_URL=http://$HOST_IP:$MIRROR_PORT
  say "release: $RELEASE_DIR served at $RELEASE_URL"
  nohup python3 -m http.server "$MIRROR_PORT" --bind "$HOST_IP" --directory "$RELEASE_DIR" \
    > "$OUT/mirror.log" 2>&1 < /dev/null &
  echo $! > "$OUT/mirror.pid"
  for _ in $(seq 30); do curl -fsS -o /dev/null "$RELEASE_URL/releases/$VERSION/SHA256SUMS" && break; sleep 1; done
  curl -fsS -o /dev/null "$RELEASE_URL/releases/$VERSION/SHA256SUMS" || die "the release isn't served at $RELEASE_URL"
else
  RELEASE_URL=$RELEASES
fi

# ---------------------------------------------------------------- the pool: one NVMe over TCP namespace
# A sparse file, so it takes only the space that is written. The kernel's nvmet target serves it on the bridge.
say "pool: $POOL_SIZE namespace over NVMe/TCP at $HOST_IP:4420"
NGUID=$(uuidgen)
truncate -s "$POOL_SIZE" "$WORK/pool.img"
CFG=/sys/kernel/config/nvmet
sudo modprobe nvmet
sudo mkdir -p "$CFG/subsystems/$SUBSYSTEM/namespaces/1" "$CFG/ports/1"
echo 1 | sudo tee "$CFG/subsystems/$SUBSYSTEM/attr_allow_any_host" >/dev/null
echo "$WORK/pool.img" | sudo tee "$CFG/subsystems/$SUBSYSTEM/namespaces/1/device_path" >/dev/null
echo "$NGUID" | sudo tee "$CFG/subsystems/$SUBSYSTEM/namespaces/1/device_nguid" >/dev/null
echo 1 | sudo tee "$CFG/subsystems/$SUBSYSTEM/namespaces/1/enable" >/dev/null
echo "$HOST_IP" | sudo tee "$CFG/ports/1/addr_traddr" >/dev/null
echo tcp | sudo tee "$CFG/ports/1/addr_trtype" >/dev/null
echo 4420 | sudo tee "$CFG/ports/1/addr_trsvcid" >/dev/null
echo ipv4 | sudo tee "$CFG/ports/1/addr_adrfam" >/dev/null
[ -L "$CFG/ports/1/subsystems/$SUBSYSTEM" ] || sudo ln -s "$CFG/subsystems/$SUBSYSTEM" "$CFG/ports/1/subsystems/$SUBSYSTEM"
say "pool NGUID $NGUID"

# ---------------------------------------------------------------- SSH: one key for this host and both workers
# The default key path and ~/.ssh/known_hosts, so virtax-install finds both however it calls SSH.
mkdir -p ~/.ssh && chmod 700 ~/.ssh
KEY=$HOME/.ssh/id_ed25519
[ -f "$KEY" ] || ssh-keygen -q -t ed25519 -N '' -f "$KEY"
grep -qxF "$(cat "$KEY.pub")" ~/.ssh/authorized_keys 2>/dev/null || cat "$KEY.pub" >> ~/.ssh/authorized_keys
chmod 600 ~/.ssh/authorized_keys
cat > ~/.ssh/config <<EOF
Host $NET.*
  IdentityFile $KEY
  StrictHostKeyChecking accept-new
  ConnectTimeout 5
  ServerAliveInterval 5
EOF
chmod 600 ~/.ssh/config
sudo systemctl enable --now ssh >/dev/null 2>&1 || sudo systemctl start ssh.socket
ssh-keyscan -q -t ed25519 "$HOST_IP" >> ~/.ssh/known_hosts 2>/dev/null || true
ssh -o BatchMode=yes "$(id -un)@$HOST_IP" 'sudo -n true' || die "this host can't SSH to itself with sudo"

# ---------------------------------------------------------------- the workers
say "downloading the Ubuntu 26.04 cloud image"
[ -f "$WORK/base.img" ] || curl -fsSL --retry 3 -o "$WORK/base.img" "$IMAGE_URL"

for i in "${!WORKERS[@]}"; do
  name=${WORKERS[$i]}
  ip=$NET.2$i
  mac=52:54:00:d7:00:2$i
  dir=$WORK/$name
  mkdir -p "$dir"
  qemu-img create -q -f qcow2 -F qcow2 -b "$WORK/base.img" "$dir/disk.qcow2" 40G
  cat > "$dir/user-data" <<EOF
#cloud-config
hostname: $name
ssh_authorized_keys:
  - $(cat "$KEY.pub")
package_update: false
package_upgrade: false
EOF
  cat > "$dir/network-config" <<EOF
version: 2
ethernets:
  eth0:
    match:
      macaddress: "$mac"
    set-name: eth0
    addresses: [$ip/24]
    routes:
      - to: default
        via: $HOST_IP
    nameservers:
      addresses: [1.1.1.1, 8.8.8.8]
EOF
  cloud-localds --network-config="$dir/network-config" "$dir/seed.img" "$dir/user-data"
  # power-on.sh starts the worker, here and again after run.sh powers it off. Each boot gets its own serial log.
  # It waits BOOT_DELAY seconds first (this run's, unless its caller gives one): a physical server's firmware
  # start, which this virtual one would otherwise skip.
  cat > "$dir/power-on.sh" <<EOF
#!/usr/bin/env bash
set -euo pipefail
sleep "\${BOOT_DELAY:-$BOOT_DELAY}"
exec qemu-system-x86_64 -name "$name" -machine q35,accel=kvm -cpu host -smp "$WORKER_CPUS" -m "$WORKER_MEMORY" \\
  -drive "file=$dir/disk.qcow2,if=virtio,cache=unsafe" -drive "file=$dir/seed.img,if=virtio,format=raw" \\
  -netdev "tap,id=n0,ifname=tap-drain$i,script=no,downscript=no" -device "virtio-net-pci,netdev=n0,mac=$mac" \\
  -display none -serial "file:$OUT/$name-serial-\$(date +%s).log" -daemonize -pidfile "$dir/qemu.pid"
EOF
  BOOT_DELAY=0 bash "$dir/power-on.sh"
  say "$name started at $ip (pid $(cat "$dir/qemu.pid"))"
done

for i in "${!WORKERS[@]}"; do
  ip=$NET.2$i
  for _ in $(seq 120); do ssh -o BatchMode=yes "ubuntu@$ip" true 2>/dev/null && break; sleep 2; done
  ssh-keyscan -q -t ed25519 "$ip" >> ~/.ssh/known_hosts 2>/dev/null || true
  ssh -o BatchMode=yes "ubuntu@$ip" 'cloud-init status --wait >/dev/null; test -e /dev/kvm' ||
    die "${WORKERS[$i]} has no /dev/kvm"
  say "${WORKERS[$i]} up: kernel $(ssh "ubuntu@$ip" uname -r), $(ssh "ubuntu@$ip" nproc) CPUs, /dev/kvm present"
done
say "workers up after $(( $(date +%s) - START )) s"

# ---------------------------------------------------------------- cluster.toml (fields from setup/install/servers)
CLUSTER=$OUT/cluster
mkdir -p "$CLUSTER"
cat > "$CLUSTER/cluster.toml" <<EOF
[cluster]
name_servers = ["1.1.1.1", "8.8.8.8"]
$([ -z "$DEAD_AFTER" ] || echo "dead_after = $DEAD_AFTER")
$([ -z "$LEFT_BEHIND" ] || echo "left_behind = $LEFT_BEHIND")

[cluster.worker]
outside = "eth0"

[cluster.worker.storage.target]
paths = ["$HOST_IP:4420"]
subsystem = "$SUBSYSTEM"

[cluster.worker.storage.pools.pool]
nguid = "$NGUID"

[release]
version = "$VERSION"
$([ -z "$RELEASE_DIR" ] || echo "url = \"$RELEASE_URL\"")

[[control]]
name = "ctl-0"
ssh = "$(id -un)@$HOST_IP"
at = "$HOST_IP"
EOF
for i in "${!WORKERS[@]}"; do
  cat >> "$CLUSTER/cluster.toml" <<EOF

[[worker]]
name = "${WORKERS[$i]}"
ssh = "ubuntu@$NET.2$i"
at = "$NET.2$i"

[worker.storage.target]
host_nqn = "nqn.2026-12.dev.drain-test:${WORKERS[$i]}"
host_id = "$(uuidgen)"
EOF
done
cat "$CLUSTER/cluster.toml"

# ---------------------------------------------------------------- install, checked against the release's SHA256SUMS
cd "$CLUSTER"
say "downloading virtax-install $VERSION from $RELEASE_URL"
curl -fsSLO --retry 3 "$RELEASE_URL/releases/$VERSION/virtax-install-linux-x86_64"
curl -fsSLO --retry 3 "$RELEASE_URL/releases/$VERSION/SHA256SUMS"
grep ' virtax-install-linux-x86_64$' SHA256SUMS | sha256sum -c -
chmod +x virtax-install-linux-x86_64 && mv virtax-install-linux-x86_64 virtax-install

say "dry run"
./virtax-install up cluster.toml --dry-run
UP=$(date +%s)
say "up"
./virtax-install up cluster.toml
say "virtax up in $(( $(date +%s) - UP )) s"

curl -fsSL --retry 3 "$RELEASES/install-vx.sh" | VIRTAX_BASE_URL=$RELEASE_URL VIRTAX_VERSION=$VERSION sh
cat > "$OUT/env.sh" <<EOF
export PATH="\$HOME/.local/bin:\$PATH"
export VIRTAX_API=$HOST_IP
export VIRTAX_API_KEY="\$(cat $CLUSTER/.virtax-state/api-key)"
export DRAIN_NET=$NET
export DRAIN_WORK=$WORK
export DRAIN_WORKERS="${WORKERS[*]}"
EOF
# shellcheck source=/dev/null
. "$OUT/env.sh"
vx version || true
vx node list
for n in "${WORKERS[@]}"; do
  for _ in $(seq 60); do
    vx node list --json | jq -e --arg n "$n" '[.. | objects | select(.name? == $n and .health? == "alive")] | length > 0' >/dev/null && break
    sleep 2
  done
done
vx node list --json > "$OUT/nodes.json"
say "cluster ready after $(( $(date +%s) - START )) s"
