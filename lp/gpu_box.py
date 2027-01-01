"""Runs on the rented GPU machine, never here: gpu_session sends this file over ssh. Python 3.8+, standard library only.

Every command or cell is a job in ~/.lp-gpu/jobs/<id>. Its output goes to the file `events`, one JSON object per line, so the work goes on
when the connection drops and the reader continues at the byte where it stopped.

  start <id>            the job as JSON on stdin; a second start of the same id does nothing
  tail <id> <offset>    the events from that byte on, until the job is over
  interrupt <id>        Ctrl-C for that job
  restart               ends the long-running Python of the cells; its variables are gone
  job                   the newest job that is still running, as JSON
  pack <limit> <path>   a file or folder of ~/work as tar.gz; ends with 4 when there is none, 3 when it is larger than <limit> bytes
"""
import base64
import codecs
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time

ROOT = os.path.join(os.path.expanduser("~"), ".lp-gpu")
JOBS = os.path.join(ROOT, "jobs")
HEAD, TAIL = 4 << 20, 1 << 20        # of a chatty job: so much from its start, live, and so much from its end
DISK = 256 << 20                     # what one job may write into its events; more is counted, not kept
IMAGE = 3 << 20                      # the largest picture
WORK = os.path.join(os.path.expanduser("~"), "work")


def jdir(jid):
    if not jid or not all(c in "0123456789abcdef" for c in jid):
        sys.exit("bad job id")
    return os.path.join(JOBS, jid)


def alive(pid):
    try:
        os.kill(int(pid), 0)
    except (OSError, ValueError, TypeError):
        return False
    try:                             # a zombie answers kill(0) but runs nothing
        with open("/proc/%d/stat" % int(pid)) as f:
            return f.read().rpartition(")")[2].split()[0] != "Z"
    except (OSError, IndexError):
        return True


def put(path, text):
    with open(path + ".tmp", "w") as f:
        f.write(text)
    os.replace(path + ".tmp", path)


def get(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return ""


class Events:
    """The output of one job. Thread-safe; whole lines only."""

    def __init__(self, jid):
        self.f, self.lock = open(os.path.join(jdir(jid), "events"), "ab", 0), threading.Lock()
        self.size, self.lost = 0, 0
        self.dec = {t: codecs.getincrementaldecoder("utf-8")("replace") for t in ("out", "err")}

    def add(self, **e):
        b = json.dumps(e).encode() + b"\n"
        with self.lock:
            if self.size + len(b) > DISK and e["t"] != "end":
                self.lost += len(b)
                return
            self.size += len(b)
            while b:
                b = b[self.f.write(b):]

    def data(self, t, raw, final=False):
        s = self.dec[t].decode(raw, final)
        if s:
            self.add(t=t, s=s)

    def end(self, code, **more):
        for t in self.dec:
            self.data(t, b"", True)
        self.add(t="end", code=code, lost=self.lost, **more)
        self.f.close()


def detach():
    """Cut off from ssh: it must return, and its end must not take the job along."""
    if os.fork():
        return False
    os.setsid()
    if os.fork():
        os._exit(0)
    signal.signal(signal.SIGINT, signal.SIG_DFL)      # ignored when all this was started in the background of a script; the job would inherit that
    n = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(n, fd)
    return True


# ------------------------------------------------------------------ commands
def command(jid, spec):
    d, ev = jdir(jid), Events(jid)
    env = dict(os.environ, LP_STEP=os.path.join(d, "step"), PYTHONUNBUFFERED="1")
    argv = ["bash", "-c", spec.get("cmd")]
    if spec["kind"] == "python":
        p = os.path.join(d, "main.py")
        put(p, spec["code"])
        argv = [sys.executable, p] + spec.get("args", [])
    try:
        p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=WORK, env=env, start_new_session=True)
    except OSError as e:
        ev.data("err", ("%s\n" % e).encode())
        return ev.end(127)
    put(os.path.join(d, "group"), str(p.pid))

    def copy(t, f):
        while True:
            b = os.read(f.fileno(), 65536)
            if not b:
                return
            ev.data(t, b)
    ts = [threading.Thread(target=copy, args=x, daemon=True) for x in (("out", p.stdout), ("err", p.stderr))]
    for t in ts:
        t.start()
    code = p.wait()
    for t in ts:
        t.join(2)                    # something left running in the background may hold the pipe open
    ev.end(code if code >= 0 else 128 - code)


