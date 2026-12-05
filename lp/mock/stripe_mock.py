"""Stateful Stripe mock: customers, products, prices, payment_intents (state machine), charges, refunds, checkout sessions,
subscriptions, invoices, events and webhook endpoints. Responses are Stripe-shaped; state lives in the mock's sqlite."""
import base64
import re
import time
import urllib.parse

from .store import new_id

NS = "stripe"
KIND_PREFIX = {"customers": "cus_", "products": "prod_", "prices": "price_", "payment_intents": "pi_", "charges": "ch_",
               "refunds": "re_", "checkout_sessions": "cs_test_", "subscriptions": "sub_", "invoices": "in_",
               "webhook_endpoints": "we_", "payment_methods": "pm_"}
DECLINE = {"pm_card_chargeDeclined", "pm_card_visa_chargeDeclined", "pm_card_chargeDeclinedInsufficientFunds"}
UPDATABLE_AFTER = {"metadata", "description", "receipt_email", "shipping", "statement_descriptor", "statement_descriptor_suffix"}
ID_RX = re.compile(r"/(?:cus|prod|price|pi|ch|re|cs_test|sub|in|we|pm|evt)_[A-Za-z0-9_]+")


def decode_form(body, query=""):
    """Stripe's form encoding (a[b]=1, items[0][price]=x, expand[]=y) -> nested dict/list."""
    out = {}
    pairs = urllib.parse.parse_qsl(query or "", keep_blank_values=True) + \
        urllib.parse.parse_qsl((body or b"").decode("utf-8", "replace"), keep_blank_values=True)
    for k, v in pairs:
        keys = re.findall(r"[^\[\]]+|\[\]", k)
        if not keys:
            continue
        cur = out
        for i, part in enumerate(keys):
            last = i == len(keys) - 1
            nxt = None if last else keys[i + 1]
            if part == "[]":
                if isinstance(cur, list):
                    cur.append(v if last else {})
                    cur = cur[-1]
                continue
            container = [] if nxt == "[]" else ({} if not last else None)
            if isinstance(cur, list):
                idx = int(part) if part.isdigit() else len(cur)
                while len(cur) <= idx:
                    cur.append({})
                if last:
                    cur[idx] = v
                else:
                    if not isinstance(cur[idx], (dict, list)):
                        cur[idx] = container
                    cur = cur[idx]
            else:
                if last:
                    cur[part] = v
                else:
                    if part not in cur or not isinstance(cur[part], (dict, list)):
                        cur[part] = [] if (nxt == "[]" or (nxt or "").isdigit()) else {}
                    cur = cur[part]
    return out


def _int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _err(status, msg, etype="invalid_request_error", param=None, **extra):
    """Stripe-shaped error; extra fields (code="resource_missing", ...) go into the error object."""
    e = {"type": etype, "message": msg}
    if param:
        e["param"] = param
    e.update(extra)
    return status, {"error": e}


