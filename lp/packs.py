"""Pack/space discovery, use and outcome checks."""
import json
import os
import re
import shutil
import subprocess
import sys
import time

from . import lint, util, yamlish
from .util import LpError


def spaces_dirs():
    dirs = [util.path("spaces", "")]
    extra = os.environ.get("LP_SPACES_PATH", "")
    for d in extra.split(os.pathsep):
        if d.strip():
            dirs.append(os.path.expanduser(d.strip()))
    for d in util.config().get("spaces_path", []):
        dirs.append(os.path.expanduser(d))
    return [d for d in dirs if os.path.isdir(d)]


def local_spaces():
    """Yield (space_root, space_yaml_dict) for every local space (cloned or on LP_SPACES_PATH)."""
    seen = set()
    for base in spaces_dirs():
        cands = [base] + [os.path.join(base, x) for x in sorted(os.listdir(base))]
        for c in cands:
            sy = os.path.join(c, "space.yaml")
            if os.path.isfile(sy) and os.path.abspath(c) not in seen:
                seen.add(os.path.abspath(c))
                try:
                    d = yamlish.load_file(sy) or {}
                except Exception:
                    d = {}
                yield c, d


def local_packs(removed=False):
    """Packs on this computer. A downloaded space or pack that is no longer shared with us (simple.access_removed) is left out
    unless removed=True: it is never found, listed or run (r2-packs-revoked-packs-still-searchable)."""
    from .simple import _state, access_removed
    for root, sd in local_spaces():
        st = _state(root) if os.path.isfile(os.path.join(root, ".lp-bundle.json")) else {}
        for p in lint.find_packs(root):
            if access_removed(root, os.path.basename(p), st) != removed:
                continue
            try:
                d = yamlish.load_file(os.path.join(p, "pack.yaml")) or {}
            except Exception:
                continue
            needs = d.get("needs") if isinstance(d.get("needs"), dict) else {}
            yield {"space": sd.get("id") or os.path.basename(root), "name": d.get("name") or os.path.basename(p),
                   "category": d.get("category"), "summary": d.get("summary"), "version": str(d.get("version")),
                   "env": needs.get("env") or [], "tools": needs.get("tools") or [], "path": p, "source": "local"}


def offline_reason(e):
    """Why the registry part is missing, in words: this computer's own vault/keychain is not a network problem."""
    t = str(e)
    low = t.lower()
    if any(w in low for w in ("master key", "vault", "keychain", "integrity check", "no identity")):
        return ("this computer's signing key could not be opened (%s). Your vault's key is not in this keychain: a moved or "
                "restored LP_HOME? Run lp doctor" % t)
    return "registry not reachable (%s)" % t


def handle_space(h):
    """The space `lp push` uses for @handle: <handle>-packs (simple.default_space_id)."""
    return "%s-packs" % h.replace("_", "-")


def norm_ref(ref):
    """'@handle/pack' (what lp push prints) and '@handle/packs/pack' -> '<handle>-packs/pack'; anything else as given."""
    r = (ref or "").strip()
    if r.startswith("@") and "/" in r:
        h, _, rest = r[1:].partition("/")
        if rest.count("/") == 1:   # @handle/packs/pack: the handle's space spelled out
            s, _, rest = rest.partition("/")
            return "%s-%s/%s" % (h.replace("_", "-"), s, rest)
        return "%s/%s" % (handle_space(h), rest)
    return r


def _gone(space, name):
    """The local copy of a pack whose access was removed: never run, and the person is told why."""
    for p in local_packs(removed=True):
        if p["name"] == name and p["space"] == space:
            raise LpError("%s/%s: removed: you no longer have access, so it is not run. A local copy is still at %s "
                          "(delete it when you are done)." % (space, name, p["path"]))


