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
REQUIRED_LABEL = os.environ.get("REQUIRED_LABEL", "local-docker").strip().lower()
NAME_PREFIX = os.environ.get("RUNNER_NAME_PREFIX", "ldr")
MAX_RUNNERS = _env_int("MAX_RUNNERS", 4)   # default; owners can override it in the dashboard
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

# Several Docker hosts: this dispatcher starts runners on its own Docker host and,
# through an agent on each other host, on those too (see docs/multi-machine-plan.md).
# Host ids: lowercase letters, digits and "-". This machine's id is HOST_NAME.
HOST_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
HOST_NAME = (os.environ.get("HOST_NAME", "").strip().lower() or "local")
# Dispatcher: HTTPS port the agents call (0 = no agents). Agents, their keys and
# per-host limits are kept in AGENTS_FILE (see hosts_cli); the TLS certificate the
# agents pin is created on first start in AGENT_TLS_DIR.
AGENT_PORT = _env_int("AGENT_PORT", 0)
AGENTS_FILE = Path(os.environ.get("AGENTS_FILE", "/run/secrets/dashboard/agents.json"))
AGENT_TLS_DIR = Path(os.environ.get("AGENT_TLS_DIR", "/run/secrets/dashboard"))
AGENT_SYNC_SECONDS = _env_int("AGENT_SYNC_SECONDS", 5)
# A host that hasn't synced this long is offline: it gets no work, and its runners stop counting.
AGENT_OFFLINE_SECONDS = _env_int("AGENT_OFFLINE_SECONDS", 30)
# A start an agent hasn't confirmed this long is given up: its registration is deleted,
# so the job is started on another host.
START_CONFIRM_SECONDS = _env_int("START_CONFIRM_SECONDS", 120)
# Agent: where the dispatcher is, and the key and dispatcher certificate it was given
DISPATCHER_URL = os.environ.get("DISPATCHER_URL", "").strip()
AGENT_KEY_FILE = Path(os.environ.get("AGENT_KEY_FILE", "/run/secrets/agent/agent.key"))
AGENT_CERT_FILE = Path(os.environ.get("AGENT_CERT_FILE", "/run/secrets/agent/dispatcher.crt"))

# container labels
L_APP = "gh-dispatcher"
L_OWNER = "gh-dispatcher.owner"
L_REPO = "gh-dispatcher.repo"
L_RUNNER_ID = "gh-dispatcher.runner-id"
L_CREATED = "gh-dispatcher.created"
L_CACHE_SLOT = "gh-dispatcher.cache-slot"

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


def free_cache_slot(containers, full: str) -> int:
    """Lowest slot of repo `full` that no container of ours holds. Exited ones count
    until reaped, so a slot is never handed out while a container may still use it."""
    used = set()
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
            "cache_slot": lb.get(L_CACHE_SLOT, "")}


RUNNER_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
REPO_RE = re.compile(r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9_.-]{1,100}")


def start_runner(dk: docker.DockerClient, sock_gid: int, owner: str, full: str, name: str,
                 runner_id, jit_config: str, limits: dict):
    """Start one JIT runner container on this Docker host. Everything that differs
    between hosts (cache slot, caching proxy and gateway, socket group) is looked up
    here, on the host that runs it. Raises if the container can't be started."""
    labels = {L_APP: NAME_PREFIX, L_OWNER: owner, L_REPO: full,
              L_RUNNER_ID: str(runner_id), L_CREATED: str(time.time())}
    volumes = {DOCKER_SOCK: {"bind": DOCKER_SOCK, "mode": "rw"}}
    if CACHE_VOLUMES:
        slot = free_cache_slot(our_containers(dk), full)
        labels[L_CACHE_SLOT] = str(slot)
        for vol, path in CACHE_MOUNTS.items():
            volumes[cache_volume(full, vol, slot)] = {"bind": path, "mode": "rw"}
    environment = {"JIT_CONFIG": jit_config}
    proxy = cache_proxy(dk) if CACHE_PROXY else None
    if proxy:
        environment["LDR_PROXY"] = proxy["url"]
        volumes[CACHE_PROXY_CERT_VOLUME] = {"bind": CACHE_PROXY_CERT_DIR, "mode": "ro"}
        if proxy["gateway"]:
            # The entrypoint waits for this route before the job starts.
            environment["LDR_GATEWAY"] = proxy["ip"]
    elif CACHE_PROXY:
        log.warning("caching proxy %s is not running: %s runs without it", CACHE_PROXY_CONTAINER, name)
    runner = dk.containers.run(
        RUNNER_IMAGE, detach=True, name=name,
        environment=environment,
        labels=labels,
        volumes=volumes,
        group_add=[str(sock_gid)],
        **limits,
    )
    if proxy and proxy["gateway"]:
        route_via_gateway(dk, runner, proxy)
    return runner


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


