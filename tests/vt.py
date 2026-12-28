"""A tiny terminal emulator for tests: enough of VT100 for what lp draws (text, CR/LF, cursor moves, erase, SGR, alt screen).
screen() gives the visible text; styled() keeps SGR codes as <sgr> markers per cell change."""
import re

_SEQ = re.compile(r"\x1b\[([0-9;?]*)([A-Za-z@])|\x1b([78=>])|\x1b\]([^\x07\x1b]*)(\x07|\x1b\\)|([\r\n\b\x07])|([^\x1b\r\n\b\x07]+)")


class VT:
    def __init__(self, cols=80, rows=24, scrollback=True, onlcr=True):
        self.onlcr = onlcr          # a tty in cooked output mode turns \n into \r\n
        self.cols, self.rows = cols, rows
        self.lines = [[] for _ in range(rows)]      # each: list of (char, sgr)
        self.y = self.x = 0
        self.sgr = ""
        self.saved = (0, 0)
        self.history = []
        self.keep = scrollback
        self.alt = None
        self.pending_wrap = False
        self.cursor_visible = True

    def _cell_row(self):
        row = self.lines[self.y]
        while len(row) < self.x:
            row.append((" ", ""))
        return row

    def _newline(self):
        self.y += 1
        if self.y >= self.rows:
            top = self.lines.pop(0)
            if self.keep and self.alt is None:
                self.history.append(top)
            self.lines.append([])
            self.y = self.rows - 1

    def _put(self, text):
        for ch in text:
            if self.pending_wrap:
                self.x = 0
                self._newline()
                self.pending_wrap = False
            row = self._cell_row()
            if self.x < len(row):
                row[self.x] = (ch, self.sgr)
            else:
                row.append((ch, self.sgr))
            self.x += 1
            if self.x >= self.cols:
                self.x = self.cols - 1
                self.pending_wrap = True

    def feed(self, data):
        for m in _SEQ.finditer(data):
            params, final, esc, osc, _, ctl, text = m.groups()
            if text is not None:
                self._put(text)
            elif ctl is not None:
                self.pending_wrap = False
                if ctl == "\r":
                    self.x = 0
                elif ctl == "\n":
                    if self.onlcr:
                        self.x = 0
                    self._newline()
                elif ctl == "\b":
                    self.x = max(0, self.x - 1)
            elif esc is not None:
                if esc == "7":
                    self.saved = (self.y, self.x)
                elif esc == "8":
                    self.y, self.x = self.saved
            elif final is not None:
                self._csi(params or "", final)

    def _csi(self, p, f):
        self.pending_wrap = False
        priv = p.startswith("?")
        nums = [int(x) if x.isdigit() else 0 for x in p.lstrip("?").split(";")] if p.lstrip("?") else []
        n = nums[0] if nums and nums[0] else 1
        if priv:
            if f in "hl" and nums and nums[0] in (1049, 47, 1047):
                if f == "h" and self.alt is None:
                    self.alt = (self.lines, self.y, self.x)
                    self.lines = [[] for _ in range(self.rows)]
                    self.y = self.x = 0
                elif f == "l" and self.alt is not None:
                    self.lines, self.y, self.x = self.alt
                    self.alt = None
            if f in "hl" and nums and nums[0] == 25:
                self.cursor_visible = f == "h"
            return
        if f == "A":
            self.y = max(0, self.y - n)
        elif f == "B":
            self.y = min(self.rows - 1, self.y + n)
        elif f == "C":
            self.x = min(self.cols - 1, self.x + n)
        elif f == "D":
            self.x = max(0, self.x - n)
        elif f == "G":
            self.x = min(self.cols - 1, n - 1)
        elif f in "Hf":
            self.y = min(self.rows - 1, (nums[0] if nums and nums[0] else 1) - 1)
            self.x = min(self.cols - 1, (nums[1] if len(nums) > 1 and nums[1] else 1) - 1)
        elif f == "J":
            mode = nums[0] if nums else 0
            if mode == 0:
                del self._cell_row()[self.x:]
                for r in range(self.y + 1, self.rows):
                    self.lines[r] = []
            elif mode in (2, 3):
                self.lines = [[] for _ in range(self.rows)]
        elif f == "K":
            mode = nums[0] if nums else 0
            if mode == 0:
                del self._cell_row()[self.x:]
            elif mode == 2:
                self.lines[self.y] = []
        elif f == "m":
            self.sgr = "" if p in ("", "0") else p

    def screen(self, history=True):
        rows = (self.history if history else []) + self.lines
        out = ["".join(c for c, _ in r).rstrip() for r in rows]
        while out and not out[-1]:
            out.pop()
        return "\n".join(out)

    def styled(self, history=True):
        rows = (self.history if history else []) + self.lines
        out = []
        for r in rows:
            cur, s = "", []
            for c, g in r:
                if g != cur:
                    s.append("<%s>" % g if g else "</>")
                    cur = g
                s.append(c)
            if cur:
                s.append("</>")
            out.append("".join(s).rstrip())
        while out and not out[-1]:
            out.pop()
        return "\n".join(out)
