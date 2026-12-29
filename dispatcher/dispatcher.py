#!/usr/bin/env python3
"""
Private-only GitHub Actions dispatcher.

Watches every PRIVATE repository of the owners whose tokens are in TOKENS_DIR,
and for each queued job that targets our labels has one ephemeral just-in-time
(JIT) runner container started, registered to that single repository.

The dispatcher only decides: it talks to GitHub, picks a host for each job and
serves the dashboard. An agent (this program, run as "dispatcher.py agent") on
every Docker host, the dispatcher's own included, starts and stops the runners.

Hard rule: never serve a public (or internal / unknown-visibility) repository.
  1. repo listing keeps only private repos
  2. visibility is re-checked live right before every runner registration
  3. runners are registered per repo (never org-level)
  4. a watchdog re-checks every repo with a live runner every WATCHDOG_SECONDS
     and kills its runners if it is no longer private (or cannot be verified
     for WATCHDOG_FAIL_CLOSED_SECONDS)
"""
from __future__ import annotations

import base64
import getpass
import hashlib
import hmac
import html
import http.client
import logging
import os
import re
import secrets
import platform
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import json
from datetime import datetime
from collections import defaultdict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote_plus, urlsplit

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
# More images, each built from images/<name>/ on the hosts that list it in RUNNER_IMAGES. A name
# used as a label in runs-on is a job type: that job runs in this image. Owners can also set
# images per repo in the dashboard (the image_rules setting).
IMAGE_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,39}")
RUNNER_IMAGES = [n.strip().lower() for n in os.environ.get("RUNNER_IMAGES", "").split(",") if n.strip()]
RUNNER_IMAGES_PREFIX = os.environ.get("RUNNER_IMAGES_PREFIX", "gh-runner-")
# On an image: cache volumes (CACHE_MOUNTS names, comma-separated) its jobs don't need.
SKIP_CACHES_LABEL = "ldr.skip-caches"
# On an image: what else its runners need, see ImageNeeds.
KVM_LABEL, MIN_MEMORY_LABEL, MIN_CPUS_LABEL = "ldr.kvm", "ldr.min-memory", "ldr.min-cpus"
MAX_RUNNERS_LABEL, NO_GATEWAY_LABEL = "ldr.max-runners", "ldr.no-gateway"
KVM_DEVICE = "/dev/kvm"
EMULATOR_IPV6 = "fd6c:6472::1"
KVM_RETRY_SECONDS = 600     # a host without KVM is checked again this often
REQUIRED_LABEL = os.environ.get("REQUIRED_LABEL", "local-docker").strip().lower()
NAME_PREFIX = os.environ.get("RUNNER_NAME_PREFIX", "ldr")
# Limit of this machine's own agent when it is first added; then set per host in the dashboard.
MAX_RUNNERS = _env_int("MAX_RUNNERS", 4)
MAX_RUNNERS_LIMIT = 64
POLL_SECONDS = _env_int("POLL_SECONDS", 15)
REPO_REFRESH_SECONDS = _env_int("REPO_REFRESH_SECONDS", 600)
# Adaptive polling: "hot" repos (active runs, or a recent push) are polled every
# POLL_SECONDS; quiet repos every IDLE_POLL_SECONDS. A repo stays hot for
# HOT_HOLD_SECONDS after its last activity.
IDLE_POLL_SECONDS = _env_int("IDLE_POLL_SECONDS", 120)
HOT_HOLD_SECONDS = _env_int("HOT_HOLD_SECONDS", 1800)
RUNS_PAGE = 50  # newest runs inspected per repo per poll
IDLE_TIMEOUT_SECONDS = _env_int("IDLE_TIMEOUT_SECONDS", 900)
# While paused, a runner that has been up this long without taking a job is removed.
PAUSED_IDLE_SECONDS = 60
# Several independent dispatchers can serve the same repos (each with its own
# RUNNER_NAME_PREFIX). To keep them from both starting a runner for the same job, all but
# one wait this long after first seeing a queued job. Jobs with one of CLAIM_NOW_LABELS
# (jobs only this dispatcher can take, say) don't wait. 0: never wait.
CLAIM_DELAY_SECONDS = _env_int("CLAIM_DELAY_SECONDS", 0)
CLAIM_NOW_LABELS = {l.strip().lower() for l in os.environ.get("CLAIM_NOW_LABELS", "").split(",") if l.strip()}
WATCHDOG_SECONDS = _env_int("WATCHDOG_SECONDS", 20)
WATCHDOG_FAIL_CLOSED_SECONDS = _env_int("WATCHDOG_FAIL_CLOSED_SECONDS", 300)
# Defaults; owners can override these in the dashboard (empty = no limit)
RUNNER_MEMORY = os.environ.get("RUNNER_MEMORY", "").strip()      # e.g. "4g"
RUNNER_CPUS = os.environ.get("RUNNER_CPUS", "").strip()          # e.g. "2"
# Persistent download caches, kept per repo: each runner gets a "slot" (0, 1, 2, ...)
# that no other live runner of the same repo holds, and the named volumes
# <prefix>-<owner>_<repo>-<name>-<slot> below are mounted where tools download to.
# Per repo, so one repo's jobs can't tamper with what another repo's jobs run. One
# set per slot, because Gradle can't hand file locks between containers and setup-*
# actions don't lock the tool cache, so concurrent jobs must not share them.
# Set CACHE_VOLUMES=false to turn off.
CACHE_VOLUMES = os.environ.get("CACHE_VOLUMES", "true").strip().lower() not in ("0", "false", "no", "off")
CACHE_VOLUME_PREFIX = os.environ.get("CACHE_VOLUME_PREFIX", NAME_PREFIX).strip()
CACHE_MOUNTS = {
    "gradle": "/home/runner/.gradle",           # Gradle dependencies, wrapper distributions
    "tools": "/home/runner/_work/_tool",        # setup-java/-node/-python/-go downloads
    "cache": "/home/runner/.cache",             # pip, go-build, yarn, uv, ...
    "npm": "/home/runner/.npm",
    "m2": "/home/runner/.m2",                   # Maven
    "android-sdk": "/opt/android-sdk",          # SDK packages Gradle installs (NDK, ...)
}
# Caching proxy (the "proxy" compose service): runners send HTTP/HTTPS through it,
# so files any job downloads are fetched upstream once and then served from its
# cache. Its container sits on Docker's default bridge network, like the runners,
# and is found by name at every runner start; if it isn't running, runners start
# without it. Set CACHE_PROXY=false to turn off.
CACHE_PROXY = os.environ.get("CACHE_PROXY", "true").strip().lower() not in ("0", "false", "no", "off")
CACHE_PROXY_CONTAINER = os.environ.get("CACHE_PROXY_CONTAINER", f"{NAME_PREFIX}-proxy").strip()
CACHE_PROXY_CERT_VOLUME = os.environ.get("CACHE_PROXY_CERT_VOLUME", f"{NAME_PREFIX}-proxy-cert").strip()
CACHE_PROXY_PORT = 3128
CACHE_PROXY_CERT_DIR = "/etc/ldr-proxy"
# The proxy is also the runners' default gateway, so web traffic from tools that
# ignore the proxy variables (Maven, ...) is cached too. Only when the proxy says
# its gateway is set up (this file exists in it). Set CACHE_PROXY_GATEWAY=false
# to leave runners on Docker's normal route.
CACHE_PROXY_GATEWAY = os.environ.get("CACHE_PROXY_GATEWAY", "true").strip().lower() not in ("0", "false", "no", "off")
CACHE_PROXY_GATEWAY_READY = "/run/ldr-gateway"
# The proxy's management API (proxy/cache_manager.py): HTTP over a Unix socket in a
# volume only the proxy and this container mount, so jobs can't reach it.
CACHE_API_SOCKET = os.environ.get("CACHE_API_SOCKET", "/run/ldr-cache/api.sock")

# Docker hosts: an agent on each starts the runners there (see docs/multi-machine-setup.md).
# Host ids: lowercase letters, digits and "-". This machine's id is HOST_NAME.
HOST_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
HOST_NAME = (os.environ.get("HOST_NAME", "").strip().lower() or "local")
# What runs on this machine (docker compose reads the same setting): dispatcher, agent or both.
# With both, the dispatcher adds this machine's agent by itself (see ensure_local_agent).
PROFILES = {p.strip().lower() for p in os.environ.get("COMPOSE_PROFILES", "dispatcher,agent").split(",")}
LOCAL_AGENT = "agent" in PROFILES
# Volume through which the dispatcher gives this machine's agent its key and certificate
LOCAL_AGENT_DIR = Path(os.environ.get("LOCAL_AGENT_DIR", "/run/ldr-local-agent"))
LOCAL_DISPATCHER_URL = os.environ.get("LOCAL_DISPATCHER_URL", "https://dispatcher:8443").strip()
# HTTPS port the agents call (AGENT_PUBLISH says on which address of this machine). Agents,
# their keys and per-host limits are kept in AGENTS_FILE (see hosts_cli); the TLS certificate
# the agents pin is created on first start in AGENT_TLS_DIR.
AGENT_PORT = _env_int("AGENT_PORT", 0) or 8443
AGENT_PUBLISH_PORT = _env_int("AGENT_PUBLISH_PORT", 8443)
AGENTS_FILE = Path(os.environ.get("AGENTS_FILE", "/run/secrets/dashboard/agents.json"))
AGENT_TLS_DIR = Path(os.environ.get("AGENT_TLS_DIR", "/run/secrets/dashboard"))
AGENT_SYNC_SECONDS = _env_int("AGENT_SYNC_SECONDS", 5)
# A host that hasn't synced this long is offline: it gets no work, and its runners stop counting.
AGENT_OFFLINE_SECONDS = _env_int("AGENT_OFFLINE_SECONDS", 30)
# Starting a runner can take minutes (a first job fills its cache volumes, or the disk is
# busy). The agent reports each start under way, and the dispatcher waits as long as it does,
# up to START_MAX_SECONDS. A start that isn't reported for START_CONFIRM_SECONDS, or whose
# host went offline, is given up at once: the agent cleans it up, the job starts elsewhere.
START_CONFIRM_SECONDS = _env_int("START_CONFIRM_SECONDS", 120)
START_MAX_SECONDS = _env_int("START_MAX_SECONDS", 900)
# After a failed start, other hosts are preferred for that repo for this long.
START_FAILED_AVOID_SECONDS = 600
# A runner that should be gone but is still reported is killed again after this long.
KILL_AGAIN_SECONDS = 20
# Agent on another machine than the dispatcher: where the dispatcher is, and the key and
# dispatcher certificate it was given. Empty: the dispatcher is on this machine.
DISPATCHER_URL = os.environ.get("DISPATCHER_URL", "").strip()
AGENT_KEY_FILE = Path(os.environ.get("AGENT_KEY_FILE", "/run/secrets/agent/agent.key"))
AGENT_CERT_FILE = Path(os.environ.get("AGENT_CERT_FILE", "/run/secrets/agent/dispatcher.crt"))

# Agent: delete unused images and build cache older than this many hours, once a day while
# no job runs. 0: only when an owner asks for it in the dashboard.
CLEANUP_KEEP_HOURS = _env_int("CLEANUP_KEEP_HOURS", 0)
CLEANUP_EVERY_SECONDS = 86400
# Dashboard: warn about a host above these
DISK_WARN_PERCENT = _env_int("DISK_WARN_PERCENT", 85)
TEMP_WARN_CELSIUS = _env_int("TEMP_WARN_CELSIUS", 80)
# Images with this label are never cleaned up: no container uses the runner image between jobs.
KEEP_LABEL = "ldr.keep"


def config_problems() -> list[str]:
    """Settings that can't work, so the dispatcher stops at start instead of misbehaving."""
    out = []
    labels = {l.lower() for l in RUNNER_LABELS}
    if REQUIRED_LABEL not in labels:
        out.append(f"REQUIRED_LABEL ({REQUIRED_LABEL!r}) must be one of RUNNER_LABELS, or no job would be taken")
    if CLAIM_DELAY_SECONDS < 0:
        out.append("CLAIM_DELAY_SECONDS must be 0 or more")
    if not 0 <= MAX_RUNNERS <= MAX_RUNNERS_LIMIT:
        out.append(f"MAX_RUNNERS must be from 0 to {MAX_RUNNERS_LIMIT}")
    if not 0 < START_CONFIRM_SECONDS <= START_MAX_SECONDS:
        out.append("START_CONFIRM_SECONDS must be above 0 and at most START_MAX_SECONDS")
    if not 1 <= DISK_WARN_PERCENT <= 100:
        out.append("DISK_WARN_PERCENT must be from 1 to 100")
    if not HOST_ID_RE.fullmatch(HOST_NAME):
        out.append("HOST_NAME may only have lowercase letters, digits and -, at most 32")
    return out


def image_problems() -> list[str]:
    """What is wrong with this host's RUNNER_IMAGES."""
    base = {l.lower() for l in RUNNER_LABELS}
    return ([f"RUNNER_IMAGES: {n!r} isn't a valid image name" for n in RUNNER_IMAGES if not IMAGE_NAME_RE.fullmatch(n)]
            + [f"RUNNER_IMAGES: {n!r} is one of RUNNER_LABELS, which every runner has" for n in RUNNER_IMAGES if n in base])


def software_version() -> str:
    """Short hash of this program, to see in the dashboard which agents need an update."""
    try:
        return hashlib.sha256(Path(__file__).read_bytes().replace(b"\r\n", b"\n")).hexdigest()[:10]
    except OSError:
        return ""


SOFTWARE_VERSION = software_version()

# container labels
L_IMAGE = "gh-dispatcher.image"
L_APP = "gh-dispatcher"
L_OWNER = "gh-dispatcher.owner"
L_REPO = "gh-dispatcher.repo"
L_RUNNER_ID = "gh-dispatcher.runner-id"
L_CREATED = "gh-dispatcher.created"
L_CACHE_SLOT = "gh-dispatcher.cache-slot"
# On what a job made with `docker`: its runner's short container id (runner/docker-label.sh)
L_JOB_OF = "gh-dispatcher.job-of"
L_COMPOSE_DIR = "com.docker.compose.project.working_dir"
L_COMPOSE_PROJECT = "com.docker.compose.project"
JOB_WORK_DIR = "/home/runner/_work"

log = logging.getLogger("dispatcher")

DASHBOARD_PORT = _env_int("DASHBOARD_PORT", 8080)
WEB_DIR = Path(__file__).with_name("web")
# Dashboard login: one "username:scrypt$...[:totp=BASE32]" line per user (see users_cli)
DASHBOARD_USERS_FILE = Path(os.environ.get("DASHBOARD_USERS_FILE", "/run/secrets/dashboard/users.txt"))
DASHBOARD_TOKEN_HOURS = float(os.environ.get("DASHBOARD_TOKEN_HOURS", "12"))
# Seeded on first start when there are no users. Must be changed at first sign-in.
DASHBOARD_DEFAULT_OWNER = os.environ.get("DASHBOARD_DEFAULT_OWNER", "admin").strip() or "admin"
DASHBOARD_DEFAULT_PASSWORD = os.environ.get("DASHBOARD_DEFAULT_PASSWORD", "admin")
# Settings changed in the dashboard (they override the defaults from the environment)
DASHBOARD_SETTINGS_FILE = Path(os.environ.get("DASHBOARD_SETTINGS_FILE", "/run/secrets/dashboard/settings.json"))
# HS256 key that signs dashboard sign-in tokens (JWT); created on first start
DASHBOARD_JWT_KEY_FILE = Path(os.environ.get("DASHBOARD_JWT_KEY_FILE", "/run/secrets/dashboard/jwt.key"))
# Set to true only when the dashboard is served over HTTPS (e.g. behind a proxy)
DASHBOARD_COOKIE_SECURE = os.environ.get("DASHBOARD_COOKIE_SECURE", "").strip().lower() in ("1", "true", "yes")
# Whether other computers may open the dashboard, if its port is published for them
# (DASHBOARD_PUBLISH). Default for the owners' switch in the dashboard settings.
DASHBOARD_EXTERNAL = os.environ.get("DASHBOARD_EXTERNAL", "true").strip().lower() not in ("0", "false", "no", "off")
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

    def delete_runner(self, full: str, runner_id: int | str) -> bool:
        """False if the registration may still be there, for example because a job runs on it."""
        try:
            r = self._req("DELETE", f"/repos/{full}/actions/runners/{runner_id}")
            if r.status_code not in (204, 404, 422):
                log.warning("delete runner %s on %s: HTTP %s", runner_id, full, r.status_code)
            return r.status_code in (204, 404)
        except Exception as e:  # best effort
            log.warning("delete runner %s on %s failed: %s", runner_id, full, e)
            return False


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
def base_labels() -> set[str]:
    return {l.lower() for l in RUNNER_LABELS}


def job_type(job_labels: list[str], types=()) -> str | None:
    """The job type label of a job this dispatcher takes, "" if it has none, or None if the job
    isn't for this dispatcher. `types`: the job types it has images for."""
    labels = {l.lower() for l in job_labels}
    extra = labels - base_labels()
    if REQUIRED_LABEL not in labels or len(extra) > 1 or not extra <= set(types):
        return None
    return extra.pop() if extra else ""


def wants_us(job_labels: list[str], types=()) -> bool:
    return job_type(job_labels, types) is not None


def image_for(full: str, jtype: str, rules: list[dict]) -> str:
    """Image for a job: the repo's for this job type, the job type's own, the repo's for jobs
    without a type, or "" for the standard image."""
    mine = {x["type"]: x["image"] for x in rules if x["repo"].lower() == full.lower()}
    if jtype:
        return mine.get(jtype, jtype)
    return mine.get("", "")


def uncovered(jobs: list[dict], runners: list[dict]) -> list[dict]:
    """`jobs` minus one for each of these free runners that can take it. Jobs with a type choose
    first, and jobs without one prefer a runner without one."""
    free = [{l.get("name", "").lower() for l in r["labels"]} if "labels" in r else base_labels() for r in runners]
    taken = set()
    for i in sorted(range(len(jobs)), key=lambda i: -len(jobs[i]["labels"])):
        fits = [f for f in free if {l.lower() for l in jobs[i]["labels"]} <= f]
        if fits:
            free.remove(min(fits, key=len))
            taken.add(i)
    return [j for i, j in enumerate(jobs) if i not in taken]


def without_covered(jobs: list[dict], others: list[dict]) -> list[dict]:
    """`jobs` minus one for each idle, online runner of another dispatcher that fits it."""
    return uncovered(jobs, [r for r in others if r.get("status") == "online" and not r.get("busy") and r.get("labels")])


def our_containers(dk: docker.DockerClient, all_: bool = True):
    return dk.containers.list(all=all_, filters={"label": f"{L_APP}={NAME_PREFIX}"})


def free_cache_slot(containers, full: str, reserved=()) -> int:
    """Lowest slot of repo `full` that no container of ours holds and that isn't `reserved`.
    Exited ones count until reaped, so a slot is never handed out while a container may
    still use it."""
    used = set(reserved)
    for c in containers:
        if c.labels.get(L_REPO) != full:
            continue
        try:
            used.add(int(c.labels.get(L_CACHE_SLOT, "")))
        except (TypeError, ValueError):
            pass
    slot = 0
    while slot in used:
        slot += 1
    return slot


def cache_volume(full: str, vol: str, slot: int) -> str:
    """<prefix>-<owner>_<repo>-<vol>-<slot>. Owner names can't contain "_" or ".",
    so the first "_" always separates owner and repo and names never collide."""
    owner, repo = full.split("/", 1)
    return f"{CACHE_VOLUME_PREFIX}-{owner}_{repo}-{vol}-{slot}".lower()


def cache_proxy(dk: docker.DockerClient) -> dict | None:
    """The running caching proxy on the default bridge, or None:
    {"url": "http://<ip>:3128", "ip": ..., "image": <image name>, "gateway": bool}."""
    try:
        c = dk.containers.get(CACHE_PROXY_CONTAINER)
        if c.status != "running":
            return None
        ip = c.attrs["NetworkSettings"]["Networks"]["bridge"]["IPAddress"]
        # By name, not c.image: after a rebuild the image this container was started
        # from is gone, and looking it up fails until the proxy is recreated.
        image = c.attrs["Config"]["Image"]
    except Exception as e:
        log.debug("caching proxy %s: %s", CACHE_PROXY_CONTAINER, e)
        return None
    if not ip:
        return None
    gateway = False
    if CACHE_PROXY_GATEWAY:
        try:
            gateway = c.exec_run(["test", "-e", CACHE_PROXY_GATEWAY_READY]).exit_code == 0
        except Exception as e:
            log.debug("caching proxy gateway check: %s", e)
    return {"url": f"http://{ip}:{CACHE_PROXY_PORT}", "ip": ip,
            "image": image, "gateway": gateway}


