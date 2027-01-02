"""The four modes. Owner: M17-modes (cli flags, menu, json, lpc gpu sync).

choose()    which mode: a flag, else the menu on a terminal, else (no TTY or --json) "note"; never prompts without a TTY.
start()     after the rental is ready: sync pushes the folder (and keeps a live two-way SyncLoop while the terminal is open),
            move installs lpc there and hands the workspace to it, note writes GPU-ACCESS.md + .lpc/gpu.json (sync and move
            write the note too, so agents and `lpc gpu sync ID` find the folder). The rental record gets rec["link"]
            {mode, root, remote_dir, with_secrets, last_push, last_pull} so a later `lpc gpu stop ID` / `lpc gpu sync ID` knows.
on_stop()   before the stop: sync asks "Bring changes back? [Y/n]" and pulls; move pulls files + state and hands the tab back.
after_stop() after the stop: the note is marked stopped with the final cost (kept, not deleted).
sync_now()  `lpc gpu sync ID [--push|--pull]`.

A failed copy raises SyncError (lpc exit 1): the rental keeps running and the message says how to retry and how to stop it.
Every other error is the caller's to handle (lp/gpurent/session.py stops the rental unless --keep).
filesel / xfer / watch / note / move are only called through their contract signatures (release-window/M17-CONTRACT.md).
"""
import os
import re
import sys
import threading
import time
from dataclasses import dataclass

from ... import util
from ...util import LpError
from . import MODES, filesel, move, note, watch, xfer
from .remote import Remote

MENU = "What do you want on the GPU? [t]erminal [s]ync [n]ote [m]ove "
BRING_BACK = "Bring changes back? [Y/n] "
_KEYS = {"t": "terminal", "s": "sync", "n": "note", "m": "move"}

_LOOPS = {}       # rental id -> running watch.SyncLoop (this process only)
_FWDS = {}        # rental id -> (move.Forward, ws id, remote hub)
_KEEPERS = {}     # rental id -> Keeper thread (attached --move)
CHECKPOINT_S = float(os.environ.get("LPC_GPU_CHECKPOINT_S") or 300)     # --move: files (+ state) back every 5 min
LAST_CALL_S = 120                                                       # ... and once more when the deadline is this close
KEEP_POLL_S = float(os.environ.get("LPC_GPU_KEEP_POLL_S") or 15)
GUARD_POLL_S = 60                                                       # the guard rewrites guard.json every minute
_LOCK = threading.Lock()


class SyncError(LpError):
    """copying to / from the GPU failed; the rental keeps running (exit 1)"""

    def __init__(self, msg):
        super().__init__(msg, code=1)


@dataclass
class Opts:
    with_secrets: tuple = ()     # relpaths the user named with --with-secrets
    bring_back: object = None    # None: ask on a terminal, yes elsewhere; True / False: --bring-back / --no-bring-back
    keep: bool = False
    json: bool = False
    live: bool = True            # sync: run the live SyncLoop (only while a terminal is open here)
    live_move: bool = True       # move: this process stays (a terminal here); else a detached keeper holds the forward
    out: object = None


def _o(opts):
    if opts is None:
        return Opts()
    if isinstance(opts, dict):
        return Opts(**{k: v for k, v in opts.items() if k in Opts.__dataclass_fields__})
    return opts


def _say(msg, opts=None):
    out = getattr(opts, "out", None) or sys.stderr
    out.write(msg + "\n")
    out.flush()


# ------------------------------------------------------------------ folder checks
def check_root(mode, root):
    """None when the folder may be used for this mode, else why not (plain words)."""
    if mode not in ("sync", "move"):
        return None
    try:
        r = os.path.realpath(root)
    except OSError:
        return "this folder cannot be read"
    if not os.path.isdir(r):
        return "%s is not a folder" % root
    home = os.path.realpath(os.path.expanduser("~"))
    if r == os.path.dirname(r) or os.path.splitdrive(r)[1] in ("", os.sep, "/"):
        where = "the top of the disk"
    elif r == home:
        where = "your home folder"
    elif _inside(home, r):      # /Users, /home ...: it holds ~/.ssh, ~/.aws, ~/.logicpacks
        where = "a folder that holds your home folder"
    else:
        return None
    return "--%s copies the folder you are in to the GPU; this is %s. cd into a project folder first" % (mode, where)


def check_mode(mode, root):
    """check_root, and for --move also whether the local hub can take a moved workspace: None when fine, else why not.
    Runs before the rental (lpc gpu --move) and again when the menu's [m] is picked, before anything is copied."""
    why = check_root(mode, root)
    if why or mode != "move":
        return why
    return move.hub_refusal()


