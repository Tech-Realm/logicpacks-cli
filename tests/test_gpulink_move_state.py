"""lpc gpu --move: the workspace state (agent chats, checkpoints, attachments, terminals) goes to the GPU and comes back.
Throwaway HOMEs only: a local HOME and a "remote" HOME; the fake ssh runs the remote command with sh in the remote HOME."""
import hashlib
import io
import json
import os
import shutil
import stat
import tarfile
import tempfile
import unittest

from lp.gpurent.link import move

TOKEN = "ghp_" + "A1b2C3d4" * 5          # built here so the file itself carries no token-shaped literal
PEM = "-----BEGIN RSA " + "PRIVATE KEY-----\nabc\n-----END RSA " + "PRIVATE KEY-----"


class FakeRemote:
    def __init__(self, home):
        self.rid = "gpu-test1"
        self.home = home
        self.calls = []

    def ssh_argv(self, cmd=None, batch=True, tty=False):
        self.calls.append(cmd)
        return ["env", "-u", "LP_HOME", "HOME=" + self.home, "sh", "-c", cmd]


def _w(path, data, mode="w"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, mode) as f:
        f.write(data)


def _r(path, mode="r", **kw):
    with open(path, mode, **kw) as f:
        return f.read()


def _j(path):
    with open(path) as f:
        return json.load(f)


