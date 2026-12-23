"""Tests for several Docker hosts: the dispatcher's host registry and host choice, the
agent, and the HTTPS connection between them. No Docker daemon; GitHub is faked.
The connection test needs the openssl command (it makes the dispatcher's certificate)."""
import io
import contextlib
import shutil
import ssl
import tempfile
import threading
import time
import unittest
from collections import deque
from pathlib import Path
from unittest import mock

import dispatcher as D
from tests.test_dispatcher import FakeGH, bare_dispatcher, free_port, iso, job

KEY = "agent-key-for-tests"


def host_config(**hosts):
    """{"dell": 2} style -> AGENTS_FILE content."""
    return {hid: {"key_sha256": D.key_hash(KEY), "max_runners": n, "drain": False} for hid, n in hosts.items()}


def view(name="ldr-r-1", repo="o/r", rid="11", status="running", created=None):
    return {"name": name, "status": status, "owner": repo.split("/")[0], "repo": repo, "runner_id": rid,
            "created": time.time() if created is None else created, "cache_slot": "0"}


class TempAgents(unittest.TestCase):
    """An Agents registry backed by a temporary AGENTS_FILE."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "agents.json"
        self.patches = [mock.patch.object(D, "AGENTS_FILE", self.path),
                        mock.patch.object(D, "AGENT_TLS_DIR", Path(self.tmp.name)),
                        mock.patch.object(D, "DASHBOARD_SETTINGS_FILE", Path(self.tmp.name) / "settings.json")]
        for p in self.patches:
            p.start()
        self.agents = D.Agents()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def configure(self, **hosts):
        D.save_agents_config(host_config(**hosts))
        self.agents.config()

    def start_cmd(self, name="ldr-r-1", repo="o/r", rid="11"):
        return {"op": "start", "name": name, "owner": "o", "repo": repo, "runner_id": rid, "jit": "JIT",
                "limits": {}}


# --------------------------------------------------------------------------- registry
class AgentsConfig(TempAgents):
    def test_invalid_entries_are_skipped(self):
        self.path.write_text(D.json.dumps({"hosts": {
            "dell": {"key_sha256": D.key_hash(KEY), "max_runners": 3},
            "Bad Name": {"key_sha256": D.key_hash(KEY)},
            D.HOST_NAME: {"key_sha256": D.key_hash(KEY)},          # this machine is not an agent
            "nokey": {"max_runners": 1},
            "badlimit": {"key_sha256": D.key_hash(KEY), "max_runners": 999, "drain": "yes"}}}))
        cfg = D.load_agents_config()
        self.assertEqual(sorted(cfg), ["badlimit", "dell"])
        self.assertEqual(cfg["dell"], {"key_sha256": D.key_hash(KEY), "max_runners": 3, "drain": False})
        self.assertEqual((cfg["badlimit"]["max_runners"], cfg["badlimit"]["drain"]), (0, False))

    def test_unreadable_file_means_no_hosts(self):
        self.path.write_text("{nope")
        self.assertEqual(D.load_agents_config(), {})

    def test_authenticate(self):
        self.configure(dell=2)
        self.assertTrue(self.agents.authenticate("dell", KEY))
        self.assertFalse(self.agents.authenticate("dell", "wrong"))
        self.assertFalse(self.agents.authenticate("dell", ""))
        self.assertFalse(self.agents.authenticate("other", KEY))
        D.save_agents_config({})       # removed: refused at once
        self.assertFalse(self.agents.authenticate("dell", KEY))

    def test_views_online_and_offline(self):
        self.configure(dell=2, nuc=1)
        now = time.time()
        self.agents.sync("dell", {"containers": [view()], "image": True}, now=now)
        v = {x["id"]: x for x in self.agents.views(now + 1)}
        self.assertTrue(v["dell"]["online"] and v["dell"]["image"])
        self.assertEqual((v["dell"]["running"], v["dell"]["max_runners"]), (1, 2))
        self.assertFalse(v["nuc"]["online"])                      # configured, never connected
        later = {x["id"]: x for x in self.agents.views(now + D.AGENT_OFFLINE_SECONDS + 1)}
        self.assertFalse(later["dell"]["online"])


class AgentsSync(TempAgents):
    def setUp(self):
        super().setUp()
        self.configure(dell=2)

    def test_start_is_sent_once_and_confirmed_by_its_container(self):
        self.agents.queue_start("dell", self.start_cmd())
        self.assertEqual(self.agents.live_runner_ids("o/r"), {"11"})        # counts while starting
        first = self.agents.sync("dell", {})
        self.assertEqual([c["op"] for c in first["commands"]], ["start"])
        self.assertEqual(self.agents.sync("dell", {})["commands"], [])
        self.agents.sync("dell", {"containers": [view()]})
        self.assertEqual(self.agents.hosts["dell"].pending, {})
        self.assertEqual(self.agents.live_runner_ids("o/r"), {"11"})

    def test_failed_start_deletes_its_registration(self):
        self.agents.queue_start("dell", self.start_cmd())
        self.agents.sync("dell", {"results": [{"name": "ldr-r-1", "ok": False, "error": "no image"}]})
        self.assertEqual(list(self.agents.to_delete), [("o", "o/r", "11")])
        self.assertIn("could not start", D.EVENTS[0]["message"])

    def test_unconfirmed_start_is_given_up(self):
        now = time.time()
        self.agents.queue_start("dell", self.start_cmd(), now=now)
        self.agents.expire(now + D.START_CONFIRM_SECONDS - 1)
        self.assertFalse(self.agents.to_delete)
        self.agents.expire(now + D.START_CONFIRM_SECONDS + 1)
        self.assertEqual(list(self.agents.to_delete), [("o", "o/r", "11")])
        self.assertEqual(self.agents.live_runner_ids("o/r"), set())
        # the start was never sent: only a kill goes out, in case it starts late
        self.assertEqual(self.agents.sync("dell", {})["commands"], [{"op": "kill", "name": "ldr-r-1"}])

    def test_removed_runner_deregistered_only_if_sent_to_that_host(self):
        self.agents.queue_start("dell", self.start_cmd())
        self.agents.sync("dell", {"containers": [view()]})
        self.agents.sync("dell", {"removed": [{"name": "ldr-r-1"}, {"name": "ldr-r-someone-else"}]})
        self.assertEqual(list(self.agents.to_delete), [("o", "o/r", "11")])

    def test_confirmed_and_revoked_only_for_its_own_repos(self):
        self.agents.confirm("o/r", time.time() - 30)
        self.agents.confirm("o/other")
        out = self.agents.sync("dell", {"containers": [view()]})
        self.assertEqual(list(out["confirmed"]), ["o/r"])
        self.assertAlmostEqual(out["confirmed"]["o/r"], 30, delta=2)
        self.agents.revoke("o/r")
        out = self.agents.sync("dell", {"containers": [view()]})
        self.assertEqual((out["confirmed"], out["revoked"]), ({}, ["o/r"]))
        self.agents.confirm("o/r")                     # private again
        self.assertEqual(self.agents.sync("dell", {"containers": [view()]})["revoked"], [])

    def test_bad_report_entries_are_dropped(self):
        self.agents.sync("dell", {"containers": [view(), {"name": "../x"}, "junk", {"status": "running"}],
                                  "cache_volumes": ["ok", 3], "image": "yes"})
        h = self.agents.hosts["dell"]
        self.assertEqual([c["name"] for c in h.containers], ["ldr-r-1"])
        self.assertEqual((h.cache_volumes, h.info["image"]), ({"ok"}, False))
        self.agents.sync("dell", {"results": 5, "removed": "x", "containers": {"a": 1}})   # ignored, no error

    def test_offline_host_runners_stop_counting(self):
        now = time.time()
        self.agents.sync("dell", {"containers": [view()]}, now=now)
        self.assertEqual(self.agents.live_runner_ids("o/r", now), {"11"})
        self.assertEqual(self.agents.live_runner_ids("o/r", now + D.AGENT_OFFLINE_SECONDS + 1), set())


# --------------------------------------------------------------------------- choosing a host
class PickHost(TempAgents):
    def dispatcher(self, **remote):
        d = bare_dispatcher(repos={"o": ["o/r"]})
        d.agents = self.agents
        self.configure(**{hid: n for hid, (n, _) in remote.items()})
        for hid, (_, vols) in remote.items():
            self.agents.sync(hid, {"image": True, "cache_volumes": vols})
        return d

    def test_only_this_machine_without_agents(self):
        d = bare_dispatcher()
        self.assertEqual(d.pick_host("o/r", 0), D.HOST_NAME)
        self.assertIsNone(d.pick_host("o/r", D.MAX_RUNNERS))

    def test_other_host_when_this_machine_is_full(self):
        d = self.dispatcher(dell=(2, []))
        self.assertEqual(d.pick_host("o/r", D.MAX_RUNNERS), "dell")

    def test_host_with_the_repos_cache_comes_first(self):
        cached = [D.cache_volume("o/r", "gradle", 0)]
        d = self.dispatcher(dell=(1, cached), nuc=(3, []))
        self.assertEqual(d.pick_host("o/r", 0), "dell")
        self.assertEqual(d.pick_host("o/other", D.MAX_RUNNERS - 1), "nuc")   # most free slots

    def test_full_offline_drained_or_imageless_hosts_get_nothing(self):
        d = self.dispatcher(dell=(1, []))
        self.agents.queue_start("dell", self.start_cmd())              # its one slot is taken
        self.assertIsNone(d.pick_host("o/r", D.MAX_RUNNERS))
        D.save_agents_config(dict(host_config(nuc=2), nuc={**host_config(nuc=2)["nuc"], "drain": True}))
        self.agents.sync("nuc", {"image": True})
        self.assertIsNone(d.pick_host("o/r", D.MAX_RUNNERS))
        D.save_agents_config(host_config(nuc=2))
        self.agents.sync("nuc", {"image": False})
        self.assertIsNone(d.pick_host("o/r", D.MAX_RUNNERS))
        self.agents.hosts["nuc"].last_seen = 0
        self.agents.hosts["nuc"].info["image"] = True
        self.assertIsNone(d.pick_host("o/r", D.MAX_RUNNERS))


class HandleRepoAcrossHosts(TempAgents):
    def setup_repo(self, n_queued, runners=()):
        d = bare_dispatcher(repos={"o": ["o/r"]})
        d.agents = self.agents
        now = time.time()
        queued = [D.job_record(job(i, created=iso(now - 100 + i)), {"id": 9, "name": "CI"}, "o/r", "o")
                  for i in range(n_queued)]
        d.scan_repo = mock.Mock(return_value=queued)
        gh = FakeGH({"/repos/o/r/actions/runners": {"runners": list(runners)}})
        d.spawn = mock.Mock(return_value=True)
        return d, gh, queued

    def test_jobs_beyond_this_machine_go_to_the_other_host(self):
        self.configure(dell=2)
        self.agents.sync("dell", {"image": True})
        d, gh, queued = self.setup_repo(n_queued=3)
        d.spawn.side_effect = lambda gh, full, host: (
            host != D.HOST_NAME and self.agents.queue_start(host, self.start_cmd(f"ldr-r-{host}-{time.time()}")),
            True)[1]
        local = d.handle_repo(gh, "o/r", active=D.MAX_RUNNERS - 1)
        self.assertEqual(local, 1)                                       # only this machine's count
        # no cache anywhere: the host with the most free slots first
        self.assertEqual([c.args[2] for c in d.spawn.call_args_list], ["dell", D.HOST_NAME, "dell"])
        self.assertTrue(all(j["phase"] == "runner starting" for j in queued))

    def test_registration_of_runner_on_online_host_is_kept(self):
        self.configure(dell=2)
        self.agents.sync("dell", {"containers": [view(rid="555")]})
        d, gh, _ = self.setup_repo(1, runners=[{"id": 555, "name": "ldr-r-x", "busy": False},
                                               {"id": 556, "name": "ldr-r-y", "busy": False}])
        d.handle_repo(gh, "o/r", active=0)
        self.assertEqual(gh.deleted, [("o/r", 556)])

    def test_runner_on_vanished_host_is_replaced(self):
        self.configure(dell=2)
        self.agents.sync("dell", {"containers": [view(rid="555")]}, now=time.time() - D.AGENT_OFFLINE_SECONDS - 5)
        d, gh, queued = self.setup_repo(1, runners=[{"id": 555, "name": "ldr-r-x", "busy": False}])
        self.assertEqual(d.handle_repo(gh, "o/r", active=0), 1)
        self.assertEqual(gh.deleted, [("o/r", 555)])                      # its idle registration goes
        self.assertEqual(d.spawn.call_args.args[2], D.HOST_NAME)          # and the job starts here


class SpawnOnAnotherHost(TempAgents):
    def test_start_is_queued_for_the_agent_with_limits(self):
        self.configure(dell=2)
        d = bare_dispatcher(repos={"o": ["o/r"]})
        d.agents = self.agents
        gh = FakeGH()
        gh.repo_fresh = mock.Mock(return_value=(200, {"private": True, "visibility": "private"}))
        gh.post = mock.Mock(return_value={"runner": {"id": 42}, "encoded_jit_config": "JIT"})
        with mock.patch.object(D, "RUNNER_MEMORY", "4g"):
            self.assertTrue(d.spawn(gh, "o/r", "dell"))
        d.dk.containers.run.assert_not_called()
        cmd = self.agents.sync("dell", {})["commands"][0]
        self.assertEqual((cmd["op"], cmd["repo"], cmd["runner_id"], cmd["jit"], cmd["limits"]),
                         ("start", "o/r", "42", "JIT", {"mem_limit": "4g"}))
        self.assertIn("o/r", self.agents.confirmed)

    def test_refused_repo_is_revoked_for_the_agents(self):
        d = bare_dispatcher(repos={"o": ["o/r"]})
        d.agents = self.agents
        gh = FakeGH()
        gh.repo_fresh = mock.Mock(return_value=(200, {"private": False, "visibility": "public"}))
        self.assertFalse(d.spawn(gh, "o/r", "dell"))
        self.assertIn("o/r", self.agents.revoked)


class ReapAcrossHosts(TempAgents):
    def test_idle_runner_on_other_host_is_killed_through_its_agent(self):
        self.configure(dell=2)
        self.agents.sync("dell", {"containers": [view(rid="42", created=time.time() - D.IDLE_TIMEOUT_SECONDS - 5)]})
        d = bare_dispatcher()
        d.agents = self.agents
        gh = FakeGH()
        gh._req = mock.Mock(return_value=mock.Mock(status_code=200, ok=True, json=lambda: {"busy": False}))
        d.ghs = {"o": gh}
        d.reap()
        self.assertEqual(gh.deleted, [("o/r", "42")])
        self.assertEqual(self.agents.sync("dell", {})["commands"], [{"op": "kill", "name": "ldr-r-1"}])

    def test_given_up_starts_are_deregistered(self):
        self.configure(dell=2)
        self.agents.queue_start("dell", self.start_cmd(), now=time.time() - D.START_CONFIRM_SECONDS - 1)
        d = bare_dispatcher()
        d.agents = self.agents
        gh = FakeGH()
        d.ghs = {"o": gh}
        d.reap()
        self.assertEqual(gh.deleted, [("o/r", "11")])


class WatchdogAcrossHosts(TempAgents):
    def run_once(self, repo_answer):
        self.configure(dell=2)
        self.agents.sync("dell", {"containers": [view(rid="42")]})
        gh = FakeGH(repo=repo_answer)
        stop = mock.Mock()
        stop.wait.side_effect = [False, True]
        dk = mock.Mock()
        dk.containers.list.return_value = []
        with mock.patch.object(D.docker, "from_env", return_value=dk), \
             mock.patch.object(D, "GitHub", return_value=gh):
            D.watchdog({"o": "token"}, stop, self.agents)
        return gh

    def test_public_repo_runner_on_other_host_is_killed(self):
        gh = self.run_once((200, {"private": False, "visibility": "public"}))
        self.assertEqual(gh.deleted, [("o/r", "42")])
        self.assertIn("o/r", self.agents.revoked)
        out = self.agents.sync("dell", {"containers": [view(rid="42")]})
        self.assertEqual((out["commands"], out["revoked"]), ([{"op": "kill", "name": "ldr-r-1"}], ["o/r"]))

    def test_private_repo_is_confirmed_to_the_agents(self):
        gh = self.run_once((200, {"private": True, "visibility": "private"}))
        self.assertEqual(gh.deleted, [])
        self.assertLess(self.agents.sync("dell", {"containers": [view(rid="42")]})["confirmed"]["o/r"], 5)


class UpdateHost(TempAgents):
    def test_limits_and_drain(self):
        self.configure(dell=2)
        self.assertEqual(D.update_host("alice", {"host": "dell", "max_runners": 4})[0], 200)
        self.assertEqual(D.update_host("alice", {"host": "dell", "drain": True})[0], 200)
        self.assertEqual(D.load_agents_config()["dell"]["max_runners"], 4)
        self.assertTrue(D.load_agents_config()["dell"]["drain"])
        for bad in [{"host": "dell"}, {"host": "dell", "max_runners": -1}, {"host": "dell", "drain": "yes"},
                    {"host": "dell", "key_sha256": "0" * 64}]:
            self.assertEqual(D.update_host("alice", bad)[0], 400, bad)
        self.assertEqual(D.update_host("alice", {"host": "nope", "drain": True})[0], 404)

    def test_this_machine_uses_the_max_runners_setting(self):
        self.assertEqual(D.update_host("alice", {"host": D.HOST_NAME, "max_runners": 1})[0], 200)
        self.assertEqual(D.max_runners(), 1)
        self.assertEqual(D.update_host("alice", {"host": D.HOST_NAME, "drain": True})[0], 400)


# --------------------------------------------------------------------------- the agent
def container(name="ldr-r-1", repo="o/r", status="running", created=None, rid="11"):
    c = mock.Mock(status=status, labels={D.L_APP: D.NAME_PREFIX, D.L_REPO: repo, D.L_OWNER: "o",
                                          D.L_RUNNER_ID: rid,
                                          D.L_CREATED: str(time.time() if created is None else created)})
    c.name = name
    return c


def agent_dk(containers=()):
    dk = mock.Mock()
    dk.containers.list.side_effect = lambda all=True, filters=None: [
        c for c in containers if all or c.status == "running"]
    dk.volumes.list.return_value = []
    dk.containers.get.side_effect = RuntimeError("no proxy")
    return dk


class AgentVerdict(unittest.TestCase):
    def test_runner_needs_a_recent_confirmation(self):
        now = 10_000.0
        s = D.AgentState(now)
        young = view(created=now - 10)
        old = view(created=now - D.WATCHDOG_FAIL_CLOSED_SECONDS - 1)
        self.assertIsNone(D.agent_verdict(young, s, now))                # verified when started
        self.assertIn("not confirmed", D.agent_verdict(old, s, now))
        s.confirmed_at["o/r"] = now - 20
        self.assertIsNone(D.agent_verdict(old, s, now))
        s.revoked = {"o/r"}
        self.assertIn("not private", D.agent_verdict(young, s, now))

    def test_lost_contact_fails_closed(self):
        now = 10_000.0
        s = D.AgentState(now - D.WATCHDOG_FAIL_CLOSED_SECONDS - 10)
        s.confirmed_at["o/r"] = s.last_ok
        self.assertIn("no contact", D.agent_verdict(view(created=0), s, now))


class AgentCommands(unittest.TestCase):
    def test_start_runs_the_container_here(self):
        dk, s = agent_dk(), D.AgentState()
        with mock.patch.object(D, "start_runner") as start:
            D.run_agent_command(dk, 0, {"op": "start", "name": "ldr-r-1", "owner": "o", "repo": "o/r",
                                        "runner_id": "11", "jit": "JIT",
                                        "limits": {"mem_limit": "4g", "nano_cpus": 2_000_000_000,
                                                   "privileged": True}}, s)
        start.assert_called_once_with(dk, 0, "o", "o/r", "ldr-r-1", "11", "JIT",
                                      {"mem_limit": "4g", "nano_cpus": 2_000_000_000})
        self.assertEqual(s.results, [{"name": "ldr-r-1", "ok": True}])
        self.assertIn("o/r", s.confirmed_at)

    def test_bad_or_revoked_starts_are_refused(self):
        base = {"op": "start", "name": "ldr-r-1", "owner": "o", "repo": "o/r", "runner_id": "11", "jit": "JIT"}
        for bad in [dict(base, repo="o/r; rm"), dict(base, owner="x"), dict(base, runner_id="1 2"),
                    dict(base, jit=""), dict(base, repo="o/gone")]:
            s = D.AgentState()
            s.revoked = {"o/gone"}
            with mock.patch.object(D, "start_runner") as start:
                D.run_agent_command(agent_dk(), 0, bad, s)
            start.assert_not_called()
            self.assertFalse(s.results[0]["ok"], bad)
        s = D.AgentState()
        D.run_agent_command(agent_dk(), 0, dict(base, name="../etc"), s)
        self.assertEqual(s.results, [])

    def test_failed_start_is_reported(self):
        s = D.AgentState()
        with mock.patch.object(D, "start_runner", side_effect=RuntimeError("no space")):
            D.run_agent_command(agent_dk(), 0, {"op": "start", "name": "ldr-r-1", "owner": "o", "repo": "o/r",
                                                "runner_id": "11", "jit": "JIT"}, s)
        self.assertEqual(s.results, [{"name": "ldr-r-1", "ok": False, "error": "no space"}])

    def test_kill(self):
        c, s = container(), D.AgentState()
        with mock.patch.object(D, "kill_container") as kill:
            D.run_agent_command(agent_dk([c]), 0, {"op": "kill", "name": "ldr-r-1"}, s)
        kill.assert_called_once_with(c)
        self.assertEqual(s.removed, [{"name": "ldr-r-1"}])


class AgentStep(unittest.TestCase):
    def test_reports_cleans_up_and_runs_commands(self):
        live, done = container("ldr-r-live"), container("ldr-r-done", status="exited")
        dk, s = agent_dk([live, done]), D.AgentState()
        sent = []

        def sync(report):
            sent.append(report)
            return {"commands": [{"op": "kill", "name": "ldr-r-live"}], "confirmed": {"o/r": 3},
                    "revoked": [], "sync_seconds": 7, "fail_closed_seconds": 9999}
        with mock.patch.object(D, "kill_container") as kill, \
             mock.patch.object(D, "AGENT_HEARTBEAT_FILE", Path(tempfile.gettempdir()) / "ldr-test-heartbeat"):
            self.assertTrue(D.agent_step(dk, 0, sync, s))
        self.assertEqual([c["name"] for c in sent[0]["containers"]], ["ldr-r-live"])
        self.assertEqual(sent[0]["removed"], [{"name": "ldr-r-done"}])
        self.assertEqual(kill.call_args_list, [mock.call(done), mock.call(live)])
        self.assertEqual(s.removed, [{"name": "ldr-r-live"}])     # reported at the next sync
        self.assertEqual((s.sync_seconds, s.fail_closed), (7, D.WATCHDOG_FAIL_CLOSED_SECONDS))
        self.assertAlmostEqual(s.confirmed_at["o/r"], time.time() - 3, delta=2)

    def test_unreachable_dispatcher_keeps_reports_and_fails_closed(self):
        old = container(created=time.time() - D.WATCHDOG_FAIL_CLOSED_SECONDS - 5)
        s = D.AgentState(time.time() - D.WATCHDOG_FAIL_CLOSED_SECONDS - 5)
        s.results = [{"name": "ldr-r-x", "ok": True}]
        with mock.patch.object(D, "kill_container") as kill:
            self.assertFalse(D.agent_step(agent_dk([old]), 0, mock.Mock(side_effect=OSError("down")), s))
        kill.assert_called_once_with(old)
        self.assertEqual(s.results, [{"name": "ldr-r-x", "ok": True}])


# --------------------------------------------------------------------------- cache page per host
class CacheRelay(TempAgents):
    """The dispatcher's side: a dashboard cache call for another host goes through its agent."""

    def setUp(self):
        super().setUp()
        self.configure(dell=2)
        self.agents.sync("dell", {"containers": []})          # online

    def ask(self, *args, **kw):
        """Run cache_request in a thread; returns (thread, result list)."""
        out = []
        t = threading.Thread(target=lambda: out.append(self.agents.cache_request("dell", *args, **kw)))
        t.start()
        for _ in range(100):                                   # until its command is queued
            if self.agents.hosts["dell"].commands:
                break
            time.sleep(0.01)
        return t, out

    def test_unknown_or_offline_host(self):
        self.assertEqual(self.agents.cache_request("nuc", "GET", "/v1/status")[0], 400)
        self.configure(dell=2, nuc=1)
        code, out = self.agents.cache_request("nuc", "GET", "/v1/status")   # never connected
        self.assertEqual(code, 503)
        self.assertIn("offline", out["message"])

    def test_call_is_sent_to_the_agent_and_answered_from_its_report(self):
        t, out = self.ask("GET", "/v1/entries?q=a", None)
        cmds = self.agents.sync("dell", {"containers": []})["commands"]
        self.assertEqual(len(cmds), 1)
        cmd = cmds[0]
        self.assertEqual((cmd["op"], cmd["method"], cmd["path"], cmd["body"]), ("cache", "GET", "/v1/entries?q=a", None))
        self.assertEqual(self.agents.sync("dell", {"containers": []})["commands"], [])   # sent once
        self.agents.sync("dell", {"containers": [], "cache_results": [{"id": "other", "status": 200, "body": {}}]})
        self.assertTrue(t.is_alive())                          # an unknown id doesn't answer it
        self.agents.sync("dell", {"containers": [], "cache_results": [
            {"id": cmd["id"], "status": 200, "body": {"files": 3}}]})
        t.join(5)
        self.assertEqual(out, [(200, {"files": 3})])
        self.assertEqual(self.agents.hosts["dell"].cache_waiting, {})

    def test_unreadable_answer_is_a_502(self):
        t, out = self.ask("GET", "/v1/status")
        cid = self.agents.sync("dell", {"containers": []})["commands"][0]["id"]
        self.agents.sync("dell", {"containers": [], "cache_results": [{"id": cid, "status": "ok", "body": []}]})
        t.join(5)
        self.assertEqual(out[0][0], 502)

    def test_no_answer_in_time_is_a_504_and_the_call_is_dropped(self):
        code, out = self.agents.cache_request("dell", "GET", "/v1/status", timeout=0.05)
        self.assertEqual(code, 504)
        h = self.agents.hosts["dell"]
        self.assertEqual((h.commands, h.cache_waiting), ([], {}))   # not sent later either

    def test_too_many_waiting_calls_are_refused(self):
        with mock.patch.object(D, "CACHE_RELAY_MAX_WAITING", 1):
            t, out = self.ask("GET", "/v1/status")
            code, msg = self.agents.cache_request("dell", "GET", "/v1/status")
            self.assertEqual(code, 429)
            cid = self.agents.sync("dell", {"containers": []})["commands"][0]["id"]
            self.agents.sync("dell", {"containers": [], "cache_results": [{"id": cid, "status": 200, "body": {}}]})
            t.join(5)
        self.assertEqual(out, [(200, {})])

    def test_cleanup_waits_longer(self):
        with mock.patch.object(threading.Event, "wait", return_value=False) as wait:
            self.agents.cache_request("dell", "POST", "/v1/cleanup", {"older_than_days": 3})
            self.assertEqual(wait.call_args[0][0], D.CACHE_RELAY_CLEANUP_SECONDS)
            self.agents.cache_request("dell", "GET", "/v1/status")
            self.assertEqual(wait.call_args[0][0], D.CACHE_RELAY_SECONDS)

    def test_change_cache_on_another_host_is_logged_with_its_name(self):
        with mock.patch.object(self.agents, "cache_request", return_value=(200, {"files": 2, "bytes": 0})) as req, \
             mock.patch.object(D, "add_event") as event:
            self.assertEqual(D.change_cache("admin", "cleanup", {"older_than_days": 3}, "dell", self.agents)[0], 200)
        req.assert_called_once_with("dell", "POST", "/v1/cleanup", {"older_than_days": 3})
        self.assertIn("on dell", event.call_args[0][2])

    def test_this_machine_uses_its_own_socket(self):
        with mock.patch.object(D, "cache_api", return_value=(200, {})) as api:
            for host in ("", D.HOST_NAME):
                self.assertEqual(D.host_cache_api(self.agents, host, "GET", "/v1/status"), (200, {}))
        self.assertEqual(api.call_count, 2)
        self.assertEqual(D.host_cache_api(self.agents, "Not A Host!", "GET", "/v1/status")[0], 400)