def route_via_gateway(dk: docker.DockerClient, runner, proxy: dict) -> bool:
    """Make the proxy the default gateway of the runner's network. A short-lived
    helper (the proxy's image, which has `ip`) joins the runner's network with
    NET_ADMIN; the runner itself never gets it, so jobs can't change the route."""
    try:
        dk.containers.run(proxy["image"], entrypoint=["ip", "route", "replace", "default", "via", proxy["ip"]],
                          network_mode=f"container:{runner.id}", cap_add=["NET_ADMIN"],
                          user="root", remove=True)
        return True
    except Exception as e:
        log.warning("could not route %s through the caching proxy: %s", runner.name, e)
        return False


def kill_container(c) -> None:
    try:
        c.kill()
    except Exception:
        pass
    try:
        c.remove(force=True)
    except Exception:
        pass


def _label_float(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def container_view(c) -> dict:
    """What the dispatcher needs to know about one runner container, on any host."""
    lb = c.labels or {}
    return {"name": c.name, "status": c.status, "owner": lb.get(L_OWNER, ""), "repo": lb.get(L_REPO, ""),
            "runner_id": lb.get(L_RUNNER_ID) or "", "created": _label_float(lb.get(L_CREATED)),
            "cache_slot": lb.get(L_CACHE_SLOT, ""), "image": lb.get(L_IMAGE, ""), "started": _started_at(c)}


def _started_at(c) -> float:
    """When the container last started, or 0. Later than its L_CREATED label if that was slow."""
    try:
        t = c.attrs["State"]["StartedAt"]
        return max(0.0, datetime.fromisoformat(t[:19] + "+00:00").timestamp())
    except (AttributeError, KeyError, TypeError, ValueError):
        return 0.0


RUNNER_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
REPO_RE = re.compile(r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9_.-]{1,100}")


class StartCancelled(Exception):
    """The runner isn't wanted any more; its half-made container is to be removed."""


class RunnerStart:
    """One runner start under way on this host: how far it is, and what to undo if it fails."""

    def __init__(self, name: str, owner: str, repo: str, runner_id: str, image: str = ""):
        self.image = image                     # a name from RUNNER_IMAGES; "": the standard image
        self.name, self.owner, self.repo, self.runner_id = name, owner, repo, runner_id
        self.began = self.stage_at = time.time()
        self.stage = "waiting for Docker"
        self.cancelled = ""                    # why it isn't wanted any more
        self.slot: int | None = None           # cache slot held
        self.new_volumes: list[str] = []       # made by this start, and maybe not filled completely

    def at(self, stage: str) -> None:
        """Enter a stage; stops here if the start was cancelled."""
        if self.cancelled:
            raise StartCancelled(self.cancelled)
        self.stage, self.stage_at = stage, time.time()

    def view(self) -> dict:
        now = time.time()
        return {"name": self.name, "owner": self.owner, "repo": self.repo, "runner_id": self.runner_id,
                "image": self.image, "stage": "cleaning up" if self.cancelled else self.stage, "cancelled": bool(self.cancelled),
                "seconds": round(now - self.began, 1), "stage_seconds": round(now - self.stage_at, 1)}


def start_runner(dk: docker.DockerClient, sock_gid: int, owner: str, full: str, name: str,
                 runner_id, jit_config: str, limits: dict, start: RunnerStart | None = None,
                 reserve=None):
    """Start one JIT runner container on this Docker host. Everything that differs
    between hosts (cache slot, caching proxy and gateway, socket group) is looked up
    here, on the host that runs it. Raises if the container can't be started; the caller
    then calls discard_start. `reserve(start, list_containers)` picks the cache slot when
    other starts may be under way."""
    start = start or RunnerStart(name, owner, full, str(runner_id))
    start.at("waiting for Docker")
    image, needs = RUNNER_IMAGE, ImageNeeds({})
    if start.image:
        image = image_ref(start.image)
        needs = ImageNeeds(dk.images.get(image).labels)
        limits = needs.raise_limits(limits)
    labels = {L_APP: NAME_PREFIX, L_OWNER: owner, L_REPO: full,
              L_RUNNER_ID: str(runner_id), L_CREATED: str(time.time()), L_IMAGE: start.image}
    volumes = {DOCKER_SOCK: {"bind": DOCKER_SOCK, "mode": "rw"}}
    if CACHE_VOLUMES:
        listing = lambda: our_containers(dk)
        slot = reserve(start, listing) if reserve else free_cache_slot(listing(), full)
        labels[L_CACHE_SLOT] = str(slot)
        ours = []
        for vol, path in CACHE_MOUNTS.items():
            if vol in needs.skip_caches:
                continue
            # Downloads are shared by all images. The SDK comes from the image, so it isn't.
            own = f"{vol}-{start.image}" if start.image and vol == "android-sdk" else vol
            ours.append(cache_volume(full, own, slot))
            volumes[ours[-1]] = {"bind": path, "mode": "rw"}
        try:
            there = {v.name for v in dk.volumes.list(filters={"name": f"{CACHE_VOLUME_PREFIX}-"})}
            start.new_volumes = [v for v in ours if v not in there]
        except Exception as e:
            log.debug("cache volumes: %s", e)      # unknown: then none is ever deleted
    environment = {"JIT_CONFIG": jit_config}
    proxy = cache_proxy(dk) if CACHE_PROXY else None
    if proxy:
        environment["LDR_PROXY"] = proxy["url"]
        volumes[CACHE_PROXY_CERT_VOLUME] = {"bind": CACHE_PROXY_CERT_DIR, "mode": "ro"}
        if needs.no_gateway:
            proxy["gateway"] = False
        if proxy["gateway"]:
            # The entrypoint waits for this route before the job starts.
            environment["LDR_GATEWAY"] = proxy["ip"]
    elif CACHE_PROXY:
        log.warning("caching proxy %s is not running: %s runs without it", CACHE_PROXY_CONTAINER, name)
    # Docker copies the image's files into new cache volumes here, which can take minutes.
    start.at("creating container and filling new caches" if start.new_volumes else "creating container")
    runner = dk.containers.create(
        image, name=name,
        environment=environment,
        labels=labels,
        volumes=volumes,
        group_add=[str(sock_gid)],
        extra_hosts=host_alias(dk),
        **({"devices": [f"{KVM_DEVICE}:{KVM_DEVICE}:rwm"]} if needs.kvm else {}),
        **limits,
    )
    start.new_volumes = []                         # complete: worth keeping whatever happens now
    start.at("starting container")
    runner.start()
    if needs.kvm:
        connect_emulator_modem(dk, runner, image)
    if proxy and proxy["gateway"]:
        start.at("connecting to the caching proxy")
        route_via_gateway(dk, runner, proxy)
    return runner


def host_alias(dk: docker.DockerClient) -> dict:
    """host.docker.internal for the runner: how a job reaches the ports of containers it
    started (Testcontainers, docker run -p). Docker Desktop has that name built in; Docker
    Engine on Linux only with this mapping to the bridge's gateway."""
    try:
        desktop = "docker desktop" in str((dk.info() or {}).get("OperatingSystem") or "").lower()
    except Exception as e:
        log.debug("docker info: %s", e)
        desktop = False
    return {} if desktop else {"host.docker.internal": "host-gateway"}


def image_ref(name: str) -> str:
    return f"{RUNNER_IMAGES_PREFIX}{name}:latest" if name else RUNNER_IMAGE


def own_images(dk) -> dict:
    """This system's runner images that are on this host: name -> image, "" for the standard one."""
    out = {}
    for name in ["", *RUNNER_IMAGES]:
        try:
            out[name] = dk.images.get(image_ref(name))
        except docker.errors.ImageNotFound:
            pass
    return out


class ImageNeeds:
    """What an image's labels ask for its runners. The images are built on this host from its
    own images/ folder, so a job can't set these."""

    def __init__(self, labels: dict | None):
        get = lambda k: str((labels or {}).get(k) or "").strip()
        self.skip_caches = {v.strip() for v in get(SKIP_CACHES_LABEL).split(",")}
        self.kvm = get(KVM_LABEL).lower() == "true"                 # /dev/kvm, for the Android emulator
        self.no_gateway = get(NO_GATEWAY_LABEL).lower() == "true"   # don't route web traffic to the proxy
        self.min_memory = get(MIN_MEMORY_LABEL) if parse_memory(get(MIN_MEMORY_LABEL)) else ""
        try:
            self.min_cpus = int(float(_norm_cpus(get(MIN_CPUS_LABEL)) or 0) * 1e9)
        except ValueError:
            self.min_cpus = 0
        n = get(MAX_RUNNERS_LABEL)
        self.max_runners = int(n) if n.isdecimal() else 0           # at a time on one host; 0: no own limit

    def raise_limits(self, limits: dict) -> dict:
        """The limits for a runner, raised to what the image needs at least. No limit stays no limit."""
        out = dict(limits)
        if out.get("mem_limit") and self.min_memory and parse_memory(out["mem_limit"]) < parse_memory(self.min_memory):
            out["mem_limit"] = self.min_memory
        if out.get("nano_cpus") and out["nano_cpus"] < self.min_cpus:
            # Docker refuses more CPUs than the host has
            out["nano_cpus"] = max(out["nano_cpus"], min(self.min_cpus, int((os.cpu_count() or 1) * 1e9)))
        return out


def images_here(dk, kvm_ready=lambda ref: False) -> tuple[dict[str, float], dict[str, int]]:
    """RUNNER_IMAGES that are built on this host and can run here: when each was built, and how
    many runners of it may run at a time (only those with such a limit). `kvm_ready(image)`
    says whether containers can use KVM."""
    built, most = {}, {}
    for name in RUNNER_IMAGES:
        try:
            image = dk.images.get(image_ref(name))
        except docker.errors.ImageNotFound:
            continue
        needs = ImageNeeds(image.labels)
        if needs.kvm and not kvm_ready(image_ref(name)):
            continue
        t = (image.attrs or {}).get("Created") or ""
        built[name] = datetime.fromisoformat(t[:19] + "+00:00").timestamp() if t[:4] > "1970" else 0.0
        if needs.max_runners:
            most[name] = needs.max_runners
    return built, most


def run_helper(dk, image: str, script: str, network_mode: str = "none", **kwargs) -> None:
    """Run a short script as root in its own container, and always remove that: containers.run()
    leaves it behind if it can't start, as without /dev/kvm. Raises if the script fails."""
    c = dk.containers.create(image, entrypoint=["bash", "-c", script], user="root", network_mode=network_mode, **kwargs)
    try:
        c.start()
        code = c.wait()["StatusCode"]
        if code:
            raise RuntimeError(f"exit code {code}: {c.logs().decode(errors='replace').strip()}")
    finally:
        c.remove(force=True, v=True)


def connect_emulator_modem(dk, runner, image: str) -> None:
    """The Android emulator reaches its simulated modem at ::1, but only finds that address if the
    container has another IPv6 address too (getaddrinfo's AI_ADDRCONFIG). Otherwise Android has no
    SIM and no mobile network. So give the runner a private one, on its loopback interface and
    without a route. As in route_via_gateway, only the helper gets NET_ADMIN."""
    try:
        run_helper(dk, image, f"ip -6 addr add {EMULATOR_IPV6}/128 dev lo", network_mode=f"container:{runner.id}",
                   cap_add=["NET_ADMIN"])
    except Exception as e:
        log.warning("no IPv6 address for %s, so its Android emulator will have no SIM: %s", runner.name, e)


def kvm_works(dk, image: str) -> str:
    """"" if a container can open /dev/kvm, else why not."""
    try:
        run_helper(dk, image, f"exec 3<>{KVM_DEVICE}", devices=[f"{KVM_DEVICE}:{KVM_DEVICE}:rwm"])
        return ""
    except Exception as e:
        return str(e)[:300] or type(e).__name__


def enable_kvm(dk, image: str) -> str:
    """Make sure containers on this host can use KVM: "" or what is wrong. Docker Desktop's
    Linux has the KVM module but doesn't load it, and forgets it at every restart. The module is
    loaded by a short-lived helper from the image that needs it; the runners never get that right."""
    if not kvm_works(dk, image):
        return ""
    try:
        run_helper(dk, image, "modprobe kvm_intel 2>/dev/null || modprobe kvm_amd", cap_add=["SYS_MODULE"],
                   volumes={"/lib/modules": {"bind": "/lib/modules", "mode": "ro"}})
        log.info("loaded the KVM module on this host")
    except Exception as e:
        log.debug("loading the KVM module: %s", e)
    return kvm_works(dk, image)


def discard_start(dk: docker.DockerClient, start: RunnerStart) -> None:
    """Undo a start that failed or isn't wanted: its container, whatever state it is in, and
    cache volumes that Docker may have filled only partly (a later job would trip over them)."""
    try:
        c = dk.containers.get(start.name)
        if (c.labels or {}).get(L_APP) == NAME_PREFIX:
            kill_container(c)
    except docker.errors.NotFound:
        pass
    except Exception as e:
        log.warning("cleaning up %s: %s (tried again later)", start.name, e)
    for v in start.new_volumes:
        try:
            dk.volumes.get(v).remove(force=True)
        except docker.errors.NotFound:
            pass
        except Exception as e:
            log.warning("cleaning up cache volume %s: %s", v, e)


# What a runner's own output says about how far it is.
PROGRESS_RE = re.compile(r"Processing step: DisplayName='(?P<step>.*)'\s*$|: Running job: (?P<job>.*?)\s*$|"
                         r"(?P<waiting>: Listening for Jobs)|(?P<connecting>Connected to GitHub)|"
                         r"(?P<done>: Job .* completed with result: )", re.M)


def runner_progress(c, progress: dict[str, dict]) -> dict:
    """How far a running runner is: {"stage", "job", "step", "stage_seconds"}. Reads only the
    output written since the last look; `progress` keeps what is known per runner."""
    now = time.time()
    p = progress.setdefault(c.name, {"stage": "setting up", "job": "", "step": "", "at": now, "read": None})
    before = (p["stage"], p["job"], p["step"])
    try:
        out = c.logs(**({} if p["read"] is None else {"since": int(p["read"])}))
        p["read"] = now
        for m in PROGRESS_RE.finditer(out.decode("utf-8", "replace") if isinstance(out, bytes) else ""):
            if m["step"] is not None:
                p.update(stage="running job", step=m["step"][:200])
            elif m["job"] is not None:
                p.update(stage="running job", job=m["job"][:200])
            elif m["waiting"]:
                p.update(stage="waiting for a job")
            elif m["connecting"]:
                p.update(stage="connecting to GitHub")
            else:
                p.update(stage="finishing", step="")
    except Exception as e:
        log.debug("output of %s: %s", c.name, e)
    if (p["stage"], p["job"], p["step"]) != before:
        p["at"] = now
    return {"stage": p["stage"], "job": p["job"], "step": p["step"], "stage_seconds": round(now - p["at"], 1)}


def cache_volume_names(dk: docker.DockerClient) -> set[str]:
    """Names of this host's per-repo cache volumes (to prefer hosts that have a repo's cache)."""
    try:
        return {v.name for v in dk.volumes.list(filters={"name": f"{CACHE_VOLUME_PREFIX}-"})
                if isinstance(v.name, str)}
    except Exception as e:
        log.debug("cache volumes: %s", e)
        return set()


def has_cache(volume_names: set[str], full: str) -> bool:
    return any(cache_volume(full, vol, 0) in volume_names for vol in CACHE_MOUNTS)


# --------------------------------------------------------------------------- #
# Runtime settings: owners override environment defaults from the dashboard
# --------------------------------------------------------------------------- #
SETTINGS_LOCK = threading.Lock()
MIN_RUNNER_MEMORY = 6 * 1024 ** 2          # Docker's minimum memory limit
_MEM_UNITS = {"": 1, "b": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}


def parse_memory(v: str) -> int | None:
    """Bytes for a Docker-style size ("512m", "4g", "1073741824"), or None if invalid."""
    m = re.fullmatch(r"\s*(\d+)\s*([bkmg]?)\s*", str(v), re.IGNORECASE)
    return int(m.group(1)) * _MEM_UNITS[m.group(2).lower()] if m else None


def _norm_max_runners(v):
    if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= MAX_RUNNERS_LIMIT:
        return v
    raise ValueError(f"Max runners must be a whole number from 0 to {MAX_RUNNERS_LIMIT}.")


def _norm_memory(v):
    """"" = no limit, else a size such as 512m or 4g (at least 6m)."""
    if v is None or str(v).strip() == "":
        return ""
    b = parse_memory(v)
    if b is None or b < MIN_RUNNER_MEMORY:
        raise ValueError("Memory per runner must be empty (no limit) or a size such as 512m or 4g, at least 6m.")
    return str(v).strip().lower()


def _norm_cpus(v):
    """"" = no limit, else a positive number of CPUs such as 2 or 1.5."""
    if v is None or str(v).strip() == "":
        return ""
    try:
        f = float(str(v).strip())
    except ValueError:
        f = -1.0
    if not (0.01 <= f <= 1024):
        raise ValueError("CPUs per runner must be empty (no limit) or a number such as 2 or 1.5.")
    return f"{f:g}"


def _norm_paused(v):
    if isinstance(v, bool):
        return v
    raise ValueError("Paused must be true or false.")


def _norm_external(v):
    if isinstance(v, bool):
        return v
    raise ValueError("Access from other computers must be true or false.")


MAX_IMAGE_RULES = 100


def _norm_image_rules(v):
    """[{"repo": "owner/repo", "type": job type or "", "image": name or "" for the standard one}]"""
    if not isinstance(v, list) or len(v) > MAX_IMAGE_RULES:
        raise ValueError(f"Image rules must be a list of at most {MAX_IMAGE_RULES}.")
    out = {}
    for x in v:
        x = x if isinstance(x, dict) else {}
        repo, jtype, image = (str(x.get(k) or "").strip() for k in ("repo", "type", "image"))
        jtype, image = jtype.lower(), image.lower()
        if not REPO_RE.fullmatch(repo):
            raise ValueError(f"{repo or 'An empty repo'} isn't a repo name such as owner/repo.")
        for what, n in (("job type", jtype), ("image", image)):
            if n and not IMAGE_NAME_RE.fullmatch(n):
                raise ValueError(f"{n} isn't a valid {what}: use lowercase letters, digits, -, _ and dots.")
        if jtype in base_labels():
            raise ValueError(f"{jtype} is a label every runner has, so it can't be a job type.")
        if (repo.lower(), jtype) in out:
            raise ValueError(f"{repo} has two rules for " + (f"job type {jtype}." if jtype else "jobs without a type."))
        out[repo.lower(), jtype] = {"repo": repo, "type": jtype, "image": image}
    return [out[k] for k in sorted(out)]


# key -> (default from the environment, normalizer that raises ValueError)
RUNTIME_SETTINGS = {
    "paused": (lambda: False, _norm_paused),
    "runner_memory": (lambda: RUNNER_MEMORY, _norm_memory),
    "runner_cpus": (lambda: RUNNER_CPUS, _norm_cpus),
    "image_rules": (lambda: [], _norm_image_rules),
    "external_access": (lambda: DASHBOARD_EXTERNAL, _norm_external),
}


def load_settings(path: Path | None = None) -> dict:
    """Overrides saved from the dashboard. Missing or unreadable file: no overrides."""
    path = path or DASHBOARD_SETTINGS_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        log.warning("settings: ignoring unreadable %s: %s", path, e)
        return {}
    return data if isinstance(data, dict) else {}


def save_settings(settings: dict, path: Path | None = None) -> None:
    path = path or DASHBOARD_SETTINGS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(settings, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def _override(settings: dict, key: str):
    """The saved override for key if it is valid, else None."""
    if key not in settings:
        return None
    try:
        return RUNTIME_SETTINGS[key][1](settings[key])
    except ValueError:
        log.warning("settings: ignoring invalid %s=%r", key, settings[key])
        return None


def setting(key: str):
    """Value in force: the dashboard override if set and valid, else the environment default.
    Read every time, so changes apply without a restart."""
    v = _override(load_settings(), key)
    return RUNTIME_SETTINGS[key][0]() if v is None else v


def paused() -> bool:
    """Paused: no new runners are started, so no new jobs are taken; running jobs finish.
    Kept in the settings file, so it survives a dispatcher restart (e.g. while deploying)."""
    return setting("paused")


def runner_limits(host: dict | None = None) -> dict:
    """docker run kwargs for the memory and CPU limits in force (applied to new runners).
    `host`: a host's AGENTS_FILE entry, whose own limits come before the general ones."""
    kwargs = {}
    own = lambda key: setting(key) if (host or {}).get(key) is None else host[key]
    mem, cpus = own("runner_memory"), own("runner_cpus")
    if mem:
        kwargs["mem_limit"] = mem
    if cpus:
        kwargs["nano_cpus"] = int(float(cpus) * 1e9)
    return kwargs


def runner_settings() -> dict:
    saved = load_settings()
    out = {}
    for key, (default, _) in RUNTIME_SETTINGS.items():
        ov = _override(saved, key)
        out[key] = {"value": default() if ov is None else ov, "default": default(),
                    "overridden": ov is not None}
    return {"settings": out}


def update_settings(actor: str, changes: dict) -> tuple[int, dict]:
    """Dashboard, owners only: {key: value} sets an override, {key: None} goes back to the
    environment default. All changes are checked first; nothing is saved if one is invalid.
    Lowering a limit never touches running jobs; it only applies to runners started later."""
    unknown = [k for k in changes if k not in RUNTIME_SETTINGS]
    if unknown or not changes:
        return 400, {"message": "Unknown setting." if unknown else "Nothing to change."}
    clean = {}
    try:
        for k, v in changes.items():
            clean[k] = None if v is None else RUNTIME_SETTINGS[k][1](v)
    except ValueError as e:
        return 400, {"message": str(e)}
    with SETTINGS_LOCK:
        settings = load_settings()
        for k, v in clean.items():
            if v is None:
                settings.pop(k, None)
            else:
                settings[k] = v
        try:
            save_settings(settings)
        except OSError as e:
            log.error("settings: can't write %s: %s", DASHBOARD_SETTINGS_FILE, e)
            return 500, {"message": "Can't save: the settings file isn't writable by the dispatcher "
                                    "(is the secrets/dashboard mount read-only?)."}
    show = lambda k, v: f"{len(v or [])} rules" if k == "image_rules" else "default" if v is None else (repr(v) if v != "" else "no limit")
    pause = clean.pop("paused", "unchanged")
    if pause != "unchanged":
        what = "paused new jobs" if pause else "resumed new jobs"
        log.warning("settings: %s %s", actor, what)
        add_event("info", "dashboard", f"{actor} {what}")
    ext = "unchanged"
    if "external_access" in clean:
        ext = clean.pop("external_access")
        ext = DASHBOARD_EXTERNAL if ext is None else ext
        what = f"turned {'on' if ext else 'off'} dashboard access from other computers"
        log.warning("settings: %s %s", actor, what)
        add_event("warning", "dashboard", f"{actor} {what}")
    if clean:
        what = ", ".join(f"{k}={show(k, v)}" for k, v in clean.items())
        log.warning("settings: %s set %s", actor, what)
        add_event("info", "dashboard", f"{actor} changed runner settings: {what}")
    if clean:
        message = "Saved. This applies to runners started from now on."
    elif ext != "unchanged":
        message = ("Saved. Other computers can open the dashboard." if ext else
                   "Saved. Only this machine can open the dashboard now (or an SSH tunnel to it).")
    else:
        message = ("Paused: no new jobs are taken. Running jobs finish normally." if pause
                   else "Resumed: queued jobs will be picked up.")
    return 200, dict(runner_settings(), paused=paused(), message=message)


# --------------------------------------------------------------------------- #
# Cache management: the dashboard's access to the caching proxy's API
# --------------------------------------------------------------------------- #
class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float):
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def cache_api(method: str, path: str, body: dict | None = None, timeout: float = 30) -> tuple[int, dict]:
    """Call the caching proxy's API. 503 if the proxy isn't running."""
    conn = UnixHTTPConnection(CACHE_API_SOCKET, timeout)
    try:
        conn.request(method, path, None if body is None else json.dumps(body),
                     {"Content-Type": "application/json"})
        r = conn.getresponse()
        out = json.loads(r.read())
        return r.status, out if isinstance(out, dict) else {}
    except TimeoutError:
        return 504, {"message": "The caching proxy is taking too long to answer. Try again in a minute."}
    except (OSError, http.client.HTTPException, ValueError) as e:
        log.warning("cache API: %s %s failed: %s", method, path.split("?", 1)[0], e)
        return 503, {"message": "The caching proxy isn't running, or is still starting."}
    finally:
        conn.close()


def host_cache_api(agents: "Agents", host: str, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    """The cache API of `host` through its agent. "": this machine's, or else the first host."""
    host = host or agents.default_host()
    if not host:
        return 503, {"message": "There are no Docker hosts yet. Add one on the dashboard."}
    if not HOST_ID_RE.fullmatch(host):
        return 400, {"message": f"Unknown host {host[:40]!r}."}
    return agents.cache_request(host, method, path, body)


def change_cache(actor: str, action: str, body: dict, host: str, agents: "Agents") -> tuple[int, dict]:
    """Owners only: "settings" (size, extensions) or "cleanup" (delete old files) of a host's cache."""
    host = host or agents.default_host()
    on = f" on {host}"
    if action == "settings":
        code, out = host_cache_api(agents, host, "PUT", "/v1/settings", body)
        what = f"changed cache settings{on}: " + ", ".join(
            f"{k}={'default' if v is None else repr(v)}" for k, v in body.items())
    else:
        code, out = host_cache_api(agents, host, "POST", "/v1/cleanup", body)
        what = (f"deleted {out.get('files')} cached files older than {body.get('older_than_days')} days{on} "
                f"({(out.get('bytes') or 0) / 1048576:.1f} MB)")
    if code == 200 and not out.get("dry_run"):
        log.warning("cache: %s %s", actor, what)
        add_event("info", "dashboard", f"{actor} {what}")
    return code, out


# --------------------------------------------------------------------------- #
# Docker hosts: one agent per host, managed by this dispatcher
# --------------------------------------------------------------------------- #
# The agent calls the dispatcher (outbound only) every AGENT_SYNC_SECONDS over HTTPS:
# it reports its runner containers and health, and gets back the commands to run
# (start a runner with its JIT config, kill one) and when each of its runners' repos
# was last confirmed private. The agent pins the dispatcher's certificate; each
# agent has its own key. The agent stops its runners by itself when their repo was
# not confirmed private for WATCHDOG_FAIL_CLOSED_SECONDS, e.g. if the dispatcher is gone.
AGENTS_LOCK = threading.Lock()   # serializes writes to AGENTS_FILE in this process
AGENT_SYNC_PATH = "/agent/v1/sync"
# Version of what agent and dispatcher send each other. A dispatcher refuses agents of
# another version, with a message saying to update both.
AGENT_PROTOCOL = 3
AGENT_MAX_BODY = 2 * 1024 * 1024
# What the dashboard asks of a host (its cache page, logs, a clean-up): the dispatcher passes
# the call to that host's agent, which sends the answer back with its next sync.
RELAY_SECONDS = 20          # how long the dashboard waits for a host's answer
RELAY_CLEANUP_SECONDS = 630 # ... for a clean-up, which may take up to 600 s there
RELAY_MAX_WAITING = 4       # calls waiting per host; more are refused with 429
ANSWER_MAX = 1024 * 1024    # a bigger answer from an agent becomes a 502
# The only cache API calls an agent makes for the dispatcher.
CACHE_AGENT_CALLS = {("GET", "/v1/status"), ("GET", "/v1/entries"), ("GET", "/v1/settings"),
                     ("PUT", "/v1/settings"), ("POST", "/v1/cleanup")}
# The only other things an agent does for the dashboard (see agent_action).
AGENT_ACTIONS = ("logs", "cleanup", "restart")
LOG_LINES_MAX = 1000
LOG_BYTES_MAX = 256 * 1024
AGENT_HEARTBEAT_FILE = Path(os.environ.get("AGENT_HEARTBEAT_FILE", "/tmp/ldr-agent-ok"))


def key_hash(key: str) -> str:
    return hashlib.sha256((key or "").encode()).hexdigest()


HOST_LIMITS = {"runner_memory": _norm_memory, "runner_cpus": _norm_cpus}   # a host's own limits


def load_agents_config(path: Path | None = None) -> dict[str, dict]:
    """{host id: {"key_sha256", "max_runners", "drain", "runner_memory", "runner_cpus"}} from
    AGENTS_FILE; invalid entries are skipped. runner_memory/runner_cpus None: the general limit."""
    path = path or AGENTS_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        log.warning("agents: ignoring unreadable %s: %s", path, e)
        return {}
    hosts = data.get("hosts") if isinstance(data, dict) else None
    out = {}
    for hid, h in (hosts.items() if isinstance(hosts, dict) else ()):
        if not (isinstance(hid, str) and HOST_ID_RE.fullmatch(hid) and isinstance(h, dict)):
            continue
        key = h.get("key_sha256")
        if not (isinstance(key, str) and re.fullmatch(r"[0-9a-f]{64}", key)):
            continue
        try:
            limit = _norm_max_runners(h.get("max_runners", 0))
        except ValueError:
            limit = 0
        out[hid] = {"key_sha256": key, "max_runners": limit, "drain": h.get("drain") is True}
        for k, norm in HOST_LIMITS.items():
            try:
                out[hid][k] = None if h.get(k) is None else norm(h[k])
            except ValueError:
                out[hid][k] = None
    return out


def save_agents_config(hosts: dict[str, dict], path: Path | None = None) -> None:
    path = path or AGENTS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({"hosts": hosts}, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def _as_list(v) -> list:
    return v[:1000] if isinstance(v, list) else []


def _clean_view(x) -> dict | None:
    """A container as an agent reported it, with only the fields and sizes we expect."""
    if not isinstance(x, dict) or not isinstance(x.get("name"), str) or not RUNNER_NAME_RE.fullmatch(x["name"]):
        return None
    s = lambda k, n: str(x.get(k) or "")[:n]
    return {"name": x["name"], "status": s("status", 20), "owner": s("owner", 39), "repo": s("repo", 141),
            "runner_id": s("runner_id", 20), "created": _label_float(x.get("created")),
            "cache_slot": s("cache_slot", 6), "started": _label_float(x.get("started")),
            "image": s("image", 40), "stage": s("stage", 60), "job": s("job", 200), "step": s("step", 200),
            "stage_seconds": _num(x.get("stage_seconds"), 1e8)}


def _clean_start(x) -> dict | None:
    """A start under way as an agent reported it."""
    v = _clean_view(x)
    if v is None:
        return None
    return {k: v[k] for k in ("name", "owner", "repo", "runner_id", "image", "stage", "stage_seconds")} | {
        "cancelled": x.get("cancelled") is True, "seconds": _num(x.get("seconds"), 1e8) or 0.0}


def _clean_images(x) -> dict[str, float]:
    """Images a host has: name -> when it was built."""
    return {n: _num(t, 1e11) or 0.0 for n, t in list(x.items())[:100]
            if isinstance(n, str) and IMAGE_NAME_RE.fullmatch(n)} if isinstance(x, dict) else {}


def _clean_most(x) -> dict[str, int]:
    """How many runners of an image may run at a time on a host, for images with such a limit."""
    return {n: v for n, v in list(x.items())[:100] if isinstance(n, str) and IMAGE_NAME_RE.fullmatch(n)
            and isinstance(v, int) and not isinstance(v, bool) and v > 0} if isinstance(x, dict) else {}


def _num(v, top: float) -> float | None:
    ok = isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= top
    return round(float(v), 1) if ok else None


def _clean_stats(x) -> dict:
    """A host's health as its agent reported it: known fields only, sane numbers or None."""
    x = x if isinstance(x, dict) else {}
    out = {k: _num(x.get(k), 1e15) for k in ("mem_total", "mem_used", "disk_total", "disk_used")}
    out.update(cpu_percent=_num(x.get("cpu_percent"), 100), temp_c=_num(x.get("temp_c"), 200),
               cpus=_num(x.get("cpus"), 4096))
    out.update({k: str(x.get(k) or "")[:80] for k in ("arch", "docker", "version")})
    return out


ARCH_LABELS = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}


def wrong_arch(arch: str) -> bool:
    """RUNNER_LABELS promise another processor than this host has (x64 on an ARM board, say),
    so jobs sent there would fail."""
    mine = ARCH_LABELS.get(arch.lower())
    return mine is not None and bool(({"x64", "arm64"} - {mine}) & {l.lower() for l in RUNNER_LABELS})


class RemoteHost:
    def __init__(self, hid: str):
        self.id = hid
        self.last_seen = 0.0
        self.containers: list[dict] = []          # as last reported
        self.cache_volumes: set[str] = set()
        self.images: dict[str, float] = {}         # RUNNER_IMAGES built there -> when
        self.image_max: dict[str, int] = {}        # image -> how many of its runners at a time
        self.info: dict = {}                       # image / proxy / gateway ready
        self.stats: dict = _clean_stats(None)      # memory, disk, temperature, ...
        self.refused_at = 0.0                      # last sync refused for its version
        self.commands: list[dict] = []             # sent at the next sync
        self.starting: list[dict] = []             # starts under way, as last reported
        self.pending: dict[str, dict] = {}         # runner name -> start asked for and not finished
        self.unwanted: dict[str, float] = {}       # runner name -> when it was last asked to be killed
        self.failed: dict[str, float] = {}         # repo -> when a start for it last failed here
        self.started: dict[str, tuple] = {}        # runner name -> (owner, repo, runner id)
        self.waiting: dict[str, dict] = {}         # relayed call id -> {"event", "answer"}


class Agents:
    """What the dispatcher knows about the other hosts. Used by the main loop, the
    watchdog thread and the agents' HTTPS threads, so every access takes the lock."""

    def __init__(self, path: Path | None = None):
        self.path = path
        self.started_at = time.time()
        self.lock = threading.RLock()
        self.hosts: dict[str, RemoteHost] = {}
        self.confirmed: dict[str, float] = {}      # repo -> when last verified private
        self.revoked: set[str] = set()             # repos found not private: runners are killed
        self.to_delete: deque = deque()            # (owner, repo, runner id) registrations to delete
        self._cfg: tuple = (None, {})

    def config(self) -> dict[str, dict]:
        """AGENTS_FILE, read again only when it changes (CLI or dashboard edits apply at once).
        Changed means another file (save_agents_config replaces it, so a new inode), size or
        time: two saves can share a time stamp, whose steps are milliseconds or coarser."""
        path = self.path or AGENTS_FILE
        try:
            st = path.stat()
            stamp = (st.st_ino, st.st_size, st.st_mtime_ns)
        except OSError:
            stamp = None
        with self.lock:
            if stamp != self._cfg[0]:
                self._cfg = (stamp, load_agents_config(path) if stamp is not None else {})
            return self._cfg[1]

    def _host(self, hid: str) -> RemoteHost:
        return self.hosts.setdefault(hid, RemoteHost(hid))

    def authenticate(self, hid: str, key: str) -> bool:
        h = self.config().get(hid)
        given = key_hash(key)
        return hmac.compare_digest(given, h["key_sha256"] if h else "0" * 64) and h is not None

    def default_host(self) -> str:
        """This machine's host if it has an agent, else the first one, else ""."""
        ids = sorted(self.config())
        return HOST_NAME if HOST_NAME in ids else (ids[0] if ids else "")

    def settled(self, now: float | None = None) -> bool:
        """False just after a start, until every host had time to say what it is running.
        Before that, live runners would look like leftovers and get deleted."""
        now = now or time.time()
        if now - self.started_at >= AGENT_OFFLINE_SECONDS:
            return True
        with self.lock:
            return all(hid in self.hosts and self.hosts[hid].last_seen for hid in self.config())

    def refused(self, hid: str) -> None:
        """An agent with the right key but another version tried to sync."""
        with self.lock:
            self._host(hid).refused_at = time.time()

    def forget(self, hid: str) -> None:
        """A removed host: drop what is known about it; starts under way are deregistered."""
        with self.lock:
            h = self.hosts.pop(hid, None)
            for p in (h.pending.values() if h else ()):
                self.to_delete.append(p["ids"])

    def confirm(self, full: str, t: float | None = None) -> None:
        with self.lock:
            self.confirmed[full] = t or time.time()
            self.revoked.discard(full)

    def revoke(self, full: str) -> None:
        with self.lock:
            self.revoked.add(full)
            self.confirmed.pop(full, None)

    def queue_start(self, hid: str, cmd: dict, now: float | None = None) -> None:
        now = now or time.time()
        ids = (cmd["owner"], cmd["repo"], cmd["runner_id"])
        with self.lock:
            h = self._host(hid)
            h.commands.append(cmd)
            h.pending[cmd["name"]] = {"ids": ids, "since": now, "deadline": now + START_CONFIRM_SECONDS,
                                      "image": cmd.get("image", ""), "seen": False}   # seen: reported by the agent
            h.started[cmd["name"]] = ids

    def queue_kill(self, hid: str, name: str) -> None:
        with self.lock:
            h = self._host(hid)
            h.commands = [c for c in h.commands if c.get("name") != name]   # drop a start not sent yet
            h.commands.append({"op": "kill", "name": name})
            h.pending.pop(name, None)
            h.unwanted[name] = time.time()      # until the host stops reporting it, see sync

    def discard(self, name: str) -> None:
        """Runner `name` was deregistered, for example because its host went offline and the
        job was started elsewhere: have whichever host has it clean it up, as soon as it can."""
        with self.lock:
            for h in self.hosts.values():
                if name in h.started or any(x["name"] == name for x in h.containers + h.starting):
                    log.info("asking host %s to clean up runner %s", h.id, name)
                    self.queue_kill(h.id, name)
                    h.started.pop(name, None)

    def _give_up(self, h: RemoteHost, name: str, why: str) -> None:
        """A start that didn't work out: have the host clean it up, and free the job."""
        p = h.pending[name]
        self.queue_kill(h.id, name)
        h.started.pop(name, None)
        h.failed[p["ids"][1]] = time.time()
        self.to_delete.append(p["ids"])
        log.warning("host %s: giving up starting runner %s: %s", h.id, name, why)
        add_event("warning", p["ids"][1], f"host {h.id} {why} (runner {name}). It is cleaned up there, and "
                                          f"the job starts again, on another host if one is free")

    def cache_request(self, hid: str, method: str, path: str, body: dict | None = None,
                      timeout: float | None = None) -> tuple[int, dict]:
        """Call host `hid`'s cache API through its agent, and wait for the answer."""
        if timeout is None:
            timeout = RELAY_CLEANUP_SECONDS if path.startswith("/v1/cleanup") else RELAY_SECONDS
        return self.relay(hid, {"op": "cache", "method": method, "path": path, "body": body}, timeout)

    def action_request(self, hid: str, action: str, args: dict) -> tuple[int, dict]:
        """Have host `hid`'s agent run one of AGENT_ACTIONS, and wait for the answer."""
        return self.relay(hid, {"op": "action", "action": action, "args": args},
                          RELAY_CLEANUP_SECONDS if action == "cleanup" else RELAY_SECONDS)

    def relay(self, hid: str, cmd: dict, timeout: float) -> tuple[int, dict]:
        if hid not in self.config():
            return 400, {"message": f"Unknown host {hid[:40]!r}."}
        view = next((v for v in self.views() if v["id"] == hid), None)
        if not view or not view["online"]:
            return 503, {"message": f"{hid} is offline, so it can't be reached."}
        cid = secrets.token_hex(8)
        waiter = {"event": threading.Event(), "answer": None}
        with self.lock:
            h = self._host(hid)
            if len(h.waiting) >= RELAY_MAX_WAITING:
                return 429, {"message": f"{hid} is still answering earlier requests. Try again shortly."}
            h.waiting[cid] = waiter
            h.commands.append(dict(cmd, id=cid))
        try:
            if not waiter["event"].wait(timeout):
                return 504, {"message": f"{hid} is taking too long to answer. Try again in a minute."}
            return waiter["answer"]
        finally:
            with self.lock:
                h.waiting.pop(cid, None)
                h.commands = [c for c in h.commands if c.get("id") != cid]   # not sent yet: drop it

    def sync(self, hid: str, report: dict, now: float | None = None) -> dict:
        """One agent sync: take its report, hand back its commands."""
        now = now or time.time()
        raw = report.get("containers")
        containers = [v for v in map(_clean_view, raw[:500] if isinstance(raw, list) else []) if v]
        starting = [v for v in map(_clean_start, _as_list(report.get("starting"))) if v]
        vols = report.get("cache_volumes")
        with self.lock:
            h = self._host(hid)
            h.last_seen, h.refused_at = now, 0.0
            h.containers, h.starting = containers, starting
            h.images = _clean_images(report.get("images"))
            h.image_max = _clean_most(report.get("image_max"))
            h.stats = _clean_stats(report.get("stats"))
            h.cache_volumes = {v for v in (vols[:5000] if isinstance(vols, list) else []) if isinstance(v, str)}
            h.info = {k: report.get(k) is True for k in ("image", "proxy", "gateway")}
            h.info["docker"] = report.get("docker") is not False
            for r in _as_list(report.get("results")):
                name = r.get("name") if isinstance(r, dict) else None
                p = h.pending.pop(name, None) if isinstance(name, str) else None
                if p and not r.get("ok"):
                    h.started.pop(name, None)
                    h.failed[p["ids"][1]] = now
                    self.to_delete.append(p["ids"])
                    err = str(r.get("error") or "unknown error")[:200]
                    log.warning("host %s could not start runner %s: %s", hid, name, err)
                    add_event("warning", p["ids"][1], f"host {hid} could not start runner {name}: {err}")
            names = {c["name"] for c in containers}
            under_way = {x["name"] for x in starting}
            for name in names - under_way:
                h.pending.pop(name, None)            # started: its container is there
            for name, p in list(h.pending.items()):
                if name in under_way:
                    p.update(seen=True, deadline=now + START_CONFIRM_SECONDS)
                elif p["seen"] and h.info["docker"]:     # else it may have ended, with its result held back
                    self._give_up(h, name, "lost track of a start (did its agent restart?)")
            # Commands can get lost, and a host can come back after its jobs were moved: keep
            # asking until nothing unwanted is reported any more.
            for name in (names | {x["name"] for x in starting if not x["cancelled"]}) & set(h.unwanted):
                if now - h.unwanted[name] >= KILL_AGAIN_SECONDS and all(c.get("name") != name for c in h.commands):
                    h.commands.append({"op": "kill", "name": name})
                    h.unwanted[name] = now
            for name, t in list(h.unwanted.items()):
                if now - t > 86400 and name not in names:
                    del h.unwanted[name]
            for r in _as_list(report.get("removed")):
                name = r.get("name") if isinstance(r, dict) else None
                ids = h.started.pop(name, None) if isinstance(name, str) else None
                if ids and name not in names:
                    self.to_delete.append(ids)
            for r in _as_list(report.get("answers")):
                cid = r.get("id") if isinstance(r, dict) else None
                waiter = h.waiting.get(cid) if isinstance(cid, str) else None
                if waiter is None:
                    continue                            # unknown, or the dashboard stopped waiting
                status, out = r.get("status"), r.get("body")
                ok = isinstance(status, int) and not isinstance(status, bool) and 100 <= status <= 599
                waiter["answer"] = (status, out) if ok and isinstance(out, dict) else (
                    502, {"message": f"{hid} sent back an answer that can't be read."})
                waiter["event"].set()
            commands, h.commands = h.commands, []
            repos = ({c["repo"] for c in containers + starting} | {p["ids"][1] for p in h.pending.values()})
            confirmed = {r: round(max(0.0, now - self.confirmed[r]), 1) for r in repos if r in self.confirmed}
            revoked = sorted(self.revoked & repos)
        return {"commands": commands, "confirmed": confirmed, "revoked": revoked,
                "sync_seconds": AGENT_SYNC_SECONDS, "fail_closed_seconds": WATCHDOG_FAIL_CLOSED_SECONDS}

    def expire(self, now: float | None = None) -> None:
        """Give up starts that don't progress, so their jobs can start on another host. A start
        that its agent keeps reporting may take up to START_MAX_SECONDS."""
        now = now or time.time()
        with self.lock:
            for h in self.hosts.values():
                up = {x["name"] for x in h.containers if x["status"] == "running"}
                for name, p in list(h.pending.items()):
                    offline = h.last_seen and now - max(h.last_seen, p["since"]) >= AGENT_OFFLINE_SECONDS
                    if name in up:                  # it may have a job by now: never kill it for being slow
                        if offline:
                            h.pending.pop(name)
                    elif offline:
                        self._give_up(h, name, "went offline during a start")
                    elif now >= p["deadline"]:
                        self._give_up(h, name, f"didn't confirm a start within {START_CONFIRM_SECONDS}s")
                    elif now - p["since"] >= START_MAX_SECONDS:
                        self._give_up(h, name, f"was still starting a runner after {START_MAX_SECONDS // 60} minutes")

    def views(self, now: float | None = None) -> list[dict]:
        """Every configured host, for choosing where to start runners and for the dashboard."""
        now = now or time.time()
        cfg = self.config()
        out = []
        with self.lock:
            for hid, c in sorted(cfg.items()):
                h = self.hosts.get(hid) or RemoteHost(hid)
                starting = {x["name"] for x in h.starting} | set(h.pending)
                running = len({x["name"] for x in h.containers
                               if x["status"] in ("running", "created", "restarting")} - starting)
                starts = self._starts(h, now)
                used = [x["image"] for x in starts] + [x["image"] for x in h.containers if x["name"] not in starting
                                                       and x["status"] in ("running", "created", "restarting")]
                out.append({"id": hid, "local": LOCAL_AGENT and hid == HOST_NAME, "online": now - h.last_seen < AGENT_OFFLINE_SECONDS,
                            "last_seen": h.last_seen, "max_runners": c["max_runners"], "drain": c["drain"],
                            "running": running, "pending": len(starting),
                            "busy_slots": running + len(starting),
                            "docker_ok": h.info.get("docker", True), "starting": starts,
                            "failed": {k for k, t in h.failed.items() if now - t < START_FAILED_AVOID_SECONDS},
                            "images": dict(sorted(h.images.items())),
                            "full_images": sorted(n for n, most in h.image_max.items() if used.count(n) >= most),
                            "image": h.info.get("image", False), "proxy": h.info.get("proxy", False),
                            "gateway": h.info.get("gateway", False),
                            "outdated": now - h.refused_at < AGENT_OFFLINE_SECONDS or bool(
                                h.stats["version"] and h.stats["version"] != SOFTWARE_VERSION),
                            "wrong_arch": wrong_arch(h.stats["arch"]), "stats": dict(h.stats),
                            "runner_memory": c.get("runner_memory"), "runner_cpus": c.get("runner_cpus"),
                            "containers": list(h.containers), "cache_volumes": set(h.cache_volumes)})
        return out

    def job_types(self, full: str, rules: list[dict]) -> set[str]:
        """Job types of a repo that can be served: images some host has, also if it is offline just
        now, and types the repo has a rule for."""
        with self.lock:
            types = {n for hid in self.config() if hid in self.hosts for n in self.hosts[hid].images}
        return types | {x["type"] for x in rules if x["type"] and x["repo"].lower() == full.lower()}

    @staticmethod
    def _starts(h: RemoteHost, now: float) -> list[dict]:
        """Starts under way on a host, including those its agent hasn't reported yet."""
        known = {x["name"] for x in h.starting}
        return list(h.starting) + [
            {"name": n, "owner": p["ids"][0], "repo": p["ids"][1], "runner_id": p["ids"][2], "cancelled": False,
             "image": p["image"],
             "stage": "sent to the host", "seconds": now - p["since"], "stage_seconds": now - p["since"]}
            for n, p in h.pending.items() if n not in known]

    def live_runner_ids(self, full: str, now: float | None = None) -> set[str]:
        """Runner ids of repo `full` with a container on an online host, or a start under way."""
        ids = set()
        for v in self.views(now):
            if v["online"]:
                ids |= {x["runner_id"] for x in v["containers"] + v["starting"]
                        if x["repo"] == full and not x.get("cancelled")}
        with self.lock:
            for h in self.hosts.values():
                ids |= {p["ids"][2] for p in h.pending.values() if p["ids"][1] == full}
        return ids

    def running(self, now: float | None = None) -> list[tuple[str, dict]]:
        """(host id, container) of every running runner on an online host."""
        return [(v["id"], x) for v in self.views(now) if v["online"]
                for x in v["containers"] if x["status"] == "running"]

    def live(self, now: float | None = None) -> list[tuple[str, dict]]:
        """(host id, runner) of every runner on an online host that runs or is being started."""
        out = self.running(now)
        seen = {x["name"] for _, x in out}
        return out + [(v["id"], x) for v in self.views(now) if v["online"]
                      for x in v["starting"] if x["name"] not in seen and not x["cancelled"]]

    def force_kill(self, name: str, pending_deletes: deque, user: str = "") -> tuple[int, str]:
        """Dashboard: kill one running runner. Its job on GitHub then fails (runner lost)."""
        if not RUNNER_NAME_RE.fullmatch(name or ""):
            return 400, "invalid container name"
        for hid, x in self.live():
            if x["name"] == name:
                self.queue_kill(hid, name)
                if x["runner_id"]:
                    pending_deletes.append((x["owner"], x["repo"], x["runner_id"]))
                by = f" by {user}" if user else ""
                log.warning("dashboard: runner %s (%s) on %s force-killed%s", name, x["repo"], hid, by)
                add_event("warning", x["repo"], f"runner {name} on {hid} force-killed{by} from the dashboard; "
                                                f"GitHub will mark its job as failed")
                return 200, f"runner {name} on {hid} is being killed"
        return 404, "no running runner container with that name"

    def kill_all(self) -> int:
        """Fail closed: kill every runner on every host (sent at their next sync)."""
        n = 0
        with self.lock:
            for hid, x in self.live():
                self.queue_kill(hid, x["name"])
                self.revoked.add(x["repo"])
                n += 1
        return n


def add_host(hid: str, limit: int | None = None) -> tuple[str, bool]:
    """Add host `hid` to AGENTS_FILE, or give an existing one a new key (its old one stops
    working at once). (key, whether it existed); the key is not stored, only its hash."""
    with AGENTS_LOCK:
        hosts = load_agents_config()
        existed = hid in hosts
        key = secrets.token_urlsafe(32)
        h = hosts.setdefault(hid, {"max_runners": 2, "drain": False})
        h["key_sha256"] = key_hash(key)
        if limit is not None:
            h["max_runners"] = limit
        save_agents_config(hosts)
    return key, existed


def remove_host(hid: str) -> bool:
    with AGENTS_LOCK:
        hosts = load_agents_config()
        if hosts.pop(hid, None) is None:
            return False
        save_agents_config(hosts)
    return True


def ensure_local_agent() -> None:
    """This machine has an agent too: add it to the hosts and leave its key and the
    dispatcher's certificate in the volume the two share, so there is nothing to set up."""
    crt, _ = ensure_agent_tls()
    key_file = LOCAL_AGENT_DIR / "agent.key"
    try:
        key = key_file.read_text(encoding="utf-8").strip()
    except OSError:
        key = ""
    known = load_agents_config().get(HOST_NAME)
    if not known or not key or key_hash(key) != known["key_sha256"]:
        limit = None
        if not known:
            # First start. Before agents ran everywhere, this limit was a dashboard setting.
            limit = MAX_RUNNERS
            try:
                limit = _norm_max_runners(load_settings()["max_runners"])
            except (KeyError, ValueError):
                pass
        key, _ = add_host(HOST_NAME, limit)
        LOCAL_AGENT_DIR.mkdir(parents=True, exist_ok=True)
        key_file.write_text(key + "\n", encoding="utf-8", newline="\n")
        os.chmod(key_file, 0o600)
        log.info("agents: set up this machine's agent as host %s", HOST_NAME)
    (LOCAL_AGENT_DIR / "dispatcher.crt").write_text(crt.read_text(encoding="ascii"), encoding="ascii", newline="\n")


def host_setup(hid: str, key: str) -> dict:
    """What an owner has to put on a new host, for the dashboard and the CLI."""
    crt, _ = ensure_agent_tls()
    pem = crt.read_text(encoding="ascii")
    return {"key": key, "certificate": pem, "sha256": cert_fingerprint(pem),
            "env": (f"COMPOSE_PROFILES=agent\nHOST_NAME={hid}\n"
                    f"DISPATCHER_URL=https://<this machine>:{AGENT_PUBLISH_PORT}\n"
                    f"RUNNER_NAME_PREFIX={NAME_PREFIX}\nCACHE_VOLUME_PREFIX={CACHE_VOLUME_PREFIX}\n")}


def update_host(actor: str, body: dict, agents: "Agents | None" = None) -> tuple[int, dict]:
    """Dashboard, owners only. {"host", and any of "max_runners", "drain", "runner_memory",
    "runner_cpus"} changes a host (a limit of None: the general one); {"host", "action":
    "add" | "new-key" | "remove"} manages the list. A drained host finishes its jobs and
    gets no new ones."""
    hid = str(body.get("host") or "").strip().lower()
    if not HOST_ID_RE.fullmatch(hid):
        return 400, {"message": "A host's name has lowercase letters, digits and -, at most 32."}
    try:
        if "action" in body:
            return _manage_host(actor, hid, body, agents)
        norms = {"max_runners": _norm_max_runners, "drain": _norm_drain, **HOST_LIMITS}
        changes = {k: v for k, v in body.items() if k != "host"}
        if not changes or set(changes) - set(norms):
            return 400, {"message": "Nothing to change."}
        changes = {k: None if v is None and k in HOST_LIMITS else norms[k](v) for k, v in changes.items()}
        with AGENTS_LOCK:
            hosts = load_agents_config()
            if hid not in hosts:
                return 404, {"message": "No such host."}
            hosts[hid].update(changes)
            save_agents_config(hosts)
    except ValueError as e:
        return 400, {"message": str(e)}
    except OSError as e:
        log.error("agents: can't write %s: %s", AGENTS_FILE, e)
        return 500, {"message": "Can't save: the agents file isn't writable by the dispatcher."}
    what = ", ".join(f"{k}={v!r}" for k, v in changes.items())
    log.warning("hosts: %s set %s on %s", actor, what, hid)
    add_event("info", "dashboard", f"{actor} changed host {hid}: {what}")
    if changes.get("drain"):
        msg = f"{hid} is draining: its running jobs finish, and it gets no new ones."
    else:
        msg = f"Saved. {hid} takes new jobs within its limits."
    return 200, {"message": msg}


def _norm_drain(v):
    if isinstance(v, bool):
        return v
    raise ValueError("Drain must be true or false.")


def _manage_host(actor: str, hid: str, body: dict, agents: "Agents | None") -> tuple[int, dict]:
    action, known = body["action"], hid in load_agents_config()
    if set(body) - {"host", "action", "max_runners"} or action not in ("add", "new-key", "remove"):
        return 400, {"message": "Unknown action."}
    if action != "add" and not known:
        return 404, {"message": "No such host."}
    if LOCAL_AGENT and hid == HOST_NAME:
        return 400, {"message": f"{hid} is this machine's own agent, which the dispatcher sets up itself. "
                                "To stop running jobs here, set its max runners to 0."}
    if action == "remove":
        remove_host(hid)
        if agents:
            agents.forget(hid)
        out = {"message": f"Removed {hid}. Runners still working there stop within "
                          f"{WATCHDOG_FAIL_CLOSED_SECONDS} seconds."}
    else:
        if action == "add" and known:
            return 400, {"message": f"There is already a host {hid}."}
        limit = _norm_max_runners(body.get("max_runners", 2)) if action == "add" else None
        key, _ = add_host(hid, limit)
        out = {"message": f"Added {hid}." if action == "add" else f"{hid} has a new key; the old one no longer works.",
               "setup": host_setup(hid, key)}
    did = {"add": "added", "new-key": "made a new key for", "remove": "removed"}[action]
    log.warning("hosts: %s %s %s", actor, did, hid)
    add_event("info", "dashboard", f"{actor} {did} host {hid}")
    return 200, out


def run_host_action(actor: str, body: dict, agents: "Agents") -> tuple[int, dict]:
    """Dashboard, owners only: {"host", "action": "logs" | "cleanup" | "restart", ...}."""
    hid, action = str(body.get("host") or "").strip().lower(), body.get("action")
    if action not in AGENT_ACTIONS:
        return 400, {"message": "Unknown action."}
    code, out = agents.action_request(hid, action, {k: v for k, v in body.items() if k not in ("host", "action")})
    if code == 200 and action != "logs":
        did = out.get("message") or action
        log.warning("hosts: %s ran %s on %s: %s", actor, action, hid, did)
        add_event("info", "dashboard", f"{actor}, on {hid}: {did}")
    return code, out


def ensure_agent_tls(tls_dir: Path | None = None) -> tuple[Path, Path]:
    """The dispatcher's certificate and key for the agents' connection, created once
    (self-signed; agents pin this exact certificate, so no CA or host name is involved)."""
    tls_dir = tls_dir or AGENT_TLS_DIR
    crt, key = tls_dir / "agent-tls.crt", tls_dir / "agent-tls.key"
    if crt.exists() and key.exists():
        return crt, key
    tls_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                    "-nodes", "-keyout", str(key), "-out", str(crt), "-days", "3650",
                    "-subj", "/CN=ldr-dispatcher"], check=True, capture_output=True, timeout=60)
    try:
        os.chmod(key, 0o600)
    except OSError:
        pass
    log.warning("agents: created the certificate %s; copy it to each agent's secrets/agent/dispatcher.crt", crt)
    return crt, key