# ------------------------------------------------------------------ cells: one Python that stays
SOCK = os.path.join(ROOT, "kernel.sock")


class Capture:
    """File descriptors 1 and 2 of this process, so the output of C code and of child processes is there too."""

    def __init__(self):
        self.ev, self.lock, self.fds = None, threading.Lock(), {}
        for t, fd in (("out", 1), ("err", 2)):
            r, w = os.pipe()
            os.dup2(w, fd)
            os.close(w)
            self.fds[r] = t
        threading.Thread(target=self.loop, daemon=True).start()

    def loop(self):
        import select
        while True:
            for r in select.select(list(self.fds), [], [])[0]:
                with self.lock:
                    b = os.read(r, 65536) if self.waiting(r) else b""
                    if b and self.ev:
                        self.ev.data(self.fds[r], b)

    @staticmethod
    def waiting(r):
        import array
        import fcntl
        import termios
        n = array.array("i", [0])
        fcntl.ioctl(r, termios.FIONREAD, n)
        return n[0]

    def drain(self):
        """Until everything that was written has been stored: the cell's end must come after its last line."""
        for s in (sys.stdout, sys.stderr):
            try:
                s.flush()
            except Exception:
                pass
        while True:
            with self.lock:
                if not any(self.waiting(r) for r in self.fds):
                    return
            time.sleep(0.002)


def image(ev, mime, raw):
    if raw and len(raw) <= IMAGE:
        ev.add(t="img", mime=mime, b64=base64.b64encode(raw).decode())
    elif raw:
        ev.data("err", b"[a picture of %d MB was left out; save it to a file and fetch it]\n" % (len(raw) >> 20))


def shell(line):
    code = subprocess.call(["bash", "-c", line], stdin=subprocess.DEVNULL)
    if code:
        print("[exit code %d]" % code, file=sys.stderr)


def parse(code):
    """The cell as Python. Lines with !command or %pip are translated only when the cell is not Python as it stands."""
    import ast
    try:
        return ast.parse(code, "<cell>")
    except SyntaxError:
        out = []
        for x in code.split("\n"):
            s = x.lstrip()
            if s.startswith(("!", "%pip ", "%conda ")):
                x = x[:len(x) - len(s)] + "_lp_shell(%r)" % s[1:]
            out.append(x)
        if "\n".join(out) == code:
            raise
        return ast.parse("\n".join(out), "<cell>")


def cell(ns, cap, jid, code):
    import ast
    import traceback
    d, ev = jdir(jid), Events(jid)
    os.environ["LP_STEP"] = os.path.join(d, "step")

    def show(*objs):
        for o in objs:
            for name, mime in (("_repr_png_", "image/png"), ("_repr_jpeg_", "image/jpeg")):
                f = getattr(type(o), name, None)
                raw = f(o) if f else None
                if isinstance(raw, bytes) and (len(raw) <= IMAGE or mime == "image/jpeg" or not hasattr(type(o), "_repr_jpeg_")):      # a large picture: rather as JPEG
                    cap.drain()
                    image(ev, mime, raw)
                    break
            else:
                print(repr(o))

    def figures():
        plt = sys.modules.get("matplotlib.pyplot")
        if plt:
            import io
            for n in plt.get_fignums():
                b = io.BytesIO()
                plt.figure(n).savefig(b, format="png", bbox_inches="tight")
                cap.drain()
                image(ev, "image/png", b.getvalue())
            plt.close("all")
    ns["display"], ns["_lp_shell"] = show, shell
    cap.drain()                      # what a thread of an earlier cell wrote does not belong here
    with cap.lock:
        cap.ev = ev
    code_, err = 0, None
    try:
        tree = parse(code)
        last = tree.body.pop() if tree.body and isinstance(tree.body[-1], ast.Expr) else None
        exec(compile(tree, "<cell>", "exec"), ns)
        if last is not None:
            v = eval(compile(ast.Expression(last.value), "<cell>", "eval"), ns)
            if v is not None and not code.rstrip().endswith(";"):
                ns["_"] = v
                show(v)
        figures()
    except KeyboardInterrupt:
        code_, err = 130, "KeyboardInterrupt"
        print("KeyboardInterrupt", file=sys.stderr)
    except SystemExit as e:
        code_ = e.code if isinstance(e.code, int) else 1 if e.code else 0
    except BaseException as e:
        code_, err = 1, type(e).__name__
        tb = e.__traceback__
        while tb and tb.tb_frame.f_code.co_filename == os.path.abspath(__file__):
            tb = tb.tb_next
        traceback.print_exception(type(e), e, tb)
    cap.drain()
    with cap.lock:
        cap.ev = None
    ev.end(code_, error=err)


