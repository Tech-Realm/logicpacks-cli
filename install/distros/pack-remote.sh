#!/usr/bin/env bash
# Run pack-in-containers.sh for one exact commit on a Linux docker build host over ssh, then copy the packed files back.
#
#   PACK_HOST=root@<build-host> install/distros/pack-remote.sh [commit (HEAD)] [local-out-dir (dist/distros)] [all|snap|choco]
#
# The commit is sent with `git archive` (never the working tree) to $PACK_REMOTE_DIR/<sha12> on the host. One pack at a
# time per host (flock on $PACK_LOCK). On the host it runs under nice 19 / idle IO, waits for the load gate and pauses its
# own containers when the load climbs (PACK_LOAD_START / PACK_LOAD_PAUSE, see pack-in-containers.sh). PACK_CGROUP_PARENT
# is passed through. The copies are checked against the host's SHA256SUMS; the host dir is removed afterwards
# (PACK_KEEP_REMOTE=1 keeps it). Helpers never publish: upload the files by hand in the release step.
set -euo pipefail
HOST=${PACK_HOST:?set PACK_HOST=user@build-host (a Linux amd64 docker host)}
WHAT=${3:-all}
case "$WHAT" in all|snap|choco) ;; *) echo "pack-remote: unknown target '$WHAT' (all|snap|choco)" >&2; exit 2 ;; esac
HERE=$(cd "$(dirname "$0")" && pwd -P)
REPO=$(git -C "$HERE" rev-parse --show-toplevel)
C=$(git -C "$REPO" rev-parse --verify "${1:-HEAD}^{commit}"); S=${C:0:12}
LOCAL=${2:-$REPO/dist/distros}
BASE=${PACK_REMOTE_DIR:-/var/lib/lpc-pack}; R=$BASE/$S
case "$BASE" in /?*/*) ;; *) echo "pack-remote: PACK_REMOTE_DIR must be an absolute path two levels deep or more" >&2; exit 2 ;; esac
LOCK=${PACK_LOCK:-/run/lpc-pack.lock}
q() { printf '%q' "$1"; }
ENVS="PACK_NAME=$(q "lpc-pack-$S") PACK_CACHE=$(q "$BASE/cache")"
for v in PACK_CPUS PACK_MEMORY PACK_CGROUP_PARENT PACK_LOAD_START PACK_LOAD_PAUSE; do
  [ -z "${!v:-}" ] || ENVS="$ENVS $v=$(q "${!v}")"
done

echo "pack-remote: $C ($WHAT) on $HOST:$R"
# the trap comes before the upload, so a half-done upload does not leave $R on the build host
cleanup_remote() {
  [ "${PACK_KEEP_REMOTE:-0}" = 1 ] || ssh "$HOST" "rm -rf $(q "$R")" || echo "pack-remote: could not remove $HOST:$R" >&2
}
trap cleanup_remote EXIT
git -C "$REPO" archive --format=tar "$C" | ssh "$HOST" "set -euo pipefail; mkdir -p $(q "$BASE"); rm -rf $(q "$R"); mkdir -p $(q "$R/src"); tar -x -C $(q "$R/src")"
ssh "$HOST" "set -euo pipefail; exec 9>$(q "$LOCK"); flock -w 1800 9 || { echo 'pack-remote: another pack runs on this host'; exit 1; }
  $ENVS nice -n 19 bash $(q "$R/src/install/distros/pack-in-containers.sh") $(q "$R/src") $(q "$R/out") $(q "$WHAT")"
mkdir -p "$LOCAL/logs"
V=$(sed -n 's/^__version__ *= *"\([^"]*\)".*/\1/p' <(git -C "$REPO" show "$C:lp/__init__.py"))
files=$(ssh "$HOST" "cd $(q "$R/out") && cut -d' ' -f3- SHA256SUMS")
[ -n "$files" ] || { echo "pack-remote: nothing was packed" >&2; exit 1; }
for f in $files SHA256SUMS; do scp -q "$HOST:$R/out/$f" "$LOCAL/$f"; done
scp -q "$HOST:$R/out/logs/*.log" "$LOCAL/logs/"
( cd "$LOCAL" && if command -v sha256sum >/dev/null; then sha256sum -c SHA256SUMS; else shasum -a 256 -c SHA256SUMS; fi )
echo "pack-remote: lpc $V from $S in $LOCAL"
