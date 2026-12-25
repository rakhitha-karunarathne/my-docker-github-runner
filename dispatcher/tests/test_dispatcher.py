"""Unit tests for the dispatcher. No network, no Docker daemon: GitHub and Docker are faked.

Run (from repo root):
    docker run --rm -v "$PWD/dispatcher:/app" -w /app gh-runner-dispatcher:latest python -m unittest discover -s tests -t . -v
or locally with requests + docker installed:
    cd dispatcher && python -m unittest discover -s tests -t . -v
"""
import base64
import os
import http.client
import io
import json
import socket
import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path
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


NO_AGENTS_FILE = Path(tempfile.gettempdir()) / "ldr-tests-no-such-dir" / "agents.json"


def bare_dispatcher(repos=None):
    """A Dispatcher without __init__ (which talks to Docker and GitHub)."""
    d = object.__new__(D.Dispatcher)
    d.ghs = {}
    d.repos = repos or {}
    d.last_refresh = time.time()
    d.repo_state, d.pushed_at, d.next_poll, d.hot_until, d.active_runs = {}, {}, {}, {}, {}
    d.prev_local, d.recent = {}, deque(maxlen=30)
    d.pending_deletes = deque()
    d.agents = D.Agents(NO_AGENTS_FILE)
    d.queued_since = {}
    d.snapshot = {"generated_at": 0}
    return d


def with_host(d, containers=(), max_runners=4, hid="box", **info):
    """Give dispatcher `d` one online host with these runners (as its agent reports them)."""
    d.agents.config = lambda: {hid: {"key_sha256": "0" * 64, "max_runners": max_runners, "drain": False,
                                     "runner_memory": None, "runner_cpus": None}}
    d.agents.sync(hid, dict({"image": True, "containers": list(containers)}, **info))
    return d


def reported(name="ldr-r-1", repo="o/r", rid="42", age=0.0):
    return {"name": name, "status": "running", "owner": "o", "repo": repo, "runner_id": rid,
            "created": time.time() - age, "cache_slot": "0"}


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
    def _setup(self, n_queued, idle_runners=0, slots=4):
        now = time.time()
        d = with_host(bare_dispatcher(), max_runners=slots, containers=[
            reported(f"ldr-r-{i}", rid=str(100 + i)) for i in range(idle_runners)])
        queued = [D.job_record(job(i, created=iso(now - 100 + i)), {"id": 9, "name": "CI"}, "o/r", "o")
                  for i in range(n_queued)]
        d.scan_repo = mock.Mock(return_value=queued)
        runners = [{"id": 100 + i, "name": f"ldr-r-{i}", "busy": False} for i in range(idle_runners)]
        gh = FakeGH({"/repos/o/r/actions/runners": {"runners": runners}})
        d.spawn = mock.Mock(side_effect=lambda gh, full, host, jtype, image: self._start(d, host))
        return d, gh, queued

    n = 0

    def _start(self, d, host):
        HandleRepo.n += 1
        d.agents.queue_start(host, {"op": "start", "name": f"ldr-new-{HandleRepo.n}", "owner": "o",
                                    "repo": "o/r", "runner_id": f"9{HandleRepo.n}"})
        return True

    def test_spawns_one_runner_per_queued_job_within_capacity(self):
        d, gh, queued = self._setup(n_queued=2)
        self.assertEqual(d.handle_repo(gh, "o/r"), 2)
        self.assertEqual(d.spawn.call_count, 2)
        self.assertTrue(all(j["phase"] == "runner starting" for j in queued))

    def test_respects_max_runners_and_marks_waiting(self):
        d, gh, queued = self._setup(n_queued=3, slots=1)
        spawned = d.handle_repo(gh, "o/r")
        self.assertEqual(spawned, 1)
        self.assertEqual([j["phase"] for j in queued],
                         ["runner starting", "waiting for free slot", "waiting for free slot"])

    def test_idle_runners_count_before_spawning(self):
        d, gh, _ = self._setup(n_queued=2, idle_runners=2)
        self.assertEqual(d.handle_repo(gh, "o/r"), 0)
        d.spawn.assert_not_called()

    def test_orphan_registrations_deleted(self):
        d, gh, _ = self._setup(n_queued=1)
        gh.routes["/repos/o/r/actions/runners"] = {"runners": [{"id": 555, "name": "ldr-r-x", "busy": False},
                                                              {"id": 556, "name": "someone-else", "busy": False}]}
        d.handle_repo(gh, "o/r")
        self.assertEqual(gh.deleted, [("o/r", 555)])

    def test_nothing_queued_skips_runner_lookup(self):
        d, gh, _ = self._setup(n_queued=0)
        self.assertEqual(d.handle_repo(gh, "o/r"), 0)
        self.assertNotIn("/repos/o/r/actions/runners", gh.calls)


    def test_waits_for_hosts_to_report_after_a_restart(self):
        d, gh, queued = self._setup(n_queued=1)
        gh.routes["/repos/o/r/actions/runners"] = {"runners": [{"id": 5, "name": "ldr-r-x", "busy": False}]}
        d.agents.hosts.clear()                                     # started, no agent has synced yet
        self.assertEqual(d.handle_repo(gh, "o/r"), 0)
        self.assertEqual((gh.deleted, queued[0]["phase"]), ([], "waiting for hosts"))
        d.agents.started_at -= D.AGENT_OFFLINE_SECONDS             # still silent: it is offline
        d.handle_repo(gh, "o/r")
        self.assertEqual((gh.deleted, queued[0]["phase"]), ([("o/r", 5)], "waiting for free slot"))


class ClaimDelay(unittest.TestCase):
    """Several dispatchers on one repo: this one leaves jobs to the others for a while."""

    def run_with(self, labels, waited, runners=(), delay=120, now_labels=("x64",), slots=4):
        d, gh, _ = HandleRepo._setup(HandleRepo(), n_queued=0, slots=slots)
        jobs = [D.job_record(job(i, labels=l), {"id": 9}, "o/r", "o") for i, l in enumerate(labels)]
        d.scan_repo = mock.Mock(return_value=jobs)
        gh.routes["/repos/o/r/actions/runners"] = {"runners": list(runners)}
        d.queued_since = {"o/r": {i: time.time() - waited for i in range(len(jobs))}} if waited else {}
        with mock.patch.object(D, "CLAIM_DELAY_SECONDS", delay), \
             mock.patch.object(D, "CLAIM_NOW_LABELS", set(now_labels)):
            return d.handle_repo(gh, "o/r"), [j["phase"] for j in jobs], d

    ANY, X64 = ("self-hosted", "local-docker"), ("self-hosted", "local-docker", "X64")

    def other(self, labels=("self-hosted", "Linux", "arm64", "local-docker"), **kw):
        return dict({"id": 7, "name": "opi-r-1", "busy": False, "status": "online",
                     "labels": [{"name": l} for l in labels]}, **kw)

    def test_off_by_default(self):
        self.assertEqual((D.CLAIM_DELAY_SECONDS, D.CLAIM_NOW_LABELS), (0, set()))
        n, phases, _ = self.run_with([self.ANY], 0, [self.other()], delay=0)
        self.assertEqual((n, phases), (1, ["runner starting"]))

    def test_waits_then_takes_the_job(self):
        n, phases, d = self.run_with([self.ANY], 0)
        self.assertEqual((n, phases), (0, ["waiting for another dispatcher"]))
        self.assertEqual(list(d.queued_since["o/r"]), [0])
        self.assertEqual(self.run_with([self.ANY], 60)[0], 0)
        n, phases, _ = self.run_with([self.ANY], 121)
        self.assertEqual((n, phases), (1, ["runner starting"]))

    def test_jobs_only_we_can_take_do_not_wait(self):
        n, phases, _ = self.run_with([self.ANY, self.X64], 0)
        self.assertEqual((n, phases), (1, ["waiting for another dispatcher", "runner starting"]))

    def test_left_to_an_idle_runner_of_the_other_dispatcher(self):
        n, phases, _ = self.run_with([self.ANY], 121, [self.other()])
        self.assertEqual((n, phases), (0, ["waiting for another dispatcher"]))
        self.assertEqual(self.run_with([self.ANY, self.ANY], 121, [self.other()])[0], 1)   # covers one job
        for useless in (self.other(busy=True), self.other(status="offline"), self.other(labels=("self-hosted",))):
            self.assertEqual(self.run_with([self.ANY], 121, [useless])[0], 1, useless)

    def test_finished_and_taken_jobs_are_forgotten(self):
        _, _, d = self.run_with([self.ANY], 60)
        d.scan_repo = mock.Mock(return_value=[])
        d.handle_repo(FakeGH(), "o/r")
        self.assertEqual(d.queued_since, {})


class ConfigProblems(unittest.TestCase):
    def test_defaults_are_fine(self):
        self.assertEqual(D.config_problems(), [])

    def test_each_problem_names_its_setting(self):
        for name, value in [("REQUIRED_LABEL", "nope"), ("CLAIM_DELAY_SECONDS", -1),
                            ("MAX_RUNNERS", 99), ("DISK_WARN_PERCENT", 0), ("HOST_NAME", "My Host")]:
            with mock.patch.object(D, name, value):
                problems = D.config_problems()
            self.assertEqual(len(problems), 1, name)
            self.assertIn(name, problems[0])