def _inside(path, folder):
    """path is folder or somewhere under it (real paths; case-insensitive on Windows)"""
    p, f = os.path.normcase(path), os.path.normcase(folder)
    try:
        return os.path.commonpath([p, f]) == f
    except ValueError:          # different drives
        return False


def remote_dir_for(root):
    """~/<folder name> on the box; odd characters become _ (so it is one plain path word there)."""
    name = os.path.basename(os.path.realpath(root).rstrip(os.sep)) or "work"
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name).lstrip(".") or "work"
    return "~/" + name[:80]


def secret_relpaths(root, paths):
    """--with-secrets PATH values -> relpaths under root (POSIX). Outside the folder or missing: LpError (exit 2)."""
    out = []
    rr = os.path.realpath(root)
    for p in paths or ():
        a = os.path.realpath(p if os.path.isabs(p) else os.path.join(root, p))
        rel = os.path.relpath(a, rr)
        if rel == os.curdir or rel.startswith(os.pardir + os.sep) or rel == os.pardir:
            raise LpError("--with-secrets %s: only files inside this folder can be named" % p, code=2)
        if not os.path.exists(a):
            raise LpError("--with-secrets %s: no such file here" % p, code=2)
        out.append(rel.replace(os.sep, "/"))
    return tuple(out)


PROXY_SSH = ("sync, note and move need RunPod's direct TCP ssh (expose port 22 on the pod); opening a terminal instead")


def proxy_only(rec):
    """RunPod's proxy ssh (ssh.runpod.io, user <podid>-<hash>) cannot run commands, copy files or forward ports: the text
    to say, else None"""
    c = rec.get("conn") or {}
    if rec.get("provider") != "runpod":
        return None
    host = str(c.get("host") or "").lower()
    if host == "ssh.runpod.io" or host.endswith(".ssh.runpod.io") or not c.get("port"):
        return PROXY_SSH
    return None


def close_remote(rec):
    """end the shared ssh connection (ControlMaster) of this rental, if one was opened"""
    if not (rec.get("conn") or {}).get("host"):
        return
    try:
        Remote.from_rec(rec).close()
    except Exception:
        pass


# ------------------------------------------------------------------ choose
def _prompt(question):
    try:
        from ...lpc import out as lpcout
        return lpcout.ask(question.rstrip(), default="t")
    except ImportError:
        pass
    try:
        return input(question)
    except EOFError:
        return ""


def parse_choice(answer):
    a = (answer or "").strip().lower().lstrip("[").rstrip("]")
    if not a:
        return "terminal"
    if a in MODES:
        return a
    return _KEYS.get(a[:1]) if len(a) == 1 else None


def choose(flag=None, tty=True, json_out=False, ask=None, root=None, out=None):
    """flag: one of MODES or None. No flag: json_out or no TTY -> "note"; else ask "What do you want on the GPU?" (ask is injectable).
    root: with it, sync/move in a folder they cannot use (home, /) says why and asks again."""
    if flag:
        if flag not in MODES:
            raise LpError("unknown mode %r (terminal, sync, note, move)" % flag, code=2)
        return flag
    if json_out or not tty:
        return "note"
    ask = ask or _prompt
    for _ in range(5):
        m = parse_choice(ask(MENU))
        if m is None:
            (out or sys.stderr).write("Type t, s, n or m (Enter = terminal).\n")
            continue
        why = check_mode(m, root) if root else None
        if why:
            (out or sys.stderr).write("Not here: %s.\n" % why)
            continue
        return m
    return "terminal"


# ------------------------------------------------------------------ helpers
def _link(rec):
    return dict(rec.get("link") or {})


def _save_link(rec, link):
    from .. import records
    r = records.load(rec["id"])
    r["link"] = link
    records.save(r)
    rec["link"] = link
    return r


def _stop_hint(rec):
    return "lpc gpu stop %s" % rec["id"]


def _sync_state(link, status=None):
    st = dict(status or {})
    conflicts = st.get("conflicts")
    if conflicts is None:
        conflicts = _count_conflicts(link.get("root"))
    return {"state": st.get("state") or ("ok" if (link.get("last_push") or link.get("last_pull")) else "idle"),
            "last_push": st.get("last_push") or link.get("last_push"),
            "last_pull": st.get("last_pull") or link.get("last_pull"),
            "conflicts": conflicts or 0}


