#!/usr/bin/env bash
# Distro build + install matrix for lpc (the logicpacks package). Runs on a Linux docker build host, never on a laptop.
# Nothing here publishes anything: it builds and installs packages inside throwaway containers and writes results.
#
#   run_matrix.sh --src TREE --dist DIR --out DIR [--steps deb,arch,nix] [--keep-base]
#
#   TREE  the repo tree (git archive of one commit; read-only in the containers)
#   DIST  logicpacks-<v>-py3-none-any.whl, logicpacks-<v>.tar.gz and logicpacks_<v>_all.deb built from TREE
#         (the wheel and sdist by `uv build`, the deb by install/distros/deb/build_deb.py; all pure Python, built anywhere)
#   OUT   matrix.jsonl (one JSON row per distro: distro, artifact, install, version, uninstall, clash, ok, note),
#         logs/<step>.log. install/distros/matrix/table.py turns matrix.jsonl into the Markdown table.
#
# Steps (each in fresh containers, network on: apt/pacman/nix fetch the distro's own dependencies):
#   deb   the .deb on debian:13, ubuntu:24.04, ubuntu:24.04 + cups-bsd (apt install, lpc --version as root and as a
#         login user, clash-check, remove + purge); debian:12 and ubuntu:22.04 must refuse it (python3-cryptography < 41)
#   arch  makepkg of both AUR PKGBUILDs as committed (sources from PyPI, sha256 checked; .SRCINFO == makepkg
#         --printsrcinfo), and logicpacks from this tree's sdist; pacman -U, lpc --version, clash-check with cups, pacman -R
#   nix   nix build of install/distros/nix, result/bin/lpc --version, nix profile install / remove
# rpm, snap, choco and the smoke matrix have their own drivers (rpm/build_rpm.sh t430, pack-in-containers.sh,
# smoke/run_smoke.sh); docs/release/DISTRO-BUILDS-*.md lists the commands.
#
# Host rules: nice 19 / idle IO, 2 CPUs, 3 GB per container, lpd-internal.slice when it exists, start each container only
# when the 1-min load < 30 (MATRIX_LOAD_START), docker pause ours at 40 (MATRIX_LOAD_PAUSE). Containers are named
# wf-drt-<run>-<step>; only those are paused or removed, and base images only if this run pulled them.
# Exit: 0 every row ok, 1 a row failed, 2 usage / wrong host, 3 the load never dropped.
set -euo pipefail

usage() { sed -n '2,24p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }
SRC=""; DIST=""; OUT=""; STEPS="deb,arch,nix"; KEEP_BASE=0
while [ $# -gt 0 ]; do
  case "$1" in
    --src) SRC=${2:?}; shift 2 ;;
    --dist) DIST=${2:?}; shift 2 ;;
    --out) OUT=${2:?}; shift 2 ;;
    --steps) STEPS=${2:?}; shift 2 ;;
    --keep-base) KEEP_BASE=1; shift ;;
    -h|--help) usage ;;
    *) echo "run_matrix: unknown option $1" >&2; usage ;;
  esac
done
[ -n "$SRC" ] && [ -n "$DIST" ] && [ -n "$OUT" ] || usage
for s in $(printf '%s' "$STEPS" | tr ',' ' '); do
  case "$s" in deb|arch|nix) ;; *) echo "run_matrix: unknown step '$s' (deb, arch, nix)" >&2; exit 2 ;; esac
done
[ "$(uname -s)" = Linux ] || { echo "run_matrix: run this on the Linux docker host, not $(uname -s)" >&2; exit 2; }
command -v docker >/dev/null || { echo "run_matrix: docker not found" >&2; exit 2; }
SRC=$(cd "$SRC" && pwd -P); DIST=$(cd "$DIST" && pwd -P)
[ -f "$SRC/pyproject.toml" ] && [ -f "$SRC/install/distros/clash-check.sh" ] || { echo "run_matrix: $SRC is not the repo tree" >&2; exit 2; }
VERSION=$(sed -n 's/^__version__ *= *"\([^"]*\)".*/\1/p' "$SRC/lp/__init__.py")
[ -n "$VERSION" ] || { echo "run_matrix: no __version__ in lp/__init__.py" >&2; exit 2; }
for f in "logicpacks-$VERSION-py3-none-any.whl" "logicpacks-$VERSION.tar.gz"; do
  [ -f "$DIST/$f" ] || { echo "run_matrix: $DIST/$f missing" >&2; exit 2; }
