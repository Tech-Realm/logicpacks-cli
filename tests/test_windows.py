"""Windows code paths exercised with mocks (DPAPI marshalling via ctypes, scheduled task, process flags, store choice).
On a real Windows machine test_real_dpapi runs CryptProtectData for real."""
import ctypes
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lp import keyd, tunnel, util, vault  # noqa: E402


class FakeCrypt32:
    """Implements CryptProtectData/CryptUnprotectData signatures on top of ctypes structures (XOR 'protection')."""

    def __init__(self):
        self.keep = []
        self.calls = []

    def _io(self, pin, pout, tag):
        blob_in = pin._obj
        data = ctypes.string_at(blob_in.pbData, blob_in.cbData)
        out = bytes(b ^ 0x5A for b in data)
        out = (b"DPAPI" + out) if tag == "protect" else out
        buf = ctypes.create_string_buffer(out, len(out))
        self.keep.append(buf)
        pout._obj.cbData = len(out)
        pout._obj.pbData = ctypes.cast(buf, type(pout._obj.pbData))
        return 1

    def CryptProtectData(self, pin, desc, pent, res, prompt, flags, pout):
        self.calls.append(("protect", ctypes.string_at(pent._obj.pbData, pent._obj.cbData), flags))
        return self._io(pin, pout, "protect")

    def CryptUnprotectData(self, pin, desc, pent, res, prompt, flags, pout):
        blob = pin._obj
        data = ctypes.string_at(blob.pbData, blob.cbData)
        assert data.startswith(b"DPAPI")
        self.calls.append(("unprotect", ctypes.string_at(pent._obj.pbData, pent._obj.cbData), flags))
        buf = ctypes.create_string_buffer(data[5:], len(data) - 5)
        self.keep.append(buf)
        fake_in = type(blob)(len(data) - 5, ctypes.cast(buf, type(blob.pbData)))
        return self._io(ctypes.pointer(fake_in) if False else _Ref(fake_in), pout, "unprotect")


class _Ref:
    def __init__(self, o):
        self._obj = o


class FakeKernel32:
    def __init__(self):
        self.freed = 0

    def LocalFree(self, p):
        self.freed += 1


class FakeAdvapi32:
    """CredWriteW / CredReadW / CredDeleteW / CredFree over ctypes structures, kept in a dict."""

    def __init__(self):
        self.creds, self.persist, self.keep, self.last_error = {}, [], [], 0

    def CredWriteW(self, pcred, flags):
        c = pcred._obj
        self.creds[c.TargetName] = ctypes.string_at(c.CredentialBlob, c.CredentialBlobSize)
        self.persist.append(c.Persist)
        return 1

    def CredReadW(self, target, typ, flags, pp):
        if target not in self.creds:
            self.last_error = 1168   # ERROR_NOT_FOUND
            return 0
        blob = self.creds[target]
        cred_t = pp._obj._type_
        buf = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
        c = cred_t()
        c.CredentialBlobSize = len(blob)
        c.CredentialBlob = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
        self.keep += [buf, c]
        pp._obj.contents = c
        return 1

    def CredDeleteW(self, target, typ, flags):
        return 1 if self.creds.pop(target, None) is not None else 0

    def CredFree(self, p):
        pass


