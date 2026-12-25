"""Matches existing metadata with canonical information to identify
releases and tracks.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum
from functools import cached_property
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple, TypeVar

from beets import config, logging, metadata_plugins, plugins
from beets.util.id_extractors import (
    ALBUM_MBID_FIELD_GROUPS,
    TRACK_MBID_FIELD_GROUPS,
    kept_mbids,
)

from .distance import (
    VA_ARTISTS,
    Distance,
    _norm_basic,
    distance,
    extract_feat_guest,
    get_track_length_grace,
    get_track_length_max,
    normalize_isrcs,
    prepare_string,
    prepared_string_dist,
    track_distance,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from beets.autotag import Source
    from beets.library import Album, Item

    from .hooks import AlbumInfo, Info, TrackInfo

    JSONDict = dict[str, Any]
    AnyMatch = TypeVar("AnyMatch", "TrackMatch", "AlbumMatch")
    Candidates = dict[Info.Identifier, AnyMatch]

# Global logger.
log = logging.getLogger("beets")


# Recommendation enumeration.


class Recommendation(IntEnum):
    """Indicates a qualitative suggestion to the user about what should
    be done with a given match.
    """

    none = 0
    low = 1
    medium = 2
    strong = 3


# Primary matching functionality.


def assign_items(
    items: Sequence[Item],
    tracks: Sequence[TrackInfo],
    *,
    incl_artist: bool = False,
) -> tuple[list[tuple[Item, TrackInfo]], list[Item], list[TrackInfo]]:
    """Given a list of Items and a list of TrackInfo objects, find the
    best mapping between them. Returns a mapping from Items to TrackInfo
    objects, a set of extra Items, and a set of extra TrackInfo
    objects. These "extra" objects occur when there is an unequal number
    of objects of the two types.
    """
    log.debug("Computing track assignment...")
    import lap
    import numpy as np

    # Pre-extract item and track metadata once (O(N + M)) and compute scalar
    # costs directly without allocating N*M temporary Distance objects.
    weights = Distance._weights
    w_length = weights["track_length"]
    w_title = weights["track_title"]
    w_artist = weights["track_artist"]
    w_index = weights["track_index"]
    w_track_id = weights["track_id"]
    w_isrc = weights.get("isrc", 2.0)
    w_medium = weights["medium"]
    w_data_source = weights["data_source"]
    grace = get_track_length_grace()
    length_max = get_track_length_max()
    multi_source = len(metadata_plugins.find_metadata_source_plugins()) > 1
    penalty_hooks = plugins.track_penalty_hooks()

    item_data = []
    for i in items:
        i_stripped, i_guest = extract_feat_guest(i.title)
        i_artist = i.artist or ""
        i_artist_low = i_artist.lower()
        item_data.append(
            (
                i.length,
                prepare_string(i.title),
                prepare_string(i_stripped) if i_guest else None,
                i_guest,
                prepare_string(i_artist)
                if incl_artist and i_artist_low not in VA_ARTISTS
                else None,
                _norm_basic(i_artist) if i_artist else "",
                i.track,
                i.mb_trackid,
                i.mb_releasetrackid,
                normalize_isrcs(i.get("isrc")),
                i.disc,
                i.get("data_source"),
            )
        )

    track_data = []
    for t in tracks:
        t_stripped, t_guest = extract_feat_guest(t.title)
        t_artist = t.artist or ""
        track_data.append(
            (
                t.length,
                prepare_string(t.title),
                prepare_string(t_stripped) if t_guest else None,
                t_guest,
                prepare_string(t_artist) if incl_artist and t_artist else None,
                _norm_basic(t_artist) if t_artist else "",
                t.index,
                t.medium_index,
                t.track_id,
                t.release_track_id,
                normalize_isrcs(t.get("isrc")),
                t.medium,
                t.data_source,
                metadata_plugins.get_penalty(t.data_source),
            )
        )

    costs = []
    for item, (
        i_len,
        i_title,
        i_title_nofeat,
        i_guest,
        i_artist_prep,
        i_artist_norm,
        i_track,
        i_mb_tid,
        i_mb_rtid,
        i_isrcs,
        i_disc,
        i_ds,
    ) in zip(items, item_data):
        row = []
        for track, (
            t_len,
            t_title,
            t_title_nofeat,
            t_guest,
            t_artist_prep,
            t_artist_norm,
            t_index,
            t_mindex,
            t_tid,
            t_rtid,
            t_isrcs,
            t_medium,
            t_ds,
            t_ds_pen,
        ) in zip(tracks, track_data):
            p_it = (
                i_title_nofeat
                if (i_guest and t_artist_norm and i_guest in t_artist_norm)
                else i_title
            )
            p_tt = (
                t_title_nofeat
                if (t_guest and i_artist_norm and t_guest in i_artist_norm)
                else t_title
            )
            raw = prepared_string_dist(p_it, p_tt) * w_title
            max_d = w_title

            if i_artist_prep is not None and t_artist_prep is not None:
                raw += (
                    prepared_string_dist(i_artist_prep, t_artist_prep)
                    * w_artist
                )
                max_d += w_artist

            if t_len:
                diff = abs(i_len - t_len) - grace
                if diff > 0.0 and length_max:
                    if diff > length_max:
                        diff = length_max
                    raw += (diff / length_max) * w_length
                max_d += w_length

            if t_index and i_track:
                if i_track != t_mindex and i_track != t_index:
                    raw += w_index
                max_d += w_index

            if i_mb_tid:
                if i_mb_tid != t_tid:
                    raw += w_track_id
                max_d += w_track_id

            if i_mb_rtid and t_rtid:
                if i_mb_rtid != t_rtid:
                    raw += w_track_id
                max_d += w_track_id

            if i_isrcs and t_isrcs:
                if i_isrcs.isdisjoint(t_isrcs):
                    raw += w_isrc
                max_d += w_isrc

            if t_medium and i_disc:
                if i_disc != t_medium:
                    raw += w_medium
                max_d += w_medium

            if i_ds != t_ds and (i_ds or multi_source):
                raw += t_ds_pen * w_data_source
                max_d += w_data_source

            for penalties in penalty_hooks:
                if (plugin_dist := penalties(item, track)) is not None:
                    raw += plugin_dist.raw_distance
                    max_d += plugin_dist.max_distance

            row.append(raw / max_d if max_d else 0.0)
        costs.append(row)

    # Assign items to tracks
    _, _, assigned_item_idxs = lap.lapjv(
        np.array(costs, dtype=np.float64), extend_cost=True
    )
    log.debug("...done.")

    # Each item in `assigned_item_idxs` list corresponds to a track in the
    # `tracks` list. Each value is either an index into the assigned item in
    # `items` list, or -1 if that track has no match.
    mapping = {
        items[iidx]: t
        for iidx, t in zip(assigned_item_idxs, tracks)
        if iidx != -1
    }
    extra_items = list(set(items) - mapping.keys())
    extra_items.sort(key=lambda i: (i.disc, i.track, i.title))
    extra_tracks = list(set(tracks) - set(mapping.values()))
    extra_tracks.sort(key=lambda t: (t.index, t.title))
    return list(mapping.items()), extra_items, extra_tracks


def record_matched_length(item: Item, track: TrackInfo) -> None:
    """Remember the length the matched source gives for `item`.

    It is stored as the flexible ``matched_length`` and never written to
    files. A match without a length clears a stale value.
    """
    if track.get("length"):
        item["matched_length"] = track.length
    elif "matched_length" in item._values_flex:
        del item["matched_length"]


# Structures that compose all the information for a candidate match.
@dataclass
class Match:
    """Represent a chosen metadata candidate and its application behavior."""

    disambig_fields_key: ClassVar[str]

    distance: Distance
    info: Info

    def apply_metadata(self) -> None:
        """Apply this match's metadata to its target library objects."""
        raise NotImplementedError

    @cached_property
    def type(self) -> str:
        return self.info.type

    @cached_property
    def config_from_scratch(self) -> bool:
        return bool(config["import"]["from_scratch"])

    def from_scratch(self, override: bool | None) -> bool:
        if override is not None:
            return override

        return self.config_from_scratch

    @property
    def disambig_fields(self) -> Sequence[str]:
        """Return configured disambiguation fields that exist on this match."""
        chosen_fields = config["match"][self.disambig_fields_key].as_str_seq()
        valid_fields = [f for f in chosen_fields if f in self.info]
        if missing_fields := set(chosen_fields) - set(valid_fields):
            log.warning(
                "Disambiguation string keys {} do not exist.", missing_fields
            )

        return valid_fields

    @property
    def base_disambig_data(self) -> JSONDict:
        """Return supplemental values used when formatting disambiguation."""
        return {}

    @property
    def disambig_string(self) -> str:
        """Build a display string from the candidate's disambiguation fields.

        Merges base disambiguation data with instance-specific field values,
        then formats them as a comma-separated string in field definition order.
        """
        data = {
            k: self.info[k] for k in self.disambig_fields
        } | self.base_disambig_data
        return ", ".join(str(data[k]) for k in self.disambig_fields)


