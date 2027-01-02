#!/bin/sh
# Runs INSIDE a clean Fedora container (as root), started by repo_e2e.py. Not for a real machine: it adds a dnf repo and
# installs/removes packages.
#
# The client side of the self-hosted yum/dnf repo, as a user sets it up: download logicpacks.repo from the served repo
# (gpgcheck=1, repo_gpgcheck=1, gpgkey=...), dnf install (dnf imports the key), use lpc, the publisher republishes in
# place (a new version, re-signed), dnf upgrade --refresh.
#
# Environment from repo_e2e.py:
#   EXPECT    ok        install RV1, check lpc, wait for the republish (/sync), upgrade to RV2, remove
#             badsig    repodata/repomd.xml was changed after signing: dnf must refuse the repo
#             wrongkey  repomd.xml is signed by a key that is not the gpgkey= key: dnf must refuse the repo
#             badpkg    metadata fine, but the package is signed by another key: dnf must refuse to install it
#   REPO_URL  logicpacks.repo as written by build_yum_repo.py
#   RV1 RV2   rpm versions (%{VERSION}); PV1 PV2 what lpc --version prints
#   SYNC      folder shared with repo_e2e.py (ok only): we create need-v2, it creates v2-ready after republishing
#
# Output: "STEP <name> ok|fail <detail>" per check, then "E2E_RESULT ok" or "E2E_RESULT fail <step>". Exit 0 = all passed.
set -u
export LC_ALL=C.UTF-8
LOG=${E2E_LOG:-/tmp/e2e.log}
: >"$LOG"

step_ok() { echo "STEP $1 ok ${2:-}"; }
die() {
    echo "STEP $1 fail ${2:-}"
    echo "---- last output ($1) ----"
    tail -n 30 "$LOG"
    echo "E2E_RESULT fail $1"
    exit 1
}
run() {
    name=$1
    shift
    if "$@" >>"$LOG" 2>&1; then step_ok "$name"; else die "$name" "exit $?: $*"; fi
}
as_user() { runuser -l lpuser -c "$1"; }
# rpm -q prints "package ... is not installed" on stdout: ask first, print the version only when it is there
installed() { if rpm -q logicpacks >/dev/null 2>&1; then rpm -q --qf '%{VERSION}' logicpacks; fi; }

for v in EXPECT REPO_URL RV1 RV2 PV1 PV2; do
    eval "val=\${$v:-}"
    [ -n "$val" ] || die env "$v is not set"
done
case "$EXPECT" in ok | badsig | wrongkey | badpkg) ;; *) die env "EXPECT must be ok, badsig, wrongkey or badpkg" ;; esac
[ -f /.dockerenv ] || [ -f /run/.containerenv ] || die container "not inside a container (no /.dockerenv): refusing to touch this system"
# shellcheck disable=SC1091
. /etc/os-release
step_ok os "$ID $VERSION_ID"

# ---- client setup, as documented
curl -fsSL "$REPO_URL" -o /etc/yum.repos.d/logicpacks.repo >>"$LOG" 2>&1 || die client-setup "cannot download $REPO_URL"
cat /etc/yum.repos.d/logicpacks.repo >>"$LOG"
grep -qx "repo_gpgcheck=1" /etc/yum.repos.d/logicpacks.repo || die client-setup "repo_gpgcheck=1 missing"
grep -qx "gpgcheck=1" /etc/yum.repos.d/logicpacks.repo || die client-setup "gpgcheck=1 missing"
grep -q "^gpgkey=http" /etc/yum.repos.d/logicpacks.repo || die client-setup "gpgkey= missing"
grep -qix "skip_if_unavailable=false" /etc/yum.repos.d/logicpacks.repo || die client-setup "skip_if_unavailable=False missing (dnf would skip a badly signed repo silently)"
step_ok client-setup

if [ "$EXPECT" = badsig ] || [ "$EXPECT" = wrongkey ]; then
    if dnf -y makecache --repo logicpacks >>"$LOG" 2>&1; then die "$EXPECT-rejected" "dnf accepted the repo metadata"; fi
    grep -Eqi "repomd.xml GPG signature verification error|Bad PGP signature|Signing key not found|signature" "$LOG" \
        || die "$EXPECT-rejected" "dnf failed, but not on the signature"
    step_ok "$EXPECT-rejected"
    # only our repo: the point is that it cannot install from it (and the Fedora mirrors are not needed for that)
    if dnf -y install --repo logicpacks logicpacks >>"$LOG" 2>&1; then die "$EXPECT-no-install" "installed from a bad repo"; fi
    [ -z "$(installed)" ] && [ ! -e /usr/lib/logicpacks ] || die "$EXPECT-no-install" "logicpacks is installed"
    step_ok "$EXPECT-no-install"
    echo "E2E_RESULT ok"
    exit 0