class MoveStateTest(unittest.TestCase):
    def setUp(self):
        if not os.path.exists("/bin/sh"):
            self.skipTest("FakeRemote runs the box commands with env + sh (a Linux box); none here (Windows)")
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="lpc-move-state-"))
        self.lhome = os.path.join(self.tmp, "local")
        self.rhome = os.path.join(self.tmp, "remote")
        os.makedirs(self.rhome)
        self.proj = os.path.join(self.lhome, "work", "proj")
        os.makedirs(os.path.join(self.proj, "sub"))
        self._env = {k: os.environ.get(k) for k in ("HOME", "USERPROFILE", "LP_HOME")}
        os.environ["HOME"] = os.environ["USERPROFILE"] = self.lhome     # Windows expanduser reads USERPROFILE
        os.environ.pop("LP_HOME", None)
        self.remote = FakeRemote(self.rhome)
        self.sdir = move.state_dir(self.proj)
        self.assertTrue(self.sdir.startswith(self.tmp), "never the real ~/.logicpacks")
        self.rroot = os.path.join(self.rhome, "proj")
        self.rstate = os.path.join(self.rhome, ".logicpacks", "ws", hashlib.sha256(self.rroot.encode()).hexdigest()[:16])
        self._seed()

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        for d, _ds, _fs in os.walk(self.tmp):
            try:
                os.chmod(d, 0o700)
            except OSError:
                pass
        if self.tmp.startswith(os.path.realpath(tempfile.gettempdir())) and "lpc-move-state-" in self.tmp:
            shutil.rmtree(self.tmp)

    def _seed(self):
        s, p = self.sdir, self.proj
        _w(f"{s}/chats/c1.json", json.dumps({"id": "c1", "title": "train", "updated": 200, "messages": [
            {"role": "user", "content": "edit %s/train.py please" % p},
            {"role": "assistant", "content": "done, wrote %s/train.py; the token was %s" % (p, TOKEN)},
            {"role": "tool", "content": "ls %s-other and %s" % (p, p)}]}))
        _w(f"{s}/chats/c3.json", json.dumps({"id": "c3", "title": "old", "updated": 100, "messages": []}))
        _w(f"{s}/cp/c1/2.json", json.dumps({"at": 2, "files": [{"path": p + "/train.py", "before": "x = 1\n"},
                                                               {"path": p + "/.env", "before": "A=1\n"},
                                                               {"path": p + "/cfg.py", "before": "k = '%s'\n" % TOKEN}]}))
        _w(f"{s}/cp/c1/4.json", json.dumps({"at": 4, "files": [{"path": p + "/.env", "before": "B=2\n"}]}))
        _w(f"{s}/att/tok1/img.png", b"\x89PNG\x00\x01binary", "wb")
        _w(f"{s}/att/tok1/.by", "owner")
        _w(f"{s}/att/tok2/.env", "OPENAI_API_KEY=%s\n" % TOKEN)
        _w(f"{s}/att/tok3/key.txt", PEM)
        _w(f"{s}/terms.json", json.dumps([{"id": "t1", "by": "owner", "cwd": p + "/sub"}, {"id": "t2", "by": "owner"}]))
        _w(f"{s}/term-out/t1", "me@mac %s/sub $ echo %s\n" % (p, TOKEN))
        _w(f"{s}/activity.jsonl", json.dumps({"what": "opened %s" % p}) + "\nnot json\n")
        _w(f"{s}/chats/c9.json.tmp", "{half")
        for never in ("auth.json", "keys/owner.env", "ai.env", ".before-mask/x", "people-local.json", "share-url", "server.json",
                      "ws.json", "access.json", "lpm-t3.json", "guard.jsonl", "deploys.json", "jail-uids.json"):
            _w(f"{s}/{never}", "SECRET-%s" % never)
        _w(os.path.join(os.path.dirname(s), "ai.json"), '{"providers": [{"id": "openai", "key": "%s"}]}' % TOKEN)
        self.other = move.state_dir(os.path.join(self.lhome, "elsewhere"))
        _w(f"{self.other}/chats/o1.json", '{"id": "o1"}')

    # ---------------------------------------------------------------- what goes
    def test_state_paths_carry_only_the_chat_state(self):
        got = move.state_paths(self.proj)
        for want in ("chats/c1.json", "chats/c3.json", "cp/c1/2.json", "att/tok1/img.png", "att/tok1/.by", "terms.json",
                     "term-out/t1", "activity.jsonl"):
            self.assertIn(want, got)
        for no in got:
            self.assertFalse(no.startswith(("auth", "keys", "ai.env", ".before-mask", "people", "share", "server", "ws.json",
                                            "access", "lpm", "guard", "deploys", "jail")), no)
        self.assertNotIn("att/tok2/.env", got)
        self.assertNotIn("att/tok3/key.txt", got)
        self.assertNotIn("chats/c9.json.tmp", got)
        self.assertNotIn("cp/c1/4.json", got, "a checkpoint of only .env is not carried, so not listed")
        for rel in ("chats/.env", "term-out/id_rsa", "cp/.npmrc"):
            _w(f"{self.sdir}/{rel}", "x")
        got = move.state_paths(self.proj)
        for rel in ("chats/.env", "term-out/id_rsa", "cp/.npmrc"):
            self.assertNotIn(rel, got)
        data, files, _sk = move._ms_pack(self.sdir, self.proj, self.rroot)
        self.assertEqual(sorted(files), sorted(got), "state_paths lists exactly what push carries")
        self.assertEqual(got, sorted(set(got), key=got.index))

    def test_map_names_every_path_with_a_reason(self):
        for p, kind, why in move.CARRY:
            self.assertIn(kind, ("dir", "file"))
            self.assertTrue(why)
        nev = {p for p, _ in move.NEVER}
        for p in ("auth.json", "keys/", "ai.env", "../ai.json", ".before-mask", "share-url", "people-local.json"):
            self.assertIn(p, nev)

    # ---------------------------------------------------------------- push
    def test_push_writes_the_remote_state_rewritten_and_without_secrets(self):
        r = move.push_state(self.remote, self.proj)
        self.assertEqual(r["remote_root"], self.rroot)
        self.assertEqual(r["remote_state"], self.rstate)
        self.assertEqual(r["chat"], "c1")
        self.assertTrue(os.path.isdir(self.rroot))
        c1 = _r(f"{self.rstate}/chats/c1.json")
        self.assertIn(self.rroot + "/train.py", c1)
        self.assertNotIn(self.proj, c1.replace(self.proj + "-other", ""))
        self.assertIn(self.proj + "-other", c1, "only whole paths are rewritten")
        self.assertNotIn(TOKEN, c1)
        cp = _j(f"{self.rstate}/cp/c1/2.json")
        self.assertEqual([f["path"] for f in cp["files"]], [self.rroot + "/train.py"])
        self.assertFalse(os.path.exists(f"{self.rstate}/cp/c1/4.json"), "a checkpoint of only a secret file stays here")
        self.assertEqual(_r(f"{self.rstate}/att/tok1/img.png", "rb"), b"\x89PNG\x00\x01binary")
        self.assertFalse(os.path.exists(f"{self.rstate}/att/tok2"))
        self.assertFalse(os.path.exists(f"{self.rstate}/att/tok3"))
        self.assertEqual(_j(f"{self.rstate}/terms.json")[0]["cwd"], self.rroot + "/sub")
        out = _r(f"{self.rstate}/term-out/t1")
        self.assertIn(self.rroot + "/sub", out)
        self.assertNotIn(TOKEN, out)
        self.assertEqual(len(_r(f"{self.rstate}/activity.jsonl").splitlines()), 1)
        remote_files = [os.path.relpath(os.path.join(d, f), self.rhome) for d, _ds, fs in os.walk(self.rhome) for f in fs]
        for f in remote_files:
            self.assertNotIn(TOKEN, _r(os.path.join(self.rhome, f), errors="replace"), f)
            self.assertFalse(f.endswith(("auth.json", "owner.env", "ai.env", "ai.json", "share-url", "server.json")), f)
        self.assertIn("chats/c3.json", r["files"])
        self.assertIn("cp/c1/4.json", r["skipped"])

    def test_push_freezes_the_local_copy(self):
        move.push_state(self.remote, self.proj)
        lock = move.frozen(self.proj)
        self.assertEqual(lock["rental"], "gpu-test1")
        self.assertEqual(lock["remote_root"], self.rroot)
        self.assertEqual(lock["local_root"], self.proj)
        self.assertFalse(os.access(f"{self.sdir}/chats", os.W_OK))
        self.assertFalse(os.access(f"{self.sdir}/cp/c1", os.W_OK))
        self.assertTrue(os.path.isfile(f"{self.sdir}/{move.BACKUP}"))
        with tarfile.open(f"{self.sdir}/{move.BACKUP}") as t:
            self.assertIn("chats/c1.json", t.getnames())
            self.assertNotIn("auth.json", t.getnames())
        with self.assertRaises(move.MoveStateError):
            move.push_state(self.remote, self.proj)
        move.unfreeze(self.proj)
        self.assertIsNone(move.frozen(self.proj))
        self.assertTrue(os.access(f"{self.sdir}/chats", os.W_OK))
        self.assertIn(TOKEN, _r(f"{self.sdir}/chats/c1.json"), "the local copy itself is untouched")

    def test_push_replaces_carried_paths_but_keeps_the_rest_of_the_remote_state(self):
        _w(f"{self.rstate}/chats/stale.json", "{}")
        _w(f"{self.rstate}/keys/owner.env", "REMOTE")
        move.push_state(self.remote, self.proj)
        self.assertFalse(os.path.exists(f"{self.rstate}/chats/stale.json"))
        self.assertEqual(_r(f"{self.rstate}/keys/owner.env"), "REMOTE")

    def test_remote_dir_must_stay_under_home(self):
        for bad in ("/etc", "~/../x", "~/"):
            with self.assertRaises(move.MoveStateError):
                move.push_state(self.remote, self.proj, remote_dir=bad)
        self.assertIsNone(move.frozen(self.proj))

    def test_ssh_failure_leaves_the_local_copy_unfrozen(self):
        class Down(FakeRemote):
            def ssh_argv(self, cmd=None, batch=True, tty=False):
                return ["sh", "-c", "echo 'Connection refused' >&2; exit 255"]
        with self.assertRaises(move.MoveStateError):
            move.push_state(Down(self.rhome), self.proj)
        self.assertIsNone(move.frozen(self.proj))
        self.assertTrue(os.access(f"{self.sdir}/chats", os.W_OK))

    # ---------------------------------------------------------------- pull
    def test_pull_remote_wins_for_the_workspace_local_keeps_the_rest(self):
        move.push_state(self.remote, self.proj)
        c1 = _j(f"{self.rstate}/chats/c1.json")
        c1["messages"].append({"role": "assistant", "content": "trained on the GPU, see %s/out/model.pt" % self.rroot})
        c1["updated"] = 300
        _w(f"{self.rstate}/chats/c1.json", json.dumps(c1))
        _w(f"{self.rstate}/chats/c2.json", json.dumps({"id": "c2", "updated": 250, "messages": [
            {"role": "user", "content": "key %s" % TOKEN}]}))
        os.remove(f"{self.rstate}/chats/c3.json")
        _w(f"{self.rstate}/auth.json", "REMOTE-AUTH")
        _w(f"{self.rstate}/keys/gpu.env", "REMOTE-KEY")
        _w(f"{self.rstate}/terms.json", json.dumps([{"id": "t1", "by": "owner", "cwd": self.rroot + "/sub"}]))
        os.symlink("/etc/passwd", f"{self.rstate}/chats/evil.json")

        r = move.pull_state(self.remote, self.proj)
        self.assertEqual(r["chat"], "c1")
        self.assertIsNone(move.frozen(self.proj))
        local = _j(f"{self.sdir}/chats/c1.json")
        self.assertIn(self.proj + "/out/model.pt", local["messages"][-1]["content"])
        self.assertNotIn(self.rroot, json.dumps(local))
        self.assertTrue(os.path.isfile(f"{self.sdir}/chats/c2.json"))
        self.assertNotIn(TOKEN, _r(f"{self.sdir}/chats/c2.json"))
        self.assertFalse(os.path.exists(f"{self.sdir}/chats/c3.json"), "deleted on the GPU: deleted here")
        self.assertFalse(os.path.lexists(f"{self.sdir}/chats/evil.json"))
        self.assertEqual(_r(f"{self.sdir}/auth.json"), "SECRET-auth.json")
        self.assertFalse(os.path.exists(f"{self.sdir}/keys/gpu.env"))
        self.assertEqual(_r(f"{self.sdir}/keys/owner.env"), "SECRET-keys/owner.env")
        self.assertEqual(_j(f"{self.sdir}/terms.json")[0]["cwd"], self.proj + "/sub")
        self.assertEqual(_r(f"{self.other}/chats/o1.json"), '{"id": "o1"}', "other workspaces untouched")
        self.assertTrue(os.access(f"{self.sdir}/chats", os.W_OK))
        self.assertFalse(os.path.exists(f"{self.sdir}/.moved-pull"))
        self.assertIn(TOKEN, _r(os.path.join(os.path.dirname(self.sdir), "ai.json")))
        # and again: the state can go up and down more than once
        move.push_state(self.remote, self.proj)
        self.assertIn(self.rroot + "/out/model.pt", _r(f"{self.rstate}/chats/c1.json"))
        move.pull_state(self.remote, self.proj)

    def test_pull_of_garbage_keeps_the_local_copy_frozen(self):
        move.push_state(self.remote, self.proj)

        class Junk(FakeRemote):
            def ssh_argv(self, cmd=None, batch=True, tty=False):
                return ["sh", "-c", "echo not-a-tar"]
        with self.assertRaises(move.MoveStateError):
            move.pull_state(Junk(self.rhome), self.proj)
        self.assertIsNotNone(move.frozen(self.proj))
        self.assertTrue(os.path.isfile(f"{self.sdir}/chats/c1.json"))

    def test_pull_with_nothing_on_the_gpu_empties_the_carried_paths_only(self):
        move.push_state(self.remote, self.proj)
        for d in os.listdir(self.rstate):
            p = os.path.join(self.rstate, d)
            shutil.rmtree(p) if os.path.isdir(p) else os.remove(p)
        move.pull_state(self.remote, self.proj)
        self.assertFalse(os.path.exists(f"{self.sdir}/chats"))
        self.assertTrue(os.path.isfile(f"{self.sdir}/auth.json"))

    # ---------------------------------------------------------------- the lock never travels
    def test_lock_and_backup_never_go_up_nor_come_back(self):
        _w(f"{self.sdir}/{move.LOCK}.stale", "x")
        move.push_state(self.remote, self.proj)
        data, files, _sk = move._ms_pack(self.sdir, self.proj, self.rroot)
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as t:
            names = t.getnames()
        for n in names + files:
            self.assertFalse(n.split("/")[0].startswith(("moved", move.LOCK, move.BACKUP)), n)
        self.assertFalse(os.path.exists(f"{self.rstate}/{move.LOCK}"))
        self.assertFalse(os.path.exists(f"{self.rstate}/{move.BACKUP}"))
        nev = {p for p, _ in move.NEVER}
        self.assertIn(move.LOCK, nev)
        self.assertIn(move.BACKUP, nev)
        # a lock or backup on the box (its own move, a bad actor) never lands here
        _w(f"{self.rstate}/{move.LOCK}", '{"moved": true, "remote_root": "/evil"}')
        _w(f"{self.rstate}/{move.BACKUP}", "junk")
        _w(f"{self.rstate}/chats/{move.LOCK}", "{}")
        move.pull_state(self.remote, self.proj)
        self.assertIsNone(move.frozen(self.proj))
        self.assertFalse(os.path.exists(f"{self.sdir}/{move.LOCK}"))
        with tarfile.open(f"{self.sdir}/{move.BACKUP}") as t:
            self.assertIn("chats/c1.json", t.getnames(), "the local snapshot is ours, not the box's")

    # ---------------------------------------------------------------- providers for ai_env
    def test_providers_from_chats_and_default_model(self):
        s = self.sdir
        _w(f"{s}/chats/p1.json", json.dumps({"id": "p1", "model": "openai:gpt-4.1-mini"}))
        _w(f"{s}/chats/p2.json", json.dumps({"id": "p2", "model": "Anthropic:claude-sonnet-5-6"}))
        _w(f"{s}/chats/p3.json", json.dumps({"id": "p3", "model": "ollama:llama3.2"}))
        _w(f"{s}/chats/p4.json", json.dumps({"id": "p4", "model": "gpt-oss-20b"}))
        _w(f"{s}/chats/p5.json", json.dumps({"id": "p5", "model": "mybox:qwen"}))
        _w(f"{s}/chats/p6.json", json.dumps({"id": "p6", "model": "together:llama"}))
        _w(f"{s}/chats/p7.json", json.dumps({"id": "p7", "model": "weird:thing"}))
        _w(os.path.join(os.path.dirname(s), "ai.json"), json.dumps({"providers": [
            {"id": "mybox", "base": "http://127.0.0.1:8000/v1", "key": TOKEN},
            {"id": "together", "base": "https://api.together.xyz/v1", "key": TOKEN}]}))
        self.assertEqual(move.providers(self.proj), ["anthropic", "openai", "together"])
        self.assertEqual(move.providers(self.proj, "gemini:gemini-2.5-flash", ["chats/p4.json"]), ["gemini"])
        self.assertEqual(move.providers(self.proj, "gpt-oss-20b", []), [])
        r = move.push_state(self.remote, self.proj, default_model="openrouter:openrouter/auto")
        self.assertEqual(r["providers"], ["anthropic", "openai", "openrouter", "together"])
        self.assertNotIn(TOKEN, json.dumps(r))

    # ---------------------------------------------------------------- pieces
    def test_rewrite_whole_paths_only(self):
        rw = move._ms_rewrite
        self.assertEqual(rw("/a/proj", "/a/proj", "/r/proj"), "/r/proj")
        self.assertEqual(rw("cd /a/proj/x; ls '/a/proj'", "/a/proj", "/r/proj"), "cd /r/proj/x; ls '/r/proj'")
        self.assertEqual(rw("/a/proj-other /a/projx", "/a/proj", "/r/proj"), "/a/proj-other /a/projx")

    def test_pulled_tar_members_are_checked(self):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as t:
            for name in ("chats/ok.json", "../x", "/abs", "auth.json", "keys/k", "chats", "./chats/dot.json"):
                ti = tarfile.TarInfo(name)
                ti.size = 2
                t.addfile(ti, io.BytesIO(b"{}"))
            ln = tarfile.TarInfo("chats/ln.json")
            ln.type, ln.linkname = tarfile.SYMTYPE, "/etc/passwd"
            t.addfile(ln)
        buf.seek(0)
        with tarfile.open(fileobj=buf, mode="r:gz") as t:
            names = [n for n, m in move._ms_members(t)]
        self.assertEqual(names, ["chats/ok.json", "chats/dot.json"])


