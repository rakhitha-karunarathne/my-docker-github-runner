"""Cache manager: statistics, clean-up, settings and the API of the caching proxy.

Runs beside Squid in the proxy container, as Squid's user. Squid stores and serves
the files; this program
  - reads Squid's request log to count how often each cached file is used,
  - removes expired files every hour,
  - writes the part of Squid's config that can change while it runs (managed.conf),
  - answers a small JSON API on a Unix socket. There is no network port: the runners
    share the proxy's network, and only the dispatcher may reach the API.

Standard library only. Commands: write-config (before Squid starts) and serve.
"""
import http.client
import json
import os
import re
import shutil
import signal
import socketserver
import sqlite3
import struct
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

STATE = Path(os.environ.get("LDR_STATE_DIR", "/var/lib/ldr-proxy/state"))
CACHE_DIR = Path(os.environ.get("LDR_CACHE_DIR", "/var/spool/squid/cache"))
SOCKET = os.environ.get("LDR_API_SOCKET", "/run/ldr-cache/api.sock")
SQUID_PORT = 3128
L1, L2 = 16, 256  # folder levels of cache_dir

DEFAULT_MAX_MB = 131072  # 128 GB
MIN_MAX_MB = 100
CLEANUP_SECONDS = int(os.environ.get("PROXY_CLEANUP_SECONDS") or 3600)
INDEX_SECONDS = 15            # reuse the list of cached files for this long
LOG_ROTATE_BYTES = 20_000_000
MAX_EXTENSIONS = 200
FILE_NAME = re.compile(r"[0-9A-F]{8}")  # not swap.state, Squid's own index
EXTENSION_RE = re.compile(r"[a-z0-9][a-z0-9._+-]{0,31}")


