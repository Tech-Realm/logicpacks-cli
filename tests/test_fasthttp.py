"""lp.fasthttp: local servers bind loopback by default and start without the reverse DNS lookup."""
import inspect
import os
import socket
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lp import fasthttp, mcp, repo_mock  # noqa: E402
from lp.mock import server as mock_server  # noqa: E402


class FastHTTPServerTests(unittest.TestCase):
    def test_no_getfqdn_and_binds_what_it_is_given(self):
        from http.server import BaseHTTPRequestHandler
        with mock.patch.object(socket, "getfqdn", side_effect=AssertionError("reverse lookup")):
            srv = fasthttp.FastHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
        try:
            self.assertEqual(srv.server_address[0], "127.0.0.1")
            self.assertEqual(srv.server_name, "127.0.0.1")
            self.assertTrue(srv.daemon_threads)
        finally:
            srv.server_close()


class LoopbackByDefault(unittest.TestCase):
    """Every product server built on FastHTTPServer listens on 127.0.0.1 unless the caller asks for another host."""

    def _default(self, fn, name="host"):
        return inspect.signature(fn).parameters[name].default

    def test_defaults_are_loopback(self):
        self.assertEqual(self._default(mcp.make_http_server), "127.0.0.1")
        self.assertEqual(self._default(repo_mock.make_server), "127.0.0.1")
        try:
            from lp import mockserver
        except ImportError:
            mockserver = None
        if mockserver is not None:
            self.assertEqual(self._default(mockserver.serve), "127.0.0.1")

    def test_mcp_http_binds_loopback(self):
        srv = mcp.make_http_server(port=0, token="t")
        try:
            self.assertEqual(srv.server_address[0], "127.0.0.1")
        finally:
            srv.server_close()

    def test_repo_mock_binds_loopback(self):
        with tempfile.TemporaryDirectory() as d:
            srv = repo_mock.make_server(0, os.path.join(d, "state.json"))
            try:
                self.assertEqual(srv.server_address[0], "127.0.0.1")
            finally:
                srv.server_close()

    def test_mock_server_binds_loopback(self):
        src = inspect.getsource(mock_server.MockServer.__init__)
        self.assertIn('("127.0.0.1", port)', src)
        self.assertNotIn("0.0.0.0", inspect.getsource(mock_server))


if __name__ == "__main__":
    unittest.main()
