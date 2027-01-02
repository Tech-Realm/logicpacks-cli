"""lp.gpuprov.modal_sbx: Modal sandboxes as ssh boxes. No network, no spend: a fake Modal wrapper (and a fake `modal`
module for the wrapper itself); the end-to-end runs the real read-only command in a child Python."""
import json
import os
import subprocess
import sys
import time
import types

if "pytest" in sys.modules:   # run by pytest itself
    import pytest
else:                         # python -m unittest (CI, x86 suite) has no pytest: tests/pytest_compat.py runs these
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import pytest_compat as pytest

from lp.gpuprov import modal_sbx as M
from lp.util import LpError

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PUB = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGv0ZXN0a2V5Zm9ydGVzdHNvbmx5bm90cmVhbDAwMDA lpc-test"


class FakeApi:
    """same methods as M.ModalApi; records calls; sandboxes in a dict"""

    def __init__(self, installed=True, token=True, tunnel_after=1, ends_after_terminate=0, listed=None):
        self._installed, self._token = installed, token
        self.sbs = {}
        self.calls = []
        self.tunnel_after = tunnel_after          # polls of tunnel() that answer None first
        self.ends_after_terminate = ends_after_terminate   # status() calls after terminate that still say running
        self.listed = listed or []
        self.n = 0

    def installed(self):
        return self._installed

    def has_token(self):
        return self._token

    def create(self, gpu, cmd, timeout_s, tags):
        self.n += 1
        sid = "sb-%04d" % self.n
        self.sbs[sid] = {"gpu": gpu, "cmd": cmd, "timeout_s": timeout_s, "tags": dict(tags), "exit": None, "tpolls": 0,
                         "terminated": False, "after": 0}
        self.calls.append(("create", gpu, timeout_s))
        return sid

    def _get(self, sid):
        if sid not in self.sbs:
            raise M.SandboxGone("no %s" % sid)
        return self.sbs[sid]

    def tunnel(self, sid, port=22, wait_s=5):
        s = self._get(sid)
        s["tpolls"] += 1
        if s["tpolls"] <= self.tunnel_after:
            return None
        return ("r3.modal.host", 40022)

    def status(self, sid):
        s = self._get(sid)
        if s["terminated"] and s["exit"] is None:
            s["after"] += 1
            if s["after"] > self.ends_after_terminate:
                s["exit"] = 137
        return s["exit"]

    def terminate(self, sid):
        self._get(sid)["terminated"] = True
        self.calls.append(("terminate", sid))

    def list(self, tags):
        self.calls.append(("list", dict(tags)))
        return [x for x in self.listed if all(x["tags"].get(k) == v for k, v in tags.items())]


@pytest.fixture(autouse=True)
def _offline(monkeypatch, tmp_path):
    """no test reaches the real Modal: the TCP check answers at once unless a test sets its own; the breaker file
    lives in this test's LP_HOME"""
    monkeypatch.setenv("LP_HOME", str(tmp_path / "lphome"))
    monkeypatch.setattr(M, "tcp_connect", lambda host, port, timeout: None)
    for k in ("MODAL_SERVER_URL", "LPC_MODAL_CONNECT_TIMEOUT_S", "LPC_MODAL_CALL_DEADLINE_S", "LPC_MODAL_CREATE_DEADLINE_S",
              "LPC_MODAL_BREAKER_S"):
        monkeypatch.delenv(k, raising=False)


def prov(api=None, **kw):
    saved = []
    p = M.ModalSandboxRental(api=api or FakeApi(), owner_id=lambda: "abcdef123456", known_ids=kw.pop("known", lambda: set()),
                             save=lambda r: saved.append(dict(r)), load=kw.pop("load", lambda mid: None),
                             log_event=kw.pop("log", lambda ev: None), sleep=lambda s: None, clock=lambda: 1000, **kw)
    return p, saved


# ------------------------------------------------------------------ ready
def test_ready_without_the_package(monkeypatch):
    monkeypatch.setitem(sys.modules, "modal", None)       # import modal -> ImportError
    ok, why = M.ModalSandboxRental().ready()
    assert ok is False
    assert why == "pip install modal and run modal token new"


def test_ready_needs_a_token_then_ok():
    assert prov(FakeApi(token=False))[0].ready() == (False, M.TOKEN_HELP)
    assert prov(FakeApi())[0].ready() == (True, "")


def test_has_token_reads_env_or_config_without_printing(monkeypatch, tmp_path):
    api = M.ModalApi()
    monkeypatch.delenv("MODAL_TOKEN_ID", raising=False)
    monkeypatch.delenv("MODAL_TOKEN_SECRET", raising=False)
    monkeypatch.setenv("MODAL_CONFIG_PATH", str(tmp_path / "none.toml"))
    assert api.has_token() is False
    cfg = tmp_path / "modal.toml"
    cfg.write_text('[default]\ntoken_id = "ak-x"\ntoken_secret = "as-y"\n')
    monkeypatch.setenv("MODAL_CONFIG_PATH", str(cfg))
    assert api.has_token() is True
    monkeypatch.setenv("MODAL_CONFIG_PATH", str(tmp_path / "none.toml"))
    monkeypatch.setenv("MODAL_TOKEN_ID", "ak-x")
    monkeypatch.setenv("MODAL_TOKEN_SECRET", "as-y")
    assert api.has_token() is True


@pytest.mark.parametrize("txt,want", [
    ('# token_id removed\n', False),
    ('[default]\n# token_id = "x"\n', False),
    ('[default]\ntoken_id = ""\ntoken_secret = "s"\n', False),
    ('[default]\ntoken_id = "ak-x"\n', False),                                   # no secret
    ('[default]\ntoken_id = "ak-x"\ntoken_secret = "as-y"\n', True),
    ('[work]\ntoken_id = "ak-x"\ntoken_secret = "as-y"\n', False),              # not the active profile
    ('[old]\ntoken_id = "a"\ntoken_secret = "b"\n[work]\ntoken_id = "ak-x"\ntoken_secret = "as-y"\nactive = true\n', True),
    ('[work]\ntoken_id = "ak-x"\ntoken_secret = "as-y"\nactive = true\n[default]\n', True),
    ('not toml at all [[[', False),
])
def test_has_token_parses_the_active_profile(monkeypatch, tmp_path, txt, want):
    monkeypatch.delenv("MODAL_TOKEN_ID", raising=False)
    monkeypatch.delenv("MODAL_TOKEN_SECRET", raising=False)
    monkeypatch.delenv("MODAL_PROFILE", raising=False)
    cfg = tmp_path / "modal.toml"
    cfg.write_text(txt)
    monkeypatch.setenv("MODAL_CONFIG_PATH", str(cfg))
    assert M.ModalApi().has_token() is want


