#!/usr/bin/env python3
"""
Private-only GitHub Actions dispatcher.

Watches every PRIVATE repository of the owners whose tokens are in TOKENS_DIR,
and for each queued job that targets our labels starts one ephemeral
just-in-time (JIT) runner container registered to that single repository.

Hard rule: never serve a public (or internal / unknown-visibility) repository.
  1. repo listing keeps only private repos
  2. visibility is re-checked live right before every runner registration
  3. runners are registered per repo (never org-level)
  4. a watchdog re-checks every repo with a live runner every WATCHDOG_SECONDS
     and kills its runners if it is no longer private (or cannot be verified
     for WATCHDOG_FAIL_CLOSED_SECONDS)
"""
from __future__ import annotations

import logging
import os
import re
import secrets
import signal
import sys
import threading
import time
import json
from datetime import datetime
from collections import defaultdict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import docker
import requests

API = "https://api.github.com"
DOCKER_SOCK = "/var/run/docker.sock"


def _env_int(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


TOKENS_DIR = Path(os.environ.get("TOKENS_DIR", "/run/secrets/tokens"))
RUNNER_IMAGE = os.environ.get("RUNNER_IMAGE", "gh-runner:latest")
RUNNER_LABELS = [l.strip() for l in os.environ.get(
    "RUNNER_LABELS", "self-hosted,linux,x64,local-docker").split(",") if l.strip()]
REQUIRED_LABEL = os.environ.get("REQUIRED_LABEL", "local-docker").strip().lower()
NAME_PREFIX = os.environ.get("RUNNER_NAME_PREFIX", "ldr")
MAX_RUNNERS = _env_int("MAX_RUNNERS", 4)
POLL_SECONDS = _env_int("POLL_SECONDS", 15)
REPO_REFRESH_SECONDS = _env_int("REPO_REFRESH_SECONDS", 600)
# Adaptive polling: "hot" repos (active runs, or a recent push) are polled every
# POLL_SECONDS; quiet repos every IDLE_POLL_SECONDS. A repo stays hot for
# HOT_HOLD_SECONDS after its last activity.
IDLE_POLL_SECONDS = _env_int("IDLE_POLL_SECONDS", 120)
HOT_HOLD_SECONDS = _env_int("HOT_HOLD_SECONDS", 1800)
RUNS_PAGE = 50  # newest runs inspected per repo per poll
IDLE_TIMEOUT_SECONDS = _env_int("IDLE_TIMEOUT_SECONDS", 900)
WATCHDOG_SECONDS = _env_int("WATCHDOG_SECONDS", 20)
WATCHDOG_FAIL_CLOSED_SECONDS = _env_int("WATCHDOG_FAIL_CLOSED_SECONDS", 300)
RUNNER_MEMORY = os.environ.get("RUNNER_MEMORY", "").strip()      # e.g. "4g"
RUNNER_CPUS = os.environ.get("RUNNER_CPUS", "").strip()          # e.g. "2"

# container labels
L_APP = "gh-dispatcher"
L_OWNER = "gh-dispatcher.owner"
L_REPO = "gh-dispatcher.repo"
L_RUNNER_ID = "gh-dispatcher.runner-id"
L_CREATED = "gh-dispatcher.created"

log = logging.getLogger("dispatcher")

DASHBOARD_PORT = _env_int("DASHBOARD_PORT", 8080)
WEB_DIR = Path(__file__).with_name("web")
# security-relevant events shown on the dashboard (deque.append is thread-safe)
EVENTS: deque = deque(maxlen=50)


def add_event(level: str, repo: str, message: str) -> None:
    EVENTS.appendleft({"time": time.time(), "level": level, "repo": repo, "message": message})


# --------------------------------------------------------------------------- #
# Private-only rule
# --------------------------------------------------------------------------- #
def is_private(repo: dict | None) -> bool:
    """Fail closed: only an explicit private=True AND visibility=='private' passes."""
    return (isinstance(repo, dict)
            and repo.get("private") is True
            and repo.get("visibility") == "private")


def private_rule_self_test() -> None:
    cases = [
        ({"private": True, "visibility": "private"}, True),
        ({"private": False, "visibility": "public"}, False),
        ({"private": True, "visibility": "internal"}, False),
        ({"private": True}, False),
        ({"visibility": "private"}, False),
        ({"private": "true", "visibility": "private"}, False),
        ({}, False),
        (None, False),
    ]
    for repo, expected in cases:
        if is_private(repo) is not expected:
            log.critical("PRIVATE-ONLY self-test failed for %r; refusing to start", repo)
            sys.exit(2)
    log.info("PRIVATE-ONLY self-test passed")


# --------------------------------------------------------------------------- #
# GitHub client (one per owner/token, one set per thread)
# --------------------------------------------------------------------------- #
class RateLimited(Exception):
    def __init__(self, until: float):
        super().__init__(f"rate limited until {time.strftime('%H:%M:%S', time.localtime(until))}")
        self.until = until


class GitHub:
    def __init__(self, owner: str, token: str):
        self.owner = owner
        self.s = requests.Session()
        self.s.headers.update({
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "local-private-runner-dispatcher",
        })
        self.etags: dict[tuple, tuple[str, object]] = {}
        self.blocked_until = 0.0
        self.rate: dict = {}

    def _req(self, method: str, path: str, **kw) -> requests.Response:
        if time.time() < self.blocked_until:
            raise RateLimited(self.blocked_until)
        url = path if path.startswith("http") else API + path
        r = self.s.request(method, url, timeout=30, **kw)
        if r.headers.get("x-ratelimit-limit"):
            self.rate = {"remaining": int(r.headers.get("x-ratelimit-remaining", 0)),
                         "limit": int(r.headers["x-ratelimit-limit"]),
                         "reset": int(r.headers.get("x-ratelimit-reset", 0))}
        if r.status_code in (403, 429):
            until = None
            if r.headers.get("retry-after"):
                until = time.time() + int(r.headers["retry-after"])
            elif r.headers.get("x-ratelimit-remaining") == "0":
                until = float(r.headers.get("x-ratelimit-reset", time.time() + 60))
            if until:
                self.blocked_until = until
                raise RateLimited(until)
        return r

    def get(self, path: str, params: dict | None = None, cache: bool = False):
        key = (path, tuple(sorted((params or {}).items())))
        headers = {}
        if cache and key in self.etags:
            headers["If-None-Match"] = self.etags[key][0]
        r = self._req("GET", path, params=params, headers=headers)
        if r.status_code == 304:
            return self.etags[key][1]
        r.raise_for_status()
        data = r.json()
        if cache and r.headers.get("ETag"):
            if len(self.etags) > 5000:
                self.etags.clear()
            self.etags[key] = (r.headers["ETag"], data)
        return data

    def get_all(self, path: str, params: dict | None = None) -> list:
        out, url, params = [], path, dict(params or {}, per_page=100)
        while url:
            r = self._req("GET", url, params=params)
            r.raise_for_status()
            out.extend(r.json())
            url, params = r.links.get("next", {}).get("url"), None
        return out

    def repo_fresh(self, full: str) -> tuple[int, dict | None]:
        """Uncached repo lookup used for every security decision."""
        r = self._req("GET", f"/repos/{full}", headers={"Cache-Control": "no-cache"})
        return r.status_code, (r.json() if r.ok else None)

    def repo_conditional(self, full: str) -> tuple[int, dict | None]:
        """Watchdog lookup. GitHub evaluates the ETag against the live repo on
        every call, so it is just as fresh, but a 304 (unchanged) response does
        not count against the rate limit."""
        key = ("repo", full)
        headers = {}
        if key in self.etags:
            headers["If-None-Match"] = self.etags[key][0]
        r = self._req("GET", f"/repos/{full}", headers=headers)
        if r.status_code == 304 and key in self.etags:
            return 200, self.etags[key][1]
        if not r.ok:
            self.etags.pop(key, None)
            return r.status_code, None
        data = r.json()
        if r.headers.get("ETag"):
            self.etags[key] = (r.headers["ETag"], data)
        return r.status_code, data

    def post(self, path: str, json: dict):
        r = self._req("POST", path, json=json)
        r.raise_for_status()
        return r.json()

    def delete_runner(self, full: str, runner_id: int | str) -> None:
        try:
            r = self._req("DELETE", f"/repos/{full}/actions/runners/{runner_id}")
            if r.status_code not in (204, 404, 422):
                log.warning("delete runner %s on %s: HTTP %s", runner_id, full, r.status_code)
        except Exception as e:  # best effort
            log.warning("delete runner %s on %s failed: %s", runner_id, full, e)


def load_tokens() -> dict[str, str]:
    tokens = {}
    if TOKENS_DIR.is_dir():
        for f in sorted(TOKENS_DIR.glob("*.txt")):
            owner, tok = f.stem, f.read_text(encoding="utf-8").strip()
            if not tok:
                continue
            if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})", owner):
                log.error("ignoring %s: file name must be <owner>.txt", f.name)
                continue
            if not tok.startswith("github_pat_"):
                log.warning("token for %s is not a fine-grained PAT (github_pat_...); "
                            "fine-grained tokens are strongly recommended", owner)
            tokens[owner] = tok
    if not tokens:
        log.critical("no tokens found in %s (expected <owner>.txt files)", TOKENS_DIR)
        sys.exit(1)
    return tokens


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def wants_us(job_labels: list[str]) -> bool:
    labels = {l.lower() for l in job_labels}
    return REQUIRED_LABEL in labels and labels <= {l.lower() for l in RUNNER_LABELS}


