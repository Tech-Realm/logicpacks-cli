#!/usr/bin/env bash
# Pack the lpc snap and the Chocolatey package in containers, then check what was packed.
# Runs on a Linux docker host (amd64). Helpers never publish: this only writes files into <out-dir>.
#
#   install/distros/pack-in-containers.sh <repo-tree> <out-dir> [all|snap|choco]
#
# snap   ubuntu:24.04 + snapcraft 8.x and the core24 base, both pinned snap revisions fetched from the Snap Store and
#        checked against their SHA3-384 (no snapd daemon, no LXD): `snapcraft pack --destructive-mode`, which is a
#        clean core24 build because the container is a fresh Ubuntu 24.04. Then the packed .snap is unpacked to
#        /snap/lpc/current next to core24 (what snapd does for a classic snap) and every app in meta/snap.yaml runs
#        the way snap-exec starts it, in ubuntu:24.04 with no host Python, debian:12 and fedora:41.
# choco  chocolatey/choco (Linux, mono): `choco pack lpc.nuspec`. Then tests/test_distro_snap_choco.py runs in a
#        PowerShell container against the packed files (LPC_TEST_CHOCO_NUPKG, LPC_TEST_SNAP_ROOT): the nupkg's own
#        install / uninstall scripts run with Chocolatey's helpers stubbed, for the uv and the pip path.
#
# Output: lpc_<v>_<arch>.snap, lpc.<v>.nupkg, SHA256SUMS, logs/*.log.
# Host limits (env): PACK_CPUS (2), PACK_MEMORY (3g), PACK_CGROUP_PARENT (unset), PACK_CACHE (~/.cache/lpc-pack),
# PACK_LOAD_START (30: wait until the 1-min load is below it), PACK_LOAD_PAUSE (40: docker pause our containers above
# it, unpause below PACK_LOAD_START). Containers are named <PACK_NAME>-<step> so only ours are paused or removed.
set -euo pipefail

usage() { sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//'; }
[ $# -ge 2 ] || { usage >&2; exit 2; }
WHAT=${3:-all}
case "$WHAT" in all|snap|choco) ;; *) echo "pack-in-containers: unknown target '$WHAT' (all|snap|choco)" >&2; exit 2 ;; esac
[ "$(uname -s)" = Linux ] || { echo "pack-in-containers: run this on a Linux docker host (no docker builds on the Mac)" >&2; exit 2; }
command -v docker >/dev/null || { echo "pack-in-containers: docker not found" >&2; exit 2; }
SRC=$(cd "$1" && pwd -P)
[ -f "$SRC/pyproject.toml" ] && [ -f "$SRC/snap/snapcraft.yaml" ] || { echo "pack-in-containers: $SRC is not the repo tree" >&2; exit 2; }
mkdir -p "$2"; OUT=$(cd "$2" && pwd -P)
[ "$OUT" != "$SRC" ] || { echo "pack-in-containers: out-dir must not be the repo tree" >&2; exit 2; }
mkdir -p "$OUT/logs"
CACHE=${PACK_CACHE:-$HOME/.cache/lpc-pack}; mkdir -p "$CACHE"; CACHE=$(cd "$CACHE" && pwd -P)
NAME=${PACK_NAME:-lpc-pack-$$}
VERSION=$(sed -n 's/^__version__ *= *"\([^"]*\)".*/\1/p' "$SRC/lp/__init__.py")
[ -n "$VERSION" ] || { echo "pack-in-containers: no __version__ in lp/__init__.py" >&2; exit 2; }
case "$(uname -m)" in x86_64) ARCH=amd64 ;; aarch64) ARCH=arm64 ;; *) echo "pack-in-containers: unsupported arch $(uname -m)" >&2; exit 2 ;; esac
[ "$ARCH" = amd64 ] || { echo "pack-in-containers: the pinned snap revisions below are amd64 ones; pin arm64 revisions first" >&2; exit 2; }

