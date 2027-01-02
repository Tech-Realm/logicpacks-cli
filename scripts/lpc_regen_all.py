#!/usr/bin/env python3
"""Regenerate every derived lpc file in one go, or (--check) prove none of them is stale.

    python3 scripts/lpc_regen_all.py            --write is the default: run every generator in place
    python3 scripts/lpc_regen_all.py --check    regenerate into a temp copy; exit 1 with a diff summary when the tree is stale
    python3 scripts/lpc_regen_all.py --list     print the steps, run nothing
    options: --root DIR (another checkout), --json (one JSON object on stdout), --only STEP[,STEP] (run some steps),
             --diff-lines N (diff lines shown per stale file in --check, default 12)

The steps, in order (each one only CALLS the generator its owner keeps; none is reimplemented here except the small
docs index block, which has no other owner):
    agent-help    python -m lp.lpc.cmd_agent_help --write     lp/lpc/llms.txt, lp/lpc/AGENTS-snippet.md
    cmdindex      scripts/gen_cmdindex.py                      lp/cmdindex.py (lp's lazy --help table)
    conv          scripts/sync_conv.py                         lp/_conv/* (copy of converter/; skipped where converter/ is absent)
    sdk-notebooks scripts/sdk_notebooks.py                     logicpacks/examples/*.ipynb (the lpc SDK's notebooks)
    man-completions install/distros/completions/gen.py         docs/lpc/man/lpc.1 + bash/zsh/fish/PowerShell completions
                  + gen_extra.py                              Nushell (lpc.nu) and Elvish (lpc.elv) completions
    quick-action  install/distros/integrations/macos/build_workflow.py   the macOS "Open with LogicPacks" Quick Action bundle
    aur-srcinfo   install/distros/aur/update_aur.py --srcinfo  AUR local files (man page, completions), sums, .SRCINFO
                  (the pure-Python .SRCINFO writer, proved against makepkg --printsrcinfo by the AUR helper; no docker, no network)
    docs          docs/lpc/tools/gen_exit_codes.py, scan_env.py --write, and the generated "Every page" block of docs/lpc/README.md
    parity-doc    scripts/parity_doc.py                        docs/parity/README.md (private tree only; skipped elsewhere)
    distro-meta   install/distros/meta.py write                 packaging files derived from install/distros/meta.json
A step whose generator is not in the tree is reported as skipped (not an error), so the script runs on any branch.

Not derived here: the completion/man TABLE in install/distros/completions/gen.py is kept by hand (its drift test is
tests/test_lpc_completions.py); this script regenerates the files from that table, it cannot add a missing flag to it.

Exit codes: 0 ok (written, or --check found nothing stale), 1 --check found stale files, 2 a generator failed, the
script itself crashed, or bad usage (with --json, every exit 2 still prints one {"ok": false, "error", "exit_code": 2}).
Standard library only. No network. Documented in docs/release/REGEN.md.
"""
import argparse
import difflib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# What the generators read and write, relative to the repo root: --check copies these into a temp tree, runs every step
# there and compares the same paths back. Anything a generator touches must be under one of these.
COPY = ("lp", "install", "docs/lpc", "snap", "scripts/gen_cmdindex.py", "pyproject.toml",
        "scripts/sync_conv.py", "converter/analyze.py", "converter/packgen.py", "converter/secretx.py",
        "scripts/sdk_notebooks.py", "logicpacks/examples",
        "scripts/parity_doc.py", "docs/parity")
IGNORE_DIRS = {"__pycache__", ".pytest_cache", ".mypy_cache"}
IGNORE_EXT = (".pyc", ".pyo")

README_REL = "docs/lpc/README.md"
INDEX_BEGIN = "<!-- regen:index begin (written by scripts/lpc_regen_all.py; do not edit by hand) -->"
INDEX_END = "<!-- regen:index end -->"


class StepFailed(Exception):
    pass


# ------------------------------------------------------------------------------------------------ steps

def _env(root):
    env = dict(os.environ)
    env["PYTHONPATH"] = root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env.pop("PYTHONSAFEPATH", None)  # -m must import lp from `root`, not an installed copy
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.setdefault("LPC_NO_INPUT", "1")
    for k in ("LPC_JSON",):  # a generator's own output format must not change under the caller's env
        env.pop(k, None)
    return env


