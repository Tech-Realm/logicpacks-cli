"""`lp agent`: a light, multi-turn coding and ops agent in the terminal. It talks to the LogicPacks AI gateway (OpenAI format,
Smarter by default, else Default, else the first model your account can use) with your managed key, and works with tools: shell, files, search, web pages, a todo list and the LogicPacks
CLI itself.

  lp agent                       start a session in this folder
  lp agent -p "task"             one task, no questions; prints the final answer (add --auto to let it run commands)
  lp agent --continue            go on with the last session of this folder
  lp agent --resume <id>         go on with a saved session (lp agent --list shows them)
  lp agent --auto                approve every step without asking (careful)
  lp agent --tui                 the full-screen agent (new; the classic one stays the default)

In a session: /help lists the commands. Ctrl-C stops the current answer or command; Ctrl-C again at the prompt (or Ctrl-D) quits.
The key: LOGICPACKS_API_KEY, else this LogicPacks workspace's own key, else this computer's `lp login` key, else your
signed-in pack-registry account.
Usage is shown in tokens.
"""
import argparse
import datetime
import difflib
import fnmatch
import glob as _glob
import html
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from . import __version__, util
from .util import LpError

DEFAULT_MODEL = "gpt-oss-20b"           # "Default" on the gateway; used only when the account's model list can't be read
PREFERRED = ("mistral-5-nano", "gpt-oss-20b")   # Smarter, then Default: the first one this account's /v1/models offers wins
GRANT_URL = "https://logicpacks.io/access?request=ai"
PLAN_URL = "https://logicpacks.io/access"
PLAN_LINE = "More AI: the plan or pay-as-you-go at %s" % PLAN_URL
TOKENS_PER_USD = 450000              # the access layer shows AI grants as tokens at this rate (logicpacks.io/access)
MAX_TOOL_OUT = 30000
MAX_STEPS = 60                      # tool rounds in one turn before it stops and asks
COMPACT_AT = 90000                  # estimated tokens of history before an automatic /compact
PROJECT_FILES = ("AGENTS.md", "LOGICPACKS.md", "CLAUDE.md")
ALLOWANCE_CODES = {"out_of_credits", "not_enabled", "account_day_cap", "key_day_limit", "key_total_limit", "token_cap",
                   "token_day_cap", "free_ceiling", "no_grant", "needs_grant", "allowance_used", "out_of_tokens",
                   "insufficient_quota", "account_blocked", "usage_limit", "allowance_exhausted", "grant_used", "daily_ceiling"}
DAY_CODES = {"account_day_cap", "key_day_limit", "token_day_cap", "free_ceiling", "daily_ceiling"}
# the gateway refused this one model for this account (another model may work): no $1 plan for Default/Smarter, a Priority model,
# a model switched off for this key, a model it does not offer
MODEL_CODES = {"no_plan", "priority_model", "model_off", "model_not_allowed"}
# /v1/models rows of Default and Smarter: "plan usage" (the $1 plan's month pays) or "AI credits" (the account's credits pay, at list price)
PLAN_UNIT, CREDITS_UNIT = "plan usage", "AI credits"

RULES = """Work like this:
1. Before you start, list what is missing: keys, credits, files, decisions. Ask for all of it in one message. If the idea has a problem, say so plainly.
2. Look for a LogicPacks pack that already solves this: run `lp pack find <topic>` (the lp tool). Read it (`lp pack use <space/pack>`) and follow it before you invent your own way.
3. Use the tools you have. Do not swap in a weaker way without saying so.
4. Before anything that spends credits (GPU, images, video, paid deploys), say what it costs and wait for a yes.
5. When you say it is done, show the proof: the file, the link or the test output. If something failed, say it failed."""


class ModelRefused(LpError):
    """The gateway refused this model for this account, not the account's AI as a whole: another model may still answer."""

    def __init__(self, message, code=None, status=None, model=None):
        LpError.__init__(self, message)
        self.code, self.status, self.model = code, status, model


class Allowance(Exception):
    """The gateway refused because there is no allowance (none yet, used up, or a limit). Text is ready to print."""


class Stop(Exception):
    pass


class Interrupted(KeyboardInterrupt):
    """Esc in the full-screen agent: stops the answer or the step like Ctrl-C does (the same repair of the history follows)."""


# ---------------------------------------------------------------- output
def _tty():
    try:
        return sys.stdout.isatty() and not os.environ.get("NO_COLOR") and os.environ.get("TERM") != "dumb"
    except Exception:
        return False


def _c(code, s):
    return "\033[%sm%s\033[0m" % (code, s) if _tty() else s


def dim(s):
    return _c("2", s)


def bold(s):
    return _c("1", s)


def _cols():
    try:
        return os.get_terminal_size(sys.stdout.fileno()).columns or 100
    except (OSError, ValueError, AttributeError):
        return 200


def fit(s, pad=2):
    """One line cut to the terminal width (… at the end): step lines never run past the edge."""
    cols = _cols() - pad
    return s if len(s) <= cols else s[:max(10, cols - 1)] + "…"


def say(s="", err=False):
    (sys.stderr if err else sys.stdout).write(s + "\n")
    (sys.stderr if err else sys.stdout).flush()


def line_count(text):
    """Lines as `wc -l` and editors count them: a last newline ends a line, it does not start one ("a\nb\n" is 2)."""
    return text.count("\n") + (0 if not text or text.endswith("\n") else 1)


def fmt_tokens(n):
    n = int(n or 0)
    if n >= 1000000:
        return ("%.1fM" % (n / 1e6)).replace(".0M", "M")
    if n >= 1000:
        return ("%.1fk" % (n / 1e3)).replace(".0k", "k")
    return str(n)


# ---------------------------------------------------------------- allowance messages
def _when(v):
    """resets_at (unix seconds or ISO text) as local time words."""
    try:
        if isinstance(v, (int, float)) or (isinstance(v, str) and v.strip().isdigit()):
            t = datetime.datetime.fromtimestamp(float(v))
        else:
            t = datetime.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
            if t.tzinfo:
                t = t.astimezone().replace(tzinfo=None)
        return t.strftime("%a %d %b %H:%M") + " (your time)"
    except Exception:
        return str(v)


