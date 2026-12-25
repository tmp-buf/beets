"""Tests for ``beet import --in-place``."""

from __future__ import annotations

import hashlib
import os
import shutil
from typing import TYPE_CHECKING
from unittest.mock import Mock, patch

import pytest
from mediafile import MediaFile

from beets import importer, plugins
from beets.autotag import AlbumInfo, TrackInfo
from beets.autotag.distance import Distance
from beets.autotag.match import AlbumMatch, TrackMatch
from beets.exceptions import UserError
from beets.importer.inplace import (
    cover_names,
    fill_missing_tags,
    find_cover,
    import_in_place,
)
from beets.library import Item
from beets.test import _common
from beets.test.helper import (
    AutotagImportHelper,
    BeetsTestCase,
    IOMixin,
    PluginMixin,
)

if TYPE_CHECKING:
    from pathlib import Path

TAGS = (
    "title",
    "artist",
    "album",
    "albumartist",
    "track",
    "tracktotal",
    "year",
    "date",
    "disc",
    "genre",
)


def make_file(path: Path, **tags) -> bytes:
    """Create an MP3 at `path` with no tags but the given ones."""
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(_common.RSRC / "full.mp3", path)
    mf = MediaFile(path)
    for key in TAGS:
        setattr(mf, key, None)
    mf.update(tags)
    mf.save()
    return os.fsencode(path)


def snapshot(root: Path) -> dict[str, tuple[int, int, str]]:
    """Names, sizes, mtimes and content hashes of everything under `root`."""
    seen = {}
    for path in sorted(root.rglob("*")):
        rel = str(path.relative_to(root))
        if path.is_dir():
            seen[rel + "/"] = (0, 0, "")
        else:
            data = path.read_bytes()
            seen[rel] = (
                len(data),
                path.stat().st_mtime_ns,
                hashlib.sha256(data).hexdigest(),
            )
    return seen


class InPlaceTestCase(IOMixin, BeetsTestCase):
    @property
    def root(self) -> Path:
        return self.temp_path / "music"

    def in_place(self, *paths: Path, **kwargs):
        return import_in_place(
            self.lib, [os.fsencode(p) for p in paths or [self.root]], **kwargs
        )

    def album(
        self, folder_artist: str, name: str, titles=("One", "Two"), **tags
    ):
        folder = self.root / "Genre" / folder_artist / name
        for i, title in enumerate(titles, 1):
            make_file(folder / f"{i:02d}. {title}.mp3", **tags)
        return folder