def _run(root, argv, name):
    """Run one generator with the interpreter running this script, cwd = root. Raises StepFailed with its output."""
    p = subprocess.run([sys.executable] + argv, cwd=root, env=_env(root), stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, timeout=120)
    out = p.stdout.decode("utf-8", "replace")  # a generator's odd bytes never crash the runner
    if p.returncode != 0:
        tail = "\n".join(out.strip().splitlines()[-15:])
        raise StepFailed("%s: `%s` exited %d\n%s" % (name, " ".join(argv), p.returncode, tail))
    return out


def _have(root, *rels):
    return all(os.path.exists(os.path.join(root, r)) for r in rels)


def step_agent_help(root):
    if not _have(root, "lp/lpc/cmd_agent_help.py"):
        return None
    _run(root, ["-m", "lp.lpc.cmd_agent_help", "--write"], "agent-help")
    return "lp/lpc/llms.txt, lp/lpc/AGENTS-snippet.md"


def step_cmdindex(root):
    if not _have(root, "scripts/gen_cmdindex.py", "lp/cli.py"):
        return None
    _run(root, ["scripts/gen_cmdindex.py"], "cmdindex")
    return "lp/cmdindex.py"


def step_conv(root):
    if not _have(root, "scripts/sync_conv.py", "converter/analyze.py", "converter/packgen.py", "converter/secretx.py"):
        return None
    _run(root, ["scripts/sync_conv.py"], "conv")
    return "lp/_conv/*"


def step_sdk_notebooks(root):
    if not _have(root, "scripts/sdk_notebooks.py", "logicpacks"):
        return None
    _run(root, ["scripts/sdk_notebooks.py"], "sdk-notebooks")
    return "logicpacks/examples/*.ipynb"


def step_quick_action(root):
    if not _have(root, "install/distros/integrations/macos/build_workflow.py"):
        return None
    _run(root, ["install/distros/integrations/macos/build_workflow.py"], "quick-action")
    return "install/distros/integrations/macos/Open with LogicPacks.workflow/Contents/*"


def step_parity_doc(root):
    if not _have(root, "scripts/parity_doc.py", "docs/parity/features.json"):
        return None
    _run(root, ["scripts/parity_doc.py"], "parity-doc")
    return "docs/parity/README.md"


def step_man_completions(root):
    if not _have(root, "install/distros/completions/gen.py"):
        return None
    _run(root, ["install/distros/completions/gen.py"], "man-completions")
    if _have(root, "install/distros/completions/gen_extra.py"):     # Nushell + Elvish, from the same table
        _run(root, ["install/distros/completions/gen_extra.py"], "man-completions")
    return "docs/lpc/man/lpc.1, install/distros/completions/*"


def step_aur(root):
    if not _have(root, "install/distros/aur/update_aur.py"):
        return None
    aur = os.path.join(root, "install", "distros", "aur")
    _run(root, ["install/distros/aur/update_aur.py", "--srcinfo", "--aur-dir", aur, "--repo-root", root], "aur-srcinfo")
    return "install/distros/aur/*/.SRCINFO + PKGBUILD sums + local files"


def _title(path):
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                if line.startswith("# "):
                    return line[2:].strip()
    except OSError:
        pass
    return os.path.splitext(os.path.basename(path))[0]


def render_index(docs_dir):
    """The generated block: every page in docs/lpc (and its recipes/ and man/ folders), one line each, sorted."""
    lines = [INDEX_BEGIN, "## Every page", "",
             "Generated from the folder, so a new page is never missing here. Run `python3 scripts/lpc_regen_all.py`.", ""]
    for name in sorted(os.listdir(docs_dir)):
        if name.endswith(".md") and name != "README.md":
            lines.append("- [%s](%s): %s" % (name, name, _title(os.path.join(docs_dir, name)).replace("|", "/")))
    for sub, ext in (("recipes", ".py"), ("man", ".1")):
        d = os.path.join(docs_dir, sub)
        if os.path.isdir(d):
            for name in sorted(os.listdir(d)):
                if name.endswith(ext):
                    lines.append("- [%s/%s](%s/%s)" % (sub, name, sub, name))
    lines.append(INDEX_END)
    return "\n".join(lines) + "\n"


def write_index(root):
    """Put the generated block into docs/lpc/README.md: replace it between the markers, or append it once."""
    path = os.path.join(root, README_REL)
    with open(path, encoding="utf-8") as f:
        text = f.read()
    block = render_index(os.path.dirname(path))
    if INDEX_BEGIN in text and INDEX_END in text:
        a = text.index(INDEX_BEGIN)
        b = text.index(INDEX_END) + len(INDEX_END)
        rest = text[b:]
        new = text[:a] + block + (rest[1:] if rest.startswith("\n") else rest)
    elif INDEX_BEGIN in text or INDEX_END in text:
        raise StepFailed("docs: %s has only one of the regen:index markers; fix it by hand" % README_REL)
    else:
        new = text.rstrip("\n") + "\n\n" + block
    if new != text:
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(new)


