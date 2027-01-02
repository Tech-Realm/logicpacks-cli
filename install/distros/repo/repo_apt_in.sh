#!/bin/sh
# Runs INSIDE a clean Debian/Ubuntu container (as root), started by repo_e2e.py. Not for a real machine: it adds an apt
# source and installs/removes packages.
#
# The client side of the self-hosted apt repo, the way a user sets it up: download the keyring and the source file over
# HTTP from the served repo (the README's snippet), apt-get update, install, use lpc, then the publisher republishes in
# place (a new version, re-signed) and the client upgrades with plain apt-get update + upgrade.
#
# Environment from repo_e2e.py:
#   EXPECT    ok        install V1, check lpc, wait for the republish (/sync), upgrade to V2, remove, purge
#             badsig    the repo's InRelease was changed after signing: apt must reject it, nothing installable
#             wrongkey  the repo is signed by a key that is not the client's keyring: apt must reject it
#   KEY_URL   the public keyring (binary) to put in /usr/share/keyrings/logicpacks-archive-keyring.gpg
#   SRC_URL   logicpacks.list or logicpacks.sources as written by build_apt_repo.py; SRC_KIND list|sources
#   V1 V2     Debian versions (the repo has V1 first, V2 after the republish); PV1 PV2 what lpc --version prints
#   SYNC      folder shared with repo_e2e.py (ok only): we create need-v2, it creates v2-ready after republishing
#
# Output: "STEP <name> ok|fail <detail>" per check, then "E2E_RESULT ok" or "E2E_RESULT fail <step>". Exit 0 = all passed.
set -u
export DEBIAN_FRONTEND=noninteractive LC_ALL=C.UTF-8
LOG=${E2E_LOG:-/tmp/e2e.log}
: >"$LOG"
KEYRING=/usr/share/keyrings/logicpacks-archive-keyring.gpg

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
as_user() { su -s /bin/sh lpuser -c "cd ~ && $1"; }
candidate() { apt-cache policy logicpacks 2>/dev/null | sed -n 's/^ *Candidate: *//p'; }

for v in EXPECT KEY_URL SRC_URL SRC_KIND V1 V2 PV1 PV2; do
    eval "val=\${$v:-}"
    [ -n "$val" ] || die env "$v is not set"
done
case "$EXPECT" in ok | badsig | wrongkey) ;; *) die env "EXPECT must be ok, badsig or wrongkey" ;; esac
case "$SRC_KIND" in list | sources) ;; *) die env "SRC_KIND must be list or sources" ;; esac
[ -f /.dockerenv ] || [ -f /run/.containerenv ] || die container "not inside a container (no /.dockerenv): refusing to touch this system"
# shellcheck disable=SC1091
. /etc/os-release
step_ok os "$ID $VERSION_ID"

# ---- client setup, as documented (curl is not in the slim images: install it from the distro first)
run client-tools sh -c "apt-get update -qq && apt-get install -y -qq --no-install-recommends curl ca-certificates"
curl -fsSL "$KEY_URL" -o "$KEYRING" >>"$LOG" 2>&1 || die client-setup "cannot download the keyring $KEY_URL"
curl -fsSL "$SRC_URL" -o "/etc/apt/sources.list.d/logicpacks.$SRC_KIND" >>"$LOG" 2>&1 || die client-setup "cannot download $SRC_URL"
cat "/etc/apt/sources.list.d/logicpacks.$SRC_KIND" >>"$LOG"
grep -qi "signed-by[=:] *$KEYRING" "/etc/apt/sources.list.d/logicpacks.$SRC_KIND" || die client-setup "source file has no signed-by $KEYRING"
grep -q "trusted=yes" "/etc/apt/sources.list.d/logicpacks.$SRC_KIND" && die client-setup "source file says trusted=yes"
step_ok client-setup "$SRC_KIND"

if [ "$EXPECT" != ok ]; then
    apt-get update >>"$LOG" 2>&1
    if [ "$EXPECT" = badsig ]; then
        grep -Eqi "BADSIG|signatures were invalid|bad signature" "$LOG" || die "$EXPECT-rejected" "apt did not report a bad signature"
    else
        grep -Eqi "NO_PUBKEY|public key is not available|not signed|Missing key|signed by a key that is not" "$LOG" \
            || die "$EXPECT-rejected" "apt did not report an unknown signing key"
    fi
    cand=$(candidate)
    case "$cand" in "" | "(none)") ;; *) die "$EXPECT-rejected" "apt offers logicpacks $cand from a badly signed repo" ;; esac
    step_ok "$EXPECT-rejected" "no candidate"
    if apt-get install -y --no-install-recommends logicpacks >>"$LOG" 2>&1; then die "$EXPECT-no-install" "installed from a bad repo"; fi
    [ ! -e /usr/bin/lpc ] || die "$EXPECT-no-install" "/usr/bin/lpc exists"
    step_ok "$EXPECT-no-install"
    echo "E2E_RESULT ok"
    exit 0
