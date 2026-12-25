"""Tests for the store of skipped imports and `beet skipped`."""

import json
import os
import shutil
import sqlite3
from unittest.mock import patch

import pytest
from mediafile import MediaFile

from beets import plugins
from beets.autotag.hooks import AlbumInfo, TrackInfo
from beets.importer import Action, ImportAbortError, ImportTask, skipstore
from beets.importer.skipstore import SkipStore
from beets.test import _common
from beets.test.helper import AutotagStub, BeetsTestCase, IOMixin
from beets.ui import UserError


def _make_album(root, name, count=2, album="Tag Album", artist="Tag Artist"):
    """Create a directory with `count` tagged tracks."""
    path = root / name
    path.mkdir(parents=True, exist_ok=True)
    for i in range(1, count + 1):
        track = path / f"track_{i}.mp3"
        shutil.copy(_common.RSRC / "full.mp3", track)
        mf = MediaFile(track)
        mf.update(
            {
                "album": album,
                "albumartist": None,
                "mb_albumid": None,
                "comp": None,
                "artist": artist,
                "title": f"Tag Track {i}",
                "track": i,
                "mb_trackid": None,
            }
        )
        mf.save()
    return path


def _info():
    return AlbumInfo(
        album="Album",
        album_id="a1",
        artist="Artist",
        artists=["Artist", "Other"],
        artist_id="x",
        data_source="Test",
        year=2001,
        va=True,
        tracks=[
            TrackInfo(title="One", track_id="t1", index=1, length=12.5),
            TrackInfo(title="Two", track_id="t2", index=2, medium=1),
        ],
    )


class TestCodec:
    def test_album_info_round_trips(self):
        info = _info()
        data = json.loads(json.dumps(skipstore.info_to_json(info)))
        back = skipstore.info_from_json(data)
        assert type(back) is AlbumInfo
        assert dict(back) == dict(info)
        assert all(type(t) is TrackInfo for t in back.tracks)
        assert [dict(t) for t in back.tracks] == [dict(t) for t in info.tracks]

    def test_track_info_round_trips(self):
        track = TrackInfo(title="T", track_id="t", index=1, length=1.5)
        back = skipstore.info_from_json(
            json.loads(json.dumps(skipstore.info_to_json(track)))
        )
        assert type(back) is TrackInfo
        assert dict(back) == dict(track)

    def test_non_json_values_round_trip(self):
        info = AlbumInfo(
            tracks=[],
            album="x",
            extra_tuple=(1, "a"),
            extra_set={"a", "b"},
            extra_bytes=b"\xff\x00",
            extra_dict={1: "one", "__t": "boo"},
        )
        data = json.loads(json.dumps(skipstore.info_to_json(info)))
        assert dict(skipstore.info_from_json(data)) == dict(info)

    def test_unknown_types_are_refused(self):
        info = AlbumInfo(tracks=[], album="x", extra=object())
        with pytest.raises(TypeError):
            skipstore.info_to_json(info)

    def test_pseudo_album_info_round_trips(self):
        from beetsplug.mbpseudo import PseudoAlbumInfo

        official = _info()
        pseudo_release = _info()
        pseudo_release["album"] = "Pseudo"
        pseudo = PseudoAlbumInfo(pseudo_release, official)
        pseudo.use_official_as_ref()

        data = json.loads(json.dumps(skipstore.info_to_json(pseudo)))
        back = skipstore.info_from_json(data)

        assert type(back) is PseudoAlbumInfo
        assert dict(back) == dict(pseudo)
        assert dict(back.get_official_release()) == dict(official)
        assert back.__dict__["_pseudo_source"] is False

    def test_unknown_subclass_comes_back_as_plain_info(self):
        class Odd(AlbumInfo):
            pass

        data = skipstore.info_to_json(Odd(tracks=[], album="x"))
        back = skipstore.info_from_json(data)
        assert type(back) is AlbumInfo
        assert back.album == "x"


class SkippedTestBase(IOMixin, BeetsTestCase):
    def setUp(self):
        super().setUp()
        self.stub = AutotagStub(AutotagStub.BAD).install()
        self.addCleanup(self.stub.restore)
        self.root = self.temp_path / "music"
        self.store = SkipStore()

    def quiet_import(self, *paths, fallback="skip", extra=()):
        self.run_command(
            "import",
            "-q",
            "--quiet-fallback",
            fallback,
            *extra,
            *map(str, paths),
        )

    def entries(self):
        return self.store.load()[0]