def step_docs(root):
    done = []
    for tool, out in (("gen_exit_codes.py", "exit-codes.md"), ("scan_env.py", "env.md")):
        if _have(root, "docs/lpc/tools/" + tool):
            _run(root, ["docs/lpc/tools/" + tool, "--write"], "docs")
            done.append("docs/lpc/" + out)
    if _have(root, README_REL):
        write_index(root)
        done.append(README_REL + " (index block)")
    return ", ".join(done) or None


def step_meta(root):
    if not _have(root, "install/distros/meta.py", "install/distros/meta.json"):
        return None
    _run(root, ["install/distros/meta.py", "write"], "distro-meta")
    return "install/distros/* from meta.json"


STEPS = [
    ("agent-help", step_agent_help),
    ("cmdindex", step_cmdindex),
    ("conv", step_conv),
    ("sdk-notebooks", step_sdk_notebooks),
    ("man-completions", step_man_completions),
    ("quick-action", step_quick_action),
    ("aur-srcinfo", step_aur),
    ("docs", step_docs),
    ("parity-doc", step_parity_doc),
    ("distro-meta", step_meta),
]


def run_steps(root, only=None):
    """Run the steps in order in `root`. Returns [{"step", "status": ok|skipped, "wrote", "seconds"}]."""
    report = []
    for name, fn in STEPS:
        if only and name not in only:
            continue
        t = time.time()
        wrote = fn(root)
        report.append({"step": name, "status": "skipped" if wrote is None else "ok", "wrote": wrote or "",
                       "seconds": round(time.time() - t, 3)})
    return report


# ------------------------------------------------------------------------------------------------ check

def _files(base):
    """{relative path: absolute path} for every file under the COPY paths of `base`."""
    out = {}
    for rel in COPY:
        p = os.path.join(base, rel)
        if os.path.isfile(p):
            out[rel] = p
            continue
        for d, dirs, files in os.walk(p):
            dirs[:] = sorted(x for x in dirs if x not in IGNORE_DIRS)
            for f in files:
                if f.endswith(IGNORE_EXT):
                    continue
                full = os.path.join(d, f)
                out[os.path.relpath(full, base).replace(os.sep, "/")] = full
    return out


def _copy_tree(src, dst):
    for rel in COPY:
        s = os.path.join(src, rel)
        d = os.path.join(dst, rel)
        if os.path.isdir(s):
            shutil.copytree(s, d, symlinks=True, ignore=shutil.ignore_patterns(*IGNORE_DIRS, *("*" + e for e in IGNORE_EXT)))
        elif os.path.isfile(s):
            os.makedirs(os.path.dirname(d), exist_ok=True)
            shutil.copy2(s, d)


def _read_bytes(p):
    with open(p, "rb") as f:
        return f.read()


def _same(a, b, crlf_blind):
    if a == b:
        return True
    # Windows: a checkout with core.autocrlf has CRLF text and a generator may write CRLF (text mode); git stores both as
    # LF, so only a difference beyond line endings is a real one there. Elsewhere a CRLF file is a real change.
    return crlf_blind and a is not None and b is not None and a.replace(b"\r\n", b"\n") == b.replace(b"\r\n", b"\n")


def compare(root, fresh, diff_lines=12, crlf_blind=None):
    """Stale files: what regenerating in `fresh` changed, added or removed against `root`."""
    if crlf_blind is None:
        crlf_blind = os.name == "nt"
    old = _files(root)
    new = _files(fresh)
    stale = []
    for rel in sorted(set(old) | set(new)):
        a = _read_bytes(old[rel]) if rel in old else None
        b = _read_bytes(new[rel]) if rel in new else None
        if _same(a, b, crlf_blind):
            continue
        kind = "changed" if a is not None and b is not None else ("missing" if a is None else "removed")
        entry = {"path": rel, "kind": kind, "added": 0, "removed": 0, "diff": []}
        try:
            al = (a or b"").decode("utf-8").splitlines()
            bl = (b or b"").decode("utf-8").splitlines()
            diff = list(difflib.unified_diff(al, bl, "a/" + rel, "b/" + rel, n=1, lineterm=""))
            entry["added"] = sum(1 for x in diff if x.startswith("+") and not x.startswith("+++"))
            entry["removed"] = sum(1 for x in diff if x.startswith("-") and not x.startswith("---"))
            if not entry["added"] and not entry["removed"]:
                entry["diff"] = ["(only line endings or the final newline differ)"]
            else:
                entry["diff"] = diff[2:2 + diff_lines] + (["... (%d more lines)" % (len(diff) - 2 - diff_lines)]
                                                           if len(diff) - 2 > diff_lines else [])
        except UnicodeDecodeError:
            entry["diff"] = ["(binary file differs)"]
        stale.append(entry)
    return stale


