#!/bin/sh
# The one lpc name-clash check. Other programs are called lpc too: the CUPS printer tool is /usr/sbin/lpc on
# Debian/Ubuntu (cups-bsd, lprng) and macOS, and /usr/bin/lpc on Arch (cups) and Fedora (cups-client). When one of
# them comes first on PATH, typing `lpc` runs the printer tool (it exits 0 and prints "not implemented").
#
# install/distros/meta.py copies the function block below (between the >>> and <<< lines) into the deb postinst, the
# rpm %post, the AUR .install file and install/install.sh. Edit it HERE, then run: python3 install/distros/meta.py write
#
# Standalone: sh clash-check.sh [--path PATHLIST] [--json]
#   exit 0 = the lpc that runs is LogicPacks, 1 = another lpc runs first (named on stderr), 2 = no lpc on that PATH,
#   3 = usage error. It never runs any lpc: it reads each file and calls it LogicPacks when it mentions logicpacks or
#   lp.lpc.main (uv/pipx/pip launchers and the distro wrappers all do; the printer tool does not).

# >>> lpc-clash-check (copied from install/distros/clash-check.sh by install/distros/meta.py; edit it there)
lpc_clash_check() {
    # lpc_clash_check [PATHLIST]: walk PATHLIST (default $PATH) in order and find the first executable lpc.
    # Sets LPC_CLASH_FIRST (that file, or empty) and LPC_CLASH_OTHERS (non-LogicPacks lpc files, space separated).
    # Returns 0 when the first lpc is LogicPacks, 1 when another lpc comes first, 2 when there is no lpc at all.
    LPC_CLASH_FIRST=""
    LPC_CLASH_OTHERS=""
    _lcc_rc=2
    _lcc_seen=" "
    _lcc_rest="${1-$PATH}:"
    while [ -n "$_lcc_rest" ]; do
        _lcc_d=${_lcc_rest%%:*}
        _lcc_rest=${_lcc_rest#*:}
        [ -n "$_lcc_d" ] || continue
        _lcc_f="${_lcc_d%/}/lpc"
        if [ ! -f "$_lcc_f" ] || [ ! -x "$_lcc_f" ]; then continue; fi
        _lcc_r=$(readlink -f "$_lcc_f" 2>/dev/null) || _lcc_r=""
        [ -n "$_lcc_r" ] || _lcc_r=$_lcc_f
        case "$_lcc_seen" in *" $_lcc_r "*) continue ;; esac
        _lcc_seen="$_lcc_seen$_lcc_r "
        if grep -qiE 'logicpacks|lp[.]lpc[.]main' "$_lcc_r" 2>/dev/null; then
            [ -n "$LPC_CLASH_FIRST" ] || { LPC_CLASH_FIRST=$_lcc_f; _lcc_rc=0; }
        else
            LPC_CLASH_OTHERS="$LPC_CLASH_OTHERS${LPC_CLASH_OTHERS:+ }$_lcc_f"
            [ -n "$LPC_CLASH_FIRST" ] || { LPC_CLASH_FIRST=$_lcc_f; _lcc_rc=1; }
        fi
    done
    return $_lcc_rc
}
# <<< lpc-clash-check

_lcc_usage() {
    sed -n '9,12p' "$0" | sed 's/^# \{0,1\}//' >&2
    exit 3
}

_lcc_json_str() {
    printf '"%s"' "$(printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g')"
}

_lcc_main() {
    _path=${PATH-}
    _json=0
    while [ $# -gt 0 ]; do
        case "$1" in
            --path) [ $# -ge 2 ] || _lcc_usage; _path=$2; shift 2 ;;
            --json) _json=1; shift ;;
            -h|--help) _lcc_usage ;;
            *) echo "clash-check: unknown option $1" >&2; _lcc_usage ;;
        esac
    done
    _rc=0
    lpc_clash_check "$_path" || _rc=$?
    if [ "$_json" = 1 ]; then
        _others=""
        for _o in $LPC_CLASH_OTHERS; do _others="$_others${_others:+, }$(_lcc_json_str "$_o")"; done
        case $_rc in 0) _state=logicpacks ;; 1) _state=other ;; *) _state=none ;; esac
        printf '{"ok": %s, "state": "%s", "first": %s, "others": [%s]}\n' \
            "$([ "$_rc" = 0 ] && echo true || echo false)" "$_state" "$(_lcc_json_str "$LPC_CLASH_FIRST")" "$_others"
    else
        case $_rc in
            0) echo "lpc: $LPC_CLASH_FIRST is LogicPacks and runs first.${LPC_CLASH_OTHERS:+ Other lpc (not LogicPacks, come later): $LPC_CLASH_OTHERS}" ;;
            1) echo "lpc: \`lpc\` runs $LPC_CLASH_FIRST, which is not LogicPacks (usually the CUPS printer tool; leave it, printing uses it). Put LogicPacks' folder first on PATH, or call it by its full path." >&2 ;;
            *) echo "lpc: no lpc on this PATH." >&2 ;;
        esac
    fi
    return $_rc
}

# Run as a script (also under another name ending in clash-check.sh: the smoke matrix copies it to
# /tmp/lpc-clash-check.sh, which printed nothing while this matched only the exact name). Sourced, it only defines.
case "${0##*/}" in
    *clash-check.sh|*clash-check) _lcc_main "$@"; exit $? ;;
esac
