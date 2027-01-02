"""A fake mail provider on 127.0.0.1 for lpc mail / lpmail end-to-end tests: an IMAP4rev1 subset and an SMTP submission server
that share one in-memory store, so a message sent over SMTP shows up in the recipient's INBOX over IMAP. Stdlib only.

    from tests.fakes.fake_imap_smtp import FakeMail
    fm = FakeMail({"alice@test.lp": "<app password>", "bob@test.lp": "<other>"}).start()
    fm.imap_port, fm.smtp_port                      # plain TCP on 127.0.0.1 (lpmail allows plain only to loopback)
    fm.seed("alice@test.lp", raw_bytes, flags=())    # put a message in a mailbox (INBOX by default)
    fm.messages("bob@test.lp", "INBOX")             # [(uid, flags, raw)]
    fm.smtp_log, fm.auth_log, fm.imap_log           # what the client did (never a password)
    fm.stop()

    python3 -m tests.fakes.fake_imap_smtp alice@test.lp:pw bob@test.lp:pw2    # run it by hand; prints the ports as JSON

IMAP: CAPABILITY, NOOP, LOGOUT, LOGIN, AUTHENTICATE PLAIN, LIST, LSUB, SELECT, EXAMINE, STATUS, CREATE, FETCH / UID FETCH
(UID FLAGS INTERNALDATE RFC822.SIZE BODYSTRUCTURE ENVELOPE-less, BODY[...] / BODY.PEEK[...] with HEADER, HEADER.FIELDS (...),
TEXT and partials, RFC822, RFC822.HEADER), SEARCH / UID SEARCH (ALL, TEXT, BODY, SUBJECT, FROM, TO, SEEN, UNSEEN, FLAGGED,
ANSWERED, UID, NOT, CHARSET), STORE / UID STORE, APPEND, COPY / UID COPY, UID MOVE, EXPUNGE / UID EXPUNGE, CLOSE.
Synchronising and LITERAL+ literals in commands. No IDLE, no STARTTLS (loopback only; neither is advertised).
SMTP: EHLO/HELO, AUTH PLAIN (initial response or 334) and AUTH LOGIN, MAIL/RCPT/DATA (dot-unstuffing), RSET, NOOP, QUIT.
MAIL needs AUTH. Messages to a known user land in that user's INBOX; every envelope is recorded in smtp_log.
A wrong password gets NO / 535 and the attempt is logged as {"user", "mech", "ok": False}: the password itself is never kept.
"""
import base64
import email
import email.header
import email.policy
import email.utils
import json
import re
import socketserver
import sys
import threading
import time

FOLDERS = (("INBOX", ""), ("Sent", "\\Sent"), ("Drafts", "\\Drafts"), ("Trash", "\\Trash"))


class Msg:
    __slots__ = ("uid", "flags", "raw", "date")

    def __init__(self, uid, raw, flags=(), date=None):
        self.uid, self.raw, self.flags, self.date = uid, raw, set(flags), date or time.time()


class Box:
    def __init__(self, name, special=""):
        self.name, self.special = name, special
        self.uidvalidity = int(time.time()) % 100000 + 1
        self.uidnext = 1
        self.msgs = []

    def add(self, raw, flags=(), date=None):
        m = Msg(self.uidnext, raw, flags, date)
        self.uidnext += 1
        self.msgs.append(m)
        return m


def crlf(raw):
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    return re.sub(rb"\r?\n", b"\r\n", raw)


# ------------------------------------------------------------------ IMAP wire helpers
def q(s):
    """An IMAP string: quoted when plain ASCII without quote/backslash/CRLF, else a literal; None -> NIL."""
    if s is None:
        return b"NIL"
    b = s if isinstance(s, bytes) else str(s).encode("utf-8")
    if all(0x20 <= c < 0x7f for c in b) and b'"' not in b and b"\\" not in b:
        return b'"' + b + b'"'
    return b"{%d}\r\n" % len(b) + b


