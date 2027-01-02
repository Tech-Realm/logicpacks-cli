#!/bin/sh
# lpc name-clash check, POSIX sh (sh, bash, dash, busybox ash). For deb/rpm postinst and installers: no Python needed.
# CUPS ships a printer command with the same name: /usr/sbin/lpc (macOS; Debian/Ubuntu cups-bsd; Fedora cups-client).
# It prints an `lpc>` prompt and reads stdin. Debian's root PATH has /usr/sbin before /usr/bin, so `sudo lpc` can hit it
# even when the user's PATH is fine. This finds every lpc on the user's and root's PATH, tells LogicPacks from CUPS/other
# (file path, script text, then `lpc --version` with stdin closed), and prints ONE plain line with a fix.
# Same logic and messages as lp/lpc/clash.py (tests/test_lpc_clash.py checks they agree).
#
#   lpc_clash_check.sh [--json] [--strict] [--path PATH] [--root-path PATH] [--no-run]
#   env: LPC_CLASH_USER_PATH, LPC_CLASH_ROOT_PATH override the PATHs checked.
# Exit: 0 always (postinst use); 14 (name_clash) with --strict when there is a clash; 2 on a bad flag.

set -f   # PATH entries are never globbed
FORMS="logicpacks lpc ... or python -m lp.lpc ..."
DEBIAN_SUPATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
DEBIAN_USER_PATH="/usr/local/bin:/usr/bin:/bin:/usr/local/games:/usr/games"
MAC_PATH="/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

opt_json=0
opt_strict=0
opt_run=1
user_path=""
user_set=0
root_path=""
root_set=0

usage() {
    cat <<'EOF'
usage: lpc_clash_check.sh [--json] [--strict] [--path PATH] [--root-path PATH] [--no-run]
Checks that `lpc` is LogicPacks lpc (not the CUPS /usr/sbin/lpc) in your PATH and in root's PATH.
  --json        one JSON object on stdout
  --strict      exit 14 (name_clash) when there is a clash (default: always exit 0, for package postinst scripts)
  --path        the user PATH to check (default: $PATH, or login.defs ENV_PATH when run as root)
  --root-path   root's PATH to check (default: login.defs ENV_SUPATH, or $PATH when run as root); "" skips it
  --no-run      do not run `lpc --version`; judge by file path and script text only
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --json) opt_json=1 ;;
        --strict) opt_strict=1 ;;
        --no-run) opt_run=0 ;;
        --timeout) [ $# -ge 2 ] || { echo "lpc_clash: bad argument --timeout" >&2; usage >&2; exit 2; }; shift ;;
        --path) [ $# -ge 2 ] || { echo "lpc_clash: bad argument --path" >&2; usage >&2; exit 2; }; user_path=$2; user_set=1; shift ;;
        --root-path) [ $# -ge 2 ] || { echo "lpc_clash: bad argument --root-path" >&2; usage >&2; exit 2; }; root_path=$2; root_set=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "lpc_clash: bad argument $1" >&2; usage >&2; exit 2 ;;
    esac
    shift
done

login_defs() {   # $1 = ENV_PATH | ENV_SUPATH -> value without PATH=, or nothing
    [ -r /etc/login.defs ] || return 0
    sed -n "s/^[[:space:]]*$1[[:space:]][[:space:]]*\(PATH=\)\{0,1\}\([^[:space:]]*\).*/\2/p" /etc/login.defs | sed -n 1p
}

is_root=0
[ "$(id -u 2>/dev/null)" = 0 ] && is_root=1
mac=0
[ "$(uname -s 2>/dev/null)" = Darwin ] && mac=1
def_user=$DEBIAN_USER_PATH
def_root=$DEBIAN_SUPATH
[ $mac = 1 ] && { def_user=$MAC_PATH; def_root=$MAC_PATH; }

if [ $user_set = 0 ]; then
    if [ -n "${LPC_CLASH_USER_PATH+x}" ]; then user_path=$LPC_CLASH_USER_PATH
    elif [ $is_root = 1 ]; then v=$(login_defs ENV_PATH); user_path=${v:-$def_user}
    else user_path=$PATH; fi
fi
if [ $root_set = 0 ]; then
    if [ -n "${LPC_CLASH_ROOT_PATH+x}" ]; then root_path=$LPC_CLASH_ROOT_PATH
    elif [ $is_root = 1 ]; then root_path=$PATH
    else v=$(login_defs ENV_SUPATH); root_path=${v:-$def_root}; fi
fi

NL='
'

# find_all PATH -> newline list of executable lpc files, PATH order, same physical dir only once
find_all() {
    _seen=""
    _out=""
    _oldifs=$IFS
    IFS=:
    for _d in $1; do
        IFS=$_oldifs
        [ -n "$_d" ] || continue
        _p="$_d/lpc"
        if [ -f "$_p" ] && [ -x "$_p" ]; then
            _real=$(cd -P "$_d" 2>/dev/null && pwd -P)/lpc
            case "$NL$_seen$NL" in
                *"$NL$_real$NL"*) ;;
                *) _seen="$_seen$NL$_real"; _out="$_out$_p$NL" ;;
            esac
        fi
    done
    IFS=$_oldifs
    printf '%s' "$_out"
}

