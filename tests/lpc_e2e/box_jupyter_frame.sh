#!/bin/bash
# Run tests/lpc_e2e/test_jupyter_frame.py on our build host with the real headless Chromium (never on the Mac).
# Usage: tests/lpc_e2e/box_jupyter_frame.sh [commit] [evidence-out.json]
# The exact commit (git archive, not the working tree) goes to /root/wf-jupyter-frame-<sha12> on the build host and runs in
# the Playwright image (Python + Chromium), in lpd-internal.slice at nice 19 / idle IO, 2 CPUs, 3 GB. It starts only when
# the 1-min load is under 30 and is paused (docker pause) while the load is over 40. LP_FRAME_REQUIRE_BROWSER=1: a missing
# browser is a failure there. It runs as the image user pwuser (jupyter_server refuses root without --allow-root). The run folder is removed at the end; the evidence JSON (token redacted) is copied back.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd -P)
WT=$(git -C "$HERE" rev-parse --show-toplevel)
C=$(git -C "$WT" rev-parse --verify "${1:-HEAD}^{commit}"); S=${C:0:12}
OUT=${2:-}
H=${LPC_BUILD_HOST:?set LPC_BUILD_HOST=user@host (the build host, reached over ssh)}
IMAGE=${LP_FRAME_IMAGE:-mcr.microsoft.com/playwright/python:v1.57.0-noble}
PWVER=${IMAGE##*:v}; PWVER=${PWVER%%-*}   # the image has the browsers; the matching Python package goes in /tmp/pw
R=/root/wf-jupyter-frame-$S
NAME=wf-jupyter-frame-$S
git -C "$WT" archive --format=tar "$C" lp/__init__.py lp/jupyterlocal.py lp/uvboot.py tests/lpc_e2e \
  | ssh "$H" "set -euo pipefail; rm -rf $R; mkdir -p $R/src $R/out; chmod 0777 $R/out; tar -x -C $R/src"
set +e
# The remote part goes in on stdin (bash -s): $VARS below are filled in here, \$vars on the build host.
ssh "$H" "bash -s" <<EOF
set -euo pipefail
l=\$(cut -d' ' -f1 /proc/loadavg); awk "BEGIN{exit !(\$l<30)}" || { echo "waiting for load < 30 (now \$l)"; while ! awk "BEGIN{exit !(\$(cut -d' ' -f1 /proc/loadavg)<30)}"; do sleep 20; done; }
docker image inspect $IMAGE >/dev/null 2>&1 || nice -n 19 docker pull -q $IMAGE >/dev/null
rm -f $R/out/.run-done
# load watcher: pauses the container over load 40, unpauses under 30. It stops when docker run has returned
# (flag file + kill), and at most after 3 h, so a docker run that fails before the first poll cannot leave it running.
( end=\$((\$(date +%s) + 10800))
  while [ ! -e $R/out/.run-done ] && [ \$(date +%s) -lt \$end ]; do
    sleep 15
    docker inspect $NAME >/dev/null 2>&1 || continue
    l=\$(cut -d' ' -f1 /proc/loadavg)
    if awk "BEGIN{exit !(\$l>40)}"; then docker pause $NAME >/dev/null 2>&1 && echo "\$(date +%T) load \$l: paused"
    elif awk "BEGIN{exit !(\$l<30)}"; then docker unpause $NAME >/dev/null 2>&1 || true; fi
  done ) </dev/null &
W=\$!
set +e
nice -n 19 ionice -c3 docker run --rm --name $NAME --cgroup-parent=lpd-internal.slice --cpus 2 --memory 3g --pids-limit 4096 \\
  --user pwuser --shm-size=1g --security-opt no-new-privileges -v $R/src:/src:ro -v $R/out:/out -w /src \\
  -e LP_FRAME_REQUIRE_BROWSER=1 -e LP_JUPYTER_REAL=1 -e LP_FRAME_EVIDENCE=/out/evidence.json -e HOME=/tmp/h -e PYTHONDONTWRITEBYTECODE=1 \\
  -e PYTHONPATH=/tmp/pw $IMAGE bash -ec 'mkdir -p /tmp/h; python3 -c "import playwright" 2>/dev/null || python3 -m pip install -q --disable-pip-version-check --target /tmp/pw playwright==$PWVER; python3 -c "import sys, playwright; print(sys.version.split()[0])"; set +e; python3 -m unittest tests.lpc_e2e.test_jupyter_frame -v >/out/test.log 2>&1; rc=\$?; cat /out/test.log; exit \$rc'
DRC=\$?
touch $R/out/.run-done; kill \$W 2>/dev/null || true; wait \$W 2>/dev/null || true
set -e
echo "docker run / unittest exit code: \$DRC"
[ \$DRC = 0 ]
# all 7 must run, none skipped: a plain "OK", not "OK (skipped=N)"
grep -qxE 'OK' $R/out/test.log
EOF
RC=$?
set -e
if [ -n "$OUT" ]; then scp -q "$H:$R/out/evidence.json" "$OUT" || true; fi
ssh "$H" "docker rm -f $NAME >/dev/null 2>&1 || true; rm -rf $R"
[ $RC = 0 ] && echo "build host jupyter frame e2e: GREEN ($S)" || echo "build host jupyter frame e2e: RED ($S)"
exit $RC
