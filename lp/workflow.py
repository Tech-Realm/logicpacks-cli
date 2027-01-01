"""`lp workflow run`: run a workflow pack's steps in order; each step's checks must pass before the next."""
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid

from . import lint, packs, util, yamlish
from .util import LpError

REF = re.compile(r"\$\{\{\s*(steps\.([a-z0-9_-]+)\.outputs\.([A-Za-z0-9_]+)|inputs\.([A-Za-z0-9_]+))\s*\}\}")


def _subst(val, outputs, inputs):
    def rep(m):
        if m.group(2):
            return str(outputs.get(m.group(2), {}).get(m.group(3), ""))
        return str(inputs.get(m.group(4), ""))
    return REF.sub(rep, str(val))


def _read_outputs(path):
    out = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                if "=" in line:
                    k, v = line.rstrip("\n").split("=", 1)
                    out[k.strip()] = v
    except OSError:
        pass
    return out


def run_workflow(ref, inputs=None, out=sys.stdout, use_keys=True):
    wf_dir = packs.resolve_pack(ref)
    from . import consent, runner
    consent.ensure(packs.pack_id(wf_dir), wf_dir, yamlish.load_file(os.path.join(wf_dir, "pack.yaml")) or {},
                   also=runner._steps(wf_dir))
    rep, _ = lint.lint(wf_dir)
    if not rep.ok:
        out.write(rep.text() + "\n")
        raise LpError("workflow does not lint")
    wf_path = os.path.join(wf_dir, "workflow.yaml")
    if not os.path.isfile(wf_path):
        raise LpError("%s has no workflow.yaml" % ref)
    wf = yamlish.load_file(wf_path)
    inputs = dict(inputs or {})
    for k, v in os.environ.items():   # `lp run --pack <workflow> --with store=x` / MCP run_pack inputs arrive as LP_IN_*
        if k.startswith("LP_IN_") and v and k[6:].lower() not in {x.lower() for x in inputs}:
            inputs[k[6:].lower()] = v
    run_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    record = {"id": run_id, "workflow": ref, "path": wf_dir, "started": util.now(), "steps": [], "ok": False}
    outputs = {}
    tmp = tempfile.mkdtemp(prefix="lp-wf-")
    failed = None
    for i, st in enumerate(wf.get("steps") or []):
        sid = st.get("id") or "step%d" % (i + 1)
        use = st["use"]
        m = lint.USE_REF.match(use)
        space, name, version = m.group("space"), m.group("pack"), m.group("version")
        srec = {"id": sid, "use": use, "ok": False}
        record["steps"].append(srec)
        out.write("== step %d/%d %s (%s)\n" % (i + 1, len(wf["steps"]), sid, use))
        try:
            pdir = packs.resolve_pack("%s/%s" % (space, name))
        except LpError as e:
            srec["why"] = str(e)
            failed = srec
            break
        pd = yamlish.load_file(os.path.join(pdir, "pack.yaml")) or {}
        if str(pd.get("version")) != version:
            srec["why"] = "pinned %s but local pack is %s" % (version, pd.get("version"))
            failed = srec
            break
        from . import routes as routemod
        try:
            chosen, sts = routemod.pick(pd, st.get("route"))
        except LpError as e:
            srec["why"] = str(e)
            failed = srec
            break
        if sts and not chosen:
            srec["why"] = "no route ready: %s" % routemod.describe(pd, chosen, sts)
            failed = srec
            break
        srec["route"] = chosen and chosen["id"]
        outfile = os.path.join(tmp, sid + ".out")
        open(outfile, "w").close()
        extra = {"LP_OUTPUTS": outfile, "LP_RUN_ID": run_id, "LP_STEP": sid}
        if chosen:
            extra["LP_ROUTE"] = chosen["id"]
        for k, v in (st.get("with") or {}).items():
            extra["LP_IN_" + str(k).upper()] = _subst(v, outputs, inputs)
        for psid, po in outputs.items():
            for k, v in po.items():
                extra["LP_OUT_%s_%s" % (psid.upper().replace("-", "_"), k)] = v
        if st.get("run"):
            env = dict(os.environ)
            env.update(extra)
            env["LP_PACK_DIR"] = pdir
            needs = chosen["needs"]["env"] if chosen else (((pd.get("needs") or {}).get("env")) or [])
            if use_keys and needs:
                try:
                    from . import runner
                    kenv, note = runner.prepare_env(needs, pack=packs.pack_id(pdir))
                    env.update(kenv)
                    if note:
                        out.write("note: %s\n" % note)
                except Exception as e:
                    out.write("note: keys not prepared (%s)\n" % e)
            t0 = time.time()
            p = subprocess.run(_subst(st["run"], outputs, inputs), shell=True, cwd=pdir, env=env, capture_output=True,
                               timeout=int(st.get("timeout", 600)))
            srec["run"] = {"exit": p.returncode, "secs": round(time.time() - t0, 2),
                           "stdout_tail": p.stdout.decode("utf-8", "replace")[-400:],
                           "stderr_tail": p.stderr.decode("utf-8", "replace")[-400:]}
            out.write("run   exit %d (%.1fs)\n" % (p.returncode, time.time() - t0))
            if p.returncode != 0:
                srec["why"] = "run exited %d" % p.returncode
                failed = srec
                break
        results, _ = packs.run_checks(pdir, use_keys=use_keys, out=out, extra_env=extra,
                                      env_names=chosen["needs"]["env"] if chosen else None)
        srec["checks"] = results
        if not results or not all(r["ok"] for r in results):
            srec["why"] = "checks failed: " + ", ".join(r["name"] for r in results if not r["ok"])
            failed = srec
            break
        got = _read_outputs(outfile)
        missing = [o for o in (st.get("outputs") or []) if o not in got]
        if missing:
            srec["why"] = "step did not write outputs %s to $LP_OUTPUTS" % ", ".join(missing)
            failed = srec
            break
        outputs[sid] = got
        srec["outputs"] = sorted(got)
        srec["ok"] = True
    if not failed:
        out.write("== final checks (%s)\n" % ref)
        extra = {"LP_RUN_ID": run_id}
        for psid, po in outputs.items():
            for k, v in po.items():
                extra["LP_OUT_%s_%s" % (psid.upper().replace("-", "_"), k)] = v
        results, rubric = packs.run_checks(wf_dir, use_keys=use_keys, out=out, extra_env=extra)
        record["final_checks"] = results
        record["rubric"] = rubric
        record["ok"] = bool(results) and all(r["ok"] for r in results)
        if not record["ok"]:
            record["failed"] = "final checks"
    else:
        record["failed"] = "%s: %s" % (failed["id"], failed.get("why"))
    record["outputs"] = _shown_outputs(outputs, record["steps"])
    record["finished"] = util.now()
    util.save_json(util.path("runs", run_id + ".json"), record)
    return record


