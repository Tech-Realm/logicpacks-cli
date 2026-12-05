"""Overlay engine: normalisation, bypass attempts (incl. a small fuzz), rule semantics, quotas, catalogs, where-parsing."""
import os
import random
import sys
import unittest
import urllib.parse

import tempfile  # noqa: E402
os.environ["LP_HOME"] = os.environ.get("LP_HOME") or tempfile.mkdtemp(prefix="lp-ove-")   # never the real ~/.logicpacks
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lp.overlay import catalog, engine  # noqa: E402

STRIPE = catalog.load("stripe")
OPENAI = catalog.load("openai")


def rule(name, effect, who="*", **kw):
    r = {"id": "r_" + name, "name": name, "effect": effect, "who": who}
    r.update(kw)
    return r


def ev(pol, method, target, body=b"", headers=None, who="@dev", cat=STRIPE, usage=None, now=1000):
    hs = list(headers or [])
    if body and not any(k.lower() == "content-type" for k, _ in hs):
        hs.append(("Content-Type", "application/x-www-form-urlencoded"))
    return engine.evaluate(pol, cat, who, engine.Req(method, target, hs, body, "api.stripe.com"), now, usage)


class Catalogs(unittest.TestCase):
    def test_stripe_refunds_group_has_legacy_endpoints(self):
        ops = {(o["method"], o["path"]) for o in catalog.ops(STRIPE, "refunds")}
        for want in (("POST", "/v1/refunds"), ("POST", "/v1/charges/{charge}/refund"), ("POST", "/v1/charges/{charge}/refunds")):
            self.assertIn(want, ops)
        src = STRIPE["source"]
        self.assertEqual(len(src["commit"]), 40)
        self.assertEqual(len(src["sha256"]), 64)
        self.assertRegex(src["date"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertEqual(src["license"], "MIT")

    def test_openai_chat(self):
        o = catalog.match(OPENAI, "POST", ["v1", "chat", "completions"])
        self.assertEqual(o["path"], "/v1/chat/completions")
        self.assertIn("chat", o["groups"])
        self.assertEqual(OPENAI["source"]["license"], "MIT")

    def test_literal_beats_param(self):
        o = catalog.match(STRIPE, "GET", ["v1", "customers", "search"])
        self.assertEqual(o["path"], "/v1/customers/search")
        o = catalog.match(STRIPE, "DELETE", ["v1", "customers", "cus_123"])
        self.assertEqual(o["path"], "/v1/customers/{customer}")
        self.assertIn("destructive", o["tags"])

    def test_yaml_paths_extractor(self):
        y = ("openapi: 3.1.0\nservers:\n  - url: https://x.test/api\npaths:\n  /a/{id}:\n    get:\n      operationId: getA\n"
             "      tags:\n        - Things\n    delete:\n      operationId: delA\ncomponents:\n  x: 1\n")
        d = catalog.yaml_paths(y)
        self.assertEqual(d["servers"][0]["url"], "https://x.test/api")
        self.assertEqual(d["paths"]["/a/{id}"]["get"], {"operationId": "getA", "tags": ["Things"]})
        c = catalog.build_from_openapi(d, "xapi")
        self.assertEqual({(o["method"], o["path"]) for o in c["operations"]}, {("GET", "/api/a/{id}"), ("DELETE", "/api/a/{id}")})
        self.assertEqual(c["hosts"], ["x.test"])


class Normalise(unittest.TestCase):
    BYPASS = ["/v1/customers/cus_1", "/v1//customers/cus_1", "/V1/Customers/cus_1", "/v1/customers/cus_1/",
              "/v1%2Fcustomers%2Fcus_1", "/%2Fv1%2Fcustomers%2Fcus_1", "/v1/customers/cus_1;x=y", "/v1;a/customers;b/cus_1",
              "/v1/x/../customers/cus_1", "/v1/./customers/./cus_1", "/v1/customers/cus_1#frag", "/v1\\customers\\cus_1",
              "/v1/%63ustomers/cus_1", "//v1///customers//cus_1//"]

    def test_bypass_variants_all_denied(self):
        pol = {"rules": [rule("no-destructive", "deny", tags=["destructive"])]}
        for t in self.BYPASS:
            d = ev(pol, "DELETE", t)
            self.assertEqual((d["decision"], d["rule"]), ("deny", "no-destructive"), t)
            self.assertEqual(d["path_tpl"], "/v1/customers/{customer}", t)

    def test_refused_requests(self):
        pol = {"rules": []}
        for t, why in (("/v1/customers/%252Fx", "double-encoding"), ("/v1/../../etc", "bad-path"), ("/v1/a%00b", "bad-path")):
            d = ev(pol, "GET", t)
            self.assertEqual((d["decision"], d["status"], d["rule"]), ("refused", 400, why), t)
        for h in ("X-HTTP-Method-Override", "x-method-override", "X-HTTP-Method"):
            d = ev(pol, "POST", "/v1/customers/cus_1", headers=[(h, "DELETE")])
            self.assertEqual((d["status"], d["rule"]), (400, "no-method-override"), h)
        d = ev(pol, "POST", "/v1/customers/cus_1", body=b"_method=DELETE")
        self.assertEqual(d["rule"], "no-method-override")

    def test_canonical_is_forwarded(self):
        d = ev({"rules": []}, "GET", "/v1//charges/;x/?limit=3")
        self.assertEqual(d["canonical"], "/v1/charges?limit=3")

    def test_fuzz_encodings_of_refunds(self):
        """Random mixes of case, encoding, slashes and dot segments of POST /v1/refunds: never allowed past a deny."""
        rnd = random.Random(7)
        pol = {"rules": [rule("block-refunds", "deny", groups=["refunds"])]}
        for _ in range(400):
            segs = ["v1", rnd.choice(["refunds", "charges/ch_1/refund", "charges/ch_1/refunds"])]
            out = ""
            for s in "/".join(segs).split("/"):
                s2 = "".join(c.upper() if rnd.random() < .3 else c for c in s)
                if rnd.random() < .3:
                    s2 = "".join("%%%02X" % ord(c) if rnd.random() < .4 else c for c in s2)
                out += rnd.choice(["/", "//", "/./", "/zz/../", "\\"]) + s2 + rnd.choice(["", "", ";p=1"])
            out += rnd.choice(["", "/", "?amount=1"])
            d = ev(pol, "POST", out, body=b"amount=100&charge=ch_1")
            self.assertIn(d["decision"], ("deny", "refused"), out)


class Rules(unittest.TestCase):
    def test_read_only_profile_allow_list(self):
        pol = {"rules": [rule("read-only", "allow", tags=["read"])]}
        self.assertEqual(ev(pol, "GET", "/v1/charges")["decision"], "allow")
        d = ev(pol, "POST", "/v1/refunds", body=b"charge=ch_1&amount=100")
        self.assertEqual((d["decision"], d["status"], d["rule"]), ("deny", 403, "read-only"))
        # other devs are not in allow-list mode
        self.assertEqual(ev({"rules": [rule("read-only", "allow", "@a", tags=["read"])]}, "POST", "/v1/refunds", who="@b")["decision"], "allow")

    def test_amount_condition(self):
        pol = {"rules": [rule("refunds-over-50", "deny", methods=["POST"], path="/v1/refunds", params={"amount": {"gt": 5000}})]}
        self.assertEqual(ev(pol, "POST", "/v1/refunds", b"charge=ch_1&amount=4000")["decision"], "allow")
        self.assertEqual(ev(pol, "POST", "/v1/refunds", b"charge=ch_1&amount=9000")["rule"], "refunds-over-50")
        # amount missing = full refund: unknown, so the deny applies; in the query; in JSON; duplicated; not a number
        self.assertEqual(ev(pol, "POST", "/v1/refunds", b"charge=ch_1")["decision"], "deny")
        self.assertEqual(ev(pol, "POST", "/v1/refunds?amount=9000", b"charge=ch_1")["decision"], "deny")
        self.assertEqual(ev(pol, "POST", "/v1/refunds", b'{"amount": 9000}', [("Content-Type", "application/json")])["decision"], "deny")
        self.assertEqual(ev(pol, "POST", "/v1/refunds", b"amount=4000&amount=9000")["decision"], "deny")
        self.assertEqual(ev(pol, "POST", "/v1/refunds", b"amount=9e3x")["decision"], "deny")
        self.assertEqual(ev(pol, "POST", "/v1/refunds", b'{"amount": 9000}', [("Content-Type", "application/x-www-form-urlencoded")])["decision"], "deny")

    def test_openai_model_allow_list(self):
        pol = {"rules": [rule("mini-only", "allow", methods=["POST"], path="/v1/chat/completions",
                              params={"model": {"in": ["gpt-4o-mini"]}})]}
        js = [("Content-Type", "application/json")]
        self.assertEqual(ev(pol, "POST", "/v1/chat/completions", b'{"model":"gpt-4o-mini"}', js, cat=OPENAI)["decision"], "allow")
        self.assertEqual(ev(pol, "POST", "/v1/chat/completions", b'{"model":"gpt-4o"}', js, cat=OPENAI)["rule"], "mini-only")
        self.assertEqual(ev(pol, "POST", "/v1/chat/completions", b'{"messages":[]}', js, cat=OPENAI)["decision"], "deny")
        self.assertEqual(ev(pol, "GET", "/v1/files", cat=OPENAI)["rule"], "mini-only")
        self.assertEqual(ev(pol, "POST", "/v1/chat/completions", b'{"model":"gpt-4o-mini","model":"gpt-4o"}', js, cat=OPENAI)["decision"], "deny")

    def test_first_deny_wins_and_expiry(self):
        pol = {"rules": [rule("allow-all-refunds", "allow", groups=["refunds"]), rule("no-money", "deny", tags=["money_out"]),
                         rule("old", "deny", tags=["read"], expires=500)]}
        self.assertEqual(ev(pol, "POST", "/v1/refunds", b"amount=1")["rule"], "no-money")
        self.assertEqual(ev(pol, "GET", "/v1/refunds")["decision"], "allow")

    def test_quota(self):
        pol = {"rules": [rule("quota-dev", "quota", quota={"calls_per_day": 5, "money_out_max": 10000})]}
        self.assertEqual(ev(pol, "GET", "/v1/charges", usage={"calls": 4})["decision"], "allow")
        d = ev(pol, "GET", "/v1/charges", usage={"calls": 5})
        self.assertEqual((d["status"], d["rule"]), (429, "quota-dev"))
        self.assertEqual(ev(pol, "POST", "/v1/refunds", b"charge=ch_1&amount=8000", usage={"calls": 1, "money": 0})["money"], 8000)
        d = ev(pol, "POST", "/v1/refunds", b"charge=ch_1&amount=8000", usage={"calls": 1, "money": 8000})
        self.assertEqual((d["decision"], d["rule"]), ("quota", "quota-dev"))
        self.assertEqual(ev(pol, "POST", "/v1/refunds", b"charge=ch_1", usage={"calls": 1})["decision"], "quota")

    def test_denial_body_shape(self):
        d = ev({"rules": [rule("block-refunds", "deny", groups=["refunds"])]}, "POST", "/v1/charges/ch_1/refund", b"x=1")
        s, r, h, b = engine.denial_response(d, owner="owner1")
        import json
        e = json.loads(b)["error"]
        self.assertEqual((s, e["type"], e["rule"]), (403, "logicpacks_overlay_denied", "block-refunds"))
        self.assertIn(("X-LogicPacks-Rule", "block-refunds"), h)
        self.assertIn("@dev", e["message"])

    def test_where_parser(self):
        self.assertEqual(engine.parse_where("amount>5000"), {"amount": {"gt": 5000}})
        self.assertEqual(engine.parse_where("model in [gpt-4o-mini, gpt-4.1-mini]"), {"model": {"in": ["gpt-4o-mini", "gpt-4.1-mini"]}})
        self.assertEqual(engine.parse_where("currency=usd and amount<=100"), {"currency": {"eq": "usd"}, "amount": {"lte": 100}})
        self.assertEqual(engine.parse_where("metadata[order]~^ord_"), {"metadata.order": {"regex": "^ord_"}})
        with self.assertRaises(ValueError):
            engine.parse_where("amount>lots")

    def test_params_are_names_only(self):
        d = ev({"rules": []}, "POST", "/v1/refunds?expand[]=charge", b"charge=ch_1&amount=9000&metadata[note]=SECRETNOTE")
        self.assertEqual(d["params"], ["amount", "charge", "expand", "metadata.note"])
        self.assertNotIn("SECRETNOTE", repr(d))


if __name__ == "__main__":
    unittest.main()