class Spawn(unittest.TestCase):
    def test_refuses_non_private_repo_without_registering(self):
        d = bare_dispatcher(repos={"o": ["o/r"]})
        d.repo_state["o/r"] = {"jobs": []}
        gh = FakeGH()
        gh.repo_fresh = mock.Mock(return_value=(200, {"private": False, "visibility": "public"}))
        gh.post = mock.Mock()
        self.assertFalse(d.spawn(gh, "o/r", "box"))
        gh.post.assert_not_called()
        self.assertEqual(d.repos["o"], [])
        self.assertEqual(D.EVENTS[0]["repo"], "o/r")

    def test_refuses_on_lookup_error(self):
        d = bare_dispatcher(repos={"o": ["o/r"]})
        gh = FakeGH()
        gh.repo_fresh = mock.Mock(return_value=(500, None))
        gh.post = mock.Mock()
        self.assertFalse(d.spawn(gh, "o/r", "box"))
        gh.post.assert_not_called()


class StartRunner(unittest.TestCase):
    """What an agent does to start one runner on its Docker host."""

    @staticmethod
    def start(dk, limits=None):
        return D.start_runner(dk, 0, "o", "o/r", "ldr-r-1", 42, "JIT", limits or {})

    @staticmethod
    def docker(containers=()):
        dk = mock.Mock()
        dk.containers.list.return_value = list(containers)
        return dk

    def test_container_gets_the_jit_config_and_labels(self):
        dk = self.docker()
        self.start(dk, {"mem_limit": "4g"})
        kwargs = dk.containers.create.call_args.kwargs
        self.assertEqual(kwargs["environment"], {"JIT_CONFIG": "JIT"})
        self.assertEqual((kwargs["labels"][D.L_RUNNER_ID], kwargs["labels"][D.L_REPO]), ("42", "o/r"))
        self.assertEqual(kwargs["mem_limit"], "4g")

    def test_host_docker_internal_on_docker_engine_only(self):
        dk = self.docker()
        dk.info.return_value = {"OperatingSystem": "Ubuntu 24.04.5 LTS"}
        self.start(dk)
        self.assertEqual(dk.containers.create.call_args.kwargs["extra_hosts"],
                         {"host.docker.internal": "host-gateway"})
        dk.info.return_value = {"OperatingSystem": "Docker Desktop"}   # has the name built in
        self.start(dk)
        self.assertEqual(dk.containers.create.call_args.kwargs["extra_hosts"], {})
        dk.info.side_effect = RuntimeError("no info")
        self.start(dk)
        self.assertEqual(dk.containers.create.call_args.kwargs["extra_hosts"],
                         {"host.docker.internal": "host-gateway"})

    def _spawn_with(self, containers):
        dk = self.docker(containers)
        self.start(dk)
        return dk.containers.create.call_args.kwargs

    def test_mounts_cache_volumes_of_lowest_free_slot_of_the_repo(self):
        held = [mock.Mock(labels={D.L_REPO: "o/r", D.L_CACHE_SLOT: "0"}),
                mock.Mock(labels={D.L_REPO: "o/r", D.L_CACHE_SLOT: "2"}),
                mock.Mock(labels={D.L_REPO: "o/other", D.L_CACHE_SLOT: "1"}),
                mock.Mock(labels={D.L_REPO: "o/r"})]
        kwargs = self._spawn_with(held)
        self.assertEqual(kwargs["labels"][D.L_CACHE_SLOT], "1")
        self.assertEqual(kwargs["volumes"][f"{D.CACHE_VOLUME_PREFIX}-o_r-gradle-1"],
                         {"bind": "/home/runner/.gradle", "mode": "rw"})
        self.assertEqual(kwargs["volumes"][f"{D.CACHE_VOLUME_PREFIX}-o_r-tools-1"],
                         {"bind": "/home/runner/_work/_tool", "mode": "rw"})
        self.assertEqual(len(kwargs["volumes"]), 1 + len(D.CACHE_MOUNTS))
        self.assertIn(D.DOCKER_SOCK, kwargs["volumes"])

    def test_other_repos_slots_do_not_count(self):
        kwargs = self._spawn_with([mock.Mock(labels={D.L_REPO: "o/other", D.L_CACHE_SLOT: "0"})])
        self.assertEqual(kwargs["labels"][D.L_CACHE_SLOT], "0")

    def test_cache_volume_names_are_per_repo_and_valid(self):
        self.assertEqual(D.cache_volume("My-Org/Repo.Name_x", "npm", 3),
                         f"{D.CACHE_VOLUME_PREFIX}-my-org_repo.name_x-npm-3".lower())
        self.assertNotEqual(D.cache_volume("a/b_c", "m2", 0), D.cache_volume("a-b/c", "m2", 0))

    def test_cache_volumes_can_be_turned_off(self):
        with mock.patch.object(D, "CACHE_VOLUMES", False):
            kwargs = self._spawn_with([])
        self.assertEqual(list(kwargs["volumes"]), [D.DOCKER_SOCK])
        self.assertNotIn(D.L_CACHE_SLOT, kwargs["labels"])

    def _proxy(self, status="running", ip="172.17.0.9", gateway=True):
        class Container(mock.Mock):
            @property
            def image(self):  # the proxy's image was rebuilt, so the one it runs is gone
                raise RuntimeError("No such image")
        c = Container(status=status)
        c.attrs = {"NetworkSettings": {"Networks": {"bridge": {"IPAddress": ip}}},
                   "Image": "sha256:gone", "Config": {"Image": "gh-runner-proxy:latest"}}
        c.exec_run.return_value = mock.Mock(exit_code=0 if gateway else 1)
        return c

    def _spawn_with_proxy(self, proxy):
        dk = self.docker()
        dk.containers.get.return_value = proxy
        runner = mock.Mock(id="runner-id")
        runner.name = "runner"
        dk.containers.create.return_value = runner
        self.start(dk)
        return dk

    def test_runner_uses_running_caching_proxy_as_gateway(self):
        dk = self._spawn_with_proxy(self._proxy())
        dk.containers.get.assert_called_with(D.CACHE_PROXY_CONTAINER)
        first, helper = dk.containers.create.call_args, dk.containers.run.call_args
        self.assertEqual(first.kwargs["environment"],
                         {"JIT_CONFIG": "JIT", "LDR_PROXY": "http://172.17.0.9:3128",
                          "LDR_GATEWAY": "172.17.0.9"})
        self.assertEqual(first.kwargs["volumes"][D.CACHE_PROXY_CERT_VOLUME],
                         {"bind": "/etc/ldr-proxy", "mode": "ro"})
        # route set by a helper in the runner's network; the runner gets no NET_ADMIN
        self.assertNotIn("cap_add", first.kwargs)
        self.assertEqual(helper.args, ("gh-runner-proxy:latest",))  # also works after a rebuild
        self.assertEqual(helper.kwargs["entrypoint"],
                         ["ip", "route", "replace", "default", "via", "172.17.0.9"])
        self.assertEqual(helper.kwargs["network_mode"], "container:runner-id")
        self.assertEqual(helper.kwargs["cap_add"], ["NET_ADMIN"])
        self.assertTrue(helper.kwargs["remove"])

    def test_no_gateway_when_proxy_has_not_set_it_up(self):
        dk = self._spawn_with_proxy(self._proxy(gateway=False))
        dk.containers.run.assert_not_called()
        env = dk.containers.create.call_args.kwargs["environment"]
        self.assertEqual(env["LDR_PROXY"], "http://172.17.0.9:3128")
        self.assertNotIn("LDR_GATEWAY", env)

    def test_gateway_can_be_turned_off(self):
        with mock.patch.object(D, "CACHE_PROXY_GATEWAY", False):
            dk = self._spawn_with_proxy(self._proxy())
        dk.containers.run.assert_not_called()
        self.assertNotIn("LDR_GATEWAY", dk.containers.create.call_args.kwargs["environment"])

    def test_runner_kept_when_routing_fails(self):
        dk = self.docker()
        dk.containers.get.return_value = self._proxy()
        runner = mock.Mock(id="r")
        dk.containers.create.return_value = runner
        dk.containers.run.side_effect = RuntimeError("no NET_ADMIN")
        self.assertIs(self.start(dk), runner)

    def test_runner_starts_without_proxy_that_is_missing_or_stopped(self):
        for get in (mock.Mock(side_effect=RuntimeError("no such container")),
                    mock.Mock(return_value=self._proxy(status="exited")),
                    mock.Mock(return_value=self._proxy(ip=""))):
            dk = self.docker()
            dk.containers.get = get
            self.assertIsNone(D.cache_proxy(dk))

    def test_caching_proxy_can_be_turned_off(self):
        with mock.patch.object(D, "CACHE_PROXY", False), \
             mock.patch.object(D, "cache_proxy", side_effect=AssertionError("looked up")):
            kwargs = self._spawn_with([])
        self.assertNotIn("LDR_PROXY", kwargs["environment"])
        self.assertNotIn(D.CACHE_PROXY_CERT_VOLUME, kwargs["volumes"])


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