def _count_conflicts(root):
    if not root:
        return 0
    try:
        with open(os.path.join(root, ".lpc", "conflicts.log"), encoding="utf-8", errors="replace") as f:
            return sum(1 for ln in f if ln.strip())
    except OSError:
        return 0


def _mb(n):
    n = float(n or 0)
    return "%.1f MB" % (n / 1e6) if n >= 1e5 else "%d KB" % max(1, round(n / 1e3)) if n else "0 KB"


def _push(rec, remote, root, rdir, opts, what="Copying"):
    sel = filesel.select(root, with_secrets=tuple(opts.with_secrets or ()))
    skipped = kept_back(sel)
    _say("%s %d files (%s) to %s on the GPU%s" % (
        what, len(sel.files), _mb(sel.total_bytes), rdir,
        ("; kept here (secret): %s%s" % (", ".join("%s (%s)" % (k["path"], k["reason"]) for k in skipped[:5]),
                                         " +%d more" % (len(skipped) - 5) if len(skipped) > 5 else ""))
        if skipped else ""), opts)
    r = xfer.push(remote, sel, rdir)
    if not r.ok:
        raise SyncError("copying %s to the GPU failed: %s\n  The GPU still runs (%s, %s/h). Retry: lpc gpu sync %s --push\n  stop: %s"
                        % (os.path.basename(root) or root, (r.error or "unknown error")[:300], rec["id"], _money(rec.get("dph")),
                           rec["id"], _stop_hint(rec)))
    return sel, r


def kept_back(sel):
    """the files that stayed here: [{"path", "reason"}] (name + reason only, never content)"""
    out = []
    for x in sel.skipped_secret or []:
        p, why = (x[0], x[1]) if isinstance(x, (tuple, list)) and len(x) > 1 else (x, "secret")
        out.append({"path": str(p), "reason": str(why)})
    return out


def _pull(rec, remote, root, rdir, opts):
    r = xfer.pull(remote, root, rdir)
    if not r.ok:
        raise SyncError("bringing changes back from the GPU failed: %s\n  The GPU still runs (%s, %s/h), nothing was stopped."
                        " Retry: lpc gpu sync %s --pull\n  stop without them: lpc gpu stop %s --no-bring-back"
                        % ((r.error or "unknown error")[:300], rec["id"], _money(rec.get("dph")), rec["id"], rec["id"]))
    return r


def _money(x):
    x = float(x or 0)
    return "$%.3f" % x if x < 1 else "$%.2f" % x


def _write_note(rec, root, mode, rdir, status, opts):
    try:
        from .. import records
        r = records.load(rec["id"])
        info = note.info_from(r, mode, remote_dir=rdir, sync=status)
        k = (r.get("link") or {}).get("keeper")
        if k and k.get("pid"):       # the --move keeper (lpc gpu _keep ID): agents and `lpc gpu stop` find it here too
            info["keeper"] = {"pid": int(k["pid"]), "forward_pid": int(k["forward_pid"]) if k.get("forward_pid") else None,
                              "log": "~/.logicpacks/gpu/keep-%s.log" % rec["id"]}
        return note.write(root, info)
    except (OSError, LpError) as e:
        _say("lpc: could not write %s here (%s); the GPU runs: lpc gpu ls --json has the same details; stop: lpc gpu stop %s"
             % (note.NOTE, str(e)[:200], rec["id"]), opts)
        return None


# ------------------------------------------------------------------ start / stop
def start(mode, rec, root, opts):
    """After the rental is up: run the mode. Returns a dict merged into the --json answer: {"mode", "note_path"?, "sync"?, "move"?}."""
    opts = _o(opts)
    res = {"mode": mode}
    if mode == "terminal":
        return res
    if mode not in MODES:
        raise LpError("unknown mode %r" % mode, code=2)
    root = os.path.abspath(root)
    why = check_mode(mode, root)
    if why:
        raise LpError(why, code=2)
    rdir = remote_dir_for(root) if mode in ("sync", "move") else None
    link = {"mode": mode, "root": root, "remote_dir": rdir, "with_secrets": list(opts.with_secrets or ()),
            "last_push": None, "last_pull": None}
    _save_link(rec, link)
    status = None
    if mode == "sync":
        remote = Remote.from_rec(rec)
        sel, r = _push(rec, remote, root, rdir, opts)
        link["last_push"] = util.now()
        _save_link(rec, link)
        if opts.live:
            loop = watch.SyncLoop(remote, root, rdir, interval=1.0, with_secrets=tuple(opts.with_secrets or ()))
            loop.start()
            with _LOCK:
                _LOOPS[rec["id"]] = loop
            status = loop.status()
        res["sync"] = dict(_sync_state(link, status), files=len(sel.files), bytes=sel.total_bytes,
                           kept_back=kept_back(sel), kept_secret=len(sel.skipped_secret or []), live=bool(opts.live))
    elif mode == "move":
        res["move"] = _move_start(rec, root, rdir, link, opts)
    if mode == "sync" and not opts.live:
        remote.close()          # no live loop in this process: do not keep the shared ssh connection open
    res["note_path"] = _write_note(rec, root, mode, rdir, status, opts)
    return res


