#!/usr/bin/env bash
# Cross-distro install smoke for the logicpacks wheel (lpc). For each distro: build an image from Dockerfile.<distro>
# that installs the wheel the way that distro's quick start says (pipx / uv tool / pip --user), start one container
# (default --network none, to check the offline words), run `lpc --version`, `lpc --help`, `lpc doctor --json`,
# write <out>/<distro>.json, then remove that container and image. Ends with <out>/summary.json.
#
# Runs ONLY on our build host: the hosts named in LPC_SMOKE_HOSTS="h1 h2" (no default): nice 19, low CPU weight inside
# lpd-internal.slice, start only when the 1-min load < 30, pause our own container / stop our own build at 40.
# It creates and removes only names that start with lpc-smoke-<run id>; base images are removed only if this run
# pulled them. Never prunes, never touches other containers.
#
# usage: run_smoke.sh --wheel logicpacks-X-py3-none-any.whl [--out DIR] [--distros a,b,...] [--network none|bridge]
#                     [--keep-base] [--dry-run]
#   exit 0 = every distro passed, 1 = a distro failed, 2 = usage / wrong host / no docker, 3 = load never dropped
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
# the one lpc name-clash check (written by install/distros/meta.py from meta.json)
CLASH_CHECK="$HERE/../clash-check.sh"
ALL_DISTROS="ubuntu-24.04 ubuntu-24.04-cups ubuntu-22.04 debian-stable fedora archlinux alpine"
WHEEL=""; OUT=""; DISTROS="$ALL_DISTROS"; NETWORK=none; KEEP_BASE=0; DRY=0
LOAD_START=${LPC_SMOKE_LOAD_START:-30}; LOAD_PAUSE=${LPC_SMOKE_LOAD_PAUSE:-40}; MAX_WAIT=${LPC_SMOKE_MAX_WAIT:-3600}
STEP_TIMEOUT=${LPC_SMOKE_STEP_TIMEOUT:-90}

usage() { sed -n '2,15p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 2; }
log() { printf '[smoke %s] %s\n' "$(date -u +%H:%M:%S)" "$*" >&2; }

while [ $# -gt 0 ]; do
  case "$1" in
    --wheel) WHEEL=${2:?}; shift 2 ;;
    --out) OUT=${2:?}; shift 2 ;;
    --distros) DISTROS=$(printf '%s' "${2:?}" | tr ',' ' '); shift 2 ;;
    --network) NETWORK=${2:?}; shift 2 ;;
    --keep-base) KEEP_BASE=1; shift ;;
    --dry-run) DRY=1; shift ;;
    -h|--help) usage ;;
    *) echo "unknown option $1" >&2; usage ;;
  esac
done

