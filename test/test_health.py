"""Tests for `beet relocate`, matched lengths and `beet doctor --fix`."""

import os
import shutil
from pathlib import Path
from unittest.mock import patch

import pytest
from mediafile import MediaFile

from beets.autotag.hooks import AlbumInfo, TrackInfo
from beets.autotag.match import AlbumMatch, Distance, TrackMatch
from beets.exceptions import UserError
from beets.library import Item, Library, relocate
from beets.test import _common
from beets.test.helper import BeetsTestCase, IOMixin
from beets.ui.commands.update import update_items
from beetsplug import doctor


class HealthTestCase(IOMixin, BeetsTestCase):
    def setUp(self):
        super().setUp()
        # A database on disk, so that backups work.
        self.lib = Library(str(self.temp_path / "lib.db"), str(self.lib_path))
        self.libdir = os.fsdecode(self.lib_path)

    def track(self, folder, name, title, **fields):
        """Copy a real audio file to libdir/folder/name and add an item."""
        directory = os.path.join(self.libdir, folder)
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, name)
        shutil.copy(_common.RSRC / "full.mp3", path)
        mf = MediaFile(path)
        mf.title = title
        mf.artist = fields.pop("artist", "Band")
        mf.mb_trackid = fields.get("mb_trackid")
        mf.save()
        item = Item.from_path(path)
        length = fields.pop("length", None)
        for key, value in fields.items():
            item[key] = value
        self.lib.add(item)
        if length is not None:
            self.stored_length(item, length)
        return item

    def stored_length(self, item, length):
        """Set the stored length like an old import did."""
        with self.lib.transaction() as tx:
            tx.mutate("UPDATE items SET length=? WHERE id=?", (length, item.id))
        item.load()

    def move_dir(self, old, new):
        os.rename(
            os.path.join(self.libdir, old), os.path.join(self.libdir, new)
        )

    def relocate(self, *args):
        return self.run_with_output("relocate", *args)


