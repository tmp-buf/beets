"""Helpers for communicating with the MusicBrainz webservice.

Provides rate-limited HTTP session and convenience methods to fetch and
normalize API responses.

This module centralizes request handling and response shaping so callers can
work with consistently structured data without embedding HTTP or rate-limit
logic throughout the codebase.
"""

from __future__ import annotations

import copy
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from functools import cached_property, wraps
from http import HTTPStatus
from itertools import starmap
from typing import (
    TYPE_CHECKING,
    Any,
    ClassVar,
    Literal,
    NotRequired,
    ParamSpec,
    TypedDict,
    TypeVar,
    Unpack,
)

from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from beets import config, logging, plugins

from . import lookup_cache
from .requests import BeetsHTTPError, RequestHandler, TimeoutAndRetrySession

if TYPE_CHECKING:
    from collections.abc import Callable

    import requests

    from beets.metadata_plugins import IDResponse

    from .._typing import JSONDict

log = logging.getLogger("beets")


LUCENE_SPECIAL_CHAR_PAT = re.compile(r'([-+&|!(){}[\]^"~*?:\\/])')

RELEASE_INCLUDES = [
    "artists",
    "media",
    "recordings",
    "release-groups",
    "labels",
    "artist-credits",
    "aliases",
    "recording-level-rels",
    "work-rels",
    "work-level-rels",
    "artist-rels",
    "isrcs",
    "url-rels",
    "release-rels",
    "genres",
    "tags",
]

RECORDING_INCLUDES = [
    "artists",
    "aliases",
    "isrcs",
    "work-rels",
    "work-level-rels",
    "artist-rels",
]


_CORE_RELEASE_INCLUDES = [
    "artists",
    "media",
    "recordings",
    "release-groups",
    "labels",
    "artist-credits",
    "recording-level-rels",
    "work-rels",
    "work-level-rels",
    "artist-rels",
    "isrcs",
    "release-rels",
]

_LIMITER_SESSION_CLS: type[Any] | None = None


def _get_limiter_session_cls() -> type[Any]:
    global _LIMITER_SESSION_CLS
    if _LIMITER_SESSION_CLS is None:
        from requests_ratelimiter import LimiterMixin

        class LimiterTimeoutSession(LimiterMixin, TimeoutAndRetrySession):
            """HTTP session enforcing MusicBrainz rate limits."""

            def setup_adapter(self) -> None:
                retry = Retry(
                    total=6,
                    backoff_factor=0.5,
                    status_forcelist=[
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        HTTPStatus.BAD_GATEWAY,
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        HTTPStatus.GATEWAY_TIMEOUT,
                        HTTPStatus.TOO_MANY_REQUESTS,
                    ],
                )
                adapter = HTTPAdapter(max_retries=retry)
                self.mount("https://", adapter)
                self.mount("http://", adapter)

        _LIMITER_SESSION_CLS = LimiterTimeoutSession
    return _LIMITER_SESSION_CLS


def _normalize_value(data: Any) -> Any:
    """Fast recursive normalization for MusicBrainz JSON responses."""
    t = type(data)
    if t is dict or isinstance(data, dict):
        output_data: dict[str, Any] = {}
        for k, v in data.items():
            if k == "relations":
                if v:
                    grouped: dict[str, list[dict[str, Any]]] = {}
                    for item in v:
                        target_type = item.get("target-type")
                        rel: dict[str, Any] = {}
                        for rk, rv in item.items():
                            if rk == "target-type":
                                continue
                            nrk = rk.replace("-", "_") if "-" in rk else rk
                            rvt = type(rv)
                            rel[nrk] = (
                                _normalize_value(rv)
                                if (rvt is dict or rvt is list)
                                else rv
                            )
                        key = (
                            f"{target_type.replace('-', '_')}_relations"
                            if target_type
                            else "None_relations"
                        )
                        bucket = grouped.get(key)
                        if bucket is None:
                            grouped[key] = [rel]
                        else:
                            bucket.append(rel)
                    output_data.update(grouped)
            else:
                nk = k.replace("-", "_") if "-" in k else k
                vt = type(v)
                output_data[nk] = (
                    _normalize_value(v) if (vt is dict or vt is list) else v
                )
        return output_data
    if t is list or isinstance(data, list):
        return [
            _normalize_value(i) if (type(i) is dict or type(i) is list) else i
            for i in data
        ]
    return data