def tokenize(b, i=0, nested=False):
    """Parse a command line (after literals were read in) into atoms (str), strings (bytes) and lists."""
    out = []
    n = len(b)
    while i < n:
        c = b[i:i + 1]
        if c == b" ":
            i += 1
        elif c in (b"\r", b"\n"):
            i += 1
            if not nested:
                break
        elif c == b")":
            i += 1
            if nested:
                return out, i
        elif c == b"(":
            sub, i = tokenize(b, i + 1, True)
            out.append(sub)
        elif c == b'"':
            i += 1
            s = bytearray()
            while i < n and b[i:i + 1] != b'"':
                if b[i:i + 1] == b"\\" and i + 1 < n:
                    i += 1
                s += b[i:i + 1]
                i += 1
            i += 1
            out.append(bytes(s))
        elif c == b"{":
            j = b.index(b"}", i)
            ln = int(b[i + 1:j].rstrip(b"+"))
            j += 1
            if b[j:j + 2] == b"\r\n":
                j += 2
            out.append(bytes(b[j:j + ln]))
            i = j + ln
        else:
            start, depth = i, 0
            while i < n:
                ch = b[i:i + 1]
                if ch == b"[":
                    depth += 1
                elif ch == b"]":
                    depth -= 1
                elif depth <= 0 and ch in (b" ", b"(", b")", b"\r", b"\n"):
                    break
                i += 1
            out.append(b[start:i].decode("utf-8", "replace"))
    return out, i


def text(t):
    if isinstance(t, bytes):
        return t.decode("utf-8", "replace")
    return t if isinstance(t, str) else ""


def seqset(spec, top):
    """Numbers in an IMAP sequence set ('1:3,7,9:*'), '*' = top."""
    got = set()
    for part in str(spec).split(","):
        if ":" in part:
            a, b = part.split(":", 1)
            a = top if a == "*" else int(a)
            b = top if b == "*" else int(b)
            lo, hi = min(a, b), max(a, b)
            got.update(range(lo, hi + 1))
        elif part:
            got.add(top if part == "*" else int(part))
    return got


def imap_date(ts):
    return time.strftime("%d-%b-%Y %H:%M:%S +0000", time.gmtime(ts))


def decoded_text(raw):
    """Header values (decoded) and text parts (transfer-decoded) of a message, for SEARCH."""
    m = email.message_from_bytes(raw, policy=email.policy.compat32)
    bits = []
    for k, v in m.items():
        try:
            bits.append("%s: %s" % (k, str(email.header.make_header(email.header.decode_header(v)))))
        except Exception:
            bits.append("%s: %s" % (k, v))
    body = []
    for p in m.walk():
        if p.get_content_maintype() == "text":
            pl = p.get_payload(decode=True) or b""
            body.append(pl.decode(p.get_content_charset() or "utf-8", "replace"))
    return "\n".join(bits), "\n".join(body)


def header_value(raw, name):
    m = email.message_from_bytes(raw, policy=email.policy.compat32)
    v = m.get(name) or ""
    try:
        return str(email.header.make_header(email.header.decode_header(v)))
    except Exception:
        return v


def split_message(raw):
    k = raw.find(b"\r\n\r\n")
    if k < 0:
        return raw, b""
    return raw[:k + 2], raw[k + 4:]


def header_fields(raw, names, negate=False):
    head, _ = split_message(raw)
    want = {n.upper() for n in names}
    out, keep = [], False
    for line in head.split(b"\r\n"):
        if not line:
            continue
        if line[:1] in (b" ", b"\t"):
            if keep:
                out.append(line)
            continue
        name = line.split(b":", 1)[0].decode("latin-1").strip().upper()
        keep = (name in want) != negate
        if keep:
            out.append(line)
    return b"".join(x + b"\r\n" for x in out) + b"\r\n"


def bodystructure(part):
    """RFC 3501 BODYSTRUCTURE of an email.message part (enough for clients to see parts and attachments)."""
    if part.is_multipart():
        kids = b"".join(bodystructure(p) for p in part.get_payload())
        return b"(" + kids + b" " + q(part.get_content_subtype().upper()) + b")"
    params = [(k, v) for k, v in part.get_params(header="content-type") or []][1:]
    fields = []
    for k, v in params:
        if isinstance(v, tuple):
            v = email.utils.collapse_rfc2231_value(v)
        fields += [q(k.upper()), q(v)]
    plist = b"(" + b" ".join(fields) + b")" if fields else b"NIL"
    payload = part.get_payload(decode=False)
    body = payload.encode("utf-8", "replace") if isinstance(payload, str) else b""
    enc = (part.get("Content-Transfer-Encoding") or "7BIT").upper()
    main, sub = part.get_content_maintype().upper(), part.get_content_subtype().upper()
    dsp = b"NIL"
    cd = part.get("Content-Disposition")
    if cd:
        dtype = cd.split(";", 1)[0].strip().upper()
        fn = part.get_filename()
        dsp = b"(" + q(dtype) + b" " + (b"(" + q("FILENAME") + b" " + q(fn) + b")" if fn else b"NIL") + b")"
    s = b"(" + q(main) + b" " + q(sub) + b" " + plist + b" NIL NIL " + q(enc) + b" %d" % len(body)
    if main == "TEXT":
        s += b" %d" % body.count(b"\n")
    return s + b" NIL " + dsp + b" NIL)"


