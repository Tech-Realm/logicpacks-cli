"""lpc output conventions, so any coding agent can drive lpc (M14b). Every command follows them; `lpc agent-help` and
llms.txt document them from lp/lpc/spec.py.

Global flags (any position, any command; the router strips them before the command sees its argv):
  --json        stdout is exactly one JSON object (one line), nothing else; human text goes to stderr.
  --yes, -y     answer yes to every confirm (destructive steps included). Nothing else is assumed.
  --no-input    never prompt; a step that needs an answer fails with exit 5 instead. Implied when stdin is not a TTY
                and by --json.
  --no-open     never open a browser; print the link (sets LPC_NO_BROWSER=1 for children too).
A command with its own parser (argparse) can ask for them back in its argv: PASS_GLOBALS = ("--json", "--yes", ...).
The same switches as env, for agents that set them once: LPC_JSON=1, LPC_YES=1, LPC_NO_INPUT=1, LPC_NO_BROWSER=1.

Exit codes: EXIT below (name -> (code, meaning)). An error in --json mode is
  {"ok": false, "error": {"code": "<name>", "message": "...", "hint": "..."}, "exit_code": N, "command": "..."}
and a success is {"ok": true, ...command fields...}.

Commands use:
  out.json_mode(), out.interactive(), out.no_open()
  out.say(text)                    human text: stdout normally, stderr in --json mode
  out.emit(obj, human=None)        the command's result: JSON in --json mode, else human(obj) / say(...)
  out.confirm(question)            True with --yes; prompts on a TTY; else raises Fail(needs_confirm)
  out.ask(question, default=None)  a typed answer on a TTY; the default (or Fail(needs_confirm)) otherwise
  raise out.Fail("not_found", "no such pack", hint="lpc spaces ls")   -> right exit code + error shape
Light on purpose: os/sys/json only.
"""
import io
import json
import os
import sys

# name -> (exit code, meaning). The order is the documented table; never renumber, only add.
EXIT = {
    "ok": (0, "success"),
    "error": (1, "failed (anything not covered below)"),
    "usage": (2, "bad command, option or argument"),
    "not_signed_in": (3, "needs a LogicPacks sign-in (lpc login)"),
    "api_unavailable": (4, "the LogicPacks API is not answering (own keys and local models still work)"),
    "needs_confirm": (5, "needs a confirm or an answer, and lpc may not prompt (rerun with --yes or pass the value)"),
    "not_found": (6, "the thing named does not exist"),
    "limit": (7, "out of credits, over a limit or rate-limited"),
    "conflict": (8, "busy or already exists (another lpc holds the lock, name taken)"),
    "missing_dependency": (9, "a tool, binary or provider key this needs is not on this computer"),
    "unsupported": (10, "not in this build or not on this OS yet"),
    "timeout": (11, "timed out waiting"),
    "network": (12, "a remote service (GitHub, Cloudflare, a provider) is unreachable"),
    "forbidden": (13, "signed in, but the key or role may not do this"),
    "name_clash": (14, "another program named lpc comes first in PATH (the CUPS printer command /usr/sbin/lpc)"),
    "interrupted": (130, "stopped by Ctrl-C / SIGINT"),
    "terminated": (143, "stopped by SIGTERM (SIGHUP: exit 129); what it started was stopped first"),
}
CODE = {name: code for name, (code, _m) in EXIT.items()}
NAME = {code: name for name, (code, _m) in EXIT.items()}
NAME[129] = "terminated"   # SIGHUP (128 + 1): the same name, its own conventional exit code

GLOBAL_FLAGS = (
    ("--json", "one JSON object on stdout, nothing else; human text on stderr; implies --no-input"),
    ("--yes", "answer yes to every confirm (alias -y)"),
    ("--no-input", "never prompt; a needed answer fails with exit 5 (implied when stdin is not a TTY)"),
    ("--no-open", "never open a browser; print the link instead"),
)
_FLAG_ENV = {"--json": "LPC_JSON", "--yes": "LPC_YES", "-y": "LPC_YES", "--no-input": "LPC_NO_INPUT",
             "--no-open": "LPC_NO_BROWSER"}


