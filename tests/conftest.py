"""pytest: the socket guard for the whole suite (tests/netguard/lpc_netguard.py). No test may reach the network.

The guard goes on in the pytest process and, through PYTHONPATH + tests/netguard/sitecustomize.py, in every Python child a
test starts (lpc, the fakes, servers). Each blocked attempt is written to one log per pytest process; the autouse
fixture fails the test that made one, and the run fails at the end if a child wrote one after its test ended.
LPC_NETGUARD=0 turns it off (to find out whether a failure is the guard's). unittest runs (CI's discover) do not load it.

pytest -n (xdist): each test class stays on one worker (pytest_xdist_make_scheduler below).
"""
import os
import sys
import tempfile

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
GUARD_DIR = os.path.join(HERE, "netguard")
ON = os.environ.get("LPC_NETGUARD", "1") not in ("0", "false", "no", "off")

if GUARD_DIR not in sys.path:
    sys.path.insert(0, GUARD_DIR)
import lpc_netguard  # noqa: E402

_LOG = {}


def _repo_status():
    """`git status --porcelain --ignored` of this checkout (set of lines), or None without git."""
    import subprocess
    try:
        r = subprocess.run(["git", "-C", REPO, "status", "--porcelain", "--ignored", "--untracked-files=all", "--", ".",
                            ":(exclude)**/__pycache__/**", ":(exclude)**/*.pyc"],
                           capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    return set(r.stdout.splitlines()) if r.returncode == 0 else None


def pytest_configure(config):
    # no test may write into the checkout itself (1 Jan: an `init` ran with the repo as its folder and added
    # AGENTS.md, CLAUDE.md, PACK.md, .logicpacks/ and a .gitignore block): the controller compares git status at the end
    if not hasattr(config, "workerinput"):
        _LOG["repo"] = _repo_status()
    # No test may act as the person running it on GitHub: gh (not Python, so the socket guard cannot see it) gets an empty
    # config folder and no token, so a real gh that a test reaches by mistake is signed out (1 Jan: a patch that missed
    # let `gh repo create` run with the developer's own sign-in; GitHub refused the name, nothing was made)
    _LOG["gh"] = tempfile.mkdtemp(prefix="lpc-test-gh-")
    os.environ["GH_CONFIG_DIR"] = _LOG["gh"]
    for k in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"):
        os.environ.pop(k, None)
    if not ON:
        return
    fd, log = tempfile.mkstemp(prefix="lpc-netguard-%d-" % os.getpid(), suffix=".log")
    os.close(fd)
    _LOG["path"] = log
    os.environ["LPC_NETGUARD_LOG"] = log
    parts = [p for p in (os.environ.get("PYTHONPATH") or REPO).split(os.pathsep) if p and p != GUARD_DIR]
    os.environ["PYTHONPATH"] = os.pathsep.join([GUARD_DIR] + parts)
    os.environ["LPC_NETGUARD_SITE"] = GUARD_DIR
    lpc_netguard.install(log)


def _why(entries):
    return "; ".join("pid %s %s %s (%s; started under %s)" % (e.get("pid"), e.get("what"), e.get("target"),
                                                          " ".join(e.get("argv") or [])[:120], e.get("test") or "?")
                     for e in entries[:5])


@pytest.fixture(autouse=True)
def _no_network():
    """Fails the test if it (or a Python child it started) tried to reach the network."""
    log = _LOG.get("path")
    if not log:
        yield
        return
    yield
    # everything logged since the last check: this test's tries, and those of a child an earlier test left running
    # (each entry names the test it was started under), so no try goes unreported, with xdist too
    got, _LOG["seen"] = lpc_netguard.read(log, _LOG.get("seen", 0))
    if got:
        pytest.fail("netguard: a network try during this test: %s" % _why(got), pytrace=False)


def pytest_sessionfinish(session, exitstatus):
    before = _LOG.pop("repo", None)
    if before is not None:
        new = sorted((_repo_status() or set()) - before)
        if new:
            sys.stderr.write("\nrepo guard: the tests changed this checkout: %s\n" % "; ".join(new[:10]))
            session.exitstatus = 1
    gh = _LOG.pop("gh", None)
    if gh:
        import shutil
        shutil.rmtree(gh, ignore_errors=True)           # the empty folder pytest_configure made
    log = _LOG.pop("path", None)
    if not log:
        return
    got, _ = lpc_netguard.read(log, _LOG.pop("seen", 0))      # only what no test has reported yet
    try:
        os.remove(log)                                  # the temp file pytest_configure made
    except OSError:
        pass
    if got:
        sys.stderr.write("\nnetguard: %d network attempt(s) in this run: %s\n" % (len(got), _why(got)))
        session.exitstatus = 1


# pytest -n (xdist): keep each test class on one worker. Several unittest classes build state once in setUpClass and their
# test_N methods run in order on it (test_org OrgEvidence: test_3 reads the re-run test_2 recorded; test_presence: test_4..6
# use the passkey test_1..3 registered; test_lpc_spaces ApiE2E test_3). xdist's default "load" mode hands the methods of one
# class to different workers, each with its own setUpClass, so a later step ran without the earlier ones. "loadscope" sends a
# whole class (or a module's plain functions) to one worker. An explicit --dist other than the default is left alone.
@pytest.hookimpl(optionalhook=True)
def pytest_xdist_make_scheduler(config, log):
    if config.getoption("dist", "load") != "load":
        return None
    from xdist.scheduler import LoadScopeScheduling
    return LoadScopeScheduling(config, log)
