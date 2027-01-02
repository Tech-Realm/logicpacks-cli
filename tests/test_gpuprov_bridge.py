"""lp/gpuprov/bridge.py: RunPod, Lambda Cloud, TensorDock and Modal behind M5's RentalProvider (lp/gpurent).

  * the gpukit conformance scenarios on every bridged provider (the real adapter behind the real bridge, fake wire servers)
  * M5 wiring: providers.get / ORDER / ready_ones, lpc gpu --provider, lpc connect <provider>, session wording, lp machine reap
  * error codes in M5's space, OfferTaken as M5's class, a rent that may have happened (RentUnknown / MaybeRented)
  * the vault key: env first, else the placeholder through keyd's proxy (the value never enters this process)
  * end to end: the real `lpc` command in a child process (prices, connect, rent -> command -> stop) against the fakes
No real provider call, no rental, no spend. Runs under unittest and pytest.
"""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, ROOT)
from gpukit import conformance as K  # noqa: E402
from gpukit import bridged as B  # noqa: E402
from gpukit.fakerental import FakeRentalServer, RentalModel, contains_key  # noqa: E402
from lp.util import LpError  # noqa: E402

KEY_ENVS = ("RUNPOD_API_KEY", "LAMBDA_API_KEY", "TENSORDOCK_API_KEY", "TENSORDOCK_API_TOKEN", "VAST_API_KEY",
            "LP_GPUPROV_RUNPOD_BASE", "LP_GPUPROV_LAMBDA_BASE", "LP_GPUPROV_TENSORDOCK_BASE", "LP_AGENT",
            "LPC_JSON", "LPC_YES", "LPC_NO_INPUT", "LPC_NO_BROWSER", "MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET")
ENV_FOR = {"runpod": ("RUNPOD_API_KEY", "LP_GPUPROV_RUNPOD_BASE"), "lambda": ("LAMBDA_API_KEY", "LP_GPUPROV_LAMBDA_BASE"),
           "tensordock": ("TENSORDOCK_API_KEY", "LP_GPUPROV_TENSORDOCK_BASE")}

FAKE_SSH = r'''
import json, os, sys
with open(os.environ["FAKE_SSH_LOG"], "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
cmd = sys.argv[-1]
if "-t" in sys.argv[1:3]:
    sys.exit(0)
if "guard" in cmd:
    print("guard-ok")
    sys.exit(0)
if cmd == "true":
    sys.exit(0)
print("ran:" + cmd)
'''


# ------------------------------------------------------------------ conformance
class BridgedConformance(unittest.TestCase):
    """one test per (bridged provider, gpukit scenario), generated below"""

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="gpubridge-kit-")
        self.env0 = dict(os.environ)
        os.environ["LP_HOME"] = self.home          # a missed hook must never touch the real record store
        for k in KEY_ENVS:
            os.environ.pop(k, None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env0)
        # nothing of the kit's may land in the real store: the factory routes every record to the kit
        machines = os.path.join(self.home, "machines")
        self.assertFalse(os.path.isdir(machines) and any(f.endswith(".json") for _, _, fs in os.walk(machines) for f in fs),
                         "a bridged provider wrote to lp.machine.store during a kit run")
        shutil.rmtree(self.home, ignore_errors=True)


def _make_kit_test(name, scenario):
    def test(self):
        skip = B.SKIP.get(name, {})
        if scenario in skip:
            self.skipTest(skip[scenario])
        key = K.new_key()
        with B.kit_adapter(name, key) as (factory, fake):
            r = K.run_conformance(factory, fake, only=[scenario], raise_on_fail=False)
        res = r.result(scenario)
        self.assertTrue(res.ok, str(r))
        self.assertNotIn(key, str(r))
    return test


for _n in ("runpod", "lambda", "tensordock", "modal"):
    for _s in K.SCENARIOS:
        setattr(BridgedConformance, "test_%s_%s" % (_n, _s), _make_kit_test(_n, _s))


