#!/bin/bash
# Build the logicpacks .apk (Alpine, noarch) with abuild and a throwaway signing key. Nothing here publishes anything.
#
#   build_apk.sh version PYVERSION                 the apk form of a PEP 440 version (1.1.1rc1 -> 1.1.1_rc1)
#   build_apk.sh render PYVERSION [PKGREL]          print APKBUILD with the placeholders filled (any OS, no docker)
#   build_apk.sh apk --wheel W [--extras DIR]... [--pkgrel N] --out DIR
#                                                  run abuild here (an Alpine host or container with abuild + python3):
#                                                  makes a throwaway key, signs, writes the .apk files + the public key
#                                                  (DIR/keys/*.rsa.pub) to DIR; the private key is deleted afterwards
#   build_apk.sh box [--ref REF] [--pkgrel N] [--alpine TAG] [--out DIR] [--no-verify]
#                                                  build the wheel from REF (default HEAD) and the apk inside an alpine
#                                                  container on our build host, then verify it in a fresh container: untrusted
#                                                  refused, apk add with the key, lpc --version, logicpacks --version,
#                                                  login-shell PATH next to cups-client, apk audit, apk del leaves no
#                                                  file behind, then cups-client first: the post-install clash note.
#
# box rules: docker runs only on our build host (never on the Mac), nice 19 / idle IO, lpd-internal.slice, 2 CPUs, 2 GB,
# load gate 30 before each container; the work dir, the containers and an image we pulled are removed afterwards.
# Extras: the files APKBUILD lists (lpc.1, lpc.bash, _lpc, lpc.fish) come from --extras DIR, else from the source tree
# (docs/lpc/man, install/distros/completions). lp_rpm_install.py comes from ../rpm.
# Exit codes: 0 ok, 1 build/verify failed, 2 bad usage or input, 3 build host busy (load gate).
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
APKBUILD_IN="$HERE/APKBUILD"
EXTRA_FILES="lpc.1 lpc.bash _lpc lpc.fish"