Entity = Literal[
    "area",
    "artist",
    "collection",
    "event",
    "genre",
    "instrument",
    "label",
    "place",
    "recording",
    "release",
    "release-group",
    "series",
    "work",
    "url",
]


class LookupKwargs(TypedDict, total=False):
    includes: NotRequired[list[str]]


class PagingKwargs(TypedDict, total=False):
    limit: NotRequired[int]
    offset: NotRequired[int]


class SearchKwargs(PagingKwargs):
    query: NotRequired[str]


class BrowseKwargs(LookupKwargs, PagingKwargs, total=False):
    pass


class BrowseReleaseGroupsKwargs(BrowseKwargs, total=False):
    artist: NotRequired[str]
    collection: NotRequired[str]
    release: NotRequired[str]
    type: NotRequired[str]


class BrowseRecordingsKwargs(BrowseReleaseGroupsKwargs, total=False):
    work: NotRequired[str]


P = ParamSpec("P")
R = TypeVar("R")


class _Period(TypedDict):
    begin: str | None
    end: str | None
    ended: bool


class Alias(_Period):
    locale: str | None
    name: str
    primary: bool | None
    sort_name: str
    type: (
        Literal[
            "Artist name",
            "Label name",
            "Legal name",
            "Recording name",
            "Release name",
            "Release group name",
            "Search hint",
        ]
        | None
    )
    type_id: str | None


class Artist(TypedDict):
    country: str | None
    disambiguation: str
    id: str
    name: str
    sort_name: str
    type: (
        Literal["Character", "Choir", "Group", "Orchestra", "Other", "Person"]
        | None
    )
    type_id: str | None
    aliases: NotRequired[list[Alias]]
    genres: NotRequired[list[Genre]]
    tags: NotRequired[list[Tag]]


class ArtistCredit(TypedDict):
    artist: Artist
    joinphrase: str
    name: str


class Genre(TypedDict):
    count: int
    disambiguation: str
    id: str
    name: str


class Tag(TypedDict):
    count: int
    name: str


ReleaseStatus = Literal[
    "Bootleg",
    "Cancelled",
    "Expunged",
    "Official",
    "Promotion",
    "Pseudo-Release",
    "Withdrawn",
]

ReleasePackaging = Literal[
    "Book",
    "Box",
    "Cardboard/Paper Sleeve",
    "Cassette Case",
    "Clamshell Case",
    "Digibook",
    "Digifile",
    "Digipak",
    "Discbox Slider",
    "Fatbox",
    "Gatefold Cover",
    "Jewel Case",
    "None",
    "Keep Case",
    "Longbox",
    "Metal Tin",
    "Other",
    "Plastic Sleeve",
    "Slidepack",
    "Slipcase",
    "Snap Case",
    "SnapPack",
    "Slim Jewel Case",
    "Super Jewel Box",
]


ReleaseQuality = Literal["high", "low", "normal"]


class ReleaseGroup(TypedDict):
    aliases: list[Alias]
    artist_credit: list[ArtistCredit]
    disambiguation: str
    first_release_date: str
    genres: list[Genre]
    id: str
    primary_type: Literal["Album", "Broadcast", "EP", "Other", "Single"] | None
    primary_type_id: str | None
    secondary_type_ids: list[str]
    secondary_types: list[
        Literal[
            "Audiobook",
            "Audio drama",
            "Compilation",
            "DJ-mix",
            "Demo",
            "Field recording",
            "Interview",
            "Live",
            "Mixtape/Street",
            "Remix",
            "Soundtrack",
            "Spokenword",
        ]
    ]
    tags: list[Tag]
    title: str


class CoverArtArchive(TypedDict):
    artwork: bool
    back: bool
    count: int
    darkened: bool
    front: bool


class TextRepresentation(TypedDict):
    language: str | None
    script: str | None


class Area(TypedDict):
    disambiguation: str
    id: str
    iso_3166_1_codes: list[str]
    iso_3166_2_codes: NotRequired[list[str]]
    name: str
    sort_name: str
    type: None
    type_id: None


class ReleaseEvent(TypedDict):
    area: Area | None
    date: str


