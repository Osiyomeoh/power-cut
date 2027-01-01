#!/usr/bin/env bash
# Lays out a virtax release in DIR the way virtax-install, install-node.sh and install-vx.sh read one
# (DIR/releases/VERSION/...), so cluster.sh can serve it with RELEASE_DIR=DIR. Every file is the release's own,
# checked against its SHA256SUMS, except two: the control program inside the server bundle, and vx. Those are
# replaced by the ones built from the patched source (proof/quiet/wake-on.patch). SHA256SUMS is rewritten for the
# two bundles that change. DIR/mirror.json records each replaced file with its stock and new digests.
#
# usage: release-mirror.sh DIR CONTROL VX
#   CONTROL  the virtax-control program built from the patched source
#   VX       the vx program built from the patched source
set -euo pipefail

VERSION=${VIRTAX_VERSION:-0.1.30}
RELEASES=${RELEASES:-https://storage.googleapis.com/virtax-releases}
ARCH=x86_64

say() { echo "[$(date -u +%H:%M:%S)] $*"; }
die() { say "FAIL: $*"; exit 1; }

[ $# -eq 3 ] || die "usage: release-mirror.sh DIR CONTROL VX"
DIR=$1
CONTROL=$(realpath "$2")
VX=$(realpath "$3")
[ -x "$CONTROL" ] || die "$CONTROL is not a program"
[ -x "$VX" ] || die "$VX is not a program"

REL=$DIR/releases/$VERSION
STOCK=$DIR/stock
mkdir -p "$REL" "$STOCK"
cd "$REL"

say "virtax $VERSION from $RELEASES"
curl -fsSL --retry 3 -o SHA256SUMS "$RELEASES/releases/$VERSION/SHA256SUMS"
curl -fsSL --retry 3 -o manifest.json "$RELEASES/releases/$VERSION/manifest.json"
DEB=$(python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1]))["host_module_deb"])' manifest.json)
SERVER=virtax-server-linux-$ARCH.tar.gz
VXTAR=vx-linux-$ARCH.tar.gz
FILES=(manifest.json "virtax-install-linux-$ARCH" "$SERVER" "virtax-guest-$ARCH.tar.gz" "$VXTAR" "$DEB")
for f in "${FILES[@]:1}"; do
  say "downloading $f"
  curl -fsSL --retry 3 -o "$f" "$RELEASES/releases/$VERSION/$f"
done

# Every file the cluster reads, checked against the release's own sums: one line for each, or it stops.
: > "$STOCK/checked"
for f in "${FILES[@]}"; do
  line=$(awk -v f="$f" '$2 == f || $2 == ("*" f)' SHA256SUMS)
  [ "$(printf '%s\n' "$line" | grep -c .)" = 1 ] || die "SHA256SUMS has no single entry for $f"
  printf '%s\n' "$line" >> "$STOCK/checked"
done
sha256sum -c "$STOCK/checked"
cp SHA256SUMS "$STOCK/SHA256SUMS"
cp "$SERVER" "$VXTAR" "$STOCK/"

sum() { sha256sum "$1" | awk '{print $1}'; }
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

# The server bundle: the release's own, with bin/virtax-control replaced. Packed as release/build packs it.
mkdir "$WORK/server"
tar -C "$WORK/server" -xzf "$STOCK/$SERVER"
[ -f "$WORK/server/bin/virtax-control" ] || die "$SERVER has no bin/virtax-control"
CONTROL_STOCK=$(sum "$WORK/server/bin/virtax-control")
install -m 0755 "$CONTROL" "$WORK/server/bin/virtax-control"
tar -C "$WORK/server" -czf "$SERVER" .

# vx's bundle: the release's own licence files, with vx replaced.
mkdir "$WORK/cli"
tar -C "$WORK/cli" -xzf "$STOCK/$VXTAR"
[ -f "$WORK/cli/vx" ] || die "$VXTAR has no vx"
VX_STOCK=$(sum "$WORK/cli/vx")
install -m 0755 "$VX" "$WORK/cli/vx"
tar -C "$WORK/cli" -czf "$VXTAR" vx LICENSE LICENSES NOTICE

# SHA256SUMS with the two new bundles' lines; every other line is the release's.
SERVER_SUM=$(sum "$SERVER")
VXTAR_SUM=$(sum "$VXTAR")
awk -v s="$SERVER" -v ss="$SERVER_SUM" -v v="$VXTAR" -v vs="$VXTAR_SUM" '
  $2 == s || $2 == ("*" s) { print ss "  " s; next }
  $2 == v || $2 == ("*" v) { print vs "  " v; next }
  { print }' "$STOCK/SHA256SUMS" > SHA256SUMS
others() { awk -v s="$SERVER" -v v="$VXTAR" '{ f = $2; sub(/^\*/, "", f) } f != s && f != v' "$1"; }
diff <(others "$STOCK/SHA256SUMS") <(others SHA256SUMS) || die "SHA256SUMS differs from the release's beyond the two bundles"
sha256sum -c --ignore-missing SHA256SUMS

python3 -I - "$DIR/mirror.json" "$VERSION" "$RELEASES" \
  "$SERVER" "$(sum "$STOCK/$SERVER")" "$SERVER_SUM" "$CONTROL_STOCK" "$(sum "$CONTROL")" \
  "$VXTAR" "$(sum "$STOCK/$VXTAR")" "$VXTAR_SUM" "$VX_STOCK" "$(sum "$VX")" <<'PY'
import json, sys
(out, version, source, server, server_stock, server_new, control_stock, control_new,
 vxtar, vxtar_stock, vxtar_new, vx_stock, vx_new) = sys.argv[1:]
json.dump({
    "version": version,
    "from": source,
    "replaced": [
        {"file": server, "stock_sha256": server_stock, "sha256": server_new,
         "program": "bin/virtax-control", "program_stock_sha256": control_stock, "program_sha256": control_new},
        {"file": vxtar, "stock_sha256": vxtar_stock, "sha256": vxtar_new,
         "program": "vx", "program_stock_sha256": vx_stock, "program_sha256": vx_new},
    ],
    "unchanged": "every other file, as the release's SHA256SUMS has it",
}, open(out, "w"), indent=1)
PY
say "mirror ready in $DIR: virtax-control $CONTROL_STOCK -> $(sum "$CONTROL"), vx $VX_STOCK -> $(sum "$VX")"
