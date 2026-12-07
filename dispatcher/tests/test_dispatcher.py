"""Unit tests for the dispatcher. No network, no Docker daemon: GitHub and Docker are faked.

Run (from repo root):
    docker run --rm -v "$PWD/dispatcher:/app" -w /app gh-runner-dispatcher:latest python -m unittest discover -s tests -t . -v
or locally with requests + docker installed:
    cd dispatcher && python -m unittest discover -s tests -t . -v
"""
import json
import socket
import threading
import time
import unittest
import urllib.error
import urllib.request
from collections import deque
from unittest import mock

import dispatcher as D


# --------------------------------------------------------------------------- helpers
def iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def job(jid=1, status="queued", labels=("self-hosted", "local-docker"), created=None, **kw):
    j = {"id": jid, "name": f"job{jid}", "status": status, "conclusion": None,
         "labels": list(labels), "runner_name": None, "created_at": created or iso(time.time()),
         "started_at": None, "html_url": f"https://github.com/o/r/actions/runs/9/job/{jid}"}
    j.update(kw)
    return j


class FakeGH:
    owner = "o"

    def __init__(self, routes=None, repo=None):
        self.routes = routes or {}
        self.repo = repo
        self.calls = []
        self.deleted = []
        self.rate = {}

    def get(self, path, params=None, cache=False):
        self.calls.append(path)
        return self.routes[path]

    def repo_conditional(self, full):
        if isinstance(self.repo, Exception):
            raise self.repo
        return self.repo

    def delete_runner(self, full, rid):
        self.deleted.append((full, rid))


def bare_dispatcher(repos=None):
    """A Dispatcher without __init__ (which talks to Docker and GitHub)."""
    d = object.__new__(D.Dispatcher)
    d.ghs = {}
    d.dk = mock.Mock()
    d.dk.containers.list.return_value = []
    d.repos = repos or {}
    d.last_refresh = time.time()
    d.repo_state, d.pushed_at, d.next_poll, d.hot_until, d.active_runs = {}, {}, {}, {}, {}
    d.prev_local, d.recent = {}, deque(maxlen=30)
    d.snapshot = {"generated_at": 0}
    return d


# --------------------------------------------------------------------------- private-only rule
class PrivateRule(unittest.TestCase):
    def test_only_explicit_private_passes(self):
        self.assertTrue(D.is_private({"private": True, "visibility": "private"}))
        for repo in [{"private": False, "visibility": "public"},
                     {"private": True, "visibility": "internal"},
                     {"private": True}, {"visibility": "private"},
                     {"private": "true", "visibility": "private"}, {}, None, []]:
            self.assertFalse(D.is_private(repo), repo)

    def test_self_test_passes(self):
        D.private_rule_self_test()  # exits on failure


class Labels(unittest.TestCase):
    def test_requires_opt_in_label(self):
        self.assertTrue(D.wants_us(["self-hosted", "local-docker"]))
        self.assertTrue(D.wants_us(["Self-Hosted", "LOCAL-DOCKER", "linux"]))

    def test_rejects_hosted_or_unknown_labels(self):
        self.assertFalse(D.wants_us(["self-hosted"]))
        self.assertFalse(D.wants_us(["ubuntu-latest"]))
        self.assertFalse(D.wants_us(["self-hosted", "local-docker", "gpu"]))
        self.assertFalse(D.wants_us([]))


