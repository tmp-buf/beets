from __future__ import annotations

import os
import re
from collections import Counter
from typing import TYPE_CHECKING, Literal, NamedTuple

from beets.util import Likelies, displayable_path, get_most_common_tags

from .distance import VA_ARTISTS

if TYPE_CHECKING:
    from collections.abc import Sequence

    from beets.library import Item

_FEAT_SUFFIX_RE = re.compile(
    r"\s*[\(\[]?\s*\b(?:featuring|feat|ft)\b\.?[\s:].*$", re.IGNORECASE
)
_DISC_DIR_RE = re.compile(
    r"^(?:cd|disc|disk|side|media|part|volume|vol\.?)\s*[0-9a-d]+(?:\s*[-\u2013\u2014:].*)?$",
    re.IGNORECASE,
)
_DIR_FORMAT_NOISE_RE = re.compile(
    r"\s*[\(\[]\s*(?:flac|mp3|wav|alac|aac|ogg|opus|lossless|web|cd|vinyl|lp|"
    r"24[\s-]?bit(?:\s*[-/]\s*\d+(?:\.\d+)?\s*khz)?|16[\s-]?bit|320(?:\s*kbps)?|"
    r"v0|v2|cbr|vbr|rip|scene|retail)[^\)\]]*[\)\]]",
    re.IGNORECASE,
)
_GENERIC_DIRS = frozenset(
    {
        "",
        "/",
        "tmp",
        "temp",
        "var",
        "home",
        "users",
        "user",
        "root",
        "mnt",
        "media",
        "srv",
        "opt",
        "data",
        "share",
        "public",
        "music",
        "audio",
        "albums",
        "songs",
        "tracks",
        "library",
        "downloads",
        "download",
        "incoming",
        "import",
        "imports",
        "new",
        "unsorted",
        "inbox",
        "flac",
        "mp3",
        "lossless",
        "desktop",
        "documents",
    }
)
_DIR_ARTIST_YEAR_ALBUM_RE = re.compile(
    r"^(?P<artist>.+?)\s*[-\u2013\u2014]\s*[\(\[]?(?P<year>(?:19|20)\d{2})[\)\]]?\s*[-\u2013\u2014]?\s*(?P<album>.+)$"
)
_DIR_ARTIST_ALBUM_YEAR_RE = re.compile(
    r"^(?P<artist>.+?)\s*[-\u2013\u2014]\s*(?P<album>.+?)\s*[\(\[](?P<year>(?:19|20)\d{2})[\)\]]$"
)
_DIR_ARTIST_ALBUM_RE = re.compile(
    r"^(?P<artist>.+?)\s+[-\u2013\u2014]\s+(?P<album>.+)$"
)
_DIR_YEAR_ALBUM_RE = re.compile(
    r"^[\(\[]?(?P<year>(?:19|20)\d{2})[\)\]]?\s*[-\u2013\u2014\.]?\s+(?P<album>.+)$"
)
_DIR_ALBUM_YEAR_RE = re.compile(
    r"^(?P<album>.+?)\s*[\(\[](?P<year>(?:19|20)\d{2})[\)\]]$"
)


def _clean_dir_segment(name: str) -> str:
    cleaned = _DIR_FORMAT_NOISE_RE.sub("", name).strip()
    if "_" in cleaned and " " not in cleaned:
        cleaned = cleaned.replace("_", " ")
    return " ".join(cleaned.split()).strip(" -\u2013\u2014")


def _is_generic_dir(name: str) -> bool:
    low = name.strip().lower()
    return low in _GENERIC_DIRS or bool(re.match(r"^[a-z]:$", low))


