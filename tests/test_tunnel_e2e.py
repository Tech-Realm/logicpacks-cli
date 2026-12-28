"""Teammate path end to end through a key host tunnel.

alice (owner) and bob (teammate) are two lp users with separate vault dirs and separate keyd instances.
alice: lp key add -> lp share --to bob -> lp host up (a tunnel to her keyd relay)
bob:   lp run -- python (calls the local echo upstream with the placeholder) -> bob's keyd gets a registry ticket ->
       request goes through alice's tunnel -> alice's keyd checks ticket + grant + policy, injects, forwards, scrubs.
Asserts: the echo upstream received the real value; bob's child output, env and bob's whole LP_HOME never contain it.
Then alice revokes and bob's next call through the tunnel is refused.

TunnelLocal (always runs, no network): the tunnel is a local TLS endpoint (its own throwaway CA, trusted through
LP_UPSTREAM_CAFILE) that forwards to alice's relay port, as Cloudflare's edge does; alice runs `lp host up --url` with it.
QuickTunnelLauncher (always runs): `lp host up`'s quick-tunnel start against a fake `cloudflared` that prints what the real
one prints (the trycloudflare URL, then "Registered tunnel connection").
TunnelE2E (opt-in, LP_LIVE_TUNNEL=1, needs cloudflared + internet): the same path over a REAL Cloudflare quick tunnel.
Set LP_E2E_UPSTREAM=https://httpbin.org/anything to use httpbin instead of the local echo server.
"""
import json
import os
import select
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from helpers import ROOT, Echo, Registry, User  # noqa: E402

VAL = "sk-" + "lpE2E" + "Tq7Wm2Xp9Lk4Vb8Nc3Zr6Ys1Hd5J"


class FakeTunnel:
    """A local stand-in for a tunnel's public end: HTTPS on 127.0.0.1 (cert from its own CA), each connection's bytes
    forwarded as they are to the relay port. Nothing is read or changed on the way, as with the real tunnel."""

    def __init__(self, target_port, d):
        from lp import ca
        ck = ca.rsa_generate()
        sk = ca.rsa_generate()
        self.cafile = os.path.join(d, "fake-tunnel-ca.pem")
        cert, key = os.path.join(d, "fake-tunnel.pem"), os.path.join(d, "fake-tunnel.key")
        with open(self.cafile, "w") as f:
            f.write(ca._pem("CERTIFICATE", ca.make_cert("fake tunnel CA", ck, "fake tunnel CA", ck, True)))
        with open(cert, "w") as f:
            f.write(ca._pem("CERTIFICATE", ca.make_cert("127.0.0.1", sk, "fake tunnel CA", ck, False, sans=("127.0.0.1", "localhost"))))
        with open(key, "w") as f:
            f.write(ca.key_pem(sk))
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(cert, key)
        self.target = target_port
        self.conns = 0
        self.ls = socket.socket()
        self.ls.bind(("127.0.0.1", 0))
        self.ls.listen(16)
        self.url = "https://127.0.0.1:%d" % self.ls.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                c, _ = self.ls.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()

    def _serve(self, c):
        try:
            c.settimeout(30)
            t = self.ctx.wrap_socket(c, server_side=True)
            u = socket.create_connection(("127.0.0.1", self.target), timeout=30)
        except (OSError, ssl.SSLError):
            c.close()
            return
        self.conns += 1
        try:
            while True:
                r = [t] if t.pending() else select.select([t, u], [], [], 120)[0]
                if not r:
                    return
                for s in r:
                    try:
                        b = s.recv(65536)
                    except ssl.SSLWantReadError:
                        continue
                    if not b:
                        return
                    (u if s is t else t).sendall(b)
        except (OSError, ssl.SSLError):
            pass
        finally:
            u.close()
            t.close()

    def close(self):
        self.ls.close()


class Teammate:
    def run_teammate_path(self, host_up, prepare=None):
        """prepare(alice, bob, base) runs before either uses lp; host_up(alice, bob, base) starts alice's key host and returns
        `lp host up`'s output. The rest is the same for every tunnel."""
        base = tempfile.mkdtemp(prefix="lp-e2e-")
        reg, echo = Registry(), Echo()
        alice, bob = User("alice", reg.url, base), User("bob", reg.url, base)
        try:
            if prepare:
                prepare(alice, bob, base)
            alice.lp("login", "--handle", "alice")
            bob.lp("login", "--handle", "bob")
            upstream = os.environ.get("LP_E2E_UPSTREAM") or (echo.url + "/anything")
            host = upstream.split("/")[2].split(":")[0]
            alice.lp("key", "add", "TEAM_API_KEY", "--hosts", host, input=VAL + "\n")
            alice.lp("share", "TEAM_API_KEY", "@bob", "--ttl", "30m")
            bob.accept_invites()
            out = host_up(alice, bob, base)
            print("\n  alice:", out.strip())
            self.assertIn("key host up", out)
            hosturl = json.load(open(os.path.join(alice.home, "host.json")))["url"]

            ov = json.loads(bob.lp("keys", "--json").stdout)
            k = [x for x in ov["keys"] if x["name"] == "TEAM_API_KEY"][0]
            self.assertEqual(k["via"], "grant:alice")
            self.assertTrue(k["usable"])

            child = ("import os,urllib.request,json;k=os.environ['TEAM_API_KEY'];"
                     "r=urllib.request.urlopen(urllib.request.Request('%s?k='+k,headers={'Authorization':'Bearer '+k}),timeout=90);"
                     "print(r.read().decode());print('ENV',k)") % upstream
            n = len(echo.seen)
            p = bob.lp("run", "--keys", "TEAM_API_KEY", "--", sys.executable, "-c", child, timeout=180)
            print("  bob child got:", p.stdout.strip().splitlines()[-1])
            if upstream.startswith(echo.url):
                self.assertIn(VAL, json.dumps(echo.seen[n:]), "upstream did not receive the injected key")
                self.assertEqual(echo.seen[-1]["headers"]["Authorization"], "Bearer " + VAL)
            self.assertIn("Bearer lp_sealed_", p.stdout)     # response scrubbed back to the placeholder
            self.assertNotIn(VAL, p.stdout + p.stderr)          # teammate process never had it
            self.assertNotIn(VAL.encode(), bob.files_text())    # nor anything in bob's vault dir / logs
            log = open(os.path.join(alice.home, "keyd.log")).read()
            self.assertIn("relay-in key=TEAM_API_KEY grantee=bob", log)
            self.assertNotIn(VAL, log)
            self.assertIn(hosturl.split("//")[1], open(os.path.join(bob.home, "remote.json")).read())

            alice.lp("revoke", "TEAM_API_KEY", "--from", "bob")
            n = len(echo.seen)
            p = bob.lp("run", "--keys", "TEAM_API_KEY", "--", sys.executable, "-c", child, check=False, timeout=180)
            self.assertNotEqual(p.returncode, 0)
            self.assertNotIn(VAL, json.dumps(echo.seen[n:]))
            print("  after revoke: bob refused (exit %d)" % p.returncode)
        finally:
            alice.stop()
            bob.stop()
            echo.close()
            reg.close()
            shutil.rmtree(base, ignore_errors=True)