def _shown_outputs(outputs, steps):
    """What the person asked for: every declared step output (step.name -> value) plus RESULT lines the steps printed.
    Values that look like secrets are masked."""
    from . import scan
    res = {}
    for sid, po in outputs.items():
        for k, v in po.items():
            res["%s.%s" % (sid, k)] = scan.mask(v) if scan.contains_secret(v) else v
    for s in steps:
        for ln in (s.get("run") or {}).get("stdout_tail", "").splitlines():
            if ln.startswith("RESULT") and not scan.contains_secret(ln):
                res.setdefault("%s.RESULT" % s["id"], ln.split(None, 1)[1].lstrip(":= ") if " " in ln else ln)
    return res


def print_outputs(rec, out=sys.stdout):
    if rec.get("outputs"):
        out.write("OUTPUTS (show these to the user):\n")
        for k, v in rec["outputs"].items():
            out.write("  %s = %s\n" % (k, v))


def cmd_workflow_run(a):
    inputs = {}
    for kv in a.with_ or []:
        if "=" not in kv:
            raise LpError("--with expects NAME=value")
        k, v = kv.split("=", 1)
        inputs[k] = v
    out = open(os.devnull, "w") if a.json else sys.stdout
    rec = run_workflow(a.workflow, inputs, out=out, use_keys=not a.no_keys)
    if a.json:
        print(json.dumps(rec, indent=2))
    else:
        done = sum(1 for s in rec["steps"] if s["ok"])
        print_outputs(rec)
        if rec["ok"]:
            print("DONE: %d/%d steps + final checks passed (run %s)" % (done, len(rec["steps"]), rec["id"]))
        else:
            print("STOPPED at %s (run %s; %d step(s) passed). Details: %s" % (
                rec.get("failed"), rec["id"], done, util.path("runs", rec["id"] + ".json")))
    return 0 if rec["ok"] else 1


def cmd_runs(a):
    d = util.path("runs", "")
    items = sorted(os.listdir(d), reverse=True)[: a.n]
    recs = [util.load_json(os.path.join(d, x), {}) for x in items]
    if a.json:
        print(json.dumps(recs, indent=2))
    else:
        if not recs:
            print("no workflow runs yet (lp workflow run <workflow pack>)")
        for r in recs:
            print("%s  %-6s %s  %s" % (r.get("id"), "ok" if r.get("ok") else "FAIL", r.get("workflow"), r.get("failed") or ""))
    return 0