def our_containers(dk: docker.DockerClient, all_: bool = True):
    return dk.containers.list(all=all_, filters={"label": f"{L_APP}={NAME_PREFIX}"})


def kill_container(c) -> None:
    try:
        c.kill()
    except Exception:
        pass
    try:
        c.remove(force=True)
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# Watchdog: stop runners of repos that are no longer private
# --------------------------------------------------------------------------- #
def watchdog_verdict(gh: "GitHub | None", full: str, first_fail: dict, now: float) -> str | None:
    """Return a reason to kill this repo's runners, or None if it is verified private.
    Fails closed: errors for longer than WATCHDOG_FAIL_CLOSED_SECONDS => kill."""
    if not full or gh is None:
        return "runner has no known repo/owner token"
    try:
        code, data = gh.repo_conditional(full)
        if code == 200:
            first_fail.pop(full, None)
            return None if is_private(data) else f"visibility is now {(data or {}).get('visibility')!r}"
        if code in (404, 410):
            return f"repo no longer accessible (HTTP {code})"
        raise RuntimeError(f"HTTP {code}")
    except Exception as e:
        t0 = first_fail.setdefault(full, now)
        if now - t0 >= WATCHDOG_FAIL_CLOSED_SECONDS:
            return f"visibility unverifiable for {int(now - t0)}s ({e})"
        log.warning("watchdog: could not verify %s: %s", full, e)
        return None