class RecordTest(SkippedTestBase):
    def test_quiet_skip_saves_everything_needed(self):
        album = _make_album(self.root, "a")
        self.stub.length = 7
        self.config["match"]["rec_gap_thresh"] = 0.0
        self.quiet_import(album)

        (entry,) = self.entries()
        assert entry.paths == [os.fsencode(album)]
        assert entry.reason == "weak-match"
        assert not entry.singleton
        assert len(entry.candidates) == 5
        assert len(entry.files) == 2
        assert [p for p, _, _ in entry.files] == sorted(
            os.fsencode(p) for p in album.iterdir()
        )
        infos = entry.load_infos()
        assert [type(i) for i in infos] == [AlbumInfo] * 5
        assert all(len(i.tracks) == 2 for i in infos)
        assert os.path.basename(self.store.path) == "skipped.db"
        assert not len(self.lib.items())

    def test_no_candidates_is_no_match(self):
        self.stub.matching = AutotagStub.NONE
        self.quiet_import(_make_album(self.root, "a"))
        (entry,) = self.entries()
        assert entry.reason == "no-match"
        assert entry.candidates == []

    def test_gap_too_small_is_close_matches(self):
        self.quiet_import(_make_album(self.root, "a"))
        (entry,) = self.entries()
        assert entry.reason == "close-matches"

    def test_choice_of_the_user_is_recorded_as_such(self):
        album = _make_album(self.root, "a")
        self.config["import"]["log"] = str(self.temp_path / "import.log")
        self.io.addinput("s")
        self.run_command("import", str(album))
        (entry,) = self.entries()
        assert entry.reason == "user"
        assert entry.candidates

    def test_duplicate_skip_is_recorded(self):
        first = _make_album(self.root, "a")
        second = _make_album(self.root, "b")
        self.stub.matching = AutotagStub.IDENT
        self.quiet_import(first, fallback="asis")
        assert len(self.lib.items()) == 2
        self.config["import"]["duplicate_action"] = "skip"
        self.quiet_import(second, fallback="asis")
        (entry,) = self.entries()
        assert entry.paths == [os.fsencode(second)]
        assert entry.reason == "duplicate"

    def test_not_saved_when_pretending_or_aborting(self):
        album = _make_album(self.root, "a")
        self.run_command("import", "-q", "--pretend", str(album))
        assert not self.store.exists()

        with patch.object(
            ImportTask, "choose_match", side_effect=ImportAbortError
        ):
            self.quiet_import(album)
        assert not self.store.exists()

    def test_singleton_skip_is_recorded(self):
        album = _make_album(self.root, "a", count=1)
        self.quiet_import(album, extra=["-s"])
        (entry,) = self.entries()
        assert entry.singleton
        assert entry.reason in {"weak-match", "no-match"}

    def test_skip_is_forgotten_when_files_are_imported(self):
        album = _make_album(self.root, "a")
        self.quiet_import(album)
        assert len(self.entries()) == 1
        self.quiet_import(album, fallback="asis", extra=["-I"])
        assert len(self.lib.items()) == 2
        assert self.entries() == []

    def test_forgetting_imported_files_does_not_parse_payloads(self):
        # It runs for every imported task: with a big store, parsing every
        # saved candidate each time made imports an order of magnitude slower.
        a, b = _make_album(self.root, "a"), _make_album(self.root, "b")
        self.quiet_import(a)
        with patch.object(
            skipstore.SkipEntry, "from_json", side_effect=AssertionError
        ):
            self.quiet_import(b, fallback="asis", extra=["-I"])
            assert self.store.delete_overlapping([os.fsencode(a)]) == 1
        assert self.entries() == []

    def test_corrupt_store_never_breaks_an_import(self):
        album = _make_album(self.root, "a")
        with open(self.store.path, "wb") as f:
            f.write(b"this is not a database" * 100)
        self.quiet_import(album, fallback="asis")
        assert len(self.lib.items()) == 2

    def test_corrupt_store_is_explained_not_a_traceback(self):
        with open(self.store.path, "wb") as f:
            f.write(b"this is not a database" * 100)
        for args in (["skipped"], ["skipped", "--forget", "-y"]):
            with pytest.raises(UserError, match="Delete the file"):
                self.run_command(*args)

    def test_locked_store_never_breaks_an_import(self):
        album = _make_album(self.root, "a")
        other = sqlite3.connect(self.store.path)
        other.execute("CREATE TABLE IF NOT EXISTS skips (key TEXT)")
        other.execute("BEGIN EXCLUSIVE")
        try:
            with patch.object(skipstore, "TIMEOUT", 0.05):
                self.quiet_import(album)
        finally:
            other.rollback()
            other.close()
        assert not len(self.lib.items())  # it ran to its end, skipping

    def test_unreadable_rows_are_counted_not_fatal(self):
        album = _make_album(self.root, "a")
        self.quiet_import(album)
        conn = sqlite3.connect(self.store.path)
        conn.execute("INSERT INTO skips VALUES ('k', 99, '{\"version\": 99}')")
        conn.execute("INSERT INTO skips VALUES ('j', 1, 'not json')")
        conn.commit()
        conn.close()
        entries, bad = self.store.load()
        assert len(entries) == 1
        assert bad == 2
        assert "1 skipped" in self.run_with_output("skipped")


