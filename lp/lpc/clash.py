"""Is the `lpc` people type really LogicPacks lpc? (task cups-lpc-clash)

CUPS ships a printer-control command with the same name: /usr/sbin/lpc on macOS and on Debian/Ubuntu/Fedora when
cups-bsd / cups-client is installed. It prints an `lpc>` prompt and reads stdin, so a person who types `lpc .` and gets
that prompt thinks lpc is broken. Debian's root PATH also has /usr/sbin before /usr/bin, so `sudo lpc` can hit CUPS even
when the user's own PATH is fine.

detect() walks a PATH (the user's and root's), finds every `lpc`, tells LogicPacks from CUPS/other (by file path, by
the script text, then by `lpc --version` output with stdin closed and a timeout), and returns a result with ONE plain
fix line: an alias, a PATH order, or the always-available `logicpacks lpc` / `python -m lp.lpc` forms.

Used by: install/distros/common/lpc_clash.py (CLI wrapper, --json/--strict), the POSIX twin lpc_clash_check.sh (distro
postinst; no Python needed), and `lpc doctor` (M0: call detect() and show result["message"] when result["clash"]).
Stdlib only and no lp imports, so it also runs from a source tree or a bare copy.

Exit codes of main(): 0 always (postinst use), 14 (name_clash) with --strict when there is a clash, 2 on a bad flag.
"""
import json
import os
import re
import subprocess
import sys

STRICT_EXIT = 14        # = out.EXIT["name_clash"] (11 is timeout); literal: this file imports nothing from lp
IS_WIN = os.name == "nt"

# root's default PATH when we are not root and cannot ask (Debian/Ubuntu login.defs ENV_SUPATH; Fedora is the same order
# for sbin-before-bin). macOS root gets /etc/paths order (/usr/bin before /usr/sbin).
DEBIAN_SUPATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"   # lpc-posix-ok: a POSIX PATH (CUPS clash check)
DEBIAN_USER_PATH = "/usr/local/bin:/usr/bin:/bin:/usr/local/games:/usr/games"   # lpc-posix-ok: a POSIX PATH (CUPS clash check)
MAC_PATH = "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"   # lpc-posix-ok: a POSIX PATH (CUPS clash check)

CUPS_PATHS = ("/usr/sbin/lpc", "/usr/bin/lpc", "/sbin/lpc")   # lpc-posix-ok: the CUPS clash only exists on POSIX; on Windows these paths never match
OUR_MARKERS = (b"lp.lpc", b"logicpacks", b"LogicPacks")
OUR_VERSION = re.compile(r"^lpc \d+\.\d+\S* \(binaries ")
CUPS_SIGNS = ("CUPS", "lpc>", "?Invalid command", "Commands may be abbreviated")
FORMS = "logicpacks lpc ... or python -m lp.lpc ..."


