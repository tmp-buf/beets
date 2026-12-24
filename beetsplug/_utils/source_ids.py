"""Find library entries at a metadata source other than MusicBrainz.

Entries that had MusicBrainz IDs before they were matched with another source
keep them, so their mb_* fields do not identify them there.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from beets.util.id_extractors import MBID_PATTERN

if TYPE_CHECKING:
    from beets.autotag import TrackInfo
    from beets.library import Album, Item


def album_source_id(album: Album, data_source: str) -> str:
    """Return the ID that `data_source` knows the album by."""
    return _source_id(album, "album", data_source)


def track_source_id(item: Item, data_source: str) -> str:
    """Return the ID that `data_source` knows the track by."""
    return _source_id(item, "track", data_source)


def _source_id(model: Album | Item, kind: str, data_source: str) -> str:
    id_: str = model[f"mb_{kind}id"]
    if MBID_PATTERN.fullmatch(id_):
        prefix = data_source.lower()
        for field in (f"{prefix}_{kind}_id", f"{prefix}_{kind}id"):
            if own_id := model.get(field):
                return str(own_id)
    return id_


def is_same_track(item: Item, track_info: TrackInfo) -> bool:
    """Tell by position whether an item with an MBID is a track without one."""
    if not MBID_PATTERN.fullmatch(item.mb_trackid) or MBID_PATTERN.fullmatch(
        str(track_info.track_id)
    ):
        return False
    data = track_info.item_data
    return item.track == data.get("track") and item.disc == data.get(
        "disc", item.disc
    )
