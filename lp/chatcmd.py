"""`lp ask` (one question, one answer) and `lp chat` (a conversation in the terminal), on your LogicPacks AI.

    lp ask "how do I undo the last git commit?"
    lp ask -m smarter "explain this" --file err.log        a file (or a picture) goes with the question
    git diff | lp ask "write a commit message"             what comes in on stdin goes with it too
    lp chat [-m MODEL]                                     /model NAME, /new, /exit inside

The model: -m, else `lp models use` / `lp settings` (this folder, then your account), else Default, else Smarter, else the first
model your account can use (lp ai check). A model the gateway refuses for your account (no $1 plan, a Priority model) moves on to
the next usable one and says so, unless you named it with -m or LP_MODEL. No tools here: for work on files and commands use `lp agent`.
Own-key models (own:<provider>/<model>, lp models lists them) go straight from this computer to the provider with your key
(lp/ownproviders.py): never through LogicPacks, 0 credits, no day-credit limit.
Print-free: ask(question, model, files, stdin_text) -> {answer, model, usage, credits}.
"""
import json
import re
import sys

from .util import LpError

SYSTEM = "You are a concise, accurate assistant in a terminal. Answer in plain text or short Markdown."
PREFER = ("default", "smarter")      # lp ask / lp chat with nothing chosen: Default first (lp agent: Smarter first)


def _ai():
    from . import aiapi
    return aiapi


def _saved(cwd=None):
    """(the model saved with lp models use / lp settings / LP_MODEL, whether the person named it for this run: env), or (None, False)."""
    from . import settings
    try:
        e = settings.effective(cwd, remote=False)
    except Exception:
        return None, False
    src = e["from"].get("model")
    return (e["settings"]["model"], src == "env") if src not in (None, "default") else (None, False)


def strict_model(name=None, cwd=None):
    """True when the person named the model (-m, LP_MODEL): a refusal is then an error, never a quiet switch to another model."""
    return bool(name) or _saved(cwd)[1]


def model_for(name=None, cwd=None):
    """The chat model id: the one asked for (id or label), else the saved one, else a model this account can use (Default first)."""
    want = name or _saved(cwd)[0]
    if not want:
        try:
            return _ai().default_chat(PREFER)
        except LpError:
            from . import settings
            return settings.DEFAULTS["model"]
    if _own(want):
        from . import ownproviders
        ownproviders.split(want)
        return want
    try:
        return _ai().resolve(want, "chat")
    except LpError:
        if name:
            raise
        return want      # the gateway's own sentence comes with the call (plan needed, not open for this key, ...)


def _own(model):
    return str(model or "").startswith("own:")


def _chat(messages, model, on_text=None, strict=True):
    """Own-key models straight to the provider (0 credits: no day-credit guard, nothing counted as spent); everything else on
    the LogicPacks AI. strict False: a model refused for this account moves on to the next usable one (r["note"] says so)."""
    if _own(model):
        from . import ownproviders
        return ownproviders.chat(messages, model, on_text=on_text)
    _guard_day(messages, model)
    r = _ai().chat(messages, model, on_text=on_text, fallback=not strict, prefer=PREFER)
    _spent(r.get("charged_usd"))
    return r


def _guard_day(messages, model):
    from . import settings
    if settings.day_credits() is None:
        return
    try:
        p = _ai().chat_price(messages, model)
    except Exception:
        return
    usd = p.get("usd_max")
    if isinstance(usd, (int, float)):
        settings.check_day(usd / 0.01, "this question")


def _spent(usd):
    from . import settings
    settings.add_spent(_credits(usd))


def _credits(usd):
    return round(usd / 0.01, 3) if isinstance(usd, (int, float)) else None


def ask(question, model=None, files=(), stdin_text=None, on_text=None, system=SYSTEM):
    if not (question or "").strip() and not stdin_text:
        raise LpError("a question is needed: lp ask \"...\"")
    ai = _ai()
    items = [question or "Here it is:"]
    if stdin_text:
        items.append("\n\n```\n%s\n```" % stdin_text[:200000])
    items += list(files or ())
    msg = ai.user(*items)
    mid = model_for(model)
    messages = [{"role": "system", "content": system}, msg]
    r = _chat(messages, mid, on_text=on_text, strict=strict_model(model))
    return {"answer": r["message"].get("content") or "", "model": r["model"], "usage": r.get("usage") or {},
            "credits": _credits(r.get("charged_usd")), "note": r.get("note")}


