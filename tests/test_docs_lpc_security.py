"""docs/lpc/security.md, checked against the code of this tree.

Every factual claim on the page carries a marker `<!-- check: NAME -->`; this file has one method `check_NAME` per marker and
fails both ways: a marker without a check, or a check whose marker was taken off the page. A check reads the real constants
(lp.lpc.account, lp.lpc.out, lp.lpc.ship, lp.lpc.cloudflared, lp.keyd, lp.vault ...) or greps the native sources
(deployd/m-init/t3lite/lpws, m70, lpmail) for the exact line that does what the page says.

The GPU link file filter (lp/gpurent/link/filesel.py, M17) is checked when it is in this tree, or in a tree named in
LPC_DOCS_SRC (paths separated by os.pathsep, read only); else those checks skip and say why.

End to end (real commands, offline: LPC_API_OFF=1, throwaway HOME and LP_HOME, no keys):
  * `python -m lp.lpc.main doctor <a key-shaped word>` and `... --json`: the key is never printed, [hidden] is;
  * `python -m lp.lpc.main spaces serve --json --port 0`: 127.0.0.1, /api/ refuses without the token (401) and answers with it;
  * lp.lpc.share.start_cloudflared with a stand-in cloudflared: the tunnel token and the Host secret are in its environment,
    not its command line.
"""
import importlib.util
import json
import os
import re
import secrets
import shutil
import socket
import stat
import string
import subprocess
import sys
import tempfile
import threading
import time
import unittest
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tests"))
import banned_words  # noqa: E402  (the banned words themselves live in the non-exported tests/private/)
import urllib.error
import urllib.request
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
PAGE = os.path.join(ROOT, "docs", "lpc", "security.md")
LPWS = os.path.join(ROOT, "deployd", "m-init", "t3lite", "lpws", "src")
M70 = os.path.join(ROOT, "deployd", "m-init", "m70", "src")
LPMAIL = os.path.join(ROOT, "deployd", "m-init", "lpmail", "src")
MARK = re.compile(r"<!--\s*check:\s*([a-z0-9-]+)\s*-->")
IS_WIN = sys.platform.startswith("win")


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
        return f.read()


def src(path):
    if not os.path.isfile(path) and path.startswith(os.path.join(ROOT, "deployd") + os.sep):
        # the native sources (lpws, m70, lpmail) stay in the private tree: the public export checks the Python claims only
        raise unittest.SkipTest("%s is not in this tree" % os.path.relpath(path, ROOT))
    with open(path, encoding="utf-8") as f:
        return f.read()


def page():
    return src(PAGE)


def clean_env(home):
    env = {k: v for k, v in os.environ.items()
           if not (k.startswith(("LPC_", "LP_", "LOGICPACKS_")) or k.endswith(("_API_KEY", "_API_TOKEN", "_KEY", "_TOKEN")))}
    env.update(HOME=home, USERPROFILE=home, LP_HOME=os.path.join(home, ".logicpacks"), LPC_API_OFF="1", NO_COLOR="1",
               PYTHONPATH=ROOT, LP_MASTER_BACKEND="file")
    return env


def fake_key():
    """A key-shaped word made now (never a real key): the shape lp.scan and out.looks_secret treat as a secret."""
    return "sk-proj-" + "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(40))


def filesel():
    """lp.gpurent.link.filesel from this tree or an LPC_DOCS_SRC tree, or None."""
    trees = [ROOT] + [p for p in (os.environ.get("LPC_DOCS_SRC") or "").split(os.pathsep) if p]
    for t in trees:
        p = os.path.join(t, "lp", "gpurent", "link", "filesel.py")
        if os.path.isfile(p):
            if t == ROOT:
                from lp.gpurent.link import filesel as fs
                return fs
            sp = os.path.join(t, "lp", "secretpat.py")      # filesel's scanner, when this tree does not have it yet
            if os.path.isfile(sp) and not os.path.isfile(os.path.join(ROOT, "lp", "secretpat.py")) and "lp.secretpat" not in sys.modules:
                import lp
                s = importlib.util.spec_from_file_location("lp.secretpat", sp)
                mod = importlib.util.module_from_spec(s)
                sys.modules["lp.secretpat"] = mod
                s.loader.exec_module(mod)
                lp.secretpat = mod
            spec = importlib.util.spec_from_file_location("lpc_docs_filesel", p)
            m = importlib.util.module_from_spec(spec)
            try:
                spec.loader.exec_module(m)
            except ImportError:
                continue        # needs lp.secretpat etc. that this tree lacks
            return m
    return None