class FillingTest(InPlaceTestCase):
    def test_fills_missing_tags_from_names(self):
        self.album("Some Artist", "[1997] Some Album")
        result = self.in_place()

        assert (result.albums, result.tracks) == (1, 2)
        item = self.lib.items("track:2").get()
        assert item.title == "Two"
        assert item.artist == "Some Artist"
        assert item.albumartist == "Some Artist"
        assert item.album == "Some Album"
        assert item.year == 1997
        album = self.lib.albums().get()
        assert (album.albumartist, album.album, album.year) == (
            "Some Artist",
            "Some Album",
            1997,
        )

    def test_genre_folder_is_not_the_artist(self):
        # "Genre" is the grandparent: the artist is the folder above the album.
        self.album("Some Artist", "[1997] Some Album")
        self.in_place()
        assert self.lib.albums().get().albumartist != "Genre"

    def test_plain_album_folder_below_a_collection_has_no_artist(self):
        make_file(self.root / "Genre" / "Plain Folder" / "01 Foo.mp3")
        self.album("Some Artist", "[1997] Some Album")
        self.in_place()
        plain = self.lib.albums("album:Plain").get()
        assert plain.albumartist == ""
        assert self.lib.items("title:Foo").get().album == "Plain Folder"

    def test_plain_album_folder_in_imported_folder_has_no_artist(self):
        make_file(self.root / "Plain Folder" / "01 Foo.mp3")
        self.in_place()
        assert self.lib.albums().get().albumartist == ""

    def test_existing_tags_win(self):
        self.album(
            "Folder Artist",
            "[1997] Folder Album",
            artist="Tagged Artist",
            album="Tagged Album",
            year=2001,
            title="Tagged Title",
            track=7,
        )
        self.in_place()
        for item in self.lib.items():
            assert item.artist == "Tagged Artist"
            assert item.album == "Tagged Album"
            assert item.year == 2001
            assert item.title == "Tagged Title"
            assert item.track == 7
        assert self.lib.albums().get().albumartist == "Tagged Artist"

    def test_only_missing_fields_are_filled(self):
        self.album("Some Artist", "[1997] Some Album", artist="Tagged Artist")
        self.in_place()
        item = self.lib.items().get()
        assert item.artist == "Tagged Artist"
        assert item.title in {"One", "Two"}
        assert item.year == 1997

    def test_various_artists_with_artist_per_file(self):
        folder = self.root / "Various Artists" / "[2001] Sampler"
        make_file(folder / "01 - Artist A - Song A.mp3")
        make_file(folder / "02 - Artist B - Song B.mp3")
        self.in_place()

        album = self.lib.albums().get()
        assert album.albumartist == "Various Artists"
        assert album.comp
        items = {i.title: i for i in self.lib.items()}
        assert items["Song A"].artist == "Artist A"
        assert items["Song B"].artist == "Artist B"
        assert items["Song B"].track == 2

    def test_artist_folder_with_loose_tracks_and_albums(self):
        artist = self.root / "Genre" / "Some Artist"
        make_file(artist / "Some Artist - Loose Song.mp3")
        make_file(artist / "[1997] Some Album" / "01 One.mp3")
        result = self.in_place()

        assert (result.albums, result.singletons) == (1, 1)
        loose = self.lib.items("singleton:true").get()
        assert (loose.artist, loose.title) == ("Some Artist", "Loose Song")
        assert not loose.album

    def test_discs_from_folder_names(self):
        folder = self.root / "Genre" / "Some Artist" / "[1997] Some Album"
        make_file(folder / "CD1" / "01 One.mp3")
        make_file(folder / "CD2" / "01 Two.mp3")
        self.in_place()
        assert [(i.disc, i.title) for i in self.lib.items()] == [
            (1, "One"),
            (2, "Two"),
        ]
        assert len(self.lib.albums()) == 1

    def test_item_fields_survive_fromfilename_free_run(self):
        # Works with the plugin disabled, which is how the tests run.
        assert not plugins._instances
        self.album("Some Artist", "[1997] Some Album")
        assert self.in_place().tracks == 2


class FlagTest(InPlaceTestCase):
    def test_items_and_albums_are_flagged_and_queryable(self):
        self.album("Some Artist", "[1997] Some Album")
        make_file(self.root / "Genre" / "Some Artist" / "loose.mp3")
        self.in_place()

        assert len(self.lib.items("unverified:1")) == 3
        assert len(self.lib.items("unverified:true")) == 3
        assert len(self.lib.albums("unverified:1")) == 1
        assert len(self.lib.items("unverified:0")) == 0
        assert len(self.lib.items("^unverified:1")) == 0

    def test_flag_is_not_written_to_files(self):
        folder = self.album("Some Artist", "[1997] Some Album")
        self.in_place()
        mf = MediaFile(folder / "01. One.mp3")
        assert mf.title is None
        assert "unverified" not in (mf.mgfile.tags or {})

    def test_flag_survives_update_and_values_too(self):
        # `update` re-reads files whose mtime differs: not these.
        self.album("Some Artist", "[1997] Some Album")
        self.in_place()
        self.run_command("update")
        item = self.lib.items("track:1").get()
        assert item.title == "One"
        assert item.unverified

    def test_match_clears_flag_on_album_match(self):
        self.album("Some Artist", "[1997] Some Album")
        self.in_place()
        album = self.lib.albums().get()
        items = list(album.items())
        info = AlbumInfo(
            album="Real Album",
            album_id="id",
            artist="Real",
            tracks=[
                TrackInfo(title=f"T{n}", track_id=f"t{n}", index=n)
                for n in (1, 2)
            ],
        )
        mapping = dict(zip(items, info.tracks, strict=True))
        match = AlbumMatch(Distance(), info, mapping)
        match.apply_metadata()
        match.apply_album_metadata(album)
        for item in items:
            item.store()
        album.store()
        assert len(self.lib.items("unverified:1")) == 0
        assert len(self.lib.albums("unverified:1")) == 0

    def test_match_clears_flag_on_track_match(self):
        make_file(self.root / "Genre" / "Some Artist" / "loose.mp3")
        self.in_place(singletons=True)
        item = self.lib.items().get()
        assert item.unverified
        TrackMatch(
            Distance(), TrackInfo(title="X", track_id="x"), item
        ).apply_metadata()
        item.store()
        assert len(self.lib.items("unverified:1")) == 0