class Conversation:
    """lp chat's state, also for the TUI: send(text) -> answer dict; the history stays in .messages."""

    def __init__(self, model=None, system=SYSTEM):
        self.model, self.strict = model_for(model), strict_model(model)
        self.messages = [{"role": "system", "content": system}]

    def send(self, text, files=(), on_text=None):
        ai = _ai()
        self.messages.append(ai.user(text, *files))
        try:
            r = _chat(self.messages, self.model, on_text=on_text, strict=self.strict)
        except BaseException:
            self.messages.pop()      # not answered: the question is not kept, so a retry doesn't send it twice
            raise
        self.model = r.get("model") or self.model      # moved on from a refused model: the conversation keeps the one that answered
        m = {"role": "assistant", "content": r["message"].get("content") or ""}
        self.messages.append(m)
        return {"answer": m["content"], "model": r["model"], "usage": r.get("usage") or {}, "credits": _credits(r.get("charged_usd")),
                "note": r.get("note")}

    def use(self, name):
        self.model, self.strict = model_for(name), True
        return self.model

    def reset(self):
        del self.messages[1:]


def _write(s):
    sys.stdout.write(s)
    sys.stdout.flush()


def _folder_note(a):
    if not getattr(a, "model", None):
        from . import settings
        n = settings.model_note()
        if n:
            sys.stderr.write("(%s)\n" % n)


def cmd_ask(a):
    _folder_note(a)
    stdin_text = None
    if not sys.stdin.isatty():
        try:
            stdin_text = sys.stdin.read() or None
        except (OSError, ValueError):
            stdin_text = None
    stream = not a.json and sys.stdout.isatty()
    d = ask(" ".join(a.question), a.model, a.file or (), stdin_text, on_text=_write if stream else None)
    if d.get("note") and not a.json:
        sys.stderr.write("(%s)\n" % d["note"])
    if a.json:
        print(json.dumps(d, indent=2))
    elif stream:
        _write("\n")
    else:
        print(d["answer"])
    return 0


KEY_REFUSED = re.compile(r"did not accept the key|switched off for this key|not signed in|Not signed in")


def cmd_chat(a):
    _folder_note(a)
    c = Conversation(a.model)
    tty = sys.stdin.isatty()
    if tty:
        print("lp chat on %s. /model NAME, /new, /exit. Files and commands: lp agent." % c.model)
    failed = False      # the last question got no answer: the exit code says so, as lp ask and lp agent do
    while True:
        try:
            line = input("> " if tty else "")
        except (EOFError, KeyboardInterrupt):
            print()
            return 1 if failed else 0
        line = line.strip()
        if not line:
            continue
        if line in ("/exit", "/quit", "/q"):
            return 1 if failed else 0
        if line == "/new":
            c.reset()
            print("(new conversation)")
            continue
        if line.startswith("/model"):
            arg = line[6:].strip()
            try:
                print("model: %s" % (c.use(arg) if arg else c.model))
            except LpError as e:
                print("error: %s" % e)
            continue
        try:
            r = c.send(line, on_text=_write)
            _write("\n")
            failed = False
            if r.get("note"):
                print("(%s)" % r["note"])
        except LpError as e:
            failed = True
            sys.stderr.write("error: %s\n" % e)
            if KEY_REFUSED.search(str(e)):      # every next question would get the same answer
                return 1


def add_parsers(sub):
    x = sub.add_parser("ask", help="one question to your LogicPacks AI (Default unless you pick another or your account can't use it): ask \"...\" [-m MODEL] [--file F]")
    x.add_argument("question", nargs="*")
    x.add_argument("-m", "--model", help="a model id or name (lp models); default: lp models use / lp settings, else Default, else a model your account can use")
    x.add_argument("-f", "--file", action="append", help="a file or picture to send along (repeat for more)")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_ask)
    x = sub.add_parser("chat", help="a conversation with your LogicPacks AI in the terminal (no tools; lp agent has them)")
    x.add_argument("-m", "--model", help="a model id or name (lp models)")
    x.set_defaults(fn=cmd_chat)
