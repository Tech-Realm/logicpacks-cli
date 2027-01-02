"""Live two-way sync while a rental runs. Owner: M17-watch.

One round = a cheap local scan (stat of the filesel set; a full filesel.select only when a watched directory changed or every
`rescan` s) + ONE ssh that prints the remote listing (relpath, mtime, size) with a plain POSIX find/stat, then xfer.push / xfer.pull
of the changed files only. The remote prints only a checksum when its listing did not change since the last round, so an idle
5k-file folder costs one small ssh per round. While nothing changes the rounds slow down from `interval` to `idle_interval`.

Rules:
- both sides changed since the last sync: newest mtime wins, the other copy goes to .lpc/conflicts/<utc ts>/<relpath> and a line
  to .lpc/conflicts.log
- a delete propagates only when the file existed at the last sync, is missing on one side and unchanged on the other; a failed or
  partial listing never deletes anything (the round is skipped)
- ssh failures back off 1 s, 2 s, 4 s ... 30 s; status() carries the error
- rounds never overlap (one lock); stop(final=True) runs one last round after the thread ends
"""
import calendar
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time

from . import filesel as _filesel
from . import xfer as _xfer

PRUNE = (".git", "node_modules", ".venv", "__pycache__", ".lpc")     # never listed on the box (filesel ignores them locally too)
BACKOFF_MAX = 30.0
END = "LPCW-END"
ODD = "LPCW-ODD"                 # + the number of box files whose name has a newline (not synced live)
TRASH_DAYS = 7
HOT_SECONDS = 1800             # a file changed here this recently is stat'ed every tick
HEAD = "LPCW1"


def _sh_path(p):
    """remote_dir as a shell word; a leading ~/ stays expandable ("$HOME"/'rest')."""
    if p == "~":
        return '"$HOME"'
    if p.startswith("~/"):
        return '"$HOME"/' + shlex.quote(p[2:])
    return shlex.quote(p)


def listing_script(remote_dir, prev=""):
    """POSIX sh for the box: prints `LPCW1 <cksum>`, then (only when the cksum differs from prev) one `mtime size relpath` line per
    regular file, then LPCW-END. GNU find -printf, else GNU stat -c, else BSD stat -f: no busybox, no python needed.
    A missing remote_dir is an error (exit 3), never an empty listing."""
    prune = " -o ".join("-name %s" % shlex.quote(n) for n in PRUNE)
    f = "find . \\( %s \\) -prune -o -type f ! -name '*\n*'" % prune      # names with a newline: counted, not listed
    odd = "find . \\( %s \\) -prune -o -type f -name '*\n*' -exec printf 'x%%.0s' {} +" % prune
    return (
        "cd %s 2>/dev/null || { echo 'lpc-watch: remote folder missing' >&2; exit 3; }; "
        "if find . -maxdepth 0 -printf '' >/dev/null 2>&1; then L=$(%s -printf '%%T@ %%s ./%%P\\n') || exit 4; "
        "elif stat -c %%Y . >/dev/null 2>&1; then L=$(%s -exec stat -c '%%Y %%s %%n' {} +) || exit 4; "
        "else L=$(%s -exec stat -f '%%m %%z %%N' {} +) || exit 4; fi; "
        "C=$(printf '%%s\\n' \"$L\" | cksum); echo \"%s $C\"; "
        "if [ \"$C\" != %s ]; then printf '%%s\\n' \"$L\"; O=$(%s 2>/dev/null); [ -z \"$O\" ] || echo \"%s ${#O}\"; fi; "
        "echo %s"
    ) % (_sh_path(remote_dir), f, f, f, HEAD, shlex.quote(prev or "-"), odd, ODD, END)


_LINE = re.compile(r"^(\d{1,20}(?:\.\d{1,20})?) (\d{1,20}) \./(.+)$")
MAX_LINE = 4096                  # box output is untrusted: longer lines are dropped
MAX_LISTING = 64 << 20           # bytes of one listing answer
SMALL_PULL_FILES, SMALL_PULL_BYTES = 50, 1 << 20    # event pulls this small go as one tar exec (1 RTT, not ~4)
MAX_EVENTS = 2000                # pending box events; a bigger flood becomes one listing round
IS_WIN = os.name == "nt"


def safe_rel(rel):
    """A name from the box (listing or events) as a relative POSIX path that stays inside root, else None: no NUL/CR/LF,
    valid UTF-8, not absolute, no "", "." or ".." part, no drive or backslash tricks on Windows, nothing under the pruned
    folders (.git, .lpc, node_modules, ...)."""
    if not rel or len(rel) > MAX_LINE or "\x00" in rel or "\n" in rel or "\r" in rel:
        return None
    try:
        rel.encode("utf-8")              # a surrogate-escaped byte (invalid UTF-8) fails here
    except UnicodeError:
        return None
    if rel.startswith("/") or (IS_WIN and ("\\" in rel or ":" in rel)):
        return None
    parts = rel.split("/")
    if any(p in ("", ".", "..") for p in parts) or any(p in PRUNE for p in parts):
        return None
    if IS_WIN and any(p.rstrip(". ") != p for p in parts):
        return None
    return rel


def _mt(text):
    """Box mtimes are whole seconds: GNU find prints fractions, stat -c %Y and BSD stat do not, and the event watcher and
    the listing must agree or every event-pulled file would look changed again at the next listing."""
    return float(int(float(text)))


def parse_listing(out):
    """-> (cksum, {relpath: (mtime float, size int)} or None when the box said "unchanged"). Raises ValueError on a partial answer.
    The number of skipped newline names (LPCW-ODD n) is in files[ODD] as (0.0, n) when there are any."""
    lines = out.split("\n")
    while lines and lines[-1] == "":
        lines.pop()
    if not lines or lines[-1] != END:
        raise ValueError("remote listing cut short")
    start = next((i for i, l in enumerate(lines) if l.startswith(HEAD + " ")), None)   # tolerate a motd line before it
    if start is None:
        raise ValueError("remote listing has no header")
    ck = lines[start][len(HEAD) + 1:][:100]
    body = lines[start + 1:-1]
    if not body:
        return ck, None
    files = {}
    for l in body:
        if l == "":                 # the empty folder prints one empty line
            continue
        if len(l) > MAX_LINE:
            continue
        if l.startswith(ODD + " "):
            n = l.split()[1] if len(l.split()) > 1 else ""
            if n.isdigit() and len(n) < 12:
                files[ODD] = (0.0, int(n))
            continue
        m = _LINE.match(l)
        if not m:
            continue                # odd names (newlines) are not synced live
        rel = safe_rel(m.group(3))
        if rel is None:
            continue                # never a name that could leave root (the box is untrusted)
        files[rel] = (_mt(m.group(1)), int(m.group(2)))
    return ck, files


# ---------------------------------------------------------------- change notifications (no polling needed to see an edit)