def _find_in(space, name, fetch=True):
    hits = [p for p in local_packs() if p["name"] == name and p["space"] == space]
    if hits or not fetch or os.environ.get("LP_NO_FETCH"):
        if not hits:
            _gone(space, name)
        return hits[0]["path"] if hits else None
    try:
        from . import simple
        d, got, _ = simple.fetch_space(space, only_pack=name)      # shared again: the fetch makes it ours again
        if os.path.isfile(os.path.join(d, name, "pack.yaml")) and not simple.access_removed(d, name):
            return os.path.join(d, name)
        got = _clone_repo(space)   # spaces published as git repos (no uploaded bundles)
        if got and os.path.isfile(os.path.join(got, name, "pack.yaml")):
            return os.path.join(got, name)
    except Exception:
        pass
    _gone(space, name)
    return None


def resolve_pack(ref, fetch=True):
    """Find a pack dir from a path, 'space/pack', '@handle/pack' (as lp push prints it), 'handle/pack' or a bare name.
    fetch=False looks only at this computer (no registry, no clone)."""
    if os.path.isfile(os.path.join(ref, "pack.yaml")):
        return os.path.abspath(ref)
    asked, ref = ref, norm_ref(ref)
    if "/" in ref:
        space, name = ref.split("/", 1)
        got = _find_in(space, name, fetch)
        if not got and not space.endswith("-packs") and re.match(r"^[a-z0-9_-]+$", space):
            alt = handle_space(space)   # handle/pack: the @handle's own space
            got = _find_in(alt, name, fetch)
            if got or space.replace("-", "_") == (util.config().get("handle") or "").replace("-", "_"):
                space = alt
        if got:
            if fetch:   # running it: say when its space was unshared and this is the local copy
                __import__("lp.simple", fromlist=["x"]).removed_note(got)
            return got
        own = util.config().get("handle")
        if own and space == handle_space(own):
            raise LpError("no pack %s/%s: your space %s has no pack named %s (`lp packs` lists yours; push it with "
                          "`lp push <folder>`)." % (space, name, space, name))
        # asked the registry too: it isn't listed (removed, never public, or not shared with this account)
        raise LpError("no pack %s%s: it isn't listed, or isn't shared with you. Search with `lp pack find <words>`, "
                      "or pass the path of a pack folder." % (asked, "" if asked == "%s/%s" % (space, name) else " (%s/%s)" % (space, name)))
    hits = [p for p in local_packs() if p["name"] == ref]
    if not hits:
        raise LpError("no pack named %r on this computer. Name it as space/pack, or pass the path of a pack folder." % ref)
    if len(hits) > 1:
        raise LpError("pack %r is in several spaces: %s (use space/pack)" % (ref, ", ".join(h["space"] for h in hits)))
    if fetch:   # running it (not a key-scope lookup): say when its space was unshared and this is the local copy
        __import__("lp.simple", fromlist=["x"]).removed_note(hits[0]["path"])
    return hits[0]["path"]


def pack_id(pdir):
    """The one name of a pack folder: 'space/pack' (its space.yaml id and pack.yaml name); the bare name outside a space."""
    try:
        name = (yamlish.load_file(os.path.join(pdir, "pack.yaml")) or {}).get("name")
    except Exception:
        name = None
    name = str(name or os.path.basename(os.path.abspath(pdir)))
    d = os.path.dirname(os.path.abspath(pdir))
    while d and d != os.path.dirname(d):
        if os.path.isfile(os.path.join(d, "space.yaml")):
            try:
                sid = (yamlish.load_file(os.path.join(d, "space.yaml")) or {}).get("id")
            except Exception:
                sid = None
            return "%s/%s" % (sid or os.path.basename(d), name)
        d = os.path.dirname(d)
    return name


def scope_id(ref):
    """A key's --packs entry or a run's pack, as one comparable id. space/pack (and @handle/pack) as named; a folder path
    or a bare name -> the local pack it names. A bare name that is on no space here, or on several, stays as typed, so it
    matches only a run that names the same lone pack the same way, never a same-named pack from another space."""
    r = norm_ref(str(ref or ""))
    if not r:
        return None
    if r.count("/") == 1 and not os.path.isdir(r):
        return r
    try:
        return pack_id(resolve_pack(r, fetch=False))
    except (LpError, OSError):
        return r


