#!/bin/bash
# Build the logicpacks .rpm (noarch). Nothing here publishes anything.
#
#   build_rpm.sh render PYVERSION [RELEASE]        print logicpacks.spec with the placeholders filled (any OS, no docker)
#   build_rpm.sh rpm --wheel W [--extras DIR]... [--release N] --out DIR
#                                                  run rpmbuild here (a Fedora/RHEL host or container with rpm-build)
#   build_rpm.sh box [--ref REF] [--extras DIR] [--release N] [--fedora N] [--also IMAGE]... [--out DIR] [--no-verify]
#                                                  build the wheel from REF (default HEAD) and the rpm inside a fedora
#                                                  container on our build host, then verify it in a fresh container of the
#                                                  build image and of each --also image (e.g. rockylinux/rockylinux:10):
#                                                  rpm -i, lpc --version, logicpacks --version, login-shell PATH next to
#                                                  cups-client, rpm -V, rpm -e, then cups-client first: rpm -i must print
#                                                  the clash note and lpc must still be ours.
#
# box rules: docker runs only on our build host (never on the Mac), nice 19 / idle IO, lpd-internal.slice, 2 CPUs, 2 GB,
# load gate 30 before each container; the work dir, the containers and a fedora image we pulled are removed afterwards.
# Extras (completions, man pages) are picked up when present: --extras DIR and, from the source tree, the folders of the
# files install/distros/meta.json names (EXTRA_DIRS_IN_TREE, written by meta.py). File names: lpc.bash, _lpc, lpc.fish, lpc.1.
# Exit codes: 0 ok, 1 build/verify failed, 2 bad usage or input, 3 build host busy (load gate).
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
SPEC_IN="$HERE/logicpacks.spec"
EXTRA_DIRS_IN_TREE="docs/lpc/man install/distros/completions"

die() { echo "build_rpm: $1" >&2; exit "${2:-1}"; }
need() { [ $# -ge 2 ] && [ -n "$2" ] || die "option $1 needs a value" 2; }   # need "$@" inside an option loop

# PEP 440 -> rpm version: pre-releases sort before the release (~), post-releases after (^).
rpm_version() {
  local v=$1
  [[ $v =~ ^[0-9]+(\.[0-9]+)*((a|b|rc)[0-9]+)?(\.post[0-9]+)?(\.dev[0-9]+)?$ ]] || die "not a release version: '$v'" 2
  v=$(printf '%s' "$v" | sed -E 's/\.dev([0-9]+)$/~dev\1/; s/\.post([0-9]+)/^post\1/; s/(a|b|rc)([0-9]+)/~\1\2/')
  printf '%s\n' "$v"
}

render() {
  local py=${1:-} rel=${2:-1} v
  [ -n "$py" ] || die "usage: build_rpm.sh render PYVERSION [RELEASE]" 2
  [[ $rel =~ ^[0-9]+(\.[0-9A-Za-z]+)*$ ]] || die "bad release '$rel'" 2
  v=$(rpm_version "$py")
  sed -e "s/@PYVERSION@/$py/g" -e "s/@VERSION@/$v/g" -e "s/@RELEASE@/$rel/g" "$SPEC_IN"
}

wheel_version() {  # logicpacks-1.0.47-py3-none-any.whl -> 1.0.47
  local b; b=$(basename "$1")
  [[ $b =~ ^logicpacks-([^-]+)-py3-none-any\.whl$ ]] || die "want logicpacks-<version>-py3-none-any.whl, got $b" 2
  printf '%s\n' "${BASH_REMATCH[1]}"
}

cmd_rpm() {
  local wheel="" out="" rel=1 extras=()
  while [ $# -gt 0 ]; do
    case $1 in
      --wheel) need "$@"; wheel=$2; shift 2 ;;
      --out) need "$@"; out=$2; shift 2 ;;
      --release) need "$@"; rel=$2; shift 2 ;;
      --extras) need "$@"; extras+=("$2"); shift 2 ;;
      *) die "rpm: unknown option $1" 2 ;;
    esac
  done
  [ -f "$wheel" ] || die "rpm: --wheel file missing" 2
  [ -n "$out" ] || die "rpm: --out DIR missing" 2
  command -v rpmbuild >/dev/null || die "rpm: rpmbuild not found (run in a fedora container: build_rpm.sh box)" 2
  local py top; py=$(wheel_version "$wheel")
  top=$(mktemp -d "${TMPDIR:-/tmp}/lprpm.XXXXXX")
  mkdir -p "$top/SOURCES" "$top/SPECS" "$top/extras" "$out"
  cp "$wheel" "$top/SOURCES/"
  cp "$HERE/lp_rpm_install.py" "$top/SOURCES/"
  local d
  for d in ${extras[@]+"${extras[@]}"}; do [ -d "$d" ] && cp -R "$d/." "$top/extras/"; done
  tar -czf "$top/SOURCES/logicpacks-extras.tar.gz" -C "$top/extras" .
  render "$py" "$rel" > "$top/SPECS/logicpacks.spec"
  local q=--quiet; [ -z "${LP_RPM_VERBOSE:-}" ] || q=-v   # LP_RPM_VERBOSE=1 for the full rpmbuild log
  rpmbuild -bb "$q" --define "_topdir $top" "$top/SPECS/logicpacks.spec"
  find "$top/RPMS" -name 'logicpacks-*.noarch.rpm' -exec cp {} "$out/" \;
  case $top in "${TMPDIR:-/tmp}"/lprpm.*) rm -rf "$top" ;; esac
  ls "$out"/logicpacks-*.noarch.rpm
}

