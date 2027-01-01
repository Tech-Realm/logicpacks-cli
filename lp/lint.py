"""`lp pack lint`: validator for the Space / Pack format (LogicPacks Spaces 1.0).

The format (see docs/packs.md for the human version):

Space root
  space.yaml   id, title, category, visibility (private|team|public-approved), owner,
               env: list of {name: UPPER_SNAKE, packs: [pack names], provider?: str, optional?: bool}
  README.md
  AGENTS.md
  <pack>/...   any folder (at any depth) holding a pack.yaml is a pack

Pack folder
  pack.yaml            name (== folder name), version, category, summary, needs: {env: [NAMES], tools: [...]},
                       tested_with: [models], license and/or rights
  spec/SPEC.md         sections: Goal, Steps, Edge cases, Don'ts
  spec/source.md       redacted original conversation / notes
  code/                optional, reusable scripts/snippets
  outcome/checks.yaml  checks: [{name, run, expect_exit?, expect_stdout?, expect_regex?, timeout?}], rubric?: [str]
  outcome/fixtures/    optional
  refs/                optional; refs/refs.yaml = refs: [{url, rights, note?}]
  routes (pack.yaml)   optional, free first: [{id, cost?: free|subscription|local|paid, needs: {tools?, env?, machine?}, run?}]
  evidence (pack.yaml)  optional, warned when missing: outcome, outcome_id, inputs, tools, compute, domain_knowledge,
                       verification (computed L0-L4), evidence, reliability (computed), cost (measured), compatibility
  workflow.yaml        optional; makes the pack a workflow:
                       steps: [{id, use: <space>/<pack>@<version>, with?: {INPUT: value or ${{ steps.<id>.outputs.<NAME> }}},
                                run?: command, outputs?: [NAME]}]; the pack's own outcome/checks.yaml are the final checks
Rules: no file over 1 MB, no secret values (lp scan), env NAMES only, every pack env name declared in space.yaml.
"""
import os
import re

from . import scan, yamlish

SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
VERSION = re.compile(r"^\d+\.\d+(\.\d+)?([-+][0-9A-Za-z.\-]+)?$")
VISIBILITY = ("private", "unlisted", "team", "public-approved")
MAX_FILE_BYTES = 1024 * 1024
SPEC_SECTIONS = {
    "goal": ("goal", "goals"),
    "steps": ("steps", "step", "how", "procedure"),
    "edge cases": ("edge cases", "edge case", "edge-cases", "gotchas"),
    "don'ts": ("don'ts", "donts", "don’ts", "do not", "dont", "don't", "never"),
}
SKIP = {".git", "node_modules", "__pycache__", ".venv", "venv"}


class Report:
    def __init__(self):
        self.errors = []
        self.warnings = []
        self.packs = []

    def err(self, path, msg):
        self.errors.append({"path": path, "msg": msg})

    def warn(self, path, msg):
        self.warnings.append({"path": path, "msg": msg})

    @property
    def ok(self):
        return not self.errors

    def as_dict(self):
        return {"ok": self.ok, "errors": self.errors, "warnings": self.warnings, "packs": self.packs}

    def text(self):
        out = []
        for e in self.errors:
            out.append("ERROR  %s: %s" % (e["path"], e["msg"]))
        for w in self.warnings:
            out.append("warn   %s: %s" % (w["path"], w["msg"]))
        out.append("%s: %d pack(s), %d error(s), %d warning(s)" % (
            "OK" if self.ok else "FAIL", len(self.packs), len(self.errors), len(self.warnings)))
        return "\n".join(out)


def _load(path, rep):
    try:
        data = yamlish.load_file(path)
    except (OSError, UnicodeDecodeError) as e:
        rep.err(path, "cannot read: %s" % e)
        return None
    except yamlish.YamlError as e:
        rep.err(path, "YAML: %s" % e)
        return None
    if not isinstance(data, dict):
        rep.err(path, "must be a mapping (key: value)")
        return None
    return data