done
case ",$STEPS," in *,deb,*) ls "$DIST"/logicpacks_*_all.deb >/dev/null 2>&1 || { echo "run_matrix: no logicpacks_*_all.deb in $DIST" >&2; exit 2; } ;; esac
mkdir -p "$OUT/logs"; OUT=$(cd "$OUT" && pwd -P)
: > "$OUT/matrix.jsonl"

RUN_ID=$(date -u +%Y%m%d%H%M%S)-$$
NAME=wf-drt-$RUN_ID
LOAD_START=${MATRIX_LOAD_START:-30}; LOAD_PAUSE=${MATRIX_LOAD_PAUSE:-40}; MAX_WAIT=${MATRIX_MAX_WAIT:-3600}
load1() { cut -d' ' -f1 /proc/loadavg; }
below() { awk -v a="$1" -v b="$2" 'BEGIN{exit !(a+0 < b+0)}'; }
wait_load() {
  local waited=0
  while ! below "$(load1)" "$LOAD_START"; do
    [ "$waited" -lt "$MAX_WAIT" ] || { echo "run_matrix: load stayed >= $LOAD_START for ${MAX_WAIT}s" >&2; exit 3; }
    echo "load $(load1) >= $LOAD_START: waiting"; sleep 20; waited=$((waited + 20))
  done
}
DOCKER=(docker run --rm --cpus 2 --memory 3g --pids-limit 4096 --security-opt no-new-privileges
        -e DEBIAN_FRONTEND=noninteractive -e LANG=C.UTF-8 -e LC_ALL=C.UTF-8 -e LPV="$VERSION")
systemctl is-active -q lpd-internal.slice 2>/dev/null && DOCKER+=(--cgroup-parent=lpd-internal.slice)
NICE=(nice -n 19); ! command -v ionice >/dev/null || NICE+=(ionice -c3)

PULLED=(); WATCH=""
cleanup() {
  [ -z "$WATCH" ] || kill "$WATCH" 2>/dev/null || true
  local c i
  for c in $(docker ps -aq --filter "name=^${NAME}-" 2>/dev/null); do docker rm -f "$c" >/dev/null 2>&1 || true; done
  if [ "$KEEP_BASE" = 0 ]; then
    for i in "${PULLED[@]+"${PULLED[@]}"}"; do docker rmi "$i" >/dev/null 2>&1 && echo "removed image $i (pulled by this run)" || echo "kept image $i (in use)"; done
  fi
}
trap cleanup EXIT
trap 'exit 130' INT TERM HUP
( while sleep 15; do
    l=$(load1)
    for c in $(docker ps -q --filter "name=^${NAME}-"); do
      if ! below "$l" "$LOAD_PAUSE"; then docker pause "$c" >/dev/null 2>&1 && echo "$(date +%T) load $l: paused $c" || true
      elif below "$l" "$LOAD_START"; then docker unpause "$c" >/dev/null 2>&1 && echo "$(date +%T) load $l: resumed $c" || true; fi
    done
  done ) &
WATCH=$!

FAILED=0
# run <step> <image> <bash script>: /src (ro), /dist (ro) mounted; rows come back as "MATRIX {json}" lines
run() {
  local step=$1 img=$2 script=$3 rc=0
  [ -z "${MATRIX_ONLY:-}" ] || [[ $step =~ $MATRIX_ONLY ]] || return 0   # MATRIX_ONLY=REGEX reruns some containers only
  if ! docker image inspect "$img" >/dev/null 2>&1; then
    "${NICE[@]}" docker pull -q "$img" >/dev/null; PULLED+=("$img")
  fi
  wait_load
  echo "== $step ($img)"
  "${NICE[@]}" "${DOCKER[@]}" --name "$NAME-$step" -v "$SRC:/src:ro" -v "$DIST:/dist:ro" "$img" bash -c "$ROW_FN
$script" >"$OUT/logs/$step.log" 2>&1 || rc=$?
  sed -n 's/^MATRIX //p' "$OUT/logs/$step.log" >>"$OUT/matrix.jsonl"
  if [ "$rc" != 0 ]; then
    FAILED=1; tail -25 "$OUT/logs/$step.log"; echo "   step $step FAILED (exit $rc, log logs/$step.log)"
    grep -q . <(sed -n 's/^MATRIX //p' "$OUT/logs/$step.log") || \
      printf '{"distro": "%s", "artifact": "%s", "install": "FAILED", "version": "", "uninstall": "", "clash": "", "ok": false, "note": "exit %s, see logs/%s.log"}\n' \
        "$img" "$step" "$rc" "$step" >>"$OUT/matrix.jsonl"
  else
    grep '^MATRIX ' "$OUT/logs/$step.log" | sed 's/^MATRIX /   /'
  fi
}