def watchdog(tokens: dict[str, str], stop: threading.Event) -> None:
    dk = docker.from_env()
    ghs = {o: GitHub(o, t) for o, t in tokens.items()}
    first_fail: dict[str, float] = {}
    log.info("watchdog: checking repos with live runners every %ss (fail-closed after %ss)",
             WATCHDOG_SECONDS, WATCHDOG_FAIL_CLOSED_SECONDS)
    while not stop.wait(WATCHDOG_SECONDS):
        try:
            conts = our_containers(dk, all_=False)
        except Exception as e:
            log.error("watchdog: docker list failed: %s", e)
            continue
        by_repo = defaultdict(list)
        for c in conts:
            by_repo[c.labels.get(L_REPO, "")].append(c)
        for full, cs in by_repo.items():
            owner = cs[0].labels.get(L_OWNER, "")
            gh = ghs.get(owner)
            reason = watchdog_verdict(gh, full, first_fail, time.time())
            if reason:
                log.critical("WATCHDOG: killing %d runner(s) for %s: %s", len(cs), full, reason)
                add_event("critical", full, f"watchdog killed {len(cs)} runner(s): {reason}")
                for c in cs:
                    kill_container(c)
                    if gh and c.labels.get(L_RUNNER_ID):
                        gh.delete_runner(full, c.labels[L_RUNNER_ID])
                first_fail.pop(full, None)
        for k in list(first_fail):
            if k not in by_repo:
                first_fail.pop(k)


