"""Write docs/lpc/errors.md: every error message lpc can print, with its exit code, the command and the fix.

    python docs/lpc/tools/gen_errors.py            print the page
    python docs/lpc/tools/gen_errors.py --write    regenerate docs/lpc/errors.md
    python docs/lpc/tools/gen_errors.py --check    exit 1 when the page is not what --write would produce
    python docs/lpc/tools/gen_errors.py --json     the catalog rows as JSON (for tests and agents)
    --root DIR                                     scan another checkout (default: this one)

The sources are read with the ast module (never imported, never matched with regexes): lp/lpc, lp/mediaprov and
lp/gpuprov, every `raise` (or `return`) of
  * out.Fail(code, message, hint=...)           lpc's own errors: the exit code is the name given
  * MediaError / a mediaprov ProviderError       own-key media errors: the exit code follows EXIT_FOR in
    (code, message, hint=...)                    lp/mediaprov/contract.py, the fix its HINTS table
  * LpError(message, code=N) and its subclasses  lp's errors: the exit code from N (out.NAME; lp/lpc/cmd_gpu.py's _MAP
                                                 for lp/gpuprov) or from the subclass (SUBCLASS_EXIT below)
  * a plain Exception subclass that lpc shows  ShareError, BinError, CfError, StartError, cmd_spaces' Usage, a
    through out.Fail(code, str(e)) somewhere     ValueError in the spaces modules: the exit code is the one of each
                                                 `except` that passes its text on (found by the scan; a classifier such
                                                 as share._fail's `"..." in msg` chain or cmd_spaces.classify is read)
A small helper that builds one of these from its parameters (def _err(code, message, key): return ProviderError(...))
is followed into its call sites. A message is shown as a template: literal text as is, every value as {name}.
The exit code table itself comes from EXIT in lp/lpc/out.py through gen_exit_codes.py (reused, not copied).
"""
import argparse
import ast
import copy
import importlib.util
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
SCAN_DIRS = ("lp/lpc", "lp/mediaprov", "lp/gpuprov")
PAGE_REL = "docs/lpc/errors.md"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gen_exit_codes = _load("_gen_exit_codes_for_errors", os.path.join(HERE, "gen_exit_codes.py"))

# Which command a module's errors reach the person through (lp/lpc/cmd_<name>.py is `lpc <name>` without a table entry).
MODULE_COMMAND = {
    "lp/lpc/main.py": "lpc", "lp/lpc/_args.py": "lpc", "lp/lpc/out.py": "lpc", "lp/lpc/__main__.py": "lpc",
    "lp/lpc/spaces.py": "lpc spaces / lpc note", "lp/lpc/spaces_api.py": "lpc spaces / lpc note",
    "lp/lpc/spaces_import.py": "lpc spaces / lpc note", "lp/lpc/notes_index.py": "lpc spaces / lpc note",
    "lp/lpc/share.py": "lpc share", "lp/lpc/cloudflared.py": "lpc share",
    "lp/lpc/conn.py": "lpc connect / deploy / push", "lp/lpc/conntools.py": "lpc connect / deploy / push",
    "lp/lpc/ship.py": "lpc deploy / push", "lp/lpc/account.py": "lpc login", "lp/lpc/registry.py": "lpc login",
    "lp/lpc/mailvault.py": "lpc mail", "lp/lpc/hubmail.py": "lpc mail", "lp/lpc/media_bin.py": "lpc gen",
    "lp/lpc/binaries.py": "lpc (binary download)", "lp/lpc/servers.py": "lpc code / hub", "lp/lpc/folder.py": "lpc code / hub",
    "lp/lpc/packinit.py": "lpc init",
}

# An LpError subclass that always means one exit code (how the lpc command that catches it maps it).
SUBCLASS_EXIT = {
    "NotFound": "not_found", "NotSignedIn": "not_signed_in", "ApiDown": "api_unavailable", "Refused": "forbidden",
    "NoRoute": "not_signed_in", "ModalDown": "network", "ModalUnreachable": "network", "OfferTaken": "conflict",
    "SandboxGone": "not_found",
}

