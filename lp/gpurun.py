"""logicpacks gpu run: one command for a whole GPU job. Price first, then rent, upload, run, save results as they appear,
fetch them and stop the GPU.

  logicpacks gpu run --gpu 4090 --image cuda --minutes 30 --up scene.blend --up render.sh -- bash render.sh
      prints what it will cost in credits and the command that starts it (--max-credits N --yes), and stops there
  logicpacks gpu job [id] [--wait 60]     stage, last lines, credits used
  logicpacks gpu job <id> --stop          stop now; what was saved stays

On the GPU machine the job runs in /root/work (the uploads are there). Whatever it writes to /root/work/out comes back to
--out (default ./gpu-out/<id>) every minute and at the end. When the host goes away in the middle, the job starts once more on
another host with the saved files back in /root/work/out, so a script that skips what is already there (finished frames, the
last checkpoint) goes on from that point. Where your account has a file store, the files go straight from the GPU machine to it while
the job runs, and you get private links instead of copies (logicpacks gpu job <id> --fetch copies them here); they are deleted after a week. A script that does not look there starts from the beginning. What was only in
memory, or written elsewhere on the machine, is lost with the host.
"""
import fnmatch
import os
import re
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import time

from . import util
from .util import LpError

WORK = "/root/work"
SYNC_S, POLL_S, LOOK_S = 60, 8, 5
STOP_WAIT_S = 40
START_WAIT_S = 6                      # gpu run looks so long whether the start is refused
END = ("done", "failed", "stopped")
STOPPED = "Stopped. Files saved until then are in the results folder."
GONE = "The GPU machine went away in the middle of the job (it belongs to an outside provider)."
REACH_S = 90                          # a machine the server calls running answers ssh at once; after this long ours cannot reach it
NO_SSH = ("The GPU machine came up, but this computer could not reach it over ssh (port %s). Outgoing ssh seems to be blocked here, "
          "for example by a firewall that only lets web traffic out. It was stopped at once and no second one was rented. "
          "Try from another computer or network.")


def base(rid=None):
    d = os.path.join(util.home(), "gpu-runs", *([rid] if rid else []))
    os.makedirs(d, exist_ok=True)
    return d


def load(rid):
    st = util.load_json(os.path.join(base(), rid, "state.json")) if re.match(r"^gr_[0-9a-f]{8}$", rid or "") else None
    if not st:
        raise LpError("no GPU job %s here (logicpacks gpu job)" % rid)
    return st


def save(st, **kw):
    st.update(kw, updated=util.now())
    util.save_json(os.path.join(base(st["id"]), "state.json"), st)


def ssh_key():
    k = os.path.join(base(), "id_ed25519")
    if not os.path.exists(k):
        if not shutil.which("ssh-keygen") or not shutil.which("ssh"):
            raise LpError("GPU jobs need the OpenSSH client (ssh and ssh-keygen), and this computer does not have it. "
                          "Install it (Debian/Ubuntu: sudo apt-get install openssh-client) and try again. Nothing was rented.")
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "lp-gpu-run", "-f", k], check=True, stdin=subprocess.DEVNULL)
    with open(k + ".pub") as f:
        return k, f.read().strip()


# ------------------------------------------------------------------ price first
def estimate(api, gpu, minutes):
    """(about, at most) in credits. The server never bills above 'at most': it is sent along as max_credits."""
    from . import money
    rows = api("GET", "/prices", auth=False).get("models") or []
    # "5090" is the card the price list calls "RTX 5090": it was not found, and run said it was busy (r2-gpu-run-5090-says-not-free).
    # A card that is not on credits for everyone is still priced here: the server says whether this account may have it.
    row = next((r for r in rows if _card(r.get("gpu")) == _card(gpu)), None)
    if row is None and rows:
        raise LpError("there is no GPU called %s; logicpacks gpu prices lists them (or ask for one: https://logicpacks.io/gpu#apply). Nothing was rented." % gpu)
    med = money.per_hour(row, "median") if row else None
    if not med:
        return None, None
    about = med / 60.0 * minutes
    return max(1, int(about + 0.999)), max(1, int(about * 1.3 + 0.999))


def _card(name):
    """RTX 5090, rtx5090 and 5090 are one card."""
    return re.sub(r"\s+", "", str(name or "").lower()).replace("rtx", "")