def _str(d, key, path, rep, required=True, maxlen=None):
    v = d.get(key)
    if v is None:
        if required:
            rep.err(path, "missing '%s'" % key)
        return None
    if not isinstance(v, str) or not v.strip():
        rep.err(path, "'%s' must be a non-empty string" % key)
        return None
    if maxlen and len(v) > maxlen:
        rep.err(path, "'%s' longer than %d chars" % (key, maxlen))
    return v


def _str_list(v, key, path, rep, pattern=None, nonempty=False):
    if v is None:
        v = []
    if not isinstance(v, list) or not all(isinstance(x, str) and x for x in v):
        rep.err(path, "'%s' must be a list of strings" % key)
        return []
    if nonempty and not v:
        rep.err(path, "'%s' must not be empty" % key)
    if pattern:
        for x in v:
            if not pattern.match(x):
                rep.err(path, "'%s' entry %r is not valid" % (key, x))
    return v


def _walk_files(root):
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x not in SKIP]
        for f in files:
            yield os.path.join(d, f)


def _common_file_rules(root, rep):
    for p in _walk_files(root):
        try:
            size = os.path.getsize(p)
        except OSError:
            continue
        if size > MAX_FILE_BYTES:
            rep.err(p, "file is %.1f MB; max 1 MB (keep big media on the host and link it in refs/)" % (size / 1048576.0))
    for f in scan.scan_paths([root]):
        rep.err(f["path"], "secret-looking value at line %d (%s %s); keys go in the vault: lp key add" % (
            f["line"], f["rule"], f["masked"]))


def lint_spec_md(path, rep):
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        rep.err(path, "missing (spec/SPEC.md is required)")
        return
    heads = [h.strip().lower().rstrip(":") for h in re.findall(r"^#{1,6}\s+(.+)$", text, re.M)]
    for sec, names in SPEC_SECTIONS.items():
        if not any(any(h == n or h.startswith(n + " ") or h.endswith(" " + n) for n in names) for h in heads):
            rep.err(path, "missing section heading '## %s'" % (sec[0].upper() + sec[1:]))


def lint_checks(path, rep):
    if not os.path.isfile(path):
        rep.err(path, "missing (outcome/checks.yaml is required)")
        return None
    d = _load(path, rep)
    if d is None:
        return None
    checks = d.get("checks")
    if not isinstance(checks, list) or not checks:
        rep.err(path, "'checks' must be a non-empty list")
        return None
    names = set()
    for i, c in enumerate(checks):
        where = "%s checks[%d]" % (path, i)
        if not isinstance(c, dict):
            rep.err(where, "each check must be a mapping")
            continue
        n = _str(c, "name", where, rep)
        if n in names:
            rep.err(where, "duplicate check name %r" % n)
        names.add(n)
        _str(c, "run", where, rep)
        if "expect_exit" in c and not isinstance(c["expect_exit"], int):
            rep.err(where, "'expect_exit' must be an integer")
        if "timeout" in c and (not isinstance(c["timeout"], int) or not 1 <= c["timeout"] <= 3600):
            rep.err(where, "'timeout' must be an integer 1..3600 (seconds)")
        if "expect_regex" in c:
            try:
                re.compile(str(c["expect_regex"]))
            except re.error as e:
                rep.err(where, "'expect_regex' invalid: %s" % e)
        for k in ("expect_stdout", "expect_regex"):
            if k in c and not isinstance(c[k], str):
                rep.err(where, "'%s' must be a string" % k)
        unknown = set(c) - {"name", "run", "expect_exit", "expect_stdout", "expect_regex", "timeout", "needs_env", "description", "network"}
        if unknown:
            rep.warn(where, "unknown keys: %s" % ", ".join(sorted(unknown)))
    if "rubric" in d:
        _str_list(d.get("rubric"), "rubric", path, rep)
    return d


def lint_refs(pack_dir, rep):
    rdir = os.path.join(pack_dir, "refs")
    if not os.path.isdir(rdir):
        return
    ry = os.path.join(rdir, "refs.yaml")
    if os.path.isfile(ry):
        d = _load(ry, rep)
        if d is not None:
            refs = d.get("refs")
            if not isinstance(refs, list):
                rep.err(ry, "'refs' must be a list")
            else:
                for i, r in enumerate(refs):
                    where = "%s refs[%d]" % (ry, i)
                    if not isinstance(r, dict):
                        rep.err(where, "each ref must be a mapping with url and rights")
                        continue
                    u = _str(r, "url", where, rep)
                    if u and not re.match(r"^(https?://|s3://|r2://|/)", u):
                        rep.err(where, "'url' must be an http(s) URL or a host path")
                    _str(r, "rights", where, rep)