# classify FILE -> "kind how" (kind: logicpacks|cups|other; how: script|version|path|unknown)
classify() {
    _f=$1
    _hb=$(dd if="$_f" bs=2 count=1 2>/dev/null)
    if [ "$_hb" = "#!" ] && sed -n '1,60p' "$_f" 2>/dev/null | grep -q -e 'lp\.lpc' -e 'logicpacks' -e 'LogicPacks'; then
        echo "logicpacks script"; return
    fi
    _ran=0
    _v=""
    if [ $opt_run = 1 ]; then
        if command -v timeout >/dev/null 2>&1; then
            _v=$(timeout 5 "$_f" --version </dev/null 2>&1 | sed -n '1,40p')
        else
            _v=$("$_f" --version </dev/null 2>&1 | sed -n '1,40p')
        fi
        _ran=1
    fi
    _first=$(printf '%s\n' "$_v" | sed -n '/[^[:space:]]/{p;q;}' | sed 's/^[[:space:]]*//')
    if printf '%s\n' "$_first" | grep -q '^lpc [0-9][0-9]*\.[0-9][^ ]* (binaries '; then
        echo "logicpacks version"; return
    fi
    if [ $_ran = 1 ]; then
        case "$_v" in
            *CUPS*|*"lpc>"*|*"?Invalid command"*|*"Commands may be abbreviated"*) echo "cups version"; return ;;
        esac
    fi
    _dir=$(cd -P "$(dirname "$_f")" 2>/dev/null && pwd -P)
    case "$_f" in /usr/sbin/lpc|/usr/bin/lpc|/sbin/lpc) echo "cups path"; return ;; esac
    case "$_dir" in */sbin) echo "cups path"; return ;; esac
    if [ $_ran = 1 ]; then echo "other version"; else echo "other unknown"; fi
}

jstr() {   # JSON string (or null for empty)
    if [ -z "$1" ]; then printf 'null'; return; fi
    printf '"%s"' "$(printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' -e 's/	/\\t/g')"
}

