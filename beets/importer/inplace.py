"""Import music into the library without touching any file.

``beet import --in-place`` records files where they are: nothing is moved,
copied, linked, written, tagged, pruned or deleted, no plugin stage runs and
no network is used. Tags missing from the files are filled in from file and
folder names, in the database only, and everything is marked with the
flexible attribute ``unverified``.
"""

from __future__ import annotations

import os
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import confuse
import mediafile

from beets import config, library, logging, util
from beets.autotag.distance import VA_ARTISTS
from beets.autotag.source import (
    _DISC_DIR_RE,
    _clean_dir_segment,
    _is_generic_dir,
    infer_album_from_paths,
)
from beets.dbcore.query import AndQuery, MatchQuery, PathQuery

from .tasks import ArchiveImportTask, albums_in_dir

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from beets.util import PathBytes

log = logging.getLogger("beets")

UNVERIFIED = "unverified"
COVER_EXTENSIONS = (".jpg", ".jpeg", ".png", ".gif")
DEFAULT_COVER_NAMES = ("cover", "front", "art", "album", "folder")
# A single-artist album needs this share of its tracks by one artist.
SINGLE_ARTIST_THRESH = 0.6


@dataclass
class InPlaceResult:
    """What an in-place import did (or, when pretending, would do)."""

    albums: int = 0
    singletons: int = 0
    tracks: int = 0
    # Files that were already in the library.
    known: int = 0
    # Files that could not be read.
    unreadable: int = 0
    covers: int = 0
    # Tracks that joined an album of the library that already existed.
    joined: int = 0
    # Albums with the same artist and name as an existing one or one of this
    # run, kept as separate entries.
    duplicates: list[str] = field(default_factory=list)
    # One line per album or singleton, for `--pretend`.
    lines: list[str] = field(default_factory=list)


# Names and tags.


class _DebugLog:
    """Logger for `fromfilename` helpers that only logs at debug level."""

    def info(self, msg: str, *args: object) -> None:
        log.debug(msg, *args)


def _stem(path: PathBytes) -> str:
    return os.path.splitext(os.path.basename(util.displayable_path(path)))[0]


def _plurality(values: Iterable[object]) -> tuple[object, int]:
    counts = Counter(v for v in values if v)
    return counts.most_common(1)[0] if counts else (None, 0)


def _fill_from_filenames(items: Sequence[library.Item], va: bool) -> None:
    """Fill title, track and artist from file names, as `fromfilename` does.

    On Various Artists albums the artist may differ between files.
    """
    # Imported here: the module is a plugin, which must not be enabled.
    from beetsplug import fromfilename as ff

    names = {item: _stem(item.path) for item in items}
    if not any(ff.bad_title(i.title) or not i.track for i in items):
        return

    patterns = ff.PATTERNS
    if va:
        for pattern in patterns:
            d = ff.all_matches(names, pattern)
            if not d:
                continue
            keys = next(iter(d.values())).keys()
            if "artist" not in keys or "title" not in keys:
                continue
            if "tag" in keys and not ff.equal_fields(d, "tag"):
                continue
            if pattern == ff.NUMBERED_ARTIST_PATTERN and not (
                ff.is_track_number(names, d)
            ):
                continue
            for item, groups in d.items():
                if not item.artist:
                    item.artist = groups["artist"].strip()
                if ff.bad_title(item.title):
                    item.title = groups["title"].strip()
                if groups.get("track") and not item.track:
                    item.track = int(groups["track"])
            return

    for pattern in patterns:
        d = ff.all_matches(names, pattern)
        if d and (
            pattern != ff.NUMBERED_ARTIST_PATTERN
            or ff.is_track_number(names, d)
        ):
            # No `break`: the patterns cascade, see `fromfilename`.
            ff.apply_matches(d, _DebugLog())  # type: ignore[arg-type]


# Track numbers read from names above this are years or other numbers
# ("1979.mp3").
MAX_NAME_TRACK = 99