# Pinned tools. Bump together, with the SHA3-384 the Snap Store lists (v2/snaps/info/<name>, download.sha3-384).
SNAPCRAFT_ID=vMTKRaLjnOJQetI78HjntT37VuoyssFE SNAPCRAFT_REV=17614 SNAPCRAFT_VER=8.14.5
SNAPCRAFT_SHA3=b3eeba0b6ff06d5cde3fd35d43c4b2f2ac7494bf634925336a4a3bc7b8aae358f9b8fa97c9f4f204caed33a4f8bdcb25
CORE24_ID=dwTAh7MZZ01zyriOZErqd1JynQLiOGvM CORE24_REV=2322
CORE24_SHA3=a0e81494d21b83fc44c4f3f5227fe9e2529164ab7acda97349480140a41a8a8f60ac277bde383ac7471a79a490facb8d
IMG_UBUNTU=ubuntu:24.04
IMG_CHOCO=chocolatey/choco:v2.8.0-linux
IMG_PWSH=mcr.microsoft.com/powershell:lts-ubuntu-22.04
IMGS_RUN=(debian:12 fedora:41)   # classic snaps run on the host distro: check more than Ubuntu

LOAD_START=${PACK_LOAD_START:-30}; LOAD_PAUSE=${PACK_LOAD_PAUSE:-40}
load1() { cut -d' ' -f1 /proc/loadavg; }
below() { awk -v a="$1" -v b="$2" 'BEGIN{exit !(a<b)}'; }
wait_load() {
  local l; l=$(load1)
  below "$l" "$LOAD_START" && return 0
  echo "waiting for the 1-min load < $LOAD_START (now $l)"
  while ! below "$(load1)" "$LOAD_START"; do sleep 20; done
}

DOCKER=(docker run --rm --cpus "${PACK_CPUS:-2}" --memory "${PACK_MEMORY:-3g}" --pids-limit 4096
        --security-opt no-new-privileges -e DEBIAN_FRONTEND=noninteractive -e LANG=C.UTF-8 -e LC_ALL=C.UTF-8)
[ -z "${PACK_CGROUP_PARENT:-}" ] || DOCKER+=(--cgroup-parent "$PACK_CGROUP_PARENT")
NICE=(nice -n 19); ! command -v ionice >/dev/null || NICE+=(ionice -c3)

WATCH=
cleanup() {
  [ -z "$WATCH" ] || kill "$WATCH" 2>/dev/null || true
  local c
  for c in $(docker ps -aq --filter "name=${NAME}-" 2>/dev/null); do docker rm -f "$c" >/dev/null 2>&1 || true; done
}
trap cleanup EXIT
trap 'exit 130' INT TERM
( while sleep 15; do
    l=$(load1)
    for c in $(docker ps -q --filter "name=${NAME}-"); do
      if below "$LOAD_PAUSE" "$l"; then docker pause "$c" >/dev/null 2>&1 && echo "$(date +%T) load $l: paused $c" || true
      elif below "$l" "$LOAD_START"; then docker unpause "$c" >/dev/null 2>&1 && echo "$(date +%T) load $l: resumed $c" || true; fi
    done
  done ) &
WATCH=$!

run() {  # run <step> <image> <docker args...> -- <bash script>
  local step=$1 img=$2; shift 2
  local args=(); while [ "$1" != -- ]; do args+=("$1"); shift; done; shift
  docker image inspect "$img" >/dev/null 2>&1 || "${NICE[@]}" docker pull -q "$img" >/dev/null
  wait_load
  echo "== $step ($img)"
  if ! "${NICE[@]}" "${DOCKER[@]}" --name "$NAME-$step" "${args[@]}" "$img" bash -ec "$1" >"$OUT/logs/$step.log" 2>&1; then
    tail -40 "$OUT/logs/$step.log"; echo "pack-in-containers: step $step FAILED (log: $OUT/logs/$step.log)" >&2; exit 1
  fi
  tail -5 "$OUT/logs/$step.log"
}

SNAPFILE=lpc_${VERSION}_${ARCH}.snap
NUPKG=lpc.${VERSION}.nupkg
OWNER="$(id -u):$(id -g)"
SNAPROOT="$OUT/snaproot"   # the unpacked snap + core24 (/snap), mounted read-only into the run checks