# key -> (default from the environment, normalizer that raises ValueError)
RUNTIME_SETTINGS = {
    "paused": (lambda: False, _norm_paused),
    "max_runners": (lambda: MAX_RUNNERS, _norm_max_runners),
    "runner_memory": (lambda: RUNNER_MEMORY, _norm_memory),
    "runner_cpus": (lambda: RUNNER_CPUS, _norm_cpus),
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


def max_runners() -> int:
    return setting("max_runners")


def paused() -> bool:
    """Paused: no new runners are started, so no new jobs are taken; running jobs finish.
    Kept in the settings file, so it survives a dispatcher restart (e.g. while deploying)."""
    return setting("paused")


def runner_limits() -> dict:
    """docker run kwargs for the memory and CPU limits in force (applied to new runners)."""
    kwargs = {}
    mem, cpus = setting("runner_memory"), setting("runner_cpus")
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
    out["max_runners"].update(min=0, max=MAX_RUNNERS_LIMIT)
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
    show = lambda k, v: "default" if v is None else (repr(v) if v != "" else "no limit")
    pause = clean.pop("paused", "unchanged")
    if pause != "unchanged":
        what = "paused new jobs" if pause else "resumed new jobs"
        log.warning("settings: %s %s", actor, what)
        add_event("info", "dashboard", f"{actor} {what}")
    if clean:
        what = ", ".join(f"{k}={show(k, v)}" for k, v in clean.items())
        log.warning("settings: %s set %s", actor, what)
        add_event("info", "dashboard", f"{actor} changed runner settings: {what}")
    if not clean:
        message = ("Paused: no new jobs are taken. Running jobs finish normally." if pause
                   else "Resumed: queued jobs will be picked up.")
    else:
        message = "Saved. New limits apply to runners started from now on."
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


def host_cache_api(agents: "Agents | None", host: str, method: str, path: str, *args, **kw) -> tuple[int, dict]:
    """The cache API of `host`: this machine's own (host "" or HOST_NAME), called as
    cache_api(method, path, *args, **kw), or another host's through its agent."""
    if not host or host == HOST_NAME:
        return cache_api(method, path, *args, **kw)
    if not HOST_ID_RE.fullmatch(host) or agents is None:
        return 400, {"message": f"Unknown host {host[:40]!r}."}
    return agents.cache_request(host, method, path, args[0] if args else kw.get("body"))


def change_cache(actor: str, action: str, body: dict, host: str = "",
                 agents: "Agents | None" = None) -> tuple[int, dict]:
    """Owners only: "settings" (size, extensions) or "cleanup" (delete old files), on
    this machine's cache or another host's."""
    on = f" on {host}" if host and host != HOST_NAME else ""
    if action == "settings":
        code, out = host_cache_api(agents, host, "PUT", "/v1/settings", body)
        what = f"changed cache settings{on}: " + ", ".join(
            f"{k}={'default' if v is None else repr(v)}" for k, v in body.items())
    else:
        code, out = host_cache_api(agents, host, "POST", "/v1/cleanup", body, timeout=600)
        what = (f"deleted {out.get('files')} cached files older than {body.get('older_than_days')} days{on} "
                f"({(out.get('bytes') or 0) / 1048576:.1f} MB)")
    if code == 200 and not out.get("dry_run"):
        log.warning("cache: %s %s", actor, what)
        add_event("info", "dashboard", f"{actor} {what}")
    return code, out


# --------------------------------------------------------------------------- #
# Other Docker hosts: one agent per host, managed by this dispatcher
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
AGENT_PROTOCOL = 2
AGENT_MAX_BODY = 2 * 1024 * 1024
# The cache page for another host: the dispatcher passes the call to that host's agent,
# which asks its own proxy and sends the answer back with its next sync.
CACHE_RELAY_SECONDS = 20          # how long the dashboard waits for another host's answer
CACHE_RELAY_CLEANUP_SECONDS = 630 # ... for a cleanup, which may take up to 600 s there
CACHE_RELAY_MAX_WAITING = 4       # calls waiting per host; more are refused with 429
CACHE_ANSWER_MAX = 1024 * 1024    # a bigger answer from an agent's proxy becomes a 502
# The only cache API calls an agent makes for the dispatcher.
CACHE_AGENT_CALLS = {("GET", "/v1/status"), ("GET", "/v1/entries"), ("GET", "/v1/settings"),
                     ("PUT", "/v1/settings"), ("POST", "/v1/cleanup")}
AGENT_HEARTBEAT_FILE = Path(os.environ.get("AGENT_HEARTBEAT_FILE", "/tmp/ldr-agent-ok"))


def key_hash(key: str) -> str:
    return hashlib.sha256((key or "").encode()).hexdigest()


def load_agents_config(path: Path | None = None) -> dict[str, dict]:
    """{host id: {"key_sha256", "max_runners", "drain"}} from AGENTS_FILE; invalid entries are skipped."""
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
        if not (isinstance(hid, str) and HOST_ID_RE.fullmatch(hid) and hid != HOST_NAME and isinstance(h, dict)):
            continue
        key = h.get("key_sha256")
        if not (isinstance(key, str) and re.fullmatch(r"[0-9a-f]{64}", key)):
            continue
        try:
            limit = _norm_max_runners(h.get("max_runners", 0))
        except ValueError:
            limit = 0
        out[hid] = {"key_sha256": key, "max_runners": limit, "drain": h.get("drain") is True}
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
            "cache_slot": s("cache_slot", 6)}


class RemoteHost:
    def __init__(self, hid: str):
        self.id = hid
        self.last_seen = 0.0
        self.containers: list[dict] = []          # as last reported
        self.cache_volumes: set[str] = set()
        self.info: dict = {}                       # image / proxy / gateway ready
        self.commands: list[dict] = []             # sent at the next sync
        self.pending: dict[str, dict] = {}         # runner name -> start not confirmed yet
        self.started: dict[str, tuple] = {}        # runner name -> (owner, repo, runner id)
        self.cache_waiting: dict[str, dict] = {}   # cache call id -> {"event", "answer"}


