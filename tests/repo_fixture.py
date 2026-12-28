"""Shared setup for repo-pack tests: a throwaway Next.js + Stripe sample repo (tests/fixtures/repo-sample) in a temp folder."""
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURE = os.path.join(ROOT, "tests", "fixtures", "repo-sample")
SKILL = os.path.join(ROOT, "tests", "fixtures", "repo-sample-skill")
GIT_ENV = {"GIT_AUTHOR_NAME": "lp-test", "GIT_AUTHOR_EMAIL": "lp-test@example.com", "GIT_COMMITTER_NAME": "lp-test",
           "GIT_COMMITTER_EMAIL": "lp-test@example.com", "GIT_CONFIG_NOSYSTEM": "1"}


def env_for(home, registry="http://127.0.0.1:9"):
    e = dict(os.environ, LP_HOME=home, LP_MASTER_BACKEND="file", LP_NO_UPDATE_CHECK="1", LP_NO_NOTICES="1", LP_REGISTRY=registry,
             PYTHONPATH=ROOT, **GIT_ENV)
    for k in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy", "ALL_PROXY", "all_proxy"):
        e.pop(k, None)
    return e


def git(repo, *args, env=None, check=True):
    p = subprocess.run(["git", "-C", repo] + list(args), capture_output=True, text=True, env=env or dict(os.environ, **GIT_ENV))
    if check and p.returncode != 0:
        raise AssertionError("git %s: %s" % (" ".join(args), p.stderr))
    return p.stdout


def lp(args, env, cwd, check=True, timeout=300, input=None):
    p = subprocess.run([sys.executable, "-m", "lp"] + list(args), env=env, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                       input=input)
    if check and p.returncode != 0:
        raise AssertionError("lp %s failed (%d):\n%s\n%s" % (" ".join(args), p.returncode, p.stdout, p.stderr))
    return p


def make_repo(base, name="shop", remote="https://github.com/lpqa-demo/shop-demo.git"):
    d = os.path.join(base, name)
    shutil.copytree(FIXTURE, d)
    git(d, "init", "-q", "-b", "main")
    git(d, "config", "user.name", "lp-test")
    git(d, "config", "user.email", "lp-test@example.com")
    git(d, "config", "commit.gpgsign", "false")
    # no background `git gc --auto` / maintenance in this repo: a detached repack could drop a loose object while a test
    # clones it ("failed to copy file to .../objects/77/..."; seen once on the macOS CI runner)
    git(d, "config", "gc.auto", "0")
    git(d, "config", "maintenance.auto", "false")
    git(d, "remote", "add", "origin", remote)
    git(d, "add", "-A")
    git(d, "commit", "-qm", "shop-demo")
    return d


def init_pack(repo, env, with_skill=True, fast_setup=True):
    """`logicpacks init --repo`, then what a maintainer does before committing: no npm install in tests (the fixture's dev server
    has no dependencies), add the project Super Skill, pin its refs, commit."""
    lp(["init", "--repo"], env, repo)
    if fast_setup:
        p = os.path.join(repo, ".logicpacks", "pack.yaml")
        t = open(p).read().replace("  setup: npm install\n", "  setup: \"\"\n")
        open(p, "w").write(t)
    if with_skill:
        shutil.copytree(os.path.join(SKILL, "orders-and-refunds"), os.path.join(repo, ".logicpacks", "skills", "orders-and-refunds"))
        p = os.path.join(repo, ".logicpacks", "rules.yaml")
        t = open(p).read().replace("  must_read: []", "  must_read:\n    - orders-and-refunds")
        open(p, "w").write(t)
        lp(["repo", "refresh", "--accept"], env, repo)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "LogicPacks repo pack")
    return repo


def tmpdir(prefix="lp-repo-"):
    return tempfile.mkdtemp(prefix=prefix)


def tree_bytes(d):
    """{relpath: bytes} of every file outside .git (to compare a tree byte for byte)."""
    out = {}
    for dd, dirs, fs in os.walk(d):
        dirs[:] = [x for x in dirs if x != ".git"]
        for f in fs:
            p = os.path.join(dd, f)
            out[os.path.relpath(p, d)] = open(p, "rb").read()
    return out