class TunnelLocal(Teammate, unittest.TestCase):
    def test_teammate_over_local_tls_tunnel(self):
        tunnels = []

        def prepare(alice, bob, base):
            tunnels.append(FakeTunnel(int(alice.env["LP_RELAY_PORT"]), base))
            for u in (alice, bob):     # alice's health check and bob's keyd both reach the tunnel over verified TLS
                u.env["LP_UPSTREAM_CAFILE"] = tunnels[0].cafile

        def host_up(alice, bob, base):
            out = alice.lp("host", "up", "--url", tunnels[0].url, timeout=150).stdout
            self.assertIn(tunnels[0].url, out)
            return out
        try:
            self.run_teammate_path(host_up, prepare)
            self.assertGreater(tunnels[0].conns, 0, "nothing went through the tunnel")
        finally:
            for t in tunnels:
                t.close()


FAKE_CLOUDFLARED = """\
#!%(py)s
import sys, time
with open(%(argv)r, "w") as f:
    f.write("\\n".join(sys.argv[1:]))
print("INF Requesting new quick Tunnel on trycloudflare.com...", flush=True)
time.sleep(0.5)
print("INF |  https://fake-quick-tunnel-ok.trycloudflare.com  |", flush=True)
time.sleep(0.5)
print("INF Registered tunnel connection connIndex=0 location=test", flush=True)
time.sleep(120)
"""


@unittest.skipIf(os.name == "nt", "the fake cloudflared is a #! script")
class QuickTunnelLauncher(unittest.TestCase):
    def test_quick_tunnel_url_from_cloudflared(self):
        d = tempfile.mkdtemp(prefix="lp-qt-")
        try:
            bind = os.path.join(d, "bin")
            os.makedirs(bind)
            argv = os.path.join(d, "argv")
            cf = os.path.join(bind, "cloudflared")
            with open(cf, "w") as f:
                f.write(FAKE_CLOUDFLARED % {"py": sys.executable, "argv": argv})
            os.chmod(cf, 0o755)
            env = dict(os.environ, LP_HOME=os.path.join(d, "home"), PATH=bind + os.pathsep + os.environ.get("PATH", ""),
                       PYTHONPATH=ROOT, LP_NO_UPDATE_CHECK="1")
            code = textwrap.dedent("""
                import json
                from lp import tunnel
                pid, url = tunnel.start_quick_tunnel(43210, wait=30)
                print(json.dumps({"pid": pid, "url": url}))
                """)
            p = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, cwd=ROOT, timeout=90)
            self.assertEqual(p.returncode, 0, p.stderr)
            r = json.loads(p.stdout.strip().splitlines()[-1])
            try:
                self.assertEqual(r["url"], "https://fake-quick-tunnel-ok.trycloudflare.com")
                with open(argv) as f:
                    self.assertEqual(f.read().split("\n"), ["tunnel", "--no-autoupdate", "--url", "http://127.0.0.1:43210"])
                with open(os.path.join(d, "home", "tunnel.log")) as f:
                    self.assertIn("Registered tunnel connection", f.read())
            finally:
                try:
                    os.kill(r["pid"], 15)
                except OSError:
                    pass
        finally:
            shutil.rmtree(d, ignore_errors=True)


@unittest.skipUnless(os.environ.get("LP_LIVE_TUNNEL") == "1" and shutil.which("cloudflared") and not os.environ.get("LP_SKIP_NET"),
                     "real Cloudflare quick tunnel: opt in with LP_LIVE_TUNNEL=1 (needs cloudflared + internet)")
class TunnelE2E(Teammate, unittest.TestCase):
    def test_teammate_over_quick_tunnel(self):
        def host_up(alice, bob, base):
            out = alice.lp("host", "up", timeout=150).stdout
            self.assertIn("trycloudflare.com", out)
            return out
        self.run_teammate_path(host_up)


if __name__ == "__main__":
    unittest.main(verbosity=2)