@dataclass
class AlbumMatch(Match):
    """Represent an album candidate together with its item-to-track mapping."""

    disambig_fields_key = "album_disambig_fields"

    info: AlbumInfo
    mapping: dict[Item, TrackInfo]
    extra_items: list[Item] = field(default_factory=list)
    extra_tracks: list[TrackInfo] = field(default_factory=list)

    def __post_init__(self) -> None:
        """Notify listeners when an album candidate has been matched."""
        plugins.send("album_matched", match=self)

    @property
    def item_info_pairs(self) -> list[tuple[Item, TrackInfo]]:
        """Return matched items together with their selected track metadata."""
        return list(self.mapping.items())

    @property
    def items(self) -> list[Item]:
        """Return the items that participate in this album match."""
        return [i for i, _ in self.item_info_pairs]

    @property
    def base_disambig_data(self) -> JSONDict:
        """Return album-specific values used in disambiguation displays."""
        return {
            "media": (
                f"{mediums}x{self.info.media}"
                if (mediums := self.info.mediums) and mediums > 1
                else self.info.media
            )
        }

    @property
    def merged_pairs(self) -> list[tuple[Item, JSONDict]]:
        """Generate item-data pairs with album-level fallback values."""
        return [
            (i, ti.merge_with_album(self.info))
            for i, ti in self.item_info_pairs
        ]

    def apply_metadata(self, from_scratch: bool | None = None) -> None:
        """Apply metadata to each of the items.

        If ``from_scratch`` is provided, its value determines whether the
        items existing metadata are cleared before applying new metadata.
        Otherwise, the configured ``from_scratch`` setting is used.
        """
        if self.from_scratch(from_scratch):
            for item in self.items:
                item.clear()

        album_mbids = kept_mbids(
            self.info.item_data, self.items, ALBUM_MBID_FIELD_GROUPS
        )
        for item, track in self.item_info_pairs:
            item.mark_verified()
            data = track.merge_with_album(self.info)
            mbids = kept_mbids(data, [item], TRACK_MBID_FIELD_GROUPS)
            item.update({**data, **album_mbids, **mbids})
            record_matched_length(item, track)

    def apply_album_metadata(self, album: Album) -> None:
        """Apply album-level metadata to the Album object."""
        data = self.info.item_data
        album.mark_verified()
        album.update({**data, **kept_mbids(data, [album])})


