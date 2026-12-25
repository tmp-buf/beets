"""Fill in missing genres of library albums and singletons from MusicBrainz.

Used by the ``mbgenres`` command of the ``musicbrainz`` plugin. Only the
curated MusicBrainz genres (or user tags, see ``musicbrainz.genres_tag``) are
used, so no API key is needed.
"""

from __future__ import annotations

import time
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from beets import ui
from beets.util.id_extractors import extract_release_id
from beetsplug._utils import lookup_cache

if TYPE_CHECKING:
    import optparse
    from collections.abc import Iterable, Mapping

    from beets.library import Album, Item, Library
    from beetsplug.musicbrainz import MusicBrainzPlugin

VARIOUS_ARTISTS_ID = "89ad4ac3-39f7-470e-963a-56509c546377"

# Give up when MusicBrainz keeps failing, instead of trying every album.
MAX_CONSECUTIVE_FAILURES = 5


def ranked_genres(
    entries: Iterable[Mapping[str, Any]], min_votes: int, limit: int
) -> list[str]:
    """Return genre names ordered by their summed votes, best first.

    Names with fewer than ``min_votes`` votes are dropped, and at most
    ``limit`` names are returned (0 means no limit).
    """
    votes: Counter[str] = Counter()
    for entry in entries:
        if name := entry.get("name"):
            votes[name] += entry.get("count") or 0
    # `sorted` is stable: equal votes keep their order of appearance.
    names = [n for n, v in sorted(votes.items(), key=lambda i: -i[1])]
    names = [n for n in names if votes[n] >= min_votes]
    return names[:limit] if limit > 0 else names


def _mbid(plugin: MusicBrainzPlugin, value: Any) -> str | None:
    """Return the MBID in ``value``, or None for empty or foreign IDs.

    Discogs, Deezer and other numbers can sit in MusicBrainz fields in the
    database. They are not MBIDs and must not be sent to MusicBrainz.
    """
    if not value or not isinstance(value, str):
        return None
    return extract_release_id(plugin.data_source, value)


def _artist_mbids(plugin: MusicBrainzPlugin, *values: Any) -> list[str]:
    """Return the distinct MBIDs in ``values`` (strings or lists)."""
    ids: list[str] = []
    for value in values:
        for v in value if isinstance(value, list) else [value]:
            mbid = _mbid(plugin, v)
            if mbid and mbid != VARIOUS_ARTISTS_ID and mbid not in ids:
                ids.append(mbid)
    return ids


