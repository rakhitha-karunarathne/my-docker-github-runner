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
            "nokey": {"max_runners": 1},
            "badlimit": {"key_sha256": D.key_hash(KEY), "max_runners": 999, "drain": "yes",
                         "runner_memory": "lots", "runner_cpus": "2"}}}))
        cfg = D.load_agents_config()
        self.assertEqual(sorted(cfg), ["badlimit", "dell"])
        self.assertEqual(cfg["dell"], {"key_sha256": D.key_hash(KEY), "max_runners": 3, "drain": False,
                                       "runner_memory": None, "runner_cpus": None})
        self.assertEqual((cfg["badlimit"]["max_runners"], cfg["badlimit"]["drain"]), (0, False))
        self.assertEqual((cfg["badlimit"]["runner_memory"], cfg["badlimit"]["runner_cpus"]), (None, "2"))

    def test_a_save_with_the_same_time_stamp_is_still_seen(self):
        self.configure(dell=2)
        stamp = self.path.stat().st_mtime_ns
        D.save_agents_config(host_config(dell=2, nuc=1))
        D.os.utime(self.path, ns=(stamp, stamp))             # as if saved in the same tick
        self.assertEqual(sorted(self.agents.config()), ["dell", "nuc"])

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


def starting(name="ldr-r-1", rid="11", stage="creating container", **kw):
    return dict({"name": name, "owner": "o", "repo": "o/r", "runner_id": rid, "stage": stage,
                 "seconds": 5, "stage_seconds": 5, "cancelled": False}, **kw)


class StartProgress(TempAgents):
    """The dispatcher waits for a start as long as it is reported, and has it cleaned up if not."""

    def setUp(self):
        super().setUp()
        self.configure(dell=2)
        self.t = time.time()
        self.agents.sync("dell", {"image": True}, now=self.t)
        self.agents.queue_start("dell", self.start_cmd(), now=self.t)
        self.agents.sync("dell", {"image": True}, now=self.t)

    def view(self, now):
        return self.agents.views(now)[0]

    def report(self, after, **r):
        return self.agents.sync("dell", dict({"image": True}, **r), now=self.t + after)

    def test_reported_start_is_waited_for(self):
        for after in range(5, D.START_MAX_SECONDS, 20):
            self.report(after, starting=[starting()])
            self.agents.expire(self.t + after)
        self.assertFalse(self.agents.to_delete)
        now = self.t + after
        self.assertEqual(self.agents.live_runner_ids("o/r", now), {"11"})
        self.assertEqual((self.view(now)["busy_slots"], self.view(now)["starting"][0]["stage"]), (1, "creating container"))
        self.report(after + 1, containers=[view()], results=[{"name": "ldr-r-1", "ok": True}])
        self.assertEqual((self.view(now)["busy_slots"], self.view(now)["running"]), (1, 1))

    def test_too_long_a_start_is_given_up_and_cleaned_up(self):
        for after in range(5, D.START_MAX_SECONDS + 1, 20):
            self.report(after, starting=[starting()])
        self.agents.expire(self.t + D.START_MAX_SECONDS + 1)
        self.assertEqual(list(self.agents.to_delete), [("o", "o/r", "11")])
        out = self.report(D.START_MAX_SECONDS + 2, starting=[starting()])
        self.assertEqual(out["commands"], [{"op": "kill", "name": "ldr-r-1"}])
        self.assertIn("still starting", D.EVENTS[0]["message"])
        now = self.t + D.START_MAX_SECONDS + 3
        self.report(D.START_MAX_SECONDS + 3, starting=[starting(cancelled=True)])
        self.assertEqual(self.view(now)["busy_slots"], 1)                   # still busy cleaning up
        self.assertEqual(self.agents.live_runner_ids("o/r", now), set())    # but no longer counts for the job

    def test_running_container_is_never_given_up_for_being_slow(self):
        now = self.t + D.START_MAX_SECONDS + 5
        self.report(D.START_MAX_SECONDS + 5, starting=[starting()], containers=[view()])
        self.agents.expire(now)
        self.assertFalse(self.agents.to_delete)

    def test_offline_host_loses_its_start_soon_and_cleans_up_when_back(self):
        self.report(5, starting=[starting()])
        self.agents.expire(self.t + 5 + D.AGENT_OFFLINE_SECONDS - 1)
        self.assertFalse(self.agents.to_delete)
        self.agents.expire(self.t + 5 + D.AGENT_OFFLINE_SECONDS)
        self.assertEqual(list(self.agents.to_delete), [("o", "o/r", "11")])
        self.assertEqual(self.report(500, containers=[view()])["commands"], [{"op": "kill", "name": "ldr-r-1"}])

    def test_kill_is_repeated_until_the_runner_is_gone(self):
        self.agents.queue_kill("dell", "ldr-r-1")
        self.assertEqual(len(self.report(1, containers=[view()])["commands"]), 1)
        self.assertEqual(self.report(2, containers=[view()])["commands"], [])
        again = 2 + D.KILL_AGAIN_SECONDS
        self.assertEqual(self.report(again, containers=[view()])["commands"], [{"op": "kill", "name": "ldr-r-1"}])
        self.assertEqual(self.report(again + 60)["commands"], [])

    def test_restarted_agent_that_lost_a_start(self):
        self.report(5, starting=[starting()])
        out = self.report(10)
        self.assertEqual(out["commands"], [{"op": "kill", "name": "ldr-r-1"}])
        self.assertEqual(list(self.agents.to_delete), [("o", "o/r", "11")])

    def test_start_that_ends_while_docker_is_busy_is_not_lost(self):
        self.report(5, starting=[starting()])
        self.assertEqual(self.report(10, docker=False)["commands"], [])
        self.assertFalse(self.agents.to_delete)
        self.report(15, containers=[view()], results=[{"name": "ldr-r-1", "ok": True}])
        self.assertEqual(self.agents.hosts["dell"].pending, {})

    def test_another_host_is_preferred_after_a_failure(self):
        D.save_agents_config(host_config(dell=4, nuc=1))
        now = time.time()
        self.agents.sync("nuc", {"image": True}, now=now)
        d = bare_dispatcher()
        d.agents = self.agents
        self.agents.sync("dell", {"image": True}, now=now)
        self.assertEqual(d.pick_host("o/r"), "nuc")              # dell is starting one already
        self.agents.sync("dell", {"image": True, "results": [{"name": "ldr-r-1", "ok": False, "error": "x"}]}, now=now)
        self.assertEqual((d.pick_host("o/r"), d.pick_host("o/other")), ("nuc", "dell"))
        self.agents.sync("nuc", {"image": True, "docker": False}, now=now)      # Docker there doesn't answer
        self.assertEqual(d.pick_host("o/r"), "dell")                            # better than nowhere

    def test_moved_runner_is_cleaned_up_only_if_deregistered(self):
        self.report(1, containers=[view()])
        self.agents.hosts["dell"].last_seen = time.time() - 500     # offline
        d = bare_dispatcher()
        d.agents = self.agents
        d.scan_repo = lambda gh, full: [dict(D.job_record(job(), {"id": 1}, full, "o"), local=True, status="queued")]
        for answer, kills in ((False, 0), (True, 1)):
            gh = FakeGH({"/repos/o/r/actions/runners": {"runners": [{"id": 11, "name": "ldr-r-1", "busy": False}]}})
            gh.delete_runner = mock.Mock(return_value=answer)
            d.handle_repo(gh, "o/r")
            self.assertEqual(len(self.agents.hosts["dell"].commands), kills)

    def test_dashboard_shows_and_kills_starts(self):
        now = time.time()
        self.agents.sync("dell", {"image": True, "starting": [starting()],
                                  "containers": [view(status="created"), dict(view("ldr-r-2", rid="12"), job="build", step="Test")]}, now=now)
        d = bare_dispatcher()
        d.agents = self.agents
        d.build_snapshot(0)
        rows = {c["name"]: c for c in d.snapshot["containers"]}
        self.assertEqual((rows["ldr-r-1"]["status"], rows["ldr-r-1"]["stage"]), ("starting", "creating container"))
        self.assertEqual((rows["ldr-r-2"]["job"], rows["ldr-r-2"]["step"]), ("build", "Test"))
        D.json.dumps(d.snapshot)
        self.assertEqual(self.agents.force_kill("ldr-r-1", deque(), "alice")[0], 200)


