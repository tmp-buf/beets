"""Find library files that were moved or renamed outside of beets.

The matching lives here so that both ``beet relocate`` and ``beet doctor``
can use it. Nothing in this module touches audio files; ``apply_plan`` only
repoints database paths.
"""

from __future__ import annotations

import os
import time
import unicodedata
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from mediafile import MediaFile

from beets.dbcore.pathutils import expand_path_from_db
from beets.util import bytestring_path, displayable_path, syspath

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from beets.library import Album, Item, Library

AUDIO_EXTENSIONS = {
    b".aac", b".aif", b".aiff", b".alac", b".ape", b".dsf", b".flac",
    b".m4a", b".mp3", b".mpc", b".ogg", b".opus", b".wav", b".wma", b".wv",
}  # fmt: skip
IMAGE_EXTENSIONS = {b".jpg", b".jpeg", b".png", b".gif", b".webp", b".bmp"}

# Evidence points a candidate needs, and by how much the best one has to
# beat the runner-up (for the item and for the file) to be accepted.
MIN_SCORE = 5.0
MIN_MARGIN = 2.0
# Longest list of files whose tags are read when names do not help.
MAX_TAG_POOL = 20000
# Seconds by which a length may differ and still count as the same.
LENGTH_TOLERANCE = 2.0


@dataclass
class Candidate:
    """An untracked audio file."""

    path: bytes
    mtime: int
    name: str  # case-folded base name

    @property
    def ext(self) -> bytes:
        return os.path.splitext(self.path)[1].lower()


@dataclass
class Move:
    item: Item
    new_path: bytes
    score: float

    @property
    def old_path(self) -> bytes:
        return self.item.path


@dataclass
class Plan:
    moves: list[Move] = field(default_factory=list)
    # Items for which several files fit equally well.
    ambiguous: list[tuple[Item, list[bytes]]] = field(default_factory=list)
    unmatched: list[Item] = field(default_factory=list)
    # (album, new art path)
    art: list[tuple[Album, bytes]] = field(default_factory=list)
    # Items skipped because their root directory/drive is absent.
    unreachable: dict[bytes, list[Item]] = field(default_factory=dict)
    missing_count: int = 0


def interactive() -> bool:
    """Whether we can ask the user anything."""
    import sys

    return bool(getattr(sys.stdin, "isatty", bool)())


def _norm(text: object) -> str:
    return unicodedata.normalize("NFC", str(text or "")).casefold().strip()


def _exists(path: bytes) -> bool:
    return os.path.exists(syspath(path))


def _root_of(lib_dir: bytes, path: bytes) -> bytes:
    """The directory that has to exist for `path` to be reachable."""
    if path.startswith(lib_dir.rstrip(os.sep.encode()) + os.sep.encode()):
        return lib_dir
    parts = Path(os.fsdecode(path)).parts
    return os.fsencode(os.path.join(*parts[:3])) if len(parts) > 3 else b"/"


def find_missing(
    lib: Library, items: Iterable[Item]
) -> tuple[list[Item], dict[bytes, list[Item]]]:
    """Split items whose file is gone into (missing, unreachable by root).

    Items under a directory or drive that is absent as a whole are
    "unreachable": they are not reported as missing since the cause is
    probably an unmounted disk.
    """
    lib_dir = bytestring_path(os.fsdecode(lib.directory))
    roots: dict[bytes, bool] = {}
    missing: list[Item] = []
    unreachable: dict[bytes, list[Item]] = defaultdict(list)
    for item in items:
        if not item.path or _exists(item.path):
            continue
        root = _root_of(lib_dir, item.path)
        if root not in roots:
            roots[root] = os.path.isdir(syspath(root))
        if roots[root]:
            missing.append(item)
        else:
            unreachable[root].append(item)
    return missing, dict(unreachable)


def untracked_files(
    lib: Library, search: Sequence[os.PathLike[str] | str | bytes] = ()
) -> list[Candidate]:
    """Audio files below the library directory and `search` that no item uses."""
    with lib.transaction() as tx:
        known = {r["path"] for r in tx.query("SELECT path FROM items")}
    known_abs = {expand_path_from_db(bytestring_path(p)) for p in known if p}
    found: dict[bytes, Candidate] = {}
    seen_roots: set[bytes] = set()
    roots = [lib.directory, *search]
    for root in roots:
        top = os.path.abspath(os.fsencode(root))
        if top in seen_roots or not os.path.isdir(top):
            continue
        seen_roots.add(top)
        for dirpath, _dirs, files in os.walk(top):
            for fname in files:
                if os.path.splitext(fname)[1].lower() not in AUDIO_EXTENSIONS:
                    continue
                path = os.path.join(dirpath, fname)
                if path in found or path in known_abs:
                    continue
                try:
                    mtime = int(os.stat(path).st_mtime)
                except OSError:
                    continue
                found[path] = Candidate(
                    path, mtime, os.fsdecode(fname).casefold()
                )
    return list(found.values())