# --------------------------------------------------------------------------- force kill
class ForceKill(unittest.TestCase):
    def test_kills_through_the_agent_and_queues_deregistration(self):
        d = with_host(bare_dispatcher(), [reported("ldr-r-abcd", rid="1"), reported("ldr-r-abc")])
        pending = deque()
        self.assertEqual(d.agents.force_kill("ldr-r-abc", pending, "alice")[0], 200)
        self.assertEqual(d.agents.hosts["box"].commands, [{"op": "kill", "name": "ldr-r-abc"}])
        self.assertEqual(list(pending), [("o", "o/r", "42")])
        self.assertIn("force-killed by alice", D.EVENTS[0]["message"])

    def test_exact_name_only(self):
        d = with_host(bare_dispatcher(), [reported("ldr-r-abcd")])
        self.assertEqual(d.agents.force_kill("ldr-r-abc", deque())[0], 404)

    def test_invalid_names_rejected(self):
        d = with_host(bare_dispatcher())
        for bad in ["", "../x", "a b", "x;rm", "-x", "a" * 200]:
            self.assertEqual(d.agents.force_kill(bad, deque())[0], 400, bad)

    def test_reap_processes_pending_deregistrations(self):
        d = bare_dispatcher()
        gh = FakeGH()
        d.ghs = {"o": gh}
        d.pending_deletes.append(("o", "o/r", "42"))
        d.reap()
        self.assertEqual(gh.deleted, [("o/r", "42")])
        self.assertFalse(d.pending_deletes)


# --------------------------------------------------------------------------- dashboard
def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


PASSWORD = "correct horse battery"
RFC_SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"   # RFC 6238 test key "12345678901234567890"