class _Notifier:
    """Optional OS change feed for the local folder: FSEvents (macOS) or inotify (Linux), via ctypes, no dependency. It only
    makes edits visible at once (the relpaths land in .take() and on_change() wakes the loop); the polling scan stays as the
    safety net (and is all there is on Windows or when the feed fails)."""
    kind = None

    def __init__(self, root, on_change):
        self.root, self.on_change = os.path.realpath(root), on_change
        self._lock = threading.Lock()
        self._paths = set()
        self.overflow = False

    def _add(self, abspath):
        if abspath == self.root:
            return
        if not abspath.startswith(self.root + os.sep):
            return
        rel = abspath[len(self.root) + 1:].replace(os.sep, "/")
        if rel.split("/", 1)[0] == ".lpc":
            return
        with self._lock:
            if len(self._paths) < 20000:
                self._paths.add(rel)
            else:
                self.overflow = True

    def take(self):
        with self._lock:
            p, self._paths = self._paths, set()
            o, self.overflow = self.overflow, False
        return p, o

    def watch_dirs(self, dirs):
        pass

    def close(self):
        pass


class _FSEvents(_Notifier):
    kind = "fsevents"

    def __init__(self, root, on_change):
        super().__init__(root, on_change)
        import ctypes
        import ctypes.util
        c = ctypes
        cs = c.cdll.LoadLibrary(c.util.find_library("CoreServices"))
        cf = c.cdll.LoadLibrary(c.util.find_library("CoreFoundation"))
        sysl = c.cdll.LoadLibrary("/usr/lib/libSystem.B.dylib")
        self._c, self._cs, self._cf = c, cs, cf
        CB = c.CFUNCTYPE(None, c.c_void_p, c.c_void_p, c.c_size_t, c.c_void_p, c.c_void_p, c.c_void_p)

        def cb(stream, info, n, paths, flags, ids):
            try:
                arr = c.cast(paths, c.POINTER(c.c_char_p))
                fl = c.cast(flags, c.POINTER(c.c_uint32))
                for i in range(n):
                    if fl[i] & 0x1:                  # kFSEventStreamEventFlagMustScanSubDirs: events were dropped
                        self.overflow = True
                    self._add(os.fsdecode(arr[i]))
                self.on_change()
            except Exception:
                self.overflow = True
        self._cb = CB(cb)                           # keep a reference: the stream calls it from a dispatch thread
        cf.CFStringCreateWithCString.restype = c.c_void_p
        cf.CFStringCreateWithCString.argtypes = [c.c_void_p, c.c_char_p, c.c_uint32]
        cf.CFArrayCreate.restype = c.c_void_p
        cf.CFArrayCreate.argtypes = [c.c_void_p, c.POINTER(c.c_void_p), c.c_long, c.c_void_p]
        cf.CFRelease.argtypes = [c.c_void_p]
        cs.FSEventStreamCreate.restype = c.c_void_p
        cs.FSEventStreamCreate.argtypes = [c.c_void_p, CB, c.c_void_p, c.c_void_p, c.c_uint64, c.c_double, c.c_uint32]
        for fn in ("FSEventStreamStart",):
            getattr(cs, fn).restype = c.c_bool
            getattr(cs, fn).argtypes = [c.c_void_p]
        for fn in ("FSEventStreamStop", "FSEventStreamInvalidate", "FSEventStreamRelease"):
            getattr(cs, fn).restype = None
            getattr(cs, fn).argtypes = [c.c_void_p]
        cs.FSEventStreamSetDispatchQueue.restype = None
        cs.FSEventStreamSetDispatchQueue.argtypes = [c.c_void_p, c.c_void_p]
        sysl.dispatch_queue_create.restype = c.c_void_p
        sysl.dispatch_queue_create.argtypes = [c.c_char_p, c.c_void_p]
        s = cf.CFStringCreateWithCString(None, os.fsencode(self.root), 0x08000100)
        arr = cf.CFArrayCreate(None, (c.c_void_p * 1)(s), 1, c.addressof(c.c_void_p.in_dll(cf, "kCFTypeArrayCallBacks")))
        # since now, 0.1 s latency, flags: NoDefer | FileEvents | WatchRoot
        self._stream = cs.FSEventStreamCreate(None, self._cb, None, arr, 0xFFFFFFFFFFFFFFFF, 0.1, 0x2 | 0x10 | 0x4)
        cf.CFRelease(arr)
        cf.CFRelease(s)
        if not self._stream:
            raise OSError("FSEventStreamCreate failed")
        self._queue = None
        self._sysl = sysl
        sysl.dispatch_release.restype = None
        sysl.dispatch_release.argtypes = [c.c_void_p]
        self._queue = sysl.dispatch_queue_create(b"lpc-gpu-sync-fsevents", None)
        if not self._queue:
            self.close(started=False)
            raise OSError("dispatch_queue_create failed")
        cs.FSEventStreamSetDispatchQueue(self._stream, self._queue)
        if not cs.FSEventStreamStart(self._stream):
            self.close(started=False)
            raise OSError("FSEventStreamStart failed")

    def close(self, started=True):
        """Idempotent (also from __del__): stop + invalidate + release the stream, then release its dispatch queue."""
        st, self._stream = getattr(self, "_stream", None), None
        q, self._queue = getattr(self, "_queue", None), None
        try:
            if st:
                if started:
                    self._cs.FSEventStreamStop(st)
                self._cs.FSEventStreamInvalidate(st)       # after this no callback runs
                self._cs.FSEventStreamRelease(st)
            if q:
                self._sysl.dispatch_release(q)
        except Exception:
            pass

    def __del__(self):
        self.close()