@dataclass
class Tags:
    title: str
    artist: str
    album: str
    mb_trackid: str
    length: float
    bitrate: int
    format: str


def read_tags(path: bytes) -> Tags | None:
    try:
        mf = MediaFile(syspath(path))
        return Tags(
            _norm(mf.title),
            _norm(mf.artist),
            _norm(mf.album),
            _norm(mf.mb_trackid),
            float(mf.length or 0),
            int(mf.bitrate or 0),
            _norm(mf.format),
        )
    except Exception:
        return None


def score(item: Item, cand: Candidate, tags: Tags) -> float | None:
    """Evidence that `cand` is the moved `item`; ``None`` when ruled out."""
    pts = 0.0
    if cand.name == os.fsdecode(os.path.basename(item.path)).casefold():
        pts += 2
    item_mbid = _norm(item.mb_trackid)
    mbid_equal = bool(item_mbid and tags.mb_trackid == item_mbid)
    if item_mbid and tags.mb_trackid:
        if not mbid_equal:
            return None
        pts += 3
    title = _norm(item.title)
    if title and tags.title:
        # Exact: "Seed" is not "Seed (2004 Version)".
        if title != tags.title:
            return None
        pts += 3
    if item.format and tags.format and _norm(item.format) != tags.format:
        return None
    if item.bitrate and tags.bitrate:
        ratio = abs(item.bitrate - tags.bitrate) / item.bitrate
        if ratio > 0.05:
            return None
        if ratio <= 0.01:
            pts += 2
    artist = _norm(item.artist)
    if artist and tags.artist:
        pts += 1 if artist == tags.artist else -1
    album = _norm(item.album)
    if album and tags.album:
        if album == tags.album:
            pts += 1
        elif not mbid_equal:
            # Same title and artist on another album ("Intro"): not ours.
            return None
    # Stored length may be the source's; it only adds, never vetoes.
    lengths = [item.length, item.get("matched_length", with_album=False)]
    if tags.length and any(
        v and abs(v - tags.length) <= LENGTH_TOLERANCE for v in lengths
    ):
        pts += 1
    if item.mtime and int(item.mtime) == cand.mtime:
        pts += 1
    return pts