@dataclass
class GenreFiller:
    plugin: MusicBrainzPlugin
    lib: Library
    force: bool = False
    pretend: bool = False
    write: bool = False
    limit: int = 3
    min_votes: int = 1
    counts: Counter[str] = field(default_factory=Counter)
    _artist_cache: dict[str, list[Any] | None] = field(default_factory=dict)
    _failures: int = 0

    def _log(self, msg: str, *args: Any) -> None:
        self.plugin._log.warning(msg, *args)

    # Network.

    def _fetch(self, func: Any, mbid: str, **kwargs: Any) -> Any:
        """Call a lookup method. Return None when nothing could be fetched.

        Errors never propagate: a failed lookup must not stop the run, and
        must never lead to existing data being changed.
        """
        import requests

        from beetsplug._utils.requests import HTTPNotFoundError

        self.counts["requests"] += 1
        try:
            result = func(mbid, **kwargs)
        except HTTPNotFoundError:
            self.plugin._log.debug("{} not found on MusicBrainz", mbid)
            self._failures = 0
            return None
        except requests.RequestException as exc:
            self._failures += 1
            self.counts["lookup failed"] += 1
            self._log("MusicBrainz lookup of {} failed: {}", mbid, exc)
            return None
        self._failures = 0
        return result

    @property
    def _gave_up(self) -> bool:
        return self._failures >= MAX_CONSECUTIVE_FAILURES

    def _artist_entries(self, mbids: list[str]) -> list[Any]:
        """Return the genre entries of all the artists, cached per run."""
        entries: list[Any] = []
        api = self.plugin.mb_api
        for mbid in mbids:
            if mbid not in self._artist_cache:
                artist = self._fetch(
                    api.get_artist, mbid, includes=[self.plugin.genres_field]
                )
                self._artist_cache[mbid] = (
                    None
                    if artist is None
                    else artist.get(self.plugin.genres_field, [])
                )
            entries.extend(self._artist_cache[mbid] or [])
        return entries

    def album_genres(self, album: Album) -> tuple[list[str], str]:
        """Return the genres for the album and where they come from."""
        plugin, name = self.plugin, self.plugin.genres_field
        if mbid := _mbid(plugin, album.mb_albumid):
            release = self._fetch(
                plugin.mb_api.get_release,
                mbid,
                includes=["release-groups", name],
            )
            if release is not None:
                entries = [
                    *release.get("release_group", {}).get(name, []),
                    *release.get(name, []),
                ]
                if genres := ranked_genres(entries, self.min_votes, self.limit):
                    return genres, "release"
        if self._gave_up:
            return [], ""
        artists = _artist_mbids(
            plugin, album.get("mb_albumartistids"), album.mb_albumartistid
        )
        genres = ranked_genres(
            self._artist_entries(artists), self.min_votes, self.limit
        )
        return genres, "artist" if genres else ""

    def item_genres(self, item: Item) -> tuple[list[str], str]:
        """Return the genres for a singleton and where they come from."""
        plugin, name = self.plugin, self.plugin.genres_field
        if mbid := _mbid(plugin, item.mb_trackid):
            recording = self._fetch(
                plugin.mb_api.get_recording, mbid, includes=[name]
            )
            if recording is not None and (
                genres := ranked_genres(
                    recording.get(name, []), self.min_votes, self.limit
                )
            ):
                return genres, "recording"
        if self._gave_up:
            return [], ""
        artists = _artist_mbids(
            plugin, item.get("mb_artistids"), item.mb_artistid
        )
        genres = ranked_genres(
            self._artist_entries(artists), self.min_votes, self.limit
        )
        return genres, "artist" if genres else ""

    # Applying.

    def _sync_item(self, item: Item) -> None:
        item.try_sync(self.write, move=False)
        self.counts["items updated"] += 1

    def apply_album(self, album: Album, genres: list[str]) -> bool:
        """Set the genres on the album and on the tracks that may take them.

        Tracks that have genres of their own are kept, unless force is on and
        their genres are those of the album, which they merely inherited.
        """
        old = list(album.genres or [])
        changed_items = []
        for item in album.items():
            current = list(item.genres or [])
            if not current or (self.force and current == old):
                item.genres = genres
                changed_items.append(item)
        album_changed = self.force or not old
        if album_changed:
            album.genres = genres
        if self.pretend:
            return album_changed or bool(changed_items)
        if album_changed:
            album.store(inherit=False)
        for item in changed_items:
            self._sync_item(item)
        return album_changed or bool(changed_items)

    def apply_item(self, item: Item, genres: list[str]) -> None:
        item.genres = genres
        if not self.pretend:
            self._sync_item(item)

    # Driving.

    def _album_missing(self, album: Album) -> bool:
        return not album.genres

    def run(self, query: list[str]) -> None:
        albums = [
            a
            for a in self.lib.albums(query)
            if self.force
            or not a.genres
            or any(not i.genres for i in a.items())
        ]
        items = [
            i
            for i in self.lib.items([*query, "singleton:true"])
            if self.force or not i.genres
        ]
        lookups = sum(1 for a in albums if self.force or self._album_missing(a))
        total = len(albums) + len(items)
        if not total:
            ui.print_("Nothing to do: no albums or singletons lack genres.")
            return
        estimate = lookups + len(items)
        ui.print_(
            f"{len(albums)} albums and {len(items)} singletons to process, "
            f"at least {estimate} MusicBrainz requests "
            f"(about {estimate} s at 1 request/s; artist fallbacks add more)."
        )
        if self.pretend:
            ui.print_("Pretending: nothing will be stored or written.")

        start = time.monotonic()
        done = 0
        try:
            for album in albums:
                done += 1
                if self._gave_up:
                    break
                self._do_album(album, f"[{done}/{total}]")
            for item in items:
                done += 1
                if self._gave_up:
                    break
                self._do_item(item, f"[{done}/{total}]")
        except KeyboardInterrupt:
            ui.print_("\nInterrupted: albums finished so far are stored.")
        if self._gave_up:
            ui.print_(
                "Stopped: MusicBrainz failed "
                f"{MAX_CONSECUTIVE_FAILURES} times in a row."
            )
        self.summary(time.monotonic() - start)

    def _report(
        self, prefix: str, label: str, genres: list[str], src: str
    ) -> None:
        verb = "would set" if self.pretend else "set"
        if genres:
            ui.print_(f"{prefix} {label}: {verb} {', '.join(genres)} ({src})")
        else:
            ui.print_(f"{prefix} {label}: nothing found")

    def _do_album(self, album: Album, prefix: str) -> None:
        label = f"{album.albumartist} - {album.album}"
        if not (self.force or self._album_missing(album)):
            # The album has genres and only some tracks lack them.
            genres, src = list(album.genres), "album"
        else:
            if not _mbid(self.plugin, album.mb_albumid) and not _artist_mbids(
                self.plugin,
                album.get("mb_albumartistids"),
                album.mb_albumartistid,
            ):
                self.counts["no usable MBID"] += 1
                ui.print_(f"{prefix} {label}: no MusicBrainz ID, skipped")
                return
            genres, src = self.album_genres(album)
        if not genres:
            self.counts["nothing found"] += 1
            self._report(prefix, label, genres, src)
            return
        self.apply_album(album, genres)
        self.counts[f"from {src}"] += 1
        self._report(prefix, label, genres, src)

    def _do_item(self, item: Item, prefix: str) -> None:
        label = f"{item.artist} - {item.title}"
        if not _mbid(self.plugin, item.mb_trackid) and not _artist_mbids(
            self.plugin, item.get("mb_artistids"), item.mb_artistid
        ):
            self.counts["no usable MBID"] += 1
            ui.print_(f"{prefix} {label}: no MusicBrainz ID, skipped")
            return
        genres, src = self.item_genres(item)
        if not genres:
            self.counts["nothing found"] += 1
            self._report(prefix, label, genres, src)
            return
        self.apply_item(item, genres)
        self.counts[f"from {src}"] += 1
        self._report(prefix, label, genres, src)

    def summary(self, seconds: float) -> None:
        c = self.counts
        sources = ", ".join(
            f"{c['from ' + k]} from {k}"
            for k in ("release", "artist", "recording", "album")
            if c["from " + k]
        )
        ui.print_(
            f"Done in {seconds:.0f} s: {sources or 'no genres set'}; "
            f"{c['nothing found']} found nothing, "
            f"{c['no usable MBID']} without usable MBID, "
            f"{c['lookup failed']} failed lookups; "
            f"{c['items updated']} tracks updated, "
            f"{c['requests']} requests."
        )