class ListTest(SkippedTestBase):
    def test_lists_sorted_by_score_with_details(self):
        weak = _make_album(self.root, "weak")
        close = _make_album(self.root, "close")
        self.quiet_import(weak, close)
        entry = next(
            e for e in self.entries() if e.paths[0] == os.fsencode(weak)
        )
        other = AlbumInfo(
            album="Something Else",
            artist="Nobody",
            data_source="Test",
            tracks=[TrackInfo(title="Nope", index=1, track_id="n1")],
        )
        entry.candidates = [skipstore.info_to_json(other)]
        self.store.save(entry)

        out = self.run_with_output("skipped")
        assert out.index(str(close)) < out.index(str(weak))
        assert (
            "Tag Artist - Tag Album  ->  Applied Artist M - Applied Album M"
            in out
        )
        assert "Tag Artist - Tag Album  ->  Nobody - Something Else" in out
        assert "[match_source]" in out
        assert "[Test]" in out
        assert "album" in out.split(str(close))[0]  # penalties are listed
        assert "2 skipped" in out

    def test_above_filters_by_percent(self):
        self.quiet_import(_make_album(self.root, "a"))
        score = self.run_with_output("skipped").split("%")[0].strip()
        score = float(score.split()[-1])
        assert "1 skipped" in self.run_with_output(
            "skipped", "--above", str(int(score))
        )
        assert "No skipped" in self.run_with_output(
            "skipped", "--above", str(int(score) + 1)
        )

    def test_scores_follow_the_current_settings(self):
        self.quiet_import(_make_album(self.root, "a"))
        assert "Applied Album M" in self.run_with_output("skipped")
        # The saved candidates are judged again: these now count as ignored.
        self.config["match"]["ignored"] = ["artist"]
        out = self.run_with_output("skipped")
        assert "Applied Album M" not in out
        assert "no candidates" in out

    def test_no_network_is_needed(self):
        self.quiet_import(_make_album(self.root, "a"))
        with patch(
            "beets.metadata_plugins.candidates", side_effect=AssertionError
        ):
            assert "1 skipped" in self.run_with_output("skipped")

    def test_changed_files_are_stale(self):
        album = _make_album(self.root, "a")
        self.quiet_import(album)
        mf = MediaFile(album / "track_1.mp3")
        mf.title = "Changed"
        mf.save()
        out = self.run_with_output("skipped")
        assert "stale" in out
        assert "%" not in out.split("stale")[0]

    def test_vanished_files_drop_the_entry(self):
        album = _make_album(self.root, "a")
        self.quiet_import(album)
        shutil.rmtree(album)
        assert "No skipped" in self.run_with_output("skipped")
        assert self.entries() == []

    def test_entries_on_an_unmounted_drive_are_kept(self):
        drive = self.root / "drive"
        album = _make_album(drive / "artist", "a")
        self.quiet_import(album)
        drive.rename(self.root / "unmounted")
        assert "No skipped" in self.run_with_output("skipped")
        assert len(self.entries()) == 1
        (self.root / "unmounted").rename(drive)
        assert "Tag Album" in self.run_with_output("skipped")

    def test_entries_that_fail_to_score_are_kept(self):
        # A failing plugin or setting must not empty the store.
        self.quiet_import(_make_album(self.root, "a"))
        with patch.object(
            skipstore.SkipEntry, "rescore", side_effect=RuntimeError("boom")
        ):
            out = self.run_with_output("skipped")
        assert "No skipped" in out
        assert len(self.entries()) == 1
        assert "1 skipped" in self.run_with_output("skipped")

    def test_path_arguments_filter(self):
        a, b = _make_album(self.root, "a"), _make_album(self.root, "b")
        self.quiet_import(a, b)
        out = self.run_with_output("skipped", str(a))
        assert str(a) in out
        assert str(b) not in out