class WindowsPathTest(unittest.TestCase):
    """A Windows laptop moving to a Linux GPU: fixed strings, so it runs on any OS."""
    L, R = "C:\\Dev\\x\\proj", "/root/proj"
    UP = [
        ("C:\\Dev\\x\\proj\\train.py", "/root/proj/train.py"),
        ("C:/Dev/x/proj/train.py", "/root/proj/train.py"),
        ("c:\\dev\\X\\PROJ\\sub\\a.py", "/root/proj/sub/a.py"),
        ("C:\\\\Dev\\\\x\\\\proj\\\\esc.py", "/root/proj/esc.py"),
        ("\\\\?\\C:\\Dev\\x\\proj\\v.py", "/root/proj/v.py"),
        ("cd C:\\Dev\\x\\proj", "cd /root/proj"),
        ("'C:\\Dev\\x\\proj\\'", "'/root/proj'"),
    ]
    SAME = ["C:\\Dev\\x\\proj-other\\a", "D:\\Users\\x\\proj\\a", "C:\\Dev\\x\\projx", "/root/proj-other"]

    def test_up_every_form_becomes_the_linux_path(self):
        forms = {}
        for src, want in self.UP:
            self.assertEqual(move._ms_rewrite(src, self.L, self.R, forms), want, src)
        for src in self.SAME:
            self.assertEqual(move._ms_rewrite(src, self.L, self.R, forms), src)
        self.assertEqual(forms["/root/proj/train.py"], {"C:\\Dev\\x\\proj\\train.py": 1, "C:/Dev/x/proj/train.py": 1})

    def test_back_to_the_form_it_had(self):
        forms = {}
        ups = [move._ms_rewrite(src, self.L, self.R, forms) for src, _ in self.UP]
        back = [move._ms_rewrite(u, self.R, self.L, forms) for u in ups]
        self.assertEqual(back[0], "C:\\Dev\\x\\proj\\train.py")
        self.assertEqual(back[2:5], [self.UP[2][0], self.UP[3][0], self.UP[4][0]])
        self.assertEqual(move._ms_rewrite("wrote /root/proj/out/m.pt", self.R, self.L, forms), "wrote C:\\Dev\\x\\proj\\out\\m.pt")
        self.assertEqual(move._ms_rewrite("/root/proj-other/x", self.R, self.L, forms), "/root/proj-other/x")
        self.assertEqual(move._ms_rewrite("/root/proj", self.R, self.L, {}), self.L)

    def test_forward_slash_local_root(self):
        self.assertEqual(move._ms_rewrite("/root/proj/a/b", self.R, "C:/Dev/x/proj"), "C:/Dev/x/proj/a/b")
        self.assertEqual(move._ms_rewrite("C:\\Dev\\x\\proj\\a", "C:/Dev/x/proj", self.R), "/root/proj/a")

    def test_chat_with_json_tool_arguments_round_trips(self):
        args = json.dumps({"path": "C:\\Dev\\x\\proj\\a.py", "cwd": "C:\\Dev\\x\\proj"})
        chat = json.dumps({"id": "c1", "messages": [{"role": "assistant", "tool": "write", "args": args,
                                                     "content": "saved C:\\Dev\\x\\proj\\a.py"}]}).encode()
        forms = {}
        up = json.loads(move._ms_transform("chats/c1.json", chat, self.L, self.R, forms))
        m = up["messages"][0]
        self.assertEqual(json.loads(m["args"]), {"path": "/root/proj/a.py", "cwd": "/root/proj"})
        self.assertEqual(m["content"], "saved /root/proj/a.py")
        back = json.loads(move._ms_transform("chats/c1.json", json.dumps(up).encode(), self.R, self.L, forms))
        self.assertEqual(json.loads(back["messages"][0]["args"]), json.loads(args))
        self.assertEqual(back["messages"][0]["content"], "saved C:\\Dev\\x\\proj\\a.py")

    def test_terms_and_checkpoints_paths(self):
        terms = json.dumps([{"id": "t1", "by": "o", "cwd": "\\\\?\\C:\\Dev\\x\\proj\\sub"}]).encode()
        forms = {}
        up = json.loads(move._ms_transform("terms.json", terms, self.L, self.R, forms))
        self.assertEqual(up[0]["cwd"], "/root/proj/sub")
        back = json.loads(move._ms_transform("terms.json", json.dumps(up).encode(), self.R, self.L, forms))
        self.assertEqual(back[0]["cwd"], "\\\\?\\C:\\Dev\\x\\proj\\sub")
        cp = json.dumps({"at": 1, "files": [{"path": "C:\\Dev\\x\\proj\\a.py", "before": "x"}]}).encode()
        self.assertEqual(json.loads(move._ms_transform("cp/c1/1.json", cp, self.L, self.R, {}))["files"][0]["path"], "/root/proj/a.py")

    def test_unc_root(self):
        unc = "\\\\srv\\share\\proj"
        self.assertEqual(move._ms_rewrite("\\\\srv\\share\\proj\\a.py", unc, self.R, {}), "/root/proj/a.py")
        self.assertEqual(move._ms_rewrite("/root/proj/a.py", self.R, unc, {}), "\\\\srv\\share\\proj\\a.py")