def test_toml_fallback_reader_matches():
    txt = '[a]\ntoken_id = "x"  # c\nactive = true\n[b]\ntoken_secret = \'y\'\n'
    assert M.parse_toml(txt) == {"a": {"token_id": "x", "active": True}, "b": {"token_secret": "y"}}


def test_modal_profile_env_wins(monkeypatch):
    monkeypatch.setenv("MODAL_PROFILE", "b")
    assert M.active_profile({"a": {"active": True, "token_id": "1"}, "b": {"token_id": "2"}}) == {"token_id": "2"}


def test_ready_when_modal_is_installed_but_broken(monkeypatch):
    def boom(self):
        raise TypeError("Descriptors cannot be created directly")
    monkeypatch.setattr(M.ModalApi, "_modal", boom)
    ok, why = M.ModalSandboxRental().ready()
    assert ok is False and "does not load" in why and "TypeError" in why and "pip install -U modal" in why


# ------------------------------------------------------------------ GPU names, offers
@pytest.mark.parametrize("typed,want", [("H100", "H100"), ("h100", "H100"), ("NVIDIA H100", "H100"), ("a10g", "A10"),
                                        ("A10", "A10"), ("a100", "A100-40GB"), ("A100-80GB", "A100-80GB"),
                                        ("l40s", "L40S"), ("Tesla T4", "T4"), ("rtx pro 6000", "RTX-PRO-6000"),
                                        ("RTX 6000 Pro", "RTX-PRO-6000"), ("A100 80GB", "A100-80GB"),
                                        ("A100 40GB", "A100-40GB"), ("H200 SXM", "H200"), ("Nvidia H200 SXM", "H200")])
def test_gpu_mapping(typed, want):
    assert M.map_gpu(typed) == (want, None)


def test_rtx4090_not_offered_nearest_listed():
    g, choices = M.map_gpu("RTX4090")
    assert g is None
    assert choices == ["L4", "A10", "T4"]           # 24 GB first (cheapest first), then the closest VRAM
    p, _ = prov()
    assert p.offers("RTX4090") == []
    assert "Modal has no RTX4090 (24 GB)" in p.note
    assert "Nearest on Modal: L4 (24 GB" in p.note and "A10 (24 GB" in p.note
    assert "H100" in p.note                           # the full list too
    with pytest.raises(LpError) as e:
        M.gpu_or_raise("4090")
    assert e.value.code == 2 and "L4" in str(e.value)


def test_unknown_vram_gpu_gets_cheapest():
    assert M.map_gpu("FooGPU 9000") == (None, ["T4", "L4", "A10"])


def test_offers_are_list_prices_billed_per_second():
    p, _ = prov()
    rows = p.offers("any", limit=50)
    assert [r["gpu"] for r in rows] == sorted(M.GPUS, key=M.usd_h)
    assert len(rows) == len(M.GPUS)
    for r in rows:
        assert r["provider"] == "modal" and r["list_price"] is True
        assert "billed per second by Modal" in r["where"] and "billed per second by Modal" in r["price_note"]
        assert "list price" in r["price_note"] and M.PRICES_AS_OF in r["price_note"]
        assert r["dph"] > r["gpu_dph"] > 0               # all-in includes the CPU and memory
    h = p.offers("H100")
    assert len(h) == 1 and h[0]["id"] == "H100" and h[0]["vram_gb"] == 80
    assert h[0]["gpu_dph"] == round(0.001192 * 3600, 4)
    assert len(p.offers("", limit=3)) == 3
    assert p.offers("", limit=0) == []


# ------------------------------------------------------------------ lifecycle
def test_lifecycle_rent_poll_tunnel_stop():
    api = FakeApi(tunnel_after=1)
    ledger = []
    p, saved = prov(api, log=ledger.append)
    rec = {"id": "gpu-7f3a"}
    offer = p.offers("H100")[0]
    p.rent(rec, offer, PUB, {"hours": 2})
    assert rec["provider_id"] == "sb-0001" and rec["provider"] == "modal" and rec["gpu"] == "H100"
    assert rec["timeout_s"] == 7200 and rec["modal_deadline"] == 1000 + 7200 and rec["billing_start"] == 1000
    assert saved[0].get("provider_id") is None and saved[-1]["provider_id"] == "sb-0001"   # saved before and after create
    sb = api.sbs["sb-0001"]
    assert sb["gpu"] == "H100" and sb["timeout_s"] == 7200
    assert sb["tags"] == {"lpc": "1", "lpc_id": "gpu-7f3a", "lpc_owner": "abcdef123456", "lpc_gpu": "H100",
                          "lpc_start": "1000", "lpc_deadline": "8200"}
    assert len(ledger) == 1
    ev = ledger[0]
    assert ev["event"] == "rent" and ev["provider"] == "modal" and ev["provider_id"] == "sb-0001" and ev["gpu"] == "H100"
    assert ev["dph"] == M.usd_h("H100") and ev["max_hours"] == 2 and ev["deadline"] == 8200
    assert "sshd -D" in sb["cmd"] and "authorized_keys" in sb["cmd"] and "PasswordAuthentication=no" in sb["cmd"]
    assert PUB in sb["cmd"]

    first = p.poll(rec)
    assert first == {"state": "loading", "msg": "waiting for Modal's ssh tunnel", "conn": None}
    run = p.poll(rec)
    assert run["state"] == "running"
    assert run["conn"] == {"host": "r3.modal.host", "port": 40022, "user": "root"}
    assert p.gone(rec) is False
    p.after_ssh(rec, lambda c: None)

    p.stop(rec)
    assert ("terminate", "sb-0001") in api.calls
    assert p.gone(rec) is True
    assert p.poll(rec)["state"] == "gone"