def kernel():
    # the pid first: to_kernel copies kernel.pid into the job as soon as it can connect, and the job's tail calls the Python
    # "gone" when that pid is not alive (pid after listen() lost that race on a slow machine: the first cell said "gone")
    put(os.path.join(ROOT, "kernel.pid"), str(os.getpid()))
    s = socket.socket(socket.AF_UNIX)
    try:
        os.unlink(SOCK)
    except OSError:
        pass
    s.bind(SOCK)
    s.listen(16)
    os.chdir(WORK)
    sys.path.insert(0, "")
    os.environ.setdefault("MPLBACKEND", "Agg")
    os.environ["PYTHONUNBUFFERED"] = "1"
    import types
    import warnings
    warnings.filterwarnings("ignore", message=".*non-interactive.*")
    main = sys.modules["__main__"] = types.ModuleType("__main__")      # so that pickle and multiprocessing find what a cell defines
    cap = Capture()
    # new ones: those of the start were made for /dev/null, and changing them fails now that a pipe is behind them
    sys.stdout = sys.__stdout__ = open(1, "w", buffering=1, encoding="utf-8", errors="replace", closefd=False)
    sys.stderr = sys.__stderr__ = open(2, "w", buffering=1, encoding="utf-8", errors="replace", closefd=False)
    while True:
        try:
            c, _ = s.accept()
            with c, c.makefile("rb") as f:
                jid = f.readline().decode().strip()
                spec = json.loads(get(os.path.join(jdir(jid), "spec")))
                put(os.path.join(jdir(jid), "running"), "1")     # no answer: the one who asked has hung up already
            cell(main.__dict__, cap, jid, spec["code"])
        except KeyboardInterrupt:    # it arrived just after the cell was over
            pass
        except (OSError, ValueError):
            pass


def to_kernel(jid):
    pid = get(os.path.join(ROOT, "kernel.pid"))
    if not (pid and alive(pid)):
        try:
            os.unlink(SOCK)
        except OSError:
            pass
        if detach():
            os.execv(sys.executable, [sys.executable, os.path.abspath(__file__), "kernel"])
        os.wait()
    for _ in range(300):
        c = socket.socket(socket.AF_UNIX)
        try:
            c.connect(SOCK)
            put(os.path.join(jdir(jid), "pid"), get(os.path.join(ROOT, "kernel.pid")))
            c.sendall(jid.encode() + b"\n")
            return c.close()         # taken from the queue when the cells before it are over
        except OSError:
            c.close()
            time.sleep(0.1)
    sys.exit("the Python for the cells did not start")


# ------------------------------------------------------------------ what gpu_session asks for
def start(jid):
    spec = json.loads(sys.stdin.read())
    os.makedirs(JOBS, mode=0o700, exist_ok=True)
    os.chmod(ROOT, 0o700)
    os.makedirs(WORK, exist_ok=True)
    d = jdir(jid)
    try:
        os.mkdir(d)
    except FileExistsError:          # the answer to the first start was lost on the way: never run it twice
        return
    put(os.path.join(d, "spec"), json.dumps(spec))
    put(os.path.join(d, "t"), str(time.time()))
    open(os.path.join(d, "events"), "ab").close()
    if spec["kind"] == "cell":
        return to_kernel(jid)
    if detach():
        put(os.path.join(d, "pid"), str(os.getpid()))
        try:
            command(jid, spec)
        except BaseException as e:   # nobody sees our stderr here: without this line the job would look killed
            Events(jid).end(1, error="%s: %s" % (type(e).__name__, e))
        finally:
            os._exit(0)
    os.wait()
    while not os.path.exists(os.path.join(d, "pid")):
        time.sleep(0.01)


