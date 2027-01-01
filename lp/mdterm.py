"""Markdown for the terminal, streaming-safe: what `lp agent` prints for an answer.

  s = Stream()            # stdout; colours when it is a terminal and NO_COLOR is not set
  s.feed("**Hi** there\\n- a `code` item")   # any chunk sizes, as tokens arrive
  s.finish()

What it draws: bold, italic, strike, `code` in a colour, fenced code blocks with light highlighting, headings, bullet and numbered
lists with a hanging indent, quotes, rules, tables with box characters, links as their text plus a dim URL. Everything is word-wrapped
to the terminal width, read again for every line, so a resize applies to what comes next. Not a terminal (a pipe, a file): the
text passes through unchanged. NO_COLOR on a terminal: the same layout without colours.

How streaming works: finished lines are drawn once and stay. The line still arriving (and a table still being read) is the "live"
part: drawn in place and redrawn as more text comes, erased and replaced when it is finished. Only `re`, `os` and `sys`.
"""
import os
import sys
import time


class _Lazy:
    """A stdlib module imported on first use: the full-screen agent draws its first frame before `re` or `threading` load."""
    def __init__(self, name):
        self._n = name

    def __getattr__(self, a):
        m = __import__(self._n)
        return getattr(m, a)


class _Rx:
    """A pattern compiled on first use (same methods as re.compile's result)."""
    def __init__(self, *a):
        self._a = a

    def __getattr__(self, a):
        import re as _re
        c = _re.compile(*self._a)
        for k in ("match", "fullmatch", "search", "sub", "subn", "split", "finditer", "findall", "pattern", "flags", "groupindex"):
            self.__dict__[k] = getattr(c, k)
        return getattr(c, a)


re = _Lazy("re")

# ---------------------------------------------------------------- look (our palette, 256 colours)
ACCENT = "38;5;43"       # headings, bullets
CODE = "38;5;215"        # `inline code`
LINK = "38;5;75"
DIMC = "2"
CODE_BG = ""             # no background: it fights light and dark themes alike
KW, STR, NUM, COM = "38;5;176", "38;5;114", "38;5;180", "38;5;244"

B, I, C, S, L, D, U, H = 1, 2, 4, 8, 16, 32, 64, 128     # bold italic code strike link dim underline heading


def sgr(mask, fg=None):
    p = []
    if mask & B or mask & H:
        p.append("1")
    if mask & D:
        p.append("2")
    if mask & I:
        p.append("3")
    if mask & (U | L):
        p.append("4")
    if mask & S:
        p.append("9")
    if fg:
        p.append(fg)
    elif mask & C:
        p.append(CODE)
    elif mask & L:
        p.append(LINK)
    elif mask & H:
        p.append(ACCENT)
    return ";".join(p)


# ---------------------------------------------------------------- width
# box drawing, blocks, geometric shapes, arrows and the rest the screens draw with: all one column, known without unicodedata
_NARROW = (range(0x2190, 0x2200), range(0x2500, 0x25FD), range(0x2010, 0x2028), range(0x2030, 0x205F))
_ONE = set("⎇❯◆◇▸▾▲▼▌✕✓⇧↶·…⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏")


def _cw(ch):
    o = ord(ch)
    if o < 0x300 or ch in _ONE or any(o in r for r in _NARROW):
        return 1
    import unicodedata
    if unicodedata.combining(ch) or o in (0x200b, 0x200d, 0xfe0f):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def dw(s):
    """Display width of plain text (wide CJK and emoji count 2)."""
    if s.isascii():
        return len(s)
    return sum(_cw(ch) for ch in s)


ANSI_RX = _Rx(r"\x1b\[[0-9;?]*[A-Za-z]")


def strip_ansi(s):
    return ANSI_RX.sub("", s)


def term_width(out=None, default=100):
    try:
        return os.get_terminal_size((out or sys.stdout).fileno()).columns or default
    except (OSError, ValueError, AttributeError):
        try:
            return int(os.environ.get("COLUMNS") or default)
        except ValueError:
            return default


