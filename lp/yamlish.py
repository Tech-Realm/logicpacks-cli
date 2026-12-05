"""A small YAML subset parser (stdlib only).

Supported (this is the format `lp pack lint` accepts):
  - block mappings (`key: value`), nested by indentation (spaces only, no tabs)
  - block lists (`- item`, `- key: value` starting a mapping item)
  - flow lists `[a, b, "c d"]` and flow maps `{env: [A, B], tools: []}` (nesting ok)
  - scalars: plain, 'single', "double" (\\n \\t \\" \\\\ escapes), int, float, true/false, null/~
  - block scalars `|` and `>` (with optional `-`)
  - comments starting with ` #` or at line start
Not supported: anchors/aliases, tags, multi-document streams, complex keys.
JSON is also accepted (a JSON document is valid input).
"""
import json
import re


class YamlError(ValueError):
    def __init__(self, msg, line=None):
        self.line = line
        super().__init__("line %s: %s" % (line, msg) if line else msg)


_INT = re.compile(r"^[-+]?\d+$")
_FLOAT = re.compile(r"^[-+]?(\d+\.\d*|\.\d+|\d+)([eE][-+]?\d+)?$")


def _strip_comment(s):
    out = []
    q = None
    i = 0
    while i < len(s):
        c = s[i]
        if q:
            out.append(c)
            if c == "\\" and q == '"' and i + 1 < len(s):
                out.append(s[i + 1])
                i += 2
                continue
            if c == q:
                q = None
        else:
            if c in "\"'" and (not out or out[-1] in " \t[{,:-"):
                q = c
            elif c == "#" and (not out or out[-1] in " \t"):
                break
            out.append(c)
        i += 1
    return "".join(out).rstrip()


def scalar(tok, line=None):
    t = tok.strip()
    if t == "":
        return None
    if t[0] == '"':
        if len(t) < 2 or t[-1] != '"':
            raise YamlError("unterminated string", line)
        try:
            return json.loads(t)
        except ValueError:
            raise YamlError("bad double-quoted string", line)
    if t[0] == "'":
        if len(t) < 2 or t[-1] != "'":
            raise YamlError("unterminated string", line)
        return t[1:-1].replace("''", "'")
    if t[0] in "[{":
        val, rest = _flow(t, 0, line)
        if t[rest:].strip():
            raise YamlError("trailing text after flow value", line)
        return val
    low = t.lower()
    if low in ("true", "yes"):
        return True
    if low in ("false", "no"):
        return False
    if low in ("null", "~"):
        return None
    if _INT.match(t):
        return int(t)
    if _FLOAT.match(t):
        return float(t)
    return t


def _flow(s, i, line):
    """Parse a flow value starting at s[i]; return (value, next_index)."""
    def ws(j):
        while j < len(s) and s[j] in " \t":
            j += 1
        return j

    def token(j, stops):
        j = ws(j)
        if j < len(s) and s[j] in "[{":
            return _flow(s, j, line)
        if j < len(s) and s[j] in "\"'":
            q = s[j]
            k = j + 1
            while k < len(s):
                if s[k] == "\\" and q == '"':
                    k += 2
                    continue
                if s[k] == q:
                    if q == "'" and k + 1 < len(s) and s[k + 1] == "'":
                        k += 2
                        continue
                    break
                k += 1
            if k >= len(s):
                raise YamlError("unterminated string in flow value", line)
            return scalar(s[j:k + 1], line), k + 1
        k = j
        while k < len(s) and s[k] not in stops:
            k += 1
        return scalar(s[j:k], line), k

    i = ws(i)
    if s[i] == "[":
        out = []
        i = ws(i + 1)
        if i < len(s) and s[i] == "]":
            return out, i + 1
        while True:
            v, i = token(i, ",]")
            out.append(v)
            i = ws(i)
            if i >= len(s):
                raise YamlError("unterminated [list]", line)
            if s[i] == ",":
                i += 1
                continue
            if s[i] == "]":
                return out, i + 1
            raise YamlError("bad flow list", line)
    if s[i] == "{":
        out = {}
        i = ws(i + 1)
        if i < len(s) and s[i] == "}":
            return out, i + 1
        while True:
            i = ws(i)
            k = i
            if s[k:k + 1] in ('"', "'"):
                key, k = token(k, ":")
            else:
                while k < len(s) and s[k] not in ":,}":
                    k += 1
                key = s[i:k].strip()
            if k >= len(s) or s[k] != ":":
                raise YamlError("expected ':' in flow map", line)
            v, i = token(k + 1, ",}")
            out[str(key)] = v
            i = ws(i)
            if i >= len(s):
                raise YamlError("unterminated {map}", line)
            if s[i] == ",":
                i += 1
                continue
            if s[i] == "}":
                return out, i + 1
            raise YamlError("bad flow map", line)
    raise YamlError("expected flow value", line)


_KEY = re.compile(r"""^(?P<key>"[^"]*"|'[^']*'|[^\s"'#][^:#]*?)\s*:(?:\s+(?P<val>.*))?$""")


