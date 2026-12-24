"""Moves "featured" artists to the title from the artist field."""

from __future__ import annotations

import re
from functools import cached_property, lru_cache
from typing import TYPE_CHECKING

from beets import config, plugins, ui
from beets.autotag import Info

if TYPE_CHECKING:
    import optparse

    from beets.autotag import AlbumInfo, TrackInfo
    from beets.importer import ImportSession, ImportTask
    from beets.library import Album, Item, Library

DEFAULT_BRACKET_KEYWORDS: tuple[str, ...] = (
    "abridged",
    "acapella",
    "club",
    "demo",
    "edit",
    "edition",
    "extended",
    "instrumental",
    "live",
    "mix",
    "radio",
    "release",
    "remaster",
    "remastered",
    "remix",
    "rmx",
    "unabridged",
    "unreleased",
    "version",
    "vip",
)


# Text up to the first comma outside brackets, and the text after that comma.
_TOP_LEVEL_COMMA = re.compile(
    r"((?:[^(\[,]|\([^)]*\)|\[[^]]*\])*),(.*)", re.DOTALL
)


def _closing_bracket_index(text: str, opening: int) -> int | None:
    """Return the index of the bracket closing the one at ``opening``."""
    opener = text[opening]
    closer = ")" if opener == "(" else "]"
    depth = 0
    for index in range(opening, len(text)):
        if text[index] == opener:
            depth += 1
        elif text[index] == closer:
            depth -= 1
            if not depth:
                return index
    return None


def _split_on_feat_token(
    regex: re.Pattern[str], artist: str
) -> tuple[str, str | None] | None:
    """Split on the first marker, taking only a bracketed credit's contents.

    An artist whose credit bracket is never closed is returned unsplit.
    """
    match = regex.search(artist)
    if not match:
        return None

    start, end = match.span()
    # The marker either includes its opening bracket or follows an open one.
    enclosing = re.search(r"[(\[][^)\]]*$", artist[: start + 1])
    if not enclosing:
        return artist[:start].strip(), artist[end:].strip()

    opening = enclosing.start()
    closing = _closing_bracket_index(artist, opening)
    if closing is None:
        return artist.strip(), None

    before, after = artist[:opening].strip(), artist[closing + 1 :].strip()
    # Keep any other text that shares the bracket with the credit.
    if inner := artist[opening + 1 : start].strip():
        before = f"{before} {artist[opening]}{inner}{artist[closing]}"
    # Do not leave a space before punctuation that followed the bracket.
    gap = "" if after.startswith((",", ";")) else " "
    main, feat = f"{before}{gap}{after}".strip(), artist[end:closing].strip()

    # Collect further credits too, or a second run would drop them because the
    # title already has a credit by then.
    rest = _split_on_feat_token(regex, main)
    if rest and rest[1]:
        main, feat = rest[0], f"{feat} & {rest[1]}"
    return main, feat


def split_on_feat(
    artist: str,
    for_artist: bool = True,
    custom_words: list[str] | None = None,
    split_comma: bool = True,
) -> tuple[str, str | None]:
    """Given an artist string, split the "main" artist from any artist
    on the right-hand side of a string like "feat". Return the main
    artist, which is always a string, and the featuring artist, which
    may be a string or None if none is present. Disable `split_comma` for
    sort names, where a comma separates the parts of a single name.
    """
    # Try explicit featuring tokens first (ft, feat, featuring, etc.)
    # to avoid splitting on generic separators like "&" when both are present
    regex_explicit = re.compile(
        plugins.feat_tokens(for_artist=False, custom_words=custom_words),
        re.IGNORECASE,
    )
    parts = _split_on_feat_token(regex_explicit, artist)
    if parts:
        return parts

    # Try comma as separator
    # (e.g. "Alice, Bob & Charlie" where Bob and Charlie are featuring)
    if (
        for_artist
        and split_comma
        and (comma_match := _TOP_LEVEL_COMMA.match(artist))
    ):
        return comma_match[1].strip(), comma_match[2].strip()

    # Fall back to all tokens including generic separators if no explicit match
    if for_artist:
        regex = re.compile(
            plugins.feat_tokens(for_artist, custom_words), re.IGNORECASE
        )
        parts = _split_on_feat_token(regex, artist)
        if parts:
            return parts

    return artist.strip(), None