def make_command(plugin: MusicBrainzPlugin) -> ui.Subcommand:
    cmd = ui.Subcommand("mbgenres", help="fill missing genres from MusicBrainz")
    parser = cmd.parser
    parser.add_option(
        "-f",
        "--force",
        action="store_true",
        help="replace existing genres (tracks with their own genres are kept)",
    )
    parser.add_option(
        "-p",
        "--pretend",
        action="store_true",
        help="show what would change, but do not store or write anything",
    )
    parser.add_option(
        "-w",
        "--write",
        action="store_true",
        default=None,
        help="write new genres to files (default: import.write)",
    )
    parser.add_option(
        "-W",
        "--nowrite",
        action="store_false",
        dest="write",
        help="do not write new genres to files",
    )
    parser.add_option(
        "-n",
        "--max",
        type="int",
        dest="max",
        metavar="N",
        help="at most N genres per album (default: musicbrainz.genres_max)",
    )
    parser.add_option(
        "--min-votes",
        type="int",
        metavar="N",
        help="ignore genres with fewer votes (default: "
        "musicbrainz.genres_min_votes)",
    )

    def func(lib: Library, opts: optparse.Values, args: list[str]) -> None:
        # Votes change often: never answer from a cached response, or an
        # earlier "no genres" result would stick for the cache lifetime.
        lookup_cache.refresh_reads()
        cfg = plugin.config
        limit = opts.max if opts.max is not None else cfg["genres_max"].get(int)
        min_votes = (
            opts.min_votes
            if opts.min_votes is not None
            else cfg["genres_min_votes"].get(int)
        )
        GenreFiller(
            plugin,
            lib,
            force=bool(opts.force),
            pretend=bool(opts.pretend),
            write=ui.should_write(opts.write),
            limit=limit,
            min_votes=min_votes,
        ).run(args)

    cmd.func = func
    return cmd