fi

[ -n "${SYNC:-}" ] && [ -d "$SYNC" ] || die env "SYNC folder missing (ok mode needs it)"
apt-get update >>"$LOG" 2>&1 || die apt-update "apt-get update failed"
if grep -Ei "^(W|E): .*(logicpacks|signature|NO_PUBKEY)" "$LOG" >/dev/null; then die apt-update "apt warned about the repo"; fi
step_ok apt-update
cand=$(candidate)
[ "$cand" = "$V1" ] || die candidate-v1 "candidate '$cand', want '$V1' (only V1 is published yet)"
step_ok candidate-v1 "$cand"
run install apt-get install -y --no-install-recommends logicpacks
st=$(dpkg-query -W -f '${Status} ${Version}' logicpacks 2>/dev/null)
[ "$st" = "install ok installed $V1" ] || die dpkg-status "$st"
step_ok dpkg-status "$st"
dpkg --verify logicpacks >>"$LOG" 2>&1 || die dpkg-verify "installed files differ from md5sums"
step_ok dpkg-verify

useradd -m -s /bin/sh lpuser >>"$LOG" 2>&1 || die user "useradd failed"
out=$(as_user "LPC_OFFLINE=1 lpc --version --json" 2>>"$LOG") || die lpc-version "exit $?: $out"
echo "$out" | grep -q "\"version\":\"$PV1\"" || die lpc-version "want $PV1, got: $out"
step_ok lpc-version "$out"
out=$(as_user "LPC_OFFLINE=1 lpc agent-help --json" 2>>"$LOG") || die agent-help "exit $?"
echo "$out" | grep -q '"schema":"lpc-agent-help/1"' || die agent-help "no lpc-agent-help/1 schema"
step_ok agent-help
out=$(as_user "LPC_OFFLINE=1 lpc note new 'Repo e2e note' --body 'from the self-hosted apt repo kingfisher' --json" 2>>"$LOG") \
    || die note-new "exit $?: $out"
step_ok note-new

# ---- the publisher adds V2 to the same served folder and re-signs; the client only runs apt-get update + upgrade
: >"$SYNC/need-v2"
i=0
while [ ! -f "$SYNC/v2-ready" ]; do
    i=$((i + 1))
    [ $i -le 900 ] || die republish "no republish within 900 s"
    sleep 1
done
step_ok republish "$(cat "$SYNC/v2-ready" 2>/dev/null)"
apt-get update >>"$LOG" 2>&1 || die update-v2 "apt-get update after the republish failed"
cand=$(candidate)
[ "$cand" = "$V2" ] || die update-v2 "candidate '$cand' after the republish, want '$V2'"
step_ok update-v2 "$cand"
run upgrade apt-get upgrade -y
st=$(dpkg-query -W -f '${Version}' logicpacks 2>/dev/null)
[ "$st" = "$V2" ] || die upgrade-version "installed $st, want $V2"
out=$(as_user "LPC_OFFLINE=1 lpc --version --json" 2>>"$LOG") || die upgrade-lpc "exit $?: $out"
echo "$out" | grep -q "\"version\":\"$PV2\"" || die upgrade-lpc "want $PV2, got: $out"
step_ok upgrade-lpc "$out"
as_user "LPC_OFFLINE=1 lpc note search kingfisher --json" 2>>"$LOG" | grep -qi "repo e2e note\|repo-e2e-note" || die upgrade-data "note gone"
step_ok upgrade-data
# the older version stays installable from the pool (downgrade path for a bad release)
apt-cache madison logicpacks 2>/dev/null | grep -q " $V1 " || die old-version-kept "$V1 is no longer in the repo"
step_ok old-version-kept
run remove apt-get purge -y logicpacks
[ ! -e /usr/bin/lpc ] && [ ! -e /usr/lib/logicpacks ] || die remove-clean "files left after purge"
step_ok remove-clean
echo "E2E_RESULT ok"
exit 0