def check(root, only=None, diff_lines=12):
    tmp = tempfile.mkdtemp(prefix="lpc-regen-check-")
    try:
        fresh = os.path.join(tmp, "tree")
        os.makedirs(fresh)
        _copy_tree(root, fresh)
        steps = run_steps(fresh, only)
        return steps, compare(root, fresh, diff_lines)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------------------------------------ main

class _UsageError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message):  # raise instead of printing and exiting, so --json can report it as JSON
        raise _UsageError(message)


def _fail(as_json, mode, msg):
    if as_json:
        out = {"ok": False, "error": msg, "exit_code": 2}
        if mode:
            out["mode"] = mode
        print(json.dumps(out))
    else:
        print("lpc_regen_all: " + msg, file=sys.stderr)
    return 2


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    ap = _Parser(description=__doc__.split("\n")[0])
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--write", action="store_true", help="run every generator in place (the default)")
    g.add_argument("--check", action="store_true", help="regenerate into a temp copy; exit 1 when the tree is stale")
    g.add_argument("--list", action="store_true", help="print the steps and exit")
    ap.add_argument("--root", default=ROOT, help="the checkout to work on (default: this one)")
    ap.add_argument("--only", default="", help="comma-separated step names (default: all)")
    ap.add_argument("--diff-lines", type=int, default=12, help="diff lines shown per stale file with --check")
    ap.add_argument("--json", action="store_true", help="print one JSON object on stdout")
    try:
        a = ap.parse_args(argv)
    except SystemExit as e:  # --help
        return 0 if e.code in (0, None) else 2
    except _UsageError as e:
        if "--json" not in argv:
            ap.print_usage(sys.stderr)
        return _fail("--json" in argv, None, "usage: %s" % e)
    root = os.path.abspath(a.root)
    names = [n for n, _f in STEPS]
    only = [x.strip() for x in a.only.split(",") if x.strip()] or None
    bad = [x for x in (only or []) if x not in names]
    if bad or not os.path.isdir(root):
        msg = ("unknown step %s (steps: %s)" % (", ".join(bad), ", ".join(names))) if bad else "no such folder %s" % root
        print(json.dumps({"ok": False, "error": msg, "exit_code": 2}) if a.json else "lpc_regen_all: " + msg,
              file=sys.stdout if a.json else sys.stderr)
        return 2
    if a.list:
        if a.json:
            print(json.dumps({"ok": True, "steps": names, "exit_code": 0}))
        else:
            print("\n".join(names))
        return 0
    mode = "check" if a.check else "write"
    t0 = time.time()
    try:
        if mode == "check":
            steps, stale = check(root, only, a.diff_lines)
        else:
            steps, stale = run_steps(root, only), []
    except (StepFailed, subprocess.TimeoutExpired, OSError) as e:
        return _fail(a.json, mode, str(e))
    except Exception as e:  # a crash of this script is exit 2, never 1 (1 means "stale")
        return _fail(a.json, mode, "internal error: %s: %s" % (type(e).__name__, e))
    code = 1 if stale else 0
    secs = round(time.time() - t0, 2)
    if a.json:
        print(json.dumps({"ok": not stale, "mode": mode, "root": root, "seconds": secs, "steps": steps,
                          "stale": stale, "exit_code": code}, sort_keys=True))
        return code
    for s in steps:
        print("%-16s %-7s %5.2fs  %s" % (s["step"], s["status"], s["seconds"], s["wrote"]))
    if mode == "write":
        print("regenerated in %.2fs" % secs)
        return 0
    if not stale:
        print("up to date (%.2fs): every derived file matches its generator" % secs)
        return 0
    print("\nSTALE: %d file(s) differ from what the generators make:" % len(stale))
    for e in stale:
        print("  %-8s %s  (+%d -%d)" % (e["kind"], e["path"], e["added"], e["removed"]))
    for e in stale:
        print("\n--- %s (%s)" % (e["path"], e["kind"]))
        for line in e["diff"]:
            print("    " + line)
    print("\nfix: python3 scripts/lpc_regen_all.py   (then commit the changed files)")
    return 1


if __name__ == "__main__":
    sys.exit(main())
