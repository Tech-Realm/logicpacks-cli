"""JSON Schemas for every `lpc ... --json` output (docs/lpc/schemas, made by docs/lpc/tools/gen_schemas.py).

  * the tiny stdlib validator (docs/lpc/tools/schema_check.py) does what the schemas need, and names the field that is wrong;
  * static: every command / sub-command agent-help documents has a schema file, no stale files, every SPEC json field is in
    its file (a SPEC change without regenerating is red with the field name);
  * live: every form run for real, offline (python -m lp.lpc.main with --json, a temp HOME per run, the socket guard on, the
    LogicPacks API at a closed port, with a made-up key, and the fake API tests/fakes/fake_lp_api.py signed in and then down),
    plus a bogus option (usage error) and --help --json per form. Each stdout must be exactly one JSON object that fits its
    schema (types of the known fields), an error object is {ok: false, error: {code, message, hint?}, exit_code, command}
    with error.code the exit's name and exit_code the real exit. A success field the schema does not list, or a success of a
    form marked x-unverified, means the schemas are stale: printed as a notice (with the observations), not red, so a merge
    that adds output fields stays green; LPC_SCHEMA_STRICT=1 makes it red;
  * realistic: hand-written outputs of code paths no offline run reaches (creative start, a real deploy and push, signed-in
    spaces, a Vast offer, keys, spaces serve/claim), built from the code that prints them, must fit their schemas; and wrong
    types must still be refused (the schemas are lenient, not empty).

When the live check is red or stale, the observations are printed between LPC-SCHEMA-OBS-BEGIN/END: save that text and run
`python docs/lpc/tools/gen_schemas.py --from FILE` to regenerate (or just `python docs/lpc/tools/gen_schemas.py`).
Where a command's output and its SPEC disagree, the schema says so in "x-drift" (findings for the command's owner); the test
prints them and does not fail on them.

Run: python -m unittest tests.test_lpc_json_schemas
"""
import importlib.util
import json
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
TOOLS = os.path.join(ROOT, "docs", "lpc", "tools")
SCHEMAS = os.path.join(ROOT, "docs", "lpc", "schemas")