def request(gpu, minutes, most, image, tools):
    """What the server is asked for, the same for the price and for the launch."""
    return dict({"gpu": gpu, "minutes": minutes, "ssh_key": ssh_key()[1]}, **({"max_credits": most} if most is not None else {}),
                **({"image": image} if image else {}), **({"tools": tools} if tools else {}))


def included(api, body):
    """What the machine would include and for how long, from the server; rents nothing. Asked only of a server that says it knows
    previews: an older one would take the question for a launch."""
    if api("GET", "/config", auth=False).get("previews") is not True:
        raise LpError("Starting GPUs is briefly unavailable. Nothing was started or charged. Please try again later.", code=2)
    return api("POST", "/launch", dict(body, preview=True))


def stored(st, api):
    """The job's files in the store, newest version of each; the job's own log apart."""
    d = api("GET", "/files?job=" + st["id"])
    return [f for f in d.get("files", []) if f["name"] != "job.log"], next((f for f in d.get("files", []) if f["name"] == "job.log"), None), d.get("keep_days")


def get(url, path):
    import urllib.request
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "logicpacks"}), timeout=120) as r, open(path + ".part", "wb") as f:
        while True:
            b = r.read(1 << 20)
            if not b:
                break
            f.write(b)
    os.replace(path + ".part", path)


