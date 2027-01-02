# logicpacks.spec: template. build_rpm.sh fills @VERSION@ (rpm form), @PYVERSION@ (the wheel's version) and @RELEASE@;
# never edit them by hand. `build_rpm.sh render 1.0.48rc1` prints the filled spec.
# noarch: the package ships the py3-none-any wheel unpacked in /usr/lib/logicpacks, the /usr/bin/logicpacks wrapper and
# lpc in /usr/lib/logicpacks/bin (NOT /usr/bin: Fedora's cups-client has /usr/bin/lpc, the printer tool) with
# /etc/profile.d/logicpacks.sh + fish vendor_conf.d putting it first on PATH; the native lpws/m70 binaries are fetched by
# lpc itself (sha256-checked) on first use. Name/Summary/License/URL/Requires/%%description/%%post come from
# install/distros/meta.json via install/distros/meta.py write.

%global debug_package %{nil}
%global lpdir %{_prefix}/lib/logicpacks
# Private copy of the package: bytecode compiled once in %install (not by the brp step), no auto Requires/Provides from it, keep its shebangs.
%global __brp_python_bytecompile %{nil}
%global __requires_exclude_from ^%{lpdir}/.*$
%global __provides_exclude_from ^%{lpdir}/.*$
%global __brp_mangle_shebangs_exclude_from ^%{lpdir}/.*$

Name:           logicpacks
Version:        @VERSION@
Release:        @RELEASE@%{?dist}
Summary:        LogicPacks lpc: local workspaces, coding agent, image and video gen in one CLI
License:        Apache-2.0
URL:            https://logicpacks.io
Source0:        logicpacks-@PYVERSION@-py3-none-any.whl
Source1:        lp_rpm_install.py
Source2:        logicpacks-extras.tar.gz
BuildArch:      noarch

BuildRequires:  python3 >= 3.9
Requires:       python3 >= 3.9
Requires:       python3-cryptography >= 41

%description
lpc opens a LogicPacks workspace for any folder on your own machine, like `code .`:
multiplayer coding, Creative Studio (image and video gen), terminal, Jupyter and Python,
GPU rent and connect, deploy and share links. `lpc login` links a LogicPacks account for
credits; your own AI keys work without one. The logicpacks command (the LogicPacks CLI
and Python SDK) is included.

%prep
rm -rf extras
mkdir -p extras
tar -xzf %{SOURCE2} -C extras

%build
# nothing to build: a pure Python wheel

%install
python3 %{SOURCE1} --wheel %{SOURCE0} --root %{buildroot} --libdir %{lpdir} --bindir %{_bindir} \
  --extras extras --filelist %{_builddir}/%{name}.files
# ship the bytecode for this distro's python (owned by the package, so rpm -V stays clean and rpm -e leaves nothing)
python3 -m compileall -q -j0 -d %{lpdir} %{buildroot}%{lpdir}

%check
PYTHONPATH=%{buildroot}%{lpdir} python3 -B -s -c "import lp, sys; assert lp.__version__ == '@PYVERSION@', lp.__version__"
test -s %{buildroot}%{lpdir}/logicpacks-distro.json

%post
# >>> rpm-post (written by install/distros/meta.py: the lpc name-clash note)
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
        _lcc_d=${_lcc_rest%%%%:*}
        _lcc_rest=${_lcc_rest#*:}
        [ -n "$_lcc_d" ] || continue
        _lcc_f="${_lcc_d%%/}/lpc"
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
_lcc_rc=0
lpc_clash_check "/usr/local/bin:/usr/bin:/usr/local/sbin:/usr/sbin" || _lcc_rc=$?
if [ "$_lcc_rc" = 1 ]; then
    echo "logicpacks: note: $LPC_CLASH_FIRST is another program called lpc (usually the CUPS printer tool; printing still uses it)." >&2
    echo "logicpacks: new login shells run LogicPacks' lpc first: /etc/profile.d/logicpacks.sh puts /usr/lib/logicpacks/bin first on PATH (root shells are left alone)." >&2
    echo "logicpacks: in a shell that is already open, run /usr/lib/logicpacks/bin/lpc or: export PATH=/usr/lib/logicpacks/bin:\$PATH" >&2
elif [ "$_lcc_rc" = 2 ]; then
    echo "logicpacks: lpc is in /usr/lib/logicpacks/bin. Open a new login shell (/etc/profile.d/logicpacks.sh adds it to PATH) or run: export PATH=/usr/lib/logicpacks/bin:\$PATH" >&2
fi
exit 0
# <<< rpm-post

%files -f %{_builddir}/%{name}.files

%changelog
* Thu Dec 31 2026 TechRealm <security@logicpacks.io> - @VERSION@-@RELEASE@
- lpc and logicpacks from the logicpacks @PYVERSION@ wheel