def cert_fingerprint(pem: str) -> str:
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()


class _QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):  # failed TLS handshakes, scanners, ...
        log.debug("agents: connection from %s failed: %s", client_address[0], sys.exc_info()[1])


def serve_agents(d: "Dispatcher", port: int | None = None, tls_dir: Path | None = None) -> ThreadingHTTPServer:
    """HTTPS endpoint the agents sync with. Publish it on the LAN only (see README)."""
    crt, key = ensure_agent_tls(tls_dir)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(crt, key)
    agents = d.agents

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            # The TLS handshake happens here, in this connection's thread, with a time limit,
            # so a client that never finishes it can't hold up the others.
            self.request.settimeout(30)
            self.request.do_handshake()
            super().setup()

        def log_message(self, *args):
            pass

        def _json(self, code: int, obj: dict) -> None:
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self._json(404, {"message": "not found"})

        def do_POST(self):
            if self.path != AGENT_SYNC_PATH:
                return self._json(404, {"message": "not found"})
            hid = (self.headers.get("X-LDR-Host") or "").strip().lower()
            auth = self.headers.get("Authorization") or ""
            key = auth[7:] if auth.startswith("Bearer ") else ""
            if not HOST_ID_RE.fullmatch(hid) or not agents.authenticate(hid, key):
                log.warning("agents: refused a sync from %s (host %r): unknown host or wrong key",
                            self.client_address[0], hid[:40])
                return self._json(401, {"message": "unknown host or wrong key"})
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if not 0 < length <= AGENT_MAX_BODY:
                return self._json(413 if length > 0 else 400, {"message": "bad body"})
            try:
                body = json.loads(self.rfile.read(length))
            except ValueError:
                body = None
            if not isinstance(body, dict):
                return self._json(400, {"message": "bad body"})
            if body.get("version") != AGENT_PROTOCOL:
                agents.refused(hid)
                log.warning("agents: refused host %s: it speaks version %r, this dispatcher %d; "
                            "update both to the same version", hid, body.get("version"), AGENT_PROTOCOL)
                return self._json(409, {"message": f"this dispatcher speaks agent version {AGENT_PROTOCOL}, "
                                                   f"the agent {body.get('version')!r}: update both to the "
                                                   f"same version of the repository"})
            self._json(200, agents.sync(hid, body))

    srv = _QuietServer(("0.0.0.0", port or AGENT_PORT), Handler)
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True, do_handshake_on_connect=False)
    threading.Thread(target=srv.serve_forever, name="agents", daemon=True).start()
    with open(crt, encoding="ascii") as f:
        fp = cert_fingerprint(f.read())
    log.info("agents: listening on port %d (HTTPS, certificate sha256 %s); hosts: %s",
             srv.server_address[1], fp, ", ".join(agents.config()) or "none yet")
    return srv


