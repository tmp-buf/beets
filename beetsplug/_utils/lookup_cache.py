"""Persistent on-disk cache for metadata source responses.

The cache lives in its own SQLite file, ``lookup_cache.db``, in the beets
configuration directory. It is separate from the library database and can be
deleted at any time without harm.

Design notes:

* Only successful ``GET`` responses with a well-formed JSON body are stored.
  Callers decide what is cacheable (``kind`` is ``None`` for anything that
  must not be cached, such as authenticated account endpoints).
* Keys are a hash of host, path and sorted query parameters. Credential
  parameters (tokens, API keys, ...) never become part of a key, and neither
  do headers.
* The cache never breaks the caller: any database problem disables the cache
  for the rest of the process with a single log line, and the caller simply
  fetches from the network.
* Reads are served before any rate limiter is involved.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
import threading
import time
import weakref
import zlib
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import parse_qsl, urlsplit

from beets import config, logging

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

log = logging.getLogger("beets")

SCHEMA_VERSION = 1
FILENAME = "lookup_cache.db"
DAY = 86400.0

#: Cache kinds, in the order the TTL options are documented.
LOOKUP = "lookup"
SEARCH = "search"

#: Do not store single responses larger than this (bytes, uncompressed).
MAX_BODY_SIZE = 16 * 1024 * 1024

#: Prune after this many writes in one process.
PRUNE_EVERY = 200

#: Query parameters that carry credentials. They are dropped from keys.
SECRET_PARAMS = frozenset(
    {
        "token",
        "access_token",
        "api_key",
        "apikey",
        "key",
        "secret",
        "client_secret",
        "consumer_secret",
        "password",
        "pass",
        "auth",
        "signature",
    }
)

#: Keys removed from stored bodies (account-specific data some APIs add to
#: authenticated responses).
PRIVATE_BODY_KEYS = frozenset({"user_data", "access_token", "token", "secret"})


class Settings(NamedTuple):
    """Cache settings read from the ``lookup_cache`` config section."""

    path: Path
    refresh: bool
    ttl: dict[str, float]  # seconds, by kind (lookup, search, empty)
    max_size: int  # bytes


def _read_settings() -> Settings | None:
    """Return the current settings, or None when the cache is disabled."""
    cfg = config["lookup_cache"]
    if not cfg["enabled"].get(bool):
        return None
    ttl = cfg["ttl"]
    return Settings(
        path=Path(config.config_dir()) / FILENAME,
        refresh=cfg["refresh"].get(bool),
        ttl={
            LOOKUP: ttl["lookup"].as_number() * DAY,
            SEARCH: ttl["search"].as_number() * DAY,
            "empty": ttl["empty"].as_number() * DAY,
        },
        max_size=int(cfg["max_size"].as_number() * 1024 * 1024),
    )


def refresh_reads() -> None:
    """Make this process ignore cached data (fresh results are still stored).

    Used by commands that must bring metadata up to date, like ``mbsync``.
    """
    config["lookup_cache"]["refresh"] = True


def is_secret_param(name: str) -> bool:
    name = name.lower()
    return name in SECRET_PARAMS or name.startswith("oauth_")


def make_key(
    url: str, params: dict[str, Any] | Iterable[tuple[str, Any]] | None = None
) -> str:
    """Return the cache key for a GET request.

    The key covers host, path and all non-secret query parameters, sorted.
    Parameters in ``url`` and ``params`` are merged.
    """
    parts = urlsplit(url)
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    if params:
        items = params.items() if isinstance(params, dict) else params
        for name, value in items:
            if isinstance(value, (list, tuple)):
                pairs.extend((name, str(v)) for v in value)
            elif value is not None:
                pairs.append((name, str(value)))
    query = sorted((k, v) for k, v in pairs if not is_secret_param(k))
    canon = "\n".join(
        [
            "GET",
            (parts.hostname or "").lower()
            + (f":{parts.port}" if parts.port else ""),
            parts.path,
            "&".join(f"{k}={v}" for k, v in query),
        ]
    )
    return hashlib.sha256(canon.encode()).hexdigest()


def is_empty_body(body: Any) -> bool:
    """Whether a response carries no results (it gets a short lifetime)."""
    if not body:
        return True
    if isinstance(body, dict):
        lists = [v for v in body.values() if isinstance(v, list)]
        return bool(lists) and not any(lists)
    return False


def is_cacheable_body(body: Any) -> bool:
    """Reject bodies that are not data: errors, even those sent with 200."""
    if not isinstance(body, (dict, list)):
        return False
    return not (isinstance(body, dict) and "error" in body)


def strip_private(body: Any) -> Any:
    """Remove account-specific keys from a body, recursively."""
    if isinstance(body, dict):
        return {
            k: strip_private(v)
            for k, v in body.items()
            if k not in PRIVATE_BODY_KEYS
        }
    if isinstance(body, list):
        return [strip_private(v) for v in body]
    return body


class _Holder:
    """Owns one connection; closes it when dropped (e.g. its thread ended)."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def __del__(self) -> None:
        with contextlib.suppress(Exception):
            self.conn.close()