# The fix when the raise gives no hint: first by error class, then by exit code name.
CLASS_FIXES = {
    "NotFound": "lpc spaces ls / lpc note search WORDS",
    "NotSignedIn": "lpc login",
    "ApiDown": "make it local now (without --sync); it can sync later",
    "NoRoute": "lpc login, or lpc keys add openai",
    "OfferTaken": "pick another offer: lpc gpu ls, then rent again",
    "MaybeRented": "check the provider's console: a box may exist and bill; stop it there or with lpc gpu stop",
    "RentUnknown": "check the provider's console: a box may exist and bill; stop it there or with lpc gpu stop",
    "ModalDown": "Modal is not answering; try again later or pick another provider",
    "ModalUnreachable": "Modal is not reachable from this computer; check the connection and try again",
    "SandboxGone": "the box is already gone: nothing is billing; lpc gpu ls shows what is left",
}
EXIT_FIXES = {
    "error": "read the message; rerun with --json for the full error, and see troubleshooting.md",
    "usage": "check the command: lpc <command> --help, or lpc agent-help",
    "not_signed_in": "lpc login",
    "api_unavailable": "the LogicPacks API is not answering: own keys and local models still work; try again later",
    "needs_confirm": "rerun with --yes, or pass the value as an option",
    "not_found": "check the name; the command's ls lists what exists",
    "limit": "add credits or wait, or use your own key (lpc keys add <provider>)",
    "conflict": "another lpc holds it or the name is taken: wait, pick another name, or lpc stop",
    "missing_dependency": "install the tool or add the key it names (lpc doctor shows what is missing)",
    "unsupported": "not in this build or on this OS yet: lpc update, or see the command's page",
    "timeout": "try again, or give it longer (--timeout where the command has it)",
    "network": "check the connection (and a proxy, see troubleshooting.md), then try again",
    "forbidden": "check the key or your role for this; lpc whoami shows who you are signed in as",
    "interrupted": "stopped by Ctrl-C; run the command again",
    "varies": "the code comes from the failure (the service's answer or the error passed on): see the message and --json's error.code",
}
# A raise whose exit code is decided at run time (a variable, a lookup): listed as `varies`, never guessed.
VARIES = "varies"
# The fix for a message without a hint, by what the message says (first match wins; case ignored).
MESSAGE_FIXES = (
    (r"\bMAY bill\b|may still (?:exist|bill)", "run lpc gpu ls in a minute (it finds the box), then lpc gpu stop it"),
    (r"not signed in|sign in first", "lpc login"),
    (r"\b(?:install it|pip install|brew install|pipe (?:a|the) token|run lpc|: run |\bset LPC_\w+=|rerun with|lpc [a-z-]+ again)",
     "follow the message: it says what to do"),
    (r"\bLPC_\w+ (?:points at|is set)|LPC_\w+=\{[^}]*\} is not", "fix the path in the environment variable it names, or unset it"),
    (r"\bno [\w ]*\b(?:key|token)\b|key (?:is )?(?:missing|not set)", "add the key: lpc keys add <provider> (or lpc connect <provider>)"),
    (r"not JSON|unexpected (?:shape|answer)|broke off|could not be read", "the service answered something broken; try again later"),
    (r"HTTP \{", "the service said no: its own words are in the message; check the key or the input, then try again"),
    (r"cannot reach|not reachable|unreachable", "check the connection (and a proxy, see troubleshooting.md), then try again"),
)


def _message_fix(msg):
    for rx, fix in MESSAGE_FIXES:
        if re.search(rx, msg, re.I):
            return fix
    return None


# Plain exception classes lpc shows through a catcher; ValueError only from the modules that lpc spaces / lpc note guard.
PLAIN_SKIP = {"Fail", "_Fail", "LpError", "MediaError", "ProviderError", "_UsageError"}
VALUE_ERROR_MODULES = ("lp/lpc/cmd_spaces.py", "lp/lpc/cmd_note.py", "lp/lpc/spaces_import.py", "lp/lpc/spaces_api.py")
# lpc spaces / lpc note run every action through cmd_spaces.guarded -> fail -> classify (exception -> code, hint).
GUARDED_MODULES = VALUE_ERROR_MODULES
CLASSIFIER = ("lp/lpc/cmd_spaces.py", "classify")

# Exit codes that no raise produces: where they come from instead.
NOT_RAISED = {
    "ok": "no error",
    "interrupted": "set by the router when Ctrl-C stops a command, in lp/lpc/out.py run",
}

# Calls that only pass their first argument through (the message text is that argument).
WRAPPERS = {"lpc_words", "hide", "scrub", "_redact", "redact", "term_safe", "str", "shown_arg", "_scrub", "clean_usage",
            "_clean", "repr", "safe", "_safe", "_short", "short"}
_PCT = re.compile(r"%(\([^)]*\))?[-#0 +]*(\*|\d+)?(\.(\*|\d+))?[hlL]?([diouxXeEfFgGcrsa%])")
MAX_ALTS = 4


# ------------------------------------------------------------------ rendering message templates
def _pname(node):
    """A short {name} for a value in a message."""
    if isinstance(node, ast.Name):
        n = node.id
    elif isinstance(node, ast.Attribute):
        n = node.attr
    elif isinstance(node, ast.Call):
        f = node.func
        fn = f.id if isinstance(f, ast.Name) else (f.attr if isinstance(f, ast.Attribute) else "")
        if fn in WRAPPERS and node.args:
            return _pname(node.args[0])
        n = fn or "value"
    elif isinstance(node, ast.Subscript):
        n = _pname(node.value)
    elif isinstance(node, ast.Starred):
        n = _pname(node.value)
    else:
        n = "value"
    n = n.strip("_") or "value"
    return n


