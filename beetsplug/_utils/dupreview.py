"""Interactive review of duplicate groups for the ``duplicates`` plugin."""

from __future__ import annotations

import hashlib
import os
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from itertools import combinations
from typing import TYPE_CHECKING

from beets import ui, util
from beets.util.units import human_bytes

if TYPE_CHECKING:
    from collections.abc import Sequence

    from beets.library import Item, Library

# The flexible attribute that remembers that a group was kept on purpose. It
# holds a signature of the group: when items join or leave it, it no longer
# matches and the group is shown again.
KEPT_FIELD = "dup_kept"

LOSSLESS_FORMATS = {
    "FLAC",
    "ALAC",
    "WAV",
    "AIFF",
    "APE",
    "WAVPACK",
    "WV",
    "TTA",
    "DSF",
    "DSD",
    "PCM",
}

# Columns of the table: title and value of an item.
COLUMNS = ("album", "year", "format", "bitrate", "rate/depth", "length", "size")


def file_exists(item: Item) -> bool:
    return os.path.exists(item.path)


def file_size(item: Item) -> int:
    """Size of the file in bytes, 0 when it is missing."""
    return os.path.getsize(item.path) if file_exists(item) else 0


def quality_key(item: Item) -> tuple[int, int, int, int, int]:
    """Sort key: lossless first, then bit depth, sample rate and bitrate."""
    return (
        int((item.format or "").upper() in LOSSLESS_FORMATS),
        item.bitdepth or 0,
        item.samplerate or 0,
        item.bitrate or 0,
        file_size(item),
    )


def best_item(items: Sequence[Item]) -> Item | None:
    """Return the item with the best quality among those whose file exists."""
    existing = [i for i in items if file_exists(i)]
    return max(existing, key=quality_key) if existing else None


def sort_group(items: Sequence[Item]) -> list[Item]:
    """Best quality first, items with a missing file last."""
    return sorted(
        items, key=lambda i: (file_exists(i), quality_key(i)), reverse=True
    )


def signature(items: Sequence[Item], keys: Sequence[str]) -> str:
    """Identify a group by its keys and the IDs of its items."""
    ids = ",".join(str(i) for i in sorted(i.id or 0 for i in items))
    return hashlib.sha1(f"{'|'.join(keys)}:{ids}".encode()).hexdigest()[:16]


def is_kept(items: Sequence[Item], sig: str) -> bool:
    return all(i.get(KEPT_FIELD) == sig for i in items)


def _same_release(a: Item, b: Item) -> bool:
    if a.album_id is not None and a.album_id == b.album_id:
        return True
    if a.mb_albumid and a.mb_albumid == b.mb_albumid:
        return True
    if a.mb_albumid or b.mb_albumid:
        return False
    names = (a.album or "").casefold(), (a.albumartist or "").casefold()
    return bool(names[0]) and names == (
        (b.album or "").casefold(),
        (b.albumartist or "").casefold(),
    )


# Kinds of verdict. Editions (a deluxe next to the standard release) are
# neither clearly redundant nor clearly legitimate: the user decides.
REDUNDANT = "redundant"
EDITIONS = "editions"
LEGITIMATE = "legitimate"


def verdict(items: Sequence[Item]) -> tuple[str, str]:
    """Judge a group: return its kind (`REDUNDANT`, `EDITIONS` or
    `LEGITIMATE`) and why.
    """
    for a, b in combinations(items, 2):
        if os.path.dirname(a.path) == os.path.dirname(b.path):
            return REDUNDANT, "same folder"
        if _same_release(a, b):
            return REDUNDANT, "same release twice"

    types = {(i.albumtype or "").lower() for i in items} - {""}
    if any(
        i.get("comp") or "compilation" in (i.get("albumtypes") or [])
        for i in items
    ):
        return LEGITIMATE, "same recording on a compilation"
    if len(types) > 1:
        names = [
            "an EP" if t == "ep" else f"{'an' if t[0] in 'aeiou' else 'a'} {t}"
            for t in sorted(types)
        ]
        return LEGITIMATE, f"same recording on {' and '.join(names)}"
    groups = {i.mb_releasegroupid for i in items if i.mb_releasegroupid}
    if len(groups) > 1:
        return LEGITIMATE, "same recording in different release groups"
    if len(groups) == 1 and all(i.mb_releasegroupid for i in items):
        return EDITIONS, "different releases of the same release group"
    return LEGITIMATE, "appears on different albums"


def _cells(item: Item) -> list[str]:
    exists = file_exists(item)
    rate = (f"{item.samplerate / 1000:g} kHz" if item.samplerate else "?") + (
        f" / {item.bitdepth}-bit" if item.bitdepth else ""
    )
    mins, secs = divmod(int(item.length or 0), 60)
    return [
        item.album or "",
        str(item.year or ""),
        item.format or "",
        f"{int((item.bitrate or 0) / 1000)} kbps",
        rate,
        f"{mins}:{secs:02d}",
        human_bytes(file_size(item)) if exists else "-",
    ]


