"""Unit tests for the cache manager. No network, no Squid: its files and log are faked.

Run:  cd proxy && python -m unittest discover -s tests -t . -v
"""
import json
import os
import re
import struct
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import cache_manager as M

DAY = 86400
NOW = 1_800_000_000
JAR = "https://example.com/a.jar"
MAVEN = "https://repo.maven.apache.org/maven2/junit/junit/4.13.2/junit-4.13.2.jar"
ASSET = "https://release-assets.githubusercontent.com/github-production-release-asset/1/ab-cd"


def cache_file(url, checked=NOW, expires=-1, modified=-1, always_check=False, vary="", body=b"x" * 100, marker=False):
    """Bytes of a file as Squid 6 stores it: typed fields, then the HTTP response."""
    field = lambda kind, data: bytes([kind]) + struct.pack("<i", len(data)) + data
    meta = field(3, b"k" * 16)
    meta += field(9, struct.pack("<qqqqQHH", checked, checked, expires, modified, 0, 1, 0x440 | (2 if always_check else 0)))
    meta += field(4, url.encode() + b"\0")
    if vary:
        meta += field(8, vary.encode() + b"\0")
    ctype = b"x-squid-internal/vary" if marker else b"application/zip"
    return (b"\x03" + struct.pack("<i", len(meta) + 5) + meta
            + b"HTTP/1.1 200 OK\r\nContent-Type: " + ctype + b"\r\n\r\n" + body)


def log_line(url, result="TCP_HIT/200", sent=1300, head=300, fetched="-", when=NOW, client="172.17.0.5", method="GET"):
    return f"{when}.123 45 {client} {result} {sent} {head} {fetched} {method} HIER_NONE/- application/zip {url}\n"


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state, self.cache_dir = Path(tmp.name) / "state", Path(tmp.name) / "cache"
        self.state.mkdir()
        (self.cache_dir / "00" / "00").mkdir(parents=True)
        (self.cache_dir / "swap.state").write_bytes(b"\x03 index")
        for p in (mock.patch.object(M, "STATE", self.state), mock.patch.object(M, "CACHE_DIR", self.cache_dir),
                  mock.patch.object(M, "log"), mock.patch.dict(os.environ),
                  mock.patch.object(M.os, "kill", create=True),
                  mock.patch.object(M.signal, "SIGHUP", 1, create=True)):
            p.start()
            self.addCleanup(p.stop)
        os.environ.pop("PROXY_CACHE_MB", None)
        os.environ.pop("PROXY_CACHE_EXTENSIONS", None)
        self.stats = M.Stats(self.state / "stats.db")
        self.addCleanup(self.stats.db.close)
        self.cache = M.Cache(self.stats)
        self.count = 0
        self.purged = []
        p = mock.patch.object(M, "purge_url", self.purge)
        p.start()
        self.addCleanup(p.stop)

    def purge(self, url):
        """Like Squid: removes what is stored under the plain URL, not its variants."""
        self.purged.append(url)
        for path in (self.cache_dir / "00" / "00").iterdir():
            h = M.parse_file_header(path.read_bytes())
            if h["url"] == url and not h["vary"]:
                path.unlink()

    def add(self, url, age_days=0.0, **kw):
        path = self.cache_dir / "00" / "00" / f"{self.count:08X}"
        self.count += 1
        path.write_bytes(cache_file(url, **kw))
        when = time.time() - age_days * DAY
        os.utime(path, (when, when))
        return path

    def api(self, method, target, body=None):
        return M.handle(self.cache, method, target, body)


