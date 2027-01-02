#!/bin/sh
# Runs INSIDE a clean Debian/Ubuntu container (as root), started by apt_e2e.py. Not for a real machine: it adds an apt
# source and installs/removes packages.
#
# The local apt repo is mounted read-only at /repo. Environment from apt_e2e.py:
#   EXPECT  ok      install V1 from the repo, check lpc/logicpacks for real, upgrade to V2, remove, purge
#           refuse  apt must refuse the package (python3-cryptography too old) and leave nothing installed
#           badsig  /repo's InRelease was changed after signing: apt must reject the repo and offer no logicpacks
#   V1 V2   Debian versions in the repo (V2 sorts after V1); PV1 PV2 the matching PEP 440 versions lpc prints
#   SIGNED  1: /repo is signed (InRelease + logicpacks-archive-keyring.gpg), used with signed-by; 0: [trusted=yes]
#
# Output: one "STEP <name> ok|fail <detail>" line per check, then "E2E_RESULT ok" or "E2E_RESULT fail <step>".
# Exit code 0 only when every step passed.
set -u
export DEBIAN_FRONTEND=noninteractive LC_ALL=C.UTF-8
LOG=${E2E_LOG:-/tmp/e2e.log}
: >"$LOG"

step_ok() { echo "STEP $1 ok ${2:-}"; }
die() {
    echo "STEP $1 fail ${2:-}"
    echo "---- last output ($1) ----"
    tail -n 25 "$LOG"
    echo "E2E_RESULT fail $1"
    exit 1
}
# run NAME CMD...: run CMD, output into $LOG, die on a non-zero exit
run() {
    name=$1
    shift
    if "$@" >>"$LOG" 2>&1; then step_ok "$name"; else die "$name" "exit $?: $*"; fi
}
# as_user CMD: run a shell command as the plain user "lpuser" (lpc is for people, not root), in its home
as_user() { su -s /bin/sh lpuser -c "cd ~ && $1"; }

for v in EXPECT V1 V2 PV1 PV2 SIGNED; do
    eval "val=\${$v:-}"
    [ -n "$val" ] || die env "$v is not set"
done
# never on a real machine: this script adds an apt source and installs/removes packages as root
[ -f /.dockerenv ] || [ -f /run/.containerenv ] || die container "not inside a container (no /.dockerenv): refusing to touch this system"
# shellcheck disable=SC1091
. /etc/os-release
step_ok os "$ID $VERSION_ID"

if [ "$SIGNED" = 1 ]; then
    [ -f /repo/dists/stable/InRelease ] || die repo "signed repo has no dists/stable/InRelease"
    cp /repo/logicpacks-archive-keyring.gpg /usr/share/keyrings/logicpacks.gpg || die repo "no keyring in /repo"
    echo "deb [signed-by=/usr/share/keyrings/logicpacks.gpg] file:/repo stable main" >/etc/apt/sources.list.d/logicpacks.list
else
    echo "deb [trusted=yes] file:/repo stable main" >/etc/apt/sources.list.d/logicpacks.list
fi
# apt verifies InRelease with gpgv (apt depends on it, so every image has it); a bad signature fails this step
if [ "$EXPECT" = badsig ]; then
    [ "$SIGNED" = 1 ] || die badsig-rejected "badsig needs a signed repo"
    apt-get update >>"$LOG" 2>&1
    grep -Eqi "BADSIG|signatures were invalid|is not signed|NO_PUBKEY" "$LOG" || die badsig-rejected "apt did not complain about the signature"
    cand=$(apt-cache policy logicpacks 2>/dev/null | sed -n 's/^ *Candidate: *//p')
    case "$cand" in "" | "(none)") ;; *) die badsig-rejected "apt offers logicpacks $cand from a repo with a bad signature" ;; esac
    step_ok badsig-rejected "no candidate"
    if apt-get install -y --no-install-recommends logicpacks >>"$LOG" 2>&1; then die badsig-no-install "installed from a bad repo"; fi
    [ ! -e /usr/bin/lpc ] || die badsig-no-install "/usr/bin/lpc exists"
    step_ok badsig-no-install
    echo "E2E_RESULT ok"
    exit 0