def detach(rec, opts=None):
    """The terminal closed but the rental keeps running: end the live sync after one last round (both ways)."""
    with _LOCK:
        loop = _LOOPS.pop(rec["id"], None)
    if not loop:
        return None
    try:
        loop.stop(final=True)
        st = loop.status()
    except Exception as e:
        st = {"state": "error", "error": str(e)[:200]}
    link = _link(rec)
    if link:
        link["last_push"] = st.get("last_push") or link.get("last_push")
        link["last_pull"] = st.get("last_pull") or link.get("last_pull")
        _save_link(rec, link)
    return st


def on_stop(mode, rec, root, opts, ask=None):
    """Before stopping: sync asks "Bring changes back?" (default yes; --json: opts.bring_back), move brings files + state back,
    note is marked stopped after the stop with the final cost (after_stop)."""
    opts = _o(opts)
    res = {"mode": mode}
    with _LOCK:
        loop = _LOOPS.pop(rec["id"], None)
        fwd = _FWDS.pop(rec["id"], None)
    if loop:
        try:
            loop.stop(final=False)      # the bring-back below is the last round
        except Exception as e:
            _say("lpc: the live sync did not end cleanly (%s)" % str(e)[:160], opts)
    link = _link(rec)
    rdir = link.get("remote_dir") or (remote_dir_for(root) if root else None)
    if mode == "sync" and root and rdir:
        bb = opts.bring_back
        if bb is None:
            from .. import session
            bb = session.ask_yes(BRING_BACK, True, ask, kind="stop")
        if bb:
            r = _pull(rec, Remote.from_rec(rec), root, rdir, opts)
            link["last_pull"] = util.now()
            _save_link(rec, link)
            _say("Brought back %d changed file%s." % (len(r.changed or []), "" if len(r.changed or []) == 1 else "s"), opts)
            res["pulled"] = len(r.changed or [])
        else:
            _say("Not bringing changes back.", opts)
    elif mode == "move" and root and rdir:
        res.update(_move_stop(rec, root, rdir, link, fwd, opts))
    return res


def _move_start(rec, root, rdir, link, opts):
    """--move, in this order (move-state / move-forward): stop the folder's local code child -> install lpc -> push the
    files -> push_state (freezes the local chat) -> move.connect (remote lpws with the AI keys over stdin, forward, hand_off);
    the page opens at url#chat=... A failed switch (after push_state) closes the forward, stops the remote hub, unfreezes the
    local state and raises SyncError: the rental keeps running and the message says how to stop it."""
    from ... import __version__
    remote = Remote.from_rec(rec)
    # before push_state. A hub child comes back through the hub's DELETE /api/ws/remote; a standalone `lpc code .` server
    # has nobody to restart it, so remember it and start it again after the bring-back (_move_stop)
    if move.stop_local_code(root):
        link["code_was_running"] = True
        _save_link(rec, link)
    _say("Installing lpc %s on the GPU..." % __version__, opts)
    move.install_lpc(remote, __version__)
    sel, _ = _push(rec, remote, root, rdir, opts)
    link["last_push"] = util.now()
    _save_link(rec, link)
    st = move.push_state(remote, root, remote_dir=rdir, rental=rec["id"]) or {}
    link["moved"] = True
    _save_link(rec, link)
    chat = st.get("chat")
    try:
        only = set(st.get("providers") or ()) or None
        env = move.ai_env(root, only=only)
        hub, fwd = move.connect(remote, rdir, ws_id(root), rec, chat=chat, env=env)
    except Exception as e:          # connect closed its forward and stopped the remote hub already
        try:
            move.unfreeze(root)
        finally:
            link["moved"] = False
            _save_link(rec, link)
        raise SyncError("moving the workspace to the GPU failed: %s\n  Your workspace stays on this computer, as it was. The GPU"
                        " still runs (%s, %s/h): lpc gpu ssh %s for a terminal there\n  stop: lpc gpu stop %s"
                        % (str(e)[:300], rec["id"], _money(rec.get("dph")), rec["id"], rec["id"]))
    link["remote_hub"] = {"port": int(getattr(hub, "port", 0) or 0), "pid": getattr(hub, "pid", None)}     # never its key
    link["forward_port"] = getattr(fwd, "local_port", None)
    _save_link(rec, link)
    url = getattr(fwd, "url", None)
    if opts.json or not opts.live_move:
        # no terminal stays open here: a detached keeper (lpc gpu _keep ID) holds the forward on the same port and checkpoints
        fwd.close()
        spawn_keeper(rec, link)
    else:
        with _LOCK:
            _FWDS[rec["id"]] = (fwd, root, hub)
        k = Keeper(rec["id"], forward=fwd)
        k.start()
        with _LOCK:
            _KEEPERS[rec["id"]] = k
    page = ("%s#chat=%s" % (url, chat)) if url and chat else url
    _say("Your workspace now runs on the GPU (%s, %s/h): the hub tab shows it. Your AI keys are passed to the GPU session "
         "(not stored there).%s" % (rec.get("gpu"), _money(rec.get("dph")), ("\n  page: %s" % page) if page else ""), opts)
    if page and not opts.json and not os.environ.get("LPC_NO_BROWSER") and not os.environ.get("LP_NO_BROWSER"):
        try:
            import webbrowser
            webbrowser.open(page)
        except Exception:
            pass
    return {"state": "running", "url": page, "remote_dir": rdir, "files": len(sel.files)}