class Settings(Base):
    def test_extension_list(self):
        self.assertEqual(M.norm_extensions(" .ZIP, *.tar.gz,zip,, c++ "), "zip,tar.gz,c++")
        self.assertEqual(M.norm_extensions(""), "")
        for bad in ("a b", "a)b", "zip|.*", "zip\nhttp_access allow all", "x" * 40, None, 5,
                    ",".join(f"e{i}" for i in range(201))):
            with self.assertRaises(ValueError, msg=repr(bad)):
                M.norm_extensions(bad)

    def test_max_size(self):
        self.assertEqual(M.norm_max_mb("2048"), 2048)
        for bad in (99, -1, "", "1e9", 1.5, True, None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                M.norm_max_mb(bad)

    def test_defaults_come_from_the_environment(self):
        self.assertEqual(M.settings_in_force(), {"max_mb": 131072, "extensions": ""})
        os.environ.update(PROXY_CACHE_MB="5000", PROXY_CACHE_EXTENSIONS="zip")
        self.assertEqual(M.settings_in_force(), {"max_mb": 5000, "extensions": "zip"})
        os.environ["PROXY_CACHE_MB"] = "lots"
        self.assertEqual(M.settings_in_force()["max_mb"], 131072)

    def test_damaged_settings_are_ignored(self):
        for text in ("{", "[]", '{"max_mb": "x", "other": 1}'):
            (self.state / "settings.json").write_text(text)
            self.assertEqual(M.load_overrides(), {})

    def change(self, body, returncode=0):
        with mock.patch.object(M.subprocess, "run", return_value=mock.Mock(returncode=returncode, stderr="bad")):
            return self.api("PUT", "/v1/settings", body)

    def test_change_applies_and_resets(self):
        conf = self.state / "managed.conf"
        conf.write_text("old")
        code, out = self.change({"max_mb": 500, "extensions": ".zip"})
        self.assertEqual((code, out["settings"]["max_mb"]), (200, {"value": 500, "default": 131072, "overridden": True}))
        self.assertIn(" 500 16 256\n", conf.read_text())
        self.assertIn(r"\.(zip)(\?.*)?$", conf.read_text())
        self.assertEqual(M.os.kill.call_count, 1)
        self.change({"max_mb": 500})  # same again: no reload
        self.assertEqual(M.os.kill.call_count, 1)
        code, out = self.change({"max_mb": None})
        self.assertFalse(out["settings"]["max_mb"]["overridden"])
        self.assertTrue(out["settings"]["extensions"]["overridden"])

    def test_rejected_by_squid_changes_nothing(self):
        conf = self.state / "managed.conf"
        conf.write_text("old")
        self.assertEqual(self.change({"max_mb": 500}, returncode=1)[0], 502)
        self.assertEqual(conf.read_text(), "old")
        self.assertEqual(M.load_overrides(), {})
        M.os.kill.assert_not_called()

    def test_bad_changes(self):
        for body in ({}, {"other": 1}, {"max_mb": 1}, {"max_mb": 500, "extensions": "a b"}, {"max_mb": 99_999_999}):
            self.assertEqual(self.change(body)[0], 400, body)
        self.assertEqual(M.load_overrides(), {})


class UpstreamDecides(Base):
    """What the server says about caching is followed; our times only fill the gaps."""
    def test_no_option_overrides_the_server(self):
        squid_conf = (Path(M.__file__).parent / "squid.conf").read_text(encoding="utf-8")
        managed = M.managed_config({"max_mb": 100, "extensions": "zip,jar"})
        self.assertEqual(managed.count("refresh_pattern"), 5)
        directives = "\n".join(l for l in (squid_conf + managed).splitlines() if not l.startswith("#"))
        self.assertNotRegex(directives, r"override-expire|ignore-no-store|ignore-private|ignore-no-cache"
                                        r"|ignore-must-revalidate|ignore-auth|store-stale|offline_mode")

    def until(self, url, extensions="", rechecked=0, **times):
        f = M.parse_file_header(cache_file(url, **times))
        return M.valid_until(f, M.refresh_rules(extensions), rechecked) - NOW

    def test_server_lifetime_wins(self):
        for url in (JAR, MAVEN, ASSET):
            self.assertEqual(self.until(url, "jar", expires=NOW + 300, modified=NOW - 900 * DAY), 300)
            self.assertEqual(self.until(url, "jar", always_check=True, expires=NOW + 300), 0)

    def test_fallbacks(self):
        self.assertEqual(self.until(JAR), 0)
        self.assertEqual(self.until(JAR, modified=NOW - 5 * DAY), 1 * DAY)
        self.assertEqual(self.until(JAR, modified=NOW - 900 * DAY), 3 * DAY)
        for url, exts in ((MAVEN, ""), (ASSET, ""), (JAR, "zip,jar"), (JAR + "?v=1", "jar")):
            self.assertEqual(self.until(url, exts), 90 * DAY)
            self.assertEqual(self.until(url, exts, modified=NOW - 10), 90 * DAY)
            self.assertEqual(self.until(url, exts, modified=NOW - 900 * DAY), 365 * DAY)

    def test_indexes_are_never_kept_by_our_rules(self):
        self.assertEqual(self.until("https://repo.maven.apache.org/maven2/a/maven-metadata.xml", "xml",
                                    modified=NOW - 900 * DAY), 0)

    def test_recheck_starts_a_new_period(self):
        self.assertEqual(self.until(JAR, expires=NOW + 300, rechecked=NOW + 1000), 1300)

    def test_many_extensions_stay_within_line_limits(self):
        exts = ",".join(f"{'x' * 28}{i}" for i in range(200))
        self.assertTrue(all(len(l) < 2000 for l in M.managed_config({"max_mb": 100, "extensions": exts}).splitlines()))


class Files(Base):
    def test_header(self):
        h = M.parse_file_header(cache_file(JAR, expires=NOW + 5, modified=7, vary='accept-encoding="gzip"'))
        self.assertEqual((h["url"], h["vary"], h["checked"], h["expires"], h["modified"], h["marker"], h["always_check"]),
                         (JAR, 'accept-encoding="gzip"', NOW, NOW + 5, 7, False, False))
        self.assertTrue(M.parse_file_header(cache_file(JAR, marker=True))["marker"])

    def test_damaged_headers(self):
        good = cache_file(JAR)
        for data in (b"", b"\x03", good[:40], b"\x04" + good[1:], b"\x03" + struct.pack("<i", -1) + good[5:]):
            self.assertIsNone(M.parse_file_header(data))

    def test_listing(self):
        self.add(JAR, age_days=2, checked=NOW, expires=NOW + 60)
        self.add(MAVEN, vary='accept-encoding="gzip"')
        self.add(MAVEN, vary='accept-encoding="br"')
        self.add(MAVEN, marker=True)
        self.add("https://u:pw@example.com/b.zip?sig=SECRET")
        self.stats.add([M.parse_log_line(log_line(JAR, sent=10540))], {})
        code, out = self.api("GET", "/v1/entries?sort=url&order=asc")
        self.assertEqual((code, out["total"]), (200, 3))
        self.assertEqual([e["url"] for e in out["entries"]], [JAR, "https://example.com/b.zip?…", MAVEN])
        jar, _, maven = out["entries"]
        self.assertEqual((jar["times_used"], jar["saved_kb"], jar["valid_until"]), (1, 10.0, NOW + 60))
        self.assertAlmostEqual(jar["last_requested"], NOW, delta=1)
        self.assertAlmostEqual(jar["downloaded"], time.time() - 2 * DAY, delta=10)
        self.assertEqual(maven["size"], sum(f["size"] for f in self.cache.files() if f["vary"]))
        self.assertNotIn("SECRET", json.dumps(out))
        out = self.api("GET", "/v1/entries?q=JUNIT&limit=1")[1]
        self.assertEqual((out["total"], len(out["entries"])), (1, 1))
        self.assertEqual(self.api("GET", "/v1/entries?offset=2&limit=5")[1]["entries"].__len__(), 1)
        self.assertEqual(self.api("GET", "/v1/status")[1]["files"], 3)

    def test_bad_requests(self):
        for target in ("sort=secret", "order=up", "limit=0", "limit=5000", "offset=-1", "limit=x"):
            self.assertEqual(self.api("GET", "/v1/entries?" + target)[0], 400, target)
        for body in ({}, {"older_than_days": -1}, {"older_than_days": "1"}, {"older_than_days": True},
                     {"older_than_days": float("nan")}, {"older_than_days": 1, "dry_run": "yes"}):
            self.assertEqual(self.api("POST", "/v1/cleanup", body)[0], 400, body)
        self.assertEqual(self.api("GET", "/v2")[0], 404)


class Cleanup(Base):
    def test_older_than(self):
        old, new = self.add(JAR, age_days=10), self.add(MAVEN, age_days=1)
        code, out = self.api("POST", "/v1/cleanup", {"older_than_days": 5, "dry_run": True})
        self.assertEqual((code, out["files"], out["bytes"]), (200, 1, old.stat().st_size))
        self.assertTrue(old.exists())
        self.assertEqual(self.api("POST", "/v1/cleanup", {"older_than_days": 5})[1]["files"], 1)
        self.assertEqual((old.exists(), new.exists(), self.purged), (False, True, [JAR]))

    def test_one_variant_goes_the_other_stays(self):
        a = self.add(JAR, age_days=10, vary='accept-encoding="gzip"')
        b = self.add(JAR, age_days=1, vary='accept-encoding="br"')
        marker = self.add(JAR, marker=True)
        self.api("POST", "/v1/cleanup", {"older_than_days": 5})
        self.assertEqual((a.exists(), b.exists(), marker.exists(), self.purged), (False, True, True, []))
        self.api("POST", "/v1/cleanup", {"older_than_days": 0.5})
        self.assertEqual((b.exists(), marker.exists()), (False, False))

    def test_file_replaced_meanwhile_is_kept(self):
        path = self.add(JAR, age_days=10, vary='accept-encoding="gzip"')
        files = self.cache.files(0)
        path.write_bytes(cache_file(MAVEN, vary='accept-encoding="gzip"'))
        self.assertEqual(self.cache.remove(files)[0], 0)
        self.assertTrue(path.exists())

    def test_expired(self):
        now = int(time.time())
        gone = self.add(JAR, checked=now - 100, expires=now - 50)
        rechecked = self.add(JAR + "2", checked=now - 100, expires=now - 50)
        valid = self.add(MAVEN, checked=now - 100)
        self.stats.add([M.parse_log_line(log_line(JAR + "2", "TCP_REFRESH_UNMODIFIED/200", when=now - 5)),
                        M.parse_log_line(log_line("https://gone.example/x.zip", when=now - DAY))], {})
        self.assertEqual(self.cache.cleanup_expired()["files"], 1)
        self.assertEqual([p.exists() for p in (gone, rechecked, valid)], [False, True, True])
        self.assertEqual(list(self.stats.uses()), [JAR + "2"])
        self.assertEqual(self.api("GET", "/v1/status")[1]["last_cleanup"]["files"], 1)
        self.assertEqual(self.api("GET", "/v1/status")[1]["totals"]["uses"], 2)  # totals stay


class Log(Base):
    def test_lines(self):
        hit = M.parse_log_line(log_line(JAR))
        self.assertEqual((hit["hit"], hit["saved"], hit["rechecked"]), (True, 1000, False))
        for result, fetched, expect in (("TCP_MEM_HIT/200", "-", (True, 1000)), ("TCP_MISS/200", "1000", (False, 0)),
                                        ("TCP_REFRESH_UNMODIFIED/200", "0", (True, 1000)),
                                        ("TCP_REFRESH_MODIFIED/200", "1000", (False, 0)),
                                        ("TCP_SWAPFAIL_MISS/200", "1000", (False, 0))):
            r = M.parse_log_line(log_line(JAR, result, fetched=fetched))
            self.assertEqual((r["hit"], r["saved"]), expect, result)
        self.assertFalse(M.parse_log_line(log_line(JAR, method="PURGE"))["hit"])
        for bad in ("", "x\n", "a b c d e f g h i j k"):
            self.assertIsNone(M.parse_log_line(bad))

    def test_signatures_are_not_printed(self):
        self.assertNotIn("SECRET", M.parse_log_line(log_line(ASSET + "?sig=SECRET"))["shown"])

    def test_release_assets_are_counted_without_their_signature(self):
        self.stats.add([M.parse_log_line(log_line(f"{ASSET}?sig={i}")) for i in (1, 2)], {})
        self.assertEqual(self.stats.uses()[ASSET][0], 2)

    def test_follows_the_log_through_restart_and_rotation(self):
        path, reopen = self.state / "access.log", mock.Mock()
        read = lambda: M.LogReader(self.stats, path, reopen).read()  # a new one, as after a restart
        uses = lambda: self.stats.uses()[JAR][0]
        with mock.patch("builtins.print"):
            line = log_line(JAR)
            path.write_text(line + line[:20], newline="")
            read(); read()
            self.assertEqual(uses(), 1)  # not twice, and not the unfinished line
            path.write_text(line * 2, newline="")
            with mock.patch.object(M, "LOG_ROTATE_BYTES", 10):
                read()
            reopen.assert_called_once()
            old = self.state / "access.log.1"
            with open(old, "a", newline="") as f:  # Squid's last line before it switched files
                f.write(line)
            path.write_text(line, newline="")
            read()
            self.assertEqual((uses(), old.exists()), (4, False))


if __name__ == "__main__":
    unittest.main()
