"""Tests for the ``beet mbgenres`` command of the musicbrainz plugin."""

from __future__ import annotations

import pytest
import requests

from beets import plugins
from beets.test.helper import IOMixin, PluginMixin, TestHelper
from beetsplug._utils.mbgenres import ranked_genres
from beetsplug._utils.requests import HTTPNotFoundError

RELEASE = "11111111-1111-1111-1111-111111111111"
RELEASE2 = "22222222-2222-2222-2222-222222222222"
ARTIST = "33333333-3333-3333-3333-333333333333"
RECORDING = "44444444-4444-4444-4444-444444444444"
VA = "89ad4ac3-39f7-470e-963a-56509c546377"


def g(name: str, count: int = 1) -> dict:
    return {"name": name, "count": count}


class FakeAPI:
    """Stands in for MusicBrainzAPI and records the lookups."""

    def __init__(self) -> None:
        self.releases: dict = {}
        self.recordings: dict = {}
        self.artists: dict = {}
        self.calls: list = []
        self.error: Exception | None = None

    def _get(self, kind, table, id_, includes):
        self.calls.append((kind, id_, includes))
        if self.error:
            raise self.error
        try:
            return table[id_]
        except KeyError:
            raise HTTPNotFoundError(response=requests.Response()) from None

    def get_release(self, id_, includes):
        return self._get("release", self.releases, id_, includes)

    def get_recording(self, id_, includes):
        return self._get("recording", self.recordings, id_, includes)

    def get_artist(self, id_, includes):
        return self._get("artist", self.artists, id_, includes)


def test_ranked_genres_orders_by_votes_and_limits():
    entries = [g("rock", 2), g("pop", 5), g("rock", 4), g("jazz", 1)]
    assert ranked_genres(entries, 1, 0) == ["rock", "pop", "jazz"]
    assert ranked_genres(entries, 1, 2) == ["rock", "pop"]
    assert ranked_genres(entries, 2, 0) == ["rock", "pop"]
    assert ranked_genres([], 1, 3) == []