# --------------------------------------------------------------------------- choosing a host
class PickHost(TempAgents):
    def dispatcher(self, **remote):
        d = bare_dispatcher(repos={"o": ["o/r"]})
        d.agents = self.agents
        self.configure(**{hid: n for hid, (n, _) in remote.items()})
        for hid, (_, vols) in remote.items():
            self.agents.sync(hid, {"image": True, "cache_volumes": vols})
        return d

    def test_no_hosts(self):
        self.assertIsNone(bare_dispatcher().pick_host("o/r"))

    def test_most_free_slots_then_this_machine(self):
        d = self.dispatcher(**{"dell": (2, []), "nuc": (3, [])})
        self.assertEqual(d.pick_host("o/r"), "nuc")
        d = self.dispatcher(**{"dell": (2, []), D.HOST_NAME: (2, [])})
        self.assertEqual(d.pick_host("o/r"), D.HOST_NAME)

    def test_least_loaded_host_comes_first_and_the_cache_breaks_ties(self):
        cached = [D.cache_volume("o/r", "gradle", 0)]
        d = self.dispatcher(dell=(2, cached), nuc=(3, []))
        self.assertEqual(d.pick_host("o/r"), "dell")      # both idle
        self.agents.sync("dell", {"image": True, "cache_volumes": cached, "containers": [view()]})
        self.assertEqual(d.pick_host("o/r"), "nuc")       # 1 of 2 against 0 of 3
        self.agents.sync("nuc", {"image": True, "containers": [view("ldr-r-2"), view("ldr-r-3")]})
        self.assertEqual(d.pick_host("o/r"), "dell")      # 1 of 2 against 2 of 3
        self.agents.sync("dell", {"image": True, "cache_volumes": cached})
        self.agents.sync("nuc", {"image": True})
        self.assertEqual(d.pick_host("o/other"), "nuc")   # most free slots

    def test_full_offline_drained_or_imageless_hosts_get_nothing(self):
        d = self.dispatcher(dell=(1, []))
        self.agents.queue_start("dell", self.start_cmd())              # its one slot is taken
        self.assertIsNone(d.pick_host("o/r"))
        D.save_agents_config(dict(host_config(nuc=2), nuc={**host_config(nuc=2)["nuc"], "drain": True}))
        self.agents.sync("nuc", {"image": True})
        self.assertIsNone(d.pick_host("o/r"))
        D.save_agents_config(host_config(nuc=2))
        self.agents.sync("nuc", {"image": False})
        self.assertIsNone(d.pick_host("o/r"))
        self.agents.hosts["nuc"].last_seen = 0
        self.agents.hosts["nuc"].info["image"] = True
        self.assertIsNone(d.pick_host("o/r"))

    def test_host_with_another_processor_than_the_labels_say_gets_nothing(self):
        d = self.dispatcher(dell=(2, []))
        for arch, labels, wrong in [("aarch64", ["local-docker", "x64"], True), ("aarch64", ["local-docker", "ARM64"], False),
                                    ("x86_64", ["local-docker", "arm64"], True), ("x86_64", ["local-docker", "x64"], False),
                                    ("aarch64", ["local-docker"], False), ("riscv64", ["x64"], False)]:
            with mock.patch.object(D, "RUNNER_LABELS", labels):
                self.agents.sync("dell", {"image": True, "stats": {"arch": arch}})
                self.assertEqual(self.agents.views()[0]["wrong_arch"], wrong, (arch, labels))
                self.assertEqual(d.pick_host("o/r"), None if wrong else "dell")