cmd_box() {
  local ref=HEAD out="$PWD/dist-rpm" rel=1 fedora=43 verify=1 extras="" also=""
  while [ $# -gt 0 ]; do
    case $1 in
      --ref) need "$@"; ref=$2; shift 2 ;;
      --out) need "$@"; out=$2; shift 2 ;;
      --release) need "$@"; rel=$2; shift 2 ;;
      --fedora) need "$@"; fedora=$2; shift 2 ;;
      --extras) need "$@"; extras=$2; shift 2 ;;
      --also) need "$@"; [[ $2 =~ ^[a-z0-9][a-z0-9._/-]*:[A-Za-z0-9._-]+$ ]] || die "bad --also image '$2' (want name:tag)" 2
              also="$also${also:+ }$2"; shift 2 ;;
      --no-verify) verify=0; shift ;;
      *) die "box: unknown option $1" 2 ;;
    esac
  done
  [[ $fedora =~ ^([0-9]+|latest|rawhide)$ ]] || die "bad --fedora" 2
  [[ $rel =~ ^[0-9]+(\.[0-9A-Za-z]+)*$ ]] || die "bad release '$rel'" 2
  local H=${LPC_BUILD_HOST:-} repo c ts R img name
  [ -n "$H" ] || { echo "set LPC_BUILD_HOST=user@host (the build machine reached over ssh)" >&2; return 2; }
  repo=$(git -C "$HERE" rev-parse --show-toplevel)
  c=$(git -C "$repo" rev-parse --verify "$ref^{commit}")
  ts=$(date -u +%Y%m%d%H%M%S)
  R=/var/lib/lpd-build/wf-distro-rpm-$ts
  name=wf-distro-rpm-$ts
  img=fedora:$fedora
  mkdir -p "$out"
  echo "build_rpm: source ${c:0:12} ($ref), fedora $fedora, build host dir $R"
  local stage; stage=$(mktemp -d "${TMPDIR:-/tmp}/lprpm-stage.XXXXXX")
  # the exact commit for the package; this folder's kit as it is now (the ref may predate it)
  git -C "$repo" archive --format=tar -o "$stage/src.tar" "$c" lp logicpacks pyproject.toml PYPI.md MANIFEST.in oss install docs 2>/dev/null \
    || git -C "$repo" archive --format=tar -o "$stage/src.tar" "$c" lp logicpacks pyproject.toml PYPI.md MANIFEST.in oss
  tar -cf "$stage/kit.tar" -C "$HERE" logicpacks.spec lp_rpm_install.py build_rpm.sh
  if [ -n "$extras" ]; then tar -cf "$stage/extras.tar" -C "$extras" .; else tar -cf "$stage/extras.tar" -T /dev/null; fi
  tar -cf - -C "$stage" src.tar kit.tar extras.tar | ssh "$H" "set -e; mkdir -p $R/src $R/kit $R/extras $R/out; tar -xf - -C $R
    tar -xf $R/src.tar -C $R/src; tar -xf $R/kit.tar -C $R/kit; tar -xf $R/extras.tar -C $R/extras; rm -f $R/src.tar $R/kit.tar $R/extras.tar"
  case $stage in "${TMPDIR:-/tmp}"/lprpm-stage.*) rm -rf "$stage" ;; esac

  local rc=0
  ssh "$H" "bash -s" <<EOF || rc=$?
