"""The 'stats' command: show library statistics."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Protocol

from beets import logging, ui
from beets.util import syspath
from beets.util.units import human_bytes, human_seconds

if TYPE_CHECKING:
    from collections.abc import Sequence

    from beets.library import Library


# Global logger.
log = logging.getLogger("beets")


class StatsCLIOpts(Protocol):
    exact: bool
    limit: int | None


def show_stats(
    lib: Library, query: Sequence[str], exact: bool, limit: int | None
) -> None:
    """Shows some statistics about the matched items."""
    from beets import context, dbcore
    from beets.library import Item, parse_query_parts

    total_size = 0
    total_time = 0.0
    total_items = 0
    num_artists = 0
    num_albums = 0
    num_album_artists = 0

    used_fast_sql = False
    if not exact and limit is None:
        try:
            with context.music_dir(lib.directory):
                parsed_query, _ = parse_query_parts(query, Item)
        except dbcore.query.InvalidQueryArgumentValueError as exc:
            raise dbcore.InvalidQueryError(query, exc)

        where, subvals = parsed_query.clause()
        if where is not None:
            has_join = bool(parsed_query.field_names & Item.other_db_fields)
            if has_join:
                base_sql = (
                    f"SELECT items.length, items.bitrate, items.artist, "
                    f"items.albumartist, items.album_id "
                    f"FROM (items {Item.relation_join}) "
                    f"WHERE {where or 1} GROUP BY items.id"
                )
                agg_sql = (
                    "SELECT COUNT(*), COALESCE(SUM(length), 0.0), "
                    "COALESCE(SUM(CAST(COALESCE(length, 0.0) * "
                    "COALESCE(bitrate, 0) / 8 AS INTEGER)), 0), "
                    "COUNT(DISTINCT COALESCE(artist, '')), "
                    "COUNT(DISTINCT COALESCE(albumartist, '')), "
                    "COUNT(DISTINCT CASE WHEN album_id IS NOT NULL "
                    "AND album_id != 0 THEN album_id END) "
                    f"FROM ({base_sql})"
                )
            else:
                where_sql = f" WHERE {where}" if where and where != "1" else ""
                agg_sql = (
                    "SELECT COUNT(*), COALESCE(SUM(length), 0.0), "
                    "COALESCE(SUM(CAST(COALESCE(length, 0.0) * "
                    "COALESCE(bitrate, 0) / 8 AS INTEGER)), 0), "
                    "COUNT(DISTINCT COALESCE(artist, '')), "
                    "COUNT(DISTINCT COALESCE(albumartist, '')), "
                    "COUNT(DISTINCT CASE WHEN album_id IS NOT NULL "
                    "AND album_id != 0 THEN album_id END) "
                    f"FROM items{where_sql}"
                )
            with lib.transaction() as tx:
                row = tx.query(agg_sql, subvals)[0]
            (
                total_items,
                total_time,
                total_size,
                num_artists,
                num_album_artists,
                num_albums,
            ) = (
                int(row[0]),
                float(row[1]),
                int(row[2]),
                int(row[3]),
                int(row[4]),
                int(row[5]),
            )
            used_fast_sql = True

    if not used_fast_sql:
        items = lib.items(query, limit=limit)
        artists = set()
        albums = set()
        album_artists = set()

        for item in items:
            if exact:
                try:
                    total_size += os.path.getsize(syspath(item.path))
                except OSError as exc:
                    log.info("could not get size of {.path}: {}", item, exc)
            else:
                total_size += int(item.length * item.bitrate / 8)
            total_time += item.length
            total_items += 1
            artists.add(item.artist)
            album_artists.add(item.albumartist)
            if item.album_id:
                albums.add(item.album_id)

        num_artists = len(artists)
        num_albums = len(albums)
        num_album_artists = len(album_artists)

    size_str = human_bytes(total_size)
    if exact:
        size_str += f" ({total_size} bytes)"

    ui.print_(f"""Tracks: {total_items}
Total time: {human_seconds(total_time)}
{f" ({total_time:.2f} seconds)" if exact else ""}
{"Total size" if exact else "Approximate total size"}: {size_str}
Artists: {num_artists}
Albums: {num_albums}
Album artists: {num_album_artists}""")


def stats_func(lib: Library, opts: StatsCLIOpts, args: list[str]) -> None:
    show_stats(lib, args, opts.exact, opts.limit)


stats_cmd = ui.Subcommand(
    "stats", help="show statistics about the library or a query"
)
stats_cmd.parser.add_option(
    "-e",
    "--exact",
    action="store_true",
    default=False,
    help="exact size and time",
)
stats_cmd.parser.add_limit_option()
stats_cmd.func = stats_func