class RerunTest(InPlaceTestCase):
    def test_rerun_adds_nothing(self):
        self.album("Some Artist", "[1997] Some Album")
        self.in_place()
        before = [(i.id, i.path, i.title) for i in self.lib.items()]
        result = self.in_place()

        assert (result.albums, result.tracks, result.known) == (0, 0, 2)
        assert [(i.id, i.path, i.title) for i in self.lib.items()] == before
        assert len(self.lib.albums()) == 1

    def test_rerun_picks_up_only_new_files(self):
        folder = self.album("Some Artist", "[1997] Some Album")
        self.in_place()
        make_file(folder / "03. Three.mp3")
        make_file(self.root / "Genre" / "New Guy" / "[2010] Fresh" / "01 A.mp3")
        result = self.in_place()

        assert (result.albums, result.tracks, result.joined) == (1, 2, 1)
        assert len(self.lib.items()) == 4
        old = self.lib.albums("album:Some").get()
        assert len(old.items()) == 3
        new = self.lib.items("title:Three").get()
        assert new.album == "Some Album"
        assert new.album_id == old.id
        assert new.unverified

    def test_files_in_the_library_keep_their_data(self):
        folder = self.album("Some Artist", "[1997] Some Album")
        item = Item.from_path(os.fsencode(folder / "01. One.mp3"))
        item.title = "Imported"
        item.rating = 5
        self.lib.add(item)

        result = self.in_place()
        assert result.known == 1
        assert len(self.lib.items("path:'%s'" % (folder / "01. One.mp3"))) == 1
        kept = self.lib.items("rating:5").get()
        assert kept.title == "Imported"
        assert not kept.get("unverified")

    def test_duplicate_albums_are_kept_apart_and_counted(self):
        self.album("Some Artist", "[1997] Some Album")
        other = self.root / "Elsewhere" / "Some Artist" / "[1997] Some Album"
        make_file(other / "01. One.mp3")
        result = self.in_place()

        assert result.albums == 2
        assert len(result.duplicates) == 1
        assert len(self.lib.albums()) == 2

        make_file(
            self.root / "More" / "Some Artist" / "[1997] Some Album" / "x.mp3"
        )
        assert len(self.in_place().duplicates) == 1

    def test_symlinked_folders_do_not_add_files_twice(self):
        self.album("Some Artist", "[1997] Some Album")
        (self.root / "Genre" / "Some Artist" / "a loop").symlink_to("..")
        (self.root / "A link").symlink_to(self.root / "Genre")
        result = self.in_place()
        assert result.tracks == 2
        assert len(self.lib.items()) == 2

    def test_progress_names_what_is_being_read(self):
        self.album("Some Artist", "[1997] Some Album")
        self.album("Some Artist", "[1998] Other Album")
        seen: list[str] = []
        self.in_place(progress=seen.append)
        assert seen[0].startswith("Looking for music in")
        assert [s for s in seen if s.startswith("Reading [")] == [
            "Reading [1/2] [1997] Some Album",
            "Reading [2/2] [1998] Other Album",
        ]

    def test_pretend_changes_nothing(self):
        self.album("Some Artist", "[1997] Some Album")
        result = self.in_place(pretend=True)
        assert (result.albums, result.tracks) == (1, 2)
        assert result.lines
        assert len(self.lib.items()) == 0
        assert len(self.lib.albums()) == 0

    def test_unreadable_files_are_counted(self):
        folder = self.album("Some Artist", "[1997] Some Album")
        # Broken MP3 data is no reason to stop.
        (folder / "03. Broken.mp3").write_bytes(b"\x00" * 10)
        (folder / "notes.txt").write_text("not music")
        result = self.in_place()
        assert result.tracks == 2