set -euo pipefail
R=$R; NAME=$name; IMG=$img; REL=$rel; VERIFY=$verify; ALSO="$also"
gate() { l=\$(cut -d' ' -f1 /proc/loadavg); awk -v l="\$l" 'BEGIN{exit !(l < 30)}' || { echo "build host load \$l >= 30: not starting"; exit 3; }; echo "load \$l ok"; }
pulled=0
pulled_also=""
watch_pid=""
own_dir() { case \$R in /var/lib/lpd-build/wf-distro-rpm-[0-9]*) rm -rf "\$R" ;; esac; }
cleanup() {
  rc=\$?
  if [ -n "\$watch_pid" ]; then kids=\$(ps -o pid= --ppid "\$watch_pid" 2>/dev/null || true); kill "\$watch_pid" \$kids 2>/dev/null || true; fi
  docker rm -f "\$NAME-build" "\$NAME-verify" >/dev/null 2>&1 || true
  if [ "\$pulled" = 1 ]; then docker rmi "\$IMG" >/dev/null 2>&1 || true; echo "removed image \$IMG (pulled for this run)"; fi
  for i in \$pulled_also; do docker rmi "\$i" >/dev/null 2>&1 || true; echo "removed image \$i (pulled for this run)"; done
  if [ "\$rc" != 0 ]; then own_dir; echo "removed \$R (run failed)"; fi   # the Mac only fetches the rpm after success
}
trap cleanup EXIT
trap 'exit 129' HUP INT PIPE TERM   # local ssh died or was stopped: still run cleanup
# the Mac removes \$R after the scp; if that ssh never comes, this detached reaper removes it after an hour
setsid nohup bash -c "sleep 3600; case \$R in /var/lib/lpd-build/wf-distro-rpm-[0-9]*) rm -rf \$R ;; esac" >/dev/null 2>&1 < /dev/null &
# HELPER-RULES: load 40 while running -> pause our containers; resume under 30; stop them after 30 min paused
watch() {
  paused=0; since=0
  while sleep 10; do
    l=\$(cut -d' ' -f1 /proc/loadavg)
    if [ \$paused = 0 ] && awk -v l="\$l" 'BEGIN{exit !(l >= 40)}'; then
      docker pause "\$NAME-build" "\$NAME-verify" >/dev/null 2>&1 || true; paused=1; since=\$(date +%s); echo "load \$l >= 40: paused" >&2
    elif [ \$paused = 1 ] && awk -v l="\$l" 'BEGIN{exit !(l < 30)}'; then
      docker unpause "\$NAME-build" "\$NAME-verify" >/dev/null 2>&1 || true; paused=0; echo "load \$l: resumed" >&2
    elif [ \$paused = 1 ] && [ \$(( \$(date +%s) - since )) -gt 1800 ]; then
      echo "load still high after 30 min: stopping" >&2; docker rm -f "\$NAME-build" "\$NAME-verify" >/dev/null 2>&1 || true; paused=0
    fi
  done
}
watch & watch_pid=\$!
gate
docker image inspect "\$IMG" >/dev/null 2>&1 || { nice -n 19 docker pull -q "\$IMG" >/dev/null; pulled=1; }
RUN="nice -n 19 ionice -c3 docker run --rm --cgroup-parent=lpd-internal.slice --cpus 2 --memory 2g --pids-limit 2048 --security-opt no-new-privileges"
gate
\$RUN --name "\$NAME-build" -v \$R/src:/src:ro -v \$R/kit:/kit:ro -v \$R/extras:/extras:ro -v \$R/out:/out "\$IMG" bash -ec '
  dnf -y -q install rpm-build python3-pip python3-cryptography >/dev/null
  cp -R /src /work; cd /work
  python3 -m pip wheel -q --no-deps -w /out/dist /work 2>&1 | tail -3
  W=\$(ls /out/dist/logicpacks-*-py3-none-any.whl)
  ex="--extras /extras"; for d in $EXTRA_DIRS_IN_TREE; do [ -d "/work/\$d" ] && ex="\$ex --extras /work/\$d"; done
  bash /kit/build_rpm.sh rpm --wheel "\$W" \$ex --release '\$REL' --out /out
  rpm -qpi /out/logicpacks-*.noarch.rpm | grep -E "^(Name|Version|Release|Architecture) "
  echo "--- requires"; rpm -qpR /out/logicpacks-*.noarch.rpm
  echo "--- files"; rpm -qpl /out/logicpacks-*.noarch.rpm | grep -v "^/usr/lib/logicpacks/." ; echo "(+ \$(rpm -qpl /out/logicpacks-*.noarch.rpm | grep -c "^/usr/lib/logicpacks/.") files under /usr/lib/logicpacks)"'