# fetch <id> <rev> <sha3> <file> (inside a container that has curl + openssl; /cache is $CACHE)
FETCH='fetch() { f=/cache/$4; if [ ! -f "$f" ]; then curl -fsSL --retry 3 -o "$f.part" "https://api.snapcraft.io/api/v1/snaps/download/$1_$2.snap"; mv "$f.part" "$f"; fi
  got=$(openssl dgst -sha3-384 -r "$f" | cut -d" " -f1)
  [ "$got" = "$3" ] || { rm -f "$f"; echo "SHA3-384 mismatch for $4 (got $got)"; exit 1; }; echo "ok $4"; }'
APT='apt-get update -qq >/dev/null && apt-get install -y -qq --no-install-recommends'

# snap-exec's way to start an app of a classic snap: SNAP* env, command words with $SNAP expanded, user's PATH kept.
# Prints "<app> <command>" per app from meta/snap.yaml (flat two-level apps: map, as snapcraft writes it).
APPS='apps() { awk "/^apps:/{a=1;next} a&&/^[^ ]/{a=0} a&&/^  [a-z0-9-]+:\$/{n=\$1; sub(\":\",\"\",n)} a&&/^    command:/{sub(/^    command: */,\"\"); print n, \$0}" /snap/lpc/current/meta/snap.yaml; }
runapp() { app=$1; shift; cmd=$(apps | awk -v a="$app" "\$1==a{\$1=\"\"; sub(/^ /,\"\"); print}"); [ -n "$cmd" ] || { echo "no app $app"; exit 1; }
  ( export SNAP=/snap/lpc/current SNAP_NAME=lpc SNAP_INSTANCE_NAME=lpc SNAP_REVISION=x1 SNAP_ARCH='"$ARCH"' HOME=/tmp/home
    mkdir -p "$HOME"; set -f; w=$(eval echo $cmd); set +f; set -- $w "$@"; cd /tmp; exec "$SNAP/$1" "${@:2}" ); }
check_apps() {
  v=$(runapp lpc --version); echo "lpc --version: $v"; case "$v" in *'"$VERSION"'*) ;; *) echo "lpc --version does not say '"$VERSION"'"; exit 1 ;; esac
  v=$(runapp logicpacks --version); echo "logicpacks --version: $v"; case "$v" in *'"$VERSION"'*) ;; *) echo "logicpacks --version wrong"; exit 1 ;; esac
  runapp lpc agent-help --json > /tmp/ah.json; head -c 40 /tmp/ah.json | grep -q "\"ok\": *true" || { head -c 300 /tmp/ah.json; echo "agent-help --json is not ok"; exit 1; }
  echo "lpc agent-help --json: ok ($(wc -c < /tmp/ah.json) bytes)"
  runapp lpc --help > /tmp/help.txt 2>&1; grep -q "lpc" /tmp/help.txt || { cat /tmp/help.txt; exit 1; }; echo "lpc --help: ok"; }'