# ------------------------------------------------------------------ the store
class Store:
    def __init__(self, users):
        self.lock = threading.RLock()
        self.users = dict(users)
        self.boxes = {u: {name: Box(name, sp) for name, sp in FOLDERS} for u in self.users}

    def check(self, user, pw):
        return user in self.users and self.users[user] == pw

    def box(self, user, name):
        bx = self.boxes.get(user, {})
        if name.upper() == "INBOX":
            name = "INBOX"
        return bx.get(name)

    def deliver(self, rcpt, raw):
        with self.lock:
            b = self.box(rcpt.lower(), "INBOX")
            if b is not None:
                b.add(raw, (), time.time())
                return True
        return False


# ------------------------------------------------------------------ IMAP
class ImapHandler(socketserver.StreamRequestHandler):
    timeout = 60

    def setup(self):
        super().setup()
        self.user, self.sel, self.readonly = None, None, False
        self.fake = self.server.fake

    def send(self, b):
        if isinstance(b, str):
            b = b.encode("utf-8")
        self.wfile.write(b)
        self.wfile.flush()

    def read_command(self):
        """One command with its literals (the line ends with {n} or {n+}: answer '+' for the synchronising kind)."""
        buf = b""
        while True:
            line = self.rfile.readline(1 << 20)
            if not line:
                return None
            buf += line
            m = re.search(rb"\{(\d+)(\+?)\}\r?\n$", line)
            if not m:
                return buf
            if not m.group(2):
                self.send(b"+ go ahead\r\n")
            buf += self.rfile.read(int(m.group(1)))

    def handle(self):
        self.send(b"* OK [CAPABILITY IMAP4rev1 AUTH=PLAIN] fake IMAP ready\r\n")
        while True:
            try:
                raw = self.read_command()
            except (OSError, ValueError):
                return
            if raw is None:
                return
            toks, _ = tokenize(raw)
            if len(toks) < 2 or not isinstance(toks[0], str):
                self.send(b"* BAD no tag\r\n")
                continue
            tag, cmd, args = toks[0], text(toks[1]).upper(), toks[2:]
            if cmd == "UID" and args:
                cmd, args, by_uid = "UID " + text(args[0]).upper(), args[1:], True
            else:
                by_uid = False
            self.fake._log_imap(self.user, cmd)
            try:
                done = self.dispatch(tag, cmd, args, by_uid)
            except Exception as e:                 # a fake: say BAD, keep the connection
                self.send("%s BAD %s: %s\r\n" % (tag, type(e).__name__, str(e)[:100]))
                continue
            if done == "bye":
                return

    def ok(self, tag, msg="done"):
        self.send("%s OK %s\r\n" % (tag, msg))

    def caps(self):
        return "IMAP4rev1 AUTH=PLAIN UIDPLUS MOVE"

    def dispatch(self, tag, cmd, args, by_uid):
        f = self.fake
        if cmd == "CAPABILITY":
            self.send("* CAPABILITY %s\r\n" % self.caps())
            return self.ok(tag)
        if cmd == "NOOP" or cmd == "CHECK":
            if self.sel:
                self.send("* %d EXISTS\r\n" % len(self.sel.msgs))
            return self.ok(tag)
        if cmd == "LOGOUT":
            self.send(b"* BYE bye\r\n")
            self.ok(tag)
            return "bye"
        if cmd in ("STARTTLS", "IDLE", "COMPRESS", "ENABLE"):
            return self.send("%s BAD %s is not offered here\r\n" % (tag, cmd))
        if cmd == "LOGIN":
            user, pw = text(args[0]), text(args[1])
            return self._login(tag, user, pw, "LOGIN")
        if cmd == "AUTHENTICATE":
            mech = text(args[0]).upper()
            if mech != "PLAIN":
                return self.send("%s NO unsupported mechanism\r\n" % tag)
            if len(args) > 1:
                ir = text(args[1])
            else:
                self.send(b"+ \r\n")
                ir = self.rfile.readline(1 << 16).decode("ascii", "replace").strip()
            try:
                _, user, pw = base64.b64decode(ir).decode("utf-8").split("\0", 2)
            except Exception:
                return self.send("%s BAD bad PLAIN response\r\n" % tag)
            return self._login(tag, user, pw, "AUTHENTICATE PLAIN")
        if not self.user:
            return self.send("%s NO sign in first\r\n" % tag)
        with f.store.lock:
            return self._authed(tag, cmd, args, by_uid)

    def _login(self, tag, user, pw, mech):
        ok = self.fake.store.check(user.lower(), pw)
        self.fake._log_auth("imap", user, mech, ok)
        if not ok:
            return self.send("%s NO [AUTHENTICATIONFAILED] invalid credentials\r\n" % tag)
        self.user = user.lower()
        return self.ok(tag, "[CAPABILITY %s] signed in" % self.caps())

    def _authed(self, tag, cmd, args, by_uid):
        st = self.fake.store
        if cmd in ("LIST", "LSUB"):
            pat = text(args[1]) if len(args) > 1 else "*"
            rx = re.compile("^" + re.escape(pat).replace("\\*", ".*").replace("%", "[^/]*") + "$", re.I)
            for name, b in st.boxes[self.user].items():
                if rx.match(name):
                    flags = "\\HasNoChildren" + (" " + b.special if b.special else "")
                    self.send(b"* " + cmd.encode() + b" (" + flags.encode() + b') "/" ' + q(name) + b"\r\n")
            return self.ok(tag)
        if cmd == "CREATE":
            name = text(args[0])
            st.boxes[self.user].setdefault(name, Box(name))
            return self.ok(tag)
        if cmd == "STATUS":
            b = st.box(self.user, text(args[0]))
            if b is None:
                return self.send("%s NO no such mailbox\r\n" % tag)
            unseen = sum(1 for m in b.msgs if "\\Seen" not in m.flags)
            self.send(b"* STATUS " + q(b.name) + b" (MESSAGES %d UIDNEXT %d UIDVALIDITY %d UNSEEN %d)\r\n"
                      % (len(b.msgs), b.uidnext, b.uidvalidity, unseen))
            return self.ok(tag)
        if cmd in ("SELECT", "EXAMINE"):
            b = st.box(self.user, text(args[0]))
            if b is None:
                self.sel = None
                return self.send("%s NO no such mailbox\r\n" % tag)
            self.sel, self.readonly = b, cmd == "EXAMINE"
            self.send("* FLAGS (\\Answered \\Flagged \\Deleted \\Seen \\Draft)\r\n* %d EXISTS\r\n* 0 RECENT\r\n"
                      "* OK [UIDVALIDITY %d] UIDs valid\r\n* OK [UIDNEXT %d] next\r\n" % (len(b.msgs), b.uidvalidity, b.uidnext))
            return self.ok(tag, "[READ-%s] selected" % ("ONLY" if self.readonly else "WRITE"))
        if cmd == "APPEND":
            b = st.box(self.user, text(args[0]))
            if b is None:
                return self.send("%s NO [TRYCREATE] no such mailbox\r\n" % tag)
            flags = next((x for x in args[1:-1] if isinstance(x, list)), [])
            m = b.add(crlf(args[-1]), [text(x) for x in flags])
            self.fake._log_imap(self.user, "APPEND " + b.name)
            return self.ok(tag, "[APPENDUID %d %d] appended" % (b.uidvalidity, m.uid))
        if self.sel is None:
            return self.send("%s NO select a mailbox first\r\n" % tag)
        b = self.sel
        if cmd == "CLOSE":
            self._expunge(None, quiet=True)
            self.sel = None
            return self.ok(tag)
        if cmd in ("FETCH", "UID FETCH"):
            for seq, m in self._pick(text(args[0]), by_uid):
                self.send(b"* %d FETCH (" % seq + self._fetch(m, args[1], by_uid) + b")\r\n")
            return self.ok(tag)
        if cmd in ("SEARCH", "UID SEARCH"):
            hits = [(i + 1, m) for i, m in enumerate(b.msgs) if self._match(m, i + 1, list(args))]
            self.send("* SEARCH%s\r\n" % "".join(" %d" % (m.uid if by_uid else s) for s, m in hits))
            return self.ok(tag)
        if cmd in ("STORE", "UID STORE"):
            op = text(args[1]).upper()
            flags = {text(x) for x in (args[2] if isinstance(args[2], list) else args[2:])}
            for seq, m in self._pick(text(args[0]), by_uid):
                if op.startswith("+"):
                    m.flags |= flags
                elif op.startswith("-"):
                    m.flags -= flags
                else:
                    m.flags = set(flags)
                if not op.endswith(".SILENT"):
                    self.send("* %d FETCH (FLAGS (%s)%s)\r\n" % (seq, " ".join(sorted(m.flags)), " UID %d" % m.uid if by_uid else ""))
            return self.ok(tag)
        if cmd in ("COPY", "UID COPY", "UID MOVE", "MOVE"):
            dest = st.box(self.user, text(args[1]))
            if dest is None:
                return self.send("%s NO [TRYCREATE] no such mailbox\r\n" % tag)
            picked = self._pick(text(args[0]), by_uid)
            for _, m in picked:
                dest.add(m.raw, m.flags)
            if "MOVE" in cmd:
                for _, m in picked:
                    m.flags.add("\\Deleted")
                self._expunge({m.uid for _, m in picked})
            return self.ok(tag)
        if cmd in ("EXPUNGE", "UID EXPUNGE"):
            self._expunge(seqset(text(args[0]), b.uidnext) if cmd == "UID EXPUNGE" else None)
            return self.ok(tag)
        return self.send("%s BAD unknown command %s\r\n" % (tag, cmd))

    def _expunge(self, uids, quiet=False):
        b = self.sel
        i = 0
        while i < len(b.msgs):
            m = b.msgs[i]
            if "\\Deleted" in m.flags and (uids is None or m.uid in uids):
                del b.msgs[i]
                if not quiet:
                    self.send("* %d EXPUNGE\r\n" % (i + 1))
            else:
                i += 1

    def _pick(self, spec, by_uid):
        b = self.sel
        if not b.msgs:
            return []
        if by_uid:
            want = seqset(spec, b.msgs[-1].uid)
            return [(i + 1, m) for i, m in enumerate(b.msgs) if m.uid in want]
        want = seqset(spec, len(b.msgs))
        return [(i, b.msgs[i - 1]) for i in sorted(want) if 1 <= i <= len(b.msgs)]

    def _fetch(self, m, items, by_uid):
        if isinstance(items, str):
            items = {"ALL": ["FLAGS", "INTERNALDATE", "RFC822.SIZE"], "FAST": ["FLAGS", "INTERNALDATE", "RFC822.SIZE"],
                     "FULL": ["FLAGS", "INTERNALDATE", "RFC822.SIZE", "BODYSTRUCTURE"]}.get(items.upper(), [items])
        items = [text(x) for x in items if not isinstance(x, list)]
        if by_uid and not any(x.upper() == "UID" for x in items):
            items = ["UID"] + items
        parts, set_seen = [], False
        for it in items:
            u = it.upper()
            if u == "UID":
                parts.append(b"UID %d" % m.uid)
            elif u == "FLAGS":
                continue                                   # added last (a non-PEEK BODY[] may set \Seen)
            elif u == "INTERNALDATE":
                parts.append(b"INTERNALDATE " + q(imap_date(m.date)))
            elif u == "RFC822.SIZE":
                parts.append(b"RFC822.SIZE %d" % len(m.raw))
            elif u in ("BODYSTRUCTURE", "BODY"):
                parts.append(u.encode() + b" " + bodystructure(email.message_from_bytes(m.raw, policy=email.policy.compat32)))
            elif u in ("RFC822", "RFC822.HEADER", "RFC822.TEXT"):
                head, body = split_message(m.raw)
                data = {"RFC822": m.raw, "RFC822.HEADER": head + b"\r\n", "RFC822.TEXT": body}[u]
                set_seen = set_seen or u != "RFC822.HEADER"
                parts.append(u.encode() + b" " + b"{%d}\r\n" % len(data) + data)
            else:
                mm = re.match(r"^BODY(\.PEEK)?\[(.*)\](?:<(\d+)\.(\d+)>)?$", it, re.I | re.S)
                if not mm:
                    raise ValueError("fetch item %s" % it)
                peek, sec = mm.group(1), mm.group(2)
                su = sec.upper()
                head, body = split_message(m.raw)
                if su == "":
                    data = m.raw
                elif su == "HEADER":
                    data = head + b"\r\n"
                elif su == "TEXT":
                    data = body
                elif su.startswith("HEADER.FIELDS"):
                    names = re.findall(r"[^\s()]+", sec[sec.index("(") + 1:sec.rindex(")")])
                    data = header_fields(m.raw, names, negate=su.startswith("HEADER.FIELDS.NOT"))
                else:
                    raise ValueError("section %s" % sec)
                key = "BODY[%s]" % sec
                if mm.group(3) is not None:
                    start, ln = int(mm.group(3)), int(mm.group(4))
                    data = data[start:start + ln]
                    key += "<%d>" % start
                if not peek:
                    set_seen = True
                parts.append(key.encode() + b" {%d}\r\n" % len(data) + data)
        if set_seen and not self.readonly:
            m.flags.add("\\Seen")
        if any(x.upper() == "FLAGS" for x in items) or set_seen:
            parts.append(("FLAGS (%s)" % " ".join(sorted(m.flags))).encode())
        return b" ".join(parts)

    def _match(self, m, seq, crit):
        """SEARCH criteria (implicit AND) against one message."""
        while crit:
            c = crit.pop(0)
            if isinstance(c, list):
                if not self._match(m, seq, list(c)):
                    return False
                continue
            k = text(c).upper()
            if k == "CHARSET":
                crit.pop(0)
            elif k == "ALL":
                pass
            elif k == "NOT":
                nxt = crit.pop(0)
                sub = [nxt] + ([crit.pop(0)] if text(nxt).upper() in ("TEXT", "BODY", "SUBJECT", "FROM", "TO", "UID") else [])
                if self._match(m, seq, sub):
                    return False
            elif k in ("SEEN", "UNSEEN", "FLAGGED", "UNFLAGGED", "ANSWERED", "UNANSWERED", "DELETED", "UNDELETED"):
                flag = "\\" + k.replace("UN", "", 1).capitalize() if k.startswith("UN") else "\\" + k.capitalize()
                has = flag in m.flags
                if has == k.startswith("UN"):
                    return False
            elif k in ("TEXT", "BODY", "SUBJECT", "FROM", "TO"):
                needle = text(crit.pop(0)).lower()
                heads, body = decoded_text(m.raw)
                hay = {"TEXT": heads + "\n" + body, "BODY": body}.get(k) or header_value(m.raw, k.capitalize())
                if needle not in hay.lower():
                    return False
            elif k == "UID":
                if m.uid not in seqset(text(crit.pop(0)), self.sel.msgs[-1].uid if self.sel.msgs else 0):
                    return False
            elif re.match(r"^[\d:*,]+$", k):
                if seq not in seqset(k, len(self.sel.msgs)):
                    return False
            else:
                raise ValueError("search key %s" % k)
        return True