class StripeMock:
    ns = NS
    hosts = ("api.stripe.com",)

    def __init__(self, server):
        self.s = server
        self.st = server.store

    # ---------------------------------------------------------------- auth
    def auth(self, headers):
        h = headers.get("Authorization") or ""
        key = ""
        if h.lower().startswith("bearer "):
            key = h[7:].strip()
        elif h.lower().startswith("basic "):
            try:
                key = base64.b64decode(h[6:].strip()).decode().split(":")[0]
            except Exception:
                key = ""
        if re.match(r"^(sk|rk)_test_lpmock_[A-Za-z0-9]+$", key):
            return None
        if not key:
            return _err(401, "You did not provide an API key. The LogicPacks Stripe mock takes the mock key from "
                             ".logicpacks/.env.lp (sk_test_lpmock_...).")
        return _err(401, "Invalid API Key provided. This is the LogicPacks local Stripe mock: it only accepts mock keys "
                         "(sk_test_lpmock_...) and never real ones.")

    # ---------------------------------------------------------------- helpers
    def obj(self, kind, oid):
        return self.st.get(NS, kind, oid)

    def save(self, kind, o):
        return self.st.put(NS, kind, o)

    def new(self, kind, obj_name, fields):
        o = {"id": new_id(KIND_PREFIX[kind]), "object": obj_name, "created": int(time.time()), "livemode": False, "metadata": {}}
        o.update(fields)
        return self.save(kind, o)

    def lst(self, kind, url, q, filt=()):
        where = {k: q[k] for k in filt if q.get(k)}
        items = self.st.list(NS, kind, where)
        if q.get("status"):
            items = [o for o in items if o.get("status") == q["status"]]
        if q.get("starting_after"):
            ids = [o["id"] for o in items]
            if q["starting_after"] in ids:
                items = items[ids.index(q["starting_after"]) + 1:]
        lim = max(1, min(100, _int(q.get("limit"), 10)))
        return 200, {"object": "list", "url": url, "has_more": len(items) > lim, "data": items[:lim]}

    def emit(self, etype, o):
        self.s.emit(NS, etype, o)

    # ---------------------------------------------------------------- routes
    def handle(self, method, path, query, body, headers):
        p = path.split("?")[0].rstrip("/")
        q = decode_form(body if method in ("POST", "DELETE") else b"", query)
        tpl = ID_RX.sub("/{id}", p)
        parts = p.strip("/").split("/")
        if parts[:1] != ["v1"]:
            return _err(404, "Unrecognized request URL (%s: %s)." % (method, p)) + (tpl,)
        res = parts[1] if len(parts) > 1 else ""
        oid = parts[2] if len(parts) > 2 else None
        action = parts[3] if len(parts) > 3 else None
        if res == "checkout" and oid == "sessions":
            res, oid, action = "checkout_sessions", parts[3] if len(parts) > 3 else None, parts[4] if len(parts) > 4 else None
        fn = getattr(self, "r_" + res, None)
        if fn is None and res in ("customers", "products", "prices", "invoices", "webhook_endpoints", "payment_methods"):
            fn = self.r_generic
        if fn is None:
            return _err(404, "Unrecognized request URL (%s: %s). The LogicPacks Stripe mock supports customers, products, "
                             "prices, payment_intents, charges, refunds, checkout/sessions, subscriptions, invoices, events, "
                             "webhook_endpoints." % (method, p)) + (tpl,)
        code, out = fn(method, res, oid, action, q, p)
        return code, out, tpl

    def r_generic(self, method, res, oid, action, q, url):
        names = {"customers": "customer", "products": "product", "prices": "price", "invoices": "invoice",
                 "webhook_endpoints": "webhook_endpoint", "payment_methods": "payment_method"}
        if not oid:
            if method == "GET":
                return self.lst(res, url, q, ("customer", "email", "product", "subscription"))
            if method == "POST":
                f = dict(q)
                if res == "prices":
                    f.update(unit_amount=_int(q.get("unit_amount")), active=True, type="recurring" if q.get("recurring") else "one_time")
                if res == "products":
                    f.setdefault("active", True)
                if res == "webhook_endpoints":
                    f.update(secret=self.s.webhook_secret, status="enabled", enabled_events=q.get("enabled_events") or ["*"])
                return 200, self.new(res, names[res], f)
            return _err(405, "method not allowed")
        o = self.obj(res, oid)
        if not o:
            return _err(404, "No such %s: '%s'" % (names[res], oid), code="resource_missing", param="id")
        if method == "GET":
            return 200, o
        if method == "DELETE":
            self.st.delete(NS, res, oid)
            return 200, {"id": oid, "object": names[res], "deleted": True}
        if method == "POST":
            md = q.pop("metadata", None)
            o.update(q)
            if md is not None:
                o["metadata"] = dict(o.get("metadata") or {}, **md)
            return 200, self.save(res, o)
        return _err(405, "method not allowed")

    # ---- payment intents: requires_payment_method -> requires_confirmation -> (requires_capture) -> succeeded | canceled
    def r_payment_intents(self, method, res, oid, action, q, url):
        if not oid:
            if method == "GET":
                return self.lst(res, url, q, ("customer",))
            if method != "POST":
                return _err(405, "method not allowed")
            amount = _int(q.get("amount"), -1)
            if amount < 1 or not q.get("currency"):
                return _err(400, "Missing required param: %s." % ("amount" if amount < 1 else "currency"),
                            param="amount" if amount < 1 else "currency")
            pm = q.get("payment_method")
            pi = self.new(res, "payment_intent", {
                "amount": amount, "currency": q["currency"].lower(), "customer": q.get("customer"), "description": q.get("description"),
                "metadata": q.get("metadata") or {}, "payment_method": pm, "capture_method": q.get("capture_method") or "automatic",
                "status": "requires_confirmation" if pm else "requires_payment_method", "amount_received": 0, "latest_charge": None,
                "client_secret": None, "last_payment_error": None})
            pi["client_secret"] = "%s_secret_lpmock" % pi["id"]
            self.save(res, pi)
            self.emit("payment_intent.created", pi)
            if str(q.get("confirm")).lower() == "true":
                return self._confirm(pi, pm)
            return 200, pi
        pi = self.obj(res, oid)
        if not pi:
            return _err(404, "No such payment_intent: '%s'" % oid, code="resource_missing", param="intent")
        if method == "GET" and not action:
            return 200, pi
        if method != "POST":
            return _err(405, "method not allowed")
        if not action:
            if pi["status"] in ("succeeded", "canceled"):
                # like Stripe: metadata, description, receipt_email, shipping... still change on a finished intent
                locked = [k for k in q if k not in UPDATABLE_AFTER and k != "expand"]
                if locked:
                    return _err(400, "This PaymentIntent's %s could not be updated because it has a status of %s."
                                % (locked[0], pi["status"]), code="payment_intent_unexpected_state", param=locked[0])
            for k in ("amount", "currency", "customer", "description", "payment_method", "receipt_email", "shipping",
                      "statement_descriptor", "statement_descriptor_suffix"):
                if k in q:
                    pi[k] = _int(q[k]) if k == "amount" else q[k]
            if "metadata" in q:
                pi["metadata"] = dict(pi.get("metadata") or {}, **q["metadata"])
            if pi.get("payment_method") and pi["status"] == "requires_payment_method":
                pi["status"] = "requires_confirmation"
            return 200, self.save(res, pi)
        if action == "confirm":
            return self._confirm(pi, q.get("payment_method") or pi.get("payment_method"))
        if action == "capture":
            if pi["status"] != "requires_capture":
                return _err(400, "This PaymentIntent could not be captured because it has a status of %s." % pi["status"],
                            code="payment_intent_unexpected_state")
            return 200, self._succeed(pi, _int(q.get("amount_to_capture"), pi["amount"]))
        if action == "cancel":
            if pi["status"] in ("succeeded", "canceled"):
                return _err(400, "You cannot cancel this PaymentIntent because it has a status of %s." % pi["status"],
                            code="payment_intent_unexpected_state")
            pi.update(status="canceled", canceled_at=int(time.time()), cancellation_reason=q.get("cancellation_reason") or "requested_by_customer")
            self.save(res, pi)
            self.emit("payment_intent.canceled", pi)
            return 200, pi
        return _err(404, "Unrecognized request URL (POST: %s)." % url)

    def _confirm(self, pi, pm):
        if pi["status"] not in ("requires_payment_method", "requires_confirmation"):
            return _err(400, "This PaymentIntent's status is %s; it cannot be confirmed." % pi["status"], code="payment_intent_unexpected_state")
        if not pm:
            return _err(400, "You cannot confirm this PaymentIntent because it's missing a payment method. In the mock use "
                             "payment_method=pm_card_visa.", code="payment_intent_unexpected_state")
        pi["payment_method"] = pm
        if pm in DECLINE:
            pi.update(status="requires_payment_method", last_payment_error={"code": "card_declined", "decline_code": "generic_decline",
                                                                             "message": "Your card was declined.", "type": "card_error"})
            self.save("payment_intents", pi)
            self.emit("payment_intent.payment_failed", pi)
            return 402, {"error": dict(pi["last_payment_error"], payment_intent=pi)}
        if pi.get("capture_method") == "manual":
            pi["status"] = "requires_capture"
            self.save("payment_intents", pi)
            self.emit("payment_intent.amount_capturable_updated", pi)
            return 200, pi
        return 200, self._succeed(pi, pi["amount"])

    def _succeed(self, pi, amount):
        ch = self.new("charges", "charge", {"amount": amount, "amount_captured": amount, "amount_refunded": 0, "currency": pi["currency"],
                                            "customer": pi.get("customer"), "payment_intent": pi["id"], "payment_method": pi.get("payment_method"),
                                            "paid": True, "captured": True, "refunded": False, "status": "succeeded",
                                            "metadata": pi.get("metadata") or {}})
        pi.update(status="succeeded", amount_received=amount, latest_charge=ch["id"], last_payment_error=None)
        self.save("payment_intents", pi)
        self.emit("charge.succeeded", ch)
        self.emit("payment_intent.succeeded", pi)
        return pi

    def _demo_charge(self, pi):
        amount = _int(pi.get("amount_received")) or _int(pi.get("amount"))
        ch = self.new("charges", "charge", {"amount": amount, "amount_captured": amount, "amount_refunded": 0,
                                            "currency": pi.get("currency") or "usd", "customer": pi.get("customer"),
                                            "payment_intent": pi["id"], "payment_method": pi.get("payment_method"), "paid": True,
                                            "captured": True, "refunded": False, "status": "succeeded",
                                            "metadata": pi.get("metadata") or {}})
        pi.update(latest_charge=ch["id"], amount_received=amount)
        self.save("payment_intents", pi)
        return ch

    def r_charges(self, method, res, oid, action, q, url):
        if not oid:
            if method == "GET":
                return self.lst(res, url, q, ("customer", "payment_intent"))
            if method == "POST":   # legacy direct charge
                amount = _int(q.get("amount"), -1)
                if amount < 1:
                    return _err(400, "Missing required param: amount.", param="amount")
                ch = self.new(res, "charge", {"amount": amount, "amount_captured": amount, "amount_refunded": 0,
                                              "currency": (q.get("currency") or "usd").lower(), "customer": q.get("customer"),
                                              "paid": True, "captured": True, "refunded": False, "status": "succeeded"})
                self.emit("charge.succeeded", ch)
                return 200, ch
        ch = self.obj(res, oid)
        if not ch:
            return _err(404, "No such charge: '%s'" % oid, code="resource_missing", param="id")
        if method == "POST" and action in ("refund", "refunds"):
            return self._refund(ch, q)
        if action == "refunds" and method == "GET":
            return self.lst("refunds", url, {"charge": oid})
        return 200, ch

    # ---- refunds: pending -> succeeded (on `lp mock tick` or when retrieved); charge.refunded fires at creation
    def r_refunds(self, method, res, oid, action, q, url):
        if not oid:
            if method == "GET":
                return self.lst(res, url, q, ("charge", "payment_intent"))
            if method != "POST":
                return _err(405, "method not allowed")
            ch = None
            if q.get("charge"):
                ch = self.obj("charges", q["charge"])
            elif q.get("payment_intent"):
                pi = self.obj("payment_intents", q["payment_intent"])
                if not pi:
                    return _err(404, "No such payment_intent: '%s'" % q["payment_intent"], code="resource_missing", param="payment_intent")
                ch = self.obj("charges", pi.get("latest_charge") or "")
                if not ch and pi.get("status") == "succeeded":
                    ch = self._demo_charge(pi)   # seeded demo data: a succeeded intent always has its charge
                if not ch:
                    return _err(400, "This PaymentIntent does not have a successful charge to refund.", code="charge_not_refundable")
            else:
                return _err(400, "One of the following params should be provided for this request: payment_intent or charge.")
            if not ch:
                return _err(404, "No such charge: '%s'" % q.get("charge"), code="resource_missing", param="charge")
            return self._refund(ch, q)
        r = self.obj(res, oid)
        if not r:
            return _err(404, "No such refund: '%s'" % oid, code="resource_missing", param="id")
        if method == "GET" and r["status"] == "pending":
            r = self._settle_refund(r)
        if method == "POST" and action == "cancel":
            if r["status"] != "pending":
                return _err(400, "Refund %s cannot be canceled because it has a status of %s." % (oid, r["status"]))
            r["status"] = "canceled"
            self.save(res, r)
        return 200, r

    def _refund(self, ch, q):
        left = ch["amount"] - (ch.get("amount_refunded") or 0)
        amount = _int(q.get("amount"), left)
        if left <= 0:
            return _err(400, "Charge %s has already been refunded." % ch["id"], code="charge_already_refunded")
        if amount > left or amount < 1:
            return _err(400, "Refund amount (%d) is greater than unrefunded amount on charge (%d)" % (amount, left), param="amount")
        r = self.new("refunds", "refund", {"amount": amount, "charge": ch["id"], "payment_intent": ch.get("payment_intent"),
                                           "currency": ch["currency"], "reason": q.get("reason"), "status": "pending",
                                           "metadata": q.get("metadata") or {}})
        ch["amount_refunded"] = (ch.get("amount_refunded") or 0) + amount
        ch["refunded"] = ch["amount_refunded"] >= ch["amount"]
        self.save("charges", ch)
        self.emit("refund.created", r)
        self.emit("charge.refunded", ch)
        return 200, r

    def _settle_refund(self, r):
        r["status"] = "succeeded"
        self.save("refunds", r)
        self.emit("refund.updated", r)
        return r

    # ---- checkout sessions (a local page completes them: /_lp/checkout/<id>)
    def r_checkout_sessions(self, method, res, oid, action, q, url):
        if not oid:
            if method == "GET":
                return self.lst(res, url, q, ("customer", "payment_intent"))
            if method != "POST":
                return _err(405, "method not allowed")
            items = q.get("line_items") or []
            total = 0
            for it in items if isinstance(items, list) else []:
                pr = self.obj("prices", (it or {}).get("price") or "") or {}
                pd = (it or {}).get("price_data") or {}
                total += _int(pr.get("unit_amount") or pd.get("unit_amount")) * _int((it or {}).get("quantity"), 1)
            cs = self.new(res, "checkout.session", {"mode": q.get("mode") or "payment", "status": "open", "payment_status": "unpaid",
                                                    "amount_total": total, "currency": (q.get("currency") or "usd"),
                                                    "customer": q.get("customer"), "customer_email": q.get("customer_email"),
                                                    "success_url": q.get("success_url"), "cancel_url": q.get("cancel_url"),
                                                    "client_reference_id": q.get("client_reference_id"), "metadata": q.get("metadata") or {},
                                                    "line_items_count": len(items) if isinstance(items, list) else 0, "payment_intent": None})
            cs["url"] = "%s/_lp/checkout/%s" % (self.s.base_url, cs["id"])
            return 200, self.save(res, cs)
        cs = self.obj(res, oid)
        if not cs:
            return _err(404, "No such checkout.session: '%s'" % oid, code="resource_missing", param="session")
        if method == "POST" and action == "expire":
            cs["status"] = "expired"
            self.save(res, cs)
            self.emit("checkout.session.expired", cs)
        return 200, cs

    def complete_checkout(self, oid):
        cs = self.obj("checkout_sessions", oid)
        if not cs or cs["status"] != "open":
            return cs
        pi = self.new("payment_intents", "payment_intent", {"amount": cs["amount_total"] or 100, "currency": cs["currency"],
                                                             "customer": cs.get("customer"), "status": "requires_confirmation",
                                                             "payment_method": "pm_card_visa", "capture_method": "automatic",
                                                             "metadata": cs.get("metadata") or {}})
        self._succeed(pi, pi["amount"])
        cs.update(status="complete", payment_status="paid", payment_intent=pi["id"])
        self.save("checkout_sessions", cs)
        self.emit("checkout.session.completed", cs)
        return cs

    # ---- subscriptions (active at once; an invoice per period; `tick` renews)
    def r_subscriptions(self, method, res, oid, action, q, url):
        if not oid:
            if method == "GET":
                return self.lst(res, url, q, ("customer",))
            if method != "POST":
                return _err(405, "method not allowed")
            if not q.get("customer"):
                return _err(400, "Missing required param: customer.", param="customer")
            now = int(time.time())
            items = [{"price": (it or {}).get("price"), "quantity": _int((it or {}).get("quantity"), 1)} for it in (q.get("items") or [])]
            sub = self.new(res, "subscription", {"customer": q["customer"], "status": "trialing" if q.get("trial_period_days") else "active",
                                                 "items": {"object": "list", "data": items}, "current_period_start": now,
                                                 "current_period_end": now + 30 * 86400, "cancel_at_period_end": False,
                                                 "metadata": q.get("metadata") or {}})
            self._invoice(sub)
            self.emit("customer.subscription.created", sub)
            return 200, sub
        sub = self.obj(res, oid)
        if not sub:
            return _err(404, "No such subscription: '%s'" % oid, code="resource_missing", param="id")
        if method == "DELETE" or (method == "POST" and action == "cancel"):
            sub.update(status="canceled", canceled_at=int(time.time()))
            self.save(res, sub)
            self.emit("customer.subscription.deleted", sub)
            return 200, sub
        if method == "POST":
            if "cancel_at_period_end" in q:
                sub["cancel_at_period_end"] = str(q["cancel_at_period_end"]).lower() == "true"
            if "metadata" in q:
                sub["metadata"] = dict(sub.get("metadata") or {}, **q["metadata"])
            self.save(res, sub)
            self.emit("customer.subscription.updated", sub)
        return 200, sub

    def _invoice(self, sub):
        amt = 0
        for it in sub["items"]["data"]:
            pr = self.obj("prices", it.get("price") or "") or {}
            amt += _int(pr.get("unit_amount")) * it.get("quantity", 1)
        inv = self.new("invoices", "invoice", {"customer": sub["customer"], "subscription": sub["id"], "amount_due": amt,
                                               "amount_paid": amt, "status": "paid", "paid": True,
                                               "period_start": sub["current_period_start"], "period_end": sub["current_period_end"]})
        self.emit("invoice.paid", inv)
        return inv

    def r_events(self, method, res, oid, action, q, url):
        if oid:
            e = self.st.event(oid)
            return (200, e) if e else _err(404, "No such event: '%s'" % oid, code="resource_missing")
        evs = [dict((k, v) for k, v in e.items() if k != "_deliveries") for e in self.st.events(NS, 100)]
        if q.get("type"):
            evs = [e for e in evs if e["type"] == q["type"]]
        lim = max(1, min(100, _int(q.get("limit"), 10)))
        return 200, {"object": "list", "url": url, "has_more": len(evs) > lim, "data": evs[:lim]}

    # ---------------------------------------------------------------- seed / tick
    def seed(self, data):
        n = 0
        names = {"customers": "customer", "products": "product", "prices": "price", "payment_intents": "payment_intent",
                 "charges": "charge", "refunds": "refund", "subscriptions": "subscription", "invoices": "invoice",
                 "checkout_sessions": "checkout.session"}
        for kind, rows in (data or {}).items():
            if kind not in names or not isinstance(rows, list):
                continue
            for r in rows:
                if isinstance(r, dict) and r.get("id"):
                    o = {"object": names[kind], "created": int(time.time()), "livemode": False, "metadata": {}}
                    o.update(r)
                    self.save(kind, o)
                    n += 1
        return n

    def tick(self):
        done = 0
        for r in self.st.list(NS, "refunds", {"status": "pending"}):
            self._settle_refund(r)
            done += 1
        now = int(time.time())
        for sub in self.st.list(NS, "subscriptions", {"status": "active"}):
            if sub["current_period_end"] <= now:
                sub["current_period_start"], sub["current_period_end"] = now, now + 30 * 86400
                self.save("subscriptions", sub)
                self._invoice(sub)
                done += 1
        return done
