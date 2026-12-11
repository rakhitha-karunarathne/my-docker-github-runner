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
import sys
import threading
import time
import json
from datetime import datetime
from collections import defaultdict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote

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


def change_cache(actor: str, action: str, body: dict) -> tuple[int, dict]:
    """Owners only: "settings" (size, extensions) or "cleanup" (delete old files)."""
    if action == "settings":
        code, out = cache_api("PUT", "/v1/settings", body)
        what = "changed cache settings: " + ", ".join(
            f"{k}={'default' if v is None else repr(v)}" for k, v in body.items())
    else:
        code, out = cache_api("POST", "/v1/cleanup", body, timeout=600)
        what = (f"deleted {out.get('files')} cached files older than {body.get('older_than_days')} days "
                f"({out.get('bytes', 0) / 1048576:.1f} MB)")
    if code == 200 and not out.get("dry_run"):
        log.warning("cache: %s %s", actor, what)
        add_event("info", "dashboard", f"{actor} {what}")
    return code, out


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
    def reap(self) -> None:
        hold = paused()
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
                try:
                    r = gh._req("GET", f"/repos/{full}/actions/runners/{rid}")
                    if r.status_code == 404 or (r.ok and not r.json().get("busy")):
                        log.info("runner %s idle%s, removing", c.name,
                                 " while paused" if hold else f" for >{IDLE_TIMEOUT_SECONDS}s")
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
        if paused():
            for j in queued:
                j["phase"] = "paused"
            return 0
        limit = max_runners()
        need = min(len(queued) - idle, limit - active)
        spawned = 0
        for _ in range(max(0, need)):
            if not self.spawn(gh, full):
                break
            spawned += 1
        for i, j in enumerate(queued):
            j["phase"] = "runner starting" if i < idle + spawned else "waiting for free slot"
        if len(queued) - idle > spawned:
            log.info("%s: %d job(s) waiting (max %d concurrent runners)",
                     full, len(queued) - idle - spawned, limit)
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
        kwargs = runner_limits()
        labels = {L_APP: NAME_PREFIX, L_OWNER: gh.owner, L_REPO: full,
                  L_RUNNER_ID: str(rid), L_CREATED: str(time.time())}
        volumes = {DOCKER_SOCK: {"bind": DOCKER_SOCK, "mode": "rw"}}
        if CACHE_VOLUMES:
            slot = free_cache_slot(our_containers(self.dk), full)
            labels[L_CACHE_SLOT] = str(slot)
            for vol, path in CACHE_MOUNTS.items():
                volumes[cache_volume(full, vol, slot)] = {"bind": path, "mode": "rw"}
        environment = {"JIT_CONFIG": resp["encoded_jit_config"]}
        proxy = cache_proxy(self.dk) if CACHE_PROXY else None
        if proxy:
            environment["LDR_PROXY"] = proxy["url"]
            volumes[CACHE_PROXY_CERT_VOLUME] = {"bind": CACHE_PROXY_CERT_DIR, "mode": "ro"}
            if proxy["gateway"]:
                # The entrypoint waits for this route before the job starts.
                environment["LDR_GATEWAY"] = proxy["ip"]
        elif CACHE_PROXY:
            log.warning("caching proxy %s is not running: %s runs without it",
                        CACHE_PROXY_CONTAINER, name)
        try:
            runner = self.dk.containers.run(
                RUNNER_IMAGE, detach=True, name=name,
                environment=environment,
                labels=labels,
                volumes=volumes,
                group_add=[str(self.sock_gid)],
                **kwargs,
            )
        except Exception:
            gh.delete_runner(full, rid)
            raise
        if proxy and proxy["gateway"]:
            route_via_gateway(self.dk, runner, proxy)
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
            "max_runners": max_runners(),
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
                  "/api/settings": False, "/api/cache/settings": False, "/api/cache/cleanup": False}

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
            if path in ("/api/cache/settings", "/api/cache/cleanup"):
                if u["role"] != "owner":
                    return self._json(403, {"message": "Only owners can change the cache."})
                code, out = change_cache(user, path.rsplit("/", 1)[1], body)
                return self._json(code, out)
            try:
                code, msg = force_kill_runner(dk(), arg("container"), d.pending_deletes, user)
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
                target = "/v1/" + path.rsplit("/", 1)[1] + (f"?{query}" if query else "")
                return self._json(*cache_api("GET", target))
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


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)-8s %(message)s")
    if len(sys.argv) > 1 and sys.argv[1] in USER_COMMANDS:
        sys.exit(users_cli(sys.argv[1], sys.argv[2:]))
    private_rule_self_test()
    log.info("labels=%s required=%s max_runners=%d memory=%s cpus=%s image=%s",
             RUNNER_LABELS, REQUIRED_LABEL, max_runners(), setting("runner_memory") or "no limit",
             setting("runner_cpus") or "no limit", RUNNER_IMAGE)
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