# ---------------------------------------------------------------- inline
_ESC = {c: chr(0xE000 + i) for i, c in enumerate("\\`*_[]()#+-.!|~<>")}
_UNESC = {v: k for k, v in _ESC.items()}
_ESC_RX = _Rx(r"\\([\\`*_\[\]()#+\-.!|~<>])")
INL = _Rx(
    r"(?P<code>(?P<run>`+)(?P<ct>.+?)(?<!`)(?P=run)(?!`))"
    r"|(?P<link>\[(?P<lt>[^\]\n]+)\]\((?P<lu>[^)\s]+)(?:\s+\"[^\"]*\")?\))"
    r"|(?P<bold>\*\*(?=\S)(?P<bt>.+?)(?<=\S)\*\*(?!\*)|(?<!\w)__(?=\S)(?P<bt2>.+?)(?<=\S)__(?!\w))"
    r"|(?P<strike>~~(?=\S)(?P<st>.+?)(?<=\S)~~)"
    r"|(?P<ital>(?<![\w*])\*(?=[^\s*])(?P<it>.+?)(?<=[^\s*])\*(?![\w*])|(?<![\w\\])_(?=[^\s_])(?P<it2>.+?)(?<=[^\s_])_(?!\w))"
    r"|(?P<auto><(?P<au>https?://[^>\s]+)>)")


def _unesc(s):
    return "".join(_UNESC.get(ch, ch) for ch in s) if any(0xE000 <= ord(ch) < 0xE020 for ch in s) else s


def inline(text, mask=0, fg=None, partial=False):
    """Spans [(text, mask, fg)] for one line of inline markdown. partial: the line is still arriving, so an opened `**` or `
    counts as open (no stray markers while it streams)."""
    t = _ESC_RX.sub(lambda m: _ESC[m.group(1)], text)
    if partial:
        if t.count("`") % 2:
            t += "`"
        elif len(re.findall(r"\*\*", t)) % 2:
            t = t.rstrip("*") + "**" if t.rstrip("*") and not t.rstrip("*").endswith(" ") else t
    out = []
    _inline(t, mask, fg, out)
    return [(_unesc(s), m, f) for s, m, f in out if s]


def _inline(t, mask, fg, out):
    pos = 0
    for m in INL.finditer(t):
        if m.start() > pos:
            out.append((t[pos:m.start()], mask, fg))
        if m.group("code"):
            out.append((m.group("ct").strip(" ") if m.group("ct").strip(" ") else m.group("ct"), mask | C, None))
        elif m.group("link"):
            label, url = m.group("lt"), _unesc(m.group("lu"))
            _inline(label, mask | L, None, out)
            if label.strip() != url and not url.startswith("#"):
                out.append((" (" + url + ")", D, None))
        elif m.group("bold"):
            _inline(m.group("bt") or m.group("bt2"), mask | B, fg, out)
        elif m.group("strike"):
            _inline(m.group("st"), mask | S, fg, out)
        elif m.group("ital"):
            _inline(m.group("it") or m.group("it2"), mask | I, fg, out)
        elif m.group("auto"):
            out.append((m.group("au"), mask | L, None))
        pos = m.end()
    if pos < len(t):
        out.append((t[pos:], mask, fg))


# ---------------------------------------------------------------- wrapping
_WORD = _Rx(r"\s+|\S+")


def wrap(spans, width, first=None, rest=None, keep_lead=False):
    """Rows of spans no wider than width. first/rest: prefix spans for the first row and the following ones (hanging indent)."""
    first = list(first or [])
    rest = list(rest) if rest is not None else first
    width = max(1, width)
    pw = sum(dw(s) for s, _, _ in rest)
    rows = []
    row, used = list(first), sum(dw(s) for s, _, _ in first)
    base = used

    def new_row():
        nonlocal row, used, base
        while len(row) > 0 and row[-1][0].isspace() and used > base:
            used -= dw(row.pop()[0])
        rows.append(row)
        row, used, base = list(rest), pw, pw

    lead = keep_lead
    for text, m, f in spans:
        for w in _WORD.findall(text):
            ww = dw(w)
            if w.isspace():
                if lead and not rows:            # code: its own indent stays
                    row.append((w, m, f))
                    used += ww
                    continue
                if used > base:
                    if used + ww <= width:
                        row.append((w, m, f))
                        used += ww
                    else:
                        new_row()
                continue
            lead = False
            if used + ww > width and used > base and ww <= width - pw:
                new_row()                          # (a word too long for any row is cut where it stands)
            while used + ww > width:               # longer than a whole row: cut it
                if width - used < 1 and used > base:
                    new_row()
                    continue
                room = max(1, width - used)
                cut = cw = 0
                for ch in w:
                    c = _cw(ch)
                    if cw + c > room:
                        break
                    cw += c
                    cut += 1
                cut = max(cut, 1)
                row.append((w[:cut], m, f))
                used += cw
                w = w[cut:]
                ww = dw(w)
                new_row()
            if w:
                row.append((w, m, f))
                used += ww
    while len(row) > 0 and row[-1][0].isspace() and used > base:
        used -= dw(row.pop()[0])
    rows.append(row)
    return rows