def _names():
    if not IS_WIN:
        return ["lpc"]
    exts = [e.lower() for e in (os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD").split(";") if e]
    return ["lpc" + e for e in exts]


def _read_head(p, n=65536):
    try:
        with open(p, "rb") as f:
            return f.read(n)
    except OSError:
        return b""


def _run_version(p, timeout):
    """`<p> --version` with stdin closed: LogicPacks prints "lpc X (binaries Y)"; CUPS says --version is not
    implemented, or prints its `lpc>` prompt and exits on EOF. Returns (text or None)."""
    try:
        r = subprocess.run([p, "--version"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=timeout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return (r.stdout or b"")[:4096].decode("utf-8", "replace")


def classify(p, run=True, timeout=5.0):
    """-> {"path", "kind": logicpacks|cups|other, "how": path|script|version|unknown, "version": str|None}"""
    real = os.path.realpath(p)
    head = _read_head(real)
    text_script = head[:2] == b"#!" or (IS_WIN and real.lower().endswith((".bat", ".cmd")))
    if any(m in head for m in OUR_MARKERS) and (text_script or b"lp.lpc.main" in head):
        return {"path": p, "kind": "logicpacks", "how": "script", "version": None}
    out = _run_version(p, timeout) if run else None
    first = (out or "").strip().splitlines()[0] if (out or "").strip() else ""
    if first and OUR_VERSION.match(first):
        return {"path": p, "kind": "logicpacks", "how": "version", "version": first}
    if out is not None and any(s in out for s in CUPS_SIGNS):
        return {"path": p, "kind": "cups", "how": "version", "version": None}
    if p in CUPS_PATHS or real in CUPS_PATHS or os.path.dirname(real).endswith("/sbin"):   # lpc-posix-ok: the CUPS clash only exists on POSIX; on Windows these paths never match
        return {"path": p, "kind": "cups", "how": "path", "version": None}
    return {"path": p, "kind": "other", "how": "version" if out is not None else "unknown", "version": None}


def find_all(path_env):
    """Every executable `lpc` on path_env, in PATH order, first hit per dir, duplicates (same real file) dropped."""
    seen, hits = set(), []
    for d in (path_env or "").split(os.pathsep):
        if not d:
            continue
        for n in _names():
            p = os.path.join(d, n)
            if os.path.isfile(p) and os.access(p, os.X_OK):   # lpc-posix-ok: the CUPS clash only exists on POSIX; on Windows these paths never match
                key = os.path.realpath(p)
                if key not in seen:
                    seen.add(key)
                    hits.append(p)
                break
    return hits


def _login_defs(key):
    try:
        with open("/etc/login.defs") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and parts[0] == key:
                    v = parts[1]
                    return v[5:] if v.startswith("PATH=") else v
    except OSError:
        pass
    return None


def default_paths(env=None):
    """(user PATH, root PATH) to check. Overrides: LPC_CLASH_USER_PATH / LPC_CLASH_ROOT_PATH. As root (a postinst) the
    current PATH is root's and the user's comes from login.defs; as a user it is the other way round."""
    env = os.environ if env is None else env
    cur = env.get("PATH", "")
    mac = sys.platform == "darwin"
    is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    user = env.get("LPC_CLASH_USER_PATH")
    root = env.get("LPC_CLASH_ROOT_PATH")
    if user is None:
        user = (_login_defs("ENV_PATH") or (MAC_PATH if mac else DEBIAN_USER_PATH)) if is_root else cur
    if root is None:
        root = cur if is_root else (_login_defs("ENV_SUPATH") or (MAC_PATH if mac else DEBIAN_SUPATH))
    if IS_WIN:
        root = ""       # no CUPS, no separate root PATH worth checking
    return user, root


def _scope(path_env, run, timeout):
    hits = [classify(p, run=run, timeout=timeout) for p in find_all(path_env)]
    ours = [h for h in hits if h["kind"] == "logicpacks"]
    first = hits[0] if hits else None
    return {
        "first": first["path"] if first else None,
        "first_kind": first["kind"] if first else None,
        "ours": ours[0]["path"] if ours else None,
        "clash": bool(first and first["kind"] != "logicpacks"),
        "found": hits,
    }


def _what(kind):
    return "the CUPS printer command" if kind == "cups" else "not LogicPacks"


def _fix(sc, who):
    """One plain line for one scope (who = "your" or "root's")."""
    other, kind, ours = sc["first"], sc["first_kind"], sc["ours"]
    if ours:
        d_ours, d_other = os.path.dirname(ours), os.path.dirname(other)
        if who == "your":
            return ("lpc: %s comes first in your PATH (%s). Fix: alias lpc=%s (add it to your shell rc), or put %s "
                    "before %s in PATH, or run %s" % (other, _what(kind), ours, d_ours, d_other, FORMS))
        return ("lpc: root's PATH finds %s first (%s), so `sudo lpc` is not LogicPacks. Fix: run sudo %s, or %s"
                % (other, _what(kind), ours, FORMS))
    if who == "your":
        return ("lpc: %s is %s and LogicPacks lpc is not on your PATH. Fix: run %s, or add the folder that holds "
                "LogicPacks lpc before %s in PATH" % (other, _what(kind), FORMS, os.path.dirname(other)))
    return "lpc: root's PATH finds %s (%s) and no LogicPacks lpc. Fix: run %s" % (other, _what(kind), FORMS)


def detect(user_path=None, root_path=None, run=True, timeout=5.0, env=None):
    """The check. M0's `lpc doctor` calls this: show result["message"] when result["clash"] is true.
    -> {"ok": True, "clash": bool, "message": str, "user": scope, "root": scope|None}"""
    du, dr = default_paths(env)
    user_path = du if user_path is None else user_path
    root_path = dr if root_path is None else root_path
    user = _scope(user_path, run, timeout)
    root = _scope(root_path, run, timeout) if root_path and root_path != user_path else None
    if user["clash"]:
        msg = _fix(user, "your")
    elif root and root["clash"] and (root["ours"] or user["ours"]):
        msg = _fix(root, "root's")
    elif user["ours"]:
        msg = "lpc: ok, %s is LogicPacks lpc" % user["ours"]
    else:
        msg = "lpc: no lpc on PATH; run %s" % FORMS
    # root's PATH only counts as a clash when LogicPacks lpc is installed somewhere (else there is nothing to shadow)
    root_clash = bool(root and root["clash"] and (root["ours"] or user["ours"]))
    return {"ok": True, "clash": bool(user["clash"] or root_clash), "message": msg, "user": user, "root": root}


USAGE = """usage: lpc_clash [--json] [--strict] [--path PATH] [--root-path PATH] [--no-run] [--timeout SEC]
Checks that `lpc` is LogicPacks lpc (not the CUPS /usr/sbin/lpc) in your PATH and in root's PATH.
  --json        one JSON object on stdout
  --strict      exit 14 (name_clash) when there is a clash (default: always exit 0, for package postinst scripts)
  --path        the user PATH to check (default: $PATH, or login.defs ENV_PATH when run as root)
  --root-path   root's PATH to check (default: login.defs ENV_SUPATH, or $PATH when run as root); "" skips it
  --no-run      do not run `lpc --version`; judge by file path and script text only
"""


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    opts = {"json": False, "strict": False, "path": None, "root": None, "run": True, "timeout": 5.0}
    i = 0
    try:
        while i < len(argv):
            a = argv[i]
            if a == "--json":
                opts["json"] = True
            elif a == "--strict":
                opts["strict"] = True
            elif a == "--no-run":
                opts["run"] = False
            elif a in ("--path", "--root-path", "--timeout"):
                i += 1
                v = argv[i]
                if a == "--path":
                    opts["path"] = v
                elif a == "--root-path":
                    opts["root"] = v
                else:
                    opts["timeout"] = float(v)
            elif a in ("-h", "--help"):
                sys.stdout.write(USAGE)
                return 0
            else:
                raise ValueError(a)
            i += 1
    except (IndexError, ValueError) as e:
        sys.stderr.write("lpc_clash: bad argument %s\n%s" % (e, USAGE))
        return 2
    r = detect(opts["path"], opts["root"], run=opts["run"], timeout=opts["timeout"])
    code = STRICT_EXIT if (opts["strict"] and r["clash"]) else 0
    r["exit_code"] = code
    if opts["json"]:
        sys.stdout.write(json.dumps(r, sort_keys=True) + "\n")
    else:
        sys.stdout.write(r["message"] + "\n")
    return code


if __name__ == "__main__":
    sys.exit(main())