def _stringy(node, consts=()):
    """Is this + / % expression string building (a literal string, or a module string constant, on its far left)?"""
    while isinstance(node, ast.BinOp):
        node = node.left
    return (isinstance(node, (ast.JoinedStr,)) or (isinstance(node, ast.Constant) and isinstance(node.value, str))
            or (isinstance(node, ast.Name) and node.id in consts))


def _product(parts):
    alts = [""]
    for p in parts:
        alts = [a + b for a in alts for b in p][:MAX_ALTS]
    return alts


class Renderer:
    def __init__(self, consts):
        self.consts = consts          # module-level NAME -> str

    def text(self, node):
        """Message alternatives (list of str) for an expression."""
        if node is None:
            return [""]
        if isinstance(node, ast.Constant):
            return [node.value] if isinstance(node.value, str) else ["{value}"]
        if isinstance(node, ast.JoinedStr):
            parts = []
            for v in node.values:
                if isinstance(v, ast.Constant):
                    parts.append([str(v.value)])
                elif isinstance(v, ast.FormattedValue):
                    parts.append(self._value(v.value))
            return _product(parts)
        if isinstance(node, ast.BinOp) and not _stringy(node, self.consts):
            return ["{%s}" % _pname(node)]
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return _product([self.text(node.left), self.text(node.right)])
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
            lefts = self.text(node.left)
            r = node.right
            if isinstance(r, ast.Tuple):
                vals = list(r.elts)
            elif isinstance(r, ast.Dict):
                vals = r
            else:
                vals = [r]
            return [self._pct(s, vals) for s in lefts][:MAX_ALTS]
        if isinstance(node, ast.IfExp):
            return (self.text(node.body) + self.text(node.orelse))[:MAX_ALTS]
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Attribute) and f.attr == "format":
                return [self._fmt(s, node.args) for s in self.text(f.value)][:MAX_ALTS]
            fn = f.id if isinstance(f, ast.Name) else (f.attr if isinstance(f, ast.Attribute) else "")
            if fn in WRAPPERS and node.args and fn not in ("str", "repr", "shown_arg"):
                return self.text(node.args[0])
            return self._value(node)
        if isinstance(node, ast.Name) and node.id in self.consts:
            return [self.consts[node.id]]
        return self._value(node)

    def _value(self, node):
        """A value inside a message: a literal string stays text, a module constant its text, anything else {name}."""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return [node.value]
        if isinstance(node, ast.Name) and node.id in self.consts:
            return [self.consts[node.id]]
        if isinstance(node, (ast.JoinedStr, ast.IfExp)) or (isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mod))
                                                             and _stringy(node, self.consts)):
            return self.text(node)
        return ["{%s}" % _pname(node)]

    def _pct(self, s, vals):
        it = iter(vals) if isinstance(vals, list) else None

        def sub(m):
            if m.group(5) == "%":
                return "%"
            if m.group(1):                         # %(name)s
                return "{%s}" % m.group(1)[1:-1]
            if it is None:
                return "{value}"
            v = next(it, None)
            if v is None:
                return "{value}"
            return self._value(v)[0]
        return _PCT.sub(sub, s)

    def _fmt(self, s, args):
        it = iter(args)
        return re.sub(r"\{(\d*)\}", lambda m: (self._value(args[int(m.group(1))])[0] if m.group(1) and int(m.group(1)) < len(args)
                                               else (self._value(next(it))[0] if not m.group(1) and args else "{value}")), s)


# ------------------------------------------------------------------ scanning
def _callee(node):
    """('out', 'Fail') for out.Fail(...), (None, 'LpError') for LpError(...)."""
    f = node.func
    if isinstance(f, ast.Name):
        return None, f.id
    if isinstance(f, ast.Attribute):
        base = f.value.id if isinstance(f.value, ast.Name) else None
        return base, f.attr
    return None, None


def _module_consts(tree):
    consts, ints = {}, {}
    r = Renderer({})
    for st in tree.body:
        if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name):
            v = st.value
            name = st.targets[0].id
            if isinstance(v, ast.Constant) and isinstance(v.value, int) and not isinstance(v.value, bool):
                ints[name] = v.value
            elif isinstance(v, (ast.Constant, ast.JoinedStr)) or (isinstance(v, ast.BinOp) and _stringy(v)):
                alts = r.text(v) if not (isinstance(v, ast.Constant) and not isinstance(v.value, str)) else []
                if alts and isinstance(alts[0], str) and not (isinstance(v, ast.Constant) and not isinstance(v.value, str)):
                    consts[name] = alts[0]
    return consts, ints