# ---- the agent: runs on each Docker host ---- #
class PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS to the dispatcher, trusting only the one certificate the agent was given."""

    def __init__(self, host: str, port: int, pin: str, timeout: float):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.check_hostname = False        # the pin below replaces CA and host-name checks
        ctx.verify_mode = ssl.CERT_NONE
        super().__init__(host, port, timeout=timeout, context=ctx)
        self.pin = pin

    def connect(self):
        super().connect()
        der = self.sock.getpeercert(binary_form=True)
        if not der or not hmac.compare_digest(hashlib.sha256(der).hexdigest(), self.pin):
            self.sock.close()
            raise ssl.SSLError("the dispatcher's certificate is not the one in AGENT_CERT_FILE")


def agent_sync(url: str, host: str, key: str, pin: str, report: dict, timeout: float = 20) -> dict:
    u = urlsplit(url)
    conn = PinnedHTTPSConnection(u.hostname, u.port or 443, pin, timeout)
    try:
        conn.request("POST", AGENT_SYNC_PATH, json.dumps(report),
                     {"Content-Type": "application/json", "Authorization": f"Bearer {key}", "X-LDR-Host": host})
        r = conn.getresponse()
        raw = r.read(4 * 1024 * 1024)
        if r.status != 200:
            try:
                why = str(json.loads(raw).get("message") or "")[:300]
            except (ValueError, AttributeError):
                why = ""
            raise RuntimeError(f"the dispatcher answered HTTP {r.status}" + (f": {why}" if why else ""))
        out = json.loads(raw)
        if not isinstance(out, dict):
            raise ValueError("unexpected answer")
        return out
    finally:
        conn.close()


class AgentState:
    def __init__(self, now: float | None = None):
        self.starts: dict[str, RunnerStart] = {}   # starts under way, each in its own thread
        self.starts_lock = threading.Lock()        # for starts and results
        self.slot_lock = threading.Lock()
        self.start_client = None            # makes a start's Docker client; None: the agent's own (tests)
        self.unwanted: dict[str, float] = {}       # failed starts: Docker may still make their container
        self.progress: dict[str, dict] = {}        # runner name -> see runner_progress
        self.seen: dict | None = None       # Docker's side of the last report, for when Docker is too busy
        self.results: list[dict] = []       # start results not reported yet
        self.removed: list[dict] = []       # containers removed here, not reported yet
        self.confirmed_at: dict[str, float] = {}   # repo -> when (this clock) last confirmed private
        self.revoked: set[str] = set()
        self.sync_seconds = AGENT_SYNC_SECONDS
        self.fail_closed = WATCHDOG_FAIL_CLOSED_SECONDS
        self.last_ok = now or time.time()
        self.last_warning = 0.0
        # Calls relayed from the dashboard, answered one at a time in a worker thread so a
        # long clean-up never holds up syncs.
        self.calls: deque = deque(maxlen=20)
        self.answers: list[dict] = []
        self.calls_lock = threading.Lock()
        self.calls_ready = threading.Condition(self.calls_lock)
        self.worker: threading.Thread | None = None
        self.wake = threading.Event()               # set when there is an answer to send
        self.cache_call = cache_api                 # replaced in tests
        self.dk = None                              # Docker client for the worker's actions
        self.restart = False                        # stop once the answer is delivered
        self.cpu_times: tuple[float, float] | None = None   # (busy, total) at the last report
        self.next_cleanup = self.last_ok + 3600     # automatic clean-up, if it is on
        self.kvm = False                            # containers here can use KVM
        self.kvm_next = 0.0                         # when to check that (again)

    def kvm_ready(self, image: str) -> bool:
        """Whether containers here can use KVM, as last checked. The check starts containers, so
        it runs in its own thread; until it has worked, images that need KVM aren't offered."""
        now = time.time()
        if not self.kvm and now >= self.kvm_next and self.start_client:
            self.kvm_next = now + KVM_RETRY_SECONDS
            threading.Thread(target=self.check_kvm, args=(image,), name="kvm-check", daemon=True).start()
        return self.kvm

    def check_kvm(self, image: str) -> None:
        dk = None
        try:
            dk = self.start_client()
            problem = enable_kvm(dk, image)
        except Exception as e:
            problem = str(e)[:300] or type(e).__name__
        finally:
            if dk:
                dk.close()
        self.kvm = not problem
        if problem:
            log.warning("no KVM on this host, so %s isn't offered (checked again in %d minutes): %s",
                        image, KVM_RETRY_SECONDS // 60, problem)
        else:
            log.info("KVM works on this host: offering %s", image)
        self.wake.set()

    def reserve_slot(self, start: RunnerStart, listing) -> int:
        """Cache slot for a start. Other starts' slots are read before the containers are
        listed, so one that finishes in between is seen at least once."""
        with self.slot_lock:
            with self.starts_lock:
                held = {s.slot for s in self.starts.values()
                        if s is not start and s.repo == start.repo and s.slot is not None}
            start.slot = free_cache_slot(listing(), start.repo, held)
            return start.slot

    def queue_call(self, cmd: dict) -> None:
        with self.calls_lock:
            self.calls.append(cmd)
            self.calls_ready.notify()
            if self.worker is None:
                self.worker = threading.Thread(target=self._work, name="relayed-calls", daemon=True)
                self.worker.start()

    def _work(self) -> None:
        while True:
            with self.calls_lock:
                while not self.calls:
                    self.calls_ready.wait()
                cmd = self.calls.popleft()
            if cmd["op"] == "cache":
                answer = agent_cache_call(cmd, self.cache_call)
            else:
                answer = agent_action(cmd, self)
            if answer.get("id") is None:
                continue                            # the agent's own clean-up: nobody waits for it
            with self.calls_lock:
                self.answers.append(answer)
            # Only now, so the main loop delivers the answer before it stops.
            self.restart = self.restart or (cmd.get("action") == "restart" and answer["status"] == 200)
            self.wake.set()

    def take_answers(self) -> list[dict]:
        with self.calls_lock:
            out, self.answers = self.answers, []
            return out

    def return_answers(self, answers: list[dict]) -> None:
        """Not delivered (the sync failed): send them with the next one."""
        with self.calls_lock:
            self.answers[:0] = answers


def agent_cache_call(cmd: dict, call=None) -> dict:
    """Run one cache API call the dispatcher asked for, if it is on the allow-list."""
    call = call or cache_api
    cid = cmd.get("id") if isinstance(cmd.get("id"), str) else ""
    method, path, body = cmd.get("method"), cmd.get("path"), cmd.get("body")
    base, _, query = path.partition("?") if isinstance(path, str) else ("", "", "")
    if ((method, base) not in CACHE_AGENT_CALLS or (query and base != "/v1/entries") or len(path) > 2000
            or any(ch in path for ch in " \r\n\t#") or not (body is None or isinstance(body, dict))):
        log.warning("refusing cache call %r %r from the dispatcher", method, str(path)[:100])
        return {"id": cid, "status": 403, "body": {"message": "That cache call is not allowed on this host."}}
    try:
        status, out = call(method, path, body, 600 if base == "/v1/cleanup" else 12)
    except Exception as e:
        log.warning("cache call %s %s failed: %s", method, base, e)
        status, out = 503, {"message": "The caching proxy on this host didn't answer."}
    if len(json.dumps(out)) > ANSWER_MAX:
        status, out = 502, {"message": "The answer was too big to send. Show fewer files per page."}
    return {"id": cid, "status": status, "body": out}


def agent_action(cmd: dict, state: AgentState) -> dict:
    """Run one of AGENT_ACTIONS for the dashboard. Only these, and with checked arguments:
    the dispatcher can't have an agent run anything else."""
    action, args = cmd.get("action"), cmd.get("args")
    args = args if isinstance(args, dict) else {}
    try:
        if action == "logs":
            status, out = agent_logs(state.dk, args)
        elif action == "cleanup":
            if state.starts:
                status, out = 409, {"message": "A runner is being started on this host. Try again shortly."}
            else:
                status, out = agent_cleanup(state.dk, args.get("older_than_hours"))
        elif action == "restart":
            status, out = 200, {"message": "agent restarting; running jobs go on"}
        else:
            status, out = 403, {"message": "That action is not allowed on this host."}
    except Exception as e:
        log.warning("action %s failed: %s", action, e)
        status, out = 500, {"message": f"It failed on the host: {str(e)[:300]}"}
    if status != 200 or action == "cleanup":
        log.info("action %s: %s", action, out.get("message"))
    return {"id": cmd.get("id"), "status": status, "body": out}


def agent_logs(dk, args: dict) -> tuple[int, dict]:
    """The last lines of this agent, its proxy or mirror, or one of its runners."""
    what, lines = args.get("of") or "agent", args.get("lines", 200)
    if isinstance(lines, bool) or not isinstance(lines, int) or not 1 <= lines <= LOG_LINES_MAX:
        return 400, {"message": f"Lines must be from 1 to {LOG_LINES_MAX}."}
    own = {"agent": socket.gethostname(), "proxy": CACHE_PROXY_CONTAINER, "mirror": f"{NAME_PREFIX}-registry-mirror"}
    if what in own:
        try:
            c = dk.containers.get(own[what])
        except docker.errors.NotFound:
            return 404, {"message": f"The {what} isn't running on this host."}
    else:
        c = next((c for c in our_containers(dk) if c.name == what), None)
        if c is None:
            return 404, {"message": "No such runner on this host; it may have finished."}
    text = c.logs(tail=lines)[-LOG_BYTES_MAX:].decode("utf-8", "replace")
    return 200, {"of": what, "text": text}


def agent_cleanup(dk, hours) -> tuple[int, dict]:
    """Delete images no container uses and build cache, both older than `hours`. Not while a
    runner is up: a job may have pulled an image it is about to use."""
    if isinstance(hours, bool) or not isinstance(hours, int) or not 1 <= hours <= 24 * 365:
        return 400, {"message": "Hours must be a whole number from 1 to 8760."}
    if our_containers(dk, all_=False):
        return 409, {"message": "Jobs are running on this host. Drain it and wait for them to finish first."}
    if any(KEEP_LABEL not in (i.labels or {}) for i in own_images(dk).values()):
        return 409, {"message": "A runner image was built by an older version, so a clean-up could delete it. "
                                "Deploy this host again first."}
    age = {"until": f"{hours}h"}
    images = dk.images.prune(filters=dict(age, dangling=False, **{"label!": KEEP_LABEL}))
    builds = dk.api.prune_builds(filters=age, all=True)
    freed = (images.get("SpaceReclaimed") or 0) + (builds.get("SpaceReclaimed") or 0)
    n = sum(1 for i in images.get("ImagesDeleted") or [] if i.get("Untagged"))
    return 200, {"bytes": freed, "message": f"Docker clean-up removed {n} image tags and freed {freed / 1e9:.1f} GB"}


def _read(path: str) -> str:
    try:
        return Path(path).read_text(encoding="ascii", errors="replace")
    except OSError:
        return ""


def host_stats(state: AgentState, docker_version: str = "") -> dict:
    """This host's health. A container sees the host's memory, processor and temperature in
    /proc and /sys, and its own "/" is on the disk that holds Docker's images."""
    out: dict = {"arch": platform.machine(), "cpus": os.cpu_count(), "docker": docker_version,
                 "version": SOFTWARE_VERSION}
    mem = {k: int(v) * 1024 for k, v in re.findall(r"^(\w+):\s+(\d+) kB", _read("/proc/meminfo"), re.M)}
    if "MemTotal" in mem and "MemAvailable" in mem:
        out.update(mem_total=mem["MemTotal"], mem_used=mem["MemTotal"] - mem["MemAvailable"])
    if hasattr(os, "statvfs"):
        try:
            d = os.statvfs("/")
            used = (d.f_blocks - d.f_bfree) * d.f_frsize
            out.update(disk_used=used, disk_total=used + d.f_bavail * d.f_frsize)   # as df shows it
        except OSError:
            pass
    cpu = re.match(r"cpu +([\d ]+)", _read("/proc/stat"))
    if cpu:
        t = [int(x) for x in cpu[1].split()][:8]        # user nice system idle iowait irq softirq steal
        now = (sum(t) - t[3] - t[4], sum(t))
        if state.cpu_times and now[1] > state.cpu_times[1]:
            busy = (now[0] - state.cpu_times[0]) / (now[1] - state.cpu_times[1])
            out["cpu_percent"] = max(0.0, min(100.0, busy * 100))
        state.cpu_times = now
    temps = [int(v) / 1000 for f in Path("/sys/class/thermal").glob("thermal_zone*/temp")
             if (v := _read(str(f)).strip()).isdigit()]
    if temps:
        out["temp_c"] = max(temps)
    return out


def agent_verdict(view: dict, state: AgentState, now: float) -> str | None:
    """Reason to kill this runner, or None. A runner's repo must have been confirmed
    private (by the dispatcher's watchdog, or when it was started) within fail_closed."""
    repo = view["repo"]
    if repo in state.revoked:
        return "the dispatcher says the repo is not private"
    seen = max(state.confirmed_at.get(repo, 0.0), view["created"])
    if now - seen > state.fail_closed:
        lost = " (no contact with the dispatcher)" if now - state.last_ok > state.fail_closed else ""
        return f"repo not confirmed private for {int(now - seen)}s{lost}"
    return None


def run_agent_command(dk, sock_gid: int, cmd: dict, state: AgentState) -> None:
    if isinstance(cmd, dict) and cmd.get("op") in ("cache", "action"):
        state.queue_call(cmd)
        return
    name = cmd.get("name") if isinstance(cmd, dict) else None
    if not isinstance(name, str) or not RUNNER_NAME_RE.fullmatch(name):
        return
    if cmd.get("op") == "kill":
        with state.starts_lock:
            start = state.starts.get(name)
            if start:                       # its own thread stops at the next stage and cleans up
                log.warning("cancelling the start of runner %s (asked by the dispatcher)", name)
                start.cancelled = start.cancelled or "asked by the dispatcher"
                return
        for c in our_containers(dk):
            if c.name == name:
                log.warning("killing runner %s (asked by the dispatcher)", name)
                kill_container(c)
                state.removed.append({"name": name})
        return
    if cmd.get("op") != "start":
        return
    owner, repo, rid, jit = (cmd.get(k) for k in ("owner", "repo", "runner_id", "jit"))
    problem = None
    if not (isinstance(repo, str) and REPO_RE.fullmatch(repo) and isinstance(owner, str)
            and owner.lower() == repo.split("/", 1)[0].lower()):
        problem = "bad repo"
    elif not (isinstance(rid, str) and rid.isdigit()) or not (isinstance(jit, str) and 0 < len(jit) < 65536):
        problem = "bad runner"
    elif repo in state.revoked:
        problem = "repo is not private"
    image = cmd.get("image", "")
    if not problem and image != "" and image not in RUNNER_IMAGES:      # only ever one of this host's own
        problem = f"this host has no image {str(image)[:40]!r}"
    limits, lim = {}, cmd.get("limits") if isinstance(cmd.get("limits"), dict) else {}
    if isinstance(lim.get("mem_limit"), str) and (parse_memory(lim["mem_limit"]) or 0) >= MIN_RUNNER_MEMORY:
        limits["mem_limit"] = lim["mem_limit"]
    if isinstance(lim.get("nano_cpus"), int) and not isinstance(lim["nano_cpus"], bool) and lim["nano_cpus"] > 0:
        limits["nano_cpus"] = lim["nano_cpus"]
    if problem:
        log.error("refusing to start runner %s: %s", name, problem)
        with state.starts_lock:
            state.results.append({"name": name, "ok": False, "error": problem})
        return
    # The dispatcher checked that the repo is private just before it sent this.
    state.confirmed_at[repo] = max(state.confirmed_at.get(repo, 0.0), time.time())
    start = RunnerStart(name, owner, repo, rid, image)
    with state.starts_lock:
        if name in state.starts:
            return
        state.starts[name] = start
    # In a thread: Docker can take minutes, and the agent must keep reporting meanwhile.
    threading.Thread(target=run_start, args=(dk, sock_gid, start, jit, limits, state),
                     name=f"start-{name}", daemon=True).start()


def run_start(dk, sock_gid: int, start: RunnerStart, jit: str, limits: dict, state: AgentState) -> None:
    """One runner start, from its own thread. Leaves a running runner, or nothing at all."""
    name, error, own = start.name, "", None
    try:
        if state.start_client:
            dk = own = state.start_client()
        start_runner(dk, sock_gid, start.owner, start.repo, name, start.runner_id, jit, limits,
                     start, state.reserve_slot)
        if start.cancelled:
            raise StartCancelled(start.cancelled)
        log.info("started runner %s for %s in %ds", name, start.repo, time.time() - start.began)
    except StartCancelled as e:
        error = f"cancelled: {e}"
        log.warning("start of runner %s cancelled, cleaning up", name)
    except Exception as e:
        error = str(e)[:300] or type(e).__name__
        log.error("could not start runner %s for %s while %s: %s", name, start.repo, start.stage, e)
        error = f"{start.stage}: {error}"
    if error:
        if KVM_DEVICE in error:                     # gone since it was checked
            state.kvm, state.kvm_next = False, 0.0
        start.cancelled = start.cancelled or "failed"
        state.unwanted[name] = time.time()
        discard_start(dk, start)
    with state.starts_lock:
        # Together, so a report has either the start or its result.
        state.starts.pop(name, None)
        state.results.append({"name": name, "ok": False, "error": error} if error else {"name": name, "ok": True})
    state.wake.set()
    if own:
        own.close()


def job_leftovers(dk) -> tuple[list[dict], set[str]]:
    """Containers that jobs made and whose runner is gone (as Docker lists them), and the ids of
    the runners still there. A container belongs to the runner in its L_JOB_OF label. Compose
    doesn't set that, but its project folder is in a runner's work folder; such a container is
    left over once no runner is as old as it is."""
    # The runners are listed last: one that made any of these is then in that list, or gone.
    made = {c["Id"]: c for label in (L_JOB_OF, L_COMPOSE_DIR)
            for c in dk.api.containers(all=True, filters={"label": label})}
    runners = [c for c in dk.api.containers(all=True, filters={"label": L_APP})     # any dispatcher's
               if c.get("State") not in ("exited", "dead")]
    live = {c["Id"][:12] for c in runners}
    oldest = min((c["Created"] for c in runners), default=float("inf"))
    out = []
    for c in made.values():
        labels = c.get("Labels") or {}
        folder = labels.get(L_COMPOSE_DIR) or ""
        if L_APP in labels or labels.get(KEEP_LABEL) == "true":
            continue
        if L_JOB_OF in labels:
            left = labels[L_JOB_OF] not in live
        else:
            left = (folder + "/").startswith(JOB_WORK_DIR + "/") and c["Created"] < oldest
        if left:
            out.append(c)
    return out, live


def clean_job_leftovers(dk) -> None:
    """Remove what jobs left behind on this host: containers with their anonymous volumes, and
    networks. Kept: containers labelled ldr.keep=true, and those with a restart policy of
    "always" or "unless-stopped", which a job deployed to stay."""
    try:
        left, live = job_leftovers(dk)
        projects = set()
        for c in left:
            name = (c.get("Names") or [c["Id"][:12]])[0].lstrip("/")
            try:
                box = dk.containers.get(c["Id"])
                policy = ((box.attrs.get("HostConfig") or {}).get("RestartPolicy") or {}).get("Name")
                if policy in ("always", "unless-stopped"):
                    continue
                box.remove(force=True, v=True)
                log.info("removed container %s (%s), left behind by a job", name, c.get("Image", ""))
                projects.add((c.get("Labels") or {}).get(L_COMPOSE_PROJECT))
            except docker.errors.NotFound:
                pass
            except Exception as e:
                log.warning("could not remove container %s, left behind by a job: %s", name, e)
        networks = [n for n in dk.api.networks(filters={"label": L_JOB_OF})
                    if n["Labels"][L_JOB_OF] not in live and n["Labels"].get(KEEP_LABEL) != "true"]
        for p in projects - {None}:
            mine = {"label": f"{L_COMPOSE_PROJECT}={p}"}
            if not dk.api.containers(all=True, filters=mine):
                networks += dk.api.networks(filters=mine)
        for n in networks:
            try:
                # A stopped container that was kept still needs its network, and Docker would
                # only refuse for running ones.
                if not dk.api.containers(all=True, filters={"network": n["Id"]}):
                    dk.api.remove_network(n["Id"])
                    log.info("removed network %s, left behind by a job", n["Name"])
            except docker.errors.NotFound:
                pass
            except Exception as e:
                log.warning("could not remove network %s, left behind by a job: %s", n["Name"], e)
    except Exception as e:
        log.warning("looking for what jobs left behind: %s", e)


def look_at_docker(dk, state: AgentState, now: float) -> dict:
    """Clean up runners that are done or unwanted, and describe the rest for the report."""
    containers = []
    # Read before the containers are listed, so a start that ends in between isn't mistaken for a leftover.
    with state.starts_lock:
        under_way = set(state.starts)
    for c in our_containers(dk):
        if c.name in under_way:
            containers.append(c)
        elif c.name in state.unwanted or c.status in ("exited", "dead") or (
                c.status == "created" and now - _label_float(c.labels.get(L_CREATED)) >= 60
                and c.name not in state.starts):
            log.info("removing %s runner %s (%s)", "leftover" if c.name in state.unwanted or c.status == "created"
                     else "finished", c.name, c.labels.get(L_REPO, ""))
            kill_container(c)
            state.removed.append({"name": c.name})
        else:
            containers.append(c)
    state.unwanted = {n: t for n, t in list(state.unwanted.items()) if now - t < 86400}
    clean_job_leftovers(dk)
    try:
        dk.images.get(RUNNER_IMAGE)
        image = True
    except docker.errors.ImageNotFound:     # other errors: Docker is busy, which says nothing about the image
        image = False
    views = []
    for c in containers:
        v = container_view(c)
        if c.status == "running" and c.name not in under_way:
            v.update(runner_progress(c, state.progress))
        views.append(v)
    state.progress = {c.name: state.progress[c.name] for c in containers if c.name in state.progress}
    proxy = cache_proxy(dk) if CACHE_PROXY else None
    images, most = images_here(dk, state.kvm_ready)
    return {"containers": views, "cache_volumes": sorted(cache_volume_names(dk))[:5000], "image": image,
            "images": images, "image_max": most, "proxy": proxy is not None, "gateway": bool(proxy and proxy["gateway"])}


def agent_step(dk, sock_gid: int, sync, state: AgentState, docker_version: str = "") -> bool:
    """One round on an agent: clean up, sync, run commands, enforce private-only.
    True if commands were run (then sync again soon, to report them)."""
    now = time.time()
    # Before looking at Docker: a start that ends right after is then still reported as under way,
    # never as finished without its container.
    with state.starts_lock:
        starting, results = [s.view() for s in state.starts.values()], list(state.results)
    try:
        state.seen, docker_ok = look_at_docker(dk, state, now), True
    except Exception as e:
        # Docker too busy to answer (it happens during big image or volume work): keep in touch
        # with what was last seen, or this host would look offline and lose its runners.
        if state.seen is None:
            raise
        log.warning("Docker doesn't answer: %s", e)
        docker_ok = False
    if not docker_ok:
        results = []                    # not before their containers can be reported too
    removed = list(state.removed)
    report = {"version": AGENT_PROTOCOL, "docker": docker_ok, **state.seen, "starting": starting,
              "stats": host_stats(state, docker_version), "results": results, "removed": removed}
    answers = state.take_answers()
    if answers:
        report["answers"] = answers
    ran = False
    try:
        resp = sync(report)
    except Exception as e:
        if now - state.last_warning > 60:
            log.warning("can't reach the dispatcher: %s", e)
            state.last_warning = now
        resp = None
        state.return_answers(answers)
    if resp is not None:
        now = time.time()
        state.last_ok = now
        with state.starts_lock:
            del state.results[:len(results)]        # more may have come in meanwhile
        del state.removed[:len(removed)]
        conf = resp.get("confirmed")
        for repo, age in (conf.items() if isinstance(conf, dict) else ()):
            if isinstance(repo, str) and isinstance(age, (int, float)) and not isinstance(age, bool) and age >= 0:
                state.confirmed_at[repo] = max(state.confirmed_at.get(repo, 0.0), now - age)
        rev = resp.get("revoked")
        state.revoked = {r for r in (rev if isinstance(rev, list) else []) if isinstance(r, str)}
        sec = resp.get("sync_seconds")
        if isinstance(sec, int) and 1 <= sec <= 60:
            state.sync_seconds = sec
        fc = resp.get("fail_closed_seconds")
        if isinstance(fc, int) and 30 <= fc:
            state.fail_closed = min(WATCHDOG_FAIL_CLOSED_SECONDS, fc)
        cmds = resp.get("commands")
        for cmd in (cmds[:100] if isinstance(cmds, list) else []):
            ran = True
            try:
                run_agent_command(dk, sock_gid, cmd, state)
            except Exception as e:                  # the dispatcher asks again for a kill
                log.warning("command %s failed: %s", cmd.get("op") if isinstance(cmd, dict) else cmd, e)
        try:
            AGENT_HEARTBEAT_FILE.write_text(str(now), encoding="ascii")
        except OSError:
            pass
    # Private-only on this host, also when the dispatcher can't be reached.
    with state.starts_lock:
        for s in state.starts.values():
            s.cancelled = s.cancelled or agent_verdict({"repo": s.repo, "created": s.began}, state, time.time()) or ""
    try:
        live = our_containers(dk, all_=False)
    except Exception as e:
        log.warning("Docker doesn't answer: %s", e)
        live = []
    for c in live:
        reason = agent_verdict(container_view(c), state, time.time())
        if reason:
            log.critical("WATCHDOG: killing runner %s (%s): %s", c.name, c.labels.get(L_REPO, ""), reason)
            kill_container(c)
            state.removed.append({"name": c.name})
    return ran


def run_agent() -> int:
    """`dispatcher.py agent`: run runners on this Docker host for the dispatcher at DISPATCHER_URL,
    or for the one on this machine, which leaves the key and certificate in LOCAL_AGENT_DIR."""
    problems = []
    url, key_file, cert_file = DISPATCHER_URL, AGENT_KEY_FILE, AGENT_CERT_FILE
    if not HOST_ID_RE.fullmatch(HOST_NAME) or (url and HOST_NAME == "local"):
        problems.append("set HOST_NAME to this host's id, as added on the dispatcher")
    if not url:
        url, key_file, cert_file = LOCAL_DISPATCHER_URL, LOCAL_AGENT_DIR / "agent.key", LOCAL_AGENT_DIR / "dispatcher.crt"
        for _ in range(60):                 # both start together: give the dispatcher time to write them
            if key_file.exists() and cert_file.exists():
                break
            time.sleep(1)
        else:
            problems.append("no dispatcher on this machine set this agent up. If the dispatcher is on another "
                            "machine, set DISPATCHER_URL")
    u = urlsplit(url)
    if u.scheme != "https" or not u.hostname:
        problems.append("set DISPATCHER_URL to https://<dispatcher machine>:<port>")

    def read_key() -> str:
        return key_file.read_text(encoding="utf-8-sig").strip()

    def read_pin() -> str:
        return cert_fingerprint(cert_file.read_text(encoding="ascii"))
    if not problems:
        try:
            if not read_key():
                problems.append(f"the agent key {key_file} is empty")
        except OSError as e:
            problems.append(f"can't read the agent key {key_file}: {e}")
        try:
            read_pin()
        except (OSError, ValueError) as e:
            problems.append(f"can't read the dispatcher certificate {cert_file}: {e}")
    problems += image_problems()
    for p in problems:
        log.critical("agent: %s", p)
    if problems:
        return 2
    # Short, so a busy Docker can't keep the agent from reporting; slow work has its own clients.
    dk = docker.from_env(timeout=10)
    sock_gid = os.stat(DOCKER_SOCK).st_gid
    have = own_images(dk)
    if not have:
        log.critical("runner image %s not found; run: docker compose build runner-image", RUNNER_IMAGE)
        return 1
    if "" not in have:
        log.warning("no standard runner image (%s): this host only takes jobs for %s", RUNNER_IMAGE, ", ".join(have))
    stop = threading.Event()
    state = AgentState()
    state.start_client = lambda: docker.from_env(timeout=START_MAX_SECONDS + 60)
    state.dk = docker.from_env(timeout=600)     # the worker's own client: a clean-up takes long
    try:
        docker_version = str(dk.version().get("Version") or "")
    except Exception:
        docker_version = ""

    def _stop(*_):
        stop.set()
        state.wake.set()
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    log.info("agent %s: syncing with %s (certificate sha256 %s); fail-closed after %ss",
             HOST_NAME, url, read_pin(), WATCHDOG_FAIL_CLOSED_SECONDS)
    # Read every time: the dispatcher on this machine may have made a new key.
    sync = lambda report: agent_sync(url, HOST_NAME, read_key(), read_pin(), report)
    while not stop.is_set():
        state.wake.clear()    # an answer that gets ready during this round wakes the next one
        try:
            ran = agent_step(dk, sock_gid, sync, state, docker_version)
        except Exception as e:
            log.exception("agent round failed: %s", e)
            ran = False
        if state.restart and not state.answers and not state.starts:
            log.warning("restarting, asked by the dashboard")
            return 0                            # Docker starts this container again
        if CLEANUP_KEEP_HOURS > 0 and time.time() >= state.next_cleanup:
            state.next_cleanup = time.time() + CLEANUP_EVERY_SECONDS
            state.queue_call({"op": "action", "action": "cleanup", "args": {"older_than_hours": CLEANUP_KEEP_HOURS}})
        # Sync again at once when an answer is ready, so the dashboard isn't kept waiting.
        state.wake.wait(0.5 if ran else state.sync_seconds)
    log.info("stopping; running jobs are left to finish")
    return 0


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


def watchdog(tokens: dict[str, str], stop: threading.Event, agents: "Agents") -> None:
    """Every WATCHDOG_SECONDS: check each repo with a live runner, on any host. Runners
    of a repo that isn't private are killed through their host's agent."""
    ghs = {o: GitHub(o, t) for o, t in tokens.items()}
    first_fail: dict[str, float] = {}
    log.info("watchdog: checking repos with live runners every %ss (fail-closed after %ss)",
             WATCHDOG_SECONDS, WATCHDOG_FAIL_CLOSED_SECONDS)
    while not stop.wait(WATCHDOG_SECONDS):
        by_repo = defaultdict(list)   # repo -> [(host id, runner as reported)]
        for hid, v in agents.live():
            by_repo[v["repo"]].append((hid, v))
        for full, cs in by_repo.items():
            gh = ghs.get(cs[0][1]["owner"])
            reason = watchdog_verdict(gh, full, first_fail, time.time())
            if reason:
                agents.revoke(full)
                log.critical("WATCHDOG: killing %d runner(s) for %s: %s", len(cs), full, reason)
                add_event("critical", full, f"watchdog killed {len(cs)} runner(s): {reason}")
                for hid, c in cs:
                    agents.queue_kill(hid, c["name"])
                    if gh and c["runner_id"]:
                        gh.delete_runner(full, c["runner_id"])
                first_fail.pop(full, None)
            elif full not in first_fail:
                agents.confirm(full)      # verified private just now: tells the agents
        for k in list(first_fail):
            if k not in by_repo:
                first_fail.pop(k)


# --------------------------------------------------------------------------- #
# Dispatcher
# --------------------------------------------------------------------------- #
class Dispatcher:
    def __init__(self, tokens: dict[str, str]):
        self.ghs = {o: GitHub(o, t) for o, t in tokens.items()}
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
        self.agents = Agents()                 # the Docker hosts
        self.queued_since: dict[str, dict[int, float]] = {}   # repo -> job id -> when first seen queued
        self.snapshot: dict = {"generated_at": 0, "repos": [], "containers": [], "recent": [],
                               "events": [], "served": {}, "rate": {}, "poll_seconds": POLL_SECONDS}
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
    def runner_idle(self, gh: GitHub, full: str, rid, name: str, hold: bool) -> bool:
        """True if GitHub says this runner has no job (or is gone)."""
        try:
            r = gh._req("GET", f"/repos/{full}/actions/runners/{rid}")
            if r.status_code == 404 or (r.ok and not r.json().get("busy")):
                log.info("runner %s idle%s, removing", name,
                         " while paused" if hold else f" for >{IDLE_TIMEOUT_SECONDS}s")
                return True
        except RateLimited:
            pass
        except Exception as e:
            log.warning("idle check for %s failed: %s", name, e)
        return False

    def reap(self) -> None:
        hold = paused()
        self.agents.expire()
        while self.agents.to_delete:
            self.pending_deletes.append(self.agents.to_delete.popleft())
        while self.pending_deletes:
            owner, full, rid = self.pending_deletes.popleft()
            gh = self.ghs.get(owner)
            if gh:
                gh.delete_runner(full, rid)
        now = time.time()
        # Agents remove finished runners themselves; idle ones are found here (only the
        # dispatcher has the GitHub tokens) and killed through their agent.
        for hid, x in self.agents.running(now):
            gh = self.ghs.get(x["owner"])
            if gh and x["runner_id"] and now - max(x["created"], x["started"]) > (
                    PAUSED_IDLE_SECONDS if hold else IDLE_TIMEOUT_SECONDS):
                if self.runner_idle(gh, x["repo"], x["runner_id"], x["name"], hold):
                    self.agents.queue_kill(hid, x["name"])
                    gh.delete_runner(x["repo"], x["runner_id"])

    # ---- per repo ------------------------------------------------------- #
    def scan_repo(self, gh: GitHub, full: str) -> list[dict]:
        """All active jobs of a repo (local and GitHub-hosted), for dispatch + dashboard."""
        jobs = []
        types = self.agents.job_types(full, setting("image_rules"))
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
                    jobs.append(job_record(j, run, full, gh.owner, types))
        self.active_runs[full] = len(active_runs)
        return jobs

    def claimable(self, full: str, queued: list[dict], now: float) -> list[dict]:
        """The queued jobs this dispatcher may start runners for now: with CLAIM_DELAY_SECONDS,
        those that other dispatchers have left alone for that long."""
        seen = self.queued_since.get(full, {})
        self.queued_since[full] = seen = {j["id"]: seen.get(j["id"], now) for j in queued}
        return [j for j in queued if now - seen[j["id"]] >= CLAIM_DELAY_SECONDS
                or CLAIM_NOW_LABELS & {l.lower() for l in j["labels"]}]

    def handle_repo(self, gh: GitHub, full: str) -> int:
        """Have runners started for this repo's queued jobs, on hosts with a free slot.
        Returns how many."""
        jobs = self.scan_repo(gh, full)
        self.repo_state[full] = {"owner": gh.owner, "jobs": jobs, "updated": time.time()}
        queued = sorted((j for j in jobs if j["local"] and j["status"] == "queued"),
                        key=lambda j: j["created_at"] or "")
        if not queued:
            self.queued_since.pop(full, None)
            return 0
        if not self.agents.settled():
            for j in queued:
                j["phase"] = "waiting for hosts"
            return 0
        runners = gh.get(f"/repos/{full}/actions/runners", {"per_page": 100}).get("runners", [])
        ours = [r for r in runners if r["name"].startswith(f"{NAME_PREFIX}-")]
        # Runners on a host that went offline don't count, so their registrations are
        # deleted and the jobs start elsewhere.
        live_ids = self.agents.live_runner_ids(full)
        for r in ours:  # registrations whose container is gone
            if str(r["id"]) not in live_ids and not r.get("busy"):
                log.info("deleting orphan runner registration %s on %s", r["name"], full)
                if gh.delete_runner(full, r["id"]) is not False:    # False: it may have a job after all
                    self.agents.discard(r["name"])
        idle = [r for r in ours if str(r["id"]) in live_ids and not r.get("busy")]
        ready = self.claimable(full, queued, time.time())
        if paused():
            for j in queued:
                j["phase"] = "paused"
            return 0
        if CLAIM_DELAY_SECONDS:
            ready = without_covered(ready, [r for r in runners if r not in ours])
        for j in queued:
            j["phase"] = "waiting for another dispatcher"
        for j in ready:
            j["phase"] = "runner starting"
        rules, spawned, waiting, refused = setting("image_rules"), 0, 0, False
        for j in uncovered(ready, idle):
            image = image_for(full, j["type"], rules)
            host = None if refused else self.pick_host(full, image)
            if host is None:
                waiting += 1
                j["phase"] = "waiting for free slot"
                online = [v for v in self.agents.views() if v["online"]]
                if (image or online) and not any(has_image(v, image) for v in online):
                    j["phase"] = f"no online host has the {image or 'standard'} image"
            elif self.spawn(gh, full, host, j["type"], image):
                spawned += 1
            else:
                refused = True
                j["phase"] = None
        if waiting:
            log.info("%s: %d job(s) waiting for a free runner slot", full, waiting)
        return spawned

    def pick_host(self, full: str, image: str = "") -> str | None:
        """Host with this image for one more runner of repo `full`, or None if every one is full.
        The least loaded host (share of its slots in use) comes first, so the work is spread
        by each host's size. Between equally loaded ones: a host that already holds the repo's
        download cache, then the one with the most free slots, then this machine. Hosts where
        a start for this repo just failed come last."""
        cands = [v for v in self.agents.views() if v["online"] and not v["drain"] and has_image(v, image) and v["docker_ok"]
                 and image not in v["full_images"]
                 and not v["wrong_arch"] and v["max_runners"] > v["busy_slots"]]
        if not cands:
            return None
        return max(cands, key=lambda v: (full not in v["failed"], -v["busy_slots"] / v["max_runners"],
                                         CACHE_VOLUMES and has_cache(v["cache_volumes"], full),
                                         v["max_runners"] - v["busy_slots"], v["local"]))["id"]

    def spawn(self, gh: GitHub, full: str, host: str, jtype: str = "", image: str = "") -> bool:
        """Register a JIT runner for repo `full` and one job type, so GitHub gives it no job of
        another type; the agent on `host` starts it at its next sync."""
        code, live = gh.repo_fresh(full)
        if code != 200 or not is_private(live):
            self.agents.revoke(full)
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
            "labels": RUNNER_LABELS + ([jtype] if jtype else []), "work_folder": "_work",
        })
        rid = resp["runner"]["id"]
        self.agents.confirm(full)  # verified private just now
        self.agents.queue_start(host, {"op": "start", "name": name, "owner": gh.owner, "repo": full,
                                       "runner_id": str(rid), "jit": resp["encoded_jit_config"], "image": image,
                                       "limits": runner_limits(self.agents.config().get(host))})
        log.info("asked host %s to start runner %s for %s%s", host, name, full, f" (image {image})" if image else "")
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
        containers, hosts = [], []
        for v in self.agents.views():
            hosts.append({k: x for k, x in v.items() if k not in ("containers", "cache_volumes", "busy_slots", "starting", "failed")})
            starts = {x["name"] for x in v["starting"]}
            for x in v["starting"]:
                containers.append({"name": x["name"], "repo": x["repo"], "status": "starting", "stage": x["stage"],
                                   "image": x["image"],
                                   "created": time.time() - x["seconds"], "stage_seconds": x["stage_seconds"],
                                   "host": v["id"], "online": v["online"]})
            for x in v["containers"]:
                if x["name"] in starts:
                    continue
                containers.append({"name": x["name"], "repo": x["repo"], "status": x["status"],
                                   "created": x["created"], "host": v["id"], "online": v["online"],
                                   "image": x["image"], "stage": x["stage"], "job": x["job"], "step": x["step"],
                                   "stage_seconds": x["stage_seconds"]})
        repos = [{"repo": full, "owner": st["owner"], "updated": st["updated"], "jobs": st["jobs"]}
                 for full, st in sorted(self.repo_state.items()) if st["jobs"]]
        self.snapshot = {
            "generated_at": time.time(),
            "cycle_seconds": round(cycle_seconds, 2),
            "poll_seconds": POLL_SECONDS,
            "capacity": sum(h["max_runners"] for h in hosts if h["online"] and not h["drain"]),
            "host_name": HOST_NAME,
            "version": SOFTWARE_VERSION,
            "warn": {"disk_percent": DISK_WARN_PERCENT, "temp_c": TEMP_WARN_CELSIUS},
            "hosts": hosts,
            "paused": paused(),
            "labels": RUNNER_LABELS,
            "required_label": REQUIRED_LABEL,
            "served_repos": sorted(f for r in self.repos.values() for f in r),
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
                    self.queued_since.pop(full, None)
        self.reap()
        for owner, gh in self.ghs.items():
            for full in list(self.repos.get(owner, [])):
                now = time.time()
                if now < self.next_poll.get(full, 0):
                    continue
                try:
                    self.handle_repo(gh, full)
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
# Dashboard (served by the dispatcher)
# --------------------------------------------------------------------------- #
def job_record(j: dict, run: dict, full: str, owner: str, types=()) -> dict:
    labels = j.get("labels", [])
    jtype = job_type(labels, types)
    ours = REQUIRED_LABEL in {l.lower() for l in labels}
    return {
        "id": j["id"], "repo": full, "owner": owner,
        "name": j.get("name"), "workflow": run.get("name"),
        "run_id": run.get("id"), "run_number": run.get("run_number"),
        "branch": run.get("head_branch"), "event": run.get("event"),
        "status": j.get("status"), "conclusion": j.get("conclusion"),
        "labels": labels, "local": jtype is not None, "type": jtype or "",
        "runner": j.get("runner_name") or "",
        "created_at": j.get("created_at"), "started_at": j.get("started_at"),
        "url": j.get("html_url"),
        # Asks for this system, but with a label no host here has an image for.
        "phase": "no image for its labels" if ours and jtype is None and j.get("status") == "queued" else None,
    }


def has_image(view: dict, image: str) -> bool:
    return image in view["images"] if image else view["image"]


# ---- dashboard sign-in (username + password [+ TOTP], roles, stateless JWT) ---- #
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 14, 8, 1
SCRYPT_MAXMEM = 64 * 1024 * 1024
USERNAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,63}")
MIN_PASSWORD_LEN = 8
MAX_PASSWORD_LEN = 1024
LOGIN_MAX_FAILURES = 5          # per username, within LOGIN_WINDOW_SECONDS
LOGIN_WINDOW_SECONDS = 900
ROLES = ("owner", "user")       # owners can also manage users
LOGIN_MESSAGES = {
    "bad": "Wrong username, password or authenticator code.",
    "locked": "Too many failed sign-in attempts. Wait 15 minutes and try again.",
    "nousers": "No dashboard users are set up yet. Add the first one (the owner) with the "
               "add-user command (see the README).",
    "out": "You are signed out.",
    "expired": "Your sign-in ended. Sign in again.",
}


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P,
                        maxmem=SCRYPT_MAXMEM, dklen=32)
    b64 = lambda b: base64.b64encode(b).decode()
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${b64(salt)}${b64(dk)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, want = stored.split("$")
        if algo != "scrypt":
            return False
        want_b = base64.b64decode(want, validate=True)
        got = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt, validate=True),
                             n=int(n), r=int(r), p=int(p), maxmem=SCRYPT_MAXMEM, dklen=len(want_b) or 32)
        return secrets.compare_digest(got, want_b)
    except (ValueError, TypeError, OverflowError):  # malformed line or cost too high
        return False