class Label(TypedDict):
    aliases: list[Alias]
    disambiguation: str
    genres: list[Genre]
    id: str
    label_code: int | None
    name: str
    sort_name: str
    tags: list[Tag]
    type: (
        Literal[
            "Bootleg Production",
            "Broadcaster",
            "Distributor",
            "Holding",
            "Imprint",
            "Manufacturer",
            "Original Production",
            "Publisher",
            "Reissue Production",
            "Rights Society",
        ]
        | None
    )
    type_id: str | None


class LabelInfo(TypedDict):
    catalog_number: str | None
    label: Label | None


class Url(TypedDict):
    id: str
    resource: str


class RelationBase(_Period):
    attribute_ids: dict[str, str]
    attribute_values: dict[str, str]
    attributes: list[str]
    direction: Literal["backward", "forward"]
    source_credit: str
    target_credit: str
    type_id: str


ArtistRelationType = Literal[
    "arranger",
    "art direction",
    "artwork",
    "composer",
    "conductor",
    "copyright",
    "design",
    "design/illustration",
    "editor",
    "engineer",
    "graphic design",
    "illustration",
    "instrument",
    "instrument arranger",
    "liner notes",
    "lyricist",
    "mastering",
    "misc",
    "mix",
    "mix-DJ",
    "performer",
    "phonographic copyright",
    "photography",
    "previous attribution",
    "producer",
    "programming",
    "recording",
    "remixer",
    "sound",
    "vocal",
    "vocal arranger",
    "writer",
]


class ArtistRelation(RelationBase):
    type: ArtistRelationType
    artist: Artist
    attribute_credits: NotRequired[dict[str, str]]


class UrlRelation(RelationBase):
    type: Literal[
        "IMDB samples",
        "IMDb",
        "allmusic",
        "amazon asin",
        "discography entry",
        "discogs",
        "download for free",
        "fanpage",
        "free streaming",
        "lyrics",
        "other databases",
        "purchase for download",
        "purchase for mail-order",
        "secondhandsongs",
        "show notes",
        "songfacts",
        "streaming",
        "wikidata",
        "wikipedia",
    ]
    url: Url


class WorkRelation(RelationBase):
    type: Literal[
        "adaptation",
        "arrangement",
        "based on",
        "included works",
        "lyrical quotation",
        "medley",
        "musical quotation",
        "named after work",
        "orchestration",
        "other version",
        "parts",
        "revision of",
    ]
    ordering_key: NotRequired[int]
    work: Work


class Work(TypedDict):
    attributes: list[str]
    disambiguation: str
    id: str
    iswcs: list[str]
    language: str | None
    languages: list[str]
    title: str
    type: str | None
    type_id: str | None
    artist_relations: NotRequired[list[ArtistRelation]]
    url_relations: NotRequired[list[UrlRelation]]
    work_relations: NotRequired[list[WorkRelation]]


class Recording(TypedDict):
    aliases: list[Alias]
    artist_credit: list[ArtistCredit]
    disambiguation: str
    id: str
    isrcs: list[str]
    length: int | None
    title: str
    video: bool
    artist_relations: NotRequired[list[ArtistRelation]]
    first_release_date: NotRequired[str]
    genres: NotRequired[list[Genre]]
    tags: NotRequired[list[Tag]]
    url_relations: NotRequired[list[UrlRelation]]
    work_relations: NotRequired[list[WorkRelation]]


class RecordingWithReleases(Recording):
    releases: list[BaseRelease]


class Track(TypedDict):
    artist_credit: list[ArtistCredit]
    id: str
    length: int | None
    number: str
    position: int
    recording: Recording
    title: str


class Medium(TypedDict):
    format: str | None
    format_id: str | None
    id: str
    position: int
    title: str
    track_count: int
    data_tracks: NotRequired[list[Track]]
    pregap: NotRequired[Track]
    track_offset: NotRequired[int]
    tracks: NotRequired[list[Track]]


class ReleaseRelationRelease(TypedDict):
    artist_credit: list[ArtistCredit]
    barcode: str | None
    disambiguation: str
    id: str
    media: list[Medium]
    packaging: ReleasePackaging | None
    packaging_id: str | None
    quality: ReleaseQuality
    release_group: ReleaseGroup | None
    status: ReleaseStatus | None
    status_id: str | None
    text_representation: TextRepresentation
    title: str
    country: NotRequired[str | None]
    date: NotRequired[str]
    release_events: NotRequired[list[ReleaseEvent]]


