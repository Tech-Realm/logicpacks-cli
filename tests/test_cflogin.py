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

FAKE = r"""#!/bin/sh
# fake wrangler: state in $FAKE_STATE (connected when the file "ok" exists)
case "$1 $2" in
  "login --help") echo "  --device  Use the OAuth 2.0 Device Authorization Grant" ;;
  "login --device")
    echo "Attempting to login via OAuth Device Authorization Grant..."
    echo "To authorize Wrangler, please visit:"; echo; echo "  https://dash.cloudflare.com/oauth2/device/verify"; echo
    echo "and enter the code:"; echo; echo "  AbCd1234"; echo
    i=0; while [ $i -lt 100 ]; do [ -f "$FAKE_STATE/approve" ] && { touch "$FAKE_STATE/ok"; mkdir -p "$HOME/.config/.wrangler/config"; echo 'refresh_token = "x"' > "$HOME/.config/.wrangler/config/default.toml"; echo "Successfully logged in."; exit 0; }; sleep 0.1; i=$((i+1)); done
    exit 1 ;;
  "whoami --json")
    if [ -f "$FAKE_STATE/ok" ]; then echo '{"loggedIn":true,"authType":"OAuth Token","email":"qa@example.com","accounts":[{"id":"acc1","name":"QA account"},{"id":"acc2","name":"Other"}]}'
    else echo '{"loggedIn":false}'; exit 1; fi ;;
  "auth token") echo '{"type":"oauth","token":"secret-token-value"}' ;;
  "logout "*) rm -f "$FAKE_STATE/ok" "$HOME/.config/.wrangler/config/default.toml"; echo "Successfully logged out." ;;
esac
"""


class CfLogin(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp()
        self.w = os.path.join(self.t, "wrangler")
        with open(self.w, "w") as f:
            f.write(FAKE)
        os.chmod(self.w, os.stat(self.w).st_mode | stat.S_IEXEC)
        self.env = dict(os.environ, HOME=self.t, LP_HOME=os.path.join(self.t, ".lp"), LP_WRANGLER=self.w, FAKE_STATE=self.t,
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
        st = json.load(open(os.path.join(self.t, ".lp", "cloudflare-login.json")))
        os.kill(st["pid"], 9)   # the sign-in dies (expired, killed)
        time.sleep(0.3)
        st = self.card("status")
        self.assertEqual(st["state"], "failed")
        self.assertEqual(self.card("status")["state"], "signed_out")   # shown once, then Retry starts again
        self.lp("cloudflare", "logout")

    def test_json_lines(self):
        from lp import deploy
        d = deploy.json_lines('{"event": "login", "state": "waiting"}\n{"event": "status", "state": "connected"}\n{"ok": true}\n')
        self.assertTrue(d["ok"])
        self.assertEqual([e["state"] for e in d["events"]], ["waiting", "connected"])
        self.assertEqual(deploy.json_lines('{\n "a": 1\n}\n'), {"a": 1})


if __name__ == "__main__":
    sys.path.insert(0, ROOT)
    unittest.main()
