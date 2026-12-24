from __future__ import annotations

import datetime
import re
from functools import cache, lru_cache, total_ordering
from typing import TYPE_CHECKING, Any, NamedTuple

from jellyfish import levenshtein_distance
from unidecode import unidecode

from beets import config, metadata_plugins, plugins
from beets.util import as_string, cached_classproperty
from beets.util.color import colorize

if TYPE_CHECKING:
    from collections.abc import Iterator, KeysView

    from beets.library import Item
    from beets.util import Likelies
    from beets.util.color import ColorName

    from .hooks import AlbumInfo, TrackInfo

# Candidate distance scoring.

# Artist signals that indicate "various artists". These are used at the
# album level to determine whether a given release is likely a VA
# release and also on the track level to to remove the penalty for
# differing artists.
VA_ARTISTS = ("", "various artists", "various", "va", "unknown")

# Parameters for string distance function.
# Words that can be moved to the end of a string using a comma.
SD_END_WORDS = ["the", "a", "an"]
# Reduced weights for certain portions of the string.
SD_PATTERNS = [
    (r"^the ", 0.1),
    (r"[\[\(]?(ep|single)[\]\)]?", 0.0),
    (r"[\[\(]?\b(featuring|feat|ft)\b[\. :].+", 0.1),
    (
        (
            r"\s+[-\u2013\u2014]\s+(?:\d{4}\s+)?(?:"
            r"remaster(?:ed)?|deluxe|bonus|special|expanded|anniversary|"
            r"collector'?s|radio\s+edit|single\s+version|album\s+version|"
            r"original\s+mix|extended\s+mix|live|mono|stereo|explicit|clean|"
            r"acoustic|instrumental|demo|edit|version)\b.*"
        ),
        0.2,
    ),
    (r"\(.*?\)", 0.3),
    (r"\[.*?\]", 0.3),
    (r"(, )?(pt\.|part) .+", 0.2),
]
# Replacements to use before testing distance.
SD_REPLACE = [(r"&", "and"), (r"\b(?:feat|ft)\b\.?", "featuring")]

_NON_ALNUM_RE = re.compile(r"[^a-z0-9]")
_NON_DIGIT_RE = re.compile(r"\D")
_FEAT_EXTRACT_RE = re.compile(
    r"\s*[\(\[]?\s*\b(?:featuring|feat|ft)\b\.?[\s:]+([^\)\]]+)[\)\]]?\s*$",
    re.IGNORECASE,
)
_MEDIA_FAMILIES: dict[str, str] = {
    # Digital / streaming / file formats
    "digital media": "digital",
    "digital": "digital",
    "web": "digital",
    "web release": "digital",
    "flac": "digital",
    "mp3": "digital",
    "aac": "digital",
    "alac": "digital",
    "ogg": "digital",
    "opus": "digital",
    "wav": "digital",
    "lossless": "digital",
    "file": "digital",
    "download": "digital",
    # Optical / CD formats
    "cd": "cd",
    "cd-r": "cd",
    "cdr": "cd",
    "compact disc": "cd",
    "cd album": "cd",
    "enhanced cd": "cd",
    "hdcd": "cd",
    "shm-cd": "cd",
    "blu-spec cd": "cd",
    # Vinyl formats
    "vinyl": "vinyl",
    '12" vinyl': "vinyl",
    '10" vinyl': "vinyl",
    '7" vinyl': "vinyl",
    "lp": "vinyl",
    "2xlp": "vinyl",
    # Tape / cassette formats
    "cassette": "cassette",
    "tape": "cassette",
    "mc": "cassette",
}


def normalize_barcode(barcode: str | None) -> str:
    """Normalize UPC/EAN barcodes by stripping non-digits and leading zeros."""
    if not barcode:
        return ""
    return _NON_DIGIT_RE.sub("", str(barcode)).lstrip("0")


def normalize_isrcs(isrc: str | None) -> frozenset[str]:
    """Split and normalize one or more ISRC codes."""
    if not isrc:
        return frozenset()
    parts = re.split(r"[;,/\s]+", str(isrc))
    normalized = {
        _NON_ALNUM_RE.sub("", p.lower()).upper() for p in parts if p.strip()
    }
    return frozenset(p for p in normalized if p)


def normalize_media_family(media: str | None) -> str:
    """Map common media tags (e.g. WEB, FLAC, LP) to canonical media families."""
    if not media:
        return ""
    low = re.sub(r"^\d+x", "", str(media).strip().lower()).strip()
    return _MEDIA_FAMILIES.get(low, low)


