"""Helpers around the extraction of album/track ID's from metadata sources."""

from __future__ import annotations

import re
from collections import Counter
from typing import TYPE_CHECKING, Any, TypeAlias

from beets import logging

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from beets.library.models import LibModel

    Fields: TypeAlias = Mapping[str, Any] | LibModel

log = logging.getLogger("beets")


PATTERN_BY_SOURCE = {
    # Accepts the raw ID, open.spotify.com URLs, and native URIs.
    # (ex.: "spotify:album:<id>", "spotify:track:<id>").
    "spotify": re.compile(
        r"(?:^|open\.spotify\.com/[^/]+/|spotify:[a-z]+:)([0-9A-Za-z]{22})"
    ),
    "deezer": re.compile(r"(?:^|deezer\.com/)(?:[a-z]*/)?(?:[^/]+/)?(\d+)"),
    "beatport": re.compile(r"(?:^|beatport\.com/release/.+/)(\d+)$"),
    "musicbrainz": re.compile(r"(\w{8}(?:-\w{4}){3}-\w{12})"),
    # - plain integer, optionally wrapped in brackets and prefixed by an
    #   'r', as this is how discogs displays the release ID on its webpage.
    # - legacy url format: discogs.com/<name of release>/release/<id>
    # - legacy url short format: discogs.com/release/<id>
    # - current url format: discogs.com/release/<id>-<name of release>
    # See #291, #4080 and #4085 for the discussions leading up to these
    # patterns.
    "discogs": re.compile(
        r"(?:^|\[?r|discogs\.com/(?:[^/]+/)?release/)(\d+)\b"
    ),
    # There is no such thing as a Bandcamp album or artist ID, the URL can be
    # used as the identifier. The Bandcamp metadata source plugin works that way
    # - https://github.com/snejus/beetcamp. Bandcamp album URLs usually look
    # like: https://nameofartist.bandcamp.com/album/nameofalbum
    "bandcamp": re.compile(r"(.+)"),
    "tidal": re.compile(r"(?:^|tidal\.com/(?:browse/)?(?:album|track)/)(\d+)"),
}

MBID_PATTERN = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)

# Library fields stored in MusicBrainz file tags. Metadata sources other than
# MusicBrainz keep their own IDs in the same fields, but only in the database.
# A single value and its list are backed by the same tag, so they go together.
ALBUM_MBID_FIELD_GROUPS = (
    ("mb_albumid",),
    ("mb_releasegroupid",),
    ("mb_albumartistid", "mb_albumartistids"),
)
TRACK_MBID_FIELD_GROUPS = (
    ("mb_trackid",),
    ("mb_releasetrackid",),
    ("mb_workid",),
    ("mb_artistid", "mb_artistids"),
)
MBID_FIELD_GROUPS = (*ALBUM_MBID_FIELD_GROUPS, *TRACK_MBID_FIELD_GROUPS)


def _group_ids(data: Fields, group: Iterable[str]) -> list[str]:
    """Return the non-empty IDs held by the given fields."""
    ids: list[str] = []
    for field in group:
        value = data.get(field)
        values = value if isinstance(value, list) else [value]
        ids.extend(str(v) for v in values if v)
    return ids


def _is_foreign(ids: list[str]) -> bool:
    """Return whether any ID does not come from MusicBrainz.

    An MBID may be surrounded by other text: some taggers join several IDs.
    """
    return any(not MBID_PATTERN.search(i) for i in ids)


def kept_mbids(
    new: Mapping[str, Any],
    current: Sequence[Fields],
    groups: Iterable[tuple[str, ...]] = MBID_FIELD_GROUPS,
) -> dict[str, Any]:
    """Return the current MBIDs that foreign IDs in ``new`` must not replace.

    ``current`` holds the entries that will all receive ``new``. They keep an
    MBID that most of them agree on, so that they end up with the same one.
    """
    kept: dict[str, Any] = {}
    for group in groups:
        if not _is_foreign(_group_ids(new, group)):
            continue
        entry_by_ids: dict[tuple[str, ...], Fields] = {}
        counts: Counter[tuple[str, ...]] = Counter()
        for entry in current:
            ids = tuple(_group_ids(entry, group))
            if any(map(MBID_PATTERN.search, ids)):
                entry_by_ids.setdefault(ids, entry)
                counts[ids] += 1
        for ids, count in counts.most_common(1):
            if count * 2 > len(current):
                kept.update({f: entry_by_ids[ids].get(f) for f in group})
    return kept


def foreign_ids_missing_from(new: Fields, current: Fields) -> dict[str, Any]:
    """Return foreign IDs in ``current`` for which ``new`` has no ID at all.

    They are never written to files, so their absence there means nothing.
    """
    return {
        field: current.get(field)
        for group in MBID_FIELD_GROUPS
        if _is_foreign(_group_ids(current, group))
        and not _group_ids(new, group)
        for field in group
    }


def foreign_id_overrides(data: Fields) -> dict[str, Any]:
    """Return replacement values for the fields in ``data`` with foreign IDs.

    Only MBIDs are kept, and the value is ``None`` when there are none.
    """
    overrides: dict[str, Any] = {}
    for group in MBID_FIELD_GROUPS:
        if not _is_foreign(ids := _group_ids(data, group)):
            continue
        mbids = list(dict.fromkeys(filter(MBID_PATTERN.search, ids))) or None
        for field in group:
            overrides[field] = (
                mbids if field.endswith("ids") else mbids and mbids[0]
            )
    return overrides


def extract_release_id(source: str, id_: str) -> str | None:
    """Extract the release ID from a given source and ID.

    Normally, the `id_` is a url string which contains the ID of the
    release. This function extracts the ID from the URL based on the
    `source` provided.
    """
    try:
        source_pattern = PATTERN_BY_SOURCE[source.lower()]
    except KeyError:
        log.debug(
            "Unknown source '{}' for ID extraction. Returning id/url as-is.",
            source,
        )
        return id_

    # The digits an MBID may start with are not an ID of another source.
    if source.lower() != "musicbrainz" and MBID_PATTERN.fullmatch(str(id_)):
        return None

    if m := source_pattern.search(str(id_)):
        return m[1]

    return None
