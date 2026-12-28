"""`lp ask` (one question, one answer) and `lp chat` (a conversation in the terminal), on your LogicPacks AI.

    lp ask "how do I undo the last git commit?"
    lp ask -m smarter "explain this" --file err.log        a file (or a picture) goes with the question
    git diff | lp ask "write a commit message"             what comes in on stdin goes with it too
    lp chat [-m MODEL]                                     /model NAME, /new, /exit inside

The model: -m, else `lp models use` / `lp settings` (this folder, then your account), else Default. DeepSeek is used only when
you pick it. No tools here: for work on files and commands use `lp agent`.
Own-key models (own:<provider>/<model>, lp models lists them) go straight from this computer to the provider with your key
(lp/ownproviders.py): never through LogicPacks, 0 credits, no day-credit limit.
Print-free: ask(question, model, files, stdin_text) -> {answer, model, usage, credits}.
"""
import json
import sys

from .util import LpError

SYSTEM = "You are a concise, accurate assistant in a terminal. Answer in plain text or short Markdown."


def _ai():
    from . import aiapi
    return aiapi


def model_for(name=None, cwd=None):
    """The chat model id: the one asked for (id or label), else the saved default."""
    from . import settings
    want = name or settings.default_model(cwd)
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


def _chat(messages, model, on_text=None):
    """Own-key models straight to the provider (0 credits: no day-credit guard, nothing counted as spent); everything else on
    the LogicPacks AI."""
    if _own(model):
        from . import ownproviders
        return ownproviders.chat(messages, model, on_text=on_text)
    _guard_day(messages, model)
    r = _ai().chat(messages, model, on_text=on_text)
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
    r = _chat(messages, mid, on_text=on_text)
    return {"answer": r["message"].get("content") or "", "model": r["model"], "usage": r.get("usage") or {},
            "credits": _credits(r.get("charged_usd"))}


class Conversation:
    """lp chat's state, also for the TUI: send(text) -> answer dict; the history stays in .messages."""

    def __init__(self, model=None, system=SYSTEM):
        self.model = model_for(model)
        self.messages = [{"role": "system", "content": system}]

    def send(self, text, files=(), on_text=None):
        ai = _ai()
        self.messages.append(ai.user(text, *files))
        r = _chat(self.messages, self.model, on_text=on_text)
        m = {"role": "assistant", "content": r["message"].get("content") or ""}
        self.messages.append(m)
        return {"answer": m["content"], "model": r["model"], "usage": r.get("usage") or {}, "credits": _credits(r.get("charged_usd"))}

    def use(self, name):
        self.model = model_for(name)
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
    if a.json:
        print(json.dumps(d, indent=2))
    elif stream:
        _write("\n")
    else:
        print(d["answer"])
    return 0


def cmd_chat(a):
    _folder_note(a)
    c = Conversation(a.model)
    tty = sys.stdin.isatty()
    if tty:
        print("lp chat on %s. /model NAME, /new, /exit. Files and commands: lp agent." % c.model)
    while True:
        try:
            line = input("> " if tty else "")
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        line = line.strip()
        if not line:
            continue
        if line in ("/exit", "/quit", "/q"):
            return 0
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
            c.send(line, on_text=_write)
            _write("\n")
        except LpError as e:
            print("error: %s" % e)


def add_parsers(sub):
    x = sub.add_parser("ask", help="one question to your LogicPacks AI (Default unless you pick another): ask \"...\" [-m MODEL] [--file F]")
    x.add_argument("question", nargs="*")
    x.add_argument("-m", "--model", help="a model id or name (lp models); default: lp models use / lp settings, else Default")
    x.add_argument("-f", "--file", action="append", help="a file or picture to send along (repeat for more)")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_ask)
    x = sub.add_parser("chat", help="a conversation with your LogicPacks AI in the terminal (no tools; lp agent has them)")
    x.add_argument("-m", "--model", help="a model id or name (lp models)")
    x.set_defaults(fn=cmd_chat)