# row DISTRO ARTIFACT INSTALL VERSION UNINSTALL CLASH OK NOTE  (values carry no double quotes or backslashes)
ROW_FN='set -euo pipefail
row() { printf "MATRIX {\"distro\": \"%s\", \"artifact\": \"%s\", \"install\": \"%s\", \"version\": \"%s\", \"uninstall\": \"%s\", \"clash\": \"%s\", \"ok\": %s, \"note\": \"%s\"}\n" "$@"; }
osname() { . /etc/os-release; printf "%s" "${PRETTY_NAME:-$ID}"; }
want_version() { case "$1" in *"$LPV"*) ;; *) echo "version output \"$1\" does not say $LPV"; exit 1 ;; esac; }
clash_json() { C=$(sh /src/install/distros/clash-check.sh --json "$@" || true); echo "clash-check: $C"; }'

# ---- deb ----
deb_script() {  # deb_script <ok|refuse> <cups 0|1>
  cat <<EOF
EXPECT=$1; CUPS=$2
OS=\$(osname); echo "os: \$OS"
D=\$(ls /dist/logicpacks_*_all.deb); cp "\$D" /tmp/; D=/tmp/\$(basename "\$D")
apt-get update -qq >/dev/null
apt-get install -y -qq --no-install-recommends ca-certificates >/dev/null
[ "\$CUPS" = 0 ] || { apt-get install -y -qq --no-install-recommends cups-bsd >/dev/null; ls -l /usr/sbin/lpc; OS="\$OS + cups-bsd"; }
if [ "\$EXPECT" = refuse ]; then
  if apt-get install -y "\$D" >/tmp/i.log 2>&1; then cat /tmp/i.log; row "\$OS" deb "UNEXPECTED: installed" "" "" "" false "apt should refuse"; exit 1; fi
  cat /tmp/i.log
  grep -q "python3-cryptography" /tmp/i.log || { echo "refused, but not for python3-cryptography"; exit 1; }
  CV=\$(apt-cache policy python3-cryptography | sed -n "s/ *Candidate: *//p")
  row "\$OS" deb "refused as documented (python3-cryptography \$CV < 41)" "-" "-" "-" true "use pipx install logicpacks"
  exit 0
fi
apt-get install -y -qq "\$D" 2>&1 | tee /tmp/i.log
dpkg -s logicpacks | sed -n "s/^Version: /deb version /p"
# root shells keep their PATH (with cups-bsd, root's lpc is the printer tool on purpose): call ours by path
V=\$(/usr/lib/logicpacks/bin/lpc --version); echo "lpc --version: \$V"; want_version "\$V"
BV=\$(/usr/bin/lpc --version); echo "/usr/bin/lpc --version: \$BV"; want_version "\$BV"
L=\$(logicpacks --version); echo "logicpacks --version: \$L"; want_version "\$L"
useradd -m -s /bin/bash lpuser
W=\$(runuser -l lpuser -c "command -v lpc"); echo "login user lpc is \$W"; [ "\$W" = /usr/lib/logicpacks/bin/lpc ]
UV=\$(runuser -l lpuser -c "lpc --version"); want_version "\$UV"
runuser -l lpuser -c "lpc agent-help --json" > /tmp/ah.json; head -c 40 /tmp/ah.json | grep -q '"ok": *true'; echo "lpc agent-help --json ok"
UP=\$(runuser -l lpuser -c 'printf %s "\$PATH"'); clash_json --path "\$UP"
printf "%s" "\$C" | grep -q '"state": "logicpacks"' || { echo "clash-check: LogicPacks lpc is not first for a login user"; exit 1; }
CL="ours first"
if [ "\$CUPS" = 1 ]; then
  grep -q "is another program called lpc" /tmp/i.log || { echo "MISSING: the postinst clash note"; exit 1; }
  # a desktop PATH (Ubuntu /etc/environment has /usr/sbin before /usr/bin) behind the profile.d folder
  clash_json --path "/usr/lib/logicpacks/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
  printf "%s" "\$C" | grep -q '"state": "logicpacks"' && printf "%s" "\$C" | grep -q /usr/sbin/lpc || { echo "clash-check: want ours first and /usr/sbin/lpc seen"; exit 1; }
  CL="ours first, /usr/sbin/lpc (CUPS) seen, postinst note shown"
fi
dpkg -V logicpacks && echo "dpkg -V clean"
apt-get remove -y -qq logicpacks >/dev/null
[ ! -e /usr/bin/lpc ] && [ ! -e /usr/lib/logicpacks/bin/lpc ] || { echo "remove left lpc behind"; exit 1; }
apt-get purge -y -qq logicpacks >/dev/null
[ ! -e /usr/lib/logicpacks ] && [ ! -e /etc/profile.d/logicpacks.sh ] || { ls -la /usr/lib/logicpacks /etc/profile.d/logicpacks.sh 2>&1; echo "purge left files"; exit 1; }
[ "\$CUPS" = 0 ] || { [ -x /usr/sbin/lpc ] || { echo "the printer lpc went away"; exit 1; }; }
row "\$OS" "logicpacks_\${LPV}_all.deb" "apt install ok" "\$V" "remove + purge clean" "\$CL" true ""
EOF
}