def test_timeout_clamped_to_modal_limits():
    assert M.timeout_for({"hours": 100}) == 24 * 3600
    assert M.timeout_for({"hours": 0.01}) == 60
    assert M.timeout_for({"hours": 0.5}) == 1800
    assert M.timeout_for({}) == 3600
    assert M.timeout_for({"hours": "2"}) == 7200
    # the session's deadline wins over hours, so Modal ends it when lpc would
    assert M.timeout_for({"hours": 1}, {"deadline": 1000 + 3000}, now=1000) == 3000


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), "abc", -1, 0, [1]])
def test_timeout_rejects_bad_hours_plainly(bad):
    with pytest.raises(LpError) as e:
        M.timeout_for({"hours": bad})
    assert e.value.code == 2 and "hours" in str(e.value)


def test_rent_records_when_modal_ends_later_than_the_session_deadline():
    p, saved = prov()
    rec = {"id": "gpu-short", "deadline": 1000 + 30}       # 30 s asked; Modal's shortest is MIN_TIMEOUT_S
    p.rent(rec, {"gpu": "T4"}, PUB, {"hours": 0.01})
    assert rec["timeout_s"] == M.MIN_TIMEOUT_S
    assert rec["deadline_requested"] == 1030 and rec["deadline"] == rec["modal_deadline"] == 1000 + M.MIN_TIMEOUT_S


def test_rent_refuses_bad_key_and_unknown_gpu_before_spending():
    api = FakeApi()
    p, _ = prov(api)
    with pytest.raises(LpError):
        p.rent({"id": "g1"}, {"gpu": "H100"}, "ssh-ed25519 AAAA'; rm -rf / #", {"hours": 1})
    with pytest.raises(LpError) as e:
        p.rent({"id": "g2"}, {"gpu": "RTX4090"}, PUB, {"hours": 1})
    assert e.value.code == 2 and "Nearest on Modal" in str(e.value)
    assert api.sbs == {}


def test_poll_gone_when_unknown_or_ended():
    api = FakeApi()
    p, _ = prov(api)
    assert p.poll({"id": "x", "provider_id": "sb-nope"})["state"] == "gone"
    assert p.poll({"id": "x"})["state"] == "gone"
    rec = {"id": "g"}
    p.rent(rec, {"gpu": "T4"}, PUB, {"hours": 1})
    api.sbs[rec["provider_id"]]["exit"] = 0
    r = p.poll(rec)
    assert r["state"] == "gone" and "exit 0" in r["msg"]


# ------------------------------------------------------------------ stop
def test_stop_confirms_after_a_few_checks():
    api = FakeApi(ends_after_terminate=3)
    sleeps = []
    p = M.ModalSandboxRental(api=api, owner_id=lambda: "abcdef123456", known_ids=set, save=lambda r: None,
                             sleep=sleeps.append, stop_interval=5.0)
    rec = {"id": "g"}
    p.rent(rec, {"gpu": "L4"}, PUB, {"hours": 1})
    p.stop(rec)
    assert len(sleeps) == 3 and p.gone(rec)


def test_stop_raises_when_it_keeps_running():
    api = FakeApi(ends_after_terminate=10 ** 6)
    p, _ = prov(api, stop_tries=4)
    rec = {"id": "gpu-x"}
    p.rent(rec, {"gpu": "L4"}, PUB, {"hours": 1})
    with pytest.raises(LpError) as e:
        p.stop(rec)
    assert "still runs" in str(e.value) and "sb-0001" in str(e.value)


def test_stop_noop_without_id_and_ok_when_already_gone():
    api = FakeApi()
    p, _ = prov(api)
    p.stop({"id": "g"})
    p.stop({"id": "g", "provider_id": "sb-missing"})
    assert not [c for c in api.calls if c[0] == "terminate"]


# ------------------------------------------------------------------ adopt
def test_adopt_finds_only_own_unknown_lpc_sandboxes():
    listed = [{"id": "sb-a", "tags": {"lpc": "1", "lpc_id": "gpu-lost", "lpc_owner": "abcdef123456"}},
              {"id": "sb-b", "tags": {"lpc": "1", "lpc_id": "gpu-known", "lpc_owner": "abcdef123456"}},
              {"id": "sb-c", "tags": {"lpc": "1", "lpc_id": "gpu-other", "lpc_owner": "999999999999"}},
              {"id": "sb-d", "tags": {"app": "theirs"}}]
    p, saved = prov(FakeApi(listed=listed), known=lambda: {"sb-b"})
    notes = p.adopt()
    assert len(notes) == 1 and "gpu-lost" in notes[0] and "sb-a" in notes[0]
    assert saved == [{"id": "gpu-lost", "image": "lpc-gpu", "lpc": True, "created": 1000, "provider": "modal",
                      "provider_id": "sb-a", "state": "running", "billing_start": 1000, "end_reason": None, "ended": None,
                      "adopted": True}]


def test_adopt_merges_into_the_existing_record_and_keeps_billing():
    """the crash case: rent() saved the record (dph, deadline, image...) but not the sandbox id"""
    existing = {"id": "gpu-7f3a", "image": "lpc-gpu", "lpc": True, "provider": "modal", "state": "creating", "created": 900,
                "gpu": "H100", "dph": 4.9, "max_hours": 2, "deadline": 900 + 7200, "idle_stop_minutes": 30,
                "timeout_s": 7200}
    listed = [{"id": "sb-a", "tags": {"lpc": "1", "lpc_id": "gpu-7f3a", "lpc_owner": "abcdef123456", "lpc_gpu": "H100",
                                      "lpc_start": "905", "lpc_deadline": str(905 + 7200)}}]
    p, saved = prov(FakeApi(listed=listed), load=lambda mid: dict(existing) if mid == "gpu-7f3a" else None)
    assert p.adopt() and len(saved) == 1
    r = saved[0]
    for k in ("image", "created", "gpu", "dph", "max_hours", "idle_stop_minutes", "timeout_s"):
        assert r[k] == existing[k], k
    assert r["provider_id"] == "sb-a" and r["state"] == "running" and r["billing_start"] == 905
    assert r["deadline"] == 905 + 7200 == r["modal_deadline"]          # the later of the two: the real worst case