class RunnerImages(TempAgents):
    """Images per job type and per repo; everything else keeps using the standard image."""
    RULES = [{"repo": "O/R", "type": "backend", "image": "shop-backend"}, {"repo": "o/r", "type": "", "image": "shop"},
             {"repo": "o/x", "type": "special", "image": ""}]

    def setUp(self):
        super().setUp()
        self.configure(big=4, pi=4)
        self.agents.sync("big", {"image": True, "images": {"android": 5, "frontend": 5}})
        self.agents.sync("pi", {"image": True, "images": {"frontend": 5, "Bad Name": 1, "x": "no"}})
        self.d = bare_dispatcher(repos={"o": ["o/r"]})
        self.d.agents = self.agents
        self.gh = FakeGH({"/repos/o/r/actions/runners": {"runners": []}})
        self.gh.repo_fresh = mock.Mock(return_value=(200, {"private": True, "visibility": "private"}))
        self.ids = iter(range(50, 99))
        self.gh.post = mock.Mock(side_effect=lambda p, b: {"runner": {"id": next(self.ids)}, "encoded_jit_config": "J"})

    def jobs(self, *extra, runners=(), rules=()):
        """Handle one queued job per given extra label ("" for none). Returns the jobs."""
        if rules:
            D.update_settings("alice", {"image_rules": list(rules)})
        types = self.agents.job_types("o/r", D.setting("image_rules"))
        out = [D.job_record(dict(job(i, created=iso(time.time() - 50 + i)), labels=["self-hosted", "local-docker"] + ([x] if x else [])),
                            {"id": 1}, "o/r", "o", types) for i, x in enumerate(extra)]
        self.d.scan_repo = lambda gh, full: out
        self.gh.routes["/repos/o/r/actions/runners"] = {"runners": list(runners)}
        self.d.handle_repo(self.gh, "o/r")
        return out

    def starts(self):
        return [(hid, c["image"]) for hid in ("big", "pi") for c in self.agents.hosts[hid].commands if c["op"] == "start"]

    def test_repo_without_images_works_as_before(self):
        j, = self.jobs("")
        self.assertEqual(self.starts(), [("pi", "")] if self.starts()[0][0] == "pi" else [("big", "")])
        self.assertEqual(self.gh.post.call_args.args[1]["labels"], D.RUNNER_LABELS)      # exactly the usual labels
        self.assertEqual((j["phase"], j["local"], j["type"]), ("runner starting", True, ""))
        dk = agent_dk()
        with mock.patch.object(D, "CACHE_PROXY", False):
            D.start_runner(dk, 0, "o", "o/r", "ldr-r-1", "11", "JIT", {}, D.RunnerStart("ldr-r-1", "o", "o/r", "11", ""))
        self.assertEqual(dk.containers.create.call_args.args, (D.RUNNER_IMAGE,))
        self.assertEqual(set(dk.containers.create.call_args.kwargs["volumes"]) - {D.DOCKER_SOCK},
                         {D.cache_volume("o/r", v, 0) for v in D.CACHE_MOUNTS})
        dk.images.get.assert_not_called()

    def test_job_type_picks_image_host_and_label(self):
        self.jobs("android")
        self.assertEqual(self.starts(), [("big", "android")])
        self.assertEqual(self.gh.post.call_args.args[1]["labels"], D.RUNNER_LABELS + ["android"])

    def test_job_with_a_label_nobody_has_an_image_for_is_left_alone(self):
        for labels in ("gpu", "Bad Name"):
            j, = self.jobs(labels)
            self.assertEqual((j["local"], j["phase"], self.starts()), (False, "no image for its labels", []))
        self.assertIsNone(D.job_type(["local-docker", "android", "frontend"], {"android", "frontend"}))

    def test_job_waits_while_the_only_host_with_its_image_is_offline(self):
        self.agents.hosts["big"].last_seen = time.time() - 500
        j, = self.jobs("android")
        self.assertEqual((j["local"], j["phase"], self.starts()), (True, "no online host has the android image", []))

    def test_rules_per_repo(self):
        for full, jtype, image in [("o/r", "backend", "shop-backend"), ("o/r", "", "shop"), ("o/r", "frontend", "frontend"),
                                   ("o/x", "special", ""), ("o/x", "", ""), ("o/other", "", ""), ("o/other", "backend", "backend")]:
            self.assertEqual(D.image_for(full, jtype, self.RULES), image, (full, jtype))
        self.agents.sync("pi", {"image": True, "images": {"shop-backend": 1, "shop": 1}})
        self.jobs("backend", "", rules=self.RULES)
        self.assertEqual(self.starts(), [("pi", "shop-backend"), ("pi", "shop")])
        self.assertEqual([c.args[1]["labels"][len(D.RUNNER_LABELS):] for c in self.gh.post.call_args_list], [["backend"], []])

    def test_free_runners_are_matched_by_label(self):
        def free(rid, *extra):
            return {"id": rid, "name": f"ldr-r-{rid}", "busy": False, "labels": [{"name": n} for n in D.RUNNER_LABELS + list(extra)]}
        self.agents.sync("pi", {"image": True, "images": {"frontend": 1}, "containers": [view(rid="7"), view("ldr-r-2", rid="8")]})
        # a free frontend runner doesn't hide the waiting android job
        a, b = self.jobs("android", "frontend", runners=[free(7, "frontend")])
        self.assertEqual(self.starts(), [("big", "android")])
        # an untyped job uses the untyped runner, so the typed one is left for its own job
        base = [{"id": 1, "labels": ["local-docker"]}, {"id": 2, "labels": ["local-docker", "frontend"]}]
        self.assertEqual(D.uncovered(base, [free(7, "frontend"), free(8)]), [])
        self.assertEqual([j["id"] for j in D.uncovered(base, [free(7, "frontend")])], [1])

    def test_invalid_rules_are_refused(self):
        ok = {"repo": "o/r", "type": "backend", "image": "x"}
        for bad in ["x", [1], [dict(ok, repo="nope")], [dict(ok, image="a b")], [dict(ok, type="../x")], [ok, dict(ok, repo="O/R")],
                    [dict(ok, type="local-docker")], [dict(ok, repo=f"o/r{i}") for i in range(D.MAX_IMAGE_RULES + 1)]]:
            self.assertEqual(D.update_settings("alice", {"image_rules": bad})[0], 400, bad)
        self.assertEqual(D.update_settings("alice", {"image_rules": [ok]})[0], 200)
        self.assertEqual(D.setting("image_rules"), [ok])
        self.assertEqual(D.update_settings("alice", {"image_rules": None})[0], 200)
        self.assertEqual(D.setting("image_rules"), [])

    def test_host_without_the_standard_image_takes_only_jobs_for_its_others(self):
        self.agents.started_at = 0                      # long ago: hosts had time to connect
        self.agents.sync("big", {"image": False, "images": {"android": 5}})
        self.agents.hosts["pi"].last_seen = 0
        plain, android = self.jobs("", "android")
        self.assertEqual((plain["phase"], android["phase"]), ("no online host has the standard image", "runner starting"))
        self.agents.hosts["big"].last_seen = 0
        self.assertEqual(self.jobs("")[0]["phase"], "waiting for free slot")      # every host is offline

    def test_agent_runs_without_the_standard_image_if_it_has_another(self):
        here = {"gh-runner-android:latest"}
        dk = agent_dk()

        def get(ref):
            if ref not in here:
                raise D.docker.errors.ImageNotFound(ref)
            return mock.Mock(labels={}, attrs={"Created": "2026-12-25T10:00:00Z"})
        dk.images.get.side_effect = get
        folder = Path(self.tmp.name)
        for f in ("agent.key", "dispatcher.crt"):
            (folder / f).write_text("x", encoding="ascii")

        class Started(Exception):
            pass
        with mock.patch.object(D, "RUNNER_IMAGES", ["backend", "android"]), \
             mock.patch.multiple(D, DISPATCHER_URL="https://d:8443", HOST_NAME="amd", AGENT_KEY_FILE=folder / "agent.key",
                                 AGENT_CERT_FILE=folder / "dispatcher.crt", cert_fingerprint=lambda pem: "f"), \
             mock.patch.object(D.docker, "from_env", return_value=dk), mock.patch.object(D.os, "stat"), \
             mock.patch.object(D, "AgentState", side_effect=Started):
            self.assertEqual(list(D.own_images(dk)), ["android"])
            with self.assertRaises(Started):            # past the check of the images
                D.run_agent()
            here.clear()
            self.assertEqual(D.run_agent(), 1)

    def test_a_busy_docker_is_not_a_missing_image(self):
        dk = agent_dk()
        dk.images.get.side_effect = D.docker.errors.ImageNotFound("x")
        self.assertFalse(D.look_at_docker(dk, D.AgentState(), time.time())["image"])
        dk.images.get.side_effect = OSError("timed out")
        with self.assertRaises(OSError):                # agent_step then reports what was last seen
            D.look_at_docker(dk, D.AgentState(), time.time())

    def test_agent_uses_only_its_own_images(self):
        s, dk = D.AgentState(), agent_dk()
        dk.images.get.return_value = mock.Mock(labels={D.SKIP_CACHES_LABEL: "android-sdk"}, attrs={"Created": "2026-12-25T10:00:00.1Z"})
        with mock.patch.object(D, "RUNNER_IMAGES", ["backend"]):
            for image in ("ubuntu:latest", "frontend", 5, None):
                D.run_agent_command(dk, 0, dict(SlowStarts.CMD, image=image), s)
                self.assertIn("no image", s.results.pop()["error"])
            D.run_agent_command(dk, 0, dict(SlowStarts.CMD, image="backend"), s)
            finish_starts(s)
            self.assertEqual(D.images_here(dk), ({"backend": 1798192800.0}, {}))
        self.assertEqual(dk.containers.create.call_args.args, ("gh-runner-backend:latest",))
        vols = dk.containers.create.call_args.kwargs["volumes"]
        self.assertIn(D.cache_volume("o/r", "gradle", 0), vols)
        self.assertFalse([v for v in vols if "android-sdk" in v])

    def test_sdk_cache_is_not_shared_between_images(self):
        dk = agent_dk()
        dk.images.get.return_value = mock.Mock(labels={})
        D.start_runner(dk, 0, "o", "o/r", "ldr-r-1", "11", "JIT", {}, D.RunnerStart("ldr-r-1", "o", "o/r", "11", "android"))
        vols = dk.containers.create.call_args.kwargs["volumes"]
        self.assertIn(D.cache_volume("o/r", "android-sdk-android", 0), vols)
        self.assertNotIn(D.cache_volume("o/r", "android-sdk", 0), vols)

    def test_image_with_its_own_limit_per_host(self):
        self.agents.sync("big", {"image": True, "images": {"emu": 5, "frontend": 5}, "image_max": {"emu": 1, "Bad Name": 1, "x": "1"}})
        a, b, c = self.jobs("emu", "emu", "frontend")
        self.assertEqual(self.starts().count(("big", "emu")), 1)             # one start under way is enough
        self.assertEqual((a["phase"], b["phase"], c["phase"]), ("runner starting", "waiting for free slot", "runner starting"))
        # also once it runs, and free again when it is gone
        self.agents.hosts["big"].pending.clear()
        for containers, host in [([dict(view(), image="emu")], None), ([dict(view(), image="frontend")], "big"),
                                 ([dict(view(status="exited"), image="emu")], "big")]:
            self.agents.sync("big", {"image": True, "images": {"emu": 5}, "image_max": {"emu": 1}, "containers": containers})
            self.assertEqual(self.d.pick_host("o/r", "emu"), host, containers)

    KVM_LABELS = {D.KVM_LABEL: "true", D.MIN_MEMORY_LABEL: "8g", D.MIN_CPUS_LABEL: "4", D.MAX_RUNNERS_LABEL: "1",
                  D.NO_GATEWAY_LABEL: "true", D.SKIP_CACHES_LABEL: "android-sdk"}

    def start_emulator_runner(self, labels, **limits):
        dk = agent_dk()
        dk.images.get.return_value = mock.Mock(labels=labels)
        dk.containers.create.return_value.wait.return_value = {"StatusCode": 0}
        proxy = {"url": "http://p:3128", "ip": "172.17.0.9", "image": "p", "gateway": True}
        with mock.patch.object(D, "cache_proxy", return_value=proxy), mock.patch.object(D.os, "cpu_count", return_value=8), \
                mock.patch.object(D, "route_via_gateway") as route:
            D.start_runner(dk, 0, "o", "o/r", "ldr-r-1", "11", "JIT", limits, D.RunnerStart("ldr-r-1", "o", "o/r", "11", "emu"))
        self.creates = dk.containers.create.call_args_list
        return self.creates[0].kwargs, route

    def test_only_an_image_that_needs_kvm_gets_it(self):
        kw, route = self.start_emulator_runner(self.KVM_LABELS, mem_limit="4g", nano_cpus=2 * 10 ** 9)
        self.assertEqual(kw["devices"], ["/dev/kvm:/dev/kvm:rwm"])
        self.assertEqual((kw["mem_limit"], kw["nano_cpus"]), ("8g", 4 * 10 ** 9))
        self.assertIn("LDR_PROXY", kw["environment"])
        self.assertNotIn("LDR_GATEWAY", kw["environment"])
        route.assert_not_called()
        self.assertNotIn("privileged", kw)
        self.assertNotIn("cap_add", kw)
        helper, = self.creates[1:]                        # gives the emulator's modem its IPv6 address
        self.assertEqual(helper.kwargs["cap_add"], ["NET_ADMIN"])
        self.assertTrue(helper.kwargs["network_mode"].startswith("container:"))
        kw, route = self.start_emulator_runner({}, mem_limit="4g")
        self.assertNotIn("devices", kw)
        self.assertEqual(len(self.creates), 1)
        self.assertEqual(kw["mem_limit"], "4g")
        route.assert_called_once()

    def test_limits_are_only_ever_raised(self):
        needs = D.ImageNeeds(self.KVM_LABELS)
        with mock.patch.object(D.os, "cpu_count", return_value=2):
            self.assertEqual(needs.raise_limits({"mem_limit": "16g", "nano_cpus": 10 ** 9}), {"mem_limit": "16g", "nano_cpus": 2 * 10 ** 9})
        self.assertEqual(needs.raise_limits({}), {})                         # no limit stays no limit
        odd = D.ImageNeeds({D.MIN_MEMORY_LABEL: "lots", D.MIN_CPUS_LABEL: "x", D.MAX_RUNNERS_LABEL: "-1", D.KVM_LABEL: "no"})
        self.assertEqual((odd.raise_limits({"mem_limit": "1g", "nano_cpus": 5}), odd.max_runners, odd.kvm),
                         ({"mem_limit": "1g", "nano_cpus": 5}, 0, False))

    def test_image_that_needs_kvm_is_offered_only_where_it_works(self):
        dk = agent_dk()
        dk.images.get.return_value = mock.Mock(labels=self.KVM_LABELS, attrs={"Created": "2026-12-25T10:00:00.1Z"})
        with mock.patch.object(D, "RUNNER_IMAGES", ["emu"]):
            self.assertEqual(D.images_here(dk, lambda ref: False), ({}, {}))
            self.assertEqual(D.images_here(dk, lambda ref: True), ({"emu": 1798192800.0}, {"emu": 1}))

    def test_agent_loads_the_kvm_module_once(self):
        loaded, runs, made = [], [], []

        def create(image, entrypoint, **kw):
            runs.append(kw)
            c = mock.Mock()
            c.wait.return_value = {"StatusCode": 0}
            made.append(c)
            if "modprobe" in entrypoint[-1]:
                loaded.append(kw["cap_add"])
            elif not loaded:
                c.start.side_effect = RuntimeError("no such file: /dev/kvm")
            return c
        s, dk = D.AgentState(), mock.Mock()
        dk.containers.create.side_effect = create
        s.start_client = lambda: dk
        s.kvm_ready("emu")                                # checks in the background
        for _ in range(500):
            if s.kvm:
                break
            time.sleep(0.01)
        self.assertTrue(s.kvm_ready("emu"))
        self.assertEqual((loaded, len(runs)), ([["SYS_MODULE"]], 3))
        self.assertFalse([kw for kw in runs if kw.get("privileged")])
        for c in made:
            c.remove.assert_called_once()                 # also the one that couldn't start

    def test_host_without_kvm_is_checked_again_later(self):
        s, dk = D.AgentState(), mock.Mock()
        dk.containers.create.return_value.wait.return_value = {"StatusCode": 1}
        dk.containers.create.return_value.logs.return_value = b"Permission denied"
        s.start_client = lambda: dk
        with self.assertLogs(D.log, "WARNING"):
            s.check_kvm("emu")
        s.kvm_next = time.time() + 50
        with mock.patch.object(D.threading, "Thread") as th:
            self.assertFalse(s.kvm_ready("emu"))
            th.assert_not_called()
            s.kvm_next = 0
            s.kvm_ready("emu")
            th.assert_called_once()

    def test_failed_start_without_kvm_checks_it_again(self):
        s, dk = D.AgentState(), agent_dk()
        s.kvm, s.kvm_next = True, time.time() + 500
        dk.images.get.return_value = mock.Mock(labels=self.KVM_LABELS)
        dk.containers.create.return_value.start.side_effect = RuntimeError('error gathering device information "/dev/kvm"')
        with mock.patch.object(D, "RUNNER_IMAGES", ["emu"]):
            D.run_agent_command(dk, 0, dict(SlowStarts.CMD, image="emu"), s)
            finish_starts(s)
        self.assertEqual((s.kvm, s.kvm_next), (False, 0.0))

    def test_bad_runner_images_setting(self):
        with mock.patch.object(D, "RUNNER_IMAGES", ["ok", "no/pe", "x64"]):
            self.assertEqual(len(D.image_problems()), 2)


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

    def test_jobs_are_spread_over_the_hosts(self):
        self.configure(**{"dell": 2, D.HOST_NAME: 1})
        self.agents.sync("dell", {"image": True})
        self.agents.sync(D.HOST_NAME, {"image": True})
        d, gh, queued = self.setup_repo(n_queued=4)
        d.spawn.side_effect = lambda gh, full, host, jtype, image: (
            self.agents.queue_start(host, self.start_cmd(f"ldr-r-{host}-{time.time()}-{d.spawn.call_count}")), True)[1]
        self.assertEqual(d.handle_repo(gh, "o/r"), 3)
        # no cache anywhere: the host with the most free slots first
        self.assertEqual([c.args[2] for c in d.spawn.call_args_list], ["dell", D.HOST_NAME, "dell"])
        self.assertEqual([j["phase"] for j in queued], ["runner starting"] * 3 + ["waiting for free slot"])

    def test_registration_of_runner_on_online_host_is_kept(self):
        self.configure(dell=2)
        self.agents.sync("dell", {"containers": [view(rid="555")]})
        d, gh, _ = self.setup_repo(1, runners=[{"id": 555, "name": "ldr-r-x", "busy": False},
                                               {"id": 556, "name": "ldr-r-y", "busy": False}])
        d.handle_repo(gh, "o/r")
        self.assertEqual(gh.deleted, [("o/r", 556)])

    def test_runner_on_vanished_host_is_replaced(self):
        self.configure(dell=2, nuc=2)
        self.agents.sync("dell", {"containers": [view(rid="555")]}, now=time.time() - D.AGENT_OFFLINE_SECONDS - 5)
        self.agents.sync("nuc", {"image": True})
        d, gh, queued = self.setup_repo(1, runners=[{"id": 555, "name": "ldr-r-x", "busy": False}])
        d.spawn.side_effect = lambda gh, full, host, jtype, image: (self.agents.queue_start(host, self.start_cmd()), True)[1]
        self.assertEqual(d.handle_repo(gh, "o/r"), 1)
        self.assertEqual(gh.deleted, [("o/r", 555)])                      # its idle registration goes
        self.assertEqual(d.spawn.call_args.args[2], "nuc")                # and the job starts elsewhere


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
        with mock.patch.object(D, "GitHub", return_value=gh):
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
        self.assertEqual(D.update_host("alice", {"host": "dell", "runner_memory": "6G", "runner_cpus": ""})[0], 200)
        self.assertEqual((D.load_agents_config()["dell"]["runner_memory"], D.load_agents_config()["dell"]["runner_cpus"]),
                         ("6g", ""))
        self.assertEqual(D.update_host("alice", {"host": "dell", "runner_memory": None})[0], 200)
        self.assertIsNone(D.load_agents_config()["dell"]["runner_memory"])
        for bad in [{"host": "dell"}, {"host": "dell", "max_runners": -1}, {"host": "dell", "max_runners": None},
                    {"host": "dell", "runner_cpus": "two"}, {"host": "dell", "drain": "yes"},
                    {"host": "dell", "key_sha256": "0" * 64}]:
            self.assertEqual(D.update_host("alice", bad)[0], 400, bad)
        self.assertEqual(D.update_host("alice", {"host": "nope", "drain": True})[0], 404)


