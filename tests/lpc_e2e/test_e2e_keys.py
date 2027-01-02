"""End-to-end: `lpc keys own add|ls|rm|providers` and then `lpc gen` on that own key, as a person or an agent runs them.

Every step starts the real command in a child process with a clean temp HOME (file-backed vault master, never the keychain),
the LogicPacks API on a closed port, and tests/fakes/fake_providers.py on 127.0.0.1 as OpenAI. The key is a random canary made
at run time (this file holds none). While each command runs, a sampler reads every process command line (and, on Linux, the
environment of our own processes) and the test fails if the canary shows up there, on stdout/stderr, or in plain text in HOME.

The provider check (`GET <base>/models`) uses lp/ownproviders.py's fixed https bases, which have no environment override, so
these commands run through tests/lpc_e2e/lpc_bases.py: it points those bases at the fake (loopback only) and calls lpc's own
main(). `lpc gen` reads LP_OWN_BASE_OPENAI (lp/ownmedia.py) like test_e2e_gen does.

    python3.12 -m unittest tests.lpc_e2e.test_e2e_keys -v
"""
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

try:
    from . import run as R
except ImportError:                       # run as a plain file / from tests/lpc_e2e
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import run as R

sys.path.insert(0, R.REPO)
sys.path.insert(0, os.path.join(R.REPO, "scripts"))
from lpc_secret_scan import Canary, process_argvs, scan_text, scan_tree  # noqa: E402
from tests.fakes.fake_providers import FakeProviders  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
SHIM = os.path.join(HERE, "lpc_bases.py")
EXIT = {"ok": 0, "usage": 2, "needs_confirm": 5, "not_found": 6, "forbidden": 13}     # lp/lpc/out.py EXIT (documented)


def canary():
    """A key the fake accepts (lp/mock/openai_mock.py wants sk-lpmock-<alnum>), random per run."""
    return "sk-lpmock-" + secrets.token_hex(20)


class Sampler:
    """Lists every process command line (scripts/lpc_secret_scan.process_argvs: ps, else /proc) and, where /proc is there,
    reads /proc/<pid>/environ of the processes we may read, every few ms until stopped. hits: Findings (never the secret)."""

    def __init__(self, canaries):
        self.canaries = canaries
        self.hits, self.samples, self.method = [], 0, None
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._loop, daemon=True)

    def __enter__(self):
        self._t.start()
        return self

    def __exit__(self, *a):
        self._stop.set()
        self._t.join(15)

    def _loop(self):
        proc = os.path.isdir("/proc/self")
        while not self._stop.is_set():
            self.method, rows = process_argvs(self.method)
            for pid, cmdl in rows:
                self.hits += scan_text(cmdl, self.canaries, where="argv of pid %d" % pid)
            if proc:
                for pid in os.listdir("/proc"):
                    if pid.isdigit():
                        try:
                            with open("/proc/%s/environ" % pid, "rb") as f:
                                self.hits += scan_text(f.read(), self.canaries, where="environ of pid %s" % pid)
                        except OSError:
                            pass
            if rows:
                self.samples += 1
            self._stop.wait(0.02)