def test_adopt_without_a_record_fills_billing_from_tags():
    listed = [{"id": "sb-z", "tags": {"lpc": "1", "lpc_id": "gpu-gone", "lpc_owner": "abcdef123456", "lpc_gpu": "L4",
                                      "lpc_start": "500", "lpc_deadline": "4100"}}]
    p, saved = prov(FakeApi(listed=listed))
    p.adopt()
    r = saved[0]
    assert r["dph"] == M.usd_h("L4") and r["gpu"] == "L4" and r["billing_start"] == 500 and r["created"] == 500
    assert r["deadline"] == 4100 and r["max_hours"] == 1.0 and r["timeout_s"] == 3600


def test_adopt_with_the_real_store_counts_cost(monkeypatch, tmp_path):
    monkeypatch.setenv("LP_HOME", str(tmp_path))
    from lp.machine import store
    store.save({"id": "gpu-aa11bb", "image": "lpc-gpu", "lpc": True, "provider": "modal", "state": "creating",
                "created": 900, "gpu": "H100", "dph": 4.9, "deadline": 900 + 7200, "max_hours": 2})
    owner = store.owner_id()
    listed = [{"id": "sb-q", "tags": {"lpc": "1", "lpc_id": "gpu-aa11bb", "lpc_owner": owner, "lpc_gpu": "H100",
                                      "lpc_start": "905", "lpc_deadline": str(905 + 7200)}}]
    p = M.ModalSandboxRental(api=FakeApi(listed=listed), clock=lambda: 905 + 3600)
    assert p.adopt()
    r = store.load("gpu-aa11bb")
    assert r["dph"] == 4.9 and r["provider_id"] == "sb-q" and r["billing_start"] == 905
    assert store.cost_of(r, until=905 + 3600) == pytest.approx(4.9)


def test_adopt_reports_list_failure():
    class Boom(FakeApi):
        def list(self, tags):
            raise RuntimeError("network down")
    notes = prov(Boom())[0].adopt()
    assert notes and "modal list failed" in notes[0]


# ------------------------------------------------------------------ the wrapper itself, over a fake `modal` module
def fake_modal_module(state):
    mod = types.ModuleType("modal")

    class NotFoundError(Exception):
        pass

    class ConnectionError(Exception):          # like modal.exception.ConnectionError: not an LpError
        pass

    mod.exception = types.SimpleNamespace(NotFoundError=NotFoundError, ConnectionError=ConnectionError)

    class Image:
        @staticmethod
        def debian_slim():
            return Image()

        def apt_install(self, *pk):
            state["apt"] = pk
            return self

    class App:
        app_id = "ap-1"

        @staticmethod
        def lookup(name, create_if_missing=False):
            state["app"] = (name, create_if_missing)
            return App()

    class Tunnel:
        unencrypted_host, unencrypted_port = "r9.modal.host", 41022

    class Sandbox:
        def __init__(self, sid):
            self.object_id = sid

        @staticmethod
        def create(*args, **kw):
            if state.get("down"):
                raise ConnectionError("Deadline exceeded")
            state["create"] = (args, kw)
            sb = Sandbox("sb-real")
            state["sbs"]["sb-real"] = {"tags": dict(kw.get("tags") or {}), "exit": None}
            return sb

        @staticmethod
        def from_id(sid):
            if state.get("down"):
                raise ConnectionError("Could not connect to the Modal server")
            if sid not in state["sbs"]:
                raise NotFoundError("Sandbox not found")
            return Sandbox(sid)

        @staticmethod
        def list(app_id=None, tags=None):
            state["list"] = (app_id, tags)
            return [Sandbox(s) for s in state["sbs"]]

        def get_tags(self):
            return state["sbs"][self.object_id]["tags"]

        def tunnels(self, timeout=50):
            return {22: Tunnel()}

        def poll(self):
            if state.get("poll_down"):
                raise ConnectionError("Deadline exceeded")
            return state["sbs"][self.object_id]["exit"]

        def terminate(self):
            if state.get("poll_down"):
                raise ConnectionError("Deadline exceeded")
            state["sbs"][self.object_id]["exit"] = 137
            state.setdefault("terminated", []).append(self.object_id)

    mod.Image, mod.App, mod.Sandbox = Image, App, Sandbox
    return mod


def test_modal_api_wrapper_drives_the_package(monkeypatch):
    st = {"sbs": {}}
    monkeypatch.setitem(sys.modules, "modal", fake_modal_module(st))
    api = M.ModalApi()
    assert api.installed()
    p = M.ModalSandboxRental(api=api, owner_id=lambda: "abcdef123456", known_ids=lambda: {"sb-real"},
                             save=lambda r: None, log_event=lambda e: None, sleep=lambda s: None)
    rec = {"id": "gpu-real"}
    p.rent(rec, {"gpu": "A10"}, PUB, {"hours": 1})
    args, kw = st["create"]
    assert args[:2] == ("sh", "-c") and "sshd" in args[2]
    assert kw["gpu"] == "A10" and kw["timeout"] == 3600 and kw["unencrypted_ports"] == [22]
    assert kw["tags"]["lpc"] == "1" and kw["tags"]["lpc_id"] == "gpu-real"     # tagged in the create call itself
    assert st["apt"] == ("openssh-server",) and st["app"] == ("lpc-gpu", True)
    assert st["sbs"]["sb-real"]["tags"]["lpc"] == "1"
    assert p.poll(rec)["conn"] == {"host": "r9.modal.host", "port": 41022, "user": "root"}
    assert p.adopt() == []                 # the record knows sb-real
    assert st["list"] == ("ap-1", {"lpc": "1", "lpc_owner": "abcdef123456"})
    p.stop(rec)
    assert st["terminated"] == ["sb-real"] and p.gone(rec)
    assert p.poll({"id": "z", "provider_id": "sb-none"})["state"] == "gone"