@unittest.skipUnless(shutil.which("openssl"), "needs the openssl command")
class ManageHosts(TempAgents):
    def do(self, action, host, **kw):
        return D.update_host("alice", dict({"host": host, "action": action}, **kw), self.agents)

    def test_add_new_key_remove(self):
        code, out = self.do("add", "opi2", max_runners=3)
        self.assertEqual(code, 200, out)
        setup = out["setup"]
        self.assertTrue(self.agents.authenticate("opi2", setup["key"]))
        self.assertIn("HOST_NAME=opi2\n", setup["env"])
        self.assertIn("COMPOSE_PROFILES=agent\n", setup["env"])
        self.assertEqual(D.cert_fingerprint(setup["certificate"]), setup["sha256"])
        self.assertNotIn(setup["key"], self.path.read_text())             # only its hash is stored
        self.assertNotIn(setup["key"], " ".join(ev["message"] for ev in D.EVENTS))
        self.assertEqual(self.do("add", "opi2")[0], 400)                   # exists already
        code, again = self.do("new-key", "opi2")
        self.assertFalse(self.agents.authenticate("opi2", setup["key"]))
        self.assertTrue(self.agents.authenticate("opi2", again["setup"]["key"]))
        self.assertEqual(D.load_agents_config()["opi2"]["max_runners"], 3)
        self.agents.queue_start("opi2", self.start_cmd())
        self.assertEqual(self.do("remove", "opi2")[0], 200)
        self.assertEqual((D.load_agents_config(), self.agents.hosts), ({}, {}))
        self.assertEqual(list(self.agents.to_delete), [("o", "o/r", "11")])

    def test_refusals(self):
        self.assertEqual(self.do("add", "Bad Name")[0], 400)
        self.assertEqual(self.do("add", "opi2", max_runners=99)[0], 400)
        self.assertEqual(self.do("format", "opi2")[0], 400)
        self.assertEqual(self.do("remove", "opi2")[0], 404)
        D.ensure_agent_tls()
        with mock.patch.object(D, "LOCAL_AGENT_DIR", Path(self.tmp.name) / "local"):
            D.ensure_local_agent()
        for action in ("remove", "new-key", "add"):
            self.assertEqual(self.do(action, D.HOST_NAME)[0], 400)         # the dispatcher manages it itself