def _move_stop(rec, root, rdir, link, fwd, opts):
    """--move on stop, through move.teardown: hand_back (the hub starts the local code child fresh), stop lpc on the box, close
    the forward, then pull files + pull_state (unfreezes). --no-bring-back (or an error path): nothing is pulled and the
    local state is given back as it was (unfreeze). A failed pull keeps the rental running (SyncError, exit 1); the local
    chat stays frozen and the message says what to do."""
    remote = Remote.from_rec(rec)
    hub = fwd[2] if fwd else None
    if hub is None and (link.get("remote_hub") or {}).get("port"):
        try:
            hub = move.RemoteHub(link["remote_hub"]["port"], None, pid=link["remote_hub"].get("pid"))
        except Exception:
            hub = None
    forward = fwd[0] if fwd else None
    res = {}
    failed = []
    if opts.bring_back is False:
        stop_keeper(rec, link)
        move.teardown(ws_id(root), remote, forward, hub, pull_back=None)
        if link.get("moved"):
            move.unfreeze(root)
            link["moved"] = False
            _save_link(rec, link)
        _say("Not bringing the workspace back; this computer's copy is as it was before the move.", opts)
        return res

    def pull_back():
        try:
            r = _pull(rec, remote, root, rdir, opts)
            if link.get("moved"):
                try:
                    move.pull_state(remote, root, remote_dir=rdir)
                except Exception as e:
                    raise SyncError("bringing the workspace state (agent chat) back failed: %s\n  The GPU still runs (%s, %s/h),"
                                    " nothing was stopped; this computer's chat stays read-only until it is back. Retry: lpc gpu"
                                    " sync %s --pull\n  give up the GPU's chat (keep this computer's as it was): lpc gpu stop %s"
                                    " --no-bring-back" % (str(e)[:300], rec["id"], _money(rec.get("dph")), rec["id"], rec["id"]))
            return r
        except BaseException as e:
            failed.append(e)
            raise
    stop_keeper(rec, link)
    td = move.teardown(ws_id(root), remote, forward, hub, pull_back=pull_back) or {}
    if failed:
        raise failed[0]
    for err in td.get("errors") or []:
        _say("lpc: %s" % str(err)[:200], opts)
    r = td.get("pulled")
    link["last_pull"] = util.now()
    link["moved"] = False
    restart = link.pop("code_was_running", False)
    _save_link(rec, link)
    n = len(getattr(r, "changed", None) or [])
    _say("Brought the workspace back (%d changed file%s)." % (n, "" if n == 1 else "s"), opts)
    if restart:
        try:                             # unfrozen now (pull_state); reuses one the hub's DELETE already started
            got = move.start_local_code(root) or {}
            res["code_port"] = got.get("port")
        except Exception as e:
            _say("lpc: the local code server did not start again (%s); run: lpc code ." % str(e)[:200], opts)
    res["pulled"] = n
    return res


def ws_id(root):
    """the hub's workspace id for a folder: its real path (the same input as move-state's state_dir hash)"""
    return os.path.realpath(root)