fi
run apt-update apt-get update
apt-cache policy logicpacks >>"$LOG" 2>&1
cand=$(apt-cache policy logicpacks 2>/dev/null | sed -n 's/^ *Candidate: *//p')
[ "$cand" = "$V2" ] || die candidate "apt sees candidate '$cand', want '$V2' (the newest version in the repo)"
step_ok candidate "$cand"

if [ "$EXPECT" = refuse ]; then
    if apt-get install -y --no-install-recommends "logicpacks=$V1" >>"$LOG" 2>&1; then
        die refused "apt installed logicpacks on $ID $VERSION_ID, but its python3-cryptography is too old"
    fi
    grep -q "python3-cryptography" "$LOG" || die refused "apt failed, but not because of python3-cryptography"
    step_ok refused "unmet python3-cryptography (>= 41)"
    if dpkg-query -W -f '${Status}' logicpacks 2>/dev/null | grep -q "install ok installed"; then
        die nothing-installed "logicpacks is installed after the refusal"
    fi
    [ ! -e /usr/bin/lpc ] || die nothing-installed "/usr/bin/lpc exists after the refusal"
    step_ok nothing-installed
    echo "E2E_RESULT ok"
    exit 0
fi

# ---- install V1 from the repo (the way a user does it: apt-get install, pulls python3 + python3-cryptography)
run install-v1 apt-get install -y --no-install-recommends "logicpacks=$V1"
st=$(dpkg-query -W -f '${Status} ${Version}' logicpacks 2>/dev/null)
[ "$st" = "install ok installed $V1" ] || die dpkg-status "$st"
step_ok dpkg-status "$st"
for f in /usr/bin/lpc /usr/bin/logicpacks; do [ -x "$f" ] || die files "$f missing or not executable"; done
[ -f /usr/lib/logicpacks/lp/lpc/main.py ] || die files "/usr/lib/logicpacks/lp/lpc/main.py missing"
step_ok files
ls -d /usr/lib/logicpacks/lp/__pycache__ >/dev/null 2>&1 || die postinst-compile "postinst did not byte-compile /usr/lib/logicpacks"
step_ok postinst-compile
dpkg --verify logicpacks >>"$LOG" 2>&1 || die dpkg-verify "installed files differ from md5sums"
step_ok dpkg-verify

useradd -m -s /bin/sh lpuser >>"$LOG" 2>&1 || die user "useradd failed"
# ---- the real commands, as a plain user, with the LogicPacks API switched off (it may not answer): they must work offline
out=$(as_user "LPC_OFFLINE=1 lpc --version --json" 2>>"$LOG") || die lpc-version "exit $?: $out"
echo "$out" | grep -q "\"version\":\"$PV1\"" || die lpc-version "want version $PV1, got: $out"
step_ok lpc-version "$out"
out=$(as_user "lpc --version" 2>>"$LOG") || die lpc-version-text "exit $?"
echo "$out" | grep -q "^lpc $PV1" || die lpc-version-text "$out"
step_ok lpc-version-text "$out"
out=$(as_user "logicpacks --version" 2>&1) || die logicpacks-version "exit $?: $out"
echo "$out" | grep -q "$PV1" || die logicpacks-version "want $PV1 in: $out"
step_ok logicpacks-version "$out"
out=$(as_user "LPC_OFFLINE=1 lpc agent-help --json" 2>>"$LOG") || die agent-help "exit $?"
echo "$out" | grep -q '"schema":"lpc-agent-help/1"' || die agent-help "no lpc-agent-help/1 schema in the output"
step_ok agent-help
# exit codes are part of the contract for agents: an unknown option is a usage error (2), one JSON object
out=$(as_user "lpc --no-such-flag --json" 2>/dev/null)
rc=$?
[ "$rc" = 2 ] || die exit-code "lpc --no-such-flag exited $rc, want 2"
echo "$out" | grep -q '"ok":false' || die exit-code "no JSON error object: $out"
step_ok exit-code "usage -> 2"
# spaces + notes (local first): make a space, write a note, find it again
out=$(as_user "LPC_OFFLINE=1 lpc spaces new e2e --json" 2>>"$LOG") || die spaces-new "exit $?: $out"
echo "$out" | grep -q '"ok":true' || die spaces-new "$out"
step_ok spaces-new
out=$(as_user "LPC_OFFLINE=1 lpc note new 'Apt e2e note' --space e2e --body 'installed from the local apt repo zebrafinch' --json" 2>>"$LOG") \
    || die note-new "exit $?: $out"