@unittest.skipUnless(shutil.which("openssl"), "needs the openssl command")
class LocalAgent(TempAgents):
    """The dispatcher sets up the agent on its own machine."""

    def setUp(self):
        super().setUp()
        self.dir = Path(self.tmp.name) / "local"
        p = mock.patch.object(D, "LOCAL_AGENT_DIR", self.dir)
        p.start()
        self.addCleanup(p.stop)

    def key(self):
        return (self.dir / "agent.key").read_text().strip()

    def test_first_start_adds_it_and_later_starts_keep_it(self):
        D.ensure_local_agent()
        key = self.key()
        self.assertTrue(self.agents.authenticate(D.HOST_NAME, key))
        self.assertEqual(D.load_agents_config()[D.HOST_NAME]["max_runners"], D.MAX_RUNNERS)
        self.assertEqual((self.dir / "dispatcher.crt").read_text(), (Path(self.tmp.name) / "agent-tls.crt").read_text())
        D.update_host("alice", {"host": D.HOST_NAME, "max_runners": 1})
        D.ensure_local_agent()
        self.assertEqual((self.key(), D.load_agents_config()[D.HOST_NAME]["max_runners"]), (key, 1))

    def test_limit_set_in_the_dashboard_before_is_kept(self):
        self.configure(dell=2)
        D.save_settings({"max_runners": 7})
        D.ensure_local_agent()
        cfg = D.load_agents_config()
        self.assertEqual((cfg[D.HOST_NAME]["max_runners"], cfg["dell"]["max_runners"]), (7, 2))

    def test_lost_key_is_replaced_and_the_limit_kept(self):
        D.ensure_local_agent()
        D.update_host("alice", {"host": D.HOST_NAME, "max_runners": 1})
        (self.dir / "agent.key").unlink()
        D.ensure_local_agent()
        self.assertTrue(self.agents.authenticate(D.HOST_NAME, self.key()))
        self.assertEqual(D.load_agents_config()[D.HOST_NAME]["max_runners"], 1)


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


def finish_starts(s):
    for _ in range(500):
        if not s.starts:
            return
        time.sleep(0.01)
    raise AssertionError("start still under way")


class AgentCommands(unittest.TestCase):
    def test_start_runs_the_container_here(self):
        dk, s = agent_dk(), D.AgentState()
        with mock.patch.object(D, "start_runner") as start:
            D.run_agent_command(dk, 0, {"op": "start", "name": "ldr-r-1", "owner": "o", "repo": "o/r",
                                        "runner_id": "11", "jit": "JIT",
                                        "limits": {"mem_limit": "4g", "nano_cpus": 2_000_000_000,
                                                   "privileged": True}}, s)
            finish_starts(s)
        self.assertEqual(start.call_args.args[:8], (dk, 0, "o", "o/r", "ldr-r-1", "11", "JIT",
                                                    {"mem_limit": "4g", "nano_cpus": 2_000_000_000}))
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
            finish_starts(s)
        self.assertEqual(s.results, [{"name": "ldr-r-1", "ok": False, "error": "waiting for Docker: no space"}])

    def test_kill(self):
        c, s = container(), D.AgentState()
        with mock.patch.object(D, "kill_container") as kill:
            D.run_agent_command(agent_dk([c]), 0, {"op": "kill", "name": "ldr-r-1"}, s)
        kill.assert_called_once_with(c)
        self.assertEqual(s.removed, [{"name": "ldr-r-1"}])