# ------------------------------------------------------------------ --move keeper
class Keeper:
    """--move while nobody holds a terminal here: keeps the forward (move.Forward restarts its ssh when it drops) and
    checkpoint-pulls the files (+ the workspace state when move has checkpoint_state) every CHECKPOINT_S, and once more when
    the deadline is LAST_CALL_S away. As a thread (attached --move) or as the process `lpc gpu _keep ID`."""

    def __init__(self, rid, forward=None):
        self.rid = rid
        self.forward = forward
        self.stop_ev = threading.Event()
        self.checkpoints = 0
        self.last_error = None
        self._th = None

    def start(self):
        self._th = threading.Thread(target=self.run, name="lpc-move-keeper", daemon=True)
        self._th.start()

    def stop(self):
        self.stop_ev.set()

    def note_forward_pid(self):
        """keep the forward's ssh pid next to the keeper pid (rec link + gpu.json): `lpc gpu stop` ends it even after a SIGKILL"""
        pid = getattr(self.forward, "pid", None)
        if not pid or pid == getattr(self, "_fpid", None):
            return
        self._fpid = pid
        from .. import records
        rec = records.load(self.rid)
        link = _link(rec)
        kp = dict(link.get("keeper") or {})
        if kp.get("pid") != os.getpid():
            return                               # only the detached keeper records itself
        kp["forward_pid"] = pid
        link["keeper"] = kp
        _save_link(rec, link)
        if link.get("root"):
            try:
                if note.read(link["root"]) is not None:
                    _write_note(rec, link["root"], "move", link.get("remote_dir"), None, Opts(out=sys.stderr))
            except Exception:
                pass

    def checkpoint(self, rec, link):
        remote = Remote.from_rec(rec)
        try:
            r = xfer.pull(remote, link["root"], link["remote_dir"])
            if not r.ok:
                raise SyncError(r.error or "pull failed")
            move.checkpoint_state(remote, link["root"], remote_dir=link["remote_dir"])   # the chat, local freeze kept
            self.checkpoints += 1
            link["last_pull"] = util.now()
            link["last_checkpoint"] = link["last_pull"]
            _save_link(rec, link)
            self.last_error = None
        except Exception as e:
            self.last_error = str(e)[:200]

    def run(self):
        from .. import records
        rec = records.load(self.rid)
        link = _link(rec)
        last = time.time()
        last_call = False
        idle_call = False
        last_guard = 0.0
        while not self.stop_ev.wait(KEEP_POLL_S):
            rec = records.load(self.rid)
            if rec.get("state") == "destroyed":
                break
            link = _link(rec)
            if link.get("mode") != "move" or not link.get("moved"):
                break
            self.note_forward_pid()              # the forward's watcher may have started a new ssh
            now = time.time()
            near = bool(rec.get("deadline")) and float(rec["deadline"]) - now <= LAST_CALL_S
            idle_near = False
            if rec.get("idle_stop_minutes") and now - last_guard >= GUARD_POLL_S:
                last_guard = now
                left = idle_left(rec)
                idle_near = left is not None and left <= LAST_CALL_S
                if left is not None and left > LAST_CALL_S:
                    idle_call = False        # active again: the next idle countdown gets its own last call
            if now - last >= CHECKPOINT_S or (near and not last_call) or (idle_near and not idle_call):
                last_call = last_call or near
                idle_call = idle_call or idle_near
                self.checkpoint(rec, link)
                last = time.time()
        return self.checkpoints


def idle_left(rec):
    """seconds until the box's guard ends it for idling (its /run/lp/guard.json, written every minute), or None"""
    import json
    try:
        p = Remote.from_rec(rec).run("cat /run/lp/guard.json 2>/dev/null", timeout=30)
        g = json.loads((p.stdout or b"{}").decode("utf-8", "replace") or "{}")
        return int(rec["idle_stop_minutes"]) * 60 - int(g["idle_activity_s"])
    except Exception:
        return None