class ModalExtra(unittest.TestCase):
    """what the kit cannot check on Modal (it has no price API)"""

    def test_echoed_errors_on_rent_and_stop_are_plain_and_keyless(self):
        key = K.new_key()
        with B.kit_adapter("modal", key) as (factory, fake):
            env = K.KitEnv(key, fake.base_url)
            p = factory(env)
            offers = p.offers("any", disk_gb=30, limit=5)
            fake.fail("create", times=None, status=500, echo_auth=True)
            rec = {"id": "gpu-modal1", "lpc": True, "created": int(time.time()), "deadline": int(time.time()) + 3600}
            with self.assertRaises(LpError) as e:
                p.rent(rec, offers[0], K.PUB, dict(K.OPTS))
            self.assertEqual(e.exception.code, 12)          # Modal down = network
            self.assertFalse(contains_key(str(e.exception), key))
            self.assertFalse(rec.get("provider_id"))

    def test_offers_for_a_modal_gpu(self):
        key = K.new_key()
        with B.kit_adapter("modal", key) as (factory, fake):
            p = factory(K.KitEnv(key, fake.base_url))
            got = p.offers("H100", disk_gb=30, limit=5)
            self.assertTrue(got)
            self.assertEqual({o["gpu"] for o in got}, {"H100"})
            self.assertEqual({o["provider"] for o in got}, {"modal"})
            self.assertEqual(p.offers("RTX4090"), [])
            self.assertIn("Modal", p.inner.note)
            self.assertTrue(p.idle_stop)