def _literal_assign(path, name):
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read(), path)
    for st in tree.body:
        if isinstance(st, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in st.targets):
            return ast.literal_eval(st.value)
    raise KeyError("%s not found in %s" % (name, path))


class _Subst(ast.NodeTransformer):
    def __init__(self, mapping):
        self.mapping = mapping

    def visit_Name(self, node):
        if node.id in self.mapping:
            return copy.deepcopy(self.mapping[node.id])
        return node


def _eval_chain(node, msg):
    """Evaluate `"a" if ("x" in msg or "y" in msg.lower()) else ...` for a message template; None when it cannot."""
    while isinstance(node, ast.IfExp):
        t = _eval_test(node.test, msg)
        if t is None:
            return None
        node = node.body if t else node.orelse
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _eval_test(t, msg):
    if isinstance(t, ast.BoolOp):
        vals = [_eval_test(v, msg) for v in t.values]
        if None in vals:
            return None
        return any(vals) if isinstance(t.op, ast.Or) else all(vals)
    if isinstance(t, ast.Compare) and len(t.ops) == 1 and isinstance(t.ops[0], (ast.In, ast.NotIn)):
        left, right = t.left, t.comparators[0]
        if not (isinstance(left, ast.Constant) and isinstance(left.value, str)):
            return None
        hay = msg
        if isinstance(right, ast.Call) and isinstance(right.func, ast.Attribute) and right.func.attr == "lower":
            hay = msg.lower()
        elif not isinstance(right, ast.Name):
            return None
        r = left.value in hay
        return r if isinstance(t.ops[0], ast.In) else not r
    return None