def _drop_implausible(before: dict[library.Item, tuple[str, int]]) -> None:
    """Undo guesses from file names that cannot be right: an artist that is
    only digits ("1-01 Hit.mp3") and a track number that is no track number.
    """
    for item, (artist, track) in before.items():
        if item.artist != artist and item.artist.strip().isdigit():
            item.artist = artist
        if item.track != track and item.track > MAX_NAME_TRACK:
            item.track = track


@dataclass
class FolderInfo:
    artist: str = ""
    album: str = ""
    year: int | None = None


def _folder_info(
    items: Sequence[library.Item],
    toppath: PathBytes,
    artist_dir: bool,
    collection: bool,
) -> FolderInfo:
    """Guess artist, album and year from the folders of `items`.

    Builds on `infer_album_from_paths`, but does not take the parent folder
    for the artist when it is a collection such as a genre (`collection`: it
    holds folders that are nested further down) or, for a plain album folder,
    the folder that is imported.
    `artist_dir` says that the folder holds loose tracks next to album
    folders, so it names an artist and not an album.
    """
    paths = [i.path for i in items]
    dirs = [os.path.dirname(util.displayable_path(p)) for p in paths]
    try:
        common = os.path.commonpath(dirs)
    except ValueError:
        common = dirs[0]
    top = util.displayable_path(toppath)
    if not os.path.isdir(top):
        top = os.path.dirname(top)

    if artist_dir:
        name = _clean_dir_segment(os.path.basename(common))
        if common == top or _is_generic_dir(name):
            return FolderInfo()
        return FolderInfo(artist=name)

    artist, album, year = infer_album_from_paths(paths)
    folder = common
    if _DISC_DIR_RE.match(os.path.basename(folder)):
        folder = os.path.dirname(folder)
    parent = os.path.dirname(folder)
    from_parent = artist == _clean_dir_segment(os.path.basename(parent))
    if (
        artist
        and from_parent
        and (collection or (year is None and parent == top))
    ):
        artist = ""
    return FolderInfo(artist, album, year)


def fill_missing_tags(
    items: Sequence[library.Item],
    toppath: PathBytes,
    *,
    as_album: bool = True,
    artist_dir: bool = False,
    collection: bool = False,
) -> None:
    """Fill the missing title, track, artist, album, albumartist and year of
    `items` from their file and folder names. Tags that exist are kept.

    The items are changed in memory only.
    """
    info = _folder_info(items, toppath, artist_dir, collection)
    va = info.artist.lower() in VA_ARTISTS and bool(info.artist)

    before = {item: (item.artist, item.track) for item in items}
    _fill_from_filenames(items, va)
    _drop_implausible(before)

    if info.artist and not va:
        for item in items:
            if not item.artist:
                item.artist = info.artist

    if not as_album:
        return

    # Fields shared by all tracks: the most common tag wins over the folder.
    album, _ = _plurality(i.album for i in items)
    year, _ = _plurality(i.year for i in items)
    album = album or info.album
    year = year or info.year
    for item in items:
        if album and not item.album:
            item.album = str(album)
        if year and not item.year:
            item.year = int(year)  # type: ignore[call-overload]

    # Album artist.
    tagged, _ = _plurality(i.albumartist for i in items)
    comp = False
    if tagged:
        albumartist = str(tagged)
    elif va:
        albumartist, comp = config["va_name"].as_str(), True
    else:
        artists = {i.artist.lower() for i in items if i.artist}
        agrees = bool(info.artist) and (
            not artists
            or any(a.startswith(info.artist.lower()) for a in artists)
        )
        top, freq = _plurality(i.artist for i in items)
        if agrees:
            albumartist = info.artist
        elif top and freq / len(items) >= SINGLE_ARTIST_THRESH:
            albumartist = str(top)
        elif top:
            albumartist, comp = config["va_name"].as_str(), True
        else:
            albumartist = ""
    for item in items:
        if albumartist and not item.albumartist:
            item.albumartist = albumartist
        if comp and not item.comp:
            item.comp = True

    # Discs: "CD2/03 Title" without a disc tag.
    common = os.path.commonpath([os.path.dirname(i.path) for i in items])
    for item in items:
        folder = os.path.dirname(item.path)
        if not item.disc and folder != common:
            name = util.displayable_path(os.path.basename(folder))
            if _DISC_DIR_RE.match(name) and (m := re.search(r"\d+", name)):
                item.disc = int(m.group())


