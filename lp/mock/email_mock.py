"""Email mock (Resend, SendGrid): messages are stored, never sent; read them at /_lp/mail on the mock."""
import json
import re
import time

from .store import new_id

NS = "email"


class EmailMock:
    ns = NS
    hosts = ("api.resend.com", "api.sendgrid.com")

    def __init__(self, server):
        self.s = server
        self.st = server.store

    def auth(self, headers):
        h = headers.get("Authorization") or ""
        if "lpmock" in h:
            return None
        return 401, {"message": "The LogicPacks local email mock only accepts mock keys (re_lpmock_... / SG.lpmock...).", "name": "validation_error"}

    def handle(self, method, path, query, body, headers):
        p = path.split("?")[0].rstrip("/")
        host = (headers.get("X-LogicPacks-Mock-Host") or "").lower()
        try:
            d = json.loads(body) if body else {}
        except ValueError:
            return 400, {"message": "invalid JSON"}, p
        if p in ("/emails", "/emails/batch") and method == "POST":
            items = d if isinstance(d, list) else [d]
            ids = [self._store("resend", m.get("from"), m.get("to"), m.get("subject"), m.get("text"), m.get("html")) for m in items]
            return 200, ({"data": [{"id": i} for i in ids]} if p.endswith("batch") else {"id": ids[0]}), p
        if p.startswith("/emails/") and method == "GET":
            m = self.st.get(NS, "emails", p.split("/")[2])
            return (200, m, "/emails/{id}") if m else (404, {"message": "Email not found", "name": "not_found"}, "/emails/{id}")
        if p == "/v3/mail/send" and method == "POST" or (host == "api.sendgrid.com" and p.endswith("/mail/send")):
            to = [t.get("email") for pz in d.get("personalizations") or [] for t in pz.get("to") or []]
            text = next((c.get("value") for c in d.get("content") or [] if c.get("type") == "text/plain"), None)
            html = next((c.get("value") for c in d.get("content") or [] if c.get("type") == "text/html"), None)
            self._store("sendgrid", (d.get("from") or {}).get("email"), to, d.get("subject"), text, html)
            return 202, b"", p
        return 404, {"message": "The LogicPacks email mock supports POST /emails (Resend) and POST /v3/mail/send (SendGrid)."}, p

    def _store(self, via, frm, to, subject, text, html):
        eid = new_id("", 8) + "-" + new_id("", 4) + "-lpmock"
        self.st.put(NS, "emails", {"id": eid, "object": "email", "via": via, "from": frm, "to": to if isinstance(to, list) else [to],
                                   "subject": subject, "text": text, "html": html, "created_at": int(time.time()), "last_event": "delivered"})
        return eid

    def outbox_html(self):
        rows = self.st.list(NS, "emails")
        esc = lambda s: re.sub(r"[<>&\"]", lambda m: {"<": "&lt;", ">": "&gt;", "&": "&amp;", '"': "&quot;"}[m.group(0)], str(s or ""))
        items = "".join("<li><b>%s</b> to %s <small>(%s, %s)</small><pre>%s</pre></li>" % (
            esc(m.get("subject")), esc(", ".join(map(str, m.get("to") or []))), esc(m.get("via")),
            time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(m.get("created_at") or 0)), esc((m.get("text") or m.get("html") or "")[:4000]))
            for m in rows)
        return ("<!doctype html><meta charset=utf-8><title>LogicPacks mock outbox</title><h1>Mock outbox</h1>"
                "<p>Emails your app sent through the LogicPacks mock (nothing left this machine).</p><ul>%s</ul>" % (items or "<li>empty</li>"))

    def seed(self, data):
        return 0

    def tick(self):
        return 0
