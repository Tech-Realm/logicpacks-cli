"""lpc gpu prices / ls / status / stop end-to-end, across every provider, with fakes only (no real provider, no money).

Every test runs the REAL router (lp.lpc.main, what the `lpc` console script runs) in a subprocess with a temp HOME/LP_HOME,
against the gpukit fakes on 127.0.0.1:
  vast        tests/gpukit/vastdialect.py      (LP_VAST_BASE, VAST_API_KEY)
  runpod      tests/gpukit/bridged.py dialects (LP_GPUPROV_RUNPOD_BASE, RUNPOD_API_KEY)
  lambda                                      (LP_GPUPROV_LAMBDA_BASE, LAMBDA_API_KEY)
  tensordock                                  (LP_GPUPROV_TENSORDOCK_BASE, TENSORDOCK_API_KEY)
  modal       FakeModalApi over the kit's REST fake. Modal has no HTTP API (the modal SDK talks gRPC), so the child is started
              through a three-line launcher that swaps lp.gpuprov.modal_sbx.ModalApi for FakeModalApi and then runs
              lp.lpc.main as __main__; nothing else is patched. Without GPUE2E_MODAL_TOKEN Modal is "not set up".
  pool        tests/fakes/fake_lp_api.py (LogicPacks credits; LOGICPACKS_API_KEY = a key the fake minted)
and a fake ssh client (LPC_SSH) that answers lp-guard's check and "true". Rentals are made with the plain
`lpc gpu GPU --provider X --yes --json --hours 1 --no-idle-stop` (no -- COMMAND, no M17 modes, no sync).

Pinned:
  - prices --json: offers from every provider that is set up, cheapest first, each with provider and dph;
  - a provider that does not answer: prices exits 12 (network) with plain words and "nothing was rented"; ls still answers
    from this computer's records; stop exits 1 and keeps the record running (it may still bill), a rerun stops it;
  - the LogicPacks API down, credits the only route: exit 4 (api_unavailable), plain words, no 5xx body or errno;
  - a provider key refused (HTTP 401): exit 13 (forbidden), the key never printed;
  - stop is idempotent: a second stop of the same id exits 0, says it had already ended, and adds no destroy call;
  - the cost line: human stop prints "cost $x", --json stop carries total_cost and cost_so_far, ls carries cost_usd;
  - `lpc gpu status` never rents anything;
  - fixed here (they exited 1 with "[Errno 111]" in the message before): RunPod/Lambda/TensorDock/Modal errors carry
    e.unreachable / e.lpc from lp/gpuprov/bridge.py (_tag), Vast's 401/403 carries e.lpc = "forbidden" (lp/machine/vastapi.py);
  - no real network: tests/netguard's socket guard runs in every child (PYTHONPATH + LPC_NETGUARD_LOG) and in this
    process; each test fails when the log has an entry. No provider key shows up in any output or file.

Run: python -m unittest tests.lpc_e2e.test_e2e_gpu_providers
"""
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
GPUKIT = os.path.join(REPO, "tests", "gpukit")
GUARD_DIR = os.path.join(REPO, "tests", "netguard")
for _p in (REPO, GPUKIT, GUARD_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests.lpc_e2e import run as R                                   # noqa: E402
from tests.gpukit.fakerental import FakeRentalServer, RentalModel     # noqa: E402
from tests.gpukit.bridged import DIALECTS, MODAL_OFFERS               # noqa: E402
from tests.gpukit.vastdialect import VastDialect                      # noqa: E402
from tests.fakes.fake_lp_api import FakeLpApi                          # noqa: E402
import lpc_netguard                                                    # noqa: E402

KEY_ENV = {"vast": "VAST_API_KEY", "runpod": "RUNPOD_API_KEY", "lambda": "LAMBDA_API_KEY", "tensordock": "TENSORDOCK_API_KEY"}
BASE_ENV = {"vast": "LP_VAST_BASE", "runpod": "LP_GPUPROV_RUNPOD_BASE", "lambda": "LP_GPUPROV_LAMBDA_BASE",
            "tensordock": "LP_GPUPROV_TENSORDOCK_BASE", "modal": "GPUE2E_MODAL_BASE"}
PROVIDERS = ("vast", "runpod", "lambda", "tensordock", "modal")
RENT_GPU = {"vast": "RTX4090", "runpod": "RTX4090", "lambda": "RTX4090", "tensordock": "RTX4090", "modal": "T4", "pool": "RTX4090"}

FAKE_SSH = r'''
import json, os, sys
with open(os.environ["FAKE_SSH_LOG"], "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
cmd = sys.argv[-1] if len(sys.argv) > 1 else ""
if "guard" in cmd:
    print("guard-ok")
    sys.exit(0)
if cmd == "true":
    sys.exit(0)
print("ran:" + cmd)
'''

# the child's entry point: lp.lpc.main as __main__, with Modal's SDK wrapper swapped for the kit's FakeModalApi (only that)
LAUNCHER = r'''
import os, runpy, sys
sys.path.insert(0, os.environ["GPUE2E_GPUKIT"])
import bridged
from lp.gpuprov import modal_sbx
_base = os.environ.get("GPUE2E_MODAL_BASE") or "http://127.0.0.1:9"
_tok = os.environ.get("GPUE2E_MODAL_TOKEN") or None
modal_sbx.ModalApi = lambda *a, **k: bridged.FakeModalApi(_base, lambda: _tok)
sys.argv = ["lpc"] + sys.argv[1:]
runpy.run_module("lp.lpc.main", run_name="__main__", alter_sys=True)
'''


def _key(name):
    return "fk%s%s" % (name[:3], secrets.token_hex(16))          # made up per run; no provider would take it


class _Rig:
    """The fakes of one test: a FakeRentalServer per provider (started on demand), the fake LogicPacks API, the child env."""

    def __init__(self, home):
        self.home = home
        self.fakes, self.keys = {}, {}
        self.api = None
        self.api_key = None

    def fake(self, name):
        if name not in self.fakes:
            k = _key(name)
            if name == "vast":
                f = FakeRentalServer(key=k, dialect=VastDialect(), gone_after=0, boot_polls=1)
            elif name == "modal":
                f = FakeRentalServer(key=k, model=RentalModel(offers=MODAL_OFFERS, gone_after=0, boot_polls=1))
            else:
                f = FakeRentalServer(key=k, dialect=DIALECTS[name](), gone_after=0, boot_polls=1)
            f.start()
            self.fakes[name], self.keys[name] = f, k
        return self.fakes[name]

    def lp_api(self, mode="ok"):
        if self.api is None:
            self.api = FakeLpApi(mode=mode, gpu_polls=0, gpu_credits=200.0).start()
            self.api_key = self.api.mint_key()
        return self.api

    def creates(self):
        return {n: f.model.calls.get("create", 0) for n, f in self.fakes.items()}

    def close(self):
        for f in self.fakes.values():
            f.stop()
        if self.api is not None:
            self.api.stop()


@R.skip_unless_lpc("cmd_gpu", "run")
class GpuProvidersE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._guard_log = None
        fd, cls._guard_log = tempfile.mkstemp(prefix="lpc-gpu-e2e-netguard-", suffix=".log")
        os.close(fd)
        if not lpc_netguard.installed():
            lpc_netguard.install(cls._guard_log)       # this process too (the fakes, the checks)
            cls._own_guard = True
        else:
            cls._own_guard = False

    @classmethod
    def tearDownClass(cls):
        if cls._own_guard:
            lpc_netguard.uninstall()                   # the rest of a unittest run (CI discover) must not stay guarded
        if cls._guard_log and os.path.exists(cls._guard_log):
            os.remove(cls._guard_log)

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lpc-gpu-e2e-")
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)
        self.rig = _Rig(self.home)
        self.launcher = os.path.join(self.tmp, "lpc_launch.py")
        with open(self.launcher, "w") as f:
            f.write(LAUNCHER)
        fs = os.path.join(self.tmp, "fake_ssh.py")
        with open(fs, "w") as f:
            f.write(FAKE_SSH)
        self.sshlog = os.path.join(self.tmp, "ssh.log")
        self.guard = os.path.join(self.tmp, "netguard.log")
        open(self.guard, "w").close()
        self.base_env = R.lpc_env(self.home)
        self.base_env.update({
            "PYTHONPATH": os.pathsep.join([GUARD_DIR, R.pythonpath()]), "LPC_NETGUARD_LOG": self.guard,
            "PYTHONUNBUFFERED": "1", "LP_MACHINE_NO_REAP": "1", "LPC_GPU_POLL_S": "0.01", "LPC_NO_BROWSER": "1",
            "LPC_SSH": json.dumps([sys.executable, fs]), "FAKE_SSH_LOG": self.sshlog, "GPUE2E_GPUKIT": GPUKIT,
        })
        for n in ("MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET", "MODAL_SERVER_URL", "MODAL_PROFILE", "MODAL_CONFIG_PATH",
                  "RUNPOD_API_KEY", "LAMBDA_API_KEY", "TENSORDOCK_API_KEY", "TENSORDOCK_API_TOKEN"):
            self.base_env.pop(n, None)
        self.base_env["MODAL_CONFIG_PATH"] = os.path.join(self.home, "no-modal.toml")

    def tearDown(self):
        self.rig.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ------------------------------------------------------------------ helpers
    def env(self, *names, pool=None, down=(), refused=(), **extra):
        """child env with these providers set up (key + base at its fake); down: base at a closed port; refused: a wrong key.
        pool: None (not signed in), "ok" (signed in, API answers) or "down" (signed in, API does not answer)."""
        e = dict(self.base_env)
        for n in names:
            f = self.rig.fake(n)
            base = "http://127.0.0.1:%d" % R.closed_port() if n in down else f.base_url
            key = _key(n) if n in refused else self.rig.keys[n]
            e[BASE_ENV[n]] = base
            if n == "modal":
                e["GPUE2E_MODAL_TOKEN"] = key
            else:
                e[KEY_ENV[n]] = key
        if pool:
            api = self.rig.lp_api()
            e.update(api.env)
            e["LP_HOME"], e["HOME"] = self.base_env["LP_HOME"], self.home
            e["LOGICPACKS_API_KEY"] = self.rig.api_key
            if pool == "down":
                dead = "http://127.0.0.1:%d" % R.closed_port()
                for k, v in api.env.items():
                    if isinstance(v, str) and v.startswith(api.url):
                        e[k] = dead + v[len(api.url):]
        e.update({k: str(v) for k, v in extra.items()})
        return e

    def lpc(self, env, *args, timeout=150):
        t0 = time.time()
        p = subprocess.run([sys.executable, self.launcher, "gpu"] + list(args), env=env, cwd=self.tmp,
                             stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
        p.secs = time.time() - t0
        both = p.stdout + p.stderr
        self.assertNotIn("Traceback", both, both[-3000:])
        for n, k in self.rig.keys.items():
            self.assertNotIn(k, both, "the %s key was printed" % n)
        if self.rig.api_key:
            self.assertNotIn(self.rig.api_key, both, "the LogicPacks key was printed")
        self.assertNetguardQuiet()
        return p

    def assertNetguardQuiet(self):
        got, _ = lpc_netguard.read(self.guard, 0)
        self.assertEqual(got, [], "netguard: a child tried to reach the network: %s" % got[:3])
        if self._own_guard:
            mine, _ = lpc_netguard.read(self._guard_log, 0)
            self.assertEqual(mine, [], "netguard (test process): %s" % mine[:3])

    def one_json(self, p):
        lines = [l for l in p.stdout.splitlines() if l.strip()]
        try:
            return json.loads(p.stdout)
        except ValueError:
            self.assertEqual(len(lines), 1, "stdout must be one JSON value:\n%s\nstderr:\n%s" % (p.stdout, p.stderr))
            return json.loads(lines[0])

    def err(self, p, code, kind):
        self.assertEqual(p.returncode, code, "want exit %d (%s):\nstdout %s\nstderr %s" % (code, kind, p.stdout, p.stderr))
        d = self.one_json(p)
        self.assertIs(d.get("ok"), False, d)
        self.assertEqual(d["exit_code"], code, d)
        self.assertEqual(d["error"]["code"], kind, d)
        msg = d["error"]["message"]
        for bad in ("urlopen", "Errno", "errno", "ConnectionRefused", "Traceback", "HTTPError", "127.0.0.1:"):
            self.assertNotIn(bad, msg, "raw transport detail in the message: %r" % msg)
        return d

    def rent(self, name, env):
        p = self.lpc(env, RENT_GPU[name], "--provider", name, "--yes", "--json", "--hours", "1", "--no-idle-stop")
        self.assertEqual(p.returncode, 0, "rent on %s failed:\n%s\n%s" % (name, p.stdout, p.stderr))
        d = self.one_json(p)
        self.assertEqual(d["provider"], name, d)
        self.assertEqual(d["state"], "running", d)
        self.assertTrue(d["id"].startswith("gpu-"), d)
        self.assertIn("cost_so_far", d)
        return d

    def listed(self, name, provider_id):
        if name == "pool":
            l = self.rig.api._launches.get(provider_id)
            return bool(l) and l["state"] not in ("destroyed", "failed")
        if name == "vast":
            return self.rig.fakes[name].listed("i%04d" % int(provider_id))
        return self.rig.fakes[name].listed(provider_id)

    def no_key_in_files(self):
        secrets_ = list(self.rig.keys.values()) + ([self.rig.api_key] if self.rig.api_key else [])
        for dp, _, fs in os.walk(self.home):
            for f in fs:
                path = os.path.join(dp, f)
                try:
                    with open(path, errors="replace") as fh:
                        text = fh.read()
                except OSError:
                    continue
                for s in secrets_:
                    self.assertNotIn(s, text, "a key was written to %s" % path)

    # ------------------------------------------------------------------ prices
    def test_prices_lists_every_provider_cheapest_first(self):
        e = self.env(*PROVIDERS, pool="ok")
        p = self.lpc(e, "prices", "--json")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        d = self.one_json(p)
        self.assertEqual(d["errors"], [], d)
        got = {o["provider"] for o in d["offers"]}
        # prices shows the 8 cheapest overall: ask each provider alone as well, so none hides behind cheaper ones
        self.assertTrue(got, d)
        dphs = [o["dph"] for o in d["offers"]]
        self.assertEqual(dphs, sorted(dphs), "cheapest first")
        self.assertTrue(all(o["dph"] > 0 for o in d["offers"]), "a $0 or unavailable offer leaked: %s" % d["offers"])
        for name in PROVIDERS + ("pool",):
            p = self.lpc(e, "prices", "--provider", name, "--json")
            self.assertEqual(p.returncode, 0, "%s: %s %s" % (name, p.stdout, p.stderr))
            offers = self.one_json(p)["offers"]
            self.assertTrue(offers, "no offer from %s" % name)
            self.assertEqual({o["provider"] for o in offers}, {name})
            for o in offers:
                self.assertIsInstance(o["dph"], (int, float))
                self.assertTrue(o["gpu"], o)
        for name in ("vast", "runpod", "lambda", "tensordock"):
            self.assertGreaterEqual(self.rig.fakes[name].model.calls["offers"], 1, "%s's fake was never asked" % name)
            self.assertEqual(self.rig.fakes[name].key_in_url, [], name)
            self.assertEqual(self.rig.fakes[name].key_in_body, [], name)
        self.assertTrue(self.rig.api.find("GET", "/v1/gpu/prices"))
        self.assertEqual(self.rig.creates(), {n: 0 for n in self.rig.fakes}, "prices rented something")
        # human form: a table with a $/H column
        p = self.lpc(e, "prices", "--provider", "runpod")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("$/H", p.stdout)
        self.assertRegex(p.stdout, r"\$\d+\.\d\d")

    def test_prices_with_nothing_set_up_says_how(self):
        p = self.lpc(self.env(), "prices", "--json")
        self.assertEqual(p.returncode, 9, p.stdout + p.stderr)          # missing_dependency: no key, not signed in
        d = self.one_json(p)
        self.assertEqual(d["error"]["code"], "missing_dependency")
        self.assertIn("lpc connect", d["error"]["message"] + (d["error"].get("hint") or ""))

    # ------------------------------------------------------------------ provider down -> 12
    def test_provider_down_is_network_exit_12(self):
        for name in ("vast", "runpod", "lambda", "tensordock"):
            with self.subTest(provider=name):
                p = self.lpc(self.env(name, down=(name,)), "prices", "--provider", name, "--json")
                d = self.err(p, 12, "network")
                self.assertIn("nothing was rented", d["error"]["message"])
                self.assertIn("network", d["error"].get("hint") or "")

    def test_all_providers_down_is_network_exit_12_and_rent_rents_nothing(self):
        names = ("runpod", "lambda", "tensordock")
        e = self.env(*names, down=names)
        d = self.err(self.lpc(e, "prices", "--json"), 12, "network")
        self.assertIn("could not reach the GPU provider", d["error"]["message"])
        d = self.err(self.lpc(e, "RTX4090", "--yes", "--json", "--hours", "1", "--no-idle-stop"), 12, "network")
        self.assertIn("nothing was rented", d["error"]["message"])
        self.assertEqual(sum(self.rig.creates().values()), 0)

    def test_provider_down_ls_answers_from_records_and_stop_keeps_it_until_a_rerun(self):
        for name in ("runpod", "lambda", "tensordock", "modal"):
            with self.subTest(provider=name):
                e = self.env(name)
                r = self.rent(name, e)
                dead = self.env(name, down=(name,))
                p = self.lpc(dead, "ls", "--json")
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                ls = self.one_json(p)
                row = [x for x in ls["rentals"] if x["id"] == r["id"]]
                self.assertEqual(len(row), 1, ls)
                self.assertEqual(row[0]["state"], "running", "marked ended only because %s is down" % name)
                self.assertIn("cost_usd", row[0])
                p = self.lpc(dead, "stop", r["id"], "--json")
                self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                d = self.one_json(p)
                self.assertEqual((d["stopped"], d["failed"]), ([], 1), d)
                self.assertIn("run lpc gpu stop %s again" % r["id"], p.stderr)
                self.assertTrue(self.listed(name, r["provider_id"]), "the box went away without a stop")
                p = self.lpc(e, "stop", r["id"], "--json")
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertFalse(self.listed(name, r["provider_id"]))

    # ------------------------------------------------------------------ LogicPacks API down -> 4
    def test_api_down_credits_route_is_exit_4(self):
        e = self.env(pool="down")
        for argv in (("prices", "--json"), ("prices", "--provider", "pool", "--json"),
                     ("RTX4090", "--provider", "pool", "--yes", "--json", "--hours", "1")):
            with self.subTest(argv=argv):
                p = self.lpc(e, *argv, timeout=60)
                d = self.err(p, 4, "api_unavailable")
                self.assertIn("LogicPacks", d["error"]["message"])
                self.assertNotIn("503", d["error"]["message"])
                self.assertLess(p.secs, 30, "the API-down answer took %.1f s" % p.secs)

    def test_api_down_own_keys_still_work(self):
        e = self.env("runpod", pool="down")
        p = self.lpc(e, "prices", "--json")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        d = self.one_json(p)
        self.assertEqual({o["provider"] for o in d["offers"]}, {"runpod"})

    def test_api_5xx_is_exit_4_without_the_body(self):
        api = self.rig.lp_api()
        e = self.env(pool="ok")
        api.set_mode("err5xx", err_code=503)
        d = self.err(self.lpc(e, "prices", "--provider", "pool", "--json", timeout=60), 4, "api_unavailable")
        self.assertNotIn("503", d["error"]["message"])

    # ------------------------------------------------------------------ key refused -> 13
    def test_key_refused_is_forbidden_exit_13(self):
        for name in ("vast", "runpod", "lambda", "tensordock"):
            with self.subTest(provider=name):
                e = self.env(name, refused=(name,))
                p = self.lpc(e, "prices", "--provider", name, "--json")
                self.err(p, 13, "forbidden")
                self.assertNotIn(e[KEY_ENV[name]], p.stdout + p.stderr)
                self.assertEqual(self.rig.fakes[name].model.calls.get("create", 0), 0)

    # ------------------------------------------------------------------ stop: idempotent, cost line
    def test_rent_ls_stop_twice_with_cost_line_every_provider(self):
        for name in PROVIDERS + ("pool",):
            with self.subTest(provider=name):
                e = self.env(*([name] if name != "pool" else []), pool="ok" if name == "pool" else None)
                r = self.rent(name, e)
                self.assertTrue(self.listed(name, r["provider_id"]))
                p = self.lpc(e, "ls", "--json")
                self.assertEqual(p.returncode, 0, p.stderr)
                rows = {x["id"]: x for x in self.one_json(p)["rentals"]}
                self.assertIn(r["id"], rows)
                self.assertEqual(rows[r["id"]]["provider"], name)
                self.assertIsInstance(rows[r["id"]]["cost_usd"], (int, float))
                p = self.lpc(e, "ls")
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertIn("COST", p.stdout)
                self.assertIn(r["id"], p.stdout)
                # first stop (human): the cost line
                p = self.lpc(e, "stop", r["id"])
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertRegex(p.stdout, r"Stopped %s: .* cost \$\d+\.\d\d" % re.escape(r["id"]))
                self.assertFalse(self.listed(name, r["provider_id"]), "%s still lists the box after stop" % name)
                destroys = self._destroys(name)
                # second stop (json): ok, already ended, no new destroy call, cost carried
                p = self.lpc(e, "stop", r["id"], "--json")
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                d = self.one_json(p)
                self.assertEqual(d["failed"], 0, d)
                self.assertEqual([s["id"] for s in d["stopped"]], [r["id"]])
                self.assertEqual(d["stopped"][0]["state"], "destroyed")
                self.assertIsInstance(d["total_cost"], (int, float))
                self.assertIsInstance(d["stopped"][0]["cost_so_far"], (int, float))
                self.assertRegex(p.stderr, r"had already ended .*Cost: \$\d+\.\d\d")
                self.assertEqual(self._destroys(name), destroys, "a second stop called the provider's destroy again")
                # third stop (human): same words, exit 0
                p = self.lpc(e, "stop", r["id"])
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertRegex(p.stdout, r"had already ended .*Cost: \$\d+\.\d\d")
                # ls: gone from the running list, in --all as destroyed
                p = self.lpc(e, "ls", "--json")
                self.assertNotIn(r["id"], [x["id"] for x in self.one_json(p)["rentals"]])
                p = self.lpc(e, "ls", "--all", "--json")
                rows = {x["id"]: x for x in self.one_json(p)["rentals"]}
                self.assertEqual(rows[r["id"]]["state"], "destroyed")
        self.no_key_in_files()

    def _destroys(self, name):
        if name == "pool":
            return len([r for r in self.rig.api.find("POST", "/v1/gpu/launch/*") if r["path"].endswith("/stop")])
        return self.rig.fakes[name].model.calls.get("destroy", 0)

    def test_stop_all_stops_every_provider_with_a_total(self):
        names = ("vast", "runpod", "lambda", "tensordock", "modal")
        e = self.env(*names)
        rented = [self.rent(n, e) for n in names]
        p = self.lpc(e, "stop", "--all", "--json")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        d = self.one_json(p)
        self.assertEqual(sorted(s["id"] for s in d["stopped"]), sorted(r["id"] for r in rented))
        self.assertEqual(d["failed"], 0)
        self.assertIsInstance(d["total_cost"], (int, float))
        for r in rented:
            self.assertFalse(self.listed(r["provider"], r["provider_id"]), r)
        p = self.lpc(e, "stop", "--all", "--json")                 # nothing left: still ok
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.one_json(p)["stopped"], [])
        p = self.lpc(e, "stop", "--all")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("No GPU is running.", p.stdout)

    def test_stop_unknown_id_is_not_found(self):
        p = self.lpc(self.env("runpod"), "stop", "gpu-doesnotexist", "--json")
        self.assertEqual(p.returncode, 6, p.stdout + p.stderr)
        self.assertEqual(self.one_json(p)["error"]["code"], "not_found")
        self.assertEqual(self.rig.fakes["runpod"].model.calls.get("destroy", 0), 0)

    def test_stop_without_id_is_usage(self):
        p = self.lpc(self.env(), "stop", "--json")
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertEqual(self.one_json(p)["error"]["code"], "usage")

    # ------------------------------------------------------------------ ls: adopt a lost box
    def test_ls_adopts_a_box_this_computer_lost_track_of(self):
        e = self.env("runpod")
        r = self.rent("runpod", e)
        rec_path = os.path.join(self.base_env["LP_HOME"], "machines", "m", r["id"] + ".json")
        self.assertTrue(os.path.exists(rec_path), rec_path)
        os.remove(rec_path)                                          # the record is lost (a crash); the pod still bills
        p = self.lpc(e, "ls", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        ls = self.one_json(p)
        self.assertIn(r["id"], [x["id"] for x in ls["rentals"]], ls)
        p = self.lpc(e, "stop", r["id"], "--json")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertFalse(self.listed("runpod", r["provider_id"]))

    # ------------------------------------------------------------------ status
    def test_status_never_rents(self):
        e = self.env("runpod", "lambda", "tensordock", "vast")
        for argv in (("status", "--json"), ("status", "--yes", "--json")):
            p = self.lpc(e, *argv)
            self.assertNotEqual(p.returncode, 0, "lpc gpu %s: %s" % (" ".join(argv), p.stdout))
            self.assertEqual(sum(self.rig.creates().values()), 0, "lpc gpu status rented a GPU")

    @unittest.expectedFailure
    def test_status_is_a_read_only_view_like_ls(self):
        """GAP (owner M5, lp/gpurent/cli.py SUBS): `lpc gpu status` is read as a GPU named "status" (a rent attempt);
        agents reach for `status`: it should answer like `ls --json` (or exit 2 naming ls). Flip when M5 adds it."""
        p = self.lpc(self.env("runpod"), "status", "--json")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("rentals", self.one_json(p))


if __name__ == "__main__":
    unittest.main()