@dataclass
class TrackMatch(Match):
    """Represent a singleton candidate and the item it updates."""

    disambig_fields_key = "singleton_disambig_fields"

    info: TrackInfo
    item: Item

    @property
    def base_disambig_data(self) -> JSONDict:
        """Return singleton-specific values used in disambiguation displays."""
        return {
            "index": f"Index {self.info.index}",
            "track_alt": f"Track {self.info.track_alt}",
            "album": (
                f"[{self.info.album}]"
                if (
                    config["import"]["singleton_album_disambig"].get()
                    and self.info.album
                )
                else ""
            ),
        }

    def apply_metadata(self, from_scratch: bool | None = None) -> None:
        """Apply metadata to the item.

        If ``from_scratch`` is provided, its value determines whether the
        item's existing metadata is cleared before applying new metadata.
        Otherwise, the configured ``from_scratch`` setting is used.
        """
        if self.from_scratch(from_scratch):
            self.item.clear()

        data = self.info.item_data
        self.item.mark_verified()
        self.item.update({**data, **kept_mbids(data, [self.item])})
        record_matched_length(self.item, self.info)


# A structure for holding a set of possible matches to choose between. This
# consists of a list of possible candidates (i.e., AlbumInfo or TrackInfo
# objects) and a recommendation value.