def _on(name):
    return (os.environ.get(name) or "").strip().lower() not in ("", "0", "false", "no", "off")


# lp's messages name lp's commands. lpc passes many of them through (lp/cflogin.py, lp/lplogin.py, lp/agent.py), and there
# `lp login` / `lp cloudflare login` point at a command the person may not have (the wheel ships no `lp` script) or at the
# wrong sign-in. lpc_words() says them the lpc way. `lp login --handle` (the pack-signing key) has no lpc twin: left alone.
# Compiled on first use, not at import: `lpc code` / `lpc .` reusing a running server import out.py and nothing heavy
# (tests/test_lpc.py test_reuse_path_imports_nothing_heavy); re + two lookbehind patterns at import cost that path ms.
_LP_WORDS_SRC = ((r"(?<![\w./-])lp cloudflare login\b", "lpc connect cloudflare"),
                 (r"(?<![\w./-])lp login\b(?! --handle)", "lpc login"),
                 (r"(?<![\w./-])lp keys (?:own )?add\b(?: ([A-Z][A-Z0-9_]+))?", "_keys"))
_LP_WORDS = []
# lp's keys-add command with a vault name (OPENAI_API_KEY) -> `lpc keys add openai` (lpc's provider names, lp/lpc/cmd_keys.py)
_VAULT_TO_PROVIDER = {"OPENAI_API_KEY": "openai", "ANTHROPIC_API_KEY": "anthropic", "GEMINI_API_KEY": "google",
                      "OPENROUTER_API_KEY": "openrouter", "REPLICATE_API_TOKEN": "replicate", "VAST_API_KEY": "vast",
                      "FAL_KEY": "fal", "DEEPSEEK_API_KEY": "deepseek", "MISTRAL_API_KEY": "mistral", "GROQ_API_KEY": "groq",
                      "XAI_API_KEY": "xai"}


def _keys_words(m):
    name = m.group(1)
    if not name:
        return "lpc keys add"
    return "lpc keys add " + _VAULT_TO_PROVIDER.get(name, "<provider>")


def lpc_words(text):
    """lp's sign-in commands in a message, said as lpc's (`lp login` -> `lpc login`, `lp cloudflare login` -> `lpc connect cloudflare`)."""
    if not text:
        return text
    text = str(text)
    if "lp " not in text:
        return text
    if not _LP_WORDS:
        import re
        _LP_WORDS.extend((re.compile(rx), _keys_words if to == "_keys" else to) for rx, to in _LP_WORDS_SRC)
    for rx, to in _LP_WORDS:
        text = rx.sub(to, text)
    return text


class Fail(Exception):
    """A command failure with a documented exit code: raise Fail("not_found", "message", hint="what to do").
    Message and hint go through lpc_words(), so an lp error passed through names lpc's commands."""

    def __init__(self, code, message, /, hint=None, exit=None, **extra):   # positional-only: extra may carry "code"
        if code not in CODE:
            raise ValueError("unknown lpc error code %r" % code)
        if exit is not None and NAME.get(exit) != code:
            raise ValueError("exit %r is not a code of %r" % (exit, code))
        message, hint = lpc_words(message), lpc_words(hint)
        super().__init__(message)
        self.code, self.message, self.hint, self.extra, self._exit = code, message, hint, extra, exit

    @property
    def exit_code(self):
        return CODE[self.code] if self._exit is None else self._exit


# ------------------------------------------------------------------ secrets on the command line
# A key pasted on the command line by mistake (`lpc login sk-...`, `lpc doctor --key=...`) must not be printed back by a usage
# error ("unrecognized arguments: <the key>"), by any command's stderr or by the --json error (audit: usage-echoes-argv; lp fixed
# the same for `lp key add`, r5-keys-keys-help-stdin-echo). main() records argv; every error text and stderr line goes through hide().
HIDDEN = "[hidden]"
_ARGV = {"argv": None, "words": None}
_KEYISH = None