def extract_feat_guest(title: str | None) -> tuple[str | None, str]:
    """Return ``(title_without_feat, normalized_guest)`` if ``title`` ends with
    a featuring clause, else ``(title, "")``.
    """
    if not title:
        return title, ""
    m = _FEAT_EXTRACT_RE.search(title)
    if not m:
        return title, ""
    guest = _norm_basic(m.group(1))
    if not guest:
        return title, ""
    return title[: m.start()].strip(), guest


def resolve_cross_field_feat_titles(
    item_title: str | None,
    item_artist: str | None,
    track_title: str | None,
    track_artist: str | None,
) -> tuple[str | None, str | None]:
    """Return titles with a ``feat.`` clause stripped when that guest artist
    appears in the opposite side's artist field.

    MusicBrainz typically puts featured artists in the track artist credit,
    whereas many taggers put ``(feat. X)`` in the track title. Treating that
    convention difference as a title mismatch causes false penalties across
    entire albums.
    """
    t1, t2 = item_title, track_title
    if t1 and track_artist:
        stripped, guest = extract_feat_guest(t1)
        if guest and guest in _norm_basic(track_artist):
            t1 = stripped
    if t2 and item_artist:
        stripped, guest = extract_feat_guest(t2)
        if guest and guest in _norm_basic(item_artist):
            t2 = stripped
    return t1, t2


_SD_END_SUFFIXES = tuple((f", {w}", f"{w} ", len(w) + 2) for w in SD_END_WORDS)
_SD_REPLACE_COMPILED = tuple((re.compile(p), r) for p, r in SD_REPLACE)
_SD_PATTERNS_COMPILED = tuple(
    (re.compile(p), w, 1 << idx) for idx, (p, w) in enumerate(SD_PATTERNS)
)


class PreparedString(NamedTuple):
    """Pre-normalized string representation for fast repeated string_dist."""

    prep: str
    basic: str
    pat_mask: int
    stripped: dict[int, tuple[str, str]] | None


def _norm_basic(s: str) -> str:
    if not s.isascii():
        s = as_string(unidecode(s))
    return _NON_ALNUM_RE.sub("", s.lower())


def prepare_string(s: str | None) -> PreparedString | None:
    """Pre-normalize a string once for O(1)-prep repeated comparisons."""
    if s is None:
        return None
    s = s.lower()
    for suffix, prefix, trim in _SD_END_SUFFIXES:
        if s.endswith(suffix):
            s = f"{prefix}{s[:-trim]}"
    for pat, repl in _SD_REPLACE_COMPILED:
        if pat.search(s):
            s = pat.sub(repl, s)
    basic = _norm_basic(s)
    mask = 0
    stripped: dict[int, tuple[str, str]] | None = None
    for pat, _weight, bit in _SD_PATTERNS_COMPILED:
        if pat.search(s):
            mask |= bit
            s_sub = pat.sub("", s)
            if stripped is None:
                stripped = {}
            stripped[bit] = (s_sub, _norm_basic(s_sub))
    return PreparedString(s, basic, mask, stripped)


def _basic_dist_from_norm(norm1: str, norm2: str) -> float:
    if norm1 == norm2:
        return 0.0
    if not norm1 and not norm2:
        return 0.0
    max_len = len(norm1)
    len2 = len(norm2)
    if len2 > max_len:
        max_len = len2
    return levenshtein_distance(norm1, norm2) / float(max_len)


def _string_dist_basic(str1: str, str2: str) -> float:
    """Basic edit distance between two strings, ignoring
    non-alphanumeric characters and case. Comparisons are based on a
    transliteration/lowering to ASCII characters. Normalized by string
    length.
    """
    assert isinstance(str1, str)
    assert isinstance(str2, str)
    return _basic_dist_from_norm(_norm_basic(str1), _norm_basic(str2))