class _Inotify(_Notifier):
    """The reader thread owns the inotify fd: close() only asks it to stop (a byte on a self-pipe) and waits; the reader closes
    the fd itself after its loop, so a closed fd number that the process reuses (rsync/ssh pipes) is never read."""
    kind = "inotify"
    MASK = 0x2 | 0x4 | 0x8 | 0x40 | 0x80 | 0x100 | 0x200 | 0x400 | 0x800   # MODIFY ATTRIB CLOSE_WRITE MOVED_* CREATE DELETE*

    def __init__(self, root, on_change):
        super().__init__(root, on_change)
        import ctypes
        import ctypes.util
        self._closed = True
        self._libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)
        self._libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        self._fd = self._libc.inotify_init1(0o2000000 | 0o4000)          # IN_CLOEXEC | IN_NONBLOCK
        if self._fd < 0:
            raise OSError(ctypes.get_errno(), "inotify_init1 failed")
        try:
            self._wake_r, self._wake_w = os.pipe()
        except OSError:
            os.close(self._fd)
            raise
        self._fdlock = threading.Lock()                                   # watch_dirs vs the reader closing the fd
        self._wd = {}                                                     # wd -> absolute dir
        self._have = set()
        self._closed = False
        self._t = threading.Thread(target=self._reader, name="lpc-gpu-sync-inotify", daemon=True)
        self._t.start()

    def watch_dirs(self, dirs):
        with self._fdlock:
            if self._closed or self._fd < 0:
                return
            for d in dirs:
                a = os.path.join(self.root, d) if d else self.root
                if a in self._have:
                    continue
                wd = self._libc.inotify_add_watch(self._fd, os.fsencode(a), self.MASK)
                if wd < 0:
                    self.overflow = True                                  # out of watches: polling covers the rest
                    continue
                self._wd[wd] = a
                self._have.add(a)

    def _reader(self):
        try:
            self._read_loop()
        except Exception:                                                 # never a traceback on stderr: polling goes on
            self.overflow = True
        finally:
            with self._fdlock:
                fd, self._fd = self._fd, -1
                self._closed = True
            for f in (fd, self._wake_r):
                try:
                    os.close(f)
                except OSError:
                    pass

    def _read_loop(self):
        import select as _select
        import struct
        fd, wake = self._fd, self._wake_r
        while not self._closed:
            r, _, _ = _select.select([fd, wake], [], [])
            if wake in r or self._closed:
                return
            try:
                buf = os.read(fd, 65536)
            except BlockingIOError:
                continue
            i = 0
            while i + 16 <= len(buf):
                wd, mask, _cookie, ln = struct.unpack_from("iIII", buf, i)
                name = buf[i + 16:i + 16 + ln].split(b"\0", 1)[0]
                i += 16 + ln
                if mask & 0x4000:                                         # IN_Q_OVERFLOW
                    self.overflow = True
                    continue
                if mask & 0x8000:                                         # IN_IGNORED: the dir went away
                    a = self._wd.pop(wd, None)
                    self._have.discard(a)
                    continue
                d = self._wd.get(wd)
                if d:
                    self._add(os.path.join(d, os.fsdecode(name)) if name else d)
            self.on_change()

    def close(self):
        """Idempotent. Returns once the reader is gone (it closes the inotify fd itself)."""
        t = getattr(self, "_t", None)
        if t is None or getattr(self, "_wake_w", None) is None:
            return
        self._closed = True
        w, self._wake_w = self._wake_w, None
        try:
            os.write(w, b"x")
        except OSError:
            pass
        if t is not threading.current_thread():
            t.join(timeout=5)
        try:
            os.close(w)
        except OSError:
            pass

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


def make_notifier(root, on_change):
    """The OS change feed for root, or None (Windows, no ctypes, a failure: polling only). LPC_SYNC_NOTIFY=0 turns it off."""
    if os.environ.get("LPC_SYNC_NOTIFY", "1") == "0":
        return None
    try:
        if sys.platform == "darwin":
            return _FSEvents(root, on_change)
        if sys.platform.startswith("linux"):
            return _Inotify(root, on_change)
    except Exception:
        return None
    return None


# ---------------------------------------------------------------- box side: pushed change events (one long-lived ssh)

# The box watcher. Sent over the ssh session's stdin to `sh -s -- <remote_dir>` (no path is put into the script): it prints
# "P <pid>", then "READY", then one line per changed file, in the listing's own format ("<mtime> <size> ./<rel>"), "D ./<rel>"
# for a file that went away and "R" when a new folder appeared (list it). Nothing else: no heartbeat, so it never keeps the box
# looking busy. inotifywait when the box has it, else a python3 stdlib scan every 0.5 s (slower on big trees: at most ~20% of
# one box core), else "E notool" and the local side polls. When the ssh session ends (EOF on stdin), the watcher processes
# it started are killed by pid; the python watcher also exits when its parent is gone or its stdout breaks.
FEED_SCRIPT = r"""
cd "$1" 2>/dev/null || { echo "E nodir"; exit 3; }
echo "P $$"
PRUNE='(^|/)(\.git|node_modules|\.venv|__pycache__|\.lpc)(/|$)'
if command -v inotifywait >/dev/null 2>&1; then
  if stat -c %Y . >/dev/null 2>&1; then G=1; else G=; fi
  F="${TMPDIR:-/tmp}/lpc-watch-$$.fifo"
  rm -f "$F"
  mkfifo -m 600 "$F" || { echo "E notool"; exit 0; }
  inotifywait -m -r -q -e close_write,moved_to,moved_from,create,delete,attrib --exclude "$PRUNE" --format '%w%f' . \
    >"$F" 2>/dev/null &
  K="$!"
  while IFS= read -r p; do
    echo "S $(date +%s) 0"
    if [ -d "$p" ]; then echo R
    elif [ -f "$p" ] && [ ! -h "$p" ]; then
      if [ -n "$G" ]; then stat -c '%Y %s %n' -- "$p" 2>/dev/null; else stat -f '%m %z %N' -- "$p" 2>/dev/null; fi
    elif [ ! -e "$p" ] && [ ! -h "$p" ]; then printf 'D %s\n' "$p"
    fi
  done <"$F" &
  K="$K $!"
  echo "W $K"
  sleep 1                                   # let inotifywait set its watches (the local side lists once after READY)
  echo READY
elif command -v python3 >/dev/null 2>&1; then
  python3 -u - <<'LPCW_PY' &
import os, sys, time
PRUNE = {".git", "node_modules", ".venv", "__pycache__", ".lpc"}
def scan():
    out, st = {}, [""]
    while st:
        d = st.pop()
        try:
            it = os.scandir(d or ".")
        except OSError:
            continue
        with it:
            for e in it:
                n = e.name
                rel = d + "/" + n if d else n
                try:
                    if e.is_dir(follow_symlinks=False):
                        if n not in PRUNE:
                            st.append(rel)
                    elif e.is_file(follow_symlinks=False) and "\n" not in n and "\r" not in n:
                        s = e.stat(follow_symlinks=False)
                        out[rel] = (s.st_mtime, s.st_size)
                except OSError:
                    pass
    return out
ppid = os.getppid()
t0 = time.time()
old = scan()
cost = time.time() - t0
w = sys.stdout
w.write("READY\n")
w.flush()
while os.getppid() == ppid:
    time.sleep(max(0.5, 5 * cost))
    t0 = time.time()
    new = scan()
    cost = time.time() - t0
    lines = ["%.9f %d ./%s" % (v[0], v[1], k) for k, v in new.items() if old.get(k) != v]
    lines += ["D ./" + k for k in old if k not in new]
    if lines:
        w.write("S %.3f %d\n" % (time.time(), cost * 1000) + "\n".join(lines) + "\n")
        w.flush()
    old = new
LPCW_PY
  K="$!"
  echo "W $K"
else
  echo "E notool"
  exit 0
fi
cat >/dev/null
kill $K 2>/dev/null
[ -n "$F" ] && rm -f "$F"
exit 0
"""