class RelocateTest(HealthTestCase):
    def test_moved_folder_is_repointed_keeping_attributes(self):
        a = self.track("old", "01 One.mp3", "One", foo="bar")
        b = self.track("old", "02 Two.mp3", "Two")
        a_id, added = a.id, a.added
        self.move_dir("old", "new")
        mtime = os.stat(os.path.join(self.libdir, "new", "01 One.mp3")).st_mtime

        out = self.relocate("-y")

        assert "Repointed 2 items" in out
        assert "old\n    -> " in out
        again = self.lib.get_item(a_id)
        assert again.filepath == self.lib_path / "new" / "01 One.mp3"
        assert again.foo == "bar"
        assert again.added == added
        assert self.lib.get_item(b.id).filepath.parent.name == "new"
        assert len(list(self.temp_path.glob("lib.db-before-relocate*"))) == 1
        # Files stay untouched.
        stat = os.stat(os.path.join(self.libdir, "new", "01 One.mp3"))
        assert stat.st_mtime == mtime

    def test_nothing_changes_without_terminal_or_with_pretend(self):
        item = self.track("old", "a.mp3", "A")
        self.move_dir("old", "new")
        for args in ((), ("-p",)):
            self.relocate(*args)
            assert self.lib.get_item(item.id).filepath.parent.name == "old"
        assert "Not a terminal" in self.relocate()

    def test_prompt_declined(self):
        item = self.track("old", "a.mp3", "A")
        self.move_dir("old", "new")
        with (
            patch.object(relocate, "interactive", return_value=True),
            patch("beets.ui.input_yn", return_value=False),
        ):
            self.relocate()
        assert self.lib.get_item(item.id).filepath.parent.name == "old"

    def test_renamed_file_is_found_by_tags(self):
        item = self.track("album", "01 Song.mp3", "Song")
        os.rename(
            os.path.join(self.libdir, "album", "01 Song.mp3"),
            os.path.join(self.libdir, "album", "Band - Song.mp3"),
        )
        self.relocate("-y")
        assert self.lib.get_item(item.id).filepath.name == "Band - Song.mp3"

    def test_similar_titles_are_not_confused(self):
        seed = self.track("old", "Seed.mp3", "Seed")
        v2004 = self.track(
            "old", "Seed (2004 Version).mp3", "Seed (2004 Version)"
        )
        # Only the second one survives, renamed.
        os.remove(seed.path)
        os.rename(
            v2004.path, os.path.join(self.libdir, "old", "other name.mp3")
        )
        out = self.relocate("-y")
        assert self.lib.get_item(v2004.id).filepath.name == "other name.mp3"
        assert not os.path.exists(self.lib.get_item(seed.id).path)
        assert "not found" in out

    def test_both_versions_find_their_own_file(self):
        seed = self.track("old", "Seed.mp3", "Seed")
        v2004 = self.track(
            "old", "Seed (2004 Version).mp3", "Seed (2004 Version)"
        )
        self.move_dir("old", "new")
        self.relocate("-y")
        assert self.lib.get_item(seed.id).filepath.name == "Seed.mp3"
        assert (
            self.lib.get_item(v2004.id).filepath.name
            == "Seed (2004 Version).mp3"
        )

    def test_same_track_name_on_another_album_is_not_taken(self):
        def tagged(folder, album):
            item = self.track(folder, "01 Intro.mp3", "Intro")
            mf = MediaFile(item.path)
            mf.album = album
            mf.save()
            item.read()
            item.store()
            return item

        gone = tagged("X", "Album X")
        other = tagged("Y", "Album Y")
        other.remove()  # a new album that is not in the library
        os.remove(gone.path)
        out = self.relocate("-y")
        assert "Repointed" not in out
        assert not os.path.exists(self.lib.get_item(gone.id).path)

    def test_renamed_files_are_not_scored_against_every_item(self):
        items = [self.track("old", f"{n}.mp3", f"Title {n}") for n in range(30)]
        for n in range(30):
            os.rename(
                os.path.join(self.libdir, "old", f"{n}.mp3"),
                os.path.join(self.libdir, "old", f"renamed {n}.mp3"),
            )
        with patch.object(relocate, "score", wraps=relocate.score) as score:
            self.relocate("-y")
        assert score.call_count < 3 * len(items)
        for n, item in enumerate(items):
            expected = f"renamed {n}.mp3"
            assert self.lib.get_item(item.id).filepath.name == expected

    def test_length_mismatch_does_not_veto(self):
        item = self.track("old", "a.mp3", "A", length=999.0)
        self.move_dir("old", "new")
        self.relocate("-y")
        assert self.lib.get_item(item.id).filepath.parent.name == "new"

    def test_ambiguous_copies_are_listed_not_guessed(self):
        item = self.track("old", "a.mp3", "A")
        os.makedirs(os.path.join(self.libdir, "x"))
        os.makedirs(os.path.join(self.libdir, "y"))
        shutil.copy(item.path, os.path.join(self.libdir, "x", "a.mp3"))
        shutil.copy(item.path, os.path.join(self.libdir, "y", "a.mp3"))
        os.remove(item.path)
        out = self.relocate("-y")
        assert "ambiguous" in out
        assert "Repointed" not in out
        assert not os.path.exists(self.lib.get_item(item.id).path)

    def test_one_file_serves_only_one_item(self):
        a = self.track("one", "a.mp3", "A")
        b = self.track("two", "a.mp3", "A")
        for item in (a, b):
            os.remove(item.path)
        shutil.copy(
            _common.RSRC / "full.mp3", os.path.join(self.libdir, "a.mp3")
        )
        tag = MediaFile(os.path.join(self.libdir, "a.mp3"))
        tag.title, tag.artist = "A", "Band"
        tag.save()
        out = self.relocate("-y")
        assert "ambiguous" in out
        assert "Repointed" not in out

    def test_search_directory(self):
        item = self.track("old", "a.mp3", "A")
        elsewhere = self.temp_path / "elsewhere"
        elsewhere.mkdir()
        shutil.move(item.path, elsewhere / "a.mp3")
        assert "not found" in self.relocate("-y")
        self.relocate("-y", "--search", str(elsewhere))
        assert self.lib.get_item(item.id).filepath.parent == elsewhere

    def test_absent_drive_is_refused(self):
        item = self.track("old", "a.mp3", "A")
        item.path = b"/nonexistent-drive/media/music/a.mp3"
        item.store()
        out = self.relocate("-y")
        assert "is not available" in out
        assert "No items with missing files" not in out
        assert self.lib.get_item(item.id).path.startswith(b"/nonexistent")
        missing, unreachable = doctor.missing_files(self.lib)
        assert not missing
        assert list(unreachable) == [b"/nonexistent-drive/media"]

    def test_absent_library_directory_is_refused(self):
        self.track("old", "a.mp3", "A")
        shutil.rmtree(self.libdir)
        out = self.relocate("-y")
        assert "is not available" in out
        assert "Repointed" not in out

    def test_cover_moves_along(self):
        item = self.track("old", "a.mp3", "A")
        album = self.lib.add_album([item])
        art = os.path.join(self.libdir, "old", "cover.jpg")
        Path(art).write_bytes(b"jpg")
        album.artpath = art.encode()
        album.store()
        self.move_dir("old", "new")
        self.relocate("-y")
        assert (
            self.lib.get_album(album.id).artpath
            == os.path.join(self.libdir, "new", "cover.jpg").encode()
        )

    def test_update_hints_at_relocate(self):
        item = self.track("old", "a.mp3", "A")
        self.move_dir("old", "new")
        self.io.getoutput()
        update_items(self.lib, [item], False, True, None)
        out = self.io.getoutput()
        assert "exist elsewhere in the library" in out
        assert "beet relocate" in out
        assert os.path.exists(self.lib.get_item(item.id).path) is False