_DUMMY_HASH: list[str] = []


def dummy_hash() -> str:
    """Checked for unknown usernames, so they take as long as known ones."""
    if not _DUMMY_HASH:
        _DUMMY_HASH.append(hash_password(secrets.token_urlsafe(16)))
    return _DUMMY_HASH[0]


def temp_password() -> str:
    return secrets.token_urlsafe(12)  # 16 characters


def password_problem(new: str, current: str | None = None) -> str | None:
    if len(new) < MIN_PASSWORD_LEN or len(new) > MAX_PASSWORD_LEN:
        return f"Use at least {MIN_PASSWORD_LEN} characters."
    if current is not None and new == current:
        return "Choose a password different from the current one."
    return None


def new_user(hashed: str, role: str = "user", must_change: bool = False) -> dict:
    return {"hash": hashed, "totp": None, "role": role, "must_change": must_change}


def load_users(path: Path | None = None) -> dict[str, dict]:
    """Read "name:scrypt$...[:totp=BASE32][:role=owner][:change=1]" lines into
    {name: {hash, totp, role, must_change}}. Blank lines and # comments are skipped.
    Read on every request, so changes made with the commands apply at once."""
    path = path or DASHBOARD_USERS_FILE
    users: dict[str, dict] = {}
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (FileNotFoundError, IsADirectoryError, PermissionError):
        return users
    for n, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        user, _, rest = line.partition(":")
        h, *extra = rest.split(":")
        opts = dict(e.partition("=")[::2] for e in extra)
        totp, role = opts.get("totp") or None, opts.get("role", "user")
        if (not USERNAME_RE.fullmatch(user) or not h.startswith("scrypt$") or role not in ROLES
                or (totp is not None and not totp_valid_secret(totp))):
            log.warning("dashboard: ignoring malformed line %d in %s", n, path)
            continue
        users[user] = {"hash": h, "totp": totp, "role": role, "must_change": opts.get("change") == "1"}
    return users