class SlowStarts(unittest.TestCase):
    """Starts that take long, fail half-way or aren't wanted any more."""
    CMD = {"op": "start", "name": "ldr-r-1", "owner": "o", "repo": "o/r", "runner_id": "11", "jit": "JIT"}

    def setUp(self):
        self.s, self.dk = D.AgentState(), agent_dk()
        self.c = container()
        self.created, self.go = threading.Event(), threading.Event()
        self.addCleanup(self.go.set)

        def create(*a, **kw):
            self.created.set()
            self.go.wait(5)
            return self.c
        self.dk.containers.create.side_effect = create

    def found(self, dk=None):
        """From now on Docker finds the container by name (there is no caching proxy)."""
        (dk or self.dk).containers.get.side_effect = lambda n: self.c if n == "ldr-r-1" else mock.Mock(status="exited")

    def step(self, resp=None):
        sent = []
        with mock.patch.object(D, "AGENT_HEARTBEAT_FILE", Path(tempfile.gettempdir()) / "ldr-test-heartbeat"):
            D.agent_step(self.dk, 0, lambda r: sent.append(r) or resp or {}, self.s)
        return sent[0]

    def test_agent_keeps_reporting_during_a_start(self):
        D.run_agent_command(self.dk, 0, self.CMD, self.s)
        self.assertTrue(self.created.wait(5))
        r = self.step()
        self.assertEqual([(x["name"], x["stage"], x["cancelled"]) for x in r["starting"]],
                         [("ldr-r-1", "creating container and filling new caches", False)])
        self.assertEqual(r["results"], [])
        self.go.set()
        finish_starts(self.s)
        self.c.start.assert_called_once_with()
        r = self.step()
        self.assertEqual((r["starting"], r["results"]), ([], [{"name": "ldr-r-1", "ok": True}]))
        self.assertEqual(self.step()["results"], [])                    # reported once

    def test_cancelled_start_leaves_nothing_behind(self):
        D.run_agent_command(self.dk, 0, self.CMD, self.s)
        self.assertTrue(self.created.wait(5))
        self.found()
        D.run_agent_command(self.dk, 0, {"op": "kill", "name": "ldr-r-1"}, self.s)
        self.assertTrue(self.step()["starting"][0]["cancelled"])
        self.go.set()
        finish_starts(self.s)
        self.c.start.assert_not_called()
        self.c.remove.assert_called_with(force=True)
        self.dk.volumes.get.assert_not_called()         # creating it was finished, so the caches are complete
        self.assertFalse(self.s.results[0]["ok"])

    def test_failed_create_removes_container_and_half_filled_caches(self):
        full = D.cache_volume("o/r", "gradle", 0)
        old = mock.Mock()
        old.name = full
        self.dk.volumes.list.return_value = [old]
        self.dk.containers.create.side_effect = TimeoutError("Read timed out.")
        self.found()
        D.run_agent_command(self.dk, 0, self.CMD, self.s)
        finish_starts(self.s)
        self.c.remove.assert_called_with(force=True)
        gone = {c.args[0] for c in self.dk.volumes.get.call_args_list}
        self.assertEqual(gone, {D.cache_volume("o/r", v, 0) for v in D.CACHE_MOUNTS} - {full})
        self.assertIn("Read timed out", self.s.results[0]["error"])

    def test_container_that_docker_makes_after_the_failure_is_removed(self):
        self.dk.containers.create.side_effect = TimeoutError("Read timed out.")
        D.run_agent_command(self.dk, 0, self.CMD, self.s)
        finish_starts(self.s)
        late = container(status="running")
        self.dk.containers.list.side_effect = lambda all=True, filters=None: [late]
        with mock.patch.object(D, "kill_container") as kill:
            self.assertEqual(self.step()["containers"], [])
        kill.assert_called_once_with(late)

    def test_slow_container_is_not_mistaken_for_a_leftover(self):
        D.run_agent_command(self.dk, 0, self.CMD, self.s)
        self.assertTrue(self.created.wait(5))
        slow = container(status="created", created=time.time() - 300)
        self.dk.containers.list.side_effect = lambda all=True, filters=None: [slow] if all else []
        with mock.patch.object(D, "kill_container") as kill:
            self.step()
        kill.assert_not_called()

    def test_starts_of_one_repo_get_different_cache_slots(self):
        for n in (1, 2):
            D.run_agent_command(self.dk, 0, dict(self.CMD, name=f"ldr-r-{n}"), self.s)
        for _ in range(500):
            if self.dk.containers.create.call_count == 2:
                break
            time.sleep(0.01)
        slots = {c.kwargs["labels"][D.L_CACHE_SLOT] for c in self.dk.containers.create.call_args_list}
        self.assertEqual(slots, {"0", "1"})

    def test_repo_that_is_not_private_any_more_cancels_its_start(self):
        D.run_agent_command(self.dk, 0, self.CMD, self.s)
        self.assertTrue(self.created.wait(5))
        self.step({"revoked": ["o/r"]})
        self.assertIn("not private", self.s.starts["ldr-r-1"].cancelled)

    def test_busy_docker_does_not_stop_reports(self):
        live = container("ldr-r-live")
        self.dk.containers.list.side_effect = lambda all=True, filters=None: [live]
        self.assertTrue(self.step()["docker"])
        self.dk.containers.list.side_effect = TimeoutError("busy")
        self.s.results = [{"name": "ldr-r-2", "ok": True}]
        r = self.step()
        self.assertEqual((r["docker"], [c["name"] for c in r["containers"]], r["results"]), (False, ["ldr-r-live"], []))
        self.assertEqual(len(self.s.results), 1)        # kept until its container can be reported


class RunnerProgress(unittest.TestCase):
    def test_job_and_step_from_the_runners_output(self):
        c, seen = container(), {}
        c.logs.return_value = b"caching proxy: http://172.17.0.2:3128\n"
        self.assertEqual(D.runner_progress(c, seen)["stage"], "setting up")
        c.logs.assert_called_with()
        c.logs.return_value = b"\xe2\x88\x9a Connected to GitHub\n\n2026-12-25 00:37:29Z: Listening for Jobs\n"
        self.assertEqual(D.runner_progress(c, seen)["stage"], "waiting for a job")
        self.assertIn("since", c.logs.call_args.kwargs)         # only what is new
        c.logs.return_value = (b"2026-12-25 00:37:33Z: Running job: build (x64)\n"
                               b"[WORKER 2026-12-25 00:37:40Z INFO StepsRunner] Processing step: DisplayName='Run it's'\n")
        p = D.runner_progress(c, seen)
        self.assertEqual((p["stage"], p["job"], p["step"]), ("running job", "build (x64)", "Run it's"))
        c.logs.side_effect = TimeoutError("busy")               # keeps what is known
        self.assertEqual(D.runner_progress(c, seen)["step"], "Run it's")