if [ "\$VERIFY" = 1 ]; then
  for VIMG in "\$IMG" \$ALSO; do
  gate
  docker image inspect "\$VIMG" >/dev/null 2>&1 || { nice -n 19 docker pull -q "\$VIMG" >/dev/null; [ "\$VIMG" = "\$IMG" ] && pulled=1 || pulled_also="\$pulled_also \$VIMG"; }
  echo "=== verify in \$VIMG"
  \$RUN --name "\$NAME-verify" -v \$R/out:/out:ro "\$VIMG" bash -ec '
    P=\$(ls /out/logicpacks-*.noarch.rpm); . /etc/os-release; echo "os: \$PRETTY_NAME"
    # a mirrorlist that answers "No URLs" (seen on Rocky 10.3) should not fail the check: retry once on the repos baseurl
    dnfi() { dnf -y -q install "\$@" >/dev/null && return 0; echo "dnf failed: retrying with the repos baseurl instead of the mirrorlist"
      sed -i -e "s/^mirrorlist=/#mirrorlist=/" -e "s/^#baseurl=/baseurl=/" /etc/yum.repos.d/*.repo; dnf clean all -q; dnf -y -q install "\$@" >/dev/null; }
    echo "--- rpm -i --test without python3-cryptography (must refuse)"
    if rpm -i --test "\$P" 2>&1; then echo "UNEXPECTED: Requires not enforced"; exit 1; fi
    dnfi python3-cryptography shadow-utils util-linux
    echo "python3 \$(python3 -c "import sys; print(sys.version.split()[0])"), cryptography \$(python3 -c "import cryptography; print(cryptography.__version__)")"
    echo "--- rpm -i"; rpm -i "\$P"; rpm -q logicpacks
    echo "--- lpc --version"; /usr/lib/logicpacks/bin/lpc --version
    echo "--- logicpacks --version"; logicpacks --version
    echo "--- as a normal user (login shell: /etc/profile.d/logicpacks.sh)"; useradd -m lpuser
    runuser -l lpuser -c "lpc --version"; runuser -l lpuser -c "lpc --help | head -3"
    echo "--- next to cups-client (its /usr/bin/lpc is the printer tool)"; dnfi cups-client
    rpm -V logicpacks; W=\$(runuser -l lpuser -c "command -v lpc"); echo "lpc is \$W"; [ "\$W" = /usr/lib/logicpacks/bin/lpc ]
    echo "--- rpm -V"; rpm -V logicpacks; echo "rpm -V clean"
    echo "--- rpm -e"; rpm -e logicpacks; [ ! -e /usr/lib/logicpacks ] && [ ! -e /etc/profile.d/logicpacks.sh ] && echo "removed cleanly"
    echo "--- cups-client first, then rpm -i (the %post clash note)"
    if [ -x /usr/bin/lpc ] || [ -x /usr/sbin/lpc ]; then
      N=\$(rpm -i "\$P" 2>&1); printf "%s\\n" "\$N"; printf "%s" "\$N" | grep -q "is another program called lpc" || { echo "MISSING: clash note"; exit 1; }
      W=\$(runuser -l lpuser -c "command -v lpc"); echo "lpc is \$W"; [ "\$W" = /usr/lib/logicpacks/bin/lpc ]
      R0=\$(bash -lc "command -v lpc"); echo "root login shell lpc is \$R0 (left alone)"; [ "\$R0" != /usr/lib/logicpacks/bin/lpc ]
      rpm -e logicpacks; { [ -x /usr/bin/lpc ] || [ -x /usr/sbin/lpc ]; } && [ ! -e /usr/lib/logicpacks ] && echo "removed cleanly, the printer lpc kept"
    else
      # a distro whose cups-client ships no lpc at all: no clash, so %post must not claim one
      echo "no CUPS lpc in \$ID \$VERSION_ID (cups-client ships none): %post must not report a clash"
      N=\$(rpm -i "\$P" 2>&1); printf "%s\\n" "\$N"; if printf "%s" "\$N" | grep -q "another program called lpc"; then echo "UNEXPECTED: clash note without a clash"; exit 1; fi
      rpm -e logicpacks; [ ! -e /usr/lib/logicpacks ] && echo "removed cleanly (no printer lpc here)"
    fi'
  done
fi
echo BOX-RPM-OK
EOF
  if [ $rc -eq 0 ]; then
    scp -q "$H:$R/out/logicpacks-*.noarch.rpm" "$out/"
    ls -l "$out"/logicpacks-*.noarch.rpm
  fi
  ssh "$H" "set -e; case $R in /var/lib/lpd-build/wf-distro-rpm-[0-9]*) rm -rf $R ;; esac; echo removed $R"
  [ $rc -eq 0 ] || die "build host build/verify failed (exit $rc)" "$([ $rc -eq 3 ] && echo 3 || echo 1)"
}

case ${1:-} in
  render) shift; render "$@" ;;
  version) shift; rpm_version "${1:?}" ;;
  rpm) shift; cmd_rpm "$@" ;;
  box) shift; cmd_box "$@" ;;
  -h|--help|"") awk 'NR == 1 { next } /^#/ { sub(/^# ?/, ""); print; next } { exit }' "$0"; [ -n "${1:-}" ] || exit 2 ;;
  *) die "unknown command $1 (render | version | rpm | box)" 2 ;;
esac