class Markers(unittest.TestCase):
    def test_every_marker_has_a_check(self):
        names = set(MARK.findall(page()))
        self.assertGreaterEqual(len(names), 30, "the page lost its claim markers")
        for n in sorted(names):
            self.assertTrue(hasattr(Claims, "check_" + n.replace("-", "_")), "security.md marks %r but no Claims.check_ for it" % n)

    def test_every_check_is_marked(self):
        names = set(MARK.findall(page()))
        for attr in dir(Claims):
            if attr.startswith("check_"):
                self.assertIn(attr[6:].replace("_", "-"), names, "Claims.%s checks a claim that is no longer on the page" % attr)

    def test_no_internal_infrastructure(self):
        t = page()
        low = t.lower()
        self.assertEqual(banned_words.found(t), [], "security.md names an internal host, supplier or private domain")
        for word in ("v" "ps", "release-window", "/opt/", "/srv/", "/mnt/",
                     "lpd ", "lpd)", "techrealm", "home" "lab", "vast instance",
                     "x86run", "mk.py", "account 18", "@ada"):
            self.assertNotIn(word, low, "security.md names an internal detail: %r" % word)
        for ip in re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", t):
            self.assertTrue(ip.startswith("127."), "security.md names an address other than this computer's: %s" % ip)

    def test_index_links_the_page(self):
        self.assertIn("(security.md)", read("docs", "lpc", "README.md"))


