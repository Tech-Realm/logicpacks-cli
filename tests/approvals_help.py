"""Test helper: a standing mail.attach token for a throwaway LP_HOME (made in a child process, the way `lpc approvals
token` stores it; tests only: the real command asks a person at a terminal)."""
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def mail_token(lp_home, folder, seconds=3600, home=None):
    env = dict(os.environ, LP_HOME=lp_home, PYTHONPATH=ROOT)
    if home:
        env["HOME"] = env["USERPROFILE"] = home
    code = ("import sys; from lp.lpc import approvals; "
            "print(approvals.create_token('mail.attach', sys.argv[1], int(sys.argv[2]), 'test')[0])")
    r = subprocess.run([sys.executable, "-c", code, folder, str(seconds)], env=env, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError("could not make a test approvals token: %s" % r.stderr[-400:])
    return r.stdout.strip().splitlines()[-1]


def allow_all(lp_home, key, owner_pid=None, seconds=3600, home=None):
    """An "allow all" session grant (what a person's Allow all makes) for `key`: a 32-hex M18 agent session id (then also
    its run file, owned by `owner_pid`) or the Mail page agent's `page_...` key."""
    env = dict(os.environ, LP_HOME=lp_home, PYTHONPATH=ROOT)
    if home:
        env["HOME"] = env["USERPROFILE"] = home
    code = ("import sys, time, json, os; from lp.lpc import approvals as A; k = sys.argv[1]; now = int(time.time()); "
            "A._put('sessions', k, {'sid': k, 'scope': 'mail.attach', 'by': 'test', 'at': now, 'expires': now + int(sys.argv[2])}); "
            "pid = int(sys.argv[3]); "
            "d = os.path.join(os.environ['LP_HOME'], 'run', 'sess', k); "
            "pid and (os.makedirs(d, exist_ok=True) or open(os.path.join(d, 'session.json'), 'w').write(json.dumps({'sid': k, 'owner_pid': pid})))")
    r = subprocess.run([sys.executable, "-c", code, key, str(seconds), str(owner_pid or 0)], env=env, capture_output=True, text=True,
                       timeout=60)
    if r.returncode != 0:
        raise RuntimeError("could not make a test allow-all grant: %s" % r.stderr[-400:])


def page_agent_key(pid, agent_token):
    """The Mail page server's allow-all key (deployd/m-init/lpmail/src/agent.rs agent_session)."""
    import hashlib
    return "page_" + hashlib.sha256(("%d:%s" % (pid, agent_token)).encode()).hexdigest()[:16]