class AcceptTest(SkippedTestBase):
    def setUp(self):
        super().setUp()
        self.config["import"]["copy"] = True
        self.config["import"]["write"] = False
        self.stub.matching = AutotagStub.GOOD

    def make(self, name, **kwargs):
        return _make_album(self.root, name, album=f"Tag {name}", **kwargs)

    def skip_all(self, *albums):
        # Strong matches are applied in quiet mode, so skip on purpose.
        with patch(
            "beets.ui.commands.import_.session._summary_judgment",
            return_value=Action.SKIP,
        ):
            self.quiet_import(*albums)

    def test_pretend_only_previews(self):
        album = _make_album(self.root, "a")
        self.skip_all(album)
        out = self.run_with_output("skipped", "--accept", "1", "-p")
        assert str(album) in out
        assert "1 to import" in out
        assert not len(self.lib.items())

    def test_without_terminal_asks_for_yes(self):
        self.skip_all(_make_album(self.root, "a"))
        out = self.run_with_output("skipped", "--accept", "1")
        assert "--yes" in out
        assert not len(self.lib.items())
        assert len(self.entries()) == 1

    def test_accepts_through_the_importer_and_forgets(self):
        a, b = self.make("a"), self.make("b")
        self.skip_all(a, b)
        self.stub.matching = AutotagStub.NONE  # a new lookup would find none
        self.run_command("skipped", "--accept", "1", "-y")
        assert len(self.lib.items()) == 4
        assert {i.album for i in self.lib.items()} == {"Applied a", "Applied b"}
        assert self.entries() == []

    def test_confirmation_can_be_declined(self):
        self.skip_all(_make_album(self.root, "a"))
        self.io.addinput("n")
        with patch("beets.ui.commands.skipped._is_tty", return_value=True):
            self.run_command("skipped", "--accept", "1")
        assert not len(self.lib.items())
        assert len(self.entries()) == 1

    def test_threshold_is_respected(self):
        self.skip_all(_make_album(self.root, "a"))
        out = self.run_with_output("skipped", "--accept", "100", "-y")
        assert "Nothing to accept" in out
        assert not len(self.lib.items())

    def test_never_includes_duplicates_stale_or_incomplete(self):
        dup, stale, short = (self.make(n) for n in ("dup", "stale", "short"))
        self.skip_all(dup, stale)
        self.stub.matching = AutotagStub.MISSING  # one track is missing
        self.skip_all(short)
        entries = {e.paths[0]: e for e in self.entries()}
        entries[os.fsencode(dup)].reason = "duplicate"
        self.store.save(entries[os.fsencode(dup)])
        mf = MediaFile(stale / "track_1.mp3")
        mf.title = "changed"
        mf.save()

        out = self.run_with_output("skipped", "--accept", "1", "-y")
        assert "Nothing to accept" in out
        assert not len(self.lib.items())
        assert len(self.entries()) == 3

    def test_unsafe_at_import_time_keeps_the_reason(self):
        from beets.ui.commands import skipped

        album = self.make("a")
        self.skip_all(album)
        (before,) = self.entries()
        assert before.reason != "user"
        started = []
        produce = skipped.SkippedImportSession.produce_tasks

        def produce_and_note(session):
            started.append(1)
            return produce(session)

        # The match was fine when listed, but no longer when imported.
        with (
            patch.object(
                skipped.SkippedImportSession, "produce_tasks", produce_and_note
            ),
            patch.object(
                skipped, "percent", lambda _: 10.0 if started else 99.0
            ),
        ):
            out = self.run_with_output("skipped", "--accept", "50", "-y")
        assert "no longer a safe match" in out
        assert not len(self.lib.items())
        (after,) = self.entries()
        assert after.reason == before.reason

    def test_changed_settings_keep_unsafe_matches_out(self):
        self.skip_all(_make_album(self.root, "a"))
        out = self.run_with_output("skipped", "--accept", "100", "-p")
        assert "Nothing to accept" in out

    def test_duplicates_found_at_import_time_are_skipped(self):
        first = self.make("a")
        second = _make_album(self.root, "a2", album="Tag a")
        self.skip_all(first, second)
        # Never replace or merge in a bulk action, whatever is configured.
        self.config["import"]["duplicate_action"] = "remove"
        self.run_command("skipped", "--accept", "1", "-y")
        assert len(self.lib.items()) == 2
        (entry,) = self.entries()
        assert entry.reason == "duplicate"

    def test_incremental_state_is_kept(self):
        album = _make_album(self.root, "a")
        self.config["import"]["incremental"] = True
        self.skip_all(album)
        self.run_command("skipped", "--accept", "1", "-y")
        assert len(self.lib.items()) == 2
        from beets.importer.state import ImportState

        assert (os.fsencode(album),) in ImportState().taghistory

    def test_singletons(self):
        album = self.make("a", count=1)
        self.config["import"]["singletons"] = True
        self.skip_all(album)
        (entry,) = self.entries()
        assert entry.singleton
        self.config["import"]["singletons"] = False
        self.run_command("skipped", "--accept", "1", "-y")
        (item,) = self.lib.items()
        assert item.title == "Applied Track 1"
        assert not item.album_id
        assert self.entries() == []

    def test_file_settings_and_events_of_the_importer_apply(self):
        album = self.make("a")
        self.skip_all(album)
        self.config["import"]["move"] = True
        self.config["import"]["copy"] = False
        with patch("beets.plugins.send", wraps=plugins.send) as send:
            self.run_command("skipped", "--accept", "1", "-y")
        sent = {call.args[0] for call in send.call_args_list}
        assert {"import_task_choice", "import_task_apply"} <= sent
        assert "album_imported" in sent
        assert not list(album.glob("*.mp3"))
        assert all(os.path.exists(i.path) for i in self.lib.items())

    def test_incremental_skip_later(self):
        album = self.make("a")
        self.config["import"]["incremental"] = True
        self.config["import"]["incremental_skip_later"] = True
        self.skip_all(album)
        self.run_command("skipped", "--accept", "1", "-y")
        assert len(self.lib.items()) == 2

    def test_grouped_albums(self):
        album = _make_album(self.root, "a")
        self.config["import"]["group_albums"] = True
        self.skip_all(album)
        (entry,) = self.entries()
        assert entry.grouped
        assert entry.paths != [os.fsencode(album)]
        self.run_command("skipped", "--accept", "1", "-y")
        assert len(self.lib.items()) == 2
        assert self.entries() == []