def scope_ok(scope, pack):
    """Is a run of `pack` allowed by a key's --packs scope (empty scope: any pack, or none)?"""
    if not scope:
        return True
    want = scope_id(pack)
    return bool(want) and any(scope_id(e) == want for e in scope)


META_FILES = {"space.yaml", "README.md", "AGENTS.md", "INDEX.md", ".gitignore", ".lp-bundle.json"}


def _clone_repo(space):
    """`lp space clone` done for the agent when it names a space/pack it does not have yet. Returns the space dir or None.
    A folder holding only space metadata (from a bundle fetch) is filled in; anything else there is left alone."""
    import shutil
    import tempfile
    from . import client
    info = client.Registry().get("/v1/spaces/" + space, auth=client.have_identity())
    repo = info.get("repo")
    if not repo or not shutil.which("git"):
        return None
    dest = util.path("spaces", info.get("id") or space)
    if os.path.isdir(os.path.join(dest, ".git")):
        subprocess.run(["git", "-C", dest, "pull", "--ff-only", "-q"], capture_output=True)
        return dest
    if os.path.isdir(dest) and set(os.listdir(dest)) - META_FILES:
        return None
    tmp = tempfile.mkdtemp(prefix="lp-clone-")
    r = subprocess.run(["git", "clone", "-q", "--depth", "1", repo, os.path.join(tmp, "s")], capture_output=True, timeout=300)
    if r.returncode:
        shutil.rmtree(tmp, ignore_errors=True)
        return None
    if os.path.isdir(dest):
        shutil.rmtree(dest)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    shutil.move(os.path.join(tmp, "s"), dest)
    shutil.rmtree(tmp, ignore_errors=True)
    sys.stderr.write("fetched space %s (git clone %s)\n" % (space, repo))
    return dest


def _match(q, *fields):
    if not q:
        return True
    hay = " ".join(str(f or "") for f in fields).lower()
    return all(w in hay for w in q.lower().split())


def find(a):
    q = " ".join(a.query)
    res = [p for p in local_packs()
           if _match(q, p["name"], p["summary"], p["category"], p["space"])
           and (not a.category or p["category"] == a.category) and (not a.space or p["space"] == a.space)]
    try:
        from . import client
        params = {"q": q}
        if a.category:
            params["category"] = a.category
        if a.space:
            params["space"] = a.space
        remote = client.Registry().get("/v1/packs", params=params, auth=client.have_identity()).get("packs", [])
        have = {(p["space"], p["name"]) for p in res}
        for r in remote:
            if (r.get("space"), r.get("name")) not in have:
                r["source"] = "registry"
                res.append(r)
    except Exception as e:
        sys.stderr.write("lp: %s; local results only\n" % offline_reason(e))
    def env_of(p):
        n = p.get("needs")
        return (n.get("env") if isinstance(n, dict) else None) or p.get("env") or []
    for p in res:
        p["no_keys"] = not env_of(p)
    res.sort(key=lambda p: not p["no_keys"])   # packs that need no API keys first: they run for anyone, right now
    if a.json:
        print(json.dumps({"packs": res}, indent=2))
        return 0
    if not res:
        print("no packs found")
        return 0
    for p in res:
        print("%-40s %-18s %-14s %s%s" % ("%s/%s" % (p.get("space"), p.get("name")), p.get("category") or "",
                                          "no keys needed" if p["no_keys"] else "needs keys", p.get("summary") or "",
                                    # `space clone` works only for spaces published as git repos; `pack use` downloads any it may read
                                    "" if p.get("source") == "local" else "  [not on this computer: lp pack use %s/%s]" % (p.get("space"), p.get("name"))))
    return 0


