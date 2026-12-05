"""Orders: status changes persist in the local DB (runs against the demo data; no network)."""
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["SHOP_DB"] = os.path.join(tempfile.mkdtemp(prefix="shop-test-"), "shop.db")
sys.path.insert(0, HERE)
import app  # noqa: E402


class Orders(unittest.TestCase):
    def setUp(self):
        app.seed()

    def call(self, fn, body=None, **kw):
        return fn({"body": json.dumps(body or {}).encode(), "headers": {}, "query": ""}, **kw)

    def test_status_change_persists(self):
        code, o = self.call(app.update_order_status, {"status": "shipped"}, oid="ord_1001")
        self.assertEqual((code, o["status"]), (200, "shipped"))
        self.assertEqual(app.get_order("ord_1001")["status"], "shipped")

    def test_unknown_status_refused(self):
        code, _ = self.call(app.update_order_status, {"status": "lost"}, oid="ord_1001")
        self.assertEqual(code, 400)

    def test_every_status_is_settable(self):
        for s in app.STATUSES:
            code, o = self.call(app.update_order_status, {"status": s}, oid="ord_1002")
            self.assertEqual(o["status"], s)


if __name__ == "__main__":
    unittest.main()