# --------------------------------------------------------------------------- #
# Dispatcher
# --------------------------------------------------------------------------- #
class Dispatcher:
    def __init__(self, tokens: dict[str, str]):
        self.ghs = {o: GitHub(o, t) for o, t in tokens.items()}
        self.dk = docker.from_env()
        self.sock_gid = os.stat(DOCKER_SOCK).st_gid
        self.repos: dict[str, list[str]] = {}
        self.last_refresh = 0.0
        self.repo_state: dict[str, dict] = {}
        self.pushed_at: dict[str, float] = {}
        self.next_poll: dict[str, float] = {}
        self.hot_until: dict[str, float] = {}
        self.active_runs: dict[str, int] = {}
        self.prev_local: dict[int, dict] = {}
        self.recent: deque = deque(maxlen=30)
        self.pending_deletes: deque = deque()  # (owner, repo, runner_id) from dashboard kills
        self.snapshot: dict = {"generated_at": 0, "repos": [], "containers": [], "recent": [],
                               "events": [], "served": {}, "rate": {}, "max_runners": MAX_RUNNERS,
                               "poll_seconds": POLL_SECONDS}
        try:
            self.dk.images.get(RUNNER_IMAGE)
        except docker.errors.ImageNotFound:
            log.critical("runner image %s not found; run: docker compose --profile build-only build",
                         RUNNER_IMAGE)
            sys.exit(1)
        for owner, gh in self.ghs.items():
            try:
                me = gh.get("/user")
                log.info("token for owner %s authenticates as %s", owner, me.get("login"))
            except Exception as e:
                log.error("token for owner %s failed to authenticate: %s", owner, e)

    # ---- repo discovery ------------------------------------------------- #
    def refresh_repos(self) -> None:
        for owner, gh in self.ghs.items():
            try:
                repos = gh.get_all("/user/repos")
            except Exception as e:
                log.error("listing repos for %s failed: %s (keeping previous list)", owner, e)
                continue
            mine = [r for r in repos if r.get("owner", {}).get("login", "").lower() == owner.lower()]
            served = sorted(r["full_name"] for r in mine if is_private(r))
            for r in mine:
                if is_private(r) and r.get("pushed_at"):
                    try:
                        self.pushed_at[r["full_name"]] = datetime.fromisoformat(
                            r["pushed_at"].replace("Z", "+00:00")).timestamp()
                    except ValueError:
                        pass
            skipped = len(mine) - len(served)
            self.repos[owner] = served
            log.info("PRIVATE-ONLY: %s: %d private repos served, %d non-private skipped",
                     owner, len(served), skipped)
            log.debug("served: %s", ", ".join(served))
        self.last_refresh = time.time()

    # ---- cleanup -------------------------------------------------------- #
    def reap(self) -> None:
        while self.pending_deletes:
            owner, full, rid = self.pending_deletes.popleft()
            gh = self.ghs.get(owner)
            if gh:
                gh.delete_runner(full, rid)
        now = time.time()
        for c in our_containers(self.dk):
            full, rid = c.labels.get(L_REPO, ""), c.labels.get(L_RUNNER_ID)
            gh = self.ghs.get(c.labels.get(L_OWNER, ""))
            if c.status in ("exited", "dead", "created"):
                if c.status == "created" and now - float(c.labels.get(L_CREATED, now)) < 60:
                    continue
                log.info("removing finished runner %s (%s)", c.name, full)
                kill_container(c)
                if gh and rid:
                    gh.delete_runner(full, rid)
            elif now - float(c.labels.get(L_CREATED, now)) > IDLE_TIMEOUT_SECONDS and gh and rid:
                try:
                    r = gh._req("GET", f"/repos/{full}/actions/runners/{rid}")
                    if r.status_code == 404 or (r.ok and not r.json().get("busy")):
                        log.info("runner %s idle for >%ss, removing", c.name, IDLE_TIMEOUT_SECONDS)
                        kill_container(c)
                        gh.delete_runner(full, rid)
                except RateLimited:
                    pass
                except Exception as e:
                    log.warning("idle check for %s failed: %s", c.name, e)

    # ---- per repo ------------------------------------------------------- #
    def scan_repo(self, gh: GitHub, full: str) -> list[dict]:
        """All active jobs of a repo (local and GitHub-hosted), for dispatch + dashboard."""
        jobs = []
        # One request per repo: the newest runs, unfiltered. Every run that isn't
        # "completed" (queued, pending, requested, waiting, in_progress, ...) is
        # inspected. Unchanged polls are 304s and don't count against the limit.
        runs = gh.get(f"/repos/{full}/actions/runs", {"per_page": RUNS_PAGE}, cache=True)
        active_runs = [r for r in runs.get("workflow_runs", []) if r.get("status") != "completed"]
        for run in active_runs:
            data = gh.get(f"/repos/{full}/actions/runs/{run['id']}/jobs",
                          {"filter": "latest", "per_page": 100}, cache=True)
            for j in data.get("jobs", []):
                if j.get("status") in ("queued", "in_progress", "waiting", "pending", "requested"):
                    jobs.append(job_record(j, run, full, gh.owner))
        self.active_runs[full] = len(active_runs)
        return jobs

    def handle_repo(self, gh: GitHub, full: str, active: int) -> int:
        jobs = self.scan_repo(gh, full)
        self.repo_state[full] = {"owner": gh.owner, "jobs": jobs, "updated": time.time()}
        queued = sorted((j for j in jobs if j["local"] and j["status"] == "queued"),
                        key=lambda j: j["created_at"] or "")
        if not queued:
            return 0
        runners = gh.get(f"/repos/{full}/actions/runners", {"per_page": 100}).get("runners", [])
        ours = [r for r in runners if r["name"].startswith(f"{NAME_PREFIX}-")]
        live_ids = {c.labels.get(L_RUNNER_ID) for c in our_containers(self.dk)
                    if c.labels.get(L_REPO) == full}
        for r in ours:  # registrations whose container is gone
            if str(r["id"]) not in live_ids and not r.get("busy"):
                log.info("deleting orphan runner registration %s on %s", r["name"], full)
                gh.delete_runner(full, r["id"])
        idle = sum(1 for r in ours if str(r["id"]) in live_ids and not r.get("busy"))
        need = min(len(queued) - idle, MAX_RUNNERS - active)
        spawned = 0
        for _ in range(max(0, need)):
            if not self.spawn(gh, full):
                break
            spawned += 1
        for i, j in enumerate(queued):
            j["phase"] = "runner starting" if i < idle + spawned else "waiting for free slot"
        if len(queued) - idle > spawned:
            log.info("%s: %d job(s) waiting (max %d concurrent runners)",
                     full, len(queued) - idle - spawned, MAX_RUNNERS)
        return spawned

    def spawn(self, gh: GitHub, full: str) -> bool:
        code, live = gh.repo_fresh(full)
        if code != 200 or not is_private(live):
            log.critical("PRIVATE-ONLY: refusing runner for %s (HTTP %s, visibility=%r)",
                         full, code, (live or {}).get("visibility"))
            add_event("critical", full, f"refused runner: repo is not private (HTTP {code}, "
                                        f"visibility={(live or {}).get('visibility')!r})")
            self.repos[gh.owner] = [r for r in self.repos.get(gh.owner, []) if r != full]
            self.repo_state.pop(full, None)
            return False
        name = f"{NAME_PREFIX}-{full.split('/', 1)[1]}"[:52] + "-" + secrets.token_hex(4)
        resp = gh.post(f"/repos/{full}/actions/runners/generate-jitconfig", {
            "name": name, "runner_group_id": 1,
            "labels": RUNNER_LABELS, "work_folder": "_work",
        })
        rid = resp["runner"]["id"]
        kwargs = {}
        if RUNNER_MEMORY:
            kwargs["mem_limit"] = RUNNER_MEMORY
        if RUNNER_CPUS:
            kwargs["nano_cpus"] = int(float(RUNNER_CPUS) * 1e9)
        try:
            self.dk.containers.run(
                RUNNER_IMAGE, detach=True, name=name,
                environment={"JIT_CONFIG": resp["encoded_jit_config"]},
                labels={L_APP: NAME_PREFIX, L_OWNER: gh.owner, L_REPO: full,
                        L_RUNNER_ID: str(rid), L_CREATED: str(time.time())},
                volumes={DOCKER_SOCK: {"bind": DOCKER_SOCK, "mode": "rw"}},
                group_add=[str(self.sock_gid)],
                **kwargs,
            )
        except Exception:
            gh.delete_runner(full, rid)
            raise
        log.info("started runner %s for %s", name, full)
        return True

    # ---- finished jobs (dashboard history) ------------------------------ #
    def track_finished(self) -> None:
        current = {j["id"]: j for st in self.repo_state.values() for j in st["jobs"] if j["local"]}
        gone = [j for jid, j in self.prev_local.items() if jid not in current]
        for j in gone[:10]:
            gh = self.ghs.get(j["owner"])
            final = dict(j, status="completed", conclusion=None, completed_at=None)
            try:
                data = gh.get(f"/repos/{j['repo']}/actions/jobs/{j['id']}") if gh else {}
                final.update(conclusion=data.get("conclusion"), completed_at=data.get("completed_at"),
                             started_at=data.get("started_at") or j.get("started_at"),
                             runner=data.get("runner_name") or j.get("runner"))
            except Exception as e:
                log.debug("final state for job %s: %s", j["id"], e)
            self.recent.appendleft(final)
        self.prev_local = current

    def polling_summary(self) -> dict:
        now = time.time()
        served = [r for lst in self.repos.values() for r in lst]
        hot = sorted(r for r in served if now < self.hot_until.get(r, 0)
                     or now - self.pushed_at.get(r, 0) < HOT_HOLD_SECONDS)
        return {"hot": len(hot), "idle": len(served) - len(hot), "hot_repos": hot,
                "hot_seconds": POLL_SECONDS, "idle_seconds": IDLE_POLL_SECONDS}

    def build_snapshot(self, cycle_seconds: float) -> None:
        containers = []
        try:
            for c in our_containers(self.dk):
                containers.append({"name": c.name, "repo": c.labels.get(L_REPO), "status": c.status,
                                   "created": float(c.labels.get(L_CREATED, 0) or 0)})
        except Exception as e:
            log.warning("dashboard: docker list failed: %s", e)
        repos = [{"repo": full, "owner": st["owner"], "updated": st["updated"], "jobs": st["jobs"]}
                 for full, st in sorted(self.repo_state.items()) if st["jobs"]]
        self.snapshot = {
            "generated_at": time.time(),
            "cycle_seconds": round(cycle_seconds, 2),
            "poll_seconds": POLL_SECONDS,
            "max_runners": MAX_RUNNERS,
            "labels": RUNNER_LABELS,
            "required_label": REQUIRED_LABEL,
            "served": {o: len(r) for o, r in self.repos.items()},
            "polling": self.polling_summary(),
            "rate": {o: gh.rate for o, gh in self.ghs.items()},
            "repos": repos,
            "containers": containers,
            "recent": list(self.recent),
            "events": list(EVENTS),
        }

    def is_hot(self, full: str, now: float) -> bool:
        """Hot = active runs/jobs now, or activity / a push within HOT_HOLD_SECONDS."""
        if self.active_runs.get(full) or (self.repo_state.get(full) or {}).get("jobs"):
            self.hot_until[full] = now + HOT_HOLD_SECONDS
        return (now < self.hot_until.get(full, 0)
                or now - self.pushed_at.get(full, 0) < HOT_HOLD_SECONDS)

    # ---- main loop ------------------------------------------------------ #
    def cycle(self) -> None:
        t0 = time.time()
        if time.time() - self.last_refresh > REPO_REFRESH_SECONDS:
            self.refresh_repos()
            served = {r for lst in self.repos.values() for r in lst}
            for full in list(self.repo_state):
                if full not in served:
                    self.repo_state.pop(full)
        self.reap()
        active = len(our_containers(self.dk, all_=False))
        for owner, gh in self.ghs.items():
            for full in list(self.repos.get(owner, [])):
                now = time.time()
                if now < self.next_poll.get(full, 0):
                    continue
                try:
                    active += self.handle_repo(gh, full, active)
                except RateLimited as e:
                    log.warning("%s: %s", owner, e)
                    break
                except Exception as e:
                    log.warning("%s: %s", full, e)
                hot = self.is_hot(full, now)
                self.next_poll[full] = now + (POLL_SECONDS if hot else IDLE_POLL_SECONDS) - 1
        self.track_finished()
        self.build_snapshot(time.time() - t0)