def render_group(items: Sequence[Item], best: Item | None) -> list[str]:
    """Return the table lines for a group, best item marked with ``*``.

    Values that differ between the items are highlighted.
    """
    rows = [_cells(i) for i in items]
    widths = [
        max(len(c), *(len(r[n]) for r in rows)) for n, c in enumerate(COLUMNS)
    ]
    differs = [len({r[n] for r in rows}) > 1 for n in range(len(COLUMNS))]
    lines = [
        (
            "     "
            + "  ".join(
                c.ljust(w) for c, w in zip(COLUMNS, widths, strict=True)
            )
        ).rstrip()
    ]
    for n, (item, row) in enumerate(zip(items, rows, strict=True), 1):
        if not file_exists(item):
            mark = ui.colorize("text_error", "!")
        elif item is best:
            mark = ui.colorize("text_success", "*")
        else:
            mark = " "
        cells = [
            ui.colorize("text_highlight", cell.ljust(w))
            if diff
            else cell.ljust(w)
            for cell, w, diff in zip(row, widths, differs, strict=True)
        ]
        lines.append(f"{n:>2} {mark}  " + "  ".join(cells))
        path = util.displayable_path(item.path)
        lines.append(
            "      "
            + (
                ui.colorize("text_error", f"MISSING FILE: {path}")
                if not file_exists(item)
                else path
            )
        )
    return lines


def album_warnings(lib: Library, removed: Sequence[Item]) -> list[str]:
    """Say which albums lose tracks, and which are left incomplete."""
    gone_by_album: dict[int, set[int]] = defaultdict(set)
    for item in removed:
        if item.album_id is not None:
            gone_by_album[item.album_id].add(item.id or 0)
    warnings = []
    for album_id, gone in gone_by_album.items():
        if not (album := lib.get_album(album_id)):
            continue
        label = f"{album.albumartist} - {album.album}"
        remaining = [i for i in album.items() if i.id not in gone]
        if not remaining:
            warnings.append(f"'{label}' would be left without tracks")
            continue
        totals: dict[int, int] = defaultdict(int)
        for item in album.items():
            disc = item.disc or 1
            totals[disc] = max(totals[disc], item.tracktotal or 0)
        expected = sum(totals.values())
        if len(remaining) < expected:
            warnings.append(
                f"'{label}' would be incomplete: "
                f"{len(remaining)} of {expected} tracks"
            )
    return warnings


def parse_selection(text: str, count: int) -> list[int] | None:
    """Parse "1,3" into zero-based indexes. None if invalid or empty."""
    try:
        picked = sorted({int(p) for p in text.replace(",", " ").split()})
    except ValueError:
        return None
    if not picked or picked[0] < 1 or picked[-1] > count:
        return None
    return [p - 1 for p in picked]


def check_removal(keep: Sequence[Item], remove: Sequence[Item]) -> str | None:
    """Return the reason why this removal is not allowed, if any."""
    if not keep:
        return "at least one item must be kept"
    if any(file_exists(i) for i in remove) and not any(
        file_exists(i) for i in keep
    ):
        return "the kept items have no file on disk: the last copy is kept"
    return None