@R.skip_unless_lpc("cmd_keys", "run")
class KeysOwnE2E(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lpc-e2e-keys-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "home")
        self.work = os.path.join(self.tmp, "project")
        os.makedirs(self.home)
        os.makedirs(self.work)
        self.fp = FakeProviders().start()
        self.addCleanup(self.fp.stop)
        self.good, self.bad = canary(), canary()
        self.fp.require_key("openai", self.good)
        self.canaries = [Canary("GOOD_KEY", self.good, fixed="sk-lpmock-"), Canary("BAD_KEY", self.bad, fixed="sk-lpmock-")]

    # -------------------------------------------------------------- running the real command
    def env(self, **extra):
        e = R.lpc_env(self.home, LPC_E2E_PROVIDER_BASES=json.dumps({"openai": self.fp.url("openai", "/v1")}),
                      LP_OWN_BASE_OPENAI=self.fp.url("openai", "/v1"), LP_OWN_TICK="0.05", **extra)
        return e

    def lpc(self, *argv, stdin=None, timeout=90):
        """The real lpc (through the base shim) in a child; stdin is a pipe with `stdin` or /dev/null. Sampled for the keys."""
        cmd = [R.python(), SHIM] + list(argv)
        with Sampler(self.canaries) as s:
            p = subprocess.Popen(cmd, env=self.env(), cwd=self.work, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL)
            o, e = p.communicate(stdin, timeout=timeout)
        r = subprocess.CompletedProcess(cmd, p.returncode, o, e)
        self.assertEqual([str(h) for h in s.hits], [], "a key was visible in a process during: lpc %s" % " ".join(argv))
        self.assertGreater(s.samples, 0, "the process sampler never got a listing (%s)" % s.method)
        leaks = scan_text(o, self.canaries, where="stdout") + scan_text(e, self.canaries, where="stderr")
        self.assertEqual([str(x) for x in leaks], [], "lpc %s printed a key (or a piece of it)" % " ".join(argv))
        self.assertNotIn("Traceback", e)
        return r

    def js(self, r):
        lines = [x for x in r.stdout.splitlines() if x.strip()]
        self.assertEqual(len(lines), 1, "stdout must be one JSON line (rc %s): %r / %r" % (r.returncode, r.stdout, r.stderr[-600:]))
        return json.loads(lines[0])

    def home_leaks(self):
        """Canary findings in every file under HOME (the vault must hold the key encrypted only; keys.json a masked hint)."""
        found, n = scan_tree(self.home, self.canaries)
        self.assertGreater(n, 0)
        return [str(x) for x in found]

    def vault_get(self, name):
        """Reads the vault the way lpc does, in a child with the same HOME (the value never leaves that child: only its sha)."""
        code = ("import hashlib,sys; from lp.keycmds import _vault; v=_vault().get(sys.argv[1]); "
                "print(hashlib.sha256(v.encode()).hexdigest() if v else '-')")
        r = subprocess.run([R.python(), "-c", code, name], env=self.env(), cwd=self.work, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr[-600:])
        return r.stdout.strip()

    def route(self, feature):
        r = subprocess.run([R.python(), "-m", "lp.lpc.account", feature], env=self.env(), cwd=self.work, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr[-600:])
        self.assertEqual(scan_text(r.stdout + r.stderr, self.canaries), [])
        return json.loads(r.stdout)

    # -------------------------------------------------------------- the whole journey
    def test_refused_then_accepted_ls_rm_idempotent_and_gen_uses_the_own_key(self):
        import hashlib

        # providers: the table an agent reads first
        r = self.lpc("keys", "own", "providers", "--json")
        self.assertEqual(r.returncode, 0, r.stderr[-600:])
        d = self.js(r)
        rows = {x["name"]: x for x in d["providers"]}
        for p in ("openai", "anthropic", "google", "openrouter", "replicate", "vast", "fal"):
            self.assertIn(p, rows)
            self.assertEqual(set(rows[p]), {"name", "label", "kind", "vault_name"})
        self.assertEqual(rows["openai"]["vault_name"], "OPENAI_API_KEY")

        # empty ls
        d = self.js(self.lpc("keys", "own", "ls", "--json"))
        self.assertEqual((d["keys"], d["env"]), ([], []))

        # a refused key: the provider answers 401 -> exit 13 (forbidden), nothing kept
        r = self.lpc("keys", "own", "add", "openai", "--stdin", "--json", stdin=self.bad + "\n")
        self.assertEqual(r.returncode, EXIT["forbidden"], "rc %s: %s %s" % (r.returncode, r.stdout, r.stderr[-400:]))
        d = self.js(r)
        self.assertIs(d.get("ok"), False)
        self.assertEqual(d["error"]["code"], "forbidden")
        self.assertIn("openai", d["error"]["message"])
        self.assertEqual(self.vault_get("OPENAI_API_KEY"), "-", "a refused key was kept")
        checks = [q for q in self.fp.requests("openai") if q["path"].endswith("/models")]
        self.assertEqual(len(checks), 1, "the provider was not asked (or asked twice)")
        self.assertEqual(checks[0]["headers"].get("authorization"), "[redacted]")
        self.assertTrue(self.fp.has_auth("openai", self.bad))
        self.assertEqual(self.js(self.lpc("keys", "own", "ls", "--json"))["keys"], [])

        # the accepted key: checked ok, stored in the vault (encrypted), never echoed
        r = self.lpc("keys", "own", "add", "openai", "--stdin", "--json", stdin=self.good + "\n")
        self.assertEqual(r.returncode, 0, r.stderr[-600:])
        d = self.js(r)
        self.assertEqual((d["added"], d["vault_name"], d["check"], d["replaced"], d["where"]),
                         ("openai", "OPENAI_API_KEY", "ok", False, "this computer"))
        self.assertIn("image", d["serves"])
        self.assertTrue(d["hint"] and self.good not in d["hint"])
        self.assertTrue(self.fp.has_auth("openai", self.good))
        self.assertEqual(self.vault_get("OPENAI_API_KEY"), hashlib.sha256(self.good.encode()).hexdigest())
        self.assertEqual(self.home_leaks(), [], "a key (or a piece of it) sits readable under HOME")

        # ls --json: the documented shape, masked
        d = self.js(self.lpc("keys", "own", "ls", "--json"))
        self.assertEqual(set(d) - {"ok", "command", "exit_code"}, {"keys", "env"})      # out.emit's envelope + the payload
        self.assertEqual((d.get("ok"), d.get("exit_code")), (True, 0))
        self.assertEqual(d["env"], [])
        self.assertEqual(len(d["keys"]), 1)
        row = d["keys"][0]
        self.assertEqual(set(row), {"provider", "vault_name", "hint", "added", "serves", "checked"})
        self.assertEqual((row["provider"], row["vault_name"], row["checked"]), ("openai", "OPENAI_API_KEY", "ok"))
        self.assertIn("image", row["serves"])
        r = self.lpc("keys", "own", "ls")                     # human text: one masked line
        self.assertEqual(r.returncode, 0)
        self.assertIn("OPENAI_API_KEY", r.stdout)

        # adding again without --yes may not prompt here: exit 5, the stored key is kept
        r = self.lpc("keys", "own", "add", "openai", "--stdin", "--json", stdin=canary() + "\n")
        self.assertEqual(r.returncode, EXIT["needs_confirm"], r.stdout)
        self.assertEqual(self.vault_get("OPENAI_API_KEY"), hashlib.sha256(self.good.encode()).hexdigest())

        # the account route for image is "own" with no sign-in, and lpc gen image picks it and calls the fake with this key
        c = self.route("image")
        self.assertEqual((c["route"], c["signed_in"]), ("own", False))
        before = len(self.fp.requests("openai"))
        r = self.lpc("gen", "image", "a lighthouse at dusk", "--json", timeout=120)
        self.assertEqual(r.returncode, 0, "rc %s: %s %s" % (r.returncode, r.stdout[-400:], r.stderr[-600:]))
        g = self.js(r)
        self.assertIs(g.get("ok"), True)
        self.assertEqual((g["provider"], g["own_key"], g["credits"]), ("openai", True, 0))
        self.assertTrue(g["model"].startswith("own:openai/"), g["model"])
        self.assertTrue(os.path.isfile(g["file"]) and os.path.getsize(g["file"]) == g["bytes"] > 0)
        with open(g["file"], "rb") as fh:
            self.assertEqual(fh.read(8), b"\x89PNG\r\n\x1a\n")
        sent = [q for q in self.fp.requests("openai")[before:] if q["path"].endswith("/images/generations")]
        self.assertEqual(len(sent), 1, "gen did not call the fake OpenAI images endpoint")
        self.assertEqual(sent[0]["body"]["prompt"], "a lighthouse at dusk")
        self.assertEqual(sent[0]["status"], 200)

        # rm: needs --yes here; then removes; a second rm is a clean not_found (6) and changes nothing
        r = self.lpc("keys", "own", "rm", "openai", "--json")
        self.assertEqual(r.returncode, EXIT["needs_confirm"], r.stdout)
        self.assertNotEqual(self.vault_get("OPENAI_API_KEY"), "-")
        d = self.js(self.lpc("keys", "own", "rm", "openai", "--yes", "--json"))
        self.assertEqual((d["removed"], d["vault_name"], d["had"]), ("openai", "OPENAI_API_KEY", True))
        self.assertEqual(self.vault_get("OPENAI_API_KEY"), "-")
        for _ in range(2):
            r = self.lpc("keys", "own", "rm", "openai", "--yes", "--json")
            self.assertEqual(r.returncode, EXIT["not_found"], r.stdout)
            d = self.js(r)
            self.assertEqual(d["error"]["code"], "not_found")
            self.assertEqual(self.js(self.lpc("keys", "own", "ls", "--json"))["keys"], [])

        # with the key gone, image has no route and gen says so plainly (3, not signed in), calling no provider
        self.assertEqual(self.route("image")["route"], "none")
        before = len(self.fp.requests("openai"))
        r = self.lpc("gen", "image", "a lighthouse", "--json")
        self.assertEqual(r.returncode, 3, r.stdout[-400:])
        self.assertEqual(len(self.fp.requests("openai")), before, "a provider was called with no key")

    def test_the_sampler_sees_a_key_in_argv(self):
        # the canary check itself must work: a process that carries the key in its argv is found
        with Sampler(self.canaries) as s:
            p = subprocess.Popen([R.python(), "-c", "import time; time.sleep(1.5)", self.good])
            p.wait(30)
        self.assertTrue(any("GOOD_KEY" in str(h) for h in s.hits), "the sampler missed a key in argv (%s)" % s.method)

    def test_unreachable_provider_keeps_the_key_and_says_so(self):
        self.fp.fail("openai", 503, times=None)
        r = self.lpc("keys", "own", "add", "openai", "--stdin", "--json", stdin=self.good + "\n")
        self.assertEqual(r.returncode, 0, r.stderr[-600:])
        self.assertEqual(self.js(r)["check"], "unreachable")
        self.assertNotEqual(self.vault_get("OPENAI_API_KEY"), "-")

    def test_no_check_and_usage_errors(self):
        r = self.lpc("keys", "own", "add", "openai", "--stdin", "--no-check", "--json", stdin=self.bad + "\n")
        self.assertEqual(r.returncode, 0, r.stderr[-600:])
        self.assertEqual(self.js(r)["check"], "skipped")
        self.assertEqual(self.fp.requests("openai"), [], "--no-check still called the provider")
        r = self.lpc("keys", "own", "add", "nosuchprovider", "--stdin", "--json", stdin=self.good + "\n")
        self.assertEqual(r.returncode, EXIT["usage"])
        self.assertEqual(self.js(r)["error"]["code"], "usage")
        r = self.lpc("keys", "own", "add", "openai", "--json")            # nothing handed in, no TTY
        self.assertEqual(r.returncode, EXIT["needs_confirm"])


if __name__ == "__main__":
    unittest.main()