# --------------------------------------------------------------------------- watchdog
class WatchdogVerdict(unittest.TestCase):
    def test_private_repo_is_kept(self):
        gh = FakeGH(repo=(200, {"private": True, "visibility": "private"}))
        self.assertIsNone(D.watchdog_verdict(gh, "o/r", {}, time.time()))

    def test_public_repo_is_killed(self):
        gh = FakeGH(repo=(200, {"private": False, "visibility": "public"}))
        self.assertIn("public", D.watchdog_verdict(gh, "o/r", {}, time.time()))

    def test_deleted_or_inaccessible_repo_is_killed(self):
        for code in (404, 410):
            gh = FakeGH(repo=(code, None))
            self.assertIn(str(code), D.watchdog_verdict(gh, "o/r", {}, time.time()))

    def test_missing_token_is_killed(self):
        self.assertIsNotNone(D.watchdog_verdict(None, "o/r", {}, time.time()))

    def test_errors_fail_closed_after_timeout(self):
        gh = FakeGH(repo=RuntimeError("network down"))
        ff, t0 = {}, 1000.0
        self.assertIsNone(D.watchdog_verdict(gh, "o/r", ff, t0))  # first failure: tolerate
        self.assertIsNone(D.watchdog_verdict(gh, "o/r", ff, t0 + D.WATCHDOG_FAIL_CLOSED_SECONDS - 1))
        self.assertIn("unverifiable",
                      D.watchdog_verdict(gh, "o/r", ff, t0 + D.WATCHDOG_FAIL_CLOSED_SECONDS))

    def test_success_resets_failure_clock(self):
        ff = {"o/r": 1000.0}
        gh = FakeGH(repo=(200, {"private": True, "visibility": "private"}))
        D.watchdog_verdict(gh, "o/r", ff, 5000.0)
        self.assertNotIn("o/r", ff)

    def test_unexpected_status_counts_as_error(self):
        gh = FakeGH(repo=(500, None))
        ff = {}
        self.assertIsNone(D.watchdog_verdict(gh, "o/r", ff, 1000.0))
        self.assertIn("o/r", ff)


# --------------------------------------------------------------------------- scanning
class ScanRepo(unittest.TestCase):
    def test_one_runs_request_and_only_unfinished_runs_inspected(self):
        runs = {"workflow_runs": [
            {"id": 1, "status": "completed", "name": "CI"},
            {"id": 2, "status": "pending", "name": "CI", "run_number": 7, "head_branch": "main"},
            {"id": 3, "status": "in_progress", "name": "Lint", "run_number": 8, "head_branch": "dev"},
        ]}
        gh = FakeGH({
            "/repos/o/r/actions/runs": runs,
            "/repos/o/r/actions/runs/2/jobs": {"jobs": [job(10), job(11, status="completed")]},
            "/repos/o/r/actions/runs/3/jobs": {"jobs": [job(12, status="in_progress",
                                                            labels=["ubuntu-latest"])]},
        })
        d = bare_dispatcher()
        jobs = d.scan_repo(gh, "o/r")
        self.assertEqual(gh.calls.count("/repos/o/r/actions/runs"), 1)
        self.assertNotIn("/repos/o/r/actions/runs/1/jobs", gh.calls)
        self.assertEqual(sorted(j["id"] for j in jobs), [10, 12])
        by_id = {j["id"]: j for j in jobs}
        self.assertTrue(by_id[10]["local"])
        self.assertFalse(by_id[12]["local"])
        self.assertEqual(by_id[10]["workflow"], "CI")
        self.assertEqual(by_id[10]["branch"], "main")
        self.assertEqual(d.active_runs["o/r"], 2)

    def test_no_active_runs(self):
        gh = FakeGH({"/repos/o/r/actions/runs": {"workflow_runs": [{"id": 1, "status": "completed"}]}})
        d = bare_dispatcher()
        self.assertEqual(d.scan_repo(gh, "o/r"), [])
        self.assertEqual(d.active_runs["o/r"], 0)


class HandleRepo(unittest.TestCase):
    def _setup(self, n_queued, idle_runners=0):
        now = time.time()
        d = bare_dispatcher()
        queued = [D.job_record(job(i, created=iso(now - 100 + i)), {"id": 9, "name": "CI"}, "o/r", "o")
                  for i in range(n_queued)]
        d.scan_repo = mock.Mock(return_value=queued)
        runners = [{"id": 100 + i, "name": f"ldr-r-{i}", "busy": False} for i in range(idle_runners)]
        containers = [mock.Mock(labels={D.L_REPO: "o/r", D.L_RUNNER_ID: str(100 + i)})
                      for i in range(idle_runners)]
        d.dk.containers.list.return_value = containers
        gh = FakeGH({"/repos/o/r/actions/runners": {"runners": runners}})
        d.spawn = mock.Mock(return_value=True)
        return d, gh, queued

    def test_spawns_one_runner_per_queued_job_within_capacity(self):
        d, gh, queued = self._setup(n_queued=2)
        self.assertEqual(d.handle_repo(gh, "o/r", active=0), 2)
        self.assertEqual(d.spawn.call_count, 2)
        self.assertTrue(all(j["phase"] == "runner starting" for j in queued))

    def test_respects_max_runners_and_marks_waiting(self):
        d, gh, queued = self._setup(n_queued=3)
        spawned = d.handle_repo(gh, "o/r", active=D.MAX_RUNNERS - 1)
        self.assertEqual(spawned, 1)
        self.assertEqual([j["phase"] for j in queued],
                         ["runner starting", "waiting for free slot", "waiting for free slot"])

    def test_idle_runners_count_before_spawning(self):
        d, gh, _ = self._setup(n_queued=2, idle_runners=2)
        self.assertEqual(d.handle_repo(gh, "o/r", active=2), 0)
        d.spawn.assert_not_called()

    def test_orphan_registrations_deleted(self):
        d, gh, _ = self._setup(n_queued=1)
        gh.routes["/repos/o/r/actions/runners"] = {"runners": [{"id": 555, "name": "ldr-r-x", "busy": False},
                                                              {"id": 556, "name": "someone-else", "busy": False}]}
        d.handle_repo(gh, "o/r", active=0)
        self.assertEqual(gh.deleted, [("o/r", 555)])

    def test_nothing_queued_skips_runner_lookup(self):
        d, gh, _ = self._setup(n_queued=0)
        self.assertEqual(d.handle_repo(gh, "o/r", active=0), 0)
        self.assertNotIn("/repos/o/r/actions/runners", gh.calls)


