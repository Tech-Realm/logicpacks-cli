"""lp lab: course labs in your machine.

  lp lab setup <lesson>   download the lesson's setup into ~/labs/<lesson> (once)
  lp lab check <lesson>   run the lesson's check there: PASS (exit 0) or FAIL (exit 1), with the check's own hints

Lesson scripts are public files: <base>/<lesson>/setup.sh and <base>/<lesson>/check.sh, base
https://logicpacks.io/labs (LP_LAB_BASE overrides it). They run as you, in ~/labs/<lesson>; use them in a LogicPacks
machine or any Linux/macOS box you are happy to run course scripts on.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request

LESSON_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")


def base():
    return (os.environ.get("LP_LAB_BASE") or "https://logicpacks.io/labs").rstrip("/")


def fetch(lesson, name):
    url = "%s/%s/%s" % (base(), lesson, name)
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "logicpacks-lab"}), timeout=30) as r:
            body = r.read()
            ctype = r.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    if b"<html" in body[:400].lower() or "text/html" in ctype:
        return None   # a site's not-found page, not a script
    return body


def lesson_dir(lesson, make=True):
    d = os.path.join(os.path.expanduser("~"), "labs", lesson)
    if make:
        os.makedirs(d, exist_ok=True)
    return d


def no_lesson(lesson):
    return "no lesson called %s at %s (check the name your course gives; nothing was set up)" % (lesson, base())


def run_script(body, d, name):
    path = os.path.join(d, name)
    with open(path, "wb") as f:
        f.write(body)
    return subprocess.run(["bash", path], cwd=d, capture_output=True, text=True, timeout=600)


def cmd(a):
    lesson = a.lesson
    if not LESSON_RE.match(lesson or ""):
        print("lp: lesson names are lowercase letters, digits and dashes", file=sys.stderr)
        return 2
    d = lesson_dir(lesson, make=False)       # made only for a lesson that exists (a typo leaves no folder behind)
    out = {"lesson": lesson, "dir": d}
    if a.lcmd == "setup":
        done = os.path.join(d, ".lp-setup-done")
        if os.path.exists(done) and not a.force:
            out.update(ok=True, note="already set up")
        else:
            body = fetch(lesson, "setup.sh")
            if body is None and fetch(lesson, "check.sh") is None:     # neither script: there is no such lesson
                out.update(ok=False, result="NO SUCH LESSON", error=no_lesson(lesson))
            elif body is None:
                lesson_dir(lesson)
                out.update(ok=True, note="this lesson has no setup")
            else:
                r = run_script(body, lesson_dir(lesson), ".lp-setup.sh")
                out.update(ok=r.returncode == 0, output=(r.stdout + r.stderr)[-4000:])
            if out["ok"]:
                open(done, "w").close()
    else:
        body = fetch(lesson, "check.sh")
        if body is None:
            out.update(ok=False, result="NO CHECK", output="no check published for %s at %s" % (lesson, base()))
        else:
            r = run_script(body, lesson_dir(lesson), ".lp-check.sh")
            out.update(ok=r.returncode == 0, result="PASS" if r.returncode == 0 else "FAIL",
                       output=(r.stdout + r.stderr)[-4000:])
    if a.json:
        print(json.dumps(out, indent=1))
    else:
        if out.get("output"):
            print(out["output"].rstrip())
        if out.get("error"):
            print("lp: " + out["error"], file=sys.stderr)
        print(out.get("result") or ("ok: %s" % (out.get("note") or "set up in " + d) if out["ok"] else "setup failed"))
    return 0 if out["ok"] else 1


def add_parsers(sub):
    x = sub.add_parser("lab", help="course labs: lp lab setup|check <lesson> (PASS / FAIL)", description=__doc__,
                       formatter_class=argparse.RawDescriptionHelpFormatter)
    s = x.add_subparsers(dest="lcmd", required=True)
    for n, h in (("setup", "set the lesson up in ~/labs/<lesson> (once; --force to redo)"),
                 ("check", "check your work for the lesson: PASS or FAIL")):
        y = s.add_parser(n, help=h)
        y.add_argument("lesson")
        y.add_argument("--json", action="store_true")
        if n == "setup":
            y.add_argument("--force", action="store_true")
        y.set_defaults(fn=cmd)