def keep_main(rid):
    """`lpc gpu _keep ID` (hidden): the detached keeper of a --move started with --json. Holds the forward on the port the hub
    was told, checkpoints, ends on SIGTERM (lpc gpu stop) or when the rental ends."""
    import signal
    from .. import records
    rec = records.load(rid)
    link = _link(rec)
    if link.get("mode") != "move" or not (link.get("remote_hub") or {}).get("port"):
        return 2
    k = Keeper(rid)
    signal.signal(signal.SIGTERM, lambda *_: k.stop())        # the main thread waits on k.stop_ev; the forward's threads are daemons
    signal.signal(signal.SIGINT, lambda *_: k.stop())
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
    remote = Remote.from_rec(rec)
    fwd = None
    try:
        fwd = move.Forward(remote, int(link["remote_hub"]["port"]), local_port=int(link.get("forward_port") or 0))
        k.forward = fwd
        k.note_forward_pid()
        k.run()
    finally:
        if fwd is not None:
            fwd.close()
        try:
            move.hand_back(ws_id(link["root"]))      # the hub never keeps proxying to a forward that is gone
        except Exception:
            pass
        remote.close()
    return 0


def spawn_keeper(rec, link):
    import subprocess
    d = os.path.join(util.home(), "gpu")
    os.makedirs(d, exist_ok=True)
    logp = os.path.join(d, "keep-%s.log" % rec["id"])
    kw = {"start_new_session": True} if os.name == "posix" else {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    with open(logp, "ab") as lf:
        p = subprocess.Popen([sys.executable, "-m", "lp.gpurent", "_keep", rec["id"]], stdin=subprocess.DEVNULL, stdout=lf,
                             stderr=subprocess.STDOUT, close_fds=True, **kw)
    link["keeper"] = {"pid": p.pid, "log": logp}
    _save_link(rec, link)
    return p.pid


def _cmdline(pid):
    import subprocess
    if os.name == "nt":
        argv = ["powershell", "-NoProfile", "-Command",
                "(Get-CimInstance Win32_Process -Filter 'ProcessId=%d').CommandLine" % int(pid)]
    else:
        argv = ["ps", "-p", str(int(pid)), "-o", "args="]
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL).stdout or ""
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""


def _is_keeper(pid, rid):
    """that pid is still `lpc gpu _keep rid` (checked by its command line; never another process)"""
    out = _cmdline(pid)
    return "_keep" in out and rid in out and "lp.gpurent" in out


def stop_keeper(rec, link=None):
    """end this rental's keeper: the in-process thread, or the detached `lpc gpu _keep ID` (SIGTERM to that pid only)"""
    import signal
    with _LOCK:
        k = _KEEPERS.pop(rec["id"], None)
    if k:
        k.stop()
    link = link if link is not None else _link(rec)
    kp = (link.get("keeper") or {}).get("pid")
    if not kp or not _is_keeper(kp, rec["id"]):
        return kill_forward(rec, link) or bool(k)
    try:
        if os.name == "nt":          # no SIGTERM there: end the keeper and its ssh forward (its own tree only)
            import subprocess
            subprocess.run(["taskkill", "/PID", str(int(kp)), "/T", "/F"], capture_output=True, timeout=15)
            return True
        os.kill(int(kp), signal.SIGTERM)
    except (OSError, ValueError):
        return bool(k)
    t0 = time.time()
    while time.time() - t0 < 10 and _is_keeper(kp, rec["id"]):
        try:
            os.waitpid(int(kp), os.WNOHANG)
        except (ChildProcessError, OSError):
            pass
        time.sleep(0.1)
    kill_forward(rec, link)
    return True


def _is_forward(pid, rec):
    """that pid is still an `ssh ... -N ...` to this rental's host (its command line; never another process)"""
    out = _cmdline(pid)
    host = str((rec.get("conn") or {}).get("host") or "")
    return bool(host) and "ssh" in out and " -N" in out and host in out


def kill_forward(rec, link=None):
    """the keeper's forward ssh, when it outlived the keeper (a SIGKILL): by its recorded pid only, after the cmdline check"""
    import signal
    link = link if link is not None else _link(rec)
    fp = (link.get("keeper") or {}).get("forward_pid")
    if not fp or not _is_forward(fp, rec):
        return False
    try:
        if os.name == "nt":
            import subprocess
            subprocess.run(["taskkill", "/PID", str(int(fp)), "/F"], capture_output=True, timeout=15)
        else:
            os.kill(int(fp), signal.SIGTERM)
        return True
    except (OSError, ValueError):
        return False


