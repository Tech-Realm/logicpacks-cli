"""keyd service isolation per LP_HOME, port guard, keyd.json ownership, no-systemctl fallback, doctor PATH checks."""
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from lp import doctor, keyd, util  # noqa: E402
from lp.util import LpError  # noqa: E402


class Service(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.env = mock.patch.dict(os.environ, {"LP_HOME": os.path.join(self.d, "home")})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        shutil.rmtree(self.d, ignore_errors=True)

    def test_names_depend_on_home(self):
        label, task, unit = keyd.service_names()
        self.assertTrue(label.startswith("io.logicpacks.keyd.") and label != "io.logicpacks.keyd")
        self.assertNotEqual(task, "LogicPacks keyd")
        self.assertNotEqual(unit, "lp-keyd")
        with mock.patch.object(keyd, "is_default_home", return_value=True):
            self.assertEqual(keyd.service_names(), ("io.logicpacks.keyd", "LogicPacks keyd", "lp-keyd"))

    def test_plist_has_label_and_lp_home(self):
        with mock.patch.object(util, "IS_MAC", True), mock.patch.object(util, "IS_WIN", False):
            kind, p, body, cmd = keyd.service_files()
        label = keyd.service_names()[0]
        self.assertTrue(p.endswith("/%s.plist" % label))
        self.assertIn("<string>%s</string>" % label, body)
        self.assertIn("<key>LP_HOME</key><string>%s</string>" % os.path.realpath(util.home()), body)

    def test_systemd_unit_and_windows_task_carry_home(self):
        with mock.patch.object(util, "IS_MAC", False), mock.patch.object(util, "IS_WIN", False):
            kind, p, body, cmd = keyd.service_files()
        self.assertIn('Environment="LP_HOME=%s"' % os.path.realpath(util.home()), body)
        self.assertTrue(p.endswith("%s.service" % keyd.service_names()[2]))
        tc = keyd.windows_task_cmd([r"C:\\py\\python.exe", "lp.pyz", "keyd", "run"], launcher=r"C:\\h\\keyd-task.pyw")
        self.assertIn("keyd-task.pyw", tc[tc.index("/TR") + 1])
        self.assertEqual(tc[tc.index("/TN") + 1], keyd.service_names()[1])
        body = keyd.windows_launcher([r"C:\\py\\python.exe", "lp.pyz", "keyd", "run"])
        self.assertIn(repr(os.path.realpath(util.home()))[1:-1], body)   # LP_HOME travels in the launcher, not the command line
        self.assertIn("lp.pyz", body)

    def test_guard_refuses_default_port_in_use_for_other_home(self):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(16)   # room for every probe connect (macOS refuses connects beyond the backlog: port would look free)
        port = srv.getsockname()[1]
        try:
            with mock.patch.object(keyd, "DEFAULT_PROXY_PORT", port), mock.patch.dict(os.environ, {"LP_KEYD_PORT": str(port)}):
                with self.assertRaises(LpError) as e:
                    keyd.start_background()
                self.assertIn("Refusing to start", str(e.exception))
                with self.assertRaises(LpError):
                    keyd.serve(block=False)
            self.assertFalse(os.path.exists(util.path("keyd.json")), "must not write keyd.json")
            with mock.patch.object(keyd, "DEFAULT_PROXY_PORT", port), mock.patch.object(keyd, "is_default_home", return_value=True), \
                    mock.patch.dict(os.environ, {"LP_KEYD_PORT": str(port)}):
                keyd.guard_ports(port, 1)   # the default home is not blocked by the guard (the bind itself fails)
        finally:
            srv.close()

    def test_keyd_json_from_another_home_is_not_used(self):
        util.save_json(util.path("keyd.json"), {"pid": 1, "proxy_port": 1, "relay_port": 2, "control": "x", "home": "/elsewhere"})
        with self.assertRaises(LpError) as e:
            keyd.control("/_lp/status")
        self.assertIn("another home", str(e.exception))
        self.assertFalse(keyd.running())

    def test_no_systemctl_falls_back_to_background(self):
        with mock.patch.object(util, "IS_MAC", False), mock.patch.object(util, "IS_WIN", False), \
                mock.patch("shutil.which", return_value=None), mock.patch.object(keyd, "start_background") as sb:
            kind, p, note = keyd.install_service()
        self.assertEqual(kind, "background")
        self.assertIn("no systemctl", note)
        sb.assert_called_once()

    def test_systemctl_user_failure_falls_back(self):
        fail = subprocess.CompletedProcess([], 1, "", "Failed to connect to bus: No medium found")
        with mock.patch.object(util, "IS_MAC", False), mock.patch.object(util, "IS_WIN", False), \
                mock.patch("shutil.which", return_value="/bin/systemctl"), mock.patch("subprocess.run", return_value=fail), \
                mock.patch.object(keyd, "start_background") as sb:
            kind, p, note = keyd.install_service()
        self.assertEqual(kind, "background")
        self.assertIn("Failed to connect to bus", note)
        sb.assert_called_once()

    def test_real_keyd_round_trip_records_home(self):
        a, b = socket.socket(), socket.socket()
        a.bind(("127.0.0.1", 0)); b.bind(("127.0.0.1", 0))
        pp, rp = a.getsockname()[1], b.getsockname()[1]
        a.close(); b.close()
        proxy, relay, info = keyd.serve(pp, rp, block=False)
        try:
            self.assertEqual(json.load(open(util.path("keyd.json")))["home"], os.path.realpath(util.home()))
            self.assertTrue(keyd.running())
            with self.assertRaises(LpError):
                keyd.serve(pp + 0, rp, block=False)   # second keyd for the same home is refused
        finally:
            proxy.lp_shutdown()


class DoctorPath(unittest.TestCase):
    @unittest.skipIf(util.IS_WIN, "a #!/bin/sh stand-in for the CUPS printer `lp` (Windows has no such command)")
    def test_printer_lp_detected_with_fix(self):
        d = tempfile.mkdtemp()
        try:
            fake = os.path.join(d, "lp")
            open(fake, "w").write("#!/bin/sh\necho 'lp: Error - no default destination available.'\n")
            os.chmod(fake, os.stat(fake).st_mode | stat.S_IEXEC)
            with mock.patch.dict(os.environ, {"PATH": d}):
                checks = dict(doctor.path_checks())
            ok, detail = checks["lp on PATH"]
            self.assertFalse(ok)
            self.assertIn("not LogicPacks", detail)
            self.assertIn(".logicpacks/bin", detail)
            self.assertIn("logicpacks", detail)
            good = os.path.join(d, "logicpacks")
            open(good, "w").write("#!/bin/sh\necho 'lp 1.0.0'\n")
            os.chmod(good, os.stat(good).st_mode | stat.S_IEXEC)
            with mock.patch.dict(os.environ, {"PATH": d}):
                checks = dict(doctor.path_checks())
            self.assertTrue(checks["logicpacks on PATH"][0])
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