class CoverTest(InPlaceTestCase):
    def test_cover_is_recorded_in_place(self):
        folder = self.album("Some Artist", "[1997] Some Album")
        shutil.copy(_common.RSRC / "abbey.jpg", folder / "Cover.JPG")
        before = snapshot(self.root)
        result = self.in_place()

        album = self.lib.albums().get()
        assert album.artpath == os.fsencode(folder / "Cover.JPG")
        assert result.covers == 1
        assert snapshot(self.root) == before

    def test_cover_names_follow_fetchart_naming(self):
        folder = self.album("Some Artist", "[1997] Some Album")
        shutil.copy(_common.RSRC / "abbey.jpg", folder / "folder.jpg")
        shutil.copy(_common.RSRC / "abbey.jpg", folder / "random.jpg")
        found = find_cover([os.fsencode(folder)])
        assert found == os.fsencode(folder / "folder.jpg")

        shutil.copy(_common.RSRC / "abbey.jpg", folder / "front.jpg")
        assert find_cover([os.fsencode(folder)]) == os.fsencode(
            folder / "front.jpg"
        )
        self.config["art_filename"] = "random"
        assert cover_names()[0] == "random"
        assert find_cover([os.fsencode(folder)]) == os.fsencode(
            folder / "random.jpg"
        )

    def test_no_cover(self):
        folder = self.album("Some Artist", "[1997] Some Album")
        (folder / "booklet.pdf").write_bytes(b"")
        self.in_place()
        assert not self.lib.albums().get().artpath


class UntouchedFilesTest(PluginMixin, IOMixin, BeetsTestCase):
    plugin = "scrub"
    preload_plugin = False

    def test_nothing_changes_with_plugins_and_move_write_on(self):
        root = self.temp_path / "music"
        folder = root / "Genre" / "Some Artist" / "[1997] Some Album"
        make_file(folder / "01 One.mp3")
        make_file(folder / "02 Two.mp3", title="Tagged")
        shutil.copy(_common.RSRC / "abbey.jpg", folder / "cover.jpg")
        (folder / "junk.txt").write_text("clutter")
        make_file(root / "Genre" / "Other" / "[2000] Loose" / "x.mp3")
        self.load_plugins("fromfilename", "fetchart", "embedart", "scrub")
        self.config["import"]["move"] = True
        self.config["import"]["write"] = True
        self.config["import"]["incremental"] = True
        self.config["clutter"] = ["*.txt"]

        before = snapshot(root)
        self.run_command("import", "--in-place", str(root))
        assert snapshot(root) == before
        assert len(self.lib.items("unverified:1")) == 3
        self.run_command("import", "--in-place", str(root))
        assert snapshot(root) == before
        assert len(self.lib.items()) == 3

    def test_no_plugin_event_fires(self):
        root = self.temp_path / "music"
        make_file(root / "Genre" / "A" / "[1997] B" / "01 One.mp3")
        called = []

        class Spy(plugins.BeetsPlugin):
            def __init__(self):
                super().__init__()
                for event in (
                    "import_begin",
                    "import_task_created",
                    "import_task_start",
                    "import_task_choice",
                    "import_task_files",
                    "album_imported",
                    "item_imported",
                    "import",
                ):
                    self.register_listener(
                        event, lambda *a, _e=event, **k: called.append(_e)
                    )

        self.register_plugin(Spy)
        self.run_command("import", "--in-place", str(root))
        assert called == []
        assert len(self.lib.items()) == 1


class CommandLineTest(InPlaceTestCase):
    def test_conflicting_flags_are_errors(self):
        self.album("Some Artist", "[1997] Some Album")
        for flag in ("-m", "-c", "-w", "-a", "-L", "--from-scratch"):
            with pytest.raises(UserError, match="can't be combined"):
                self.run_command("import", "--in-place", flag, str(self.root))
        assert len(self.lib.items()) == 0

    def test_error_names_all_conflicts(self):
        self.album("Some Artist", "[1997] Some Album")
        with pytest.raises(UserError) as err:
            self.run_command("import", "--in-place", "-m", "-w", str(self.root))
        assert "-m/--move" in str(err.value)
        assert "-w/--write" in str(err.value)

    def test_negative_flags_are_fine(self):
        self.album("Some Artist", "[1997] Some Album")
        self.run_command(
            "import", "--in-place", "-M", "-W", "-C", str(self.root)
        )
        assert len(self.lib.items()) == 2

    def test_needs_a_path_that_exists(self):
        with pytest.raises(UserError, match="no path"):
            self.run_command("import", "--in-place")
        with pytest.raises(UserError, match="no such file"):
            self.run_command("import", "--in-place", str(self.root / "nope"))

    def test_summary(self):
        self.album("Some Artist", "[1997] Some Album")
        out = self.run_with_output("import", "--in-place", str(self.root))
        assert "Added 1 albums (2 tracks)" in out
        assert "2 tracks" in out
        assert "unverified" in out
        out = self.run_with_output("import", "--in-place", str(self.root))
        assert "2 files were already in the library" in out
        assert "Nothing new to add" in out

    def test_works_without_a_tty_and_never_prompts(self):
        self.album("Some Artist", "[1997] Some Album")
        with patch("builtins.input", side_effect=AssertionError("prompt")):
            self.run_command("import", "--in-place", str(self.root))

    def test_ls_queries(self):
        self.album("Some Artist", "[1997] Some Album")
        self.run_command("import", "--in-place", str(self.root))
        assert "Some Album" in self.run_with_output("ls", "-a", "unverified:1")
        assert "One" in self.run_with_output("ls", "unverified:1")
        assert self.run_with_output("ls", "unverified:0") == ""