def contains_feat(title: str, custom_words: list[str] | None = None) -> bool:
    """Determine whether the title contains a "featured" marker."""
    return bool(
        re.search(
            plugins.feat_tokens(for_artist=False, custom_words=custom_words),
            title,
            flags=re.IGNORECASE,
        )
    )


def credits_artist(
    title: str, feat_part: str, custom_words: list[str] | None = None
) -> bool:
    """Determine whether a marker in the title is followed by any of the
    featured artists, as opposed to being an ordinary word of the title.
    """
    marker = re.search(
        plugins.feat_tokens(for_artist=False, custom_words=custom_words),
        title,
        flags=re.IGNORECASE,
    )
    if not marker:
        return False

    separator = rf"[,;]|{plugins.feat_tokens(custom_words=custom_words)}"
    names = re.split(separator, feat_part, flags=re.IGNORECASE)
    return any(
        re.search(
            rf"(?<!\w){re.escape(name)}(?!\w)",
            title[marker.end() :],
            flags=re.IGNORECASE,
        )
        for name in (n.strip(" ()[]") for n in names)
        if name
    )


def find_feat_part(
    artist: str, albumartist: str | None, custom_words: list[str] | None = None
) -> str | None:
    """Attempt to find featured artists in the item's artist fields and
    return the results. Returns None if no featured artist found.
    """
    # If the album artist is featured, move the remaining artist to the title.
    artist_part, feat_part = split_on_feat(artist, custom_words=custom_words)
    if albumartist and feat_part == albumartist and artist_part:
        return artist_part

    if albumartist and feat_part and albumartist in artist_part:
        return feat_part

    # Handle a wider variety of extraction cases if the album artist is
    # contained within the track artist.
    if albumartist and albumartist in artist:
        albumartist_split = artist.split(albumartist, 1)

        # If the last element of the split (the right-hand side of the
        # album artist) is nonempty, then it probably contains the
        # featured artist.
        if albumartist_split[1] != "":
            # Extract the featured artist from the right-hand side.
            _, feat_part = split_on_feat(
                albumartist_split[1], custom_words=custom_words
            )
            return feat_part

        # Otherwise, if there's nothing on the right-hand side,
        # look for a featuring artist on the left-hand side.
        lhs, _ = split_on_feat(albumartist_split[0], custom_words=custom_words)
        if lhs:
            return lhs

    # Fall back to conservative handling of the track artist without relying
    # on albumartist, which covers compilations using a 'Various Artists'
    # albumartist and album tracks by a guest artist featuring a third artist.
    _, feat_part = split_on_feat(artist, False, custom_words)
    return feat_part


def _album_artist_no_feat(album: Album) -> str:
    custom_words = config["ftintitle"]["custom_words"].as_str_seq()
    return split_on_feat(album["albumartist"], False, list(custom_words))[0]