USE_REF = re.compile(r"^(?P<space>[a-z0-9][a-z0-9-]*)/(?P<pack>[a-z0-9][a-z0-9-]*)(?:@(?P<version>[0-9A-Za-z.+\-]+))?$")
STEP_REF = re.compile(r"\$\{\{\s*steps\.([a-z0-9_-]+)\.outputs\.([A-Za-z0-9_]+)\s*\}\}")
OUT_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")


def lint_workflow(path, rep, local_lookup=None):
    """workflow.yaml: steps: [{id, use: space/pack@version, with?: {k: v}, run?: cmd, outputs?: [NAMES]}]."""
    d = _load(path, rep)
    if d is None:
        return None
    steps = d.get("steps")
    if not isinstance(steps, list) or not steps:
        rep.err(path, "'steps' must be a non-empty list")
        return None
    ids = []
    outs = {}
    for i, st in enumerate(steps):
        where = "%s steps[%d]" % (path, i)
        if not isinstance(st, dict):
            rep.err(where, "each step must be a mapping")
            continue
        sid = st.get("id") or "step%d" % (i + 1)
        if not isinstance(sid, str) or not re.match(r"^[a-z0-9_-]{1,40}$", sid):
            rep.err(where, "'id' must be a short slug")
        if sid in ids:
            rep.err(where, "duplicate step id %r" % sid)
        use = st.get("use")
        m = USE_REF.match(use) if isinstance(use, str) else None
        if not m:
            rep.err(where, "'use' must be '<space>/<pack>@<version>'")
        elif not m.group("version"):
            rep.err(where, "'use' must pin a version: %s@<version>" % use)
        elif local_lookup:
            found = local_lookup(m.group("space"), m.group("pack"))
            if found is None:
                rep.warn(where, "pack %s/%s not found locally (lp space clone %s)" % (m.group("space"), m.group("pack"), m.group("space")))
            elif str(found) != m.group("version"):
                rep.err(where, "%s is pinned to %s but the local pack is %s" % (use, m.group("version"), found))
        w = st.get("with", {})
        if w is None:
            w = {}
        if not isinstance(w, dict):
            rep.err(where, "'with' must be a mapping of inputs")
            w = {}
        for k, v in w.items():
            if not OUT_NAME.match(str(k)):
                rep.err(where, "input name %r is not valid" % k)
            for ref_step, ref_out in STEP_REF.findall(str(v)):
                if ref_step not in ids:
                    rep.err(where, "input %s refers to step %r which does not run before it" % (k, ref_step))
                elif ref_out not in outs.get(ref_step, ()):
                    rep.err(where, "input %s refers to %s.outputs.%s which that step does not declare" % (k, ref_step, ref_out))
        if "run" in st and not (isinstance(st["run"], str) and st["run"].strip()):
            rep.err(where, "'run' must be a command string")
        o = _str_list(st.get("outputs"), "outputs", where, rep, OUT_NAME)
        unknown = set(st) - {"id", "use", "with", "run", "outputs", "description", "timeout", "route"}
        if unknown:
            rep.warn(where, "unknown keys: %s" % ", ".join(sorted(unknown)))
        ids.append(sid)
        outs[sid] = set(o)
    return d


EVIDENCE = ("outcome", "inputs", "tools", "compute", "domain_knowledge", "verification", "evidence", "reliability", "cost",
            "compatibility", "outcome_id")