class AgentCacheCalls(unittest.TestCase):
    """The agent's side: allow-listed calls to its own proxy, answered in a worker thread."""

    def test_allowed_calls_reach_the_proxy(self):
        call = mock.Mock(return_value=(200, {"ok": 1}))
        for method, path, body, timeout in (("GET", "/v1/status", None, 12),
                                            ("GET", "/v1/entries?q=a%20b&limit=50", None, 12),
                                            ("GET", "/v1/settings", None, 12),
                                            ("PUT", "/v1/settings", {"max_mb": 5}, 12),
                                            ("POST", "/v1/cleanup", {"older_than_days": 1}, 600)):
            out = D.agent_cache_call({"id": "a1", "method": method, "path": path, "body": body}, call)
            self.assertEqual(out, {"id": "a1", "status": 200, "body": {"ok": 1}})
            call.assert_called_with(method, path, body, timeout)

    def test_other_calls_are_refused(self):
        call = mock.Mock(return_value=(200, {}))
        for method, path, body in (("DELETE", "/v1/settings", None), ("GET", "/v1/other", None),
                                   ("GET", "/v1/status?x=1", None), ("GET", "/v1/entries?q=a b", None),
                                   ("PUT", "/v1/settings", ["x"]), ("GET", 5, None), ("GET", "/" + "a" * 3000, None)):
            out = D.agent_cache_call({"id": "a1", "method": method, "path": path, "body": body}, call)
            self.assertEqual(out["status"], 403, (method, path))
        call.assert_not_called()

    def test_failures_and_big_answers(self):
        cmd = {"id": "a1", "method": "GET", "path": "/v1/entries"}
        self.assertEqual(D.agent_cache_call(cmd, mock.Mock(side_effect=OSError("no")))["status"], 503)
        big = {"entries": ["x" * 1000] * 2000}
        self.assertEqual(D.agent_cache_call(cmd, mock.Mock(return_value=(200, big)))["status"], 502)

    def test_worker_answers_and_wakes_the_sync_loop(self):
        s = D.AgentState()
        s.cache_call = mock.Mock(return_value=(200, {"files": 1}))
        D.run_agent_command(None, 0, {"op": "cache", "id": "c1", "method": "GET", "path": "/v1/status"}, s)
        self.assertTrue(s.wake.wait(5))
        self.assertEqual(s.take_cache_results(), [{"id": "c1", "status": 200, "body": {"files": 1}}])
        self.assertEqual(s.take_cache_results(), [])

    def test_answers_go_with_the_next_sync_and_are_kept_if_it_fails(self):
        s = D.AgentState()
        s.cache_results = [{"id": "c1", "status": 200, "body": {}}]
        with mock.patch.object(D, "kill_container"):
            D.agent_step(agent_dk([]), 0, mock.Mock(side_effect=OSError("down")), s)
            self.assertEqual(s.cache_results, [{"id": "c1", "status": 200, "body": {}}])
            sent = []
            ok = {"commands": [], "confirmed": {}, "revoked": []}
            with mock.patch.object(D, "AGENT_HEARTBEAT_FILE", Path(tempfile.gettempdir()) / "ldr-test-heartbeat"):
                D.agent_step(agent_dk([]), 0, lambda r: sent.append(r) or ok, s)
        self.assertEqual(sent[0]["cache_results"], [{"id": "c1", "status": 200, "body": {}}])
        self.assertEqual(s.cache_results, [])