# --------------------------------------------------------------------------- #
# Dashboard (served by the dispatcher; one action: force-kill a local runner)
# --------------------------------------------------------------------------- #
def job_record(j: dict, run: dict, full: str, owner: str) -> dict:
    labels = j.get("labels", [])
    return {
        "id": j["id"], "repo": full, "owner": owner,
        "name": j.get("name"), "workflow": run.get("name"),
        "run_id": run.get("id"), "run_number": run.get("run_number"),
        "branch": run.get("head_branch"), "event": run.get("event"),
        "status": j.get("status"), "conclusion": j.get("conclusion"),
        "labels": labels, "local": wants_us(labels),
        "runner": j.get("runner_name") or "",
        "created_at": j.get("created_at"), "started_at": j.get("started_at"),
        "url": j.get("html_url"), "phase": None,
    }


def force_kill_runner(dk, name: str, pending_deletes: deque) -> tuple[int, str]:
    """Dashboard action: kill one RUNNING runner container started by this dispatcher.
    The job on GitHub then fails (runner lost); its registration is deleted by the main loop."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", name or ""):
        return 400, "invalid container name"
    matches = [c for c in dk.containers.list(filters={"label": f"{L_APP}={NAME_PREFIX}"})
               if c.name == name]
    if not matches:
        return 404, "no running runner container with that name"
    c = matches[0]
    full, rid, owner = c.labels.get(L_REPO, ""), c.labels.get(L_RUNNER_ID), c.labels.get(L_OWNER, "")
    kill_container(c)
    if rid:
        pending_deletes.append((owner, full, rid))
    log.warning("dashboard: user force-killed runner %s (%s)", name, full)
    add_event("warning", full, f"runner {name} force-killed from the dashboard; "
                               f"GitHub will mark its job as failed")
    return 200, f"runner {name} killed"


def serve_dashboard(d: "Dispatcher", wd: threading.Thread) -> None:
    allowed_hosts = {f"localhost:{DASHBOARD_PORT}", f"127.0.0.1:{DASHBOARD_PORT}",
                     "localhost", "127.0.0.1"}
    allowed_hosts |= {h.strip() for h in os.environ.get("DASHBOARD_ALLOWED_HOSTS", "").split(",") if h.strip()}
    allowed_origins = {f"http://{h}" for h in allowed_hosts}
    # Per-process token for the kill action. Only same-origin pages can read it from
    # /api/status (no CORS headers are ever sent), so other websites can't use it.
    csrf_token = secrets.token_urlsafe(32)
    docker_client = {}

    def dk():
        if "c" not in docker_client:  # own client: don't share the main loop's
            docker_client["c"] = docker.from_env()
        return docker_client["c"]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # keep dispatcher logs clean
            pass

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; script-src 'self' 'unsafe-inline'; "
                             "style-src 'unsafe-inline'; connect-src 'self'; img-src 'self' data:")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if (self.headers.get("Host") or "").lower() not in allowed_hosts:
                return self._send(403, b'{"message": "forbidden host"}', "application/json")
            if self.path.split("?", 1)[0] != "/api/kill":
                return self._send(404, b'{"message": "not found"}', "application/json")
            origin = (self.headers.get("Origin") or "").lower()
            if origin and origin not in allowed_origins:
                return self._send(403, b'{"message": "forbidden origin"}', "application/json")
            if not secrets.compare_digest(self.headers.get("X-CSRF-Token") or "", csrf_token):
                return self._send(403, b'{"message": "missing or invalid token"}', "application/json")
            if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                return self._send(415, b'{"message": "expected JSON"}', "application/json")
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > 2048:
                return self._send(400, b'{"message": "bad body"}', "application/json")
            try:
                body = json.loads(self.rfile.read(length))
                name = body.get("container", "") if isinstance(body, dict) else ""
                code, msg = force_kill_runner(dk(), name, d.pending_deletes)
            except Exception as e:
                log.exception("dashboard kill failed")
                code, msg = 500, f"kill failed: {e}"
            self._send(code, json.dumps({"message": msg}).encode(), "application/json")

        def do_GET(self):
            # Host check blocks DNS-rebinding pages from reading the API.
            if (self.headers.get("Host") or "").lower() not in allowed_hosts:
                return self._send(403, b"forbidden host", "text/plain")
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                return self._send(200, (WEB_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
            if path == "/api/status":
                snap = dict(d.snapshot, now=time.time(), watchdog_alive=wd.is_alive(), csrf=csrf_token)
                return self._send(200, json.dumps(snap).encode(), "application/json")
            if path == "/healthz":
                ok = wd.is_alive() and time.time() - d.snapshot.get("generated_at", 0) < POLL_SECONDS * 4 + 120
                return self._send(200 if ok else 503, b"ok" if ok else b"stale", "text/plain")
            self._send(404, b"not found", "text/plain")

    srv = ThreadingHTTPServer(("0.0.0.0", DASHBOARD_PORT), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, name="dashboard", daemon=True).start()
    log.info("dashboard listening on port %d (published on 127.0.0.1 only)", DASHBOARD_PORT)


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)-8s %(message)s")
    private_rule_self_test()
    log.info("labels=%s required=%s max_runners=%d image=%s",
             RUNNER_LABELS, REQUIRED_LABEL, MAX_RUNNERS, RUNNER_IMAGE)
    tokens = load_tokens()
    d = Dispatcher(tokens)

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())

    wd = threading.Thread(target=watchdog, args=(tokens, stop), name="watchdog", daemon=True)
    wd.start()
    serve_dashboard(d, wd)

    while not stop.is_set():
        if not wd.is_alive():
            log.critical("watchdog died; killing all runners and exiting (fail closed)")
            for c in our_containers(d.dk, all_=False):
                kill_container(c)
            sys.exit(3)
        try:
            d.cycle()
        except Exception as e:
            log.exception("cycle failed: %s", e)
        stop.wait(POLL_SECONDS)
    log.info("stopping; running jobs are left to finish")


if __name__ == "__main__":
    main()