@dataclass
class Review:
    lib: Library
    keys: list[str]
    only_redundant: bool = False
    interactive: bool = field(default_factory=lambda: _is_tty())
    stats: dict[str, int] = field(default_factory=lambda: defaultdict(int))

    def run(self, groups: Sequence[Sequence[Item]]) -> None:
        todo = []
        for group in groups:
            ordered = sort_group(group)
            sig = signature(ordered, self.keys)
            kind, reason = verdict(ordered)
            if is_kept(ordered, sig):
                self.stats["hidden (kept earlier)"] += 1
            elif self.only_redundant and kind != REDUNDANT:
                self.stats[f"hidden ({kind})"] += 1
            else:
                todo.append((ordered, sig, kind, reason))

        try:
            for n, (items, sig, kind, reason) in enumerate(todo, 1):
                self.show(n, len(todo), items, kind, reason)
                if self.interactive and not self.ask(items, sig):
                    break
        except KeyboardInterrupt:
            ui.print_("\nInterrupted.")
        if not todo:
            ui.print_("No duplicate groups to review.")
        self.summary(len(todo))

    def show(
        self,
        n: int,
        total: int,
        items: Sequence[Item],
        kind: str,
        reason: str,
    ) -> None:
        first = items[0]
        ui.print_(
            f"\n[{n}/{total}] {first.artist} - {first.title}"
            f" ({len(items)} copies)"
        )
        if kind == REDUNDANT:
            ui.print_(ui.colorize("text_warning", f"Looks redundant: {reason}"))
        elif kind == EDITIONS:
            ui.print_(
                ui.colorize("text_highlight", f"Different editions: {reason}")
            )
        else:
            ui.print_(
                ui.colorize("text_success", f"Looks legitimate: {reason}")
            )
        for line in render_group(items, best_item(items)):
            ui.print_(line)

    def ask(self, items: Sequence[Item], sig: str) -> bool:
        """Prompt for an action. Return False to stop the review."""
        while True:
            choice = ui.input_options(
                ("Keep all", "Remove others", "Delete others", "Skip", "Quit"),
                default="k",
            )
            if choice == "k":
                for item in items:
                    item[KEPT_FIELD] = sig
                    item.store()
                self.stats["kept"] += 1
                return True
            if choice == "s":
                self.stats["skipped"] += 1
                return True
            if choice == "q":
                return False
            if self.remove(items, delete=choice == "d"):
                return True

    def remove(self, items: Sequence[Item], *, delete: bool) -> bool:
        """Remove (and maybe delete) all items but the chosen ones.

        Return whether something was done; False returns to the menu.
        """
        best = best_item(items)
        default = str(items.index(best) + 1) if best else "1"
        text = ui.input_(f"Keep which? (numbers, default {default}):")
        selection = parse_selection(text.strip() or default, len(items))
        if selection is None:
            ui.print_("Not a valid selection.")
            return False
        keep = [items[i] for i in selection]
        gone = [i for i in items if i not in keep]
        if not gone:
            ui.print_("Nothing to remove.")
            return False
        if reason := check_removal(keep, gone):
            ui.print_(f"Refused: {reason}.")
            return False

        verb = (
            "DELETE from library and disk" if delete else "Remove from library"
        )
        ui.print_("Keep:")
        for item in keep:
            ui.print_(f"  {util.displayable_path(item.path)}")
        ui.print_(f"{verb} (files are {'deleted' if delete else 'kept'}):")
        for item in gone:
            ui.print_(f"  {util.displayable_path(item.path)}")
        for warning in album_warnings(self.lib, gone):
            ui.print_(ui.colorize("text_warning", f"Warning: {warning}"))
        if (
            ui.input_options(
                ("No", "Yes"), default="n", prompt=f"{verb}? [y/N]"
            )
            != "y"
        ):
            ui.print_("Cancelled.")
            return False

        # Another entry may use the same file; deleting it would take the
        # file of the copy that stays.
        gone_ids = {i.id for i in gone}
        in_use = {i.path for i in self.lib.items() if i.id not in gone_ids}
        in_use |= {os.path.realpath(i.path) for i in keep}
        if delete:
            self._spare_shared_art(gone)
        for item in gone:
            shared = delete and (
                item.path in in_use or os.path.realpath(item.path) in in_use
            )
            if shared:
                ui.print_(
                    "Keeping the file, a kept track uses it: "
                    f"{util.displayable_path(item.path)}"
                )
            try:
                item.remove(delete=delete and not shared)
            except (OSError, util.HumanReadableError) as exc:
                ui.print_(
                    f"Could not remove {util.displayable_path(item.path)}: {exc}"
                )
                self.stats["errors"] += 1
                continue
            self.stats["deleted" if delete else "removed"] += 1
        return True

    def _spare_shared_art(self, gone: Sequence[Item]) -> None:
        """Forget the cover of albums that are about to be emptied when
        another album uses the same cover file: removing an album deletes
        its cover.
        """
        gone_ids = {i.id for i in gone}
        albums = {
            a.id: a
            for i in gone
            if i.album_id is not None and (a := self.lib.get_album(i.album_id))
        }
        emptied = [
            a
            for a in albums.values()
            if a.artpath and all(i.id in gone_ids for i in a.items())
        ]
        if not emptied:
            return
        others = {
            a.artpath
            for a in self.lib.albums()
            if a.artpath and a.id not in {e.id for e in emptied}
        }
        for album in emptied:
            if album.artpath in others:
                album.artpath = None
                album.store(fields=["artpath"], inherit=False)

    def summary(self, shown: int) -> None:
        parts = [f"{shown} groups shown"]
        parts += [f"{v} {k}" for k, v in self.stats.items()]
        ui.print_(", ".join(parts) + ".")
        if not self.interactive and shown:
            ui.print_(
                "Not a terminal: nothing was changed. Run it in one to act."
            )


def _is_tty() -> bool:
    return bool(
        getattr(sys.stdin, "isatty", bool)()
        and getattr(sys.stdout, "isatty", bool)()
    )