class JobLeftovers(unittest.TestCase):
    """Containers that jobs made, on a fake Docker that filters by label as the real one does."""
    LIVE, GONE = "a" * 12, "b" * 12

    def setUp(self):
        self.all, self.nets, self.policy = [], [], {}
        self.dk = mock.Mock()
        self.dk.api.containers.side_effect = self.containers
        self.dk.api.networks.side_effect = lambda filters: self.match(self.nets, filters["label"])
        self.dk.containers.get.side_effect = self.get
        self.dk.api.remove_network.side_effect = lambda i: self.nets.remove(next(n for n in self.nets if n["Id"] == i))

    @staticmethod
    def match(items, label):
        k, _, v = label.partition("=")
        return [x for x in items if k in x["Labels"] and (not v or x["Labels"][k] == v)]

    def containers(self, all=True, filters=None):
        if "network" in filters:
            return [c for c in self.all if c["net"] == filters["network"]]
        return self.match(self.all, filters["label"])

    def get(self, cid):
        box = mock.Mock(attrs={"HostConfig": {"RestartPolicy": {"Name": self.policy.get(cid, "no")}}})

        def remove(force, v):
            self.assertTrue(force and v)
            self.all = [c for c in self.all if c["Id"] != cid]
        box.remove.side_effect = remove
        return box

    def add(self, name, created=100, state="running", net="", policy="no", **labels):
        cid = (name if len(name) == 12 else name.ljust(12, "_")) + "0" * 52
        self.all.append({"Id": cid, "Names": ["/" + name], "Created": created, "State": state, "Image": "x",
                         "net": net, "Labels": {k.replace("__", "."): v for k, v in labels.items()}})
        self.policy[cid] = policy

    def runner(self, cid, **kw):
        self.add(cid, **kw)
        self.all[-1]["Labels"][D.L_APP] = "ldr"

    def made(self, name, of=None, folder=None, keep=False, **kw):
        self.add(name, **kw)
        lb = self.all[-1]["Labels"]
        lb.update({D.L_JOB_OF: of} if of else {})
        lb.update({D.L_COMPOSE_DIR: folder, D.L_COMPOSE_PROJECT: "p"} if folder else {})
        lb.update({D.KEEP_LABEL: "true"} if keep else {})

    def clean(self):
        D.clean_job_leftovers(self.dk)
        return sorted(c["Names"][0][1:] for c in self.all if D.L_APP not in c["Labels"])

    def test_labelled_containers_go_with_their_runner(self):
        self.runner(self.LIVE)
        self.made("busy", of=self.LIVE)
        self.made("left", of=self.GONE)
        self.add("users-own")
        self.assertEqual(self.clean(), ["busy", "users-own"])

    def test_finished_runner_counts_as_gone(self):
        self.runner(self.LIVE, state="exited")
        self.made("left", of=self.LIVE)
        self.assertEqual(self.clean(), [])

    def test_compose_of_a_job_goes_when_no_runner_is_as_old(self):
        self.runner(self.LIVE, created=200)
        self.made("old", folder="/home/runner/_work/r/r", created=150)
        self.made("same", folder="/home/runner/_work/r/r", created=200)
        self.made("newer", folder="/home/runner/_work/r/r", created=250)
        self.made("own", folder="D:\\dev\\app", created=150)
        self.made("alike", folder="/home/runner/_workshop", created=150)
        self.assertEqual(self.clean(), ["alike", "newer", "own", "same"])

    def test_deployed_and_kept_containers_stay(self):
        self.made("a", of=self.GONE, policy="unless-stopped")
        self.made("b", folder="/home/runner/_work/r/r", policy="always")
        self.made("c", of=self.GONE, keep=True)
        self.made("d", of=self.GONE, policy="on-failure")
        self.assertEqual(self.clean(), ["a", "b", "c"])

    def test_networks(self):
        self.runner(self.LIVE, created=200)
        self.nets = [{"Id": i, "Name": i, "Labels": lb} for i, lb in [
            ("live", {D.L_JOB_OF: self.LIVE}), ("gone", {D.L_JOB_OF: self.GONE}),
            ("in-use", {D.L_JOB_OF: self.GONE}), ("compose", {D.L_COMPOSE_PROJECT: "p"}),
            ("other", {D.L_COMPOSE_PROJECT: "q"})]]
        self.made("kept", of=self.GONE, net="in-use", policy="always")
        self.made("web", folder="/home/runner/_work/r/r", net="compose")
        self.clean()
        self.assertEqual([n["Id"] for n in self.nets], ["live", "in-use", "other"])

    def test_runners_are_listed_last(self):
        """Else a runner that starts in between, and its job's container, would look left over."""
        self.clean()
        asked = [c.kwargs["filters"]["label"] for c in self.dk.api.containers.call_args_list]
        self.assertEqual(asked, [D.L_JOB_OF, D.L_COMPOSE_DIR, D.L_APP])

    def test_docker_trouble_is_not_fatal(self):
        self.dk.api.containers.side_effect = OSError("busy")
        with self.assertLogs("dispatcher", "WARNING"):
            D.clean_job_leftovers(self.dk)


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
        self.agents.sync("dell", {"containers": [], "answers": [{"id": "other", "status": 200, "body": {}}]})
        self.assertTrue(t.is_alive())                          # an unknown id doesn't answer it
        self.agents.sync("dell", {"containers": [], "answers": [
            {"id": cmd["id"], "status": 200, "body": {"files": 3}}]})
        t.join(5)
        self.assertEqual(out, [(200, {"files": 3})])
        self.assertEqual(self.agents.hosts["dell"].waiting, {})

    def test_unreadable_answer_is_a_502(self):
        t, out = self.ask("GET", "/v1/status")
        cid = self.agents.sync("dell", {"containers": []})["commands"][0]["id"]
        self.agents.sync("dell", {"containers": [], "answers": [{"id": cid, "status": "ok", "body": []}]})
        t.join(5)
        self.assertEqual(out[0][0], 502)

    def test_no_answer_in_time_is_a_504_and_the_call_is_dropped(self):
        code, out = self.agents.cache_request("dell", "GET", "/v1/status", timeout=0.05)
        self.assertEqual(code, 504)
        h = self.agents.hosts["dell"]
        self.assertEqual((h.commands, h.waiting), ([], {}))   # not sent later either

    def test_too_many_waiting_calls_are_refused(self):
        with mock.patch.object(D, "RELAY_MAX_WAITING", 1):
            t, out = self.ask("GET", "/v1/status")
            code, msg = self.agents.cache_request("dell", "GET", "/v1/status")
            self.assertEqual(code, 429)
            cid = self.agents.sync("dell", {"containers": []})["commands"][0]["id"]
            self.agents.sync("dell", {"containers": [], "answers": [{"id": cid, "status": 200, "body": {}}]})
            t.join(5)
        self.assertEqual(out, [(200, {})])

    def test_cleanup_waits_longer(self):
        with mock.patch.object(threading.Event, "wait", return_value=False) as wait:
            self.agents.cache_request("dell", "POST", "/v1/cleanup", {"older_than_days": 3})
            self.assertEqual(wait.call_args[0][0], D.RELAY_CLEANUP_SECONDS)
            self.agents.cache_request("dell", "GET", "/v1/status")
            self.assertEqual(wait.call_args[0][0], D.RELAY_SECONDS)

    def test_change_cache_on_another_host_is_logged_with_its_name(self):
        with mock.patch.object(self.agents, "cache_request", return_value=(200, {"files": 2, "bytes": 0})) as req, \
             mock.patch.object(D, "add_event") as event:
            self.assertEqual(D.change_cache("admin", "cleanup", {"older_than_days": 3}, "dell", self.agents)[0], 200)
        req.assert_called_once_with("dell", "POST", "/v1/cleanup", {"older_than_days": 3})
        self.assertIn("on dell", event.call_args[0][2])

    def test_bad_or_missing_host(self):
        self.assertEqual(D.host_cache_api(self.agents, "Not A Host!", "GET", "/v1/status")[0], 400)
        self.assertEqual(D.host_cache_api(D.Agents(Path(self.tmp.name) / "none"), "", "GET", "/v1/status")[0], 503)

    def test_default_host_is_this_machine_or_the_first(self):
        self.assertEqual(self.agents.default_host(), "dell")
        self.configure(**{"dell": 2, D.HOST_NAME: 1})
        self.assertEqual(self.agents.default_host(), D.HOST_NAME)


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
        self.assertEqual(s.take_answers(), [{"id": "c1", "status": 200, "body": {"files": 1}}])
        self.assertEqual(s.take_answers(), [])

    def test_answers_go_with_the_next_sync_and_are_kept_if_it_fails(self):
        s = D.AgentState()
        s.answers = [{"id": "c1", "status": 200, "body": {}}]
        with mock.patch.object(D, "kill_container"):
            D.agent_step(agent_dk([]), 0, mock.Mock(side_effect=OSError("down")), s)
            self.assertEqual(s.answers, [{"id": "c1", "status": 200, "body": {}}])
            sent = []
            ok = {"commands": [], "confirmed": {}, "revoked": []}
            with mock.patch.object(D, "AGENT_HEARTBEAT_FILE", Path(tempfile.gettempdir()) / "ldr-test-heartbeat"):
                D.agent_step(agent_dk([]), 0, lambda r: sent.append(r) or ok, s)
        self.assertEqual(sent[0]["answers"], [{"id": "c1", "status": 200, "body": {}}])
        self.assertEqual(s.answers, [])


