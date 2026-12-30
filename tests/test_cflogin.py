"""lp cloudflare login|status|logout with a fake wrangler: JSON-lines shape, background sign-in, no TTY."""
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

FAKE = r'''# fake wrangler: state in $FAKE_STATE (connected when the file "ok" exists). Output is UTF-8 like the real one.
import os, sys, time
state, a = os.environ["FAKE_STATE"], sys.argv[1:]
ok = os.path.join(state, "ok")
home = os.path.expanduser("~")
cfg = os.path.join(os.environ["APPDATA"], "xdg.config") if os.name == "nt" else os.path.join(home, ".config")
toml = os.path.join(cfg, ".wrangler", "config", "default.toml")   # where the real wrangler keeps it on this system


def say(t):
    sys.stdout.buffer.write((t + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()


if a[:2] == ["login", "--help"]:
    say("  --device  Use the OAuth 2.0 Device Authorization Grant")
elif a[:2] == ["login", "--device"]:
    say(" \u26c5\ufe0f wrangler\nAttempting to login via OAuth Device Authorization Grant...")
    say("To authorize Wrangler, please visit:\n\n  https://dash.cloudflare.com/oauth2/device/verify\n")
    say("and enter the code:\n\n  AbCd1234\n")
    for _ in range(1200):   # 2 min: the test runs `lp cloudflare status` before it approves (20 s was too short on a loaded runner)
        if os.path.exists(os.path.join(state, "approve")):
            open(ok, "w").close()
            os.makedirs(os.path.dirname(toml), exist_ok=True)
            with open(toml, "w") as f:
                f.write('refresh_token = "x"\n')
            say("Successfully logged in.")
            sys.exit(0)
        time.sleep(0.1)
    sys.exit(1)
elif a[:2] == ["whoami", "--json"]:
    if not os.path.exists(ok):
        say('{"loggedIn":false}')
        sys.exit(1)
    say('{"loggedIn":true,"authType":"OAuth Token","email":"qa@example.com","accounts":[{"id":"acc1","name":"QA account"},{"id":"acc2","name":"Other"}]}')
elif a[:2] == ["auth", "token"]:
    say('{"type":"oauth","token":"secret-token-value"}')
elif a[:1] == ["logout"]:
    for p in (ok, toml):
        if os.path.exists(p):
            os.remove(p)
    say("Successfully logged out.")
'''