def set_argv(argv):
    _ARGV.update(argv=list(argv), words=None)


def looks_secret(word):
    """Does a command-line word look like a key or token? lp.scan's rules, or key-shaped: 16+ characters of key alphabet, random
    looking (letters and digits, high entropy), not a path, file or domain name."""
    global _KEYISH
    w = str(word or "").strip()
    if len(w) < 8 or any(c.isspace() for c in w):
        return False
    from lp import scan
    if scan.find_secrets(w):
        return True
    if len(w) < 16 or scan.ALLOW_VALUE.match(w) or w.lower().startswith(("http:", "https:", "lp_sealed_")):
        return False
    if _KEYISH is None:
        import re
        _KEYISH = (re.compile(r"[A-Za-z0-9_\-+/=.:~]+"), re.compile(r"\.[A-Za-z][A-Za-z0-9]{1,5}$"))
    if not _KEYISH[0].fullmatch(w) or "/" in w or _KEYISH[1].search(w):
        return False
    try:
        if os.path.exists(w):
            return False
    except (OSError, ValueError):
        pass
    e = scan.entropy(w)
    has_digit, has_alpha = any(c.isdigit() for c in w), any(c.isalpha() for c in w)
    return (has_digit and has_alpha and e >= 3.0) or e >= 4.0


def _secret_words():
    if _ARGV["words"] is None:
        argv = _ARGV["argv"] if _ARGV["argv"] is not None else sys.argv[1:]
        words = set()
        for a in argv:
            a = str(a)
            parts = [a]
            if "=" in a:
                parts.append(a.split("=", 1)[1])
            for p in parts:       # paths skipped before lp.scan is even imported (startup stays light)
                if len(p) >= 12 and ("/" not in p or "://" in p) and "\\" not in p and looks_secret(p):
                    words.add(p)
        _ARGV["words"] = sorted(words, key=len, reverse=True)
    return _ARGV["words"]


def hide(text):
    """An error / stderr text without any secret-looking command-line word (and nothing lp.scan calls a secret)."""
    if text is None:
        return text
    t = str(text)
    words = _secret_words()
    for w in words:
        t = t.replace(w, HIDDEN)
    if words or len(t) >= 16:
        from lp import scan
        t = scan.redact(t, repl=HIDDEN)
    return t


def shown_arg(a):
    """A bad command-line argument as an error message may name it: --opt=value -> --opt=[hidden] (the value is never repeated),
    a secret-looking word -> [hidden], anything else as is."""
    a = str(a)
    if a.startswith("-") and "=" in a:
        return a.split("=", 1)[0] + "=" + HIDDEN
    return HIDDEN if looks_secret(a) else a


_UNRECOGNIZED = "unrecognized arguments: "


def _unrecognized(m):
    if _UNRECOGNIZED not in m:
        return m
    head, rest = m.split(_UNRECOGNIZED, 1)
    line, nl, tail = rest.partition("\n")
    return head + _UNRECOGNIZED + " ".join(shown_arg(x) for x in line.split(" ")) + nl + tail


def clean_usage(message):
    """An argparse error message made safe: the words after "unrecognized arguments:" go through shown_arg, then hide()."""
    return hide(_unrecognized(str(message)))


class _Hider(io.TextIOBase):
    """stderr with the secret-looking command-line words replaced (argparse and every command print there)."""

    def __init__(self, real, words):
        self.real, self.words = real, words

    def write(self, s):
        t = _unrecognized(s) if isinstance(s, str) else s
        for w in self.words:
            t = t.replace(w, HIDDEN)
        self.real.write(t)
        return len(s)

    def flush(self):
        self.real.flush()

    def isatty(self):
        try:
            return self.real.isatty()
        except (AttributeError, ValueError, OSError):
            return False

    def fileno(self):
        return self.real.fileno()

    def __getattr__(self, name):
        return getattr(self.real, name)


