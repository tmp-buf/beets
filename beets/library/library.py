from __future__ import annotations

import os
import re
from collections.abc import Sequence
from contextlib import contextmanager
from functools import cached_property
from itertools import product
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar

import platformdirs

import beets
from beets import config, context, dbcore
from beets.dbcore.pathutils import expand_path_from_db
from beets.dbcore.query import PathQuery, Query
from beets.dbcore.sort import NullSort
from beets.exceptions import UserError
from beets.util import normpath, prune_dirs, syspath, unique_list
from beets.util.pathformats import get_path_formats

from . import migrations
from .models import Album, Item
from .queries import parse_query_parts, parse_query_string

if TYPE_CHECKING:
    from collections.abc import Iterator

    from beets.dbcore.sort import Sort
    from beets.util import PathLike, Replacements
    from beets.util.pathformats import PathFormat

    from .models import LibModel

    LM = TypeVar("LM", bound=LibModel)


class Library(dbcore.Database):
    """A database of music containing songs and albums."""

    _models = (Item, Album)
    _migrations = (
        (migrations.MultiGenreFieldMigration, (Item, Album)),
        (migrations.LyricsMetadataInFlexFieldsMigration, (Item,)),
        (migrations.MultiRemixerFieldMigration, (Item,)),
        (migrations.MultiLyricistFieldMigration, (Item,)),
        (migrations.MultiComposerFieldMigration, (Item,)),
        (migrations.MultiArrangerFieldMigration, (Item,)),
        (migrations.RelativePathMigration, (Item, Album)),
        (migrations.RemoveInheritedArtpathMigration, (Item,)),
        (migrations.InstrumentalLyricsInFlexFieldMigration, (Item,)),
    )

    # Used for template substitution performance.
    _memotable: dict[
        tuple[str | None, str | None, str | None, str | None, int | None], str
    ]
    # Caches the per-collision-group work shared by every member of a group.
    _group_memotable: dict[
        tuple[
            str | None,
            str | None,
            str | None,
            int | None,
            Query | None,
            tuple[str, ...],
        ],
        tuple[int, str | None],
    ]
    replacements: Replacements
    directory: Path

    @cached_property
    def path_formats(self) -> list[PathFormat]:
        return get_path_formats(config["paths"])

    @staticmethod
    def get_replacements() -> Replacements:
        """Build regex/string replacement pairs from config."""
        replacements = []
        for pattern, repl in beets.config["replace"].get(dict).items():
            repl = repl or ""
            try:
                replacements.append((re.compile(pattern), repl))
            except re.error:
                raise UserError(
                    f"Malformed regular expression in replace: {pattern}"
                )
        return replacements

    def __init__(
        self,
        path: PathLike = Path("library.blb"),
        directory: PathLike | None = None,
        set_music_dir: bool = True,
    ) -> None:
        self.directory = normpath(
            Path(os.fsdecode(directory))
            if directory
            else platformdirs.user_music_path()
        )
        if set_music_dir:
            context.set_music_dir(self.directory)

        super().__init__(path, timeout=beets.config["timeout"].as_number())

        self.replacements = self.get_replacements()
        self._memotable = {}
        self._group_memotable = {}
        self._album_cache: dict[int, Album | None] = {}
        self._album_cache_rev: int = -1

    @contextmanager
    def music_dir_context(self) -> Iterator[Library]:
        """Temporarily bind this library's directory to path conversion."""
        with context.music_dir(self.directory):
            yield self

    def contains(self, obj: Path | LibModel) -> bool:
        """Return whether the given path is in the library's directory."""
        path = obj if isinstance(obj, Path) else obj.filepath
        return path.is_relative_to(self.directory)

    def path_spellings(self, path: bytes) -> list[bytes]:
        """Return the paths under which the library may have stored the entry
        at `path`, which can be reached through a symlinked directory.
        """
        dirname, basename = os.path.split(path)
        resolved = os.path.join(os.path.realpath(dirname), basename)
        spellings = [path]
        directory = os.fsencode(self.directory)
        real_directory = os.path.join(os.path.realpath(directory), b"")
        if resolved.startswith(real_directory):
            spellings.append(
                os.path.join(directory, resolved[len(real_directory) :])
            )
        spellings.append(resolved)
        return unique_list(spellings)

    def _has_files_in(self, directory: Path) -> bool:
        """Return whether `directory` holds existing files of the library.

        Entries whose file is gone are ignored, since files get moved before
        their new paths are stored.
        """
        with self.music_dir_context(), self.transaction() as tx:
            for path, (table, field) in product(
                self.path_spellings(os.fsencode(directory)),
                (("items", "path"), ("albums", "artpath")),
            ):
                clause, params = PathQuery(field, path).col_clause()
                rows = tx.query(
                    f"SELECT {field} FROM {table} WHERE {clause}", params
                )
                if any(
                    os.path.exists(syspath(expand_path_from_db(bytes(row[0]))))
                    for row in rows
                ):
                    return True
        return False

    def prune_dirs(self, path: PathLike, root: PathLike | None = None) -> None:
        """Remove `path` and its ancestors below `root` (by default, the
        library directory) as long as they are empty or only hold clutter.

        Directories containing files that belong to the library are kept.
        """
        prune_dirs(
            path,
            root or self.directory,
            clutter=beets.config["clutter"].as_str_seq(),
            is_protected=self._has_files_in,
        )

    # Adding objects to the database.

    def add(self, obj: LibModel) -> int | None:
        """Add the :class:`Item` or :class:`Album` object to the library
        database.

        Return the object's new id.
        """
        obj.add(self)
        self._memotable = {}
        self._group_memotable = {}
        return obj.id

    def add_album(self, items: Sequence[Item]) -> Album:
        """Create a new album consisting of a list of items.

        The items are added to the database if they don't yet have an
        ID. Return a new :class:`Album` object. The list items must not
        be empty.
        """
        if not items:
            raise ValueError("need at least one item")

        # Create the album structure using metadata from the first item.
        values = {key: items[0][key] for key in Album.item_keys}
        album = Album(self, **values)

        # Add the album structure and set the items' album_id fields.
        # Store or add the items.
        with self.transaction():
            album.add(self)
            for item in items:
                item.album_id = album.id
                if item.id is None:
                    item.add(self)
                else:
                    item.store()

        self._memotable = {}
        self._group_memotable = {}
        return album

    # Querying.

    def _fetch(
        self,
        model_cls: type[LM],
        query: str | Sequence[str] | Query | None = None,
        sort: Sort | None = None,
        limit: int | None = None,
    ) -> dbcore.Results[LM]:
        """Parse a query and fetch.

        If an order specification is present in the query string
        the `sort` argument is ignored.
        """
        # Parse the query, if necessary.
        parsed_sort = None
        parsed_query = None
        try:
            # Query parsing needs the library root, but keeping it scoped here
            # avoids leaking one Library's directory into another's work.
            with context.music_dir(self.directory):
                if isinstance(query, Query):
                    parsed_query = query
                if isinstance(query, str):
                    parsed_query, parsed_sort = parse_query_string(
                        query, model_cls
                    )
                elif isinstance(query, Sequence):
                    parsed_query, parsed_sort = parse_query_parts(
                        query, model_cls
                    )
        except dbcore.query.InvalidQueryArgumentValueError as exc:
            raise dbcore.InvalidQueryError(query, exc)

        # Any non-null sort specified by the parsed query overrides the
        # provided sort.
        if parsed_sort and not isinstance(parsed_sort, NullSort):
            sort = parsed_sort

        return super()._get_results(model_cls, parsed_query, sort, limit)

    @staticmethod
    def get_default_album_sort() -> Sort:
        """Get a :class:`Sort` object for albums from the config option."""
        return dbcore.sort_from_strings(
            Album, beets.config["sort_album"].as_str_seq()
        )

    @staticmethod
    def get_default_item_sort() -> Sort:
        """Get a :class:`Sort` object for items from the config option."""
        return dbcore.sort_from_strings(
            Item, beets.config["sort_item"].as_str_seq()
        )

    def albums(
        self,
        query: str | Sequence[str] | Query | None = None,
        sort: Sort | None = None,
        limit: int | None = None,
    ) -> dbcore.Results[Album]:
        """Get :class:`Album` objects matching the query."""
        return self._fetch(
            Album, query, sort or self.get_default_album_sort(), limit
        )

    def items(
        self,
        query: str | Sequence[str] | Query | None = None,
        sort: Sort | None = None,
        limit: int | None = None,
    ) -> dbcore.Results[Item]:
        """Get :class:`Item` objects matching the query."""
        return self._fetch(
            Item, query, sort or self.get_default_item_sort(), limit
        )

    # Convenience accessors.
    def get_item(self, id_: int) -> Item | None:
        """Fetch a :class:`Item` by its ID.

        Return `None` if no match is found.
        """
        return self._get(Item, id_)

    def _get_cached_album(self, album_id: int) -> Album | None:
        """Return a revision-scoped cached read-only Album instance."""
        rev = self.revision
        if self._album_cache_rev != rev:
            self._album_cache.clear()
            self._album_cache_rev = rev
        if album_id in self._album_cache:
            return self._album_cache[album_id]
        album = self._get(Album, album_id)
        self._album_cache[album_id] = album
        return album

    def get_album(self, item_or_id: Item | int) -> Album | None:
        """Given an album ID or an item associated with an album, return
        a :class:`Album` object for the album.

        If no such album exists, return `None`.
        """
        album_id = (
            item_or_id if isinstance(item_or_id, int) else item_or_id.album_id
        )
        return self._get(Album, album_id) if album_id else None