pack_snap() {
  run snap-pack "$IMG_UBUNTU" -v "$SRC:/src:ro" -v "$OUT:/out" -v "$CACHE:/cache" -- "
    $APT ca-certificates curl openssl squashfs-tools snapd >/dev/null 2>&1
    $FETCH
    fetch $SNAPCRAFT_ID $SNAPCRAFT_REV $SNAPCRAFT_SHA3 snapcraft_$SNAPCRAFT_REV.snap
    fetch $CORE24_ID $CORE24_REV $CORE24_SHA3 core24_$CORE24_REV.snap
    mkdir -p /snap/snapcraft /snap/core24
    unsquashfs -q -d /snap/snapcraft/current /cache/snapcraft_$SNAPCRAFT_REV.snap >/dev/null
    unsquashfs -q -d /snap/core24/current /cache/core24_$CORE24_REV.snap >/dev/null
    export SNAP=/snap/snapcraft/current SNAP_NAME=snapcraft SNAP_VERSION=$SNAPCRAFT_VER SNAP_ARCH=$ARCH SNAPCRAFT_BUILD_ENVIRONMENT=host
    mkdir /project; tar -C /src --exclude=./parts --exclude=./stage --exclude=./prime --exclude='./*.snap' -cf - . | tar -C /project -xf -
    cd /project; \$SNAP/bin/snapcraft --version
    rm -f /out/$SNAPFILE
    \$SNAP/bin/snapcraft pack --destructive-mode --verbosity=brief -o /out/$SNAPFILE || { tail -60 /root/.local/state/snapcraft/log/*.log; exit 1; }
    test -s /out/$SNAPFILE; chown $OWNER /out/$SNAPFILE; ls -la /out/$SNAPFILE"
  rm -rf "$SNAPROOT"; mkdir -p "$SNAPROOT"
  run snap-run-ubuntu "$IMG_UBUNTU" -v "$OUT:/out" -v "$CACHE:/cache:ro" -- "
    $APT squashfs-tools >/dev/null 2>&1
    mkdir -p /snap/lpc /snap/core24
    unsquashfs -q -d /snap/lpc/current /out/$SNAPFILE >/dev/null
    unsquashfs -q -d /snap/core24/current /cache/core24_$CORE24_REV.snap >/dev/null
    grep -q '^confinement: classic' /snap/lpc/current/meta/snap.yaml; grep -q '^base: core24' /snap/lpc/current/meta/snap.yaml
    grep -q '^version: $VERSION\$' /snap/lpc/current/meta/snap.yaml || { echo 'snap.yaml version is not $VERSION'; exit 1; }
    if command -v python3 >/dev/null; then echo 'this check needs an image with no host python3'; exit 1; fi
    $APPS
    apps; check_apps
    cp -a /snap/. /out/snaproot/; chown -R $OWNER /out/snaproot"
  local img
  for img in "${IMGS_RUN[@]}"; do
    run "snap-run-${img%%:*}" "$img" -v "$SNAPROOT:/snap:ro" -- "
      $APPS
      check_apps"
  done
}

pack_choco() {
  run choco-pack "$IMG_CHOCO" -v "$SRC:/src:ro" -v "$OUT:/out" -- "
    cp -r /src/install/distros/chocolatey /tmp/c; cd /tmp/c
    choco --version
    rm -f /out/$NUPKG
    choco pack lpc.nuspec --outputdirectory /out
    test -s /out/$NUPKG || { ls -la /out; echo 'no $NUPKG (is the nuspec version $VERSION?)'; exit 1; }
    chown $OWNER /out/$NUPKG"
  local snapenv=()
  [ ! -d "$SNAPROOT/lpc/current" ] || snapenv=(-v "$SNAPROOT:/snaproot:ro" -e LPC_TEST_SNAP_ROOT=/snaproot/lpc/current)
  run choco-test "$IMG_PWSH" -v "$SRC:/src:ro" -v "$OUT:/out:ro" -e LPC_TEST_CHOCO_NUPKG=/out/$NUPKG -e LPC_TEST_REQUIRE_PACKED=1 \
      "${snapenv[@]}" -- "
    $APT python3 >/dev/null 2>&1
    pwsh -NoProfile -Command '\$PSVersionTable.PSVersion.ToString()'
    cp -a /src /w; cd /w
    python3 -m unittest -v tests.test_distro_snap_choco 2>&1 | tee /tmp/t.log
    grep -q '^OK' /tmp/t.log"
}

echo "lpc $VERSION: packing $WHAT in containers ($ARCH), out $OUT"
case "$WHAT" in
  all) pack_snap; pack_choco ;;
  snap) pack_snap ;;
  choco) pack_choco ;;
esac
rm -rf "$SNAPROOT"
( cd "$OUT" && { [ ! -f "$SNAPFILE" ] || sha256sum "$SNAPFILE"; [ ! -f "$NUPKG" ] || sha256sum "$NUPKG"; } > SHA256SUMS )
echo "== packed"; cat "$OUT/SHA256SUMS"