class Scanner:
    def __init__(self, root=ROOT):
        self.root = root
        self.out = gen_exit_codes.load_out(os.path.join(root, "lp", "lpc", "out.py"))
        contract = os.path.join(root, "lp", "mediaprov", "contract.py")
        self.media_exit = _literal_assign(contract, "EXIT_FOR")
        self.media_hints = _literal_assign(contract, "HINTS")
        self.media_codes = _literal_assign(contract, "CODES")
        self.kling = _literal_assign(contract, "_KLING")
        self.gpu_map = _literal_assign(os.path.join(root, "lp", "lpc", "cmd_gpu.py"), "_MAP")
        self.rows = []
        self.passthrough = 0
        self.files = []
        for d in SCAN_DIRS:
            base = os.path.join(root, *d.split("/"))
            for name in sorted(os.listdir(base)):
                if name.endswith(".py"):
                    self.files.append(d + "/" + name)
        self.lp_classes = self._lp_error_classes()
        self.plain = self._plain_classes()
        self.classify = self._read_classifier()
        self.catchers = self._catchers()
        self.uncaught = []
        self.inside = 0

    def _plain_classes(self):
        """Exception subclasses (directly) in lp/lpc that are not lpc's Fail or lp's LpError family."""
        out = set()
        for rel in self.files:
            if not rel.startswith("lp/lpc/"):
                continue
            for node in ast.walk(self._tree(rel)):
                if isinstance(node, ast.ClassDef) and node.name not in PLAIN_SKIP and node.name not in self.lp_classes:
                    if any(isinstance(b, ast.Name) and b.id == "Exception" for b in node.bases):
                        out.add(node.name)
        return out

    def _read_classifier(self):
        """cmd_spaces.classify: [(class names, code, hint)], default code. Read from its isinstance() ifs."""
        rel, fname = CLASSIFIER
        rules, default = [], "error"
        if not os.path.isfile(os.path.join(self.root, *rel.split("/"))):
            return rules, default
        for fn in ast.walk(self._tree(rel)):
            if not (isinstance(fn, ast.FunctionDef) and fn.name == fname):
                continue
            for st in fn.body:
                if isinstance(st, ast.If) and st.body and isinstance(st.body[0], ast.Return):
                    ret = st.body[0].value
                    names = set()
                    for c in ast.walk(st.test):
                        if isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and c.func.id == "isinstance" and len(c.args) == 2:
                            t = c.args[1]
                            for e in (t.elts if isinstance(t, ast.Tuple) else [t]):
                                names.add(e.id if isinstance(e, ast.Name) else getattr(e, "attr", ""))
                    if isinstance(ret, ast.Tuple) and ret.elts and isinstance(ret.elts[0], ast.Constant):
                        hint = ret.elts[1].value if len(ret.elts) > 1 and isinstance(ret.elts[1], ast.Constant) else None
                        if isinstance(st.test, ast.BoolOp):      # isinstance(...) or str(e).startswith(...): not by class alone
                            names = set()
                        rules.append((names, ret.elts[0].value, hint))
                elif isinstance(st, ast.Return) and isinstance(st.value, ast.Tuple) and isinstance(st.value.elts[0], ast.Constant):
                    default = st.value.elts[0].value
        return rules, default

    def classified(self, cls):
        rules, default = self.classify
        for names, code, hint in rules:
            if cls in names:
                return code, hint
        return default, None

    @staticmethod
    def _handler_types(h):
        t = h.type
        if t is None:
            return set()
        return {e.id if isinstance(e, ast.Name) else getattr(e, "attr", "") for e in (t.elts if isinstance(t, ast.Tuple) else [t])}

    def _catchers(self):
        """class -> [(command, code or a classifier function, hint)]: every `except X as e` that shows str(e) through Fail."""
        found = {}
        self.wrapped = set()                       # caught and shown inside another message (that message has the row)
        for rel in self.files:
            tree = self._tree(rel)
            funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
            for h in ast.walk(tree):
                if not (isinstance(h, ast.ExceptHandler) and h.name):
                    continue
                types = self._handler_types(h) & self.plain
                if not types:
                    continue
                body = ast.Module(body=h.body, type_ignores=[])
                if any(isinstance(n, (ast.JoinedStr, ast.BinOp)) and any(isinstance(m, ast.Name) and m.id == h.name
                                                                          for m in ast.walk(n)) for n in ast.walk(body)):
                    self.wrapped.update(types)     # `"... (%s)" % e`: the text goes into another message
                for node in ast.walk(body):
                    got = None
                    if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call) and _callee(node.exc)[1] == "Fail":
                        msg = self._arg(node.exc, 1, "message")
                        if msg is not None and not self._is_text_of(msg, h.name) and any(
                                isinstance(n, ast.Name) and n.id == h.name for n in ast.walk(msg)):
                            self.wrapped.update(types)
                        elif self._is_text_of(msg, h.name):
                            codes = self._codes(self._arg(node.exc, 0, "code"), None)
                            hint = self._arg(node.exc, 2, "hint")
                            got = [(c, hint.value if isinstance(hint, ast.Constant) else None) for c in codes]
                    elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in funcs and node.args
                          and isinstance(node.args[0], ast.Name) and node.args[0].id == h.name):
                        clf = self._msg_classifier(funcs[node.func.id])
                        if clf:
                            got = [(clf, None)]
                    for code, hint in got or ():
                        for t in types:
                            found.setdefault(t, []).append((self.command(rel), code, hint))
        return found

    @staticmethod
    def _is_text_of(node, name):
        return ((isinstance(node, ast.Name) and node.id == name) or
                (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "str" and node.args
                 and isinstance(node.args[0], ast.Name) and node.args[0].id == name))

    def _msg_classifier(self, fn):
        """A function like share._fail: `code = ("conflict" if "..." in msg else ...)` then raise Fail(code, msg)."""
        assigns = {}
        for st in ast.walk(fn):
            if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name):
                assigns[st.targets[0].id] = st.value
        for node in ast.walk(fn):
            if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call) and _callee(node.exc)[1] == "Fail":
                c = self._arg(node.exc, 0, "code")
                if isinstance(c, ast.Name) and isinstance(assigns.get(c.id), ast.IfExp):
                    chain = assigns[c.id]
                    return lambda msg, chain=chain: _eval_chain(chain, msg)
        return None

    # which classes are LpError subclasses (by name, across the scanned files)
    def _lp_error_classes(self):
        bases = {}
        for rel in self.files:
            for node in ast.walk(self._tree(rel)):
                if isinstance(node, ast.ClassDef):
                    bases.setdefault(node.name, set()).update(
                        b.id if isinstance(b, ast.Name) else (b.attr if isinstance(b, ast.Attribute) else "") for b in node.bases)
        known = {"LpError"}
        changed = True
        while changed:
            changed = False
            for name, bs in bases.items():
                if name not in known and bs & known and name not in ("ProviderError",):
                    known.add(name)
                    changed = True
        return known

    def _tree(self, rel):
        with open(os.path.join(self.root, *rel.split("/")), encoding="utf-8") as f:
            return ast.parse(f.read(), rel)

    def command(self, rel):
        if rel in MODULE_COMMAND:
            return MODULE_COMMAND[rel]
        d, name = rel.rsplit("/", 1)
        stem = name[:-3]
        if d == "lp/lpc" and stem.startswith("cmd_"):
            return "lpc " + stem[4:].replace("_", "-")
        if d == "lp/mediaprov":
            return "lpc gen (own key: %s)" % stem if stem not in ("contract", "registry", "__main__", "__init__") else "lpc gen"
        if d == "lp/gpuprov":
            return "lpc gpu (provider: %s)" % stem if stem not in ("bridge", "__init__") else "lpc gpu"
        return "lpc (%s)" % stem

    def kind(self, rel, call, local_classes):
        base, name = _callee(call)
        if name is None:
            return None
        if name == "Fail" or (name == "_Fail" and "_Fail" in local_classes):
            return "fail"
        if name == "MediaError":
            return "media"
        if name == "ProviderError" and rel.startswith("lp/mediaprov/"):
            return "media"
        if name in self.lp_classes and (base is None or base in ("util", "spaces", "_util", "lp")):
            return "lp"
        if name in self.plain and base is None:
            return "plain"
        if name == "ValueError" and base is None and rel in VALUE_ERROR_MODULES:
            return "plain"
        return None

    def scan(self):
        for rel in self.files:
            self._scan_file(rel)
        return self

    def _scan_file(self, rel):
        tree = self._tree(rel)
        consts, ints = _module_consts(tree)
        rend = Renderer(consts)
        local_classes = {n.name for n in ast.walk(tree) if isinstance(n, ast.ClassDef)}
        # helpers: a function whose return/raise builds an error from its parameters
        helpers = {}
        funcs = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        for fn in funcs:
            params = [a.arg for a in fn.args.args]
            if not params or fn.name in ("__init__",):
                continue
            for st in ast.walk(fn):                # a helper RETURNS the error for its caller to raise
                v = st.value if isinstance(st, ast.Return) else None
                if isinstance(v, ast.Call) and self.kind(rel, v, local_classes):
                    used = {n.id for n in ast.walk(v) if isinstance(n, ast.Name)}
                    if used & set(params) and fn.name not in helpers:
                        helpers[fn.name] = (fn, params, v)
        owner = {}
        for fn in funcs:
            for n in ast.walk(fn):
                owner.setdefault(id(n), fn.name)
        for node in ast.walk(tree):
            if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
                call = node.exc
            elif isinstance(node, ast.Return) and isinstance(node.value, ast.Call):
                call = node.value
            else:
                continue
            where = owner.get(id(node), "<module>")
            k = self.kind(rel, call, local_classes)
            if k:
                if where in helpers and helpers[where][2] is call:
                    continue                       # the helper's own template: shown at its call sites instead
                self._row(rel, where, k, call, rend, ints)
                continue
            _b, fname = _callee(call)
            if fname in helpers and isinstance(call.func, ast.Name):
                fn, params, inner = helpers[fname]
                mapping = {}
                for p, a in zip(params, call.args):
                    mapping[p] = a
                for kw in call.keywords:
                    if kw.arg in params:
                        mapping[kw.arg] = kw.value
                defaults = fn.args.defaults
                for p, dflt in zip(params[len(params) - len(defaults):], defaults):
                    mapping.setdefault(p, dflt)
                built = _Subst(mapping).visit(copy.deepcopy(inner))
                self._row(rel, where, self.kind(rel, inner, local_classes), built, rend, ints)

    def _arg(self, call, pos, kw):
        for k in call.keywords:
            if k.arg == kw:
                return k.value
        if len(call.args) > pos and not isinstance(call.args[pos], ast.Starred):
            return call.args[pos]
        return None

    def _codes(self, node, rend):
        if node is None:
            return [None]
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return [node.value]
        if isinstance(node, ast.IfExp):
            return self._codes(node.body, rend) + self._codes(node.orelse, rend)
        return [None]

    def _row(self, rel, where, kind, call, rend, ints):
        cls = _callee(call)[1]
        if kind == "fail":
            codes = self._codes(self._arg(call, 0, "code"), rend)
            msg_node, hint_node = self._arg(call, 1, "message"), self._arg(call, 2, "hint")
            exits = [c if c in self.out.CODE else (VARIES if c is None else "error") for c in codes]
            mcodes = [None] * len(exits)
        elif kind == "media":
            mc = self._codes(self._arg(call, 0, "code"), rend)
            if rel.endswith("/kling.py"):
                mc = [self.kling.get(c, "provider") if c else None for c in mc]
            mcodes = [c if c in self.media_codes else (None if c is None else "provider") for c in mc]
            exits = [self.media_exit[c][0] if c else VARIES for c in mcodes]
            msg_node, hint_node = self._arg(call, 1, "message"), None
            for k in call.keywords:
                if k.arg == "hint":
                    hint_node = k.value
        elif kind == "plain":
            self._plain_rows(rel, where, call, rend, cls)
            return
        else:  # lp
            msg_node, hint_node = self._arg(call, 0, "msg"), None
            code_node = self._arg(call, 1, "code")
            num = None
            if isinstance(code_node, ast.Constant) and isinstance(code_node.value, int):
                num = code_node.value
            elif isinstance(code_node, ast.Name) and code_node.id in ints:
                num = ints[code_node.id]
            if cls in SUBCLASS_EXIT:
                name = SUBCLASS_EXIT[cls]
            elif num is None:
                name = "error"
            elif rel.startswith("lp/gpuprov/"):
                name = self.gpu_map.get(num, "error")
            else:
                name = self.out.NAME.get(num, "error")
            exits, mcodes = [name], [None]
        msgs = rend.text(msg_node) if msg_node is not None else ["{message}"]
        hints = rend.text(hint_node) if hint_node is not None else [None]
        for i, ex in enumerate(exits):
            for msg in msgs:
                msg = " ".join(str(msg).split())
                if len(re.sub(r"\{[^{}]*\}", "", msg).strip(" :.,()'\"")) < 3 or not re.search(r"[A-Za-z]{2}", re.sub(r"\{[^{}]*\}", "", msg)):
                    self.passthrough += 1          # the text of another error, passed on
                    continue
                fix, given = hints[0], hints[0] is not None
                if fix is None and kind == "media" and mcodes[i]:
                    fix, given = self._media_hint(mcodes[i], rel), True
                if fix is None and kind == "lp" and rel in GUARDED_MODULES + ("lp/lpc/spaces.py",):
                    fix = self.classified(cls)[1]
                    given = fix is not None
                if fix is None:
                    fix = CLASS_FIXES.get(cls) or _message_fix(msg) or self._exit_fix(ex, rel)
                self._add(rel, where, msg, ex, fix, given, kind, cls)

    def _add(self, rel, where, msg, ex, fix, given, kind, cls, via=()):
        fix = " ".join(self.out.lpc_words(fix).split())
        self.rows.append({"command": self.command(rel), "message": self.out.lpc_words(msg), "exit": ex,
                          "code": self.out.CODE.get(ex, -1), "fix": fix, "hint": bool(given), "kind": kind,
                          "via": sorted(set(via)), "where": "%s %s()" % (rel, where) if where != "<module>" else rel, "class": cls})

    def _plain_rows(self, rel, where, call, rend, cls):
        """A plain exception: one row per exit code its catchers give it (the commands that show it in `via`)."""
        msg_node = self._arg(call, 0, "msg")
        msgs = rend.text(msg_node) if msg_node is not None else ["{message}"]
        if rel in GUARDED_MODULES:
            code, hint = self.classified(cls)
            catchers = [(self.command(rel), code, hint)]
        else:
            catchers = self.catchers.get(cls, [])
        for msg in msgs:
            msg = " ".join(str(msg).split())
            if len(re.sub(r"\{[^{}]*\}", "", msg).strip(" :.,()'\"")) < 3 or not re.search(r"[A-Za-z]{2}", re.sub(r"\{[^{}]*\}", "", msg)):
                self.passthrough += 1
                continue
            if not catchers and cls in self.wrapped:
                self.inside += 1
                continue
            if not catchers:
                self.uncaught.append("%s %s: %s" % (rel, cls, msg))
                continue
            groups = {}
            for cmd, code, hint in catchers:
                ex = code(msg) if callable(code) else code
                ex = ex if ex in self.out.CODE else (VARIES if ex is None else "error")
                groups.setdefault((ex, hint), []).append(cmd)
            for (ex, hint), cmds in sorted(groups.items(), key=lambda kv: (self.out.CODE.get(kv[0][0], 99), kv[0][1] or "")):
                fix = hint or _message_fix(msg) or self._exit_fix(ex, rel)
                via = [c for c in cmds if c != self.command(rel)]
                self._add(rel, where, msg, ex, fix, hint is not None, "plain", cls, via)

    def _exit_fix(self, ex, rel):
        cmd = self.command(rel)
        if ex == "usage" and re.fullmatch(r"lpc [a-z-]+", cmd):
            return "check the command: %s --help, or lpc agent-help" % cmd
        return EXIT_FIXES[ex]

    def _media_hint(self, mcode, rel):
        stem = rel.rsplit("/", 1)[1][:-3]
        if stem in ("contract", "registry", "__main__", "__init__"):
            label, provider = "the provider", "<provider>"
        else:
            label = provider = stem
        return self.media_hints[mcode].format(label=label, provider=provider, keys="the provider's key", key0="<provider>")

    def catalog(self):
        """Rows merged: one per (command, message, exit, fix); where lists every site."""
        merged = {}
        for r in self.rows:
            key = (r["command"], r["message"], r["exit"], r["fix"], tuple(r["via"]))
            if key in merged:
                if r["where"] not in merged[key]["where"]:
                    merged[key]["where"].append(r["where"])
            else:
                merged[key] = dict(r, where=[r["where"]])
        return sorted(merged.values(), key=lambda r: (r["command"], r["code"], r["message"].lower(), r["fix"]))


