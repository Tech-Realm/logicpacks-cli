"""lpc as an MCP server (stdio): one tool per `lpc` command, built from lp/lpc/spec.py (the same table behind
`lpc agent-help` and llms.txt), so the tool list cannot drift from the router.

  python -m lp.lpcmcp            serve newline-delimited JSON-RPC 2.0 on stdin/stdout (the framing of lp/mcp.py)
  python -m lp.lpcmcp --list     print the tool list as JSON and exit

Each tools/call runs `lpc <command> [subcommand] [args...] --json --no-open --no-input` as a subprocess and returns its
stdout JSON. Rules:
  * --yes is never added on its own. A command that needs a confirm exits 5 (needs_confirm); the tool result then tells
    the agent to ask the person, and only a rerun with "yes": true (after the person said yes) passes --yes.
    LPC_YES is removed from the child's environment so an inherited setting cannot confirm for the person.
  * Secrets never travel through MCP: an argument lp.scan's rules call a key or token, or a secret option (--token,
    --password, --api-key, ...) with a value, is refused before anything runs. Ordinary ids and names (note slugs,
    UUIDs, git SHAs, job ids) pass: there is no "looks random" guess here. stdin is closed (so --token-stdin cannot read
    anything); everything returned is passed through lp.scan's redaction.
  * A bare `--` ends lpc's own options: the words after it belong to the remote command (`lpc gpu -- COMMAND`), so the
    flags this server adds go before it, and the --yes / secret-option checks stop there (the key rules still apply).
  * A timeout stops the whole process group (lpc and whatever it started: ssh, servers), TERM first so lpc can clean up
    (a GPU rental is stopped by lpc's own interrupt handling), KILL after a grace period. gpu and gen get longer defaults.
  * `spaces serve` (a foreground server) and `gpu ssh` (an interactive terminal) are not offered: they never end.
  * The command is `python -m lp.lpc` with this interpreter (works even when CUPS' /usr/sbin/lpc is first in PATH);
    LPC_MCP_CMD (a shell-style command line) overrides it, for tests and custom installs.

WIRING (not done here; owners M0 / M14b):
  1. M0: add "mcp" to COMMANDS in lp/lpc/main.py and a module lp/lpc/cmd_mcp.py containing
         from lp.lpcmcp import SPEC, main  # noqa: F401
     (the router calls cmd_mcp.main(argv); SPEC documents it for agent-help).
  2. M14b: run `python -m lp.lpc.cmd_agent_help --write` and commit lp/lpc/llms.txt + AGENTS-snippet.md. The llms.txt
     "Driving lpc from an agent" list gains one line:
         - `lpc mcp` serves every lpc command as an MCP tool over stdio (add it to your MCP client as `lpc mcp`).
  3. Client config example:  {"mcpServers": {"lpc": {"command": "lpc", "args": ["mcp"]}}}
"""
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time

from . import __version__
from . import mcp as mcpproto   # import only: protocol versions and the framing conventions of `lp mcp`

SERVER_NAME = "lpc"
SKIP = ("tool", "mcp")                 # `lpc tool` speaks its own stdin protocol; `lpc mcp` is this server
SKIP_SUBS = {"spaces": {"serve": "runs the Spaces page server in the foreground; the hub starts it when needed"},
             "gpu": {"ssh": "an interactive terminal on a rental; use -- COMMAND in args to run one command"}}
READ_ONLY = ("version", "whoami", "credits", "doctor", "agent-help")
READ_ONLY_SUBS = {"spaces": ("ls", "search", "import-check"), "note": ("ls", "read", "search"), "gpu": ("ls", "prices"),
                  "connect": ("ls",), "keys": ("own ls", "own providers"),
                  "mail": ("accounts", "folders", "ls", "read", "search", "drafts", "tools", "presets")}
DEFAULT_TIMEOUT = 120
TIMEOUTS = {"gpu": 1800, "gen": 900, "deploy": 600, "push": 600, "update": 600, "init": 300, "login": 300}
MAX_TIMEOUT = 7200
KILL_GRACE = 10
OUT_CAP = 200000
SECRET_OPTS = re.compile(r"^--?(token|password|passwd|pass|secret|api[-_]?key|key|auth|cookie|bearer|private[-_]?key)$", re.I)
CONFIRM_FLAGS = ("--yes", "-y")
SHORT_CLUSTER = re.compile(r"^-[A-Za-z]{2,}$")   # -fy: combined short flags
FORCED = ("--json", "--no-open", "--no-input")