die() { echo "build_apk: $1" >&2; exit "${2:-1}"; }
need() { [ $# -ge 2 ] && [ -n "$2" ] || die "option $1 needs a value" 2; }

# PEP 440 -> apk version: aN/bN/rcN sort before the release (_alphaN/_betaN/_rcN), .postN after (_pN).
# .devN has no apk form that sorts right against aN, so dev builds are refused.
apk_version() {
  local v=$1
  [[ $v =~ ^[0-9]+(\.[0-9]+)*((a|b|rc)[0-9]+)?(\.post[0-9]+)?$ ]] || die "not a release version: '$v' (want X.Y.Z[aN|bN|rcN][.postN])" 2
  printf '%s\n' "$v" | sed -E 's/\.post([0-9]+)$/_p\1/; s/a([0-9]+)/_alpha\1/; s/b([0-9]+)/_beta\1/; s/rc([0-9]+)/_rc\1/'
}

render() {
  local py=${1:-} rel=${2:-0} v
  [ -n "$py" ] || die "usage: build_apk.sh render PYVERSION [PKGREL]" 2
  [[ $rel =~ ^[0-9]+$ ]] || die "bad pkgrel '$rel' (want a number)" 2
  v=$(apk_version "$py")
  sed -e "s/@PYVERSION@/$py/g" -e "s/@APKVERSION@/$v/g" -e "s/@PKGREL@/$rel/g" "$APKBUILD_IN"
}

wheel_version() {  # logicpacks-1.1.1-py3-none-any.whl -> 1.1.1
  local b; b=$(basename "$1")
  [[ $b =~ ^logicpacks-([^-]+)-py3-none-any\.whl$ ]] || die "want logicpacks-<version>-py3-none-any.whl, got $b" 2
  printf '%s\n' "${BASH_REMATCH[1]}"
}

cmd_apk() {
  local wheel="" out="" rel=0 extras=()
  while [ $# -gt 0 ]; do
    case $1 in
      --wheel) need "$@"; wheel=$2; shift 2 ;;
      --out) need "$@"; out=$2; shift 2 ;;
      --pkgrel) need "$@"; rel=$2; shift 2 ;;
      --extras) need "$@"; extras+=("$2"); shift 2 ;;
      *) die "apk: unknown option $1" 2 ;;
    esac
  done
  [ -f "$wheel" ] || die "apk: --wheel file missing" 2
  [ -n "$out" ] || die "apk: --out DIR missing" 2
  command -v abuild >/dev/null || die "apk: abuild not found (run in an alpine container: build_apk.sh box)" 2
  command -v abuild-keygen >/dev/null || die "apk: abuild-keygen not found" 2
  local py top f d; py=$(wheel_version "$wheel")
  local tree; tree=$(cd "$HERE/../../.." && pwd -P)
  [ -z "${extras[*]:-}" ] && extras=("$tree/docs/lpc/man" "$tree/install/distros/completions")
  top=$(mktemp -d "${TMPDIR:-/tmp}/lpapk.XXXXXX")
  # abuild names the repo after the parent folder of the APKBUILD folder: $top/build/logicpacks/APKBUILD -> repo "build"
  local start="$top/build/logicpacks"
  mkdir -p "$start" "$top/src" "$top/home" "$top/repo" "$out"
  render "$py" "$rel" > "$start/APKBUILD"
  cp "$HERE/logicpacks.post-install" "$HERE/logicpacks.post-upgrade" "$start/"
  cp "$HERE/../rpm/lp_rpm_install.py" "$start/"
  for f in $EXTRA_FILES; do
    for d in ${extras[@]+"${extras[@]}"}; do [ -f "$d/$f" ] && { cp "$d/$f" "$start/$f"; break; }; done
    [ -f "$start/$f" ] || die "apk: no $f in the extras folders (${extras[*]})" 2
  done
  cp "$wheel" "$top/src/"   # SRCDEST: abuild finds the wheel there and never downloads it from PyPI
  # throwaway signing key in a private HOME; only the public half leaves this function
  (
    export HOME="$top/home" SRCDEST="$top/src" REPODEST="$top/repo" ABUILD_USERDIR="$top/home/.abuild"
    abuild-keygen -a -n >/dev/null 2>&1
    cd "$start"
    abuild -F checksum >/dev/null 2>&1
    # the sums must be those of OUR wheel (a PyPI download would be another build of the same version)
    want=$(sha512sum "$top/src/$(basename "$wheel")" | cut -d' ' -f1)
    grep -q "^$want  $(basename "$wheel")\$" APKBUILD || { echo "build_apk: APKBUILD sums are not the local wheel's" >&2; exit 1; }
    # no index step: apk index would need the throwaway key in /etc/apk/keys; the .apk files are signed in rootpkg
    if [ -n "${LP_APK_VERBOSE:-}" ]; then
      abuild -F -d -P "$top/repo" sanitycheck fetch verify unpack prepare build check rootpkg
    else
      abuild -F -d -P "$top/repo" sanitycheck fetch verify unpack prepare build check rootpkg 2>&1 \
        | grep -E "ERROR|WARNING|Create .*\.apk" || true
    fi
    mkdir -p "$top/pub"; cp "$ABUILD_USERDIR"/*.rsa.pub "$top/pub/"
    n=$(find "$top/repo" -name '*.apk' | wc -l)
    [ "$n" -ge 1 ] || { echo "build_apk: abuild made no .apk" >&2; exit 1; }
    if command -v apk >/dev/null; then
      find "$top/repo" -name '*.apk' -exec apk verify --keys-dir "$top/pub" {} + >/dev/null \
        || { echo "build_apk: apk verify failed on the signed packages" >&2; exit 1; }
    fi
  ) || { case $top in "${TMPDIR:-/tmp}"/lpapk.*) rm -rf "$top" ;; esac; die "abuild failed"; }
  mkdir -p "$out/keys"
  find "$top/repo" -name '*.apk' -exec cp {} "$out/" \;
  cp "$top/pub/"*.rsa.pub "$out/keys/"
  cp "$start/APKBUILD" "$out/APKBUILD.rendered"
  case $top in "${TMPDIR:-/tmp}"/lpapk.*) rm -rf "$top" ;; esac
  ls "$out"/*.apk "$out"/keys/*.rsa.pub
}

cmd_box() {
  local ref=HEAD out="$PWD/dist-apk" rel=0 alpine=3.24 verify=1
  while [ $# -gt 0 ]; do
    case $1 in
      --ref) need "$@"; ref=$2; shift 2 ;;
      --out) need "$@"; out=$2; shift 2 ;;
      --pkgrel) need "$@"; rel=$2; shift 2 ;;
      --alpine) need "$@"; alpine=$2; shift 2 ;;
      --no-verify) verify=0; shift ;;
      *) die "box: unknown option $1" 2 ;;
    esac
  done
  [[ $alpine =~ ^([0-9]+\.[0-9]+|latest|edge)$ ]] || die "bad --alpine (want 3.NN, latest or edge)" 2
  [[ $rel =~ ^[0-9]+$ ]] || die "bad pkgrel '$rel'" 2
  local H=${LPC_BUILD_HOST:-} repo c ts R img name
  [ -n "$H" ] || { echo "set LPC_BUILD_HOST=user@host (the build machine reached over ssh)" >&2; return 2; }
  repo=$(git -C "$HERE" rev-parse --show-toplevel)
  c=$(git -C "$repo" rev-parse --verify "$ref^{commit}")
  ts=$(date -u +%Y%m%d%H%M%S)
  R=/var/lib/lpd-build/wf-distro-apk-$ts
  name=wf-distro-apk-$ts
  img=alpine:$alpine
  mkdir -p "$out"
  echo "build_apk: source ${c:0:12} ($ref), $img, build host dir $R"
  local stage; stage=$(mktemp -d "${TMPDIR:-/tmp}/lpapk-stage.XXXXXX")
  # the exact commit for the package (the wheel, man page, completions, the clash check) and this folder's kit as it is now
  git -C "$repo" archive --format=tar -o "$stage/src.tar" "$c" lp logicpacks pyproject.toml PYPI.md MANIFEST.in oss docs install
  COPYFILE_DISABLE=1 tar -cf "$stage/kit.tar" -C "$HERE/.." alpine/APKBUILD alpine/build_apk.sh alpine/logicpacks.post-install alpine/logicpacks.post-upgrade rpm/lp_rpm_install.py
  COPYFILE_DISABLE=1 tar -cf - -C "$stage" src.tar kit.tar | ssh "$H" "set -e; mkdir -p $R/src $R/kit $R/out; tar -xf - -C $R
    tar -xf $R/src.tar -C $R/src; tar -xf $R/kit.tar -C $R/kit; rm -f $R/src.tar $R/kit.tar"
  case $stage in "${TMPDIR:-/tmp}"/lpapk-stage.*) rm -rf "$stage" ;; esac

  local rc=0
  ssh "$H" "bash -s" <<EOF || rc=$?
set -euo pipefail
R=$R; NAME=$name; IMG=$img; REL=$rel; VERIFY=$verify
gate() { l=\$(cut -d' ' -f1 /proc/loadavg); awk -v l="\$l" 'BEGIN{exit !(l < 30)}' || { echo "build host load \$l >= 30: not starting"; exit 3; }; echo "load \$l ok"; }
pulled=0
watch_pid=""
own_dir() { case \$R in /var/lib/lpd-build/wf-distro-apk-[0-9]*) rm -rf "\$R" ;; esac; }
cleanup() {
  rc=\$?
  if [ -n "\$watch_pid" ]; then kill "\$watch_pid" 2>/dev/null || true; fi
  docker rm -f "\$NAME-build" "\$NAME-verify" >/dev/null 2>&1 || true
  if [ "\$pulled" = 1 ]; then docker rmi "\$IMG" >/dev/null 2>&1 || true; echo "removed image \$IMG (pulled for this run)"; fi
  if [ "\$rc" != 0 ]; then own_dir; echo "removed \$R (run failed)"; fi
}
trap cleanup EXIT
trap 'exit 129' HUP INT PIPE TERM
setsid nohup bash -c "sleep 3600; case \$R in /var/lib/lpd-build/wf-distro-apk-[0-9]*) rm -rf \$R ;; esac" >/dev/null 2>&1 < /dev/null &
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
\$RUN --name "\$NAME-build" -v \$R/src:/src:ro -v \$R/kit:/kit:ro -v \$R/out:/out "\$IMG" sh -ec '
  apk add -q --no-cache abuild bash python3 py3-pip >/dev/null
  cp -R /src /work; mkdir -p /work/install/distros/alpine /work/install/distros/rpm
  cp /kit/alpine/* /work/install/distros/alpine/; cp /kit/rpm/lp_rpm_install.py /work/install/distros/rpm/
  python3 -m pip wheel -q --no-deps -w /tmp/dist /work 2>&1 | tail -3
  W=\$(ls /tmp/dist/logicpacks-*-py3-none-any.whl)
  bash /work/install/distros/alpine/build_apk.sh apk --wheel "\$W" --pkgrel '\$REL' --out /out
  for p in /out/*.apk; do echo "--- \$(basename \$p)"; tar -xzOf "\$p" .PKGINFO 2>/dev/null | grep -E "^(pkgname|pkgver|arch|depend|provides|install_if) = " || true; done
  echo "--- files (main package)"; tar -tzf /out/logicpacks-[0-9]*.apk 2>/dev/null | grep -v "^\\." | grep -v "^usr/lib/logicpacks/." ; echo "(+ \$(tar -tzf /out/logicpacks-[0-9]*.apk 2>/dev/null | grep -c "^usr/lib/logicpacks/.") entries under usr/lib/logicpacks)"'
if [ "\$VERIFY" = 1 ]; then
  gate
  echo "=== verify in \$IMG"
  \$RUN --name "\$NAME-verify" -v \$R/out:/out:ro -v \$R/src/install/distros/common:/clash:ro "\$IMG" sh -ec '
    . /etc/os-release; echo "os: \$PRETTY_NAME"
    P=\$(ls /out/logicpacks-[0-9]*.apk); SUBS=\$(ls /out/logicpacks-*-*.apk | grep -v "^\$P\$" | tr "\\n" " ")
    apk add -q --no-cache python3 py3-cryptography bash zsh fish >/dev/null
    echo "--- apk add without the signing key (must refuse)"
    if apk add -q --no-network "\$P" >/dev/null 2>&1; then echo "UNEXPECTED: unsigned/untrusted package accepted"; exit 1; fi
    echo "refused (UNTRUSTED signature), ok"
    cp /out/keys/*.rsa.pub /etc/apk/keys/
    snap() { find / -xdev \\( -path /proc -o -path /sys -o -path /dev -o -path /out -o -path /clash -o -path /tmp -o -path /root -o -path /home -o -path /lib/apk/db -o -path /var/cache -o -path /etc/apk/world -o -path /etc/passwd -o -path /etc/shadow -o -path /etc/group \\) -prune -o -print | sort; }
    adduser -D -s /bin/sh lpuser
    snap > /tmp/before
    echo "--- apk add (main + doc + completions)"; N=\$(apk add --no-network \$P \$SUBS 2>&1); printf "%s\\n" "\$N" | tail -4
    echo "--- provides: cmd:logicpacks, never cmd:lpc (cups-client provides that)"; apk info -P logicpacks | tee /tmp/prov
    grep -q "^cmd:logicpacks" /tmp/prov && ! grep -q "^cmd:lpc" /tmp/prov
    apk info -e logicpacks logicpacks-doc logicpacks-bash-completion logicpacks-zsh-completion logicpacks-fish-completion
    echo "--- lpc --version"; lpc --version; command -v lpc
    echo "--- logicpacks --version"; logicpacks --version
    echo "--- the lpc name-clash check (common/lpc_clash.py) agrees"; PYTHONPATH=/usr/lib/logicpacks python3 -B /clash/lpc_clash.py --json --root-path "" > /tmp/clash.json; cat /tmp/clash.json
    python3 -B -c "import json; d=json.load(open(\"/tmp/clash.json\")); assert d[\"clash\"] is False and d[\"user\"][\"first_kind\"] == \"logicpacks\", d"
    echo "--- as a normal user (login shell: /etc/profile.d/logicpacks.sh)"
    su -l lpuser -c "lpc --version"; su -l lpuser -c "lpc --help | head -3"
    W=\$(su -l lpuser -c "command -v lpc"); echo "user lpc is \$W"; [ "\$W" = /usr/lib/logicpacks/bin/lpc ]
    echo "--- completions + man"; ls /usr/share/bash-completion/completions/lpc /usr/share/zsh/site-functions/_lpc /usr/share/fish/vendor_completions.d/lpc.fish /usr/share/man/man1/lpc.1*
    bash -c ". /usr/share/bash-completion/completions/lpc && complete -p lpc"
    echo "--- self-update hint"; python3 -B -c "import json; d=json.load(open(\"/usr/lib/logicpacks/logicpacks-distro.json\")); assert d[\"manager\"] == \"apk\", d; print(d)"
    echo "--- apk audit (no changed package files after running lpc)"; A=\$(apk audit --system 2>&1 | grep -E "usr/lib/logicpacks|usr/bin/(lpc|logicpacks)|etc/profile.d/logicpacks" || true); [ -z "\$A" ] || { echo "\$A"; exit 1; }; echo "clean"
    echo "--- apk del"; apk del -q logicpacks logicpacks-doc logicpacks-bash-completion logicpacks-zsh-completion logicpacks-fish-completion
    snap > /tmp/after
    if ! diff /tmp/before /tmp/after; then echo "UNCLEAN: files left or removed by install/del (diff above)"; exit 1; fi
    [ ! -e /usr/lib/logicpacks ] && [ ! -e /usr/bin/lpc ] && [ ! -e /etc/profile.d/logicpacks.sh ] && echo "removed cleanly (no file left)"
    echo "--- cups-client first (its /usr/sbin/lpc is the printer tool), then apk add: the post-install clash note"
    apk add -q --no-cache cups-client >/dev/null; ls -l /usr/sbin/lpc
    N=\$(apk add --no-network "\$P" 2>&1) || { printf "%s\\n" "\$N"; echo "apk add failed with cups-client present"; exit 1; }; printf "%s\\n" "\$N"; printf "%s" "\$N" | grep -q "is another program called lpc" || { echo "MISSING: clash note"; exit 1; }
    W=\$(su -l lpuser -c "command -v lpc"); echo "user login shell lpc is \$W"; [ "\$W" = /usr/lib/logicpacks/bin/lpc ]
    su -l lpuser -c "lpc --version"
    R0=\$(sh -lc "command -v lpc"); echo "root login shell lpc is \$R0 (left alone)"; [ "\$R0" = /usr/sbin/lpc ]
    apk del -q logicpacks; [ -x /usr/sbin/lpc ] && [ ! -e /usr/lib/logicpacks ] && [ ! -e /usr/bin/lpc ] && echo "removed cleanly, the printer lpc kept"'
fi
echo BOX-APK-OK
EOF
  if [ $rc -eq 0 ]; then
    mkdir -p "$out/keys"
    scp -q "$H:$R/out/*.apk" "$out/"
    scp -q "$H:$R/out/keys/*.rsa.pub" "$out/keys/"
    ls -l "$out"/*.apk
  fi
  ssh "$H" "set -e; case $R in /var/lib/lpd-build/wf-distro-apk-[0-9]*) rm -rf $R ;; esac; echo removed $R"
  [ $rc -eq 0 ] || die "build host build/verify failed (exit $rc)" "$([ $rc -eq 3 ] && echo 3 || echo 1)"
}

case ${1:-} in
  render) shift; render "$@" ;;
  version) shift; apk_version "${1:?}" ;;
  apk) shift; cmd_apk "$@" ;;
  box) shift; cmd_box "$@" ;;
  -h|--help|"") awk 'NR == 1 { next } /^#/ { sub(/^# ?/, ""); print; next } { exit }' "$0"; [ -n "${1:-}" ] || exit 2 ;;
  *) die "unknown command $1 (version | render | apk | box)" 2 ;;
esac
