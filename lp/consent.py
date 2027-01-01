"""First run of someone else's pack needs the person's OK, enforced by lp (not by the agent's instructions).

`lp run --pack`, `lp pack check` and `lp workflow run` of a pack you did not write, that you have not allowed before, stop
and ask the person: a macOS dialog on this Mac (an agent's shell cannot answer it), else a prompt on the terminal
(/dev/tty). It shows what the pack does, the keys it needs and its declared permissions. No flag or env var skips it; with
nobody to ask (no screen, no terminal: CI, headless MCP) it refuses and says how the person allows it:
`logicpacks pack allow <space/pack>` in their own terminal. The LogicPacks app asks in its own window.
Allowed packs are kept in ~/.logicpacks/consent.json, per pack version (a new version asks again). Each entry carries an
HMAC keyed from the vault's master key, so a hand-written entry does not count.

On a Mac with a desktop session (launchctl manager "Aqua") only the dialog is used: no env var turns it into a terminal
prompt. Windows does the same in an interactive desktop session (window station WinSta0, not session 0; decided by the OS,
not by env vars): a Yes/No message box, so it works from an agent IDE's chat too. The terminal prompt is used only where no
dialog is possible (Linux, ssh sessions, services).
Before the dialog blocks lp says so on stderr (an agent's shell sees why it waits); the dialog lists the keys pack.yaml needs
and the ones the run gets with --keys; only one dialog is on screen at a time (a second run refuses at once, it never opens
another). Packs are asked about by their space/pack id, however the run named them (bare name, @handle/pack, folder path).
Honest limit: a program running as you with full access to your account (vault included) can forge anything lp stores.
"""
import hashlib
import hmac
import json
import os
import subprocess
import sys

from . import util, yamlish
from .util import LpError


def _path():
    return util.path("consent.json")


def _load():
    return util.load_json(_path(), {}) or {}


def own(pdir):
    """Packs outside ~/.logicpacks/spaces (your folders) and packs in spaces you own need no consent."""
    real = os.path.realpath(pdir)
    spaces = os.path.realpath(util.path("spaces"))
    if not real.startswith(spaces + os.sep):
        return True
    try:
        from . import maintain
        root = maintain.pack_space_root(pdir)
        sd = yamlish.load_file(os.path.join(root, "space.yaml")) or {} if root else {}
        st = util.load_json(os.path.join(root, ".lp-bundle.json"), {}) if root else {}
        owner = str(sd.get("owner") or (st.get("_meta") or {}).get("owner") or "")
        return bool(owner) and owner.lstrip("@") == str(util.config().get("handle") or "")
    except Exception:
        return False


def _key(legacy=False):
    """HMAC key for consent entries: HKDF-SHA256 from the vault master key (entries written by lp <= 1.0.21 used
    SHA256("lp-consent|" + master) and are still accepted)."""
    try:
        from . import crypto, vault
        m = vault.Vault().master()
        return hashlib.sha256(b"lp-consent|" + m).digest() if legacy else crypto.hkdf(m, b"lp-consent-mac-v2")
    except Exception:
        return None


def _mac(key, ref, v, how, at):
    return hmac.new(key, ("%s|%s|%s|%s" % (ref, v, how, at)).encode(), hashlib.sha256).hexdigest()


def allowed(ref, pd):
    c = _load().get(ref)
    if not c or str(c.get("version")) != str(pd.get("version")):
        return False
    got = str(c.get("mac") or "")
    for k in (_key(), _key(legacy=True)):
        if k and hmac.compare_digest(got, _mac(k, ref, c.get("version"), c.get("how"), c.get("at"))):
            return True
    return False


def record(refs_versions, how):
    c = _load()
    k = _key()
    if not k:
        raise LpError("cannot record the OK: the vault is not available (logicpacks doctor)")
    for ref, v in refs_versions:
        at = util.now()
        c[ref] = {"version": str(v), "at": at, "how": how, "mac": _mac(k, ref, str(v), how, at)}
    util.save_json(_path(), c)


def describe(ref, pd, keys=None):
    """What the person is asked about. `keys`: the keys this run gets (lp run --keys), listed with the ones pack.yaml needs."""
    env = list((pd.get("needs") or {}).get("env") or [])
    env += [k for k in keys or [] if k and k != "-none-" and k not in env]
    perm = pd.get("permissions") if isinstance(pd.get("permissions"), dict) else {}
    lines = ["%s %s" % (ref, pd.get("version")), str(pd.get("summary") or "")[:300], "",
             "Keys it uses: %s" % (", ".join(env) or "none")]
    for k in ("network", "side_effects", "compute"):
        if perm.get(k):
            v = perm[k]
            lines.append("%s: %s" % (k.replace("_", " ").capitalize(), ", ".join(map(str, v)) if isinstance(v, list) else v))
    return "\n".join(lines)