def infer_album_from_paths(
    paths: Sequence[bytes | str],
) -> tuple[str, str, int | None]:
    """Infer ``(artist, album, year)`` from a group of audio file paths.

    Handles common layouts like ``Artist - (2019) Album [FLAC]/``,
    ``Artist/2019 - Album/CD1/``, and ``Artist - Album/``. Returns empty
    strings / ``None`` for components that cannot be reliably inferred.
    """
    dirs: list[str] = []
    for raw in paths:
        if not raw:
            continue
        p = displayable_path(raw)
        d = os.path.dirname(p)
        if d:
            dirs.append(d)
    if not dirs:
        return "", "", None

    try:
        common = os.path.commonpath(dirs)
    except ValueError:
        common = dirs[0]

    # Step up out of disc subfolders (CD1, Disc 2, Side A, ...).
    folder = os.path.basename(common)
    parent_path = os.path.dirname(common)
    if _DISC_DIR_RE.match(folder):
        common = parent_path
        folder = os.path.basename(common)
        parent_path = os.path.dirname(common)

    if _is_generic_dir(folder):
        return "", "", None

    cleaned_folder = _clean_dir_segment(folder)
    if not cleaned_folder or _is_generic_dir(cleaned_folder):
        return "", "", None

    parent = os.path.basename(parent_path)
    cleaned_parent = (
        "" if _is_generic_dir(parent) else _clean_dir_segment(parent)
    )

    # Check leading-year folder ("1973 - Album") before "Artist - Album" so
    # a 4-digit year is not mistaken for an artist name.
    if m := _DIR_YEAR_ALBUM_RE.match(cleaned_folder):
        gd = m.groupdict()
        return cleaned_parent, gd["album"].strip(), int(gd["year"])

    for pattern in (
        _DIR_ARTIST_YEAR_ALBUM_RE,
        _DIR_ARTIST_ALBUM_YEAR_RE,
        _DIR_ARTIST_ALBUM_RE,
    ):
        if m := pattern.match(cleaned_folder):
            gd = m.groupdict()
            artist = gd["artist"].strip()
            album = gd["album"].strip()
            year = int(gd["year"]) if gd.get("year") else None
            return artist, album, year

    if m := _DIR_ALBUM_YEAR_RE.match(cleaned_folder):
        gd = m.groupdict()
        return cleaned_parent, gd["album"].strip(), int(gd["year"])

    return cleaned_parent, cleaned_folder, None


def _primary_artist(artist: str) -> str:
    """Return normalized primary artist name with trailing featuring stripped."""
    cleaned = _FEAT_SUFFIX_RE.sub("", artist.strip().lower()).strip()
    return cleaned or artist.strip().lower()


class Source(NamedTuple):
    type: Literal["album", "track"]
    artist: str
    name: str
    data: Likelies
    items: Sequence[Item]
    id: str
    id_consensus: bool

    @property
    def desc(self) -> str:
        return f"{self.artist} - {self.name}"

    @property
    def va_likely(self) -> bool:
        if any(i.comp for i in self.items):
            return True

        # A consistent non-VA albumartist strongly indicates a single-artist
        # album even when individual tracks carry "feat." guest credits.
        albumartists = [
            aa
            for i in self.items
            if (aa := (i.albumartist or "").strip().lower())
        ]
        if albumartists:
            unique_aa = set(albumartists)
            if len(unique_aa) == 1:
                aa = next(iter(unique_aa))
                if aa in VA_ARTISTS:
                    return True
                if len(albumartists) * 2 >= len(self.items):
                    return False

        primary_artists = [
            _primary_artist(i.artist)
            for i in self.items
            if i.artist and i.artist.strip()
        ]
        if len(set(primary_artists)) <= 1:
            return False

        # On albums with >= 3 tracks and no albumartist tag, a dominant primary
        # artist (>= 60% of tracks) is usually a single-artist release with a
        # few guest/skit tracks rather than a Various Artists compilation.
        if len(self.items) >= 3:
            _, top_count = Counter(primary_artists).most_common(1)[0]
            if top_count / len(primary_artists) >= 0.6:
                return False

        return True

    @classmethod
    def from_items(cls, items: Sequence[Item]) -> Source:
        """Create a Source object from a list of items."""
        likelies = get_most_common_tags(items)
        return cls(
            type="album",
            artist=likelies.artist,
            name=likelies.album,
            data=likelies,
            items=items,
            id=likelies.mb_albumid,
            id_consensus=len({i.mb_albumid for i in items}) == 1,
        )

    @classmethod
    def from_item(cls, item: Item) -> Source:
        """Create a Source object from an item."""
        return cls(
            type="track",
            artist=item.artist,
            name=item.title,
            data=Likelies(item),
            items=[item],
            id=item.mb_trackid,
            id_consensus=True,
        )