def use(a):
    try:
        path = resolve_pack(a.pack)
    except LpError as e:
        if not getattr(a, "json", False):
            raise
        print(json.dumps({"ok": False, "error": str(e), "pack": a.pack}))
        return 1
    fresh = None
    if not os.environ.get("LP_NO_FETCH"):
        fresh = __import__("lp.simple", fromlist=["x"]).freshen(path)   # a viewer gets the owner's new version, or is told
        if fresh and not getattr(a, "json", False):
            sys.stderr.write("lp: %s\n" % fresh)
    d = yamlish.load_file(os.path.join(path, "pack.yaml"))
    env = (d.get("needs") or {}).get("env") or []
    status = {}
    try:
        from . import keycmds
        ov = keycmds.overlay_data()
        names = {k["name"]: k for k in ov["keys"]}
        for e in env:
            k = names.get(e)
            status[e] = {"available": bool(k and k.get("usable")), "masked": k and k.get("masked"),
                         "via": k and k.get("via")}
    except Exception:
        status = {e: {"available": None} for e in env}
    spec = ""
    try:
        with open(os.path.join(path, "spec", "SPEC.md"), encoding="utf-8") as f:
            spec = f.read()
    except OSError:
        pass
    from . import routes as routemod
    chosen, sts = routemod.pick(d, getattr(a, "route", None))
    ins = pack_inputs(path, d)
    if chosen and chosen.get("run"):
        cmd = "logicpacks run --pack %s%s" % (a.pack, "".join(" --with %s=<%s>" % (i, i) for i in ins))
    else:
        cmd = "logicpacks run --pack %s%s -- <the run command from the spec below>" % (
            a.pack, (" --route %s" % chosen["id"]) if chosen else "")
    if a.json:
        from . import prefs
        print(json.dumps({"path": path, "pack": d, "env": status, "routes": sts, "route": chosen and chosen["id"],
                          "route_summary": routemod.describe(d, chosen, sts), "spec": spec, "inputs": ins, "run_command": cmd,
                          "after_run": "Report the OUTPUTS / RESULT lines to the user (links, file paths): they are the result.",
                          "user_preferences": prefs.safe_compact(2400), "update": fresh}, indent=2, default=str))
        return 0
    print("pack: %s %s  (%s)\npath: %s" % (d.get("name"), d.get("version"), d.get("category"), path))
    print("summary: %s" % d.get("summary"))
    print("tools: %s" % ", ".join((d.get("needs") or {}).get("tools") or []) or "-")
    own = util.config().get("handle")
    mine = bool(own) and pack_id(path).split("/")[0] == handle_space(own)     # the person is the owner: nobody to ask
    for e, s in status.items():
        print("env %-28s %s" % (e, ("ready (%s, %s)" % (s.get("masked"), s.get("via"))) if s.get("available")
                                  else ("MISSING: add it: `lp key add %s`" % e) if mine else
                                  "MISSING: ask the owner to `lp key add %s` and `lp share %s @you`" % (e, e)))
    for st in sts:
        print("route %-12s %-12s %s%s" % (st["id"], st["cost"] or "-", "READY" if st["ready"] else "needs " + ", ".join(st["missing"]),
                                         "  <- will be used" if chosen and st["id"] == chosen["id"] else ""))
    print("\nrun:   %s\ncheck: logicpacks pack check %s\nthen:  tell the user the OUTPUTS / RESULT lines it prints (links, file paths)\n" % (cmd, a.pack))
    if ins:
        print("inputs: %s (optional; each becomes env LP_IN_<NAME>)\n" % ", ".join(ins))
    from . import prefs
    me = prefs.safe_compact(2400)
    if me:
        print("Follow your user's preferences while doing this (logicpacks me):\n" + me)
    print(spec)
    return 0