# scope PATH PREFIX: sets ${PREFIX}_first, _first_kind, _ours, _clash (0/1), _json
scope() {
    _list=$(find_all "$1")
    _sfirst=""
    _skind=""
    _sours=""
    _sfound=""
    _oldifs=$IFS
    IFS=$NL
    for _p in $_list; do
        IFS=$_oldifs
        set -- $(classify "$_p")
        _k=$1
        _h=$2
        [ -z "$_sfirst" ] && { _sfirst=$_p; _skind=$_k; }
        [ "$_k" = logicpacks ] && [ -z "$_sours" ] && _sours=$_p
        [ -n "$_sfound" ] && _sfound="$_sfound, "
        _sfound="$_sfound{\"how\": $(jstr "$_h"), \"kind\": $(jstr "$_k"), \"path\": $(jstr "$_p"), \"version\": null}"
    done
    IFS=$_oldifs
    _sclash=0
    [ -n "$_sfirst" ] && [ "$_skind" != logicpacks ] && _sclash=1
    _cj=false
    [ $_sclash = 1 ] && _cj=true
    _sjson="{\"clash\": $_cj, \"first\": $(jstr "$_sfirst"), \"first_kind\": $(jstr "$_skind"), \"found\": [$_sfound], \"ours\": $(jstr "$_sours")}"
}

what() { if [ "$1" = cups ]; then printf 'the CUPS printer command'; else printf 'not LogicPacks'; fi; }

fix_line() {   # fix_line first kind ours who(your|root)
    _o=$1; _k=$2; _u=$3; _w=$4
    if [ -n "$_u" ]; then
        if [ "$_w" = your ]; then
            printf 'lpc: %s comes first in your PATH (%s). Fix: alias lpc=%s (add it to your shell rc), or put %s before %s in PATH, or run %s' \
                "$_o" "$(what "$_k")" "$_u" "$(dirname "$_u")" "$(dirname "$_o")" "$FORMS"
        else
            printf "lpc: root's PATH finds %s first (%s), so \`sudo lpc\` is not LogicPacks. Fix: run sudo %s, or %s" \
                "$_o" "$(what "$_k")" "$_u" "$FORMS"
        fi
    elif [ "$_w" = your ]; then
        printf 'lpc: %s is %s and LogicPacks lpc is not on your PATH. Fix: run %s, or add the folder that holds LogicPacks lpc before %s in PATH' \
            "$_o" "$(what "$_k")" "$FORMS" "$(dirname "$_o")"
    else
        printf "lpc: root's PATH finds %s (%s) and no LogicPacks lpc. Fix: run %s" "$_o" "$(what "$_k")" "$FORMS"
    fi
}

scope "$user_path"
u_first=$_sfirst; u_kind=$_skind; u_ours=$_sours; u_clash=$_sclash; u_json=$_sjson
r_json=null; r_first=""; r_kind=""; r_ours=""; r_clash=0
if [ -n "$root_path" ] && [ "$root_path" != "$user_path" ]; then
    scope "$root_path"
    r_first=$_sfirst; r_kind=$_skind; r_ours=$_sours; r_clash=$_sclash; r_json=$_sjson
fi

any_ours=$u_ours
[ -z "$any_ours" ] && any_ours=$r_ours
root_counts=0
[ $r_clash = 1 ] && [ -n "$any_ours" ] && root_counts=1

if [ $u_clash = 1 ]; then
    msg=$(fix_line "$u_first" "$u_kind" "$u_ours" your)
elif [ $root_counts = 1 ]; then
    msg=$(fix_line "$r_first" "$r_kind" "$r_ours" root)
elif [ -n "$u_ours" ]; then
    msg="lpc: ok, $u_ours is LogicPacks lpc"
else
    msg="lpc: no lpc on PATH; run $FORMS"
fi

clash=0
{ [ $u_clash = 1 ] || [ $root_counts = 1 ]; } && clash=1
code=0
[ $opt_strict = 1 ] && [ $clash = 1 ] && code=14    # name_clash in lp/lpc/out.py (11 is timeout)

if [ $opt_json = 1 ]; then
    cj=false
    [ $clash = 1 ] && cj=true
    printf '{"clash": %s, "exit_code": %s, "message": %s, "ok": true, "root": %s, "user": %s}\n' \
        "$cj" "$code" "$(jstr "$msg")" "$r_json" "$u_json"
else
    printf '%s\n' "$msg"
fi
exit $code
