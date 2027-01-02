"""JSON Schemas for every `lpc ... --json` output: docs/lpc/schemas/<command>[.<sub>].schema.json.

Two sources, merged:
  * the SPEC dicts (lp/lpc/spec.py TABLE + each lp/lpc/cmd_<name>.py SPEC, as `lpc agent-help --json` gives them): the fields a
    command documents in "json" (and mail's "subcommand_json"), with their descriptions (x-spec);
  * observed outputs: every command and sub-command run for real, offline (python -m lp.lpc.main, a temp HOME per run, the
    socket guard tests/netguard on, the LogicPacks API at a closed port or the fake API tests/fakes/fake_lp_api.py), so each
    field gets the JSON types it really has and the fields every success carries become required.

Each schema file: if "ok" is true the success object, else lpc's error object ({ok: false, error: {code, message, hint?}, exit_code, command}, the same in
every file, out.EXIT's names and codes).
The success object is open and lenient on purpose, because offline runs never see every code path (a real deploy, a signed-in
account, a running server): additionalProperties is true (a newer lpc may add fields; "x-strict-properties" lists the known ones,
schema_check.py --strict reports the rest), every observed field also allows null, integers are typed number, a field only ever
seen as null has no type constraint, and "required" is only "ok" plus SPEC fields every success printed in 2+ scenarios. A form
no offline run saw succeed is marked "x-unverified": true (its fields come from the SPEC alone). "x-drift" lists where the output disagrees with the SPEC (findings for the command's
owner): not_in_spec = fields a success prints that its SPEC does not document; spec_not_seen (command files only) = SPEC fields
no offline run printed (often fine: they need a sign-in, a key or a rented box).
help.schema.json covers `lpc CMD [SUB] --help --json`; error.schema.json is the error object alone; index.json lists the files.

Usage (run from the repo root):
  python docs/lpc/tools/gen_schemas.py                    observe (runs every form, ~1-2 min, offline) and write the schemas
  python docs/lpc/tools/gen_schemas.py --observe OBS.json only observe, write the observations
  python docs/lpc/tools/gen_schemas.py --from OBS.json    write the schemas from saved observations (tests/test_lpc_json_schemas.py
                                                          prints them between LPC-SCHEMA-OBS markers when it goes red)
  python docs/lpc/tools/gen_schemas.py --check            the static checks only (files vs SPEC), exit 1 with the problems
Stdlib only.
"""
import base64
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import zlib
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
SCHEMAS = os.path.join(REPO, "docs", "lpc", "schemas")
GUARD_DIR = os.path.join(REPO, "tests", "netguard")
DRAFT = "https://json-schema.org/draft/2020-12/schema"
ID = "urn:logicpacks:lpc:schemas:"      # a name, not a URL: the files live in the repo (docs/lpc/schemas), nothing serves them
ENVELOPE = {"ok", "command", "exit_code"}
OBS_BEGIN, OBS_END = "LPC-SCHEMA-OBS-BEGIN", "LPC-SCHEMA-OBS-END"

if REPO not in sys.path:
    sys.path.insert(0, REPO)


