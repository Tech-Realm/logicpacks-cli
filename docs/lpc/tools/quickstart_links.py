"""Keep the "All docs" block of the three quick starts in step with the index (docs/lpc/README.md).

    python docs/lpc/tools/quickstart_links.py            print the block
    python docs/lpc/tools/quickstart_links.py --write    rewrite the block in quickstart-mac/-linux/-windows.md
    python docs/lpc/tools/quickstart_links.py --check    exit 1 when a quick start's block is not what --write writes

The block links every page the index links, grouped by the index's "## " sections, in the index's order, so a page
added to the index reaches the quick starts with one --write (tests/test_docs_lpc_sync.py runs --check).
"""
import argparse
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DOCS = os.path.dirname(HERE)
QUICKSTARTS = ("quickstart-mac.md", "quickstart-linux.md", "quickstart-windows.md")
BEGIN = "<!-- all-docs: generated from README.md by docs/lpc/tools/quickstart_links.py --write -->"
END = "<!-- /all-docs -->"
LINK = re.compile(r"\]\(([^)#\s]+\.md)(?:#[^)]*)?\)")


def read(name):
    with open(os.path.join(DOCS, name), encoding="utf-8") as f:
        return f.read()


def groups(index_text=None):
    """[(section title, [page, ...])] from the index, each page once, in order."""
    text = read("README.md") if index_text is None else index_text
    out, seen, title = [], set(), None
    for line in text.splitlines():
        if line.startswith("## "):
            title = line[3:].strip()
            continue
        for target in LINK.findall(line):
            if target in seen or title is None:
                continue
            seen.add(target)
            if not out or out[-1][0] != title:
                out.append((title, []))
            out[-1][1].append(target)
    return out


def label(page):
    return page[:-3]


def block(index_text=None):
    lines = [BEGIN, "- [Index](README.md)"]
    for title, pages in groups(index_text):
        lines.append("- %s: %s" % (title, ", ".join("[%s](%s)" % (label(p), p) for p in pages)))
    lines.append(END)
    return "\n".join(lines)


def with_block(text, blk):
    """The page text with its block replaced (or added at the end under '## All docs')."""
    if BEGIN in text and END in text:
        head, rest = text.split(BEGIN, 1)
        tail = rest.split(END, 1)[1]
        return head + blk + tail
    return text.rstrip("\n") + "\n\n## All docs\n\n" + blk + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args(argv)
    blk = block()
    if not (a.write or a.check):
        print(blk)
        return 0
    stale = []
    for name in QUICKSTARTS:
        text = read(name)
        new = with_block(text, blk)
        if new != text:
            stale.append(name)
            if a.write:
                with open(os.path.join(DOCS, name), "w", encoding="utf-8") as f:
                    f.write(new)
    if a.check and stale:
        sys.stderr.write("stale All docs block in %s: run python docs/lpc/tools/quickstart_links.py --write\n" % ", ".join(stale))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