def prepared_string_dist(
    p1: PreparedString | None, p2: PreparedString | None
) -> float:
    """Compute intuitive edit distance between two pre-normalized strings."""
    if p1 is None and p2 is None:
        return 0.0
    if p1 is None or p2 is None:
        return 1.0

    norm1 = p1.basic
    norm2 = p2.basic
    base_dist = _basic_dist_from_norm(norm1, norm2)
    if base_dist == 0.0:
        return 0.0

    m1 = p1.pat_mask
    m2 = p2.pat_mask
    combined_mask = m1 | m2
    if not combined_mask:
        return base_dist

    str1 = p1.prep
    str2 = p2.prep
    orig1 = True
    orig2 = True
    stripped1 = p1.stripped
    stripped2 = p2.stripped
    penalty = 0.0
    for pat, weight, bit in _SD_PATTERNS_COMPILED:
        if not (combined_mask & bit):
            continue

        if m1 & bit:
            if orig1 and stripped1 is not None:
                case_str1, case_norm1 = stripped1[bit]
            else:
                case_str1 = pat.sub("", str1)
                case_norm1 = (
                    _norm_basic(case_str1) if case_str1 != str1 else norm1
                )
        else:
            case_str1 = str1
            case_norm1 = norm1

        if m2 & bit:
            if orig2 and stripped2 is not None:
                case_str2, case_norm2 = stripped2[bit]
            else:
                case_str2 = pat.sub("", str2)
                case_norm2 = (
                    _norm_basic(case_str2) if case_str2 != str2 else norm2
                )
        else:
            case_str2 = str2
            case_norm2 = norm2

        if case_str1 != str1 or case_str2 != str2:
            case_dist = _basic_dist_from_norm(case_norm1, case_norm2)
            case_delta = base_dist - case_dist
            if case_delta <= 0.0:
                continue

            if case_str1 != str1:
                str1 = case_str1
                norm1 = case_norm1
                orig1 = False
            if case_str2 != str2:
                str2 = case_str2
                norm2 = case_norm2
                orig2 = False
            base_dist = case_dist
            penalty += weight * case_delta
            if base_dist == 0.0:
                break

    return base_dist + penalty


def string_dist(str1: str | None, str2: str | None) -> float:
    """Gives an "intuitive" edit distance between two strings. This is
    an edit distance, normalized by the string length, with a number of
    tweaks that reflect intuition about text.
    """
    if str1 is None and str2 is None:
        return 0.0
    if str1 is None or str2 is None:
        return 1.0
    return prepared_string_dist(prepare_string(str1), prepare_string(str2))