def _load_check():
    spec = importlib.util.spec_from_file_location("lpc_schema_check", os.path.join(HERE, "schema_check.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


check = _load_check()


def _matrix():
    """The per-command run table and helpers of tests/lpc_e2e/test_e2e_command_matrix.py (one source for "the safest real run")."""
    from tests.lpc_e2e import test_e2e_command_matrix as M
    return M


# ------------------------------------------------------------------ forms and files
def form_file(form):
    """"whoami" -> whoami.schema.json, "keys add" -> keys.add.schema.json."""
    parts = form.split(" ", 1)
    name = parts[0] if len(parts) == 1 else parts[0] + "." + parts[1].replace(" ", "-")
    return name + ".schema.json"


def agent_help(env=None):
    """`lpc agent-help --json` as a dict (the SPEC of every registered command)."""
    r = subprocess.run([sys.executable, "-m", "lp.lpc.main", "agent-help", "--json"], cwd=REPO, env=env,
                       capture_output=True, text=True, timeout=120)
    if r.returncode:
        raise RuntimeError("lpc agent-help --json failed: %s" % r.stderr[-1000:])
    return json.loads(r.stdout)


def forms_of(specs, commands):
    out = []
    for c in commands:
        out.append((c, [c]))
        for sub in (specs.get(c) or {}).get("subcommands") or {}:
            out.append(("%s %s" % (c, sub), [c] + sub.split()))
    return out


def _split_top(text):
    """"items: [{a, b}], total, page" -> ["items: [{a, b}]", "total", "page"] (commas at depth 0 only)."""
    parts, depth, cur = [], 0, ""
    for ch in text:
        if ch in "[{(":
            depth += 1
        elif ch in "]})":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    parts.append(cur)
    return [p.strip() for p in parts if p.strip()]


def spec_fields(spec, sub=None):
    """{field: description} a form documents: the command's "json", plus mail-style "subcommand_json" for the sub."""
    fields = dict(spec.get("json") or {}) if isinstance(spec.get("json"), dict) else {}
    sj = spec.get("subcommand_json") or {}
    if sub is not None and isinstance(sj, dict):
        for key, text in sj.items():
            subs = [s.strip() for s in key.split("|")]
            if sub in subs or any(s.split(" ")[0] == sub for s in subs):
                for part in _split_top(str(text)):
                    name = part.split(":", 1)[0].split(" ", 1)[0].strip()
                    if name.isidentifier():
                        fields.setdefault(name, part)
    return fields


# ------------------------------------------------------------------ observing
def _guard_env(env, log):
    env = dict(env)
    parts = [p for p in (env.get("PYTHONPATH") or REPO).split(os.pathsep) if p and p != GUARD_DIR]
    env["PYTHONPATH"] = os.pathsep.join([GUARD_DIR] + parts)
    env["LPC_NETGUARD_LOG"] = log
    env["LPC_NETGUARD_SITE"] = GUARD_DIR
    return env


def _rec(form, scenario, argv, r, kind="run"):
    return {"form": form, "scenario": scenario, "kind": kind, "argv": argv, "rc": r["rc"],
            "out": r["out"], "err": r["err"][-600:]}


def observe(workers=None, log=None):
    """Run every form offline in every scenario: {"forms": [...], "runs": [{form, scenario, kind, argv, rc, out, err}],
    "netguard": [blocked attempts]}. kind: run (the command's own output), usage (a bogus option), help (--help --json)."""
    M = _matrix()
    m = M.Matrix()
    own_log = log is None
    if own_log:
        fd, log = tempfile.mkstemp(prefix="lpc-schemas-netguard-", suffix=".log")
        os.close(fd)
    runs, lock = [], threading.Lock()

    def env_of(name, **extra):
        return _guard_env(m.env(name, **extra), log)

    def add(rec):
        with lock:
            runs.append(rec)

    try:
        forms = m.forms()
        jobs = []

        def run_form(form, scenario):
            spec = M.RUN[form]
            spec = spec if isinstance(spec, dict) else {"argv": spec}
            name = "%s-%s" % (scenario, form.replace(" ", "_"))
            proj = m.folder(name)
            extra = dict(spec.get("env") or {})
            if scenario == "offline-key":
                extra["LOGICPACKS_API_KEY"] = M.FAKE_KEY
            env = env_of(name, **extra)
            fill = lambda a: [x.replace("{dir}", proj) for x in a]          # noqa: E731
            for pre in spec.get("pre") or []:
                M._run(fill(pre), env, proj)
            argv = fill(spec["argv"]) + ["--json"]
            r = M._run(argv, env, proj)
            for after in spec.get("after") or []:
                M._run(fill(after), env, proj)
            if form.split(" ")[0] in M.NEEDS_NATIVE or form == "init":
                M._run(["stop", "--all"], env, proj)
            add(_rec(form, scenario, [a.replace(proj, "{dir}") for a in argv], r))

        def run_usage(form, words):
            argv = words + [M.BOGUS, "--json"]
            add(_rec(form, "usage", argv, M._run(argv, env_of("usage"), m.tmp), kind="usage"))

        def run_help(form, words):
            argv = words + ["--help", "--json"]
            add(_rec(form, "help", argv, M._run(argv, env_of("help"), m.tmp), kind="help"))

        for form, words in forms:
            if form in M.RUN and form != "stop":
                jobs.append(lambda f=form: run_form(f, "offline"))
                if form in M.SIGNED_IN:
                    jobs.append(lambda f=form: run_form(f, "offline-key"))
            if form not in M.FREE_TEXT:
                jobs.append(lambda f=form, w=words: run_usage(f, w))
            jobs.append(lambda f=form, w=words: run_help(f, w))
        jobs.append(lambda: [add(r) for r in _observe_fake_api(M, m, env_of)])
        jobs.append(lambda: [add(r) for r in _observe_extra(M, m, env_of)])
        last = [lambda: run_form("stop", "offline")] if "stop" in M.RUN else []
        with ThreadPoolExecutor(workers or M.WORKERS) as ex:
            list(ex.map(lambda j: j(), jobs))
        for j in last:                                   # `stop --all` after the rest, like the matrix
            j()
        blocked = []
        try:
            with open(log) as f:
                blocked = [json.loads(x) for x in f if x.strip()]
        except (OSError, ValueError):
            pass
        # `lpc doctor` exists to probe the network (its DNS/443 rows, lp/lpc/netprobe.py): the guard refused those lookups and
        # the rows say offline, which is the output we want. Any other attempt still fails the run.
        blocked = [b for b in blocked if not ("doctor" in (b.get("argv") or [])[1:2] and b.get("what") in ("lookup", "connect"))]
        return {"forms": [f for f, _w in forms], "runs": sorted(runs, key=lambda r: (r["form"], r["scenario"], r["kind"])),
                "netguard": blocked}
    finally:
        m.close()
        if own_log:
            try:
                os.unlink(log)
            except OSError:
                pass


FAKE_RUNS = [   # (form, argv) run signed in against the fake LogicPacks API, in this order, in one HOME ({home} = that HOME)
    ("whoami", ["whoami"]),
    ("credits", ["credits"]),
    ("gen", ["gen", "image", "--models"]),
    ("gen image", ["gen", "image", "a red square", "-o", "{home}/red.png"]),
    ("gen video", ["gen", "video", "waves", "-o", "{home}/waves.mp4"]),
    ("gpu prices", ["gpu", "prices", "RTX4090"]),
    ("gpu ls", ["gpu", "ls"]),
    ("spaces ls", ["spaces", "ls"]),
    ("note ls", ["note", "ls"]),
    ("init", ["init", "{home}/proj", "--no-open"]),
    ("spaces claim", ["spaces", "claim"]),
]
FAKE_DOWN_RUNS = [("whoami", ["whoami"]), ("credits", ["credits"]), ("logout", ["logout"])]


def _observe_fake_api(M, m, env_of):
    """login (device flow, approved by the fake), then FAKE_RUNS, then the API down: FAKE_DOWN_RUNS. Scenario "fake-api" / "fake-down"."""
    from tests.fakes.fake_lp_api import UNSET, start_fake_api
    recs = []
    with start_fake_api("ok", video_polls=0, account_vault_keys=True) as api:
        env = env_of("fakeapi")
        for k in UNSET:
            env.pop(k, None)
        env.update(api.env)
        home = env["HOME"]
        os.makedirs(os.path.join(home, "proj"), exist_ok=True)
        with open(os.path.join(home, "proj", "index.html"), "w") as f:
            f.write("<!doctype html><title>schemas</title>\n")
        argv = ["login", "--no-open", "--json"]
        p = subprocess.Popen([sys.executable, "-m", "lp.lpc.main"] + argv, cwd=home, env=env, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            api.wait_for("POST", "/v1/web/access/device/start", timeout=60)
            api.approve(wait=5)
            out, err = p.communicate(timeout=60)
        except Exception as e:                  # noqa: BLE001 - recorded, the test reports it
            p.kill()
            out, err = p.communicate()
            err = "%s\n%s" % (err, e)
        recs.append(_rec("login", "fake-api", argv, {"rc": p.returncode, "out": out, "err": err}))
        fill = lambda a: [x.replace("{home}", home) for x in a]                # noqa: E731
        for form, a in FAKE_RUNS:
            argv = fill(a) + ["--json"]
            recs.append(_rec(form, "fake-api", [x.replace(home, "{home}") for x in argv], M._run(argv, env, home)))
        M._run(["stop", "--all"], env, home)
        api.set_mode("down")
        for form, a in FAKE_DOWN_RUNS:
            argv = fill(a) + ["--json"]
            recs.append(_rec(form, "fake-down", argv, M._run(argv, env, home)))
    return recs


EXTRA_KEY = "sk-" + "schemastest" + "0123456789abcdef"      # made up; the file vault of a temp HOME, never checked (--no-check)


def _lpc(argv, env, cwd, stdin_text=None, first_line=False, timeout=60):
    """One lpc run: {rc, out, err}. first_line: a foreground server; read its first stdout line, then stop it."""
    p = subprocess.Popen([sys.executable, "-m", "lp.lpc.main"] + argv, cwd=cwd, env=env,
                         stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
    if not first_line:
        try:
            out, err = p.communicate(stdin_text, timeout=timeout)
        except subprocess.TimeoutExpired:
            p.kill()
            out, err = p.communicate()
        return {"rc": p.returncode, "out": out, "err": err}
    got = {}
    th = threading.Thread(target=lambda: got.setdefault("line", p.stdout.readline()), daemon=True)
    th.start()
    th.join(timeout)
    p.terminate()
    try:
        p.wait(10)
    except subprocess.TimeoutExpired:
        p.kill()
        p.wait()
    return {"rc": 0 if got.get("line") else p.returncode, "out": got.get("line") or "", "err": ""}


def _observe_extra(M, m, env_of):
    """Forms the command matrix cannot run as a plain one-shot (scenario "offline-extra"): a key handed in on stdin then
    removed (the file vault of a temp HOME), and the foreground spaces API server (its first line, then it is stopped)."""
    env = env_of("extra")
    home = m.folder("extra")
    recs = []
    for form, argv, kw in (
            ("keys add", ["keys", "add", "openai", "--stdin", "--no-check", "--json"], {"stdin_text": EXTRA_KEY + "\n"}),
            ("keys rm", ["keys", "rm", "openai", "--yes", "--json"], {}),
            ("spaces serve", ["spaces", "serve", "--json"], {"first_line": True})):
        r = _lpc(argv, env, home, **kw)
        if EXTRA_KEY in r["out"] or EXTRA_KEY in r["err"]:
            r = {"rc": r["rc"], "out": "", "err": "the made-up key was printed"}
        d = parse_one(r["out"])
        if d is not None and isinstance(d.get("token"), str):     # a throwaway server's token: keep its type, not its value
            r["out"] = json.dumps(dict(d, token="redacted")) + "\n"
        recs.append(_rec(form, "offline-extra", argv, r))
    return recs


def parse_one(text):
    lines = [x for x in (text or "").splitlines() if x.strip()]
    if len(lines) != 1:
        return None
    try:
        d = json.loads(lines[0])
    except ValueError:
        return None
    return d if isinstance(d, dict) else None


def pack(obs):
    """Observations as one compact base64 line (the test prints it between markers; --from reads it back)."""
    return base64.b64encode(zlib.compress(json.dumps(obs, sort_keys=True).encode(), 9)).decode()


def unpack(text):
    text = text.strip()
    if OBS_BEGIN in text:
        text = text.split(OBS_BEGIN, 1)[1].split(OBS_END, 1)[0].strip()
    if text.startswith("{"):
        return json.loads(text)
    return json.loads(zlib.decompress(base64.b64decode(text)).decode())


# ------------------------------------------------------------------ building
def infer(values, field=True):
    """A lenient schema for these JSON values (offline runs see only some code paths, so never narrower than needed):
      * their types, integer widened to number (a count today, a price or a credit balance with cents tomorrow);
      * field=True (an object's property): null is always allowed as well (lpc prints null for "not known here");
      * only ever seen as null: no type constraint at all (a real run prints a string, a number, ...), "x-seen": ["null"];
      * objects: their keys' schemas, open (more keys allowed), nothing required; arrays: their items' schema (items not nullable)."""
    types = []
    for v in values:
        t = check.type_name(v)
        t = "number" if t == "integer" else t
        if t not in types:
            types.append(t)
    if not types or types == ["null"]:
        return {"x-seen": ["null"]} if types else {}
    if field and "null" not in types:
        types.append("null")
    order = ["object", "array", "string", "number", "boolean", "null"]
    types.sort(key=order.index)
    s = {"type": types[0] if len(types) == 1 else types}
    objs = [v for v in values if isinstance(v, dict)]
    if objs:
        keys = []
        for o in objs:
            keys += [k for k in o if k not in keys]
        s["properties"] = {k: infer([o[k] for o in objs if k in o]) for k in sorted(keys)}
    items = [x for v in values if isinstance(v, list) for x in v]
    if any(isinstance(v, list) for v in values):
        s["items"] = infer(items, field=False) if items else {}
    return s


def guess(desc):
    """A loose schema for a SPEC field no run printed, from its description."""
    d = str(desc).strip().lower()
    if d.startswith("[") or d.startswith("list"):
        return {"type": ["array", "null"]}
    if d.startswith("{"):
        return {"type": ["object", "null"]}
    if d in ("bool", "boolean") or d.startswith("true when") or d.startswith("true if"):
        return {"type": ["boolean", "null"]}
    return {}


def error_schema(exit_table):
    names = [n for n, c in exit_table.items() if c != 0]
    codes = sorted({c for c in exit_table.values() if c != 0})
    return {
        "type": "object",
        "description": "lpc's error object (lp/lpc/out.py): error.code is the exit code's name, exit_code the process exit",
        "required": ["ok", "error", "exit_code"],
        "properties": {
            "ok": {"const": False},
            "exit_code": {"type": "integer", "enum": codes},
            "command": {"type": "string"},
            "error": {
                "type": "object",
                "required": ["code", "message"],
                "properties": {"code": {"type": "string", "enum": names}, "message": {"type": "string", "minLength": 1},
                               "hint": {"type": "string"}, "detail": {}},
                "additionalProperties": True,
            },
        },
        "additionalProperties": True,
    }


def success_schema(fields, oks, exit_table, scenarios=None):
    """The success object. scenarios[i] = the scenario oks[i] came from. Open (additionalProperties true); required = "ok" plus
    the SPEC fields every success printed when successes were seen in 2+ scenarios (one run's fields are not a contract)."""
    props = {"ok": {"const": True}, "command": {"type": "string"}, "exit_code": {"const": 0}}
    scenarios = list(scenarios) if scenarios is not None else ["?"] * len(oks)
    keys = []
    for o in oks:
        keys += [k for k in o if k not in keys and k not in ENVELOPE]
    for k in keys:
        s = infer([o[k] for o in oks if k in o])
        if k in fields:
            s["x-spec"] = fields[k]
        else:
            s["x-not-in-spec"] = True
        props[k] = s
    for k, desc in fields.items():
        if k not in props:
            s = guess(desc)
            s["x-spec"] = desc
            s["x-observed"] = False
            props[k] = s
    many = len(set(scenarios)) >= 2
    required = ["ok"] + sorted(k for k in keys if many and k in fields and all(k in o for o in oks))
    s = {"type": "object", "required": required, "properties": props, "additionalProperties": True,
         "x-strict-properties": sorted(props)}
    if not oks:
        s["x-unverified"] = True
    return s


def build(obs, ah):
    """{filename: schema} for every form (+ help, error, index)."""
    specs = ah.get("commands") or {}
    exit_table = {e["name"]: e["code"] for e in ah.get("exit_codes") or []}
    err = error_schema(exit_table)
    forms = obs["forms"]
    oks, helps = {f: [] for f in forms}, []
    seen = {f: [] for f in forms}
    for r in obs["runs"]:
        d = parse_one(r["out"])
        if d is None:
            continue
        if r["kind"] == "help":
            helps.append(d)
        elif r["kind"] == "run" and r["rc"] == 0 and d.get("ok") is True and r["form"] in oks:
            oks[r["form"]].append(d)
            seen[r["form"]].append(r["scenario"])
    files = {}
    by_cmd = {}
    for form in forms:
        cmd, _, sub = form.partition(" ")
        spec = specs.get(cmd) or {}
        fields = spec_fields(spec, sub or None)
        succ = success_schema(fields, oks[form], exit_table, seen[form])
        obs_keys = sorted({k for o in oks[form] for k in o if k not in ENVELOPE})
        by_cmd.setdefault(cmd, set()).update(obs_keys)
        drift = {"not_in_spec": [k for k in obs_keys if k not in fields]}
        s = {
            "$schema": DRAFT,
            "$id": ID + form_file(form),
            "title": "lpc %s --json" % form,
            "description": (spec.get("summary") or "") + (" (sub-command %s)" % sub if sub else ""),
            "x-form": form,
            "x-exits": spec.get("exits") or [],
            "x-observed-successes": len(oks[form]),
            "x-observed-scenarios": sorted(set(seen[form])),
            "x-unverified": not oks[form],
            "if": {"properties": {"ok": {"const": True}}, "required": ["ok"]},
            "then": {"$ref": "#/$defs/success"},
            "else": {"$ref": "#/$defs/error"},
            "$defs": {"success": succ, "error": err},
        }
        s["x-drift"] = drift
        files[form_file(form)] = s
    for cmd, keys in by_cmd.items():
        f = files.get(form_file(cmd))
        if f is not None:
            fields = spec_fields(specs.get(cmd) or {})
            f["x-drift"]["spec_not_seen"] = sorted(k for k in fields if k not in keys)
    files["error.schema.json"] = dict({"$schema": DRAFT, "$id": ID + "error.schema.json",
                                       "title": "lpc error object (any command, --json, exit != 0)"}, **err)
    files["help.schema.json"] = {
        "$schema": DRAFT, "$id": ID + "help.schema.json",
        "title": "lpc CMD [SUB] --help --json",
        "if": {"properties": {"ok": {"const": True}}, "required": ["ok"]},
        "then": dict(infer(helps, field=False), required=["ok"]) if helps else {"type": "object"},
        "else": {"$ref": "#/$defs/error"},
        "$defs": {"error": err},
    }
    files["help.schema.json"]["then"]["properties"]["ok"] = {"const": True}
    files["index.json"] = {
        "schema": "lpc-json-schemas/1",
        "generator": "docs/lpc/tools/gen_schemas.py",
        "forms": {f: form_file(f) for f in forms},
        "error": "error.schema.json",
        "help": "help.schema.json",
        "drift": {f: files[form_file(f)]["x-drift"] for f in forms
                  if any(files[form_file(f)]["x-drift"].get(k) for k in ("not_in_spec",))},
    }
    return files


def write(files, folder=SCHEMAS):
    os.makedirs(folder, exist_ok=True)
    keep = set(files) | {"README.md"}
    for name in sorted(os.listdir(folder)):         # only files this generator makes (*.schema.json, index.json)
        if name not in keep and (name.endswith(".schema.json") or name == "index.json"):
            os.unlink(os.path.join(folder, name))
    for name, s in files.items():
        with open(os.path.join(folder, name), "w", encoding="utf-8") as f:
            json.dump(s, f, indent=1, sort_keys=False)
            f.write("\n")


# ------------------------------------------------------------------ static checks
def static_problems(ah, folder=SCHEMAS):
    """Problems between the files and the SPEC (no command is run): a form with no file, a stale file, a SPEC field the file lacks,
    an x-drift not_in_spec field the SPEC documents now."""
    specs = ah.get("commands") or {}
    commands = list(specs)
    forms = forms_of(specs, commands)
    p = []
    names = set()
    for form, _w in forms:
        name = form_file(form)
        names.add(name)
        path = os.path.join(folder, name)
        if not os.path.exists(path):
            p.append("%s: no schema file %s (run docs/lpc/tools/gen_schemas.py)" % (form, name))
            continue
        s = check.load(path)
        props = s["$defs"]["success"]["properties"]
        cmd, _, sub = form.partition(" ")
        fields = spec_fields(specs.get(cmd) or {}, sub or None)
        for k in fields:
            if k not in props:
                p.append("%s: SPEC json field %r is not in %s (regenerate)" % (form, k, name))
        for k, ps in props.items():
            if isinstance(ps, dict) and "x-spec" in ps and k not in fields:
                p.append("%s: %r has an x-spec but the SPEC no longer documents it (regenerate)" % (form, k))
        for k in s.get("x-drift", {}).get("not_in_spec") or []:
            if k in fields:
                p.append("%s: %r is in x-drift.not_in_spec but the SPEC documents it now (regenerate)" % (form, k))
    for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        if name.endswith(".schema.json") and name not in names and name not in ("error.schema.json", "help.schema.json"):
            p.append("%s: stale schema file (no such command form)" % name)
    return p


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--check"]:
        p = static_problems(agent_help())
        for x in p:
            sys.stderr.write(x + "\n")
        return 1 if p else 0
    if argv[:1] == ["--observe"] and len(argv) == 2:
        obs = observe()
        with open(argv[1], "w") as f:
            json.dump(obs, f)
        return 0
    if argv[:1] == ["--from"] and len(argv) == 2:
        with open(argv[1]) as f:
            obs = unpack(f.read())
    elif not argv:
        obs = observe()
    else:
        sys.stderr.write(__doc__)
        return 2
    if obs.get("netguard"):
        sys.stderr.write("refused: %d network attempts left the computer during the runs\n" % len(obs["netguard"]))
        return 1
    files = build(obs, agent_help())
    write(files)
    print("wrote %d files to %s" % (len(files), os.path.relpath(SCHEMAS, REPO)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