def size(n):
    return "%.1f GB" % (n / 1e9) if n >= 1e9 else "%.1f MB" % (n / 1e6) if n >= 1e6 else "%d KB" % max(1, n // 1000)


def show_store(st, api, fetch_all):
    fs, _, days = stored(st, api)
    if not fs:
        return
    if fetch_all is not None:
        fs = [f for f in fs if not fetch_all or any(fnmatch.fnmatch(f["name"], x) for x in fetch_all)]
        if not fs:
            raise LpError("no result file has that name")
        for f in fs:
            p = os.path.normpath(os.path.join(st["out"], f["name"]))
            if p.startswith(st["out"] + os.sep) and not (os.path.exists(p) and os.path.getsize(p) == f["size"]):
                get(f["download"], p)
        print("Copied %d files (%s) to %s" % (len(fs), size(sum(f["size"] for f in fs)), st["out"]))
        return
    print("%d files, %s, in your private file store. They are deleted after %d days; links work for a day (run this again for new ones)."
          % (len(fs), size(sum(f["size"] for f in fs)), days or 7))
    if st["stage"] not in END:
        print("The job is still running: a file it is still writing is not complete yet.")
    top = sorted(fs, key=lambda f: ("/" in f["name"], -f["size"]))       # what lies at the top of ./out first: the result, not its parts
    for f in top[:8]:
        print("  %s (%s)\n    open: %s\n    download: %s" % (f["name"], size(f["size"]), f["view"], f["download"]))
    if len(top) > 8:
        print("  and %d more" % (len(top) - 8))
    print("Give the person the links: they come straight from the store. Copy a file here only if it is needed here: logicpacks gpu job %s --fetch %s"
          % (st["id"], shlex.quote(top[0]["name"])))


TOOLS = {"blender": "blender", "colmap": "splat", "comfyui": "comfyui"}


def tools_for(asked, line):
    """Ready-made tools the machine gets before it counts as ready: the named ones, and the one the command starts with."""
    names = [x for x in re.split(r"[,\s]+", asked or "") if x]
    first = os.path.basename((line.split() or [""])[0])
    return list(dict.fromkeys(names + ([TOOLS[first]] if first in TOOLS else [])))


# Around the job on the machine. A failure inside "a | b" counts; so do a program that Linux ended because the main memory was full, and a file the
# job had to make and did not. Each is said in one line of the log that starts with "lp: ". $1 is the command, the rest are the files.
WRAP = r"""k() { cat /sys/fs/cgroup/memory.events /sys/fs/cgroup/memory/memory.oom_control 2>/dev/null | awk '$1=="oom_kill"{n+=$2} END{print n+0}'; }
a=$(k); bash -o pipefail -c "$1"; c=$?; b=$(k); shift; m=
for p; do [ -n "$(find out -type f -size +0 ! -path out/job.log \( -path "out/$p" -o -name "$p" \) 2>/dev/null | head -n 1)" ] || { m=1; echo "lp: missing: $p"; }; done
[ "$b" -gt "$a" ] && { echo "lp: memory"; [ $# -gt 0 ] || [ $c != 0 ] || c=137; }
[ $c = 141 ] && [ $# -gt 0 ] && [ -z "$m" ] && c=0   # "cat x | head -n 1": head closed the pipe early, and every expected file is there
[ $c = 0 ] && [ -n "$m" ] && c=65
exit $c"""


def wrapped(st):
    return " ".join(shlex.quote(x) for x in ["bash", "-c", WRAP, "lp", st["cmd"]] + (st.get("expect") or []))


def verdict(st, code):
    """What to tell the person at the end. "Finished" only when nothing is missing."""
    try:
        with open(os.path.join(base(st["id"]), "job.log"), encoding="utf-8", errors="replace") as f:
            said = [x.strip() for x in f.read().splitlines()[-40:] if x.startswith("lp: ")]
    except OSError:
        said = []
    gone = [x[len("lp: missing: "):] for x in said if x.startswith("lp: missing: ")]
    full = "lp: memory" in said
    if code == 0:
        return "Finished." + (" On the way one program was ended because the machine's main memory was full: look at the results." if full else "")
    why = " A program was ended because the machine's main memory was full." if full else ""
    if gone:
        return "Ended, but %s %s missing.%s%s" % (", ".join(gone), "is" if len(gone) == 1 else "are", why, "" if code == 65 else " The command ended with an error (exit %s)." % code)
    return "The command ended with an error%s; the last lines are in the log.%s" % ("" if full and code == 137 else " (exit %s)" % code, why)


def credits_n(n, kind=""):
    """1 credit, 2 credits (also '1 GPU credit')."""
    return "%s %scredit%s" % (n, kind, "" if n == 1 else "s")


def again(a, cmd, most):
    """The same command with the agreed credits in it."""
    v = ["logicpacks", "gpu", "run", "--gpu", str(a.gpu), "--minutes", str(a.minutes)]
    for k in ("image", "tools", "out"):
        v += ["--" + k, getattr(a, k)] if getattr(a, k) else []
    for k in ("up", "expect"):
        for x in getattr(a, k) or []:
            v += ["--" + k, x]
    return " ".join(shlex.quote(x) for x in v + ["--max-credits", str(most), "--yes", "--"] + cmd)


def here():
    if os.name == "nt":
        raise LpError("logicpacks gpu run and gpu job do not work on Windows yet. Nothing was started. Two ways that work:\n"
                      "  logicpacks gpu launch --credits --gpu 4090 --minutes 30 --wait 30   (asks first, then shows the ssh command for the GPU)\n"
                      "  or use gpu run in WSL or in a LogicPacks workspace: https://logicpacks.io/m")


def cmd_run(a, api, names):
    here()
    cmd = [x for x in a.cmd if x != "--"] if a.cmd[:1] == ["--"] else list(a.cmd)
    if not cmd:
        raise LpError("what should run on the GPU? logicpacks gpu run --up job.sh -- bash job.sh")
    line = cmd[0] if len(cmd) == 1 else " ".join(shlex.quote(x) for x in cmd)
    gpu = names.get(str(a.gpu).lower().replace("rtx", "").strip(), a.gpu)
    for p in a.up or []:
        if not os.path.exists(p):
            raise LpError("--up %s: no such file or folder" % p)
    if a.out and os.path.exists(a.out) and (not os.path.isdir(a.out) or os.listdir(a.out)):
        raise LpError("--out %s: there are files from before. Take a new folder for each job, or leave --out away: then it gets its own. Nothing was rented." % a.out)
    if any(not x.strip() or x.startswith(("/", "-")) or ".." in x or "\n" in x for x in a.expect or []):
        raise LpError("--expect takes a file name or a path inside ./out, such as film.mp4 or 'frames/*.png'")
    if a.max_credits is not None and a.max_credits < 1:
        raise LpError("--max-credits must be 1 or more")
    if a.yes and a.max_credits is None:
        raise LpError("--yes needs --max-credits N, the most credits the person agreed to. Nothing was rented. Run the command without --yes: "
                      "it shows the price and the whole command to start it.")
    about, _ = estimate(api, gpu, a.minutes)
    if about is None:
        raise LpError("no %s is free right now; try another GPU (logicpacks gpu prices)" % gpu)
    tools = tools_for(a.tools, line)
    # The one figure to agree to is the server's own price for these minutes (the same as `gpu price`): never a local estimate,
    # never more than the account can pay, and with --max-credits never more than that (r2-gpu-run-consent-over-balance).
    p = included(api, request(gpu, a.minutes, a.max_credits, a.image, tools))
    bal = int(p.get("balance") or 0)             # from here and not from /credits, which an lp login key may not read
    if bal < 1:
        raise LpError("no GPU credits left. Ask for a grant or use Rebalance: https://logicpacks.io/access")
    top, gb, mins = p.get("max_credits"), p.get("limit_gb"), int(p.get("minutes") or a.minutes)
    if isinstance(top, bool) or not isinstance(top, int) or top < 1:
        raise LpError("the price for this GPU did not come back. Nothing was rented. Try again in a minute (logicpacks gpu price --gpu %s)." % shlex.quote(str(a.gpu)))
    if a.yes:
        if mins < a.minutes:                     # the price went up, or the limit is tight: never a job that is cut off without a word
            raise LpError("%s pay for only %d of the %d minutes on the %s machines that are free now. Nothing was rented. Run it without "
                          "--yes and --max-credits to see the price, or take fewer minutes." % (credits_n(a.max_credits), mins, a.minutes, gpu))
        most = a.max_credits                     # the yes: the server never bills above it
    else:
        most = top
    say = "%s for up to %d minutes: at most %s. You have %d GPU credits." % (gpu, mins, credits_n(top, "GPU "), bal)
    if top > bal:
        say += " Pay as you go credits pay the rest."
    if mins < a.minutes and not a.yes:
        say += " Your credits pay for %d of the %d minutes asked for; the GPU stops after %d minutes." % (mins, a.minutes, mins)
        a.minutes = mins                         # the command to start it asks for the minutes that were priced
    if gb:
        say += " %d GB of downloads and uploads are included; the GPU stops at that limit." % gb
    if not a.yes:
        from .gpu import ready_made
        if "gpu-jobs" not in " ".join(a.up or []):
            say += ("\n" + ready_made()).rstrip()
        print(say + "\nNothing is rented yet. Stop here: show the person this price and wait for the answer. That they asked for the job is not a yes "
              "to the price, and a yes to an earlier try is none for this one.\nAfter a yes to at most %s, start it with:\n  %s" % (credits_n(most), again(a, cmd, most)))
        return 0
    import secrets
    st = {"id": "gr_" + secrets.token_hex(4), "stage": "starting", "created": util.now(), "gpu": gpu, "image": a.image, "minutes": a.minutes,
          "tools": tools, "shown_gb": gb, "max_credits": most, "cmd": line, "expect": a.expect or [], "up": [os.path.abspath(p) for p in a.up or []], "tries": 0, "billed": 0,
          "out": os.path.abspath(a.out) if a.out else None}
    st["out"] = st["out"] or os.path.abspath(os.path.join("gpu-out", st["id"]))
    ssh_key()
    save(st)
    spawn(st["id"])
    end = time.time() + START_WAIT_S             # a refusal comes at once: it belongs here, and not only into gpu job
    while time.time() < end:
        now = load(st["id"])
        if now["stage"] not in ("starting", "renting") or now.get("launch") or now.get("note"):
            break
        time.sleep(0.1)
    if now["stage"] in ("failed", "stopped") and not now.get("launch") and not now.get("started"):
        raise LpError("%s Job %s did not start." % ((now.get("say") or "It could not be started").rstrip(".") + ".", st["id"]))
    if now["stage"] == "renting" and now.get("note") and not now.get("launch"):
        print("%s\n%s\nNo GPU is rented yet. Job %s goes on by itself after the yes.\nNow run: logicpacks gpu job %s --wait 540\nIt waits for the click and returns at the next step, or at once when the owner says no. Run it again until the job is done." % (say, now["note"], st["id"], st["id"]), flush=True)
        link = re.search(r"https://(?:[a-z0-9-]+\.)?logicpacks\.io/\S+", now["note"])
        if link:
            from . import gpu as _gpu
            _gpu.open_yes(link.group(0))
        return 0
    print("%s\n%s started in the background. Wait for the end with: logicpacks gpu job %s --wait 540\nIt returns as soon as the stage changes or the job ends, and shows the results: no need to sleep in between." % (say, st["id"], st["id"]))
    return 0


# ------------------------------------------------------------------ the box
class Lost(Exception):
    """the machine is gone, or cannot be reached any more"""


class Swapped(LpError):
    """another machine answers at this address: nothing is sent to it, and no other one is rented for it"""


class Box:
    def __init__(self, view, folder):
        m = re.match(r"^ssh -p (\d+) (root@[\w.:-]+)$", view.get("ssh") or "")
        if not m:
            raise Lost("no address")
        self.argv = ["ssh", "-i", ssh_key()[0], "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
                     "-o", 'UserKnownHostsFile="%s"' % os.path.join(folder, "known_hosts-" + view["id"]), "-o", "GlobalKnownHostsFile=/dev/null",
                     "-o", "HostKeyAlias=" + view["id"], "-o", "UpdateHostKeys=no", "-o", "LogLevel=ERROR", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15",
                     "-o", "ServerAliveCountMax=4", "-p", m.group(1), m.group(2)]

    def sh(self, cmd, src=None, out=None, timeout=60):
        """src and out are files on disk: results can be larger than the memory of a small workspace."""
        try:
            p = subprocess.run(self.argv + [cmd], stdin=src or subprocess.DEVNULL, stdout=out or subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise Lost("timeout")
        if p.returncode == 255 and b"Host key verification failed" in p.stderr:
            raise Swapped("The GPU machine answers with another identity than before, so nothing more was sent to it and the job was ended. "
                          "Please tell us at https://logicpacks.io/access if you see this again.")
        if p.returncode == 255:
            raise Lost(p.stderr.decode("utf-8", "replace")[-200:])
        return p


def send(box, paths, into=""):
    """Files and folders into /root/work (or a folder in it)."""
    with tempfile.TemporaryFile(dir=base()) as f:
        with tarfile.open(fileobj=f, mode="w:gz", compresslevel=1) as t:
            for p in paths:
                t.add(p, os.path.join(into, os.path.basename(p.rstrip("/"))))
        f.seek(0)
        if box.sh("mkdir -p %s/out && tar -C %s -xzf -" % (WORK, WORK), src=f, timeout=3600).returncode:
            raise LpError("the files could not be unpacked on the GPU machine (is its disk full?)")


def unpack(t, out):
    """The files of an open tar, only into the results folder. The machine belongs to somebody else: a path that leads out is left out.
    Done here, as Python has a safe way for it only in its newer versions."""
    root, n = os.path.realpath(out), 0
    for m in t:
        to = os.path.realpath(os.path.join(root, m.name))
        if not (m.isfile() or m.islnk()) or not to.startswith(root + os.sep):
            continue
        try:
            src = t.extractfile(m)
        except KeyError:            # a second name for a file that is not in the tar
            continue
        os.makedirs(os.path.dirname(to), exist_ok=True)
        with src, open(to, "wb") as f:
            shutil.copyfileobj(src, f, 1 << 20)
        os.chmod(to, 0o755 if m.mode & 0o100 else 0o644)
        os.utime(to, (m.mtime, m.mtime))
        n += 1
    return n


def fetch(box, st, final=False):
    """New and changed files of /root/work/out. While the job runs, files touched in the last 5 seconds wait for the next round: they may
    be half written, and a job that goes on elsewhere would take them for finished. The mark moves only after all is written here."""
    since = "-cnewer /root/.lp-mark" if st.get("synced") else ""
    until = "" if final else "! -cnewer /root/.lp-next"
    n = 0
    with tempfile.TemporaryFile(dir=base()) as f:
        box.sh("cd %s/out 2>/dev/null || exit 0; touch -d '-5 seconds' /root/.lp-next; find . -type f %s %s -print0 | tar --null -T - -cf - 2>/dev/null"
               % (WORK, since, until), out=f, timeout=3600)
        if f.seek(0, os.SEEK_END):
            f.seek(0)
            os.makedirs(st["out"], exist_ok=True)
            with tarfile.open(fileobj=f) as t:
                n = unpack(t, st["out"])
    box.sh("mv -f /root/.lp-next /root/.lp-mark")
    save(st, synced=True, files=st.get("files", 0) + n)


# ------------------------------------------------------------------ the background worker
class Stopped(Exception):
    """the person asked for it"""


def asked_to_stop(rid):
    """A file of its own: the worker writes state.json all the time and would overwrite the wish with its own copy."""
    return os.path.exists(os.path.join(base(rid), "stop"))


def lock(rid):
    """The open lock file when no worker follows this job (the system frees it when a worker dies, however it dies), else None."""
    import fcntl                    # not on Windows, where here() has said so before
    f = open(os.path.join(base(rid), "worker.lock"), "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f
    except OSError:
        f.close()


def spawn(rid):
    from .keyd import lp_command
    with open(os.path.join(base(rid), "worker.log"), "a") as log:
        subprocess.Popen(lp_command() + ["gpu", "job", rid, "--work"], stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)


def revive(st):
    """A workspace that goes to sleep ends everything it started, also the part that follows the job. The GPU machine works on; the next
    look at the job picks the same machine up again."""
    f = lock(st["id"]) if st["stage"] not in END and util.now() - st["created"] > 20 else None
    if f:
        f.close()
        spawn(st["id"])
    return bool(f)


def work(rid, api):
    mine = lock(rid)
    if not mine:
        return 0
    try:
        return follow(rid, api)
    finally:
        mine.close()


def follow(rid, api):
    st = load(rid)
    if st["stage"] in END:
        return 0
    try:
        while True:
            try:
                code = attempt(st, api)
                stop(st, api)           # first stop paying, then say it is finished
                return save(st, stage="done" if code == 0 else "failed", code=code,
                            say=verdict(st, code)) or 0
            except Lost:
                stop(st, api)
                if asked_to_stop(rid):
                    raise Stopped()
                if st["tries"] >= 2:
                    return save(st, stage="failed", say=GONE + " It happened twice, so it was not started again. Saved files are in the results folder.") or 0
                if st.get("launch"):
                    raise LpError("The GPU machine cannot be reached and could not be stopped from here; it stops by itself at its time limit. "
                                  "No second one was rented.")
                save(st, synced=False, started=None, say=GONE + " Starting again on another one with the files saved so far.")
    except Stopped:
        stop(st, api)
        save(st, stage="stopped", say=STOPPED)
    except LpError as e:
        stop(st, api)
        save(st, **({"stage": "stopped", "say": STOPPED} if asked_to_stop(rid) else {"stage": "failed", "say": str(e)[:400]}))
    except Exception as e:
        save(st, stage="failed", say="The job stopped because of a problem on this side (%s)." % type(e).__name__)
        raise
    finally:
        stop(st, api)
    return 0


def stop(st, api):
    """Stops billing. Tried until the server says it is over; the server and the box also have their own deadline."""
    if not st.get("launch"):
        return
    for i in range(10):
        try:
            d = api("POST", "/launch/%s/stop" % st["launch"])
            if d.get("state") in ("destroyed", "failed"):
                return save(st, billed=st.get("billed_before", 0) + int(d.get("billed") or 0), billed_before=st.get("billed_before", 0) + int(d.get("billed") or 0),
                            launch=None)
        except Exception:
            pass
        time.sleep(min(30, 3 * (i + 1)))


def over(view):
    """Why a machine that was running is not there any more: an agreed end, or a lost host (the job may go on elsewhere)."""
    r = view.get("end_reason") or ""
    if "credits" in r or "time limit" in r or "mining" in r:
        return LpError("the GPU stopped: %s. Files saved until then are in the results folder." % r)
    return Lost(r)


def ours(st, api, looks=1):
    """The machine the server already has for this job, or None. Asked when it is not certain whether a launch arrived."""
    for i in range(looks):
        if i:
            time.sleep(LOOK_S)
        try:
            rows = api("GET", "/launch")["launches"]
        except Exception:
            if i + 1 == looks:
                raise LpError("The server cannot be reached, so it is not known whether a GPU was rented for this job. No second one was rented, "
                              "and one that runs stops by itself at its time limit. Look with: logicpacks gpu status")
            continue
        d = next((x for x in rows if x.get("job") == st["id"] and x.get("state") in ("creating", "running")), None)
        if d:
            return d


def rent(st, api, left):
    """One launch, and never a second one while the fate of the first is open."""
    from . import gpu
    d = ours(st, api, 6) if st["stage"] == "renting" else None        # an earlier worker was ended between the launch and its answer
    if d:
        return d
    save(st, stage="renting", tries=st["tries"] + 1)
    try:
        return gpu.send_launch(dict(request(st["gpu"], st["minutes"], left, st["image"], st.get("tools")), job=st["id"],
                                           **({"shown_limit_gb": st["shown_gb"]} if st.get("shown_gb") else {})),       # the limit the person agreed to
                               lambda t: save(st, note=t), api, lambda: asked_to_stop(st["id"]))     # in a workspace its owner can be asked first; gpu job shows where to click
    except LpError as e:
        if getattr(e, "gpu_code", None):
            raise                   # the owner said no, or nobody said yes in time: a clear answer
        code = getattr(e, "http", None)
        if code and code < 500 and code != 409:
            raise                   # a plain no
        lost = code in (None, 502, 504) or code >= 520          # no answer from our server itself
        d = ours(st, api, 6 if lost else 1)
        if d:
            return d
        if lost:
            raise LpError("The launch got no answer, and the server has no GPU for this job. Nothing is running; start it again.")
        raise


def attempt(st, api):
    left = st["max_credits"] - st.get("billed_before", 0)
    if left < 1:
        raise LpError("the agreed credits are used up")
    if asked_to_stop(st["id"]):
        raise Stopped()
    if st.get("launch"):                # an earlier worker rented it and was ended: go on with that machine
        d = {"id": st["launch"], "state": "creating"}
    else:
        d = rent(st, api, left)
        save(st, launch=d["id"])

    def view():
        for _ in range(8):
            try:
                v = api("GET", "/launch/" + d["id"])
                save(st, billed=st.get("billed_before", 0) + int(v.get("billed") or 0))
                return v
            except Exception:
                time.sleep(8)
        return {}
    if st.get("started"):
        d = dict(d, **view())
        if st.get("store") and d.get("exit_code") is not None:      # it finished while nobody was looking
            return d["exit_code"]
        if d.get("state") in ("destroyed", "failed"):
            raise over(d)
    while d.get("state") == "creating":
        time.sleep(POLL_S)
        if asked_to_stop(st["id"]):
            raise Stopped()
        d = dict(d, **view())
    if d.get("state") != "running":
        raise LpError("no GPU came up: %s" % (d.get("end_reason") or d.get("message") or "try again in a few minutes"))
    box = Box(d, base(st["id"]))
    t0, why = time.time(), None
    while True:
        try:
            box.sh("true", timeout=20)
            break
        except Lost as e:
            why = e
        if asked_to_stop(st["id"]):
            raise Stopped()
        if time.time() - t0 > REACH_S:
            v = view()
            if v.get("state") in ("destroyed", "failed"):
                raise over(v)
            if not st.get("started"):           # never reached: a blocked way out, not a lost machine. Another one would cost the same for nothing
                port = (re.match(r"^ssh -p (\d+) ", d.get("ssh") or "") or [None, "?"])[1]
                raise LpError(NO_SSH % port)
            raise why
        time.sleep(3)
    if not st.get("started"):
        save(st, stage="uploading", store=bool(d.get("file_store")) and box.sh("command -v lp-save").returncode == 0)
        send(box, st["up"])
        if st["tries"] > 1 and not st["store"] and os.path.isdir(st["out"]):
            send(box, [os.path.join(st["out"], x) for x in sorted(os.listdir(st["out"]))], "out")
        # every part is cut off from ssh's pipes, or ssh would stay open until the job ends
        run = "(cd %s && nohup setsid %s >/root/job.log 2>&1; echo $? >/root/job.rc) >/dev/null 2>&1 </dev/null &" % (WORK, wrapped(st))
        if st["store"]:             # it puts back what an earlier machine saved, sends every finished file, and ends the rental when all has arrived
            run = "(cd %s && mkdir -p out && nohup setsid lp-save run out -- %s >/root/save.log 2>&1; echo $? >/root/job.rc) >/dev/null 2>&1 </dev/null &" % (
                WORK, wrapped(st))
        box.sh("rm -f /root/job.rc; " + run)
        save(st, stage="running", started=util.now())
    last, fails = time.time(), 0
    logf = WORK + "/out/job.log" if st.get("store") else "/root/job.log"

    def finished(v):
        """The machine ended itself after everything was saved: the log comes from the store."""
        if not st.get("store") or v.get("exit_code") is None:
            return False
        try:
            f = stored(st, api)[1]
            if f:
                get(f["download"], os.path.join(base(st["id"]), "job.log"))
        except Exception:
            pass                    # only the last lines for the person; the files are safe
        return True
    while True:
        time.sleep(POLL_S)
        if asked_to_stop(st["id"]):
            raise Stopped()
        try:
            # first whether it ended, then the log: the other way round the last lines can be missing
            p = box.sh("r=$(cat /root/job.rc 2>/dev/null); tail -c 6000 %s; printf '\\n@rc@%%s' \"$r\"" % logf, timeout=40)
            text, _, rc = p.stdout.decode("utf-8", "replace").rpartition("\n@rc@")
            fails = 0
            util.write_private(os.path.join(base(st["id"]), "job.log"), text)
            if rc.strip().lstrip("-").isdigit():
                v = view() if st.get("store") else {}
                if finished(v):
                    return v["exit_code"]
                save(st, stage="fetching results")          # also when the store did not take everything: then it comes here
                if st.get("store"):
                    save(st, copied=True)
                fetch(box, st, final=True)
                return int(rc)
            if time.time() - last > SYNC_S and not st.get("store"):
                fetch(box, st)
                last = time.time()
        except Lost:
            fails += 1
            v = view()
            if finished(v):
                return v["exit_code"]
            if v.get("state") in ("destroyed", "failed"):      # no answer at all is our own line, not a lost machine
                raise over(v)
            if fails >= 5 and v:
                raise


# ------------------------------------------------------------------ looking
def cmd_job(a, api):
    here()
    if a.work:
        return work(a.id, api)
    if not a.id:
        rows = [load(x) for x in sorted(os.listdir(base())) if x.startswith("gr_")]
        for st in sorted(rows, key=lambda s: -s["created"])[:10]:
            print("%s  %s  %-17s %s  %d credits  %s" % (st["id"], time.strftime("%Y-%m-%d %H:%M", time.localtime(st["created"])), st["stage"], st["gpu"], st.get("billed", 0), st["cmd"][:60]))
        if not rows:
            print("no GPU jobs here (logicpacks gpu run --help)")
        return 0
    st = load(a.id)
    if a.stop and st["stage"] not in END:
        util.write_private(os.path.join(base(st["id"]), "stop"), "")
        if st.get("launch"):                # at once, also when the background part is busy with a long copy
            api("POST", "/launch/%s/stop" % st["launch"])
        t0 = time.time()
        gone = None
        while st["stage"] not in END and time.time() - t0 < STOP_WAIT_S and not gone:
            time.sleep(0.5)
            gone, st = lock(st["id"]), load(a.id)
        if st["stage"] not in END:          # the background part is gone: finish for it
            stop(st, api)
            save(st, stage="stopped", say=STOPPED)
    if revive(st):
        print("Picked the job up again (the part that follows it had been ended, for example when the workspace went to sleep).")
    t0, first = time.time(), st["stage"]
    while a.wait and st["stage"] not in END and st["stage"] == first and time.time() - t0 < a.wait:
        time.sleep(2)
        st = load(a.id)
    note = st.get("note") if st["stage"] == "renting" else None
    if st["stage"] not in END and st.get("launch"):         # the credits as they are now, not as of the follower's last look
        try:
            v = api("GET", "/launch/" + st["launch"])
            st["billed"] = max(st.get("billed", 0), st.get("billed_before", 0) + int(v.get("billed") or 0))
            note = (v.get("traffic") or {}).get("note")
        except Exception:
            pass
    mins = ((st["updated"] if st["stage"] in END else util.now()) - st["created"]) / 60.0
    print("%s: %s, %s, %.0f min, %s used (at most %d)" % (st["id"], st["stage"], st["gpu"], mins, credits_n(st.get("billed", 0), "GPU "), st["max_credits"]))
    if note:
        print(note)
    if st.get("say"):
        print(st["say"])
    try:
        with open(os.path.join(base(st["id"]), "job.log"), encoding="utf-8", errors="replace") as f:
            tail = [x for x in f.read().replace("\r", "\n").splitlines() if x.strip()][-a.lines:]
        print("\n".join("  " + x[:200] for x in tail))
    except OSError:
        pass
    if st.get("store"):
        show_store(st, api, a.fetch)
    if st.get("files"):
        print("Results so far: %d files in %s" % (st["files"], st["out"]))
    if a.wait and st["stage"] not in END:          # an AI that stops here leaves the person without the result
        print("Not finished yet%s. Run it again: logicpacks gpu job %s --wait %d" % (
            ": the owner has not answered" if st["stage"] == "renting" and note and not st.get("launch") else "", st["id"], a.wait))
    return 1 if st["stage"] == "failed" else 0