def strip_globals(argv):
    """argv without the global flags; turns them on (env, so child processes and binaries see them too).
    Stops at a bare `--` (what follows belongs to the command)."""
    rest, i = [], 0
    argv = list(argv)
    while i < len(argv):
        a = argv[i]
        if a == "--":
            rest.extend(argv[i:])
            break
        if a in _FLAG_ENV:
            os.environ[_FLAG_ENV[a]] = "1"
        else:
            rest.append(a)
        i += 1
    return rest


def passthrough(flags):
    """The global flags in `flags` that are on (from the command line or the env), for a command whose own parser
    wants them in its argv: a cmd module sets PASS_GLOBALS = ("--json", "--yes", "--no-open", "--no-input")."""
    return [f for f in flags if f in _FLAG_ENV and _on(_FLAG_ENV[f])]


def json_mode():
    return _on("LPC_JSON")


def yes():
    return _on("LPC_YES")


def no_open():
    return _on("LPC_NO_BROWSER")


class _NulStdin:
    """sys.stdin when it is the NUL device on Windows: isatty() False. NUL is a character device, so Windows (the C
    runtime's isatty) calls it a TTY; lpc then prompted, and getpass waited for keys on a console nobody types into."""

    def __init__(self, real):
        self._real = real

    def isatty(self):
        return False

    def __iter__(self):
        return iter(self._real)

    def __getattr__(self, name):
        return getattr(self._real, name)


def fix_nul_stdin():
    """Windows: `lpc ... < NUL` (or subprocess.DEVNULL, a service, a scheduled task) is not interactive. A console
    answers GetConsoleMode; NUL does not. Idempotent; a no-op elsewhere."""
    if not sys.platform.startswith("win") or sys.stdin is None or isinstance(sys.stdin, _NulStdin):
        return
    try:
        fd = sys.stdin.fileno()
        if not os.isatty(fd):
            return
        import ctypes
        import msvcrt
        mode = ctypes.c_ulong()
        if ctypes.windll.kernel32.GetConsoleMode(ctypes.c_void_p(msvcrt.get_osfhandle(fd)), ctypes.byref(mode)):
            return
    except (AttributeError, ValueError, OSError, ImportError):
        return
    sys.stdin = _NulStdin(sys.stdin)


def stdin_tty():
    try:
        return bool(sys.stdin) and sys.stdin.isatty()
    except (AttributeError, ValueError, OSError):
        return False


def interactive():
    """May lpc prompt? Only on a TTY stdin, without --no-input and outside --json."""
    return stdin_tty() and not _on("LPC_NO_INPUT") and not json_mode()


def say(text="", end="\n"):
    """Human text: stdout normally, stderr in --json mode (stdout stays one JSON object)."""
    (sys.stderr if json_mode() else sys.stdout).write(str(text) + end)


def warn(text):
    sys.stderr.write(str(text) + "\n")


def dumps(obj):
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False, default=str)


def emit(obj, human=None):
    """The command's result. --json: one JSON object on stdout ("ok": true added when missing). Otherwise
    human(obj) when given, else a short key: value listing."""
    if json_mode():
        if not isinstance(obj, dict):
            obj = {"result": obj}
        obj = dict({"ok": True}, **obj)
        sys.stdout.write(dumps(obj) + "\n")
        sys.stdout.flush()
        return
    if human is not None:
        r = human(obj)
        if r:
            say(r)
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k != "ok":
                say("%s: %s" % (k, v))
    else:
        say(obj)


def confirm(question, default=False):
    """True with --yes. On a TTY (and no --no-input/--json) asks on stderr. Otherwise raises Fail(needs_confirm)."""
    if yes():
        return True
    if not interactive():
        raise Fail("needs_confirm", "needs a confirm: %s" % question, hint="rerun with --yes to confirm")
    sys.stderr.write("%s [%s] " % (question, "Y/n" if default else "y/N"))
    sys.stderr.flush()
    a = (sys.stdin.readline() or "").strip().lower()
    if not a:
        return default
    return a in ("y", "yes")