class Proposal(NamedTuple):
    candidates: Sequence[AlbumMatch | TrackMatch]
    recommendation: Recommendation


def match_by_id(album_id: str | None, consensus: bool) -> Iterable[AlbumInfo]:
    """Return album candidates for the given album id.

    Make sure that the ID is present and that there is consensus on it among
    the items being tagged.
    """
    if not album_id:
        log.debug("No album ID found.")
    elif not consensus:
        log.debug("No album ID consensus.")
    else:
        log.debug("Searching for discovered album ID: {}", album_id)
        return metadata_plugins.albums_for_ids([album_id])

    return ()


def _recommendation(
    results: Sequence[AlbumMatch | TrackMatch],
) -> Recommendation:
    """Given a sorted list of AlbumMatch or TrackMatch objects, return a
    recommendation based on the results' distances.

    If the recommendation is higher than the configured maximum for
    an applied penalty, the recommendation will be downgraded to the
    configured maximum for that penalty.
    """
    if not results:
        # No candidates: no recommendation.
        return Recommendation.none

    # Basic distance thresholding.
    min_dist = results[0].distance
    if min_dist <= config["match"]["strong_rec_thresh"].as_number():
        # Strong recommendation level.
        rec = Recommendation.strong
    elif min_dist <= config["match"]["medium_rec_thresh"].as_number():
        # Medium recommendation level.
        rec = Recommendation.medium
    elif len(results) == 1:
        # Only a single candidate.
        rec = Recommendation.low
    elif (
        results[1].distance - min_dist
        >= config["match"]["rec_gap_thresh"].as_number()
    ):
        # Gap between first two candidates is large.
        rec = Recommendation.low
    else:
        # No conclusion. Return immediately. Can't be downgraded any further.
        return Recommendation.none

    # Downgrade to the max rec if it is lower than the current rec for an
    # applied penalty.
    keys = set(min_dist.keys())
    if isinstance(results[0], AlbumMatch):
        for track_dist in min_dist.tracks.values():
            keys.update(list(track_dist.keys()))
    max_rec_view = config["match"]["max_rec"]
    max_rec_keys = set(max_rec_view.keys())
    for key in keys:
        if key in max_rec_keys:
            max_rec = max_rec_view[key].as_choice(
                {
                    "strong": Recommendation.strong,
                    "medium": Recommendation.medium,
                    "low": Recommendation.low,
                    "none": Recommendation.none,
                }
            )
            rec = min(rec, max_rec)

    return rec


def _sort_candidates(candidates: Iterable[AnyMatch]) -> Sequence[AnyMatch]:
    """Sort candidates by distance."""
    return sorted(candidates, key=lambda match: match.distance)


def _can_early_stop(match: AlbumMatch | TrackMatch) -> bool:
    """Return True when `match` is strong enough to stop fetching more candidates."""
    if config["import"]["timid"]:
        return False
    if _recommendation([match]) != Recommendation.strong:
        return False

    # Do not short-circuit if a user-configured preference penalized this match,
    # since a subsequent candidate may satisfy that preference.
    preferred = config["match"]["preferred"]
    penalties = match.distance._penalties
    if preferred["countries"].as_str_seq() and any(
        penalties.get("country", ())
    ):
        return False
    if preferred["media"].as_str_seq() and any(penalties.get("media", ())):
        return False
    return not (preferred["original_year"] and any(penalties.get("year", ())))