class MatchedLengthTest(HealthTestCase):
    def info(self, length):
        return TrackInfo(title="T", track_id="id", length=length, index=1)

    def test_track_match_stores_and_clears_matched_length(self):
        item = self.track("a", "a.mp3", "A")
        TrackMatch(Distance(), self.info(123.5), item).apply_metadata()
        item.store()
        assert self.lib.get_item(item.id).matched_length == 123.5
        TrackMatch(Distance(), self.info(None), item).apply_metadata()
        item.store()
        assert self.lib.get_item(item.id).get("matched_length") is None

    def test_album_match_stores_matched_length(self):
        item = self.track("a", "a.mp3", "A")
        album = AlbumInfo(tracks=[self.info(77.0)], album="Alb", album_id="aid")
        mapping = {item: album.tracks[0]}
        AlbumMatch(Distance(), album, mapping).apply_metadata()
        assert item.matched_length == 77.0

    def test_matched_length_is_not_written_to_files(self):
        item = self.track("a", "a.mp3", "A")
        item.matched_length = 5.0
        item.write()
        assert not hasattr(MediaFile(item.path), "matched_length")
        assert "matched_length" not in Item._media_fields

    def test_read_keeps_old_length_of_matched_item(self):
        item = self.track("a", "a.mp3", "A", mb_trackid="x", length=300.0)
        item.read()
        assert item.length != 300.0
        assert item.matched_length == 300.0
        # Never overwritten once present.
        item.length = 1.0
        item.read()
        assert item.matched_length == 300.0

    def test_read_ignores_small_differences_and_unmatched(self):
        small = self.track("a", "a.mp3", "A", mb_trackid="x")
        audio = small.length
        small.length = audio + 1.0
        small.read()
        assert small.get("matched_length", with_album=False) is None
        plain = self.track("b", "b.mp3", "B", length=300.0)
        plain.read()
        assert plain.get("matched_length", with_album=False) is None


