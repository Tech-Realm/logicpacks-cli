"""The real lpd (deployd/lpdeploy.py + deployd/mtunnel.py, the LogicPacks API for lpc share links) on a throwaway database,
for tests/lpc_e2e/test_e2e_share_named.py. Run as its own process:

  python lpd_share_harness.py DEPLOYD_DIR OUT_JSON

Environment (set by the test): LPD_SHARE_CF_API = the test's fake Cloudflare, LPD_SHARE_CF_TOKEN = the fake's token.
Makes one QA account (id 96, handle lpqa_share_e2e) and a CLI token for it, serves lpd's own API class on 127.0.0.1:<free port>
and writes {"port", "token", "uid"} to OUT_JSON (mode 0600). Nothing here talks to the internet; the database lives in a temp dir
that this process removes when it ends.

The one thing added in front of lpd: GET /v1/health -> {"ok": true}. In production api.logicpacks.io answers that route (the
registry front); lpd alone does not, and lpc probes it before it uses credits (lp/lpc/api.py).
Exit 3 with "SKIP: ..." on stderr when lpd cannot run on this OS (it is a Linux server; the test then skips).
"""
import json
import os
import shutil
import sys
import tempfile
import threading


def main(deployd, out):
    data = tempfile.mkdtemp(prefix="lpc-e2e-lpd-")
    os.environ.update(LPD_DATA=data, LPD_APP_DOMAIN="example.test", LPD_SHARE_DOMAIN="example.test")
    os.environ.pop("LPM_NEW_SIGNUP_HOLD_FROM", None)
    sys.path.insert(0, deployd)
    try:
        import lpdeploy as L
        L.init_db()
        import mtunnel
    except Exception as e:
        if not (isinstance(e, ImportError) or sys.platform.startswith("win")):
            raise
        sys.stderr.write("SKIP: lpd does not run on this OS (%s: %s)\n" % (type(e).__name__, e))
        shutil.rmtree(data, ignore_errors=True)
        return 3
    L.log = lambda *a: None                      # lpd's log goes to its journal; nothing of it is needed here
    import http.server
    with L.DB_LOCK, L.db() as c:
        try:
            c.execute("alter table users add column registry_handle text")
        except Exception:
            pass
        c.execute("insert into users(id, handle, email, plan, created, registry_handle) values(96, 'lpqa_share_e2e', "
                  "'lpqa_share_e2e@qa.test', 'student', 1, 'lpqa_share_e2e')")
        tok = L.new_token(c, 96, label="cli")
        c.commit()
    mtunnel.L or mtunnel.bind(L)

    class Front(L.API):
        def do_GET(self):
            if self.path.split("?")[0] == "/v1/health":
                b = b'{"ok": true, "service": "lpd (test)"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)
                return
            return L.API.do_GET(self)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Front)
    srv.daemon_threads = True
    tmp = out + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"port": srv.server_address[1], "token": tok, "uid": 96}, f)
    os.replace(tmp, out)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        sys.stdin.read()                         # the test closes our stdin (or kills us) to end
    except (KeyboardInterrupt, OSError):
        pass
    srv.shutdown()
    shutil.rmtree(data, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2]))