class TestMbGenres(PluginMixin, TestHelper, IOMixin):
    plugin = "musicbrainz"

    @pytest.fixture(autouse=True)
    def setup(self):
        self.setup_beets()
        self.api = FakeAPI()
        (plugin,) = [
            p for p in plugins.find_plugins() if p.name == "musicbrainz"
        ]
        plugin.__dict__["mb_api"] = self.api
        yield
        self.teardown_beets()

    def album(self, n=2, mb_albumid=RELEASE, **values):
        items = [
            self.add_item(
                title=f"t{i}",
                album="Alb",
                albumartist="Art",
                mb_albumid=mb_albumid,
                mb_albumartistid=ARTIST,
                genres=[],
                **values,
            )
            for i in range(n)
        ]
        return self.lib.add_album(items)

    def run(self, *args):
        return self.run_with_output("mbgenres", "-W", *args)

    def test_release_and_group_genres_are_merged_by_votes(self):
        album = self.album()
        self.api.releases[RELEASE] = {
            "genres": [g("rock", 2), g("pop", 1)],
            "release_group": {"genres": [g("pop", 4), g("jazz", 1)]},
        }
        out = self.run()
        album.load()
        assert album.genres == ["pop", "rock", "jazz"]
        assert all(i.genres == ["pop", "rock", "jazz"] for i in album.items())
        assert self.api.calls == [
            ("release", RELEASE, ["release-groups", "genres"])
        ]
        assert "from release" in out
        assert "2 tracks updated" in out

    def test_max_option_and_config(self):
        album = self.album()
        self.api.releases[RELEASE] = {
            "genres": [g("a", 5), g("b", 4), g("c", 3), g("d", 2)],
            "release_group": {"genres": []},
        }
        self.run()
        album.load()
        assert album.genres == ["a", "b", "c"]
        self.run("-f", "--max", "1")
        album.load()
        assert album.genres == ["a"]

    def test_min_votes(self):
        album = self.album()
        self.api.releases[RELEASE] = {
            "genres": [g("a", 5), g("b", 1)],
            "release_group": {"genres": []},
        }
        self.run("--min-votes", "2")
        album.load()
        assert album.genres == ["a"]

    def test_tags_when_genres_tag_is_tag(self):
        self.config["musicbrainz"]["genres_tag"] = "tag"
        album = self.album()
        self.api.releases[RELEASE] = {
            "tags": [g("tagged", 3)],
            "release_group": {"tags": []},
        }
        self.run()
        album.load()
        assert album.genres == ["tagged"]
        assert self.api.calls[0][2] == ["release-groups", "tags"]

    def test_artist_fallback_is_cached_per_run(self):
        a1 = self.album(1, mb_albumid=RELEASE)
        a2 = self.album(1, mb_albumid=RELEASE2)
        for rel in (RELEASE, RELEASE2):
            self.api.releases[rel] = {
                "genres": [],
                "release_group": {"genres": []},
            }
        self.api.artists[ARTIST] = {"genres": [g("doom", 3)]}
        out = self.run()
        a1.load()
        a2.load()
        assert a1.genres == a2.genres == ["doom"]
        assert [c[0] for c in self.api.calls].count("artist") == 1
        assert "2 from artist" in out

    def test_existing_genres_kept_unless_force(self):
        item = self.add_item(
            album="Alb", albumartist="Art", mb_albumid=RELEASE, genres=["mine"]
        )
        album = self.lib.add_album([item])
        self.api.releases[RELEASE] = {
            "genres": [g("new")],
            "release_group": {"genres": []},
        }
        out = self.run()
        album.load()
        assert album.genres == ["mine"]
        assert self.api.calls == []
        assert "Nothing to do" in out
        self.run("-f")
        album.load()
        assert album.genres == ["new"]
        assert album.items()[0].genres == ["new"]

    def test_tracks_with_own_genres_are_kept(self):
        album = self.album(2)
        album.genres = ["old"]
        album.store(inherit=False)
        first, second = album.items()
        first.genres = ["old"]
        second.genres = ["special"]
        first.store()
        second.store()
        self.api.releases[RELEASE] = {
            "genres": [g("new")],
            "release_group": {"genres": []},
        }
        self.run("-f")
        assert album.items()[0].genres == ["new"]
        assert album.items()[1].genres == ["special"]

    def test_fills_only_tracks_without_genres_of_album_with_genres(self):
        album = self.album(2)
        album.genres = ["albumg"]
        album.store(inherit=False)
        first = album.items()[0]
        first.genres = ["own"]
        first.store()
        out = self.run()
        assert self.api.calls == []
        assert album.items()[0].genres == ["own"]
        assert album.items()[1].genres == ["albumg"]
        assert "1 from album" in out

    def test_lookup_failure_never_erases(self):
        album = self.album(1)
        album.genres = ["keep"]
        album.store(inherit=False)
        self.api.error = requests.ConnectionError("down")
        out = self.run("-f")
        album.load()
        assert album.genres == ["keep"]
        assert "failed lookups" in out

    def test_nothing_found_never_erases(self):
        album = self.album(1)
        album.genres = ["keep"]
        album.store(inherit=False)
        self.api.releases[RELEASE] = {
            "genres": [],
            "release_group": {"genres": []},
        }
        self.api.artists[ARTIST] = {"genres": []}
        out = self.run("-f")
        album.load()
        assert album.genres == ["keep"]
        assert album.items()[0].genres == []
        assert "1 found nothing" in out

    def test_gives_up_after_repeated_failures(self):
        for i in range(8):
            self.album(1, mb_albumid=f"{i:08d}-1111-1111-1111-111111111111")
        self.api.error = requests.ConnectionError("down")
        out = self.run()
        assert "Stopped" in out
        assert len(self.api.calls) < 16

    def test_foreign_ids_are_skipped(self):
        album = self.album(1, mb_albumid="12345678")
        album.mb_albumartistid = ""
        album.store(inherit=False)
        out = self.run()
        assert self.api.calls == []
        assert "without usable MBID" in out
        album.load()
        assert not album.genres

    def test_various_artists_is_no_fallback(self):
        album = self.album(1)
        album.mb_albumartistid = VA
        album.store(inherit=False)
        self.api.releases[RELEASE] = {
            "genres": [],
            "release_group": {"genres": []},
        }
        self.run()
        assert [c[0] for c in self.api.calls] == ["release"]

    def test_pretend_changes_nothing(self):
        album = self.album(1)
        self.api.releases[RELEASE] = {
            "genres": [g("rock")],
            "release_group": {"genres": []},
        }
        out = self.run("-p")
        assert "would set rock" in out
        album.load()
        assert not album.genres
        assert not album.items()[0].genres

    def test_singleton_recording_then_artist(self):
        s1 = self.add_item(
            title="a", mb_trackid=RECORDING, mb_artistid=ARTIST, genres=[]
        )
        s2 = self.add_item(
            title="b",
            mb_trackid="55555555-5555-5555-5555-555555555555",
            mb_artistid=ARTIST,
            genres=[],
        )
        self.api.recordings[RECORDING] = {"genres": [g("synth", 2)]}
        self.api.artists[ARTIST] = {"genres": [g("wave", 2)]}
        out = self.run()
        s1.load()
        s2.load()
        assert s1.genres == ["synth"]
        assert s2.genres == ["wave"]
        assert "1 from recording" in out
        assert "1 from artist" in out

    def test_query_limits_scope(self):
        a1 = self.album(1)
        self.api.releases[RELEASE] = {
            "genres": [g("rock")],
            "release_group": {"genres": []},
        }
        self.run("album:nothing")
        a1.load()
        assert not a1.genres
        assert self.api.calls == []

    def test_write_option_writes_files(self, monkeypatch):
        album = self.album(1)
        self.api.releases[RELEASE] = {
            "genres": [g("rock")],
            "release_group": {"genres": []},
        }
        written = []
        monkeypatch.setattr(
            "beets.library.Item.try_write",
            lambda self, *a, **k: written.append(self.title),
        )
        self.run_with_output("mbgenres", "-w")
        assert written == ["t0"]
        written.clear()
        self.lib.albums()[0].genres = []
        for i in self.lib.items():
            i.genres = []
            i.store()
        a = self.lib.albums()[0]
        a.genres = []
        a.store(inherit=False)
        self.run_with_output("mbgenres", "-W")
        assert written == []
        del album

    def test_cached_responses_are_ignored(self):
        from beets import config

        config["lookup_cache"]["refresh"] = False
        self.run()
        assert config["lookup_cache"]["refresh"].get(bool)