def write_users(path: Path, users: dict[str, dict]) -> None:
    lines = ["# Dashboard users: name:password-hash[:totp=secret][:role=owner][:change=1]",
             "# Manage in the dashboard (owners) or with: python /app/dispatcher.py <command> (see README)"]
    for user, u in users.items():
        line = f"{user}:{u['hash']}"
        if u.get("totp"):
            line += f":totp={u['totp']}"
        if u.get("role") == "owner":
            line += ":role=owner"
        if u.get("must_change"):
            line += ":change=1"
        lines.append(line)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    try:
        tmp.chmod(0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def seed_default_owner() -> bool:
    """Every start: the default owner (DASHBOARD_DEFAULT_OWNER, "admin") always exists. Its
    password must be changed at the first sign-in. On a first start (no users) it gets
    DASHBOARD_DEFAULT_PASSWORD. Next to existing users it gets a random password, saved in
    admin-password.txt next to the users file: a known password would let anyone who reaches the dashboard
    first take an owner account. An existing account is left as it is, also one that is not an
    owner: making whoever uses that name an owner is for an owner to decide (set-role). True if
    the account was created."""
    name, password = DASHBOARD_DEFAULT_OWNER, DASHBOARD_DEFAULT_PASSWORD
    pw_file = DASHBOARD_USERS_FILE.with_name("admin-password.txt")
    if not USERNAME_RE.fullmatch(name) or not password:
        log.error("dashboard: DASHBOARD_DEFAULT_OWNER / DASHBOARD_DEFAULT_PASSWORD invalid; "
                  "no default owner created")
        return False
    with USERS_LOCK:
        users = load_users()
        u = users.get(name)
        if u:
            if u["role"] != "owner":
                log.error("dashboard: the default owner %r is not an owner. An owner can make it one "
                          "with: python /app/dispatcher.py set-role %s owner", name, name)
                add_event("warning", "dashboard", f"default owner {name} is not an owner")
            return False
        first = not users
        if not first:
            password = secrets.token_urlsafe(12)
            try:
                write_secret_file(pw_file, password + "\n")
            except OSError as e:
                log.error("dashboard: can't write %s: %s", pw_file, e)
                return False
        users[name] = new_user(hash_password(password), "owner", must_change=True)
        try:
            write_users(DASHBOARD_USERS_FILE, users)
        except OSError as e:
            log.error("dashboard: can't set up the default owner in %s: %s", DASHBOARD_USERS_FILE, e)
            return False
    if first:
        log.warning("dashboard: created the default owner %r with the default password. Sign in "
                    "now and choose a new password.", name)
    else:
        log.warning("dashboard: created the default owner %r; its first password is in %s (on the "
                    "host: secrets/dashboard/%s)", name, pw_file,
                    pw_file.name)
    add_event("warning", "dashboard", f"default owner {name} created; its password must be changed at first sign-in")
    return True


def write_secret_file(path: Path, text: str) -> None:
    """Write text readable by this user only (0600), replacing the file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, path)


def default_owner_protected(name: str, action: str, role: str = "") -> str | None:
    """Why this change to the default owner is refused, or None. It can't be removed or made a
    normal user: it is always there, so the dashboard can always be managed."""
    if name != DASHBOARD_DEFAULT_OWNER:
        return None
    if action == "remove":
        return f"{name} is the default owner and can't be removed."
    if action == "role" and role != "owner":
        return f"{name} is the default owner and must stay an owner."
    return None


def owners(users: dict[str, dict]) -> list[str]:
    return [n for n, u in users.items() if u["role"] == "owner"]


class UsersFileError(Exception):
    pass


class ActionError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code, self.message = code, message


USERS_LOCK = threading.Lock()   # serializes dashboard writes to the users file


def update_users(change):
    """Load the users file, let change(users) edit it in place, write it back.
    change may raise ActionError to refuse; its return value is passed through."""
    with USERS_LOCK:
        users = load_users()
        result = change(users)
        try:
            write_users(DASHBOARD_USERS_FILE, users)
        except OSError as e:
            log.error("dashboard: can't write %s: %s", DASHBOARD_USERS_FILE, e)
            raise UsersFileError(
                "Can't save: the users file isn't writable by the dispatcher (is the "
                "secrets/dashboard mount read-only?). Use the commands in the README instead.") from e
        return result


# ---- TOTP (RFC 6238: 30 s steps, 6 digits, SHA-1, as authenticator apps expect) ---- #
TOTP_STEP, TOTP_DIGITS, TOTP_SKEW = 30, 6, 1   # accept one step either side (clock drift)
TOTP_SETUP_SECONDS = 600                         # time to finish setting up the app


def totp_new_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def totp_valid_secret(secret: str) -> bool:
    try:
        return len(_totp_key(secret)) >= 10
    except ValueError:
        return False


def _totp_key(secret: str) -> bytes:
    s = secret.strip().replace(" ", "").upper()
    return base64.b32decode(s + "=" * (-len(s) % 8))


def totp_code(secret: str, counter: int) -> str:
    mac = hmac.new(_totp_key(secret), counter.to_bytes(8, "big"), hashlib.sha1).digest()
    o = mac[-1] & 0x0F
    return f"{(int.from_bytes(mac[o:o + 4], 'big') & 0x7FFFFFFF) % 10 ** TOTP_DIGITS:0{TOTP_DIGITS}d}"


def totp_match(secret: str, code: str, now: float | None = None) -> int | None:
    """Returns the matching time step, or None. Callers reject steps already used (replay)."""
    code = (code or "").strip().replace(" ", "")
    if not re.fullmatch(rf"\d{{{TOTP_DIGITS}}}", code):
        return None
    step = int((now if now is not None else time.time()) // TOTP_STEP)
    for c in range(step - TOTP_SKEW, step + TOTP_SKEW + 1):
        if hmac.compare_digest(totp_code(secret, c), code):
            return c
    return None


def totp_uri(user: str, secret: str) -> str:
    issuer = "Local runners"
    return (f"otpauth://totp/{quote(issuer)}:{quote(user)}?secret={secret}&issuer={quote(issuer)}"
            f"&algorithm=SHA1&digits={TOTP_DIGITS}&period={TOTP_STEP}")


def totp_display(secret: str) -> str:
    return " ".join(secret[i:i + 4] for i in range(0, len(secret), 4))


# ---- JWT (HS256) sign-in tokens: no server-side sessions ------------------- #
TOKEN_COOKIE = "ldr_token"
_JWT_HEADER = {"alg": "HS256", "typ": "JWT"}


def _b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _b64url_dec(s: str) -> bytes:
    if not re.fullmatch(r"[A-Za-z0-9_-]*", s):
        raise ValueError("not base64url")
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def jwt_encode(claims: dict, key: bytes) -> str:
    head = _b64url(json.dumps(_JWT_HEADER, separators=(",", ":")).encode())
    body = _b64url(json.dumps(claims, separators=(",", ":")).encode())
    sig = hmac.new(key, f"{head}.{body}".encode(), hashlib.sha256).digest()
    return f"{head}.{body}.{_b64url(sig)}"


def jwt_decode(token: str | None, key: bytes, use: str, now: float | None = None) -> dict | None:
    """Verified, unexpired claims, or None. Only HS256 is accepted (never "none" or another
    algorithm), and "use" must match, so e.g. a TOTP-setup token can't sign anyone in."""
    try:
        head, body, sig = (token or "").split(".")
        if json.loads(_b64url_dec(head)) != _JWT_HEADER:
            return None
        want = hmac.new(key, f"{head}.{body}".encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(want, _b64url_dec(sig)):
            return None
        claims = json.loads(_b64url_dec(body))
    except (ValueError, TypeError):  # bad split, base64 or JSON
        return None
    exp = claims.get("exp") if isinstance(claims, dict) else None
    if claims is None or not isinstance(claims, dict) or claims.get("use") != use:
        return None
    if isinstance(exp, bool) or not isinstance(exp, (int, float)):
        return None
    return claims if exp > (time.time() if now is None else now) else None


def password_version(hashed: str) -> str:
    """Short fingerprint of a stored password hash. Sign-in tokens carry it, so changing or
    resetting a password (or removing the user) makes all older tokens invalid at once."""
    return hashlib.sha256(hashed.encode()).hexdigest()[:16]


def issue_login_token(key: bytes, user: str, hashed: str, ttl: float, now: float | None = None) -> str:
    now = int(time.time() if now is None else now)
    return jwt_encode({"use": "login", "sub": user, "pwv": password_version(hashed),
                       "iat": now, "exp": now + int(ttl), "jti": secrets.token_urlsafe(12)}, key)


def check_login_token(key: bytes, token: str | None, users: dict[str, dict]) -> dict | None:
    """Claims of a valid sign-in token whose user still exists with the same password."""
    c = jwt_decode(token, key, "login")
    if not c or not isinstance(c.get("sub"), str) or not isinstance(c.get("jti"), str):
        return None
    u = users.get(c["sub"])
    if not u or not hmac.compare_digest(str(c.get("pwv", "")), password_version(u["hash"])):
        return None
    return c


def csrf_for(key: bytes, claims: dict) -> str:
    """CSRF token derived from one sign-in token. Page scripts get it from /api/status (the
    token cookie itself is HttpOnly); other websites can't read it."""
    return _b64url(hmac.new(key, f"csrf:{claims['jti']}".encode(), hashlib.sha256).digest())


def load_or_create_jwt_key(path: Path | None = None) -> bytes:
    """The HS256 signing key, kept next to the users file so sign-ins survive restarts.
    Deleting it (and restarting) signs everyone out."""
    path = path or DASHBOARD_JWT_KEY_FILE
    try:
        key = base64.b64decode(path.read_text(encoding="utf-8").strip(), validate=True)
        if len(key) >= 32:
            return key
        log.warning("dashboard: signing key in %s is too short; making a new one", path)
    except FileNotFoundError:
        pass
    except (ValueError, OSError) as e:
        log.warning("dashboard: can't read signing key %s (%s); making a new one", path, e)
    key = secrets.token_bytes(32)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(base64.b64encode(key).decode() + "\n", encoding="utf-8")
        try:
            path.chmod(0o600)
        except OSError:
            pass
        log.info("dashboard: created token signing key %s", path)
    except OSError as e:
        log.warning("dashboard: can't save signing key to %s (%s); everyone is signed out "
                    "when the dispatcher restarts", path, e)
    return key


class LoginGuard:
    """The only sign-in state kept in memory: failed-attempt counters (lockout) and the
    TOTP time steps already used (no replay). Sign-ins themselves are JWTs."""

    def __init__(self):
        self.lock = threading.Lock()
        self.failures: dict[str, deque] = defaultdict(deque)
        self.totp_last: dict[str, int] = {}

    def locked_out(self, key: str, now: float | None = None) -> bool:
        now = now or time.time()
        with self.lock:
            q = self.failures[key]
            while q and q[0] < now - LOGIN_WINDOW_SECONDS:
                q.popleft()
            if not q:
                self.failures.pop(key, None)
            return len(q) >= LOGIN_MAX_FAILURES

    def record_failure(self, key: str, now: float | None = None) -> None:
        with self.lock:
            self.failures[key].append(now or time.time())

    def clear_failures(self, key: str) -> None:
        with self.lock:
            self.failures.pop(key, None)

    def use_totp_step(self, user: str, step: int) -> bool:
        """Accept each TOTP step once per user, so a seen code can't be replayed."""
        with self.lock:
            if step <= self.totp_last.get(user, -1):
                return False
            self.totp_last[user] = step
            return True


def check_login(guard: LoginGuard, users: dict[str, dict], user: str, password: str,
                code: str = "") -> str:
    """Returns "ok", "bad", "locked" or "nousers". A user with TOTP also needs a valid,
    unused code; any wrong part gives the same "bad" so nothing is revealed."""
    if not users:
        return "nousers"
    key = user if user in users else "*unknown*"   # unknown names share one bucket
    if guard.locked_out(key):
        return "locked"
    u = users.get(user)
    ok = verify_password(password, u["hash"] if u else dummy_hash()) and u is not None
    if ok and u.get("totp"):
        step = totp_match(u["totp"], code)
        ok = step is not None and guard.use_totp_step(user, step)
    if ok:
        guard.clear_failures(key)
        return "ok"
    guard.record_failure(key)
    return "bad"


def _check_own_password(guard: LoginGuard, user: str, password: str) -> dict:
    """Re-check the signed-in user's password before a sensitive change. Wrong
    passwords count toward the same lockout as failed sign-ins."""
    if guard.locked_out(user):
        raise ActionError(429, "Too many wrong passwords. Wait 15 minutes and try again.")
    u = load_users().get(user)
    if not u:
        raise ActionError(403, "Your user no longer exists.")
    if not verify_password(password, u["hash"]):
        guard.record_failure(user)
        raise ActionError(403, "The password is wrong.")
    return u


def change_password(guard: LoginGuard, user: str, current: str, new: str) -> tuple[int, str, str | None]:
    """Dashboard: a signed-in user changes their own password (also ends a forced change).
    Returns (status, message, new password hash). All older sign-in tokens stop working;
    the caller gives this browser a fresh one from the new hash."""
    try:
        _check_own_password(guard, user, current)
        problem = password_problem(new, current)
        if problem:
            raise ActionError(400, problem)
        hashed = hash_password(new)

        def change(users):
            if user not in users:
                raise ActionError(403, "Your user no longer exists.")
            users[user].update(hash=hashed, must_change=False)   # TOTP and role are kept
        update_users(change)
    except ActionError as e:
        return e.code, e.message, None
    except UsersFileError as e:
        return 500, str(e), None
    guard.clear_failures(user)
    log.info("dashboard: %s changed their password", user)
    return 200, "Password changed. Your other signed-in browsers were signed out.", hashed


def totp_start(key: bytes, user: str) -> dict:
    """Dashboard: a new TOTP secret, plus a short-lived signed setup token carrying it,
    which totp_enable needs back (so nothing is stored until the user confirms)."""
    secret = totp_new_secret()
    now = int(time.time())
    setup = jwt_encode({"use": "totp-setup", "sub": user, "secret": secret,
                        "iat": now, "exp": now + TOTP_SETUP_SECONDS}, key)
    return {"secret": totp_display(secret), "uri": totp_uri(user, secret), "setup": setup}


def totp_enable(guard: LoginGuard, key: bytes, user: str, password: str, code: str,
                setup: str) -> tuple[int, str]:
    try:
        _check_own_password(guard, user, password)
        c = jwt_decode(setup, key, "totp-setup")
        if not c or c.get("sub") != user or not totp_valid_secret(str(c.get("secret", ""))):
            raise ActionError(400, "The setup expired. Start it again.")
        secret = c["secret"]
        step = totp_match(secret, code)
        if step is None:
            raise ActionError(400, "That code doesn't match. Check the phone's clock and try again.")

        def change(users):
            if user not in users:
                raise ActionError(403, "Your user no longer exists.")
            users[user]["totp"] = secret
        update_users(change)
    except ActionError as e:
        return e.code, e.message
    except UsersFileError as e:
        return 500, str(e)
    guard.clear_failures(user)
    guard.use_totp_step(user, step)
    log.info("dashboard: %s turned on TOTP", user)
    add_event("info", "dashboard", f"{user} turned on two-factor sign-in")
    return 200, "Two-factor sign-in is on. You'll need the app's code from now on."


def totp_disable(guard: LoginGuard, user: str, password: str, code: str) -> tuple[int, str]:
    try:
        u = _check_own_password(guard, user, password)
        if not u.get("totp"):
            raise ActionError(400, "Two-factor sign-in is already off.")
        step = totp_match(u["totp"], code)
        if step is None or not guard.use_totp_step(user, step):
            guard.record_failure(user)
            raise ActionError(403, "That code doesn't match.")

        def change(users):
            if user in users:
                users[user]["totp"] = None
        update_users(change)
    except ActionError as e:
        return e.code, e.message
    except UsersFileError as e:
        return 500, str(e)
    guard.clear_failures(user)
    log.info("dashboard: %s turned off TOTP", user)
    add_event("warning", "dashboard", f"{user} turned off two-factor sign-in")
    return 200, "Two-factor sign-in is off."


def list_users_public(users: dict[str, dict]) -> list[dict]:
    return [{"name": n, "role": u["role"], "totp": bool(u.get("totp")), "must_change": u["must_change"]}
            for n, u in users.items()]


def manage_user(actor: str, action: str, name: str, role: str = "user") -> tuple[int, dict]:
    """Dashboard, owners only: add | reset | role | totp_off | remove another user.
    add and reset return a one-time temporary password the user must change at sign-in."""
    if not USERNAME_RE.fullmatch(name or ""):
        return 400, {"message": "Username: letters, digits and . _ @ - only, max 64."}
    if role not in ROLES:
        return 400, {"message": "Role must be owner or user."}
    if action not in ("add", "reset", "role", "totp_off", "remove"):
        return 400, {"message": "Unknown action."}
    temp = temp_password() if action in ("add", "reset") else None
    hashed = hash_password(temp) if temp else None

    def change(users):
        me = users.get(actor)
        if not me or me["role"] != "owner":
            raise ActionError(403, "Only owners can manage users.")
        if action == "add":
            if name in users:
                raise ActionError(409, f"{name} already exists.")
            users[name] = new_user(hashed, role, must_change=True)
            return f"added {name} ({role})"
        if name not in users:
            raise ActionError(404, f"No user {name}.")
        refused = default_owner_protected(name, action, role)
        if refused:
            raise ActionError(409, refused)
        u = users[name]
        if action == "reset":
            if name == actor:
                raise ActionError(409, "Use Change password for your own password.")
            u.update(hash=hashed, must_change=True)
            return f"reset the password of {name}"
        if action == "totp_off":
            u["totp"] = None
            return f"turned off two-factor sign-in for {name}"
        if action == "role":
            if u["role"] == "owner" and role != "owner" and len(owners(users)) == 1:
                raise ActionError(409, "There must be at least one owner.")
            u["role"] = role
            return f"made {name} {'an owner' if role == 'owner' else 'a user'}"
        if name == actor:
            raise ActionError(409, "You can't remove yourself. Ask another owner.")
        del users[name]
        return f"removed {name}"

    try:
        msg = update_users(change)
    except ActionError as e:
        return e.code, {"message": e.message}
    except UsersFileError as e:
        return 500, {"message": str(e)}
    log.warning("dashboard: %s %s", actor, msg)
    add_event("info", "dashboard", f"{actor} {msg}")
    out = {"message": msg[0].upper() + msg[1:] + "."}
    if temp:
        out["temp_password"] = temp
    return 200, out


def dashboard_host_ok(host: str, extra: set[str]) -> bool:
    """Whether a request's Host header is one the dashboard answers to: localhost or an IP
    address (any port), or a name in DASHBOARD_ALLOWED_HOSTS. This blocks DNS rebinding: such
    a page sends its own host name, never localhost or an IP address."""
    import ipaddress
    host = (host or "").strip().lower()
    if not host:
        return False
    if host in extra:
        return True
    m = re.fullmatch(r"(\[[0-9a-f:.]+\]|[^:\[\]]+)(?::\d{1,5})?", host)
    if not m:
        return False
    name = m.group(1)
    if name == "localhost" or name in extra:
        return True
    try:
        ipaddress.ip_address(name.strip("[]"))
    except ValueError:
        return False
    return True


def dashboard_origin_ok(origin: str, extra: set[str]) -> bool:
    """An Origin header (sent with POSTs) must name a host the dashboard answers to."""
    m = re.fullmatch(r"https?://([^/]+)", (origin or "").strip().lower())
    return bool(m) and dashboard_host_ok(m.group(1), extra)


def container_gateway(route_file: str = "/proc/net/route") -> str:
    """This container's default gateway: where Docker's port forwarding comes from when the
    dashboard is opened on the machine itself (localhost), and where the machine's own
    containers come from. Other computers keep their own address. Empty if unknown."""
    try:
        with open(route_file, encoding="ascii") as f:
            for line in f.readlines()[1:]:
                parts = line.split()
                if len(parts) > 3 and parts[1] == "00000000" and int(parts[3], 16) & 2:
                    return socket.inet_ntoa(int(parts[2], 16).to_bytes(4, "little"))
    except (OSError, ValueError):
        pass
    return ""


def dashboard_client_local(addr: str, gateway: str) -> bool:
    """A request from this machine (not another computer): loopback inside the container, or
    the container's gateway."""
    import ipaddress
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_loopback or (bool(gateway) and str(ip) == gateway)


def serve_dashboard(d: "Dispatcher", wd: threading.Thread) -> None:
    extra_hosts = {h.strip().lower() for h in os.environ.get("DASHBOARD_ALLOWED_HOSTS", "").split(",") if h.strip()}
    gateway = container_gateway()
    publish = os.environ.get("DASHBOARD_PUBLISH", "").strip() or "127.0.0.1"
    jwt_key = load_or_create_jwt_key()
    ttl = DASHBOARD_TOKEN_HOURS * 3600
    guard = LoginGuard()
    seed_default_owner()
    startup_users = load_users()
    if not startup_users:
        log.warning("dashboard: no users in %s, so nobody can sign in. Add the first one "
                    "(the owner) with: python /app/dispatcher.py add-user <name> (see README)",
                    DASHBOARD_USERS_FILE)
    elif not owners(startup_users):
        log.warning("dashboard: no user is an owner, so nobody can manage users in the dashboard. "
                    "Fix with: python /app/dispatcher.py set-role <name> owner")

    def cookie(value: str, max_age: int) -> str:
        c = f"{TOKEN_COOKIE}={value}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}"
        return c + "; Secure" if DASHBOARD_COOKIE_SECURE else c

    # JSON POST endpoints -> allowed while the user still has to replace a temporary password?
    JSON_POSTS = {"/api/kill": False, "/api/password": True, "/api/totp/start": False,
                  "/api/totp/enable": False, "/api/totp/disable": False, "/api/users": False,
                  "/api/settings": False, "/api/hosts": False, "/api/hosts/run": False,
                  "/api/cache/settings": False,
                  "/api/cache/cleanup": False}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # keep dispatcher logs clean
            pass

        def _send(self, code: int, body: bytes, ctype: str, headers: dict | None = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "same-origin")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; script-src 'self' 'unsafe-inline'; "
                             "style-src 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; "
                             "form-action 'self'; frame-ancestors 'none'")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj: dict, headers: dict | None = None) -> None:
            self._send(code, json.dumps(obj).encode(), "application/json", headers)

        def _redirect(self, location: str, headers: dict | None = None) -> None:
            self._send(303, b"", "text/plain", dict(headers or {}, Location=location))

        def _token(self) -> str | None:
            for part in (self.headers.get("Cookie") or "").split(";"):
                k, _, v = part.strip().partition("=")
                if k == TOKEN_COOKIE:
                    return v
            return None

        def _auth(self):
            """(token claims, user record) for a valid sign-in token, else (None, None)."""
            users = load_users()
            c = check_login_token(jwt_key, self._token(), users)
            return (c, users[c["sub"]]) if c else (None, None)

        def _body(self, limit: int) -> bytes | None:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return None
            if length <= 0 or length > limit:
                return None
            return self.rfile.read(length)

        def _local(self) -> bool:
            return dashboard_client_local(self.client_address[0], gateway)

        def _refused(self) -> str | None:
            """Why this request is refused before anything else, or None."""
            if not dashboard_host_ok(self.headers.get("Host") or "", extra_hosts):
                return "forbidden host"
            if not self._local() and not setting("external_access"):
                return ("Access from other computers is turned off. Open the dashboard on the "
                        "dispatcher's machine, or through an SSH tunnel to it.")
            return None

        def do_POST(self):
            refused = self._refused()
            if refused:
                return self._json(403, {"message": refused})
            origin = self.headers.get("Origin") or ""
            if origin and not dashboard_origin_ok(origin, extra_hosts):
                return self._json(403, {"message": "forbidden origin"})
            path = self.path.split("?", 1)[0]
            if path == "/login":
                return self._login()
            if path != "/logout" and path not in JSON_POSTS:
                return self._json(404, {"message": "not found"})
            c, u = self._auth()
            if not c:
                return self._json(401, {"message": "sign in first"})
            if not secrets.compare_digest(self.headers.get("X-CSRF-Token") or "", csrf_for(jwt_key, c)):
                return self._json(403, {"message": "missing or invalid token"})
            user = c["sub"]
            if path == "/logout":
                log.info("dashboard: %s signed out", user)
                return self._json(200, {"message": "signed out"}, {"Set-Cookie": cookie("", 0)})
            if u["must_change"] and not JSON_POSTS[path]:
                return self._json(403, {"message": "Change your password first."})
            if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                return self._json(415, {"message": "expected JSON"})
            raw = self._body(32768 if path == "/api/settings" else 4096)
            try:
                body = json.loads(raw) if raw is not None else None
            except ValueError:
                body = None
            if not isinstance(body, dict):
                return self._json(400, {"message": "bad body"})
            arg = lambda k: str(body.get(k) or "")
            if path == "/api/password":
                code, msg, hashed = change_password(guard, user, arg("current"), arg("new"))
                headers = {"Set-Cookie": cookie(issue_login_token(jwt_key, user, hashed, ttl), int(ttl))} if hashed else None
                return self._json(code, {"message": msg}, headers)
            if path == "/api/totp/start":
                return self._json(200, totp_start(jwt_key, user))
            if path == "/api/totp/enable":
                code, msg = totp_enable(guard, jwt_key, user, arg("password"), arg("code"), arg("setup"))
                return self._json(code, {"message": msg})
            if path == "/api/totp/disable":
                code, msg = totp_disable(guard, user, arg("password"), arg("code"))
                return self._json(code, {"message": msg})
            if path == "/api/users":
                code, out = manage_user(user, arg("action"), arg("user"), arg("role") or "user")
                return self._json(code, out)
            if path == "/api/settings":
                if u["role"] != "owner":
                    return self._json(403, {"message": "Only owners can change settings."})
                code, out = update_settings(user, body)
                return self._json(code, dict(out, client_local=self._local()) if code == 200 else out)
            if path == "/api/hosts":
                if u["role"] != "owner":
                    return self._json(403, {"message": "Only owners can change hosts."})
                code, out = update_host(user, body, d.agents)
                return self._json(code, out)
            if path == "/api/hosts/run":
                if u["role"] != "owner":
                    return self._json(403, {"message": "Only owners can manage hosts and see their logs."})
                return self._json(*run_host_action(user, body, d.agents))
            if path in ("/api/cache/settings", "/api/cache/cleanup"):
                if u["role"] != "owner":
                    return self._json(403, {"message": "Only owners can change the cache."})
                host = (parse_qs(self.path.partition("?")[2]).get("host") or [""])[0].strip().lower()
                code, out = change_cache(user, path.rsplit("/", 1)[1], body, host, d.agents)
                return self._json(code, out)
            code, msg = d.agents.force_kill(arg("container"), d.pending_deletes, user)
            self._json(code, {"message": msg})

        def _login(self):
            if not (self.headers.get("Content-Type") or "").startswith("application/x-www-form-urlencoded"):
                return self._redirect("/login?e=bad")
            raw = self._body(4096)
            form = parse_qs(raw.decode("utf-8", "replace")) if raw else {}
            user = (form.get("username") or [""])[0].strip()
            password = (form.get("password") or [""])[0]
            code = (form.get("code") or [""])[0]
            users = load_users()
            result = check_login(guard, users, user, password, code)
            if result != "ok":
                if result in ("bad", "locked"):
                    log.warning("dashboard: failed sign-in for %r (%s)", user[:64], result)
                return self._redirect(f"/login?e={result}")
            log.info("dashboard: %s signed in", user)
            token = issue_login_token(jwt_key, user, users[user]["hash"], ttl)
            self._redirect("/", {"Set-Cookie": cookie(token, int(ttl))})

        def do_GET(self):
            # Host check blocks DNS-rebinding pages from reading the API.
            refused = self._refused()
            if refused:
                return self._send(403, refused.encode(), "text/plain; charset=utf-8")
            path, _, query = self.path.partition("?")
            if path == "/healthz":  # no sign-in: used by the Docker health check
                ok = wd.is_alive() and time.time() - d.snapshot.get("generated_at", 0) < POLL_SECONDS * 4 + 120
                return self._send(200 if ok else 503, b"ok" if ok else b"stale", "text/plain")
            c, u = self._auth()
            if path == "/login":
                if c:
                    return self._redirect("/")
                key = (parse_qs(query).get("e") or [""])[0]
                if not load_users():
                    key = "nousers"
                msg = LOGIN_MESSAGES.get(key, "")
                page = (WEB_DIR / "login.html").read_text(encoding="utf-8")
                page = page.replace("{{message}}", html.escape(msg)).replace(
                    "{{message_class}}", "msg" if msg else "msg hidden")
                return self._send(200, page.encode(), "text/html; charset=utf-8")
            if path in ("/", "/index.html", "/cache"):
                if not c:
                    return self._redirect("/login")
                if path == "/cache" and u["must_change"]:
                    return self._redirect("/")
                page = "cache.html" if path == "/cache" else "index.html"
                return self._send(200, (WEB_DIR / page).read_bytes(), "text/html; charset=utf-8")
            cache_paths = ("/api/cache/status", "/api/cache/entries", "/api/cache/settings")
            if path not in ("/api/status", "/api/users", "/api/settings", *cache_paths):
                return self._send(404, b"not found", "text/plain")
            if not c:
                return self._json(401, {"message": "sign in first"})
            me = {"user": c["sub"], "role": u["role"], "totp": bool(u.get("totp")),
                  "must_change_password": u["must_change"], "csrf": csrf_for(jwt_key, c),
                  "signed_in_until": c["exp"]}
            if path == "/api/users":
                if u["role"] != "owner" or u["must_change"]:
                    return self._json(403, {"message": "Only owners can manage users."})
                return self._json(200, {"users": list_users_public(load_users())})
            if path == "/api/settings":
                if u["role"] != "owner" or u["must_change"]:
                    return self._json(403, {"message": "Only owners can change settings."})
                return self._json(200, dict(runner_settings(), client_local=self._local()))
            if path in cache_paths and not u["must_change"]:
                host = (parse_qs(query).get("host") or [""])[0].strip().lower()
                rest = "&".join(part for part in query.split("&")
                                if part and unquote_plus(part.split("=", 1)[0]) != "host")
                target = "/v1/" + path.rsplit("/", 1)[1] + (f"?{rest}" if rest else "")
                return self._json(*host_cache_api(d.agents, host, "GET", target))
            if u["must_change"]:  # nothing else until the temporary password is replaced
                return self._json(200, dict(me, now=time.time()))
            snap = dict(d.snapshot, now=time.time(), watchdog_alive=wd.is_alive(), paused=paused(), **me)
            self._send(200, json.dumps(snap).encode(), "application/json")

    srv = ThreadingHTTPServer(("0.0.0.0", DASHBOARD_PORT), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, name="dashboard", daemon=True).start()
    log.info("dashboard listening on port %d (published on %s, gateway %s)", DASHBOARD_PORT, publish,
             gateway or "unknown")
    if publish not in ("127.0.0.1", "localhost", "::1"):
        log.warning("dashboard: published on %s: other computers %s open it (plain HTTP; owners "
                    "switch this in the settings)", publish, "can" if setting("external_access") else "can't")


