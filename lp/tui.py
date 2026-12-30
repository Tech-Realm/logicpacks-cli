"""`lp agent --tui`: the full-screen LogicPacks agent.

  lp agent --tui                  start in this folder
  lp agent --tui --continue       go on with the last session of this folder (-r ID: a saved one)
  lp agent --tui --plan|--auto    start in plan mode (read-only) or auto mode (no questions)

Keys: Enter sends · Alt-Enter or Ctrl-J new line · Esc stops the answer or step · Shift-Tab ask/auto/plan · Ctrl-O open/close steps
· PgUp/PgDn scroll · / commands · @ add a file · Ctrl-D quits.

Speed: the first frame is drawn before the agent core (HTTP, TLS, JSON) is imported; that loads in the background while you type.
Only rows that changed are written, in one write per frame.
"""
import os
import sys
import time

from . import mdterm
from .mdterm import dw, wrap, render_row, B, D, _Lazy, _Rx

re = _Lazy("re")
threading = _Lazy("threading")

T0 = time.perf_counter()

# ---------------------------------------------------------------- look
# Our palette. Foregrounds that read on dark and light backgrounds alike; the few backgrounds (your prompt, the selected row, diff
# lines) come in a dark and a light set. The theme is guessed from LP_THEME / COLORFGBG for the first frame, then asked of the
# terminal itself (OSC 11, answered within milliseconds by most terminals; no answer: the guess stays).
ACC = AMBER = RED = GREEN = GREY = USER_BG = SEL_BG = RULE = ADD = DEL = ""
MODES = {}
THEME = {"light": False, "truecolor": False, "gen": 0, "nocolor": False}


def set_theme(light=None, truecolor=None):
    global ACC, AMBER, RED, GREEN, GREY, USER_BG, SEL_BG, RULE, ADD, DEL, MODES
    if light is not None:
        THEME["light"] = light
    if truecolor is not None:
        THEME["truecolor"] = truecolor
    lt, tc = THEME["light"], THEME["truecolor"]
    ACC = "38;5;30" if lt else "38;5;43"                     # our teal
    AMBER = "38;5;130" if lt else "38;5;214"
    RED = "38;5;160" if lt else "38;5;203"
    GREEN = "38;5;28" if lt else "38;5;114"
    GREY = "38;5;244" if lt else "38;5;245"
    RULE = "38;5;251" if lt else "38;5;238"
    if tc:
        USER_BG = "48;2;234;238;242" if lt else "48;2;40;44;52"
        SEL_BG = "48;2;222;230;236" if lt else "48;2;50;56;66"
    else:
        USER_BG = "48;5;255" if lt else "48;5;236"
        SEL_BG = "48;5;254" if lt else "48;5;238"
    ADD = "38;5;22;48;5;194" if lt else "38;5;114;48;5;22"
    DEL = "38;5;88;48;5;224" if lt else "38;5;217;48;5;52"
    MODES = {"ask": ("ASK", "38;5;16;48;5;43" if not lt else "38;5;231;48;5;30"),
             "auto": ("AUTO", "38;5;16;48;5;214" if not lt else "38;5;231;48;5;166"),
             "plan": ("PLAN", "38;5;16;48;5;141" if not lt else "38;5;231;48;5;98")}
    mdterm.ACCENT = ACC
    mdterm.CODE = "38;5;166" if lt else "38;5;215"
    mdterm.LINK = "38;5;25" if lt else "38;5;75"
    mdterm.KW, mdterm.STR, mdterm.NUM, mdterm.COM = (("38;5;127", "38;5;28", "38;5;130", "38;5;244") if lt else
                                                     ("38;5;176", "38;5;114", "38;5;180", "38;5;244"))
    THEME["gen"] += 1


def guess_theme():
    """(light, truecolor) from the environment, before the terminal answers."""
    v = os.environ.get("LP_THEME", "").lower()
    light = False
    if v in ("light", "dark"):
        light = v == "light"
    else:
        fgbg = os.environ.get("COLORFGBG", "")
        try:
            light = int(fgbg.rsplit(";", 1)[-1]) in (7, 15)
        except ValueError:
            pass
    tc = os.environ.get("COLORTERM", "").lower() in ("truecolor", "24bit")
    return light, tc


def osc_light(body):
    """The answer to OSC 11 ("11;rgb:RRRR/GGGG/BBBB") -> True for a light background, None if it can't be read."""
    try:
        rgb = body.split(":", 1)[1].split("/")
        r, g, b = (int(x[:2], 16) / 255.0 for x in rgb[:3])
    except (IndexError, ValueError):
        return None
    return 0.2126 * r + 0.7152 * g + 0.0722 * b > 0.5


set_theme(*guess_theme())
SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
PLACEHOLDER = "Ask anything · / commands · @ add a file"
PASTE_LINES, PASTE_CHARS = 8, 1500      # a paste bigger than this shows as one chip in the input; the full text is sent
COMMANDS = [("/help", "keys and commands"), ("/model", "pick the model"), ("/mode", "ask · auto · plan"), ("/undo", "put the last file edit back"),
            ("/resume", "open a saved session"), ("/clear", "new session"), ("/cost", "tokens used and left"),
            ("/compact", "summarise to free context"), ("/todo", "the todo list"), ("/keys", "your keys (masked)"),
            ("/settings", "defaults and limits"), ("/mouse", "wheel scrolling on/off"), ("/exit", "quit")]
HELP = """Keys
  Enter send · Alt-Enter / Ctrl-J new line · Up/Down history · Esc stop the answer or step
  Shift-Tab ask → auto → plan · Ctrl-O open/close steps · PgUp/PgDn or the wheel scroll · Ctrl-L redraw · Ctrl-D quit
Modes
  ask: file edits, commands and spending steps wait for y / n / a (always this tool)
  auto: every step runs without asking · plan: read-only, the answer is a plan
Commands
""" + "\n".join("  %-10s %s" % c for c in COMMANDS) + """
@path adds a file to your message (fuzzy search as you type). /undo puts back the last file edit (our own copies, not git)."""


def S(text, code=""):
    return (text, 0, code or None)


def row_of(spans, width, fill_bg=None):
    """One row: spans cut to width, optionally padded with a background to the full width."""
    out, used = [], 0
    for t, m, f in spans:
        w = dw(t)
        if used + w > width:
            room = width - used
            if room <= 0:
                break
            cut, cw = "", 0
            for ch in t:
                c = mdterm._cw(ch)
                if cw + c > max(0, room - 1):
                    break
                cut += ch
                cw += c
            out.append((cut + "…", m, f))
            used += cw + 1
            break
        out.append((t, m, f))
        used += w
    if fill_bg:
        out = [(t, m, (f + ";" + fill_bg) if f else fill_bg) for t, m, f in out] + [(" " * max(0, width - used), 0, fill_bg)]
    return render_row(out, True) if not fill_bg else _raw_row(out)


def _raw_row(spans):
    o, cur = [], None
    for t, m, f in spans:
        code = mdterm.sgr(m, f)
        if code != cur:
            o.append("\033[0m" + ("\033[%sm" % code if code else ""))
            cur = code
        o.append(t)
    o.append("\033[0m")
    return "".join(o)