def after_stop(rec, opts=None):
    """After the stop (or once lpc notices the box ended on its own): the note says stopped, with the final cost."""
    from .. import records
    rec = records.load(rec["id"])
    with _LOCK:
        loop = _LOOPS.pop(rec["id"], None)
        fwd = _FWDS.pop(rec["id"], None)
    for x, fn in ((loop, lambda l: l.stop(final=False)), (fwd, lambda f: f[0].close())):
        if x:
            try:
                fn(x)
            except Exception:
                pass
    link = _link(rec)
    stop_keeper(rec, link)
    if link.get("mode") in ("sync", "move") or link.get("last_push") or link.get("last_pull"):
        close_remote(rec)
    if not link.get("root"):        # any mode: a gpu.json there (also one `lpc gpu sync` wrote) is marked stopped
        return None
    try:
        if note.read(link["root"]) is None:
            return None
        note.mark_stopped(link["root"], round(records.cost(rec), 4), ended=rec.get("ended"))
        return os.path.join(link["root"], note.NOTE)
    except Exception as e:
        _say("lpc: could not mark %s as stopped (%s)" % (note.NOTE, str(e)[:160]), _o(opts))
        return None


# ------------------------------------------------------------------ lpc gpu sync ID
def find_root(rec, cwd=None):
    """(root, remote_dir) for `lpc gpu sync ID`: the rental's own link, else a .lpc/gpu.json here naming this rental, else this folder."""
    link = _link(rec)
    if link.get("root") and os.path.isdir(link["root"]):
        return link["root"], link.get("remote_dir") or remote_dir_for(link["root"])
    cwd = os.path.abspath(cwd or os.getcwd())
    try:
        n = note.read(cwd, walk_up=True)
    except Exception:
        n = None
    if n and n.get("id") == rec["id"]:
        root = n.get("root") or cwd
        return root, n.get("remote_dir") or remote_dir_for(root)
    return cwd, remote_dir_for(cwd)


def sync_now(rec, direction="both", cwd=None, opts=None):
    """push, pull or both (push first). Returns the --json answer."""
    opts = _o(opts)
    root, rdir = find_root(rec, cwd)
    why = check_root("sync", root)
    if why:
        raise LpError(why.replace("--sync", "lpc gpu sync"), code=2)
    link = _link(rec) or {"mode": "terminal", "root": root, "remote_dir": rdir, "with_secrets": [], "last_push": None, "last_pull": None}
    link.setdefault("root", root)
    link.setdefault("remote_dir", rdir)
    if not opts.with_secrets:
        opts.with_secrets = tuple(link.get("with_secrets") or ())
    remote = Remote.from_rec(rec)
    res = {"id": rec["id"], "mode": link.get("mode") or "terminal", "root": root, "remote_dir": rdir, "direction": direction}
    with _LOCK:
        loop = _LOOPS.get(rec["id"])
    if loop is not None and direction in ("push", "pull") and getattr(loop, "guard", None):
        loop.resolve_deletes("local" if direction == "push" else "remote")      # a held mass delete: this side wins
        res["resolved_deletes"] = "local" if direction == "push" else "remote"
    if direction in ("both", "push"):
        sel, r = _push(rec, remote, root, rdir, opts)
        link["last_push"] = util.now()
        res["pushed"] = len(sel.files)
    if direction in ("both", "pull"):
        r = _pull(rec, remote, root, rdir, opts)
        if link.get("moved"):
            try:
                move.pull_state(remote, root, remote_dir=rdir)
                link["moved"] = False
            except Exception as e:
                raise SyncError("the files came back, the workspace state (agent chat) did not: %s\n  The GPU still runs;"
                                " retry: lpc gpu sync %s --pull\n  stop: lpc gpu stop %s" % (str(e)[:300], rec["id"], rec["id"]))
        link["last_pull"] = util.now()
        res["pulled"] = len(r.changed or [])
        if not opts.json:
            _say("Brought back %d changed file%s." % (res["pulled"], "" if res["pulled"] == 1 else "s"), opts)
    _save_link(rec, link)
    res["sync"] = _sync_state(link)
    try:
        has_note = note.read(root) is not None
    except Exception:
        has_note = False
    res["note_path"] = _write_note(rec, root, link.get("mode") or "terminal", rdir, res["sync"], opts) if has_note else None
    if loop is None:
        remote.close()
    return res


def session_cmd(base_cmd, rec):
    """keys.SESSION_CMD with the shell starting in the synced folder (sync/move) instead of ~."""
    link = _link(rec)
    rdir = link.get("remote_dir")
    if link.get("mode") not in ("sync", "move") or not rdir:
        return base_cmd
    name = rdir[2:] if rdir.startswith("~/") else rdir
    if not re.match(r"^[A-Za-z0-9._-]+$", name):
        return base_cmd
    return base_cmd.replace("cd ~ 2>/dev/null;", 'cd "$HOME"/%s 2>/dev/null || cd ~ 2>/dev/null;' % name, 1)