class Agents:
    """What the dispatcher knows about the other hosts. Used by the main loop, the
    watchdog thread and the agents' HTTPS threads, so every access takes the lock."""

    def __init__(self, path: Path | None = None):
        self.path = path
        self.lock = threading.RLock()
        self.hosts: dict[str, RemoteHost] = {}
        self.confirmed: dict[str, float] = {}      # repo -> when last verified private
        self.revoked: set[str] = set()             # repos found not private: runners are killed
        self.to_delete: deque = deque()            # (owner, repo, runner id) registrations to delete
        self._cfg: tuple = (None, {})

    def config(self) -> dict[str, dict]:
        """AGENTS_FILE, read again only when it changes (CLI or dashboard edits apply at once)."""
        path = self.path or AGENTS_FILE
        try:
            mtime = path.stat().st_mtime_ns
        except OSError:
            mtime = None
        with self.lock:
            if mtime != self._cfg[0]:
                self._cfg = (mtime, load_agents_config(path) if mtime is not None else {})
            return self._cfg[1]

    def _host(self, hid: str) -> RemoteHost:
        return self.hosts.setdefault(hid, RemoteHost(hid))

    def authenticate(self, hid: str, key: str) -> bool:
        h = self.config().get(hid)
        given = key_hash(key)
        return hmac.compare_digest(given, h["key_sha256"] if h else "0" * 64) and h is not None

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
            h.pending[cmd["name"]] = {"ids": ids, "deadline": now + START_CONFIRM_SECONDS}
            h.started[cmd["name"]] = ids

    def queue_kill(self, hid: str, name: str) -> None:
        with self.lock:
            h = self._host(hid)
            h.commands = [c for c in h.commands if c.get("name") != name]   # drop a start not sent yet
            h.commands.append({"op": "kill", "name": name})
            h.pending.pop(name, None)

    def cache_request(self, hid: str, method: str, path: str, body: dict | None = None,
                      timeout: float | None = None, now: float | None = None) -> tuple[int, dict]:
        """Call host `hid`'s cache API through its agent, and wait for the answer."""
        if hid not in self.config():
            return 400, {"message": f"Unknown host {hid!r}."}
        view = next((v for v in self.views(now) if v["id"] == hid), None)
        if not view or not view["online"]:
            return 503, {"message": f"{hid} is offline, so its cache can't be reached."}
        if timeout is None:
            timeout = CACHE_RELAY_CLEANUP_SECONDS if path.startswith("/v1/cleanup") else CACHE_RELAY_SECONDS
        cid = secrets.token_hex(8)
        waiter = {"event": threading.Event(), "answer": None}
        with self.lock:
            h = self._host(hid)
            if len(h.cache_waiting) >= CACHE_RELAY_MAX_WAITING:
                return 429, {"message": f"{hid} is still answering earlier cache requests. Try again shortly."}
            h.cache_waiting[cid] = waiter
            h.commands.append({"op": "cache", "id": cid, "method": method, "path": path, "body": body})
        try:
            if not waiter["event"].wait(timeout):
                return 504, {"message": f"{hid} is taking too long to answer. Try again in a minute."}
            return waiter["answer"]
        finally:
            with self.lock:
                h.cache_waiting.pop(cid, None)
                h.commands = [c for c in h.commands if c.get("id") != cid]   # not sent yet: drop it

    def sync(self, hid: str, report: dict, now: float | None = None) -> dict:
        """One agent sync: take its report, hand back its commands."""
        now = now or time.time()
        raw = report.get("containers")
        containers = [v for v in map(_clean_view, raw[:500] if isinstance(raw, list) else []) if v]
        vols = report.get("cache_volumes")
        with self.lock:
            h = self._host(hid)
            h.last_seen = now
            h.containers = containers
            h.cache_volumes = {v for v in (vols[:5000] if isinstance(vols, list) else []) if isinstance(v, str)}
            h.info = {k: report.get(k) is True for k in ("image", "proxy", "gateway")}
            for r in _as_list(report.get("results")):
                name = r.get("name") if isinstance(r, dict) else None
                p = h.pending.pop(name, None) if isinstance(name, str) else None
                if p and not r.get("ok"):
                    h.started.pop(name, None)
                    self.to_delete.append(p["ids"])
                    err = str(r.get("error") or "unknown error")[:200]
                    log.warning("host %s could not start runner %s: %s", hid, name, err)
                    add_event("warning", p["ids"][1], f"host {hid} could not start runner {name}: {err}")
            names = {c["name"] for c in containers}
            for name in names:
                h.pending.pop(name, None)            # confirmed: its container is there
            for r in _as_list(report.get("removed")):
                name = r.get("name") if isinstance(r, dict) else None
                ids = h.started.pop(name, None) if isinstance(name, str) else None
                if ids and name not in names:
                    self.to_delete.append(ids)
            for r in _as_list(report.get("cache_results")):
                cid = r.get("id") if isinstance(r, dict) else None
                waiter = h.cache_waiting.get(cid) if isinstance(cid, str) else None
                if waiter is None:
                    continue                            # unknown, or the dashboard stopped waiting
                status, out = r.get("status"), r.get("body")
                ok = isinstance(status, int) and not isinstance(status, bool) and 100 <= status <= 599
                waiter["answer"] = (status, out) if ok and isinstance(out, dict) else (
                    502, {"message": f"{hid} sent back an answer that can't be read."})
                waiter["event"].set()
            commands, h.commands = h.commands, []
            repos = ({c["repo"] for c in containers} | {p["ids"][1] for p in h.pending.values()})
            confirmed = {r: round(max(0.0, now - self.confirmed[r]), 1) for r in repos if r in self.confirmed}
            revoked = sorted(self.revoked & repos)
        return {"commands": commands, "confirmed": confirmed, "revoked": revoked,
                "sync_seconds": AGENT_SYNC_SECONDS, "fail_closed_seconds": WATCHDOG_FAIL_CLOSED_SECONDS}

    def expire(self, now: float | None = None) -> None:
        """Starts not confirmed in time are given up, so the job can start on another host."""
        now = now or time.time()
        with self.lock:
            for h in self.hosts.values():
                for name, p in list(h.pending.items()):
                    if now < p["deadline"]:
                        continue
                    self.queue_kill(h.id, name)     # in case it starts late
                    h.started.pop(name, None)
                    self.to_delete.append(p["ids"])
                    log.warning("host %s did not confirm runner %s in %ss: giving it up",
                                h.id, name, START_CONFIRM_SECONDS)
                    add_event("warning", p["ids"][1], f"host {h.id} did not start runner {name} in time; "
                                                      f"the job will be started on another host")

    def views(self, now: float | None = None) -> list[dict]:
        """Every configured host, for choosing where to start runners and for the dashboard."""
        now = now or time.time()
        cfg = self.config()
        out = []
        with self.lock:
            for hid, c in sorted(cfg.items()):
                h = self.hosts.get(hid) or RemoteHost(hid)
                running = sum(1 for x in h.containers if x["status"] in ("running", "created", "restarting"))
                out.append({"id": hid, "local": False, "online": now - h.last_seen < AGENT_OFFLINE_SECONDS,
                            "last_seen": h.last_seen, "max_runners": c["max_runners"], "drain": c["drain"],
                            "running": running, "pending": len(h.pending),
                            "busy_slots": running + len(h.pending),
                            "image": h.info.get("image", False), "proxy": h.info.get("proxy", False),
                            "gateway": h.info.get("gateway", False),
                            "containers": list(h.containers), "cache_volumes": set(h.cache_volumes)})
        return out

    def live_runner_ids(self, full: str, now: float | None = None) -> set[str]:
        """Runner ids of repo `full` with a container on an online host, or a start under way."""
        ids = set()
        for v in self.views(now):
            if v["online"]:
                ids |= {x["runner_id"] for x in v["containers"] if x["repo"] == full}
        with self.lock:
            for h in self.hosts.values():
                ids |= {p["ids"][2] for p in h.pending.values() if p["ids"][1] == full}
        return ids

    def running(self, now: float | None = None) -> list[tuple[str, dict]]:
        """(host id, container) of every running runner on an online host."""
        return [(v["id"], x) for v in self.views(now) if v["online"]
                for x in v["containers"] if x["status"] == "running"]

    def force_kill(self, name: str, pending_deletes: deque, user: str = "") -> tuple[int, str]:
        """Dashboard kill of a runner on another host."""
        for hid, x in self.running():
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
            for hid, x in self.running():
                self.queue_kill(hid, x["name"])
                self.revoked.add(x["repo"])
                n += 1
        return n