class ReviewTest(SkippedTestBase):
    def test_needs_a_terminal(self):
        self.quiet_import(_make_album(self.root, "a"))
        with pytest.raises(UserError, match="terminal"):
            self.run_command("skipped", "--review")

    def test_prompt_is_prefilled_with_saved_candidates(self):
        album = _make_album(self.root, "a")
        self.quiet_import(album)
        self.stub.matching = AutotagStub.NONE  # a lookup would find nothing
        self.io.addinput("1")
        self.io.addinput("a")
        with patch("beets.ui.commands.skipped._is_tty", return_value=True):
            out = self.run_with_output("skipped", "--review")
        assert "Applied Artist M - Applied Album M" in out
        assert "Skip" in out
        assert {i.album for i in self.lib.items()} == {"Applied Album M"}
        assert self.entries() == []

    def test_skipping_again_keeps_the_entry(self):
        self.quiet_import(_make_album(self.root, "a"))
        self.io.addinput("s")
        with patch("beets.ui.commands.skipped._is_tty", return_value=True):
            self.run_command("skipped", "--review")
        assert not len(self.lib.items())
        assert len(self.entries()) == 1

    def test_stale_entries_are_looked_up_again(self):
        album = _make_album(self.root, "a")
        self.quiet_import(album)
        mf = MediaFile(album / "track_1.mp3")
        mf.title = "Changed"
        mf.save()
        self.stub.matching = AutotagStub.IDENT
        self.io.addinput("1")
        self.io.addinput("a")
        with patch("beets.ui.commands.skipped._is_tty", return_value=True):
            self.run_command("skipped", "--review")
        assert {i.album for i in self.lib.items()} == {"Applied Album"}


class ForgetTest(SkippedTestBase):
    def test_forget_paths(self):
        a, b = _make_album(self.root, "a"), _make_album(self.root, "b")
        self.quiet_import(a, b)
        self.run_command("skipped", "--forget", str(a))
        assert [e.paths for e in self.entries()] == [[os.fsencode(b)]]

    def test_forget_all_asks_first(self):
        self.quiet_import(_make_album(self.root, "a"))
        out = self.run_with_output("skipped", "--forget")
        assert "--yes" in out
        assert len(self.entries()) == 1
        self.run_command("skipped", "--forget", "-y")
        assert self.entries() == []

    def test_one_mode_at_a_time(self):
        with pytest.raises(UserError):
            self.run_command("skipped", "--forget", "--scan")


