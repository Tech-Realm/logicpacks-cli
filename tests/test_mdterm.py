"""lp/mdterm.py: answers drawn as terminal markdown. Snapshots (tests/snapshots/md/*.txt) of the same answer at several widths, with
and without colour; streamed in random chunk sizes it must end up exactly like the whole answer drawn at once; a pipe gets the text
unchanged. Update the snapshots after a deliberate change: LP_UPDATE_SNAPSHOTS=1 python3 -m unittest tests.test_mdterm"""
import io
import os
import random
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
from lp import mdterm  # noqa: E402
from vt import VT  # noqa: E402

SNAP = os.path.join(HERE, "snapshots", "md")


def answer():
    with open(os.path.join(SNAP, "answer.md"), encoding="utf-8") as f:
        return f.read()


class TTY(io.StringIO):
    def isatty(self):
        return True


def screen(text, cols, styled=True):
    v = VT(cols, 400)
    v.feed(text)
    return v.styled() if styled else v.screen()


def streamed(text, cols, seed, color=True):
    r, o = random.Random(seed), TTY()
    s = mdterm.Stream(out=o, color=color, tty=True, width=cols)
    s.PAINT_EVERY = 0
    i = 0
    while i < len(text):
        n = r.randint(1, 14)
        s.feed(text[i:i + n])
        i += n
    s.finish()
    return o.getvalue()


class MdTermTest(unittest.TestCase):
    def snap(self, name, got):
        f = os.path.join(SNAP, name)
        if os.environ.get("LP_UPDATE_SNAPSHOTS") or not os.path.exists(f):
            with open(f, "w", encoding="utf-8") as fh:
                fh.write(got + "\n")
        with open(f, encoding="utf-8") as fh:
            self.assertEqual(got + "\n", fh.read(), "snapshot %s changed (LP_UPDATE_SNAPSHOTS=1 to accept)" % name)

    def test_snapshots(self):
        t = answer()
        for cols in (100, 61, 34):
            self.snap("answer-%d-color.txt" % cols, screen(mdterm.render(t, cols - 1, True) + "\n", cols))
            self.snap("answer-%d-plain.txt" % cols, screen(mdterm.render(t, cols - 1, False) + "\n", cols, styled=False))

    def test_no_markdown_left_and_nothing_past_the_edge(self):
        t = answer()
        for cols in (100, 61, 34, 22):
            plain = screen(mdterm.render(t, cols - 1, True) + "\n", cols, styled=False)
            for row in plain.splitlines():
                self.assertLessEqual(mdterm.dw(row), cols - 1, row)
            self.assertNotIn("**", plain)
            self.assertNotIn("`", plain)
            self.assertNotIn("](", plain)
            self.assertNotIn("##", plain)
            self.assertIn("2*3*4", plain)              # not markup
            self.assertIn("*not italic*", plain)       # escaped

    def test_stream_equals_whole_in_any_chunks(self):
        t = answer()
        for cols in (100, 61, 34):
            whole = screen(mdterm.render(t, cols - 1, True) + "\n", cols)
            for seed in range(25):
                self.assertEqual(screen(streamed(t, cols, seed), cols), whole, "cols %d seed %d" % (cols, seed))

    def test_live_line_shows_no_markers_while_streaming(self):
        o = TTY()
        s = mdterm.Stream(out=o, color=True, tty=True, width=60)
        s.PAINT_EVERY = 0
        s.feed("Use **lp gp")
        v = VT(60, 10)
        v.feed(o.getvalue())
        self.assertEqual(v.screen(), "Use lp gp")
        s.feed("u start** and `lp de")
        v = VT(60, 10)
        v.feed(o.getvalue())
        self.assertEqual(v.screen(), "Use lp gpu start and lp de")
        s.finish()

    def test_pipe_gets_the_text_unchanged(self):
        o = io.StringIO()
        s = mdterm.Stream(out=o)
        t = answer()
        for i in range(0, len(t), 7):
            s.feed(t[i:i + 7])
        s.finish()
        self.assertEqual(o.getvalue(), t)

    def test_no_color_keeps_layout_without_escapes(self):
        o = TTY()
        old = os.environ.get("NO_COLOR")
        os.environ["NO_COLOR"] = "1"
        try:
            s = mdterm.Stream(out=o, tty=True, width=50)
        finally:
            os.environ.pop("NO_COLOR") if old is None else os.environ.__setitem__("NO_COLOR", old)
        s.feed("# Title\n- **bold** item with `code`\n")
        s.finish()
        out = o.getvalue()
        self.assertNotIn("\033[1m", out)
        self.assertNotIn("\033[38", out)
        self.assertIn("- bold item with code", screen(out, 50, styled=False))

    def test_resize_mid_answer_uses_the_new_width(self):
        o = TTY()
        s = mdterm.Stream(out=o, color=False, tty=True, width=80)
        s.PAINT_EVERY = 0
        s.feed("first line is short\nsecond " + "word " * 20)
        s.fixed_width = 40
        s.feed("end\n")
        s.finish()
        rows = screen(o.getvalue(), 40, styled=False).splitlines()
        self.assertTrue(all(len(r) <= 39 for r in rows[1:]), rows)
        self.assertEqual(rows[-1].split()[-1], "end")

    def test_table_wider_than_terminal_wraps_cells(self):
        t = "| a | b |\n|---|---|\n| " + "x " * 40 + "| short |\n"
        out = mdterm.render(t, 30, False)
        for row in out.splitlines():
            self.assertLessEqual(len(row), 30)
        self.assertIn("short", out)

    def test_import_is_light(self):
        code = "import sys; sys.path.insert(0, %r); import lp.mdterm; print(sorted(m for m in sys.modules if m in " \
               "('unicodedata', 'urllib.request', 'ssl', 'json', 'argparse')))" % os.path.dirname(HERE)
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True).stdout.strip()
        self.assertEqual(out, "[]")


if __name__ == "__main__":
    unittest.main()