class DoctorHealthTest(HealthTestCase):
    def setUp(self):
        super().setUp()
        self.config["plugins"] = ["doctor"]

    def doctor(self, *args):
        return self.run_with_output("doctor", *args)

    def test_missing_is_a_check_in_plain_doctor(self):
        self.track("old", "a.mp3", "A")
        self.move_dir("old", "new")
        out = self.doctor()
        assert "Items whose file is missing (1)" in out
        assert "beet relocate" in out

    def test_select_checks_and_unknown_name(self):
        self.track("a", "a.mp3", "A")
        out = self.doctor("lengths", "art")
        assert "Albums without cover art" in out
        assert "differs from the matched one: none" in out
        assert "Incomplete" not in out
        with pytest.raises(UserError, match="unknown check: nonsense"):
            self.doctor("nonsense")

    def test_length_check_uses_matched_length_and_threshold(self):
        near = self.track("a", "near.mp3", "Near", mb_trackid="1")
        far = self.track("a", "far.mp3", "Far", mb_trackid="2")
        audio = near.length
        self.stored_length(near, audio + 5)
        self.stored_length(far, audio + 40)
        out = self.doctor("lengths")
        assert "(1)" in out
        assert "Far" in out
        assert "Near" not in out
        assert "hidden tracks or another version" in out
        assert "-40s" in out
        # matched_length wins over the stored length.
        near.matched_length = audio + 100
        near.store()
        diffs = doctor.length_differences(self.lib, 10)
        assert [d.item.title for d in diffs] == ["Near", "Far"]
        out = self.doctor("lengths", "--length-threshold", "60")
        assert "Far" not in out
        assert "Near" in out

    def test_never_matched_items_are_not_checked(self):
        item = self.track("a", "a.mp3", "A", length=500.0)
        assert not doctor.length_differences(self.lib, 10, [item])

    def test_fix_without_terminal_changes_nothing(self):
        item = self.track("old", "a.mp3", "A")
        self.move_dir("old", "new")
        out = self.doctor("--fix", "missing")
        assert "Not a terminal" in out
        assert not os.path.exists(self.lib.get_item(item.id).path)

    def test_fix_missing_with_yes_relocates(self):
        item = self.track("old", "a.mp3", "A")
        self.move_dir("old", "new")
        self.doctor("--fix", "-y", "missing")
        assert os.path.exists(self.lib.get_item(item.id).path)

    def test_fix_lengths_shows_command_and_never_runs_with_yes(self):
        item = self.track("a", "a.mp3", "A", mb_trackid="1")
        self.stored_length(item, item.length + 50)
        album = self.lib.add_album([item])
        with patch("subprocess.run") as run:
            out = self.doctor("--fix", "-y", "lengths")
        assert f"beet import -L album_id:{album.id}" in out
        run.assert_not_called()

    def test_fix_lengths_runs_when_confirmed(self):
        item = self.track("a", "a.mp3", "A", mb_trackid="1")
        self.stored_length(item, item.length + 50)
        with (
            patch.object(relocate, "interactive", return_value=True),
            patch("beets.ui.input_yn", return_value=True),
            patch("subprocess.run") as run,
        ):
            self.doctor("--fix", "lengths")
        assert run.call_args.args[0][-3:] == ["import", "-L", f"id:{item.id}"]

    def test_fix_untracked_only_shows_command(self):
        folder = os.path.join(self.libdir, "new stuff")
        os.makedirs(folder)
        shutil.copy(_common.RSRC / "full.mp3", folder)
        out = self.doctor("--fix", "-y", "untracked")
        assert f"beet import '{folder}'" in out
        assert len(self.lib.items()) == 0

    def test_fix_incomplete_only_reports(self):
        self.add_album(tracktotal=3, disc=1)
        out = self.doctor("--fix", "-y", "incomplete")
        assert "1/3 tracks" in out

    def test_fix_art_needs_fetchart(self):
        self.add_album()
        out = self.doctor("--fix", "-y", "art")
        assert "Enable the fetchart plugin" in out

    def test_fix_year_looks_release_up_and_skips_without_mbid(self):
        with_id = self.add_album(mb_albumid="rel-1", original_year=0)
        self.add_album(title="other", original_year=0)
        info = AlbumInfo(
            tracks=[], album="x", album_id="rel-1", original_year=1999
        )
        with patch(
            "beets.metadata_plugins.album_for_id", return_value=info
        ) as lookup:
            out = self.doctor("--fix", "-y", "year")
        lookup.assert_called_once_with("rel-1", "MusicBrainz")
        assert "original_year -> 1999" in out
        assert "no release ID" in out
        assert self.lib.get_album(with_id.id).original_year == 1999