# ------------------------------------------------------------------ shared fixture: temp LP_HOME, fake ssh, fake providers
class Base(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="gpubridge-")
        self.env0 = dict(os.environ)
        for k in KEY_ENVS:
            os.environ.pop(k, None)
        os.environ.update({"LP_HOME": self.home, "LP_MACHINE_NO_REAP": "1", "LPC_GPU_POLL_S": "0.01", "LP_MASTER_BACKEND": "file",
                           "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"})
        self.sshlog = os.path.join(self.home, "ssh.log")
        fs = os.path.join(self.home, "fake_ssh.py")
        with open(fs, "w") as f:
            f.write(FAKE_SSH)
        os.environ["FAKE_SSH_LOG"] = self.sshlog
        os.environ["LPC_SSH"] = json.dumps([sys.executable, fs])
        from lp.gpurent import providers
        providers.reset()
        self.fakes = []
        self.keys = {}

    def tearDown(self):
        from lp.gpurent import providers
        providers.reset()
        for f in self.fakes:
            f.stop()
        os.environ.clear()
        os.environ.update(self.env0)
        shutil.rmtree(self.home, ignore_errors=True)

    def serve(self, name, key=None, set_env=True, **model_kw):
        """a fake wire server for this provider; its key and base URL go into the env the adapter reads"""
        key = key or K.new_key()
        fake = FakeRentalServer(key=key, dialect=B.DIALECTS[name](), **model_kw).start()
        self.fakes.append(fake)
        self.keys[name] = key
        if set_env:
            os.environ[ENV_FOR[name][0]] = key
        os.environ[ENV_FOR[name][1]] = fake.root_url
        return fake

    def child(self, argv, env_extra=None, stdin=None, timeout=120):
        env = dict(os.environ)
        env["PYTHONPATH"] = ROOT
        env.update(env_extra or {})
        p = subprocess.run([sys.executable, "-m", "lp.lpc.main"] + argv, cwd=ROOT, env=env, input=stdin,
                           capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr

    def no_key_anywhere(self, *texts):
        for name, key in self.keys.items():
            for t in texts:
                self.assertFalse(contains_key(t or "", key), "%s key in output" % name)
            for dp, _, fs in os.walk(self.home):
                for f in fs:
                    if f.startswith("vault") or dp.endswith("keys"):
                        continue
                    with open(os.path.join(dp, f), errors="replace") as fh:
                        self.assertFalse(contains_key(fh.read(), key), "%s key in %s" % (name, os.path.join(dp, f)))


# ------------------------------------------------------------------ M5 wiring
class Wiring(Base):
    def test_registry_has_the_bridged_providers(self):
        from lp.gpurent import providers
        from lp.gpuprov import bridge
        self.assertEqual(providers.ORDER, ("vast", "runpod", "lambda", "tensordock", "modal", "pool"))
        for n in bridge.NAMES:
            p = providers.get(n)
            self.assertIsInstance(p, providers.RentalProvider)
            self.assertIsInstance(p, bridge.Bridged)
            self.assertEqual(p.name, n)
            self.assertIs(providers.get(n), p)
        self.assertEqual(providers.get("lambdalabs").name, "lambda")
        with self.assertRaises(LpError) as e:
            providers.get("nope")
        self.assertEqual(e.exception.code, 2)
        self.assertIn("tensordock", str(e.exception))

    def test_not_ready_without_a_key_says_how_to_connect(self):
        from lp.gpurent import providers
        for n in ("runpod", "lambda", "tensordock"):
            ok, why = providers.get(n).ready()
            self.assertFalse(ok)
            self.assertIn("lpc connect %s" % n, why)
        ok, why = providers.get("modal").ready()
        self.assertFalse(ok)
        self.assertIn("modal token new", why)

    def test_ready_ones_picks_up_an_env_key_and_offers_merge_cheapest_first(self):
        from lp.gpurent import providers, session
        self.serve("runpod")
        self.serve("tensordock")
        ready, notes = providers.ready_ones()
        self.assertEqual({p.name for p, _ in ready}, {"runpod", "tensordock"})
        offers, errs = session.find_offers("RTX4090")
        self.assertEqual(errs, [])
        self.assertEqual({o["provider"] for o in offers}, {"runpod", "tensordock"})
        self.assertEqual([o["dph"] for o in offers], sorted(o["dph"] for o in offers))
        self.assertTrue(all("4090" in o["gpu"] for o in offers))

    def test_one_provider_down_does_not_hide_the_others(self):
        from lp.gpurent import session
        self.serve("runpod")
        fake = self.serve("lambda")
        fake.fail("offers", times=None, status=503)
        offers, errs = session.find_offers("any")
        self.assertTrue(offers)
        self.assertEqual({o["provider"] for o in offers}, {"runpod"})
        self.assertEqual(len(errs), 1)
        self.assertIn("Lambda", errs[0])

    def test_lp_machine_reaper_stops_a_bridged_rental_past_its_deadline(self):
        from lp.gpurent import records
        from lp.machine import core, store
        fake = self.serve("runpod", gone_after=0)
        pid = fake.seed("lpc-%s-gpu-late-d%d" % (store.owner_id(), int(time.time()) - 600))
        rec = {"id": records.new_id(), "image": records.IMAGE, "lpc": True, "provider": "runpod", "provider_id": pid,
               "state": "running", "created": int(time.time()) - 4000, "deadline": int(time.time()) - 600, "dph": 0.4,
               "max_hours": 1}
        records.save(rec)
        acts = core.reap()
        self.assertTrue(any("past its deadline" in a for a in acts), acts)
        self.assertFalse(fake.listed(pid))
        self.assertEqual(store.load(rec["id"])["state"], "destroyed")


class Errors(Base):
    def test_codes_are_in_m5s_space(self):
        from lp.gpurent import providers
        from lp.gpuprov import bridge
        p = providers.get("runpod")
        with self.assertRaises(LpError) as e:
            p.offers("any")
        self.assertEqual(e.exception.code, bridge.NO_KEY)
        os.environ["RUNPOD_API_KEY"] = "wrong_" + "x" * 30
        fake = self.serve("runpod", set_env=False)
        with self.assertRaises(LpError) as e:
            p.offers("any")
        self.assertEqual(e.exception.code, bridge.FORBIDDEN)
        self.assertNotIn(os.environ["RUNPOD_API_KEY"], str(e.exception))
        fake.stop()
        self.fakes.remove(fake)
        with self.assertRaises(LpError) as e:
            p.offers("any")
        self.assertEqual(e.exception.code, bridge.NETWORK)
        td = providers.get("tensordock")
        with self.assertRaises(LpError) as e:
            td.offers("any")
        self.assertEqual(e.exception.code, bridge.NO_KEY)
        os.environ["TENSORDOCK_API_KEY"] = "k" * 32
        os.environ["LP_GPUPROV_TENSORDOCK_BASE"] = "http://127.0.0.1:9"
        with self.assertRaises(LpError) as e:
            td.offers("any")
        self.assertEqual(e.exception.code, bridge.NETWORK)
        with self.assertRaises(LpError) as e:
            providers.get("lambda").offers("any")
        self.assertEqual(e.exception.code, bridge.NO_KEY)

    def test_sold_out_is_m5s_offer_taken_and_the_session_moves_on(self):
        from lp.gpurent import providers
        fake = self.serve("lambda")
        p = providers.get("lambda")
        offers = p.offers("RTX4090")
        fake.model.sold_out = True
        rec = {"id": "gpu-sold1", "lpc": True, "created": int(time.time()), "deadline": int(time.time()) + 3600}
        with self.assertRaises(providers.OfferTaken):
            p.rent(rec, offers[0], K.PUB, {"max_price": 5, "hours": 1})
        self.assertFalse(rec.get("provider_id"))
        rp = self.serve("runpod")
        rp.model.sold_out = True
        with self.assertRaises(providers.OfferTaken):
            providers.get("runpod").rent(dict(rec, id="gpu-sold2"), providers.get("runpod").offers("any")[0], K.PUB,
                                         {"max_price": 5, "hours": 1})

    def test_price_above_max_is_a_limit(self):
        from lp.gpurent import providers
        self.serve("tensordock")
        p = providers.get("tensordock")
        o = p.offers("A100")[0]
        with self.assertRaises(LpError) as e:
            p.rent({"id": "gpu-max1", "lpc": True}, o, K.PUB, {"max_price": 0.01, "hours": 1})
        self.assertEqual(e.exception.code, 4)

    def test_unexpected_exception_is_a_plain_lperror(self):
        from lp.gpuprov import bridge

        class Odd:
            def ready(self):
                return True, ""

            def offers(self, *a):
                raise KeyError("data")
        p = bridge.make("runpod", inner=Odd(), key=lambda: "x")
        with self.assertRaises(LpError) as e:
            p.offers("any")
        self.assertIn("did not expect", str(e.exception))
        self.assertIsInstance(e.exception.__cause__, KeyError)


class MaybeRented(Base):
    """a rent the provider may have done (RunPod RentUnknown, TensorDock MaybeRented): ask again once, then say it plainly"""

    def _stub(self, finds):
        from lp.gpuprov import bridge
        from lp.gpuprov import tensordock as T
        saved = {}

        class Stub:
            def rent(self, rec, offer, pub, opts):
                rec["label"] = "lpc-x-%s" % rec["id"]
                saved[rec["id"]] = dict(rec)
                raise T.MaybeRented("TensorDock accepted the rental but did not say which VM it made", code=4)

            def adopt(self):
                if finds:
                    r = dict(saved[next(iter(saved))], provider_id="vm-42", billing_start=123)
                    saved[r["id"]] = r
                    return ["found %s" % r["id"]]
                return []
        return bridge.make("tensordock", inner=Stub(), key=lambda: "k", save=lambda r: saved.__setitem__(r["id"], dict(r)),
                           load=lambda mid: saved.get(mid), log=lambda ev: None), saved

    def test_found_on_the_second_look_carries_on(self):
        p, saved = self._stub(True)
        rec = {"id": "gpu-mr1"}
        p.rent(rec, {"id": "o", "dph": 0.3, "gpu": "RTX 4090"}, K.PUB, {})
        self.assertEqual(rec["provider_id"], "vm-42")
        self.assertEqual(saved["gpu-mr1"]["provider_id"], "vm-42")

    def test_not_found_says_it_may_bill(self):
        p, saved = self._stub(False)
        rec = {"id": "gpu-mr2"}
        with self.assertRaises(LpError) as e:
            p.rent(rec, {"id": "o", "dph": 0.3, "gpu": "RTX 4090"}, K.PUB, {})
        self.assertEqual(e.exception.code, 12)
        self.assertIn("MAY bill", str(e.exception))
        self.assertIn("lpc gpu ls", str(e.exception))
        self.assertFalse(rec.get("provider_id"))


class VaultKeys(Base):
    def test_env_wins_then_the_vault_placeholder_never_the_value(self):
        from lp import vault
        from lp.gpuprov import bridge
        k = bridge.VaultKey("runpod")
        self.assertIsNone(k())
        secret = "rpa_" + "s" * 40
        vault.Vault().put("RUNPOD_API_KEY", secret, {"placeholder": "lp_sealed_test0123456789", "hint": "rpa_...ssss",
                                                     "provider": "runpod", "hosts": ["api.runpod.io"], "packs": [], "rate": 0})
        self.assertEqual(k(), "lp_sealed_test0123456789")
        self.assertEqual(k.via, "vault")
        self.assertTrue(bridge.key_present("runpod"))
        os.environ["RUNPOD_API_KEY"] = "env_" + "e" * 30
        self.assertEqual(k(), os.environ["RUNPOD_API_KEY"])
        self.assertEqual(k.via, "env")

    def test_a_vault_key_goes_through_keyds_proxy(self):
        import urllib.request
        from lp import ca, keyd
        from lp.gpuprov import bridge
        calls = []
        old = (keyd.ensure_running, keyd.control, ca.ca_pem_path)
        keyd.ensure_running = lambda: {"proxy_port": 45454}
        keyd.control = lambda path, body=None, method=None, timeout=5: (calls.append((path, body, method)) or {"session": "sess1"})
        ca.ca_pem_path = lambda: None
        try:
            k = bridge.VaultKey("lambda")
            k.via = "vault"
            op = k.opener()
            proxies = [h.proxies for h in op.handlers if isinstance(h, urllib.request.ProxyHandler)]
            self.assertEqual(proxies[0]["https"], "http://lp:sess1@127.0.0.1:45454")  # trufflehog:ignore (fake local proxy session)
            self.assertEqual(calls[0][1], {"keys": ["LAMBDA_API_KEY"], "pack": "compute/machine"})
            k.close()
            self.assertEqual(calls[-1], ("/_lp/session", {"session": "sess1"}, "DELETE"))
        finally:
            keyd.ensure_running, keyd.control, ca.ca_pem_path = old

    def test_the_bridge_gives_the_adapter_keyds_opener(self):
        from lp.gpuprov import bridge
        for n in ("runpod", "lambda", "tensordock"):
            p = bridge.make(n)
            self.assertEqual(p.inner.urlopen, p._key.urlopen)
        self.assertFalse(hasattr(bridge.make("modal").inner, "urlopen"))


class Session(Base):
    """M5's session.start against the bridged providers (in-process, fake ssh)"""

    def start(self, provider, gpu="any", **kw):
        from lp.gpurent import session
        out = io.StringIO()
        asked = []

        def ask(q):
            asked.append(q)
            return ""
        r = session.start(gpu, provider=provider, out=out, ask=ask, **kw)
        return r, out.getvalue(), asked

    def test_runpod_rent_ssh_stop_with_deadline_wording(self):
        from lp.machine import store
        fake = self.serve("runpod")
        r, out, asked = self.start("runpod")
        self.assertEqual(r["state"], "destroyed")
        self.assertIn("on RunPod (your key)", out)
        self.assertIn("RunPod has no idle auto-stop; the pod stops itself at", out)
        self.assertNotIn("min idle", out)
        self.assertTrue(asked[0].startswith("Rent it?"))
        rec = store.load(r["id"])
        self.assertIsNone(rec["idle_stop_minutes"])
        self.assertEqual(rec["provider"], "runpod")
        self.assertEqual(rec.get("guard"), "deadline")           # RunPod's after_ssh armed the deadline stop
        self.assertEqual(fake.model.instances, {})
        with open(self.sshlog) as f:
            self.assertIn("/root/.lpc/deadline.sh", f.read())
        self.no_key_anywhere(out)

    def test_modal_keeps_the_idle_stop(self):
        from lp.gpurent import providers
        from lp.gpuprov import bridge
        key = K.new_key()
        fake = FakeRentalServer(key=key, model=RentalModel(offers=B.MODAL_OFFERS)).start()
        self.fakes.append(fake)
        inner = bridge.build_inner("modal", api=B.FakeModalApi(fake.root_url, lambda: key), stop_interval=0.01)
        providers.set_provider("modal", bridge.make("modal", inner=inner))
        r, out, _ = self.start("modal", gpu="T4")
        self.assertEqual(r["state"], "destroyed")
        self.assertIn("auto-stop after 30 min idle", out)
        self.assertEqual(fake.model.instances, {})

    def test_ls_adopts_an_orphan_and_marks_ended_rentals(self):
        from lp.gpurent import cli, records
        from lp.machine import store
        fake = self.serve("tensordock", gone_after=0)
        orphan = fake.seed("lpc-%s-gpu-orph1-d%d" % (store.owner_id(), int(time.time()) + 3600))
        rec = {"id": records.new_id(), "image": records.IMAGE, "lpc": True, "provider": "tensordock", "provider_id": "i9999",
               "state": "running", "created": int(time.time()), "deadline": int(time.time()) + 3600, "dph": 0.4}
        records.save(rec)
        buf = io.StringIO()
        old = sys.stdout
        sys.stdout = buf
        try:
            self.assertEqual(cli.main(["ls", "--json"]), 0)
        finally:
            sys.stdout = old
        d = json.loads(buf.getvalue())
        ids = {r["id"]: r for r in d["rentals"]}
        self.assertIn("gpu-orph1", ids)
        self.assertEqual(ids["gpu-orph1"]["provider"], "tensordock")
        self.assertTrue(any("lost track" in n for n in d["notes"]), d["notes"])
        self.assertNotIn(rec["id"], ids)                          # i9999 is not on TensorDock: ended
        self.assertEqual(store.load(rec["id"])["state"], "destroyed")
        self.assertTrue(fake.listed(orphan))                      # ls adopts; it never stops a box by itself


# ------------------------------------------------------------------ the real command, in a child process
class EndToEnd(Base):
    def test_lpc_gpu_rent_command_stop_on_each_keyed_provider(self):
        for n in ("runpod", "lambda", "tensordock"):
            with self.subTest(provider=n):
                fake = self.serve(n)
                t0 = time.time()
                rc, o, e = self.child(["gpu", "any", "--provider", n, "--yes", "--json", "--", "nvidia-smi"])
                self.assertEqual(rc, 0, e)
                d = json.loads(o)
                self.assertTrue(d["ok"])
                self.assertEqual(d["provider"], n)
                self.assertEqual(d["gpu"], "RTX 3090")           # the cheapest available real offer (free/unavailable dropped)
                self.assertEqual(d["state"], "destroyed")
                self.assertEqual(d["remote_exit_code"], 0)
                self.assertIn("ran:nvidia-smi", d["output"])
                self.assertIsNone(d["idle_stop_minutes"])
                self.assertEqual(fake.model.instances, {}, "the box still bills on the fake")
                self.assertEqual(o.count("\n"), 1)
                self.assertLess(time.time() - t0, 60)
                self.no_key_anywhere(o, e)

    def test_lpc_gpu_prices_json_and_exit_codes(self):
        self.serve("lambda")
        rc, o, e = self.child(["gpu", "prices", "A100", "--provider", "lambda", "--json"])
        self.assertEqual(rc, 0, e)
        d = json.loads(o)
        self.assertEqual({x["provider"] for x in d["offers"]}, {"lambda"})
        self.assertTrue(all("A100" in x["gpu"] for x in d["offers"]))
        rc, o, e = self.child(["gpu", "prices", "--provider", "runpod", "--json"])
        d = json.loads(o)
        self.assertEqual((rc, d["error"]["code"]), (9, "missing_dependency"))
        self.assertEqual(d["error"]["hint"], "lpc connect runpod")
        rc, o, e = self.child(["gpu", "any", "--provider", "lambda", "--yes", "--max-price", "0.05", "--json"])
        self.assertEqual((rc, json.loads(o)["error"]["code"]), (7, "limit"))
        rc, o, e = self.child(["gpu", "prices", "--provider", "nope", "--json"])
        self.assertEqual(rc, 2)

    def test_lpc_connect_stores_the_key_in_the_vault_and_renting_uses_it(self):
        fake = self.serve("runpod", set_env=False)
        key = self.keys["runpod"]
        rc, o, e = self.child(["connect", "runpod", "--token-env", "MY_RP", "--json"], env_extra={"MY_RP": key})
        self.assertEqual(rc, 0, e)
        d = json.loads(o)
        self.assertEqual((d["ok"], d["connected"], d["stored"], d["exit_code"]), (True, "runpod", "RUNPOD_API_KEY", 0))
        from lp import vault
        m = vault.Vault().meta()["RUNPOD_API_KEY"]
        self.assertEqual(m["hosts"], ["api.runpod.io"])
        self.assertEqual(m["provider"], "runpod")
        self.assertEqual(vault.Vault().get("RUNPOD_API_KEY"), key)
        from lp.gpurent import providers
        self.assertTrue(providers.get("runpod").ready()[0])     # ready from the vault alone, no env key
        rc, o, e = self.child(["connect", "runpod", "--token-stdin", "--json"], stdin="wrong_" + "w" * 30 + "\n")
        self.assertEqual((rc, json.loads(o)["error"]["code"]), (13, "forbidden"))
        rc, o, e = self.child(["connect", "modal", "--json"])
        d = json.loads(o)
        self.assertEqual(rc, 2)
        self.assertIn("modal token new", d["error"]["message"] + (d["error"].get("hint") or ""))
        self.assertTrue(fake.requests)
        self.no_key_anywhere(o, e)

    def test_bridge_status_command(self):
        self.serve("tensordock")
        p = subprocess.run([sys.executable, "-m", "lp.gpuprov.bridge", "--json"], cwd=ROOT, env=dict(os.environ, PYTHONPATH=ROOT),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        rows = {r["provider"]: r for r in json.loads(p.stdout)["providers"]}
        self.assertTrue(rows["tensordock"]["ready"])
        self.assertFalse(rows["runpod"]["ready"])
        self.assertLess(max(r["ms"] for r in rows.values() if r["provider"] != "modal"), 500)


if __name__ == "__main__":
    unittest.main()
