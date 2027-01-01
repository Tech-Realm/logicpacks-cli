"""lp machine: spend guard, ledger, caps, Vast provider (against a fake Vast API), reaper, images, guard script."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lp.util import LpError  # noqa: E402

SECRET = "412b17c9" + "x" * 56  # fake key shaped like a Vast key; must never show up anywhere


class FakeVast:
    def __init__(self, credit=9.4):
        self.credit = credit
        self.garble = set()  # methods that answer with truncated JSON
        self.taken = set()   # offer ids that answer no_such_ask
        self.instances = {}
        self.calls = []
        self.next_id = 1000
        outer = self

        class H(BaseHTTPRequestHandler):
            def _send(self, code, obj):
                b = json.dumps(obj).encode()
                if self.command in outer.garble:
                    b = b[:-3]
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def _body(self):
                n = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(n) or b"{}") if n else {}

            def do_GET(self):
                outer.calls.append(("GET", self.path, self.headers.get("Authorization")))
                if self.path.startswith("/users/current"):
                    return self._send(200, {"credit": outer.credit, "balance": 0})
                if self.path == "/instances/":
                    return self._send(200, {"instances": list(outer.instances.values())})
                if self.path.startswith("/instances/"):
                    iid = int(self.path.strip("/").split("/")[1])
                    return self._send(200, {"instances": outer.instances.get(iid)})
                self._send(404, {})

            def do_POST(self):
                b = self._body()
                outer.calls.append(("POST", self.path, b))
                if self.path == "/bundles/":
                    offers = [
                        {"id": 1, "gpu_name": "RTX 4090", "dph_total": 0.45, "dph_base": 0.40, "min_bid": 0.30, "geolocation": "Romania, RO",
                         "reliability2": 0.99, "inet_down": 900, "cuda_max_good": 12.8, "gpu_ram": 24000},
                        {"id": 2, "gpu_name": "RTX 4090", "dph_total": 0.33, "dph_base": 0.30, "min_bid": 0.20, "geolocation": "Sichuan, CN",
                         "reliability2": 0.99, "inet_down": 900, "cuda_max_good": 12.8, "gpu_ram": 24000},
                        {"id": 3, "gpu_name": "RTX 4090", "dph_total": 0.90, "dph_base": 0.85, "min_bid": 0.50, "geolocation": "Texas, US",
                         "reliability2": 0.99, "inet_down": 900, "cuda_max_good": 12.8, "gpu_ram": 24000}]
                    lim = (b.get("dph_total") or {}).get("lte")
                    if lim:
                        offers = [o for o in offers if o["dph_total"] <= lim]
                    return self._send(200, {"offers": offers})
                if self.path.endswith("/ssh/"):
                    return self._send(200, {"success": True})
                self._send(404, {})

            def do_PUT(self):
                b = self._body()
                outer.calls.append(("PUT", self.path, b))
                if self.path.startswith("/asks/") and int(self.path.strip("/").split("/")[1]) in outer.taken:
                    return self._send(400, {"success": False, "error": "invalid_args", "msg": "error 404/3603: no_such_ask"})
                if self.path.startswith("/asks/"):
                    iid = outer.next_id
                    outer.next_id += 1
                    outer.instances[iid] = {"id": iid, "label": b.get("label"), "actual_status": "running", "gpu_util": 0,
                                            "public_ipaddr": "127.0.0.1", "ports": {"22/tcp": [{"HostPort": "2222"}]},
                                            "start_date": time.time(), "dph_total": 0.45, "_onstart": b.get("onstart"),
                                            "_price": b.get("price"), "_env": b.get("env")}
                    return self._send(200, {"success": True, "new_contract": iid})
                self._send(404, {})

            def do_DELETE(self):
                outer.calls.append(("DELETE", self.path, None))
                iid = int(self.path.strip("/").split("/")[1])
                outer.instances.pop(iid, None)
                self._send(200, {"success": True})

            def log_message(self, *a):
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()


class Base(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        os.environ["LP_HOME"] = self.home
        os.environ["LP_MACHINE_NO_REAP"] = "1"
        os.environ.pop("LP_AGENT", None)

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)


class TestPolicy(Base):
    def test_limits_hard_ceilings(self):
        from lp.machine import policy
        self.assertEqual(policy.limits(0.5, 2), (0.5, 2.0))
        with self.assertRaises(policy.SpendRefused):
            policy.limits(5.0, 1)
        with self.assertRaises(policy.SpendRefused):
            policy.limits(0.5, 48)

    def test_price_above_max(self):
        from lp.machine import policy
        with self.assertRaises(policy.SpendRefused):
            policy.check_rent(0.8, 0.5, 1, credit=100)

    def test_credit_floor(self):
        from lp.machine import policy
        # $9.40 credit, floor $5: a $0.45/h box for 4 h ($1.80) is fine, for 10 h ($4.50) is not
        policy.check_rent(0.45, 1.0, 4, credit=9.40)
        with self.assertRaises(policy.SpendRefused) as e:
            policy.check_rent(0.45, 1.0, 10, credit=9.40)
        self.assertIn("floor", str(e.exception))

    def test_daily_cap_counts_spent_and_live_worst_case(self):
        from lp.machine import policy, store
        now = int(time.time())
        # an ended machine that cost $6 today and a live one committed for the rest of its life
        store.save({"id": "a", "provider": "vast", "image": "x", "state": "destroyed", "dph": 3.0,
                    "billing_start": now - 7200, "ended": now, "created": now - 7200, "deadline": now})
        store.save({"id": "b", "provider": "vast", "image": "x", "state": "running", "dph": 2.0,
                    "billing_start": now, "created": now, "deadline": now + 3 * 3600})
        cfg = store.config()
        day_left_h = (store.day_start(now) + 86400 - now) / 3600.0
        committed = 2.0 * min(3, day_left_h)
        spent = store.spent_today(now)
        self.assertAlmostEqual(store.committed_today(now), committed, places=2)
        room = cfg["daily_cap_usd"] - spent - committed
        policy.check_rent(1.0, 3.0, max(0.1, room - 0.5), credit=1000, now=now)
        with self.assertRaises(policy.SpendRefused) as e:
            policy.check_rent(1.0, 3.0, room + 1.0, credit=1000, now=now)
        self.assertIn("daily cap", str(e.exception))


class TestConfig(Base):
    def test_agent_cannot_loosen_caps(self):
        from lp.machine import store
        with self.assertRaises(LpError) as e:
            store.set_config("daily_cap_usd", "50", interactive=False)
        self.assertEqual(e.exception.code, 3)
        with self.assertRaises(LpError):
            store.set_config("credit_floor_usd", "1", interactive=False)
        # tightening is fine without a terminal
        store.set_config("daily_cap_usd", "10", interactive=False)
        self.assertEqual(store.config()["daily_cap_usd"], 10.0)
        # a person at a terminal can loosen
        store.set_config("daily_cap_usd", "30", interactive=True)
        self.assertEqual(store.config()["daily_cap_usd"], 30.0)

    def test_lp_agent_env_blocks_even_with_tty(self):
        from lp.machine import store
        os.environ["LP_AGENT"] = "1"
        try:
            with self.assertRaises(LpError):
                store.set_config("hard_max_hours", "48", interactive=True)
        finally:
            os.environ.pop("LP_AGENT")


    def test_old_provider_names_still_work(self):
        """configs, machine records and --provider values written with the earlier provider names keep working"""
        from lp.machine import store, providers, cli
        import argparse
        (old_p, new_p), (old_s, new_s) = sorted(providers.LEGACY.items())
        self.assertEqual((new_p, new_s), ("proxmox", "sandbox"))
        lp_util = __import__("lp.util", fromlist=["save_json"])
        lp_util.save_json(store.config_path(), {old_p: {"nodes": [{"name": "pve1", "ssh": "root@pve1"}]},
                                                old_s: {"node": "pve1"}})
        cfg = store.config()
        self.assertEqual(cfg["proxmox"]["nodes"][0]["name"], "pve1")
        self.assertEqual(cfg["sandbox"]["node"], "pve1")
        self.assertNotIn(old_p, cfg)
        store.save({"id": "dev-abc123", "provider": old_s, "state": "running"})
        self.assertEqual(store.load("dev-abc123")["provider"], "sandbox")
        self.assertEqual(providers.canon(old_p), "proxmox")
        ap = argparse.ArgumentParser()
        sub = ap.add_subparsers(dest="cmd")
        cli.add_parser(sub)
        a = ap.parse_args(["machine", "up", "dev", "--provider", old_p])
        self.assertEqual(a.provider, "proxmox")
        a = ap.parse_args(["machine", "add", "pve2", "--" + old_p, "root@pve2", "--%s-host" % old_s])
        self.assertEqual((a.proxmox, a.sandbox_host), ("root@pve2", True))
        a = ap.parse_args(["machine", "%s-host" % old_s, "status"])
        self.assertEqual(a.fn, cli.cmd_sandbox_host)
        help_text = ap._subparsers._group_actions[0].choices["machine"].format_help()
        self.assertNotIn(old_p, help_text.lower())
        self.assertNotIn(old_s, help_text.lower())


class TestVast(Base):
    def setUp(self):
        super().setUp()
        self.fake = FakeVast()
        os.environ["VAST_API_KEY"] = SECRET

    def tearDown(self):
        self.fake.close()
        os.environ.pop("VAST_API_KEY", None)
        super().tearDown()

    def prov(self):
        from lp.machine.providers.vast import VastProvider
        from lp.machine.vastapi import Vast
        return VastProvider(api=Vast(base=self.fake.url))

    def test_taken_offer_moves_to_next(self):
        p = self.prov()
        self.fake.taken = {1}
        from lp.machine import images
        rec = {"id": "t-1", "image": "blender-gpu", "deadline": int(time.time()) + 3600}
        img = images.get("blender-gpu")
        from lp.machine import store as st
        cfg = st.config()
        o, bid, dph, disk = p.pick_offer(img, {"gpu": "4090", "max_price": 1.0}, cfg, skip={1})
        self.assertEqual(o["id"], 3)
        puts = [c for c in self.fake.calls if c[0] == "PUT"]
        self.assertEqual(puts, [])

    def test_create_never_retried_but_search_is(self):
        from lp.machine.vastapi import VastError
        p = self.prov()
        self.fake.garble = {"PUT"}
        with self.assertRaises(VastError):
            p.api.req("PUT", "/asks/1/", {"label": "lp-x"})
        self.assertEqual(len([c for c in self.fake.calls if c[0] == "PUT"]), 1)  # one rental attempt only
        self.fake.garble = {"POST"}
        with self.assertRaises(VastError):
            p.api.req("POST", "/bundles/", {}, retries=1)
        self.assertEqual(len([c for c in self.fake.calls if c[0] == "POST"]), 2)  # search is retried

    def test_search_excludes_cn_and_respects_price(self):
        p = self.prov()
        offers = p.api.search(gpu="4090", max_price=0.5)
        self.assertEqual([o["id"] for o in offers], [1])

    def test_up_logs_rent_and_starts_guard_first(self):
        from lp.machine import images, store, sshx
        p = self.prov()
        rec = {"id": "blender-gpu-t1", "image": "blender-gpu", "deadline": int(time.time()) + 3600, "idle_minutes": 15}
        store.save(rec)
        calls = []
        orig_ok, orig_run = sshx.ok, sshx.run
        sshx.ok = lambda s, timeout=25: True
        sshx.run = lambda s, cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess([], 0, "guard-ok", "")
        try:
            p.up(rec, images.get("blender-gpu"), {"gpu": "4090", "max_price": 0.6, "max_hours": 2, "spot": False})
        finally:
            sshx.ok, sshx.run = orig_ok, orig_run
        inst = list(self.fake.instances.values())[0]
        self.assertIsNone(inst["_price"], "on-demand must not send a price (that makes it a bid)")
        self.assertFalse(inst["label"].startswith("lp-"), "lp <= 1.0.27 destroys unknown lp-* boxes")
        from lp.machine.providers.vast import parse_label
        self.assertEqual(parse_label(inst["label"]), (rec["id"], store.owner_id(), rec["deadline"]))
        self.assertIn("lp-guard.sh", inst["_onstart"])
        self.assertIn("LP_DEADLINE=%d" % rec["deadline"], inst["_onstart"])
        self.assertNotIn(SECRET, inst["_onstart"] + json.dumps(inst["_env"]))
        ev = [e for e in store.events() if e["event"] == "rent"]
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["dph"], 0.45)
        self.assertIn("worst_case_usd", ev[0]["decision"])
        # the account key appears only in the Authorization header, never in a body, record, or ledger
        for root, _, fs in os.walk(self.home):
            for f in fs:
                with open(os.path.join(root, f), "rb") as fh:
                    self.assertNotIn(SECRET.encode(), fh.read(), f)

    def test_spot_sends_bid_under_max(self):
        from lp.machine import images, store, sshx
        p = self.prov()
        rec = {"id": "c-spot", "image": "comfyui", "deadline": int(time.time()) + 3600, "idle_minutes": 15}
        store.save(rec)
        orig_ok, orig_run = sshx.ok, sshx.run
        sshx.ok = lambda s, timeout=25: True
        sshx.run = lambda s, cmd, **kw: subprocess.CompletedProcess([], 0, "guard-ok", "")
        try:
            p.up(rec, images.get("comfyui"), {"gpu": "4090", "max_price": 0.40, "max_hours": 1, "spot": True})
        finally:
            sshx.ok, sshx.run = orig_ok, orig_run
        inst = list(self.fake.instances.values())[0]
        self.assertIsNotNone(inst["_price"])
        self.assertLessEqual(inst["_price"], 0.40)

    def test_floor_refuses_before_any_create(self):
        from lp.machine import images, store, policy
        self.fake.credit = 5.5
        p = self.prov()
        rec = {"id": "x", "image": "blender-gpu", "deadline": int(time.time()) + 3600, "idle_minutes": 15}
        store.save(rec)
        with self.assertRaises(policy.SpendRefused):
            p.up(rec, images.get("blender-gpu"), {"gpu": "4090", "max_price": 0.6, "max_hours": 4, "spot": False})
        self.assertFalse([c for c in self.fake.calls if c[0] == "PUT"], "nothing may be rented")

    def test_reaper_past_deadline_gone_and_orphans(self):
        from lp.machine import store
        p = self.prov()
        now = int(time.time())
        # past-deadline machine still on Vast
        self.fake.instances[1] = {"id": 1, "label": "lp-old", "actual_status": "running", "start_date": now - 9000}
        store.save({"id": "old", "provider": "vast", "image": "x", "state": "running", "provider_id": 1, "dph": 0.4,
                    "created": now - 9000, "billing_start": now - 9000, "deadline": now - 600, "max_hours": 2})
        # a machine that destroyed itself on the box
        store.save({"id": "selfgone", "provider": "vast", "image": "x", "state": "running", "provider_id": 2, "dph": 0.4,
                    "created": now - 1800, "billing_start": now - 1800, "deadline": now + 3600})
        # a box rented here whose record is gone, and someone else's box that must never be touched
        self.fake.instances[3] = {"id": 3, "label": "lpbox-crashed-abc.o%s.d%d" % (store.owner_id(), now + 3600), "actual_status": "running", "start_date": now - 3600}
        self.fake.instances[57631969] = {"id": 57631969, "label": "roomscan-gpu", "actual_status": "exited", "start_date": now - 99999}
        import lp.machine.providers as P
        orig = P.get
        P.get = lambda name: p if name == "vast" else orig(name)
        try:
            acts = p.reap(store.live_records())
        finally:
            P.get = orig
        self.assertNotIn(1, self.fake.instances)
        self.assertNotIn(3, self.fake.instances)
        self.assertIn(57631969, self.fake.instances)
        self.assertEqual(store.load("old")["state"], "destroyed")
        self.assertEqual(store.load("selfgone")["state"], "destroyed")
        self.assertTrue(any("orphan" in a for a in acts))
        md = open(os.path.join(self.home, "machines", "SPEND.md")).read()
        self.assertIn("old", md)

    def sweep(self, boxes):
        """Run the reaper over {id: (label, age in s)}; returns the ids that were destroyed."""
        from lp.machine import store
        now = int(time.time())
        for iid, (label, age) in boxes.items():
            self.fake.instances[iid] = {"id": iid, "label": label, "actual_status": "running", "start_date": now - age}
        self.prov().reap(store.live_records())
        return {i for i in boxes if i not in self.fake.instances}

    def test_reaper_leaves_boxes_of_others(self):
        from lp.machine import store
        now = int(time.time())
        other, me = "0123456789ab", store.owner_id()
        self.assertNotEqual(other, me)
        gone = self.sweep({
            11: ("lp-charrep-wan", 7200),                                  # the box lost on 2026-12-19: made by hand
            12: ("lp-blender-gpu-a1b2c3", 7200),                           # lp <= 1.0.27 on another computer
            13: ("lpbox-comfyui-1.o%s.d%d" % (other, now + 60), 7200),     # another computer or person, still in time
            14: ("lpbox-comfyui-2.o%s.d%d" % (other, now - 60), 7200),     # just past: its own guard goes first
            15: ("lpbox-comfyui-3.o%s.d%d" % (other, now - 7200), 9000),   # long past its own deadline: anyone cleans up
            16: ("lpgrant-gl_0b257e38caac", 99999),                        # the server's grant box
            17: ("lpbox-hand-made", 99999),                                # no owner, no deadline
            18: ("lpbox-mine.o%s.d%d" % (me, now + 60), 30),               # ours, between create and save
            19: ("lpbox-lost.o%s.d%d" % (me, now + 3600), 7200),           # ours, its record is lost
            20: (None, 99999)})
        self.assertEqual(gone, {15, 19})

    def test_reaper_legacy_labels_need_our_record(self):
        from lp.machine import store
        now = int(time.time())
        base = {"provider": "vast", "image": "x", "dph": 0.4, "created": now - 7200, "deadline": now + 3600}
        store.save(dict(base, id="crashed", state="creating"))                       # lp died after create, before save
        store.save(dict(base, id="ended", state="destroyed", provider_id=22))        # destroy did not go through
        store.save(dict(base, id="twin", state="destroyed", provider_id=999))        # same name, another box
        gone = self.sweep({21: ("lp-crashed", 7200), 22: ("lp-ended", 60), 23: ("lp-twin", 7200)})
        self.assertEqual(gone, {21, 22})

    def test_creating_is_not_swept_at_once(self):
        from lp.machine import store
        now = int(time.time())
        store.save({"id": "new", "provider": "vast", "image": "x", "state": "creating", "dph": 0.4, "created": now,
                    "deadline": now + 3600})
        self.assertEqual(self.sweep({31: ("lpbox-new.o%s.d%d" % (store.owner_id(), now + 3600), 20)}), set())

    def test_owner_id_is_stable_and_per_home(self):
        from lp.machine import store
        ids = []
        ts = [threading.Thread(target=lambda: ids.append(store.owner_id())) for _ in range(8)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(len(set(ids)), 1)
        self.assertEqual(sorted(os.listdir(store.mdir())), ["owner-id"])
        d = tempfile.mkdtemp()
        os.environ["LP_HOME"] = d
        try:
            self.assertNotEqual(store.owner_id(), ids[0])
        finally:
            os.environ["LP_HOME"] = self.home
            shutil.rmtree(d)


class TestCutCopy(unittest.TestCase):
    def test_lost_machine_is_said_plainly(self):
        from lp.machine import sshx
        cut = "upload of x: The connection was cut. Run the same command again."
        for err in (b"", "", None, b"Connection to 1.2.3.4 closed by remote host.\r\n", "client_loop: send disconnect: Broken pipe"):
            self.assertEqual(str(sshx.failed("upload of x", 255, err)), cut)
        for code, err in ((255, "ssh: connect to host h port 22: Connection refused"), (255, b"root@h: Permission denied (publickey)."),
                          (1, "cat: write error: No space left on device")):
            self.assertIn(err if isinstance(err, str) else err.decode(), str(sshx.failed("upload of x", code, err)))


class TestSetupZip(Base):
    def test_zip_validation_and_routing(self):
        from lp.machine import core
        d = tempfile.mkdtemp()
        bad = os.path.join(d, "DaVinci_Resolve_Studio_21.2.1_Linux.zip")
        open(bad, "w").write("x")
        with self.assertRaises(LpError):
            core.setup("davinci", zip_path=bad)          # Studio refused (free seat only)
        with self.assertRaises(LpError):
            core.setup("davinci", zip_path=os.path.join(d, "missing.zip"))
        good = os.path.join(d, "DaVinci_Resolve_21.2.1_Linux.zip")
        open(good, "w").write("x")
        seen = {}
        orig = core.up
        core.up = lambda image, files=None, **kw: seen.update(image=image, files=files) or {"id": "x"}
        try:
            core.setup("davinci", zip_path=good, max_hours=1)
        finally:
            core.up = orig
        self.assertEqual(seen["image"], "davinci")
        self.assertEqual(seen["files"], [(good, "/work/resolve/DaVinci_Resolve_21.2.1_Linux.zip")])
        shutil.rmtree(d)


class TestImages(unittest.TestCase):
    def test_catalog(self):
        from lp.machine import images
        names = images.names()
        for n in ("chrome", "blender-gpu", "davinci", "comfyui", "media", "android", "dev"):
            self.assertIn(n, names)
        for img in images.all_images():
            self.assertTrue(os.path.isfile(os.path.join(img["dir"], "health.sh")), img["name"])
            if "android" not in img["providers"]:
                self.assertTrue(os.path.isfile(os.path.join(img["dir"], "setup.sh")), img["name"])
            self.assertIn(img["gpu"], ("no", "optional", "required"))
            txt = open(os.path.join(img["dir"], "health.sh")).read()
            self.assertIn("HEALTH OK", txt)

    def test_auto_provider(self):
        """own compute first; rented GPUs only with the owner's opt-in AND the job's --allow-rent"""
        from unittest import mock
        from lp.machine import core, images, store, hosts
        home = tempfile.mkdtemp()
        old = os.environ.get("LP_HOME")
        os.environ["LP_HOME"] = home
        try:
            no = lambda name, img, gpu=None: (False, "no fit")
            yes_local = lambda name, img, gpu=None: (name == "local", "x")
            with mock.patch.object(hosts, "fits", no), mock.patch.object(hosts, "registry", lambda: {}):
                with self.assertRaises(LpError):                      # rent off by default
                    core.choose_provider(images.get("comfyui"))
                store.set_config("allow_rent", True, interactive=True)
                with self.assertRaises(LpError):                      # owner opted in, job did not
                    core.choose_provider(images.get("comfyui"))
                self.assertEqual(core.choose_provider(images.get("comfyui"), allow_rent=True), ("vast", None))
                self.assertEqual(core.choose_provider(images.get("android")), ("android", None))
                with self.assertRaises(LpError):
                    core.choose_provider(images.get("comfyui"), requested="proxmox")
            with mock.patch.object(hosts, "fits", yes_local), mock.patch.object(hosts, "registry", lambda: {"box": {}}):
                self.assertEqual(core.choose_provider(images.get("dev"), allow_rent=True), ("local", "local"))
            with mock.patch.object(hosts, "fits", lambda n, i, g=None: (n == "box", "x")), \
                    mock.patch.object(hosts, "registry", lambda: {"box": {}}):
                self.assertEqual(core.choose_provider(images.get("comfyui"), allow_rent=True), ("ssh", "box"))
        finally:
            if old is None:
                os.environ.pop("LP_HOME", None)
            else:
                os.environ["LP_HOME"] = old
            shutil.rmtree(home, ignore_errors=True)

    def test_folder_rewrite_and_fits(self):
        from lp.machine.providers import own
        from lp.machine import hosts, images
        r = own.folder_rewrite("mkdir -p /run/lp /var/log/lp && /opt/lp/bin/x /work/a")
        self.assertNotIn("/opt/lp", r.replace("${LP_ROOT}/lp", ""))
        self.assertIn("${LP_ROOT}/run", r)
        self.assertIn("${LP_ROOT}/work/a", r)
        mac = {"os": "darwin", "arch": "arm64", "engine": "docker", "gpu": "apple", "nvidia_runtime": False, "kvm": False,
               "root": False, "mlx": True}
        from unittest import mock
        with mock.patch.object(hosts, "facts", lambda n, **k: mac):
            self.assertTrue(hosts.fits("local", images.get("dev"))[0])
            self.assertTrue(hosts.fits("local", images.get("train-llm"))[0])       # MLX, bare
            self.assertFalse(hosts.fits("local", images.get("comfyui"))[0])        # needs NVIDIA
            self.assertFalse(hosts.fits("local", images.get("android"))[0])

    def test_bash_syntax(self):
        from lp.machine import images
        files = [images.GUARD, images.LIB] + [os.path.join(i["dir"], f) for i in images.all_images()
                                              for f in ("setup.sh", "health.sh") if os.path.exists(os.path.join(i["dir"], f))]
        bash = shutil.which("bash")   # full path: on Windows a bare "bash" is System32's WSL launcher, not Git Bash
        if not bash:
            self.skipTest("no bash")
        for f in files:
            r = subprocess.run([bash, "-n", f], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, f + r.stderr)


class TestGuardScript(unittest.TestCase):
    """Runs lp-guard.sh for real on Linux (GNU stat, /proc), in a temp LP_RUN_DIR, dry run, with no lp-machine marker and a stub end."""

    @unittest.skipUnless(sys.platform.startswith("linux"), "guard runs on Linux machines")
    def test_idle_ends(self):
        from lp.machine import images
        d = tempfile.mkdtemp()
        conf = os.path.join(d, "g.env")
        open(conf, "w").write("LP_PROVIDER=sandbox\nLP_IDLE_SEC=2\nLP_INTERVAL=1\nLP_DRY_RUN=1\nLP_MACHINE_MARKER=/nonexistent/lp-machine\nLP_END_CMD=true\nLP_NET_BYTES=999999999999\nLP_CPU_CORES=50\n")
        rd = os.path.join(d, "run")       # never the machine's own /run/lp
        r = subprocess.run(["bash", images.GUARD], env=dict(os.environ, LP_GUARD_CONF=conf, LP_RUN_DIR=rd), timeout=30)
        self.assertEqual(r.returncode, 0)
        self.assertIn("idle", open(os.path.join(rd, "END")).read())

    @unittest.skipUnless(sys.platform.startswith("linux"), "guard runs on Linux machines")
    def test_busy_gpu_survives_missing_heartbeat(self):
        """training started outside lp jobs: no heartbeat, no job, but the GPU is busy -> keep running until the deadline"""
        from lp.machine import images
        d = tempfile.mkdtemp()
        fake = os.path.join(d, "nvidia-smi")
        open(fake, "w").write("#!/bin/sh\necho 93\n")
        os.chmod(fake, 0o755)
        conf = os.path.join(d, "g.env")
        dl = int(time.time()) + 6
        open(conf, "w").write("LP_PROVIDER=sandbox\nLP_IDLE_SEC=2\nLP_INTERVAL=1\nLP_DRY_RUN=1\nLP_MACHINE_MARKER=/nonexistent/lp-machine\nLP_END_CMD=true\nLP_NET_BYTES=999999999999\n"
                              "LP_CPU_CORES=50\nLP_DEADLINE=%d\n" % dl)
        rd = os.path.join(d, "run")
        env = dict(os.environ, LP_GUARD_CONF=conf, PATH=d + ":" + os.environ["PATH"], LP_RUN_DIR=rd)
        r = subprocess.run(["bash", images.GUARD], env=env, timeout=40)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(open(os.path.join(rd, "END")).read().strip(), "deadline")   # not "idle"
        self.assertGreaterEqual(time.time(), dl)


if __name__ == "__main__":
    unittest.main()


class TestNoPrivateInfra(unittest.TestCase):
    """the public repo is the code we ship: no one's LAN, hostnames or Cloudflare ids in lp/"""

    def test_clean(self):
        import re
        root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lp")
        bad = re.compile(r"192\.168\.|ZONE_ID = \"")
        hits = []
        for dp, _, fs in os.walk(root):
            for f in fs:
                if f.endswith(".pyc"):
                    continue
                with open(os.path.join(dp, f), errors="ignore") as fh:
                    for i, line in enumerate(fh, 1):
                        if bad.search(line):
                            hits.append("%s:%d" % (os.path.relpath(os.path.join(dp, f), root), i))
        self.assertEqual(hits, [])
