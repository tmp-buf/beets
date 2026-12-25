"""Searches for albums in the MusicBrainz database."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from contextlib import suppress
from functools import cached_property
from itertools import product
from typing import TYPE_CHECKING, Any, Literal, NotRequired, TypedDict
from urllib.parse import urljoin

from confuse.exceptions import NotFoundError

from beets import config, plugins, util
from beets.autotag import AlbumInfo, TrackInfo
from beets.autotag.distance import (
    VA_ARTISTS,
    normalize_barcode,
    normalize_media_family,
)
from beets.metadata_plugins import IDResponse, SearchApiMetadataSourcePlugin
from beets.util.deprecation import deprecate_for_user
from beets.util.id_extractors import extract_release_id

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from beets.library import Item
    from beets.metadata_plugins import QueryType, SearchParams
    from beets.ui import Subcommand

    from ._utils.musicbrainz import (
        Alias,
        ArtistCredit,
        ArtistRelation,
        LabelInfo,
        Medium,
        MusicBrainzAPI,
        Recording,
        Release,
        ReleaseGroup,
        UrlRelation,
        WorkRelation,
    )

VARIOUS_ARTISTS_ID = "89ad4ac3-39f7-470e-963a-56509c546377"

BASE_URL = "https://musicbrainz.org/"

FIELDS_TO_MB_KEYS = {
    "barcode": "barcode",
    "catalognum": "catno",
    "country": "country",
    "label": "label",
    "media": "format",
    "year": "date",
    "tracks": "tracks",
    "alias": "alias",
}

BROWSE_INCLUDES = [
    "artist-credits",
    "aliases",
    "work-rels",
    "artist-rels",
    "recording-rels",
    "release-rels",
]
BROWSE_CHUNKSIZE = 100
BROWSE_MAXTRACKS = 500

_CLEAN_ALBUM_BRACKET_RE = re.compile(
    r"\s*[\(\[]\s*(?:(?:19|20)\d{2}\s+)?(?:"
    r"remaster(?:ed)?|super\s+deluxe|deluxe|special|expanded|limited|"
    r"collector'?s|anniversary|bonus(?:\s+tracks?)?|explicit|clean|"
    r"edition|version|reissue|mono|stereo|flac|mp3|wav|alac|aac|web|"
    r"cd\s*\d*|disc\s*\d*|disk\s*\d*|vinyl|lp|24[\s-]?bit|320(?:\s*kbps)?|v0"
    r")\b[^\)\]]*[\)\]]",
    re.IGNORECASE,
)
_CLEAN_ALBUM_HYPHEN_RE = re.compile(
    r"\s+[-\u2013\u2014]\s+(?:(?:19|20)\d{2}\s+)?(?:"
    r"remaster(?:ed)?|super\s+deluxe|deluxe|special|expanded|anniversary|"
    r"bonus|explicit|clean|edition|version|ep|single|disc\s*\d+|cd\s*\d+"
    r")\b.*$",
    re.IGNORECASE,
)
_CLEAN_ALBUM_DISC_RE = re.compile(
    r"\s+(?:cd|disc|disk)\s*\d+\s*$", re.IGNORECASE
)
_CLEAN_ARTIST_FEAT_RE = re.compile(
    r"\s*[\(\[]?\s*\b(?:featuring|feat|ft)\b\.?[\s:].*$", re.IGNORECASE
)
_GENERIC_TRACK_TITLE_RE = re.compile(
    r"^(?:track\s*\d+|\d+|untitled|intro|outro|interlude)$", re.IGNORECASE
)


def _clean_search_album(album: str) -> str:
    """Strip common edition, remaster, disc, and format noise from album names."""
    cleaned = _CLEAN_ALBUM_BRACKET_RE.sub("", album)
    cleaned = _CLEAN_ALBUM_HYPHEN_RE.sub("", cleaned)
    cleaned = _CLEAN_ALBUM_DISC_RE.sub("", cleaned)
    cleaned = " ".join(cleaned.split()).strip(" -\u2013\u2014")
    return cleaned or album


def _clean_search_artist(artist: str) -> str:
    """Strip trailing featuring credits from artist names for fallback search."""
    cleaned = _CLEAN_ARTIST_FEAT_RE.sub("", artist).strip()
    return cleaned or artist


def _plurality_nonempty(values: Iterable[Any]) -> Any:
    """Return the most common truthy value in ``values``, or ``None``."""
    nonempty = [v for v in values if v]
    if not nonempty:
        return None
    val, _ = util.plurality(nonempty)
    return val


UrlSource = Literal[
    "discogs", "bandcamp", "spotify", "deezer", "tidal", "beatport"
]


class ArtistInfo(TypedDict):
    artist: str
    artist_id: str
    artist_sort: str
    artist_credit: str
    artists: list[str]
    artists_ids: list[str]
    artists_sort: list[str]
    artists_credit: list[str]


class ReleaseGroupInfo(TypedDict):
    albumtype: str | None
    albumtypes: list[str]
    releasegroup_id: str
    release_group_title: str | None
    releasegroupdisambig: str | None
    original_year: int | None
    original_month: int | None
    original_day: int | None


class LabelInfoInfo(TypedDict):
    label: str | None
    catalognum: str | None


class ExternalIdsInfo(TypedDict):
    discogs_album_id: NotRequired[str | None]
    bandcamp_album_id: NotRequired[str | None]
    spotify_album_id: NotRequired[str | None]
    deezer_album_id: NotRequired[str | None]
    tidal_album_id: NotRequired[str | None]
    beatport_album_id: NotRequired[str | None]


class WorkRelationsInfo(TypedDict):
    work: str | None
    mb_workid: str | None
    lyricists: list[str] | None
    lyricists_ids: list[str] | None
    composers: list[str] | None
    composers_ids: list[str] | None
    composer_sort: str | None


class ArtistRelationsInfo(TypedDict):
    arrangers: list[str] | None
    arrangers_ids: list[str] | None
    remixers: list[str] | None
    remixers_ids: list[str] | None


def _preferred_alias(
    aliases: list[Alias],
    languages: Sequence[str] | None = None,
    ignored_alias_types: set[str] | None = None,
) -> Alias | None:
    """Select the most appropriate alias based on user preferences."""
    if not aliases:
        return None

    # Search configured locales in order.
    if languages is None:
        languages = config["import"]["languages"].as_str_seq()
    if not languages:
        return None

    # Get any ignored alias types and lower case them to prevent case issues
    if ignored_alias_types is None:
        ignored_alias_types = {
            a.lower()
            for a in config["import"]["ignored_alias_types"].as_str_seq()
        }

    for locale in languages:
        for al in aliases:
            if (
                al["locale"] == locale
                and al["primary"]
                and (al["type"] or "").lower() not in ignored_alias_types
            ):
                return al
    return None


def _key_with_preferred_alias(
    obj: ReleaseGroup | Release | Recording, key: Literal["title"]
) -> str:
    alias = _preferred_alias(obj.get("aliases", []))
    return alias["name"] if alias else obj[key]


def _preferred_release_event(release: Release) -> tuple[str | None, str | None]:
    """Select the most relevant release country and date for matching.

    Fall back to the default release event if a preferred event is not found.
    """
    preferred_countries = config["match"]["preferred"]["countries"].as_str_seq()

    for country in preferred_countries:
        for event in release.get("release_events", []):
            if (area := event["area"]) and country in area["iso_3166_1_codes"]:
                return country, event["date"]

    return release.get("country"), release.get("date")


def _get_date(date_str: str) -> tuple[int | None, int | None, int | None]:
    """Parse a partial `YYYY-MM-DD` string into numeric date parts.

    Missing components are returned as `None`.
    """
    if not date_str:
        return None, None, None

    def _parse_part(part: str) -> int | None:
        try:
            return int(part)
        except ValueError:
            return None

    parts = list(map(_parse_part, date_str.split("-")))

    return (
        parts[0] if len(parts) > 0 else None,
        parts[1] if len(parts) > 1 else None,
        parts[2] if len(parts) > 2 else None,
    )


def _merge_pseudo_and_actual_album(
    pseudo: AlbumInfo, actual: AlbumInfo
) -> AlbumInfo:
    """
    Merges a pseudo release with its actual release.

    This implementation is naive, it doesn't overwrite fields,
    like status or ids.

    According to the ticket PICARD-145, the main release id should be used.
    But the ticket has been in limbo since over a decade now.
    It also suggests the introduction of the tag `musicbrainz_pseudoreleaseid`,
    but as of this field can't be found in any official Picard docs,
    hence why we did not implement that for now.
    """
    merged = pseudo.copy()
    from_actual = {
        k: actual[k]
        for k in [
            "media",
            "mediums",
            "country",
            "catalognum",
            "year",
            "month",
            "day",
            "original_year",
            "original_month",
            "original_day",
            "label",
            "barcode",
            "asin",
            "style",
            "genres",
        ]
    }
    merged.update(from_actual)
    return merged


class MusicBrainzPlugin(SearchApiMetadataSourcePlugin[IDResponse]):
    @cached_property
    def mb_api(self) -> MusicBrainzAPI:
        from ._utils.musicbrainz import MusicBrainzAPI

        return MusicBrainzAPI()

    @cached_property
    def genres_field(self) -> Literal["genres", "tags"]:
        choices: list[Literal["genre", "tag"]] = ["genre", "tag"]
        choice = self.config["genres_tag"].as_choice(choices)
        if choice == "genre":
            return "genres"
        return "tags"

    @cached_property
    def ignored_media(self) -> set[str]:
        return set(config["match"]["ignored_media"].as_str_seq())

    @cached_property
    def ignore_data_tracks(self) -> bool:
        return config["match"]["ignore_data_tracks"].get(bool)

    @cached_property
    def ignore_video_tracks(self) -> bool:
        return config["match"]["ignore_video_tracks"].get(bool)

    @cached_property
    def aliases_as_credits(self) -> bool:
        return self.config["aliases_as_credits"].get(bool)

    def __init__(self) -> None:
        """Set up the python-musicbrainz-ngs module according to settings
        from the beets configuration. This should be called at startup.
        """
        super().__init__()
        self.config.add(
            {
                "genres": False,
                "genres_tag": "genre",
                "genres_max": 3,
                "genres_min_votes": 1,
                "external_ids": {
                    "discogs": False,
                    "bandcamp": False,
                    "spotify": False,
                    "deezer": False,
                    "tidal": False,
                },
                "extra_tags": [],
                "aliases_as_credits": False,
            }
        )
        # TODO: Remove in 3.0.0
        with suppress(NotFoundError):
            self.config["search_limit"] = self.config["searchlimit"].get()
            deprecate_for_user(
                self._log,
                "'musicbrainz.searchlimit' configuration option",
                "'musicbrainz.search_limit'",
            )

    def commands(self) -> list[Subcommand]:
        from ._utils.mbgenres import make_command

        return [make_command(self)]

    def _parse_artist_credits(
        self, artist_credits: list[ArtistCredit]
    ) -> ArtistInfo:
        """Normalize MusicBrainz artist-credit data into tag-friendly fields.

        MusicBrainz represents credits as a sequence of credited artists, each
        with a display name and a `joinphrase` (for example `' & '`, `' feat.
        '`, or `''`). This helper converts that structured representation into
        both:

        - Single string values suitable for common tags (concatenated names with
          joinphrases preserved).
        - Parallel lists that keep the per-artist granularity for callers that
          need to reason about individual credited artists.

        When available, a preferred alias is used for the canonical artist name,
        sort name and the credit name.
        """
        artist_parts: list[str] = []
        artist_sort_parts: list[str] = []
        artist_credit_parts: list[str] = []
        artists: list[str] = []
        artists_sort: list[str] = []
        artists_credit: list[str] = []
        artists_ids: list[str] = []

        for el in artist_credits:
            artists_ids.append(el["artist"]["id"])
            alias = _preferred_alias(
                el["artist"].get("aliases", []),
                getattr(self, "_alias_languages", None),
                getattr(self, "_alias_ignored", None),
            )
            artist_object = alias or el["artist"]
            credit_artist_object = (
                alias if (alias and self.aliases_as_credits) else el
            )

            joinphrase = el["joinphrase"]
            for name, parts, multi in (
                (artist_object["name"], artist_parts, artists),
                (artist_object["sort_name"], artist_sort_parts, artists_sort),
                (
                    credit_artist_object["name"],
                    artist_credit_parts,
                    artists_credit,
                ),
            ):
                parts.extend([name, joinphrase])
                multi.append(name)

        return {
            "artist": "".join(artist_parts),
            "artist_id": artists_ids[0],
            "artist_sort": "".join(artist_sort_parts),
            "artist_credit": "".join(artist_credit_parts),
            "artists": artists,
            "artists_ids": artists_ids,
            "artists_sort": artists_sort,
            "artists_credit": artists_credit,
        }

    @staticmethod
    def _parse_work_relations(
        relations: list[WorkRelation],
    ) -> WorkRelationsInfo:
        """Extract composer and lyricist credits from work relations.

        Traverses performance-type relations to collect associated artist
        credits, separating them into composers and lyricists along with
        their MusicBrainz IDs and sort names.
        """
        lyricists: list[str] = []
        lyricists_ids: list[str] = []
        composers: list[str] = []
        composers_ids: list[str] = []
        composer_sort: list[str] = []

        artist_relations = [
            ar
            for r in relations
            if r["type"] == "performance"
            for ar in r["work"].get("artist_relations", [])
        ]
        for artist_relation in artist_relations:
            rel_type = artist_relation["type"]
            if rel_type == "lyricist":
                lyricists.append(artist_relation["artist"]["name"])
                lyricists_ids.append(artist_relation["artist"]["id"])
            elif rel_type == "composer":
                composers.append(artist_relation["artist"]["name"])
                composers_ids.append(artist_relation["artist"]["id"])
                composer_sort.append(artist_relation["artist"]["sort_name"])

        return {
            # TODO: double-check if we should really use the last work here
            "work": relations[-1]["work"]["title"] if relations else None,
            "mb_workid": relations[-1]["work"]["id"] if relations else None,
            "lyricists": lyricists or None,
            "lyricists_ids": lyricists_ids or None,
            "composers": composers or None,
            "composers_ids": composers_ids or None,
            "composer_sort": ", ".join(composer_sort) or None,
        }

    @staticmethod
    def _parse_artist_relations(
        relations: list[ArtistRelation],
    ) -> ArtistRelationsInfo:
        """Extract arranger and remixer credits from artist relations.

        Traverses recording-level artist relations to collect associated artist
        credits, separating them into arrangers and remixers along with their
        MusicBrainz IDs.
        """
        arrangers: list[str] = []
        arrangers_ids: list[str] = []
        remixers: list[str] = []
        remixers_ids: list[str] = []

        for artist_relation in relations:
            rel_type = artist_relation["type"]
            if rel_type == "arranger":
                arrangers.append(artist_relation["artist"]["name"])
                arrangers_ids.append(artist_relation["artist"]["id"])
            elif rel_type == "remixer":
                remixers.append(artist_relation["artist"]["name"])
                remixers_ids.append(artist_relation["artist"]["id"])

        return {
            "arrangers": arrangers or None,
            "arrangers_ids": arrangers_ids or None,
            "remixers": remixers or None,
            "remixers_ids": remixers_ids or None,
        }

    def track_info(self, recording: Recording) -> TrackInfo:
        """Build a `TrackInfo` object from a MusicBrainz recording payload.

        This is the main translation layer between MusicBrainz's recording model
        and beets' internal autotag representation. It gathers core identifying
        metadata (title, MBIDs, URLs), timing information, and artist-credit
        fields, then enriches the result with relationship-derived roles (such
        as remixers and arrangers) and work-level credits (such as lyricists and
        composers).
        """
        title = (
            alias["name"]
            if (
                alias := _preferred_alias(
                    recording.get("aliases", []),
                    getattr(self, "_alias_languages", None),
                    getattr(self, "_alias_ignored", None),
                )
            )
            else recording["title"]
        )

        info = TrackInfo(
            title=title,
            track_id=recording["id"],
            data_source=self.data_source,
            data_url=urljoin(BASE_URL, f"recording/{recording['id']}"),
            length=(
                length / 1000.0 if (length := recording["length"]) else None
            ),
            trackdisambig=recording["disambiguation"] or None,
            isrc=(
                ";".join(isrcs) if (isrcs := recording.get("isrcs")) else None
            ),
            **self._parse_artist_credits(recording["artist_credit"]),
            **self._parse_work_relations(recording.get("work_relations", [])),
            **self._parse_artist_relations(
                recording.get("artist_relations", [])
            ),
        )

        # Supplementary fields provided by plugins
        extra_trackdatas = plugins.send("mb_track_extract", data=recording)
        for extra_trackdata in extra_trackdatas:
            info.update(extra_trackdata)

        return info

    @staticmethod
    def _parse_release_group(release_group: ReleaseGroup) -> ReleaseGroupInfo:
        albumtype = None
        albumtypes = []
        if reltype := release_group["primary_type"]:
            albumtype = reltype.lower()
            albumtypes.append(albumtype)

        year, month, day = _get_date(release_group["first_release_date"])
        return ReleaseGroupInfo(
            albumtype=albumtype,
            albumtypes=[
                *albumtypes,
                *(st.lower() for st in release_group["secondary_types"]),
            ],
            releasegroup_id=release_group["id"],
            release_group_title=_key_with_preferred_alias(
                release_group, key="title"
            ),
            releasegroupdisambig=release_group["disambiguation"] or None,
            original_year=year,
            original_month=month,
            original_day=day,
        )

    @staticmethod
    def _parse_label_infos(label_infos: list[LabelInfo]) -> LabelInfoInfo:
        catalognum = label = None
        if label_infos:
            label_info = label_infos[0]
            catalognum = label_info["catalog_number"]
            if (_label := label_info["label"]) and (
                label_name := _label["name"]
            ) != "[no label]":
                label = label_name

        return {"label": label, "catalognum": catalognum}

    def _parse_genres(self, release: Release) -> list[str] | None:
        if self.config["genres"] and (
            genres := [
                *release["release_group"][self.genres_field],
                *release[self.genres_field],
            ]
        ):
            count_by_genre: dict[str, int] = defaultdict(int)
            for genre in genres:
                count_by_genre[genre["name"]] += genre["count"]

            return [
                g
                for g, _ in sorted(count_by_genre.items(), key=lambda g: -g[1])
            ]

        return None

    def _parse_external_ids(
        self, url_relations: list[UrlRelation]
    ) -> ExternalIdsInfo:
        """Extract configured external release ids from MusicBrainz URLs.

        MusicBrainz releases can include `url_relations` pointing to third-party
        sites (for example Bandcamp or Discogs). This helper filters those URL
        relations to only the sources enabled in configuration, then derives a
        stable external identifier from each matching URL.
        """
        external_ids = self.config["external_ids"].get()
        wanted_sources: set[UrlSource] = {
            site for site, wanted in external_ids.items() if wanted
        }
        url_by_source: dict[UrlSource, str] = {}
        for source, url_relation in product(wanted_sources, url_relations):
            if f"{source}.com" in (target := url_relation["url"]["resource"]):
                url_by_source[source] = target
                self._log.debug(
                    "Found link to {} release via MusicBrainz",
                    source.capitalize(),
                )

        return {
            f"{source}_album_id": extract_release_id(source, url)
            for source, url in url_by_source.items()
        }  # type: ignore[return-value]

    def get_tracks_from_medium(self, medium: Medium) -> Iterable[TrackInfo]:
        all_tracks = []
        if pregap := medium.get("pregap"):
            all_tracks.append(pregap)

        all_tracks.extend(medium.get("tracks", []))

        if not self.ignore_data_tracks:
            all_tracks.extend(medium.get("data_tracks", []))

        valid_tracks = [
            t
            for t in all_tracks
            if (
                # skip data tracks without titles
                t["recording"]["title"] != "[data track]"
                # and video tracks if we're configured to ignore them
                and not (self.ignore_video_tracks and t["recording"]["video"])
            )
        ]
        medium_data = {
            "medium": medium["position"],
            "medium_total": len(valid_tracks),
            "disctitle": medium["title"],
            "media": medium["format"],
        }
        for track in valid_tracks:
            # make a copy since we need to modify it with track-level overrides
            recording = track["recording"].copy()
            # Prefer track data, where present, over recording data.
            recording["length"] = track["length"] or recording["length"]
            recording["artist_credit"] = (
                track["artist_credit"] or recording["artist_credit"]
            )
            if track["title"] and not _preferred_alias(
                recording.get("aliases", []),
                getattr(self, "_alias_languages", None),
                getattr(self, "_alias_ignored", None),
            ):
                recording["title"] = track["title"]

            ti = self.track_info(recording)
            ti.update(
                medium_index=int(track["position"]),
                release_track_id=track["id"],
                track_alt=track["number"],
                **medium_data,
            )

            yield ti

    def _ensure_complete_recordings(self, release: Release) -> None:
        """Patch a release's tracks with full recording data from the API.

        The MusicBrainz API silently omits relation data for releases
        exceeding a track threshold. This method detects that case and
        re-fetches recordings in paginated chunks, then mutates the
        release in-place so callers always see complete data.
        """
        track_count = sum(len(m.get("tracks", [])) for m in release["media"])
        if track_count > BROWSE_MAXTRACKS:
            self._log.debug("Album {} has too many tracks", release["id"])
            recordings: list[Recording] = []
            for i in range(0, track_count, BROWSE_CHUNKSIZE):
                self._log.debug("Retrieving tracks starting at {}", i)
                recordings.extend(
                    self.mb_api.browse_recordings(
                        release=release["id"],
                        limit=BROWSE_CHUNKSIZE,
                        includes=BROWSE_INCLUDES,
                        offset=i,
                    )
                )
            recording_by_id = {r["id"]: r for r in recordings}
            for medium in release["media"]:
                for track in medium["tracks"]:
                    track["recording"] = recording_by_id[
                        track["recording"]["id"]
                    ]

    @staticmethod
    def _album_media(medias: set[str | None]) -> str | None:
        """Return the release's media for the album.

        The media's shared format, else their common base when they differ only
        in a parenthetical (the layers of a hybrid SACD or the sides of
        a DualDisc), else ``Media``.
        """
        if len(medias) == 1:
            return medias.pop()

        bases = {m.partition(" (")[0] if m else None for m in medias}
        return bases.pop() if len(bases) == 1 else "Media"

    def album_info(self, release: Release) -> AlbumInfo:
        """Takes a MusicBrainz release result dictionary and returns a beets
        AlbumInfo object containing the interesting data about that release.
        """
        self._ensure_complete_recordings(release)

        # Basic info.
        valid_media = [
            m for m in release["media"] if m["format"] not in self.ignored_media
        ]
        # Snapshot alias config once per release instead of per track/artist.
        languages = config["import"]["languages"].as_str_seq()
        ignored_alias_types = (
            {
                a.lower()
                for a in config["import"]["ignored_alias_types"].as_str_seq()
            }
            if languages
            else set()
        )
        self._alias_languages: Sequence[str] | None = languages
        self._alias_ignored: set[str] | None = ignored_alias_types
        try:
            track_infos: list[TrackInfo] = []
            for medium in valid_media:
                track_infos.extend(self.get_tracks_from_medium(medium))
        finally:
            self._alias_languages = None
            self._alias_ignored = None

        for index, track_info in enumerate(track_infos, 1):
            track_info.index = index

        release_title = _key_with_preferred_alias(release, key="title")
        info = AlbumInfo(
            **self._parse_artist_credits(release["artist_credit"]),
            album=release_title,
            album_id=release["id"],
            tracks=track_infos,
            media=self._album_media({t.media for t in track_infos}),
            mediums=len(release["media"]),
            data_source=self.data_source,
            data_url=urljoin(BASE_URL, f"release/{release['id']}"),
            barcode=release.get("barcode"),
            genres=self._parse_genres(release),
            script=release["text_representation"]["script"],
            language=release["text_representation"]["language"],
            asin=release["asin"],
            albumstatus=release["status"],
            albumdisambig=release["disambiguation"] or None,
            **self._parse_release_group(release["release_group"]),
            **self._parse_label_infos(release["label_info"]),
            **self._parse_external_ids(release.get("url_relations", [])),
        )
        info.va = info.artist_id == VARIOUS_ARTISTS_ID
        if info.va:
            va_name = config["va_name"].as_str()
            info.artist = va_name
            info.artist_sort = va_name
            info.artists = [va_name]
            info.artists_sort = [va_name]
            info.artist_credit = va_name
            info.artists_credit = [va_name]

        # Release events.
        info.country, release_date = _preferred_release_event(release)
        info.year, info.month, info.day = (
            _get_date(release_date)
            if release_date
            else (info.original_year, info.original_month, info.original_day)
        )

        extra_albumdatas = plugins.send("mb_album_extract", data=release)
        for extra_albumdata in extra_albumdatas:
            info.update(extra_albumdata)

        return info

    @cached_property
    def extra_mb_field_by_tag(self) -> dict[str, str]:
        """Map configured extra tags to their MusicBrainz API field names.

        Process user configuration to determine which additional MusicBrainz
        fields should be included in search queries.
        """
        mb_field_by_tag = {
            t: FIELDS_TO_MB_KEYS[t]
            for t in self.config["extra_tags"].as_str_seq()
            if t in FIELDS_TO_MB_KEYS
        }
        if mb_field_by_tag:
            self._log.debug("Additional search terms: {}", mb_field_by_tag)

        return mb_field_by_tag

    def get_album_criteria(
        self, items: Sequence[Item], artist: str, album: str, va_likely: bool
    ) -> dict[str, str]:
        criteria = {"release": album} | (
            {"arid": VARIOUS_ARTISTS_ID} if va_likely else {"artist": artist}
        )

        for tag, mb_field in self.extra_mb_field_by_tag.items():
            if tag == "tracks":
                value = str(len(items))
            elif tag == "alias":
                value = album
            else:
                most_common, _ = util.plurality(i.get(tag) for i in items)
                value = str(most_common)
                if tag == "catalognum":
                    value = value.replace(" ", "")

            criteria[mb_field] = value

        return criteria

    def get_search_query_with_filters(
        self,
        query_type: QueryType,
        items: Sequence[Item],
        artist: str,
        name: str,
        va_likely: bool,
    ) -> tuple[str, dict[str, str]]:
        """Build MusicBrainz criteria filters for album and recording search."""

        if query_type == "album":
            criteria = self.get_album_criteria(items, artist, name, va_likely)
        else:
            criteria = {"artist": artist, "recording": name, "alias": name}

        return "", {
            k: _v for k, v in criteria.items() if (_v := v.lower().strip())
        }

    def _rank_release_search_results(
        self, items: Sequence[Item], results: Sequence[IDResponse]
    ) -> Sequence[IDResponse]:
        """Pre-rank MusicBrainz release search hits using metadata already
        present in the search response so the best candidate is fetched first.
        """
        if len(results) <= 1 or not items:
            return results

        item_count = len(items)
        preferred_countries = [
            c.upper()
            for c in config["match"]["preferred"]["countries"].as_str_seq()
        ]
        preferred_media = [
            m.lower()
            for m in config["match"]["preferred"]["media"].as_str_seq()
        ]
        item_barcode = normalize_barcode(
            _plurality_nonempty(i.get("barcode") for i in items)
        )
        raw_catno = _plurality_nonempty(i.get("catalognum") for i in items)
        item_catno = (
            re.sub(r"[\s-]+", "", str(raw_catno)).upper() if raw_catno else ""
        )
        item_disctotal = _plurality_nonempty(i.get("disctotal") for i in items)
        item_year = _plurality_nonempty(i.get("year") for i in items)
        item_year_str = str(item_year) if item_year else ""
        item_media_family = normalize_media_family(
            _plurality_nonempty(i.get("media") for i in items)
        )

        def score_hit(idx_and_hit: tuple[int, IDResponse]) -> tuple[int, ...]:
            idx, hit = idx_and_hit
            h: Any = hit
            # 1. Exact barcode match (normalized UPC/EAN)
            hit_barcode = normalize_barcode(h.get("barcode"))
            barcode_bonus = (
                1 if item_barcode and hit_barcode == item_barcode else 0
            )
            # 2. Exact catalog number match
            catno_bonus = 0
            if item_catno and (label_infos := h.get("label_info")):
                for li in label_infos:
                    cn = li.get("catalog_number")
                    if (
                        cn
                        and re.sub(r"[\s-]+", "", str(cn)).upper() == item_catno
                    ):
                        catno_bonus = 1
                        break
            # 3. Exact track count match (strongly predicts winning release)
            media = h.get("media") or ()
            hit_tracks = h.get("track_count")
            if hit_tracks is None and media:
                hit_tracks = sum(m.get("track_count", 0) for m in media)
            track_exact = 1 if hit_tracks == item_count else 0
            track_diff = (
                -abs(hit_tracks - item_count)
                if hit_tracks is not None
                else -999
            )
            # 4. Preferred country / media priority
            country_rank = 0
            if preferred_countries and (c := h.get("country")):
                cu = str(c).upper()
                if cu in preferred_countries:
                    country_rank = len(
                        preferred_countries
                    ) - preferred_countries.index(cu)
            media_rank = 0
            if media:
                fmts = {str(m.get("format") or "").lower() for m in media}
                if preferred_media:
                    for rank_idx, pref in enumerate(preferred_media):
                        if any(pref in f for f in fmts):
                            media_rank = len(preferred_media) - rank_idx
                            break
                elif item_media_family and any(
                    normalize_media_family(f) == item_media_family
                    for f in fmts
                    if f
                ):
                    media_rank = 1
            # 5. Disc count, release year, and official status signals
            disc_exact = (
                1 if item_disctotal and len(media) == item_disctotal else 0
            )
            hit_date = str(h.get("date") or "")
            year_bonus = (
                1 if item_year_str and hit_date.startswith(item_year_str) else 0
            )
            status = h.get("status")
            if status == "Official":
                official_bonus = 1
            elif status in ("Bootleg", "Pseudo-Release"):
                official_bonus = -1
            else:
                official_bonus = 0
            # 6. Lucene search score (if present) and original order tiebreak
            lucene_score = int(h.get("score") or 0)
            return (
                barcode_bonus,
                catno_bonus,
                track_exact,
                country_rank,
                media_rank,
                disc_exact,
                year_bonus,
                official_bonus,
                track_diff,
                lucene_score,
                -idx,
            )

        ranked = sorted(enumerate(results), key=score_hit, reverse=True)
        return [hit for _, hit in ranked]

    def _recording_fallback_release_ids(
        self, items: Sequence[Item], artist: str, limit: int
    ) -> list[str]:
        """Recover candidate release IDs by searching recording titles when
        album tags are missing.
        """
        sample_titles = [
            t.strip()
            for i in items
            if (t := (i.title or "").strip())
            and len(t) >= 4
            and not _GENERIC_TRACK_TITLE_RE.match(t)
        ]
        if not sample_titles:
            return []
        # Prefer the most distinctive (longest) track titles, up to 2 queries.
        sample_titles = sorted(
            dict.fromkeys(sample_titles), key=len, reverse=True
        )[:2]

        clean_artist = _clean_search_artist(artist)
        use_artist = bool(
            clean_artist and clean_artist.lower() not in VA_ARTISTS
        )
        release_counts: Counter[str] = Counter()
        release_track_diff: dict[str, int] = {}
        item_count = len(items)

        for title in sample_titles:
            filters = {"recording": title}
            if use_artist:
                filters["artist"] = clean_artist
            recs = self._search_api("track", "", filters, limit=15)
            seen_in_rec: set[str] = set()
            for rec in recs:
                rec_any: Any = rec
                for rel in rec_any.get("releases") or ():
                    rid = rel.get("id")
                    if not rid or rid in seen_in_rec:
                        continue
                    seen_in_rec.add(rid)
                    release_counts[rid] += 1
                    tc = rel.get("track_count")
                    if tc is not None:
                        release_track_diff[rid] = abs(tc - item_count)

        ranked_ids = sorted(
            release_counts,
            key=lambda rid: (
                release_counts[rid],
                -release_track_diff.get(rid, 999),
            ),
            reverse=True,
        )
        return ranked_ids[:limit]

    def candidates(
        self, items: Sequence[Item], artist: str, album: str, va_likely: bool
    ) -> Iterable[AlbumInfo]:
        search_limit = self.config["search_limit"].get(int)
        pool_limit = min(max(search_limit * 5, 25), 100)
        seen_ids: set[str] = set()

        def _yield_ranked(
            hits: Sequence[IDResponse], max_items: int
        ) -> Iterable[AlbumInfo]:
            ranked = self._rank_release_search_results(items, hits)
            count = 0
            for hit in ranked:
                if count >= max_items:
                    break
                rid = hit["id"]
                if rid in seen_ids:
                    continue
                seen_ids.add(rid)
                info = self.album_for_id(rid)
                if info is not None:
                    count += 1
                    yield info

        # Stage 0: Direct barcode lookup when items carry a plausible barcode.
        raw_barcode = _plurality_nonempty(i.get("barcode") for i in items)
        norm_barcode = normalize_barcode(raw_barcode)
        if (
            len(norm_barcode) >= 8
            and "barcode" not in self.extra_mb_field_by_tag
        ):
            barcode_hits = self._search_api(
                "album",
                "",
                {"barcode": str(raw_barcode).strip()},
                limit=min(pool_limit, 10),
            )
            yield from _yield_ranked(barcode_hits, min(search_limit, 3))

        # Stage 1: Primary search using wider pool in the same single HTTP call.
        query, filters = self.get_search_query_with_filters(
            "album", items, artist, album, va_likely
        )
        results = self._search_api("album", query, filters, limit=pool_limit)
        yield from _yield_ranked(results, search_limit)

        # Stage 2: Lazy fallbacks — only executed if the caller keeps iterating
        # because earlier candidates did not yield a strong early-stop match.
        clean_album = _clean_search_album(album)
        clean_artist = _clean_search_artist(artist)
        fallback_cap = min(search_limit, 3)

        # 2a: Cleaned album/artist terms (strips remaster/deluxe/format/feat.).
        if clean_album and (
            clean_album.lower() != album.lower()
            or clean_artist.lower() != artist.lower()
        ):
            q2, f2 = self.get_search_query_with_filters(
                "album", items, clean_artist, clean_album, va_likely
            )
            cleaned_hits = self._search_api("album", q2, f2, limit=pool_limit)
            yield from _yield_ranked(cleaned_hits, fallback_cap)

        # 2b: Flip VA assumption if primary search did not satisfy.
        if (
            va_likely
            and clean_album
            and clean_artist
            and clean_artist.lower() not in VA_ARTISTS
        ):
            q_non_va, f_non_va = self.get_search_query_with_filters(
                "album", items, clean_artist, clean_album, False
            )
            non_va_hits = self._search_api(
                "album", q_non_va, f_non_va, limit=pool_limit
            )
            yield from _yield_ranked(non_va_hits, fallback_cap)
        elif (
            not va_likely
            and not results
            and clean_album
            and len(
                {a for i in items if (a := (i.artist or "").strip().lower())}
            )
            > 1
        ):
            q_va, f_va = self.get_search_query_with_filters(
                "album", items, "", clean_album, True
            )
            va_hits = self._search_api("album", q_va, f_va, limit=pool_limit)
            yield from _yield_ranked(va_hits, fallback_cap)

        # 2c: Direct catalog number lookup when primary search returned nothing.
        if (
            not results
            and "catalognum" not in self.extra_mb_field_by_tag
            and (
                raw_catno := _plurality_nonempty(
                    i.get("catalognum") for i in items
                )
            )
        ):
            catno = str(raw_catno).replace(" ", "").strip()
            if len(catno) >= 4:
                cat_hits = self._search_api(
                    "album", "", {"catno": catno.lower()}, limit=10
                )
                yield from _yield_ranked(cat_hits, fallback_cap)

        # 2d: Album + track-count search without artist filter when primary
        # returned nothing (handles misspelled/localized/collab artist tags).
        if not results and clean_album and items:
            relaxed_hits = self._search_api(
                "album",
                "",
                {
                    "release": clean_album.lower().strip(),
                    "tracks": str(len(items)),
                },
                limit=pool_limit,
            )
            yield from _yield_ranked(relaxed_hits, fallback_cap)

        # 2e: Recording-title fallback when album tag is completely missing.
        if not clean_album and items:
            for rid in self._recording_fallback_release_ids(
                items, artist, fallback_cap
            ):
                if rid in seen_ids:
                    continue
                seen_ids.add(rid)
                info = self.album_for_id(rid)
                if info is not None:
                    yield info

    def get_search_response(self, params: SearchParams) -> Sequence[IDResponse]:
        """Search MusicBrainz and return release or recording result mappings."""

        mb_entity: Literal["release", "recording"] = (
            "release" if params.query_type == "album" else "recording"
        )
        return self.mb_api.search(
            mb_entity, dict(params.filters), limit=params.limit
        )

    def album_for_id(self, album_id: str) -> AlbumInfo | None:
        """Fetches an album by its MusicBrainz ID and returns an AlbumInfo
        object or None if the album is not found. May raise a
        MusicBrainzAPIError.
        """
        self._log.debug("Requesting MusicBrainz release {}", album_id)
        if not (albumid := self._extract_id(album_id)):
            self._log.debug("Invalid MBID ({}).", album_id)
            return None

        # A 404 error here is fine. e.g. re-importing a release that has
        # been deleted on MusicBrainz.
        from ._utils.requests import HTTPNotFoundError

        try:
            original_release = self.mb_api.get_release(albumid)
        except HTTPNotFoundError:
            self._log.debug("Release {} not found on MusicBrainz.", albumid)
            return None

        album = self.album_info(original_release)

        if original_release["status"] == "Pseudo-Release":
            linked_releases = (
                rel
                for rel in original_release.get("release_relations", [])
                if (
                    rel["type"] == "transl-tracklisting"
                    and rel["direction"] == "backward"
                )
            )
            if rel := next(linked_releases, None):
                actual_release = self.mb_api.get_release(rel["release"]["id"])
                album = _merge_pseudo_and_actual_album(
                    album, self.album_info(actual_release)
                )

        return album

    def track_for_id(self, track_id: str) -> TrackInfo | None:
        """Fetches a track by its MusicBrainz ID. Returns a TrackInfo object
        or None if no track is found. May raise a MusicBrainzAPIError.
        """
        if not (trackid := self._extract_id(track_id)):
            self._log.debug("Invalid MBID ({}).", track_id)
            return None

        from ._utils.requests import HTTPNotFoundError

        with suppress(HTTPNotFoundError):
            return self.track_info(self.mb_api.get_recording(trackid))

        return None
