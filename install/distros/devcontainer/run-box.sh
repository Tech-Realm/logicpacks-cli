#!/usr/bin/env bash
# run-box.sh [git ref, default HEAD]: run the lpc Dev Container Feature container tests on a docker build host over ssh
# (LPC_BUILD_HOST=user@host).
# Sends `git archive <ref>` (tracked files only) to /root/lpc-devc-<ts> on that host, waits for the 1-min load < 30, runs
# tests.test_distro_devcontainer (ContainerTest with LPC_DEVC_DOCKER=1, plus the JSON/script checks) under nice 19,
# then removes that folder. The test itself names everything lpc-devc-<run>-* and removes only those.
# Exit = the unittest rc (2 = usage / no ssh).
set -euo pipefail
REF=${1:-HEAD}
HOST=${LPC_BUILD_HOST:-}
[ -n "$HOST" ] || { echo "set LPC_BUILD_HOST=user@host (the docker build machine reached over ssh)" >&2; exit 2; }
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
TOP=$(git -C "$HERE" rev-parse --show-toplevel) || exit 2
TS=$(date -u +%Y%m%d%H%M%S)-$$
DIR=/root/lpc-devc-$TS
SHA=$(git -C "$TOP" rev-parse --verify "$REF^{commit}") || { echo "bad ref $REF" >&2; exit 2; }
echo "run-box: $REF = ${SHA:0:10} -> $HOST:$DIR" >&2
ssh -o ConnectTimeout=15 "$HOST" "mkdir $DIR" || exit 2
cleanup() { ssh -o ConnectTimeout=15 "$HOST" "case $DIR in /root/lpc-devc-*) rm -rf -- $DIR;; esac" || true; }
trap cleanup EXIT
git -C "$TOP" archive "$SHA" | ssh "$HOST" "tar -C $DIR -xf -"
set +e
# shellcheck disable=SC2087  # DIR expands here on purpose; the rest is escaped
ssh "$HOST" "bash -s" <<EOF
set -u
for i in \$(seq 1 90); do
  l=\$(cut -d' ' -f1 /proc/loadavg); [ "\${l%.*}" -lt 30 ] && break; echo "load \$l, waiting" >&2; sleep 20
done
cd $DIR && LPC_DEVC_DOCKER=1 nice -n 19 python3 -m unittest -v tests.test_distro_devcontainer.FeatureJsonTest \
  tests.test_distro_devcontainer.InstallScriptTest tests.test_distro_devcontainer.ContainerTest
EOF
RC=$?
echo "run-box: rc=$RC" >&2
exit $RC