class ReleaseRelation(RelationBase):
    type: Literal["remaster", "transl-tracklisting", "replaced by"]
    release: ReleaseRelationRelease


class BaseRelease(TypedDict):
    artist_credit: list[ArtistCredit]
    barcode: str | None
    disambiguation: str
    id: str
    packaging: ReleasePackaging | None
    packaging_id: str | None
    status: ReleaseStatus | None
    status_id: str | None
    quality: ReleaseQuality
    text_representation: TextRepresentation
    country: NotRequired[str | None]
    date: NotRequired[str]
    title: str
    release_events: NotRequired[list[ReleaseEvent]]


class Release(BaseRelease):
    aliases: list[Alias]
    asin: str | None
    cover_art_archive: CoverArtArchive
    genres: list[Genre]
    label_info: list[LabelInfo]
    media: list[Medium]
    release_group: ReleaseGroup
    tags: list[Tag]
    artist_relations: NotRequired[list[ArtistRelation]]
    release_relations: NotRequired[list[ReleaseRelation]]
    url_relations: NotRequired[list[UrlRelation]]


def require_one_of(*keys: str) -> Callable[[Callable[P, R]], Callable[P, R]]:
    required = frozenset(keys)

    def deco(func: Callable[P, R]) -> Callable[P, R]:
        @wraps(func)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            # kwargs is a real dict at runtime; safe to inspect here
            if not required & kwargs.keys():
                required_str = ", ".join(sorted(required))
                raise ValueError(
                    f"At least one of {required_str} filter is required"
                )
            return func(*args, **kwargs)

        return wrapper

    return deco


class UnauthorizedMBError(BeetsHTTPError):
    """Raised when the MusicBrainz API returns a 401 Unauthorized response."""

    STATUS = HTTPStatus.UNAUTHORIZED

    def __init__(self, *args, message: str | None = None, **kwargs) -> None:
        super().__init__(
            *args,
            message="Check your musicbrainz.user and musicbrainz.pass configuration",
            **kwargs,
        )