def lint_evidence(d, py, rep):
    """Evidence fields are optional (L0 packs may lack them): warnings only, never errors, except outcome_id's shape."""
    missing = [k for k in ("outcome", "outcome_id", "inputs", "compute", "domain_knowledge", "compatibility") if k not in d]
    if missing:
        rep.warn(py, "evidence fields missing: %s" % ", ".join(missing))
    oid = d.get("outcome_id")
    if oid is not None and not (isinstance(oid, str) and SLUG.match(oid)):
        rep.err(py, "'outcome_id' must be a slug shared by every variant of the same outcome")
    v = d.get("verification")
    if v is not None and str(v) not in ("L0", "L1", "L2", "L3", "L4"):
        rep.warn(py, "'verification' is computed by lp (L0-L4); written values are ignored")
    for k in ("reliability", "cost"):
        if k in d and not isinstance(d[k], (dict, str)):
            rep.warn(py, "'%s' is computed from run history (outcome/results.json); leave it out or use a mapping" % k)


def lint_routes(routes, py, rep, pack_env, space_env, name):
    if not isinstance(routes, list) or not routes:
        rep.err(py, "'routes' must be a non-empty list of {id, needs, run?, cost?}")
        return []
    ids = []
    first_paid = None
    for i, r in enumerate(routes):
        where = "%s routes[%d]" % (py, i)
        if not isinstance(r, dict):
            rep.err(where, "each route must be a mapping")
            continue
        rid = r.get("id")
        if not isinstance(rid, str) or not SLUG.match(rid):
            rep.err(where, "'id' must be a slug (codex, local, api, ...)")
        elif rid in ids:
            rep.err(where, "duplicate route id %r" % rid)
        ids.append(rid)
        needs = r.get("needs", {})
        if needs is None:
            needs = {}
        if not isinstance(needs, dict):
            rep.err(where, "'needs' must be {tools?: [...], env?: [NAMES], machine?: name}")
            needs = {}
        for k in set(needs) - {"tools", "env", "machine", "machines"}:
            rep.warn(where, "unknown key needs.%s" % k)
        _str_list(needs.get("tools"), "needs.tools", where, rep)
        renv = _str_list(needs.get("env"), "needs.env", where, rep, ENV_NAME)
        if "machine" in needs and not isinstance(needs["machine"], str):
            rep.err(where, "'needs.machine' must be a string")
        _str_list(needs.get("machines"), "needs.machines", where, rep)
        for e in renv:
            if e not in pack_env:
                rep.err(where, "route env %s must also be listed in needs.env" % e)
        cost = r.get("cost")
        if cost is not None and cost not in ("free", "subscription", "local", "paid"):
            rep.err(where, "'cost' must be free | subscription | local | paid")
        if "run" in r and not (isinstance(r["run"], str) and r["run"].strip()):
            rep.err(where, "'run' must be a command string")
        paid = cost == "paid" or (cost is None and renv and not needs.get("tools") and not needs.get("machine"))
        if paid and first_paid is None:
            first_paid = i
        if not paid and first_paid is not None:
            rep.warn(where, "free-first: route %r comes after paid route #%d; order routes free first" % (rid, first_paid))
        unknown = set(r) - {"id", "needs", "run", "cost", "note", "description"}
        if unknown:
            rep.warn(where, "unknown keys: %s" % ", ".join(sorted(unknown)))
    return ids


SKELETON = ("What this pack finishes, in one or two lines.",)    # the Goal line `lp pack new` writes in spec/SPEC.md


def placeholders(pack_dir, d=None):
    """Skeleton text `lp pack new` wrote that is still there (a TODO summary, the SPEC.md template): never published as a pack."""
    if d is None:
        try:
            d = yamlish.load_file(os.path.join(pack_dir, "pack.yaml")) or {}
        except Exception:
            d = {}
    out = []
    if str(d.get("summary") or "").strip().upper().startswith("TODO"):
        out.append("pack.yaml summary is still '%s'" % str(d.get("summary")).strip())
    try:
        with open(os.path.join(pack_dir, "spec", "SPEC.md"), encoding="utf-8") as f:
            spec = f.read()
    except OSError:
        spec = ""
    if any(t in spec for t in SKELETON):
        out.append("spec/SPEC.md still has the template's placeholder Goal")
    return out