SPEC = {
    "summary": "serve every lpc command as an MCP tool over stdio, for any MCP client",
    "usage": "lpc mcp [--list]",
    "args": [],
    "options": [{"flag": "--list", "help": "print the tool list as JSON and exit"}],
    "json": {"tools": "the MCP tool list (with --list)"},
    "exits": ["ok", "error", "usage"],
    "prompts": None,
    "destructive": False,
    "example": "lpc mcp --list",
}

INSTRUCTIONS = (
    "LogicPacks lpc on this computer. Each tool runs one `lpc` command with --json and returns its JSON. "
    "Put the subcommand in `subcommand` and the rest (positionals and options, one word per item) in `args`. "
    "When a result says needs_confirm, ask the person in plain words what will happen; only if they say yes, "
    "call the same tool again with \"yes\": true. Never pass keys, tokens or passwords: tell the person to run "
    "`lpc keys own add` or `lpc connect` in their own terminal instead.")


class ToolError(Exception):
    pass


# ---------------------------------------------------------------- tools from the spec

def tool_name(cmd):
    return "lpc_" + re.sub(r"[^A-Za-z0-9_]", "_", cmd)


def _schema():
    from .lpc import spec
    return spec.schema()


def _description(cmd, c, ro_subs=(), skipped=None):
    skipped = skipped or {}
    L = [c.get("summary") or "", "Usage: %s" % c.get("usage", "")]
    if c.get("options"):
        L.append("Options: " + "; ".join("%s %s" % (o.get("flag", ""), o.get("help", "")) for o in c["options"]))
    if c.get("json"):
        L.append("JSON fields: " + ", ".join(c["json"]))
    if c.get("prompts"):
        L.append("Confirms: %s. It returns needs_confirm first: ask the person, then rerun with yes=true." % c["prompts"])
    if c.get("example"):
        L.append("Example: %s" % c["example"])
    if ro_subs:
        L.append("Read-only subcommands: %s." % ", ".join(ro_subs))
    for sub, why in sorted(skipped.items()):
        L.append("Not over MCP: %s %s (%s)." % (cmd, sub, why))
    L.append("Default timeout %d s." % TIMEOUTS.get(cmd, DEFAULT_TIMEOUT))
    return "\n".join(x for x in L if x)


def build_tools(schema=None):
    """(tools list, {tool name: (command, subcommands, destructive)})."""
    s = schema or _schema()
    tools, index = [], {}
    for cmd, c in s.get("commands", {}).items():
        if cmd in SKIP:
            continue
        skipped = SKIP_SUBS.get(cmd, {})
        subs = [k for k in (c.get("subcommands") or {}) if k not in skipped]
        ro_subs = [k for k in READ_ONLY_SUBS.get(cmd, ()) if k in subs]
        destructive = bool(c.get("destructive"))
        props = {
            "args": {"type": "array", "items": {"type": "string"},
                     "description": "positionals and options after the command, one word per item (no secrets)"},
            "cwd": {"type": "string", "description": "folder to run in (default: the server's folder)"},
            "yes": {"type": "boolean",
                    "description": "pass --yes. Only after the person explicitly approved this exact action"
                                   + (" (this command can cost money or delete things)" if destructive else "")},
            "timeout": {"type": "integer", "minimum": 1, "maximum": MAX_TIMEOUT,
                        "description": "seconds before the command and everything it started are stopped "
                                       "(default %d)" % TIMEOUTS.get(cmd, DEFAULT_TIMEOUT)},
        }
        if subs:
            props["subcommand"] = {"type": "string", "enum": subs, "description": "subcommand"}
        ro = cmd in READ_ONLY
        tools.append({
            "name": tool_name(cmd),
            "title": "lpc " + cmd,
            "description": _description(cmd, c, ro_subs, skipped),
            "inputSchema": {"type": "object", "properties": props, "required": [], "additionalProperties": False},
            "annotations": {"title": "lpc " + cmd, "readOnlyHint": ro, "destructiveHint": destructive,
                            "openWorldHint": not ro},
        })
        index[tool_name(cmd)] = (cmd, subs, destructive)
    return tools, index