class FolderMergeTest(HealthTestCase):
    def setUp(self):
        super().setUp()
        self.config["plugins"] = ["doctor"]

    def test_merge_never_overwrites_and_updates_paths(self):
        # "Germ" holds most items and wins.
        keep = self.track("Germ", "01.mp3", "One")
        self.track("Germ", "05.mp3", "Five")
        self.track("Germ", "06.mp3", "Six")
        self.track("Germ", "07.mp3", "Seven")
        moved = self.track("GERM", "02.mp3", "Two")
        clash = self.track("GERM", "01.mp3", "Clash")
        sub = self.track("GERM/CD2", "03.mp3", "Three")
        album = self.lib.add_album([moved])
        art = os.path.join(self.libdir, "GERM", "cover.jpg")
        Path(art).write_bytes(b"jpg")
        album.artpath = art.encode()
        album.store()
        out = self.run_with_output("doctor", "--fix", "-y", "case")
        germ = self.lib_path / "Germ"
        assert self.lib.get_item(keep.id).filepath == germ / "01.mp3"
        assert self.lib.get_item(moved.id).filepath == germ / "02.mp3"
        assert self.lib.get_item(sub.id).filepath == germ / "CD2" / "03.mp3"
        assert self.lib.get_album(album.id).artpath == bytes(germ / "cover.jpg")
        # The clash stays where it is, untouched.
        assert (
            self.lib.get_item(clash.id).filepath
            == self.lib_path / "GERM" / "01.mp3"
        )
        assert os.path.exists(clash.path)
        assert (germ / "01.mp3").read_bytes() != b""
        assert MediaFile(germ / "01.mp3").title == "One"
        assert "not merged, target exists" in out

    def test_nested_case_variants_inside_a_merged_folder(self):
        for n in "1234":
            self.track("Germ", f"0{n}.mp3", f"T{n}")
        one = self.track("GERM/CD1", "11.mp3", "Eleven")
        two = self.track("GERM/cd1", "12.mp3", "Twelve")
        out = self.run_with_output("doctor", "--fix", "-y", "case")
        assert "Traceback" not in out
        germ = self.lib_path / "Germ"
        folder = self.lib.get_item(one.id).filepath.parent
        assert folder.parent == germ
        assert self.lib.get_item(two.id).filepath == folder / "12.mp3"
        assert len([p for p in germ.iterdir() if p.is_dir()]) == 1
        assert not (self.lib_path / "GERM").exists()
        for item in self.lib.items():
            assert os.path.exists(item.path)

    def test_equal_folders_prefer_the_one_not_in_capitals(self):
        a = os.path.join(self.libdir, "Germ")
        b = os.path.join(self.libdir, "GERM")
        os.makedirs(a)
        os.makedirs(b)
        merges = doctor.plan_folder_merge(self.lib, [b.encode(), a.encode()])
        assert [m.target for m in merges] == [a.encode()]

    def test_merge_removes_emptied_source(self):
        self.track("Germ", "01.mp3", "One")
        self.track("GERM", "02.mp3", "Two")
        self.track("Germ", "03.mp3", "Three")
        self.run_with_output("doctor", "--fix", "-y", "case")
        assert not (self.lib_path / "GERM").exists()
        assert len(list((self.lib_path / "Germ").iterdir())) == 3

    def test_same_directory_on_case_insensitive_fs_is_skipped(self):
        a = os.path.join(self.libdir, "Germ")
        os.makedirs(a)
        with patch.object(doctor, "_same_dir", return_value=True):
            merges = doctor.plan_folder_merge(
                self.lib, [a.encode(), a.upper().encode()]
            )
        assert merges == []

    def test_no_terminal_no_merge(self):
        self.track("Germ", "01.mp3", "One")
        moved = self.track("GERM", "02.mp3", "Two")
        out = self.run_with_output("doctor", "--fix", "case")
        assert "Not a terminal" in out
        assert self.lib.get_item(moved.id).filepath.parent.name == "GERM"