# Cover art.


def cover_names() -> list[str]:
    """Names (without extension) that a cover file may have, best first.

    Uses the same naming as `fetchart`: ``art_filename`` and its
    ``cover_names``.
    """
    names = [config["art_filename"].as_str()]
    try:
        names += config["fetchart"]["cover_names"].as_str_seq()
    except confuse.NotFoundError:
        names += DEFAULT_COVER_NAMES
    return [n.lower() for n in names]


def find_cover(directories: Iterable[PathBytes]) -> PathBytes | None:
    """Return the first cover image (``cover.png``, ``folder.jpg``, ...) in
    `directories`.
    """
    names = [os.fsencode(n) for n in cover_names()]
    extensions = tuple(e.encode() for e in COVER_EXTENSIONS)
    for directory in directories:
        directory = util.bytestring_path(directory)
        try:
            entries = sorted(os.listdir(directory))
        except OSError:
            continue
        found: dict[bytes, PathBytes] = {}
        for entry in entries:
            stem, ext = os.path.splitext(entry)
            full = os.path.join(directory, entry)
            if ext.lower() in extensions and os.path.isfile(full):
                found.setdefault(stem.lower(), full)
        for name in names:
            if name in found:
                return found[name]
    return None


# Import.


def _read(
    lib: library.Library,
    path: PathBytes,
    result: InPlaceResult,
    seen: set[PathBytes],
) -> tuple[library.Item | None, library.Item | None]:
    """Return `(new, known)` for the file: the item read from it, or the item
    the library already has for it. Neither if it is no music or if this run
    already read the file through another path (symlinked folders).
    """
    real = os.path.realpath(path)
    if real in seen:
        return None, None
    seen.add(real)
    for spelling in lib.path_spellings(path):
        if known := lib.items(PathQuery("path", spelling)).get():
            return None, known
    try:
        return library.Item.from_path(path), None
    except library.ReadError as exc:
        if not isinstance(exc.reason, mediafile.FileTypeError):
            log.warning(
                "cannot read {}: {}", util.displayable_path(path), exc.reason
            )
            result.unreadable += 1
        return None, None


def _sync_mtime(items: Iterable[library.Item]) -> None:
    """Record that the database matches the files as far as `update` goes.

    A changed field resets `mtime`, which makes `beet update` read the file
    again and replace the values filled in from names with its empty tags.
    """
    for item in items:
        item.mtime = item.current_mtime()


def _describe(items: Sequence[library.Item], album: bool) -> str:
    first = items[0]
    if not album:
        return f"{first.artist or '?'} - {first.title or '?'}"
    year = f" ({first.year})" if first.year else ""
    return (
        f"{first.albumartist or '?'} - {first.album or '?'}{year}: "
        f"{len(items)} tracks"
    )