class Spawn(unittest.TestCase):
    def test_refuses_non_private_repo_without_registering(self):
        d = bare_dispatcher(repos={"o": ["o/r"]})
        d.repo_state["o/r"] = {"jobs": []}
        gh = FakeGH()
        gh.repo_fresh = mock.Mock(return_value=(200, {"private": False, "visibility": "public"}))
        gh.post = mock.Mock()
        self.assertFalse(d.spawn(gh, "o/r"))
        gh.post.assert_not_called()
        d.dk.containers.run.assert_not_called()
        self.assertEqual(d.repos["o"], [])
        self.assertEqual(D.EVENTS[0]["repo"], "o/r")

    def test_refuses_on_lookup_error(self):
        d = bare_dispatcher(repos={"o": ["o/r"]})
        gh = FakeGH()
        gh.repo_fresh = mock.Mock(return_value=(500, None))
        gh.post = mock.Mock()
        self.assertFalse(d.spawn(gh, "o/r"))
        gh.post.assert_not_called()

    def test_private_repo_starts_container_without_token(self):
        d = bare_dispatcher(repos={"o": ["o/r"]})
        d.sock_gid = 0
        gh = FakeGH()
        gh.repo_fresh = mock.Mock(return_value=(200, {"private": True, "visibility": "private"}))
        gh.post = mock.Mock(return_value={"runner": {"id": 42}, "encoded_jit_config": "JIT"})
        self.assertTrue(d.spawn(gh, "o/r"))
        kwargs = d.dk.containers.run.call_args.kwargs
        self.assertEqual(kwargs["environment"], {"JIT_CONFIG": "JIT"})
        self.assertEqual(kwargs["labels"][D.L_RUNNER_ID], "42")
        self.assertEqual(kwargs["labels"][D.L_REPO], "o/r")

    def test_registration_removed_if_container_fails(self):
        d = bare_dispatcher()
        d.sock_gid = 0
        d.dk.containers.run.side_effect = RuntimeError("docker down")
        gh = FakeGH()
        gh.repo_fresh = mock.Mock(return_value=(200, {"private": True, "visibility": "private"}))
        gh.post = mock.Mock(return_value={"runner": {"id": 42}, "encoded_jit_config": "JIT"})
        with self.assertRaises(RuntimeError):
            d.spawn(gh, "o/r")
        self.assertEqual(gh.deleted, [("o/r", 42)])