def log(message: str) -> None:
    print(f"cache manager: {message}", file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- #
# Settings: defaults from the environment, overrides saved by the API
# --------------------------------------------------------------------------- #
def norm_extensions(v) -> str:
    """One comma-separated list. Dots in front and capitals don't matter."""
    if not isinstance(v, str):
        raise ValueError("Extensions must be a comma-separated list such as zip,tar.gz.")
    out = []
    for part in v.split(","):
        ext = part.strip().lower().removeprefix("*").lstrip(".")
        if not ext:
            continue
        if not EXTENSION_RE.fullmatch(ext):
            raise ValueError(f"{part.strip()[:40]!r} isn't a file extension. Use letters, digits and . _ + - only.")
        if ext not in out:
            out.append(ext)
    if len(out) > MAX_EXTENSIONS:
        raise ValueError(f"At most {MAX_EXTENSIONS} extensions.")
    return ",".join(out)


def norm_max_mb(v) -> int:
    if isinstance(v, str) and v.strip().isdecimal():
        v = int(v)
    if isinstance(v, bool) or not isinstance(v, int) or not MIN_MAX_MB <= v <= 100_000_000:
        raise ValueError(f"The maximum size must be a whole number of MB, at least {MIN_MAX_MB}.")
    return v


SETTINGS = {  # key -> (environment variable, built-in default, normalizer that raises ValueError)
    "max_mb": ("PROXY_CACHE_MB", DEFAULT_MAX_MB, norm_max_mb),
    "extensions": ("PROXY_CACHE_EXTENSIONS", "", norm_extensions),
}


def default_setting(key: str):
    env, builtin, norm = SETTINGS[key]
    raw = os.environ.get(env, "")
    if not raw.strip():
        return builtin
    try:
        return norm(raw)
    except ValueError as e:
        log(f"ignoring {env}: {e}")
        return builtin


def load_overrides() -> dict:
    try:
        data = json.loads((STATE / "settings.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        log(f"ignoring unreadable settings: {e}")
        return {}
    out = {}
    for key, value in (data.items() if isinstance(data, dict) else ()):
        try:
            out[key] = SETTINGS[key][2](value)
        except (KeyError, ValueError):
            log(f"ignoring invalid saved setting {key}")
    return out


def settings_in_force(overrides: dict | None = None) -> dict:
    ov = load_overrides() if overrides is None else overrides
    return {k: ov.get(k, default_setting(k)) for k in SETTINGS}


def write_file(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


# --------------------------------------------------------------------------- #
# How long files stay valid when the server doesn't say
# --------------------------------------------------------------------------- #
# (regex, min minutes, share of the age since it was last changed, max minutes, keep at
# least min). First match wins. A lifetime sent by the upstream server always wins over
# these, and "no-store" or "private" responses are never stored.
KEEP = (129600, 1.0, 525600, True)  # 90 days to a year
INDEXES = (r"(maven-metadata\.xml|/Release(\.gpg)?|/InRelease|/Packages(\.gz|\.xz)?|/repomd\.xml)(\?.*)?$",
           0, 0.0, 0, False)
# Their released files never change, but they don't say how long to keep them.
KNOWN_HOSTS = [
    (r"^https://(release-assets|objects)\.githubusercontent\.com/", *KEEP),
    (r"^https?://(repo\.maven\.apache\.org|repo1\.maven\.org)/maven2/", *KEEP),
]
OTHERS = (r".", 0, 0.2, 4320, False)


def refresh_rules(extensions: str) -> list[tuple]:
    """Indexes of newest versions come first: they are never kept without the server's say."""
    exts = [re.sub(r"([.+])", r"\\\1", e) for e in extensions.split(",") if e]
    # several lines, because Squid limits a config line's length
    listed = [(rf"\.({'|'.join(exts[i:i + 20])})(\?.*)?$", *KEEP) for i in range(0, len(exts), 20)]
    return [INDEXES, *listed, *KNOWN_HOSTS, OTHERS]


def managed_config(settings: dict) -> str:
    lines = ["# Written by the cache manager; changes here are lost.",
             "# ufs: same files as aufs, but serves cache hits about twice as fast here",
             "cache_replacement_policy heap LRU",
             f"cache_dir ufs {CACHE_DIR} {settings['max_mb']} {L1} {L2}",
             "# Only for responses whose server doesn't say how long they are valid."]
    for regex, low, share, high, keep in refresh_rules(settings["extensions"]):
        # ignore-reload: a client's "no-cache" doesn't force a new download
        lines.append(f"refresh_pattern -i {regex} {low} {share * 100:.0f}% {high}"
                     + (" override-lastmod ignore-reload" if keep else ""))
    return "\n".join(lines) + "\n"


def valid_until(f: dict, rules: list[tuple], rechecked: float = 0) -> float:
    """Until when Squid serves this file without asking upstream (its refresh.cc rules).
    rechecked: when upstream last confirmed that it is unchanged, which starts a new
    period of the same length. (Squid notes that in memory only, not in the file.)"""
    if f["always_check"]:
        lifetime = 0
    elif f["expires"] > -1:
        lifetime = f["expires"] - f["checked"]
    else:
        _, low, share, high, keep = next(r for r in rules if re.search(r[0], f["url"], re.I))
        lifetime = low * 60
        if -1 < f["modified"] < f["checked"]:
            lifetime = int((f["checked"] - f["modified"]) * share)
            if keep:
                lifetime = max(lifetime, low * 60)
        lifetime = min(lifetime, high * 60)
    return max(f["checked"], rechecked) + lifetime


# --------------------------------------------------------------------------- #
# Reading Squid's files and log
# --------------------------------------------------------------------------- #
def parse_file_header(data: bytes) -> dict | None:
    """The metadata in front of a cached file: its URL, the request headers it varies by, the
    server's times (-1: not given) and whether it must always be checked upstream. A marker
    is Squid's own note that a URL has variants. None if this isn't a complete header."""
    if len(data) < 5 or data[0] != 3:
        return None
    size = struct.unpack_from("<i", data, 1)[0]
    if not 5 <= size <= len(data):
        return None
    pos, fields = 5, {}
    while pos + 5 <= size:
        kind, length = data[pos], struct.unpack_from("<i", data, pos + 1)[0]
        pos += 5
        if length < 0 or pos + length > size:
            return None
        fields[kind] = data[pos:pos + length]
        pos += length
    text = lambda k: fields.get(k, b"").split(b"\0", 1)[0].decode("utf-8", "replace")
    if not text(4) or len(fields.get(9, b"")) != 44:
        return None
    checked, _, expires, modified, _, _, flags = struct.unpack("<qqqqQHH", fields[9])
    head = data[size:].split(b"\r\n\r\n", 1)[0].lower()
    return {"url": text(4), "vary": text(8), "marker": b"x-squid-internal/vary" in head,
            "checked": checked, "expires": expires, "modified": modified, "always_check": bool(flags & 2)}


RELEASE_ASSET = re.compile(r"https://(release-assets\.githubusercontent\.com/"
                           r"|objects\.githubusercontent\.com/github-production-release-asset)")


def stored_url(url: str) -> str:
    """The URL Squid stores a file under (same rule as store-id.sh)."""
    return url.split("?", 1)[0] if RELEASE_ASSET.match(url) else url


def shown_url(url: str) -> str:
    """Without what may be secret: the query (signatures, tokens) and user:password@."""
    url, query, _ = url.partition("?")
    return re.sub(r"^(\w+://)[^/@]*@", r"\1", url) + ("?…" if query else "")


def parse_log_line(line: str) -> dict | None:
    p = line.rstrip("\n").split(" ", 10)
    if len(p) != 11:
        return None
    number = lambda s: int(s) if s.isdecimal() else 0
    try:
        when = float(p[0])
    except ValueError:
        return None
    result = p[3].split("/", 1)[0]
    body = max(0, number(p[4]) - number(p[5]))
    # Also a hit: checked upstream and found unchanged, or upstream couldn't be reached.
    hit = p[7] in ("GET", "HEAD") and ("HIT" in result or result.endswith(("REFRESH_UNMODIFIED", "REFRESH_FAIL_OLD")))
    return {"time": when, "rechecked": result.endswith("REFRESH_UNMODIFIED"), "client": p[2], "method": p[7], "url": p[10], "hit": hit,
            "saved": max(0, body - number(p[6])) if hit else 0,
            "shown": " ".join([p[0], p[1].rjust(6), p[2], p[3], p[4], p[7], shown_url(p[10]), "-", p[8], p[9]])}


def purge_url(url: str) -> None:
    c = http.client.HTTPConnection("127.0.0.1", SQUID_PORT, timeout=60)
    try:
        c.request("PURGE", url)
        status = c.getresponse().status
    except (http.client.InvalidURL, UnicodeError):
        return  # can't be asked for like this, so it isn't served either
    finally:
        c.close()
    if status not in (200, 404):
        raise OSError(f"Squid refused to remove a file ({status})")


# --------------------------------------------------------------------------- #
# Statistics (SQLite, kept across restarts)
# --------------------------------------------------------------------------- #
class Stats:
    def __init__(self, path):
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        with self.db:
            self.db.execute("CREATE TABLE IF NOT EXISTS uses (url TEXT PRIMARY KEY, count INTEGER NOT NULL, "
                            "saved INTEGER NOT NULL, last REAL NOT NULL, rechecked REAL NOT NULL)")
            self.db.execute("CREATE TABLE IF NOT EXISTS facts (key TEXT PRIMARY KEY, value TEXT NOT NULL)")

    def fact(self, key: str, default=None):
        with self.lock:
            row = self.db.execute("SELECT value FROM facts WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def _set(self, key: str, value) -> None:
        self.db.execute("INSERT OR REPLACE INTO facts VALUES (?, ?)", (key, json.dumps(value)))

    def set_fact(self, key: str, value) -> None:
        with self.lock, self.db:
            self._set(key, value)

    def add(self, requests: list[dict], position: dict) -> None:
        """Count requests, and save how far the log was read in the same transaction, so a
        crash neither loses requests nor counts them twice."""
        with self.lock, self.db:
            hits = [r for r in requests if r["hit"]]
            for r in hits:
                self.db.execute(
                    "INSERT INTO uses VALUES (?, 1, ?, ?, ?) ON CONFLICT (url) DO UPDATE SET count = count + 1, "
                    "saved = saved + excluded.saved, last = max(last, excluded.last), "
                    "rechecked = max(rechecked, excluded.rechecked)",
                    (stored_url(r["url"]), r["saved"], r["time"], r["time"] if r["rechecked"] else 0))
            if hits:
                row = self.db.execute("SELECT value FROM facts WHERE key = 'totals'").fetchone()
                t = json.loads(row[0]) if row else {"uses": 0, "saved": 0, "since": hits[0]["time"]}
                t["uses"] += len(hits)
                t["saved"] += sum(r["saved"] for r in hits)
                self._set("totals", t)
            self._set("log", position)

    def uses(self) -> dict[str, tuple]:
        """{url: (times used, bytes saved, last used, last rechecked upstream)}"""
        with self.lock:
            return {row[0]: row[1:] for row in self.db.execute("SELECT * FROM uses")}

    def forget(self, urls) -> None:
        with self.lock, self.db:
            self.db.executemany("DELETE FROM uses WHERE url = ?", [(u,) for u in urls])


class LogReader:
    """Follows Squid's request log, counts it and prints it to the container's output."""
    def __init__(self, stats: Stats, path: Path, reopen):
        self.stats, self.path, self.reopen = stats, path, reopen
        self.lock = threading.Lock()

    def _read(self, path: Path) -> int:
        """Count the new complete lines; returns the position reached."""
        pos = self.stats.fact("log", {})
        with open(path, "rb") as f:
            inode = os.fstat(f.fileno()).st_ino
            start = pos.get("offset", 0) if pos.get("inode") == inode else 0
            if start > os.fstat(f.fileno()).st_size:
                start = 0
            f.seek(start)
            while True:
                data = f.read(4_000_000)
                end = data.rfind(b"\n") + 1
                if not end:
                    return start
                start += end
                f.seek(start)
                rows = [r for r in map(parse_log_line, data[:end].decode("utf-8", "replace").splitlines()) if r]
                self.stats.add(rows, {"inode": inode, "offset": start})
                for r in rows:
                    if r["client"] != "127.0.0.1":  # not our own requests
                        print(r["shown"])
                sys.stdout.flush()

    def read(self) -> None:
        with self.lock:
            old = self.path.with_name(self.path.name + ".1")
            if old.exists():  # rotated: Squid has had time to switch to the new file
                self._read(old)
                old.unlink()
            if self.path.exists() and self._read(self.path) > LOG_ROTATE_BYTES:
                os.replace(self.path, old)
                self.reopen()


# --------------------------------------------------------------------------- #
# The cache
# --------------------------------------------------------------------------- #
class Cache:
    def __init__(self, stats: Stats):
        self.stats = stats
        self.index_lock = threading.Lock()
        self.change_lock = threading.Lock()
        self.headers = {}  # path -> (file identity, parsed header)
        self.index, self.index_time = [], 0.0

    # ---- what is in it
    def _header(self, path: str) -> tuple[dict | None, os.stat_result | None]:
        try:
            st = os.stat(path)
            identity = (st.st_ino, st.st_mtime_ns, st.st_size)
            known = self.headers.get(path)
            if known and known[0] == identity:
                return known[1], st
            with open(path, "rb") as f:
                header = parse_file_header(f.read(16384))
        except OSError:
            return None, None  # removed meanwhile
        self.headers[path] = (identity, header)
        return header, st

    def files(self, max_age: float = INDEX_SECONDS) -> list[dict]:
        """Every stored file. Reused for max_age seconds."""
        with self.index_lock:
            if self.index_time and time.monotonic() - self.index_time < max_age:
                return self.index
            rules = refresh_rules(settings_in_force()["extensions"])
            uses = self.stats.uses()
            out = []
            for folder, _, names in os.walk(CACHE_DIR):
                for name in names:
                    path = os.path.join(folder, name)
                    h, st = self._header(path) if FILE_NAME.fullmatch(name) else (None, None)
                    if h:
                        rechecked = uses.get(h["url"], (0, 0, 0, 0))[3]
                        out.append(dict(h, path=path, size=st.st_size, disk=st.st_blocks * 512,
                                        downloaded=st.st_mtime, valid_until=valid_until(h, rules, rechecked)))
            here = {f["path"] for f in out}
            self.headers = {p: v for p, v in self.headers.items() if p in here}
            self.index, self.index_time = out, time.monotonic()
            return out

    def entries(self, q: str = "", sort: str = "last_requested", order: str = "desc",
                offset: int = 0, limit: int = 100) -> dict:
        """One row per URL; a URL's variants (e.g. compressed or not) are added up."""
        uses = self.stats.uses()
        rows = {}
        for f in self.files():
            if f["marker"]:
                continue
            count, saved, last, _ = uses.get(f["url"], (0, 0, 0, 0))
            r = rows.setdefault(f["url"], {
                "url": shown_url(f["url"]), "size": 0, "downloaded": 0, "valid_until": 0,
                "times_used": count, "last_requested": last, "saved_kb": round(saved / 1024, 1)})
            r["size"] += f["size"]
            r["downloaded"] = max(r["downloaded"], f["downloaded"])
            r["valid_until"] = max(r["valid_until"], f["valid_until"])
            r["last_requested"] = max(r["last_requested"], f["downloaded"])
        found = [r for r in rows.values() if q.lower() in r["url"].lower()]
        found.sort(key=lambda r: r["url"])
        found.sort(key=lambda r: r[sort], reverse=order == "desc")
        return {"total": len(found), "offset": offset, "size": sum(r["size"] for r in found),
                "entries": found[offset:offset + limit]}

    def status(self) -> dict:
        files = self.files()
        settings = settings_in_force()
        return {"used_bytes": sum(f["disk"] for f in files),
                "max_bytes": settings["max_mb"] * 1024 * 1024,
                "default_max_bytes": default_setting("max_mb") * 1024 * 1024,
                "disk_free_bytes": shutil.disk_usage(CACHE_DIR).free,
                "files": len({f["url"] for f in files if not f["marker"]}),
                "totals": self.stats.fact("totals", {"uses": 0, "saved": 0, "since": None}),
                "last_cleanup": self.stats.fact("cleanup"),
                "cleanup_seconds": CLEANUP_SECONDS}

    # ---- removing files
    def remove(self, files: list[dict]) -> tuple[int, int]:
        """Remove files; returns (files, bytes) removed. A purge only reaches the copy or
        variant marker stored under the plain URL, so variants are deleted on disk first
        (Squid then downloads them again) and the URL is purged when none is left."""
        kept = {}
        for f in self.index:
            if not f["marker"]:
                kept.setdefault(f["url"], set()).add(f["path"])
        removed = size = 0
        purge = set()
        for f in files:
            header, st = self._header(f["path"])
            if not header or header["url"] != f["url"] or st.st_mtime != f["downloaded"]:
                continue  # already replaced by something else
            if f["vary"]:
                Path(f["path"]).unlink(missing_ok=True)
            removed, size = removed + 1, size + f["size"]
            left = kept.get(f["url"], set())
            left.discard(f["path"])
            if not left or not f["vary"]:
                purge.add(f["url"])
        for url in purge:
            purge_url(url)
        self.stats.forget(u for u in purge if not kept.get(u))
        return removed, size

    def cleanup_older(self, days: float, dry_run: bool) -> dict:
        """Files downloaded more than this many days ago."""
        with self.change_lock:
            limit = time.time() - days * 86400
            files = [f for f in self.files(0) if not f["marker"] and f["downloaded"] < limit]
            count, size = (len(files), sum(f["size"] for f in files)) if dry_run else self.remove(files)
            if not dry_run:
                self.index_time = 0.0
                log(f"removed {count} files older than {days:g} days ({size} bytes)")
            return {"files": count, "bytes": size, "dry_run": dry_run}

    def cleanup_expired(self) -> dict:
        with self.change_lock:
            now = time.time()
            count, size = self.remove([f for f in self.files(0) if not f["marker"] and f["valid_until"] <= now])
            # Counts of files Squid itself removed (cache full). The margin is for new files.
            here = {f["url"] for f in self.index}
            self.stats.forget(u for u, (_, _, last, _) in self.stats.uses().items() if u not in here and last < now - 600)
            self.index_time = 0.0
            result = {"time": now, "files": count, "bytes": size}
            self.stats.set_fact("cleanup", result)
            log(f"hourly clean-up: removed {count} expired files ({size} bytes)")
            return result

    # ---- settings
    def settings(self) -> dict:
        ov = load_overrides()
        return {"settings": {k: {"value": v, "default": default_setting(k), "overridden": k in ov}
                             for k, v in settings_in_force(ov).items()}}

    def change_settings(self, changes: dict) -> dict:
        """{key: value} overrides, {key: None} goes back to the default. All or nothing."""
        if not changes or any(k not in SETTINGS for k in changes):
            raise ValueError("Unknown setting." if changes else "Nothing to change.")
        with self.change_lock:
            before = load_overrides()
            after = dict(before)
            for key, value in changes.items():
                if value is None:
                    after.pop(key, None)
                else:
                    after[key] = SETTINGS[key][2](value)
            new, now = settings_in_force(after), settings_in_force(before)
            if changes.get("max_mb") is not None:
                room = shutil.disk_usage(CACHE_DIR).free + sum(f["disk"] for f in self.files())
                if new["max_mb"] * 1024 * 1024 > room:
                    raise ValueError(f"Only {room // 1024 ** 3} GB fits on the disk.")
            conf = STATE / "managed.conf"
            old = conf.read_text(encoding="utf-8")
            write_file(conf, managed_config(new))
            check = subprocess.run(["squid", "-k", "parse", "-f", "/etc/squid/squid.conf"],
                                   capture_output=True, text=True, timeout=60)
            if check.returncode:
                write_file(conf, old)
                log(f"Squid rejected new settings: {check.stderr[-500:]}")
                raise OSError("Squid rejected the new settings; nothing was changed")
            try:
                write_file(STATE / "settings.json", json.dumps(after, indent=2) + "\n")
            except OSError:
                write_file(conf, old)
                raise
            if new != now:
                # Squid reads its config again. Downloads go on; new connections are
                # refused for about half a second.
                os.kill(1, signal.SIGHUP)
            self.index_time = 0.0
            log(f"settings in force: {new}")
        return self.settings()


# --------------------------------------------------------------------------- #
# API
# --------------------------------------------------------------------------- #
SORTS = ("url", "size", "downloaded", "valid_until", "times_used", "last_requested", "saved_kb")


def handle(cache: Cache, method: str, target: str, body: dict | None) -> tuple[int, dict]:
    u = urlsplit(target)
    arg = lambda k, d: (parse_qs(u.query).get(k) or [d])[0]
    route = (method, u.path)
    try:
        if route == ("GET", "/v1/status"):
            return 200, cache.status()
        if route == ("GET", "/v1/entries"):
            sort, order = arg("sort", "last_requested"), arg("order", "desc")
            if sort not in SORTS or order not in ("asc", "desc"):
                raise ValueError("Unknown sort order.")
            offset, limit = arg("offset", "0"), arg("limit", "100")
            if not (offset.isdecimal() and limit.isdecimal() and 1 <= int(limit) <= 1000):
                raise ValueError("Bad offset or limit.")
            return 200, cache.entries(arg("q", ""), sort, order, int(offset), int(limit))
        if route == ("GET", "/v1/settings"):
            return 200, cache.settings()
        if route == ("PUT", "/v1/settings"):
            return 200, cache.change_settings(body or {})
        if route == ("POST", "/v1/cleanup"):
            days, dry = (body or {}).get("older_than_days"), (body or {}).get("dry_run", False)
            if isinstance(days, bool) or not isinstance(days, (int, float)) or not 0 <= days <= 36500:
                raise ValueError("Days must be a number, 0 or more.")
            if not isinstance(dry, bool):
                raise ValueError("dry_run must be true or false.")
            return 200, cache.cleanup_older(days, dry)
    except ValueError as e:
        return 400, {"message": str(e)}
    except (OSError, http.client.HTTPException, sqlite3.Error, subprocess.SubprocessError) as e:
        log(f"{method} {u.path} failed: {e}")
        return 502, {"message": f"The cache couldn't do that: {e}"}
    return 404, {"message": "not found"}


class ApiServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer
                if hasattr(socketserver, "UnixStreamServer") else socketserver.TCPServer):
    daemon_threads = True


def api_handler(cache: Cache):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _run(self):
            body = None
            length = self.headers.get("Content-Length") or "0"
            if length.isdecimal() and 0 < int(length) <= 65536:
                try:
                    body = json.loads(self.rfile.read(int(length)))
                except ValueError:
                    pass
            if self.command != "GET" and not isinstance(body, dict):
                code, out = 400, {"message": "expected a JSON object"}
            else:
                code, out = handle(cache, self.command, self.path, body)
            data = json.dumps(out).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_PUT = do_POST = _run
    return Handler


def serve() -> None:
    stats = Stats(STATE / "stats.db")
    cache = Cache(stats)
    reader = LogReader(stats, STATE / "access.log", lambda: os.kill(1, signal.SIGUSR1))
    Path(SOCKET).unlink(missing_ok=True)
    server = ApiServer(SOCKET, api_handler(cache))
    os.chmod(SOCKET, 0o600)
    threading.Thread(target=server.serve_forever, name="api", daemon=True).start()
    log(f"API on {SOCKET}; removing expired files every {CLEANUP_SECONDS} s")
    last = (stats.fact("cleanup") or {}).get("time", 0)
    # Give Squid a minute to load its index after a start.
    due = max(last + CLEANUP_SECONDS, time.time() + min(60, CLEANUP_SECONDS))
    while True:
        try:
            reader.read()
            if time.time() >= due:
                due = time.time() + CLEANUP_SECONDS
                cache.cleanup_expired()
        except (OSError, http.client.HTTPException, sqlite3.Error) as e:
            log(f"will try again: {e}")
        time.sleep(2)


def main() -> None:
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command == "write-config":
        write_file(STATE / "managed.conf", managed_config(settings_in_force()))
    elif command == "serve":
        serve()
    else:
        sys.exit("usage: cache_manager.py write-config | serve")


if __name__ == "__main__":
    main()