def _ask_password() -> str | None:
    pw = getpass.getpass("New password: ")
    problem = password_problem(pw)
    if problem:
        print(problem, file=sys.stderr)
        return None
    if pw != getpass.getpass("Repeat password: "):
        print("Passwords don't match.", file=sys.stderr)
        return None
    return pw


def users_cli(cmd: str, args: list[str]) -> int:
    """Manage dashboard users in DASHBOARD_USERS_FILE (changes apply without a restart):
      add-user <name>              add a user (the first one becomes the owner), or set a
                                   new password for an existing one; either way the user
                                   must choose their own password at the next sign-in
      remove-user <name>           delete a user
      set-role <name> owner|user   make a user an owner, or a normal user
      enable-totp <name>           set up (or replace) an authenticator app for a user
      disable-totp <name>          turn the authenticator code off for a user
      list-users                   show users, roles and whether TOTP is on"""
    path = DASHBOARD_USERS_FILE
    users = load_users(path)
    if cmd == "list-users":
        for user, u in users.items():
            print(f"{user}\t{u['role']}\tTOTP {'on' if u.get('totp') else 'off'}"
                  + ("\tmust change password" if u["must_change"] else ""))
        if not users:
            print(f"no users in {path}")
        return 0
    user = args[0] if args else input("Username: ").strip()
    if not USERNAME_RE.fullmatch(user):
        print("Username: letters, digits and . _ @ - only, max 64.", file=sys.stderr)
        return 2
    if cmd != "add-user" and user not in users:
        print(f"No user {user} in {path}.", file=sys.stderr)
        return 1
    if cmd == "add-user":
        pw = _ask_password()
        if pw is None:
            return 2
        # Passwords set here are temporary: the user picks their own at the next sign-in.
        if user in users:
            users[user].update(hash=hash_password(pw), must_change=True)
            print(f"Set a new password for {user}; their browsers are signed out, and they must "
                  "choose their own password at the next sign-in.")
        else:
            role = "user" if users else "owner"
            users[user] = new_user(hash_password(pw), role, must_change=True)
            print(f"Added {user} ({role}). They must choose their own password at the first sign-in.")
        write_users(path, users)
    elif cmd == "remove-user":
        refused = default_owner_protected(user, "remove")
        if refused:
            print(refused, file=sys.stderr)
            return 1
        del users[user]
        write_users(path, users)
        print(f"Removed {user}; their browsers are signed out.")
    elif cmd == "set-role":
        role = args[1] if len(args) > 1 else ""
        if role not in ROLES:
            print("Role must be owner or user.", file=sys.stderr)
            return 2
        refused = default_owner_protected(user, "role", role)
        if refused:
            print(refused, file=sys.stderr)
            return 1
        users[user]["role"] = role
        write_users(path, users)
        print(f"{user} is now {'an owner' if role == 'owner' else 'a user'}.")
    elif cmd == "enable-totp":
        secret = totp_new_secret()
        print("Add this to your authenticator app (Google Authenticator, 1Password, Authy, ...):")
        print(f"  Setup key (enter manually, time-based): {totp_display(secret)}")
        print(f"  Or as a link / QR content: {totp_uri(user, secret)}")
        for _ in range(3):
            if totp_match(secret, input("Code shown by the app, to confirm: ")) is not None:
                users[user]["totp"] = secret
                write_users(path, users)
                print(f"TOTP is on for {user}. Sign-in now also needs the app's code.")
                return 0
            print("That code doesn't match. Check the phone's clock and try again.")
        print("TOTP not turned on.", file=sys.stderr)
        return 1
    elif cmd == "disable-totp":
        users[user]["totp"] = None
        write_users(path, users)
        print(f"TOTP is off for {user}.")
    return 0


