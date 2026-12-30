"""lp follows a backend deploy as long as the server may still build it (40 min image builds): it gave up at 20 min before."""
import os
import unittest
from unittest import mock

from lp import deploy


class Clock:
    def __init__(self):
        self.t = 1000.0

    def time(self):
        return self.t

    def sleep(self, s):
        self.t += s


def follow(statuses_until, env=None, extra=None):
    """Poll answers 'building' until the clock passes statuses_until seconds, then 'live'."""
    c = Clock()
    start = c.t

    def lpd(method, path, *a, **k):
        r = {"status": "live" if c.t - start >= statuses_until else "building", "url": "https://x", "n": 1, "branch": "main"}
        r.update(extra or {})
        return r
    with mock.patch.object(deploy, "lpd", lpd), mock.patch.object(deploy.time, "time", c.time), \
            mock.patch.object(deploy.time, "sleep", c.sleep), mock.patch.object(deploy, "say", lambda *a, **k: None), \
            mock.patch.dict(os.environ, env or {}, clear=False):
        if not env:
            os.environ.pop("LP_DEPLOY_WAIT_SECS", None)
        return deploy._follow({"poll": "/v1/x"})


class FollowWait(unittest.TestCase):
    def test_a_build_of_30_minutes_is_followed_to_live(self):
        self.assertEqual(follow(30 * 60)["url"], "https://x")     # failed before: "still running" at 20 min

    def test_gives_up_after_the_servers_limit(self):
        with self.assertRaises(deploy.LpError) as e:
            follow(4 * 3600)
        self.assertIn("still running after 50 min", str(e.exception))

    def test_the_server_can_say_a_longer_limit(self):
        self.assertEqual(follow(70 * 60, extra={"wait_secs": 4500})["url"], "https://x")

    def test_env_sets_the_limit(self):
        with self.assertRaises(deploy.LpError):
            follow(10 * 60, env={"LP_DEPLOY_WAIT_SECS": "300"})


if __name__ == "__main__":
    unittest.main()


class FollowBlips(unittest.TestCase):
    def run_with(self, answers):
        c = Clock()
        seq = list(answers)

        def lpd(method, path, *a, **k):
            x = seq.pop(0) if len(seq) > 1 else seq[0]
            if isinstance(x, Exception):
                raise x
            return x
        with mock.patch.object(deploy, "lpd", lpd), mock.patch.object(deploy.time, "time", c.time), \
                mock.patch.object(deploy.time, "sleep", c.sleep), mock.patch.object(deploy, "say", lambda *a, **k: None):
            os.environ.pop("LP_DEPLOY_WAIT_SECS", None)
            return deploy._follow({"poll": "/v1/x"})

    def err(self, http, said, body=None):
        e = deploy.LpError("LogicPacks Deploy: %s" % said, code=2)
        e.http, e.kind, e.said, e.body = http, None, said, body or {"error": said}
        return e

    def test_a_slow_edge_answer_does_not_end_the_follow(self):
        building = {"status": "building"}
        live = {"status": "live", "url": "https://x", "n": 1, "branch": "main"}
        # failed before: lp ended with "LogicPacks Deploy: slow" while the build went on (6b QA, rails try 4)
        r = self.run_with([building, self.err(504, "slow"), self.err(503, "origin_offline"), deploy.LpError("cannot reach x: timed out"),
                           building, live])
        self.assertEqual(r["url"], "https://x")

    def test_a_real_refusal_still_ends_it(self):
        with self.assertRaises(deploy.LpError):
            self.run_with([{"status": "building"}, self.err(404, "no app q")])

    def test_a_long_run_of_errors_ends_it(self):
        with self.assertRaises(deploy.LpError):
            self.run_with([self.err(504, "slow")])