# --------------------------------------------------------------------------- adaptive polling
class AdaptivePolling(unittest.TestCase):
    def test_idle_repo_is_cold(self):
        d = bare_dispatcher()
        self.assertFalse(d.is_hot("o/r", time.time()))

    def test_recent_push_is_hot(self):
        d = bare_dispatcher()
        now = time.time()
        d.pushed_at["o/r"] = now - 60
        self.assertTrue(d.is_hot("o/r", now))
        d.pushed_at["o/r"] = now - D.HOT_HOLD_SECONDS - 1
        self.assertFalse(d.is_hot("o/r", now))

    def test_activity_keeps_repo_hot_for_hold_period(self):
        d = bare_dispatcher()
        now = 10_000.0
        d.active_runs["o/r"] = 1
        self.assertTrue(d.is_hot("o/r", now))
        d.active_runs["o/r"] = 0
        self.assertTrue(d.is_hot("o/r", now + D.HOT_HOLD_SECONDS - 1))
        self.assertFalse(d.is_hot("o/r", now + D.HOT_HOLD_SECONDS + 1))

    def test_cycle_polls_only_due_repos_and_schedules_next(self):
        d = bare_dispatcher(repos={"o": ["o/hot", "o/idle", "o/later"]})
        d.ghs = {"o": FakeGH()}
        now = time.time()
        d.pushed_at["o/hot"] = now
        d.next_poll["o/later"] = now + 999
        d.handle_repo = mock.Mock(return_value=0)
        d.reap = mock.Mock()
        d.track_finished = mock.Mock()
        d.build_snapshot = mock.Mock()
        d.cycle()
        polled = [c.args[1] for c in d.handle_repo.call_args_list]
        self.assertEqual(polled, ["o/hot", "o/idle"])
        self.assertAlmostEqual(d.next_poll["o/hot"] - now, D.POLL_SECONDS, delta=3)
        self.assertAlmostEqual(d.next_poll["o/idle"] - now, D.IDLE_POLL_SECONDS, delta=3)

    def test_polling_summary(self):
        d = bare_dispatcher(repos={"o": ["o/a", "o/b"]})
        d.pushed_at["o/a"] = time.time()
        p = d.polling_summary()
        self.assertEqual((p["hot"], p["idle"]), (1, 1))
        self.assertEqual(p["hot_repos"], ["o/a"])


# --------------------------------------------------------------------------- finished-job history
class TrackFinished(unittest.TestCase):
    def test_job_that_disappears_is_recorded_with_conclusion(self):
        d = bare_dispatcher()
        gh = FakeGH({"/repos/o/r/actions/jobs/1": {"conclusion": "success", "completed_at": iso(time.time())}})
        d.ghs = {"o": gh}
        rec = D.job_record(job(1, status="in_progress"), {"id": 9, "name": "CI"}, "o/r", "o")
        d.repo_state = {"o/r": {"jobs": [rec]}}
        d.track_finished()
        self.assertEqual(len(d.recent), 0)
        d.repo_state = {"o/r": {"jobs": []}}
        d.track_finished()
        self.assertEqual(d.recent[0]["conclusion"], "success")

    def test_hosted_jobs_not_tracked(self):
        d = bare_dispatcher()
        rec = D.job_record(job(1, labels=["ubuntu-latest"]), {"id": 9}, "o/r", "o")
        d.repo_state = {"o/r": {"jobs": [rec]}}
        d.track_finished()
        self.assertEqual(d.prev_local, {})


# --------------------------------------------------------------------------- dashboard
def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Dashboard(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.port = free_port()
        cls.patch = mock.patch.object(D, "DASHBOARD_PORT", cls.port)
        cls.patch.start()
        fake = mock.Mock()
        fake.snapshot = {"generated_at": time.time(), "repos": [{"repo": "o/r", "jobs": []}]}
        wd = threading.Thread(target=time.sleep, args=(60,), daemon=True)
        wd.start()
        D.serve_dashboard(fake, wd)
        time.sleep(0.2)

    @classmethod
    def tearDownClass(cls):
        cls.patch.stop()

    def get(self, path, host=None):
        host = host or f"localhost:{self.port}"
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", headers={"Host": host})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read(), r.headers
        except urllib.error.HTTPError as e:
            return e.code, e.read(), e.headers

    def test_page_and_api(self):
        code, body, headers = self.get("/")
        self.assertEqual(code, 200)
        self.assertIn(b"Local runners", body)
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        code, body, _ = self.get("/api/status")
        self.assertEqual(code, 200)
        data = json.loads(body)
        self.assertTrue(data["watchdog_alive"])
        self.assertEqual(data["repos"][0]["repo"], "o/r")

    def test_foreign_host_rejected(self):
        self.assertEqual(self.get("/api/status", host="evil.example")[0], 403)
        self.assertEqual(self.get("/", host=f"attacker.test:{self.port}")[0], 403)

    def test_health_and_404(self):
        self.assertEqual(self.get("/healthz")[0], 200)
        self.assertEqual(self.get("/nope")[0], 404)


if __name__ == "__main__":
    unittest.main()