def update_host(actor: str, body: dict) -> tuple[int, dict]:
    """Dashboard, owners only: {"host", "max_runners"} or {"host", "drain"}. This machine's
    limit is the max_runners setting; a drained host finishes its jobs and gets no new ones."""
    hid = str(body.get("host") or "").strip().lower()
    changes = {k: body[k] for k in ("max_runners", "drain") if k in body}
    if not changes or set(body) - {"host", "max_runners", "drain"}:
        return 400, {"message": "Nothing to change."}
    if hid == HOST_NAME:
        if "drain" in changes:
            return 400, {"message": "To stop new jobs on this machine, set its max runners to 0."}
        return update_settings(actor, {"max_runners": changes["max_runners"]})
    if "drain" in changes and not isinstance(changes["drain"], bool):
        return 400, {"message": "Drain must be true or false."}
    try:
        if "max_runners" in changes:
            changes["max_runners"] = _norm_max_runners(changes["max_runners"])
    except ValueError as e:
        return 400, {"message": str(e)}
    with AGENTS_LOCK:
        hosts = load_agents_config()
        if hid not in hosts:
            return 404, {"message": "No such host."}
        hosts[hid].update(changes)
        try:
            save_agents_config(hosts)
        except OSError as e:
            log.error("agents: can't write %s: %s", AGENTS_FILE, e)
            return 500, {"message": "Can't save: the agents file isn't writable by the dispatcher."}
    what = ", ".join(f"{k}={v!r}" for k, v in changes.items())
    log.warning("hosts: %s set %s on %s", actor, what, hid)
    add_event("info", "dashboard", f"{actor} changed host {hid}: {what}")
    if changes.get("drain"):
        msg = f"{hid} is draining: its running jobs finish, and it gets no new ones."
    else:
        msg = f"Saved. {hid} takes new jobs within its limit."
    return 200, {"message": msg}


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


# ---- the agent: runs on each other Docker host ---- #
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
        self.results: list[dict] = []       # start results not reported yet
        self.removed: list[dict] = []       # containers removed here, not reported yet
        self.confirmed_at: dict[str, float] = {}   # repo -> when (this clock) last confirmed private
        self.revoked: set[str] = set()
        self.sync_seconds = AGENT_SYNC_SECONDS
        self.fail_closed = WATCHDOG_FAIL_CLOSED_SECONDS
        self.last_ok = now or time.time()
        self.last_warning = 0.0
        # Cache API calls for the dispatcher, answered one at a time in a worker thread
        # so a long cleanup never holds up syncs.
        self.cache_calls: deque = deque(maxlen=20)
        self.cache_results: list[dict] = []
        self.cache_lock = threading.Lock()
        self.cache_ready = threading.Condition(self.cache_lock)
        self.cache_worker: threading.Thread | None = None
        self.wake = threading.Event()               # set when there is an answer to send
        self.cache_call = cache_api                 # replaced in tests

    def queue_cache(self, cmd: dict) -> None:
        with self.cache_lock:
            self.cache_calls.append(cmd)
            self.cache_ready.notify()
            if self.cache_worker is None:
                self.cache_worker = threading.Thread(target=self._cache_loop, name="cache-calls", daemon=True)
                self.cache_worker.start()

    def _cache_loop(self) -> None:
        while True:
            with self.cache_lock:
                while not self.cache_calls:
                    self.cache_ready.wait()
                cmd = self.cache_calls.popleft()
            result = agent_cache_call(cmd, self.cache_call)
            with self.cache_lock:
                self.cache_results.append(result)
            self.wake.set()

    def take_cache_results(self) -> list[dict]:
        with self.cache_lock:
            out, self.cache_results = self.cache_results, []
            return out

    def return_cache_results(self, results: list[dict]) -> None:
        """Not delivered (the sync failed): send them with the next one."""
        with self.cache_lock:
            self.cache_results[:0] = results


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
    if len(json.dumps(out)) > CACHE_ANSWER_MAX:
        status, out = 502, {"message": "The answer was too big to send. Show fewer files per page."}
    return {"id": cid, "status": status, "body": out}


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
    if isinstance(cmd, dict) and cmd.get("op") == "cache":
        state.queue_cache(cmd)
        return
    name = cmd.get("name") if isinstance(cmd, dict) else None
    if not isinstance(name, str) or not RUNNER_NAME_RE.fullmatch(name):
        return
    if cmd.get("op") == "kill":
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
    limits, lim = {}, cmd.get("limits") if isinstance(cmd.get("limits"), dict) else {}
    if isinstance(lim.get("mem_limit"), str) and (parse_memory(lim["mem_limit"]) or 0) >= MIN_RUNNER_MEMORY:
        limits["mem_limit"] = lim["mem_limit"]
    if isinstance(lim.get("nano_cpus"), int) and not isinstance(lim["nano_cpus"], bool) and lim["nano_cpus"] > 0:
        limits["nano_cpus"] = lim["nano_cpus"]
    if problem:
        log.error("refusing to start runner %s: %s", name, problem)
        state.results.append({"name": name, "ok": False, "error": problem})
        return
    try:
        start_runner(dk, sock_gid, owner, repo, name, rid, jit, limits)
    except Exception as e:
        log.error("could not start runner %s for %s: %s", name, repo, e)
        state.results.append({"name": name, "ok": False, "error": str(e)[:300]})
        return
    state.confirmed_at[repo] = max(state.confirmed_at.get(repo, 0.0), time.time())
    state.results.append({"name": name, "ok": True})
    log.info("started runner %s for %s", name, repo)