def pack_inputs(path, d):
    """Input names a pack reads: ${{ inputs.X }} in workflow.yaml, LP_IN_X in routes, code and checks."""
    found = []
    texts = [json.dumps(d.get("routes") or [])]
    for rel in ("workflow.yaml", os.path.join("outcome", "checks.yaml")):
        try:
            texts.append(open(os.path.join(path, rel), encoding="utf-8").read())
        except OSError:
            pass
    code = os.path.join(path, "code")
    if os.path.isdir(code):
        for root, _, fs in os.walk(code):
            for f in fs[:50]:
                try:
                    texts.append(open(os.path.join(root, f), encoding="utf-8", errors="ignore").read()[:200000])
                except OSError:
                    pass
    for t in texts:
        for m in re.finditer(r"\$\{\{\s*inputs\.([A-Za-z0-9_]+)|LP_IN_([A-Z0-9_]+)", t):
            n = (m.group(1) or m.group(2)).lower()
            if n not in found:
                found.append(n)
    return found


def run_checks(pack_dir, only=None, use_keys=True, out=sys.stdout, extra_env=None, env_names=None):
    d = yamlish.load_file(os.path.join(pack_dir, "outcome", "checks.yaml"))
    pd = yamlish.load_file(os.path.join(pack_dir, "pack.yaml")) or {}
    if env_names is None:
        env_names = ((pd.get("needs") or {}).get("env")) or []
    env = dict(os.environ)
    env["LP_PACK_DIR"] = pack_dir
    env["LP_PACK"] = str(pd.get("name"))
    from . import prefs
    env.update(prefs.run_env())
    env.update(extra_env or {})
    note = None
    if use_keys and env_names:
        try:
            from . import runner
            extra, note = runner.prepare_env(env_names, pack=pack_id(pack_dir))
            env.update(extra)
        except Exception as e:
            note = "keys not prepared (%s); checks run without placeholders" % e
    if note:
        out.write("note: %s\n" % note)
    results = []
    for c in d.get("checks") or []:
        if only and c.get("name") != only:
            continue
        t0 = time.time()
        r = {"name": c.get("name"), "ok": False}
        try:
            # lpc-posix-ok: the pack's own check command, run by the platform shell on purpose
            p = subprocess.run(c["run"], shell=True, cwd=pack_dir, env=env, capture_output=True,
                               timeout=int(c.get("timeout", 120)))
            so = p.stdout.decode("utf-8", "replace")
            se = p.stderr.decode("utf-8", "replace")
            ok = p.returncode == int(c.get("expect_exit", 0))
            why = [] if ok else ["exit %d (expected %s)" % (p.returncode, c.get("expect_exit", 0))]
            if c.get("expect_stdout") is not None and str(c["expect_stdout"]) not in so:
                ok = False
                why.append("stdout lacks %r" % c["expect_stdout"])
            if c.get("expect_regex") and not re.search(str(c["expect_regex"]), so, re.M):
                ok = False
                why.append("stdout does not match /%s/" % c["expect_regex"])
            r.update(ok=ok, exit=p.returncode, why="; ".join(why), stdout_tail=so[-400:], stderr_tail=se[-400:])
        except subprocess.TimeoutExpired:
            r.update(why="timeout after %ss" % c.get("timeout", 120))
        r["secs"] = round(time.time() - t0, 2)
        results.append(r)
        out.write("%s  %s  (%.1fs)%s\n" % ("PASS" if r["ok"] else "FAIL", r["name"], r["secs"], "" if r["ok"] else "  " + r.get("why", "")))
        if not r["ok"]:
            tail = [ln for ln in ((r.get("stderr_tail") or "") + "\n" + (r.get("stdout_tail") or "")).splitlines() if ln.strip()][-5:]
            for ln in tail:
                out.write("      | %s\n" % ln[:200])
    rubric = d.get("rubric") or []
    return results, rubric