def ask(question, default=None, flag=None):
    """A typed answer on a TTY; non-interactive: the default, or Fail(needs_confirm) naming the flag to pass."""
    if not interactive():
        if default is not None:
            return default
        raise Fail("needs_confirm", "needs an answer: %s" % question,
                   hint=("pass %s" % flag) if flag else "pass the value as an option")
    sys.stderr.write("%s%s " % (question, " [%s]" % default if default is not None else ""))
    sys.stderr.flush()
    a = (sys.stdin.readline() or "").strip()
    return a or default


def error_obj(code, message, /, hint=None, command=None, exit_code=None, **extra):
    e = {"code": code, "message": message}
    if hint:
        e["hint"] = hint
    d = {"ok": False, "error": e, "exit_code": CODE.get(code, 1) if exit_code is None else exit_code}
    if command:
        d["command"] = command
    d.update(extra)
    return d


class _Tee(io.TextIOBase):
    """stderr that still reaches the terminal but remembers the last lines (for the error message in --json)."""

    def __init__(self, real):
        self.real, self.buf = real, []

    def write(self, s):
        self.buf.append(s)
        try:
            self.real.write(s)
        except (OSError, ValueError):
            pass
        return len(s)

    def flush(self):
        try:
            self.real.flush()
        except (OSError, ValueError):
            pass

    def isatty(self):
        try:
            return self.real.isatty()
        except (AttributeError, ValueError, OSError):
            return False

    def last_line(self):
        lines = [x.strip() for x in "".join(self.buf).splitlines() if x.strip()]
        return lines[-1] if lines else ""


def _clean_msg(line, command):
    for p in ("lpc %s: " % command, "lpc: "):
        if line.startswith(p):
            return line[len(p):]
    return line


def _normalize(command, code, captured, tee):
    """What a command printed on stdout in --json mode -> exactly one JSON object on the real stdout."""
    text = captured.strip()
    obj = None
    if text:
        try:
            obj = json.loads(text)
        except ValueError:
            lines = [x for x in text.splitlines() if x.strip()]
            try:                                 # several JSON lines: the last object is the result
                cand = json.loads(lines[-1])
                obj = cand if isinstance(cand, dict) else None
                if obj is not None and len(lines) > 1:
                    sys.stderr.write("\n".join(lines[:-1]) + "\n")
            except (ValueError, IndexError):
                obj = None
        if obj is None:
            sys.stderr.write(captured if captured.endswith("\n") else captured + "\n")
    if obj is not None and not isinstance(obj, dict):
        obj = {"result": obj}
    if obj is None:
        obj = {"text": text} if text else {}
    obj = dict({"ok": code == 0}, **obj)
    obj.setdefault("command", command)
    obj.setdefault("exit_code", code)
    if code != 0:
        obj["ok"] = False
        err = obj.get("error")
        name = NAME.get(code, "error")
        if isinstance(err, str):                 # {"error": "api_offline", "message": "..."}: keep the word as detail
            e = {"code": name, "message": obj.pop("message", None) or err, "detail": err}
            if obj.get("hint"):
                e["hint"] = obj.pop("hint")
            obj["error"] = e
        elif not isinstance(err, dict):
            msg = _clean_msg(tee.last_line(), command) if tee else ""
            obj["error"] = {"code": name, "message": msg or EXIT.get(name, EXIT["error"])[1]}
        else:
            err.setdefault("code", name)
            err.setdefault("message", EXIT.get(name, EXIT["error"])[1])
    return obj


LOCK_HINT = "another lpc is using it right now: run the same command again in a moment (LPC_LOCK_TIMEOUT sets the wait)"


def lock_busy(e):
    """The LockTimeout behind e (e itself, or what a command turned into Fail("error")/LpError), else None. By class name,
    so this module stays light (no import of filelock)."""
    seen = 0
    while e is not None and seen < 8:
        if any(k.__name__ == "LockTimeout" for k in type(e).__mro__):
            return e
        e = e.__cause__ or e.__context__
        seen += 1
    return None


def as_fail(e):
    """e -> a Fail when it is one we document (a busy lock is conflict, exit 8), else None."""
    if isinstance(e, Fail):
        if e.code == "error" and lock_busy(e) is not None:
            return Fail("conflict", e.message, hint=e.hint or LOCK_HINT, **e.extra)
        return e
    lt = lock_busy(e)
    if lt is not None:
        return Fail("conflict", str(lt), hint=LOCK_HINT)
    return None