def _add_candidate(
    source: Source, results: Candidates[AlbumMatch], info: AlbumInfo
) -> AlbumMatch | None:
    """Given a candidate AlbumInfo object, attempt to add the candidate
    to the output dictionary of AlbumMatch objects. This involves
    checking the track count, ordering the items, checking for
    duplicates, and calculating the distance.
    """
    log.debug(
        "Candidate: {0.artist} - {0.album} ({0.album_id}) from {0.data_source}",
        info,
    )

    # Discard albums with zero tracks.
    if not info.tracks:
        log.debug("No tracks.")
        return None

    # Prevent duplicates.
    if info.album_id and info.identifier in results:
        log.debug("Duplicate.")
        return None

    # Discard matches without required tags.
    required_tags = config["match"]["required"].as_str_seq()
    for req_tag in required_tags:
        if getattr(info, req_tag) is None:
            log.debug("Ignored. Missing required tag: {}", req_tag)
            return None

    # Find mapping between the items and the track info.
    item_info_pairs, extra_items, extra_tracks = assign_items(
        source.items, info.tracks, incl_artist=info.va
    )

    # Get the change distance.
    dist = distance(source.data, info, item_info_pairs, len(extra_items))

    # Skip matches with ignored penalties.
    penalties = [key for key, _ in dist]
    ignored_tags = config["match"]["ignored"].as_str_seq()
    for penalty in ignored_tags:
        if penalty in penalties:
            log.debug("Ignored. Penalty: {}", penalty)
            return None

    log.debug("Success. Distance: {}", dist)
    match = AlbumMatch(
        dist, info, dict(item_info_pairs), extra_items, extra_tracks
    )
    results[info.identifier] = match
    return match


def propose_albums(source: Source, infos: Iterable[AlbumInfo]) -> Proposal:
    """Score already known `infos` against `source` like `tag_album` does,
    without any lookup. Return the sorted `AlbumMatch` candidates and the
    recommendation under the current match settings.
    """
    candidates: Candidates[AlbumMatch] = {}
    for info in infos:
        _add_candidate(source, candidates, info)
    candidates_sorted = _sort_candidates(candidates.values())
    return Proposal(candidates_sorted, _recommendation(candidates_sorted))


def propose_tracks(item: Item, infos: Iterable[TrackInfo]) -> Proposal:
    """Score already known `infos` against `item` like `tag_item` does,
    without any lookup.
    """
    candidates: Candidates[TrackMatch] = {}
    for info in infos:
        dist = track_distance(item, info, incl_artist=True)
        candidates[info.identifier] = TrackMatch(dist, info, item)
    candidates_sorted = _sort_candidates(candidates.values())
    return Proposal(candidates_sorted, _recommendation(candidates_sorted))


def tag_album(
    source: Source,
    search_artist: str | None = None,
    search_name: str | None = None,
    search_ids: list[str] = [],
) -> Proposal:
    """Return `Proposal` containing `AlbumMatch` candidates.

    The `AlbumMatch` objects are generated by searching the metadata
    backends. By default, the metadata of the items is used for the
    search. This can be customized by setting the parameters.
    `search_ids` is a list of metadata backend IDs: if specified,
    it will restrict the candidates to those IDs, ignoring
    `search_artist` and `search album`. The `mapping` field of the
    album has the matched `items` as keys.

    The recommendation is calculated from the match quality of the
    candidates.
    """
    # Get current metadata.
    log.debug("Tagging {}", source.desc)

    # The output result, keys are (data_source, album_id) pairs, values are
    # AlbumMatch objects.
    candidates: Candidates[AlbumMatch] = {}

    # Search by explicit ID.
    if search_ids:
        log.debug("Searching for album IDs: {}", ", ".join(search_ids))
        for _info in metadata_plugins.albums_for_ids(search_ids):
            _add_candidate(source, candidates, _info)

    # Use existing metadata or text search.
    else:
        # Try search based on current ID.
        for info in match_by_id(source.id, source.id_consensus):
            _add_candidate(source, candidates, info)

        rec = _recommendation(list(candidates.values()))
        log.debug("Album ID match recommendation is {}", rec)
        if (
            candidates
            and not config["import"]["timid"]
            and (
                # If we have a very good MBID match, return immediately.
                # Otherwise, this match will compete against metadata-based
                # matches.
                rec == Recommendation.strong
            )
        ):
            log.debug("ID match.")
            return Proposal(list(candidates.values()), rec)

        # Search terms.
        if not (search_artist and search_name):
            # No explicit search terms -- use current metadata.
            search_artist, search_name = source.artist, source.name
        if not search_artist and not search_name:
            # Untagged files: try inferring artist/album from directory names.
            from .source import infer_album_from_paths

            inferred_artist, inferred_album, _ = infer_album_from_paths(
                [i.path for i in source.items if i.path]
            )
            if inferred_artist or inferred_album:
                search_artist = inferred_artist
                search_name = inferred_album
                log.debug(
                    "Inferred search terms from path: {} - {}",
                    search_artist,
                    search_name,
                )
        log.debug("Search terms: {} - {}", search_artist, search_name)

        # Is this album likely to be a "various artist" release?
        va_likely = source.va_likely or (search_artist.lower() in VA_ARTISTS)
        log.debug("Album might be VA: {}", va_likely)

        # Get the results from the data sources, stopping early on a strong
        # match when not in timid mode to avoid unnecessary API lookups.
        cand_stream = metadata_plugins.candidates(
            source.items, search_artist, search_name, va_likely
        )
        try:
            for matched_candidate in cand_stream:
                match = _add_candidate(source, candidates, matched_candidate)
                if match is not None and _can_early_stop(match):
                    log.debug(
                        "Strong candidate found (distance {}); stopping search.",
                        match.distance,
                    )
                    break
        finally:
            close = getattr(cand_stream, "close", None)
            if callable(close):
                close()

    log.debug("Evaluating {} candidates.", len(candidates))
    # Sort and get the recommendation.
    candidates_sorted = _sort_candidates(candidates.values())
    rec = _recommendation(candidates_sorted)
    return Proposal(candidates_sorted, rec)


