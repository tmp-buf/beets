"""Read-only library audit: ``beet doctor``."""

from __future__ import annotations

import os
from collections import defaultdict
from typing import TYPE_CHECKING

from beets import config, ui
from beets.plugins import BeetsPlugin
from beets.util import displayable_path, syspath

if TYPE_CHECKING:
    import optparse

    from beets.library import Library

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


def scan_directory(lib: Library) -> tuple[list[str], list[str]]:
    """Walk the library directory once and return (folders holding audio
    files the library doesn't know, sibling folders differing only by case).
    """
    known = {item.path for item in lib.items()}
    untracked, case_dupes = [], []
    for root, dirs, files in os.walk(os.fsencode(lib.directory)):
        dirs.sort()
        by_key: dict[str, list[bytes]] = defaultdict(list)
        for d in dirs:
            by_key[os.fsdecode(d).casefold()].append(d)
        case_dupes += [
            " | ".join(displayable_path(os.path.join(root, d)) for d in group)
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
            untracked.append(f"{displayable_path(root)} ({len(stray)} files)")
    return untracked, case_dupes


class DoctorPlugin(BeetsPlugin):
    def commands(self) -> list[ui.Subcommand]:
        cmd = ui.Subcommand(
            "doctor", help="audit the library for common problems"
        )
        cmd.func = self.audit
        return [cmd]

    def audit(
        self, lib: Library, opts: optparse.Values, args: list[str]
    ) -> None:
        untracked, case_dupes = scan_directory(lib)
        checks = [
            ("Incomplete albums", incomplete_albums(lib)),
            ("Albums without cover art", albums_missing_art(lib)),
            ("Albums without original year", albums_missing_original_year(lib)),
            ("Folders with audio not in the library", untracked),
            ("Folders differing only by case", case_dupes),
        ]
        for title, found in checks:
            if not found:
                ui.print_(ui.colorize("text_success", f"✓ {title}: none"))
                continue
            ui.print_(ui.colorize("text_warning", f"! {title} ({len(found)})"))
            for line in found:
                ui.print_(f"    {line}")