def lint_pack(pack_dir, rep, space_env=None, local_lookup=None):
    """Lint one pack folder. space_env = {NAME: set(pack names)} from space.yaml, or None (standalone)."""
    py = os.path.join(pack_dir, "pack.yaml")
    d = _load(py, rep)
    if d is None:
        return None
    folder = os.path.basename(os.path.normpath(pack_dir))
    name = _str(d, "name", py, rep)
    if name and not SLUG.match(name):
        rep.err(py, "'name' must be a lowercase slug (a-z, 0-9, -)")
    if name and name != folder:
        rep.err(py, "'name' (%s) must equal the folder name (%s)" % (name, folder))
    ver = d.get("version")
    if ver is None:
        rep.err(py, "missing 'version'")
    elif not VERSION.match(str(ver)):
        rep.err(py, "'version' must look like 1.0 or 1.0.0")
    cat = _str(d, "category", py, rep)
    if cat and not SLUG.match(cat):
        rep.err(py, "'category' must be a lowercase slug")
    _str(d, "summary", py, rep, maxlen=280)
    for ph in placeholders(pack_dir, d):          # fine while you write it; `lp push` refuses it
        rep.warn(py, "skeleton text left: %s (lp push refuses it until it is filled in)" % ph)
    needs = d.get("needs")
    env = []
    if not isinstance(needs, dict):
        rep.err(py, "missing 'needs' mapping: needs: {env: [NAMES], tools: [...]}")
    else:
        if "env" not in needs:
            rep.err(py, "'needs.env' missing (use [] when none)")
        if "tools" not in needs:
            rep.err(py, "'needs.tools' missing (use [] when none)")
        env = _str_list(needs.get("env"), "needs.env", py, rep, ENV_NAME)
        _str_list(needs.get("tools"), "needs.tools", py, rep)
        for k in set(needs) - {"env", "tools"}:
            rep.warn(py, "unknown key needs.%s" % k)
    _str_list(d.get("tested_with"), "tested_with", py, rep, nonempty=True) if "tested_with" in d else rep.err(py, "missing 'tested_with' (list of models)")
    if not d.get("license") and not d.get("rights"):
        rep.err(py, "needs 'license' and/or 'rights'")
    for k in ("license", "rights"):
        if k in d and not isinstance(d[k], str):
            rep.err(py, "'%s' must be a string" % k)
    lint_evidence(d, py, rep)
    lint_spec_md(os.path.join(pack_dir, "spec", "SPEC.md"), rep)
    if not os.path.isfile(os.path.join(pack_dir, "spec", "source.md")):
        rep.err(os.path.join(pack_dir, "spec", "source.md"), "missing (redacted source notes are required)")
    checks = lint_checks(os.path.join(pack_dir, "outcome", "checks.yaml"), rep)
    if not os.path.isdir(os.path.join(pack_dir, "code")):
        rep.warn(pack_dir, "no code/ folder")
    lint_refs(pack_dir, rep)
    route_ids = []
    if "routes" in d:
        route_ids = lint_routes(d.get("routes"), py, rep, env, space_env, name)
    elif env:
        rep.warn(py, "no routes: add a free route first (subscription/local), the keyed API last (Free-first rule)")
    wf = os.path.join(pack_dir, "workflow.yaml")
    is_wf = os.path.isfile(wf)
    if is_wf:
        lint_workflow(wf, rep, local_lookup)
    if space_env is not None:
        for e in env:
            if e not in space_env:
                rep.err(py, "env %s is not declared in space.yaml env" % e)
            elif name and space_env[e] and name not in space_env[e]:
                rep.warn(py, "space.yaml env %s does not list pack %s in its packs" % (e, name))
    app = None
    if "app" in d:   # an app pack: a runnable app (see lp/appmanifest.py); the registry stores its private part apart
        from . import appmanifest
        try:
            appmanifest.clean(d.get("app"))
            app = d.get("app")
        except ValueError as e:
            rep.err(py, str(e))
    info = {"name": name, "version": str(ver) if ver is not None else None, "category": cat, "app": app,
            "summary": d.get("summary"), "env": env, "tools": (needs or {}).get("tools", []) if isinstance(needs, dict) else [],
            "tested_with": d.get("tested_with"), "path": pack_dir,
            "checks": len((checks or {}).get("checks") or []), "workflow": is_wf, "routes": route_ids,
            "outcome_id": d.get("outcome_id")}
    rep.packs.append(info)
    return info