# ------------------------------------------------------------------ SMTP
class SmtpHandler(socketserver.StreamRequestHandler):
    timeout = 60

    def reply(self, s):
        self.wfile.write((s + "\r\n").encode("utf-8"))
        self.wfile.flush()

    def line(self):
        b = self.rfile.readline(1 << 20)
        if not b:
            return None
        return b.decode("utf-8", "replace").rstrip("\r\n")

    def handle(self):
        fake = self.server.fake
        user, env_from, rcpts = None, None, []
        self.reply("220 fake.lp ESMTP ready")
        while True:
            try:
                ln = self.line()
            except (OSError, ValueError):
                return
            if ln is None:
                return
            verb = ln.split(" ", 1)[0].upper()
            arg = ln[len(verb):].strip()
            if verb == "EHLO":
                self.reply("250-fake.lp hello\r\n250-SIZE 52428800\r\n250-8BITMIME\r\n250 AUTH PLAIN LOGIN")
            elif verb == "HELO":
                self.reply("250 fake.lp")
            elif verb == "AUTH":
                mech, _, ir = arg.partition(" ")
                mech = mech.upper()
                if mech == "PLAIN":
                    if not ir:
                        self.reply("334 ")
                        ir = self.line() or ""
                    try:
                        _, u, pw = base64.b64decode(ir).decode("utf-8").split("\0", 2)
                    except Exception:
                        self.reply("501 bad PLAIN response")
                        continue
                elif mech == "LOGIN":
                    self.reply("334 VXNlcm5hbWU6")
                    u = base64.b64decode(self.line() or "").decode("utf-8", "replace")
                    self.reply("334 UGFzc3dvcmQ6")
                    pw = base64.b64decode(self.line() or "").decode("utf-8", "replace")
                else:
                    self.reply("504 unsupported mechanism")
                    continue
                ok = fake.store.check(u.lower(), pw)
                fake._log_auth("smtp", u, "AUTH " + mech, ok)
                if ok:
                    user = u.lower()
                    self.reply("235 2.7.0 authenticated")
                else:
                    self.reply("535 5.7.8 invalid credentials")
            elif verb == "MAIL":
                if not user:
                    self.reply("530 5.7.0 authentication required")
                    continue
                mm = re.match(r"FROM:\s*<([^>]*)>", arg, re.I)
                env_from, rcpts = (mm.group(1) if mm else ""), []
                self.reply("250 ok")
            elif verb == "RCPT":
                mm = re.match(r"TO:\s*<([^>]*)>", arg, re.I)
                if env_from is None or not mm:
                    self.reply("503 MAIL first")
                    continue
                rcpts.append(mm.group(1))
                self.reply("250 ok")
            elif verb == "DATA":
                if not rcpts:
                    self.reply("503 RCPT first")
                    continue
                self.reply("354 end with <CRLF>.<CRLF>")
                data = bytearray()
                while True:
                    b = self.rfile.readline(1 << 22)
                    if not b or b in (b".\r\n", b".\n"):
                        break
                    if b.startswith(b".."):
                        b = b[1:]
                    data += b
                raw = crlf(bytes(data))
                delivered = [r for r in rcpts if fake.store.deliver(r, raw)]
                fake._log_smtp({"auth_user": user, "mail_from": env_from, "rcpts": list(rcpts), "delivered": delivered,
                                "data": raw})
                env_from, rcpts = None, []
                self.reply("250 2.0.0 queued")
            elif verb == "RSET":
                env_from, rcpts = None, []
                self.reply("250 ok")
            elif verb == "NOOP":
                self.reply("250 ok")
            elif verb == "QUIT":
                self.reply("221 bye")
                return
            elif verb == "STARTTLS":
                self.reply("502 STARTTLS is not offered here (loopback test server)")
            else:
                self.reply("502 unknown command")


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