@total_ordering
class Distance:
    """Keeps track of multiple distance penalties. Provides a single
    weighted distance for all penalties as well as a weighted distance
    for each individual penalty.
    """

    def __init__(self) -> None:
        self._penalties: dict[str, list[float]] = {}
        self.tracks: dict[TrackInfo, Distance] = {}

    @cached_classproperty
    def _weights(cls) -> dict[str, float]:
        """A dictionary from keys to floating-point weights."""
        weights_view = config["match"]["distance_weights"]
        weights = {}
        for key in weights_view.keys():  # noqa: SIM118
            weights[key] = weights_view[key].as_number()
        return weights

    @property
    def generic_penalty_keys(self) -> list[str]:
        return [
            k.replace("album_", "").replace("track_", "").replace("_", " ")
            for k in self._penalties
            if self[k]
        ]

    # Access the components and their aggregates.

    @property
    def distance(self) -> float:
        """Return a weighted and normalized distance across all
        penalties.
        """
        dist_max = self.max_distance
        if dist_max:
            return self.raw_distance / dist_max
        return 0.0

    @property
    def max_distance(self) -> float:
        """Return the maximum distance penalty (normalization factor)."""
        weights = self._weights
        dist_max = 0.0
        for key, penalty in self._penalties.items():
            dist_max += len(penalty) * weights[key]
        return dist_max

    @property
    def raw_distance(self) -> float:
        """Return the raw (denormalized) distance."""
        weights = self._weights
        dist_raw = 0.0
        for key, penalty in self._penalties.items():
            dist_raw += sum(penalty) * weights[key]
        return dist_raw

    @property
    def color(self) -> ColorName:
        if self.distance <= config["match"]["strong_rec_thresh"].as_number():
            return "text_success"
        if self.distance <= config["match"]["medium_rec_thresh"].as_number():
            return "text_warning"
        return "text_error"

    @property
    def string(self) -> str:
        return colorize(self.color, f"{(1 - self.distance) * 100:.1f}%")

    def items(self) -> list[tuple[str, float]]:
        """Return a list of (key, dist) pairs, with `dist` being the
        weighted distance, sorted from highest to lowest. Does not
        include penalties with a zero value.
        """
        dist_max = self.max_distance
        if not dist_max:
            return []
        weights = self._weights
        list_ = []
        for key, penalties in self._penalties.items():
            dist = (sum(penalties) * weights[key]) / dist_max
            if dist:
                list_.append((key, dist))
        # Convert distance into a negative float we can sort items in
        # ascending order (for keys, when the penalty is equal) and
        # still get the items with the biggest distance first.
        return sorted(
            list_, key=lambda key_and_dist: (-key_and_dist[1], key_and_dist[0])
        )

    def __hash__(self) -> int:
        return id(self)

    def __eq__(self, other: object) -> bool:
        return self.distance == other

    # Behave like a float.

    def __lt__(self, other: object) -> bool:
        if isinstance(other, (int, float, Distance)):
            return self.distance < other

        return NotImplemented

    def __float__(self) -> float:
        return self.distance

    def __sub__(self, other: object) -> float:
        if isinstance(other, (int, float, Distance)):
            return self.distance - other

        return NotImplemented

    def __rsub__(self, other: object) -> float:
        if isinstance(other, (int, float, Distance)):
            return other - self.distance

        return NotImplemented

    def __str__(self) -> str:
        return f"{self.distance:.2f}"

    # Behave like a dict.

    def __getitem__(self, key: str) -> float:
        """Returns the weighted distance for a named penalty."""
        dist = sum(self._penalties[key]) * self._weights[key]
        dist_max = self.max_distance
        if dist_max:
            return dist / dist_max
        return 0.0

    def __iter__(self) -> Iterator[tuple[str, float]]:
        return iter(self.items())

    def __len__(self) -> int:
        return len(self.items())

    def keys(self) -> KeysView[str]:
        return dict.fromkeys(key for key, _ in self.items()).keys()

    def update(self, dist: Distance) -> None:
        """Adds all the distance penalties from `dist`."""
        if not isinstance(dist, Distance):
            raise ValueError(
                f"`dist` must be a Distance object, not {type(dist)}"
            )
        for key, penalties in dist._penalties.items():
            self._penalties.setdefault(key, []).extend(penalties)

    # Adding components.

    def _eq(self, value1: re.Pattern[str] | Any, value2: Any) -> bool:
        """Returns True if `value1` is equal to `value2`. `value1` may
        be a compiled regular expression, in which case it will be
        matched against `value2`.
        """
        if isinstance(value1, re.Pattern):
            return bool(value1.match(value2))
        return value1 == value2

    def add(self, key: str, dist: float) -> None:
        """Adds a distance penalty. `key` must correspond with a
        configured weight setting. `dist` must be a float between 0.0
        and 1.0, and will be added to any existing distance penalties
        for the same key.
        """
        if not 0.0 <= dist <= 1.0:
            raise ValueError(f"`dist` must be between 0.0 and 1.0, not {dist}")
        self._penalties.setdefault(key, []).append(dist)

    def add_equality(
        self, key: str, value: Any, options: list[Any] | tuple[Any, ...] | Any
    ) -> None:
        """Adds a distance penalty of 1.0 if `value` doesn't match any
        of the values in `options`. If an option is a compiled regular
        expression, it will be considered equal if it matches against
        `value`.
        """
        if not isinstance(options, (list, tuple)):
            options = [options]
        for opt in options:
            if self._eq(opt, value):
                dist = 0.0
                break
        else:
            dist = 1.0
        self.add(key, dist)

    def add_expr(self, key: str, expr: bool) -> None:
        """Adds a distance penalty of 1.0 if `expr` evaluates to True,
        or 0.0.
        """
        if expr:
            self.add(key, 1.0)
        else:
            self.add(key, 0.0)

    def add_number(self, key: str, number1: int, number2: int) -> None:
        """Adds a distance penalty of 1.0 for each number of difference
        between `number1` and `number2`, or 0.0 when there is no
        difference. Use this when there is no upper limit on the
        difference between the two numbers.
        """
        diff = abs(number1 - number2)
        if diff:
            for i in range(diff):
                self.add(key, 1.0)
        else:
            self.add(key, 0.0)

    def add_priority(
        self, key: str, value: Any, options: list[Any] | tuple[Any, ...] | Any
    ) -> None:
        """Adds a distance penalty that corresponds to the position at
        which `value` appears in `options`. A distance penalty of 0.0
        for the first option, or 1.0 if there is no matching option. If
        an option is a compiled regular expression, it will be
        considered equal if it matches against `value`.
        """
        if not isinstance(options, (list, tuple)):
            options = [options]
        unit = 1.0 / (len(options) or 1)
        for i, opt in enumerate(options):
            if self._eq(opt, value):
                dist = i * unit
                break
        else:
            dist = 1.0
        self.add(key, dist)

    def add_ratio(
        self, key: str, number1: int | float, number2: int | float
    ) -> None:
        """Adds a distance penalty for `number1` as a ratio of `number2`.
        `number1` is bound at 0 and `number2`.
        """
        number = float(max(min(number1, number2), 0))
        dist = number / number2 if number2 else 0.0
        self.add(key, dist)

    def add_string(self, key: str, str1: str | None, str2: str | None) -> None:
        """Adds a distance penalty based on the edit distance between
        `str1` and `str2`.
        """
        dist = string_dist(str1, str2)
        self.add(key, dist)

    def add_data_source(self, before: str | None, after: str | None) -> None:
        if before != after and (
            before or len(metadata_plugins.find_metadata_source_plugins()) > 1
        ):
            self.add("data_source", metadata_plugins.get_penalty(after))