def loads(text):
    if text.lstrip().startswith(("{", "[")):
        try:
            return json.loads(text)
        except ValueError:
            pass
    raw = text.replace("\r\n", "\n").split("\n")
    lines = []  # (lineno, indent, content)
    block_lines = {}
    for n, l in enumerate(raw, 1):
        if "\t" in l[: len(l) - len(l.lstrip())]:
            raise YamlError("tabs are not allowed for indentation", n)
        if l.strip() in ("---", "..."):
            continue
        lines.append((n, len(l) - len(l.lstrip(" ")), l))
    pos = [0]

    def peek():
        # skip blanks/comments
        while pos[0] < len(lines):
            n, ind, l = lines[pos[0]]
            c = _strip_comment(l).strip()
            if c:
                return n, ind, c
            pos[0] += 1
        return None

    def block_scalar(style, parent_indent):
        buf = []
        ind = None
        while pos[0] < len(lines):
            n, i2, l = lines[pos[0]]
            if l.strip() == "":
                buf.append("")
                pos[0] += 1
                continue
            if i2 <= parent_indent:
                break
            if ind is None:
                ind = i2
            buf.append(l[ind:] if i2 >= ind else l.strip())
            pos[0] += 1
        while buf and buf[-1] == "":
            buf.pop()
        chomp = style.endswith("-")
        if style.startswith(">"):
            txt = ""
            for b in buf:
                if b == "":
                    txt += "\n"
                else:
                    txt += (" " if txt and not txt.endswith("\n") else "") + b
        else:
            txt = "\n".join(buf)
        return txt if chomp else txt + "\n"

    def value_after(val, n, ind):
        if val is None or val == "":
            nxt = peek()
            if nxt and (nxt[1] > ind or (nxt[1] == ind and nxt[2].startswith("- "))):
                return parse_block(nxt[1])
            if nxt and nxt[1] == ind and nxt[2] == "-":
                return parse_block(nxt[1])
            return None
        if val in ("|", "|-", ">", ">-"):
            return block_scalar(val, ind)
        return scalar(val, n)

    def parse_block(ind):
        first = peek()
        if first is None:
            return None
        n, i0, c = first
        if c == "-" or c.startswith("- "):
            out = []
            while True:
                p = peek()
                if p is None or p[1] < ind:
                    break
                n, i1, c = p
                if i1 != ind or not (c == "-" or c.startswith("- ")):
                    if i1 > ind:
                        raise YamlError("bad indentation", n)
                    break
                pos[0] += 1
                rest = c[1:].strip()
                if rest == "":
                    out.append(value_after(None, n, ind))
                    continue
                m = _KEY.match(rest) if not rest.startswith(("[", "{", '"', "'")) else None
                if m:
                    # mapping item: re-inject as a virtual line with deeper indent
                    sub_ind = ind + (len(c) - len(rest))
                    lines.insert(pos[0], (n, sub_ind, " " * sub_ind + rest))
                    out.append(parse_block(sub_ind))
                else:
                    out.append(scalar(rest, n))
            return out
        out = {}
        while True:
            p = peek()
            if p is None or p[1] < ind:
                break
            n, i1, c = p
            if i1 > ind:
                raise YamlError("bad indentation", n)
            if c.startswith("- "):
                break
            m = _KEY.match(c)
            if not m:
                raise YamlError("expected 'key: value'", n)
            pos[0] += 1
            key = m.group("key").strip()
            if key[:1] in ("'", '"'):
                key = scalar(key, n)
            if key in out:
                raise YamlError("duplicate key %r" % key, n)
            out[key] = value_after(m.group("val"), n, ind)
        return out

    p = peek()
    if p is None:
        return None
    if p[2].startswith(("[", "{")) and p[1] == 0 and len([x for x in lines if _strip_comment(x[2]).strip()]) == 1:
        return scalar(p[2], p[0])
    res = parse_block(p[1])
    if peek() is not None:
        raise YamlError("unexpected content", peek()[0])
    return res


def load_file(path):
    with open(path, "r", encoding="utf-8") as f:
        return loads(f.read())


def dumps(obj, indent=0):
    """Tiny emitter for the same subset (used by `lp space init`)."""
    pad = " " * indent
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, (dict, list)) and v:
                out.append("%s%s:" % (pad, k))
                out.append(dumps(v, indent + 2))
            else:
                out.append("%s%s: %s" % (pad, k, _emit_scalar(v)))
    elif isinstance(obj, list):
        for v in obj:
            if isinstance(v, dict) and v:
                sub = dumps(v, indent + 2).split("\n")
                sub[0] = pad + "- " + sub[0].lstrip()
                out.extend(sub)
            else:
                out.append("%s- %s" % (pad, _emit_scalar(v)))
    return "\n".join(out)


def _emit_scalar(v):
    if v is None:
        return "null"
    if v is True:
        return "true"
    if v is False:
        return "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, list):
        return "[" + ", ".join(_emit_scalar(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{" + ", ".join("%s: %s" % (k, _emit_scalar(x)) for k, x in v.items()) + "}"
    s = str(v)
    if s == "" or re.search(r"[:#\[\]{},&*!|>'\"%@`]|^[-?\s]|\s$", s) or s.lower() in ("true", "false", "null", "yes", "no", "~") or _FLOAT.match(s):
        return json.dumps(s)
    return s
