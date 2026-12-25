"""A store of skipped import tasks, kept in ``skipped.db``.

When an album or track is skipped (by the user, by ``quiet_fallback`` or as a
duplicate), the importer saves enough to look at it again later without
network access: the paths, the reason, the best candidates with their full
metadata and the tags of the files. ``beet skipped`` works on this store.

The store is a separate SQLite file in the configuration directory, so it can
be deleted at any time. Every failure while *saving* is logged and ignored: it
must never break an import. Rows hold versioned JSON, never pickles.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import sqlite3
import threading
import time
from contextlib import closing, suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from beets import config
from beets.exceptions import UserError

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from beets.autotag import Proposal
    from beets.autotag.hooks import Info
    from beets.library import Item
    from beets.util import PathBytes

    from .session import ImportSession
    from .tasks import ImportTask

log = logging.getLogger("beets")

#: Version of the JSON layout. Rows with another version are ignored.
VERSION = 1
#: Number of candidates saved per skipped task.
MAX_CANDIDATES = 5

REASONS = ("no-match", "weak-match", "close-matches", "duplicate", "user")
#: Reasons that follow from the candidates and can change on a new lookup.
AUTO_REASONS = ("no-match", "weak-match", "close-matches")

#: Seconds to wait for a locked file before giving up on a save.
TIMEOUT = 2.0

_lock = threading.Lock()


# --------------------------------- JSON codec -------------------------------- #

_TAG = "__t"


def _encode(value: Any) -> Any:
    """Turn `value` into something `json` accepts, tagging what JSON lacks.

    Raise `TypeError` for types that can't be reproduced.
    """
    from beets.autotag.hooks import Info

    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return {_TAG: "float", "v": repr(value)}
        return value
    if isinstance(value, Info):
        return _encode_info(value)
    if isinstance(value, list):
        return [_encode(v) for v in value]
    if isinstance(value, tuple):
        return {_TAG: "tuple", "v": [_encode(v) for v in value]}
    if isinstance(value, (set, frozenset)):
        return {_TAG: "set", "v": [_encode(v) for v in sorted(value, key=repr)]}
    if isinstance(value, bytes):
        return {_TAG: "bytes", "v": base64.b64encode(value).decode("ascii")}
    if isinstance(value, dict):
        if all(isinstance(k, str) for k in value) and _TAG not in value:
            return {k: _encode(v) for k, v in value.items()}
        return {
            _TAG: "dict",
            "v": [[_encode(k), _encode(v)] for k, v in value.items()],
        }
    raise TypeError(f"can't save a value of type {type(value).__name__}")


def _decode(value: Any) -> Any:
    if isinstance(value, list):
        return [_decode(v) for v in value]
    if not isinstance(value, dict):
        return value
    tag = value.get(_TAG)
    if tag is None:
        return {k: _decode(v) for k, v in value.items()}
    if tag == "info":
        return _decode_info(value)
    if tag == "tuple":
        return tuple(_decode(v) for v in value["v"])
    if tag == "set":
        return {_decode(v) for v in value["v"]}
    if tag == "bytes":
        return base64.b64decode(value["v"])
    if tag == "float":
        return float(value["v"])
    if tag == "dict":
        return {_decode(k): _decode(v) for k, v in value["v"]}
    raise ValueError(f"unknown tag {tag!r}")


def _encode_info(info: Info) -> dict[str, Any]:
    """Encode an `AlbumInfo`/`TrackInfo`, including subclasses.

    A subclass is saved under its name together with its fields. Subclasses
    that need more than their fields to be rebuilt (`PseudoAlbumInfo`) add
    that here; unknown ones come back as the closest plain class.
    """
    cls = type(info).__name__
    out: dict[str, Any] = {
        _TAG: "info",
        "cls": cls,
        "data": {k: _encode(v) for k, v in dict.items(info)},
    }
    official = info.__dict__.get("_official_release")
    if official is not None:
        out["official"] = _encode_info(official)
        out["pseudo_source"] = bool(info.__dict__.get("_pseudo_source", True))
    return out


def _decode_info(value: dict[str, Any]) -> Info:
    from beets.autotag.hooks import AlbumInfo, TrackInfo

    data = {k: _decode(v) for k, v in value["data"].items()}
    cls = value.get("cls")
    if cls == "TrackInfo":
        return TrackInfo(**data)
    if "official" in value:
        try:
            from beetsplug.mbpseudo import PseudoAlbumInfo

            official = _decode_info(value["official"])
            assert isinstance(official, AlbumInfo)
            pseudo = PseudoAlbumInfo(AlbumInfo(**data), official)
            pseudo.__dict__["_pseudo_source"] = value.get("pseudo_source", True)
            return pseudo
        except Exception as exc:
            log.debug("saved {} restored as AlbumInfo: {}", cls, exc)
    # The plain class is the safe equivalent for any other subclass.
    if cls == "AlbumInfo" or "tracks" in data:
        return AlbumInfo(**data)
    return TrackInfo(**data)


def info_to_json(info: Info) -> dict[str, Any]:
    """Return a JSON-compatible dict for `info`."""
    return _encode_info(info)


def info_from_json(data: dict[str, Any]) -> Info:
    """Rebuild the `Info` object saved by `info_to_json`."""
    return _decode_info(data)


def _item_to_json(item: Item) -> dict[str, Any]:
    skip = {"id", "album_id"}
    return {
        k: _encode(item[k]) for k in item.keys(computed=False) if k not in skip
    }


def _item_from_json(data: dict[str, Any]) -> Item:
    from beets.library import Item

    return Item(**{k: _decode(v) for k, v in data.items()})


# ----------------------------------- Entries --------------------------------- #


def _fs(path: PathBytes) -> str:
    return os.fsdecode(path)


def _enc_path(path: PathBytes) -> str:
    return _fs(path)


def _dec_path(path: str) -> bytes:
    return os.fsencode(path)


def task_key(task: ImportTask) -> str:
    """Return the identity of `task`: its kind and its set of paths."""
    return json.dumps(
        ["album" if task.is_album else "track", sorted(map(_fs, task.paths))]
    )


@dataclass
class SkipEntry:
    """One skipped task as saved in the store."""

    key: str
    paths: list[bytes]
    toppath: bytes | None
    singleton: bool
    grouped: bool
    reason: str
    source: str  # "import" or "log": where the entry came from
    #: (path, size, mtime_ns) of every file at the time of the skip
    files: list[tuple[bytes, int, int]]
    items: list[dict[str, Any]]
    candidates: list[dict[str, Any]]
    created: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)

    @property
    def file_paths(self) -> list[bytes]:
        return [p for p, _, _ in self.files]

    def to_json(self) -> str:
        return json.dumps(
            {
                "version": VERSION,
                "paths": list(map(_enc_path, self.paths)),
                "toppath": None
                if self.toppath is None
                else _enc_path(self.toppath),
                "singleton": self.singleton,
                "grouped": self.grouped,
                "reason": self.reason,
                "source": self.source,
                "files": [[_enc_path(p), s, m] for p, s, m in self.files],
                "items": self.items,
                "candidates": self.candidates,
                "created": self.created,
                "updated": self.updated,
            }
        )

    @classmethod
    def from_json(cls, key: str, text: str) -> SkipEntry:
        d = json.loads(text)
        if d["version"] != VERSION:
            raise ValueError(f"unsupported version {d['version']}")
        return cls(
            key=key,
            paths=[_dec_path(p) for p in d["paths"]],
            toppath=None if d["toppath"] is None else _dec_path(d["toppath"]),
            singleton=d["singleton"],
            grouped=d["grouped"],
            reason=d["reason"],
            source=d["source"],
            files=[(_dec_path(p), s, m) for p, s, m in d["files"]],
            items=d["items"],
            candidates=d["candidates"],
            created=d["created"],
            updated=d["updated"],
        )

    # Saved data, rebuilt on demand.

    def load_items(self) -> list[Item]:
        return [_item_from_json(d) for d in self.items]

    def load_infos(self) -> list[Info]:
        infos = []
        for data in self.candidates:
            try:
                infos.append(info_from_json(data))
            except Exception as exc:
                log.debug("dropping an unreadable saved candidate: {}", exc)
        return infos

    def status(self) -> str:
        """Return "ok", "stale" (files changed) or "gone" (no file left)."""
        if not self.files:
            return "gone"
        changed = missing = 0
        for path, size, mtime in self.files:
            try:
                st = os.stat(path)
            except OSError:
                missing += 1
                continue
            if st.st_size != size or st.st_mtime_ns != mtime:
                changed += 1
        if missing == len(self.files):
            return "gone"
        return "stale" if changed or missing else "ok"

    def rescore(self, items: Sequence[Item] | None = None) -> Proposal:
        """Score the saved candidates under the current match settings.

        Uses the saved tags unless `items` are given. Needs no network.
        """
        from beets.autotag import Source
        from beets.autotag.match import propose_albums, propose_tracks

        items = list(items) if items is not None else self.load_items()
        infos = self.load_infos()
        if self.singleton:
            return propose_tracks(items[0], infos)  # type: ignore[arg-type]
        return propose_albums(Source.from_items(items), infos)  # type: ignore[arg-type]


def overlaps(a: PathBytes, b: PathBytes) -> bool:
    """Return whether `a` and `b` are the same path or one is inside the
    other.
    """
    a, b = a.rstrip(os.sep.encode()) or a, b.rstrip(os.sep.encode()) or b
    sep = os.sep.encode()
    return a == b or a.startswith(b + sep) or b.startswith(a + sep)


def classify(task: ImportTask, duplicate: bool, auto: bool) -> str:
    """Return the reason why `task` was skipped.

    `auto` tells that no one chose to skip: the import mode did.
    """
    if duplicate:
        return "duplicate"
    if not auto:
        return "user"
    candidates = task.candidates or []
    if not candidates:
        return "no-match"
    gap = config["match"]["rec_gap_thresh"].as_number()
    if (
        len(candidates) > 1
        and not task.rec
        and candidates[1].distance - candidates[0].distance < gap
    ):
        return "close-matches"
    return "weak-match"


def entry_from_task(
    task: ImportTask, reason: str, source: str = "import"
) -> SkipEntry:
    """Snapshot `task`, its files and its best candidates."""
    files = []
    for item in task.items:
        try:
            st = os.stat(item.path)
        except OSError:
            continue
        files.append((item.path, st.st_size, st.st_mtime_ns))

    infos = []
    for match in list(task.candidates or [])[:MAX_CANDIDATES]:
        try:
            infos.append(info_to_json(match.info))
        except Exception as exc:
            log.debug("candidate not saved: {}", exc)

    return SkipEntry(
        key=task_key(task),
        paths=list(task.paths),
        toppath=task.toppath,
        singleton=not task.is_album,
        grouped=task.is_grouped,
        reason=reason,
        source=source,
        files=files,
        items=[_item_to_json(i) for i in task.items],
        candidates=infos,
    )


def build_task(entry: SkipEntry, session: ImportSession) -> ImportTask | None:
    """Recreate the task that was skipped from the files it had.

    Return `None` if none of the files can be read.
    """
    from .tasks import ImportTask, ImportTaskFactory, SingletonImportTask

    factory = ImportTaskFactory(entry.toppath or b"", session)
    items = [i for p in entry.file_paths if (i := factory.read_item(p))]
    if not items:
        return None
    task: ImportTask
    if entry.singleton:
        task = SingletonImportTask(entry.toppath, items[0])
    else:
        task = ImportTask(entry.toppath, entry.paths, items)
        task.is_grouped = entry.grouped
    return task


# ------------------------------------ Store ---------------------------------- #


def default_path() -> str:
    return os.path.join(config.config_dir(), "skipped.db")


class SkipStore:
    """Access to ``skipped.db``. Opens a short-lived connection per call."""

    def __init__(self, path: str | None = None) -> None:
        self.path = path or default_path()

    def _connect(self) -> sqlite3.Connection:
        try:
            conn = sqlite3.connect(self.path, timeout=TIMEOUT)
        except sqlite3.Error as exc:
            raise UserError(self._unusable(exc)) from exc
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS skips ("
                "key TEXT PRIMARY KEY, version INTEGER, payload TEXT)"
            )
        except sqlite3.Error as exc:
            conn.close()
            raise UserError(self._unusable(exc)) from exc
        except BaseException:
            conn.close()
            raise
        return conn

    def _unusable(self, exc: Exception) -> str:
        return (
            f"cannot use the skipped list {self.path}: {exc}. "
            "Delete the file to start over."
        )

    def exists(self) -> bool:
        return os.path.exists(self.path)

    def save(self, entry: SkipEntry) -> None:
        """Insert or replace `entry`, keeping the creation time."""
        entry.updated = time.time()
        with _lock, closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT payload FROM skips WHERE key = ?", (entry.key,)
            ).fetchone()
            if row is not None:
                with suppress(ValueError, KeyError, TypeError):
                    entry.created = json.loads(row[0])["created"]
            conn.execute(
                "INSERT OR REPLACE INTO skips VALUES (?, ?, ?)",
                (entry.key, VERSION, entry.to_json()),
            )

    def load(self) -> tuple[list[SkipEntry], int]:
        """Return all readable entries, oldest first, and the number of
        rows that could not be read.
        """
        if not self.exists():
            return [], 0
        entries, bad = [], 0
        with _lock, closing(self._connect()) as conn:
            rows = conn.execute("SELECT key, payload FROM skips").fetchall()
        for key, payload in rows:
            try:
                entries.append(SkipEntry.from_json(key, payload))
            except Exception as exc:
                log.debug("unreadable skipped.db row: {}", exc)
                bad += 1
        entries.sort(key=lambda e: e.created)
        return entries, bad

    def delete(self, keys: Iterable[str]) -> int:
        keys = list(keys)
        if not keys or not self.exists():
            return 0
        with _lock, closing(self._connect()) as conn, conn:
            cur = conn.executemany(
                "DELETE FROM skips WHERE key = ?", [(k,) for k in keys]
            )
            return cur.rowcount

    def delete_overlapping(self, paths: Iterable[PathBytes]) -> int:
        """Remove the entries that have a path in common with `paths`."""
        paths = list(paths)
        if not paths or not self.exists():
            return 0
        # The key names the paths, so no payload needs to be parsed: this runs
        # for every imported task and the payloads are large.
        with _lock, closing(self._connect()) as conn:
            keys = [k for (k,) in conn.execute("SELECT key FROM skips")]
        doomed = []
        for key in keys:
            try:
                saved = [_dec_path(p) for p in json.loads(key)[1]]
            except (ValueError, IndexError, TypeError):
                continue
            if any(overlaps(p, q) for p in saved for q in paths):
                doomed.append(key)
        return self.delete(doomed)


# ------------------------------- Importer hooks ------------------------------ #


def record(task: ImportTask, duplicate: bool, auto: bool) -> None:
    """Save the skipped `task`. Never raises."""
    try:
        if config["import"]["pretend"].get(bool) or not task.items:
            return
        reason = classify(task, duplicate, auto)
        SkipStore().save(entry_from_task(task, reason))
    except Exception as exc:
        log.debug("skipped task not saved: {}", exc)


def forget_imported(task: ImportTask) -> None:
    """Drop the entries of files that `task` imported. Never raises."""
    try:
        store = SkipStore()
        if store.exists():
            store.delete_overlapping(task.paths)
    except Exception as exc:
        log.debug("skipped.db not cleaned: {}", exc)