def tag_item(
    source: Source,
    search_artist: str | None = None,
    search_name: str | None = None,
    search_ids: list[str] | None = None,
) -> Proposal:
    """Find metadata for a single track. Return a `Proposal` consisting
    of `TrackMatch` objects.

    `search_artist` and `search_title` may be used to override the item
    metadata in the search query. `search_ids` may be used for restricting the
    search to a list of metadata backend IDs.
    """
    # Holds candidates found so far: keys are (data_source, track_id) pairs,
    # values TrackMatch objects
    candidates: Candidates[TrackMatch] = {}
    rec: Recommendation | None = None

    item = source.items[0]
    # First, try matching by the external source ID.
    trackids = search_ids or [t for t in [source.id] if t]
    if trackids:
        log.debug("Searching for track IDs: {}", ", ".join(trackids))
        for info in metadata_plugins.tracks_for_ids(trackids):
            dist = track_distance(item, info, incl_artist=True)
            candidates[info.identifier] = TrackMatch(dist, info, item)

        # If this is a good match, then don't keep searching.
        rec = _recommendation(_sort_candidates(candidates.values()))
        if rec == Recommendation.strong and not config["import"]["timid"]:
            log.debug("Track ID match.")
            return Proposal(_sort_candidates(candidates.values()), rec)

    # If we're searching by ID, don't proceed.
    if search_ids:
        if candidates:
            assert rec is not None
            return Proposal(_sort_candidates(candidates.values()), rec)
        return Proposal([], Recommendation.none)

    # Search terms.
    search_artist = search_artist or source.artist
    search_name = search_name or source.name
    log.debug("Item search terms: {} - {}", search_artist, search_name)

    # Get and evaluate candidate metadata.
    item_stream = metadata_plugins.item_candidates(
        item, search_artist, search_name
    )
    try:
        for track_info in item_stream:
            dist = track_distance(item, track_info, incl_artist=True)
            match = TrackMatch(dist, track_info, item)
            candidates[track_info.identifier] = match
            if _can_early_stop(match):
                log.debug(
                    "Strong track candidate found (distance {}); stopping search.",
                    dist,
                )
                break
    finally:
        close = getattr(item_stream, "close", None)
        if callable(close):
            close()

    # Sort by distance and return with recommendation.
    log.debug("Found {} candidates.", len(candidates))
    candidates_sorted = _sort_candidates(candidates.values())
    rec = _recommendation(candidates_sorted)
    return Proposal(candidates_sorted, rec)