def _read_all(paths: Iterable[bytes]) -> dict[bytes, Tags | None]:
    paths = list(paths)
    if not paths:
        return {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        return dict(zip(paths, pool.map(read_tags, paths)))


def build_plan(
    lib: Library,
    items: Iterable[Item],
    search: Sequence[os.PathLike[str] | str | bytes] = (),
) -> Plan:
    """Work out where the moved files of `items` went; change nothing."""
    plan = Plan()
    missing, plan.unreachable = find_missing(lib, items)
    plan.missing_count = len(missing)
    if not missing:
        return plan
    cands = untracked_files(lib, search)
    by_name: dict[str, list[Candidate]] = defaultdict(list)
    for c in cands:
        by_name[c.name].append(c)

    tags: dict[bytes, Tags | None] = {}
    scores: dict[int | None, dict[bytes, float]] = defaultdict(dict)

    def evaluate(item: Item, pool: Iterable[Candidate]) -> None:
        for c in pool:
            t = tags.get(c.path)
            if t is None:
                continue
            pts = score(item, c, t)
            if pts is not None and pts >= MIN_SCORE:
                scores[item.id][c.path] = pts

    # Stage 1: files with the same name, then compare their tags.
    cheap: dict[int | None, list[Candidate]] = {
        i.id: by_name.get(os.fsdecode(os.path.basename(i.path)).casefold(), [])
        for i in missing
    }
    tags.update(_read_all({c.path for p in cheap.values() for c in p}))
    for item in missing:
        evaluate(item, cheap[item.id])

    # Stage 2: renamed files. Look at everything that could fit by format.
    rest = [i for i in missing if not scores.get(i.id)]
    if rest and len(cands) <= MAX_TAG_POOL:
        wanted = {
            os.path.splitext(i.path)[1].lower() for i in rest if i.path
        } | {b"." + _norm(i.format).encode() for i in rest if i.format}
        pool = [c for c in cands if c.path not in tags and c.ext in wanted]
        tags.update(_read_all(c.path for c in pool))
        # A title that differs rules a file out, so look only at the files
        # with the item's title (or none): linear instead of items x files.
        usable = [c for c in cands if tags.get(c.path) is not None]
        by_title: dict[str, list[Candidate]] = defaultdict(list)
        untitled: list[Candidate] = []
        for c in usable:
            title = tags[c.path].title  # type: ignore[union-attr]
            (by_title[title] if title else untitled).append(c)
        for item in rest:
            title = _norm(item.title)
            evaluate(
                item,
                by_title.get(title, []) + untitled if title else usable,
            )

    by_cand: dict[bytes, dict[int | None, float]] = defaultdict(dict)
    for iid, found in scores.items():
        for path, pts in found.items():
            by_cand[path][iid] = pts

    for item in missing:
        candidates = scores.get(item.id)
        if not candidates:
            plan.unmatched.append(item)
            continue
        found = candidates
        path, best = max(found.items(), key=lambda kv: (kv[1], kv[0]))
        rivals = [p for q, p in found.items() if q != path]
        other_items = [p for i, p in by_cand[path].items() if i != item.id]
        clear = (not rivals or best - max(rivals) >= MIN_MARGIN) and (
            not other_items or best - max(other_items) >= MIN_MARGIN
        )
        if clear:
            plan.moves.append(Move(item, path, best))
        else:
            top = sorted(found, key=lambda q: -found[q])[:5]
            plan.ambiguous.append((item, top))
    plan.art = _plan_art(lib, plan)
    return plan


def _plan_art(lib: Library, plan: Plan) -> list[tuple[Album, bytes]]:
    """Cover files that moved along with their album's tracks."""
    new_dirs: dict[int, dict[bytes, int]] = defaultdict(
        lambda: defaultdict(int)
    )
    for m in plan.moves:
        if m.item.album_id is not None:
            new_dirs[m.item.album_id][os.path.dirname(m.new_path)] += 1
    used = {
        a.artpath for a in lib.albums() if a.artpath and a.id not in new_dirs
    }
    art = []
    for album_id, dirs in new_dirs.items():
        album = lib.get_album(album_id)
        if not album or not album.artpath or _exists(album.artpath):
            continue
        target = max(dirs, key=lambda d: dirs[d])
        wanted = os.fsdecode(os.path.basename(album.artpath)).casefold()
        try:
            names = os.listdir(target)
        except OSError:
            continue
        for name in names:
            path = os.path.join(target, name)
            if (
                os.fsdecode(name).casefold() == wanted
                and os.path.splitext(name)[1].lower() in IMAGE_EXTENSIONS
                and path not in used
            ):
                art.append((album, path))
                used.add(path)
                break
    return art


def folder_groups(plan: Plan) -> list[tuple[bytes, bytes, int]]:
    """(old folder, new folder, file count), biggest groups first."""
    groups: dict[tuple[bytes, bytes], int] = defaultdict(int)
    for m in plan.moves:
        groups[os.path.dirname(m.old_path), os.path.dirname(m.new_path)] += 1
    return sorted(
        ((o, n, c) for (o, n), c in groups.items()), key=lambda g: (-g[2], g[0])
    )


def describe_plan(plan: Plan) -> list[str]:
    """Human-readable preview of a plan."""
    lines = []
    for old, new, count in folder_groups(plan):
        lines.append(
            f"{displayable_path(old)}\n    -> {displayable_path(new)}"
            f"  ({count} file{'s' if count != 1 else ''})"
        )
    for album, path in plan.art:
        lines.append(f"cover of {album}: -> {displayable_path(path)}")
    return lines


def backup_database(lib: Library) -> str | None:
    """Copy the database next to itself; return the backup's path.

    An in-memory database is not backed up.
    """
    if lib.path == b":memory:":
        return None
    dest = os.fsdecode(lib.path) + time.strftime(
        "-before-relocate-%Y%m%d-%H%M%S.bak"
    )
    lib.create_backup(dest)
    return dest


def apply_plan(lib: Library, plan: Plan, backup: bool = True) -> str | None:
    """Repoint the database at the new files. Return the backup path."""
    if not plan.moves and not plan.art:
        return None
    dest = backup_database(lib) if backup else None
    with lib.transaction():
        for m in plan.moves:
            m.item.path = m.new_path
            m.item.store(fields=["path"])
        for album, path in plan.art:
            album.artpath = path
            album.store(fields=["artpath"], inherit=False)
    return dest


def deleted_files_hint(
    lib: Library, paths: Iterable[bytes], pretend: bool
) -> str:
    """One line telling how to keep items whose files were moved."""
    names = {os.fsdecode(os.path.basename(p)).casefold() for p in paths}
    try:
        elsewhere = sum(1 for c in untracked_files(lib) if c.name in names)
    except OSError:
        elsewhere = 0
    if elsewhere:
        what = (
            f"{elsewhere} of the deleted files exist elsewhere in the "
            "library under the same name."
        )
    else:
        what = "If the deleted files were only moved or renamed,"
    if pretend:
        todo = "run `beet relocate` before a real `beet update`"
    else:
        todo = "run `beet update -p` and `beet relocate` first next time"
    return f"{what} To keep ids and attributes, {todo}."