_SEQ_RX = _Rx(r"(\x1b\[[0-9;?]*[A-Za-z])")
_CTL_RX = _Rx(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b.?|[\x00-\x08\x0b-\x1f\x7f]")


def _csi_split(row):
    """A drawn row as [text, seq, text, seq, ...] without the re module (the first frame draws before re loads).
    Same split as _SEQ_RX: ESC [ params final-letter."""
    out, i, n, start = [], 0, len(row), 0
    while True:
        j = row.find("\x1b[", i)
        if j < 0:
            break
        k = j + 2
        while k < n and ("0" <= row[k] <= "9" or row[k] in ";?"):
            k += 1
        if k < n and ("A" <= row[k] <= "Z" or "a" <= row[k] <= "z"):
            out += [row[start:j], row[j:k + 1]]
            start = i = k + 1
        else:
            i = j + 1
    out.append(row[start:])
    return out


def clip(row, width):
    """A drawn row (with SGR codes) cut to width cells: nothing ever reaches past the right edge."""
    parts = _csi_split(row) if "\x1b" in row else [row]
    if dw("".join(parts[0::2])) <= width:
        return row
    out, used = [], 0
    for x, part in enumerate(parts):
        if x % 2:
            out.append(part)
            continue
        for ch in part:
            c = mdterm._cw(ch)
            if used + c > width:
                return "".join(out) + "\033[0m"
            out.append(ch)
            used += c
    return "".join(out)


def clean(s):
    """Text from tools, the model or a paste, safe to draw: tabs to spaces, no escape sequences or control characters."""
    s = str(s or "")
    if "\t" in s:
        s = s.expandtabs(4)
    if "\r" in s:
        s = s.replace("\r\n", "\n").replace("\r", "\n")
    if "\x1b" not in s and all(line.isprintable() for line in s.split("\n")):
        return s                        # the usual case, without loading re
    return _CTL_RX.sub("", s) if _CTL_RX.search(s) else s


def short_path(p):
    h = os.path.expanduser("~")
    return "~" + p[len(h):] if p == h or p.startswith(h + os.sep) else p


def fit_path(p, room):
    """~/a/b/c/project -> ~/…/c/project -> …/project, to fit room cells."""
    if dw(p) <= room:
        return p
    parts = p.split(os.sep)
    for k in range(1, len(parts) - 1):
        q = os.sep.join(parts[:1] + ["…"] + parts[k + 1:])
        if dw(q) <= room:
            return q
    return parts[-1] if dw(parts[-1]) <= room else parts[-1][:max(1, room - 1)] + "…"


def git_branch(cwd):
    d = cwd
    for _ in range(30):
        g = os.path.join(d, ".git")
        if os.path.isdir(g) or os.path.isfile(g):
            try:
                if os.path.isfile(g):
                    with open(g) as f:
                        gd = f.read().split("gitdir:", 1)[1].strip()
                    g = gd if os.path.isabs(gd) else os.path.join(d, gd)
                with open(os.path.join(g, "HEAD")) as f:
                    h = f.read().strip()
                return h[16:] if h.startswith("ref: refs/heads/") else h[:7]
            except (OSError, IndexError):
                return None
        nd = os.path.dirname(d)
        if nd == d:
            return None
        d = nd
    return None


def fmt_tok(n):
    n = int(n or 0)
    if n >= 1000000:
        return ("%.1fM" % (n / 1e6)).replace(".0M", "M")
    if n >= 1000:
        return ("%.1fk" % (n / 1e3)).replace(".0k", "k")
    return str(n)


def fmt_secs(s):
    s = int(s)
    return "%ds" % s if s < 60 else "%dm %02ds" % (s // 60, s % 60)


# ---------------------------------------------------------------- terminal
SGR_RX = _Rx(r"\x1b\[([0-9;]*)m")


def _strip_colour(m):
    """NO_COLOR: keep bold, dim, italic, underline, reverse and strike; drop colours."""
    p, out, i = m.group(1).split(";"), [], 0
    while i < len(p):
        x = p[i]
        if x in ("38", "48"):
            i += 5 if i + 1 < len(p) and p[i + 1] == "2" else 3
            continue
        if x in ("", "0", "1", "2", "3", "4", "7", "9", "22", "23", "24", "27", "29"):
            out.append(x)
        i += 1
    return "\x1b[%sm" % ";".join(out) if out else ""


class Term:
    """The screen: raw mode, the alternate screen, no line wrap at the right edge (DECAWM off: a row that is too wide is cut by
    the terminal itself, never wrapped onto the next one), bracketed paste, the wheel. draw() writes only rows that changed,
    inside one synchronized update (DEC 2026) so terminals that know it never show half a frame."""

    def __init__(self, fd_in=0, fd_out=1, mouse=True):
        self.fi, self.fo, self.mouse = fd_in, fd_out, mouse
        self.saved = None
        self.prev = []
        self.clear = False
        self.cols, self.rows = 80, 24
        self.nocolor = bool(os.environ.get("NO_COLOR"))

    def size(self):
        try:
            sz = os.get_terminal_size(self.fo)
            self.cols, self.rows = max(20, sz.columns), max(6, sz.lines)
        except OSError:
            pass
        return self.cols, self.rows

    def open(self):
        import termios
        self.saved = termios.tcgetattr(self.fi)
        a = termios.tcgetattr(self.fi)
        a[0] &= ~(termios.BRKINT | termios.ICRNL | termios.INPCK | termios.ISTRIP | termios.IXON)
        a[2] |= termios.CS8
        a[3] &= ~(termios.ECHO | termios.ICANON | termios.IEXTEN | termios.ISIG)
        a[6][termios.VMIN], a[6][termios.VTIME] = 1, 0
        termios.tcsetattr(self.fi, termios.TCSANOW, a)
        self.write("\033[?1049h\033[?2004h\033[?25l\033[?7l\033[H\033[2J" + ("\033[?1000h\033[?1006h" if self.mouse else ""))
        self.prev = []
        self.size()

    def ask_background(self):
        """OSC 11: the terminal answers with its background colour (read by Keys as an "osc" event); silence is fine."""
        if not os.environ.get("LP_THEME"):
            self.write("\033]11;?\033\\")

    def set_mouse(self, on):
        self.mouse = on
        self.write("\033[?1000h\033[?1006h" if on else "\033[?1000l\033[?1006l")

    def close(self):
        if self.saved is None:
            return
        import termios
        self.write("\033[?2026l\033[?1000l\033[?1006l\033[?2004l\033[0m\033[?7h\033[?25h\033[?1049l")
        try:
            termios.tcsetattr(self.fi, termios.TCSADRAIN, self.saved)
        except Exception:
            pass
        self.saved = None

    def write(self, s):
        b = s.encode("utf-8", "replace")
        while b:
            try:
                n = os.write(self.fo, b)
            except BlockingIOError:
                time.sleep(0.002)
                continue
            except InterruptedError:
                continue
            b = b[n:]

    def draw(self, rows, cursor=None):
        """rows: exactly self.rows strings. Writes only rows that changed, in one write."""
        out = []
        if self.clear:
            out.append("\033[0m\033[H\033[2J")
            self.clear = False
            self.prev = []
        if len(self.prev) != len(rows):
            self.prev = [None] * len(rows)
        for i, r in enumerate(rows):
            if self.prev[i] != r:
                self.prev[i] = r
                if self.nocolor and "\x1b" in r:
                    r = SGR_RX.sub(_strip_colour, r)
                out.append("\033[%d;1H\033[0m\033[2K%s" % (i + 1, r))
        if not out and cursor == getattr(self, "_cur", None):
            return
        self._cur = cursor
        if cursor:
            out.append("\033[0m\033[%d;%dH\033[?25h" % cursor)
        self.write("\033[?2026h\033[?25l" + "".join(out) + "\033[?2026l")

    def invalidate(self):
        """Draw everything again on the next frame (clearing the screen in the same write: no flash)."""
        self.prev = []
        self.clear = True


# ---------------------------------------------------------------- keys
class Keys:
    """Bytes from the terminal -> key events: ("char", c) ("paste", text) or names: enter, newline, backspace, up, ..."""
    CSI = {"A": "up", "B": "down", "C": "right", "D": "left", "H": "home", "F": "end", "Z": "shift-tab",
           "1~": "home", "7~": "home", "4~": "end", "8~": "end", "3~": "delete", "5~": "pgup", "6~": "pgdn", "2~": "insert",
           "13;2u": "newline", "13;3u": "newline", "13;5u": "newline", "1;5A": "ctrl-up", "1;5B": "ctrl-down",
           "1;3D": "alt-left", "1;3C": "alt-right", "1;5D": "alt-left", "1;5C": "alt-right", "1;2A": "shift-up", "1;2B": "shift-down"}
    CTRL = {"\r": "enter", "\n": "newline", "\x7f": "backspace", "\x08": "backspace", "\t": "tab", "\x01": "home", "\x05": "end",
            "\x03": "ctrl-c", "\x04": "ctrl-d", "\x0b": "kill-end", "\x15": "kill-start", "\x17": "kill-word", "\x0c": "redraw",
            "\x0f": "toggle", "\x02": "left", "\x06": "right", "\x10": "up", "\x0e": "down", "\x1a": "suspend", "\x00": None}

    def __init__(self):
        import codecs
        self.dec = codecs.getincrementaldecoder("utf-8")("replace")
        self.buf = ""
        self.paste = None

    def feed(self, data, final=False):
        self.buf += self.dec.decode(data)
        ev = []
        b = self.buf
        i = 0
        while i < len(b):
            if self.paste is not None:
                j = b.find("\x1b[201~", i)
                if j < 0:                       # keep a tail that may be the start of the end marker (split across reads)
                    k = b.rfind("\x1b", max(i, len(b) - 5))
                    cut = k if k >= 0 and "\x1b[201~".startswith(b[k:]) else len(b)
                    self.paste += b[i:cut]
                    i = cut
                    break
                self.paste += b[i:j]
                ev.append(("paste", self.paste.replace("\r\n", "\n").replace("\r", "\n")))
                self.paste = None
                i = j + 6
                continue
            c = b[i]
            if c == "\x1b":
                if i + 1 >= len(b):
                    if final:
                        ev.append("esc")
                        i += 1
                    break
                n = b[i + 1]
                if n == "[":
                    j = i + 2
                    while j < len(b) and not ("@" <= b[j] <= "~"):
                        j += 1
                    if j >= len(b):
                        if final:
                            ev.append("esc")
                            i += 1
                            continue
                        break
                    body = b[i + 2:j + 1]
                    i = j + 1
                    if body == "200~":
                        self.paste = ""
                        continue
                    if body.startswith("<") and body[-1] in "Mm":
                        try:
                            btn = int(body[1:].split(";")[0])
                        except ValueError:
                            continue
                        if body[-1] == "M" and btn in (64, 65):
                            ev.append("wheel-up" if btn == 64 else "wheel-down")
                        continue
                    key = self.CSI.get(body) or self.CSI.get(body[-1] if body[:-1] in ("", "1") else body)
                    if key:
                        ev.append(key)
                    continue
                if n == "]":                    # OSC (the terminal's answer to our background colour question)
                    j = i + 2
                    while j < len(b) and b[j] != "\x07" and not (b[j] == "\x1b" and j + 1 < len(b) and b[j + 1] == "\\"):
                        j += 1
                    if j >= len(b) or (b[j] == "\x1b" and j + 1 >= len(b)):
                        if final or len(b) - i > 256:
                            ev.append("esc")
                            i += 1
                            continue
                        break
                    ev.append(("osc", b[i + 2:j]))
                    i = j + (1 if b[j] == "\x07" else 2)
                    continue
                if n == "O":
                    if i + 2 >= len(b):
                        if final:
                            ev.append("esc")
                            i += 1
                            continue
                        break
                    ev.append({"A": "up", "B": "down", "C": "right", "D": "left", "H": "home", "F": "end"}.get(b[i + 2], None) or "esc")
                    i += 3
                    continue
                if n == "\x1b":
                    ev.append("esc")
                    i += 1
                    continue
                if n in "\r\n":
                    ev.append("newline")
                elif n == "\x7f":
                    ev.append("kill-word")
                elif n in "bB":
                    ev.append("alt-left")
                elif n in "fF":
                    ev.append("alt-right")
                else:
                    ev.append("esc")
                    i += 1
                    continue
                i += 2
                continue
            if c in self.CTRL:
                k = self.CTRL[c]
                if k:
                    ev.append(k)
                i += 1
                continue
            j = i
            while j < len(b) and b[j] not in self.CTRL and b[j] != "\x1b" and ord(b[j]) >= 32:
                j += 1
            if j == i:
                i += 1
                continue
            ev.append(("text", b[i:j]))
            i = j
        self.buf = b[i:]
        return ev


# ---------------------------------------------------------------- input editor
class Editor:
    def __init__(self):
        self.text, self.pos = "", 0
        self.history, self.hi, self.draft = [], None, ""

    def insert(self, s):
        self.text = self.text[:self.pos] + s + self.text[self.pos:]
        self.pos += len(s)
        self.hi = None

    def set(self, s):
        self.text, self.pos, self.hi = s, len(s), None

    def key(self, k):
        t, p = self.text, self.pos
        if k == "backspace" and p:
            self.text, self.pos = t[:p - 1] + t[p:], p - 1
        elif k == "delete":
            self.text = t[:p] + t[p + 1:]
        elif k == "left":
            self.pos = max(0, p - 1)
        elif k == "right":
            self.pos = min(len(t), p + 1)
        elif k == "home":
            self.pos = t.rfind("\n", 0, p) + 1
        elif k == "end":
            e = t.find("\n", p)
            self.pos = len(t) if e < 0 else e
        elif k == "kill-end":
            e = t.find("\n", p)
            e = len(t) if e < 0 else (e if e > p else e + 1)
            self.text = t[:p] + t[e:]
        elif k == "kill-start":
            s = t.rfind("\n", 0, p) + 1
            s = s if s < p else max(0, s - 1)
            self.text, self.pos = t[:s] + t[p:], s
        elif k == "kill-word":
            s = p
            while s and t[s - 1] == " ":
                s -= 1
            while s and t[s - 1] not in " \n":
                s -= 1
            self.text, self.pos = t[:s] + t[p:], s
        elif k == "alt-left":
            s = p
            while s and not t[s - 1].isalnum():
                s -= 1
            while s and t[s - 1].isalnum():
                s -= 1
            self.pos = s
        elif k == "alt-right":
            s = p
            while s < len(t) and not t[s].isalnum():
                s += 1
            while s < len(t) and t[s].isalnum():
                s += 1
            self.pos = s
        elif k in ("up", "down"):
            return self.move_line(-1 if k == "up" else 1)
        return True

    def move_line(self, d):
        t, p = self.text, self.pos
        ls = t.rfind("\n", 0, p) + 1
        col = p - ls
        if d < 0:
            if ls == 0:
                return self.hist(-1)
            ps = t.rfind("\n", 0, ls - 1) + 1
            self.pos = min(ps + col, ls - 1)
        else:
            e = t.find("\n", p)
            if e < 0:
                return self.hist(1)
            ne = t.find("\n", e + 1)
            ne = len(t) if ne < 0 else ne
            self.pos = min(e + 1 + col, ne)
        return True

    def hist(self, d):
        if not self.history:
            return False
        if self.hi is None:
            if d > 0:
                return False
            self.draft, self.hi = self.text, len(self.history)
        self.hi += d
        if self.hi >= len(self.history):
            self.hi = None
            self.text = self.draft
        else:
            self.hi = max(0, self.hi)
            self.text = self.history[self.hi]
        self.pos = len(self.text)
        return True

    def lines(self, width):
        """[(text, start index)] soft-wrapped at width (characters), and the cursor (row, col)."""
        rows, cur = [], (0, 0)
        start = 0
        for ln in self.text.split("\n"):
            if not ln:
                rows.append(("", start))
            i = 0
            while i < len(ln):
                piece, w = "", 0
                j = i
                while j < len(ln):
                    cw = mdterm._cw(ln[j])
                    if w + cw > width:
                        break
                    w += cw
                    j += 1
                if j == i:
                    j = i + 1
                rows.append((ln[i:j], start + i))
                i = j
            start += len(ln) + 1
        for r, (txt, st) in enumerate(rows):
            if st <= self.pos <= st + len(txt):
                cur = (r, dw(self.text[st:self.pos]))
        if cur[1] >= width and rows:           # the cursor after a full row: it sits at the start of the next one
            cur = (cur[0] + 1, 0)
            if cur[0] >= len(rows):
                rows.append(("", self.pos))
        return rows, cur

    def add_paste(self, text):
        """A big paste goes in as one short chip ("[pasted #1 · 120 lines]"); expand() puts the full text back when it is sent."""
        text = clean(text)
        n = text.count("\n") + 1
        if n <= PASTE_LINES and len(text) <= PASTE_CHARS:
            return self.insert(text)
        self.pastes = getattr(self, "pastes", {})
        tok = "[pasted #%d · %s]" % (len(self.pastes) + 1, ("%d lines" % n) if n > 1 else ("%d characters" % len(text)))
        self.pastes[tok] = text
        self.insert(tok)

    def expand(self, text):
        for tok, full in getattr(self, "pastes", {}).items():
            if tok in text:
                text = text.replace(tok, full)
        return text


# ---------------------------------------------------------------- transcript blocks
# Every block starts with one blank row (the space between blocks) and draws its marker in column 2, its text from column 4:
#   ❯ your message (a tinted row)     ◆ an answer (markdown)     ◇ one round of steps (dim)     ▲ a question for you (amber)
class Block:
    kind = ""
    cache = True

    def __init__(self):
        self.ver = 0
        self._cache = None

    def rows(self, width, app):
        key = (width, self.ver, app.expand, THEME["gen"])
        if self.cache and self._cache and self._cache[0] == key:
            return self._cache[1]
        r = [clip(x, width) for x in self.render(width, app)]
        self._cache = (key, r)
        return r

    def touch(self):
        self.ver += 1


class HeaderBlock(Block):
    """The top of every session: the product, where it works, and three tips."""
    kind = "header"

    def render(self, width, app):
        try:
            from . import __version__ as v
        except ImportError:
            v = ""
        out = ["", row_of([S(" ◆ ", ACC), ("LogicPacks agent", B, None), ("  lp " + v if v and width >= 34 else "", D, None)], width)]
        where = short_path(app.cwd)
        br = ("  ⎇ " + app.branch) if app.branch else ""
        room = width - 3 - dw(br)
        if room < 12:
            br, room = "", width - 3
        out.append(row_of([S("   "), S(fit_path(where, room), GREY), S(br, GREY)], width))
        out.append("")
        tips = [("@", "add a file"), ("/", "commands"), ("⇧Tab", "ask · auto · plan")]
        line, used = [S("   ")], 3
        for k, (key, what) in enumerate(tips):
            w = dw(key) + 1 + dw(what) + (3 if used > 3 else 0)
            if used + w > width and used > 3:
                out.append(row_of(line, width))
                line, used = [S("   ")], 3
                w -= 3
            if used > 3:
                line.append(S("   "))
            line += [(key, B, None), (" " + what, D, None)]
            used += w
        out.append(row_of(line, width))
        return out


class UserBlock(Block):
    kind = "user"

    def __init__(self, text, queued=False):
        super().__init__()
        self.text, self.queued = clean(text), queued

    def render(self, width, app):
        out = [""]
        lines = self.text.split("\n")
        while lines and not lines[-1].strip():
            lines.pop()
        for n, ln in enumerate(lines[:30]):
            for k, r in enumerate(wrap([S(ln)], width - 4)):
                head = [(" ❯ " if n == 0 and k == 0 else "   ", B, ACC)]
                out.append(row_of(head + r, width, USER_BG))
        if len(lines) > 30:
            out.append(row_of([S("   … %d more lines" % (len(lines) - 30), GREY)], width, USER_BG))
        return out


class AnswerBlock(Block):
    """An answer: an accent bullet on its first row, markdown (lp.mdterm) with a hanging indent. While it streams, finished
    lines are drawn once and kept (formatted and cut to width); only the line still arriving is drawn again each frame."""
    kind = "answer"

    def __init__(self, text="", done=False):
        super().__init__()
        self.text, self.done = text, done
        self._key = None

    def add(self, t):
        self.text += t
        self.touch()

    @staticmethod
    def _fmt(rows, lead, width):
        out = []
        mark = "\033[%sm ◆\033[0m " % ACC
        for r in rows:
            if lead and r == "":
                continue
            out.append(clip((mark if lead else "   ") + r, width) if r else "")
            lead = False
        return out, lead

    def rows(self, width, app):
        key = (width, THEME["gen"])
        w = width - 3
        if self.done:
            if self._cache and self._cache[0] == (key, self.ver):
                return self._cache[1]
            md, body = mdterm.Markdown(True), []
            for ln in self.text.split("\n"):
                body += md.line(clean(ln), w)
            body += md.end(w)
            out, _ = self._fmt(body, True, width)
            while out and out[-1] == "":
                out.pop()
            r = [""] + out if out else []
            self._cache, self._key = ((key, self.ver), r), None
            return r
        if self._key != key:                   # (re)start the incremental markdown at this width
            self._key, self._md, self._out, self._used, self._lead = key, mdterm.Markdown(True), [], 0, True
        nl = self.text.rfind("\n")
        if nl >= self._used:
            for ln in self.text[self._used:nl].split("\n"):
                rows, self._lead = self._fmt(self._md.line(clean(ln), w), self._lead, width)
                self._out += rows
            self._used = nl + 1
        live, _ = self._fmt(self._md.live(clean(self.text[self._used:]), w), self._lead, width)
        r = self._out + live
        if r and r[-1] == "":
            while r and r[-1] == "":
                r.pop()
        return [""] + r if r else []


VERB = {"read_file": ("Read", "file", "files"), "bash": ("Ran", "shell command", "shell commands"), "lp": ("Ran", "lp command", "lp commands"),
        "edit_file": ("Edited", "file", "files"), "write_file": ("Wrote", "file", "files"), "glob": ("Searched", "pattern", "patterns"),
        "grep": ("Searched", "pattern", "patterns"), "list_dir": ("Listed", "folder", "folders"), "web_fetch": ("Fetched", "page", "pages"),
        "open_url": ("Opened", "link", "links"), "todo_write": ("Updated", "todo list", "todo list")}


class Step:
    def __init__(self, sid, name, args, preview, dangerous):
        self.id, self.name, self.args, self.preview, self.dangerous = sid, name, args, clean(preview) or name, dangerous
        self.status, self.result, self.t0, self.t1 = "running", "", time.time(), None
        self.diff = None


class StepsBlock(Block):
    """All tool calls of one model round, drawn as ONE dim line unless opened (Ctrl-O)."""
    kind = "steps"

    def __init__(self):
        super().__init__()
        self.steps = []

    def summary(self):
        groups, order = {}, []
        for st in self.steps:
            if st.status in ("denied", "plan"):     # never ran: counted after the summary ("1 denied"), not as done
                continue
            v = VERB.get(st.name, ("Used", st.name, st.name))
            key = v[0] + " " + v[2]
            if key not in groups:
                groups[key] = [v, 0, 0, 0, []]
                order.append(key)
            g = groups[key]
            g[1] += 1
            if st.diff:
                g[2] += st.diff[0]
                g[3] += st.diff[1]
            if st.name in ("read_file", "edit_file", "write_file"):
                g[4].append(os.path.basename(str(st.args.get("path", ""))))
        parts = []
        for k in order:
            (verb, one, many), n, a, d, names = groups[k]
            if verb == "Updated":
                parts.append("updated the todo list")
                continue
            what = "%d %s" % (n, one if n == 1 else many)
            if names and n <= 2 and all(names):
                what = ", ".join(dict.fromkeys(names))
            extra = (" (+%d −%d)" % (a, d)) if (a or d) else ""
            parts.append("%s %s%s" % (verb.lower(), clean(what), extra))
        txt = " · ".join(parts)
        return txt[:1].upper() + txt[1:]

    def render(self, width, app):
        running = [s for s in self.steps if s.status == "running"]
        bad = [s for s in self.steps if s.status in ("denied", "error", "stopped", "plan")]
        t0 = min(s.t0 for s in self.steps) if self.steps else time.time()
        t1 = max((s.t1 or time.time()) for s in self.steps) if self.steps else time.time()
        waiting = app.pending and any(app.pending["step"] is st for st in running)
        icon = ("◇", AMBER) if waiting else (SPIN[int(time.time() * 10) % len(SPIN)], ACC) if running else ("◇", GREY)
        line = [S(" " + icon[0] + " ", icon[1]), (self.summary(), D, None)]
        if running and running[-1].name in ("bash", "lp"):
            line.append((" · " + running[-1].preview.splitlines()[0][:80], D, None))
        if bad:
            names = {"denied": "denied", "error": "failed", "stopped": "stopped", "plan": "skipped (plan mode)"}
            for k in ("denied", "error", "stopped", "plan"):
                n = sum(1 for s in bad if s.status == k)
                if n:
                    sep = " · " if len(line) > 2 or line[1][0] else ""
                    line.append(S(sep + "%d %s" % (n, names[k]), RED if k in ("error", "stopped") else AMBER))
        if waiting:
            line.append(S(" · waiting for you", AMBER))
        elif running and t1 - t0 >= 1:
            line.append((" · " + fmt_secs(t1 - t0), D, None))
        elif not running and t1 - t0 >= 0.1:
            line.append((" · " + (fmt_secs(t1 - t0) if t1 - t0 >= 10 else "%.1fs" % (t1 - t0)), D, None))
        line.append((" ▾" if app.expand else " ▸", D, None))
        # the arrow stays visible: the summary is what gets cut when the row is too narrow
        tail = sum(dw(t) for t, _, _ in line[2:])
        if 3 + dw(line[1][0]) + tail > width and width - 3 - tail >= 8:
            room = width - 3 - tail
            line[1] = (line[1][0][:max(1, room - 1)] + "…", D, None)
        out = ["", row_of(line, width)]
        if app.expand:
            for st in self.steps:
                mark = {"ok": ("✓", GREEN), "running": ("•", ACC), "denied": ("✕", AMBER), "error": ("✕", RED),
                        "stopped": ("■", RED), "plan": ("○", AMBER)}.get(st.status, ("•", GREY))
                out.append(row_of([S("   " + mark[0] + " ", mark[1]), S(st.preview.splitlines()[0])], width))
                if st.name in ("edit_file", "write_file") and st.diff:
                    out += [r for r in st.diff[2][:60]]
                elif st.result and st.name not in ("read_file",):
                    lines = clean(st.result).rstrip().splitlines()
                    for ln in lines[:12]:
                        out.append(row_of([S("     "), (ln, D, None)], width))
                    if len(lines) > 12:
                        out.append(row_of([("     … %d more lines" % (len(lines) - 12), D, None)], width))
        return out


class NoteBlock(Block):
    kind = "note"

    def __init__(self, text, color=None, md=False):
        super().__init__()
        self.text, self.color, self.md = clean(text), color, md

    def render(self, width, app):
        out = [""]
        if self.md:
            for r in mdterm.render(self.text, width - 3, True).split("\n"):
                out.append("   " + r)
            return out
        mark = " ✕ " if self.color == RED else "   "
        for ln in self.text.split("\n"):
            for r in wrap([S(ln, self.color or GREY)], width - 3):
                out.append(render_row([S(mark, self.color)] + r))
                mark = "   "
        return out


class ApprovalBlock(Block):
    """Drawn every frame (not cached): it fits itself to the room the transcript has, so its keys are always on the screen."""
    kind = "approval"
    cache = False

    def __init__(self, step, diff_rows):
        super().__init__()
        self.step, self.diff_rows = step, diff_rows

    def render(self, width, app):
        st = self.step
        room = max(3, app.view_h - 5)           # blank + title + what + keys, and one row of the steps line above
        bar = S(" ▌ ", AMBER)
        out = ["", row_of([bar, ("Allow this step?", B, None), ("  " + {"bash": "shell command", "lp": "lp command",
               "edit_file": "edit a file", "write_file": "write a file", "web_fetch": "fetch a page", "open_url": "open a link"}.get(st.name, st.name), D, None)], width)]
        if self.diff_rows:
            out.append(row_of([bar, S(st.preview.splitlines()[0])], width))
            body = self.diff_rows
            if len(body) > room:
                body = body[:room - 1] + [row_of([("     … %d more lines" % (len(body) - room + 1), D, None)], width)]
            out += body
        else:
            rows = []
            for ln in st.preview.split("\n")[:40]:
                for r in wrap([S(ln, AMBER if st.name in ("bash", "lp") else "")], width - 5):
                    rows.append(render_row([bar, S("│ ", GREY)] + r))
            if len(rows) > room:
                rows = rows[:room - 1] + [row_of([bar, ("… %d more lines" % (len(rows) - room + 1), D, None)], width)]
            out += rows
        out.append(row_of([bar, ("y", B, ACC), (" allow   ", 0, None), ("n", B, ACC), (" deny   ", 0, None), ("a", B, ACC),
                           (" always for %s   " % ("lp" if st.name == "lp" else st.name), 0, None), ("esc", B, ACC), (" stop", 0, None)], width))
        return out


def diff_rows(name, args, cwd, width):
    """Coloured diff rows for an edit or a write, against the file as it is now. Returns (added, removed, rows)."""
    import difflib
    p = os.path.expanduser(str(args.get("path") or ""))
    p = p if os.path.isabs(p) else os.path.normpath(os.path.join(cwd, p))
    try:
        with open(p, encoding="utf-8", errors="replace", newline="") as f:
            old = f.read(2 * 1024 * 1024)
        existed = True
    except OSError:
        old, existed = "", False
    if name == "edit_file":
        o, n = args.get("old_string") or "", args.get("new_string") or ""
        if o and o in old:
            new = old.replace(o, n) if args.get("replace_all") else old.replace(o, n, 1)
        else:
            old, new = o, n
    else:
        new = args.get("content") or ""
    a, b = old.splitlines(), new.splitlines()
    rows, add, rem = [], 0, 0
    nw = max(3, len(str(max(len(a), len(b), 1))))
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    for g in sm.get_grouped_opcodes(2):
        if rows:
            rows.append(row_of([("     " + " " * nw + " ⋯", D, None)], width))
        for tag, i1, i2, j1, j2 in g:
            if tag == "equal":
                for k in range(i2 - i1):
                    rows.append(row_of([("     %*d   " % (nw, i1 + k + 1), D, None), (a[i1 + k].expandtabs(4), D, None)], width))
                continue
            for k in range(i1, i2):
                rem += 1
                rows.append(row_of([("     %*d " % (nw, k + 1), D, None), S("−  " + a[k].expandtabs(4), DEL)], width, None))
            for k in range(j1, j2):
                add += 1
                rows.append(row_of([("     %*d " % (nw, k + 1), D, None), S("+  " + b[k].expandtabs(4), ADD)], width, None))
    if not existed and name == "write_file":
        rows.insert(0, row_of([("     new file", D, None)], width))
    return add, rem, rows


# ---------------------------------------------------------------- file finder (@)
class Files:
    def __init__(self, cwd, on_ready=None):
        self.cwd, self.files, self.ready = cwd, [], False
        self.started = False
        self.on_ready = on_ready

    def start(self):
        if self.started:
            return
        self.started = True
        threading.Thread(target=self._load, daemon=True).start()

    def _load(self):
        out = []
        try:
            import subprocess
            r = subprocess.run(["git", "ls-files", "-co", "--exclude-standard"], cwd=self.cwd, capture_output=True, timeout=10)
            if r.returncode == 0:
                out = r.stdout.decode("utf-8", "replace").splitlines()[:50000]
        except Exception:
            out = []
        if not out:
            skip = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", ".next", ".mypy_cache", ".pytest_cache"}
            for d, dirs, fs in os.walk(self.cwd):
                dirs[:] = [x for x in dirs if x not in skip and not x.startswith(".")]
                for f in fs:
                    out.append(os.path.relpath(os.path.join(d, f), self.cwd))
                if len(out) > 50000:
                    break
        self.files, self.ready = out, True
        if self.on_ready:
            self.on_ready()

    def find(self, q, n=8):
        q = q.lower()
        if not q:
            return sorted(self.files, key=lambda f: (f.count("/"), len(f)))[:n]
        scored = []
        for f in self.files:
            fl = f.lower()
            i, score, last, ok = 0, 0, -2, True
            for ch in q:
                j = fl.find(ch, i)
                if j < 0:
                    ok = False
                    break
                score += 3 if j == last + 1 else 0
                score += 2 if j == 0 or fl[j - 1] in "/._-" else 0
                last, i = j, j + 1
            if not ok:
                continue
            base = fl.rsplit("/", 1)[-1]
            if q in base:
                score += 10 + (5 if base.startswith(q) else 0)
            scored.append((-score, len(f), f))
        scored.sort()
        return [f for _, _, f in scored[:n]]


# ---------------------------------------------------------------- the app
class App:
    def __init__(self, opts, term=None):
        self.o = opts
        self.cwd = os.path.abspath(opts.get("cwd") or os.getcwd())
        self.term = term or Term(mouse=opts.get("mouse", True))
        self.ed = Editor()
        self.blocks = [HeaderBlock()]
        self.expand = False
        self.mode = opts.get("mode") or "ask"
        self.scroll = 0                 # rows above the bottom (0: follow)
        self.last_total = 0
        self.busy = False
        self.turn_t0 = None
        self.queue = []                 # messages typed while it works
        self.events = []
        self.lock = __import__("_thread").allocate_lock()   # threading itself loads after the first frame
        self.agent = None
        self.ready = False
        self.load_error = None
        self.model_label = opts.get("model") or "…"
        self.branch = git_branch(self.cwd)
        self.files = Files(self.cwd, on_ready=lambda: self.post("files_ready"))
        self.popup = None               # {"kind": "slash"|"files"|"pick", "items": [(label, detail, value)], "sel": 0, ...}
        self.screen = None              # a full-height screen (/model, /keys, /settings: lp/tui_screens.py)
        self.pending = None             # approval waiting: {"step", "event", "answer"}
        self.quit = False
        self.ctrl_c_at = 0
        self.esc_at = 0
        self.cur_steps = None
        self.cur_answer = None
        self.dirty = True
        self.last_frame = 0
        self.wake_r, self.wake_w = os.pipe()
        self.always = set()
        self.session = None
        self.hist_file = None
        self.bench = opts.get("bench")
        self.view_h = 10
        self.worker = None
        self.spin_at = 0
        self.flash = None               # (text, time): a short hint in the status line

    # -- thread-safe event post (from the worker / loader)
    def post(self, *ev):
        with self.lock:
            self.events.append(ev)
        try:
            os.write(self.wake_w, b"x")
        except OSError:
            pass

    # -- the agent sink (called in the worker thread)
    def text(self, t):
        self.post("text", t)

    def step(self, sid, name, args, preview, dangerous):
        diff = None
        if name in ("edit_file", "write_file"):     # here, in the worker, before the step runs: the file as it was (auto mode writes next)
            try:
                diff = diff_rows(name, args, self.agent.tools.cwd if self.agent else self.cwd, self.term.cols - 1)
            except Exception:
                diff = None
        self.post("step", sid, name, args, preview, dangerous, diff)

    def step_end(self, sid, status, result=""):
        self.post("step_end", sid, status, result)

    def usage(self, t_in, t_out):
        self.post("usage", t_in, t_out)

    def retract(self):
        self.post("retract")

    # -- UI side of agent.UI (worker thread)
    @property
    def interactive(self):
        return True

    @property
    def auto(self):
        return self.mode == "auto"

    def approve(self, name, args, preview):
        key = name
        if self.mode == "auto" or key in self.always:
            return True
        ev = threading.Event()
        box = {"answer": None}
        self.post("approve", name, args, preview, ev, box)
        while not ev.wait(0.2):
            if self.agent and self.agent.stop_flag:
                return False
        return bool(box["answer"])

    def todos(self, todos):
        pass

    # -- startup (background): the agent core and the account
    def load(self):
        try:
            from . import agent as A
            self.A = A
            s = self.o.get("session")
            gw = A.Gateway()
            if not s.get("model"):
                try:
                    from .tui_screens import chosen_model
                    s["model"] = chosen_model(self.cwd) or ""      # lp models use / lp settings / the web, for this folder or you
                except Exception:
                    pass
            if not s.get("model"):
                try:
                    m = gw.default_model()        # Smarter, else Default (usable_models); another model only when someone picks it
                    rows = gw.load_models()
                    pref = {str(x).lower() for x in A.PREFERRED} | {"smarter", "default"}
                    ok = any(r.get("id") == m and (str(m).lower() in pref or str(r.get("label") or "").lower() in pref)
                             for r in rows) or str(m).lower() in pref
                    s["model"] = m if ok else A.DEFAULT_MODEL
                except (A.Allowance, A.LpError, OSError, ValueError):
                    s["model"] = A.DEFAULT_MODEL
                s["model_auto"] = True              # picked here: a refusal moves it to the next usable model (Agent.fallback)
            try:
                from . import aiapi
                aiapi._gw = gw                      # one connection for the agent and the model list
            except Exception:
                pass
            ag = A.Agent(gw, s, self, stream=True, quiet=True, sink=self)
            ag.mode = self.mode
            self.post("ready", ag)
            if not self.o.get("mode"):              # no --plan/--auto: the approval setting (lp settings, the web's Settings)
                try:
                    from .tui_screens import start_mode
                    m = start_mode(self.cwd)
                    if m and m != "ask":
                        self.post("call", lambda: self.mode == "ask" and self.set_mode(m))
                except Exception:
                    pass
            try:
                gw.check()
            except Exception:
                pass
            self.post("refresh")
        except Exception as e:     # noqa: BLE001  (shown in the transcript, never a traceback on the screen)
            self.post("load_error", e)

    # -- worker
    def run_turn(self, text):
        A = self.A
        try:
            self.agent.turn(text)
        except KeyboardInterrupt:
            self.agent._repair()
            A.save_session(self.agent.s)
            self.post("note", "stopped", AMBER)
        except A.Allowance as e:
            self.post("note", str(e), AMBER)
        except A.LpError as e:
            self.post("note", str(e), RED)
        except Exception as e:     # noqa: BLE001
            self.post("note", "%s: %s" % (type(e).__name__, e), RED)
        finally:
            self.post("turn_done")

    def send(self, text):
        text = text.rstrip()
        if not text.strip():
            return
        if not self.ed.history or self.ed.history[-1] != text:
            self.ed.history.append(text)
            self._save_hist(text)
        if text.startswith("/") and "\n" not in text:
            return self.slash(text)
        if self.load_error is not None and not self.ready:
            self.add(NoteBlock("not connected: %s" % self.load_error, AMBER))
            self.ed.set(text)
            return
        if self.busy or not self.ready:
            self.queue.append(text)       # drawn above the input until the turn ends, then sent as one message
            return
        self.start_turn(text)

    def start_turn(self, text):
        self.add(UserBlock(text))
        self.busy, self.turn_t0 = True, time.time()
        self.cur_steps = self.cur_answer = None
        self.scroll = 0
        msg = self.attach_files(self.ed.expand(text))
        self.worker = threading.Thread(target=self.run_turn, args=(msg,), daemon=True)
        self.worker.start()

    def attach_files(self, text):
        """@path in a message: the file's text goes with it (up to 3 files, 60k characters each)."""
        import re
        out, n = [text], 0
        for m in re.finditer(r"(?:^|\s)@([^\s]+)", text):
            p = os.path.join(self.cwd, m.group(1))
            if n >= 3 or not os.path.isfile(p):
                continue
            try:
                with open(p, "rb") as f:
                    data = f.read(60001)
            except OSError:
                continue
            if b"\0" in data[:2048]:
                continue
            n += 1
            body = data[:60000].decode("utf-8", "replace")
            out.append("\n[file %s%s]\n%s" % (m.group(1), " (first 60k characters)" if len(data) > 60000 else "", body))
        return "\n".join(out)

    def add(self, b):
        self.blocks.append(b)
        self.dirty = True
        return b

    # -- events from threads
    def handle(self, ev):
        k = ev[0]
        if k == "ready":
            self.agent = ev[1]
            self.ready = True
            self.session = self.agent.s
            self.model_label = self.label_of(self.agent.model)
            if self.queue and not self.busy:
                self.flush_queue()
        elif k == "load_error":
            self.load_error = ev[1]
            self.add(NoteBlock(str(ev[1]), AMBER))
            if self.queue:                    # nothing can be sent: the queued text goes back into the input, not lost
                self.ed.set("\n\n".join(self.queue + ([self.ed.text] if self.ed.text else [])))
                self.queue = []
        elif k == "refresh":
            if self.agent:
                self.model_label = self.label_of(self.agent.model)
        elif k == "text":
            if self.cur_answer is None or self.cur_answer.done:
                self.cur_answer = self.add(AnswerBlock())
                self.cur_steps = None
            self.cur_answer.add(ev[1])
        elif k == "step":
            _, sid, name, args, preview, dangerous, diff = ev
            if self.cur_answer is not None:
                self.cur_answer.done = True
                self.cur_answer.touch()
                self.cur_answer = None
            if self.cur_steps is None:
                self.cur_steps = self.add(StepsBlock())
            st = Step(sid, name, args, preview, dangerous)
            st.diff = diff
            self.cur_steps.steps.append(st)
            self.cur_steps.touch()
        elif k == "step_end":
            _, sid, status, result = ev
            for b in reversed(self.blocks):
                if isinstance(b, StepsBlock):
                    for st in b.steps:
                        if st.id == sid and st.status == "running":
                            st.status, st.result, st.t1 = status, result or "", time.time()
                            b.touch()
                            break
                    break
        elif k == "approve":
            _, name, args, preview, evt, box = ev
            st = None
            if self.cur_steps:
                st = next((s for s in reversed(self.cur_steps.steps) if s.name == name and s.status == "running"), None)
            st = st or Step("?", name, args, preview, True)
            blk = self.add(ApprovalBlock(st, st.diff[2] if st.diff else None))
            self.pending = {"step": st, "event": evt, "box": box, "block": blk}
            self.scroll = 0
        elif k == "usage":
            pass
        elif k == "retract":            # the model's bare refusal is asked again: take its text off the screen
            if self.cur_answer is not None and self.cur_answer in self.blocks:
                self.blocks.remove(self.cur_answer)
            self.cur_answer = None
        elif k == "files_ready":        # the @ index is built: the open finder shows matches without waiting for a key
            if self.popup and self.popup.get("kind") == "files":
                self.update_popup()
        elif k == "call":                           # a function from a background thread, run here in the UI thread
            ev[1]()
        elif k == "picker":
            cur = self.agent.model if self.agent else None
            items = ev[1]
            sel = next((i for i, it in enumerate(items) if it[2] == cur), 0)
            self.popup = {"kind": "pick", "title": "Model (Enter picks it for this session)", "items": items or [("no models", "", None)],
                          "sel": sel, "on": lambda v: v and self.pick_model(v)}
        elif k == "note":
            self.add(NoteBlock(ev[1], ev[2] if len(ev) > 2 else GREY))
        elif k == "osc":
            if ev[1].startswith("11;"):
                light = osc_light(ev[1])
                if light is not None and light != THEME["light"]:
                    set_theme(light)
                    self.term.invalidate()
        elif k == "turn_done":
            if self.cur_answer is not None:
                self.cur_answer.done = True
                self.cur_answer.touch()
            for b in self.blocks[-6:]:           # a turn that ended with an error or a stop: no step keeps spinning
                if isinstance(b, StepsBlock) and any(st.status == "running" for st in b.steps):
                    for st in b.steps:
                        if st.status == "running":
                            st.status, st.t1 = "stopped", time.time()
                    b.touch()
            self.cur_answer = self.cur_steps = None
            self.busy = False
            self.turn_t0 = None
            self.worker = None
            if self.pending:
                self.resolve(False)
            if self.queue:
                self.flush_queue()
        self.dirty = True

    def flush_queue(self):
        text = "\n\n".join(self.queue)
        self.queue = []
        self.start_turn(text)

    def resolve(self, yes, always=False):
        p, self.pending = self.pending, None
        if not p:
            return
        if always:
            self.always.add(p["step"].name)
        p["box"]["answer"] = yes
        p["event"].set()
        if p["block"] in self.blocks:
            self.blocks.remove(p["block"])
        self.dirty = True

    def label_of(self, mid):
        try:
            from . import aiapi
            # only the rows already read: this runs on the UI thread, and aiapi.models() may go to the network when stale
            r = next((m for m in aiapi._models.get("rows") or [] if isinstance(m, dict) and m.get("id") == mid), None)
            if r and r.get("label"):
                return r["label"]
        except Exception:
            pass
        return {"mistral-5-nano": "Smarter", "gpt-oss-20b": "Default"}.get(mid, mid)

    # -- keys
    def on_key(self, k):
        self.dirty = True
        if isinstance(k, tuple) and k[0] == "osc":
            return self.handle(k)
        if self.pending:
            if k in (("text", "y"), ("text", "Y"), "enter"):
                return self.resolve(True)
            if k in (("text", "n"), ("text", "N")):
                return self.resolve(False)
            if k in (("text", "a"), ("text", "A")):
                return self.resolve(True, always=True)
            if k == "esc":
                self.resolve(False)
                return self.interrupt()
            if k == "ctrl-d":                 # deny, stop the turn and quit
                self.resolve(False)
                self.interrupt()
                self.quit = True
                return
            if k in ("ctrl-c", "pgup", "pgdn", "wheel-up", "wheel-down", "shift-up", "shift-down", "toggle", "redraw"):
                pass
            else:
                return
        if self.screen is not None and self.screen.key(k) is not False:
            return
        if k == "esc":
            if self.popup:
                self.popup = None
                return
            if self.busy:
                return self.interrupt()
            if time.time() - self.esc_at < 0.6 and self.ed.text:
                self.ed.set("")
            self.esc_at = time.time()
            return
        if k == "ctrl-c":                     # stops a turn (and denies a waiting step), else clears; twice in 2 s quits
            if time.time() - self.ctrl_c_at < 2:
                self.resolve(False)
                self.interrupt()
                self.quit = True
                return
            self.ctrl_c_at = time.time()
            if self.pending or self.busy:
                self.resolve(False)
                self.interrupt()
                self.flash = ("stopping · Ctrl-C again quits", time.time())
                return
            if self.ed.text:
                self.ed.set("")
                return
            self.flash = ("Ctrl-C again quits (Ctrl-D too)", time.time())
            return
        if k == "ctrl-d":
            if not self.ed.text:
                self.quit = True
            else:
                self.ed.key("delete")
            return
        if k == "shift-tab":
            order = ["ask", "auto", "plan"]
            self.set_mode(order[(order.index(self.mode) + 1) % 3])
            return
        if k == "toggle":
            self.expand = not self.expand
            return
        if k == "redraw":
            self.term.invalidate()
            return
        if k == "suspend":                    # Ctrl-Z: the shell gets the terminal back; `fg` comes back here
            import signal
            self.term.close()
            try:
                os.kill(0, signal.SIGTSTP)
            finally:
                self.term.open()
                self.term.invalidate()
            return
        if k in ("pgup", "wheel-up", "shift-up"):
            step = max(3, self.view_h - 2) if k == "pgup" else 3
            self.scroll = min(self.scroll + step, max(0, self.last_total - self.view_h))
            return
        if k in ("pgdn", "wheel-down", "shift-down"):
            step = max(3, self.view_h - 2) if k == "pgdn" else 3
            self.scroll = max(0, self.scroll - step)
            return
        if self.popup:
            pp = self.popup
            if k in ("up", "down"):
                n = len(pp["items"])
                if n:
                    pp["sel"] = (pp["sel"] + (1 if k == "down" else -1)) % n
                return
            if k in ("tab", "enter") and pp["items"]:
                return self.accept_popup(k)
        if k == "enter":
            if self.ed.text.endswith("\\"):
                self.ed.text = self.ed.text[:-1]
                self.ed.pos = min(self.ed.pos, len(self.ed.text))
                self.ed.insert("\n")
                return
            t = self.ed.text
            self.ed.set("")
            self.popup = None
            self.send(t)
            return
        if k == "newline":
            self.ed.insert("\n")
        elif isinstance(k, tuple) and k[0] == "paste":
            self.ed.add_paste(k[1])
        elif isinstance(k, tuple) and k[0] == "text":
            self.ed.insert(k[1])
        elif k == "tab":
            pass
        elif isinstance(k, str):
            self.ed.key(k)
        self.update_popup()

    def set_mode(self, m):
        self.mode = m
        if self.agent:
            self.agent.mode = m
        self.dirty = True

    def interrupt(self):
        if self.agent and self.busy:
            self.agent.stop()

    def word_at_cursor(self):
        t, p = self.ed.text, self.ed.pos
        s = p
        while s and not t[s - 1].isspace():
            s -= 1
        return s, t[s:p]

    def update_popup(self):
        t = self.ed.text
        s, w = self.word_at_cursor()
        if t.startswith("/") and "\n" not in t and " " not in t:
            q = t.lower()
            items = [(c, d, c) for c, d in COMMANDS if c.startswith(q)]
            self.popup = {"kind": "slash", "items": items, "sel": 0} if items else None
            return
        if w.startswith("@"):
            self.files.start()
            items = [(f, "", f) for f in self.files.find(w[1:])] if self.files.ready else [("indexing files…", "", None)]
            self.popup = {"kind": "files", "items": items, "sel": 0, "start": s} if items else None
            return
        if self.popup and self.popup["kind"] in ("slash", "files"):
            self.popup = None

    def accept_popup(self, how):
        pp = self.popup
        label, detail, val = pp["items"][pp["sel"]]
        if pp["kind"] == "slash":
            self.popup = None
            if how == "enter" and val in ("/help", "/undo", "/cost", "/clear", "/compact", "/todo", "/exit", "/mouse", "/keys", "/settings", "/model", "/resume", "/mode"):
                self.ed.set("")
                self.send(val)
            else:
                self.ed.set(val + " ")
            return
        if pp["kind"] == "files":
            if val is None:                    # still indexing: keep what was typed, add a space
                self.popup = None
                if how == "tab" or how == "enter":
                    self.ed.insert(" ")
                return
            s = pp["start"]
            t = self.ed.text
            e = self.ed.pos
            self.ed.text = t[:s] + "@" + val + " " + t[e:]
            self.ed.pos = s + len(val) + 2
            self.popup = None
            return
        if pp["kind"] == "pick":
            self.popup = None
            pp["on"](val)

    # -- slash commands
    def slash(self, line):
        cmd, _, arg = line[1:].partition(" ")
        arg = arg.strip()
        A = getattr(self, "A", None)
        if cmd in ("exit", "quit", "q"):
            self.quit = True
            return
        if cmd in ("help", "?"):
            self.add(NoteBlock(HELP))
            return
        if cmd == "mouse":
            self.term.set_mouse(not self.term.mouse)
            self.add(NoteBlock("mouse wheel %s" % ("on (Shift-drag selects text)" if self.term.mouse else "off: the terminal selects and scrolls")))
            return
        if cmd == "mode":
            if arg in ("ask", "auto", "plan"):
                self.set_mode(arg)
            else:
                self.popup = {"kind": "pick", "items": [(m, {"ask": "steps that change things wait for you", "auto": "every step runs without asking",
                              "plan": "read-only; the answer is a plan"}[m], m) for m in ("ask", "auto", "plan")], "sel": 0, "on": self.set_mode,
                              "title": "Mode"}
            return
        if cmd in ("auto", "plan", "ask"):
            self.set_mode("ask" if self.mode == cmd and cmd != "ask" else cmd)
            return
        if cmd in ("keys", "settings") or (cmd == "model" and not arg):
            from . import tui_screens
            tui_screens.open_screen(self, cmd)
            return
        if not self.ready:
            self.add(NoteBlock("still connecting; try again in a moment", AMBER))
            return
        if self.busy and cmd not in ("cost", "todo", "keys", "settings"):
            self.add(NoteBlock("busy: Esc stops the answer first", AMBER))
            return
        ag = self.agent
        if cmd == "undo":
            ok, msg = ag.tools.ckpt.undo(force=(arg == "force"))
            shown = msg
            for base in {self.cwd, os.path.realpath(self.cwd)}:        # paths in this folder shown relative to it
                shown = shown.replace(base.rstrip(os.sep) + os.sep, "")
            self.add(NoteBlock(("↶ " if ok else "") + shown, GREEN if ok else AMBER))
            if ok:
                ag.s["messages"].append({"role": "user", "content": "[note from lp: the person used /undo: %s. Re-read the file before you edit it again.]" % msg})
                A.save_session(ag.s)
            return
        if cmd in ("cost", "usage"):
            threading.Thread(target=self._cost, daemon=True).start()
            return
        if cmd == "clear":
            ns = {"id": A.new_id(), "cwd": ag.tools.cwd, "created": time.time(), "model": ag.model, "messages": [],
                  "usage": {"in": 0, "out": 0, "calls": 0}}
            A.save_session(ns)
            self.agent = A.Agent(ag.gw, ns, self, stream=True, quiet=True, sink=self)
            self.agent.mode = self.mode
            self.session = ns
            self.blocks = [HeaderBlock()]
            self.add(NoteBlock("new session %s" % ns["id"]))
            return
        if cmd == "compact":
            self.busy, self.turn_t0 = True, time.time()

            def run():
                try:
                    self.post("note", ag.compact())
                except Exception as e:     # noqa: BLE001
                    self.post("note", str(e), RED)
                self.post("turn_done")
            threading.Thread(target=run, daemon=True).start()
            return
        if cmd == "todo":
            td = ag.tools.todos
            self.add(NoteBlock("\n".join("%s %s" % ({"done": "☑", "in_progress": "▶", "pending": "☐"}.get(t["status"], "☐"), t["content"])
                                         for t in td) or "no todo list"))
            return
        if cmd == "model":
            return self.pick_model(arg)
        if cmd == "resume":
            rows = A.list_sessions(ag.tools.cwd)
            if arg:
                return self.open_session(arg)
            self.popup = {"kind": "pick", "title": "Sessions in this folder",
                          "items": [(A.session_title(x)[:60], time.strftime("%m-%d %H:%M", time.localtime(x.get("updated", 0))), x["id"]) for x in rows[:30]]
                          or [("no saved sessions here", "", None)], "sel": 0, "on": lambda v: v and self.open_session(v)}
            return
        self.add(NoteBlock("unknown command /%s (/help)" % cmd, AMBER))

    def _cost(self):
        ag = self.agent
        try:
            ag.gw.check()
        except Exception:
            pass
        us = ag.s.get("usage", {})
        left, total = ag.gw.tokens_left(ag.model, ag._used())
        lines = ["this session: %s calls · %s tokens in · %s out" % (us.get("calls", 0), fmt_tok(us.get("in")), fmt_tok(us.get("out")))]
        if left is not None:
            lines.append(("%s of %s tokens left" % (fmt_tok(left), fmt_tok(total))) if total else "about %s tokens left" % fmt_tok(left))
        lines.append("more: apply for an AI grant at %s · subscription: coming soon" % self.A.GRANT_URL)
        self.post("note", "\n".join(lines))

    def _model_picker(self):
        """/model: the full-height model screen (lp/tui_screens.py)."""
        from . import tui_screens
        tui_screens.open_screen(self, "model")

    def pick_model(self, mid):
        try:
            from . import aiapi
            mid = aiapi.resolve(mid)
        except Exception as e:     # noqa: BLE001
            self.add(NoteBlock(str(e), AMBER))
            return
        self.agent.s["model"], self.agent.s["model_auto"] = mid, False     # picked by the person: a refusal says so, no switch
        self.A.save_session(self.agent.s)
        self.model_label = self.label_of(mid)
        self.add(NoteBlock("model: %s" % self.model_label))

    def open_session(self, sid):
        A = self.A
        try:
            ns = A.load_session(sid)
        except A.LpError as e:
            self.add(NoteBlock(str(e), AMBER))
            return
        self.agent = A.Agent(self.agent.gw, ns, self, stream=True, quiet=True, sink=self)
        self.agent.mode = self.mode
        self.session = ns
        self.blocks = [HeaderBlock()]
        self.rebuild(ns)
        self.model_label = self.label_of(self.agent.model)

    def rebuild(self, s):
        """The transcript of a saved session: your messages, the answers, each round of steps as one line."""
        from . import agent as agent_mod      # --continue / --resume loaded it already to read the session; self.A may not be set yet
        msgs = s.get("messages", [])
        for i, m in enumerate(msgs):
            if m.get("role") == "assistant" and m.get("tool_calls"):
                res = {}                        # the results that answer this round (some models reuse call ids each round)
                for t in msgs[i + 1:]:
                    if t.get("role") != "tool":
                        break
                    res[t.get("tool_call_id")] = t.get("content") or ""
                m = dict(m, _res=res)
                msgs = msgs[:i] + [m] + msgs[i + 1:]
        for m in msgs:
            r, c = m.get("role"), m.get("content")
            if r == "user" and isinstance(c, str):
                if c.startswith("[summary of the session so far]"):
                    self.add(NoteBlock("(earlier messages were summarised)"))
                elif c.startswith("[note from lp:"):
                    continue
                else:
                    self.add(UserBlock(c.split("\n[file ", 1)[0]))
            elif r == "assistant":
                if c:
                    self.add(AnswerBlock(c, done=True))
                if m.get("tool_calls"):
                    sb = StepsBlock()
                    for tc in m["tool_calls"]:
                        try:
                            import json
                            args = json.loads(tc["function"].get("arguments") or "{}")
                        except ValueError:
                            args = {}
                        args = args if isinstance(args, dict) else {}
                        st = Step(tc.get("id"), tc["function"]["name"], args, agent_mod.tool_preview(tc["function"]["name"], args, self.cwd), False)
                        out = m["_res"].get(tc.get("id"), "")
                        st.status = "denied" if out.startswith("denied") else "error" if out.startswith("error") else \
                            "stopped" if out.startswith(("stopped", "not run")) else "ok"
                        st.result, st.t1 = out, st.t0
                        sb.steps.append(st)
                    self.add(sb)
        self.dirty = True

    # -- history file
    def _load_hist(self):
        try:
            from . import util
            self.hist_file = util.path("agent", "tui-history")
            with open(self.hist_file, encoding="utf-8") as f:
                import json
                self.ed.history = [json.loads(l) for l in f.read().splitlines()[-500:] if l.strip()]
        except Exception:
            pass

    def _save_hist(self, text):
        if not self.hist_file:
            return
        try:
            import json
            os.makedirs(os.path.dirname(self.hist_file), exist_ok=True)
            with open(self.hist_file, "a", encoding="utf-8") as f:
                f.write(json.dumps(text) + "\n")
        except OSError:
            pass

    # -- layout and drawing
    def transcript(self, width):
        """The transcript as a list of row lists (one per block): nothing is joined, the frame takes only the rows it shows."""
        parts = [b.rows(width, self) for b in self.blocks]
        if self.busy and not self.pending:
            running = self.cur_steps and any(s.status == "running" for s in self.cur_steps.steps)
            if not running and (self.cur_answer is None or self.cur_answer.done):
                parts.append(["", row_of([S(" " + SPIN[int(time.time() * 10) % len(SPIN)] + " ", ACC), ("thinking", 0, None),
                                          ("  esc stops", D, None)], width)])
        return parts

    def status_line(self, width):
        name, code = MODES[self.mode]
        head = [(" %s " % name, B, code), S(" "), (self.model_label, B, None)]
        right = []
        fl = self.flash if self.flash and time.time() - self.flash[1] < 2.5 else None
        if fl:
            right.append(S(fl[0] + "  ", AMBER))
        elif self.busy and self.turn_t0:
            right.append(S(SPIN[int(time.time() * 10) % len(SPIN)] + " " + fmt_secs(time.time() - self.turn_t0) + "  ", ACC))
        nbg = self.background()
        if nbg:
            right.append(S("%d background  " % nbg, AMBER))
        left_t = None
        if self.agent:
            us = self.agent.s.get("usage", {})
            right.append(S("%s tokens" % fmt_tok(us.get("in", 0) + us.get("out", 0)), GREY))
            try:
                left_t = self.agent.gw.tokens_left(self.agent.model, 0)[0]
            except Exception:
                left_t = None
        elif self.load_error is not None:
            right.append(S("not connected", AMBER))
        elif not self.ready:
            right.append(S("connecting…", GREY))
        left_s = [S(" · ~%s left" % fmt_tok(left_t), GREY)] if left_t is not None else []
        scroll = [S("  ↑%d" % self.scroll, AMBER)] if self.scroll else []
        branch = [S("  ⎇ " + self.branch, GREY)] if self.branch else []
        A = getattr(self, "A", None)
        sand = [S("  sandboxed", AMBER)] if A and A.sandboxed() else []
        W = lambda sp: sum(dw(t) for t, _, _ in sp)
        folder = short_path(self.cwd)
        # as the row gets narrower: the folder is shortened, then "left" goes, then the branch, then the folder
        for with_folder, with_branch, with_left in ((1, 1, 1), (1, 1, 0), (1, 0, 0), (0, 0, 0)):
            r = right + (left_s if with_left else []) + scroll
            br = branch if with_branch else []
            room = width - W(head) - W(br) - W(sand) - W(r) - 4
            f = [S("  " + fit_path(folder, room), GREY)] if with_folder and room >= 10 else []
            left = head + f + br + sand
            if W(left) + W(r) + 1 <= width:
                break
        if W(left) + W(r) + 1 > width:          # still too wide (a long model name): drop the token count, then shorten the name
            r = [x for x in r if not x[0].endswith(" tokens")]
            room = width - W(r) - W(head[:2]) - 2
            if dw(self.model_label) > room:
                name = self.model_label
                while name and dw(name) + 1 > room:
                    name = name[:-1]
                head = head[:2] + [((name + "…") if name else "", B, None)]
            left = head + sand
        pad = max(1, width - W(left) - W(r) - 1)
        return row_of(left + [S(" " * pad)] + r + [S(" ")], width)

    def background(self):
        """Background tasks still running (shell commands sent to the background), when the agent core keeps any."""
        try:
            bg = getattr(self.agent.tools, "background", None) if self.agent else None
            return sum(1 for x in (bg.values() if isinstance(bg, dict) else bg or []) if getattr(x, "poll", lambda: 0)() is None)
        except Exception:
            return 0

    def frame(self):
        W, H = self.term.cols, self.term.rows
        if self.screen is not None and not self.pending:   # /model, /keys, /settings: full height, the status line stays
            rows, cur = self.screen.rows(W, H - 1)
            return (rows + [self.status_line(W)])[:H], cur
        # input box
        iw = max(4, W - 4)
        lines, (cr, cc) = self.ed.lines(iw)
        max_in = max(1, min(8, H // 3))
        top = max(0, cr - max_in + 1)
        shown = lines[top:top + max_in]
        box = [row_of([S("─" * W, RULE)], W)]
        if self.pending:
            box.append(row_of([S(" ▌ ", AMBER), ("y", B, None), (" allow · ", D, None), ("n", B, None), (" deny · ", D, None),
                               ("a", B, None), (" always · ", D, None), ("esc", B, None), (" stop", D, None)], W))
        elif not self.ed.text:
            box.append(row_of([(" ❯ ", B, ACC), (PLACEHOLDER if not self.busy else "Enter queues a message for after this answer", D, None)], W))
        else:
            for k, (txt, _) in enumerate(shown):
                box.append(row_of([((" ❯ " if k + top == 0 else "   "), B, ACC), S(txt)], W))
        # messages typed while it works
        queued = []
        for q in self.queue[-3:]:
            first = q.strip().split("\n", 1)[0]
            queued.append(row_of([S("   "), S("queued ", AMBER), (first, D, None)], W))
        if len(self.queue) > 3:
            queued.insert(0, row_of([("   … %d more queued" % (len(self.queue) - 3), D, None)], W))
        # popup
        pop = []
        if self.popup:
            pp = self.popup
            items = pp["items"]
            n = min(len(items), max(3, H // 3), max(1, H - len(box) - len(queued) - 4))
            sel = pp["sel"]
            first = max(0, min(sel - n + 1, len(items) - n)) if sel >= n else 0
            if pp.get("title"):
                pop.append(row_of([S("   " + pp["title"], GREY)], W))
            lw = min(max([dw(it[0]) for it in items[first:first + n]] or [0]), max(8, W // 2))
            for k in range(first, first + n):
                label, detail, _ = items[k]
                on = k == sel
                spans = [S(" ▸ " if on else "   ", ACC), (label, B if on else 0, None)]
                if detail:
                    spans.append(S(" " * max(2, lw - dw(label) + 2) + detail, GREY))
                pop.append(row_of(spans, W, SEL_BG if on else None))
        status = [self.status_line(W)]
        self.view_h = max(1, H - len(box) - len(queued) - len(pop) - len(status))
        tw = max(10, W - 1)
        parts = self.transcript(tw)
        total = sum(len(p) for p in parts)
        if self.scroll and total > self.last_total and tw == getattr(self, "last_w", tw):
            self.scroll += total - self.last_total       # scrolled up: new rows below do not move what you are reading
        self.last_total, self.last_w = total, tw
        self.scroll = max(0, min(self.scroll, total - self.view_h))
        end = total - self.scroll
        start = max(0, end - self.view_h)
        view, pos = [], 0
        for p in parts:
            n = len(p)
            if pos + n > start and pos < end:
                view += p[max(0, start - pos):min(n, end - pos)]
            pos += n
            if pos >= end:
                break
        view += [""] * (self.view_h - len(view))     # the transcript starts at the top; the input stays at the bottom
        rows = view + queued + pop + box + status
        cursor = None
        if not self.pending:
            first_input = len(view) + len(queued) + len(pop) + 1          # 0-based row of the first input line
            cursor = (first_input + (cr - top if self.ed.text else 0) + 1, 4 + (cc if self.ed.text else 0))
        rows = rows[-H:] if len(rows) > H else rows
        return rows, cursor

    def paint(self, force=False):
        now = time.monotonic()
        if not force and now - self.last_frame < 1 / 60.0:
            return False
        self.last_frame = now
        rows, cur = self.frame()
        self.term.draw(rows, cur)
        self.dirty = False
        return True

    # -- main loop
    def run(self):
        import select
        t = self.term
        t.open()
        resized = []

        def on_winch(*_):
            resized.append(1)
            try:
                os.write(self.wake_w, b"r")
            except OSError:
                pass
        self.paint(force=True)
        first_ms = (time.perf_counter() - T0) * 1000
        if self.bench:
            return first_ms
        import signal                   # after the first frame: signal pulls in enum
        if getattr(self, "after_first", None):
            self.after_first()
        try:
            signal.signal(signal.SIGWINCH, on_winch)
        except (ValueError, AttributeError):
            pass
        try:                            # a resize while the first frame was drawn
            sz = os.get_terminal_size(t.fo)
            if (sz.columns, sz.lines) != (t.cols, t.rows):
                on_winch()
        except OSError:
            pass
        t.ask_background()
        s = self.o["session"]
        if s.get("messages"):
            self.rebuild(s)
            self.add(NoteBlock("continuing %s · %d messages" % (s["id"], len(s["messages"]))))
        threading.Thread(target=self.load, daemon=True).start()
        self._load_hist()
        keys = Keys()
        esc_wait = None                 # when a lone Esc (or a cut sequence) started waiting for the rest
        while not self.quit:
            now = time.monotonic()
            timeout = None
            if keys.buf:
                timeout = max(0.0, 0.03 - (now - (esc_wait or now)))
            if self.busy or (not self.ready and self.load_error is None) or (self.flash and time.time() - self.flash[1] < 3):
                timeout = min(timeout if timeout is not None else 1, max(0.0, 0.1 - (now - self.spin_at)))
            if self.dirty:
                timeout = min(timeout if timeout is not None else 1, max(0.0, self.last_frame + 1 / 60.0 - now))
            try:
                r, _, _ = select.select([t.fi, self.wake_r], [], [], timeout)
            except InterruptedError:
                r = []
            if self.wake_r in r:
                try:
                    os.read(self.wake_r, 4096)
                except OSError:
                    pass
            if resized:
                resized.clear()
                t.size()
                t.invalidate()
                self.dirty = True
                self.paint(force=True)
            evs = []
            if t.fi in r:
                try:
                    data = os.read(t.fi, 65536)
                except OSError:
                    data = b""
                if not data:
                    break
                evs = keys.feed(data)
                esc_wait = time.monotonic() if keys.buf else None
            elif keys.buf and esc_wait is not None and time.monotonic() - esc_wait >= 0.03:
                evs = keys.feed(b"", final=True)      # 30 ms and nothing more: it was a lone Esc
                esc_wait = None
            if evs:
                for e in evs:
                    self.on_key(e)
                    if self.quit:
                        break
                self.paint(force=True)              # typing: no throttle; only the rows that changed are written
            with self.lock:
                tev, self.events = self.events, []
            for e in tev:
                self.handle(e)
            now = time.monotonic()
            if now - self.spin_at >= 0.1 and (self.busy or (not self.ready and self.load_error is None) or self.flash):
                self.spin_at = now
                self.dirty = True
                if self.cur_steps:
                    self.cur_steps.touch()
                if self.flash and time.time() - self.flash[1] >= 3:
                    self.flash = None
            if self.dirty:
                self.paint()
        self.shutdown()
        return None

    def shutdown(self):
        """Quit: a waiting step is denied, a running turn is stopped and given a moment to save the session."""
        if self.pending:
            self.resolve(False)
        if self.busy and self.agent:
            self.agent.stop()
            w = self.worker
            if w is not None:
                w.join(2.0)


# ---------------------------------------------------------------- entry
def parse(argv):
    o = {"mode": None, "cont": False, "resume": None, "model": None, "cwd": None, "mouse": True, "prompt": None, "bench": False}
    rest = []
    i = 0
    while i < len(argv):
        a = argv[i]
        nxt = argv[i + 1] if i + 1 < len(argv) else None
        if a == "--tui":
            pass
        elif a in ("-c", "--continue"):
            o["cont"] = True
        elif a in ("-r", "--resume") and nxt:
            o["resume"] = nxt
            i += 1
        elif a in ("-m", "--model") and nxt:
            o["model"] = nxt
            i += 1
        elif a == "--cwd" and nxt:
            o["cwd"] = nxt
            i += 1
        elif a in ("--auto", "--yes"):
            o["mode"] = "auto"
        elif a == "--plan":
            o["mode"] = "plan"
        elif a == "--no-mouse":
            o["mouse"] = False
        elif a in ("--first-frame", "--bench-start"):
            o["bench"] = True
        elif a in ("-h", "--help"):
            o["help"] = True
        else:
            rest.append(a)
        i += 1
    o["rest"] = rest
    return o


def first_frame_only(o):
    """`lp agent --tui --first-frame`: draw the first screen as it would appear and exit (the startup benchmark). Works without a
    terminal (draws at 100x30 to stdout) so CI can time it."""
    class Fake(Term):
        def open(self):
            self.cols, self.rows = 100, 30
            try:
                sz = os.get_terminal_size(1)
                self.cols, self.rows = sz.columns, sz.lines
            except OSError:
                pass

        def close(self):
            pass
    t = Fake()
    o["session"] = {"id": "bench", "cwd": os.getcwd(), "messages": []}
    app = App(o, term=t)
    ms = app.run()
    sys.stdout.write("\033[0m\033[%d;1H\r\nfirst frame %.1f ms\n" % (t.rows, ms))   # below the last row, not over the status line
    return 0


def main(argv):
    o = parse(argv)
    if o.get("help"):
        sys.stdout.write(__doc__)
        return 0
    if o["bench"]:
        return first_frame_only(o)
    if o["rest"] and o["rest"][0] in ("-p", "--print") or not (sys.stdin.isatty() and sys.stdout.isatty()) or os.name == "nt":
        # one task, a pipe, or Windows (no termios): the classic agent does it
        from . import cli
        return cli.main(["agent"] + [a for a in argv if a not in ("--tui", "--plan", "--no-mouse")])
    cwd = os.path.abspath(o["cwd"] or os.getcwd())
    if os.environ.get("TERM") == "dumb":
        from . import cli
        return cli.main(["agent"] + [a for a in argv if a != "--tui"])
    o["cwd"] = cwd
    s = None
    if o["resume"] or o["cont"]:
        from . import agent as A      # sessions live in the agent's files; loading one is worth the import
        try:
            if o["resume"]:
                s = A.load_session(o["resume"])
                if not os.path.isdir(s.get("cwd", "")):
                    s["cwd"] = cwd
            else:
                rows = A.list_sessions(cwd)
                if not rows:
                    sys.stderr.write("lp: no saved session in this folder to continue (lp agent --list --all)\n")
                    return 1
                s = rows[0]
        except A.LpError as e:
            sys.stderr.write("lp: %s\n" % e)
            return 1
        o["cwd"] = s["cwd"]
    if s is None:
        s = {"id": time.strftime("%Y%m%d-%H%M%S") + "-" + os.urandom(2).hex(), "cwd": cwd, "created": time.time(), "messages": [],
             "usage": {"in": 0, "out": 0, "calls": 0}}
    if o["model"]:
        s["model"], s["model_auto"] = o["model"], False
    elif not s.get("model") and os.environ.get("LP_AGENT_MODEL"):
        s["model"], s["model_auto"] = os.environ["LP_AGENT_MODEL"], False
    o["session"] = s
    app = App(o)

    def bye(*_):
        raise SystemExit(0)

    def on_term():                      # installed right after the first frame (signal pulls in enum)
        import signal
        for sig in (signal.SIGTERM, signal.SIGHUP):
            try:
                signal.signal(sig, bye)
            except (ValueError, OSError):
                pass
    app.after_first = on_term
    try:
        app.run()
    except SystemExit:
        app.quit = True
        app.shutdown()
    finally:
        app.term.close()
    last = next((b for b in reversed(app.blocks) if isinstance(b, AnswerBlock)), None)
    if last:
        st = mdterm.Stream(sys.stdout)
        st.feed(last.text)
        st.finish()
    if app.agent and app.agent.s.get("messages"):
        sys.stdout.write("\033[2msession saved: lp agent --tui --resume %s\033[0m\n" % app.agent.s["id"])
    # The terminal is back and the session is saved. End here, not through interpreter shutdown: a daemon thread still
    # importing the agent core or reading the network (quit right after the first frame) crashed Python 3.12 on Linux
    # with SIGSEGV while modules were torn down.
    try:
        sys.stdout.flush()
        sys.stderr.flush()
        w = app.worker
        if app.agent and app.agent.s.get("messages") and not (w is not None and w.is_alive()):
            from . import agent as agent_mod
            agent_mod.save_session(app.agent.s)        # the last state, then to disk before the process ends
            f = os.path.join(agent_mod.sessions_dir(), app.agent.s["id"] + ".json")
            fd = os.open(f, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    except Exception:
        pass
    finally:
        os._exit(0)