def _win_desktop():
    """Windows: this process is in the person's interactive desktop (WinSta0, a user session), not a service or an
    OpenSSH session. Asked of the OS, not of env vars an agent could set."""
    try:
        import ctypes
        from ctypes import wintypes
        u32, k32 = ctypes.windll.user32, ctypes.windll.kernel32
        sid = wintypes.DWORD()
        if not k32.ProcessIdToSessionId(k32.GetCurrentProcessId(), ctypes.byref(sid)) or sid.value == 0:
            return False
        u32.GetProcessWindowStation.restype = wintypes.HANDLE
        ws = u32.GetProcessWindowStation()
        buf, need = ctypes.create_unicode_buffer(256), wintypes.DWORD()
        if not ws or not u32.GetUserObjectInformationW(wintypes.HANDLE(ws), 2, buf, ctypes.sizeof(buf), ctypes.byref(need)):
            return False   # 2 = UOI_NAME
        return buf.value.lower() == "winsta0"
    except Exception:
        return False


def _win_dialog(text):
    """Yes/No message box in the person's session; "No" is the default and it gives up after 5 minutes."""
    import ctypes
    u32 = ctypes.windll.user32
    flags = 0x4 | 0x30 | 0x100 | 0x40000 | 0x10000   # YESNO | ICONWARNING | DEFBUTTON2 | TOPMOST | SETFOREGROUND
    title = "LogicPacks: run this pack for the first time?"
    try:   # MessageBoxTimeoutW: exported by user32 since XP, not in the SDK headers
        r = u32.MessageBoxTimeoutW(None, text + "\n\nRun it?", title, flags, 0, 300000)
    except AttributeError:
        r = u32.MessageBoxW(None, text + "\n\nRun it?", title, flags)
    return r == 6   # IDYES; IDNO = 7, timeout = 32000


def gui():
    """A Mac desktop session (not ssh): decided by launchd, not by env vars an agent could set. Windows: _win_desktop()."""
    if util.IS_WIN:
        return _win_desktop()
    if sys.platform != "darwin":
        return False
    try:
        r = subprocess.run(["/bin/launchctl", "managername"], capture_output=True, text=True, timeout=5)
        return r.stdout.strip() == "Aqua"
    except Exception:
        return False


OSASCRIPT = "/usr/bin/osascript"
# The dialog dies with lp: a small sh watches lp's pid and ends the dialog when lp is gone (killed by an agent's timeout or
# SIGKILL, where lp itself can clean nothing up), so no orphaned 'run this pack?' dialog stays on screen.
_WATCH = ('"$3" -e "$1" & c=$!; trap \'kill "$c" 2>/dev/null; exit 130\' INT TERM HUP; while kill -0 "$2" 2>/dev/null && kill -0 "$c" 2>/dev/null; do sleep 1; done; '
          'kill "$c" 2>/dev/null; wait "$c"')


def watched(binary, script, parent=None):
    """argv that runs `binary -e script` and ends it when the process `parent` (default: this lp) is gone."""
    return ["/bin/sh", "-c", _WATCH, "lp-consent", script, str(parent or os.getpid()), binary]


def _dialog(text):
    """macOS dialog in the person's session. True = Run, False = Don't run, None = no dialog possible."""
    if not gui():
        return None
    if util.IS_WIN:
        return _win_dialog(text)
    script = ('display dialog %s with title "LogicPacks: run this pack for the first time?" buttons {"Don\'t run", "Run"} '
              'default button "Don\'t run" cancel button "Don\'t run" with icon caution giving up after 300') % json.dumps(text)
    try:
        r = subprocess.run(watched(OSASCRIPT, script), capture_output=True, text=True, timeout=320)
    except Exception:
        return None
    if r.returncode != 0 and "-128" not in r.stderr and "cancel" not in r.stderr.lower():
        return None   # no GUI session
    return "button returned:Run" in r.stdout and "gave up:true" not in r.stdout