def _load(name):
    spec = importlib.util.spec_from_file_location("lpc_" + name, os.path.join(TOOLS, name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


GEN = _load("gen_schemas")
CHECK = GEN.check

from lp.lpc import out as OUT  # noqa: E402


class Validator(unittest.TestCase):
    S = {
        "type": "object", "required": ["ok", "n"], "additionalProperties": False,
        "properties": {"ok": {"const": True}, "n": {"type": "integer"}, "s": {"type": ["string", "null"]},
                       "e": {"enum": ["a", "b"]}, "l": {"type": "array", "items": {"type": "object", "required": ["x"]}},
                       "r": {"$ref": "#/$defs/str"}},
        "$defs": {"str": {"type": "string", "minLength": 1}},
    }

    def test_fits(self):
        self.assertEqual(CHECK.validate({"ok": True, "n": 1, "s": None, "e": "a", "l": [{"x": 1}], "r": "y"}, self.S), [])

    def test_names_the_field(self):
        p = CHECK.validate({"ok": True, "n": 1, "new_field": 2}, self.S)
        self.assertEqual(p, ["$.new_field: not in the schema (additionalProperties is false)"])
        self.assertEqual(CHECK.validate({"ok": True}, self.S), ["$.n: missing (required)"])
        self.assertEqual(CHECK.validate({"ok": True, "n": "1"}, self.S), ["$.n: expected integer, got string"])
        self.assertEqual(CHECK.validate({"ok": True, "n": 1, "l": [{}]}, self.S), ["$.l[0].x: missing (required)"])
        self.assertIn("$.e:", CHECK.validate({"ok": True, "n": 1, "e": "z"}, self.S)[0])
        self.assertIn("$.r:", CHECK.validate({"ok": True, "n": 1, "r": ""}, self.S)[0])

    def test_bool_is_not_a_number_and_const_is_strict(self):
        self.assertEqual(CHECK.validate({"ok": True, "n": True}, self.S), ["$.n: expected integer, got boolean"])
        self.assertTrue(CHECK.validate({"ok": 1, "n": 1}, self.S))
        self.assertEqual(CHECK.validate(1.0, {"type": "number", "const": 1}), [])

    def test_if_then_else_any_one(self):
        s = {"if": {"properties": {"ok": {"const": True}}, "required": ["ok"]},
             "then": {"required": ["a"]}, "else": {"required": ["error"]}}
        self.assertEqual(CHECK.validate({"ok": True, "a": 1}, s), [])
        self.assertEqual(CHECK.validate({"ok": False}, s), ["$.error: missing (required)"])
        self.assertEqual(CHECK.validate(3, {"anyOf": [{"type": "string"}, {"type": "integer"}]}), [])
        self.assertTrue(CHECK.validate(3, {"oneOf": [{"type": "number"}, {"type": "integer"}]}))

    def test_infer_and_success_schema(self):
        s = GEN.infer([{"a": 1, "b": [1, 2.5], "n": None, "s": "x"}, {"a": None}], field=False)
        self.assertEqual(s["type"], "object")
        self.assertEqual(s["properties"]["a"]["type"], ["number", "null"])     # integer widened, null allowed
        self.assertEqual(s["properties"]["b"]["items"]["type"], "number")       # items: not nullable
        self.assertEqual(s["properties"]["s"]["type"], ["string", "null"])      # seen as a string only: null still allowed
        self.assertNotIn("type", s["properties"]["n"])                          # seen only as null: any type
        self.assertNotIn("required", s)
        oks = [{"ok": True, "a": 1, "b": 2}, {"ok": True, "a": 2}]
        one = GEN.success_schema({"a": "an a", "z": "true when z"}, oks, {}, ["offline", "offline"])
        self.assertEqual(one["required"], ["ok"])                              # one scenario is not a contract
        two = GEN.success_schema({"a": "an a", "z": "true when z"}, oks, {}, ["offline", "fake-api"])
        self.assertEqual(two["required"], ["ok", "a"])                         # SPEC field, every success, 2 scenarios
        self.assertTrue(two["additionalProperties"])
        self.assertTrue(two["properties"]["b"]["x-not-in-spec"])
        self.assertEqual(two["properties"]["z"]["type"], ["boolean", "null"])
        self.assertFalse(two["properties"]["z"]["x-observed"])
        self.assertNotIn("x-unverified", two)
        none = GEN.success_schema({"a": "an a"}, [], {}, [])
        self.assertTrue(none["x-unverified"])
        self.assertTrue(none["additionalProperties"])
        self.assertEqual(CHECK.unknown_fields({"ok": True, "a": 1, "new": 2}, {"$defs": {"success": two}}), ["new"])

    def test_spec_fields_reads_subcommand_json(self):
        spec = {"json": {"url": "u"}, "subcommand_json": {"ls|search": "items: [{uid, from}], total, page, pages",
                                                          "send --dry-run": "would_send, to"}}
        self.assertEqual(sorted(GEN.spec_fields(spec, "search")), ["items", "page", "pages", "total", "url"])
        self.assertEqual(sorted(GEN.spec_fields(spec, "send")), ["to", "url", "would_send"])
        self.assertEqual(sorted(GEN.spec_fields(spec)), ["url"])

    def test_error_schema_is_out_exit_table(self):
        err = CHECK.load(os.path.join(SCHEMAS, "error.schema.json"))
        self.assertEqual(sorted(err["properties"]["error"]["properties"]["code"]["enum"]),
                         sorted(n for n, (c, _m) in OUT.EXIT.items() if c))
        self.assertEqual(sorted(err["properties"]["exit_code"]["enum"]), sorted(c for c, _m in OUT.EXIT.values() if c))
        good = OUT.error_obj("not_found", "no such space", hint="lpc spaces ls", command="spaces")
        self.assertEqual(CHECK.validate(good, err), [])
        self.assertTrue(CHECK.validate(dict(good, exit_code=99), err))
        self.assertTrue(CHECK.validate({"ok": False, "error": "plain", "exit_code": 1}, err))

    def test_pack_roundtrip(self):
        obs = {"forms": ["x"], "runs": [], "netguard": []}
        self.assertEqual(GEN.unpack("noise\n%s\n%s\n%s\n" % (GEN.OBS_BEGIN, GEN.pack(obs), GEN.OBS_END)), obs)


class Static(unittest.TestCase):
    def test_files_match_spec(self):
        self.assertEqual(GEN.static_problems(GEN.agent_help()), [])

    def test_files_are_valid_json_with_both_branches(self):
        for name in sorted(os.listdir(SCHEMAS)):
            if name.endswith(".schema.json"):
                s = CHECK.load(os.path.join(SCHEMAS, name))
                self.assertEqual(s.get("$schema"), GEN.DRAFT, name)
                if name not in ("error.schema.json",):
                    self.assertIn("error", s["$defs"], name)


def _schema(form):
    return CHECK.load(os.path.join(SCHEMAS, GEN.form_file(form)))


# hand-written successes of code paths the offline runs cannot reach, shaped like the code that prints them (made-up values)
REALISTIC = [
    ("creative", "start (cmd_creative.py start_server)",
     {"ok": True, "url": "http://127.0.0.1:53121/", "pair": "pair-code", "pid": 4242, "port": 53121, "reused": False, "ms": 812,
      "dir": "/home/agent/site", "assets": True}),
    ("creative", "--status while running",
     {"ok": True, "running": True, "url": "http://127.0.0.1:53121/", "pid": 4242, "port": 53121, "dir": "/home/agent/site",
      "version": "0.4.1"}),
    ("creative", "reused", {"ok": True, "url": "http://127.0.0.1:53121/", "pid": 4242, "port": 53121, "reused": True, "opened": True}),
    ("deploy", "Cloudflare Pages + a domain (ship.py deploy_pages + attach_domain)",
     {"ok": True, "kind": "pages", "project": "site", "branch": "main", "url": "https://site.pages.dev",
      "deployment_url": "https://0a1b2c3d.site.pages.dev", "files": 12, "cname_target": "site.pages.dev", "verified": True,
      "status": 200, "verify_secs": 3.2, "domain": "www.example.com", "zone": "example.com", "domain_url": "https://www.example.com",
      "domain_verified": False}),
    ("deploy", "Workers", {"ok": True, "kind": "workers", "worker": "site", "url": "https://site.someone.workers.dev",
                           "verified": False, "status": None}),
    ("push", "a new private repo (ship.py push)",
     {"ok": True, "repo": "someone/site", "remote": "https://github.com/someone/site.git", "branch": "main",
      "commit": "0123456789abcdef0123456789abcdef01234567", "created": True, "fresh_git": False,
      "url": "https://github.com/someone/site", "private": True}),
    ("spaces", "signed in", {"ok": True, "spaces": [], "api": "http://127.0.0.1:7781/", "handle": "qa_handle", "signed_in": True,
                            "account": "qa_handle", "sync": "on"}),
    ("gpu prices", "a real Vast offer",
     {"ok": True, "offers": [{"disk_gb": 50, "dph": 0.42, "gpu": "RTX 4090", "id": "vast:123", "provider": "vast",
                              "reliability": 0.987, "vram_gb": 24, "where": "US"}], "errors": []}),
    ("keys add", "cmd_keys.add", {"ok": True, "added": "openai", "vault_name": "OPENAI_API_KEY", "hint": "sk-…cdef",
                                      "replaced": False, "check": "skipped", "serves": ["gen image"], "where": "this computer"}),
    ("keys rm", "cmd_keys.rm", {"ok": True, "removed": "openai", "vault_name": "OPENAI_API_KEY", "had": True}),
    ("spaces claim", "spaces.claim_handle", {"ok": True, "handle": "qa_handle", "account": "qa_handle", "claimed": True,
                                             "already": False}),
    ("spaces serve", "spaces_api.serve", {"ok": True, "pid": 4242, "port": 7781, "url": "http://127.0.0.1:7781/", "token": "t"}),
]


class Realistic(unittest.TestCase):
    def test_real_code_paths_fit(self):
        fails = []
        for form, what, obj in REALISTIC:
            fails += ["%s (%s): %s" % (form, what, p) for p in CHECK.validate(obj, _schema(form))]
        self.assertEqual(fails, [], "\n" + "\n".join(fails))

    def test_gen_models_with_real_values(self):
        s = _schema("gen")
        model = {"id": "m", "label": "M", "kind": "image", "available": True, "own": False, "note": "beta", "off": "needs a key",
                 "payg_credits": 12.5, "seconds": [5, 10], "credits": {"1K": 2, "2K": 4}, "per": "image"}
        self.assertEqual(CHECK.validate({"ok": True, "models": [model]}, s), [])

    def test_agent_help_prompts_may_be_text(self):
        ah = GEN.agent_help()
        for c in ah["commands"].values():
            c["prompts"] = "a confirm before replacing"
        self.assertEqual(CHECK.validate(ah, CHECK.load(os.path.join(SCHEMAS, "agent-help.schema.json"))), [])

    def test_unobserved_forms_are_open_and_marked(self):
        for name in sorted(os.listdir(SCHEMAS)):
            if name.endswith(".schema.json") and name not in ("error.schema.json", "help.schema.json"):
                s = CHECK.load(os.path.join(SCHEMAS, name))
                succ = s["$defs"]["success"]
                self.assertIs(succ["additionalProperties"], True, name)
                self.assertEqual(bool(succ.get("x-unverified")), s["x-observed-successes"] == 0, name)
                self.assertEqual(s["x-unverified"], s["x-observed-successes"] == 0, name)
                self.assertTrue(s["$id"].startswith(GEN.ID), name)

    def test_wrong_types_are_still_refused(self):
        self.assertTrue(CHECK.validate({"ok": True, "running": "yes"}, _schema("creative")))
        self.assertTrue(CHECK.validate({"ok": True, "offers": [{"dph": "cheap"}]}, _schema("gpu prices")))
        self.assertTrue(CHECK.validate({"ok": True, "offers": "none"}, _schema("gpu prices")))
        self.assertTrue(CHECK.validate({"ok": "yes"}, _schema("whoami")))
        self.assertTrue(CHECK.validate({"ok": False, "error": {"code": "nope", "message": "x"}, "exit_code": 1}, _schema("whoami")))

    def test_cli_reads_utf8_and_strict(self):
        import subprocess
        tool = os.path.join(TOOLS, "schema_check.py")
        path = os.path.join(SCHEMAS, GEN.form_file("spaces claim"))
        obj = json.dumps({"ok": True, "handle": "qa", "note": "caf\u00e9 \u2713 \u3041", "brand_new": 1}, ensure_ascii=False).encode("utf-8")
        env = dict(os.environ, PYTHONIOENCODING="cp1252", PYTHONUTF8="0", LC_ALL="C")
        r = subprocess.run([sys.executable, tool, path], input=obj, capture_output=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = subprocess.run([sys.executable, tool, "--strict", path], input=obj, capture_output=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 1)
        self.assertIn(b"brand_new", r.stderr)


class Live(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.obs = GEN.observe()
        cls.dumped = False

    def dump(self):
        if not Live.dumped:
            Live.dumped = True
            sys.stderr.write("\n%s\n%s\n%s\n" % (GEN.OBS_BEGIN, GEN.pack(self.obs), GEN.OBS_END))

    def test_no_network(self):
        self.assertEqual(self.obs["netguard"], [], "runs tried to leave the computer")

    def test_every_form_ran(self):
        ran = {r["form"] for r in self.obs["runs"]}
        self.assertEqual([f for f in self.obs["forms"] if f not in ran], [])
        self.assertTrue(any(r["scenario"] == "fake-api" and r["rc"] == 0 for r in self.obs["runs"]), "nothing worked on the fake API")

    def test_outputs_fit_their_schemas(self):
        names = {c: n for n, (c, _m) in OUT.EXIT.items()}
        cache, fails, drift, stale = {}, [], {}, []
        for r in self.obs["runs"]:
            tag = "lpc %s [%s] exit %s" % (" ".join(r["argv"]), r["scenario"], r["rc"])
            d = GEN.parse_one(r["out"])
            if d is None:
                fails.append("%s: stdout is not one JSON object: %r (stderr %r)" % (tag, r["out"][:200], r["err"][-200:]))
                continue
            name = "help.schema.json" if r["kind"] == "help" else GEN.form_file(r["form"])
            if name not in cache:
                path = os.path.join(SCHEMAS, name)
                cache[name] = CHECK.load(path) if os.path.exists(path) else None
            s = cache[name]
            if s is None:
                fails.append("%s: no schema %s" % (tag, name))
                continue
            for p in CHECK.validate(d, s):
                fails.append("%s: %s" % (tag, p))
            if r["kind"] == "run" and d.get("ok") is True and "x-form" in s:
                stale += ["%s: $.%s is not listed in %s" % (tag, k, name) for k in CHECK.unknown_fields(d, s)]
                if s.get("x-observed-successes") == 0:
                    stale.append("%s: %s is x-unverified but this run succeeded" % (tag, name))
            if bool(d.get("ok")) != (r["rc"] == 0):
                fails.append("%s: ok=%r" % (tag, d.get("ok")))
            if r["rc"] not in (0, None):
                e = d.get("error") if isinstance(d.get("error"), dict) else {}
                if d.get("exit_code") != r["rc"] or e.get("code") != names.get(r["rc"]):
                    fails.append("%s: error.code %r / exit_code %r do not match the exit" % (tag, e.get("code"), d.get("exit_code")))
            if r["kind"] == "usage" and r["rc"] != 2:
                fails.append("%s: a bogus option must exit 2 (usage)" % tag)
        for name, s in cache.items():
            if s and s.get("x-drift", {}).get("not_in_spec"):
                drift[s["x-form"]] = s["x-drift"]["not_in_spec"]
        if drift:
            sys.stderr.write("\nSPEC drift (findings for owners): %s\n" % json.dumps(drift, sort_keys=True))
        if stale:
            sys.stderr.write("\nschemas are stale (regenerate from the observations below): %d\n%s\n" % (len(stale), "\n".join(stale)))
            if os.environ.get("LPC_SCHEMA_STRICT") == "1":
                fails += stale
        if fails or stale:
            self.dump()
        self.assertEqual(fails, [], "\n" + "\n".join(fails))


if __name__ == "__main__":
    unittest.main()