fi

run metadata dnf -y makecache --repo logicpacks
if [ "$EXPECT" = badpkg ]; then
    if dnf -y install logicpacks >>"$LOG" 2>&1; then die badpkg-refused "dnf installed a package signed by another key"; fi
    grep -Eqi "gpg|signature|openpgp|not signed|public key" "$LOG" || die badpkg-refused "dnf failed, but not on the package signature"
    step_ok badpkg-refused
    [ -z "$(installed)" ] && [ ! -e /usr/lib/logicpacks ] || die badpkg-no-install "logicpacks is installed"
    step_ok badpkg-no-install
    echo "E2E_RESULT ok"
    exit 0
fi

[ -n "${SYNC:-}" ] && [ -d "$SYNC" ] || die env "SYNC folder missing (ok mode needs it)"
run install dnf -y install logicpacks
v=$(installed)
[ "$v" = "$RV1" ] || die installed-v1 "installed '$v', want '$RV1'"
step_ok installed-v1 "$v"
# rpm 6 lists keys with rpmkeys --list; older rpm as gpg-pubkey pseudo-packages
keys=$( (rpmkeys --list 2>/dev/null; rpm -q gpg-pubkey --qf '%{SUMMARY}\n' 2>/dev/null) | tee -a "$LOG")
echo "$keys" | grep -qi "logicpacks" || die key-imported "the LogicPacks key is not in the rpm keyring"
step_ok key-imported
rpm -V logicpacks >>"$LOG" 2>&1 || die rpm-verify "installed files differ"
step_ok rpm-verify

command -v runuser >/dev/null 2>&1 || dnf -y -q install util-linux >>"$LOG" 2>&1 || die user "cannot install util-linux (runuser)"
useradd -m lpuser >>"$LOG" 2>&1 || die user "useradd failed"
out=$(as_user "LPC_OFFLINE=1 lpc --version --json" 2>>"$LOG") || die lpc-version "exit $?: $out"
echo "$out" | grep -q "\"version\":\"$PV1\"" || die lpc-version "want $PV1, got: $out"
step_ok lpc-version "$out"
w=$(as_user "command -v lpc")
[ "$w" = /usr/lib/logicpacks/bin/lpc ] || die lpc-path "a login shell runs '$w'"
step_ok lpc-path "$w"
out=$(as_user "LPC_OFFLINE=1 lpc agent-help --json" 2>>"$LOG") || die agent-help "exit $?"
echo "$out" | grep -q '"schema":"lpc-agent-help/1"' || die agent-help "no lpc-agent-help/1 schema"
step_ok agent-help
out=$(as_user "LPC_OFFLINE=1 lpc note new 'Repo e2e note' --body 'from the self-hosted dnf repo kingfisher' --json" 2>>"$LOG") \
    || die note-new "exit $?: $out"
step_ok note-new

: >"$SYNC/need-v2"
i=0
while [ ! -f "$SYNC/v2-ready" ]; do
    i=$((i + 1))
    [ $i -le 900 ] || die republish "no republish within 900 s"
    sleep 1
done
step_ok republish "$(cat "$SYNC/v2-ready" 2>/dev/null)"
run upgrade dnf -y upgrade --refresh logicpacks
v=$(installed)
[ "$v" = "$RV2" ] || die upgrade-version "installed '$v', want '$RV2'"
step_ok upgrade-version "$v"
out=$(as_user "LPC_OFFLINE=1 lpc --version --json" 2>>"$LOG") || die upgrade-lpc "exit $?: $out"
echo "$out" | grep -q "\"version\":\"$PV2\"" || die upgrade-lpc "want $PV2, got: $out"
step_ok upgrade-lpc "$out"
as_user "LPC_OFFLINE=1 lpc note search kingfisher --json" 2>>"$LOG" | grep -qi "repo e2e note\|repo-e2e-note" || die upgrade-data "note gone"
step_ok upgrade-data
dnf -q list --showduplicates --available logicpacks 2>/dev/null | grep -qF " $RV1-" || die old-version-kept "$RV1 no longer in the repo"
step_ok old-version-kept
run remove dnf -y remove logicpacks
[ -z "$(installed)" ] && [ ! -e /usr/lib/logicpacks ] && [ ! -e /etc/profile.d/logicpacks.sh ] || die remove-clean "files left after remove"
step_ok remove-clean
echo "E2E_RESULT ok"
exit 0