def _hold_dialog(ref):
    """One consent dialog on screen at a time (per lp home): returns the held lock, or raises when another run's dialog is
    still waiting for an answer, so repeated agent runs do not stack dialogs. The lock goes with the process."""
    p = util.path("consent.lock")
    if util.IS_WIN:
        import time
        try:
            if time.time() - os.path.getmtime(p) > 330:   # older than the dialog's 5 minutes: left by a killed run
                os.remove(p)
        except OSError:
            pass
        try:
            fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            _busy(p)
        os.write(fd, ref.encode())
        os.close(fd)
        return p
    import fcntl
    f = open(p, "a+", encoding="utf-8")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        _busy(p)
    f.seek(0)
    f.truncate()
    f.write(ref)
    f.flush()
    return f


def _busy(p):
    try:
        other = open(p, encoding="utf-8").read().strip()
    except OSError:
        other = ""
    raise LpError("not run: a dialog asking your user to allow %s is already on screen (up to 5 min). Nothing was run and "
                  "no second dialog was opened; once they answer it, run this again." % (other or "a pack"))


def _release(lock):
    try:
        if isinstance(lock, str):
            os.remove(lock)
        else:
            lock.close()
    except OSError:
        pass


def _ask_dialog(ref, text):
    """The dialog, one at a time, after a line on stderr: an agent's shell sees why lp is waiting."""
    lock = _hold_dialog(ref)
    try:
        sys.stderr.write("lp: waiting for your OK in a dialog on screen (up to 5 min) before %s runs for the first time\n" % ref)
        sys.stderr.flush()
        return _dialog(text)
    finally:
        _release(lock)


def _tty(text):
    q = "\n" + text + "\n\nRun this pack for the first time? Type RUN to allow: "
    try:
        with open("/dev/tty", "r+") as t:
            t.write(q)
            t.flush()
            return t.readline().strip() == "RUN"
    except OSError:
        if sys.stdin is not None and sys.stdin.isatty():
            sys.stderr.write(q)
            sys.stderr.flush()
            return sys.stdin.readline().strip() == "RUN"
        return None


def ensure(ref, pdir, pd, also=(), keys=None):
    """Raise unless the person allowed this pack (and `also`: a workflow's step packs, as (ref, version)). `ref` is the
    pack's space/pack id (packs.pack_id), however it was named; `keys`: the keys this run gets, shown in the dialog."""
    if not ref or own(pdir) or allowed(ref, pd):
        return
    from .appcaller import from_signed_app
    if from_signed_app():   # the app asked the person in its own window before starting lp
        record([(ref, pd.get("version"))] + list(also), "app")
        return
    text = describe(ref, pd, keys)
    if also:
        text += "\nSteps: " + ", ".join(r for r, _ in also)
    if gui():
        ok, how = _ask_dialog(ref, text), "dialog"   # a desktop Mac or Windows: the dialog only (no terminal fallback an agent could type into)
        if ok is None:
            ok = False
    else:
        ok, how = _tty(text), "terminal"
    if ok is None:
        raise LpError("needs_user_confirmation: first run of %s needs your user's OK, and there is no screen or terminal to "
                      "ask on. Ask them to run this in their own terminal, then try again:  logicpacks pack allow %s\n"
                      "--- what they will be asked ---\n%s" % (ref, ref, text))
    if not ok:
        raise LpError("not run: your user did not allow %s (nothing was run)" % ref)
    record([(ref, pd.get("version"))] + list(also), how)
    sys.stderr.write("lp: %s allowed by your user (%s)\n" % (ref, how))


def cmd_allow(a):
    from . import packs
    from .verify import has_tty
    pdir = packs.resolve_pack(a.pack)
    pd = yamlish.load_file(os.path.join(pdir, "pack.yaml")) or {}
    ref = packs.pack_id(pdir)   # the id lp run checks, however the pack is named here
    if a.revoke:
        c = _load()
        c.pop(a.pack, None)
        c.pop(ref, None)
        util.save_json(_path(), c)
        print("%s will ask again before its next run" % ref)
        return 0
    if gui():
        ok, how = bool(_ask_dialog(ref, describe(ref, pd))), "dialog"
    else:
        if not has_tty():
            raise LpError("only your user can allow a pack: they run `logicpacks pack allow %s` in their own terminal" % ref)
        ok, how = _tty(describe(ref, pd)), "terminal"
    if not ok:
        print("not allowed")
        return 1
    record([(ref, pd.get("version"))], how)
    print("allowed %s %s" % (ref, pd.get("version")))
    return 0