step_ok note-new
out=$(as_user "LPC_OFFLINE=1 lpc note search zebrafinch --json" 2>>"$LOG") || die note-search "exit $?: $out"
echo "$out" | grep -qi "apt e2e note\|apt-e2e-note" || die note-search "the new note is not in the hits: $out"
step_ok note-search
out=$(as_user "LPC_OFFLINE=1 lpc spaces ls --json" 2>>"$LOG") || die spaces-ls "exit $?: $out"
echo "$out" | grep -q "e2e" || die spaces-ls "$out"
step_ok spaces-ls
# cryptography must come from python3-cryptography (Depends), and lp must never pip-install its own copy
out=$(as_user "LP_NO_AUTO_DEPS=1 python3 -c \"import sys; sys.path.insert(0, '/usr/lib/logicpacks'); from lp import crypto; k = b'k' * 32; assert crypto.aead_open(k, crypto.aead_seal(k, b'x', b'a'), b'a') == b'x'; import cryptography; print(cryptography.__version__, cryptography.__file__)\"" 2>&1) \
    || die system-crypto "exit $?: $out"
case "$out" in */usr/lib/python3/dist-packages/*) ;; *) die system-crypto "cryptography not from the system: $out" ;; esac
step_ok system-crypto "$out"
[ ! -e /home/lpuser/.logicpacks/lib ] || die no-pip "lp installed its own libraries into ~/.logicpacks/lib"
step_ok no-pip

# ---- upgrade to V2 from the same repo (apt-get upgrade path users take)
run upgrade apt-get install -y --no-install-recommends logicpacks
st=$(dpkg-query -W -f '${Version}' logicpacks 2>/dev/null)
[ "$st" = "$V2" ] || die upgrade-version "installed $st, want $V2"
out=$(as_user "LPC_OFFLINE=1 lpc --version --json" 2>>"$LOG") || die upgrade-lpc "exit $?: $out"
echo "$out" | grep -q "\"version\":\"$PV2\"" || die upgrade-lpc "want $PV2 after the upgrade, got: $out"
step_ok upgrade-lpc "$out"
# the user's data stays across upgrades
as_user "LPC_OFFLINE=1 lpc note search zebrafinch --json" 2>>"$LOG" | grep -qi "apt e2e note\|apt-e2e-note" || die upgrade-data "note gone after upgrade"
step_ok upgrade-data

# ---- remove: dpkg files and the __pycache__ folders postinst made must all go
run remove apt-get remove -y logicpacks
[ ! -e /usr/bin/lpc ] || die remove-clean "/usr/bin/lpc still there"
[ ! -e /usr/bin/logicpacks ] || die remove-clean "/usr/bin/logicpacks still there"
if [ -e /usr/lib/logicpacks ]; then
    find /usr/lib/logicpacks | head -n 5 >>"$LOG"
    die remove-clean "/usr/lib/logicpacks still there after remove"
fi
step_ok remove-clean
run purge apt-get purge -y logicpacks
if dpkg-query -W -f '${Status}' logicpacks 2>/dev/null | grep -q installed; then die purge-gone "still known to dpkg"; fi
step_ok purge-gone
[ -d /home/lpuser/.logicpacks/ledgers ] || die user-data-kept "purge must not touch the user's ~/.logicpacks"
step_ok user-data-kept
echo "E2E_RESULT ok"
exit 0