_CACHE = {}


def tools():
    if "t" not in _CACHE:
        _CACHE["t"] = build_tools()
    return _CACHE["t"]


# ---------------------------------------------------------------- running a command

def lpc_cmd():
    raw = os.environ.get("LPC_MCP_CMD", "").strip()
    if raw:
        if os.name != "nt":
            return shlex.split(raw)
        # posix=False keeps the quote marks: "C:\\Program Files\\lpc.exe" must lose them
        return [w[1:-1] if len(w) >= 2 and w[0] == w[-1] and w[0] in "\"'" else w for w in shlex.split(raw, posix=False)]
    return [sys.executable, "-m", "lp.lpc"]


def _is_secret(word):
    """lp.scan's key / token rules only. No entropy guess: slugs, UUIDs, SHAs and ids are ordinary words."""
    try:
        from . import scan
        return bool(scan.find_secrets(word))
    except Exception:
        return False


SECRET_HINT = ("secret values are never passed through MCP: ask the person to run this in their own terminal "
               "(e.g. `lpc keys own add PROVIDER` or `lpc connect NAME`)")


def check_args(args):
    """The argument words, cleaned: forced flags dropped, confirms and secrets refused (ToolError).
    After a bare `--` the words belong to the remote command: only lp.scan's key rules apply there."""
    if args is None:
        return []
    if not isinstance(args, list) or not all(isinstance(a, (str, int, float)) and not isinstance(a, bool) for a in args):
        raise ToolError("args must be a list of strings")
    words, prev_secret_opt, passthru = [], False, False
    for a in map(str, args):
        if "\x00" in a or "\n" in a:
            raise ToolError("arguments may not contain newlines or NUL")
        flag, _, val = a.partition("=") if a.startswith("-") else (a, "", "")
        if not passthru:
            if a == "--":
                passthru = True
                words.append(a)
                continue
            if a in CONFIRM_FLAGS or flag == "--yes" or (SHORT_CLUSTER.match(a) and "y" in a):
                raise ToolError("do not put --yes in args: ask the person, then call again with \"yes\": true")
            if a in FORCED:
                continue
            if prev_secret_opt and not a.startswith("-"):
                raise ToolError(SECRET_HINT)
            prev_secret_opt = bool(SECRET_OPTS.match(flag))
            if prev_secret_opt and val:
                raise ToolError(SECRET_HINT)
        for part in ([a, val] if val else [a]):
            if _is_secret(part):
                raise ToolError("an argument looks like a key or token; secrets are never passed through MCP. "
                                "Ask the person to store it with `lpc keys own add` or `lpc connect` in their terminal")
        words.append(a)
    return words


def with_flags(argv, flags):
    """flags inserted before the first bare `--` (after it, words go to the remote command)."""
    if "--" in argv:
        i = argv.index("--")
        return argv[:i] + list(flags) + argv[i:]
    return argv + list(flags)


def _redact(text):
    if not text:
        return text or ""
    try:
        from . import scan
        return scan.redact(text, repl="[hidden]")
    except Exception:
        return text


def _child_env():
    env = dict(os.environ)
    for k in ("LPC_YES", "LP_MCP_TOKEN", "LPC_MCP_CMD"):
        env.pop(k, None)
    env.update(LPC_JSON="1", LPC_NO_INPUT="1", LPC_NO_BROWSER="1", PYTHONIOENCODING="utf-8")
    return env


def _exit_name(code):
    try:
        from .lpc import out
        return out.NAME.get(code, "error")
    except Exception:
        return "error"