def import_in_place(
    lib: library.Library,
    paths: Sequence[PathBytes],
    *,
    pretend: bool = False,
    singletons: bool = False,
    flat: bool = False,
    progress: Callable[[str], None] | None = None,
) -> InPlaceResult:
    """Add the music found in `paths` to `lib` where it is.

    Files that the library knows are skipped, so running this again only adds
    new files. No file is changed. `progress` is called with a short text
    about what is going on, as a big collection takes a while.
    """
    result = InPlaceResult()
    note = progress or (lambda _: None)
    # Real paths of the files read so far: a symlinked folder shows them again.
    read: set[PathBytes] = set()
    seen: set[tuple[str, str]] = set()
    db_writes = not pretend

    for toppath in paths:
        top = util.normpath(toppath)
        if ArchiveImportTask.is_archive(util.syspath(top)):
            log.warning(
                "{} is an archive, which cannot be imported in place",
                util.displayable_path(top),
            )
            continue
        note(f"Looking for music in {util.displayable_path(top)}")
        groups = _groups(top, flat)
        group_dirs = [
            os.path.commonpath([os.path.dirname(p) for p in ps]) if ps else b""
            for _, ps in groups
        ]

        # Folders with groups that are nested two levels or more below them.
        collections = {
            a for g in group_dirs for a in _ancestors(os.path.dirname(g))
        }

        for n, ((dirs, files), folder) in enumerate(
            zip(groups, group_dirs, strict=True), 1
        ):
            note(
                f"Reading [{n}/{len(groups)}] "
                f"{util.displayable_path(os.path.basename(folder))}"
            )
            items: list[library.Item] = []
            known: list[library.Item] = []
            for path in files:
                new, old = _read(lib, path, result, read)
                if new:
                    items.append(new)
                elif old:
                    known.append(old)
            result.known += len(known)
            if not items:
                continue

            # Loose tracks next to album folders belong to an artist folder.
            artist_dir = (
                not flat
                and folder != top
                and any(
                    other != folder
                    and other.startswith(folder + os.sep.encode())
                    for other in group_dirs
                )
            )
            as_album = not singletons and not artist_dir
            fill_missing_tags(
                items,
                top,
                as_album=as_album,
                artist_dir=artist_dir,
                collection=os.path.dirname(folder) in collections,
            )
            for item in items:
                item[UNVERIFIED] = True
            _sync_mtime(items)

            if as_album:
                _add_album(lib, items, known, dirs, result, seen, db_writes)
            else:
                result.singletons += len(items)
                result.tracks += len(items)
                for item in items:
                    result.lines.append(_describe([item], False))
                    if db_writes:
                        lib.add(item)

    return result


def _ancestors(path: PathBytes) -> Iterable[PathBytes]:
    """Yield the proper ancestors of the directory `path`."""
    parent = os.path.dirname(path)
    while parent and parent != path:
        yield parent
        path, parent = parent, os.path.dirname(parent)


def _groups(
    top: PathBytes, flat: bool
) -> list[tuple[list[PathBytes], list[PathBytes]]]:
    """Return `(directories, files)` pairs, one for each album found."""
    if not os.path.isdir(util.syspath(top)):
        return [([top], [top])]
    groups = [(list(d), list(p)) for d, p in albums_in_dir(top)]
    if flat:
        return [([top], [p for _, ps in groups for p in ps])]
    return groups


def _add_album(
    lib: library.Library,
    items: list[library.Item],
    known: list[library.Item],
    dirs: list[PathBytes],
    result: InPlaceResult,
    seen: set[tuple[str, str]],
    db_writes: bool,
) -> None:
    result.tracks += len(items)
    album_ids = {k.album_id for k in known if k.album_id}
    existing = lib.get_album(album_ids.pop()) if len(album_ids) == 1 else None

    if existing:
        # New files in a folder of an album that the library already has.
        result.joined += len(items)
        result.lines.append(f"{len(items)} tracks added to {existing}")
        if db_writes:
            keys = [k for k in library.Album.item_keys if k in existing]
            with lib.transaction():
                for item in items:
                    item.update({k: existing[k] for k in keys})
                    item.album_id = existing.id
                _sync_mtime(items)
                for item in items:
                    lib.add(item)
        return

    first = items[0]
    key = (first.albumartist, first.album)
    result.albums += 1
    result.lines.append(_describe(items, True))
    if first.album and (
        key in seen
        or lib.albums(
            AndQuery(
                [
                    MatchQuery("albumartist", first.albumartist),
                    MatchQuery("album", first.album),
                ]
            )
        ).get()
    ):
        result.duplicates.append(_describe(items, True))
    seen.add(key)

    cover = find_cover(
        [*dirs, os.path.commonpath([os.path.dirname(i.path) for i in items])]
    )
    if cover:
        result.covers += 1
    if db_writes:
        with lib.transaction():
            album = lib.add_album(items)
            album[UNVERIFIED] = True
            if cover:
                album.artpath = cover
            album.store(inherit=False)