def render_row(spans, color=True):
    if not color:
        return "".join(s for s, _, _ in spans).rstrip()
    out, cur = [], ""
    for s, m, f in spans:
        code = sgr(m, f)
        if code != cur:
            out.append("\033[0m" if cur else "")
            if code:
                out.append("\033[%sm" % code)
            cur = code
        out.append(s)
    if cur:
        out.append("\033[0m")
    return "".join(out).rstrip(" ")


# ---------------------------------------------------------------- code highlighting
KEYWORDS = frozenset((
    "False None True and as assert async await break class continue def del elif else except finally for from global if import in "
    "is lambda nonlocal not or pass raise return try while with yield self "
    "const let var function new this typeof instanceof switch case default throw catch extends export interface type enum implements "
    "public private protected static void null undefined true false func package go defer chan map struct range select fn mut impl "
    "pub use mod match loop where trait then fi do done esac echo local readonly int float bool string").split())
_HL = _Rx(r"(?P<com>#.*$|//.*$|--\s.*$)|(?P<str>\"(?:[^\"\\]|\\.)*\"?|'(?:[^'\\]|\\.)*'?|`[^`]*`?)"
                 r"|(?P<num>\b\d[\d_.xXa-fA-F]*\b)|(?P<word>[A-Za-z_][A-Za-z0-9_]*)")
_HASH_LANGS = {"", "py", "python", "sh", "bash", "zsh", "shell", "console", "yaml", "yml", "toml", "ruby", "rb", "r", "perl",
               "dockerfile", "make", "makefile", "ini", "conf", "env", "nix", "text", "txt"}


def highlight(line, lang=""):
    lang = (lang or "").lower()
    out, pos = [], 0
    for m in _HL.finditer(line):
        g = m.lastgroup
        if g == "com":
            tok = m.group()
            ok = (tok.startswith("#") and (lang in _HASH_LANGS or lang not in ("js", "ts", "javascript", "typescript", "go", "rust", "rs", "c", "cpp", "java", "css", "json"))
                  and (m.start() == 0 or line[m.start() - 1].isspace())) or \
                 (tok.startswith("//") and lang not in ("py", "python", "sh", "bash", "yaml", "yml", "toml")) or \
                 (tok.startswith("--") and lang in ("sql", "lua", "haskell", "hs"))
            if not ok:
                continue
        if m.start() > pos:
            out.append((line[pos:m.start()], 0, None))
        if g == "com":
            out.append((m.group(), 0, COM))
            pos = len(line)
            break
        if g == "str":
            out.append((m.group(), 0, STR))
        elif g == "num":
            out.append((m.group(), 0, NUM))
        elif m.group() in KEYWORDS:
            out.append((m.group(), 0, KW))
        else:
            out.append((m.group(), 0, None))
        pos = m.end()
    if pos < len(line):
        out.append((line[pos:], 0, None))
    return out