class _BoxFeed:
    """The box watcher's ssh session (over the Remote's shared connection). A reader thread owns the session's stdout; close()
    only ends stdin (the box kills its watcher), waits for the local ssh, kills it if it hangs, then joins the reader."""

    def __init__(self, remote, remote_dir, on_event):
        self.remote, self.remote_dir, self.on_event = remote, remote_dir, on_event
        self._lock = threading.Lock()
        self._changes = {}                     # rel -> (mtime, size) or None (gone)
        self._rescan = False
        self.ready = self.alive = False
        self.notool = False
        self.pid = None                        # the box-side sh and its watcher processes (tests)
        self.wpids = []
        self.proc = self._t = None
        self._closing = False
        self.lines = self.dropped = 0
        self.box_ts = self.first_rx = self.first_box_ts = None   # box clock of the last batch, local arrival of the first event
        self.scan_ms = 0
        self.taken = (None, None, 0)

    def start(self):
        argv = self.remote.ssh_argv("sh -s -- " + _sh_path(self.remote_dir))
        # buffered pipes: readline() on a raw pipe reads one byte per syscall (a 10 MB hostile line = 10M syscalls)
        self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.alive = True
        try:
            self.proc.stdin.write(FEED_SCRIPT.encode())
            self.proc.stdin.flush()
        except OSError:
            pass                               # the reader sees EOF and marks it dead
        self._t = threading.Thread(target=self._reader, name="lpc-gpu-sync-boxfeed", daemon=True)
        self._t.start()
        return self

    def _reader(self):
        out = self.proc.stdout
        try:
            skipping = False
            while True:
                raw = out.readline(MAX_LINE + 1)         # bounded: the box is untrusted
                if not raw:
                    break
                if skipping or not raw.endswith(b"\n"):
                    skipping = not raw.endswith(b"\n")   # an oversize line: drop it up to its newline
                    self.dropped += 1
                    continue
                try:
                    line = raw[:-1].decode("utf-8")
                except UnicodeDecodeError:
                    self.dropped += 1
                    continue
                self.lines += 1
                if line == "READY":
                    self.ready = True
                elif line.startswith("P "):
                    try:
                        self.pid = int(line[2:])
                    except ValueError:
                        pass
                    continue
                elif line.startswith("S "):
                    parts = line.split()
                    try:
                        self.box_ts, self.scan_ms = float(parts[1]), int(parts[2])
                    except (IndexError, ValueError):
                        self.dropped += 1
                    continue
                elif line.startswith("W "):
                    self.wpids = [int(x) for x in line[2:].split() if x.isdigit()]
                    continue
                elif line.startswith("E "):
                    self.notool = line == "E notool"
                    continue
                elif line == "R":
                    with self._lock:
                        self._rescan = True
                elif line.startswith("D ./"):
                    self._put(line[4:], None)
                else:
                    m = _LINE.match(line)
                    if not m:
                        self.dropped += 1
                        continue
                    self._put(m.group(3), (_mt(m.group(1)), int(m.group(2))))
                self.on_event()
        except Exception:
            pass
        finally:
            self.alive = False
            try:
                out.close()
            except OSError:
                pass
            if not self._closing:
                self.on_event()                # wake the loop: it falls back to polling and restarts us later

    def _put(self, name, sig):
        rel = safe_rel(name)
        if rel is None:
            self.dropped += 1                  # never a name that could leave root
            return
        with self._lock:
            if self.first_rx is None:
                self.first_rx, self.first_box_ts = time.time(), self.box_ts
            if self._rescan:
                return                         # a flood: one listing round will cover it
            self._changes[rel] = sig
            if len(self._changes) > MAX_EVENTS:
                self._changes = {}
                self._rescan = True

    def pending(self):
        with self._lock:
            return bool(self._changes or self._rescan)

    def take(self):
        with self._lock:
            c, r = self._changes, self._rescan
            self._changes, self._rescan = {}, False
            self.taken = (self.first_rx, self.first_box_ts, self.scan_ms)
            self.first_rx = self.first_box_ts = None
        return c, r

    def close(self):
        """Idempotent. Returns once the local ssh and the reader are gone."""
        if self.proc is None or self._closing:
            return
        self._closing = True
        p = self.proc
        try:
            p.stdin.close()                    # EOF: the box-side cat returns and kills the watcher
        except OSError:
            pass
        try:
            p.wait(timeout=3)
        except subprocess.TimeoutExpired:
            p.terminate()
            try:
                p.wait(timeout=2)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(timeout=2)
        if self._t and self._t is not threading.current_thread():
            self._t.join(timeout=5)
        self.alive = False


_ABS_KEYS = ("rx_abs", "box_ts")      # trace/last_round keys kept as epoch seconds (the rest are offsets from the round start)