@cache
def get_track_length_grace() -> float:
    """Get cached grace period for track length matching."""
    return config["match"]["track_length_grace"].as_number()


@cache
def get_track_length_max() -> float:
    """Get cached maximum track length for track length matching."""
    return config["match"]["track_length_max"].as_number()


def track_index_changed(item: Item, track_info: TrackInfo) -> bool:
    """Returns True if the item and track info index is different. Tolerates
    per disc and per release numbering.
    """
    return item.track not in (track_info.medium_index, track_info.index)


def track_distance(
    item: Item, track_info: TrackInfo, incl_artist: bool = False
) -> Distance:
    """Determines the significance of a track metadata change. Returns a
    Distance object. `incl_artist` indicates that a distance component should
    be included for the track artist (i.e., for various-artist releases).

    ``track_length_grace`` and ``track_length_max`` configuration options are
    cached because this function is called many times during the matching
    process and their access comes with a performance overhead.
    """
    dist = Distance()

    # Length.
    if info_length := track_info.length:
        diff = abs(item.length - info_length) - get_track_length_grace()
        dist.add_ratio("track_length", diff, get_track_length_max())

    # Title (tolerate feat. credits moved between track title and artist).
    item_title, track_title = resolve_cross_field_feat_titles(
        item.title, item.artist, track_info.title, track_info.artist
    )
    dist.add_string("track_title", item_title, track_title)

    # Artist. Only check if there is actually an artist in the track data.
    if (
        incl_artist
        and track_info.artist
        and item.artist.lower() not in VA_ARTISTS
    ):
        dist.add_string("track_artist", item.artist, track_info.artist)

    # Track index.
    if track_info.index and item.track:
        dist.add_expr("track_index", track_index_changed(item, track_info))

    # Track ID.
    if item.mb_trackid:
        dist.add_expr("track_id", item.mb_trackid != track_info.track_id)

    # Release track ID. Media of one release can share recordings (e.g. the
    # CD and SACD layers of a hybrid disc), so this tells their tracks apart.
    if item.mb_releasetrackid and track_info.release_track_id:
        dist.add_expr(
            "track_id", item.mb_releasetrackid != track_info.release_track_id
        )

    # ISRC exact recording match when both sides carry an ISRC.
    item_isrcs = normalize_isrcs(item.get("isrc"))
    track_isrcs = normalize_isrcs(track_info.get("isrc"))
    if item_isrcs and track_isrcs:
        dist.add_expr("isrc", item_isrcs.isdisjoint(track_isrcs))

    # Penalize mismatching disc numbers.
    if track_info.medium and item.disc:
        dist.add_expr("medium", item.disc != track_info.medium)

    dist.add_data_source(item.get("data_source"), track_info.data_source)

    for penalties in plugins.track_penalty_hooks():
        if (plugin_dist := penalties(item, track_info)) is not None:
            dist.update(plugin_dist)

    return dist


@lru_cache(maxsize=32)
def _compile_media_patterns(patterns: tuple[str, ...]) -> list[re.Pattern[str]]:
    return [re.compile(rf"(\d+x)?({pat})", re.I) for pat in patterns]


@lru_cache(maxsize=32)
def _compile_country_patterns(
    patterns: tuple[str, ...],
) -> list[re.Pattern[str]]:
    return [re.compile(pat, re.I) for pat in patterns]


