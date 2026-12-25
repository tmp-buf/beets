"""Library audit: ``beet doctor`` (read-only), ``beet doctor --fix``."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import mutagen
from mutagen.oggopus import OggOpusInfo

from beets import config, metadata_plugins, plugins, ui
from beets.exceptions import UserError
from beets.library import relocate
from beets.plugins import BeetsPlugin
from beets.util import displayable_path, syspath
from beets.util.units import human_seconds_short

if TYPE_CHECKING:
    import optparse
    from collections.abc import Callable

    from beets.library import Album, Item, Library

AUDIO_EXTENSIONS = {
    b".aac", b".aif", b".aiff", b".alac", b".ape", b".dsf", b".flac",
    b".m4a", b".mp3", b".mpc", b".ogg", b".opus", b".wav", b".wma", b".wv",
}  # fmt: skip


def incomplete_albums(lib: Library) -> list[str]:
    """Albums with fewer items than their track totals announce."""
    count: dict[int, int] = defaultdict(int)
    per_disc: dict[int, dict[int, int]] = defaultdict(dict)
    for item in lib.items("album_id+"):
        if item.album_id is None:
            continue
        count[item.album_id] += 1
        discs = per_disc[item.album_id]
        discs[item.disc] = max(discs.get(item.disc, 0), item.tracktotal or 0)
    per_disc_numbering = config["per_disc_numbering"].get(bool)
    found = []
    for album in lib.albums():
        assert album.id is not None
        discs = per_disc.get(album.id, {})
        if per_disc_numbering:
            expected = sum(discs.values())
        else:
            expected = max(discs.values(), default=0)
        if expected and count[album.id] < expected:
            found.append(f"{album} ({count[album.id]}/{expected} tracks)")
    return found


def albums_missing_art(lib: Library) -> list[str]:
    return [
        str(a)
        for a in lib.albums()
        if not a.artpath or not os.path.exists(syspath(a.artpath))
    ]


def albums_missing_original_year(lib: Library) -> list[str]:
    return [str(a) for a in lib.albums() if not a.original_year]


def _scan(lib: Library) -> tuple[list[tuple[bytes, int]], list[list[bytes]]]:
    """Walk the library directory once. Return (folders holding audio files
    the library doesn't know with their file count, groups of sibling folders
    differing only by case).
    """
    known = {item.path for item in lib.items()}
    untracked, case_dupes = [], []
    for root, dirs, files in os.walk(os.fsencode(lib.directory)):
        dirs.sort()
        by_key: dict[str, list[bytes]] = defaultdict(list)
        for d in dirs:
            by_key[os.fsdecode(d).casefold()].append(d)
        case_dupes += [
            [os.path.join(root, d) for d in group]
            for group in by_key.values()
            if len(group) > 1
        ]
        stray = [
            f
            for f in files
            if os.path.splitext(f)[1].lower() in AUDIO_EXTENSIONS
            and os.path.join(root, f) not in known
        ]
        if stray:
            untracked.append((root, len(stray)))
    return untracked, case_dupes


def scan_directory(lib: Library) -> tuple[list[str], list[str]]:
    """Like `_scan`, but formatted for display."""
    untracked, case_dupes = _scan(lib)
    return (
        [f"{displayable_path(r)} ({n} files)" for r, n in untracked],
        [" | ".join(displayable_path(p) for p in g) for g in case_dupes],
    )


def missing_files(lib: Library) -> tuple[list[Item], dict[bytes, list[Item]]]:
    """Items whose file is gone, and items below an absent root."""
    return relocate.find_missing(lib, lib.items())


def _folder_lines(items: list[Item]) -> list[str]:
    folders: dict[bytes, int] = defaultdict(int)
    for item in items:
        folders[os.path.dirname(item.path)] += 1
    return [
        f"{displayable_path(d)} ({n} files)" for d, n in sorted(folders.items())
    ]


@dataclass
class LengthDiff:
    item: Item
    expected: float
    actual: float

    @property
    def diff(self) -> float:
        return self.actual - self.expected

    def __str__(self) -> str:
        return (
            f"{self.item.artist} - {self.item.title}: "
            f"matched {human_seconds_short(self.expected)}, "
            f"file {human_seconds_short(self.actual)} "
            f"({self.diff:+.0f}s)  {displayable_path(self.item.path)}"
        )


def _audio_length(item: Item) -> float | None:
    """The length of the audio file, read without parsing tags or art."""
    path = syspath(item.path)
    try:
        if os.path.splitext(item.path)[1].lower() == b".opus":
            with open(path, "rb") as fh:
                info = OggOpusInfo(fh)
                info._post_tags(fh)  # reads the last page: the length
                if info.length:
                    return float(info.length)
        # mutagen directly: MediaFile parses every tag and is 5x slower.
        return float(mutagen.File(path).info.length or 0)
    except Exception:
        return None


def length_differences(
    lib: Library, threshold: float, items: list[Item] | None = None
) -> list[LengthDiff]:
    """Matched items whose audio length is `threshold` seconds off.

    The reference is ``matched_length`` or, for older items, the stored
    ``length``, which then holds the matched source's length. Items that
    were never matched cannot differ and are skipped without opening files.
    """
    if items is None:
        items = list(lib.items())
    todo = [
        i
        for i in items
        if i.path
        and (
            i.get("matched_length", with_album=False)
            or (
                i.length
                and (i.mb_trackid or i.get("data_source", with_album=False))
            )
        )
    ]
    with ThreadPoolExecutor(max_workers=8) as pool:
        lengths = list(pool.map(_audio_length, todo))
    found = []
    for item, actual in zip(todo, lengths):
        if not actual:
            continue
        expected = item.get("matched_length", with_album=False) or item.length
        if abs(actual - expected) > threshold:
            found.append(LengthDiff(item, expected, actual))
    found.sort(key=lambda d: -abs(d.diff))
    return found


# Fixes.


def _confirm(opts: optparse.Values, prompt: str) -> bool:
    """Ask before a change. `--yes` skips the question; without a terminal
    nothing is changed.
    """
    if opts.yes:
        return True
    if not relocate.interactive():
        ui.print_("  Not a terminal: nothing changed. Use -y to apply.")
        return False
    return ui.input_yn(f"  {prompt} (y/n)?", True)


def _folder_size(lib: Library, folder: bytes) -> int:
    prefix = folder + os.sep.encode()
    return sum(1 for i in lib.items() if i.path.startswith(prefix))


@dataclass
class FolderMerge:
    target: bytes
    source: bytes
    moves: list[tuple[bytes, bytes]]
    conflicts: list[bytes]


def plan_folder_merge(lib: Library, group: list[bytes]) -> list[FolderMerge]:
    """Plan merging sibling folders that differ only by case into one.

    The folder holding most library items wins. Files whose destination
    exists are conflicts and are never touched.
    """
    sizes = {p: _folder_size(lib, p) for p in group}
    target = min(
        group,
        key=lambda p: (
            -sizes[p],
            os.fsdecode(os.path.basename(p)).isupper(),
            os.fsdecode(p),
        ),
    )
    merges = []
    for source in group:
        if source == target or _same_dir(source, target):
            continue
        moves, conflicts = [], []
        for root, _dirs, files in os.walk(source):
            rel = os.path.relpath(root, source)
            for name in files:
                src = os.path.join(root, name)
                dest = os.path.normpath(os.path.join(target, rel, name))
                if _same_file(src, dest):
                    continue
                if os.path.lexists(dest):
                    conflicts.append(src)
                else:
                    moves.append((src, dest))
        merges.append(FolderMerge(target, source, moves, conflicts))
    return merges


def _same_dir(a: bytes, b: bytes) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _same_file(a: bytes, b: bytes) -> bool:
    return os.path.lexists(b) and _same_dir(a, b)


def apply_folder_merge(lib: Library, merge: FolderMerge) -> dict[bytes, bytes]:
    """Move files without overwriting; update paths. Return what moved."""
    moved: dict[bytes, bytes] = {}
    for src, dest in merge.moves:
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if os.path.lexists(dest):  # appeared in the meantime
            merge.conflicts.append(src)
            continue
        os.rename(src, dest)
        moved[src] = dest
    for root, _dirs, _files in os.walk(merge.source, topdown=False):
        with suppress(OSError):
            os.rmdir(root)  # only succeeds when empty
    if moved:
        with lib.transaction():
            for item in lib.items():
                if item.path in moved:
                    item.path = moved[item.path]
                    item.store(fields=["path"])
            for album in lib.albums():
                if album.artpath in moved:
                    album.artpath = moved[album.artpath]
                    album.store(fields=["artpath"], inherit=False)
    return moved


def fix_missing(lib: Library, opts: optparse.Values, data: Any) -> None:
    from beets.ui.commands.relocate import run_relocate

    missing, _unreachable = data
    if missing:
        run_relocate(lib, missing, opts.search or (), yes=opts.yes)


def fix_art(lib: Library, opts: optparse.Values, albums: list[Album]) -> None:
    fetchart = next(
        (p for p in plugins.find_plugins() if p.name == "fetchart"), None
    )
    if fetchart is None:
        ui.print_("  Enable the fetchart plugin to fetch missing covers.")
        return
    if _confirm(opts, f"Fetch covers for {len(albums)} albums"):
        fetchart.batch_fetch_art(lib, albums, force=False, quiet=False)  # type: ignore[attr-defined]


def fix_year(lib: Library, opts: optparse.Values, albums: list[Album]) -> None:
    """Look the releases up (like mbsync) and set the original year."""
    changes: list[tuple[Album, Any]] = []
    for album in albums:
        mbid = album.mb_albumid
        if not mbid:
            continue
        source = album.get("data_source") or "MusicBrainz"
        info = metadata_plugins.album_for_id(mbid, source)
        if info and info.get("original_year"):
            changes.append((album, info))
    skipped = len(albums) - len(changes)
    for album, info in changes:
        ui.print_(f"  {album}: original_year -> {info.original_year}")
    if skipped:
        ui.print_(
            f"  {skipped} albums have no release ID or no year there. "
            "Re-match them with `beet import -L album_id:ID` or set the "
            "year with `beet modify -a original_year=YYYY`."
        )
    if not changes or not _confirm(opts, f"Set {len(changes)} original years"):
        return
    for album, info in changes:
        for key in ("original_year", "original_month", "original_day"):
            if info.get(key) is not None:
                album[key] = info[key]
        album.store()
        if ui.should_write():
            for item in album.items():
                item.try_write()


def import_command(diff: LengthDiff) -> list[str]:
    item = diff.item
    query = f"album_id:{item.album_id}" if item.album_id else f"id:{item.id}"
    return ["import", "-L", query]


def fix_lengths(
    lib: Library, opts: optparse.Values, diffs: list[LengthDiff]
) -> None:
    commands: list[list[str]] = []
    for diff in diffs:
        cmd = import_command(diff)
        if cmd not in commands:
            commands.append(cmd)
    ui.print_("  Re-match these with:")
    for cmd in commands:
        ui.print_(f"    beet {shlex.join(cmd)}")
    if opts.yes or not relocate.interactive():
        return  # never starts interactive imports unasked
    if not ui.input_yn(f"  Run these {len(commands)} imports now (y/n)?", True):
        return
    base = [
        sys.executable,
        "-m",
        "beets",
        "-l",
        os.fsdecode(lib.path),
        "-d",
        os.fsdecode(lib.directory),
    ]
    for cmd in commands:
        subprocess.run([*base, *cmd], check=False)


def fix_untracked(
    lib: Library, opts: optparse.Values, data: list[tuple[bytes, int]]
) -> None:
    ui.print_("  Import them with:")
    for folder, _n in data:
        ui.print_(f"    beet import {shlex.quote(os.fsdecode(folder))}")


def fix_case(
    lib: Library, opts: optparse.Values, groups: list[list[bytes]]
) -> None:
    merges = [m for g in groups for m in plan_folder_merge(lib, g)]
    if not merges:
        return
    for m in merges:
        ui.print_(
            f"  {displayable_path(m.source)} -> {displayable_path(m.target)}: "
            f"{len(m.moves)} files to move, {len(m.conflicts)} conflicts "
            "left in place"
        )
    if not _confirm(opts, f"Merge {len(merges)} folders"):
        return
    relocate.backup_database(lib)
    reported: set[bytes] = set()
    # A merge moves folders that other groups were planned in (nested case
    # variants), so every group is planned again right before it is applied
    # and the library is rescanned for variants the merges brought together.
    for _round in range(5):
        moved_any = False
        for group in groups:
            if not all(os.path.isdir(p) for p in group):
                continue
            for m in plan_folder_merge(lib, group):
                moved_any |= bool(apply_folder_merge(lib, m))
                for left in m.conflicts:
                    if left in reported:
                        continue
                    reported.add(left)
                    ui.print_(
                        ui.colorize(
                            "text_warning",
                            "  not merged, target exists: "
                            f"{displayable_path(left)}",
                        )
                    )
        if not moved_any:
            break
        groups = _scan(lib)[1]


# Checks.


@dataclass
class Check:
    name: str
    title: str
    collect: Callable[[Library, optparse.Values, dict[str, Any]], Any]
    lines: Callable[[Any], list[str]]
    fix: Callable[[Library, optparse.Values, Any], None] | None = None
    note: str = ""


def _scan_cached(lib: Library, cache: dict[str, Any]) -> Any:
    if "scan" not in cache:
        cache["scan"] = _scan(lib)
    return cache["scan"]


def _threshold(opts: optparse.Values) -> float:
    if opts.length_threshold is not None:
        return float(opts.length_threshold)
    return float(config["doctor"]["length_threshold"].get(float))


CHECKS = [
    Check(
        "missing",
        "Items whose file is missing",
        lambda lib, opts, c: missing_files(lib),
        lambda d: (
            _folder_lines(d[0])
            + [
                f"{displayable_path(r)} is not available: {len(v)} items "
                "skipped (drive not mounted?)"
                for r, v in d[1].items()
            ]
        ),
        fix_missing,
        "`beet relocate` can find moved or renamed files.",
    ),
    Check(
        "incomplete",
        "Incomplete albums",
        lambda lib, opts, c: incomplete_albums(lib),
        lambda d: d,
    ),
    Check(
        "art",
        "Albums without cover art",
        lambda lib, opts, c: [
            a
            for a in lib.albums()
            if not a.artpath or not os.path.exists(syspath(a.artpath))
        ],
        lambda d: [str(a) for a in d],
        fix_art,
    ),
    Check(
        "year",
        "Albums without original year",
        lambda lib, opts, c: [a for a in lib.albums() if not a.original_year],
        lambda d: [str(a) for a in d],
        fix_year,
    ),
    Check(
        "untracked",
        "Folders with audio not in the library",
        lambda lib, opts, c: _scan_cached(lib, c)[0],
        lambda d: [f"{displayable_path(r)} ({n} files)" for r, n in d],
        fix_untracked,
    ),
    Check(
        "case",
        "Folders differing only by case",
        lambda lib, opts, c: _scan_cached(lib, c)[1],
        lambda d: [" | ".join(displayable_path(p) for p in g) for g in d],
        fix_case,
    ),
    Check(
        "lengths",
        "Tracks whose length differs from the matched one",
        lambda lib, opts, c: length_differences(lib, _threshold(opts)),
        lambda d: [str(x) for x in d],
        fix_lengths,
        "These may be hidden tracks or another version of the track.",
    ),
]
ALIASES = {
    "length": "lengths",
    "covers": "art",
    "cover": "art",
    "years": "year",
    "folders": "untracked",
    "missing-files": "missing",
}


def select_checks(names: list[str]) -> list[Check]:
    if not names:
        return CHECKS
    wanted = {ALIASES.get(n, n) for n in names}
    known = {c.name for c in CHECKS}
    if unknown := sorted(wanted - known):
        raise UserError(
            f"unknown check: {', '.join(unknown)}. "
            f"Choose from: {', '.join(c.name for c in CHECKS)}"
        )
    return [c for c in CHECKS if c.name in wanted]


class DoctorPlugin(BeetsPlugin):
    def __init__(self) -> None:
        super().__init__()
        self.config.add({"length_threshold": 10})

    def commands(self) -> list[ui.Subcommand]:
        cmd = ui.Subcommand(
            "doctor", help="audit the library for common problems"
        )
        cmd.parser.usage = "%prog [options] [CHECK...]"
        cmd.parser.add_option(
            "--fix",
            action="store_true",
            help="offer to fix problems, with a preview and a prompt",
        )
        cmd.parser.add_option(
            "-y", "--yes", action="store_true", help="apply fixes unasked"
        )
        cmd.parser.add_option(
            "--length-threshold",
            type="float",
            metavar="SECONDS",
            help="report lengths that differ by more than this (default 10)",
        )
        cmd.parser.add_option(
            "-s",
            "--search",
            action="append",
            metavar="DIR",
            help="with --fix, also look for moved files in DIR",
        )
        cmd.func = self.audit
        return [cmd]

    def audit(
        self, lib: Library, opts: optparse.Values, args: list[str]
    ) -> None:
        cache: dict[str, Any] = {}
        for check in select_checks(args):
            data = check.collect(lib, opts, cache)
            found = check.lines(data)
            if not found:
                ui.print_(ui.colorize("text_success", f"✓ {check.title}: none"))
                continue
            ui.print_(
                ui.colorize("text_warning", f"! {check.title} ({len(found)})")
            )
            for line in found:
                ui.print_(f"    {line}")
            if check.note:
                ui.print_(f"    {check.note}")
            if opts.fix and check.fix:
                check.fix(lib, opts, data)