INSTALL_HINTS = {"pandoc": "brew install pandoc / apt install pandoc / winget install pandoc",
                 "ffmpeg": "brew install ffmpeg / apt install ffmpeg / winget install ffmpeg",
                 "playwright": "pip install playwright && playwright install chromium (or: npx playwright install chromium)",
                 "node": "brew install node / apt install nodejs / winget install OpenJS.NodeJS",
                 "npx": "install Node.js (brew install node)", "docker": "install Docker Desktop or colima",
                 "git": "brew install git / apt install git", "jq": "brew install jq / apt install jq",
                 "chromium": "npx playwright install chromium", "yt-dlp": "pipx install yt-dlp"}


def missing_tools(tools):
    """A pack's needs.tools that are not on PATH, each with an install hint (checked before any run is recorded)."""
    out = []
    for t in tools:
        t = str(t).split()[0] if str(t).strip() else ""
        if t and not shutil.which(t) and not os.path.exists(os.path.expanduser(t)):
            out.append("%s (install: %s)" % (t, INSTALL_HINTS.get(t, "put `%s` on PATH" % t)))
    return out


def check(a):
    path = resolve_pack(a.pack)
    rep, _ = lint.lint(path)
    if not rep.ok:
        print(rep.text())
        raise LpError("pack does not lint; fix it before running checks")
    from . import consent, runner
    consent.ensure(pack_id(path), path, yamlish.load_file(os.path.join(path, "pack.yaml")) or {},
                   also=runner._steps(path))
    out = open(os.devnull, "w") if a.json else sys.stdout
    from . import routes as routemod, maintain
    pd = yamlish.load_file(os.path.join(path, "pack.yaml")) or {}
    chosen, sts = routemod.pick(pd, getattr(a, "route", None))
    extra, names = {}, None
    if sts:
        if not chosen:
            raise LpError("no route ready: %s" % routemod.describe(pd, chosen, sts))
        extra = {"LP_ROUTE": chosen["id"]}
        names = chosen["needs"]["env"]
        out.write("route: %s\n" % chosen["id"])
    if not chosen:
        miss = missing_tools(((pd.get("needs") or {}).get("tools")) or [])
        if miss:
            raise LpError("missing tool%s for this pack: %s. Install, then run the check again (nothing was recorded)"
                          % ("s" if len(miss) > 1 else "", "; ".join(miss)))
    for kv in getattr(a, "input", None) or []:
        k, _, v = kv.partition("=")
        extra["LP_IN_" + k.upper()] = v
    runs = max(1, int(getattr(a, "runs", 1) or 1))
    for i in range(runs):
        if runs > 1:
            out.write("run %d/%d\n" % (i + 1, runs))
        t0 = time.time()
        results, rubric = run_checks(path, a.only, use_keys=not a.no_keys, out=out, extra_env=extra, env_names=names)
        ok = bool(results) and all(r["ok"] for r in results)
        rec = None
        if not a.only:
            rec = maintain.record_results(path, pd.get("version"), results, route=chosen["id"] if chosen else None,
                                          extra_env=extra, secs=time.time() - t0)
        if not ok:
            break
    if a.json:
        print(json.dumps({"ok": ok, "pack": path, "route": chosen and chosen["id"], "results": results, "rubric": rubric,
                          "recorded": rec}, indent=2))
    else:
        if rubric:
            print("rubric (judge by reading the result):")
            for x in rubric:
                print("  - %s" % x)
        print("%s: %d/%d checks passed" % ("DONE" if ok else "NOT DONE", sum(r["ok"] for r in results), len(results)))
    return 0 if ok else 1