def agent_step(dk, sock_gid: int, sync, state: AgentState) -> bool:
    """One round on an agent: clean up, sync, run commands, enforce private-only.
    True if commands were run (then sync again soon, to report them)."""
    now = time.time()
    containers = []
    for c in our_containers(dk):
        if c.status in ("exited", "dead") or (c.status == "created" and now - _label_float(
                c.labels.get(L_CREATED)) >= 60):
            log.info("removing finished runner %s (%s)", c.name, c.labels.get(L_REPO, ""))
            kill_container(c)
            state.removed.append({"name": c.name})
        else:
            containers.append(c)
    try:
        dk.images.get(RUNNER_IMAGE)
        image = True
    except Exception:
        image = False
    proxy = cache_proxy(dk) if CACHE_PROXY else None
    report = {"version": AGENT_PROTOCOL, "containers": [container_view(c) for c in containers],
              "cache_volumes": sorted(cache_volume_names(dk))[:5000], "image": image,
              "proxy": proxy is not None, "gateway": bool(proxy and proxy["gateway"]),
              "results": state.results, "removed": state.removed}
    cache_results = state.take_cache_results()
    if cache_results:
        report["cache_results"] = cache_results
    ran = False
    try:
        resp = sync(report)
    except Exception as e:
        if now - state.last_warning > 60:
            log.warning("can't reach the dispatcher: %s", e)
            state.last_warning = now
        resp = None
        state.return_cache_results(cache_results)
    if resp is not None:
        now = time.time()
        state.last_ok = now
        state.results, state.removed = [], []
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
            run_agent_command(dk, sock_gid, cmd, state)
        try:
            AGENT_HEARTBEAT_FILE.write_text(str(now), encoding="ascii")
        except OSError:
            pass
    # Private-only on this host, also when the dispatcher can't be reached.
    for c in our_containers(dk, all_=False):
        reason = agent_verdict(container_view(c), state, time.time())
        if reason:
            log.critical("WATCHDOG: killing runner %s (%s): %s", c.name, c.labels.get(L_REPO, ""), reason)
            kill_container(c)
            state.removed.append({"name": c.name})
    return ran


def run_agent() -> int:
    """`dispatcher.py agent`: run runners on this Docker host for the dispatcher at DISPATCHER_URL."""
    problems = []
    if not HOST_ID_RE.fullmatch(HOST_NAME) or HOST_NAME == "local":
        problems.append("set HOST_NAME to this host's id, as added on the dispatcher with add-host")
    u = urlsplit(DISPATCHER_URL)
    if u.scheme != "https" or not u.hostname:
        problems.append("set DISPATCHER_URL to https://<dispatcher machine>:<AGENT_PORT>")
    try:
        key = AGENT_KEY_FILE.read_text(encoding="utf-8-sig").strip()
    except OSError as e:
        key = ""
        problems.append(f"can't read the agent key {AGENT_KEY_FILE}: {e}")
    try:
        pin = cert_fingerprint(AGENT_CERT_FILE.read_text(encoding="ascii"))
    except (OSError, ValueError) as e:
        pin = ""
        problems.append(f"can't read the dispatcher certificate {AGENT_CERT_FILE}: {e}")
    if key == "" and not problems:
        problems.append(f"the agent key {AGENT_KEY_FILE} is empty")
    for p in problems:
        log.critical("agent: %s", p)
    if problems:
        return 2
    dk = docker.from_env()
    sock_gid = os.stat(DOCKER_SOCK).st_gid
    try:
        dk.images.get(RUNNER_IMAGE)
    except docker.errors.ImageNotFound:
        log.critical("runner image %s not found; run: docker compose -f docker-compose.agent.yml "
                     "--profile build-only build", RUNNER_IMAGE)
        return 1
    stop = threading.Event()
    state = AgentState()
    def _stop(*_):
        stop.set()
        state.wake.set()
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    log.info("agent %s: syncing with %s (certificate sha256 %s); fail-closed after %ss",
             HOST_NAME, DISPATCHER_URL, pin, WATCHDOG_FAIL_CLOSED_SECONDS)
    sync = lambda report: agent_sync(DISPATCHER_URL, HOST_NAME, key, pin, report)
    while not stop.is_set():
        state.wake.clear()    # an answer that gets ready during this round wakes the next one
        try:
            ran = agent_step(dk, sock_gid, sync, state)
        except Exception as e:
            log.exception("agent round failed: %s", e)
            ran = False
        # Sync again at once when a cache answer is ready, so the dashboard isn't kept waiting.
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