@dataclass
class MusicBrainzAPI(RequestHandler):
    """High-level interface to the MusicBrainz WS/2 API.

    Responsibilities:

    - Configure the API host and request rate from application configuration.
    - Offer helpers to fetch common entity types and to run searches.
    - Normalize MusicBrainz responses so relation lists are grouped by target
      type for easier downstream consumption.

    Documentation: https://musicbrainz.org/doc/MusicBrainz_API
    """

    explicit_http_errors: ClassVar[list[type[BeetsHTTPError]]] = [
        *RequestHandler.explicit_http_errors,
        UnauthorizedMBError,
    ]

    api_host: str = field(init=False)
    rate_limit: float = field(init=False)
    _cache: OrderedDict[Any, JSONDict] = field(
        init=False, default_factory=OrderedDict, repr=False
    )
    _cache_lock: threading.Lock = field(
        init=False, default_factory=threading.Lock, repr=False
    )
    _CACHE_MAXSIZE: ClassVar[int] = 256
    #: Whether responses may go to the persistent lookup cache. Subclasses
    #: that send credentials must turn this off.
    PERSISTENT_CACHE: ClassVar[bool] = True
    _CACHEABLE_ENTITIES: ClassVar[frozenset[str]] = frozenset(
        {
            "area",
            "artist",
            "event",
            "instrument",
            "label",
            "place",
            "recording",
            "release",
            "release-group",
            "series",
            "work",
        }
    )

    def __post_init__(self) -> None:
        mb_config = config["musicbrainz"]
        mb_config.add(
            {
                "host": "musicbrainz.org",
                "https": False,
                "ratelimit": 1,
                "ratelimit_interval": 1,
            }
        )

        hostname = mb_config["host"].as_str()
        if hostname == "musicbrainz.org":
            self.api_host, self.rate_limit = "https://musicbrainz.org", 1.0
        else:
            https = mb_config["https"].get(bool)
            self.api_host = f"http{'s' if https else ''}://{hostname}"
            self.rate_limit = (
                mb_config["ratelimit"].get(int)
                / mb_config["ratelimit_interval"].as_number()
            )

    @cached_property
    def api_root(self) -> str:
        return f"{self.api_host}/ws/2"

    def create_session(self) -> requests.Session:
        return _get_limiter_session_cls()(per_second=self.rate_limit)

    def clear_cache(self) -> None:
        """Clear the in-memory lookup response cache."""
        with self._cache_lock:
            self._cache.clear()

    def request(self, *args, **kwargs) -> requests.Response:
        """Ensure all requests specify JSON response format by default."""
        kwargs.setdefault("params", {})
        kwargs["params"]["fmt"] = "json"
        return super().request(*args, **kwargs)

    def _persistent_cache_kind(
        self, url: str, kwargs: dict[str, Any]
    ) -> str | None:
        """Return the persistent cache kind for a request, or None to skip it.

        Only plain public lookups, browses and searches are cached: no
        authentication, no collections (which are private), no write methods.
        """
        if not self.PERSISTENT_CACHE or set(kwargs) - {"params"}:
            return None
        prefix = f"{self.api_root}/"
        if not url.startswith(prefix):
            return None
        parts = url[len(prefix) :].split("/")
        if parts[0] not in self._CACHEABLE_ENTITIES or len(parts) > 2:
            return None
        if "collection" in (kwargs.get("params") or {}):
            return None
        return lookup_cache.LOOKUP if len(parts) == 2 else lookup_cache.SEARCH

    def get_json(self, *args, **kwargs) -> JSONDict:
        """Fetch JSON data from MusicBrainz and normalize its field names.

        Public responses come from (and go to) the persistent lookup cache,
        which is consulted before the rate limiter.
        """
        url = args[0] if args else kwargs.get("url", "")
        kind = (
            self._persistent_cache_kind(url, kwargs)
            if len(args) <= 1 and "url" not in kwargs
            else None
        )
        # Compute the key parameters now: `request` adds `fmt` to the dict.
        params = dict(kwargs.get("params") or {})
        data = lookup_cache.cached_json(
            "musicbrainz",
            url,
            params,
            lambda: RequestHandler.get_json(self, *args, **kwargs),
            kind,
        )
        return self._normalize_data(data)

    def _get_resource(
        self, resource: str, includes: list[str] | None = None, **kwargs
    ) -> JSONDict:
        """Retrieve and normalize data from the API resource endpoint.

        If requested, includes are appended to the request. The response is
        passed through a normalizer that groups relation entries by their
        target type so that callers receive a consistently structured mapping.
        """
        if includes:
            kwargs["inc"] = "+".join(includes)

        return self.get_json(f"{self.api_root}/{resource}", params=kwargs)

    def _lookup(
        self, entity: Entity, id_: str, **kwargs: Unpack[LookupKwargs]
    ) -> Any:
        includes = kwargs.get("includes")
        cache_key = (entity, id_, tuple(includes) if includes else ())
        with self._cache_lock:
            cached = self._cache.get(cache_key)
            if cached is not None:
                self._cache.move_to_end(cache_key)
                return copy.deepcopy(cached)

        result = self._get_resource(f"{entity}/{id_}", **kwargs)
        with self._cache_lock:
            self._cache[cache_key] = copy.deepcopy(result)
            if len(self._cache) > self._CACHE_MAXSIZE:
                self._cache.popitem(last=False)
        return result

    def _browse(self, entity: Entity, **kwargs) -> list[Any]:
        normalised_entity = entity.replace("-", "_")
        return self._get_resource(entity, **kwargs).get(
            f"{normalised_entity}s", []
        )

    @staticmethod
    def format_search_term(field: str, term: str) -> str:
        """Format a search term for the MusicBrainz API.

        See https://lucene.apache.org/core/4_3_0/queryparser/org/apache/lucene/queryparser/classic/package-summary.html
        """
        if not (term := term.lower().strip()):
            return ""

        term = LUCENE_SPECIAL_CHAR_PAT.sub(r"\\\1", term)
        if field:
            term = f"{field}:({term})"

        return term

    def search(
        self,
        entity: Entity,
        filters: dict[str, str],
        **kwargs: Unpack[SearchKwargs],
    ) -> list[IDResponse]:
        """Search for MusicBrainz entities matching the given filters.

        * Query is constructed by combining the provided filters using AND logic
        * Each filter key-value pair is formatted as 'key:"value"' unless
          - 'key' is empty, in which case only the value is used, '"value"'
          - 'value' is empty, in which case the filter is ignored
        * Values are lowercased and stripped of whitespace.
        """
        query = " ".join(
            filter(None, starmap(self.format_search_term, filters.items()))
        )
        log.debug("Searching for MusicBrainz {}s with: {!r}", entity, query)
        kwargs["query"] = query
        normalised_entity = entity.replace("-", "_")
        return self._get_resource(entity, **kwargs)[f"{normalised_entity}s"]

    @staticmethod
    def _default_release_includes() -> list[str]:
        """Build release includes dynamically, omitting unused heavy relations."""
        has_extract_listeners = bool(
            plugins.BeetsPlugin.listeners.get("mb_album_extract")
            or plugins.BeetsPlugin.listeners.get("mb_track_extract")
        )
        if has_extract_listeners:
            return list(RELEASE_INCLUDES)

        includes = list(_CORE_RELEASE_INCLUDES)
        mb_cfg = config["musicbrainz"]
        try:
            want_genres = bool(mb_cfg["genres"].get())
        except Exception:
            want_genres = False
        if want_genres:
            includes.extend(("genres", "tags"))

        try:
            ext_ids = mb_cfg["external_ids"].get()
            want_urls = isinstance(ext_ids, dict) and any(ext_ids.values())
        except Exception:
            want_urls = False
        if want_urls:
            includes.append("url-rels")

        try:
            want_aliases = bool(config["import"]["languages"].as_str_seq())
        except Exception:
            want_aliases = False
        if want_aliases:
            includes.append("aliases")

        return includes

    def get_release(self, id_: str, **kwargs: Unpack[LookupKwargs]) -> Release:
        """Retrieve a release by its MusicBrainz ID."""
        if "includes" not in kwargs:
            kwargs["includes"] = self._default_release_includes()
        return self._lookup("release", id_, **kwargs)

    def get_recording(
        self, id_: str, **kwargs: Unpack[LookupKwargs]
    ) -> Recording:
        """Retrieve a recording by its MusicBrainz ID."""
        kwargs.setdefault("includes", RECORDING_INCLUDES)
        return self._lookup("recording", id_, **kwargs)

    def get_base_recording_with_releases(
        self, id_: str, **kwargs: Unpack[LookupKwargs]
    ) -> RecordingWithReleases:
        """Retrieve a recording by its MusicBrainz ID."""
        kwargs.setdefault("includes", [])
        kwargs["includes"].append("releases")
        return self._lookup("recording", id_, **kwargs)

    def get_artist(self, id_: str, **kwargs: Unpack[LookupKwargs]) -> Artist:
        """Retrieve an artist by its MusicBrainz ID."""
        return self._lookup("artist", id_, **kwargs)

    def get_work(self, id_: str, **kwargs: Unpack[LookupKwargs]) -> Work:
        """Retrieve a work by its MusicBrainz ID."""
        return self._lookup("work", id_, **kwargs)

    @require_one_of("artist", "collection", "release", "work")
    def browse_recordings(
        self, **kwargs: Unpack[BrowseRecordingsKwargs]
    ) -> list[Recording]:
        """Browse recordings related to the given entities.

        At least one of artist, collection, release, or work must be provided.
        """
        return self._browse("recording", **kwargs)

    @require_one_of("artist", "collection", "release")
    def browse_release_groups(
        self, **kwargs: Unpack[BrowseReleaseGroupsKwargs]
    ) -> list[ReleaseGroup]:
        """Browse release groups related to the given entities.

        At least one of artist, collection, or release must be provided.
        Optionally filter by type (e.g., "album|ep").
        """
        return self._browse("release-group", **kwargs)

    @classmethod
    def _normalize_data(cls, data: Any) -> Any:
        """Normalize MusicBrainz relation structures into easier-to-use shapes."""
        return _normalize_value(data)


class MusicBrainzAPIMixin:
    """Mixin that provides a cached MusicBrainzAPI helper instance."""

    @cached_property
    def mb_api(self) -> MusicBrainzAPI:
        return MusicBrainzAPI()