class ScanTest(SkippedTestBase):
    def setUp(self):
        super().setUp()
        self.log = self.temp_path / "import.log"
        self.config["import"]["log"] = str(self.log)
        self.config["match"]["rec_gap_thresh"] = 0.0

    def write_log(self, *lines):
        self.log.write_text("".join(f"{line}\n" for line in lines))

    def test_scan_saves_unresolved_skips_without_importing(self):
        a, b = _make_album(self.root, "a"), _make_album(self.root, "b")
        self.write_log("import started now", f"skip {a}", f"duplicate-skip {b}")
        out = self.run_with_output("skipped", "--scan")
        assert "[1/2]" in out
        assert "[2/2]" in out
        assert not len(self.lib.items())
        entries = {e.paths[0]: e for e in self.entries()}
        assert entries[os.fsencode(a)].reason == "weak-match"
        assert entries[os.fsencode(a)].source == "log"
        assert entries[os.fsencode(b)].reason == "duplicate"
        # The albums were found in `music`, so that is where pruning stops.
        assert entries[os.fsencode(a)].toppath == os.fsencode(self.root)

    def test_scan_is_resumable_and_skips_known(self):
        a, b = _make_album(self.root, "a"), _make_album(self.root, "b")
        self.write_log(f"skip {a}", f"skip {b}")
        real = ImportTask.lookup_candidates
        calls = []

        def flaky(task, search_ids):
            calls.append(task.paths)
            if len(calls) == 2:
                raise KeyboardInterrupt
            return real(task, search_ids)

        with patch.object(ImportTask, "lookup_candidates", flaky):
            out = self.run_with_output("skipped", "--scan")
        assert "Interrupted after 1 of 2" in out
        assert len(self.entries()) == 1

        calls.clear()
        out = self.run_with_output("skipped", "--scan")
        assert len(self.entries()) == 2
        assert "[1/1]" in out
        assert "Nothing to scan" in self.run_with_output("skipped", "--scan")

    def test_scan_creates_no_files(self):
        # Reading an album for import adds missing extensions; a lookup must
        # not do that to the user's folders.
        a = _make_album(self.root, "a")
        os.rename(a / "track_1.mp3", a / "track_1")
        self.write_log(f"skip {a}")
        with patch(
            "beets.importer.tasks.extension.fix_extension",
            side_effect=AssertionError,
        ):
            self.run_command("skipped", "--scan")
        assert sorted(os.listdir(a)) == ["track_1", "track_2.mp3"]

    def test_scan_needs_a_log(self):
        self.config["import"]["log"] = None
        with pytest.raises(UserError):
            self.run_command("skipped", "--scan")

    def test_failed_lookup_does_not_stop_the_scan(self):
        a, b = _make_album(self.root, "a"), _make_album(self.root, "b")
        self.write_log(f"skip {a}", f"skip {b}")
        real = ImportTask.lookup_candidates
        seen = []

        def broken_once(task, search_ids):
            seen.append(1)
            if len(seen) == 1:
                raise RuntimeError("boom")
            return real(task, search_ids)

        with patch.object(ImportTask, "lookup_candidates", broken_once):
            out = self.run_with_output("skipped", "--scan")
        assert "failed: boom" in out
        assert len(self.entries()) == 1


class RefreshTest(SkippedTestBase):
    def test_refresh_looks_up_again_and_keeps_reason_of_user(self):
        album = _make_album(self.root, "a")
        self.quiet_import(album)
        (before,) = self.entries()
        assert before.candidates
        self.stub.matching = AutotagStub.NONE
        self.run_command("skipped", "--refresh")
        (after,) = self.entries()
        assert after.candidates == []
        assert after.reason == "no-match"
        assert after.created == before.created

    def test_refresh_makes_stale_entries_usable(self):
        album = _make_album(self.root, "a")
        self.quiet_import(album)
        mf = MediaFile(album / "track_1.mp3")
        mf.title = "Changed"
        mf.save()
        assert "stale" in self.run_with_output("skipped")
        self.run_command("skipped", "--refresh")
        assert "stale" not in self.run_with_output("skipped")

    def test_refresh_sets_lookup_cache_flag_when_configured(self):
        self.quiet_import(_make_album(self.root, "a"))
        self.run_command("skipped", "--refresh")

        self.config["lookup_cache"]["enabled"] = True
        self.run_command("skipped", "--refresh")
        assert self.config["lookup_cache"]["refresh"].get() is True