USER_COMMANDS = ("add-user", "remove-user", "set-role", "enable-totp", "disable-totp", "list-users")


def external_access_cli(args: list[str]) -> int:
    """external-access [on|off|default]: whether other computers may open the dashboard, as the
    owners' switch in the dashboard settings. Without an argument, shows what is in force.
    Use it to turn access back on after switching it off from another computer."""
    arg = (args[0] if args else "").lower()
    if arg in ("on", "off", "default"):
        code, out = update_settings(DASHBOARD_DEFAULT_OWNER + " (command line)",
                                    {"external_access": None if arg == "default" else arg == "on"})
        if code != 200:
            print(out.get("message", "failed"), file=sys.stderr)
            return 1
    elif arg:
        print("Usage: external-access [on|off|default]", file=sys.stderr)
        return 2
    print(f"Access from other computers: {'on' if setting('external_access') else 'off'}"
          f" (default from DASHBOARD_EXTERNAL: {'on' if DASHBOARD_EXTERNAL else 'off'})")
    return 0


def hosts_cli(cmd: str, args: list[str]) -> int:
    """Manage the Docker hosts in AGENTS_FILE, as the dashboard does (applies without a restart):
      add-host <id> [max-runners]  add a host, or give an existing one a new key; prints
                                   the key once (default limit: 2 runners)
      remove-host <id>             forget a host: it gets no more work, its agent is refused
      list-hosts                   show hosts, limits and the certificate fingerprint"""
    hosts = load_agents_config()
    if cmd == "list-hosts":
        for hid, h in hosts.items():
            print(f"{hid}	max {h['max_runners']} runners" + ("	draining" if h["drain"] else ""))
        if not hosts:
            print(f"no hosts in {AGENTS_FILE}")
        crt = AGENT_TLS_DIR / "agent-tls.crt"
        if crt.exists():
            print(f"dispatcher certificate sha256: {cert_fingerprint(crt.read_text(encoding='ascii'))}")
        return 0
    hid = (args[0] if args else input("Host id: ")).strip().lower()
    if not HOST_ID_RE.fullmatch(hid) or hid == "local" or (LOCAL_AGENT and hid == HOST_NAME):
        print(f"Host id: lowercase letters, digits and -, max 32, not {HOST_NAME!r} (this machine's own agent).",
              file=sys.stderr)
        return 2
    if cmd == "remove-host":
        if not remove_host(hid):
            print(f"No host {hid} in {AGENTS_FILE}.", file=sys.stderr)
            return 1
        print(f"Removed {hid}. Its agent is refused from now on; its runners stop within "
              f"{WATCHDOG_FAIL_CLOSED_SECONDS}s.")
        return 0
    try:
        limit = _norm_max_runners(int(args[1])) if len(args) > 1 else None
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    key, existed = add_host(hid, limit)
    limit = load_agents_config()[hid]["max_runners"]
    setup = host_setup(hid, key)
    print(f"{'New key for' if existed else 'Added'} host {hid} (max {limit} runners). On {hid}:")
    print(f"  1. Save this key as secrets/agent/agent.key (shown only now):\n       {key}")
    print("  2. Copy this machine's secrets/dashboard/agent-tls.crt to secrets/agent/dispatcher.crt")
    print(f"     (sha256 {setup['sha256']})")
    print("  3. Put these in its .env:")
    print("".join(f"       {line}\n" for line in setup["env"].splitlines()), end="")
    print("  See docs/multi-machine-setup.md.")
    return 0


HOST_COMMANDS = ("add-host", "remove-host", "list-hosts")


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)-8s %(message)s")
    if len(sys.argv) > 1 and sys.argv[1] in USER_COMMANDS:
        sys.exit(users_cli(sys.argv[1], sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] in HOST_COMMANDS:
        sys.exit(hosts_cli(sys.argv[1], sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] == "external-access":
        sys.exit(external_access_cli(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] == "agent":
        private_rule_self_test()
        sys.exit(run_agent())
    private_rule_self_test()
    problems = config_problems()
    for p in problems:
        log.critical("configuration: %s", p)
    if problems:
        sys.exit(2)
    log.info("labels=%s required=%s prefix=%s memory=%s cpus=%s claim_delay=%ds%s version=%s",
             RUNNER_LABELS, REQUIRED_LABEL, NAME_PREFIX, setting("runner_memory") or "no limit",
             setting("runner_cpus") or "no limit", CLAIM_DELAY_SECONDS,
             f" (not for {', '.join(sorted(CLAIM_NOW_LABELS))})" if CLAIM_NOW_LABELS else "", SOFTWARE_VERSION)
    tokens = load_tokens()
    d = Dispatcher(tokens)

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())

    if LOCAL_AGENT:
        ensure_local_agent()
    wd = threading.Thread(target=watchdog, args=(tokens, stop, d.agents), name="watchdog", daemon=True)
    wd.start()
    serve_dashboard(d, wd)
    serve_agents(d)

    while not stop.is_set():
        if not wd.is_alive():
            log.critical("watchdog died; killing all runners and exiting (fail closed)")
            if d.agents.kill_all():  # give the agents time to fetch the kills
                time.sleep(AGENT_SYNC_SECONDS * 2 + 1)
            sys.exit(3)
        try:
            d.cycle()
        except Exception as e:
            log.exception("cycle failed: %s", e)
        stop.wait(POLL_SECONDS)
    log.info("stopping; running jobs are left to finish")


if __name__ == "__main__":
    main()