# --------------------------------------------------------------------------- HTTPS connection
@unittest.skipUnless(shutil.which("openssl"), "needs the openssl command")
class Connection(TempAgents):
    def setUp(self):
        super().setUp()
        self.configure(dell=2)
        self.port = free_port()
        d = mock.Mock()
        d.agents = self.agents
        self.srv = D.serve_agents(d, port=self.port, tls_dir=Path(self.tmp.name))
        self.pin = D.cert_fingerprint((Path(self.tmp.name) / "agent-tls.crt").read_text())
        self.url = f"https://127.0.0.1:{self.port}"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        super().tearDown()

    def test_sync_with_key_and_pinned_certificate(self):
        self.agents.queue_start("dell", self.start_cmd())
        out = D.agent_sync(self.url, "dell", KEY, self.pin, {"version": D.AGENT_PROTOCOL, "containers": [],
                                                             "image": True})
        self.assertEqual(out["commands"][0]["jit"], "JIT")
        self.assertTrue(self.agents.views()[0]["online"])

    def test_other_version_refused_with_a_clear_message(self):
        for version in (None, D.AGENT_PROTOCOL + 1):
            with self.assertRaisesRegex(RuntimeError, "409: .*update both"):
                D.agent_sync(self.url, "dell", KEY, self.pin, {"version": version})
        self.assertFalse(self.agents.views()[0]["online"])

    def test_wrong_key_or_host_refused(self):
        for host, key in [("dell", "wrong"), ("other", KEY), ("Bad Id", KEY)]:
            with self.assertRaisesRegex(RuntimeError, "401"):
                D.agent_sync(self.url, host, key, self.pin, {})
        self.assertFalse(self.agents.views()[0]["online"])

    def test_other_certificate_refused_before_sending_the_key(self):
        with mock.patch.object(self.agents, "authenticate", wraps=self.agents.authenticate) as auth:
            with self.assertRaises(ssl.SSLError):
                D.agent_sync(self.url, "dell", KEY, "0" * 64, {})
        auth.assert_not_called()

    def test_certificate_is_kept(self):
        crt = Path(self.tmp.name) / "agent-tls.crt"
        before = crt.read_text()
        D.ensure_agent_tls(Path(self.tmp.name))
        self.assertEqual(crt.read_text(), before)