def distance(
    original: Likelies,
    album_info: AlbumInfo,
    item_info_pairs: list[tuple[Item, TrackInfo]],
    unmatched_count: int,
) -> Distance:
    """Determine how "significant" an album metadata change would be.

    Returns a Distance object.
    `original` contains original album metadata.
    `album_info` is an AlbumInfo object reflecting the album to be compared.
    `item_info_pairs` is a list with matched (Item, TrackInfo) pairs.
    `unmatched_count` is the number of unmatched tracks on the release.
    """
    dist = Distance()

    # Artist, if not various.
    if not album_info.va:
        dist.add_string("artist", original.artist, album_info.artist)

    # Album.
    dist.add_string("album", original.album, album_info.album)

    preferred_config = config["match"]["preferred"]
    # Current or preferred media.
    if album_info.media:
        # Preferred media options.
        media_patterns = tuple(preferred_config["media"].as_str_seq())
        options = (
            _compile_media_patterns(media_patterns) if media_patterns else []
        )
        if options:
            dist.add_priority("media", album_info.media, options)
        # Current media (tolerate common synonyms like WEB/FLAC -> Digital Media).
        elif original.media:
            if album_info.media == original.media or (
                normalize_media_family(album_info.media)
                == normalize_media_family(original.media)
            ):
                dist.add("media", 0.0)
            else:
                dist.add("media", 1.0)

    # Mediums.
    if original.disctotal and album_info.mediums:
        dist.add_number("mediums", original.disctotal, album_info.mediums)

    # Prefer earliest release.
    if album_info.year and preferred_config["original_year"]:
        # Assume 1889 (earliest first gramophone discs) if we don't know the
        # original year.
        original_year = album_info.original_year or 1889
        diff = abs(album_info.year - original_year)
        diff_max = abs(datetime.date.today().year - original_year)
        dist.add_ratio("year", diff, diff_max)
    # Year.
    elif original.year and album_info.year:
        if original.year in (album_info.year, album_info.original_year):
            # No penalty for matching release or original year.
            dist.add("year", 0.0)
        elif album_info.original_year:
            # Prefer matches closest to the release year.
            diff = abs(original.year - album_info.year)
            diff_max = abs(
                datetime.date.today().year - album_info.original_year
            )
            dist.add_ratio("year", diff, diff_max)
        else:
            # Graceful year ratio when original_year is absent (e.g. non-MB
            # sources or incomplete release groups).
            diff = abs(original.year - album_info.year)
            earliest = min(original.year, album_info.year)
            diff_max = max(abs(datetime.date.today().year - earliest), 10)
            dist.add_ratio("year", diff, diff_max)

    # Preferred countries.
    country_patterns = tuple(preferred_config["countries"].as_str_seq())
    options = (
        _compile_country_patterns(country_patterns) if country_patterns else []
    )
    if album_info.country and options:
        dist.add_priority("country", album_info.country, options)
    # Country.
    elif original.country and album_info.country:
        dist.add_string("country", original.country, album_info.country)

    # Label.
    if original.label and album_info.label:
        dist.add_string("label", original.label, album_info.label)

    # Catalog number.
    if original.catalognum and album_info.catalognum:
        dist.add_string(
            "catalognum", original.catalognum, album_info.catalognum
        )

    # Barcode (UPC/EAN normalized so 12-digit and 13-digit forms match).
    orig_barcode = normalize_barcode(original.get("barcode"))
    info_barcode = normalize_barcode(album_info.get("barcode"))
    if orig_barcode and info_barcode:
        dist.add_expr("barcode", orig_barcode != info_barcode)

    # Disambiguation.
    if original.albumdisambig and album_info.albumdisambig:
        dist.add_string(
            "albumdisambig", original.albumdisambig, album_info.albumdisambig
        )

    # Album ID.
    if original.mb_albumid:
        dist.add_equality("album_id", original.mb_albumid, album_info.album_id)

    # Tracks.
    dist.tracks = {}
    for item, track in item_info_pairs:
        dist.tracks[track] = track_distance(item, track, album_info.va)
        dist.add("tracks", dist.tracks[track].distance)

    # Missing tracks.
    for _ in range(len(album_info.tracks) - len(item_info_pairs)):
        dist.add("missing_tracks", 1.0)

    # Unmatched tracks.
    for _ in range(unmatched_count):
        dist.add("unmatched_tracks", 1.0)

    dist.add_data_source(original.data_source, album_info.data_source)

    return dist