# ---------------------------------------------------------------- blocks
FENCE = _Rx(r"^(\s*)(`{3,}|~{3,})\s*([\w+#.-]*)")
HEAD = _Rx(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
HR = _Rx(r"^\s{0,3}([-*_])(\s*\1){2,}\s*$")
QUOTE = _Rx(r"^\s{0,3}>\s?(.*)$")
ITEM = _Rx(r"^(\s*)([-*+•]|\d{1,3}[.)])\s+(\[[ xX]\]\s+)?(.*)$")
TROW = _Rx(r"^\s*\|.*\|\s*$")
TSEP = _Rx(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")


def _cells(line):
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    out, cur, i = [], [], 0
    while i < len(s):
        if s[i] == "\\" and i + 1 < len(s) and s[i + 1] == "|":
            cur.append("|")
            i += 2
            continue
        if s[i] == "|":
            out.append("".join(cur).strip())
            cur = []
        else:
            cur.append(s[i])
        i += 1
    out.append("".join(cur).strip())
    return out


class Markdown:
    """Line-at-a-time markdown to terminal rows. line() takes one finished line and returns finished rows (a table is held until
    it ends); live() draws what is not finished yet; end() returns what is still held."""

    def __init__(self, color=True):
        self.color = color
        self.fence = None           # (marker, lang, indent) while inside ``` ... ```
        self.table = []             # table lines being read
        self.maybe_head = None      # a line with | that may be a table's header
        self.blank = True           # last row was blank (collapse runs of blank lines)
        self.item_indent = None     # (source indent, display prefix width) of the last list item, for its continuation lines

    # -- helpers
    def _rows(self, spans, width, first=None, rest=None):
        return [render_row(r, self.color) for r in wrap(spans, width, first, rest)]

    def _dimp(self, s):
        return (s, D, None)

    # -- public
    def line(self, raw, width):
        raw = raw.rstrip("\r")
        if self.fence is not None:
            mark, lang, ind = self.fence
            st = raw.strip()
            if st.startswith(mark[0] * 3) and set(st) <= {mark[0]} and len(st) >= len(mark):
                self.fence = None
                self.blank = False
                return []
            return self._code(raw[ind:] if not raw[:ind].strip() else raw.lstrip(), lang, width)
        out = []
        if self.table:
            if TROW.match(raw) or ("|" in raw and raw.strip() and not raw.strip().startswith(("#", "```"))):
                self.table.append(raw)
                return []
            out += self._table(width)
        if self.maybe_head is not None:
            head, self.maybe_head = self.maybe_head, None
            if TSEP.match(raw) and "-" in raw:
                self.table = [head, raw]
                return out
            out += self._block(head, width)
        if "|" in raw and raw.count("|") >= 1 and not FENCE.match(raw) and not ITEM.match(raw) and not HEAD.match(raw) \
                and len(_cells(raw)) >= 2:
            self.maybe_head = raw
            return out
        return out + self._block(raw, width)

    def live(self, partial, width):
        """Rows for the part not finished: a held table and the line still arriving."""
        rows = []
        if self.table:
            rows += self._table(width, keep=True)
        if self.maybe_head is not None:
            rows += self._block(self.maybe_head, width, peek=True)
        if partial:
            if self.fence is not None:
                rows += self._code(partial, self.fence[1], width)
            else:
                rows += self._block(partial, width, peek=True, partial=True)
        return rows

    def end(self, width):
        out = []
        if self.table:
            out += self._table(width)
        if self.maybe_head is not None:
            h, self.maybe_head = self.maybe_head, None
            out += self._block(h, width)
        self.fence = None
        return out

    # -- blocks
    def _code(self, text, lang, width):
        text = text.expandtabs(4)
        bar = [("  │ ", D, None)] if self.color else [("    ", 0, None)]
        spans = highlight(text, lang) if self.color else [(text, 0, None)]
        self.blank = False
        rows = wrap(spans or [("", 0, None)], width, bar, [("  │ ", D, None) if self.color else ("    ", 0, None)], keep_lead=True)
        return [render_row(r, self.color) for r in rows]

    def _block(self, raw, width, peek=False, partial=False):
        save = (self.blank, self.item_indent, self.fence)
        try:
            return self._block1(raw, width, partial)
        finally:
            if peek:
                self.blank, self.item_indent, self.fence = save

    def _block1(self, raw, width, partial=False):
        line = raw.expandtabs(4)
        if not line.strip():
            if self.blank:
                return []
            self.blank = True
            return [""]
        m = FENCE.match(line)
        if m and not partial:
            self.fence = (m.group(2), m.group(3), len(m.group(1)))
            self.blank = False
            self.item_indent = None
            return [render_row([("  " + (m.group(3) or "code"), D, None)], self.color)] if self.color else []
        if m and partial:
            return []
        self.blank = False
        m = HEAD.match(line)
        if m:
            self.item_indent = None
            n = len(m.group(1))
            text = m.group(2)
            if not self.color:
                return self._rows(inline(text, 0, None, partial), width) + ([dw_line("=" if n == 1 else "-", min(width, dw(text)))] if n <= 2 else [])
            mask = H | (U if n == 1 else 0)
            fg = ACCENT if n <= 2 else None
            return self._rows(inline(text, mask, fg, partial), width)
        if HR.match(line):
            self.item_indent = None
            return [render_row([("─" * min(width, 60), D, None)], self.color)]
        m = QUOTE.match(line)
        if m:
            self.item_indent = None
            bar = ("│ ", D, None)
            return self._rows(inline(m.group(1), I if self.color else 0, None, partial), width, [bar], [bar])
        m = ITEM.match(line)
        if m:
            ind = len(m.group(1))
            level = min(ind // 2, 4)
            mark = m.group(2)
            box = m.group(3)
            if mark[0].isdigit():
                bullet = mark if mark.endswith(".") else mark[:-1] + "."
            else:
                bullet = "•◦▪▫‣"[level] if self.color else "-*+-*"[level]
            pre = "  " * level
            if box:
                bullet += " " + ("☑" if box.strip()[1] in "xX" else "☐") if self.color else " " + box.strip()
            first = [(pre, 0, None), (bullet, 0, ACCENT if self.color else None), (" ", 0, None)]
            hang = dw(pre + bullet + " ")
            self.item_indent = (ind, hang)
            return self._rows(inline(m.group(4), 0, None, partial), width, first, [(" " * hang, 0, None)])
        lead = len(line) - len(line.lstrip(" "))
        if self.item_indent and lead > self.item_indent[0]:
            hang = self.item_indent[1]
            return self._rows(inline(line.strip(), 0, None, partial), width, [(" " * hang, 0, None)])
        self.item_indent = None
        if lead >= 4:
            return [render_row(r, self.color) for r in wrap([(line[4:], 0, CODE if self.color else None)], width, [("    ", 0, None)], keep_lead=True)]
        return self._rows(inline(line.strip(), 0, None, partial), width)

    def _table(self, width, keep=False):
        lines = [l for l in self.table if not TSEP.match(l)]
        aligns = []
        for l in self.table:
            if TSEP.match(l):
                for c in _cells(l):
                    c = c.strip()
                    aligns.append("c" if c.startswith(":") and c.endswith(":") else "r" if c.endswith(":") else "l")
                break
        if not keep:
            self.table = []
        rows = [_cells(l) for l in lines]
        n = max(len(r) for r in rows) if rows else 0
        if not n:
            return []
        rows = [r + [""] * (n - len(r)) for r in rows]
        cells = [[inline(c) for c in r] for r in rows]
        nat = [max(max(sum(dw(s) for s, _, _ in cell), 1) for cell in col) for col in zip(*cells)]
        room = max(n * 3, width - (3 * n + 1))
        cols = list(nat)
        while sum(cols) > room:                      # take from the widest column until it fits
            i = max(range(n), key=lambda k: cols[k])
            if cols[i] <= 3:
                break
            cols[i] -= 1
        self.blank = False
        hz = "─"
        if self.color:
            V = ("│", D, None)
            top = render_row([("┌" + "┬".join(hz * (w + 2) for w in cols) + "┐", D, None)])
            mid = render_row([("├" + "┼".join(hz * (w + 2) for w in cols) + "┤", D, None)])
            bot = render_row([("└" + "┴".join(hz * (w + 2) for w in cols) + "┘", D, None)])
        else:
            V = ("|", 0, None)
            top = bot = None
            mid = "+" + "+".join("-" * (w + 2) for w in cols) + "+"
        out = [top] if top else []
        for ri, r in enumerate(cells):
            wrapped = []
            for ci, cell in enumerate(r):
                spans = [(s, (m | B) if ri == 0 and self.color else m, f) for s, m, f in cell]
                wrapped.append(wrap(spans or [("", 0, None)], cols[ci]))
            h = max(len(w) for w in wrapped)
            for k in range(h):
                line = [V]
                for ci, w in enumerate(wrapped):
                    seg = w[k] if k < len(w) else []
                    seg = [x for x in seg]
                    while seg and seg[-1][0].isspace():
                        seg.pop()
                    pad = cols[ci] - sum(dw(s) for s, _, _ in seg)
                    a = aligns[ci] if ci < len(aligns) else "l"
                    left = pad // 2 if a == "c" else pad if a == "r" else 0
                    line += [(" " + " " * left, 0, None)] + seg + [(" " * (pad - left) + " ", 0, None), V]
                out.append(render_row(line, self.color) if self.color else render_row(line, False))
            if ri == 0 and len(cells) > 1:
                out.append(mid)
        if bot:
            out.append(bot)
        return out


def dw_line(ch, n):
    return ch * max(3, n)


def render(text, width=80, color=True):
    """The whole text at once (tests, non-streamed answers): the rows as one string."""
    md, rows = Markdown(color), []
    lines = text.split("\n")
    for l in lines:
        rows += md.line(l, width)
    rows += md.end(width)
    while rows and rows[-1] == "":
        rows.pop()
    return "\n".join(rows)


# ---------------------------------------------------------------- streaming to a terminal
class Stream:
    """Feeds an answer to the terminal as it streams. On a non-terminal it writes the text unchanged."""

    PAINT_EVERY = 0.03

    def __init__(self, out=None, color=None, tty=None, width=None, indent=0):
        self.out = out or sys.stdout
        if tty is None:
            try:
                # TERM=dumb (Emacs shell, some CI log viewers) can't move the cursor: the text as it is, as for a pipe
                tty = self.out.isatty() and os.environ.get("TERM") != "dumb"
            except (AttributeError, ValueError):
                tty = False
        self.tty = tty
        if color is None:
            color = tty and not os.environ.get("NO_COLOR") and os.environ.get("TERM") != "dumb"
        self.md = Markdown(color)
        self.fixed_width = width
        self.buf = ""
        self.live_w = []            # display widths of the live rows on screen
        self.live_cols = 0
        self.last_paint = 0.0
        self.started = False
        self.indent = indent

    def width(self):
        cols = self.fixed_width or term_width(self.out)
        self.cols = cols
        return max(20, cols - 1 - self.indent)

    def _w(self, s):
        self.out.write(s)

    def feed(self, text):
        if not text:
            return
        if not self.tty:
            self._w(text)
            self.out.flush()
            return
        if not self.started:
            self.started = True
            self._w("\033[?25l")       # no blinking cursor jumping around while it draws
        self.buf += text
        if "\n" in self.buf:
            *done, self.buf = self.buf.split("\n")
            w = self.width()
            rows = []
            for l in done:
                rows += self.md.line(l, w)
            self._erase()
            self._emit(rows)
            self._paint(force=True)
        else:
            self._paint()
        self.out.flush()

    def _emit(self, rows):
        p = " " * self.indent
        for r in rows:
            self._w(p + r + "\n")

    def _erase(self):
        if not self.live_w:
            return
        cols = getattr(self, "cols", 0) or 80
        n = 0
        for w in self.live_w:            # after a resize the terminal re-flowed these rows: count them at the new width
            n += max(1, -(-w // cols)) if self.live_cols != cols else 1
        if n > 1:
            self._w("\033[%dA" % (n - 1))
        self._w("\r\033[J")
        self.live_w = []

    def _paint(self, force=False):
        now = time.monotonic()
        if not force and now - self.last_paint < self.PAINT_EVERY:
            return
        self.last_paint = now
        w = self.width()
        rows = self.md.live(self.buf, w)
        try:
            h = os.get_terminal_size(self.out.fileno()).lines
        except (OSError, ValueError, AttributeError):
            h = 40
        rows = rows[-max(1, h - 2):]
        self._erase()
        if rows:
            p = " " * self.indent
            self._w("\n".join(p + r for r in rows))
            self.live_w = [dw(strip_ansi(p + r)) for r in rows]
            self.live_cols = self.cols

    def finish(self):
        """The answer is complete (or was stopped): draw what is left and end on a fresh line."""
        if not self.tty:
            if self.buf:
                self._w(self.buf)
            return
        if not self.started:
            return
        w = self.width()
        rows = []
        if self.buf:
            rows += self.md.line(self.buf, w)
            self.buf = ""
        rows += self.md.end(w)
        while rows and rows[-1] == "":
            rows.pop()
        self._erase()
        self._emit(rows)
        self._w("\033[?25h")
        self.out.flush()
        self.started = False