class LookupCache:
    """SQLite-backed key/value store with expiry. Safe across threads and
    processes. Never raises: on failure it disables itself.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.disabled = False
        self._local = threading.local()
        self._lock = threading.Lock()
        # Weak, so a finished thread's connection is closed, not kept.
        self._conns: weakref.WeakSet[_Holder] = weakref.WeakSet()
        self._writes = 0

    # Connection handling

    def _fail(self, exc: Exception) -> None:
        with self._lock:
            if self.disabled:
                return
            self.disabled = True
        log.warning(
            "Lookup cache {} is unusable ({}); continuing without it. "
            "`beet cache --clear` resets it.",
            self.path,
            exc,
        )

    def _connect(self) -> sqlite3.Connection:
        holder = getattr(self._local, "holder", None)
        if holder is not None:
            return holder.conn
        conn = sqlite3.connect(
            self.path,
            timeout=2.0,
            isolation_level=None,
            check_same_thread=False,
        )
        try:
            conn.execute("PRAGMA busy_timeout = 2000")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            self._init_schema(conn)
        except BaseException:
            conn.close()
            raise
        holder = self._local.holder = _Holder(conn)
        with self._lock:
            self._conns.add(holder)
        return conn

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS meta"
            " (name TEXT PRIMARY KEY, value TEXT)"
        )
        row = conn.execute(
            "SELECT value FROM meta WHERE name = 'version'"
        ).fetchone()
        if row is not None and row[0] != str(SCHEMA_VERSION):
            # Changed format: discard everything.
            conn.execute("DROP TABLE IF EXISTS entries")
            conn.execute("DELETE FROM meta")
            row = None
        conn.execute(
            "CREATE TABLE IF NOT EXISTS entries ("
            " key TEXT PRIMARY KEY, source TEXT NOT NULL, kind TEXT NOT NULL,"
            " stored REAL NOT NULL, expires REAL NOT NULL, body BLOB NOT NULL)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS entries_expires ON entries (expires)"
        )
        if row is None:
            conn.execute(
                "INSERT OR REPLACE INTO meta VALUES ('version', ?)",
                (str(SCHEMA_VERSION),),
            )

    def close(self) -> None:
        with self._lock:
            holders = list(self._conns)
            self._conns = weakref.WeakSet()
        for holder in holders:
            with contextlib.suppress(sqlite3.Error):
                holder.conn.close()
        self._local = threading.local()

    def _run(
        self, op: Callable[[sqlite3.Connection], Any], default: Any
    ) -> Any:
        """Run a database operation; on failure return ``default``."""
        if self.disabled:
            return default
        try:
            return op(self._connect())
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if "locked" in msg or "busy" in msg:
                log.debug("Lookup cache busy, skipping: {}", exc)
            else:
                self._fail(exc)
        except (sqlite3.DatabaseError, OSError, ValueError) as exc:
            self._fail(exc)
        return default

    # Operations

    def get(self, key: str) -> Any | None:
        """Return the cached body or None. Expired rows count as missing."""

        def op(conn: sqlite3.Connection) -> Any:
            row = conn.execute(
                "SELECT body FROM entries WHERE key = ? AND expires > ?",
                (key, time.time()),
            ).fetchone()
            if row is None:
                return None
            return json.loads(zlib.decompress(row[0]))

        try:
            return self._run(op, None)
        except (zlib.error, ValueError):
            # A damaged row: treat as a miss.
            return None

    def put(
        self,
        key: str,
        source: str,
        kind: str,
        body: Any,
        ttl: float,
        max_size: int,
    ) -> None:
        try:
            raw = json.dumps(body, separators=(",", ":")).encode()
        except (TypeError, ValueError):
            return
        if len(raw) > MAX_BODY_SIZE:
            return
        blob = zlib.compress(raw, 1)
        now = time.time()

        def op(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT OR REPLACE INTO entries VALUES (?, ?, ?, ?, ?, ?)",
                (key, source, kind, now, now + ttl, blob),
            )

        self._run(op, None)
        self._writes += 1
        if self._writes % PRUNE_EVERY == 1:
            self.prune(max_size)

    def prune(self, max_size: int) -> int:
        """Delete expired rows, then the oldest ones until under the cap."""

        def op(conn: sqlite3.Connection) -> int:
            cur = conn.execute(
                "DELETE FROM entries WHERE expires <= ?", (time.time(),)
            )
            removed = cur.rowcount
            total = conn.execute(
                "SELECT COALESCE(SUM(LENGTH(body)), 0) FROM entries"
            ).fetchone()[0]
            if total > max_size:
                target = max_size * 0.9
                rows = conn.execute(
                    "SELECT key, LENGTH(body) FROM entries ORDER BY stored"
                ).fetchall()
                doomed = []
                for key, size in rows:
                    if total <= target:
                        break
                    doomed.append((key,))
                    total -= size
                conn.executemany("DELETE FROM entries WHERE key = ?", doomed)
                removed += len(doomed)
            return removed

        return self._run(op, 0)

    def clear_expired(self) -> int:
        def op(conn: sqlite3.Connection) -> int:
            return conn.execute(
                "DELETE FROM entries WHERE expires <= ?", (time.time(),)
            ).rowcount

        return self._run(op, 0)

    def clear(self) -> None:
        """Remove all entries. Replaces an unreadable file with a new one."""
        self.close()
        self.disabled = False
        for suffix in ("", "-wal", "-shm"):
            with contextlib.suppress(FileNotFoundError):
                Path(f"{self.path}{suffix}").unlink()

    def stats(self) -> dict[str, Any]:
        """Entry counts per source, expiry and size information."""

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            now = time.time()
            by_source = {
                (source, kind): (n, size)
                for source, kind, n, size in conn.execute(
                    "SELECT source, kind, COUNT(*), SUM(LENGTH(body))"
                    " FROM entries GROUP BY source, kind"
                )
            }
            expired, oldest, newest = conn.execute(
                "SELECT SUM(expires <= ?), MIN(stored), MAX(stored)"
                " FROM entries",
                (now,),
            ).fetchone()
            return {
                "by_source": by_source,
                "expired": expired or 0,
                "oldest": oldest,
                "newest": newest,
            }

        data = self._run(op, None)
        if data is None:
            return {}
        data["entries"] = sum(n for n, _ in data["by_source"].values())
        data["bytes"] = sum(s or 0 for _, s in data["by_source"].values())
        return data


_caches: dict[Path, LookupCache] = {}
_caches_lock = threading.Lock()


def open_cache(path: Path) -> LookupCache:
    """Return the process-wide cache object for a file."""
    with _caches_lock:
        cache = _caches.get(path)
        if cache is None:
            cache = _caches[path] = LookupCache(path)
        return cache


def reset() -> None:
    """Close and forget all cache objects (used by tests)."""
    with _caches_lock:
        caches = list(_caches.values())
        _caches.clear()
    for cache in caches:
        cache.close()


def cached_json(
    source: str,
    url: str,
    params: dict[str, Any] | None,
    fetch: Callable[[], Any],
    kind: str | None,
    *,
    sanitize: bool = False,
) -> Any:
    """Return the JSON body of a GET request, served from the cache if fresh.

    ``fetch`` performs the real request and returns the parsed body; it must
    raise on any error. ``kind`` is ``"lookup"`` or ``"search"``, or None if
    the request must not be cached at all. ``source`` is a short name used for
    statistics (``musicbrainz``, ``discogs``, ...).
    """
    settings = _read_settings() if kind else None
    if settings is None:
        return fetch()

    cache = open_cache(settings.path)
    key = make_key(url, params)
    if not settings.refresh:
        hit = cache.get(key)
        if hit is not None:
            log.debug("Lookup cache hit: {} {}", source, urlsplit(url).path)
            return hit

    body = fetch()
    if is_cacheable_body(body):
        stored = strip_private(body) if sanitize else body
        empty = is_empty_body(stored)
        cache.put(
            key,
            source,
            kind,  # type: ignore[arg-type]
            stored,
            settings.ttl["empty" if empty else kind],  # type: ignore[index]
            settings.max_size,
        )
    return body