class LocalCodeTest(unittest.TestCase):
    """stop_local_code / start_local_code with throwaway HOMEs; the "lpws" is a plain python http server we start (its pid only)."""

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="lpc-move-state-"))
        self._env = {k: os.environ.get(k) for k in ("HOME", "USERPROFILE", "LP_HOME")}
        os.environ["HOME"] = os.environ["USERPROFILE"] = os.path.join(self.tmp, "home")
        os.environ.pop("LP_HOME", None)
        self.proj = os.path.join(self.tmp, "home", "proj")
        os.makedirs(self.proj)
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.wait()
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        if "lpc-move-state-" in self.tmp and self.tmp.startswith(os.path.realpath(tempfile.gettempdir())):
            shutil.rmtree(self.tmp)

    def _server(self):
        import subprocess
        import sys
        import time
        from lp.lpc import registry
        www = os.path.join(self.tmp, "www")
        _w(os.path.join(www, "healthz"), "ok")
        port = registry.free_port()
        p = subprocess.Popen([sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1", "--directory", www],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(p)
        for _ in range(100):
            if registry.http_get(port, "/healthz", timeout=0.2)[0] == 200:
                break
            time.sleep(0.05)
        return p, port

    def test_stop_none_running(self):
        self.assertFalse(move.stop_local_code(self.proj))

    def test_stop_the_registry_entry(self):
        from lp.lpc import registry
        p, port = self._server()
        registry.write(self.proj, "code", {"pid": p.pid, "port": port, "state": move.state_dir(self.proj), "health": "/healthz"})
        self.assertTrue(move.stop_local_code(self.proj))
        self.assertIsNotNone(p.poll(), "its pid was stopped")
        self.assertIsNone(registry.read(self.proj, "code"))
        self.assertFalse(move.stop_local_code(self.proj), "idempotent")

    def test_stop_the_hub_child_found_by_server_json(self):
        from lp.lpc import registry
        p, port = self._server()
        _w(os.path.join(move.state_dir(self.proj), "server.json"), json.dumps({"pid": p.pid, "port": port, "root": self.proj}))
        self.assertTrue(move.stop_local_code(self.proj))
        self.assertIsNotNone(p.poll())
        self.assertIsNone(registry.read(self.proj, "code"))

    def test_dead_entry_is_dropped(self):
        from lp.lpc import registry
        registry.write(self.proj, "code", {"pid": 999999, "port": 1, "state": "x"})
        self.assertFalse(move.stop_local_code(self.proj))
        self.assertIsNone(registry.read(self.proj, "code"))

    def test_start_reuses_and_refuses_while_frozen(self):
        from unittest import mock
        from lp.lpc import servers
        with mock.patch.object(servers, "ensure", return_value=({"port": 4242, "pid": 7}, True)) as ens:
            self.assertEqual(move.start_local_code(self.proj), {"port": 4242, "pid": 7, "reused": True})
            ens.assert_called_once_with(self.proj, "code")
            _w(os.path.join(move.state_dir(self.proj), move.LOCK), "{}")
            with self.assertRaises(move.MoveStateError):
                move.start_local_code(self.proj)
            self.assertEqual(ens.call_count, 1)


@unittest.skipIf(os.name == "nt", "the box side here is a local POSIX sh; and Windows has no 0o500 folders (the freeze there is moved.json only)")
class CheckpointTest(unittest.TestCase):
    """checkpoint_state on the testkit (tests/gpulink_fakes.py): real Remote over the fake ssh, a throwaway LP_HOME."""

    def setUp(self):
        from tests import gpulink_fakes as gf
        from lp.gpurent.link.remote import Remote
        self.gf = gf
        self.kit = gf.Kit()
        self.addCleanup(self.kit.close)
        self.addCleanup(self._thaw)
        self.remote = Remote.from_rec(self.kit.rec())
        self.proj = os.path.realpath(self.kit.tmp("proj"))
        self.sdir = move.state_dir(self.proj)
        self.assertTrue(os.path.realpath(self.sdir).startswith(os.path.realpath(self.kit.base)), "never the real ~/.logicpacks")
        _w(f"{self.sdir}/chats/c1.json", json.dumps({"id": "c1", "updated": 1, "messages": [{"role": "user", "content": "in %s" % self.proj}]}))
        _w(f"{self.sdir}/chats/c2.json", json.dumps({"id": "c2", "updated": 2, "messages": []}))
        _w(f"{self.sdir}/keys/owner.env", "LOCAL")
        self.up = move.push_state(self.remote, self.proj)
        self.rstate = self.up["remote_state"]
        self.rroot = self.up["remote_root"]
        self.lock_before = _r(f"{self.sdir}/{move.LOCK}")
        self.backup_before = _r(f"{self.sdir}/{move.BACKUP}", "rb")

    def _thaw(self):
        for d, _ds, fs in os.walk(self.kit.base):
            for x in [d] + [os.path.join(d, f) for f in fs]:
                try:
                    os.chmod(x, 0o700 if os.path.isdir(x) else 0o600)
                except OSError:
                    pass

    def _frozen_ok(self):
        self.assertEqual(_r(f"{self.sdir}/{move.LOCK}"), self.lock_before)
        self.assertEqual(_r(f"{self.sdir}/{move.BACKUP}", "rb"), self.backup_before)
        for d in ("chats",):
            self.assertEqual(stat.S_IMODE(os.stat(f"{self.sdir}/{d}").st_mode), 0o500)
            for f in os.listdir(f"{self.sdir}/{d}"):
                self.assertEqual(stat.S_IMODE(os.stat(f"{self.sdir}/{d}/{f}").st_mode), 0o400, f)
        self.assertFalse(os.path.exists(f"{self.sdir}/.moved-pull"))

    def test_checkpoint_brings_the_box_state_and_stays_frozen(self):
        c1 = _j(f"{self.rstate}/chats/c1.json")
        c1["messages"].append({"role": "assistant", "content": "saved %s/out.pt, key %s" % (self.rroot, TOKEN)})
        _w(f"{self.rstate}/chats/c1.json", json.dumps(c1))
        os.remove(f"{self.rstate}/chats/c2.json")
        _w(f"{self.rstate}/chats/c3.json", json.dumps({"id": "c3", "updated": 9, "messages": []}))
        _w(f"{self.rstate}/chats/.env", "K=%s" % TOKEN)
        _w(f"{self.rstate}/{move.LOCK}", '{"evil": 1}')
        _w(f"{self.rstate}/auth.json", "REMOTE")
        r = move.checkpoint_state(self.remote, self.proj)
        self.assertTrue(r["changed"])
        self.assertEqual(r["chat"], "c3")
        self.assertIsNotNone(move.frozen(self.proj))
        self._frozen_ok()
        got = _r(f"{self.sdir}/chats/c1.json")
        self.assertIn(self.proj + "/out.pt", got)
        self.assertNotIn(TOKEN, got)
        self.assertFalse(os.path.exists(f"{self.sdir}/chats/c2.json"))
        self.assertTrue(os.path.exists(f"{self.sdir}/chats/c3.json"))
        self.assertFalse(os.path.exists(f"{self.sdir}/chats/.env"))
        self.assertFalse(os.path.exists(f"{self.sdir}/auth.json"))
        self.assertEqual(_r(f"{self.sdir}/keys/owner.env"), "LOCAL")
        with self.assertRaises(PermissionError):
            _w(f"{self.sdir}/chats/new.json", "{}")

    def test_checkpoint_is_cheap_when_nothing_changed_and_repeatable(self):
        self.assertTrue(move.checkpoint_state(self.remote, self.proj)["changed"])
        n = self.kit.ssh_count()
        for _ in range(3):
            r = move.checkpoint_state(self.remote, self.proj)
            self.assertFalse(r["changed"])
        self.assertEqual(self.kit.ssh_count() - n, 3, "one ssh round per unchanged checkpoint")
        self._frozen_ok()
        _w(f"{self.rstate}/chats/c4.json", json.dumps({"id": "c4", "updated": 10}))
        self.assertTrue(move.checkpoint_state(self.remote, self.proj)["changed"])
        self.assertTrue(os.path.exists(f"{self.sdir}/chats/c4.json"))
        self._frozen_ok()
        # the end of the move still works after checkpoints
        r = move.pull_state(self.remote, self.proj)
        self.assertIn("chats/c4.json", r["files"])
        self.assertIsNone(move.frozen(self.proj))
        self.assertFalse(os.path.exists(f"{self.sdir}/.moved-ckpt"))
        self.assertTrue(os.access(f"{self.sdir}/chats", os.W_OK))

    def test_checkpoint_needs_a_move_and_a_reachable_box(self):
        os.environ["LPC_FAKE_SSH_DOWN"] = "1"
        try:
            with self.assertRaises(move.MoveStateError):
                move.checkpoint_state(self.remote, self.proj)
        finally:
            os.environ.pop("LPC_FAKE_SSH_DOWN", None)
        self._frozen_ok()
        self.assertTrue(os.path.exists(f"{self.sdir}/chats/c1.json"))
        move.unfreeze(self.proj)
        with self.assertRaises(move.MoveStateError):
            move.checkpoint_state(self.remote, self.proj)


if __name__ == "__main__":
    unittest.main()