def spaces_search(a):
    from . import client
    q = " ".join(a.query)
    params = {"q": q}
    if a.category:
        params["category"] = a.category
    res = []
    err = None
    try:
        res = client.Registry().get("/v1/spaces", params=params, auth=client.have_identity()).get("spaces", [])
    except Exception as e:
        err = str(e)
    have = {s.get("id") for s in res}
    for root, sd in local_spaces():
        if sd.get("id") not in have and _match(q, sd.get("id"), sd.get("title"), sd.get("category"), sd.get("description")) \
                and (not a.category or sd.get("category") == a.category):
            res.append({"id": sd.get("id"), "title": sd.get("title"), "category": sd.get("category"),
                        "visibility": sd.get("visibility"), "path": root, "source": "local"})
    if a.json:
        print(json.dumps({"spaces": res, "registry_error": err}, indent=2))
        return 0
    if err:
        sys.stderr.write("lp: %s; local results only\n" % offline_reason(err))
    if not res:
        print("no spaces found%s" % (" in category %s (`lp spaces categories` lists them)" % a.category if a.category else ""))
    for s in res:
        print("%-28s %-20s %-16s %s" % (s.get("id"), s.get("category"), s.get("visibility"), s.get("title")))
    return 0


def categories(a):
    from . import client
    res = client.Registry().get("/v1/categories").get("categories", [])
    if a.json:
        print(json.dumps({"categories": res}, indent=2))
    else:
        for c in res:
            print("%-24s %s space(s)" % (c["category"], c["spaces"]))
    return 0


def space_clone(a):
    from . import client
    src = a.space
    sid = src
    if not re.match(r"^(https?://|git@|ssh://|file://|/)", src):
        info = client.Registry().get("/v1/spaces/" + src, auth=client.have_identity())
        src = info.get("repo")
        sid = info.get("id", sid)
        if not src:
            raise LpError("space %s has no repo URL in the registry" % sid)
    else:
        sid = re.sub(r"\.git$", "", src.rstrip("/").split("/")[-1])
    dest = a.dir or util.path("spaces", sid)
    if os.path.isdir(os.path.join(dest, ".git")):
        subprocess.run(["git", "-C", dest, "pull", "--ff-only", "-q"], check=False)
        print("updated %s" % dest)
    else:
        r = subprocess.run(["git", "clone", "-q", src, dest])
        if r.returncode:
            raise LpError("git clone failed (private spaces need repo access: gh auth login)")
        print("cloned %s -> %s" % (sid, dest))
    try:
        from . import maintain
        maintain.install_hooks(dest)
    except Exception:
        pass
    return 0


def space_publish(a):
    return publish_root(a.path, a.repo, quiet=getattr(a, "quiet", False))


def publish_root(path, repo=None, quiet=False):
    from . import client, scan
    rep, space = lint.lint(path)
    if not rep.ok:
        print(rep.text())
        raise LpError("space does not lint; not published")
    found = scan.scan_paths([path])
    if found:
        scan.format_findings(found)
        raise LpError("secret-looking values found; not published")
    if not repo:
        r = subprocess.run(["git", "-C", path, "remote", "get-url", "origin"], capture_output=True, text=True)
        repo = r.stdout.strip() or None
        if repo:
            repo = re.sub(r"https://[^@/]+@", "https://", repo)  # never send credentials embedded in a remote URL
    body = dict(space)
    body["repo"] = repo
    from . import maintain
    body["packs"] = []
    for p in rep.packs:
        item = {k: p.get(k) for k in ("name", "version", "category", "summary", "env", "tools", "tested_with", "checks", "workflow", "routes")}
        item["check_status"] = maintain.check_status(p["path"], p.get("version"))
        from . import verify
        lv = verify.level(p["path"], p.get("version"))
        item["verification"] = lv["code"]
        item["approvals"] = lv["approvals"]
        item["reliability"] = lv["reliability"]
        item["outcome_id"] = p.get("outcome_id")
        item["authored_by"] = lv["authored_by"]
        item["evidence_hash"] = lv["evidence_hash"]
        if p.get("app"):
            item["app"] = p["app"]   # app pack: how it runs, what it replaces (kept only where the registry has spaces pages on)
        body["packs"].append(item)
    res = client.Registry().post("/v1/spaces", body, auth=True)
    if not quiet:
        print("published %s (%d packs) visibility=%s" % (res.get("id"), len(body["packs"]), res.get("visibility")))
        if res.get("note"):
            print(res["note"])
    return 0