def _kill_tree(p):
    """TERM the whole group (lpc can clean up: stop a rental, close ssh), KILL it after KILL_GRACE seconds."""
    if os.name == "nt":
        try:
            p.send_signal(signal.CTRL_BREAK_EVENT)      # the new process group gets a Ctrl+Break
            p.wait(timeout=KILL_GRACE)
        except Exception:
            pass
        try:
            subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        except Exception:
            pass
        try:
            p.kill()
        except OSError:
            pass
        return
    for sig, wait in ((signal.SIGTERM, KILL_GRACE), (signal.SIGKILL, 0)):
        try:
            os.killpg(p.pid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            return
        if wait:
            try:
                p.wait(timeout=wait)
            except subprocess.TimeoutExpired:
                continue
            try:                                 # lpc ended: give its helpers the same grace, then KILL the rest
                os.killpg(p.pid, 0)
            except OSError:
                return
            time.sleep(min(2, wait))


def run_lpc(argv, cwd, t):
    """(returncode, stdout bytes, stderr bytes); raises subprocess.TimeoutExpired after stopping the process group."""
    kw = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    p = subprocess.Popen(argv, cwd=cwd, env=_child_env(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, **kw)
    try:
        so, se = p.communicate(timeout=t)
        return p.returncode, so, se
    except subprocess.TimeoutExpired:
        _kill_tree(p)
        try:
            p.communicate(timeout=5)            # a grandchild that survived may still hold the pipe: do not hang on it
        except Exception:
            for f in (p.stdout, p.stderr):
                try:
                    f.close()
                except Exception:
                    pass
        raise


def _usage(cmd, msg):
    data = {"ok": False, "command": cmd, "exit_code": 2,
            "error": {"code": "usage", "message": msg, "hint": "nothing was run; fix the arguments and call again"}}
    r = _result(data, True)
    r["content"][0]["text"] = "error: %s\n%s" % (msg, r["content"][0]["text"])
    return r


def call(name, arguments):
    """tools/call -> MCP result dict (a refused call has the same shape as an lpc failure: exit 2, code usage)."""
    _tools, index = tools()
    if name not in index:
        raise KeyError(name)
    try:
        return _call(name, index[name], arguments)
    except ToolError as e:
        return _usage(index[name][0], str(e))


def _call(name, entry, arguments):
    """tools/call -> MCP result dict."""
    cmd, subs, destructive = entry
    a = arguments if arguments is not None else {}
    if not isinstance(a, dict):
        raise ToolError("arguments must be an object")
    extra = set(a) - {"args", "cwd", "yes", "timeout", "subcommand"}
    if extra:
        raise ToolError("unknown argument %s" % ", ".join(sorted(extra)))
    argv = [cmd]
    sub = a.get("subcommand")
    if sub is not None:
        if not subs or sub not in subs:
            raise ToolError("subcommand must be one of %s" % (", ".join(subs) if subs else "(none for this command)"))
        argv += sub.split()
    argv += check_args(a.get("args"))
    yes = a.get("yes", False)
    if not isinstance(yes, bool):
        raise ToolError("yes must be true or false")
    argv = with_flags(argv, (["--yes"] if yes else []) + list(FORCED))
    t = a.get("timeout", TIMEOUTS.get(cmd, DEFAULT_TIMEOUT))
    if isinstance(t, bool) or not isinstance(t, int) or not 1 <= t <= MAX_TIMEOUT:
        raise ToolError("timeout must be a whole number of seconds from 1 to %d" % MAX_TIMEOUT)
    cwd = a.get("cwd")
    if cwd is not None:
        if not isinstance(cwd, str) or not os.path.isdir(os.path.expanduser(cwd)):
            raise ToolError("cwd must be an existing folder")
        cwd = os.path.abspath(os.path.expanduser(cwd))
    try:
        rc, so, se = run_lpc(lpc_cmd() + argv, cwd, t)
    except subprocess.TimeoutExpired:
        hint = "pass a larger timeout (up to %d)" % MAX_TIMEOUT
        if cmd == "gpu":
            hint += ("; a rental may still be running: call lpc_gpu with subcommand \"ls\", and ask the person "
                     "before calling it with subcommand \"stop\"")
        data = {"ok": False, "command": cmd, "exit_code": 11,
                "error": {"code": "timeout", "message": "lpc %s did not finish in %d s; it and everything it started "
                                                        "were stopped" % (cmd, t), "hint": hint}}
        return _result(data, True)
    except OSError as e:
        data = {"ok": False, "command": cmd, "exit_code": 9,
                "error": {"code": "missing_dependency", "message": "could not start lpc: %s" % e.strerror,
                          "hint": "install it with `pipx install logicpacks`, or set LPC_MCP_CMD"}}
        return _result(data, True)
    stdout = _redact(so.decode("utf-8", "replace")).strip()
    stderr = _redact(se.decode("utf-8", "replace")[-4000:]).strip()
    truncated = len(stdout) > OUT_CAP
    data = None
    if stdout and not truncated:
        try:
            data = json.loads(stdout)
        except ValueError:
            data = None
    if not isinstance(data, dict):
        data = {"ok": rc == 0, "command": cmd, "exit_code": rc, "output": stdout[:OUT_CAP]}
        if truncated:
            data["truncated"] = True
            data["output_chars"] = len(stdout)
            data["hint"] = ("the output was longer than %d characters and was cut (so it is not parsed JSON): "
                            "narrow it (a subcommand, a search, a space or folder, a limit option)" % OUT_CAP)
        if rc:
            data["error"] = {"code": _exit_name(rc),
                             "message": (stderr.splitlines() or ["lpc %s failed" % cmd])[-1][:500]}
    data.setdefault("exit_code", rc)
    if rc == 5:
        err = data.get("error") if isinstance(data.get("error"), dict) else {}
        q = err.get("message") or "lpc %s needs a confirm" % cmd
        data["needs_confirm"] = True
        data["ask_user"] = ("Ask the person before going on: %s%s If they say yes, call %s again with the same arguments "
                            "and \"yes\": true. Do not do it without their yes."
                            % (q.rstrip(".") + ".", " This can cost money or delete things." if destructive else "", name))
        return _result(data, False)
    return _result(data, rc != 0)


def _result(data, is_error):
    text = json.dumps(data, indent=1)
    if data.get("needs_confirm"):
        text = data["ask_user"] + "\n" + text
    return {"content": [{"type": "text", "text": text}], "structuredContent": data, "isError": bool(is_error)}


# ---------------------------------------------------------------- JSON-RPC

def handle(msg):
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
    mid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if mid is None:
        return None
    try:
        if method == "initialize":
            want = params.get("protocolVersion")
            vers = mcpproto.PROTOCOL_VERSIONS
            res = {"protocolVersion": want if want in vers else vers[0],
                   "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": {"name": SERVER_NAME, "title": "LogicPacks lpc", "version": __version__},
                   "instructions": INSTRUCTIONS}
        elif method == "ping":
            res = {}
        elif method == "tools/list":
            res = {"tools": tools()[0]}
        elif method == "tools/call":
            name = params.get("name")
            if name not in tools()[1]:
                return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "unknown tool %s" % name}}
            res = call(name, params.get("arguments"))
        elif method in ("resources/list", "prompts/list"):
            res = {method.split("/")[0]: []}
        else:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "method not found: %s" % method}}
        return {"jsonrpc": "2.0", "id": mid, "result": res}
    except Exception as e:  # one bad call never kills the server
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": _redact(str(e))[:500]}}