def test_modal_down_is_a_plain_lperror_everywhere(monkeypatch):
    """Modal's API not answering must never surface as a raw modal exception: the session catches only LpError"""
    st = {"sbs": {}}
    monkeypatch.setitem(sys.modules, "modal", fake_modal_module(st))
    p = M.ModalSandboxRental(api=M.ModalApi(), owner_id=lambda: "abcdef123456", known_ids=set, save=lambda r: None,
                             log_event=lambda e: None, sleep=lambda s: None, stop_tries=3)
    rec = {"id": "gpu-real"}
    p.rent(rec, {"gpu": "T4"}, PUB, {"hours": 1})
    for flag in ("down", "poll_down"):
        st[flag] = True
        for call in (p.poll, p.gone):
            p.api.breaker.reset()
            with pytest.raises(LpError) as e:
                call(rec)
            assert type(e.value) is M.ModalUnreachable and "Modal unreachable" in str(e.value)
            assert e.value.code == 12
        p.api.breaker.reset()
        with pytest.raises(LpError) as e:
            p.stop(rec)
        assert "run lpc gpu stop gpu-real" in str(e.value) and "Modal unreachable" in str(e.value)
        st[flag] = False
        p.api.breaker.reset()
    st["down"] = True
    with pytest.raises(LpError) as e:
        p.rent({"id": "gpu-2"}, {"gpu": "T4"}, PUB, {"hours": 1})
    assert "Modal unreachable (create" in str(e.value)
    with pytest.raises(M.ModalDown):
        M.ModalApi().status("sb-real")

    # an error that is not the network (auth, a bad argument) stays "did not answer" and does not open the breaker
    st["down"] = False
    api = M.ModalApi()
    api.breaker.reset()
    with pytest.raises(M.ModalDown) as e:
        api._call("status", lambda: (_ for _ in ()).throw(ValueError("Token is invalid")))
    assert type(e.value) is M.ModalDown and "Modal did not answer (status): Token is invalid" in str(e.value)
    assert api.breaker.state() is None


def test_stop_keeps_confirming_through_a_blip():
    class Blip(FakeApi):
        n_status = 0

        def status(self, sid):
            self.n_status += 1
            if self.n_status == 1:
                raise M.ModalDown("Modal did not answer (status): blip")
            return super().status(sid)
    api = Blip()
    p, _ = prov(api)
    rec = {"id": "g"}
    p.rent(rec, {"gpu": "L4"}, PUB, {"hours": 1})
    p.stop(rec)
    assert api.n_status >= 2


def test_provider_wraps_raw_errors_from_any_api():
    class Raw(FakeApi):
        def status(self, sid):
            raise OSError("socket closed")
    p, _ = prov(Raw())
    with pytest.raises(LpError):
        p.poll({"id": "g", "provider_id": "sb-1"})
    with pytest.raises(LpError):
        p.gone({"id": "g", "provider_id": "sb-1"})


def test_default_save_and_ledger_are_the_local_store(monkeypatch, tmp_path):
    """M5 may build ModalSandboxRental() bare: the record and the ledger must still land on disk"""
    monkeypatch.setenv("LP_HOME", str(tmp_path))
    from lp.machine import store
    p = M.ModalSandboxRental(api=FakeApi())
    rec = {"id": "gpu-c0ffee", "image": "lpc-gpu", "lpc": True, "created": int(time.time()),
           "deadline": int(time.time()) + 3600}
    p.rent(rec, {"gpu": "T4"}, PUB, {"hours": 1})
    assert store.load("gpu-c0ffee")["provider_id"] == "sb-0001"
    evs = [e for e in store.events() if e.get("event") == "rent"]
    assert len(evs) == 1 and evs[0]["provider"] == "modal" and evs[0]["provider_id"] == "sb-0001"


# ------------------------------------------------------------------ idle auto-stop
def test_rent_with_idle_minutes_puts_the_guard_in_the_command():
    api = FakeApi()
    p, _ = prov(api)
    rec = {"id": "g"}
    p.rent(rec, {"gpu": "T4"}, PUB, {"hours": 1, "idle_minutes": 30})
    cmd = api.sbs[rec["provider_id"]]["cmd"]
    assert rec["idle_guard"] is True and M.GUARD_PID in cmd and "lim=1800" in cmd
    assert cmd.index(M.GUARD_PID) < cmd.index("exec /usr/sbin/sshd")
    rec2 = {"id": "g2"}
    p.rent(rec2, {"gpu": "T4"}, PUB, {"hours": 1, "idle_minutes": 0})
    assert rec2["idle_guard"] is False and M.GUARD_PID not in api.sbs[rec2["provider_id"]]["cmd"]


def test_after_ssh_checks_the_guard():
    p, _ = prov()
    ran = []
    ok = types.SimpleNamespace(stdout="guard-ok\n")
    p.after_ssh({"idle_guard": True, "provider_id": "sb-1"}, lambda c: ran.append(c) or ok)
    assert ran == [M.GUARD_CHECK]
    with pytest.raises(LpError) as e:
        p.after_ssh({"idle_guard": True, "provider_id": "sb-1"}, lambda c: types.SimpleNamespace(stdout=""))
    assert "idle auto-stop is not running" in str(e.value)
    p.after_ssh({"idle_guard": False}, lambda c: pytest.fail("no check without a guard"))


@pytest.mark.skipif(sys.platform.startswith("win"), reason="the guard runs in the sandbox's sh")
def test_guard_script_really_stops_an_idle_box_and_spares_a_used_one(tmp_path):
    """the real guard text under a real sh: a fake /proc, 1 s checks, 2 s idle; the main process stands in for sshd"""
    proc = tmp_path / "proc"
    (proc / "4242").mkdir(parents=True)
    cmdline = proc / "4242" / "cmdline"
    cmdline.write_bytes(b"sshd: root@pts/0\x00\x00")
    pidf = tmp_path / "guard.pid"
    script = M.guard_script(2, grace_s=2, interval_s=1, proc=str(proc), pidfile=str(pidf)) + "exec sleep 60"
    err = tmp_path / "err.txt"
    with open(err, "w") as f:
        child = subprocess.Popen(["sh", "-c", script], stderr=f)
        try:
            time.sleep(5)
            assert child.poll() is None, "a signed-in ssh session must keep the box"
            assert pidf.read_text().strip().isdigit()
            cmdline.write_bytes(b"sshd: root [listener] 0 of 10-100 startups\x00")     # session gone; only the listener
            assert child.wait(timeout=25) != 0                                         # ended by the guard's TERM
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
    assert "idle auto-stop" in err.read_text()