class ReimportTest(AutotagImportHelper, BeetsTestCase):
    """A normal import of in-place albums clears the flag when it matches."""

    def setUp(self):
        super().setUp()
        self.prepare_album_for_import(2)
        self.config["import"]["copy"] = False
        folder = self.import_path / "album"
        import_in_place(self.lib, [os.fsencode(folder)])
        assert len(self.lib.items("unverified:1")) == 2

    def reimport(self, choice):
        session = self.setup_importer(copy=False, move=False, write=False)
        session.add_choice(choice)
        session.run()

    def test_applied_match_clears_flag(self):
        self.reimport(importer.Action.APPLY)
        assert len(self.lib.items()) == 2
        assert len(self.lib.items("unverified:1")) == 0
        assert len(self.lib.albums("unverified:1")) == 0
        assert len(self.lib.albums()) == 1

    def test_as_is_import_keeps_flag(self):
        self.reimport(importer.Action.ASIS)
        assert len(self.lib.items()) == 2
        assert len(self.lib.items("unverified:1")) == 2
        assert len(self.lib.albums("unverified:1")) == 1


class FillMissingTagsTest(BeetsTestCase):
    def items(self, *names):
        return [
            Item(path=os.fsencode(n), title="", artist="", album="")
            for n in names
        ]

    def test_artist_dir_uses_folder_name(self):
        items = self.items("/m/g/Artist/loose.mp3")
        fill_missing_tags(items, b"/m", as_album=False, artist_dir=True)
        assert items[0].artist == "Artist"
        assert items[0].title == "loose"

    def test_numbers_are_not_a_title(self):
        items = self.items("/m/g/Artist/[1997] Album/01.mp3")
        fill_missing_tags(items, b"/m")
        assert items[0].track == 1

    def test_a_year_is_not_a_track_number(self):
        items = self.items("/m/Artist/[1997] Album/1979.mp3")
        fill_missing_tags(items, b"/m")
        assert items[0].track == 0
        assert items[0].title == "1979"

    def test_a_number_is_not_an_artist(self):
        items = self.items(
            "/m/Metallica/[1983] Kill/1-01 Hit.mp3",
            "/m/Metallica/[1983] Kill/1-02 Run.mp3",
        )
        fill_missing_tags(items, b"/m")
        assert {i.artist for i in items} == {"Metallica"}
        assert {i.albumartist for i in items} == {"Metallica"}


class MbsyncTest(PluginMixin, BeetsTestCase):
    plugin = "mbsync"

    @patch(
        "beets.metadata_plugins.album_for_id",
        Mock(
            side_effect=lambda *_: AlbumInfo(
                album_id="album id",
                album="new album",
                tracks=[TrackInfo(track_id="track id", title="new title")],
            )
        ),
    )
    @patch(
        "beets.metadata_plugins.track_for_id",
        Mock(
            side_effect=lambda *_: TrackInfo(
                track_id="single id", title="new title"
            )
        ),
    )
    def test_mbsync_clears_the_flag(self):
        item = Item(
            album="old album",
            mb_albumid="album id",
            mb_trackid="track id",
            data_source="data_source",
            unverified=True,
        )
        album = self.lib.add_album([item])
        album.unverified = True
        album.store()
        single = Item(
            title="old",
            mb_trackid="single id",
            data_source="data_source",
            unverified=True,
        )
        self.lib.add(single)

        self.run_command("mbsync")

        assert len(self.lib.items("unverified:1")) == 0
        assert len(self.lib.albums("unverified:1")) == 0