class FtInTitlePlugin(plugins.BeetsPlugin):
    @cached_property
    def auto(self) -> bool:
        return self.config["auto"].get(bool)

    @cached_property
    def drop_feat(self) -> bool:
        return self.config["drop"].get(bool)

    @cached_property
    def feat_format(self) -> str:
        return self.config["format"].as_str()

    @cached_property
    def keep_in_artist_field(self) -> bool:
        return self.config["keep_in_artist"].get(bool)

    @cached_property
    def preserve_album_artist(self) -> bool:
        return self.config["preserve_album_artist"].get(bool)

    @cached_property
    def custom_words(self) -> list[str]:
        return self.config["custom_words"].as_str_seq()

    @cached_property
    def bracket_keywords(self) -> list[str]:
        return self.config["bracket_keywords"].as_str_seq()

    @staticmethod
    @lru_cache(maxsize=256)
    def _bracket_position_pattern(keywords: tuple[str, ...]) -> re.Pattern[str]:
        """
        Build a compiled regex to find the first bracketed segment that contains
        any of the provided keywords.

        Cached by keyword tuple to avoid recompiling on every track/title.
        """
        kw_inner = "|".join(map(re.escape, keywords))

        # If we have keywords, require one of them to appear in the bracket text.
        # If kw == "", the lookahead becomes true and we match any bracket content.
        kw = rf"\b(?={kw_inner})\b" if kw_inner else ""
        return re.compile(
            rf"""
            (?:   # non-capturing group for the split
              \s*?  # optional whitespace before brackets
              (?=     # any bracket containing a keyword
                    \([^)]*{kw}.*?\)
                |   \[[^]]*{kw}.*?\]
                |    <[^>]*{kw}.*? >
                | \{{[^}}]*{kw}.*?\}}
                | $   # or the end of the string
              )
            )
            """,
            re.IGNORECASE | re.VERBOSE,
        )

    def __init__(self) -> None:
        super().__init__()

        self.config.add(
            {
                "auto": True,
                "drop": False,
                "format": "feat. {}",
                "keep_in_artist": False,
                "preserve_album_artist": True,
                "custom_words": [],
                "bracket_keywords": list(DEFAULT_BRACKET_KEYWORDS),
            }
        )

        self._command = ui.Subcommand(
            "ftintitle", help="move featured artists to the title field"
        )

        self._command.parser.add_option(
            "-d",
            "--drop",
            dest="drop",
            action="store_true",
            default=None,
            help="drop featuring from artists and ignore title update",
        )
        self._command.parser.add_limit_option()

        self.import_stages = [self.imported]
        if self.auto:
            self.register_listener(
                "trackinfo_received", self.trackinfo_received
            )
            self.register_listener(
                "albuminfo_received", self.albuminfo_received
            )

        self.album_template_fields["album_artist_no_feat"] = (
            _album_artist_no_feat
        )

    def commands(self) -> list[ui.Subcommand]:
        def func(lib: Library, opts: optparse.Values, args: list[str]) -> None:
            self.config.set_args(opts)
            write = ui.should_write()

            for item in lib.items(args, limit=opts.limit):
                if self.ft_in_title(item, item.get("albumartist") or ""):
                    item.store()
                    if write:
                        item.try_write()

        self._command.func = func
        return [self._command]

    def imported(self, session: ImportSession, task: ImportTask) -> None:
        """Import hook for moving featuring artist automatically."""
        if not self.auto:
            return

        for item in task.imported_items():
            if self.ft_in_title(item, item.get("albumartist") or ""):
                item.store()

    def update_metadata(self, metadata: Item | Info, feat_part: str) -> bool:
        """Choose how to add new artists to the title and set the new
        metadata. Also, print out messages about any changes that are made.
        If `drop_feat` is set, then do not add the artist to the title; just
        remove it from the artist field.
        """
        changed = False
        artist = metadata.get("artist") or ""
        # In case the artist is kept, do not update the artist fields.
        if self.keep_in_artist_field:
            self._log.info(
                "artist: {} (Not changing due to keep_in_artist)", artist
            )
        else:
            track_artist, _ = split_on_feat(
                artist, custom_words=self.custom_words
            )
            self._log.info("artist: {} -> {}", artist, track_artist)
            metadata["artist"] = track_artist
            changed |= artist != track_artist

            # Fetched metadata gets its artist replaced with the credit when
            # it is applied, so the credit must not bring the feature back.
            if (
                isinstance(metadata, Info)
                and config["artist_credit"]
                and (credit := metadata.artist_credit)
            ):
                credit_no_feat, _ = split_on_feat(
                    credit,
                    for_artist=not contains_feat(artist, self.custom_words),
                    custom_words=self.custom_words,
                )
                metadata["artist_credit"] = credit_no_feat
                changed |= credit != credit_no_feat

        if artist_sort := metadata.get("artist_sort"):
            # Just strip the featured artist from the sort name. Generic
            # separators only mark one if they did so in the artist field, and
            # commas only if this is not an inverted name such as "Weeknd, The".
            artist_sort_no_feat, _ = split_on_feat(
                artist_sort,
                for_artist=not contains_feat(artist, self.custom_words),
                custom_words=self.custom_words,
                split_comma=artist_sort == artist,
            )
            metadata["artist_sort"] = artist_sort_no_feat
            changed |= artist_sort != artist_sort_no_feat

        # Only update the title if it does not already contain a featured
        # artist and if we do not drop featuring information. Custom words may
        # be ordinary title words, so they only count next to an artist name.
        title = metadata.get("title") or ""
        if not (
            self.drop_feat
            or contains_feat(title)
            or credits_artist(title, feat_part, self.custom_words)
        ):
            formatted = self.feat_format.format(feat_part)
            new_title = self.insert_ft_into_title(
                title, formatted, self.bracket_keywords
            )
            self._log.info("title: {} -> {}", title, new_title)
            metadata["title"] = new_title
            changed |= title != new_title

        return changed

    def trackinfo_received(self, info: TrackInfo) -> None:
        """Move featuring artists in fetched singleton metadata."""
        self.ft_in_title(info, "")

    def albuminfo_received(self, info: AlbumInfo) -> None:
        """Move featuring artists in fetched album track metadata."""
        albumartist = info.get("artist") or ""
        for track_info in info.tracks:
            self.ft_in_title(track_info, albumartist)

    def ft_in_title(self, item: Item | Info, albumartist: str) -> bool:
        """Look for featured artists in the item's artist fields and move them
        to the title.

        Returns:
            True if the item has been modified. False otherwise.
        """
        artist = (item.get("artist") or "").strip()
        albumartist = albumartist.strip()
        if not self._has_feat_candidate(artist, albumartist):
            return False

        if hasattr(item, "filepath"):
            self._log.info("{.filepath}", item)
        feat_part = find_feat_part(artist, albumartist, self.custom_words)
        if not feat_part:
            self._log.info("no featuring artists found")
            return False

        # What remains of "Alice (feat. Bob) & Carol" is "Alice & Carol". Do
        # not split it again: Carol cannot be added next to Bob's credit.
        title = item.get("title") or ""
        if (
            not self.drop_feat
            and not contains_feat(artist, self.custom_words)
            and contains_feat(title)
            and not credits_artist(title, feat_part, self.custom_words)
        ):
            self._log.info("title already credits another featured artist")
            return False

        return self.update_metadata(item, feat_part)

    def _has_feat_candidate(self, artist: str, albumartist: str | None) -> bool:
        albumartist = (albumartist or "").strip()
        if self.preserve_album_artist and albumartist and artist == albumartist:
            return False

        for_artist = not albumartist or albumartist in artist
        _, featured = split_on_feat(
            artist, for_artist=for_artist, custom_words=self.custom_words
        )
        return bool(featured)

    @classmethod
    def insert_ft_into_title(
        cls, title: str, feat_part: str, keywords: list[str] | None = None
    ) -> str:
        """Insert featured artist before the first bracket containing
        remix/edit keywords if present.
        """
        normalized = (
            DEFAULT_BRACKET_KEYWORDS if keywords is None else tuple(keywords)
        )
        pattern = cls._bracket_position_pattern(normalized)
        parts = pattern.split(title, maxsplit=1)
        return f" {feat_part} ".join(parts).strip()