def ended(d):
    """Is the last line the end? The file is read from its back, it can be large."""
    with open(os.path.join(d, "events"), "rb") as f:
        n = f.seek(0, os.SEEK_END)
        f.seek(max(0, n - 4096))
        return b'{"t": "end"' in f.read().rstrip(b"\n").rpartition(b"\n")[2]


def tail(jid, offset):
    d, at, out = jdir(jid), int(offset), sys.stdout.buffer
    if not os.path.isdir(d):
        sys.exit("no such job")

    def say(**e):
        out.write(json.dumps(e).encode() + b"\n")
        out.flush()
    beat, gone = time.time(), 0
    with open(os.path.join(d, "events"), "rb") as f:
        while True:
            over = ended(d)
            size = os.fstat(f.fileno()).st_size
            if at >= HEAD and not over:
                pass                 # enough was shown; the last part follows at the end
            else:
                if at >= HEAD and size - at > TAIL:
                    f.seek(size - TAIL)
                    f.readline()
                    say(t="skip", bytes=f.tell() - at, to=f.tell())
                    at = f.tell()
                f.seek(at)
                first = at < HEAD
                for line in f:
                    if not line.endswith(b"\n"):
                        break
                    at += len(line)
                    out.write(line)
                    if at >= HEAD and (first or not over):       # also when the job is over already: then the middle is cut above
                        break
                out.flush()
                if over and at >= size:
                    return
            if not over and not alive(get(os.path.join(d, "pid"))):
                gone += 1            # twice: it may have written its end in between
                if gone > 1:
                    return say(t="gone")
            if time.time() - beat > 10:      # the reader sees that the line is alive, and we see when the reader is gone
                beat = time.time()
                say(t="beat")
            time.sleep(0.05)


def interrupt(jid):
    d = jdir(jid)
    g = get(os.path.join(d, "group"))
    if ended(d):
        return
    if g:
        os.killpg(int(g), signal.SIGINT)
    elif os.path.exists(os.path.join(d, "running")):
        os.kill(int(get(os.path.join(d, "pid"))), signal.SIGINT)


def restart():
    pid = get(os.path.join(ROOT, "kernel.pid"))
    if pid and alive(pid):
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(os.getpgid(int(pid)), sig)       # detach() forks twice: it is in a group of its own, but does not lead it
            except OSError:
                break
            for _ in range(30):
                if not alive(pid):
                    break
                time.sleep(0.1)
    for p in ("kernel.pid", "kernel.sock"):
        try:
            os.unlink(os.path.join(ROOT, p))
        except OSError:
            pass


def job():
    best = None
    for j in os.listdir(JOBS) if os.path.isdir(JOBS) else []:
        d = os.path.join(JOBS, j)
        t = float(get(os.path.join(d, "t")) or 0)
        if t and (not best or t > best[0]) and not ended(d) and alive(get(os.path.join(d, "pid"))):
            best = (t, get(os.path.join(d, "step"))[:400])
    print(json.dumps({"running": bool(best), "seconds": int(time.time() - best[0]) if best else None, "text": best[1] if best else None}))


def pack(limit, path):
    import tarfile
    p = os.path.normpath(os.path.join(WORK, os.path.expanduser(path)))
    if not os.path.exists(p):
        sys.exit(4)
    p = os.path.realpath(p) if os.path.islink(p) else p      # a link that was asked for by name means what it points to
    files = [p] if os.path.isfile(p) else [os.path.join(d, f) for d, _, fs in os.walk(p) for f in fs]
    files = [f for f in files if os.path.isfile(f) and not os.path.islink(f)]
    if sum(os.path.getsize(f) for f in files) > int(limit):
        sys.exit(3)
    top = os.path.basename(os.path.normpath(path))
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|gz") as t:
        for f in sorted(files):
            t.add(f, top if f == p else top + "/" + os.path.relpath(f, p), recursive=False)


if __name__ == "__main__":
    globals()[{"start": "start", "tail": "tail", "interrupt": "interrupt", "restart": "restart", "job": "job", "pack": "pack", "kernel": "kernel"}[sys.argv[1]]](*sys.argv[2:])