class Claims(unittest.TestCase):
    """One check per `<!-- check: NAME -->` on the page. test_claims runs them all (one subTest each)."""

    def test_claims(self):
        for n in sorted(set(MARK.findall(page()))):
            fn = getattr(self, "check_" + n.replace("-", "_"), None)
            if fn is None:
                continue        # Markers reports it
            with self.subTest(claim=n):
                fn()

    # ------------------------------------------------------------ the short version / secrets
    def check_vault_encrypted(self):
        from lp import vault
        self.assertEqual(vault.VERSION, b"LPV2")
        s = src(vault.__file__)
        self.assertIn("AES-256-GCM", s)
        for store in ("KeychainStore", "WinCredStore", "LibsecretStore", "FileStore"):
            self.assertTrue(hasattr(vault, store), store)
        self.assertIn('util.path("vault.bin")', s)
        self.assertRegex(s, r"else a 0600 file with a warning")
        p = page()
        for word in ("AES-256-GCM", "vault.bin", "keychain", "Credential Manager", "libsecret"):
            self.assertIn(word, p)
        # round trip: what lands in the file is not the plain value
        master = os.urandom(32)
        blob = vault.encrypt(master, b"plain-value-123456")
        self.assertNotIn(b"plain-value-123456", blob)
        self.assertEqual(vault.decrypt(master, blob), b"plain-value-123456")

    def check_vault_meta(self):
        from lp import vault
        s = src(vault.__file__)
        self.assertIn('util.path("keys.json")', s)
        from lp.lpc import account
        # lpc reads only names (and placeholders) from keys.json: signed_in() and the own-key table never open the vault
        a = src(account.__file__)
        self.assertRegex(a, r'def _vault_meta\(\):\n(?:.*\n){0,2}.*"keys\.json"')

    def check_redaction(self):
        from lp.lpc import out
        self.assertEqual(out.HIDDEN, "[hidden]")
        for fn in ("hide", "shown_arg", "looks_secret", "set_argv"):
            self.assertTrue(callable(getattr(out, fn, None)), fn)
        k = fake_key()
        out.set_argv(["doctor", k])
        try:
            self.assertNotIn(k, out.hide("unrecognized arguments: %s" % k))
            self.assertIn("[hidden]", out.hide("unrecognized arguments: %s" % k))
            self.assertEqual(out.shown_arg("--key=" + k), "--key=[hidden]")
        finally:
            out.set_argv([])
        from lp import scan
        self.assertTrue(callable(scan.redact))

    def check_bind_loopback(self):
        from lp.lpc import servers, spaces_api
        argv = servers.KINDS["code"].serve("lpws", "/tmp/x", 1, "/tmp/s")
        self.assertEqual(argv[argv.index("--host") + 1], "127.0.0.1")
        hub = src(os.path.join(LPWS, "hub.rs"))
        self.assertIn('TcpListener::bind(("127.0.0.1", want))', hub)
        main = src(os.path.join(LPWS, "main.rs"))
        self.assertIn('if local { "127.0.0.1".into() }', main)
        m70 = src(os.path.join(M70, "main.rs"))
        self.assertIn('TcpListener::bind(("127.0.0.1", port))', m70)
        self.assertIn("--local listens on 127.0.0.1 only", m70)
        self.assertIn('"--host", "127.0.0.1"', read("lp", "lpc", "cmd_mail.py"))
        self.assertIn("127.0.0.1 by default", src(os.path.join(LPMAIL, "http.rs")))
        with self.assertRaises(ValueError):
            spaces_api.make_server("0.0.0.0", 0, "t")

    def check_no_telemetry(self):
        bad = re.compile(r"(?i)posthog|sentry_sdk|sentry\.io|mixpanel|google-analytics|googletagmanager|segment\.io|amplitude\.com|telemetry")
        roots = [os.path.join(ROOT, "lp", "lpc"), LPWS, M70, LPMAIL, os.path.join(LPWS, "..", "web")]
        hits = []
        for r in roots:
            for d, _dirs, files in os.walk(r):
                for f in files:
                    if f.endswith((".py", ".rs", ".js", ".html", ".txt", ".md", ".json")):
                        try:
                            t = src(os.path.join(d, f))
                        except (UnicodeDecodeError, OSError):
                            continue
                        if bad.search(t):
                            hits.append(os.path.relpath(os.path.join(d, f), ROOT))
        self.assertEqual(hits, [], "tracking words in lpc sources: %s" % hits)

    # ------------------------------------------------------------ per command
    def check_creative_routes(self):
        m70 = src(os.path.join(M70, "main.rs"))
        self.assertIn("own provider keys (src/own.rs)", m70)
        self.assertTrue(os.path.isfile(os.path.join(M70, "gw.rs")))
        own = src(os.path.join(M70, "own.rs"))
        self.assertIn('url.starts_with("https://")', own)
        creative = read("lp", "lpc", "cmd_creative.py")
        self.assertIn('c.env("m70")', creative)

    def check_gen_routes(self):
        g = read("lp", "lpc", "cmd_gen.py")
        self.assertIn("own:<provider>/... = your own key, anything else = LogicPacks credits", g)
        self.assertIn("ownmedia.is_own(model)", g)
        om = read("lp", "ownmedia.py")
        self.assertIn('x.startswith("https://")', om)

    def check_gpu_ssh_key(self):
        from lp.gpurent import keys
        s = src(keys.__file__)
        self.assertIn("only the .pub ever leaves this computer", s)
        self.assertIn("IdentitiesOnly", s)
        from lp.lpc import cmd_gpu
        self.assertIn("vast|runpod|lambda|tensordock|modal", json.dumps(cmd_gpu.SPEC))
        for p in ("Vast", "RunPod", "Lambda", "TensorDock", "Modal"):
            self.assertIn(p, page())

    def check_push_deploy_filter(self):
        from lp.lpc import ship
        for f in (".env", ".env.local", "id_rsa", "id_ed25519", "cert.pem", "server.key", ".npmrc", ".netrc", ".git-credentials",
                  "credentials.json", ".aws/config", ".ssh/known"):
            self.assertTrue(ship.secret_file(f), f)
        for f in (".env.example", "id_rsa.pub", "index.html", "src/app.py"):
            self.assertFalse(ship.secret_file(f), f)
        s = src(ship.__file__)
        self.assertIn("refuses when lp's secret scanner", s)
        self.assertIn("the files staged without .env/key files", s)

    def check_connect_vault(self):
        from lp.lpc import conn, ship
        self.assertEqual(conn.VAULT, {"cloudflare": "LPC_CLOUDFLARE", "github": "LPC_GITHUB"})
        s = src(ship.__file__)
        self.assertIn("credential helper", s)
        self.assertIn('"credential.helper=" + helper', s)
        for n in conn.VAULT.values():
            self.assertIn(n, page())

    def check_share_tunnel(self):
        from lp.lpc import share
        self.assertIn("trycloudflare", share.TEMP_NOTE)
        self.assertEqual(share.QUICK_RE.pattern, r"https://[a-z0-9-]+\.trycloudflare\.com")
        s = src(share.__file__)
        self.assertIn("1. --domain: their own Cloudflare account", s)
        self.assertIn("2. the LogicPacks API", s)
        self.assertIn("3. otherwise a Cloudflare quick tunnel", s)

    def check_notes_secret_gate(self):
        from lp import ledger
        from lp.util import LpError
        s = read("lp", "lpc", "spaces.py")
        self.assertGreaterEqual(s.count("ledger.no_secrets("), 3)
        with self.assertRaises(LpError):
            ledger.no_secrets("token " + fake_key(), "the note")
        ledger.no_secrets("just words", "the note")

    def check_mail_local(self):
        self.assertIn("/oauth/cb", src(os.path.join(LPMAIL, "api.rs")))
        self.assertIn('"--host", "127.0.0.1"', read("lp", "lpc", "cmd_mail.py"))

    def check_account_placeholders(self):
        from lp.lpc import account
        with tempfile.TemporaryDirectory() as h, mock.patch.dict(os.environ, {"LP_HOME": h}):
            with mock.patch("lp.keycmds._reload_keyd", lambda *a, **k: None):
                account._sync_account_keys([{"placeholder": "lp_sealed_abcdefghijkl", "name": "OPENAI_API_KEY", "owner": "q",
                                             "value": "must-not-land", "secret": "must-not-land"}])
            with open(os.path.join(h, "remote.json"), encoding="utf-8") as f:
                txt = f.read()
            self.assertIn("lp_sealed_abcdefghijkl", txt)
            self.assertNotIn("must-not-land", txt)
            if not IS_WIN:
                self.assertEqual(stat.S_IMODE(os.stat(os.path.join(h, "remote.json")).st_mode), 0o600)

    def check_binaries_sha256(self):
        from lp.lpc import binaries
        self.assertTrue(callable(binaries.download_verified))
        self.assertEqual(binaries.REPO.split("/")[1], "logicpacks-cli")
        self.assertIn("sha256 must be 64 hex characters", src(binaries.__file__))

    # ------------------------------------------------------------ own keys or credits
    def _creds(self, env, feature="chat", prefer=None, api=True):
        from lp.lpc import account
        with tempfile.TemporaryDirectory() as h:
            base = {k: v for k, v in os.environ.items() if not (k.endswith(("_API_KEY", "_API_TOKEN")) or k.startswith(("LPC_", "LP_")))}
            base.update(LP_HOME=h)
            base.update(env)
            with mock.patch.dict(os.environ, base, clear=True), mock.patch.object(account, "_api_known", return_value=api):
                c = account.credentials(feature, prefer)
                c.key                   # read now (it is read on first use), while this environment is in place
                return c

    def check_routes(self):
        from lp.lpc import account
        for f in ("chat", "agent", "image", "video", "gpu"):
            self.assertIn(f, account.FEATURES)
        self.assertIn(self._creds({}).route, ("own", "credits", "none"))

    def check_own_direct(self):
        from lp import ownproviders
        s = src(ownproviders.__file__)
        for u in ("https://api.openai.com/v1", "https://api.anthropic.com/v1", "https://openrouter.ai/api/v1"):
            self.assertIn('"base": "%s"' % u, s)
            self.assertIn(u, page())

    def check_own_https(self):
        from lp import ownproviders
        s = src(ownproviders.__file__)
        self.assertIn("only https:// keeps your key private on the way", s)
        self.assertIn("*.ts.net", s)

    def check_credits_gateway(self):
        c = self._creds({"LOGICPACKS_API_KEY": "lpk_test_not_real_000000", "LPC_API_BASE": "https://api.example.test"})  # lp-scan: allow (made-up test value)
        self.assertEqual(c.route, "credits")
        self.assertEqual(c.ai_base, "https://api.example.test/ai/v1")
        e = c.env("lpws")
        self.assertEqual(e["LOGICPACKS_BASE_URL"], "https://api.example.test/ai/v1")
        self.assertEqual(c.headers(), {"Authorization": "Bearer lpk_test_not_real_000000"})

    def check_own_first(self):
        env = {"LOGICPACKS_API_KEY": "lpk_test_not_real_000000", "OPENAI_API_KEY": "sk-test-not-real"}  # lp-scan: allow (made-up test value)
        self.assertEqual(self._creds(env).route, "own")
        self.assertEqual(self._creds(env, prefer="credits").route, "credits")
        self.assertEqual(self._creds(dict(env, LPC_PREFER="credits")).route, "credits")
        self.assertEqual(self._creds(env).env("lpws"), {}, "own route: no LogicPacks key handed to the child")

    def check_api_down_plain(self):
        c = self._creds({"LOGICPACKS_API_KEY": "lpk_test_not_real_000000"}, api=False)  # lp-scan: allow (made-up test value)
        self.assertEqual(c.route, "none")
        self.assertIn("not answering", c.why)
        self.assertIn("keeps working", c.why)
        c2 = self._creds({"LOGICPACKS_API_KEY": "lpk_test_not_real_000000", "OPENAI_API_KEY": "sk-test-not-real"}, api=False)  # lp-scan: allow (made-up test value)
        self.assertEqual(c2.route, "own")

    def check_lp_key(self):
        from lp.lpc import account
        self.assertEqual(account.KEY, "LOGICPACKS_API_KEY")
        s = src(account.__file__)
        self.assertIn("return Vault().get(KEY)", s)

    def check_key_hint(self):
        from lp.lpc import account
        k = "lpk_" + "a1b2c3d4e5" * 4
        h = account._hint(k)
        self.assertNotIn(k, h)
        self.assertLess(len(h), 10)
        c = self._creds({"LOGICPACKS_API_KEY": k})
        self.assertNotIn(k, json.dumps(c.to_dict()))
        self.assertNotIn(k, repr(c))

    def check_keyd_https(self):
        from lp import keyd
        self.assertIsNotNone(keyd.plain_http_refusal("http", "api.example.com", "K"))
        self.assertIsNone(keyd.plain_http_refusal("https", "api.example.com", "K"))
        self.assertIsNone(keyd.plain_http_refusal("http", "127.0.0.1", "K"))
        self.assertTrue(keyd.host_allowed("api.openai.com", ["api.openai.com"]))
        self.assertFalse(keyd.host_allowed("evil.example", ["api.openai.com"]))
        self.assertTrue(keyd.PH_S.fullmatch("lp_sealed_abcdefghijkl"))

    def check_account_cache(self):
        from lp.lpc import account
        self.assertEqual(account.STATE_FILE, "lpc-account.json")
        with tempfile.TemporaryDirectory() as h, mock.patch.dict(os.environ, {"LP_HOME": h}):
            account._save({"handle": "q"})
            p = os.path.join(h, "lpc-account.json")
            self.assertTrue(os.path.isfile(p))
            if not IS_WIN:
                self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
        self.assertIn("no secrets in it", src(account.__file__))

    def check_pair_hashes(self):
        a = src(os.path.join(LPWS, "auth.rs"))
        self.assertIn("Secrets are never stored, only their hashes", a)
        self.assertIn('"hash": sha256hex(token)', a)
        self.assertIn("one-time token's hash into <state>/pair.json", src(os.path.join(LPMAIL, "http.rs")))

    def check_secrets_not_argv(self):
        from lp.lpc import account
        self.assertIn("never print it, log it or put it in argv", src(account.__file__))
        self.assertIn("0o600", src(account.__file__))
        self.assertIn("never on its command line", read("lp", "lpc", "share.py"))

    def check_keyd_loopback(self):
        from lp import keyd
        s = src(keyd.__file__)
        self.assertIn('TServer(("127.0.0.1", pp), ProxyHandler)', s)
        self.assertIn('TServer(("127.0.0.1", rp), RelayHandler)', s)
        v = "real-secret-value-0123456789"
        self.assertNotIn(v.encode(), keyd.scrub(b"echo: " + v.encode(), [(v, "lp_sealed_abcdefghijkl")]))

    # ------------------------------------------------------------ local servers
    def check_pair_link(self):
        from lp.lpc import fast, servers
        self.assertIn("/pair#token=", servers.KINDS["code"].link)
        self.assertIn("/pair#token=", fast.LINK)
        pair = servers.KINDS["code"].pair("lpws", "/tmp/s")
        self.assertEqual(pair[pair.index("--ttl") + 1], "300")
        self.assertEqual(fast.PAIR_TTL, 300)
        a = src(os.path.join(LPWS, "auth.rs"))
        self.assertIn("p.remove(i);", a)      # a pairing is removed when it is used: it works once
        self.assertIn("5 minutes for the coding workspace link", page())

    def check_hub_cookie(self):
        hub = src(os.path.join(LPWS, "hub.rs"))
        self.assertIn('const COOKIE: &str = "lphub";', hub)
        self.assertIn("HttpOnly; SameSite=Strict", hub)
        self.assertIn("HttpOnly; SameSite=Strict", src(os.path.join(LPMAIL, "http.rs")))
        self.assertIn("HttpOnly; SameSite=Lax", src(os.path.join(LPWS, "main.rs")))

    def check_host_check(self):
        hub = src(os.path.join(LPWS, "hub.rs"))
        self.assertIn('[format!("127.0.0.1:{}", port), format!("localhost:{}", port), format!("[::1]:{}", port)]', hub)
        self.assertIn('if !host_ok(req.h("host"), hub.port)', hub)
        mail = src(os.path.join(LPMAIL, "http.rs"))
        self.assertIn('h == format!("127.0.0.1:{port}") || h == format!("localhost:{port}") || h == format!("[::1]:{port}")', mail)
        self.assertIn("if !host_ok(&r, a.port)", mail)
        self.assertIn('Resp::err(421, "wrong host")', src(os.path.join(M70, "main.rs")))

    def check_origin_check(self):
        hub = src(os.path.join(LPWS, "hub.rs"))
        self.assertIn('req.h("x-lp-hub") != "1" || (!origin.is_empty() && origin != format!("http://{}", req.h("host")))', hub)

    def check_spaces_token(self):
        s = read("lp", "lpc", "spaces_api.py")
        self.assertIn("localguard.token_ok(localguard.token_from(self.headers), self.server.token)", s)
        g = read("lp", "lpc", "localguard.py")
        self.assertIn('def token_from(headers, header="X-LPC-Token"):', g)
        self.assertIn("hmac.compare_digest(g, e)", g)

    def check_local_drops_headers(self):
        from lp.lpc import servers
        self.assertIn("--local", servers.KINDS["code"].serve("lpws", "/tmp/x", 1, "/tmp/s"))
        pl = src(os.path.join(LPWS, "people_local.rs"))
        self.assertIn("It drops every X-LP-* header a visitor sent", pl)

    # ------------------------------------------------------------ sharing
    def check_cloudflared_pinned(self):
        from lp.lpc import cloudflared
        self.assertRegex(cloudflared.VERSION, r"^\d{4}\.\d+\.\d+$")
        self.assertGreaterEqual(len(cloudflared.SHA256), 6)
        for h in cloudflared.SHA256.values():
            self.assertRegex(h, r"^[0-9a-f]{64}$")
        self.assertIn("does not match its published sha256", src(cloudflared.__file__))

    def check_share_port(self):
        sh = src(os.path.join(LPWS, "share.rs"))
        self.assertIn('TcpListener::bind(("127.0.0.1", 0))', sh)
        self.assertIn('Resp::err(421, "wrong host")', sh)
        self.assertIn("every x-lp-* and x-forwarded-host header from the visitor is dropped", sh)
        self.assertIn("the owner's own calls are not there: /api/share/*, /api/stop", sh)
        self.assertIn("a sign-in that is the owner's", sh)

    def check_share_invite_fragment(self):
        self.assertIn("#t=..., never sent to Cloudflare", read("lp", "lpc", "share.py"))

    def check_roles(self):
        z = src(os.path.join(LPWS, "zones.rs"))
        self.assertIn('pub const ROLES: [&str; 3] = ["viewer", "developer", "full"];', z)
        self.assertIn("is a viewer until the owner lets them in", z)
        from lp.lpc import share
        self.assertEqual(share.ROLES, ("viewer", "developer", "full"))

    def check_zones(self):
        z = src(os.path.join(LPWS, "zones.rs"))
        self.assertIn('pub const AREAS: [&str; 4] = ["coding", "studio", "gpu", "compute"];', z)
        pl = src(os.path.join(LPWS, "people_local.rs"))
        self.assertIn("gate() runs on every request", pl)
        self.assertIn("before the model is called with own keys or credits", pl)
        self.assertIn("A refused try is counted by area, never what it was", pl)
        for a in ("coding", "studio", "gpu", "compute"):
            self.assertIn("`%s`" % a, page())

    # ------------------------------------------------------------ GPU link file filter (M17), when present
    def _fs(self):
        fs = filesel()
        if fs is None:
            self.skipTest("lp/gpurent/link/filesel.py (GPU link) is not in this tree; set LPC_DOCS_SRC to a tree with it")
        return fs

    def check_gpu_filter(self):
        self.assertIn("GPU-connected", page())
        fs = filesel()
        if fs is not None:
            self.assertTrue(callable(fs.is_secret) and callable(fs.pull_reason) and callable(fs.select))

    def check_gpu_denylist(self):
        fs = self._fs()
        for f in (".env", ".env.local", ".ENV", "prod.env", "cert.pem", "server.key", "id_rsa", "id_ed25519", "id_rsa~", ".env.bak",
                  "a.p12", "b.pfx", ".npmrc", ".pypirc", ".netrc", ".git-credentials", "credentials.json", "service-account.json",
                  "main.tfstate", "db.kdbx", ".ssh/config", ".gnupg/x", ".aws/config", ".kube/config", ".logicpacks/keys.json"):
            self.assertTrue(fs.is_secret(f), "filesel lets %s go" % f)

    def check_gpu_templates(self):
        fs = self._fs()
        for f in (".env.example", ".env.sample", ".env.template", "id_rsa.pub"):
            self.assertIsNone(fs.is_secret(f), f)

    def check_gpu_content_scan(self):
        fs = self._fs()
        self.assertEqual(fs.MAX_FILE_BYTES, 100 * 1024 * 1024)
        self.assertTrue(fs.is_secret("notes.txt", ("key = " + "AKIA" + "ABCDEFGHIJKLMNOP\n").encode()))

    def check_gpu_pull(self):
        fs = self._fs()
        self.assertTrue(fs.pull_reason(".env"))
        self.assertTrue(fs.pull_reason("sub/id_rsa"))
        self.assertIsNone(fs.pull_reason("out/result.png"))