[ -n "$WHEEL" ] || { echo "--wheel is required" >&2; exit 2; }
case "$NETWORK" in none|bridge) ;; *) echo "--network must be none or bridge" >&2; exit 2 ;; esac
WHEEL_NAME=$(basename "$WHEEL")
case "$WHEEL_NAME" in logicpacks-*-py3-none-any.whl) ;; *) echo "not a logicpacks wheel: $WHEEL_NAME" >&2; exit 2 ;; esac
WHEEL_VERSION=${WHEEL_NAME#logicpacks-}; WHEEL_VERSION=${WHEEL_VERSION%%-py3-none-any.whl}
for d in $DISTROS; do
  [ -f "$HERE/Dockerfile.$d" ] || { echo "no Dockerfile.$d (known: $ALL_DISTROS)" >&2; exit 2; }
done

RUN_ID=$(date -u +%Y%m%d%H%M%S)-$$
PREFIX="lpc-smoke-$RUN_ID"
[ -n "$OUT" ] || OUT="$PWD/lpc-smoke-results-$RUN_ID"

cname() { printf '%s-%s' "$PREFIX" "$1"; }            # container: lpc-smoke-<run>-<distro>
iname() { printf 'lpc-smoke-%s:%s' "$1" "$RUN_ID"; }  # image:     lpc-smoke-<distro>:<run>
base_of() { awk '/^FROM /{print $2; exit}' "$HERE/Dockerfile.$1"; }
method_of() { sed -n 's/.*LPC_SMOKE_METHOD=\([a-z-]*\).*/\1/p' "$HERE/Dockerfile.$1" | head -1; }
# another lpc the image installs on purpose (the CUPS printer tool): the clash step must see it and still find ours first
expect_other_of() { sed -n 's/.*LPC_SMOKE_EXPECT_OTHER=\([^ ]*\).*/\1/p' "$HERE/Dockerfile.$1" | head -1; }

if [ "$DRY" = 1 ]; then
  echo "run id:  $RUN_ID"
  echo "wheel:   $WHEEL_NAME (version $WHEEL_VERSION)"
  echo "network: $NETWORK"
  echo "out:     $OUT"
  for d in $DISTROS; do
    echo "distro $d: base $(base_of "$d"), method $(method_of "$d"), image $(iname "$d"), container $(cname "$d")"
  done
  exit 0
fi

# ---- guards: right host, docker, wheel file ----
[ "$(uname -s)" = Linux ] || { echo "run_smoke.sh runs only on the build host (Linux), not $(uname -s)" >&2; exit 2; }
HOST=$(hostname)
[ -n "${LPC_SMOKE_HOSTS:-}" ] || { echo "set LPC_SMOKE_HOSTS to the build host's name (hostname -s)" >&2; exit 2; }
ok_host=0; for h in $LPC_SMOKE_HOSTS; do [ "$h" = "$HOST" ] && ok_host=1; done
[ "$ok_host" = 1 ] || { echo "host $HOST is not an allowed smoke host ($LPC_SMOKE_HOSTS)" >&2; exit 2; }
command -v docker >/dev/null || { echo "docker not found" >&2; exit 2; }
command -v python3 >/dev/null || { echo "python3 not found (needed for the result JSON)" >&2; exit 2; }
[ -f "$WHEEL" ] || { echo "wheel not found: $WHEEL" >&2; exit 2; }
[ -f "$CLASH_CHECK" ] || { echo "clash check not found: $CLASH_CHECK" >&2; exit 2; }
WHEEL=$(cd "$(dirname "$WHEEL")" && pwd -P)/$WHEEL_NAME
mkdir -p "$OUT"
OUT=$(cd "$OUT" && pwd -P)
CGROUP=()
systemctl is-active -q lpd-internal.slice 2>/dev/null && CGROUP=(--cgroup-parent=lpd-internal.slice)
renice -n 19 $$ >/dev/null 2>&1 || true

# ---- what this run created; cleanup removes exactly these ----
MY_CONTAINERS=(); MY_IMAGES=(); MY_BASES=(); CTX=""
own_container() { case "$1" in "$PREFIX"-*) return 0 ;; *) return 1 ;; esac; }
own_image() { case "$1" in lpc-smoke-*:"$RUN_ID") return 0 ;; *) return 1 ;; esac; }
rm_container() {
  own_container "$1" || { log "refusing to remove container $1 (not ours)"; return 0; }
  docker rm -f "$1" >/dev/null 2>&1 || true
}
rm_image() {
  own_image "$1" || { log "refusing to remove image $1 (not ours)"; return 0; }
  docker rmi -f "$1" >/dev/null 2>&1 || true
}
rm_ctx() {
  [ -n "$CTX" ] || return 0
  case "$CTX" in /tmp/lpc-smoke-ctx.*) ;; *) log "refusing to remove $CTX"; return 0 ;; esac
  [ -d "$CTX" ] && rm -rf -- "$CTX"
  CTX=""
}
cleanup() {
  local c i b
  for c in "${MY_CONTAINERS[@]+"${MY_CONTAINERS[@]}"}"; do rm_container "$c"; done
  for i in "${MY_IMAGES[@]+"${MY_IMAGES[@]}"}"; do rm_image "$i"; done
  if [ "$KEEP_BASE" = 0 ]; then
    # only bases this run pulled; plain rmi fails (and keeps it) if anything else started using it meanwhile
    for b in "${MY_BASES[@]+"${MY_BASES[@]}"}"; do docker rmi "$b" >/dev/null 2>&1 || log "kept base $b (in use)"; done
  fi
  rm_ctx
}
trap cleanup EXIT
trap 'exit 130' INT TERM