def watchdog(tokens: dict[str, str], stop: threading.Event, agents: "Agents | None" = None) -> None:
    """Every WATCHDOG_SECONDS: check each repo with a live runner, on any host. Runners
    of a repo that isn't private are killed; on other hosts through their agent."""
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
        by_repo = defaultdict(list)   # repo -> [(None, local container) | (host id, reported view)]
        for c in conts:
            by_repo[c.labels.get(L_REPO, "")].append((None, c))
        for hid, v in (agents.running() if agents else []):
            by_repo[v["repo"]].append((hid, v))
        for full, cs in by_repo.items():
            hid0, first = cs[0]
            owner = first["owner"] if hid0 else first.labels.get(L_OWNER, "")
            gh = ghs.get(owner)
            reason = watchdog_verdict(gh, full, first_fail, time.time())
            if reason:
                if agents:
                    agents.revoke(full)
                log.critical("WATCHDOG: killing %d runner(s) for %s: %s", len(cs), full, reason)
                add_event("critical", full, f"watchdog killed {len(cs)} runner(s): {reason}")
                for hid, c in cs:
                    if hid:
                        agents.queue_kill(hid, c["name"])
                        rid = c["runner_id"]
                    else:
                        kill_container(c)
                        rid = c.labels.get(L_RUNNER_ID)
                    if gh and rid:
                        gh.delete_runner(full, rid)
                first_fail.pop(full, None)
            elif agents and full not in first_fail:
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
        self.agents = Agents()                 # the other Docker hosts
        self.snapshot: dict = {"generated_at": 0, "repos": [], "containers": [], "recent": [],
                               "events": [], "served": {}, "rate": {}, "max_runners": max_runners(),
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
            elif gh and rid and now - float(c.labels.get(L_CREATED, now)) > (
                    PAUSED_IDLE_SECONDS if hold else IDLE_TIMEOUT_SECONDS):
                if self.runner_idle(gh, full, rid, c.name, hold):
                    kill_container(c)
                    gh.delete_runner(full, rid)
        # Runners on other hosts: the agent removes finished ones itself; idle ones are
        # found here (only the dispatcher has the GitHub tokens) and killed through it.
        for hid, x in self.agents.running(now):
            gh = self.ghs.get(x["owner"])
            if gh and x["runner_id"] and now - x["created"] > (
                    PAUSED_IDLE_SECONDS if hold else IDLE_TIMEOUT_SECONDS):
                if self.runner_idle(gh, x["repo"], x["runner_id"], x["name"], hold):
                    self.agents.queue_kill(hid, x["name"])
                    gh.delete_runner(x["repo"], x["runner_id"])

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
        """Start runners for this repo's queued jobs, on any host with a free slot.
        `active`: runners on this machine; returns how many were started on it."""
        jobs = self.scan_repo(gh, full)
        self.repo_state[full] = {"owner": gh.owner, "jobs": jobs, "updated": time.time()}
        queued = sorted((j for j in jobs if j["local"] and j["status"] == "queued"),
                        key=lambda j: j["created_at"] or "")
        if not queued:
            return 0
        runners = gh.get(f"/repos/{full}/actions/runners", {"per_page": 100}).get("runners", [])
        ours = [r for r in runners if r["name"].startswith(f"{NAME_PREFIX}-")]
        # Runners on any host count; those on a host that went offline don't, so their
        # registrations are deleted and the jobs start elsewhere.
        live_ids = {c.labels.get(L_RUNNER_ID) for c in our_containers(self.dk)
                    if c.labels.get(L_REPO) == full}
        live_ids |= self.agents.live_runner_ids(full)
        for r in ours:  # registrations whose container is gone
            if str(r["id"]) not in live_ids and not r.get("busy"):
                log.info("deleting orphan runner registration %s on %s", r["name"], full)
                gh.delete_runner(full, r["id"])
        idle = sum(1 for r in ours if str(r["id"]) in live_ids and not r.get("busy"))
        if paused():
            for j in queued:
                j["phase"] = "paused"
            return 0
        spawned = local = 0
        for _ in range(max(0, len(queued) - idle)):
            host = self.pick_host(full, active + local)
            if host is None:
                break
            if not self.spawn(gh, full, host):
                break
            spawned += 1
            local += host == HOST_NAME
        for i, j in enumerate(queued):
            j["phase"] = "runner starting" if i < idle + spawned else "waiting for free slot"
        if len(queued) - idle > spawned:
            log.info("%s: %d job(s) waiting for a free runner slot", full, len(queued) - idle - spawned)
        return local

    def pick_host(self, full: str, local_active: int) -> str | None:
        """Host for one more runner of repo `full`, or None if every host is full.
        `local_active`: runners on this machine. Hosts that already hold the repo's
        download cache come first, then the one with the most free slots."""
        cands = []
        free = max_runners() - local_active
        if free > 0:
            cands.append((HOST_NAME, free, None))
        for v in self.agents.views():
            if v["online"] and not v["drain"] and v["image"] and v["max_runners"] > v["busy_slots"]:
                cands.append((v["id"], v["max_runners"] - v["busy_slots"], v["cache_volumes"]))
        if len(cands) <= 1:
            return cands[0][0] if cands else None
        local_vols = cache_volume_names(self.dk) if CACHE_VOLUMES else set()
        return max(cands, key=lambda c: (CACHE_VOLUMES and has_cache(local_vols if c[2] is None else c[2], full),
                                         c[1], c[0] == HOST_NAME))[0]

    def spawn(self, gh: GitHub, full: str, host: str | None = None) -> bool:
        """Register a JIT runner for repo `full` and start it on `host` (default: this
        machine). On another host, the agent there starts it at its next sync."""
        host = host or HOST_NAME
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
            "labels": RUNNER_LABELS, "work_folder": "_work",
        })
        rid = resp["runner"]["id"]
        self.agents.confirm(full)  # verified private just now
        if host != HOST_NAME:
            self.agents.queue_start(host, {"op": "start", "name": name, "owner": gh.owner, "repo": full,
                                           "runner_id": str(rid), "jit": resp["encoded_jit_config"],
                                           "limits": runner_limits()})
            log.info("asked host %s to start runner %s for %s", host, name, full)
            return True
        try:
            start_runner(self.dk, self.sock_gid, gh.owner, full, name, rid,
                         resp["encoded_jit_config"], runner_limits())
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
                                   "created": float(c.labels.get(L_CREATED, 0) or 0), "host": HOST_NAME})
        except Exception as e:
            log.warning("dashboard: docker list failed: %s", e)
        local_running = sum(1 for c in containers if c["status"] == "running")
        proxy = cache_proxy(self.dk) if CACHE_PROXY else None
        hosts = [{"id": HOST_NAME, "local": True, "online": True, "last_seen": time.time(),
                  "max_runners": max_runners(), "drain": False, "running": local_running, "pending": 0,
                  "image": True, "proxy": proxy is not None, "gateway": bool(proxy and proxy["gateway"])}]
        for v in self.agents.views():
            hosts.append({k: v[k] for k in ("id", "local", "online", "last_seen", "max_runners", "drain",
                                            "running", "pending", "image", "proxy", "gateway")})
            for x in v["containers"]:
                containers.append({"name": x["name"], "repo": x["repo"], "status": x["status"],
                                   "created": x["created"], "host": v["id"], "online": v["online"]})
        repos = [{"repo": full, "owner": st["owner"], "updated": st["updated"], "jobs": st["jobs"]}
                 for full, st in sorted(self.repo_state.items()) if st["jobs"]]
        self.snapshot = {
            "generated_at": time.time(),
            "cycle_seconds": round(cycle_seconds, 2),
            "poll_seconds": POLL_SECONDS,
            "max_runners": max_runners(),
            "capacity": sum(h["max_runners"] for h in hosts if h["online"] and not h["drain"]),
            "host_name": HOST_NAME,
            "hosts": hosts,
            "paused": paused(),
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


def force_kill_runner(dk, name: str, pending_deletes: deque, user: str = "") -> tuple[int, str]:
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
    by = f" by {user}" if user else ""
    log.warning("dashboard: runner %s (%s) force-killed%s", name, full, by)
    add_event("warning", full, f"runner {name} force-killed{by} from the dashboard; "
                               f"GitHub will mark its job as failed")
    return 200, f"runner {name} killed"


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
    """First start: with no users at all, create the default owner (DASHBOARD_DEFAULT_OWNER /
    DASHBOARD_DEFAULT_PASSWORD), who must choose a new password at first sign-in."""
    with USERS_LOCK:
        if load_users():
            return False
        name, password = DASHBOARD_DEFAULT_OWNER, DASHBOARD_DEFAULT_PASSWORD
        if not USERNAME_RE.fullmatch(name) or not password:
            log.error("dashboard: DASHBOARD_DEFAULT_OWNER / DASHBOARD_DEFAULT_PASSWORD invalid; "
                      "no default owner created")
            return False
        try:
            write_users(DASHBOARD_USERS_FILE, {name: new_user(hash_password(password), "owner", must_change=True)})
        except OSError as e:
            log.error("dashboard: can't create the default owner in %s: %s", DASHBOARD_USERS_FILE, e)
            return False
    log.warning("dashboard: created the default owner %r with the default password. Sign in at "
                "http://localhost:%d now and choose a new password.", name, DASHBOARD_PORT)
    add_event("warning", "dashboard", f"default owner {name} created; its password must be changed at first sign-in")
    return True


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


def serve_dashboard(d: "Dispatcher", wd: threading.Thread) -> None:
    allowed_hosts = {f"localhost:{DASHBOARD_PORT}", f"127.0.0.1:{DASHBOARD_PORT}",
                     "localhost", "127.0.0.1"}
    allowed_hosts |= {h.strip() for h in os.environ.get("DASHBOARD_ALLOWED_HOSTS", "").split(",") if h.strip()}
    allowed_origins = {f"{scheme}://{h}" for h in allowed_hosts for scheme in ("http", "https")}
    jwt_key = load_or_create_jwt_key()
    ttl = DASHBOARD_TOKEN_HOURS * 3600
    guard = LoginGuard()
    docker_client = {}
    seed_default_owner()
    startup_users = load_users()
    if not startup_users:
        log.warning("dashboard: no users in %s, so nobody can sign in. Add the first one "
                    "(the owner) with: python /app/dispatcher.py add-user <name> (see README)",
                    DASHBOARD_USERS_FILE)
    elif not owners(startup_users):
        log.warning("dashboard: no user is an owner, so nobody can manage users in the dashboard. "
                    "Fix with: python /app/dispatcher.py set-role <name> owner")

    def dk():
        if "c" not in docker_client:  # own client: don't share the main loop's
            docker_client["c"] = docker.from_env()
        return docker_client["c"]

    def cookie(value: str, max_age: int) -> str:
        c = f"{TOKEN_COOKIE}={value}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}"
        return c + "; Secure" if DASHBOARD_COOKIE_SECURE else c

    # JSON POST endpoints -> allowed while the user still has to replace a temporary password?
    JSON_POSTS = {"/api/kill": False, "/api/password": True, "/api/totp/start": False,
                  "/api/totp/enable": False, "/api/totp/disable": False, "/api/users": False,
                  "/api/settings": False, "/api/hosts": False, "/api/cache/settings": False,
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

        def do_POST(self):
            if (self.headers.get("Host") or "").lower() not in allowed_hosts:
                return self._json(403, {"message": "forbidden host"})
            origin = (self.headers.get("Origin") or "").lower()
            if origin and origin not in allowed_origins:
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
            raw = self._body(4096)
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
                return self._json(code, out)
            if path == "/api/hosts":
                if u["role"] != "owner":
                    return self._json(403, {"message": "Only owners can change hosts."})
                code, out = update_host(user, body)
                return self._json(code, out)
            if path in ("/api/cache/settings", "/api/cache/cleanup"):
                if u["role"] != "owner":
                    return self._json(403, {"message": "Only owners can change the cache."})
                host = (parse_qs(self.path.partition("?")[2]).get("host") or [""])[0].strip().lower()
                code, out = change_cache(user, path.rsplit("/", 1)[1], body, host, d.agents)
                return self._json(code, out)
            try:
                code, msg = force_kill_runner(dk(), arg("container"), d.pending_deletes, user)
                if code == 404:   # not on this machine: maybe on another host
                    code, msg = d.agents.force_kill(arg("container"), d.pending_deletes, user)
            except Exception as e:
                log.exception("dashboard kill failed")
                code, msg = 500, f"kill failed: {e}"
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
            if (self.headers.get("Host") or "").lower() not in allowed_hosts:
                return self._send(403, b"forbidden host", "text/plain")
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
                return self._json(200, runner_settings())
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
    log.info("dashboard listening on port %d (published on 127.0.0.1 only)", DASHBOARD_PORT)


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
        del users[user]
        write_users(path, users)
        print(f"Removed {user}; their browsers are signed out.")
    elif cmd == "set-role":
        role = args[1] if len(args) > 1 else ""
        if role not in ROLES:
            print("Role must be owner or user.", file=sys.stderr)
            return 2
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


def hosts_cli(cmd: str, args: list[str]) -> int:
    """Manage the other Docker hosts in AGENTS_FILE (changes apply without a restart):
      add-host <id> [max-runners]  add a host, or give an existing one a new key; prints
                                   the key once (default limit: 2 runners)
      remove-host <id>             forget a host: it gets no more work, its agent is refused
      list-hosts                   show hosts, limits and the certificate fingerprint"""
    hosts = load_agents_config()
    if cmd == "list-hosts":
        for hid, h in hosts.items():
            print(f"{hid}	max {h['max_runners']} runners" + ("	draining" if h["drain"] else ""))
        if not hosts:
            print(f"no other hosts in {AGENTS_FILE}")
        crt = AGENT_TLS_DIR / "agent-tls.crt"
        if crt.exists():
            print(f"dispatcher certificate sha256: {cert_fingerprint(crt.read_text(encoding='ascii'))}")
        return 0
    hid = (args[0] if args else input("Host id: ")).strip().lower()
    if not HOST_ID_RE.fullmatch(hid) or hid in (HOST_NAME, "local"):
        print(f"Host id: lowercase letters, digits and -, max 32, not {HOST_NAME!r} (this machine).",
              file=sys.stderr)
        return 2
    if cmd == "remove-host":
        if hid not in hosts:
            print(f"No host {hid} in {AGENTS_FILE}.", file=sys.stderr)
            return 1
        del hosts[hid]
        save_agents_config(hosts)
        print(f"Removed {hid}. Its agent is refused from now on; its runners stop within "
              f"{WATCHDOG_FAIL_CLOSED_SECONDS}s.")
        return 0
    try:
        limit = _norm_max_runners(int(args[1])) if len(args) > 1 else hosts.get(hid, {}).get("max_runners", 2)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    existed = hid in hosts
    key = secrets.token_urlsafe(32)
    hosts[hid] = {"key_sha256": key_hash(key), "max_runners": limit, "drain": hosts.get(hid, {}).get("drain", False)}
    save_agents_config(hosts)
    crt, _ = ensure_agent_tls()
    print(f"{'New key for' if existed else 'Added'} host {hid} (max {limit} runners). On {hid}:")
    print(f"  1. Save this key as secrets/agent/agent.key (shown only now):\n       {key}")
    print(f"  2. Copy this machine's secrets/dashboard/{crt.name} to secrets/agent/dispatcher.crt")
    print(f"     (sha256 {cert_fingerprint(crt.read_text(encoding='ascii'))})")
    print(f"  3. In its .env: HOST_NAME={hid} and DISPATCHER_URL=https://<this machine>:{AGENT_PORT or 8443}")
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
    if len(sys.argv) > 1 and sys.argv[1] == "agent":
        private_rule_self_test()
        sys.exit(run_agent())
    private_rule_self_test()
    log.info("host=%s labels=%s required=%s max_runners=%d memory=%s cpus=%s image=%s",
             HOST_NAME, RUNNER_LABELS, REQUIRED_LABEL, max_runners(), setting("runner_memory") or "no limit",
             setting("runner_cpus") or "no limit", RUNNER_IMAGE)
    tokens = load_tokens()
    d = Dispatcher(tokens)

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())

    wd = threading.Thread(target=watchdog, args=(tokens, stop, d.agents), name="watchdog", daemon=True)
    wd.start()
    serve_dashboard(d, wd)
    if AGENT_PORT:
        serve_agents(d)

    while not stop.is_set():
        if not wd.is_alive():
            log.critical("watchdog died; killing all runners and exiting (fail closed)")
            for c in our_containers(d.dk, all_=False):
                kill_container(c)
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