def serve_stdio(inp=None, out=None):
    """Same framing as lp.mcp.serve_stdio (which dispatches to lp.mcp.handle only): one JSON message per line, batches."""
    inp = inp or sys.stdin
    out = out or sys.stdout
    lock = threading.Lock()
    for line in inp:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            if isinstance(msg, list):
                resp = [r for r in (handle(m) for m in msg) if r] or None
            else:
                resp = handle(msg)
        if resp is not None:
            with lock:
                out.write(json.dumps(resp) + "\n")
                out.flush()


def _utf8_stdio():
    """JSON-RPC over stdio is UTF-8 on every OS (Windows would read stdin in the ANSI code page: Urdu text garbled)."""
    for f, kw in ((sys.stdin, {"encoding": "utf-8", "errors": "replace"}),
                  (sys.stdout, {"encoding": "utf-8", "newline": "\n"})):
        try:
            f.reconfigure(**kw)
        except (AttributeError, ValueError, OSError):
            pass


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    argv = [a for a in argv if a not in ("--json", "--no-open", "--no-input", "--yes", "-y")]
    if argv == ["--list"]:
        sys.stdout.write(json.dumps({"ok": True, "tools": tools()[0]}) + "\n")
        return 0
    if argv in (["-h"], ["--help"]):
        sys.stdout.write(SPEC["usage"] + "\n  " + SPEC["summary"] + "\n")
        return 0
    if argv:
        sys.stderr.write("usage: %s\n" % SPEC["usage"])
        return 2
    _utf8_stdio()
    try:
        serve_stdio()
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
