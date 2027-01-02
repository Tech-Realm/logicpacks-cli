#!/usr/bin/env python3
"""Turn distro matrix results into one Markdown table (stdlib only).

  table.py ROWS.jsonl ... [--smoke DIR]... [--json]

ROWS.jsonl: one JSON object per line with distro, artifact, install, version, uninstall, clash, ok, note (run_matrix.sh
writes them; rows for rpm / snap / choco runs are written in the same shape). --smoke DIR reads the per-distro JSON files
smoke/run_smoke.sh wrote (<distro>.json, not summary.json). Prints the table (or --json: {"ok", "rows"}).
Exit 0 when every row is ok, 1 when a row failed, 2 on bad input.
"""
import json
import os
import sys

COLUMNS = ("distro", "artifact", "install", "version", "uninstall", "clash", "result")


class Bad(Exception):
    pass


def read_rows(path):
    rows = []
    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except ValueError as e:
                raise Bad("%s:%d: not JSON (%s)" % (path, n, e))
            if not isinstance(r, dict) or "distro" not in r or "ok" not in r:
                raise Bad("%s:%d: a row needs at least distro and ok" % (path, n))
            rows.append(r)
    return rows


def smoke_rows(folder):
    """Rows from run_smoke.sh per-distro results: the wheel installed the way that distro's quick start says."""
    rows = []
    for name in sorted(os.listdir(folder)):
        if not name.endswith(".json") or name == "summary.json":
            continue
        with open(os.path.join(folder, name), encoding="utf-8") as f:
            r = json.load(f)
        checks = {c["name"]: c for c in r.get("checks", [])}
        failed = [c["name"] for c in r.get("checks", []) if not c.get("ok")]
        version = checks.get("version", {}).get("detail", "")
        rows.append({
            "distro": "%s (%s)" % (r.get("base_image", r.get("base", "?")), r.get("distro", name[:-5])),
            "artifact": "wheel, %s" % r.get("method", "?"),
            "install": "ok" if checks.get("install", {}).get("ok") else "FAILED",
            "version": version.split("\n")[0][:60],
            "uninstall": "container removed (smoke)",
            "clash": checks.get("clash", {}).get("detail", "")[:80],
            "ok": bool(r.get("ok")),
            "note": ("failed: " + ", ".join(failed)) if failed else _doctor_note(checks.get("doctor", {}).get("detail", "")),
        })
    return rows


def _doctor_note(detail):
    if "not answering" in detail:
        return "lpc doctor --json offline: says plainly the API is not answering"
    return "lpc doctor --json: " + detail[:80]


def cell(v):
    return str(v if v not in (None, "") else "-").replace("|", "\\|").replace("\n", " ")


def render(rows):
    out = ["| " + " | ".join(COLUMNS) + " |", "|" + "---|" * len(COLUMNS)]
    for r in rows:
        result = "green" if r.get("ok") else "RED"
        if r.get("note"):
            result += ": " + str(r["note"])
        out.append("| " + " | ".join(cell(r.get(c)) for c in COLUMNS[:-1]) + " | " + cell(result) + " |")
    return "\n".join(out) + "\n"


def main(argv):
    files, smoke, as_json = [], [], False
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--json":
            as_json = True
        elif a == "--smoke":
            if i + 1 >= len(argv):
                print("table: --smoke needs a folder", file=sys.stderr)
                return 2
            smoke.append(argv[i + 1])
            i += 1
        elif a in ("-h", "--help"):
            print(__doc__.strip())
            return 0
        else:
            files.append(a)
        i += 1
    if not files and not smoke:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    try:
        rows = []
        for f in files:
            rows += read_rows(f)
        for d in smoke:
            rows += smoke_rows(d)
    except (OSError, Bad, ValueError) as e:
        if as_json:
            print(json.dumps({"ok": False, "error": str(e), "exit_code": 2}))
        else:
            print("table: %s" % e, file=sys.stderr)
        return 2
    ok = bool(rows) and all(r.get("ok") for r in rows)
    if as_json:
        print(json.dumps({"ok": ok, "rows": rows}, indent=1))
    else:
        sys.stdout.write(render(rows))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
