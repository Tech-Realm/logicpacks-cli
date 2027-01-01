"""Shared bits of the Python SDK: session state, errors, notebook detection, mock mode and the bridge to lp's own commands.

Nothing here imports the heavy parts of lp at import time; each function imports what it needs when it is called.
"""
import contextlib
import io
import json
import os
import sys
import threading

STATE = {"chat_model": None, "image_model": None, "video_model": None, "mock": None, "mock_ai": None}
_lock = threading.Lock()


class Error(Exception):
    """A LogicPacks error with a sentence ready to show (no traceback needed)."""

    def _render_traceback_(self):          # IPython shows this instead of a traceback
        return ["LogicPacks: %s" % self]


class NeedsLp(Error):
    """This part of the SDK needs a newer lp on this computer (pip install -U logicpacks)."""


class NotYet(Error):
    """This call is part of the lpc SDK but the piece it runs on is not in this version yet. .waiting_on names that piece
    (for example "lpc share (M7)"); nothing was started or charged."""

    def __init__(self, text, waiting_on=None):
        Error.__init__(self, text)
        self.waiting_on = waiting_on


def err(e):
    """Any lp error as an Error (keeps the sentence)."""
    if isinstance(e, Error):
        return e
    return Error(str(e))


def lp_call(fn, *a, **kw):
    """Run an lp function; lp's own errors become Error with the same sentence."""
    from lp.util import LpError
    try:
        return fn(*a, **kw)
    except LpError as e:
        raise Error(str(e)) from None
    except Exception as e:
        if type(e).__name__ in ("Allowance", "GpuError"):
            raise Error(str(e)) from None
        raise


def notebook():
    """True inside Jupyter / IPython kernels (a notebook, Colab, VS Code notebooks)."""
    m = sys.modules.get("IPython")
    if not m:
        return False
    try:
        ip = m.get_ipython()
        return ip is not None and (getattr(ip, "kernel", None) is not None or type(ip).__name__ == "ZMQInteractiveShell")
    except Exception:
        return False


def show(obj):
    """display() in a notebook, print() elsewhere."""
    if notebook():
        from IPython.display import display
        display(obj)
    else:
        print(obj)


def show_html(html, text):
    if notebook():
        from IPython.display import HTML, display
        display(HTML(html))
    else:
        print(text)


def say(text):
    print(text)
    sys.stdout.flush()


# ------------------------------------------------------------------ mock mode
def mocked():
    """Mock mode: LOGICPACKS_MOCK=1 in the environment, or lpc.mock(True). Nothing leaves this computer and nothing is charged."""
    if STATE["mock"] is None:
        STATE["mock"] = os.environ.get("LOGICPACKS_MOCK", "").strip().lower() in ("1", "true", "yes", "on")
        if STATE["mock"]:
            _mock_on()
    return STATE["mock"]


def _mock_on():
    from lp import aiapi, aimock
    STATE["mock_ai"] = aimock.Opener()
    aiapi.use_opener(STATE["mock_ai"])
    from . import _mock
    _mock.reset()


def mock(on=None, api=None):
    """Switch mock mode on (or off) for this Python session: every call answers from an in-process stand-in, nothing is charged.
    The example notebooks run like this in CI (LOGICPACKS_MOCK=1). mock() without an argument only says whether it is on.
    api=False: the stand-in acts as if the LogicPacks API did not answer (lpc's local-first calls then use own keys only)."""
    if on is not None:
        STATE["mock"] = bool(on)
        if on:
            _mock_on()
        else:
            from lp import aiapi
            aiapi.use_opener(None)
            STATE["mock_ai"] = None
    if api is not None and mocked():
        from . import _mock
        _mock.STATE["api_up"] = bool(api)
    return mocked()


