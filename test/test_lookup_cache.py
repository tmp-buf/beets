"""Tests for the persistent metadata lookup cache."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import threading
import time
from typing import ClassVar

import pytest
import requests

import beets
from beets.ui.commands.cache import cache_cmd
from beets.ui.commands.import_ import import_cmd
from beetsplug._utils import lookup_cache
from beetsplug._utils.lookup_cache import LOOKUP, SEARCH, LookupCache

MB_HOST = "https://mb.test"


@pytest.fixture
def cache_dir(config, tmp_path, monkeypatch):
    """Enable the cache with a private directory."""
    monkeypatch.setattr(beets.config, "config_dir", lambda: str(tmp_path))
    config["lookup_cache"]["enabled"] = True
    yield tmp_path
    lookup_cache.reset()


@pytest.fixture
def db_path(cache_dir):
    return cache_dir / lookup_cache.FILENAME


def calls_counter(body):
    calls = []

    def fetch():
        calls.append(1)
        return body

    return calls, fetch


class TestKeys:
    def test_params_are_sorted_and_merged(self):
        a = lookup_cache.make_key("https://h/p?b=2", {"a": "1"})
        b = lookup_cache.make_key("https://h/p", {"a": "1", "b": "2"})
        c = lookup_cache.make_key("https://h/p?a=1&b=2", None)
        assert a == b == c

    @pytest.mark.parametrize(
        "other",
        [
            ("https://other/p", {"a": "1"}),
            ("https://h/q", {"a": "1"}),
            ("https://h/p", {"a": "2"}),
            ("https://h/p", {"a": "1", "inc": "x"}),
        ],
    )
    def test_everything_that_changes_the_response_is_in_the_key(self, other):
        assert lookup_cache.make_key("https://h/p", {"a": "1"}) != (
            lookup_cache.make_key(*other)
        )

    @pytest.mark.parametrize(
        "secret", ["token", "access_token", "api_key", "oauth_signature"]
    )
    def test_credentials_are_not_part_of_the_key(self, secret):
        plain = lookup_cache.make_key("https://h/p", {"a": "1"})
        with_secret = lookup_cache.make_key(
            f"https://h/p?{secret}=hunter2", {"a": "1"}
        )
        assert plain == with_secret

    def test_key_does_not_contain_the_secret(self):
        assert "hunter2" not in lookup_cache.make_key(
            "https://h/p", {"token": "hunter2"}
        )


class TestStore:
    @pytest.fixture
    def cache(self, tmp_path):
        cache = LookupCache(tmp_path / "c.db")
        yield cache
        cache.close()

    def put(self, cache, key="k", body=None, ttl=100.0, max_size=10**9):
        cache.put(key, "src", LOOKUP, body or {"a": [1]}, ttl, max_size)

    def test_roundtrip_returns_fresh_copies(self, cache):
        self.put(cache, body={"a": [1, 2]})
        first = cache.get("k")
        first["a"].append(3)
        assert cache.get("k") == {"a": [1, 2]}

    def test_expired_rows_are_misses(self, cache):
        self.put(cache, ttl=-1)
        assert cache.get("k") is None

    def test_clear_expired(self, cache):
        self.put(cache, "new")  # the first write of a process prunes
        self.put(cache, "old", ttl=-1)
        assert cache.clear_expired() == 1
        assert cache.get("new") is not None
        assert cache.stats()["entries"] == 1

    def test_prune_removes_expired_then_oldest_over_cap(self, cache):
        for i in range(5):
            self.put(cache, f"k{i}", body={"x": "y" * 2000 + str(i)})
            time.sleep(0.01)
        self.put(cache, "dead", ttl=-1)
        cache.prune(max_size=1)
        # Everything went: expired first, the rest because of the tiny cap.
        assert cache.stats()["entries"] == 0

    def test_cap_keeps_newest(self, cache):
        import random

        rng = random.Random(1)
        bodies = {
            f"k{i}": {"x": "".join(map(chr, rng.sample(range(40, 120), 70)))}
            for i in range(10)
        }
        for key, body in bodies.items():
            self.put(cache, key, body=body)
            time.sleep(0.01)
        size = cache.stats()["bytes"]
        cache.prune(max_size=size // 2)
        assert 0 < cache.stats()["entries"] < 10
        assert cache.get("k9") is not None
        assert cache.get("k0") is None

    def test_schema_version_mismatch_discards_data(self, cache, monkeypatch):
        self.put(cache)
        cache.close()
        conn = sqlite3.connect(cache.path)
        conn.execute("UPDATE meta SET value = '0'")
        conn.commit()
        conn.close()

        assert cache.get("k") is None
        assert cache.stats()["entries"] == 0
        self.put(cache)
        assert cache.get("k") is not None

    def test_two_processes_share_one_file(self, cache, tmp_path):
        self.put(cache, "mine")
        code = (
            "import sys;"
            "from pathlib import Path;"
            "from beetsplug._utils.lookup_cache import LookupCache;"
            "c = LookupCache(Path(sys.argv[1]));"
            "assert c.get('mine') == {'a': [1]};"
            "c.put('theirs', 's', 'lookup', {'b': 1}, 100, 10**9)"
        )
        subprocess.run(
            [sys.executable, "-c", code, str(cache.path)], check=True
        )
        assert cache.get("theirs") == {"b": 1}

    def test_threads_share_one_cache(self, cache):
        errors = []

        def work(n):
            try:
                for i in range(20):
                    self.put(cache, f"{n}-{i}", body={"n": n, "i": i})
                    # A busy database may skip an operation; it never lies.
                    assert cache.get(f"{n}-{i}") in (None, {"n": n, "i": i})
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=work, args=(n,)) for n in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors
        assert 0 < cache.stats()["entries"] <= 120
        assert not cache.disabled


    def test_finished_threads_release_their_connections(self, cache):
        import gc
        import os

        def count_fds():
            return len(os.listdir("/proc/self/fd"))

        self.put(cache, "warm")
        before = count_fds()
        for n in range(30):
            t = threading.Thread(target=cache.get, args=(f"k{n}",))
            t.start()
            t.join()
        gc.collect()
        assert count_fds() - before < 10


class TestFailureModes:
    def test_corrupt_file_disables_the_cache_with_one_log_line(
        self, tmp_path, caplog
    ):
        path = tmp_path / "c.db"
        path.write_bytes(b"this is not a database" * 100)
        cache = LookupCache(path)

        with caplog.at_level("WARNING"):
            assert cache.get("k") is None
            cache.put("k", "s", LOOKUP, {"a": 1}, 10, 100)
            assert cache.get("k") is None
        assert cache.disabled
        assert len([r for r in caplog.records if "unusable" in r.message]) == 1

    def test_clear_replaces_a_corrupt_file(self, tmp_path):
        path = tmp_path / "c.db"
        path.write_bytes(b"garbage" * 100)
        cache = LookupCache(path)
        cache.get("k")
        assert cache.disabled

        cache.clear()
        cache.put("k", "s", LOOKUP, {"a": 1}, 10, 100)
        assert cache.get("k") == {"a": 1}

    def test_unwritable_location_never_raises(self, tmp_path):
        cache = LookupCache(tmp_path / "missing-dir" / "c.db")
        cache.put("k", "s", LOOKUP, {"a": 1}, 10, 100)
        assert cache.get("k") is None
        assert cache.disabled

    def test_read_only_file_never_raises(self, tmp_path):
        path = tmp_path / "c.db"
        cache = LookupCache(path)
        cache.put("k", "s", LOOKUP, {"a": 1}, 10, 100)
        cache.close()
        for suffix in ("", "-wal", "-shm"):
            if (p := tmp_path / f"c.db{suffix}").exists():
                p.chmod(0o444)
        tmp_path.chmod(0o555)
        try:
            ro = LookupCache(path)
            ro.put("k2", "s", LOOKUP, {"a": 2}, 10, 100)
            ro.get("k")  # may or may not be served, must not raise
        finally:
            tmp_path.chmod(0o755)

    def test_locked_database_is_skipped_not_fatal(self, tmp_path):
        path = tmp_path / "c.db"
        cache = LookupCache(path)
        cache.put("k", "s", LOOKUP, {"a": 1}, 10, 100)
        blocker = sqlite3.connect(path, isolation_level=None)
        blocker.execute("BEGIN IMMEDIATE")  # holds the write lock
        other = LookupCache(path)
        try:
            assert other.get("k") == {"a": 1}  # readers are not blocked
            start = time.monotonic()
            other.put("k2", "s", LOOKUP, {"a": 1}, 10, 100)  # gives up
            assert time.monotonic() - start < 10
        finally:
            blocker.close()
        assert not other.disabled
        other.put("k3", "s", LOOKUP, {"a": 1}, 10, 100)
        assert other.get("k3") == {"a": 1}
        other.close()
        cache.close()


class TestCachedJson:
    def test_hit_skips_fetch(self, cache_dir):
        calls, fetch = calls_counter({"a": [1]})
        for _ in range(3):
            assert lookup_cache.cached_json(
                "s", "https://h/p", {"q": "1"}, fetch, LOOKUP
            ) == {"a": [1]}
        assert len(calls) == 1

    def test_uncacheable_kind_always_fetches(self, cache_dir, db_path):
        calls, fetch = calls_counter({"a": [1]})
        for _ in range(2):
            lookup_cache.cached_json("s", "https://h/p", None, fetch, None)
        assert len(calls) == 2
        assert not db_path.exists()

    def test_disabled_config_never_touches_disk(
        self, cache_dir, db_path, config
    ):
        config["lookup_cache"]["enabled"] = False
        calls, fetch = calls_counter({"a": [1]})
        for _ in range(2):
            lookup_cache.cached_json("s", "https://h/p", None, fetch, LOOKUP)
        assert len(calls) == 2
        assert not db_path.exists()

    @pytest.mark.parametrize(
        "body",
        [
            {"error": {"type": "DataException", "message": "no data"}},
            "not json structure",
            None,
            5,
        ],
    )
    def test_error_and_malformed_bodies_are_not_cached(self, cache_dir, body):
        calls, fetch = calls_counter(body)
        for _ in range(2):
            assert (
                lookup_cache.cached_json(
                    "s", "https://h/p", None, fetch, LOOKUP
                )
                == body
            )
        assert len(calls) == 2

    def test_exceptions_propagate_and_are_not_cached(self, cache_dir):
        def boom():
            raise requests.exceptions.ReadTimeout("slow")

        with pytest.raises(requests.exceptions.ReadTimeout):
            lookup_cache.cached_json("s", "https://h/p", None, boom, LOOKUP)
        calls, fetch = calls_counter({"a": [1]})
        lookup_cache.cached_json("s", "https://h/p", None, fetch, LOOKUP)
        assert len(calls) == 1

    def test_refresh_ignores_reads_but_stores(self, cache_dir, config):
        old, fetch_old = calls_counter({"v": [1]})
        new, fetch_new = calls_counter({"v": [2]})
        args = ("s", "https://h/p", None)
        lookup_cache.cached_json(*args, fetch_old, LOOKUP)

        config["lookup_cache"]["refresh"] = True
        assert lookup_cache.cached_json(*args, fetch_new, LOOKUP) == {"v": [2]}
        config["lookup_cache"]["refresh"] = False
        assert lookup_cache.cached_json(*args, fetch_old, LOOKUP) == {"v": [2]}
        assert len(new) == 1
        assert len(old) == 1

    @pytest.mark.parametrize(
        "body, kind, days",
        [
            ({"a": [1]}, LOOKUP, 30),
            ({"a": [1]}, SEARCH, 7),
            ({"count": 0, "releases": []}, SEARCH, 1),
            ({"data": [], "total": 0}, SEARCH, 1),
            ({"results": [], "pagination": {"items": 0}}, SEARCH, 1),
        ],
    )
    def test_ttl_by_kind_and_emptiness(
        self, cache_dir, db_path, body, kind, days
    ):
        lookup_cache.cached_json("s", "https://h/p", None, lambda: body, kind)
        conn = sqlite3.connect(db_path)
        stored, expires = conn.execute(
            "SELECT stored, expires FROM entries"
        ).fetchone()
        conn.close()
        assert (expires - stored) / 86400 == pytest.approx(days, abs=0.01)

    def test_configured_ttl_is_used(self, cache_dir, db_path, config):
        config["lookup_cache"]["ttl"]["lookup"] = 2
        lookup_cache.cached_json(
            "s", "https://h/p", None, lambda: {"a": [1]}, LOOKUP
        )
        conn = sqlite3.connect(db_path)
        stored, expires = conn.execute(
            "SELECT stored, expires FROM entries"
        ).fetchone()
        assert (expires - stored) / 86400 == pytest.approx(2, abs=0.01)

    def test_hit_does_not_wait_for_a_slow_fetch(self, cache_dir):
        lookup_cache.cached_json(
            "s", "https://h/p", None, lambda: {"a": [1]}, LOOKUP
        )

        def never():
            raise AssertionError("network used on hit")

        start = time.perf_counter()
        for _ in range(50):
            lookup_cache.cached_json("s", "https://h/p", None, never, LOOKUP)
        assert time.perf_counter() - start < 1.0

    def test_unusable_cache_falls_back_to_fetching(self, cache_dir, db_path):
        db_path.write_bytes(b"junk" * 500)
        calls, fetch = calls_counter({"a": [1]})
        for _ in range(2):
            assert lookup_cache.cached_json(
                "s", "https://h/p", None, fetch, LOOKUP
            ) == {"a": [1]}
        assert len(calls) == 2


@pytest.fixture
def mb_api(cache_dir, config):
    from beetsplug._utils.musicbrainz import MusicBrainzAPI

    config["musicbrainz"]["host"] = "mb.test"
    config["musicbrainz"]["https"] = True
    config["musicbrainz"]["ratelimit"] = 1000
    return MusicBrainzAPI()


class TestMusicBrainz:
    release: ClassVar[dict] = {
        "id": "r1",
        "title": "T",
        "media": [{"tracks": []}],
    }

    def test_lookup_is_served_from_disk_after_memory_cache_reset(
        self, mb_api, requests_mock
    ):
        mock = requests_mock.get(
            f"{MB_HOST}/ws/2/release/r1", json=self.release
        )
        assert mb_api.get_release("r1")["title"] == "T"
        mb_api.clear_cache()
        assert mb_api.get_release("r1")["title"] == "T"
        assert mock.call_count == 1

    def test_includes_are_part_of_the_key(self, mb_api, requests_mock):
        mock = requests_mock.get(
            f"{MB_HOST}/ws/2/release/r1", json=self.release
        )
        mb_api.get_release("r1", includes=["artists"])
        mb_api.get_release("r1", includes=["labels"])
        assert mock.call_count == 2

    def test_search_and_browse_are_cached(self, mb_api, requests_mock):
        search = requests_mock.get(
            f"{MB_HOST}/ws/2/release",
            json={"count": 1, "releases": [{"id": 1}]},
        )
        for _ in range(2):
            assert mb_api.search("release", {"release": "x"}) == [{"id": 1}]
        assert search.call_count == 1

    def test_empty_search_is_cached_for_a_day(
        self, mb_api, requests_mock, db_path
    ):
        requests_mock.get(
            f"{MB_HOST}/ws/2/release", json={"count": 0, "releases": []}
        )
        mb_api.search("release", {"release": "x"})
        conn = sqlite3.connect(db_path)
        stored, expires = conn.execute(
            "SELECT stored, expires FROM entries"
        ).fetchone()
        assert (expires - stored) / 86400 == pytest.approx(1, abs=0.01)

    @pytest.mark.parametrize("status", [404, 429, 500, 503])
    def test_http_errors_are_not_cached(self, mb_api, requests_mock, status):
        mb_api.session.adapters["https://"].max_retries.total = 0
        mock = requests_mock.get(
            f"{MB_HOST}/ws/2/release/r1", status_code=status
        )
        for _ in range(2):
            with pytest.raises(requests.exceptions.HTTPError):
                mb_api.get_release("r1")
            mb_api.clear_cache()
        assert mock.call_count == 2

    def test_timeouts_are_not_cached(self, mb_api, requests_mock):
        mock = requests_mock.get(
            f"{MB_HOST}/ws/2/release/r1", exc=requests.exceptions.ConnectTimeout
        )
        for _ in range(2):
            with pytest.raises(requests.exceptions.ConnectTimeout):
                mb_api.get_release("r1")
        assert mock.call_count == 2

    def test_malformed_body_is_not_cached(self, mb_api, requests_mock):
        mock = requests_mock.get(f"{MB_HOST}/ws/2/release/r1", text="<html>")
        for _ in range(2):
            with pytest.raises(requests.exceptions.JSONDecodeError):
                mb_api.get_release("r1")
        assert mock.call_count == 2

    def test_collections_and_authenticated_calls_are_not_cached(
        self, mb_api, requests_mock, db_path
    ):
        requests_mock.get(
            f"{MB_HOST}/ws/2/release",
            json={"count": 0, "releases": [{"id": "x"}]},
        )
        requests_mock.get(
            f"{MB_HOST}/ws/2/collection", json={"collections": []}
        )
        mb_api._browse("collection")
        mb_api._browse("release", collection="abc")
        mb_api.get_json(
            f"{mb_api.api_root}/release", params={}, auth=("u", "p")
        )
        assert not db_path.exists()

    def test_user_api_never_uses_the_cache(self, cache_dir, config, db_path):
        from beetsplug.mbcollection import MusicBrainzUserAPI

        config["musicbrainz"]["user"] = "u"
        config["musicbrainz"]["pass"] = "p"
        api = MusicBrainzUserAPI()
        assert (
            api._persistent_cache_kind(f"{api.api_root}/release/r1", {}) is None
        )

    def test_credentials_never_reach_the_database(
        self, mb_api, requests_mock, db_path
    ):
        requests_mock.get(f"{MB_HOST}/ws/2/release/r1", json=self.release)
        mb_api.get_json(
            f"{mb_api.api_root}/release/r1", params={"token": "hunter2"}
        )
        assert b"hunter2" not in db_path.read_bytes()
        conn = sqlite3.connect(db_path)
        dump = "\n".join(conn.iterdump())
        assert "hunter2" not in dump

    def test_refresh_fetches_again(self, mb_api, requests_mock, config):
        mock = requests_mock.get(
            f"{MB_HOST}/ws/2/release/r1", json=self.release
        )
        mb_api.get_release("r1")
        mb_api.clear_cache()
        lookup_cache.refresh_reads()
        mb_api.get_release("r1")
        assert mock.call_count == 2
        assert config["lookup_cache"]["refresh"].get(bool)


@pytest.fixture
def deezer(cache_dir):
    from beetsplug.deezer import DeezerPlugin

    return DeezerPlugin()


class TestDeezer:
    def test_lookup_is_cached(self, deezer, requests_mock):
        mock = requests_mock.get(
            "https://api.deezer.com/track/1", json={"id": 1, "rank": 5}
        )
        for _ in range(2):
            assert (
                deezer.fetch_data("https://api.deezer.com/track/1")["rank"] == 5
            )
        assert mock.call_count == 1

    def test_error_in_200_is_not_cached(self, deezer, requests_mock):
        mock = requests_mock.get(
            "https://api.deezer.com/track/1",
            json={"error": {"type": "DataException", "message": "no data"}},
        )
        for _ in range(2):
            assert deezer.fetch_data("https://api.deezer.com/track/1") is None
        assert mock.call_count == 2

    def test_http_error_is_not_cached(self, deezer, requests_mock):
        mock = requests_mock.get(
            "https://api.deezer.com/track/1", status_code=503
        )
        for _ in range(2):
            assert deezer.fetch_data("https://api.deezer.com/track/1") is None
        assert mock.call_count == 2

    def test_search_params_are_part_of_the_key(self, deezer, requests_mock):
        from beets.metadata_plugins import SearchParams

        mock = requests_mock.get(
            "https://api.deezer.com/search/album",
            json={"data": [{"id": 1}], "total": 1},
        )

        def search(query):
            return deezer.get_search_response(
                SearchParams("album", query, {}, 5)
            )

        assert search("a") == search("a") == [{"id": 1}]
        search("b")
        assert mock.call_count == 2

    def test_deezerupdate_reads_fresh_data(self, deezer, config):
        deezer.deezerupdate([], False)
        assert config["lookup_cache"]["refresh"].get(bool)


class TestDiscogs:
    @pytest.fixture
    def client(self, cache_dir):
        from discogs_client import Client
        from discogs_client.fetchers import MemoryFetcher

        from beetsplug.discogs import CachingFetcher

        class CountingFetcher(MemoryFetcher):
            calls: list[tuple[str, str]]

            def fetch(
                self, client, method, url, data=None, headers=None, json=True
            ):
                self.calls.append((method, url))
                return super().fetch(client, method, url, data, headers, json)

        fetcher = CountingFetcher({})
        fetcher.calls = []
        client = Client("test/1.0")
        client._fetcher = CachingFetcher(fetcher)
        client.fake = fetcher
        return client

    base = "https://api.discogs.com"

    def test_release_lookup_is_cached(self, client):
        client.fake.responses[f"{self.base}/releases/9"] = (
            json.dumps(
                {"id": 9, "title": "T", "user_data": {"in_wantlist": 1}}
            ),
            200,
        )
        for _ in range(2):
            assert client._get(f"{self.base}/releases/9")["title"] == "T"
        assert len(client.fake.calls) == 1
        # Account data does not end up on disk.
        assert "in_wantlist" not in json.dumps(
            client._get(f"{self.base}/releases/9")
        )

    def test_404_is_not_cached(self, client):
        for _ in range(2):
            with pytest.raises(Exception, match="Resource not found"):
                client._get(f"{self.base}/releases/404")
        assert len(client.fake.calls) == 2

    def test_malformed_body_is_not_cached(self, client):
        client.fake.responses[f"{self.base}/releases/9"] = ("<html>", 200)
        for _ in range(2):
            with pytest.raises(Exception, match="could not be parsed"):
                client._get(f"{self.base}/releases/9")
        assert len(client.fake.calls) == 2

    @pytest.mark.parametrize(
        "path",
        [
            "/oauth/identity",
            "/users/someone/collection/folders",
            "/users/someone/wants",
            "/marketplace/listings/1",
            "/releases/9/rating/someone",
        ],
    )
    def test_account_endpoints_are_not_cached(self, client, path):
        client.fake.responses[f"{self.base}{path}"] = (
            json.dumps({"a": [1]}),
            200,
        )
        for _ in range(2):
            client._get(f"{self.base}{path}")
        assert len(client.fake.calls) == 2

    def test_writes_pass_through(self, client):
        client.fake.responses[f"{self.base}/releases/9"] = (
            json.dumps({"a": 1}),
            200,
        )
        for _ in range(2):
            client._request("POST", f"{self.base}/releases/9", data={"x": 1})
        assert len(client.fake.calls) == 2

    def test_search_cached_and_token_not_in_key(self, client):
        url = f"{self.base}/database/search?q=x&per_page=5&token=hunter2"
        client.fake.responses[url] = (json.dumps({"results": [{"id": 1}]}), 200)
        client.fake.responses[url.replace("&token=hunter2", "")] = (
            json.dumps({"results": [{"id": 1}]}),
            200,
        )
        client._get(url)
        client._get(url)
        assert len(client.fake.calls) == 1
        # Same request without a token is the same entry.
        client._get(url.replace("&token=hunter2", ""))
        assert len(client.fake.calls) == 1

    def test_wrapped_fetcher_exposes_inner_attributes(self, client):
        client.fake.rate_limit_remaining = "42"
        assert client._fetcher.rate_limit_remaining == "42"


class TestCommands:
    def run(self, *argv):
        opts, args = cache_cmd.parser.parse_args(list(argv))
        cache_cmd.func(None, opts, args)

    def fill(self):
        for i in range(3):
            lookup_cache.cached_json(
                "musicbrainz",
                f"https://h/{i}",
                None,
                lambda: {"a": [1]},
                LOOKUP,
            )

    def test_stats_without_a_cache_file(self, cache_dir, capsys):
        self.run()
        out = capsys.readouterr().out
        assert "no cache file yet" in out
        assert "lookup 30d, search 7d, empty 1d" in out

    def test_stats(self, cache_dir, capsys):
        self.fill()
        self.run()
        out = capsys.readouterr().out
        assert "entries:  3 (0 expired)" in out
        assert "musicbrainz" in out

    def test_clear_without_tty_needs_yes(
        self, cache_dir, db_path, capsys, monkeypatch
    ):
        self.fill()
        monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
        self.run("--clear")
        assert "Pass -y" in capsys.readouterr().out
        assert db_path.exists()

    def test_clear_pretend(self, cache_dir, db_path, capsys):
        self.fill()
        self.run("--clear", "-p")
        assert "Would delete all 3 entries" in capsys.readouterr().out
        assert db_path.exists()

    def test_clear_yes(self, cache_dir, db_path, capsys):
        self.fill()
        self.run("--clear", "-y")
        assert not db_path.exists()
        self.run()
        assert "no cache file yet" in capsys.readouterr().out

    def test_clear_expired(self, cache_dir, config, capsys):
        lookup_cache.cached_json(
            "musicbrainz", "https://h/keep", None, lambda: {"a": [1]}, LOOKUP
        )
        config["lookup_cache"]["ttl"]["lookup"] = -1
        self.fill()
        config["lookup_cache"]["ttl"]["lookup"] = 30
        self.run("--clear-expired", "-p")
        assert "Would delete 3 expired" in capsys.readouterr().out
        self.run("--clear-expired")
        assert "Deleted 3 expired" in capsys.readouterr().out
        self.run()
        assert "entries:  1 (0 expired)" in capsys.readouterr().out

    def test_clear_replaces_unreadable_file(self, cache_dir, db_path, capsys):
        db_path.write_bytes(b"junk" * 500)
        self.run("--clear", "-y")
        assert not db_path.exists()

    def test_cache_is_a_lazy_core_command(self):
        from beets.ui.commands import default_commands

        assert "cache" in {c.name for c in default_commands}

    def test_import_has_refresh_option(self):
        opts, _ = import_cmd.parser.parse_args(["--refresh", "x"])
        assert opts.refresh is True

    def test_import_refresh_sets_config(self, config, monkeypatch):
        from beets.ui.commands import import_ as imp

        seen = {}
        monkeypatch.setattr(
            imp, "import_files", lambda *a, **k: seen.update(a=a)
        )
        opts, args = import_cmd.parser.parse_args(
            ["--refresh", "--library", "x"]
        )
        import_cmd.func(None, opts, args)
        assert config["lookup_cache"]["refresh"].get(bool)

    def test_helper_disables_cache_by_default(self, config):
        assert not config["lookup_cache"]["enabled"].get(bool)


class TestRefreshingCommands:
    def test_mbsync_refreshes(self, config, monkeypatch):
        from beetsplug.mbsync import MBSyncPlugin

        plugin = MBSyncPlugin()
        monkeypatch.setattr(plugin, "singletons", lambda *a: None)
        monkeypatch.setattr(plugin, "albums", lambda *a: None)
        (cmd,) = plugin.commands()
        opts, args = cmd.parser.parse_args([])
        cmd.func(None, opts, args)
        assert config["lookup_cache"]["refresh"].get(bool)

    def test_missing_refreshes(self, config, monkeypatch):
        from beetsplug.missing import MissingPlugin

        plugin = MissingPlugin()
        monkeypatch.setattr(plugin, "_missing_tracks", lambda *a: None)
        monkeypatch.setattr(plugin, "_missing_albums", lambda *a: None)
        (cmd,) = plugin.commands()
        opts, args = cmd.parser.parse_args([])
        cmd.func(None, opts, args)
        assert config["lookup_cache"]["refresh"].get(bool)
