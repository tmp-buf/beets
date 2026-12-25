"""Tests for ``beet duplicates --review``."""

from __future__ import annotations

import os

import pytest

from beets.test.helper import IOMixin, PluginMixin, TestHelper
from beetsplug._utils import dupreview

TRACK = "11111111-1111-1111-1111-111111111111"
TRACK2 = "22222222-2222-2222-2222-222222222222"


class TestReview(PluginMixin, TestHelper, IOMixin):
    plugin = "duplicates"

    @pytest.fixture(autouse=True)
    def setup(self, monkeypatch):
        self.setup_beets()
        self.tty = False
        monkeypatch.setattr(dupreview, "_is_tty", lambda: self.tty)
        yield
        self.teardown_beets()

    def track(
        self,
        album="Alb",
        bitrate=128000,
        trackid=TRACK,
        own_album=True,
        **values,
    ):
        values.setdefault("albumartist", "Art")
        values.setdefault("artist", "Art")
        item = self.add_item_fixture(
            title="Song",
            album=album,
            mb_trackid=trackid,
            mb_albumid=values.pop("mb_albumid", f"alb-{album}"),
            **values,
        )
        item.bitrate = bitrate
        item.store()
        if own_album:
            # Distinct albums mean distinct folders.
            self.lib.add_album([item])
            item.move()
        return item

    def pair(self, **kw):
        low = self.track("Single", 128000, albumtype="single", **kw)
        high = self.track("Album", 320000, albumtype="album", **kw)
        return low, high

    def interact(self, *answers):
        self.tty = True
        for a in answers:
            self.io.addinput(a)
        return self.run_with_output("duplicates", "--review")

    # Listing.

    def test_non_tty_lists_only(self):
        low, high = self.pair()
        out = self.run_with_output("duplicates", "--review")
        assert "Song" in out
        assert (
            "Looks legitimate: same recording on an album and a single" in out
        )
        assert "Not a terminal: nothing was changed" in out
        assert len(self.lib.items()) == 2
        assert os.path.exists(low.path)
        assert out.index("*") < out.index(os.fsdecode(high.path))

    def test_best_quality_marked_and_missing_never_best(self):
        low, high = self.pair()
        assert dupreview.best_item([low, high]) is high
        os.remove(high.path)
        assert dupreview.best_item([low, high]) is low
        assert dupreview.sort_group([high, low]) == [low, high]
        out = self.run_with_output("duplicates", "--review")
        assert "MISSING FILE" in out
        os.remove(low.path)
        assert dupreview.best_item([low, high]) is None

    def test_lossless_beats_lossy(self):
        lossy = self.track("A", 320000)
        lossless = self.track("B", 100000)
        lossless.format = "FLAC"
        assert dupreview.quality_key(lossless) > dupreview.quality_key(lossy)

    def test_no_review_means_old_behaviour(self):
        self.pair()
        out = self.run_with_output(
            "duplicates", "-k", "mb_trackid", "-f", "$title"
        )
        assert out.strip() == "Song"
        assert "Looks" not in out

    def test_review_rejects_action_flags(self):
        self.pair()
        with pytest.raises(Exception, match="cannot be combined"):
            self.run_command("duplicates", "--review", "--delete")
        assert len(self.lib.items()) == 2

    def test_custom_key(self):
        self.track("A", trackid="")
        self.track("B", trackid="")
        out = self.run_with_output("duplicates", "-R", "-k", "title")
        assert "[1/1]" in out

    # Verdicts.

    def test_verdict_same_folder_and_release(self):
        a = self.track("Alb", own_album=False)
        b = self.track("Alb", own_album=False)
        kind, reason = dupreview.verdict([a, b])
        assert kind == dupreview.REDUNDANT
        assert reason == "same folder"
        b.path = os.path.join(os.fsencode(self.temp_path), b"other", b"x.mp3")
        assert dupreview.verdict([a, b]) == (
            dupreview.REDUNDANT,
            "same release twice",
        )

    def test_verdict_compilation_and_release_groups(self):
        a = self.track("A", albumtype="album", mb_releasegroupid="g1")
        b = self.track("B", albumtype="album", mb_releasegroupid="g1")
        assert dupreview.verdict([a, b]) == (
            dupreview.EDITIONS,
            "different releases of the same release group",
        )
        b.mb_releasegroupid = "g2"
        assert dupreview.verdict([a, b])[0] == dupreview.LEGITIMATE
        b.comp = True
        assert dupreview.verdict([a, b]) == (
            dupreview.LEGITIMATE,
            "same recording on a compilation",
        )

    def test_editions_are_their_own_verdict(self):
        self.track("X", trackid=TRACK2, mb_releasegroupid="g")
        self.track("Y", trackid=TRACK2, mb_releasegroupid="g")
        out = self.run_with_output("duplicates", "-R")
        assert "Different editions: " in out
        assert "Looks redundant" not in out

    def test_only_redundant_hides_legitimate_and_editions(self):
        self.pair()
        self.track("X", trackid=TRACK2, mb_releasegroupid="g")
        self.track("Y", trackid=TRACK2, mb_releasegroupid="g")
        self.track("Same", trackid="3", own_album=False)
        self.track("Same", trackid="3", own_album=False)
        out = self.run_with_output("duplicates", "-R", "--only-redundant")
        assert "[1/1]" in out
        assert "Looks redundant: same folder" in out
        assert "Different editions" not in out
        assert "1 hidden (legitimate)" in out
        assert "1 hidden (editions)" in out

    def test_delete_keeps_a_file_that_a_kept_track_uses(self):
        high = self.track("A", 320000)
        low = self.track("B", 128000)
        low.path = high.path
        low.store()
        out = self.interact("d", "1", "y")
        assert "Keeping the file" in out
        assert os.path.exists(high.path)
        assert [i.id for i in self.lib.items()] == [high.id]

    def test_delete_keeps_a_cover_that_another_album_uses(self):
        high = self.track("A", 320000)
        low = self.track("B", 128000)
        art = os.path.join(os.path.dirname(high.path), b"cover.jpg")
        with open(art, "wb") as fh:
            fh.write(b"jpg")
        for item in (high, low):
            album = item.get_album()
            album.artpath = art
            album.store()
        self.interact("d", "1", "y")
        assert os.path.exists(art)
        assert [a.artpath for a in self.lib.albums()] == [art]

    # Actions.

    def test_default_action_is_keep_all_and_remembered(self):
        self.pair()
        out = self.interact("")
        assert "1 kept" in out
        assert len(self.lib.items()) == 2
        out = self.run_with_output("duplicates", "-R")
        assert "No duplicate groups to review" in out
        assert "1 hidden (kept earlier)" in out

    def test_kept_group_returns_when_it_changes(self):
        self.pair()
        self.interact("k")
        self.tty = False
        self.track("Third", 64000)
        out = self.run_with_output("duplicates", "-R")
        assert "[1/1]" in out
        assert "3 copies" in out

    def test_skip_and_quit_change_nothing(self):
        self.pair()
        out = self.interact("s")
        assert "1 skipped" in out
        self.track("Other", trackid=TRACK2)
        self.track("Other2", trackid=TRACK2)
        out = self.interact("q")
        assert "[2/2]" not in out
        assert "kept" not in out
        assert len(self.lib.items()) == 4

    def test_remove_keeps_files_on_disk(self):
        low, high = self.pair()
        self.interact("r", "", "y")
        assert [i.id for i in self.lib.items()] == [high.id]
        assert os.path.exists(low.path)

    def test_remove_cancelled_by_default(self):
        self.pair()
        out = self.interact("r", "", "", "s")
        assert "Cancelled" in out
        assert len(self.lib.items()) == 2

    def test_delete_names_files_and_deletes(self):
        low, high = self.pair()
        out = self.interact("d", "", "y")
        assert os.fsdecode(low.path) in out
        assert "DELETE from library and disk" in out
        assert not os.path.exists(low.path)
        assert os.path.exists(high.path)
        assert [i.id for i in self.lib.items()] == [high.id]

    def test_delete_declined_keeps_everything(self):
        low, _ = self.pair()
        self.interact("d", "", "n", "s")
        assert os.path.exists(low.path)
        assert len(self.lib.items()) == 2

    def test_choose_other_keeper(self):
        low, high = self.pair()
        self.interact("d", "2", "y")
        assert not os.path.exists(high.path)
        assert os.path.exists(low.path)

    def test_never_deletes_last_copy(self):
        low, high = self.pair()
        os.remove(low.path)
        # The existing file is listed first: keeping only the missing second
        # one would delete the only copy.
        out = self.interact("d", "2", "s")
        assert "Refused" in out
        assert os.path.exists(high.path)
        assert len(self.lib.items()) == 2

    def test_missing_copy_can_be_removed(self):
        low, high = self.pair()
        os.remove(low.path)
        self.interact("d", "", "y")
        assert [i.id for i in self.lib.items()] == [high.id]

    def test_invalid_selection_is_refused(self):
        self.pair()
        out = self.interact("d", "7", "s")
        assert "Not a valid selection" in out
        assert len(self.lib.items()) == 2

    def test_all_selected_removes_nothing(self):
        self.pair()
        out = self.interact("d", "1,2", "s")
        assert "Nothing to remove" in out
        assert len(self.lib.items()) == 2

    def test_incomplete_album_warning(self):
        low = self.track(
            "Alb", 128000, own_album=False, tracktotal=2, mb_albumid="a1"
        )
        other = self.track(
            "Alb",
            128000,
            trackid=TRACK2,
            own_album=False,
            tracktotal=2,
            mb_albumid="a1",
        )
        self.lib.add_album([low, other])
        self.track("Else", 320000, mb_albumid="a2")
        out = self.interact("d", "", "n", "s")
        assert "would be incomplete: 1 of 2 tracks" in out
        assert os.path.exists(low.path)

    def test_empty_album_is_reported_and_removed(self):
        low = self.track("Alb", 128000, mb_albumid="a1")
        album = self.lib.add_album([low])
        self.track("Else", 320000, mb_albumid="a2")
        out = self.interact("d", "", "y")
        assert "would be left without tracks" in out
        assert self.lib.get_album(album.id) is None

    def test_prunes_empty_directory_of_deleted_file(self):
        low, high = self.pair()
        folder = os.path.dirname(low.path)
        self.interact("d", "", "y")
        assert not os.path.exists(folder) or os.path.exists(high.path)