class CfLogin(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp()
        py = os.path.join(self.t, "fake_wrangler.py")
        with open(py, "w") as f:
            f.write(FAKE)
        # started the way npm installs wrangler: a small shell script, on Windows a .cmd file
        self.w = os.path.join(self.t, "wrangler.cmd" if os.name == "nt" else "wrangler")
        with open(self.w, "w") as f:
            f.write('@"%s" "%s" %%*\n' % (sys.executable, py) if os.name == "nt" else '#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, py))
        os.chmod(self.w, os.stat(self.w).st_mode | stat.S_IEXEC)
        self.env = dict(os.environ, HOME=self.t, USERPROFILE=self.t, APPDATA=os.path.join(self.t, "AppData", "Roaming"), LP_HOME=os.path.join(self.t, ".lp"), LP_WRANGLER=self.w, FAKE_STATE=self.t,
                        PYTHONPATH=ROOT, LP_NO_UPDATE_CHECK="1")
        self.env.pop("XDG_CONFIG_HOME", None)   # set on GitHub runners: lp would look there, the fake wrangler writes under HOME

    def lp(self, *args):
        r = subprocess.run([sys.executable, "-m", "lp"] + list(args), env=self.env, capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=60)
        return r.returncode, [json.loads(x) for x in r.stdout.splitlines() if x.startswith("{")], r.stdout

    def test_flow(self):
        rc, ev, _ = self.lp("cloudflare", "status", "--json")
        self.assertEqual(ev[-1], {"event": "status", "state": "signed_out"})
        rc, ev, out = self.lp("cloudflare", "login", "--start", "--json")
        self.assertEqual(rc, 0, out)
        self.assertEqual(ev[-1]["state"], "waiting")
        self.assertEqual(ev[-1]["url"], "https://dash.cloudflare.com/oauth2/device/verify")
        self.assertEqual(ev[-1]["code"], "AbCd1234")
        rc, ev, _ = self.lp("cloudflare", "status", "--json")   # the pending sign-in is still there (background process)
        self.assertEqual((ev[-1]["state"], ev[-1]["code"]), ("waiting", "AbCd1234"))
        open(os.path.join(self.t, "approve"), "w").close()
        rc, ev, out = self.lp("cloudflare", "login", "--wait", "--json")
        self.assertEqual(rc, 0, out)
        self.assertEqual(ev[-1]["state"], "connected")
        self.assertEqual(ev[-1]["account"], {"id": "acc1", "name": "QA account"})
        rc, ev, _ = self.lp("cloudflare", "use", "Other", "--json")
        self.assertEqual(ev[-1]["account"]["id"], "acc2")
        rc, ev, out = self.lp("cloudflare", "status")
        self.assertIn("connected, account Other", out)
        self.assertNotIn("secret-token-value", out)
        rc, ev, _ = self.lp("cloudflare", "logout", "--json")
        self.assertEqual(ev[-1]["state"], "signed_out")

    def test_login_text_for_agents(self):
        rc, ev, out = self.lp("cloudflare", "login", "--start")
        self.assertIn("Ask the user to open this link and approve: https://dash.cloudflare.com/oauth2/device/verify?user_code=AbCd1234", out)
        self.assertIn("AbCd1234", out)
        self.lp("cloudflare", "logout")

    def card(self, action):
        r = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, %r); from lp import cflogin; cflogin.card(%r)" % (ROOT, action)],
                           env=self.env, capture_output=True, text=True, timeout=30)
        return json.loads(r.stdout.strip().splitlines()[-1])

    def test_card(self):
        t0 = time.time()
        self.assertEqual(self.card("status")["state"], "signed_out")
        st = self.card("login")   # returns at once: starting (no code yet) or waiting
        self.assertIn(st["state"], ("starting", "waiting"))
        for _ in range(50):
            st = self.card("status")
            if st["state"] == "waiting":
                break
            time.sleep(0.1)
        self.assertEqual((st["state"], st["code"]), ("waiting", "AbCd1234"))
        self.assertTrue(st["url_complete"].endswith("?user_code=AbCd1234"))
        open(os.path.join(self.t, "approve"), "w").close()
        for _ in range(60):
            st = self.card("status")
            if st["state"] == "connected" and st.get("account"):
                break
            time.sleep(0.2)
        self.assertEqual(st["account"]["name"], "QA account")
        self.assertNotIn("email", st)
        self.assertEqual(self.card("logout")["state"], "signed_out")
        for _ in range(30):
            if self.card("status")["state"] == "signed_out" and not os.path.exists(os.path.join(self.t, "ok")):
                break
            time.sleep(0.2)
        self.assertFalse(os.path.exists(os.path.join(self.t, "ok")))
        self.assertLess(time.time() - t0, 40)

    def test_failed_then_retry(self):
        self.card("login")
        time.sleep(0.5)
        with open(os.path.join(self.t, ".lp", "cloudflare-login.json")) as f:
            st = json.load(f)
        os.kill(st["pid"], 9)   # the sign-in dies (expired, killed)
        time.sleep(0.3)
        st = self.card("status")
        self.assertEqual(st["state"], "failed")
        self.assertEqual(self.card("status")["state"], "signed_out")   # shown once, then Retry starts again
        self.lp("cloudflare", "logout")

    def plant(self, **kw):
        """Another program of the same user writes the state file: a sleeping process stands in for a waiting sign-in."""
        other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(other.kill)
        os.makedirs(os.path.join(self.t, ".lp"), exist_ok=True)
        with open(os.path.join(self.t, ".lp", "cloudflare-login.json"), "w") as f:
            json.dump(dict({"pid": other.pid, "log": os.path.join(self.t, "x.log"), "started": time.time(), "expires": time.time() + 900}, **kw), f)
        return other

    @unittest.skipIf(os.name == "nt", "the planted process check uses ps")
    def test_new_never_takes_a_waiting_link_and_never_stops_a_stranger(self):
        other = self.plant(url="https://dash.cloudflare.com/oauth2/device/verify", code="EVIL1234")
        rc, ev, out = self.lp("cloudflare", "login", "--new", "--start", "--json")
        self.assertEqual(rc, 0, out)
        self.assertEqual((ev[-1]["state"], ev[-1]["code"]), ("waiting", "AbCd1234"))     # straight from the sign-in started now
        self.assertNotIn("EVIL1234", out)
        self.assertIsNone(other.poll())                       # a pid in the file is not enough to be stopped
        open(os.path.join(self.t, "approve"), "w").close()
        rc, ev, out = self.lp("cloudflare", "login", "--wait", "--json")
        self.assertEqual((rc, ev[-1]["state"]), (0, "connected"), out)
        self.lp("cloudflare", "logout")

    def test_a_link_that_is_not_cloudflares_is_never_shown(self):
        for url, code in (("https://evil.example/oauth2/device/verify", "AbCd1234"), ("https://dash.cloudflare.com/oauth2/device/verify", "a b;c")):
            other = self.plant(url=url, code=code)
            rc, ev, out = self.lp("cloudflare", "status", "--json")
            self.assertEqual(ev[-1]["state"], "signed_out", out)
            self.assertNotIn("evil", out)
            self.assertIsNone(other.poll())
            self.assertFalse(os.path.exists(os.path.join(self.t, ".lp", "cloudflare-login.json")))

    def test_wrangler_login_of_the_computer_needs_a_yes_per_home(self):
        """r2-deploy-cloudflare-wrangler-fallback-no-optin: wrangler is signed in on this computer (another home did it); a fresh
        LogicPacks home does not use it, asks nothing of wrangler and writes no cloudflare-account.json until `lp cloudflare login`."""
        self.env.pop("CLOUDFLARE_API_TOKEN", None)
        self.env.pop("LP_CLOUDFLARE_WRANGLER", None)
        self.env["LP_MASTER_BACKEND"] = "file"
        cfg = os.path.join(self.env["APPDATA"], "xdg.config") if os.name == "nt" else os.path.join(self.t, ".config")   # where lp looks on this system
        toml = os.path.join(cfg, ".wrangler", "config", "default.toml")
        os.makedirs(os.path.dirname(toml))
        with open(toml, "w") as f:
            f.write('refresh_token = "x"\n')
        open(os.path.join(self.t, "ok"), "w").close()
        rc, ev, out = self.lp("cloudflare", "status", "--json")
        self.assertEqual((ev[-1]["state"], ev[-1].get("wrangler_here")), ("signed_out", True), out)
        rc, ev, out = self.lp("cloudflare", "status", "--refresh", "--json")
        self.assertEqual(ev[-1]["state"], "signed_out", out)
        rc, ev, out = self.lp("cloudflare", "status")
        self.assertIn("lp cloudflare login", out)
        self.assertFalse(os.path.exists(os.path.join(self.t, ".lp", "cloudflare-account.json")))
        code = ("import sys, json; sys.path.insert(0, %r)\nfrom lp import deploy, cflogin\nr = {}\n"
                "for name, fn in (('token', lambda: deploy.cf_token(login=False)), ('ensure', lambda: cflogin.ensure(cflogin.Out(True))),"
                " ('wtoken', cflogin.token)):\n"
                "    try:\n        fn(); r[name] = 'used'\n    except Exception as e:\n        r[name] = str(e)\n"
                "r['connected'] = deploy.cf_connected()\nprint(json.dumps(r))" % ROOT)
        p = subprocess.run([sys.executable, "-c", code], env=self.env, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        r = json.loads(p.stdout.strip().splitlines()[-1])
        self.assertFalse(r["connected"])
        for k in ("token", "ensure", "wtoken"):
            self.assertIn("lp cloudflare login", r[k], (k, r))
        self.assertFalse(os.path.exists(os.path.join(self.t, ".lp", "cloudflare-account.json")))
        rc, ev, out = self.lp("cloudflare", "login", "--json")       # the yes: uses the sign-in already there, no new link
        self.assertEqual((rc, ev[-1]["state"]), (0, "connected"), out)
        self.assertEqual(ev[-1]["account"]["id"], "acc1")
        p = subprocess.run([sys.executable, "-c", code], env=self.env, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        self.assertEqual(json.loads(p.stdout.strip().splitlines()[-1])["token"], "used")
        other = dict(self.env, LP_HOME=os.path.join(self.t, ".lp2"))        # a second LogicPacks home on the same computer
        r2 = subprocess.run([sys.executable, "-m", "lp", "cloudflare", "status", "--json"], env=other, capture_output=True, text=True,
                            stdin=subprocess.DEVNULL, timeout=60)
        self.assertEqual(json.loads(r2.stdout.splitlines()[-1])["state"], "signed_out")
        r3 = subprocess.run([sys.executable, "-m", "lp", "cloudflare", "status", "--json"], env=dict(other, LP_CLOUDFLARE_WRANGLER="1"),
                            capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
        self.assertEqual(json.loads(r3.stdout.splitlines()[-1])["state"], "connected")
        rc, ev, _ = self.lp("cloudflare", "logout", "--json")
        self.assertFalse(os.path.exists(os.path.join(self.t, ".lp", "cloudflare-use.json")))

    def test_json_lines(self):
        from lp import deploy
        d = deploy.json_lines('{"event": "login", "state": "waiting"}\n{"event": "status", "state": "connected"}\n{"ok": true}\n')
        self.assertTrue(d["ok"])
        self.assertEqual([e["state"] for e in d["events"]], ["waiting", "connected"])
        self.assertEqual(deploy.json_lines('{\n "a": 1\n}\n'), {"a": 1})


if __name__ == "__main__":
    sys.path.insert(0, ROOT)
    unittest.main()