# ------------------------------------------------------------------ lp's own commands, as functions
class _Tee(io.TextIOBase):
    def __init__(self, live):
        self.buf, self.live, self.part = [], live, ""

    def write(self, s):
        self.buf.append(s)
        if self.live:
            self.part += s
            while "\n" in self.part:
                line, self.part = self.part.split("\n", 1)
                self.live(line)
        return len(s)

    def text(self):
        return "".join(self.buf)


def run_cli(argv, live=None):
    """Run `lp <argv>` in this process (the same parser and functions as the command line). Returns (exit code, stdout text, JSON lines).
    live(line) gets each stdout line as it comes. lp's errors raise Error."""
    from lp import cli
    from lp.util import LpError
    idx = cli._index()
    p = cli._parser_for(list(argv), idx)
    try:
        a = p.parse_args(list(argv))
    except SystemExit:
        raise Error("lp could not read these options: %s" % " ".join(argv)) from None
    out, errs = _Tee(live), io.StringIO()
    with _lock, contextlib.redirect_stdout(out), contextlib.redirect_stderr(errs):
        try:
            rc = a.fn(a) or 0
        except LpError as e:
            raise Error(str(e)) from None
        except SystemExit as e:
            rc = e.code if isinstance(e.code, int) else 1
    text = out.text()
    objs = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                objs.append(json.loads(line))
            except ValueError:
                pass
    if not objs and text.strip().startswith(("{", "[")):
        try:
            objs.append(json.loads(text))
        except ValueError:
            pass
    for o in objs:
        if isinstance(o, dict) and o.get("event") == "error":
            raise Error(o.get("error") or "failed")
    if rc and not objs:
        raise Error((errs.getvalue().strip() or text.strip() or "lp %s failed" % argv[0]).replace("lp: ", "", 1))
    return rc, text, objs


class Info(dict):
    """A dict that reads well in a notebook and a terminal; keys also work as attributes."""

    def __getattr__(self, k):
        try:
            return self[k]
        except KeyError:
            raise AttributeError(k) from None

    def __repr__(self):
        return "\n".join("%-18s %s" % (k, v) for k, v in self.items() if not k.startswith("_"))

    def _repr_html_(self):
        import html
        rows = "".join("<tr><th style='text-align:left'>%s</th><td style='text-align:left'>%s</td></tr>" % (html.escape(str(k)), html.escape(str(v)))
                       for k, v in self.items() if not str(k).startswith("_"))
        return "<table>%s</table>" % rows


class Table(list):
    """A list of dicts: pandas.DataFrame(table) works, .df() makes one, and it shows as a table."""
    columns = None

    def df(self):
        import pandas
        return pandas.DataFrame(list(self))

    def _cols(self):
        if self.columns:
            return self.columns
        cols = []
        for r in self:
            for k in r:
                if k not in cols and not str(k).startswith("_"):      # _raw and the like: kept on the row, not shown
                    cols.append(k)
        return cols

    def __repr__(self):
        cols = self._cols()
        if not self:
            return "(none)"
        w = {c: max(len(c), *(len(_cell(r.get(c))) for r in self)) for c in cols}
        w = {c: min(v, 40) for c, v in w.items()}
        lines = ["  ".join(c.ljust(w[c]) for c in cols)]
        lines += ["  ".join(_cell(r.get(c))[:40].ljust(w[c]) for c in cols) for r in self]
        return "\n".join(lines)

    def _repr_html_(self):
        import html
        cols = self._cols()
        head = "".join("<th>%s</th>" % html.escape(c) for c in cols)
        body = "".join("<tr>%s</tr>" % "".join("<td>%s</td>" % html.escape(_cell(r.get(c))) for c in cols) for r in self)
        return "<table><thead><tr>%s</tr></thead><tbody>%s</tbody></table>" % (head, body)


def _cell(v):
    if v is None:
        return ""
    if isinstance(v, dict):
        return ", ".join("%s %s" % (k, x) for k, x in v.items())
    if isinstance(v, (list, tuple)):
        return ", ".join(str(x) for x in v)
    return str(v)