# ---- load gate ----
load1() { cut -d' ' -f1 /proc/loadavg; }
at_least() { awk -v a="$1" -v b="$2" 'BEGIN{exit !(a+0 >= b+0)}'; }
wait_gate() {
  local waited=0
  while at_least "$(load1)" "$LOAD_START"; do
    [ "$waited" -ge "$MAX_WAIT" ] && { log "load stayed >= $LOAD_START for ${MAX_WAIT}s: giving up"; exit 3; }
    log "load $(load1) >= $LOAD_START: waiting"; sleep 20; waited=$((waited + 20))
  done
}
# pause our own container while the load is >= LOAD_PAUSE, until it is back under LOAD_START
calm_container() {
  if at_least "$(load1)" "$LOAD_PAUSE"; then
    log "load $(load1) >= $LOAD_PAUSE: pausing $1"; docker pause "$1" >/dev/null
    wait_gate
    docker unpause "$1" >/dev/null; log "resumed $1"
  fi
}
# build in the background; stop our own build client if the load reaches LOAD_PAUSE. returns 0 ok, 1 failed, 4 stopped
build_image() {
  local d=$1 img=$2 raw=$3 pid rc
  DOCKER_BUILDKIT=0 nice -n 19 docker build --force-rm --rm "${CGROUP[@]+"${CGROUP[@]}"}" --cpu-shares 128 \
    --memory 2g --build-arg WHEEL="$WHEEL_NAME" -t "$img" -f "$CTX/Dockerfile" "$CTX" >"$raw/build.log" 2>&1 &
  pid=$!
  while kill -0 "$pid" 2>/dev/null; do
    if at_least "$(load1)" "$LOAD_PAUSE"; then
      log "load $(load1) >= $LOAD_PAUSE: stopping our build of $d (pid $pid)"
      kill -TERM "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true
      return 4
    fi
    sleep 3
  done
  rc=0; wait "$pid" || rc=$?
  [ "$rc" = 0 ] && return 0 || return 1
}
run_step() {   # run_step <container> <raw dir> <name> <cmd...>
  local c=$1 raw=$2 name=$3 t0 t1 rc
  shift 3
  calm_container "$c"
  t0=$(date +%s.%N); rc=0
  docker exec "$c" timeout "$STEP_TIMEOUT" nice -n 19 "$@" >"$raw/$name.out" 2>"$raw/$name.err" || rc=$?
  t1=$(date +%s.%N)
  echo "$rc" >"$raw/$name.rc"
  awk -v a="$t0" -v b="$t1" 'BEGIN{printf "%.3f\n", b-a}' >"$raw/$name.secs"
  log "  $name rc=$rc ($(cat "$raw/$name.secs") s)"
}

log "run $RUN_ID: wheel $WHEEL_NAME, distros: $DISTROS, network $NETWORK, out $OUT"
RESULTS=()
for d in $DISTROS; do
  base=$(base_of "$d"); method=$(method_of "$d"); img=$(iname "$d"); c=$(cname "$d")
  raw="$OUT/raw/$d"; mkdir -p "$raw"
  log "== $d ($base, $method)"
  wait_gate
  if ! docker image inspect "$base" >/dev/null 2>&1; then
    log "pulling $base"
    MY_BASES+=("$base")
    nice -n 19 docker pull -q "$base" >"$raw/pull.log" 2>&1 || log "pull of $base failed (see raw/$d/pull.log)"
  fi
  CTX=$(mktemp -d /tmp/lpc-smoke-ctx.XXXXXX)
  cp "$HERE/Dockerfile.$d" "$CTX/Dockerfile"; cp "$WHEEL" "$CTX/$WHEEL_NAME"
  MY_IMAGES+=("$img")
  brc=0; build_image "$d" "$img" "$raw" || brc=$?
  if [ "$brc" = 4 ]; then
    wait_gate; log "retrying build of $d"; brc=0; build_image "$d" "$img" "$raw" || brc=$?
  fi
  rm_ctx
  echo "$brc" >"$raw/build.rc"
  log "  build rc=$brc"
  if [ "$brc" = 0 ]; then
    wait_gate
    MY_CONTAINERS+=("$c")
    docker run -d --name "$c" --label "lpc-smoke.run=$RUN_ID" --network "$NETWORK" "${CGROUP[@]+"${CGROUP[@]}"}" \
      --cpu-shares 128 --memory 1g --pids-limit 512 --security-opt no-new-privileges "$img" sleep 1800 >/dev/null
    run_step "$c" "$raw" version lpc --version
    run_step "$c" "$raw" help lpc --help
    run_step "$c" "$raw" doctor lpc doctor --json
    docker cp "$CLASH_CHECK" "$c:/tmp/lpc-clash-check.sh" >/dev/null
    run_step "$c" "$raw" clash sh /tmp/lpc-clash-check.sh --json
  fi
  python3 "$HERE/check_result.py" distro --raw "$raw" --distro "$d" --method "$method" --base "$base" \
    --wheel-version "$WHEEL_VERSION" --network "$NETWORK" --expect-other "$(expect_other_of "$d")" >"$OUT/$d.json" || true
  RESULTS+=("$OUT/$d.json")
  # this distro is done: its container and image go now, not at the end
  [ "$brc" = 0 ] && rm_container "$c"
  rm_image "$img"
  log "  result: $(python3 -c 'import json,sys;r=json.load(open(sys.argv[1]));print("PASS" if r["ok"] else "FAIL "+",".join(c["name"] for c in r["checks"] if not c["ok"]))' "$OUT/$d.json")"
done

src=0
python3 "$HERE/check_result.py" summary "${RESULTS[@]}" >"$OUT/summary.json" || src=$?
cat "$OUT/summary.json"
[ "$src" = 0 ] && exit 0 || exit 1