def now_step() -> int:
    return int(time.time() // D.TOTP_STEP)


class TempUsers(unittest.TestCase):
    """Each test gets its own users file and signing-key file."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "users.txt"
        self.patches = [mock.patch.object(D, "DASHBOARD_USERS_FILE", self.path),
                        mock.patch.object(D, "DASHBOARD_JWT_KEY_FILE", Path(self.tmp.name) / "jwt.key")]
        for p in self.patches:
            p.start()
        self.guard = D.LoginGuard()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def users(self, **spec):
        """users(alice="owner", bob="user") -> write those users, all with PASSWORD."""
        h = D.hash_password(PASSWORD)
        D.write_users(self.path, {n: D.new_user(h, role) for n, role in spec.items()})
        return D.load_users(self.path)


class PasswordHash(unittest.TestCase):
    def test_roundtrip_and_wrong_password(self):
        h = D.hash_password(PASSWORD)
        self.assertTrue(h.startswith("scrypt$16384$8$1$"))
        self.assertTrue(D.verify_password(PASSWORD, h))
        self.assertFalse(D.verify_password(PASSWORD + "x", h))
        self.assertNotEqual(h, D.hash_password(PASSWORD))  # random salt

    def test_malformed_hashes_fail_closed(self):
        for bad in ["", "plain", "scrypt$1$2$3", "md5$16384$8$1$AAAA$AAAA",
                    "scrypt$16384$8$1$!!!$AAAA", "scrypt$x$8$1$AAAA$AAAA",
                    "scrypt$1048576$64$16$AAAA$AAAA"]:  # last: cost above the memory cap
            self.assertFalse(D.verify_password(PASSWORD, bad), bad)


class Totp(unittest.TestCase):
    def test_rfc_vectors(self):
        for t, code in [(59, "287082"), (1111111109, "081804"), (1234567890, "005924"), (2000000000, "279037")]:
            self.assertEqual(D.totp_code(RFC_SECRET, t // 30), code, t)

    def test_match_allows_one_step_of_drift_only(self):
        self.assertEqual(D.totp_match(RFC_SECRET, "287082", now=59), 1)
        self.assertEqual(D.totp_match(RFC_SECRET, "287 082", now=59 + 30), 1)
        self.assertIsNone(D.totp_match(RFC_SECRET, "287082", now=59 + 90))
        for bad in ["", "28708", "abcdef", "2870821"]:
            self.assertIsNone(D.totp_match(RFC_SECRET, bad, now=59), bad)

    def test_new_secret_and_uri(self):
        sec = D.totp_new_secret()
        self.assertTrue(D.totp_valid_secret(sec))
        self.assertFalse(D.totp_valid_secret("not base32!"))
        self.assertIn(f"secret={sec}", D.totp_uri("alice", sec))


class UsersFile(TempUsers):
    def test_missing_file_means_no_users(self):
        self.assertEqual(D.load_users(self.path), {})

    def test_roundtrip_with_all_fields(self):
        users = {"alice": dict(D.new_user(D.hash_password(PASSWORD), "owner"), totp=RFC_SECRET),
                 "bob": D.new_user(D.hash_password(PASSWORD), "user", must_change=True)}
        D.write_users(self.path, users)
        self.assertEqual(D.load_users(self.path), users)
        self.assertIn(":role=owner", self.path.read_text())
        self.assertIn(":change=1", self.path.read_text())

    def test_skips_comments_bad_lines_and_tolerates_bom_crlf(self):
        h = D.hash_password(PASSWORD)
        self.path.write_bytes(("﻿# comment\r\n\r\nalice:" + h + "\r\nbad line\r\nbob:plaintext\r\n"
                               "eve:" + h + ":totp=!!!\r\nmallory:" + h + ":role=admin\r\n").encode("utf-8"))
        self.assertEqual(list(D.load_users(self.path)), ["alice"])
        self.assertEqual(D.load_users(self.path)["alice"]["role"], "user")

    def run_cli(self, cmd, *args, passwords=(), inputs=()):
        with mock.patch.object(D.getpass, "getpass", side_effect=list(passwords)), \
             mock.patch("builtins.input", side_effect=list(inputs)), \
             mock.patch("sys.stdout", new_callable=io.StringIO), mock.patch("sys.stderr", new_callable=io.StringIO):
            return D.users_cli(cmd, list(args))

    def test_cli_first_user_is_owner(self):
        self.assertEqual(self.run_cli("add-user", "alice", passwords=[PASSWORD, PASSWORD]), 0)
        self.assertEqual(self.run_cli("add-user", "bob", passwords=[PASSWORD, PASSWORD]), 0)
        users = D.load_users(self.path)
        self.assertEqual((users["alice"]["role"], users["bob"]["role"]), ("owner", "user"))
        self.assertTrue(users["alice"]["must_change"] and users["bob"]["must_change"])
        self.assertEqual(self.run_cli("set-role", "bob", "owner"), 0)
        self.assertEqual(D.load_users(self.path)["bob"]["role"], "owner")
        self.assertEqual(self.run_cli("set-role", "bob", "admin"), 2)

    def test_cli_add_change_totp_remove(self):
        self.assertEqual(self.run_cli("add-user", "alice", passwords=[PASSWORD, PASSWORD]), 0)
        # short or mismatched passwords are refused and change nothing
        self.assertEqual(self.run_cli("add-user", "bob", passwords=["short", "short"]), 2)
        self.assertEqual(self.run_cli("add-user", "bob", passwords=[PASSWORD, PASSWORD + "x"]), 2)
        self.assertNotIn("bob", D.load_users(self.path))
        # enable TOTP: the confirmation code must come from the new secret
        with mock.patch.object(D, "totp_new_secret", return_value=RFC_SECRET):
            code = D.totp_code(RFC_SECRET, now_step())
            self.assertEqual(self.run_cli("enable-totp", "alice", inputs=["000000", code]), 0)
        self.assertEqual(D.load_users(self.path)["alice"]["totp"], RFC_SECRET)
        # setting a new password keeps TOTP and role; the user must change it at sign-in
        self.assertEqual(self.run_cli("add-user", "alice", passwords=["another long pass"] * 2), 0)
        u = D.load_users(self.path)["alice"]
        self.assertTrue(D.verify_password("another long pass", u["hash"]))
        self.assertEqual((u["totp"], u["role"], u["must_change"]), (RFC_SECRET, "owner", True))
        self.assertEqual(self.run_cli("disable-totp", "alice"), 0)
        self.assertIsNone(D.load_users(self.path)["alice"]["totp"])
        self.assertEqual(self.run_cli("remove-user", "alice"), 0)
        self.assertEqual(D.load_users(self.path), {})
        self.assertEqual(self.run_cli("remove-user", "alice"), 1)
        self.assertEqual(self.run_cli("add-user", "bad name", passwords=[PASSWORD, PASSWORD]), 2)

    def test_cli_keeps_the_default_owner(self):
        self.assertEqual(self.run_cli("add-user", "admin", passwords=[PASSWORD, PASSWORD]), 0)
        self.assertEqual(self.run_cli("remove-user", "admin"), 1)
        self.assertEqual(self.run_cli("set-role", "admin", "user"), 1)
        self.assertEqual(D.load_users(self.path)["admin"]["role"], "owner")
        # a forgotten password is reset with add-user, as for anyone
        self.assertEqual(self.run_cli("add-user", "admin", passwords=["another long pass"] * 2), 0)
        self.assertTrue(D.verify_password("another long pass", D.load_users(self.path)["admin"]["hash"]))

    def test_cli_enable_totp_gives_up_after_wrong_codes(self):
        self.run_cli("add-user", "alice", passwords=[PASSWORD, PASSWORD])
        self.assertEqual(self.run_cli("enable-totp", "alice", inputs=["000000"] * 3), 1)
        self.assertIsNone(D.load_users(self.path)["alice"]["totp"])


class DefaultOwner(TempUsers):
    def test_seeded_once_when_there_are_no_users(self):
        self.assertTrue(D.seed_default_owner())
        u = D.load_users(self.path)["admin"]
        self.assertTrue(D.verify_password("admin", u["hash"]))
        self.assertEqual((u["role"], u["must_change"]), ("owner", True))
        self.assertFalse(D.seed_default_owner())   # nothing to do while it exists
        self.assertEqual(list(D.load_users(self.path)), ["admin"])

    def test_added_next_to_existing_users_with_a_random_password(self):
        # Not the well-known default: whoever reached the dashboard first could take it.
        self.users(alice="owner", bob="user")
        self.assertTrue(D.seed_default_owner())
        users = D.load_users(self.path)
        self.assertEqual(sorted(users), ["admin", "alice", "bob"])
        self.assertEqual((users["admin"]["role"], users["admin"]["must_change"]), ("owner", True))
        self.assertFalse(D.verify_password("admin", users["admin"]["hash"]))
        pw_file = self.path.with_name("admin-password.txt")
        self.assertTrue(D.verify_password(pw_file.read_text(encoding="utf-8").strip(), users["admin"]["hash"]))
        if os.name == "posix":
            self.assertEqual(pw_file.stat().st_mode & 0o777, 0o600)
        self.assertTrue(D.verify_password(PASSWORD, users["alice"]["hash"]))   # others untouched

    def test_existing_one_is_left_alone_even_if_not_an_owner(self):
        # Making whoever uses that name an owner is for an owner to decide.
        self.users(admin="user")
        self.assertFalse(D.seed_default_owner())
        u = D.load_users(self.path)["admin"]
        self.assertEqual((u["role"], u["must_change"]), ("user", False))
        self.assertTrue(D.verify_password(PASSWORD, u["hash"]))

    def test_cannot_be_removed_or_made_a_user(self):
        self.users(admin="owner", alice="owner")
        self.assertEqual(D.manage_user("alice", "remove", "admin")[0], 409)
        self.assertEqual(D.manage_user("alice", "role", "admin", "user")[0], 409)
        self.assertEqual(D.manage_user("alice", "role", "admin", "owner")[0], 200)
        self.assertEqual(D.manage_user("alice", "totp_off", "admin")[0], 200)
        self.assertEqual(D.manage_user("admin", "remove", "alice")[0], 200)   # others still can be
        self.assertEqual(D.load_users(self.path)["admin"]["role"], "owner")

    def test_name_and_password_configurable(self):
        with mock.patch.object(D, "DASHBOARD_DEFAULT_OWNER", "root"), \
             mock.patch.object(D, "DASHBOARD_DEFAULT_PASSWORD", "s3cret-seed"):
            self.assertTrue(D.seed_default_owner())
        self.assertTrue(D.verify_password("s3cret-seed", D.load_users(self.path)["root"]["hash"]))

    def test_unwritable_file_is_reported_not_fatal(self):
        with mock.patch.object(D, "write_users", side_effect=OSError("read-only file system")):
            self.assertFalse(D.seed_default_owner())


class Jwt(TempUsers):
    KEY = b"k" * 32

    def test_roundtrip(self):
        t = D.jwt_encode({"use": "login", "sub": "alice", "exp": time.time() + 60}, self.KEY)
        self.assertEqual(t.count("."), 2)
        self.assertEqual(D.jwt_decode(t, self.KEY, "login")["sub"], "alice")

    def test_rejects_tampering_wrong_key_expiry_and_use(self):
        t = D.jwt_encode({"use": "login", "sub": "alice", "exp": time.time() + 60}, self.KEY)
        head, body, sig = t.split(".")
        evil = D._b64url(json.dumps({"use": "login", "sub": "root", "exp": time.time() + 60}).encode())
        self.assertIsNone(D.jwt_decode(f"{head}.{evil}.{sig}", self.KEY, "login"))
        self.assertIsNone(D.jwt_decode(t, b"x" * 32, "login"))
        self.assertIsNone(D.jwt_decode(t, self.KEY, "totp-setup"))
        old = D.jwt_encode({"use": "login", "sub": "alice", "exp": time.time() - 1}, self.KEY)
        self.assertIsNone(D.jwt_decode(old, self.KEY, "login"))
        no_exp = D.jwt_encode({"use": "login", "sub": "alice"}, self.KEY)
        self.assertIsNone(D.jwt_decode(no_exp, self.KEY, "login"))
        for junk in [None, "", "a.b", "a.b.c.d", "!!.!!.!!", t + "x", "a.b.c"]:
            self.assertIsNone(D.jwt_decode(junk, self.KEY, "login"), junk)

    def test_rejects_other_algorithms(self):
        claims = D._b64url(json.dumps({"use": "login", "sub": "alice", "exp": time.time() + 60}).encode())
        none_head = D._b64url(json.dumps({"alg": "none", "typ": "JWT"}).encode())
        self.assertIsNone(D.jwt_decode(f"{none_head}.{claims}.", self.KEY, "login"))
        h512 = D._b64url(json.dumps({"alg": "HS512", "typ": "JWT"}).encode())
        sig = D._b64url(D.hmac.new(self.KEY, f"{h512}.{claims}".encode(), D.hashlib.sha512).digest())
        self.assertIsNone(D.jwt_decode(f"{h512}.{claims}.{sig}", self.KEY, "login"))

    def test_login_token_dies_with_password_change_or_removal(self):
        users = self.users(alice="owner")
        t = D.issue_login_token(self.KEY, "alice", users["alice"]["hash"], 3600)
        self.assertEqual(D.check_login_token(self.KEY, t, users)["sub"], "alice")
        users["alice"]["hash"] = D.hash_password("a different password")
        self.assertIsNone(D.check_login_token(self.KEY, t, users))
        self.assertIsNone(D.check_login_token(self.KEY, t, {}))

    def test_csrf_is_per_token(self):
        users = self.users(alice="owner")
        a = D.check_login_token(self.KEY, D.issue_login_token(self.KEY, "alice", users["alice"]["hash"], 60), users)
        b = D.check_login_token(self.KEY, D.issue_login_token(self.KEY, "alice", users["alice"]["hash"], 60), users)
        self.assertNotEqual(D.csrf_for(self.KEY, a), D.csrf_for(self.KEY, b))

    def test_key_file_created_once_and_reused(self):
        k1 = D.load_or_create_jwt_key()
        self.assertGreaterEqual(len(k1), 32)
        self.assertEqual(D.load_or_create_jwt_key(), k1)
        D.DASHBOARD_JWT_KEY_FILE.write_text(base64.b64encode(b"short").decode())
        k2 = D.load_or_create_jwt_key()
        self.assertNotEqual(k2, k1)
        self.assertEqual(len(k2), 32)


class Login(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        h = D.hash_password(PASSWORD)
        cls.users = {"alice": D.new_user(h), "tina": dict(D.new_user(h), totp=RFC_SECRET)}

    def setUp(self):
        self.g = D.LoginGuard()

    def test_ok_and_wrong(self):
        self.assertEqual(D.check_login(self.g, self.users, "alice", PASSWORD), "ok")
        self.assertEqual(D.check_login(self.g, self.users, "alice", "nope"), "bad")
        self.assertEqual(D.check_login(self.g, self.users, "nobody", PASSWORD), "bad")
        self.assertEqual(D.check_login(self.g, {}, "alice", PASSWORD), "nousers")

    def test_lockout_per_user_and_shared_for_unknown_names(self):
        for _ in range(D.LOGIN_MAX_FAILURES):
            D.check_login(self.g, self.users, "alice", "nope")
        self.assertEqual(D.check_login(self.g, self.users, "alice", PASSWORD), "locked")
        self.assertEqual(D.check_login(self.g, self.users, "tina", PASSWORD,
                                       D.totp_code(RFC_SECRET, now_step())), "ok")
        for i in range(D.LOGIN_MAX_FAILURES):
            D.check_login(self.g, self.users, f"guess{i}", "x")
        self.assertEqual(D.check_login(self.g, self.users, "someone", "x"), "locked")

    def test_lockout_expires(self):
        old = time.time() - D.LOGIN_WINDOW_SECONDS - 1
        for _ in range(D.LOGIN_MAX_FAILURES):
            self.g.record_failure("alice", old)
        self.assertEqual(D.check_login(self.g, self.users, "alice", PASSWORD), "ok")

    def test_totp_required_and_not_replayable(self):
        code = D.totp_code(RFC_SECRET, now_step())
        wrong = "000000" if code != "000000" else "111111"
        self.assertEqual(D.check_login(self.g, self.users, "tina", PASSWORD), "bad")
        self.assertEqual(D.check_login(self.g, self.users, "tina", PASSWORD, wrong), "bad")
        self.assertEqual(D.check_login(self.g, self.users, "tina", "nope", code), "bad")
        self.assertEqual(D.check_login(self.g, self.users, "tina", PASSWORD, code), "ok")
        self.assertEqual(D.check_login(self.g, self.users, "tina", PASSWORD, code), "bad")  # replay


class SelfService(TempUsers):
    NEW = "a brand new password"
    KEY = b"k" * 32

    def test_change_password_keeps_totp_role_and_clears_forced_change(self):
        D.write_users(self.path, {"alice": dict(D.new_user(D.hash_password(PASSWORD), "owner", True),
                                                totp=RFC_SECRET)})
        code, _, hashed = D.change_password(self.guard, "alice", PASSWORD, self.NEW)
        self.assertEqual(code, 200)
        u = D.load_users(self.path)["alice"]
        self.assertEqual(u["hash"], hashed)
        self.assertTrue(D.verify_password(self.NEW, u["hash"]))
        self.assertEqual((u["totp"], u["role"], u["must_change"]), (RFC_SECRET, "owner", False))

    def test_change_password_refusals_change_nothing(self):
        self.users(alice="owner")
        before = self.path.read_text()
        self.assertEqual(D.change_password(self.guard, "alice", "wrong", self.NEW)[0], 403)
        self.assertEqual(D.change_password(self.guard, "alice", PASSWORD, "short")[0], 400)
        self.assertEqual(D.change_password(self.guard, "alice", PASSWORD, PASSWORD)[0], 400)
        self.assertEqual(D.change_password(self.guard, "ghost", PASSWORD, self.NEW)[0], 403)
        self.assertEqual(self.path.read_text(), before)

    def test_wrong_current_passwords_lock_out(self):
        self.users(alice="owner")
        for _ in range(D.LOGIN_MAX_FAILURES):
            D.change_password(self.guard, "alice", "wrong", self.NEW)
        self.assertEqual(D.change_password(self.guard, "alice", PASSWORD, self.NEW)[0], 429)

    def test_read_only_file_reports_error(self):
        self.users(alice="owner")
        with mock.patch.object(D, "write_users", side_effect=OSError("read-only file system")):
            code, msg, hashed = D.change_password(self.guard, "alice", PASSWORD, self.NEW)
        self.assertEqual((code, hashed), (500, None))
        self.assertIn("README", msg)

    def test_totp_enable_and_disable(self):
        self.users(alice="owner", bob="user")
        start = D.totp_start(self.KEY, "alice")
        secret = start["secret"].replace(" ", "")
        self.assertIn(secret, start["uri"])
        code = D.totp_code(secret, now_step())
        # wrong password, wrong code, other user's or forged setup token: refused
        self.assertEqual(D.totp_enable(self.guard, self.KEY, "alice", "nope", code, start["setup"])[0], 403)
        self.assertEqual(D.totp_enable(self.guard, self.KEY, "alice", PASSWORD, "000000"
                                       if code != "000000" else "111111", start["setup"])[0], 400)
        self.assertEqual(D.totp_enable(self.guard, self.KEY, "bob", PASSWORD, code, start["setup"])[0], 400)
        self.assertEqual(D.totp_enable(self.guard, b"x" * 32, "alice", PASSWORD, code, start["setup"])[0], 400)
        self.assertIsNone(D.load_users(self.path)["alice"]["totp"])
        self.assertEqual(D.totp_enable(self.guard, self.KEY, "alice", PASSWORD, code, start["setup"])[0], 200)
        self.assertEqual(D.load_users(self.path)["alice"]["totp"], secret)
        # disabling needs the password and a fresh code (the one just used is spent)
        self.assertEqual(D.totp_disable(self.guard, "alice", PASSWORD, code)[0], 403)
        self.assertEqual(D.totp_disable(self.guard, "alice", PASSWORD, D.totp_code(secret, now_step() + 1))[0], 200)
        self.assertIsNone(D.load_users(self.path)["alice"]["totp"])
        self.assertEqual(D.totp_disable(self.guard, "alice", PASSWORD, "123456")[0], 400)

    def test_totp_setup_token_expires(self):
        self.users(alice="owner")
        with mock.patch.object(D, "TOTP_SETUP_SECONDS", -1):
            start = D.totp_start(self.KEY, "alice")
        code = D.totp_code(start["secret"].replace(" ", ""), now_step())
        self.assertEqual(D.totp_enable(self.guard, self.KEY, "alice", PASSWORD, code, start["setup"])[0], 400)


class ManageUsers(TempUsers):
    def test_only_owners(self):
        self.users(alice="owner", bob="user")
        self.assertEqual(D.manage_user("bob", "add", "carol")[0], 403)
        self.assertEqual(D.manage_user("ghost", "add", "carol")[0], 403)
        self.assertNotIn("carol", D.load_users(self.path))

    def test_add_gives_one_time_password_that_must_be_changed(self):
        self.users(alice="owner")
        code, out = D.manage_user("alice", "add", "carol", "owner")
        self.assertEqual(code, 200, out)
        u = D.load_users(self.path)["carol"]
        self.assertTrue(D.verify_password(out["temp_password"], u["hash"]))
        self.assertEqual((u["role"], u["must_change"], u["totp"]), ("owner", True, None))
        self.assertEqual(D.manage_user("alice", "add", "carol")[0], 409)

    def test_reset_role_totp_off_remove(self):
        self.users(alice="owner", bob="user")
        D.write_users(self.path, dict(D.load_users(self.path), bob=dict(D.load_users(self.path)["bob"], totp=RFC_SECRET)))
        code, out = D.manage_user("alice", "reset", "bob")
        self.assertEqual(code, 200)
        self.assertTrue(D.verify_password(out["temp_password"], D.load_users(self.path)["bob"]["hash"]))
        self.assertTrue(D.load_users(self.path)["bob"]["must_change"])
        self.assertEqual(D.manage_user("alice", "totp_off", "bob")[0], 200)
        self.assertIsNone(D.load_users(self.path)["bob"]["totp"])
        self.assertEqual(D.manage_user("alice", "role", "bob", "owner")[0], 200)
        self.assertEqual(D.load_users(self.path)["bob"]["role"], "owner")
        self.assertEqual(D.manage_user("bob", "remove", "alice")[0], 200)  # bob is an owner now
        self.assertEqual(list(D.load_users(self.path)), ["bob"])

    def test_guards(self):
        self.users(alice="owner", bob="user")
        self.assertEqual(D.manage_user("alice", "role", "alice", "user")[0], 409)   # last owner
        self.assertEqual(D.manage_user("alice", "remove", "alice")[0], 409)         # yourself
        self.assertEqual(D.manage_user("alice", "reset", "alice")[0], 409)          # use change password
        self.assertEqual(D.manage_user("alice", "remove", "ghost")[0], 404)
        self.assertEqual(D.manage_user("alice", "add", "bad name")[0], 400)
        self.assertEqual(D.manage_user("alice", "add", "carol", "admin")[0], 400)
        self.assertEqual(D.manage_user("alice", "explode", "bob")[0], 400)
        # with a second owner, an owner may step down
        D.manage_user("alice", "role", "bob", "owner")
        self.assertEqual(D.manage_user("alice", "role", "alice", "user")[0], 200)


class RuntimeSettings(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "settings.json"
        self.patches = [mock.patch.object(D, "DASHBOARD_SETTINGS_FILE", self.path),
                        mock.patch.object(D, "RUNNER_MEMORY", "4g"),
                        mock.patch.object(D, "RUNNER_CPUS", "")]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_external_access_switch(self):
        self.assertTrue(D.setting("external_access"))                # DASHBOARD_EXTERNAL default: on
        code, out = D.update_settings("alice", {"external_access": False})
        self.assertEqual(code, 200, out)
        self.assertIn("Only this machine", out["message"])
        self.assertFalse(D.setting("external_access"))
        self.assertEqual(D.update_settings("alice", {"external_access": "no"})[0], 400)
        with mock.patch.object(D, "DASHBOARD_EXTERNAL", False):
            self.assertEqual(D.update_settings("alice", {"external_access": None})[0], 200)
            self.assertFalse(D.setting("external_access"))
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(D.external_access_cli(["on"]), 0)
            self.assertIn("on", out.getvalue())
        self.assertTrue(D.setting("external_access"))
        with mock.patch("sys.stderr", new_callable=io.StringIO):
            self.assertEqual(D.external_access_cli(["maybe"]), 2)

    def test_environment_values_are_the_defaults(self):
        self.assertEqual((D.setting("runner_memory"), D.setting("runner_cpus")), ("4g", ""))
        self.assertEqual(D.runner_limits(), {"mem_limit": "4g"})
        view = D.runner_settings()["settings"]
        self.assertFalse(any(v["overridden"] for v in view.values()))

    def test_overrides_win_and_reset_goes_back_to_default(self):
        code, out = D.update_settings("alice", {"runner_memory": "512M", "runner_cpus": "1.50"})
        self.assertEqual(code, 200, out)
        self.assertEqual((D.setting("runner_memory"), D.setting("runner_cpus")), ("512m", "1.5"))
        self.assertEqual(D.runner_limits(), {"mem_limit": "512m", "nano_cpus": 1_500_000_000})
        self.assertTrue(out["settings"]["runner_memory"]["overridden"])
        self.assertEqual(D.update_settings("alice", {"runner_memory": None})[0], 200)
        self.assertEqual(D.setting("runner_memory"), "4g")
        self.assertEqual(D.setting("runner_cpus"), "1.5")      # other overrides stay

    def test_a_hosts_own_limits_come_first(self):
        D.update_settings("alice", {"runner_cpus": "2"})
        self.assertEqual(D.runner_limits({"runner_memory": None, "runner_cpus": None}),
                         {"mem_limit": "4g", "nano_cpus": 2_000_000_000})
        self.assertEqual(D.runner_limits({"runner_memory": "", "runner_cpus": "4"}), {"nano_cpus": 4_000_000_000})

    def test_empty_means_no_limit_even_if_the_default_has_one(self):
        self.assertEqual(D.update_settings("alice", {"runner_memory": ""})[0], 200)
        self.assertEqual(D.runner_limits(), {})
        self.assertTrue(D.runner_settings()["settings"]["runner_memory"]["overridden"])

    def test_invalid_values_save_nothing(self):
        for bad in [{"max_runners": 2}, {"runner_memory": "lots"}, {"runner_memory": "1m"},
                    {"runner_cpus": "0"}, {"runner_cpus": "two"}, {"nope": 1}, {},
                    {"runner_memory": "2g", "runner_cpus": "-1"}]:
            self.assertEqual(D.update_settings("alice", bad)[0], 400, bad)
        self.assertFalse(self.path.exists())

    def test_bad_file_falls_back_to_defaults(self):
        self.path.write_text("{not json")
        self.assertEqual(D.setting("runner_memory"), "4g")
        self.path.write_text(json.dumps({"runner_memory": "x"}))
        self.assertEqual(D.setting("runner_memory"), "4g")

    def test_unwritable_file_reports_error(self):
        with mock.patch.object(D, "save_settings", side_effect=OSError("read-only file system")):
            self.assertEqual(D.update_settings("alice", {"runner_cpus": "2"})[0], 500)

    def test_pause_stops_new_runners_and_survives_reset(self):
        self.assertFalse(D.paused())
        code, out = D.update_settings("alice", {"paused": True})
        self.assertEqual(code, 200, out)
        self.assertTrue(out["paused"])
        self.assertIn("paused new jobs", D.EVENTS[0]["message"])
        d, gh, queued = HandleRepo._setup(HandleRepo(), n_queued=2)
        self.assertEqual(d.handle_repo(gh, "o/r"), 0)
        d.spawn.assert_not_called()
        self.assertTrue(all(j["phase"] == "paused" for j in queued))
        # "Reset all to defaults" only resets the limits
        D.update_settings("alice", {"runner_memory": None, "runner_cpus": None})
        self.assertTrue(D.paused())
        self.assertEqual(D.update_settings("alice", {"paused": False})[0], 200)
        d, gh, _ = HandleRepo._setup(HandleRepo(), n_queued=2)
        self.assertEqual(d.handle_repo(gh, "o/r"), 2)

    def test_pause_must_be_a_boolean(self):
        for bad in ["true", 1, 0, "yes"]:
            self.assertEqual(D.update_settings("alice", {"paused": bad})[0], 400, bad)
        self.assertFalse(D.paused())

    def _reap_one(self, age, busy):
        d = bare_dispatcher()
        gh = FakeGH()
        gh._req = mock.Mock(return_value=mock.Mock(status_code=200, ok=True, json=lambda: {"busy": busy}))
        d.ghs = {"o": gh}
        with_host(d, [reported(age=age)])
        d.reap()
        return bool(d.agents.hosts["box"].commands), gh.deleted

    def test_paused_reap_removes_runners_that_have_not_taken_a_job(self):
        self.assertEqual(self._reap_one(age=120, busy=False), (False, []))   # not paused: 15 min timeout
        D.update_settings("alice", {"paused": True})
        self.assertEqual(self._reap_one(age=120, busy=False), (True, [("o/r", "42")]))
        self.assertEqual(self._reap_one(age=120, busy=True), (False, []))    # running jobs finish
        self.assertEqual(self._reap_one(age=10, busy=False), (False, []))    # just started: grace period


class DashboardAccess(unittest.TestCase):
    def test_hosts_localhost_and_ip_addresses_with_any_port(self):
        for host in ("localhost", "localhost:8081", "127.0.0.1:8090", "172.20.1.101:8090",
                     "172.20.1.101", "[::1]:8090", "[fd00::1]", "LOCALHOST:8080"):
            self.assertTrue(D.dashboard_host_ok(host, set()), host)

    def test_hosts_names_only_when_allowed(self):
        for host in ("evil.example", "evil.example:8090", "opi1:8090", "", "172.20.1.101.evil.example",
                     "localhost.evil.example", "[evil]", "a:b:c"):
            self.assertFalse(D.dashboard_host_ok(host, set()), host)
        self.assertTrue(D.dashboard_host_ok("opi1:8090", {"opi1:8090"}))
        self.assertTrue(D.dashboard_host_ok("opi1:9999", {"opi1"}))        # a name without port: any port
        self.assertFalse(D.dashboard_host_ok("opi1:9999", {"opi1:8090"}))

    def test_origins(self):
        self.assertTrue(D.dashboard_origin_ok("http://172.20.1.101:8090", set()))
        self.assertTrue(D.dashboard_origin_ok("https://opi1", {"opi1"}))
        for origin in ("https://evil.example", "null", "ftp://127.0.0.1", "http://127.0.0.1:8090/x"):
            self.assertFalse(D.dashboard_origin_ok(origin, set()), origin)

    def test_container_gateway(self):
        with tempfile.NamedTemporaryFile("w", suffix=".route", delete=False) as f:
            f.write("Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\n"
                    "eth0\t0002C90A\t00000000\t0001\t0\t0\t0\t00FFFFFF\n"
                    "eth0\t00000000\t0102C90A\t0003\t0\t0\t0\t00000000\n")
        try:
            self.assertEqual(D.container_gateway(f.name), "10.201.2.1")
        finally:
            Path(f.name).unlink()
        self.assertEqual(D.container_gateway("/nonexistent/route"), "")

    def test_local_clients(self):
        gw = "10.201.2.1"
        for addr in ("127.0.0.1", "::1", gw, "::ffff:10.201.2.1"):
            self.assertTrue(D.dashboard_client_local(addr, gw), addr)
        for addr in ("172.20.1.154", "10.201.2.5", "", "nonsense"):
            self.assertFalse(D.dashboard_client_local(addr, gw), addr)
        self.assertFalse(D.dashboard_client_local("10.201.2.1", ""))      # gateway unknown


class Dashboard(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.port = free_port()
        cls.tmp = tempfile.TemporaryDirectory()
        users_file = Path(cls.tmp.name) / "users.txt"
        h = D.hash_password(PASSWORD)
        D.write_users(users_file, {"admin": D.new_user(h, "owner"), "bob": D.new_user(h),
                                   "carol": D.new_user(h), "dave": D.new_user(h)})
        cls.patches = [mock.patch.object(D, "DASHBOARD_PORT", cls.port),
                       mock.patch.object(D, "DASHBOARD_USERS_FILE", users_file),
                       mock.patch.object(D, "DASHBOARD_JWT_KEY_FILE", Path(cls.tmp.name) / "jwt.key"),
                       mock.patch.object(D, "DASHBOARD_SETTINGS_FILE", Path(cls.tmp.name) / "settings.json"),
                       mock.patch.object(D, "AGENTS_FILE", Path(cls.tmp.name) / "agents.json")]
        for p in cls.patches:
            p.start()
        fake = mock.Mock()
        fake.pending_deletes = deque()
        fake.agents = D.Agents()          # reads the patched AGENTS_FILE
        cls.fake = fake
        fake.snapshot = {"generated_at": time.time(), "repos": [{"repo": "o/r", "jobs": []}]}
        wd = threading.Thread(target=time.sleep, args=(60,), daemon=True)
        wd.start()
        D.serve_dashboard(fake, wd)
        time.sleep(0.2)
        cls.cookie = cls.login_cookie("admin", PASSWORD)

    @classmethod
    def tearDownClass(cls):
        for p in cls.patches:
            p.stop()
        cls.tmp.cleanup()

    # -- raw HTTP (no redirect following, any Host header) --
    @classmethod
    def req(cls, method, path, body=b"", headers=None, host=None, cookie=None):
        h = {"Host": host or f"localhost:{cls.port}"}
        if cookie:
            h["Cookie"] = f"{D.TOKEN_COOKIE}={cookie}"
        h.update(headers or {})
        conn = http.client.HTTPConnection("127.0.0.1", cls.port, timeout=10)
        try:
            conn.request(method, path, body=body, headers=h)
            r = conn.getresponse()
            return r.status, r.read(), r.headers
        finally:
            conn.close()

    @classmethod
    def login(cls, user, password, origin=None, code=""):
        h = {"Content-Type": "application/x-www-form-urlencoded"}
        if origin:
            h["Origin"] = origin
        return cls.req("POST", "/login", urllib.parse.urlencode(
            {"username": user, "password": password, "code": code}).encode(), h)

    @staticmethod
    def cookie_of(headers):
        return headers["Set-Cookie"].split(";")[0].split("=", 1)[1]

    @classmethod
    def login_cookie(cls, user, password, code=""):
        status, _, headers = cls.login(user, password, code=code)
        assert status == 303 and headers["Location"] == "/", (status, headers)
        return cls.cookie_of(headers)

    def get(self, path, host=None, cookie="default"):
        return self.req("GET", path, host=host, cookie=self.cookie if cookie == "default" else cookie)

    def status(self, cookie="default"):
        return json.loads(self.get("/api/status", cookie=cookie)[1])

    def post(self, body, token=None, host=None, origin=None, ctype="application/json", cookie="default",
             path="/api/kill", full=False):
        headers = {"Content-Type": ctype}
        if token is not None:
            headers["X-CSRF-Token"] = token
        if origin:
            headers["Origin"] = origin
        code, raw, h = self.req("POST", path, json.dumps(body).encode(), headers, host=host,
                                cookie=self.cookie if cookie == "default" else cookie)
        return (code, json.loads(raw or b"{}"), h) if full else (code, json.loads(raw or b"{}"))

    def call(self, cookie, path, body):
        """POST as the user with this cookie, with their CSRF token."""
        return self.post(body, token=self.status(cookie)["csrf"], cookie=cookie, path=path, full=True)

    # -- signed out --
    def test_seeded_owner_must_change_default_password(self):
        with mock.patch.object(D, "DASHBOARD_USERS_FILE", Path(self.tmp.name) / "empty" / "users.txt"):
            self.assertTrue(D.seed_default_owner())
            c = self.login_cookie("admin", "admin")
            self.assertTrue(self.status(c)["must_change_password"])
            self.assertEqual(self.get("/api/users", cookie=c)[0], 403)
            code, _, headers = self.call(c, "/api/password", {"current": "admin", "new": "a real owner password"})
            self.assertEqual(code, 200)
            data = self.status(self.cookie_of(headers))
            self.assertEqual((data["role"], data["must_change_password"]), ("owner", False))

    def test_signed_out_is_sent_to_login(self):
        code, _, headers = self.get("/", cookie=None)
        self.assertEqual((code, headers["Location"]), (303, "/login"))
        self.assertEqual(self.get("/api/status", cookie=None)[0], 401)
        self.assertEqual(self.get("/api/status", cookie="forged.token.value")[0], 401)
        self.assertEqual(self.post({"container": "ldr-r-live"}, token="x", cookie=None)[0], 401)

    def test_tampered_token_rejected(self):
        head, body, sig = self.cookie.split(".")
        claims = json.loads(D._b64url_dec(body))
        claims["sub"] = "bob"
        forged = f"{head}.{D._b64url(json.dumps(claims).encode())}.{sig}"
        self.assertEqual(self.get("/api/status", cookie=forged)[0], 401)

    def test_login_page(self):
        code, body, headers = self.get("/login", cookie=None)
        self.assertEqual(code, 200)
        self.assertIn(b'name="password"', body)
        self.assertIn(b'class="msg hidden"', body)
        self.assertIn("form-action 'self'", headers["Content-Security-Policy"])
        self.assertIn(b"Wrong username", self.get("/login?e=bad", cookie=None)[1])
        body = self.get("/login?e=<script>", cookie=None)[1]
        self.assertNotIn(b"<script>", body.split(b"</style>")[1])
        self.assertEqual(self.get("/login")[0], 303)   # already signed in

    def test_login_wrong_password(self):
        code, _, headers = self.login("bob", "wrong password")
        self.assertEqual((code, headers["Location"]), (303, "/login?e=bad"))
        self.assertIsNone(headers["Set-Cookie"])

    def test_login_sets_strict_httponly_jwt_cookie(self):
        code, _, headers = self.login("admin", PASSWORD, origin=f"http://localhost:{self.port}")
        self.assertEqual(code, 303)
        c = headers["Set-Cookie"]
        for attr in ("HttpOnly", "SameSite=Strict", "Path=/", "Max-Age="):
            self.assertIn(attr, c)
        self.assertNotIn("Secure", c)
        self.assertEqual(self.cookie_of(headers).count("."), 2)

    def test_login_rejects_foreign_origin_and_host(self):
        self.assertEqual(self.login("admin", PASSWORD, origin="https://evil.example")[0], 403)
        self.assertEqual(self.req("POST", "/login", b"username=admin", host="evil.example")[0], 403)

    def test_opened_by_ip_address_and_through_a_tunnel(self):
        self.assertEqual(self.get("/api/status", host="172.20.1.101:8090")[0], 200)
        self.assertEqual(self.get("/api/status", host="localhost:8081")[0], 200)   # ssh -L 8081:...
        self.assertEqual(self.login("bob", PASSWORD, origin="http://172.20.1.101:8090")[0], 303)

    def test_other_computers_are_refused_while_access_is_off(self):
        self.assertTrue(self.status()["repos"])
        try:
            self.assertEqual(D.update_settings("admin", {"external_access": False})[0], 200)
            self.assertEqual(self.get("/api/status")[0], 200)           # this machine still can
            with mock.patch.object(D, "dashboard_client_local", return_value=False):
                code, body, _ = self.get("/api/status")
                self.assertEqual(code, 403)
                self.assertIn(b"turned off", body)
                self.assertEqual(self.login("admin", PASSWORD)[0], 403)
                D.update_settings("admin", {"external_access": True})
                self.assertEqual(self.get("/api/status")[0], 200)
        finally:
            D.update_settings("admin", {"external_access": None})

    def test_logout_clears_cookie(self):
        cookie = self.login_cookie("admin", PASSWORD)
        self.assertEqual(self.post({}, token="wrong", cookie=cookie, path="/logout")[0], 403)
        code, _, headers = self.call(cookie, "/logout", {})
        self.assertEqual(code, 200)
        self.assertIn("Max-Age=0", headers["Set-Cookie"])

    # -- signed in --
    def test_page_and_api(self):
        code, body, headers = self.get("/")
        self.assertEqual(code, 200)
        self.assertIn(b"Local runners", body)
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        data = self.status()
        self.assertTrue(data["watchdog_alive"])
        self.assertEqual(data["repos"][0]["repo"], "o/r")
        self.assertEqual((data["user"], data["role"], data["must_change_password"]), ("admin", "owner", False))

    def test_csrf_token_is_per_sign_in(self):
        other = self.login_cookie("bob", PASSWORD)
        self.assertNotEqual(self.status()["csrf"], self.status(other)["csrf"])
        self.assertEqual(self.post({"container": "ldr-r-live"}, token=self.status(other)["csrf"])[0], 403)

    def test_kill_requires_token(self):
        self.assertEqual(self.post({"container": "ldr-r-live"})[0], 403)
        self.assertEqual(self.post({"container": "ldr-r-live"}, token="wrong")[0], 403)

    def test_kill_rejects_foreign_origin_and_host(self):
        t = self.status()["csrf"]
        self.assertEqual(self.post({"container": "ldr-r-live"}, token=t, origin="https://evil.example")[0], 403)
        self.assertEqual(self.post({"container": "ldr-r-live"}, token=t, host="evil.example")[0], 403)

    def test_kill_requires_json(self):
        self.assertEqual(self.post({"container": "ldr-r-live"}, token=self.status()["csrf"], ctype="text/plain")[0], 415)

    def host(self, hid="dell", containers=()):
        D.save_agents_config({hid: {"key_sha256": D.key_hash("k"), "max_runners": 2, "drain": False}})
        self.fake.agents.hosts.clear()
        self.fake.agents.sync(hid, {"containers": list(containers)})

    def test_kill_succeeds_with_token_and_records_user(self):
        self.host(containers=[reported("ldr-r-live")])
        code, body = self.post({"container": "ldr-r-live"}, token=self.status()["csrf"],
                               origin=f"http://localhost:{self.port}")
        self.assertEqual(code, 200, body)
        self.assertIn("by admin", D.EVENTS[0]["message"])
        self.assertEqual(self.post({"container": "nope"}, token=self.status()["csrf"])[0], 404)

    def test_kill_reaches_runner_on_another_host(self):
        D.save_agents_config({"dell": {"key_sha256": D.key_hash("k"), "max_runners": 2, "drain": False}})
        self.fake.agents.sync("dell", {"containers": [{"name": "ldr-r-far", "status": "running", "owner": "o",
                                                       "repo": "o/r", "runner_id": "77", "created": 1}]})
        code, body = self.post({"container": "ldr-r-far"}, token=self.status()["csrf"])
        self.assertEqual(code, 200, body)
        self.assertIn(("o", "o/r", "77"), self.fake.pending_deletes)
        self.assertEqual(self.fake.agents.sync("dell", {})["commands"], [{"op": "kill", "name": "ldr-r-far"}])

    def test_hosts_api_is_owner_only_and_validated(self):
        D.save_agents_config({"dell": {"key_sha256": D.key_hash("k"), "max_runners": 2, "drain": False}})
        bob = self.login_cookie("bob", PASSWORD)
        self.assertEqual(self.call(bob, "/api/hosts", {"host": "dell", "max_runners": 1})[0], 403)
        self.assertEqual(self.call(self.cookie, "/api/hosts", {"host": "dell", "max_runners": 99})[0], 400)
        self.assertEqual(self.call(self.cookie, "/api/hosts", {"host": "nope", "drain": True})[0], 404)
        code, body, _ = self.call(self.cookie, "/api/hosts", {"host": "dell", "max_runners": 3})
        self.assertEqual(code, 200, body)
        self.assertEqual(self.call(self.cookie, "/api/hosts", {"host": "dell", "drain": True})[0], 200)
        self.assertEqual(D.load_agents_config()["dell"], {"key_sha256": D.key_hash("k"), "max_runners": 3,
                                                          "drain": True, "runner_memory": None,
                                                          "runner_cpus": None})

    def test_adding_a_host_and_running_actions_is_owner_only(self):
        self.host()
        bob = self.login_cookie("bob", PASSWORD)
        with mock.patch.object(D, "host_setup", return_value={"key": "K"}), \
             mock.patch.object(self.fake.agents, "action_request", return_value=(200, {"text": "hi"})) as run:
            self.assertEqual(self.call(bob, "/api/hosts", {"host": "nuc", "action": "add"})[0], 403)
            self.assertEqual(self.call(bob, "/api/hosts/run", {"host": "dell", "action": "logs"})[0], 403)
            run.assert_not_called()
            code, out, _ = self.call(self.cookie, "/api/hosts", {"host": "nuc", "action": "add"})
            self.assertEqual((code, out["setup"]), (200, {"key": "K"}))
            code, out, _ = self.call(self.cookie, "/api/hosts/run", {"host": "dell", "action": "logs", "of": "proxy"})
            self.assertEqual((code, out), (200, {"text": "hi"}))
            run.assert_called_once_with("dell", "logs", {"of": "proxy"})
            self.assertEqual(self.call(self.cookie, "/api/hosts/run", {"host": "dell", "action": "sh"})[0], 400)

    def test_change_password_end_to_end(self):
        mine, elsewhere = self.login_cookie("carol", PASSWORD), self.login_cookie("carol", PASSWORD)
        new = "carol's new long password"
        self.assertEqual(self.call(mine, "/api/password", {"current": "wrong", "new": new})[0], 403)
        code, body, headers = self.call(mine, "/api/password", {"current": PASSWORD, "new": new})
        self.assertEqual(code, 200, body)
        fresh = self.cookie_of(headers)                                        # this browser: new token
        self.assertEqual(self.get("/api/status", cookie=fresh)[0], 200)
        self.assertEqual(self.get("/api/status", cookie=mine)[0], 401)          # old tokens stop working
        self.assertEqual(self.get("/api/status", cookie=elsewhere)[0], 401)
        self.assertEqual(self.login("carol", PASSWORD)[2]["Location"], "/login?e=bad")
        self.assertEqual(self.login("carol", new)[2]["Location"], "/")

    def test_owner_adds_user_who_must_change_temporary_password(self):
        code, out, _ = self.call(self.cookie, "/api/users", {"action": "add", "user": "erin", "role": "user"})
        self.assertEqual(code, 200, out)
        names = [u["name"] for u in json.loads(self.get("/api/users")[1])["users"]]
        self.assertIn("erin", names)
        temp = self.login_cookie("erin", out["temp_password"])
        data = self.status(temp)
        self.assertTrue(data["must_change_password"])
        self.assertNotIn("repos", data)                                        # nothing else yet
        self.assertEqual(self.call(temp, "/api/kill", {"container": "ldr-r-live"})[0], 403)
        self.assertEqual(self.call(temp, "/api/totp/start", {})[0], 403)
        code, _, headers = self.call(temp, "/api/password", {"current": out["temp_password"],
                                                             "new": "erin's own password"})
        self.assertEqual(code, 200)
        data = self.status(self.cookie_of(headers))
        self.assertFalse(data["must_change_password"])
        self.assertIn("repos", data)

    def test_users_api_is_owner_only(self):
        bob = self.login_cookie("bob", PASSWORD)
        self.assertEqual(self.get("/api/users", cookie=bob)[0], 403)
        self.assertEqual(self.call(bob, "/api/users", {"action": "add", "user": "zed"})[0], 403)
        self.assertEqual(self.post({"action": "add", "user": "zed"}, token="wrong", path="/api/users")[0], 403)

    def test_owner_reset_signs_user_out(self):
        dave = self.login_cookie("dave", PASSWORD)
        code, out, _ = self.call(self.cookie, "/api/users", {"action": "reset", "user": "dave"})
        self.assertEqual(code, 200, out)
        self.assertEqual(self.get("/api/status", cookie=dave)[0], 401)
        self.assertTrue(self.status(self.login_cookie("dave", out["temp_password"]))["must_change_password"])

    def test_totp_setup_end_to_end(self):
        code, out, _ = self.call(self.cookie, "/api/users", {"action": "add", "user": "tom"})
        self.assertEqual(code, 200, out)
        c = self.login_cookie("tom", out["temp_password"])
        _, _, headers = self.call(c, "/api/password", {"current": out["temp_password"], "new": PASSWORD + "!"})
        c = self.cookie_of(headers)
        code, start, _ = self.call(c, "/api/totp/start", {})
        self.assertEqual(code, 200)
        secret = start["secret"].replace(" ", "")
        step = now_step()
        code, body, _ = self.call(c, "/api/totp/enable", {"password": PASSWORD + "!", "setup": start["setup"],
                                                          "code": D.totp_code(secret, step)})
        self.assertEqual(code, 200, body)
        self.assertTrue(self.status(c)["totp"])
        self.assertEqual(self.login("tom", PASSWORD + "!")[2]["Location"], "/login?e=bad")   # code needed now
        self.assertEqual(self.login("tom", PASSWORD + "!", code=D.totp_code(secret, step + 1))[2]["Location"], "/")

    def test_cache_page_and_api(self):
        bob = self.login_cookie("bob", PASSWORD)
        self.assertEqual(self.get("/cache", cookie=None)[0], 303)
        self.assertEqual(self.get("/api/cache/status", cookie=None)[0], 401)
        self.assertIn(b"Cache management", self.get("/cache", cookie=bob)[1])
        self.host()
        with mock.patch.object(self.fake.agents, "cache_request", return_value=(200, {"files": 2, "bytes": 5})) as api:
            for path in ("status", "entries?q=a%20b&sort=size", "settings"):
                self.assertEqual(self.get(f"/api/cache/{path}", cookie=bob)[0], 200)
                api.assert_called_with("dell", "GET", f"/v1/{path}", None)    # no host given: the first one
            api.reset_mock()
            for path in ("settings", "cleanup"):
                self.assertEqual(self.call(bob, f"/api/cache/{path}", {"max_mb": 500})[0], 403)
                self.assertEqual(self.post({"max_mb": 500}, path=f"/api/cache/{path}")[0], 403)  # no CSRF token
            api.assert_not_called()
            with mock.patch.object(D, "add_event") as event:
                self.assertEqual(self.call(self.cookie, "/api/cache/settings", {"max_mb": 500})[0], 200)
                api.assert_called_with("dell", "PUT", "/v1/settings", {"max_mb": 500})
                self.assertEqual(self.call(self.cookie, "/api/cache/cleanup", {"older_than_days": 3})[0], 200)
                self.assertEqual(api.call_args[0][:3], ("dell", "POST", "/v1/cleanup"))
                self.assertEqual(event.call_count, 2)
                api.return_value = (200, {"files": 2, "bytes": 5, "dry_run": True})
                self.call(self.cookie, "/api/cache/cleanup", {"older_than_days": 3, "dry_run": True})
                api.return_value = (400, {"message": "no"})
                self.assertEqual(self.call(self.cookie, "/api/cache/settings", {"max_mb": 1})[0], 400)
                self.assertEqual(event.call_count, 2)  # nothing changed, nothing recorded

    def test_cache_api_for_a_chosen_host(self):
        self.host()
        bob = self.login_cookie("bob", PASSWORD)
        with mock.patch.object(self.fake.agents, "cache_request", return_value=(200, {"files": 1})) as req:
            code, body, _ = self.get("/api/cache/entries?q=a%20b&host=dell&sort=size", cookie=bob)
            self.assertEqual((code, json.loads(body)), (200, {"files": 1}))
            req.assert_called_with("dell", "GET", "/v1/entries?q=a%20b&sort=size", None)
            self.assertEqual(self.get("/api/cache/status?host=Not%20OK", cookie=bob)[0], 400)
            self.assertEqual(self.call(bob, "/api/cache/settings?host=dell", {"max_mb": 5})[0], 403)
            with mock.patch.object(D, "add_event"):
                self.assertEqual(self.call(self.cookie, "/api/cache/settings?host=dell", {"max_mb": 5})[0], 200)
            req.assert_called_with("dell", "PUT", "/v1/settings", {"max_mb": 5})
        code, body, _ = self.get("/api/cache/status?host=nuc")             # not configured
        self.assertEqual(code, 400)

    def test_cache_api_without_hosts(self):
        D.save_agents_config({})
        self.assertEqual(self.get("/api/cache/status")[0], 503)

    @unittest.skipUnless(hasattr(socket, "AF_UNIX"), "needs Unix sockets")
    def test_cache_api_when_the_proxy_is_off(self):
        with mock.patch.object(D, "CACHE_API_SOCKET", self.tmp.name + "/none.sock"):
            code, body = D.cache_api("GET", "/v1/status")
        self.assertEqual(code, 503)
        self.assertIn("isn't running", body["message"])

    def test_settings_api_is_owner_only_and_validated(self):
        code, body, _ = self.get("/api/settings")
        self.assertEqual(code, 200)
        self.assertIn("runner_memory", json.loads(body)["settings"])
        bob = self.login_cookie("bob", PASSWORD)
        self.assertEqual(self.get("/api/settings", cookie=bob)[0], 403)
        self.assertEqual(self.call(bob, "/api/settings", {"runner_cpus": "1"})[0], 403)
        self.assertEqual(self.call(self.cookie, "/api/settings", {"runner_cpus": "many"})[0], 400)
        code, out, _ = self.call(self.cookie, "/api/settings", {"runner_memory": "3g", "runner_cpus": "2"})
        self.assertEqual(code, 200, out)
        self.assertEqual(json.loads(self.get("/api/settings")[1])["settings"]["runner_cpus"]["value"], "2")
        self.assertEqual(self.call(self.cookie, "/api/settings",
                                   {"runner_memory": None, "runner_cpus": None})[0], 200)
        self.assertEqual(self.call(bob, "/api/settings", {"paused": True})[0], 403)
        code, out, _ = self.call(self.cookie, "/api/settings", {"paused": True})
        self.assertEqual(code, 200, out)
        self.assertTrue(json.loads(self.get("/api/status", cookie=bob)[1])["paused"])
        self.assertEqual(self.call(self.cookie, "/api/settings", {"paused": False})[0], 200)
        self.assertFalse(json.loads(self.get("/api/status")[1])["paused"])

    def test_foreign_host_rejected(self):
        self.assertEqual(self.get("/api/status", host="evil.example")[0], 403)
        self.assertEqual(self.get("/", host=f"attacker.test:{self.port}")[0], 403)

    def test_health_needs_no_login_and_404(self):
        self.assertEqual(self.get("/healthz", cookie=None)[0], 200)
        self.assertEqual(self.get("/nope")[0], 404)


if __name__ == "__main__":
    unittest.main()