def _utc(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def _run(argv, timeout=60, max_out=MAX_LISTING, max_err=65536):
    """Run one ssh command: (rc, stdout, stderr) as text (invalid UTF-8 kept as surrogates: safe_rel drops such names).
    Output beyond max_out kills it (a hostile or broken box cannot fill this computer's memory)."""
    p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    got = {"out": [], "err": []}
    over = []

    def pump(f, key, cap):
        n = 0
        try:
            while True:
                b = f.read(65536)
                if not b:
                    break
                if n < cap:
                    got[key].append(b[:cap - n])
                n += len(b)
                if n > cap and key == "out" and not over:
                    over.append(1)
                    try:
                        p.kill()
                    except OSError:
                        pass
        except (OSError, ValueError):
            pass
    ts = [threading.Thread(target=pump, args=(p.stdout, "out", max_out), daemon=True),
          threading.Thread(target=pump, args=(p.stderr, "err", max_err), daemon=True)]
    for t in ts:
        t.start()
    try:
        rc = p.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        p.wait()
        raise
    finally:
        for t in ts:
            t.join(timeout=5)
        for f in (p.stdout, p.stderr):
            try:
                f.close()
            except OSError:
                pass
    if over:
        return 125, "", "the GPU's listing was larger than %d MB" % (max_out >> 20)
    dec = lambda k: b"".join(got[k]).decode("utf-8", "surrogateescape")     # noqa: E731
    return rc, dec("out"), dec("err")


class SyncLoop:
    """start() runs a daemon thread: every interval s, local changes (mtime/size scan of the filesel set) are pushed and remote
    changes (a cheap remote find -newer / stat listing over one ssh) are pulled. Both sides changed: newest mtime wins; the other
    copy goes to .lpc/conflicts/<utc ts>/<relpath> and a line to .lpc/conflicts.log. stop() ends it after one last round."""

    def __init__(self, remote, root, remote_dir, interval=1.0, with_secrets=(), *, idle_interval=4.0, rescan=60.0,
                 cold_slices=2, notify=True, remote_feed=True, safety_interval=30.0, feed_factory=None, cached_push=False,
                 clock=time.time,
                 run=_run, xfer=None, filesel=None, wait=None):
        self.remote, self.root, self.remote_dir = remote, os.path.abspath(root), remote_dir
        self.interval, self.idle_interval, self.rescan = float(interval), max(float(idle_interval), float(interval)), rescan
        self.with_secrets = tuple(with_secrets)
        self.clock, self._run = clock, run
        self.xfer = xfer or _xfer
        self.filesel = filesel or _filesel
        self._stop = threading.Event()
        self._kick = threading.Event()         # set by the change feed (or stop): the loop wakes before its interval
        self._wait = wait or self._kick_wait
        self.notify = notify
        self._notifier = None
        self.remote_feed = remote_feed         # the box pushes change events over one long-lived ssh (else: listing polls)
        # push from the event-patched picture without a listing first. OFF: a box edit still in flight (< watcher latency +
        # half an RTT) would be overwritten without a conflict copy. Turn on only once xfer.push can keep the box's copy
        # (rsync --backup-dir) so such a copy is never lost.
        self.cached_push = cached_push
        self.safety_interval = max(float(safety_interval), float(idle_interval))
        self._feed_factory = feed_factory or _BoxFeed
        self._feed = None
        self._feed_fail = 0
        self._feed_retry_at = None
        self._feed_off = ""                    # why there is no feed ("notool", "nodir", "error"), for status
        self._lock = threading.Lock()          # one round at a time
        self._thread = None
        # sync state
        self.base = {}                         # relpath -> (local sig (mtime_ns, size), remote sig (mtime, size) or ("pending", size))
        self._files = {}                       # local: relpath -> (mtime_ns, size) from the last scan
        self._dirs = {}                        # local dirs of the selection -> mtime_ns (a change means files came or went)
        self._sel_at = None
        self._rck, self._rfiles, self._rodd = "", {}, None
        self._rvalid = False                   # _rfiles is a trusted picture of the box (a full listing, then patched by events)
        # status
        self.state, self.error = "stopped", ""
        self.last_push = self.last_pull = None
        self.conflicts = self.rounds = self.pushed = self.pulled = self.deleted = 0
        self.failures = 0
        self.delay = self.interval               # until the next tick (the backoff when ssh fails)
        self.remote_every = self.interval        # how often an idle tick also lists the box (grows to idle_interval)
        self._idle = 0
        self._last_round = None
        self._hot = {}                           # relpath -> when it last changed here (stat'ed every tick)
        self._slice = 0
        self.cold_slices = max(1, int(cold_slices))   # idle: one slice of the unchanged files per idle_interval
        self._cold_at = None
        self._order = []                         # relpaths of the selection (slicing order)
        self._dirty = True                       # a local change not yet seen by a round
        self._npending = 0
        self.ticks = 0
        self._logged = set()                     # (kind, relpath) already written to conflicts.log (log once)
        self._refused = {}                       # relpath -> remote sig that xfer.pull would not write (asked again only if it changes)
        self.guard = None                        # {"local": [...], "remote": [...]} deletes held back by the mass-delete guard
        self.trashed = self.skipped = 0
        self._force_deletes = None
        self._seen_at = None
        self._t = {}
        self.last_round = None                   # timings of the last round that moved something (offsets from its start, s)

    # ---------- public ----------
    def start(self):
        if self._thread and self._thread.is_alive():
            return self
        self._stop.clear()
        self.state = "running"
        self._prune_trash()
        if self.notify and self._notifier is None:
            self._notifier = make_notifier(self.root, self._kick.set)
            if self._notifier and self._dirs:
                self._notifier.watch_dirs(list(self._dirs))
        if self.remote_feed:
            self._feed_start()
        self._thread = threading.Thread(target=self._loop, name="lpc-gpu-sync", daemon=True)
        self._thread.start()
        return self

    def stop(self, final=True):
        self._stop.set()
        self._kick.set()
        t = self._thread
        if t and t is not threading.current_thread():
            t.join(timeout=120)
        self._thread = None
        n, self._notifier = self._notifier, None
        if n:
            n.close()
        f, self._feed = self._feed, None
        if f:
            f.close()
        if final:
            self.run_once()
        self.state = "stopped"             # a failed final round keeps its message in "error"
        return self.status()

    def status(self):
        return {"state": self.state, "last_push": self.last_push and _utc(self.last_push),
                "last_pull": self.last_pull and _utc(self.last_pull), "conflicts": self.conflicts, "error": self.error,
                "files": len(self.base), "pushed": self.pushed, "pulled": self.pulled, "deleted": self.deleted,
                "rounds": self.rounds, "next_in": round(self.delay, 1), "trashed": self.trashed, "skipped": self.skipped,
                "held_deletes": self.guard and {k: len(v) for k, v in self.guard.items()},
                "notify": self._notifier.kind if self._notifier else None, "last_round": self.last_round,
                "box_events": self._feed_state()}

    # ---------- the box's change events ----------
    def _feed_live(self):
        f = self._feed
        return bool(f and f.alive and f.ready)

    def _feed_state(self):
        if self._feed_live():
            return "live"
        if self._feed and self._feed.alive:
            return "starting"
        return ("off: " + self._feed_off) if self._feed_off else ("off" if not self.remote_feed else "down")

    def _feed_start(self):
        try:
            self._feed = self._feed_factory(self.remote, self.remote_dir, self._kick.set).start()
        except Exception:
            self._feed = None
            self._feed_down("error")

    def _feed_down(self, why):
        self._feed_fail += 1
        self._feed_off = why
        self._feed_retry_at = self.clock() + min(BACKOFF_MAX, 2.0 ** (self._feed_fail - 1))

    def _feed_maint(self):
        """Dead channel: poll the listing meanwhile and restart it with a backoff (1 s .. 30 s). A box without inotifywait or
        python3 stays on polling."""
        f = self._feed
        if f is not None and not f.alive:
            self._feed = None
            f.close()
            if f.notool:
                self._feed_off, self._feed_retry_at = "notool", None
                return
            if f.ready:
                self._feed_fail = 0            # it worked for a while: restart quickly
            self._feed_down("channel closed")
            self._idle = 0                     # list the box now: events may have been missed
            self.remote_every = self.interval
        if (self._feed is None and self.remote_feed and self._feed_retry_at is not None
                and self.clock() >= self._feed_retry_at and not self._stop.is_set()):
            self._feed_retry_at = None
            self._feed_start()
        f = self._feed
        if f is not None and f.ready and not getattr(f, "_seen_ready", False):
            f._seen_ready = True               # just came up: list the box once now (events before its watches were set)
            f._ready_at = self.clock()
            self._feed_off = ""
            self._idle = 0
            self.remote_every = self.interval

    def resolve_deletes(self, keep):
        """After the mass-delete guard, the user decides which side's state wins (`lpc gpu sync ID --push` = "local",
        `--pull` = "remote"). keep="local": files the box lost are copied up again, files deleted here are deleted on the box.
        keep="remote": files the box lost go to .lpc/trash/ here, files deleted here come back down. Runs one round."""
        if keep not in ("local", "remote"):
            raise ValueError("keep is local or remote")
        with self._lock:
            g, self.guard = self.guard, None
            if g:
                restore = g["local"] if keep == "local" else g["remote"]      # forget the last-sync record: copied again
                for rel in restore:
                    self.base.pop(rel, None)
                self._force_deletes = ({"local": [], "remote": g["remote"]} if keep == "local"
                                       else {"local": g["local"], "remote": []})
        return self.run_once()

    def tick(self):
        """What the thread does every interval s: a cheap local look (hot files + one slice of the rest + the directories);
        a full round (one ssh) when something changed here, when the box is due (remote_every) or while backing off."""
        self.ticks += 1
        if self._feed is not None or self._feed_retry_at is not None:
            self._feed_maint()
        due = (self.failures or self._last_round is None or self.clock() - self._last_round >= self.remote_every - 1e-6
               or (self._feed is not None and self._feed.pending()))
        with self._lock:
            changed = self._scan_local(full=False)
        if due or changed:
            return self.run_once(full=False)
        return True

    def run_once(self, full=True):
        """One round (also what `lpc gpu sync` can call). True when it completed, False on an ssh/transfer failure.
        full=False (the thread's ticks): the local side comes from the incremental scan instead of a stat of every file."""
        with self._lock:
            started = self.clock()
            self._t = {"start": started}
            try:
                changed = self._round(full)
            except Exception as e:                 # a failure never kills the loop, never deletes anything
                self._rck, self._dirty = "", True     # the next round looks at both sides again
                self._rvalid = False
                self._fail(str(e) or e.__class__.__name__)
                return False
            self.rounds += 1
            self.failures = 0
            self.error = self._guard_msg() if self.guard else ""
            if self.guard:
                self.state = "error"
            elif self._thread is not None and not self._stop.is_set():
                self.state = "running"
            elif self.state == "error":
                self.state = "stopped"
            self._idle = 0 if changed else self._idle + 1
            self._last_round = started            # the box is due remote_every s after this round STARTED (slow links)
            if changed or self._t.get("seen") is not None:
                self._t["end"] = self.clock()
                self.last_round = {k: (_utc(v) if k == "start" else round(v, 3) if k in _ABS_KEYS
                                       else round(v - started, 3) if isinstance(v, float) else v)
                                   for k, v in self._t.items()}
                self.last_round["changed"] = changed
            self.delay = self.interval
            # the box is listed every round for the first quiet rounds, then every 2, 4 ... idle_interval s; with live box
            # events the listing is only a safety net (safety_interval)
            if self._feed_live() and getattr(self._feed, "_listed", False):
                self.remote_every = self.safety_interval          # live box events: the listing is only a safety net
            else:
                ready_at = getattr(self._feed, "_ready_at", None) if self._feed_live() else None
                if (ready_at is not None and started >= ready_at + 1.0
                        and self._t.get("mode") in ("listing", "idle")):
                    # the one listing that started a while after the channel came up (so after its watches were set)
                    self._feed._listed = True
                self.remote_every = (self.interval if self._idle < 3
                                     else min(self.idle_interval, self.interval * 2 ** (self._idle - 2)))
            self._trace(changed)
            return True

    # ---------- loop ----------
    def step(self):
        """One pass of the thread: a tick, then how long to sleep. Ticks keep a fixed cadence: a round that took 2 s on a slow
        link is not followed by another full interval of sleep (the backoff after a failure is waited in full)."""
        t0 = self.clock()
        self.tick()
        if self.failures:
            return self.delay
        return max(0.0, self.delay - (self.clock() - t0))

    def _kick_wait(self, w):
        """Sleep w s or until the change feed kicks (then a short settle, so one editor save is one round). True: stop."""
        if self._kick.wait(w) and not self._stop.is_set():
            self._stop.wait(0.2)
        self._kick.clear()
        return self._stop.is_set()

    def _loop(self):
        while not self._stop.is_set():
            if self._wait(self.step()):
                break

    def _trace(self, changed):
        """LPC_SYNC_TRACE=<path>: one JSON line per round (timings, mode, counts; never names or contents), file mode 0600."""
        path = os.environ.get("LPC_SYNC_TRACE")
        if not path:
            return
        import json
        t = self._t
        started = t.get("start", 0.0)
        rec = {"ts": _utc(started), "mode": t.get("mode"), "changed": bool(changed), "box_events": self._feed_state(),
               "notify": self._notifier.kind if self._notifier else None,
               "took": round(self.clock() - started, 3), "rounds": self.rounds, "pushed": self.pushed, "pulled": self.pulled,
               "deleted": self.deleted, "conflicts": self.conflicts, "remote_every": self.remote_every}
        for k, v in t.items():
            if k in _ABS_KEYS:
                rec[k] = round(v, 3)
            elif k == "box_scan_ms":
                rec[k] = v
            elif k not in ("start", "mode") and isinstance(v, (int, float)):
                rec[k] = round(v - started, 3)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.write(fd, (json.dumps(rec, sort_keys=True) + "\n").encode())
            finally:
                os.close(fd)
        except OSError:
            pass

    def _fail(self, msg):
        self.failures += 1
        self.error = msg[:300]
        self.state = "error"
        self.delay = min(BACKOFF_MAX, 2.0 ** (self.failures - 1))

    # ---------- local side ----------
    def _select(self):
        sel = self.filesel.select(self.root, with_secrets=self.with_secrets)
        files, dirs = {}, {}
        for rel in sel.files:
            if "\n" in rel or "\r" in rel:
                self._log_once("odd-name", repr(rel), "a newline in the name: not synced live")
                continue
            try:
                st = os.stat(os.path.join(self.root, rel))
            except OSError:
                continue
            files[rel] = (st.st_mtime_ns, st.st_size)
        for rel in list(files) + [""]:
            d = os.path.dirname(rel) if rel else ""
            while True:
                if d not in dirs:
                    try:
                        dirs[d] = os.stat(os.path.join(self.root, d)).st_mtime_ns
                    except OSError:
                        pass
                if not d:
                    break
                d = os.path.dirname(d)
        if files != self._files:
            if not self._dirty:
                self._seen_at = self.clock()
            self._dirty = True
        self._files, self._dirs, self._sel_at = files, dirs, self.clock()
        self._order = list(files)
        if self._notifier:
            self._notifier.watch_dirs(list(dirs))

    def _scan_local(self, full=True):
        """Refresh self._files in place; True when something changed here. A full filesel.select only when a directory changed
        (files came or went: editors that save by rename land here too) or every rescan s. full: stat every file. Else (ticks):
        the hot files (changed here in the last 30 min: the working set) every tick, and the rest one slice at a time: every tick while active, one
        slice per idle_interval once idle, so an idle 5k folder costs a few hundred stats a second."""
        now = self.clock()
        need = self._sel_at is None or now - self._sel_at >= self.rescan
        told = ()
        if self._notifier:
            told, over = self._notifier.take()
            need = need or over
        if not need:
            root = self.root + os.sep
            for d, m in self._dirs.items():
                try:
                    if os.stat(root + d if d else self.root).st_mtime_ns != m:
                        need = True
                        break
                except OSError:
                    need = True
                    break
        if need:
            self._select()
            return self._dirty
        files, hot, root, stat = self._files, self._hot, self.root + os.sep, os.stat
        if full:
            todo = self._order
        else:
            todo = list(hot)
            todo += [r for r in told if r in files and r not in hot]      # the change feed: seen at once
            active = self._idle < 3
            # with a change feed the idle cold scan is only a safety net: 4x slower
            cold = self.cold_slices * (4 if self._notifier else 1)
            if active or self._cold_at is None or now - self._cold_at >= self.idle_interval - 1e-6:
                n = self.cold_slices * max(1, int(round(self.idle_interval / self.interval))) if active else cold
                self._slice = (self._slice + 1) % n
                todo += self._order[self._slice::n]
                self._cold_at = now
        changed = False
        for rel in todo:
            old = files.get(rel)
            try:
                st = stat(root + rel)
            except OSError:
                if old is not None:
                    del files[rel]
                    changed = True
                continue
            sig = (st.st_mtime_ns, st.st_size)
            if sig != old:
                files[rel] = sig
                hot[rel] = now
                changed = True
        if hot:
            for rel in [r for r, t in hot.items() if now - t > HOT_SECONDS]:
                del hot[rel]
        if changed:
            if not self._dirty:
                self._seen_at = now
            self._dirty = True
        return changed

    def _lstat(self, rel):
        try:
            st = os.stat(os.path.join(self.root, rel))
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _remote_ok(self, rel):
        """A file that exists only on the box comes down unless filesel ignores it (same rules as select, no walk) or it is a secret
        by name. xfer.pull applies its own gate (filesel.pull_reason) before writing anything."""
        parts = rel.split("/")
        if any(p in PRUNE for p in parts[:-1]):
            return False
        try:
            if self.filesel.ignored(rel, self.root):
                return False
        except (AttributeError, NotImplementedError):
            pass
        try:
            return not self.filesel.is_secret(rel)
        except (AttributeError, NotImplementedError):
            return True

    def _inside(self, rel):
        """True when writing root/rel cannot follow a symlinked parent out of root."""
        real = os.path.realpath(os.path.dirname(os.path.join(self.root, rel)))
        top = os.path.realpath(self.root)
        return real == top or real.startswith(top + os.sep)

    def _guard_msg(self):
        n = sum(len(v) for v in self.guard.values())
        rid = getattr(self.remote, "rid", "") or "ID"
        return ("the GPU folder lost %d files; run `lpc gpu sync %s --pull` or --push to decide" % (n, rid)
                if self.guard["local"] else
                "%d files were deleted here; run `lpc gpu sync %s --pull` or --push to decide" % (n, rid))

    # ---------- remote side ----------
    def _list_remote(self):
        rc, out, err = self._run(self.remote.ssh_argv(listing_script(self.remote_dir, self._rck)))
        if rc != 0:
            raise RuntimeError("ssh listing failed (exit %s): %s" % (rc, (err or "").strip()[-200:] or "no output"))
        ck, files = parse_listing(out)
        if files is None:
            if ck != self._rck:
                raise RuntimeError("remote listing checksum mismatch")
            return self._rfiles
        self._rodd = files.pop(ODD, None)
        self._rck, self._rfiles = ck, files
        self._rvalid = True
        return files

    def _remote_rm(self, rels):
        cmd = "cd %s && rm -f -- %s" % (_sh_path(self.remote_dir), " ".join(shlex.quote(r) for r in rels))
        rc, _, err = self._run(self.remote.ssh_argv(cmd))
        if rc != 0:
            raise RuntimeError("ssh delete failed (exit %s): %s" % (rc, (err or "").strip()[-200:]))
        self._rck = ""                              # force a full listing next round
        for r in rels:
            self._rfiles.pop(r, None)

    # ---------- the round ----------
    def _round(self, full=True):
        if full:
            self._scan_local(full=True)
        local = self._files
        same = self._rck
        if self._dirty and self._seen_at is not None:
            self._t["seen"] = self._seen_at        # when the scan saw the local change (negative offset = waited)
        ev, rescan = (self._feed.take() if self._feed is not None else ({}, False))
        f = self._feed
        if ev and f is not None:
            rx, bts, sms = getattr(f, "taken", (None, None, 0))
            if rx is not None:
                self._t["rx_abs"] = rx             # when the first event line was read here (this computer's clock)
                self._t["rx"] = rx - time.time() + self.clock()    # on the loop's clock: offset from the round start
            if bts is not None:
                self._t["box_ts"] = bts            # the box's clock when its watcher saw the change (compare with a box-side write time)
                self._t["box_scan_ms"] = sms
        only_changes = self._rvalid and not rescan and all(v is not None for v in ev.values())
        # a local change with a live channel (up for 2 s, nothing pending from the box, no local delete): the box picture is
        # the event-patched listing, so the push goes without a listing ssh first. Conflicts are still decided on it; only
        # a box edit still in flight (< the watcher's latency + half an RTT) can be missed. Deletes always list first.
        cached_push = (self.cached_push and self._dirty and only_changes and self._feed_live() and not self._force_deletes and not self.guard
                       and self.clock() - getattr(f, "_ready_at", self.clock()) >= 2.0
                       and not (self.base.keys() - local.keys()))
        if (ev and only_changes and not self._dirty) or cached_push:
            # box events only (no delete, no new folder): patch the last listing, no listing ssh.
            self._t["mode"] = "events" if not self._dirty else ("events+local" if ev else "local-cached")
            remote = self._rfiles
            for rel, sig in ev.items():
                rel = safe_rel(rel)                # again here: any feed (or a fake) goes through the same filter
                if rel is not None and (rel in self.base or self._remote_ok(rel)):
                    remote[rel] = sig
            self._rck = ""                         # the box's listing checksum no longer matches: next listing is full
            same = ""
        else:
            self._t["mode"] = "listing"
            self._t["list_start"] = self.clock()
            remote = self._list_remote()           # raises on any failure: nothing below runs, nothing is deleted
            self._t["list_end"] = self.clock()
        if (same and same == self._rck and not self._dirty and not self._npending and not self._force_deletes
                and not self.guard):
            self._t["mode"] = "idle"
            return False                           # idle: nothing changed on either side since the last round
        odd = self._rodd
        if odd:
            self._log_once("odd-names", "(box)", "%d box file(s) with a newline in the name are not synced live" % odd[1])
        for rel, sig in list(self._refused.items()):
            if remote.get(rel) != sig:
                del self._refused[rel]
        base = self.base
        push, pull, rm_remote, rm_local, conflicts = [], [], [], [], []
        for rel in set(local) | set(remote) | set(base):
            if rel in self._refused:
                continue
            l, r, b = local.get(rel), remote.get(rel), base.get(rel)
            bl, br = (b if b else (None, None))
            if br and br[0] == "pending":
                if r is None:                      # our push did not show up: push again, never read it as a delete
                    if l is not None:
                        push.append(rel)
                    else:
                        del base[rel]
                    continue
                if r[1] == br[1]:                  # our own push arrived: adopt its remote mtime
                    br = r
                    base[rel] = (bl, r)
            lch = l != bl
            rch = r != br
            if b is None:
                if l and r:
                    if l[1] == r[1] and abs(l[0] / 1e9 - r[0]) < 2:
                        base[rel] = (l, r)         # same file on both sides
                    else:
                        conflicts.append(rel)
                elif l:
                    push.append(rel)
                elif r and self._remote_ok(rel) and not os.path.lexists(os.path.join(self.root, rel)):
                    pull.append(rel)               # (a local file outside the selection is never overwritten)
                continue
            if not lch and not rch:
                continue
            if l is None and r is None:
                del base[rel]
            elif l is None:
                if os.path.lexists(os.path.join(self.root, rel)):     # still there, only no longer selected: stop tracking
                    del base[rel]
                elif not rch:
                    rm_remote.append(rel)
                else:
                    pull.append(rel)               # deleted here, changed there: the change wins
            elif r is None:
                if not lch:
                    rm_local.append(rel)
                else:
                    push.append(rel)
            elif lch and rch:
                if l[1] == r[1] and abs(l[0] / 1e9 - r[0]) < 1:
                    base[rel] = (l, r)
                else:
                    conflicts.append(rel)
            elif lch:
                push.append(rel)
            else:
                pull.append(rel)

        now = self.clock()
        # mass-delete guard: rm -rf on the box, a swapped remote_dir or a fresh box must not empty this folder (or the box)
        forced, self._force_deletes = self._force_deletes, None
        if forced:
            rm_local = sorted(set(rm_local) | {f for f in forced["local"] if f in base and f in local and f not in remote})
            rm_remote = sorted(set(rm_remote) | {f for f in forced["remote"] if f in base and f in remote and f not in local})
        elif len(rm_local) + len(rm_remote) > max(20, len(base) // 4):
            self.guard = {"local": sorted(rm_local), "remote": sorted(rm_remote)}
            rm_local, rm_remote = [], []
        elif self.guard and not (rm_local or rm_remote):
            self.guard = None
        # never write through a symlinked parent (a `sub -> /elsewhere` made here after the selection)
        for lst in (pull, rm_local, conflicts):
            for rel in list(lst):
                if not self._inside(rel):
                    lst.remove(rel)
                    self.skipped += 1
                    self._log_once("symlink-parent", rel, "a parent folder is a symlink out of the project: skipped")
        if conflicts:
            ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))
            for rel in sorted(conflicts):
                l, r = local[rel], remote[rel]
                if l[0] / 1e9 >= r[0]:
                    self._save_remote_loser(ts, rel)
                    push.append(rel)
                    winner = "local"
                else:
                    self._save_local_loser(ts, rel)
                    pull.append(rel)
                    winner = "remote"
                self._log_conflict(now, ts, rel, winner)
                self.conflicts += 1

        if push:
            files = sorted(set(push))
            sel = self.filesel.Selection(root=self.root, files=files, with_secrets=list(self.with_secrets),
                                         total_bytes=sum((local.get(f) or (0, 0))[1] for f in files))
            self._t["push_start"] = self.clock()
            res = self.xfer.push(self.remote, sel, self.remote_dir)
            self._t["push_end"] = self.clock()
            if not res.ok:
                raise RuntimeError("push failed: %s" % (res.error or "unknown"))
            for f in files:
                l = self._lstat(f)
                if l:
                    base[f] = (l, ("pending", l[1]))
                    self._hot[f] = now
            self.pushed += len(files)
            self.last_push = now
        if pull:
            files = sorted(set(pull))
            self._t["pull_start"] = self.clock()
            kw = {}
            if (self._t.get("mode", "").startswith("events") and len(files) <= SMALL_PULL_FILES
                    and sum((remote.get(f) or (0, 0))[1] for f in files) <= SMALL_PULL_BYTES):
                kw["prefer"] = "tar"               # a few small files: one tar exec over the connection, not an rsync session
            res = self.xfer.pull(self.remote, self.root, self.remote_dir, only=files, **kw)
            self._t["pull_end"] = self.clock()
            if not res.ok:
                raise RuntimeError("pull failed: %s" % (res.error or "unknown"))
            written = set(res.changed or ())
            for f in files:
                l = self._lstat(f)
                if l and (f in written or l[1] == remote[f][1]):
                    base[f] = (l, remote[f])
                    self._files[f] = l
                    self._hot[f] = now             # files the box works on are watched every tick here too
                else:                              # xfer's gate kept it on the box (secret, .git, ...): do not ask every round
                    self._refused[f] = remote[f]
            self.pulled += len(written) if res.changed is not None else len(files)
            self.last_pull = now
        if rm_remote:
            self._remote_rm(sorted(rm_remote))
            for f in rm_remote:
                base.pop(f, None)
            self.deleted += len(rm_remote)
        if rm_local:
            ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))
            for f in rm_local:                     # a delete from the GPU never removes a file here: it goes to .lpc/trash/
                if self._trash(ts, f):
                    self.trashed += 1
                    self._log(now, f, "deleted on the GPU: moved to .lpc/trash/%s/%s" % (ts, f))
                base.pop(f, None)
                self._files.pop(f, None)
                self.deleted += 1
        self._seen_at = None
        self._npending = sum(1 for v in base.values() if v[1] and v[1][0] == "pending")
        self._dirty = False
        return bool(push or pull or rm_remote or rm_local)

    # ---------- conflicts ----------
    def _cdir(self, ts):
        return os.path.join(self.root, ".lpc", "conflicts", ts)

    def _save_local_loser(self, ts, rel):
        dst = os.path.join(self._cdir(ts), rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(os.path.join(self.root, rel), dst)

    def _save_remote_loser(self, ts, rel):
        cdir = self._cdir(ts)
        os.makedirs(cdir, exist_ok=True)
        res = self.xfer.pull(self.remote, cdir, self.remote_dir, only=[rel])
        if not res.ok:
            raise RuntimeError("saving the remote copy of %s failed: %s" % (rel, res.error or "unknown"))

    def _log_conflict(self, now, ts, rel, winner):
        self._log(now, rel, "kept=%s\tother copy: .lpc/conflicts/%s/%s" % (winner, ts, rel))

    def _log(self, now, rel, text):
        os.makedirs(os.path.join(self.root, ".lpc"), exist_ok=True)
        with open(os.path.join(self.root, ".lpc", "conflicts.log"), "a", encoding="utf-8") as fh:
            fh.write("%s\t%s\t%s\n" % (_utc(now), rel, text))

    def _log_once(self, kind, rel, text):
        if (kind, rel, text) not in self._logged:
            self._logged.add((kind, rel, text))
            self._log(self.clock(), rel, text)

    # ---------- trash ----------
    def _trash(self, ts, rel):
        src = os.path.join(self.root, rel)
        if not os.path.lexists(src):
            return False
        dst = os.path.join(self.root, ".lpc", "trash", ts, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        try:
            os.replace(src, dst)
        except OSError:
            shutil.copy2(src, dst, follow_symlinks=False)
            os.remove(src)
        return True

    def _prune_trash(self):
        """Trash folders older than TRASH_DAYS (by their utc-ts name) go away at start()."""
        top = os.path.join(self.root, ".lpc", "trash")
        try:
            names = os.listdir(top)
        except OSError:
            return
        cutoff = self.clock() - TRASH_DAYS * 86400
        for n in names:
            try:
                t = calendar.timegm(time.strptime(n, "%Y%m%dT%H%M%SZ"))
            except ValueError:
                continue                           # not ours: never touched
            p = os.path.join(top, n)
            if t < cutoff and os.path.isdir(p) and not os.path.islink(p):
                shutil.rmtree(p, ignore_errors=True)