def next_utc_midnight():
    now = datetime.datetime.now(datetime.timezone.utc)
    return (now + datetime.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def is_allowance(status, err):
    code = (err or {}).get("code") or ""
    if (err or {}).get("limit") or (err or {}).get("request_grant_url") or (err or {}).get("subscription"):
        return status in (402, 403, 429, 503) or code in ALLOWANCE_CODES
    if status == 402:
        return True
    return code in ALLOWANCE_CODES


def _is_guest():
    """A guest workspace (tier guest on /v1/me). Only asked inside a workspace, where the workspace's own token answers it."""
    if not os.environ.get("LP_MACHINE"):
        return False
    try:
        from . import deploy
        return (deploy.me(timeout=8) or {}).get("tier") == "guest"
    except Exception:
        return False


def allowance_text(status, err, ever=None):
    """The plain message for 'no tokens': when usage comes back (if it does), where to apply for a grant, subscription."""
    err = err or {}
    code, limit = err.get("code") or "", err.get("limit") or ""
    none_yet = limit == "no_grant" or code in ("not_enabled", "no_grant", "needs_grant") or ever is False
    if code == "account_blocked":
        head = "This account cannot use AI right now."
    elif none_yet:
        head = "No AI tokens yet."
    elif code == "daily_ceiling":
        head = "AI is paused for today: everyone's daily limit is reached."
    elif limit == "key_total" or code in ("key_total_limit", "token_cap"):
        head = "This key used all the tokens it may use."
    elif limit == "daily" or code in DAY_CODES:
        head = "Today's AI tokens are used up."
    else:
        head = "No AI tokens left."
    if none_yet and _is_guest():
        # a guest can't apply for a grant: the grant page needs an account (r5-guest-claude-codex-raw-errors, lp half)
        return ("No AI tokens in a guest workspace: AI needs a LogicPacks account.\nSign in first (Google or email): lp login, "
                "or https://logicpacks.io/access. Then apply for an AI grant: %s" % (err.get("request_grant_url") or GRANT_URL))
    lines = [head]
    left, total = err.get("tokens_left"), err.get("tokens_total") or err.get("allowance_tokens")
    if total:
        lines.append("Used %s of %s tokens." % (fmt_tokens(max(0, int(total) - int(left or 0))), fmt_tokens(total)))
    resets = err.get("resets_at")
    if not resets and isinstance(err.get("resets_in_s"), (int, float)):
        resets = time.time() + err["resets_in_s"]
    if not resets and (limit == "daily" or code in DAY_CODES):
        resets = next_utc_midnight()
    if resets:
        lines.append("Usage resets: %s" % _when(resets))
    url = err.get("request_grant_url") or GRANT_URL
    lines.append("Apply for an AI grant: %s" % url)
    sub = err.get("subscription")
    if isinstance(sub, dict) and sub.get("url") and sub.get("status") not in (None, "coming_soon"):
        lines.append("Plan: %s" % sub["url"])
    else:              # the plan and pay-as-you-go are live (an older gateway still says subscription "coming_soon")
        lines.append(PLAN_LINE)
    return "\n".join(lines)


# ---------------------------------------------------------------- gateway
class Gateway:
    """OpenAI-format chat completions against the LogicPacks gateway. The key is resolved on first use and never printed."""

    def __init__(self, key=None, base=None, opener=None):
        self.key, self.base, self.opener = key, base, opener or urllib.request.urlopen
        self.balance_usd = None     # from X-LP-Balance-USD; shown only as tokens
        self.prices = {}            # model -> {"in": usd per 1M, "out": ...} at our price
        self.allow = {}             # anything the gateway says about the allowance in tokens
        self.current = None         # the streaming response being read (abort() closes it from another thread)
        self.cancelled = None       # a callable: True when the person stopped this answer

    def resolve(self):
        if self.key:
            return
        from . import credits
        base = os.environ.get("LOGICPACKS_BASE_URL")
        key = os.environ.get("LOGICPACKS_API_KEY")
        if key is not None and key and not key.strip():
            raise LpError("LOGICPACKS_API_KEY is set but holds only spaces: put a key from %s?tab=keys in it, or unset it and "
                          "run lp login" % PLAN_URL)
        key = key.strip() if key else key
        if not key:
            try:
                key = credits.machine_token()
            except LpError:
                raise Allowance(allowance_text(403, {"code": "not_enabled"}))
            if key:
                base = (credits.machine() or {}).get("LOGICPACKS_BASE_URL") or base
        if not key:
            from . import lplogin
            key = lplogin.stored_key()      # `lp login`: this computer's own key
        if not key:
            # not with the signing key of `lp login --handle`: the gateway makes no AI key for it any more
            raise Allowance("Not signed in: run lp login (or set LOGICPACKS_API_KEY to a key from %s?tab=keys)" % PLAN_URL)
        self.key = key
        self.base = (base or credits.ai_url() + "/v1").rstrip("/")

    def _req(self, method, path, body=None, stream=False, timeout=300):
        self.resolve()
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method, headers={
            "Authorization": "Bearer " + self.key, "Content-Type": "application/json", "User-Agent": "lp-agent/%s" % __version__,
            "Accept": "text/event-stream" if stream else "application/json"})
        tries = 0
        while True:
            try:
                r = self.opener(req, timeout=timeout)
                b = r.headers.get("X-LP-Balance-USD") if getattr(r, "headers", None) is not None else None
                if b:
                    try:
                        self.balance_usd = float(b)
                    except ValueError:
                        pass
                return r
            except urllib.error.HTTPError as e:
                try:
                    raw = e.read().decode("utf-8", "replace")
                    j = json.loads(raw)
                    err = j.get("error") if isinstance(j, dict) else None
                    if isinstance(err, str):
                        err = {"message": err}
                    err = dict(err or {}, **{k: v for k, v in j.items() if k != "error"}) if isinstance(j, dict) else {}
                except Exception:
                    err = {"message": e.reason}
                if is_allowance(e.code, err):
                    raise Allowance(allowance_text(e.code, err))
                if e.code in (429, 502, 503) and err.get("code") not in ALLOWANCE_CODES and tries < 3:
                    tries += 1
                    try:
                        wait = float(e.headers.get("Retry-After") or 0) or 2 * tries
                    except (TypeError, ValueError):
                        wait = 2 * tries
                    time.sleep(min(wait, 20))
                    continue
                if e.code == 401:
                    raise LpError("the gateway did not accept the key (401): %s" % (err.get("message") or ""))
                if err.get("code") in MODEL_CODES:
                    raise ModelRefused("gateway: %s (%d)" % (err.get("message") or e.reason, e.code), err.get("code"), e.code,
                                       body.get("model") if isinstance(body, dict) else None)
                raise LpError("gateway: %s (%d)" % (err.get("message") or e.reason, e.code))
            except urllib.error.URLError as e:
                if tries < 2:
                    tries += 1
                    time.sleep(2)
                    continue
                raise LpError("the AI gateway %s did not answer: %s" % (self.base, e.reason))

    def get(self, path):
        with self._req("GET", path, timeout=30) as r:
            return json.loads(r.read().decode() or "{}")

    def load_models(self):
        """This account's chat models, in the gateway's order (it lists only what this account may use: Priority models only
        for accounts that have them). Fills self.prices for the ones with a price per token."""
        if getattr(self, "_models", None) is not None:
            return self._models
        rows = []
        try:
            for m in self.get("/models").get("data", []):
                if m.get("kind", "chat") != "chat" or not m.get("id"):
                    continue
                rows.append(m)
                p = m.get("price_usd") or {}
                if isinstance(p.get("in"), (int, float)):
                    self.prices[m["id"]] = p
        except (LpError, Allowance, ValueError, OSError):
            return []
        self._models = rows
        return rows

    def load_prices(self):
        self.load_models()
        return self.prices

    def models(self):
        return list(dict.fromkeys(m["id"] for m in self.load_models()))

    def load_check(self):
        """/check once (a free GET); {} when it can't be read."""
        if getattr(self, "_check", None) is None:
            try:
                d = self.check()
            except (LpError, Allowance, ValueError, OSError):
                d = {}
            self._check = d if isinstance(d, dict) else {}
        return self._check

    def usable_models(self):
        """The chat models of /v1/models this account can really use now. /v1/models can list Default and Smarter to an account
        without the $1 plan (pay as you go lists them with a price), and the first call then gets 403 no_plan. /check says what the
        account has: the credit models it may use (what `lp ai check` prints), the plan's month (market) and pay-as-you-go credits left.
        The person's own and the pack owner's keys and rows the plan's month pays for are usable as listed; rows AI credits pay for
        when the account has credits (with none the gateway answers them 403 no_plan too). Every listed model when /check has no
        providers (an older gateway)."""
        rows = self.load_models()
        d = self.load_check()
        provs = d.get("providers")
        if not isinstance(provs, dict):
            return rows
        ok = set()
        for v in provs.values():
            if isinstance(v, dict):
                ok.update(x for x in v.get("models") or [] if isinstance(x, str))
        mk = d.get("market")
        if isinstance(mk, dict) and mk.get("state") == "ok":
            ok.update(x.get("id") for x in mk.get("models") or [] if isinstance(x, dict) and not x.get("paused"))
        pg = d.get("payg")
        payg_left = isinstance(pg, dict) and isinstance(pg.get("left_usd"), (int, float)) and pg["left_usd"] > 0
        coding = (d.get("buckets") or {}).get("coding") if isinstance(d.get("buckets"), dict) else None
        credits = bool(d.get("sponsored_by") or d.get("pack_key")) or any(isinstance(v, (int, float)) and v > 0 for v in (
            d.get("balance_usd"), (coding or {}).get("left_tokens") if isinstance(coding, dict) else None))
        return [m for m in rows if str(m.get("provider") or "").startswith(("own:", "pack:")) or m.get("unit") == PLAN_UNIT
                or (m.get("unit") == CREDITS_UNIT and credits) or m["id"] in ok or (payg_left and m.get("payg_usd"))]

    def usable(self):
        return list(dict.fromkeys(m["id"] for m in self.usable_models()))

    def model_id(self, name):
        """A model id for what the person typed: an id as it is, or a label (Default, Smarter) as the id /v1/models gives it."""
        if not name or name in self.models():
            return name
        for m in self.load_models():
            if str(m.get("label") or "").lower() == str(name).lower():
                return m["id"]
        return name

    def forget(self):
        """Read /models and /check again at the next question (a long Python session: the account's models can change)."""
        self._models, self._check = None, None

    def default_model(self, prefer=PREFERRED):
        """The model used when none is named, for lp agent, lp ask / lp chat and the SDK: the first of prefer (ids or labels,
        lp agent: Smarter, else Default) this account can use (usable_models), else the first chat model it can use; else the first
        one listed; DEFAULT_MODEL when the list can't be read."""
        rows = self.usable_models()
        ids = list(dict.fromkeys(m["id"] for m in rows))
        for want in prefer:
            w = str(want).lower()
            hit = next((m["id"] for m in rows if str(m["id"]).lower() == w or str(m.get("label") or "").lower() == w), None)
            if hit:
                return hit
        if ids:
            return ids[0]
        ids = self.models()
        return ids[0] if ids else DEFAULT_MODEL

    def next_usable(self, e, model, tried, auto=True):
        """After the gateway refused `model` for this account (ModelRefused): (the next usable model not in tried, or None when the
        model was chosen by the person (auto False) or none is left; the plain sentence to show). One rule for lp agent, lp ask /
        lp chat and the SDK."""
        tried.add(model)
        text = self.refused_text(e, model)
        alt = next((i for i in self.usable() if i not in tried), None) if auto else None
        return alt, (("%s Using %s." % (text.split(" Models you can use")[0], alt)) if alt else text)

    def refused_text(self, e, model):
        """The plain sentence for a model this account can't use, and the ones it can."""
        if e.code == "no_plan":     # the gateway's own words point at the $1 plan, which is invite only
            head = "%s isn't available to this account: no $1 plan, and no AI credits that pay for it." % model
        else:
            head = "%s can't be used on this account: %s" % (model, re.sub(r"^gateway: ", "", str(e)))
        ids = [i for i in self.usable() if i != model]
        if ids:
            return head + " Models you can use: %s (lp agent -m <model>, or /model <model>)." % ", ".join(ids)
        pg = self.load_check().get("payg")
        add = pg.get("add_url") if isinstance(pg, dict) and pg.get("on") and isinstance(pg.get("add_url"), str) else None
        return head + " No model on this account can answer right now. %sApply for an AI grant: %s (lp ai check shows what this account has)." % (
            ("Add credits: %s · " % add) if add else "", GRANT_URL)

    def check(self):
        """Balance and any token allowance the gateway reports (/check)."""
        d = self.get("/check")
        if isinstance(d.get("balance_usd"), (int, float)):
            self.balance_usd = d["balance_usd"]
        for k in ("tokens_left", "tokens_total", "allowance_tokens", "resets_at"):
            if k in d:
                self.allow[k] = d[k]
        if isinstance(d.get("allowance"), dict):
            self.allow.update(d["allowance"])
        return d

    def refresh(self, used_tokens=0):
        """Read the balance again (a free GET)."""
        try:
            self.check()
        except (LpError, Allowance, ValueError, OSError):
            pass

    def tokens_left(self, model=None, used_tokens=0):
        """Tokens left: the gateway's own figure when it gives one, else the balance in tokens at the rate the access page uses."""
        if self.allow.get("tokens_left") is not None:
            return int(self.allow["tokens_left"]), self.allow.get("tokens_total") or self.allow.get("allowance_tokens")
        if self.balance_usd is None:
            return None, None
        return int(max(0.0, self.balance_usd) * TOKENS_PER_USD), None

    def chat(self, body, on_text=None):
        """One completion. Streams when on_text is given. Returns (message dict, usage dict)."""
        body = dict(body, stream=bool(on_text))
        r = self._req("POST", "/chat/completions", body, stream=bool(on_text))
        self.current = r
        try:
            with r:
                if self.cancelled and self.cancelled():
                    raise Interrupted()
                if not on_text:
                    d = json.loads(r.read().decode() or "{}")
                    msg = (d.get("choices") or [{}])[0].get("message") or {}
                    return msg, d.get("usage") or {}
                return self._read_stream(r, on_text, self.cancelled)
        except (OSError, ValueError, AttributeError):
            if self.cancelled and self.cancelled():
                raise Interrupted()
            raise
        finally:
            self.current = None

    def abort(self):
        """From another thread: stop reading the answer now (the reading thread then raises Interrupted)."""
        r = self.current
        if r is None:
            return
        try:
            import socket
            sock = r.fp.raw._sock
            sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            try:
                r.close()
            except Exception:
                pass

    @staticmethod
    def _read_stream(r, on_text, cancelled=None):
        content, reasoning, calls, usage = [], [], {}, {}
        for raw in r:
            if cancelled and cancelled():
                raise Interrupted()
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                ch = json.loads(data)
            except ValueError:
                continue
            if ch.get("error"):
                e = ch["error"] if isinstance(ch["error"], dict) else {"message": str(ch["error"])}
                if is_allowance(402, e) and e.get("code"):
                    raise Allowance(allowance_text(402, e))
                raise LpError("gateway: %s" % e.get("message"))
            if ch.get("usage"):
                usage = ch["usage"]
            for c in ch.get("choices") or []:
                d = c.get("delta") or {}
                if d.get("reasoning_content"):
                    reasoning.append(d["reasoning_content"])
                if d.get("content"):
                    content.append(d["content"])
                    on_text(d["content"])
                for tc in d.get("tool_calls") or []:
                    i = tc.get("index", len(calls))
                    cur = calls.setdefault(i, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                    if tc.get("id"):
                        cur["id"] = tc["id"]
                    f = tc.get("function") or {}
                    if f.get("name"):
                        cur["function"]["name"] += f["name"]
                    if f.get("arguments"):
                        cur["function"]["arguments"] += f["arguments"]
        if cancelled and cancelled():
            raise Interrupted()
        msg = {"role": "assistant", "content": "".join(content) or None}
        if reasoning:
            msg["reasoning_content"] = "".join(reasoning)
        if calls:
            msg["tool_calls"] = [calls[i] for i in sorted(calls)]
            for n, tc in enumerate(msg["tool_calls"]):
                tc["id"] = tc["id"] or "call_%d" % n
        return msg, usage


# ---------------------------------------------------------------- tools
def _schema(name, desc, props, req=()):
    return {"type": "function", "function": {"name": name, "description": desc,
                                             "parameters": {"type": "object", "properties": props, "required": list(req)}}}


S, I, B = {"type": "string"}, {"type": "integer"}, {"type": "boolean"}
TOOLS = [
    _schema("bash", "Run a shell command in the working folder and get its output (stdout+stderr, exit code). Use for git, tests, "
            "installs, builds. Default timeout 120 s, max 600.", {"command": S, "timeout": I}, ["command"]),
    _schema("lp", "Run the LogicPacks CLI (this same lp). Give the arguments after `lp`, e.g. `pack find \"pdf invoices\"`, "
            "`workspace ls`, `gpu prices`, `deploy --help`.", {"args": S, "timeout": I}, ["args"]),
    _schema("read_file", "Read a text file with line numbers. offset = first line (1-based), limit = number of lines.",
            {"path": S, "offset": I, "limit": I}, ["path"]),
    _schema("write_file", "Create or overwrite a file with the full content.", {"path": S, "content": S}, ["path", "content"]),
    _schema("edit_file", "Replace an exact piece of text in a file. old_string must appear exactly once unless replace_all is true. "
            "Read the file first.", {"path": S, "old_string": S, "new_string": S, "replace_all": B}, ["path", "old_string", "new_string"]),
    _schema("glob", "Find files by pattern, e.g. **/*.py (newest first).", {"pattern": S, "path": S}, ["pattern"]),
    _schema("grep", "Search file contents with a regular expression. Returns path:line: text.",
            {"pattern": S, "path": S, "include": S, "ignore_case": B}, ["pattern"]),
    _schema("list_dir", "List a folder.", {"path": S}),
    _schema("web_fetch", "Fetch a web page (http/https) as text.", {"url": S, "max_chars": I}, ["url"]),
    _schema("todo_write", "Keep a short todo list for multi-step work: send the whole list each time. status: pending, "
            "in_progress or done.", {"todos": {"type": "array", "items": {"type": "object", "properties": {
                "content": S, "status": {"type": "string", "enum": ["pending", "in_progress", "done"]}}, "required": ["content", "status"]}}},
            ["todos"]),
    _schema("open_url", "Open a link in the person's browser (in a LogicPacks workspace the browser terminal shows it).", {"url": S}, ["url"]),
]
from . import actions as _actions  # noqa: E402  (the product as tools: Studio, models, billing, sharing, zones...; lp/actions.py)
TOOLS += _actions.agent_tools()
SAFE = {"read_file", "glob", "grep", "list_dir", "todo_write"}
LP_READ = ("pack find", "pack use", "pack lint", "pack diff", "packs", "whoami", "credits", "ai check", "ai models", "machine ls",
           "machine status", "machine images", "gpu prices", "gpu offers", "gpu credits", "gpu ls", "spaces search", "spaces categories",
           "status", "doctor", "grants", "invites", "runs", "keys status", "keys own ls", "keys own providers", "key ls", "routes", "--version", "agent --list",
           "machine t3 ls", "machine t3 activity", "machine shares", "machine ai-key ls", "access-keys ls") + tuple("workspace" + c[7:] for c in ("machine ls", "machine status", "machine images", "machine t3 ls",
           "machine t3 activity", "machine shares", "machine ai-key ls"))   # lp workspace = lp machine (the new name)
LP_READ_EXACT = ("keys", "keys own")      # these words alone only show; with more words they change things (keys cap, keys own rm ...)
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache", "dist", "build", ".next"}


def _cap(s, n=MAX_TOOL_OUT):
    if len(s) <= n:
        return s
    return s[:n // 2] + "\n... [%d characters cut] ...\n" % (len(s) - n) + s[-n // 2:]


def lp_is_read_only(args):
    try:
        a = [x for x in shlex.split(args) if not x.startswith("--json")]
    except ValueError:
        return False
    if not a or "--help" in a or "-h" in a or a[-1] == "help":
        return True
    j = " ".join(a)
    return j in LP_READ_EXACT or any(j == r or j.startswith(r + " ") for r in LP_READ)


class Tools:
    def __init__(self, cwd, ui):
        self.cwd, self.ui, self.todos = cwd, ui, []
        self.proc = None            # the command running now (kill() stops it from another thread)
        self.ckpt = None            # Checkpoints: a copy of each file before an edit (/undo)
        self.stopped = False

    def kill(self):
        self.stopped = True
        p = self.proc
        if p is not None:
            self._kill(p)

    def path(self, p):
        p = os.path.expanduser(p or ".")
        return p if os.path.isabs(p) else os.path.normpath(os.path.join(self.cwd, p))

    def run(self, name, args):
        f = getattr(self, "t_" + name, None)
        if not f and name in _actions.BY_NAME:
            return _cap(_actions.run(name, args))
        if not f:
            return "error: no tool named %s" % name
        try:
            return _cap(str(f(**args)))
        except TypeError as e:
            return "error: bad arguments for %s: %s" % (name, e)
        except KeyboardInterrupt:
            raise
        except Exception as e:
            return "error: %s" % e

    # -- shell
    def _shell(self, argv, timeout, shell=False, env=None):
        timeout = max(1, min(int(timeout or 120), 600))
        kw = {"start_new_session": True} if not util.IS_WIN else {}
        p = subprocess.Popen(argv, shell=shell, cwd=self.cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL, env=env, **kw)
        self.proc = p
        try:
            out, _ = p.communicate(timeout=timeout)
            tail = "" if p.returncode == 0 else "\n[exit code %d]" % p.returncode
        except subprocess.TimeoutExpired:
            self._kill(p)
            out, _ = p.communicate()
            tail = "\n[stopped after %d s timeout]" % timeout
        except KeyboardInterrupt:
            self._kill(p)
            p.communicate()
            raise
        finally:
            self.proc = None
        if self.stopped:
            raise Interrupted()
        return (out.decode("utf-8", "replace") if out else "") + tail or "(no output)"

    @staticmethod
    def _kill(p):
        try:
            if util.IS_WIN:
                p.kill()
            else:
                os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass

    def t_bash(self, command, timeout=120):
        # lpc-posix-ok: the agent's bash tool runs its command in the platform shell (cmd.exe on Windows); the prompt names sys.platform
        r = self._shell(command, timeout, shell=True)
        m = re.search(r"^\s*cd\s+([^;&|]+?)\s*$", command)   # a lone `cd dir` moves the session's folder
        if m and "[exit code" not in r:
            d = self.path(m.group(1).strip().strip("'\""))
            if os.path.isdir(d):
                self.cwd = d
                return "now in %s" % d
        return r

    def t_lp(self, args, timeout=300):
        from .keyd import lp_command
        try:
            argv = lp_command() + shlex.split(args)
        except ValueError as e:
            return "error: %s" % e
        if argv[2:3] == ["agent"] and "--list" not in argv:
            return "error: do not start another agent from inside the agent"
        env = dict(os.environ, LP_NO_UPDATE_CHECK="1", LP_NO_NOTICES="1", NO_COLOR="1")
        env.setdefault("LP_AGENT", "lp-agent")   # secrets lp makes (AI keys) go to a 0600 file, not into the chat or the session
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if ".pyz" not in root:
            env["PYTHONPATH"] = root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        return self._shell(argv, timeout, env=env)

    # -- files
    def t_read_file(self, path, offset=1, limit=2000):
        p = self.path(path)
        if os.path.isdir(p):
            return self.t_list_dir(path)
        with open(p, "rb") as f:
            data = f.read(8 * 1024 * 1024)
        if b"\0" in data[:4096]:
            return "%s is a binary file (%d bytes)" % (p, os.path.getsize(p))
        lines = data.decode("utf-8", "replace").splitlines()
        offset, limit = max(1, int(offset or 1)), max(1, int(limit or 2000))
        part = lines[offset - 1:offset - 1 + limit]
        out = "\n".join("%6d\t%s" % (offset + i, l[:2000]) for i, l in enumerate(part))
        if offset - 1 + limit < len(lines):
            out += "\n... (%d lines in all; read more with offset=%d)" % (len(lines), offset + limit)
        return out or "(empty file)"

    def t_write_file(self, path, content):
        p = self.path(path)
        if self.ckpt:
            self.ckpt.before(p)
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        with open(p, "w", encoding="utf-8", newline="") as f:
            f.write(content)
        if self.ckpt:
            self.ckpt.after(p)
        return "wrote %s (%d lines)" % (p, line_count(content))

    def t_edit_file(self, path, old_string, new_string, replace_all=False):
        p = self.path(path)
        with open(p, "r", encoding="utf-8", newline="") as f:
            s = f.read()
        if old_string == new_string:
            return "error: old_string and new_string are the same"
        n = s.count(old_string) if old_string else 0
        if n == 0:
            return "error: old_string was not found in %s (read the file and copy the text exactly)" % p
        if n > 1 and not replace_all:
            return "error: old_string appears %d times in %s; give more context or set replace_all" % (n, p)
        s2 = s.replace(old_string, new_string) if replace_all else s.replace(old_string, new_string, 1)
        if self.ckpt:
            self.ckpt.before(p)
        with open(p, "w", encoding="utf-8", newline="") as f:
            f.write(s2)
        if self.ckpt:
            self.ckpt.after(p)
        return "edited %s (%d replacement%s)" % (p, n if replace_all else 1, "s" if replace_all and n > 1 else "")

    def _walk(self, root):
        for d, dirs, files in os.walk(root):
            dirs[:] = [x for x in dirs if x not in SKIP_DIRS and not x.startswith(".")]
            for f in files:
                yield os.path.join(d, f)

    def t_glob(self, pattern, path="."):
        root = self.path(path)
        hits = [h for h in _glob.glob(os.path.join(root, pattern), recursive=True)
                if not any(part in SKIP_DIRS for part in os.path.relpath(h, root).split(os.sep))]
        hits.sort(key=lambda h: os.path.getmtime(h) if os.path.exists(h) else 0, reverse=True)
        rel = [os.path.relpath(h, self.cwd) for h in hits[:300]]
        return "\n".join(rel) + ("\n... %d more" % (len(hits) - 300) if len(hits) > 300 else "") if rel else "no files match"

    def t_grep(self, pattern, path=".", include=None, ignore_case=False):
        rx = re.compile(pattern, re.I if ignore_case else 0)
        root = self.path(path)
        files = [root] if os.path.isfile(root) else self._walk(root)
        out = []
        for f in files:
            if include and not fnmatch.fnmatch(os.path.basename(f), include):
                continue
            try:
                if os.path.getsize(f) > 2 * 1024 * 1024:
                    continue
                with open(f, "rb") as fh:
                    data = fh.read()
            except OSError:
                continue
            if b"\0" in data[:2048]:
                continue
            for i, line in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
                if rx.search(line):
                    out.append("%s:%d: %s" % (os.path.relpath(f, self.cwd), i, line.strip()[:300]))
                    if len(out) >= 300:
                        return "\n".join(out) + "\n... (stopped at 300 matches)"
        return "\n".join(out) or "no matches"

    def t_list_dir(self, path="."):
        p = self.path(path)
        rows = []
        for n in sorted(os.listdir(p)):
            fp = os.path.join(p, n)
            rows.append(n + "/" if os.path.isdir(fp) else "%s  (%d bytes)" % (n, os.path.getsize(fp) if os.path.exists(fp) else 0))
        return "\n".join(rows[:500]) or "(empty folder)"

    # -- web
    def t_web_fetch(self, url, max_chars=20000):
        if not re.match(r"^https?://", url or ""):
            return "error: only http and https links"
        req = urllib.request.Request(url, headers={"User-Agent": "lp-agent/%s" % __version__, "Accept": "text/html,text/plain,*/*"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                ctype = r.headers.get("Content-Type", "")
                data = r.read(3 * 1024 * 1024)
        except urllib.error.HTTPError as e:
            return "error: %s answered %d" % (url, e.code)
        text = data.decode("utf-8", "replace")
        if "html" in ctype or text.lstrip()[:15].lower().startswith(("<!doctype", "<html")):
            text = re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", text)
            text = re.sub(r"(?i)<(br|p|div|li|h[1-6]|tr)[^>]*>", "\n", text)
            text = html.unescape(re.sub(r"<[^>]+>", " ", text))
            text = re.sub(r"[ \t]+", " ", text)
            text = re.sub(r"\n\s*\n+", "\n\n", text).strip()
        return _cap(text, max(1000, min(int(max_chars or 20000), 100000)))

    def t_open_url(self, url):
        if not re.match(r"^https?://", url or ""):
            return "error: only http and https links"
        if os.path.exists("/lpm/bin/lpm-osc"):
            subprocess.run(["/lpm/bin/lpm-osc", "open", url], timeout=10)
            return "asked the browser terminal to open %s (the person sees an Open button; over ssh they click the printed link)" % url
        import webbrowser
        return ("opened %s in the browser" % url) if webbrowser.open(url) else "could not open a browser; give the person the link: %s" % url

    def t_todo_write(self, todos):
        self.todos = [{"content": str(t.get("content", "")), "status": t.get("status", "pending")} for t in todos or []]
        self.ui.todos(self.todos)
        return "todo list saved (%d items)" % len(self.todos)


class Checkpoints:
    """Our own undo: before each file edit or write, a copy of the file as it was (or a note that it did not exist), in
    ~/.logicpacks/agent/checkpoints/<session>/<n>/. undo() puts the newest one back; again goes one further back. It refuses when
    the file changed after the edit (someone else wrote it), so nothing is lost. Shell commands are not covered. No git involved."""

    def __init__(self, sid):
        self.root = os.path.dirname(util.path("agent", "checkpoints", sid, "x"))

    def _entries(self):
        try:
            names = os.listdir(self.root)
        except OSError:
            return []
        return sorted((int(n) for n in names if n.isdigit()), reverse=True)

    @staticmethod
    def _sha(p):
        import hashlib
        try:
            with open(p, "rb") as f:
                return hashlib.sha256(f.read()).hexdigest()
        except OSError:
            return None

    def before(self, path):
        n = (self._entries() or [0])[0] + 1
        d = os.path.join(self.root, str(n))
        os.makedirs(d, exist_ok=True)
        existed = os.path.isfile(path)
        if existed:
            import shutil
            shutil.copy2(path, os.path.join(d, "orig"))
        with open(os.path.join(d, "meta.json"), "w") as f:
            json.dump({"path": path, "existed": existed, "at": time.time()}, f)
        self.last = d

    def after(self, path):
        d = getattr(self, "last", None)
        if not d:
            return
        mf = os.path.join(d, "meta.json")
        try:
            with open(mf) as f:
                m = json.load(f)
            m["after"] = self._sha(path)
            with open(mf, "w") as f:
                json.dump(m, f)
        except (OSError, ValueError):
            pass

    def count(self):
        return len(self._entries())

    def undo(self, force=False):
        """(ok, message). Puts the newest checkpoint back and removes it."""
        import shutil
        es = self._entries()
        if not es:
            return False, "nothing to undo: no file edits in this session yet (shell commands are not covered)"
        d = os.path.join(self.root, str(es[0]))
        try:
            with open(os.path.join(d, "meta.json")) as f:
                m = json.load(f)
        except (OSError, ValueError):
            shutil.rmtree(d, ignore_errors=True)
            return False, "that checkpoint was damaged; removed it, try /undo again"
        p = m["path"]
        if not force and m.get("after") and self._sha(p) != m["after"]:
            return False, "%s changed after that edit; not undone (so nothing is lost). /undo force puts it back anyway" % p
        if m.get("existed"):
            os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
            shutil.copy2(os.path.join(d, "orig"), p)
            msg = "undid the edit to %s (back as it was before)" % p
        else:
            try:
                os.remove(p)
            except FileNotFoundError:
                pass
            msg = "undid writing %s (it did not exist before; removed)" % p
        shutil.rmtree(d, ignore_errors=True)
        return True, msg


def tool_preview(name, args, cwd):
    """One line (plus a diff for edits) that says what the step will do."""
    if name == "bash":
        return "$ " + args.get("command", "")
    if name == "lp":
        return "$ lp " + args.get("args", "")
    if name == "edit_file":
        diff = difflib.unified_diff(args.get("old_string", "").splitlines(), args.get("new_string", "").splitlines(), lineterm="", n=1)
        body = "\n".join(list(diff)[2:][:40])
        return "edit %s\n%s" % (args.get("path"), body)
    if name == "write_file":
        c = args.get("content", "")
        return "write %s (%d lines)" % (args.get("path"), line_count(c))
    if name in ("web_fetch", "open_url"):
        return "%s %s" % (name.replace("_", " "), args.get("url"))
    if name == "read_file":
        return "read %s" % args.get("path")
    if name == "list_dir":
        return "list %s" % args.get("path", ".")
    if name in ("glob", "grep"):
        return "%s %s%s" % (name, args.get("pattern"), " in %s" % args["path"] if args.get("path") else "")
    short = ", ".join("%s=%s" % (k, (json.dumps(v) if not isinstance(v, str) else v)[:60]) for k, v in args.items())
    return "%s(%s)" % (name, short)


# ---------------------------------------------------------------- system prompt
def lp_reference():
    """`lp <cmd> [sub]: help` lines from the CLI's own argparse tree."""
    try:
        from . import cli
        p = cli.build_parser()
    except Exception:
        return ""
    out = []

    def walk(parser, prefix, depth):
        for act in parser._actions:
            if isinstance(act, argparse._SubParsersAction):
                helps = {c.dest: (c.help or "") for c in act._choices_actions}
                for name, sp in act.choices.items():
                    if name == "agent":
                        continue
                    h = helps.get(name, "")
                    out.append("lp %s%s%s" % (prefix, name, (": " + h[:90]) if h else ""))
                    if depth < 1:
                        walk(sp, prefix + name + " ", depth + 1)
    walk(p, "", 0)
    return "\n".join(out)


def in_machine():
    return os.path.isdir("/lpm-run") or os.path.exists("/lpm/bin/lpm-osc")


def project_instructions(cwd):
    found, d, seen = [], os.path.abspath(cwd), 0
    while True:
        for n in PROJECT_FILES:
            f = os.path.join(d, n)
            if os.path.isfile(f):
                try:
                    with open(f, encoding="utf-8", errors="replace") as fh:
                        found.append("# %s\n%s" % (f, fh.read(20000)))
                except OSError:
                    pass
                break                   # one file per folder: AGENTS.md wins over the others
        seen += 1
        parent = os.path.dirname(d)
        if os.path.isdir(os.path.join(d, ".git")) or parent == d or d == os.path.expanduser("~") or seen > 6:
            break
        d = parent
    return "\n\n".join(reversed(found))[:40000]


WORKSPACES = (
    "Multiplayer Coding projects in this workspace (the code editor, one per folder, each with its own URL):\n"
    "- 'start a project in folder X and give me a URL' -> lp `workspace t3 new --folder X` (prints the sign-in URL; "
    "give it to the person). Other starts: `--scratch`, `--git <url>`, `--zip <file>`, `--title T`.\n"
    "- '... and share it with Y' (an email or @handle) -> add `--share Y --role developer` (viewer if they should only look). "
    "It prints an invite link; when it says it was not emailed, give the person the link to send.\n"
    "- share something already running -> `workspace share t3:<id> Y` (or a port: `workspace share 3000 Y`); list projects with "
    "`workspace t3 ls`, invites with `workspace shares --activity`, revoke with `workspace unshare <invite>`.\n"
    "- what someone did in a project -> `workspace t3 activity <id>`; a fresh link -> `workspace t3 open <id>`; stop -> `workspace t3 stop <id>`.\n"
    "- a managed AI key for someone or a script -> `workspace ai-key new <label>` (bills the person's account; it is saved to a "
    "file, never print or paste the key itself); `workspace ai-key ls`, `workspace ai-key revoke <label>`.\n"
    "Sharing and new keys reach other people or spend: say what you will do, then do it when asked.")


PLAN_NOTE = ("PLAN MODE is on: look around with the read-only tools (read_file, grep, glob, list_dir, read-only lp commands) and "
             "answer with a short, concrete plan: the files you would change and how, the commands you would run, the risks. Do not "
             "try to change anything: such steps are not run in plan mode. The person switches to ask or auto mode to carry it out.")
SANDBOX_NOTE = ("You run inside a sandboxed terminal of a shared LogicPacks workspace (the owner's zones): your own user, no sudo, "
                "only the folders you were given are writable, network only to the hosts the owner allowed (through the proxy that "
                "is already set). Keys come as sealed placeholders: use them through `lp run`, never print them. If something is "
                "refused by the sandbox, say so plainly and do not try to get around it.")


def sandboxed():
    return os.environ.get("LP_SANDBOXED") == "1"


def system_prompt(cwd, model, mode=None):
    machine = in_machine()
    parts = [
        "You are lp agent, the LogicPacks agent in the person's terminal (lp %s, model %s). You work in %s on %s. Today is %s." % (
            __version__, model, cwd, "a LogicPacks workspace (Linux)" if machine else sys.platform, time.strftime("%Y-%m-%d")),
        "Be brief. Do the work with the tools instead of describing it. Read a file before you edit it. Prefer edit_file over "
        "write_file for changes. Run tests or the program to check your work. Never print secrets or API keys; never ask the person "
        "to paste a raw key in chat (use `lp key add` and sealed placeholders through `lp run`). For multi-step work keep a todo list.",
        "LogicPacks: use the lp tool for packs (ready, verified outcomes), workspaces, GPUs, deploys, credits and keys. Before you build "
        "something yourself, run `lp pack find \"<topic>\"`. Use `lp <cmd> --help` when unsure about flags. Commands:\n" + lp_reference(),
        RULES,
        "AI usage is counted in tokens. Never talk about dollars for the person's AI allowance. If they ask for more: "
        "the plan or pay-as-you-go at %s, or apply for an AI grant at %s." % (PLAN_URL, GRANT_URL),
    ]
    if machine:
        parts.append("This is a LogicPacks workspace. Links: `open <url>` (or the open_url tool) shows an Open button in the browser "
                     "terminal. Files to the person's device: `download <file>`. A web app on a port: `lpm-serve` gives a public link "
                     "(never trycloudflare). A login that calls back to localhost: if a code is shown paste it, else the person copies "
                     "the page address and you run `lpm-callback '<address>'`. AI from scripts: `lpm-ai`. Deploy: `logicpacks deploy`.")
        parts.append(WORKSPACES)
    if sandboxed():
        parts.append(SANDBOX_NOTE)
    if mode == "plan":
        parts.append(PLAN_NOTE)
    inst = project_instructions(cwd)
    if inst:
        parts.append("Project instructions (follow them):\n" + inst)
    return "\n\n".join(parts)


# ---------------------------------------------------------------- sessions
def sessions_dir():
    d = util.path("agent", "sessions", "x")
    return os.path.dirname(d)


def new_id():
    return time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]


def save_session(s):
    """Write the session. Two `lp agent -c` at once must not lose a turn: when another run saved this session after this one read
    it (s["_base"]: its "updated" then, kept in memory only), this run goes on under a new id instead of writing over it."""
    f = os.path.join(sessions_dir(), s["id"] + ".json")
    base = s.get("_base")
    if base is not None:
        disk = util.load_json(f) or {}
        if isinstance(disk, dict) and float(disk.get("updated") or 0) > float(base) + 1e-6:
            old = s["id"]
            s["id"], s["forked_from"] = new_id(), old
            sys.stderr.write("lp agent: session %s was saved by another lp agent at the same time; this run is kept as session %s "
                             "(lp agent --resume %s)\n" % (old, s["id"], s["id"]))
            f = os.path.join(sessions_dir(), s["id"] + ".json")
    s["updated"] = time.time()
    util.save_json(f, {k: v for k, v in s.items() if k != "_base"})
    s["_base"] = s["updated"]


def _same_dir(a, b):
    """The same folder, also through a symlink (~/work -> /data/work) or a trailing slash."""
    if not a or not b:
        return False
    if a == b:
        return True
    try:
        return os.path.realpath(a) == os.path.realpath(b)
    except (OSError, ValueError):
        return False


def list_sessions(cwd=None):
    out = []
    for f in _glob.glob(os.path.join(sessions_dir(), "*.json")):
        s = util.load_json(f)
        if isinstance(s, dict) and s.get("id") and (cwd is None or _same_dir(s.get("cwd"), cwd)):
            s["_base"] = s.get("updated") or 0
            out.append(s)
    out.sort(key=lambda s: s.get("updated", 0), reverse=True)
    return out


def load_session(sid):
    f = os.path.join(sessions_dir(), sid + ".json")
    s = util.load_json(f)
    if s:
        s["_base"] = s.get("updated") or 0
        return s
    hits = [x for x in list_sessions() if x["id"].startswith(sid) or x["id"].endswith(sid)]
    if len(hits) == 1:
        return hits[0]
    raise LpError("no saved session %s (lp agent --list)" % sid if not hits else "%s matches %d sessions; give more of the id" % (sid, len(hits)))


def session_title(s):
    for m in s.get("messages", []):
        if m.get("role") == "user" and isinstance(m.get("content"), str) and not m["content"].startswith("[summary"):
            return m["content"].strip().splitlines()[0][:70]
    return "(empty)"


# ---------------------------------------------------------------- the agent
class UI:
    """Terminal side: approvals, todo display. Tests swap in a scripted one."""

    def __init__(self, auto=False, interactive=True):
        self.auto, self.interactive, self.always = auto, interactive, set()

    def approve(self, name, args, preview):
        key = name if name != "lp" else "lp"
        if self.auto or key in self.always:
            say(dim(fit("  " + preview.splitlines()[0])))
            return True
        if not self.interactive:
            return False
        say(_c("33", "  " + preview.replace("\n", "\n  ")))
        while True:
            try:
                a = input("  Allow? [y]es / [n]o / [a]lways for %s this session: " % name).strip().lower()
            except EOFError:
                return False
            if a in ("y", "yes", ""):
                return True
            if a in ("a", "always"):
                self.always.add(key)
                return True
            if a in ("n", "no"):
                return False

    def todos(self, todos):
        mark = {"done": "[x]", "in_progress": "[>]", "pending": "[ ]"}
        for t in todos:
            say(dim("  %s %s" % (mark.get(t["status"], "[ ]"), t["content"])))


REFUSAL_RX = re.compile(r"^\W*(i'?m sorry|i am sorry|sorry|i can(?:no|')t|i'?m unable|i am unable)\b[^.\n]{0,80}\b(assist|help|comply)"
                        r"\b[^\n]{0,40}$", re.I)


def is_false_refusal(text):
    """A whole answer that is only a one-line boilerplate refusal (some models give it at random to ordinary coding tasks)."""
    t = (text or "").strip().replace("\u2019", "'")
    return 0 < len(t) <= 140 and bool(REFUSAL_RX.match(t))


def est_tokens(messages):
    return sum(len(json.dumps(m, ensure_ascii=False)) for m in messages) // 3


class Agent:
    def __init__(self, gateway, session, ui, stream=True, quiet=False, sink=None):
        self.gw, self.s, self.ui, self.stream, self.quiet = gateway, session, ui, stream, quiet
        self.sink = sink            # the full-screen agent: text, step and usage events instead of printing
        self.mode = "auto" if getattr(ui, "auto", False) else "ask"     # ask | auto | plan
        self.denied = []                 # steps not run (no --auto in -p mode, or the person said no): -p then exits non-zero
        self.tools = Tools(session["cwd"], ui)
        self.tools.todos = session.get("todos", [])
        self.tools.ckpt = Checkpoints(session["id"])
        self.stop_flag = False

    def stop(self):
        """From another thread (Esc): stop the answer being read and the command running."""
        self.stop_flag = True
        self.tools.kill()
        self.gw.abort()

    @property
    def model(self):
        return self.s.get("model") or DEFAULT_MODEL

    def out(self, s="", end="\n"):
        if not self.quiet:
            sys.stdout.write(s + end)
            sys.stdout.flush()

    def _messages(self):
        # reasoning text never goes back: some markets refuse it, and it only costs tokens (the gateway strips it too)
        msgs = [{k: v for k, v in m.items() if k != "reasoning_content"} if "reasoning_content" in m else m for m in self.s["messages"]]
        return [{"role": "system", "content": system_prompt(self.tools.cwd, self.model, self.mode)}] + msgs

    def _add_usage(self, u):
        us = self.s.setdefault("usage", {"in": 0, "out": 0, "calls": 0})
        us["in"] += int(u.get("prompt_tokens") or 0)
        us["out"] += int(u.get("completion_tokens") or 0)
        us["calls"] += 1
        return int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0)

    def ask_model(self):
        printed = []
        md = None

        def on_text(t):
            nonlocal md
            if not printed:
                self.out("")
                from .mdterm import Stream       # markdown drawn for the terminal; a pipe gets the text as it is
                md = Stream(sys.stdout)
            printed.append(t)
            md.feed(t)
        body = {"model": self.model, "messages": self._messages(), "tools": TOOLS}
        if self.sink:
            def on_text(t):              # noqa: F811  (the full-screen agent draws it)
                printed.append(t)
                self.sink.text(t)
        self.gw.cancelled = lambda: self.stop_flag
        try:
            while True:
                try:
                    msg, usage = self.gw.chat(body, on_text if (self.stream and not self.quiet) or self.sink else None)
                    break
                except ModelRefused as e:
                    if printed:
                        raise
                    body["model"] = self.fallback(e)
        except KeyboardInterrupt:
            if md:
                md.finish()
            if printed:
                self.s["messages"].append({"role": "assistant", "content": "".join(printed) + " [stopped by the person]"})
            raise
        finally:
            if md and md.started:
                md.finish()
        if printed:
            if md and not md.tty:
                md.finish()
            self.out("")
        elif msg.get("content") and not self.quiet and not self.stream:
            from .mdterm import Stream
            self.out("")
            m2 = Stream(sys.stdout)
            m2.feed(msg["content"])
            m2.finish()
            self.out("")
        msg = {k: v for k, v in msg.items() if k in ("role", "content", "tool_calls", "reasoning_content")}
        msg["role"] = "assistant"
        if not msg.get("tool_calls"):
            msg.pop("reasoning_content", None)     # only kept inside a tool round
        self.s["messages"].append(msg)
        return msg, self._add_usage(usage)

    def fallback(self, e):
        """The model was refused for this account (403 no_plan and the like). A model the person chose (-m, LP_AGENT_MODEL) stays:
        a plain error names the usable ones. A default one moves to the next usable model, said once, and the session keeps it."""
        self._refused = getattr(self, "_refused", set())
        alt, note = self.gw.next_usable(e, e.model or self.model, self._refused, bool(self.s.get("model_auto")))
        if not alt:
            raise LpError(note)
        self.out(dim(note)) if not self.quiet else say(note, err=True)
        self.s["model"] = alt
        return alt

    def run_tools(self, calls):
        for i, tc in enumerate(calls):
            name = tc["function"]["name"]
            try:
                args = json.loads(tc["function"].get("arguments") or "{}")
                if not isinstance(args, dict):
                    raise ValueError
            except ValueError:
                self._result(tc, "error: the arguments were not valid JSON; send them again")
                continue
            preview = tool_preview(name, args, self.tools.cwd)
            dangerous = name not in SAFE and not (name == "lp" and lp_is_read_only(args.get("args", ""))) and not _actions.read_only(name)
            sk = self.sink
            if sk:
                sk.step(tc["id"], name, args, preview, dangerous)
            if dangerous and self.mode == "plan":
                self._result(tc, "not run: plan mode is on (read-only). Finish the plan; the person switches modes to carry it out.")
                if sk:
                    sk.step_end(tc["id"], "plan")
                continue
            if dangerous and not self.ui.approve(name, args, preview):
                why = ("the person said no" if self.ui.interactive else
                       "not allowed without --auto in -p mode; say what you wanted to run and stop")
                self.out(dim(fit("  denied: " + preview.splitlines()[0])))
                self.denied.append(preview.splitlines()[0])
                self._result(tc, "denied: %s" % why)
                if sk:
                    sk.step_end(tc["id"], "denied")
                if self.stop_flag:
                    for rest in calls[i + 1:]:
                        self._result(rest, "not run: the person stopped the previous step")
                    raise Interrupted()
                continue
            if not dangerous and name != "todo_write":
                self.out(dim(fit("  " + preview.splitlines()[0])))
            try:
                res = self.tools.run(name, args)
            except KeyboardInterrupt:
                self._result(tc, "stopped by the person (Ctrl-C)")
                for rest in calls[i + 1:]:
                    self._result(rest, "not run: the person stopped the previous step")
                if sk:
                    sk.step_end(tc["id"], "stopped")
                raise
            if sk:
                sk.step_end(tc["id"], "error" if res.startswith("error:") else "ok", res)
            if name in ("bash", "lp") and not self.quiet:
                lines = res.rstrip().splitlines()
                cols = _cols() - 5
                for l in lines[:8]:
                    self.out(dim("    " + (l if len(l) <= cols else l[:max(10, cols - 1)] + "…")))
                if len(lines) > 8:
                    self.out(dim("    ... (%d lines)" % len(lines)))
            self._result(tc, res)
        self.s["todos"] = self.tools.todos
        self.s["cwd"] = self.tools.cwd

    def _result(self, tc, text):
        self.s["messages"].append({"role": "tool", "tool_call_id": tc["id"], "content": text})

    def turn(self, text):
        """One person message: model and tools in a loop until the model answers without a tool call."""
        if est_tokens(self.s["messages"]) > COMPACT_AT:
            self.out(dim("  (the conversation is long: compacting it)"))
            self.compact()
        self.s["messages"].append({"role": "user", "content": text})
        final, t_in, t_out = "", 0, 0
        self.stop_flag = self.tools.stopped = False
        try:
            retried = False
            for step in range(MAX_STEPS):
                msg, (i, o) = self.ask_model()
                t_in, t_out = t_in + i, t_out + o
                if step == 0 and not retried and not msg.get("tool_calls") and is_false_refusal(msg.get("content")):
                    retried = True                  # a bare "I can't assist with that" to a normal task: ask once more
                    self.s["messages"].pop()
                    if self.sink and hasattr(self.sink, "retract"):
                        self.sink.retract()
                    continue
                if msg.get("tool_calls"):
                    self.run_tools(msg["tool_calls"])
                    save_session(self.s)
                    continue
                final = msg.get("content") or ""
                break
            else:
                final = "(stopped after %d steps; say 'go on' to continue)" % MAX_STEPS
                self.s["messages"].append({"role": "assistant", "content": final})
                self.out(final)
        finally:
            self._repair()
            save_session(self.s)
        if self.sink:
            self.gw.refresh(self._used())
            self.sink.usage(t_in, t_out)
        elif not self.quiet:
            self.gw.refresh(self._used())
            self.out(dim(self.usage_line(t_in, t_out)))
        return final

    def _used(self):
        us = self.s.get("usage", {})
        return us.get("in", 0) + us.get("out", 0)

    def _repair(self):
        """After an interrupt every tool call must have an answer, or the next request is refused."""
        msgs, fixed, i = self.s["messages"], [], 0
        while i < len(msgs):
            m = msgs[i]
            fixed.append(m)
            if m.get("role") == "assistant" and m.get("tool_calls"):
                have = set()
                j = i + 1
                while j < len(msgs) and msgs[j].get("role") == "tool":
                    have.add(msgs[j].get("tool_call_id"))
                    fixed.append(msgs[j])
                    j += 1
                for tc in m["tool_calls"]:
                    if tc["id"] not in have:
                        fixed.append({"role": "tool", "tool_call_id": tc["id"], "content": "not run: interrupted"})
                i = j
                continue
            i += 1
        self.s["messages"] = fixed

    def usage_line(self, t_in=None, t_out=None):
        us = self.s.get("usage", {})
        parts = []
        if t_in is not None:
            parts.append("%s in, %s out" % (fmt_tokens(t_in), fmt_tokens(t_out)))
        parts.append("session %s tokens" % fmt_tokens(us.get("in", 0) + us.get("out", 0)))
        left, total = self.gw.tokens_left(self.model, us.get("in", 0) + us.get("out", 0))
        if left is not None:
            parts.append(("%s of %s tokens left" % (fmt_tokens(left), fmt_tokens(total))) if total else "~%s tokens left" % fmt_tokens(left))
        return "  " + " · ".join(parts)

    def compact(self):
        msgs = self.s["messages"]
        if len(msgs) < 3:
            return "nothing to compact"
        transcript = []
        for m in msgs:
            c = m.get("content") or ""
            if m.get("tool_calls"):
                c += " [tools: %s]" % ", ".join("%s %s" % (t["function"]["name"], t["function"]["arguments"][:200]) for t in m["tool_calls"])
            transcript.append("%s: %s" % (m["role"], c[:3000]))
        req = {"model": self.model, "messages": [
            {"role": "system", "content": "Summarise this working session so the work can go on from the summary alone: the goal, "
             "decisions, files changed (paths), commands that matter and their results, open problems, the next steps. Be concrete."},
            {"role": "user", "content": "\n".join(transcript)[-150000:]}]}
        msg, usage = self.gw.chat(req)
        self._add_usage(usage)
        self.s["messages"] = [{"role": "user", "content": "[summary of the session so far]\n" + (msg.get("content") or "")},
                              {"role": "assistant", "content": "Understood. I will continue from this summary."}]
        save_session(self.s)
        return "compacted %d messages into a summary" % len(msgs)


# ---------------------------------------------------------------- REPL
HELP = """Commands:
  /help              this list
  /clear             start a new session in this folder (the old one stays saved)
  /compact           summarise the conversation to free context
  /cost, /usage      tokens used in this session and tokens left
  /model [id]        show or switch the model (/model list)
  /resume [id]       list saved sessions of this folder, or switch to one
  /sessions          all saved sessions
  /auto              approve every step without asking (again to turn off)
  /todo              show the todo list
  /exit              quit (Ctrl-D too)
End a line with \\ to write more lines. Ctrl-C stops the current answer or command."""


def _read_input(prompt):
    lines = []
    while True:
        line = input(prompt if not lines else "... ")
        if line.endswith("\\"):
            lines.append(line[:-1])
            continue
        lines.append(line)
        return "\n".join(lines)


def slash(agent, line):
    """Returns the agent to keep using (it can change), or None to quit."""
    cmd, _, arg = line[1:].partition(" ")
    arg = arg.strip()
    s = agent.s
    if cmd in ("exit", "quit", "q"):
        return None
    if cmd in ("help", "?"):
        say(HELP)
    elif cmd == "clear":
        ns = {"id": new_id(), "cwd": agent.tools.cwd, "created": time.time(), "model": agent.model, "messages": [],
              "usage": {"in": 0, "out": 0, "calls": 0}}
        save_session(ns)
        say(dim("new session %s" % ns["id"]))
        return Agent(agent.gw, ns, agent.ui, agent.stream)
    elif cmd == "compact":
        say(dim(agent.compact()))
    elif cmd in ("cost", "usage"):
        try:
            agent.gw.check()
        except (LpError, Allowance) as e:
            say(str(e))
        us = s.get("usage", {})
        say("session %s: %s calls, %s tokens in, %s tokens out" % (s["id"], us.get("calls", 0), fmt_tokens(us.get("in")),
                                                                  fmt_tokens(us.get("out"))))
        left, total = agent.gw.tokens_left(agent.model, agent._used())
        if left is not None:
            say(("%s of %s tokens left" % (fmt_tokens(left), fmt_tokens(total))) if total else
                "about %s tokens left" % fmt_tokens(left))
        if agent.gw.allow.get("resets_at"):
            say("usage resets: %s" % _when(agent.gw.allow["resets_at"]))
        say("More tokens: the plan or pay-as-you-go at %s · or apply for an AI grant at %s" % (PLAN_URL, GRANT_URL))
    elif cmd == "model":
        if not arg:
            say("model: %s" % agent.model)
        elif arg == "list":
            rows = agent.gw.usable_models()       # only what this account can use now
            for m in rows:
                say("  %s %s%s" % ("*" if m["id"] == agent.model else " ", m["id"], ("  (%s)" % m["label"]) if m.get("label") else ""))
            if not rows:
                say("could not list models")
        else:
            arg = agent.gw.model_id(arg)
            ms = agent.gw.usable()
            if ms and arg not in ms:
                say("%s isn't one this account can use; models: %s" % (arg, ", ".join(ms)))
            elif not ms and agent.gw.models() and arg not in agent.gw.models():
                say("not offered here; models: %s" % ", ".join(agent.gw.models()))
            else:
                s["model"] = arg
                s["model_auto"] = False
                save_session(s)
                say(dim("model: %s" % arg))
    elif cmd in ("resume", "sessions"):
        rows = list_sessions(None if cmd == "sessions" else agent.tools.cwd)
        if not arg:
            for x in rows[:20]:
                say("  %s  %s  %s" % (x["id"], time.strftime("%m-%d %H:%M", time.localtime(x.get("updated", 0))), session_title(x)))
            if not rows:
                say("no saved sessions")
        else:
            ns = load_session(arg)
            say(dim("resumed %s: %s" % (ns["id"], session_title(ns))))
            return Agent(agent.gw, ns, agent.ui, agent.stream)
    elif cmd == "auto":
        agent.ui.auto = not agent.ui.auto
        say("auto-approve is %s" % ("ON: every step runs without asking" if agent.ui.auto else "off"))
    elif cmd == "todo":
        agent.ui.todos(agent.tools.todos) if agent.tools.todos else say("no todo list")
    else:
        say("unknown command /%s (/help)" % cmd)
    return agent


def repl(agent):
    try:
        import readline  # noqa: F401  (line editing and history where available)
        hist = util.path("agent", "history")
        try:
            readline.read_history_file(hist)
        except OSError:
            pass
        import atexit
        atexit.register(lambda: readline.write_history_file(hist))
    except Exception:
        pass
    say(bold("lp agent") + dim("  %s · %s · /help · Ctrl-D to quit" % (agent.model, agent.tools.cwd)))
    if agent.s["messages"]:
        say(dim("  continuing %s: %s (%d messages)" % (agent.s["id"], session_title(agent.s), len(agent.s["messages"]))))
    last_int = 0.0
    while True:
        try:
            line = _read_input(_c("36", "> ") if _tty() else "> ")
        except EOFError:
            say("")
            break
        except KeyboardInterrupt:
            if time.time() - last_int < 2:
                say("")
                break
            last_int = time.time()
            say(dim("\n(Ctrl-C again to quit)"))
            continue
        line = line.strip()
        if not line:
            continue
        if line.startswith("/"):
            try:
                nxt = slash(agent, line)
            except (LpError, Allowance) as e:
                say(str(e))
                continue
            except KeyboardInterrupt:
                say(dim("\n(stopped)"))
                continue
            if nxt is None:
                break
            agent = nxt
            continue
        try:
            agent.turn(line)
        except KeyboardInterrupt:
            agent._repair()
            save_session(agent.s)
            say(dim("\n(stopped)"))
        except Allowance as e:
            say("\n" + str(e))
        except LpError as e:
            say("\nlp agent: %s" % e)
    say(dim("session saved: lp agent --resume %s" % agent.s["id"]))
    return 0


# ---------------------------------------------------------------- command
def named_for_run():
    """The person named the model for this run in the environment (LP_AGENT_MODEL, LP_MODEL): strict like -m, no quiet fallback."""
    return bool(os.environ.get("LP_AGENT_MODEL") or os.environ.get("LP_MODEL"))


def _chosen_model():
    """The model the person chose: LP_AGENT_MODEL, else `lp models use` / `lp settings` (this folder, this computer, the account as
    last seen here). None when nothing was chosen: the account's Smarter, else Default, is picked then (Gateway.default_model)."""
    if os.environ.get("LP_AGENT_MODEL"):
        return os.environ["LP_AGENT_MODEL"]
    try:
        from . import settings
        e = settings.effective(remote=False)
        m = e["settings"]["model"] if e["from"].get("model") not in (None, "default") else None
        return None if str(m or "").startswith("own:") else m      # own keys: lp ask/chat only, for now
    except Exception:
        return None


DENIED_EXIT = 4      # -p: the model answered, but steps it needed were not run (no --auto): scripts must notice


def cmd_agent(a):
    if a.cwd and not os.path.isdir(os.path.expanduser(a.cwd)):      # before any call, any session (r2-cli-agent-cwd-missing-folder-accepted)
        raise LpError("no such folder %s" % a.cwd)
    cwd = os.path.abspath(os.path.expanduser(a.cwd) if a.cwd else os.getcwd())
    if a.list:
        rows = list_sessions(None if a.all else cwd)
        for x in rows[:50]:
            say("%s  %s  %-40s %s" % (x["id"], time.strftime("%m-%d %H:%M", time.localtime(x.get("updated", 0))),
                                      session_title(x)[:40], x.get("cwd", "")))
        if not rows:
            say("no saved sessions%s" % ("" if a.all else " in this folder (--all for every folder)"))
        return 0
    if a.resume:
        s = load_session(a.resume)
        if not os.path.isdir(s.get("cwd", "")):
            s["cwd"] = cwd
    elif a.cont:
        rows = list_sessions(cwd)
        if not rows:
            raise LpError("no saved session in this folder to continue (lp agent --list --all)")
        s = rows[0]
    else:
        s = {"id": new_id(), "cwd": cwd, "created": time.time(), "messages": [], "usage": {"in": 0, "out": 0, "calls": 0}}
    if a.model:
        if str(a.model).startswith("own:"):    # it asked to sign in and apply for a grant, which an own key needs neither of (r4-keys-agent-local-own-key-grant-text)
            raise LpError("lp agent does not run on own keys yet: lp ask -m %s or lp chat do. lp agent runs on your LogicPacks plan "
                          "(lp login)." % a.model, code=2)
        s["model"], s["model_auto"] = a.model, False
    if not s.get("model") and _chosen_model():      # LP_AGENT_MODEL, or `lp models use` / `lp settings`; else Smarter/Default below
        # a saved setting can name a model this account can't use (any more): that one moves on to a usable model, said once
        # named for this run (LP_AGENT_MODEL or LP_MODEL, as -m): strict, as in lp ask and lp chat; never a quiet switch
        s["model"], s["model_auto"] = _chosen_model(), not named_for_run()
    prompt = a.prompt
    if prompt is None and a.task:
        prompt = " ".join(a.task)
    if prompt == "-" or (prompt is None and not sys.stdin.isatty() and not a.cont and not a.resume):
        prompt = sys.stdin.read().strip()
    if prompt is not None and not prompt.strip():     # "   " is no task, as "" is: refused, never charged
        raise LpError("no task: give one with -p \"...\" or start lp agent in a terminal")
    gw = Gateway()
    if not s.get("model"):
        s["model_auto"] = True              # picked here: a refusal for this account moves it to the next usable model
        try:
            s["model"] = gw.default_model()
        except Allowance:
            s["model"] = DEFAULT_MODEL      # the first request says what is missing, in the usual words
    elif a.model:
        try:
            s["model"] = gw.model_id(s["model"])    # -m smarter / -m default: the labels name the gateway's ids
        except (Allowance, LpError):
            pass
    if prompt:                                         # one task, no questions
        ui = UI(auto=a.auto, interactive=False)
        ag = Agent(gw, s, ui, stream=not a.json, quiet=a.json)
        try:
            final = ag.turn(prompt)
        except Allowance as e:
            if a.json:
                print(json.dumps({"ok": False, "error": str(e), "session": s["id"]}))
            else:
                say(str(e), err=True)
            return 3
        why = None
        if ag.denied:                    # r2-cli-agent-print-denied-exits-zero: nothing it needed to change was done
            n = len(ag.denied)
            why = "%s not run without --auto: %s. Run it again with --auto to allow %s." % (
                "1 step was" if n == 1 else "%d steps were" % n, "; ".join(ag.denied[:5]), "it" if n == 1 else "them")
        if a.json:
            us = s.get("usage", {})
            print(json.dumps(dict({"ok": not why, "answer": final, "session": s["id"], "tokens": {"in": us.get("in"), "out": us.get("out")}},
                                  **({"error": why, "denied": ag.denied} if why else {}))))
        elif why:
            say("lp: " + why, err=True)
        return DENIED_EXIT if why else 0
    if not sys.stdin.isatty():
        raise LpError("no task: give one with -p \"...\" or start lp agent in a terminal")
    try:
        gw.resolve()
    except Allowance as e:
        say(str(e))
        return 3
    return repl(Agent(gw, s, UI(auto=a.auto, interactive=True)))


def agent_main(a):
    """`lp agent` as the parser runs it: --json keeps its promise when something fails (one JSON line {ok: false, error}) and
    --list --json lists the sessions as JSON."""
    if getattr(a, "list", False) and getattr(a, "json", False):
        cwd = os.path.abspath(os.path.expanduser(a.cwd) if a.cwd else os.getcwd())
        rows = list_sessions(None if a.all else cwd)
        print(json.dumps([{"id": x["id"], "title": session_title(x), "cwd": x.get("cwd"), "model": x.get("model"),
                           "updated": x.get("updated"), "usage": x.get("usage")} for x in rows[:50]]))
        return 0
    try:
        return cmd_agent(a)
    except (LpError, Allowance) as e:
        if not getattr(a, "json", False):
            raise
        print(json.dumps({"ok": False, "error": str(e)}))
        return getattr(e, "code", 3) if isinstance(e, LpError) else 3


def add_parsers(sub):
    x = sub.add_parser("agent", help="a light coding and ops agent in your terminal (multi-turn, tools, sessions; uses your LogicPacks AI tokens)",
                       description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    x.add_argument("task", nargs="*", help="a task to run once (same as -p)")
    x.add_argument("-p", "--print", dest="prompt", metavar="TASK", help="run one task without questions and print the answer ('-' reads stdin)")
    x.add_argument("-c", "--continue", dest="cont", action="store_true", help="continue the last session in this folder")
    x.add_argument("-r", "--resume", metavar="ID", help="continue a saved session")
    x.add_argument("--list", action="store_true", help="saved sessions of this folder")
    x.add_argument("--all", action="store_true", help="with --list: every folder")
    x.add_argument("-m", "--model", help="model id or label (default: lp models use / lp settings, else Smarter, else Default, else the first model this account can use; lp ai check lists them)")
    x.add_argument("--auto", "--yes", dest="auto", action="store_true", help="approve every step without asking")
    x.add_argument("--cwd", help="work in this folder")
    x.add_argument("--json", action="store_true", help="with -p: one JSON line {ok, answer, session, tokens} ({ok: false, error} when it "
                                                       "fails); with --list: the sessions as JSON")
    x.add_argument("--tui", action="store_true", help="the full-screen agent (new): steps on one line each, diffs with approve/deny, "
                   "plan/ask/auto modes, /undo, @file mentions, Esc stops")
    x.set_defaults(fn=agent_main)