# ------------------------------------------------------------------ the page
def _cell(s):
    s = str(s).replace("|", "\\|")
    tick = "``" if "`" in s else "`"
    pad = " " if tick == "``" else ""
    return "%s%s%s%s%s" % (tick, pad, s, pad, tick)


def _plain(s):
    return str(s).replace("|", "\\|").replace("<", "&lt;").replace(">", "&gt;")


def _fix_cell(r):
    """The command's own error.hint as is; this page's suggestion (never in error.hint) in italics."""
    t = _plain(r["fix"])
    return t if r["hint"] else "*%s*" % t.replace("*", "\\*")


def _exit_cell(r):
    ex = "`%s` %d" % (r["exit"], r["code"]) if r["exit"] != VARIES else "`varies`"
    return ex + (" (%s)" % ", ".join(r["via"]) if r["via"] else "")


def render(root=ROOT):
    sc = Scanner(root).scan()
    rows = sc.catalog()
    out = sc.out
    by_exit = {}
    for r in rows:
        by_exit[r["exit"]] = by_exit.get(r["exit"], 0) + 1
    lines = [
        "# lpc error catalog",
        "",
        "<!-- Generated by docs/lpc/tools/gen_errors.py from the raise sites in lp/lpc, lp/mediaprov and lp/gpuprov.",
        "     Do not edit by hand: run `python docs/lpc/tools/gen_errors.py --write`. tests/test_docs_lpc_errors.py fails on drift. -->",
        "",
        "Every error message lpc can print, with the exit code it ends with and how to fix it. A message is a template:",
        "`{name}` stands for a value filled in at run time (a path, a provider, the server's own words). With `--json` the",
        "same message is `error.message` and the exit name is `error.code`. A fix in plain text is the command's own `error.hint`;",
        "a fix in *italics* is this page's suggestion and does not appear in `error.hint`. When a message can end with more",
        "than one exit code, each is on its own line, with the commands that show it that way in brackets.",
        "The exit codes are explained in [exit-codes.md](exit-codes.md); symptoms without an error message are in",
        "[troubleshooting.md](troubleshooting.md).",
        "",
        "## By exit code",
        "",
        "| Code | Name | Messages | Meaning |",
        "|---:|---|---:|---|",
    ]
    for name, (code, meaning) in out.EXIT.items():
        n = by_exit.get(name, 0)
        lines.append("| %d | `%s` | %s | %s |" % (code, name, n if n or name not in NOT_RAISED else "-",
                                                  meaning if name not in NOT_RAISED else "%s (%s)" % (meaning, NOT_RAISED[name])))
    if by_exit.get(VARIES):
        lines.append("| - | `varies` | %d | decided at run time (the service's answer or the error passed on): see `error.code` |"
                     % by_exit[VARIES])
    lines += ["", "Messages from a usage error in the argument parser itself (`unrecognized arguments`, `invalid choice`)",
              "also exit %d (`usage`). %d more raise sites pass another error's text on unchanged; they keep that error's"
              % (out.CODE["usage"], sc.passthrough),
              "exit code and are not listed. %d are only ever shown inside another message, where they are its `{e}`." % sc.inside,
              ""]
    cmds = []
    for r in rows:
        if r["command"] not in cmds:
            cmds.append(r["command"])
    lines += ["## Commands", ""]
    for c in cmds:
        anchor = re.sub(r"[^a-z0-9 _-]", "", c.lower()).replace(" ", "-")
        lines.append("- [%s](#%s) (%d)" % (c, anchor, len({r["message"] for r in rows if r["command"] == c})))
    for c in cmds:
        lines += ["", "## %s" % c, "", "| Message | Exit | Fix | Where |", "|---|---|---|---|"]
        same = {}                                  # one table row per message; its exit codes one per line
        for r in rows:
            if r["command"] == c:
                same.setdefault(r["message"], []).append(r)
        for msg, rs in same.items():
            where = []
            for r in rs:
                where += [w for w in r["where"] if w not in where]
            lines.append("| %s | %s | %s | %s |" % (_cell(msg), "<br>".join(_exit_cell(r) for r in rs),
                                                       "<br>".join(_fix_cell(r) for r in rs),
                                                       "<br>".join("`%s`" % w for w in where)))
    return "\n".join(lines) + "\n", rows


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--write", action="store_true")
    g.add_argument("--check", action="store_true")
    g.add_argument("--json", action="store_true")
    ap.add_argument("--root", default=ROOT)
    a = ap.parse_args(argv)
    root = os.path.abspath(a.root)
    page, rows = render(root)
    path = os.path.join(root, *PAGE_REL.split("/"))
    if a.json:
        sys.stdout.write(json.dumps({"ok": True, "rows": rows}, indent=1) + "\n")
        return 0
    if a.write:
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(page)
        print("wrote", PAGE_REL)
        return 0
    if a.check:
        try:
            with open(path, encoding="utf-8") as f:
                cur = f.read()
        except OSError:
            cur = ""
        if cur != page:
            print("%s is out of date: run python docs/lpc/tools/gen_errors.py --write" % PAGE_REL, file=sys.stderr)
            return 1
        return 0
    sys.stdout.write(page)
    return 0


if __name__ == "__main__":
    sys.exit(main())