def run(command, fn, argv):
    """Run fn(argv) -> exit code under the conventions: Fail -> its code and error shape, Ctrl-C -> 130, and in
    --json mode stdout ends up exactly one JSON object whatever the command printed. Returns the exit code."""
    real_err = sys.stderr
    if not isinstance(real_err, _Hider):
        sys.stderr = _Hider(real_err, _secret_words())
    try:
        if json_mode():
            os.environ["LPC_NO_INPUT"] = "1"
            return _run_json(command, fn, argv)
        try:
            r = fn(argv)
            return 0 if r is None else int(r)
        except Exception as e:                 # noqa: BLE001 (a Fail or a busy lock get their code; anything else re-raises)
            f = as_fail(e)
            if f is None:
                raise
            sys.stderr.write("%s: %s\n" % ("lpc" if command in ("lpc", "help") else "lpc " + command, hide(f.message)))
            if f.hint:
                sys.stderr.write("  hint: %s\n" % hide(f.hint))
            return f.exit_code
        except KeyboardInterrupt:
            return CODE["interrupted"]
    finally:
        sys.stderr = real_err


_EARLY = {"out": None, "done": False, "command": None}


def emit_now(obj):
    """For commands that keep running (lpc share): with --json, write the one JSON object NOW, while the command goes on;
    stdout then stays quiet until exit. Without --json (or outside out.run) it returns False and the caller prints for people."""
    if not json_mode() or _EARLY["out"] is None or _EARLY["done"]:
        return False
    if not isinstance(obj, dict):
        obj = {"result": obj}
    d = dict({"ok": True}, **obj)
    d.setdefault("command", _EARLY["command"])
    _EARLY["out"].write(dumps(d) + "\n")
    _EARLY["out"].flush()
    _EARLY["done"] = True
    return True


def _run_json(command, fn, argv):
    real_out, real_err = sys.stdout, sys.stderr
    buf, tee = io.StringIO(), _Tee(real_err)
    sys.stdout, sys.stderr = buf, tee
    _EARLY.update(out=real_out, done=False, command=command)
    fail = None
    try:
        r = fn(argv)
        code = 0 if r is None else int(r)
    except Fail as f:
        f = as_fail(f)
        fail, code = f, f.exit_code
    except KeyboardInterrupt as e:
        code = CODE["interrupted"]
        if getattr(e, "message", None):        # lp.deploy.StepInterrupted: says what was stopped
            fail = Fail("interrupted", e.message)
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
        if getattr(e, "reason", None) == "terminated" and NAME.get(code) == "terminated":   # lp.deploy.StepTerminated
            fail = Fail("terminated", getattr(e, "message", None) or EXIT["terminated"][1], exit=code)
    except Exception as e:                     # never a traceback on stdout in --json mode
        fail = as_fail(e) or Fail("error", "%s: %s" % (type(e).__name__, e))
        code = fail.exit_code
    finally:
        sys.stdout, sys.stderr = real_out, real_err
        early, _EARLY["out"] = _EARLY["done"], None
    if early:                                  # the object already went out (emit_now); anything else goes to stderr
        rest = buf.getvalue().strip()
        if rest:
            real_err.write(rest + "\n")
        if fail is not None:
            real_err.write("lpc %s: %s\n" % (command, hide(fail.message)))
        return code
    if fail is not None:
        obj = error_obj(fail.code, hide(fail.message), hide(fail.hint) if fail.hint else None, command, exit_code=fail.exit_code,
                        **fail.extra)
        prev = buf.getvalue().strip()
        if prev:
            real_err.write(prev + "\n")
    else:
        obj = _normalize(command, code, buf.getvalue(), tee)
    line = dumps(obj)
    if not obj.get("ok", code == 0):           # an error object: nothing secret-looking from argv or lp.scan in it
        line = hide(line)
    real_out.write(line + "\n")
    real_out.flush()
    return code