@pytest.mark.skipif(sys.platform.startswith("win"), reason="the guard runs in the sandbox's sh")
def test_guard_script_sees_new_openssh_session_titles(tmp_path):
    proc = tmp_path / "proc"
    (proc / "77").mkdir(parents=True)
    (proc / "77" / "cmdline").write_bytes(b"sshd-session: root@notty\x00")
    script = M.guard_script(1, grace_s=1, interval_s=1, proc=str(proc), pidfile=str(tmp_path / "g.pid")) + "exec sleep 6"
    err = tmp_path / "err.txt"
    with open(err, "w") as f:      # a file, not a pipe: the guard outlives sleep by up to one check, then ends itself
        child = subprocess.Popen(["sh", "-c", script], stderr=f)
        try:
            assert child.wait(timeout=30) == 0       # ran its full 6 s: the session kept it
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
    assert "idle auto-stop" not in err.read_text()
    gpid = int((tmp_path / "g.pid").read_text())
    for _ in range(50):                               # and the guard ends itself once its sshd is gone
        try:
            os.kill(gpid, 0)
        except OSError:
            break
        time.sleep(0.1)
    else:
        os.kill(gpid, 9)
        pytest.fail("the guard outlived its sshd")


def test_pub_key_comments_with_spaces_are_accepted_and_quoted():
    key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGv0ZXN0a2V5 my laptop key (it's mine)"
    cmd = M.ssh_cmd(key)
    assert "my laptop key" in cmd
    with pytest.raises(LpError):
        M.ssh_cmd(key + "\nssh-rsa AAAA evil")
    with pytest.raises(LpError):
        M.ssh_cmd("ssh-ed25519 AAAA caf\u00e9")             # ASCII only


# ------------------------------------------------------------------ end to end: the real command, read-only
def _run(*args):
    env = dict(os.environ, PYTHONPATH=ROOT, MODAL_CONFIG_PATH=os.path.join(ROOT, "no-such-modal.toml"))
    env.pop("MODAL_TOKEN_ID", None)
    env.pop("MODAL_TOKEN_SECRET", None)
    return subprocess.run([sys.executable, "-m", "lp.gpuprov.modal_sbx"] + list(args), cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=60)


def test_e2e_cli_offers_and_ready():
    r = _run("offers", "H100", "--json")
    assert r.returncode == 0, r.stderr
    d = json.loads(r.stdout)
    assert d["offers"][0]["gpu"] == "H100" and d["prices_as_of"] == M.PRICES_AS_OF

    r = _run("offers", "RTX4090")
    assert r.returncode == 2 and "Nearest on Modal: L4" in r.stdout

    r = _run("offers", "A100", "80GB", "--json")
    assert r.returncode == 0, r.stderr
    assert [o["gpu"] for o in json.loads(r.stdout)["offers"]] == ["A100-80GB"]

    r = _run("offers", "RTX", "6000", "Pro")
    assert r.returncode == 0 and "RTX-PRO-6000" in r.stdout

    r = _run("offers", "--limit", "0", "--json")
    assert r.returncode == 2 and json.loads(r.stdout)["error"].startswith("--limit")

    r = _run("offers", "--bogus", "--json")
    assert r.returncode == 2 and json.loads(r.stdout)["code"] == 2

    r = _run("ready", "--json")
    d = json.loads(r.stdout)
    assert d["provider"] == "modal"
    try:
        import modal  # noqa: F401
        have = True
    except ImportError:
        have = False
    if not have:
        assert r.returncode == 1 and d == {"provider": "modal", "ready": False, "why": "pip install modal and run modal token new"}
    else:
        assert r.returncode == 1 and d["why"] == M.TOKEN_HELP     # no token in this env


def test_modal_is_not_a_dependency():
    with open(os.path.join(ROOT, "pyproject.toml"), encoding="utf-8") as f:
        txt = f.read()
    assert "modal" not in txt.lower()


# ------------------------------------------------------------------ fail fast when Modal is down
import socket          # noqa: E402
import threading       # noqa: E402

REAL_TCP = M.tcp_connect          # taken at import, before the autouse fixture swaps it


def _closed_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()           # nothing listens there now: connect is refused at once
    return port


class Silent:
    """a TCP server that takes connections and never says a word (Modal's address answering, its API hanging)"""

    def __init__(self):
        self.s = socket.socket()
        self.s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.s.bind(("127.0.0.1", 0))
        self.s.listen(64)
        self.port = self.s.getsockname()[1]
        self.conns = []
        self.stop = False
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        self.s.settimeout(0.2)
        while not self.stop:
            try:
                c, _ = self.s.accept()
                self.conns.append(c)
            except OSError:
                pass

    def close(self):
        self.stop = True
        for c in self.conns:
            c.close()
        self.s.close()


@pytest.fixture
def real_tcp(monkeypatch):
    monkeypatch.setattr(M, "tcp_connect", REAL_TCP)


class Clock:
    def __init__(self, t=10000.0):
        self.t = t

    def __call__(self):
        return self.t


def test_server_addrs_follow_the_modal_package(monkeypatch, tmp_path):
    monkeypatch.setenv("MODAL_CONFIG_PATH", str(tmp_path / "none.toml"))
    assert M.server_addrs() == [("api.modal.com", 443), ("api.modal2.com", 443)]
    monkeypatch.setenv("MODAL_SERVER_URL", "http://127.0.0.1:9")
    assert M.server_addrs() == [("127.0.0.1", 9)]
    monkeypatch.delenv("MODAL_SERVER_URL")
    cfg = tmp_path / "m.toml"
    cfg.write_text('[work]\nactive = true\nserver_url = "https://modal.example:8443"\n')
    monkeypatch.setenv("MODAL_CONFIG_PATH", str(cfg))
    assert M.server_addrs() == [("modal.example", 8443)]


def test_refused_fails_at_once_plain_and_never_calls_modal(monkeypatch, real_tcp):
    st = {"sbs": {"sb-1": {"tags": {}, "exit": None}}}
    mod = fake_modal_module(st)
    called = []
    orig = mod.Sandbox.from_id
    mod.Sandbox.from_id = staticmethod(lambda sid: called.append(sid) or orig(sid))
    monkeypatch.setitem(sys.modules, "modal", mod)
    api = M.ModalApi(server=[("127.0.0.1", _closed_port())])
    t0 = time.time()
    with pytest.raises(M.ModalUnreachable) as e:
        api.status("sb-1")
    assert time.time() - t0 < 1.5
    assert e.value.code == 12 and isinstance(e.value, LpError)
    msg = str(e.value)
    assert msg.startswith("Modal unreachable (connect, 127.0.0.1:") and "60 s" in msg and "Traceback" not in msg
    assert called == []


def test_blackhole_connect_gives_up_within_3_seconds(real_tcp):
    """an address that never answers a SYN (no route / dropped): the default connect timeout is 3 s or less"""
    assert M.CONNECT_TIMEOUT_S <= 3
    api = M.ModalApi(server=[("10.255.255.1", 443)])
    assert api.connect_timeout <= 3
    t0 = time.time()
    with pytest.raises(M.ModalUnreachable):
        api.reach()
    assert time.time() - t0 < M.CONNECT_TIMEOUT_S + 0.6


def test_hanging_dns_or_connect_is_cut_by_the_total_timeout():
    release = threading.Event()

    def hang(host, port, timeout):       # a connect that ignores its timeout (a hung resolver)
        release.wait(30)
        return None
    try:
        t0 = time.time()
        why = M.reach_any([("a", 1), ("b", 2)], 0.5, hang)
        assert why and "no answer in 0.5 s" in why and time.time() - t0 < 1.2
        # the real helper gives up by itself too, even when the thread is stuck
        t0 = time.time()
        assert REAL_TCP("10.255.255.1", 443, 0.4) is not None
        assert time.time() - t0 < 1.0
    finally:
        release.set()


def test_failover_list_is_reachable_when_any_answers():
    seen = []

    def conn(host, port, timeout):
        seen.append(host)
        return None if host == "b" else "refused"
    assert M.reach_any([("a", 443), ("b", 443)], 1.0, conn) is None
    assert sorted(seen) == ["a", "b"]
    assert "a:443 refused" in M.reach_any([("a", 443), ("c", 443)], 1.0, lambda h, p, t: "refused")


def test_a_silent_modal_api_hits_the_call_deadline(monkeypatch):
    st = {"sbs": {"sb-1": {"tags": {}, "exit": None}}}
    mod = fake_modal_module(st)
    release = threading.Event()
    mod.Sandbox.from_id = staticmethod(lambda sid: release.wait(30))
    monkeypatch.setitem(sys.modules, "modal", mod)
    api = M.ModalApi(deadline=0.5)
    p = M.ModalSandboxRental(api=api, owner_id=lambda: "abcdef123456", known_ids=set, save=lambda r: None,
                             log_event=lambda e: None, sleep=lambda s: None)
    try:
        t0 = time.time()
        with pytest.raises(M.ModalUnreachable) as e:
            p.poll({"id": "g", "provider_id": "sb-1"})
        assert time.time() - t0 < 1.5 and "no answer in 0.5 s" in str(e.value)
        t0 = time.time()                     # breaker open: the next call does not wait again
        with pytest.raises(M.ModalUnreachable) as e:
            p.gone({"id": "g", "provider_id": "sb-1"})
        assert time.time() - t0 < 0.2 and "Not retried for another" in str(e.value)
    finally:
        release.set()


def test_create_past_its_deadline_says_adopt_will_find_it(monkeypatch):
    st = {"sbs": {}}
    mod = fake_modal_module(st)
    release = threading.Event()
    mod.Sandbox.create = staticmethod(lambda *a, **k: release.wait(30))
    monkeypatch.setitem(sys.modules, "modal", mod)
    p = M.ModalSandboxRental(api=M.ModalApi(create_deadline=0.3), owner_id=lambda: "abcdef123456", known_ids=set,
                             save=lambda r: None, log_event=lambda e: None, sleep=lambda s: None)
    try:
        with pytest.raises(M.ModalUnreachable) as e:
            p.rent({"id": "gpu-x"}, {"gpu": "T4"}, PUB, {"hours": 1})
        assert "no answer in 0.3 s" in str(e.value) and "adopt" in str(e.value)
    finally:
        release.set()


def test_breaker_holds_60_s_across_commands_then_retries(tmp_path, monkeypatch):
    clock = Clock()
    tries = []

    def down(host, port, timeout):
        tries.append(host)
        return "Connection refused"
    monkeypatch.setitem(sys.modules, "modal", None)     # not even installed: the dead server is still what it says
    api = M.ModalApi(connect=down, clock=clock, breaker=M.Breaker(clock=clock), server=[("api.modal.com", 443)])
    with pytest.raises(M.ModalUnreachable):
        api.status("sb-1")
    assert tries == ["api.modal.com"]
    path = api.breaker.path()
    assert os.path.exists(path) and path.startswith(os.environ["LP_HOME"])
    assert M.BREAKER_S == 60 and api.breaker.seconds == 60

    # the next lpc command (a new process: new ModalApi, same LP_HOME) fails at once without connecting
    clock.t += 30
    api2 = M.ModalApi(connect=down, clock=clock, breaker=M.Breaker(clock=clock), server=[("api.modal.com", 443)])
    with pytest.raises(M.ModalUnreachable) as e:
        api2.list({"lpc": "1"})
    assert tries == ["api.modal.com"] and "30 s ago" in str(e.value) and "another 30 s" in str(e.value)

    # after 60 s it tries again; Modal back -> the breaker closes and the file is gone
    clock.t += 31
    st = {"sbs": {"sb-1": {"tags": {}, "exit": None}}}
    monkeypatch.setitem(sys.modules, "modal", fake_modal_module(st))
    api3 = M.ModalApi(connect=lambda h, p, t: tries.append("ok") or None, clock=clock,
                      breaker=M.Breaker(clock=clock), server=[("api.modal.com", 443)])
    assert api3.status("sb-1") is None
    assert tries[-1] == "ok" and not os.path.exists(path)


def test_modal_not_installed_is_an_install_hint_exit_9(monkeypatch):
    monkeypatch.setitem(sys.modules, "modal", None)
    with pytest.raises(LpError) as e:
        M.ModalApi(server=[("api.modal.com", 443)]).status("sb-1")
    assert e.value.code == 9 and "pip install modal" in str(e.value) and not isinstance(e.value, M.ModalDown)


def test_breaker_ignores_a_broken_or_stale_file(tmp_path):
    clock = Clock()
    b = M.Breaker(path=str(tmp_path / "down.json"), clock=clock)
    (tmp_path / "down.json").write_text("{not json")
    assert b.state() is None
    (tmp_path / "down.json").write_text(json.dumps({"since": clock.t + 9999, "until": clock.t + 10050, "why": "x"}))
    assert b.state() is None                         # from the future
    (tmp_path / "down.json").write_text(json.dumps({"since": clock.t - 10, "until": clock.t + 86400, "why": "x"}))
    assert b.state() is None                         # longer than a breaker can be
    b.trip("refused")
    assert b.state()["why"] == "refused"
    clock.t += 61
    assert b.state() is None


def test_tunnel_not_ready_is_not_modal_down(monkeypatch):
    st = {"sbs": {"sb-1": {"tags": {}, "exit": None}}}
    mod = fake_modal_module(st)

    class SandboxTimeoutError(Exception):     # like modal.exception.SandboxTimeoutError: the tunnel is not up yet
        pass

    def tunnels(self, timeout=50):
        raise SandboxTimeoutError("Timed out waiting for tunnels")
    mod.Sandbox.tunnels = tunnels
    monkeypatch.setitem(sys.modules, "modal", mod)
    api = M.ModalApi()
    assert api.tunnel("sb-1", wait_s=0) is None and api.breaker.state() is None


def test_a_good_check_is_reused_not_repeated_per_call(monkeypatch):
    st = {"sbs": {"sb-1": {"tags": {}, "exit": None}}}
    monkeypatch.setitem(sys.modules, "modal", fake_modal_module(st))
    n = []
    api = M.ModalApi(connect=lambda h, p, t: n.append(1) or None, server=[("api.modal.com", 443)])
    for _ in range(5):
        api.status("sb-1")
    assert len(n) == 1


# ------------------------------------------------------------------ end to end: the real command against a dead Modal
def _run_env(args, **env_over):
    env = dict(os.environ, PYTHONPATH=ROOT, MODAL_CONFIG_PATH=os.path.join(ROOT, "no-such-modal.toml"), **env_over)
    env.pop("MODAL_TOKEN_ID", None)
    env.pop("MODAL_TOKEN_SECRET", None)
    env.update(env_over)
    return subprocess.run([sys.executable, "-m", "lp.gpuprov.modal_sbx"] + list(args), cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=60)


def test_e2e_refused_ping_and_status_fail_fast_with_json_and_exit_12(tmp_path):
    home = str(tmp_path / "home")
    url = "http://127.0.0.1:%d" % _closed_port()
    t0 = time.time()
    r = _run_env(["ping", "--json"], LP_HOME=home, MODAL_SERVER_URL=url)
    took = time.time() - t0
    assert r.returncode == 12, (r.stdout, r.stderr)
    d = json.loads(r.stdout)
    assert d["ok"] is False and d["reachable"] is False and d["exit_code"] == 12
    assert d["error"]["code"] == "network" and d["error"]["message"].startswith("Modal unreachable")
    assert d["ms"] < 3500 and took < 10
    # the next command: breaker open, no wait
    r = _run_env(["status", "sb-abc", "--json"], LP_HOME=home, MODAL_SERVER_URL=url)
    assert r.returncode == 12
    d = json.loads(r.stdout)
    assert "Not retried for another" in d["error"]["message"] and d["ms"] < 500
    r = _run_env(["status", "sb-abc"], LP_HOME=home, MODAL_SERVER_URL=url)
    assert r.returncode == 12 and r.stdout.startswith("modal: Modal unreachable") and "Traceback" not in r.stderr
    r = _run_env(["status", "--json"], LP_HOME=home, MODAL_SERVER_URL=url)
    assert r.returncode == 2 and json.loads(r.stdout)["error"]["code"] == "usage"


def test_e2e_blackhole_ping_gives_up_in_3_s(tmp_path):
    t0 = time.time()
    r = _run_env(["ping", "--json"], LP_HOME=str(tmp_path / "h"), MODAL_SERVER_URL="https://10.255.255.1")
    assert r.returncode == 12, r.stdout
    assert json.loads(r.stdout)["ms"] <= 3600 and time.time() - t0 < 10


def test_e2e_real_modal_package_against_a_silent_server(tmp_path):
    """the real `modal` package (when installed) talking to a server that accepts TCP and never answers: without the
    deadline this took about 56 s per call; now it ends at the call deadline with exit 12"""
    try:
        import modal  # noqa: F401
    except Exception:
        pytest.skip("the modal package is not installed here (pip install modal to run this end-to-end)")
    srv = Silent()
    try:
        url = "http://127.0.0.1:%d" % srv.port
        env = dict(LP_HOME=str(tmp_path / "h"), MODAL_SERVER_URL=url, LPC_MODAL_CALL_DEADLINE_S="3")
        r = _run_env(["ping", "--json"], **env)
        assert r.returncode == 0 and json.loads(r.stdout)["reachable"] is True, r.stdout
        env2 = dict(env, MODAL_TOKEN_ID="ak-lpc-test-not-real", MODAL_TOKEN_SECRET="as-lpc-test-not-real")
        t0 = time.time()
        r = _run_env(["status", "sb-lpctest", "--json"], **env2)
        took = time.time() - t0
        assert r.returncode == 12, (r.stdout, r.stderr[-400:])
        d = json.loads(r.stdout)
        assert "no answer in 3 s" in d["error"]["message"] and took < 12
        t0 = time.time()
        r = _run_env(["status", "sb-lpctest", "--json"], **env2)
        assert r.returncode == 12 and "Not retried" in json.loads(r.stdout)["error"]["message"]
        assert time.time() - t0 < 5
    finally:
        srv.close()


load_tests = pytest.load_tests(__name__) if pytest.__name__ == "pytest_compat" else None