class FakeMail:
    def __init__(self, users, host="127.0.0.1"):
        self.store = Store({u.lower(): p for u, p in users.items()})
        self.host = host
        self.smtp_log, self.auth_log, self.imap_log = [], [], []
        self._servers = []
        self.imap_port = self.smtp_port = None

    def start(self):
        for handler, attr in ((ImapHandler, "imap_port"), (SmtpHandler, "smtp_port")):
            s = _Server((self.host, 0), handler)
            s.fake = self
            threading.Thread(target=s.serve_forever, daemon=True, name="fake-" + attr).start()
            self._servers.append(s)
            setattr(self, attr, s.server_address[1])
        return self

    def stop(self):
        for s in self._servers:
            s.shutdown()
            s.server_close()
        self._servers = []

    def __enter__(self):
        return self.start()

    def __exit__(self, *a):
        self.stop()

    # the store, for tests
    def seed(self, user, raw, folder="INBOX", flags=(), date=None):
        with self.store.lock:
            return self.store.box(user.lower(), folder).add(crlf(raw), flags, date).uid

    def messages(self, user, folder="INBOX"):
        with self.store.lock:
            return [(m.uid, set(m.flags), m.raw) for m in self.store.box(user.lower(), folder).msgs]

    def flags(self, user, uid, folder="INBOX"):
        return next((f for u, f, _ in self.messages(user, folder) if u == uid), None)

    def _log_auth(self, proto, user, mech, ok):
        with self.store.lock:
            self.auth_log.append({"proto": proto, "user": user, "mech": mech, "ok": ok, "t": time.time()})

    def _log_smtp(self, d):
        with self.store.lock:
            self.smtp_log.append(d)

    def _log_imap(self, user, cmd):
        with self.store.lock:
            self.imap_log.append((user, cmd))


def main(argv):
    users = dict(a.split(":", 1) for a in argv) or {"alice@test.lp": "alicepw", "bob@test.lp": "bobpw"}
    fm = FakeMail(users).start()
    print(json.dumps({"imap": "127.0.0.1:%d" % fm.imap_port, "smtp": "127.0.0.1:%d" % fm.smtp_port, "users": sorted(users)}))
    sys.stdout.flush()
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        fm.stop()


if __name__ == "__main__":
    main(sys.argv[1:])