step_deb() {
  run deb-debian13 debian:13 "$(deb_script ok 0)"
  run deb-ubuntu2404 ubuntu:24.04 "$(deb_script ok 0)"
  run deb-ubuntu2404-cups ubuntu:24.04 "$(deb_script ok 1)"
  run deb-debian12 debian:12 "$(deb_script refuse 0)"
  run deb-ubuntu2204 ubuntu:22.04 "$(deb_script refuse 0)"
}

# ---- arch (makepkg) ----
ARCH_SCRIPT='
OS=$(osname); echo "os: $OS"
pacman -Syu --noconfirm --needed -q base-devel python python-installer python-build python-wheel python-setuptools python-cryptography >/dev/null 2>&1
useradd -m builder
mk() {  # mk <pkgdir> <label>: makepkg as builder, then pacman -U / checks / pacman -R
  local d=$1 label=$2 p V W UV
  chown -R builder: "$d"; cd "$d"
  runuser -u builder -- makepkg --printsrcinfo > /tmp/srcinfo
  diff -u .SRCINFO /tmp/srcinfo && echo "$label: .SRCINFO matches makepkg --printsrcinfo" || { echo "$label: .SRCINFO out of step"; exit 1; }
  runuser -u builder -- makepkg -f --noconfirm 2>&1 | tail -8
  p=$(ls "$d"/*.pkg.tar.zst | head -1); echo "built $(basename "$p")"
  N=$(pacman -U --noconfirm "$p" 2>&1); printf "%s\n" "$N"
  V=$(/usr/lib/logicpacks/bin/lpc --version); echo "lpc --version: $V"; want_version "$V"
  logicpacks --version
  W=$(runuser -l lpuser -c "command -v lpc"); echo "login user lpc is $W"; [ "$W" = /usr/lib/logicpacks/bin/lpc ]
  UV=$(runuser -l lpuser -c "lpc --version"); want_version "$UV"
  UP=$(runuser -l lpuser -c "printf %s \"\$PATH\""); clash_json --path "$UP"
  printf "%s" "$C" | grep -q "\"state\": \"logicpacks\"" || { echo "LogicPacks lpc is not first for a login user"; exit 1; }
  CL="ours first"
  if [ -x /usr/bin/lpc ]; then
    printf "%s" "$N" | grep -q "another program called lpc" || { echo "MISSING: the clash note from logicpacks.install"; exit 1; }
    R0=$(bash -lc "command -v lpc"); echo "root login shell lpc is $R0 (left alone)"
    CL="ours first, /usr/bin/lpc (cups) kept, note shown"
  fi
  pacman -R --noconfirm "$(pacman -Qqp "$p")" >/dev/null
  [ ! -e /usr/lib/logicpacks ] && [ ! -e /etc/profile.d/logicpacks.sh ] || { echo "pacman -R left files"; exit 1; }
  ROWV=$V; ROWC=$CL; ROWP=$(basename "$p")
}
useradd -m -s /bin/bash lpuser
cp -r /src/install/distros/aur /tmp/aur
mk /tmp/aur/logicpacks-bin "logicpacks-bin (PyPI wheel)"
row "$OS" "AUR $ROWP" "makepkg + pacman -U ok" "$ROWV" "pacman -R clean" "$ROWC" true "PKGBUILD as committed, wheel from PyPI, sha256 checked"
mk /tmp/aur/logicpacks "logicpacks (PyPI sdist)"
row "$OS" "AUR $ROWP" "makepkg + pacman -U ok" "$ROWV" "pacman -R clean" "$ROWC" true "PKGBUILD as committed, sdist from PyPI built with python-build"
# this tree: its own sdist, sums refreshed by update_aur.py in a copy
cp -r /src /tmp/tree; cp /dist/logicpacks-$LPV.tar.gz /dist/logicpacks-$LPV-py3-none-any.whl /tmp/
python3 /tmp/tree/install/distros/aur/update_aur.py /tmp/logicpacks-$LPV.tar.gz /tmp/logicpacks-$LPV-py3-none-any.whl --json
cp /tmp/logicpacks-$LPV.tar.gz /tmp/tree/install/distros/aur/logicpacks/
# only the printer lpc matters here: cups + libcups without the print stack (ghostscript, avahi, ... took 20+ min)
pacman -Sdd --noconfirm --needed -q cups libcups >/dev/null 2>&1; ls -l /usr/bin/lpc
mk /tmp/tree/install/distros/aur/logicpacks "logicpacks (this tree sdist, with cups)"
row "$OS + cups" "AUR $ROWP (this tree)" "makepkg + pacman -U ok" "$ROWV" "pacman -R clean, cups lpc kept" "$ROWC" true "sdist built from the branch"
[ -x /usr/bin/lpc ] || { echo "the cups lpc went away"; exit 1; }
'

# ---- nix ----
NIX_SCRIPT='
NX="nix --extra-experimental-features nix-command --extra-experimental-features flakes"
$NX --version
# the nixos/nix image has no sed (clash-check.sh and this script use it): take GNU sed from the binary cache
export PATH="$($NX build --no-link --print-out-paths nixpkgs#gnused)/bin:$PATH"
cp -r /src /tmp/w; cd /tmp/w
G=git; command -v git >/dev/null || G="$NX shell nixpkgs#git --command git"
$G init -q; $G add -A; $G -c user.email=matrix@localhost -c user.name=matrix commit -qm tree
$NX build ./install/distros/nix --print-build-logs 2>&1 | tail -15
V=$(./result/bin/lpc --version); echo "result/bin/lpc --version: $V"; want_version "$V"
./result/bin/logicpacks --version
./result/bin/lpc agent-help --json > /tmp/ah.json; head -c 40 /tmp/ah.json | grep -q "\"ok\": *true"; echo "lpc agent-help --json ok"
$NX flake show --all-systems ./install/distros/nix 2>&1 | tail -12
# a profile of our own: the image default profile is not a nix-profile one
PR=/tmp/lpc-profile
$NX profile install --profile "$PR" ./install/distros/nix
P=$PR/bin; PV=$($P/lpc --version); want_version "$PV"
clash_json --path "$P:/usr/bin:/bin"
printf "%s" "$C" | grep -q "\"state\": \"logicpacks\", \"first\": \"$P/lpc\"" || { echo "clash-check: the profile lpc is not known as LogicPacks"; exit 1; }
$NX profile list --profile "$PR"
$NX profile remove --profile "$PR" --all
[ ! -e "$P/lpc" ] || { echo "nix profile remove left lpc"; exit 1; }
NV=$($NX --version | sed "s/^nix (Nix) //")
row "Nix $NV on x86_64-linux (nixos/nix)" "flake install/distros/nix" "nix build + nix profile install ok" "$V" "nix profile remove clean" "ours first (profile bin)" true "flake show evaluates all 4 systems"
'

echo "run_matrix $RUN_ID: lpc $VERSION, steps $STEPS, out $OUT"
for s in $(printf '%s' "$STEPS" | tr ',' ' '); do
  case "$s" in
    deb) step_deb ;;
    arch) run arch-makepkg archlinux:latest "$ARCH_SCRIPT" ;;
    nix) run nix-flake nixos/nix:latest "$NIX_SCRIPT" ;;
  esac
done
echo "== rows: $(wc -l < "$OUT/matrix.jsonl"), failed steps: $FAILED"
[ "$FAILED" = 0 ]