class EndToEnd(unittest.TestCase):
    """The real lpc, offline, in a throwaway home."""

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="lpc-sec-")
        os.makedirs(os.path.join(self.home, ".logicpacks"), exist_ok=True)
        self.env = clean_env(self.home)

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def lpc(self, *args, timeout=60):
        return subprocess.run([sys.executable, "-m", "lp.lpc.main"] + list(args), cwd=self.home, env=self.env,
                              capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)

    def test_a_key_on_the_command_line_is_never_printed(self):
        k = fake_key()
        for args in (("doctor", k), ("doctor", k, "--json"), ("doctor", "--key=" + k, "--json")):
            with self.subTest(args=args[1:] and args[-1][:6]):
                r = self.lpc(*args)
                both = r.stdout + r.stderr
                self.assertNotEqual(r.returncode, 0, "a stray word must be a usage error")
                self.assertNotIn(k, both, "lpc printed the key back")
                self.assertNotIn(k[8:30], both, "lpc printed part of the key back")
                self.assertIn("[hidden]", both)
                if "--json" in args:
                    d = json.loads(r.stdout.strip().splitlines()[-1])
                    self.assertFalse(d["ok"])
                    self.assertEqual(d["exit_code"], r.returncode)

    def test_spaces_api_needs_its_token(self):
        tok = secrets.token_urlsafe(18)
        env = dict(self.env, LPC_SPACES_TOKEN=tok)
        # not --json: lpc's --json answers once the command ends, and serve runs until it is stopped
        p = subprocess.Popen([sys.executable, "-m", "lp.lpc.main", "spaces", "serve", "--port", "0"], cwd=self.home, env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, text=True)
        got = []
        t = threading.Thread(target=lambda: got.append(p.stdout.readline()), daemon=True)
        t.start()
        t.join(60)
        try:
            self.assertTrue(got and got[0], "lpc spaces serve printed no address within 60 s")
            m = re.search(r"http://([0-9.]+):(\d+)/", got[0])
            self.assertTrue(m, got[0])
            self.assertEqual(m.group(1), "127.0.0.1", got[0])
            self.assertNotIn(tok, got[0], "the token was printed")
            port = int(m.group(2))
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

            def get(path, headers=None):
                req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path), headers=headers or {})
                try:
                    with opener.open(req, timeout=10) as r:
                        return r.status
                except urllib.error.HTTPError as e:
                    return e.code

            self.assertEqual(get("/api/spaces"), 401)
            self.assertEqual(get("/api/spaces", {"X-LPC-Token": "wrong-" + tok}), 401)
            self.assertNotEqual(get("/api/spaces", {"X-LPC-Token": tok}), 401)
            # nobody else on the network: the port is not open on another address of this computer
            try:
                other = socket.gethostbyname(socket.gethostname())
            except OSError:
                other = ""
            if other and not other.startswith("127."):
                s = socket.socket()
                s.settimeout(1)
                try:
                    self.assertNotEqual(s.connect_ex((other, port)), 0, "the Spaces API answers on %s" % other)
                finally:
                    s.close()
        finally:
            p.terminate()
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(5)
            p.stdout.close()

    @unittest.skipIf(IS_WIN, "a shell stand-in for cloudflared")
    def test_tunnel_secrets_go_in_the_environment(self):
        from lp.lpc import share
        rec = os.path.join(self.home, "cf-rec")
        fake = os.path.join(self.home, "cloudflared")
        with open(fake, "w") as f:
            f.write("#!/bin/sh\n"
                    "printf '%%s\\n' \"$@\" > '%s.args'\n"
                    "[ -n \"$TUNNEL_TOKEN\" ] && echo token >> '%s.env'\n"
                    "[ -n \"$TUNNEL_HTTP_HOST_HEADER\" ] && echo host >> '%s.env'\n"
                    "echo 'https://abc-def.trycloudflare.com'\n"
                    "echo 'Registered tunnel connection'\n"
                    "exec sleep 30\n" % (rec, rec, rec))
        os.chmod(fake, 0o755)
        token = "tunnel-token-" + secrets.token_hex(16)
        host = "h" + secrets.token_hex(12) + ".lpshare.internal"
        with mock.patch.dict(os.environ, {"LP_HOME": os.path.join(self.home, ".logicpacks")}):
            os.makedirs(os.path.join(self.home, ".logicpacks", "share"), exist_ok=True)
            p, _url = share.start_cloudflared(fake, 5, host, token=token, wait=20)
        try:
            for _ in range(40):
                if os.path.exists(rec + ".args"):
                    break
                time.sleep(0.1)
            with open(rec + ".args") as f:
                args = f.read()
            with open(rec + ".env") as f:
                envs = f.read().split()
            self.assertNotIn(token, args)
            self.assertNotIn(host, args)
            self.assertIn("token", envs)
            self.assertIn("host", envs)
        finally:
            p.kill()
            p.wait(5)


if __name__ == "__main__":
    unittest.main()