@unittest.skipUnless(shutil.which("openssl"), "needs the openssl command")
class HostsCli(TempAgents):
    def run_cli(self, cmd, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = D.hosts_cli(cmd, list(args))
        return code, out.getvalue()

    def test_add_list_new_key_remove(self):
        code, out = self.run_cli("add-host", "dell", "3")
        self.assertEqual(code, 0, out)
        key = out.split("(shown only now):")[1].split()[0]
        self.assertTrue(self.agents.authenticate("dell", key))
        self.assertEqual(D.load_agents_config()["dell"]["max_runners"], 3)
        self.assertIn("dell\tmax 3 runners", self.run_cli("list-hosts")[1])
        code, out = self.run_cli("add-host", "dell")                       # new key, same limit
        self.assertIn("New key for host dell (max 3 runners)", out)
        self.assertFalse(self.agents.authenticate("dell", key))
        self.assertEqual(self.run_cli("remove-host", "dell")[0], 0)
        self.assertEqual(D.load_agents_config(), {})

    def test_bad_ids_and_limits(self):
        for args in [("Dell!",), (D.HOST_NAME,), ("local",), ("dell", "99")]:
            self.assertEqual(self.run_cli("add-host", *args)[0], 2, args)
        self.assertEqual(self.run_cli("remove-host", "nope")[0], 1)


if __name__ == "__main__":
    unittest.main()
