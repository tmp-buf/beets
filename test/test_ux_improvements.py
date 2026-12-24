"""Tests for import UX, `ls --table`, `beet doctor`, and multi-disc merging."""

import os
import shutil
from types import SimpleNamespace
from unittest.mock import patch

from mediafile import MediaFile

from beets.importer import Action, DuplicateAction, ImportTask
from beets.importer.tasks import albums_in_dir
from beets.test import _common
from beets.test.helper import BeetsTestCase, IOMixin
from beets.ui.commands.import_ import unresolved_skips
from beets.ui.commands.import_.session import (
    TerminalImportSession,
    source_badge,
    track_count,
)
from beets.ui.commands.list import print_table
from beetsplug.doctor import incomplete_albums, scan_directory


def _track(dirpath, album):
    os.makedirs(dirpath, exist_ok=True)
    path = os.path.join(dirpath, "01.mp3")
    shutil.copy(_common.RSRC / "full.mp3", path)
    mf = MediaFile(path)
    mf.album = album
    mf.save()


class UXTest(IOMixin, BeetsTestCase):
    def test_unresolved_skips_keeps_latest_skip_that_exists(self):
        a, b, gone = (os.path.join(str(self.temp_path), n) for n in "abc")
        os.makedirs(a)
        os.makedirs(b)
        log = os.path.join(str(self.temp_path), "import.log")
        with open(log, "w") as f:
            f.write(
                f"import started now\nskip {a}\nskip {b}\nskip {gone}\n"
                f"asis {b}\nduplicate-skip {a}\n"
            )
        assert unresolved_skips(log) == [a]

    def test_retry_skipped_ignores_incremental_history(self):
        album, other = (self.temp_path / name for name in ("a", "b"))
        for path in (album, other):
            _track(str(path), path.name)
        self.config["import"]["log"] = str(self.temp_path / "import.log")
        args = ("import", "-qi", "--quiet-fallback")
        self.run_command(*args, "skip", str(album))
        self.run_command(*args, "asis", str(other))
        assert [i.album for i in self.lib.items()] == ["b"]

        self.run_command(*args, "asis", str(album))
        assert [i.album for i in self.lib.items()] == ["b"]

        self.run_command(*args, "asis", "--retry-skipped", str(other))
        assert {i.album for i in self.lib.items()} == {"a", "b"}
        assert len(self.lib.items()) == 2

    def test_summary_counts_skipped_duplicate_once(self):
        session = TerminalImportSession(self.lib, None, [b"/x"], None)
        for logged_first in (True, False):  # False: `import -A`
            session.tally.clear()
            task = ImportTask(None, [b"/x"], [])
            task.choice_flag = Action.ASIS
            if logged_first:
                session.log_choice(task)
            task.duplicate_action = DuplicateAction.SKIP
            session.log_choice(task, duplicate=True)
            assert +session.tally == {"duplicates": 1, "skipped": 1}
            assert session.tally["as-is"] == 0

    def test_numbered_disc_folders_with_shared_album_merge(self):
        root = os.path.join(str(self.temp_path), "Album")
        _track(os.path.join(root, "01. Moon"), "Powers")
        _track(os.path.join(root, "02. Jenny"), "Powers")
        assert len(list(albums_in_dir(root))) == 1

        other = os.path.join(str(self.temp_path), "Artist")
        _track(os.path.join(other, "01. First"), "First")
        _track(os.path.join(other, "02. Second"), "Second")
        assert len(list(albums_in_dir(other))) == 2

    def test_candidate_line_helpers(self):
        self.config["ui"]["color"] = False
        match = SimpleNamespace(
            info=SimpleNamespace(tracks=[1, 2, 3]),
            extra_tracks=[3],
            extra_items=[],
        )
        assert track_count(match) == "2/3 tracks · 1 missing"
        assert source_badge("MusicBrainz") == "[MB]"
        assert source_badge("Discogs") == "[Discogs]"

    def test_print_table_fits_terminal(self):
        self.config["ui"]["color"] = False
        rows = [{"$a": "x" * 50, "$b": "short"}]
        objs = [SimpleNamespace(evaluate_template=r.get) for r in rows]
        with patch("beets.ui.term_width", return_value=30):
            print_table(objs, [("A", "$a"), ("B", "$b")])
        lines = self.io.getoutput().splitlines()
        assert all(len(line) <= 30 for line in lines)
        assert lines[1].endswith("short")

    def test_doctor_checks(self):
        album = self.add_album(tracktotal=3, disc=1)
        assert incomplete_albums(self.lib) == [f"{album} (1/3 tracks)"]

        libdir = os.fsdecode(self.lib.directory)
        os.makedirs(os.path.join(libdir, "GERM"))
        os.makedirs(os.path.join(libdir, "Germ"))
        open(os.path.join(libdir, "Germ", "stray.opus"), "wb").close()
        untracked, case_dupes = scan_directory(self.lib)
        assert len(untracked) == 1
        assert untracked[0].endswith("Germ (1 files)")
        assert len(case_dupes) == 1