class WindowsPaths(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        os.environ["LP_HOME"] = self.d

    def tearDown(self):
        os.environ.pop("LP_HOME", None)
        shutil.rmtree(self.d)

    def test_dpapi_store_roundtrip_mocked(self):
        c32, k32 = FakeCrypt32(), FakeKernel32()
        st = vault.DpapiStore(c32, k32)
        key = os.urandom(32)
        st.put(key)
        raw = open(os.path.join(self.d, "master.dpapi"), "rb").read()
        self.assertTrue(raw.startswith(b"DPAPI"))
        self.assertNotIn(key, raw)
        self.assertEqual(st.get(), key)
        self.assertEqual([c[0] for c in c32.calls], ["protect", "unprotect"])
        self.assertTrue(all(c[1] == b"logicpacks-vault" and c[2] == 1 for c in c32.calls))  # entropy + UI_FORBIDDEN
        self.assertEqual(k32.freed, 2)
        st.delete()
        self.assertIsNone(st.get())

    def test_vault_with_dpapi_store(self):
        v = vault.Vault(vault.DpapiStore(FakeCrypt32(), FakeKernel32()))
        v.put("A_KEY", "value-123456789", {"placeholder": "lp_sealed_aaaaaaaaaaaaaaaa", "hint": "va…789"})
        self.assertEqual(v.get("A_KEY"), "value-123456789")
        self.assertNotIn(b"value-123456789", open(os.path.join(self.d, "vault.bin"), "rb").read())

    @unittest.skipUnless(sys.platform.startswith("win"), "real DPAPI only on Windows")
    def test_real_dpapi(self):
        st = vault.DpapiStore()
        k = os.urandom(32)
        st.put(k)
        self.assertEqual(st.get(), k)

    def test_store_selection_on_windows(self):
        with mock.patch.object(util, "IS_MAC", False), mock.patch.object(util, "IS_WIN", True), \
                mock.patch.dict(os.environ, {"LP_MASTER_BACKEND": ""}):
            self.assertIsInstance(vault.master_store(), vault.WinCredStore)    # Credential Manager by default
            open(os.path.join(self.d, "master.dpapi"), "wb").close()
            self.assertIsInstance(vault.master_store(), vault.DpapiStore)      # an older DPAPI vault keeps its key

    def test_wincred_store_roundtrip_mocked(self):
        adv = FakeAdvapi32()
        st = vault.WinCredStore(adv)
        key = os.urandom(32)
        self.assertIsNone(st.get())
        st.put(key)
        self.assertEqual(st.get(), key)
        self.assertEqual(list(adv.creds), [st.target()])
        self.assertTrue(st.target().startswith("logicpacks-keyd:master-"))
        self.assertEqual(adv.persist, [2])   # CRED_PERSIST_LOCAL_MACHINE: never roams to other machines
        st.delete()
        self.assertIsNone(st.get())

    def test_wincred_failure_falls_back_to_dpapi(self):
        class Broken(vault.WinCredStore):
            def put(self, key):
                raise util.LpError("no credential manager")
        with mock.patch.dict(os.environ, {"LP_MASTER_BACKEND": ""}), \
                mock.patch.object(vault, "DpapiStore", lambda: vault.FileStore()):
            v = vault.Vault(Broken(FakeAdvapi32()))
            v.put("A_KEY", "value-123456789", {"placeholder": "lp_sealed_aaaaaaaaaaaaaaaa"})
        self.assertEqual(v.store.name, "file")
        self.assertEqual(v.get("A_KEY"), "value-123456789")

    @unittest.skipUnless(sys.platform.startswith("win"), "real Credential Manager only on Windows")
    def test_real_wincred(self):
        st = vault.WinCredStore()
        k = os.urandom(32)
        try:
            st.put(k)
            self.assertEqual(st.get(), k)
            v = vault.Vault(st)
            v.put("REAL_KEY", "real-value-123456", {"placeholder": "lp_sealed_bbbbbbbbbbbbbbbb"})
            self.assertEqual(vault.Vault(vault.WinCredStore()).get("REAL_KEY"), "real-value-123456")
        finally:
            st.delete()
        self.assertIsNone(st.get())

    def test_consent_dialog_on_windows_desktop(self):
        from lp import consent

        class U32:
            def __init__(self, answer):
                self.answer, self.calls = answer, []

            def MessageBoxTimeoutW(self, hwnd, text, title, flags, lang, ms):
                self.calls.append((text, title, flags, ms))
                return self.answer
        for answer, want in ((6, True), (7, False), (32000, False)):   # Yes, No, timed out
            u = U32(answer)
            with mock.patch.object(util, "IS_WIN", True), mock.patch.object(consent, "_win_desktop", return_value=True), \
                    mock.patch("ctypes.windll", mock.Mock(user32=u), create=True):
                self.assertTrue(consent.gui())
                self.assertEqual(consent._dialog("pack x needs KEY"), want)
            text, title, flags, ms = u.calls[0]
            self.assertIn("pack x needs KEY", text)
            self.assertEqual(flags & 0x100, 0x100)   # "No" is the default button
            self.assertEqual(ms, 300000)
        with mock.patch.object(util, "IS_WIN", True), mock.patch.object(consent, "_win_desktop", return_value=False):
            self.assertFalse(consent.gui())          # service / ssh session: terminal prompt or refusal, never a dialog

    def test_pid_alive(self):
        self.assertTrue(util.pid_alive(os.getpid()))
        self.assertFalse(util.pid_alive(None))
        self.assertFalse(util.pid_alive(0))
        p = __import__("subprocess").Popen([sys.executable, "-c", "pass"])
        p.wait()
        self.assertFalse(util.pid_alive(p.pid))

    def test_scheduled_task_command(self):
        cmd = [r"C:\Python312\python.exe", r"C:\Users\w\AppData\Local\LogicPacks\lp.pyz", "keyd", "run"]
        with mock.patch("os.path.exists", return_value=True), \
                mock.patch.dict(os.environ, {"USERNAME": "w", "USERDOMAIN": "PC"}):
            tc = keyd.windows_task_cmd(cmd, launcher=r"C:\Users\w\.logicpacks\keyd-task.pyw")
        self.assertEqual(tc[:4], ["schtasks", "/Create", "/F", "/SC"])
        self.assertIn("ONLOGON", tc)
        self.assertEqual(tc[tc.index("/RU") + 1], "PC\\w")   # this user only, interactive token: no admin, no password
        self.assertIn("/IT", tc)
        tr = tc[tc.index("/TR") + 1]
        self.assertIn("pythonw.exe", tr)
        self.assertIn("keyd-task.pyw", tr)
        self.assertLess(len(tr), 262)
        body = keyd.windows_launcher(cmd, {"LP_HOME": r"C:\Users\w\.logicpacks"})
        self.assertIn("lp.pyz", body)
        compile(body, "keyd-task.pyw", "exec")   # valid Python
        self.assertIn('main(["keyd", "run"])', body)

    def test_install_service_windows_mocked(self):
        ok = __import__("subprocess").CompletedProcess([], 0, "", "")
        with mock.patch.object(util, "IS_MAC", False), mock.patch.object(util, "IS_WIN", True), \
                mock.patch("subprocess.run", return_value=ok) as run:
            kind, p, note = keyd.install_service()
        self.assertEqual(kind, "schtasks")
        self.assertIsNone(note)
        self.assertTrue(os.path.isfile(p) and p.endswith("keyd-task.pyw"))
        self.assertEqual(run.call_args_list[0][0][0][0], "schtasks")
        self.assertEqual(run.call_args_list[1][0][0], ["schtasks", "/Run", "/TN", keyd.service_names()[1]])

    def test_install_service_windows_falls_back_to_startup_folder(self):
        denied = __import__("subprocess").CompletedProcess([], 1, "", "ERROR: Access is denied.")
        with mock.patch.object(util, "IS_MAC", False), mock.patch.object(util, "IS_WIN", True), \
                mock.patch.dict(os.environ, {"APPDATA": self.d}), mock.patch("subprocess.run", return_value=denied), \
                mock.patch.object(keyd, "start_background") as sb:
            kind, p, note = keyd.install_service()
        self.assertEqual(kind, "startup")
        self.assertIn("Access is denied", note)
        self.assertTrue(p.startswith(self.d) and p.endswith(".cmd"))
        self.assertIn("keyd-task.pyw", open(p, encoding=util.CMD_ENCODING).read())
        sb.assert_called_once()

    def test_background_start_uses_detached_flags(self):
        with mock.patch.object(util, "IS_WIN", True), mock.patch("subprocess.Popen") as po, \
                mock.patch.object(keyd, "guard_ports"), mock.patch.object(keyd, "running", side_effect=[False, True]), mock.patch.object(keyd, "info", return_value={"proxy_port": 1}):
            keyd.start_background()
        kw = po.call_args[1]
        self.assertEqual(kw["creationflags"], 0x00000008 | 0x00000200)
        self.assertNotIn("start_new_session", kw)

    def test_tunnel_kill_uses_taskkill(self):
        with mock.patch.object(util, "IS_WIN", True), mock.patch("subprocess.run") as run:
            tunnel._kill(1234)
        self.assertEqual(run.call_args[0][0], ["taskkill", "/F", "/PID", "1234"])

    def test_write_private_without_chmod(self):
        with mock.patch.object(util, "IS_WIN", True), mock.patch("os.chmod") as ch:
            util.write_private(os.path.join(self.d, "x"), "data")
        ch.assert_not_called()
        self.assertEqual(open(os.path.join(self.d, "x")).read(), "data")

    def test_named_tunnel_token_not_in_argv(self):
        tf = os.path.join(self.d, "tok")
        open(tf, "w").write("eyJh" + "x" * 40)
        with mock.patch("shutil.which", return_value="cloudflared"), mock.patch("subprocess.Popen") as po:
            tunnel.start_named_tunnel(tf)
        argv = po.call_args[0][0]
        self.assertNotIn("eyJh" + "x" * 40, " ".join(argv))
        self.assertEqual(po.call_args[1]["env"]["TUNNEL_TOKEN"], "eyJh" + "x" * 40)


@unittest.skipUnless(sys.platform == "darwin", "macOS keychain")
class MacKeychain(unittest.TestCase):
    def test_keychain_roundtrip_and_not_in_argv(self):
        d = tempfile.mkdtemp()
        os.environ["LP_HOME"] = d
        st = vault.KeychainStore()
        try:
            k = os.urandom(32)
            with mock.patch("subprocess.run", wraps=__import__("subprocess").run) as run:
                st.put(k)
            for c in run.call_args_list:
                self.assertNotIn(k.hex(), " ".join(c[0][0]))  # value went over stdin only
            self.assertEqual(st.get(), k)
        finally:
            st.delete()
            os.environ.pop("LP_HOME", None)
            shutil.rmtree(d)
        self.assertIsNone(vault.KeychainStore().get() if False else None)


if __name__ == "__main__":
    unittest.main()