# --------------------------------------------------------------------------- health and actions
class HostStats(TempAgents):
    @unittest.skipUnless(Path("/proc/meminfo").exists(), "needs Linux")
    def test_measured_on_this_machine(self):
        s = D.AgentState()
        first = D.host_stats(s, "29.0")
        self.assertNotIn("cpu_percent", first)                            # needs two readings
        time.sleep(0.2)
        st = D._clean_stats(D.host_stats(s, "29.0"))
        self.assertTrue(0 < st["mem_used"] < st["mem_total"])
        self.assertTrue(0 < st["disk_used"] <= st["disk_total"])
        self.assertTrue(0 <= st["cpu_percent"] <= 100)
        self.assertEqual((st["docker"], st["version"]), ("29.0", D.SOFTWARE_VERSION))

    def test_reported_values_are_checked(self):
        st = D._clean_stats({"mem_total": 16e9, "mem_used": -1, "temp_c": "hot", "cpu_percent": True,
                             "disk_total": float("inf"), "arch": "a" * 500, "evil": 1})
        self.assertEqual((st["mem_total"], st["mem_used"], st["temp_c"], st["cpu_percent"], st["disk_total"]),
                         (16e9, None, None, None, None))
        self.assertEqual(len(st["arch"]), 80)
        self.assertNotIn("evil", st)
        self.assertEqual(D._clean_stats("junk")["arch"], "")

    def test_view_shows_health_and_versions(self):
        self.configure(dell=2)
        self.agents.sync("dell", {"stats": {"temp_c": 61.25, "version": D.SOFTWARE_VERSION}})
        v = self.agents.views()[0]
        self.assertEqual((v["stats"]["temp_c"], v["outdated"]), (61.2, False))
        self.agents.sync("dell", {"stats": {"version": "older"}})
        self.assertTrue(self.agents.views()[0]["outdated"])


class AgentActions(unittest.TestCase):
    def setUp(self):
        self.s = D.AgentState()
        self.s.dk = agent_dk()
        self.s.dk.images.get.return_value = mock.Mock(labels={D.KEEP_LABEL: "true"})
        self.s.dk.images.prune.return_value = {"ImagesDeleted": [{"Untagged": "a:1"}, {"Deleted": "sha"}],
                                               "SpaceReclaimed": 2_000_000_000}
        self.s.dk.api.prune_builds.return_value = {"SpaceReclaimed": 500_000_000}

    def act(self, action, **args):
        out = D.agent_action({"id": "x", "op": "action", "action": action, "args": args}, self.s)
        return out["status"], out["body"]

    def test_only_listed_actions(self):
        for action in ("exec", "sh", None, ["logs"]):
            self.assertEqual(self.act(action)[0], 403)

    def test_logs_of_own_services_and_runners_only(self):
        c = mock.Mock()
        c.logs.return_value = b"one\ntwo \xff\n"
        self.s.dk.containers.get.side_effect = None
        self.s.dk.containers.get.return_value = c
        code, out = self.act("logs", of="proxy", lines=50)
        self.assertEqual((code, out["text"]), (200, "one\ntwo \ufffd\n"))
        self.s.dk.containers.get.assert_called_with(D.CACHE_PROXY_CONTAINER)
        c.logs.assert_called_with(tail=50)
        self.s.dk.containers.get.reset_mock()
        self.assertEqual(self.act("logs", of="someones-database")[0], 404)
        self.s.dk.containers.get.assert_not_called()
        for lines in (0, 10 ** 6, "5", True):
            self.assertEqual(self.act("logs", lines=lines)[0], 400)
        r = container()
        r.logs.return_value = b"x" * (D.LOG_BYTES_MAX + 10)
        self.s.dk = agent_dk([r])
        self.assertEqual(len(self.act("logs", of="ldr-r-1")[1]["text"]), D.LOG_BYTES_MAX)

    def test_cleanup_keeps_our_images(self):
        code, out = self.act("cleanup", older_than_hours=168)
        self.assertEqual((code, out["bytes"]), (200, 2_500_000_000))
        self.assertEqual(self.s.dk.images.prune.call_args.kwargs["filters"],
                         {"until": "168h", "dangling": False, "label!": D.KEEP_LABEL})

    def test_cleanup_refused_while_a_job_runs_or_with_an_old_image(self):
        for hours in (0, -1, "168", None, True, 99999):
            self.assertEqual(self.act("cleanup", older_than_hours=hours)[0], 400)
        self.s.dk.images.get.return_value = mock.Mock(labels=None)
        self.assertEqual(self.act("cleanup", older_than_hours=1)[0], 409)
        self.s.dk = agent_dk([container()])
        self.assertEqual(self.act("cleanup", older_than_hours=1)[0], 409)
        self.s.dk.images.prune.assert_not_called()

    def test_cleanup_without_the_standard_image_checks_the_others(self):
        labels = {D.KEEP_LABEL: "true"}

        def get(ref):
            if ref == D.RUNNER_IMAGE:
                raise D.docker.errors.ImageNotFound(ref)
            return mock.Mock(labels=labels)
        self.s.dk.images.get.side_effect = get
        with mock.patch.object(D, "RUNNER_IMAGES", ["android"]):
            self.assertEqual(self.act("cleanup", older_than_hours=1)[0], 200)
            labels.clear()
            self.assertEqual(self.act("cleanup", older_than_hours=1)[0], 409)

    def test_docker_errors_are_reported(self):
        self.s.dk.images.prune.side_effect = RuntimeError("daemon busy")
        code, out = self.act("cleanup", older_than_hours=1)
        self.assertEqual(code, 500)
        self.assertIn("daemon busy", out["message"])

    def test_restart_waits_until_its_answer_can_be_sent(self):
        D.run_agent_command(None, 0, {"op": "action", "id": "r1", "action": "restart", "args": {}}, self.s)
        self.assertTrue(self.s.wake.wait(5))
        self.assertTrue(self.s.restart)
        self.assertEqual([a["id"] for a in self.s.take_answers()], ["r1"])

    def test_automatic_cleanup_answers_nobody(self):
        self.s.queue_call({"op": "action", "action": "cleanup", "args": {"older_than_hours": 5}})
        for _ in range(200):
            if self.s.dk.api.prune_builds.called:
                break
            time.sleep(0.01)
        time.sleep(0.05)
        self.assertEqual(self.s.take_answers(), [])


class HostActions(TempAgents):
    def test_dashboard_action_reaches_the_agent_and_back(self):
        self.configure(dell=2)
        self.agents.sync("dell", {})
        out = []
        t = threading.Thread(target=lambda: out.append(D.run_host_action(
            "alice", {"host": "dell", "action": "cleanup", "older_than_hours": 24}, self.agents)))
        t.start()
        for _ in range(200):
            cmds = self.agents.sync("dell", {})["commands"]
            if cmds:
                break
            time.sleep(0.01)
        self.assertEqual((cmds[0]["op"], cmds[0]["action"], cmds[0]["args"]), ("action", "cleanup", {"older_than_hours": 24}))
        self.agents.sync("dell", {"answers": [{"id": cmds[0]["id"], "status": 200, "body": {"message": "freed 1 GB"}}]})
        t.join(5)
        self.assertEqual(out, [(200, {"message": "freed 1 GB"})])
        self.assertIn("alice, on dell: freed 1 GB", D.EVENTS[0]["message"])
        self.assertEqual(D.run_host_action("alice", {"host": "dell", "action": "sh"}, self.agents)[0], 400)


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
        v = self.agents.views()[0]
        self.assertEqual((v["online"], v["outdated"]), (False, True))        # the dashboard says why
        self.agents.sync("dell", {})
        self.assertFalse(self.agents.views()[0]["outdated"])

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