def find_packs(root):
    out = []
    for d, dirs, files in os.walk(root):
        dirs[:] = sorted(x for x in dirs if x not in SKIP)
        if "pack.yaml" in files and os.path.abspath(d) != os.path.abspath(root):
            out.append(d)
            dirs[:] = []
    return out


def lint_space(root, rep):
    sy = os.path.join(root, "space.yaml")
    d = _load(sy, rep)
    if d is None:
        return None
    sid = _str(d, "id", sy, rep)
    if sid and not SLUG.match(sid):
        rep.err(sy, "'id' must be a lowercase slug")
    _str(d, "title", sy, rep)
    cat = _str(d, "category", sy, rep)
    if cat and not SLUG.match(cat):
        rep.err(sy, "'category' must be a lowercase slug")
    vis = d.get("visibility")
    if vis not in VISIBILITY:
        rep.err(sy, "'visibility' must be one of: %s" % ", ".join(VISIBILITY))
    _str(d, "owner", sy, rep)
    space_env = {}
    env = d.get("env", [])
    if env is None:
        env = []
    if not isinstance(env, list):
        rep.err(sy, "'env' must be a list of {name, packs}")
        env = []
    for i, e in enumerate(env):
        where = "%s env[%d]" % (sy, i)
        if isinstance(e, str):
            e = {"name": e, "packs": []}
        if not isinstance(e, dict):
            rep.err(where, "env entries must be {name: NAME, packs: [...]}")
            continue
        n = e.get("name")
        if not isinstance(n, str) or not ENV_NAME.match(n):
            rep.err(where, "'name' must be an UPPER_SNAKE env var name")
            continue
        if "value" in e or "default" in e:
            rep.err(where, "env entries hold NAMES only; never a value (use lp key add %s)" % n)
        space_env[n] = set(_str_list(e.get("packs"), "packs", where, rep))
    for f in ("README.md", "AGENTS.md"):
        if not os.path.isfile(os.path.join(root, f)):
            rep.err(os.path.join(root, f), "missing (required at the space root)")
    packs = find_packs(root)
    if not packs:
        rep.warn(root, "space has no packs yet")
    seen = {}
    versions = {}
    for p in packs:
        try:
            pd = yamlish.load_file(os.path.join(p, "pack.yaml")) or {}
            versions[pd.get("name")] = pd.get("version")
        except Exception:
            pass

    def lookup(space_id, pack):
        if space_id == sid and pack in versions:
            return versions[pack]
        try:
            from . import packs as packmod
            for lp_ in packmod.local_packs():
                if lp_["space"] == space_id and lp_["name"] == pack:
                    return lp_["version"]
        except Exception:
            pass
        return None

    for p in packs:
        info = lint_pack(p, rep, space_env, lookup)
        if info and info.get("name"):
            if info["name"] in seen:
                rep.err(p, "duplicate pack name %s (also %s)" % (info["name"], seen[info["name"]]))
            seen[info["name"]] = p
    for n, ps in space_env.items():
        for pn in ps:
            if pn not in seen:
                rep.warn(sy, "env %s lists unknown pack %s" % (n, pn))
    return {"id": sid, "title": d.get("title"), "category": cat, "visibility": vis, "owner": d.get("owner"),
            "env": sorted(space_env), "description": d.get("description")}


def lint(path):
    """Lint a space root (has space.yaml) or a single pack folder (has pack.yaml)."""
    rep = Report()
    path = os.path.abspath(path)
    space = None
    if os.path.isfile(os.path.join(path, "space.yaml")):
        space = lint_space(path, rep)
    elif os.path.isfile(os.path.join(path, "pack.yaml")):
        def lookup(space_id, pack):
            try:
                from . import packs as packmod
                for lp_ in packmod.local_packs():
                    if lp_["space"] == space_id and lp_["name"] == pack:
                        return lp_["version"]
            except Exception:
                pass
            return None
        lint_pack(path, rep, None, lookup)
    else:
        rep.err(path, "neither space.yaml nor pack.yaml found")
        return rep, None
    _common_file_rules(path, rep)
    return rep, space
