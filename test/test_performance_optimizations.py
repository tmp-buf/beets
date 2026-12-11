"""Regression tests for performance optimizations and behavioral invariants."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest
import requests

from beets import config, metadata_plugins
from beets.autotag import AlbumInfo, Source, TrackInfo, assign_items, tag_album
from beets.autotag.distance import (
    prepare_string,
    prepared_string_dist,
    string_dist,
    track_distance,
)
from beets.dbcore.query import PathQuery
from beets.library import Item, Library
from beets.ui.commands import default_commands
from beets.ui.commands.stats import show_stats
from beetsplug._utils.musicbrainz import MusicBrainzAPI
from beetsplug._utils.requests import RateLimitAdapter
from beetsplug.musicbrainz import MusicBrainzPlugin

if TYPE_CHECKING:
    from pathlib import Path


class TestAutotagEquivalenceAndEarlyStop:
    @pytest.mark.parametrize(
        "s1,s2",
        [
            ("Track 1", "Track 1"),
            ("The Beatles", "Beatles, The"),
            ("Rock & Roll (Remastered 2020)", "Rock and Roll"),
            ("Song [Remix] (feat. Guest)", "Song"),
            ("Café Müller (Pt. 1)", "Cafe Muller"),
            ("A Day in the Life [Single]", "Day in the Life, A"),
            (None, "Something"),
            (None, None),
            ("", ""),
        ],
    )
    def test_prepared_string_dist_matches_string_dist(self, s1, s2):
        assert prepared_string_dist(
            prepare_string(s1), prepare_string(s2)
        ) == pytest.approx(string_dist(s1, s2))

    def test_assign_items_matches_track_distance(self):
        items = [
            Item(
                title="First Song (Remastered)",
                artist="Artist",
                track=1,
                disc=1,
                length=200.0,
            ),
            Item(
                title="Second & Third [Remix]",
                artist="Artist",
                track=2,
                disc=1,
                length=245.0,
            ),
            Item(
                title="Café Night",
                artist="Artist",
                track=3,
                disc=1,
                length=180.0,
            ),
        ]
        tracks = [
            TrackInfo(
                title="Cafe Night",
                index=3,
                medium_index=3,
                medium=1,
                length=181.0,
                track_id="t3",
            ),
            TrackInfo(
                title="First Song",
                index=1,
                medium_index=1,
                medium=1,
                length=200.0,
                track_id="t1",
            ),
            TrackInfo(
                title="Second and Third",
                index=2,
                medium_index=2,
                medium=1,
                length=244.0,
                track_id="t2",
            ),
        ]

        pairs, extra_i, extra_t = assign_items(items, tracks)
        assert not extra_i
        assert not extra_t
        mapped = {i.track: t.track_id for i, t in pairs}
        assert mapped == {1: "t1", 2: "t2", 3: "t3"}
        # Ensure track_distance still works identically
        for item, track in pairs:
            assert float(track_distance(item, track)) < 0.25

    def test_tag_album_early_stops_on_strong_match(self, monkeypatch):
        fetched_ids: list[str] = []

        class CountingPlugin(metadata_plugins.MetadataSourcePlugin):
            data_source = "Counting"

            def album_for_id(self, album_id: str) -> AlbumInfo | None:
                fetched_ids.append(album_id)
                return AlbumInfo(
                    album="Exact Album",
                    album_id=album_id,
                    artist="Exact Artist",
                    artist_id="art1",
                    data_source="Counting",
                    tracks=[
                        TrackInfo(
                            title="Track 1",
                            index=1,
                            medium_index=1,
                            medium=1,
                            length=200.0,
                            track_id=f"{album_id}-t1",
                        )
                    ],
                )

            def track_for_id(self, track_id: str) -> TrackInfo | None:
                return None

            def candidates(self, items, artist, album, va_likely):
                for cid in ("c1", "c2", "c3", "c4", "c5"):
                    yield self.album_for_id(cid)

            def item_candidates(self, item, artist, title):
                return ()

        plugin = CountingPlugin()
        monkeypatch.setattr(
            metadata_plugins, "find_metadata_source_plugins", lambda: [plugin]
        )

        source = Source.from_items(
            [
                Item(
                    title="Track 1",
                    artist="Exact Artist",
                    albumartist="Exact Artist",
                    album="Exact Album",
                    track=1,
                    disc=1,
                    length=200.0,
                )
            ]
        )

        config["import"]["timid"] = False
        proposal = tag_album(source)
        assert len(proposal.candidates) == 1
        assert fetched_ids == ["c1"]

        # Timid mode must still fetch all candidates
        fetched_ids.clear()
        config["import"]["timid"] = True
        proposal_timid = tag_album(source)
        assert len(proposal_timid.candidates) == 5
        assert fetched_ids == ["c1", "c2", "c3", "c4", "c5"]


class TestMusicBrainzOptimizations:
    def test_rank_release_search_results_prefers_track_count_and_barcode(self):
        mb = MusicBrainzPlugin()
        items = [Item(barcode="999999") for _ in range(12)]
        raw_hits = [
            {"id": "wrong-tracks", "score": 100, "track_count": 8},
            {"id": "right-tracks", "score": 95, "track_count": 12},
            {
                "id": "exact-barcode",
                "score": 90,
                "track_count": 12,
                "barcode": "999999",
            },
        ]
        ranked = mb._rank_release_search_results(items, raw_hits)  # type: ignore[arg-type]
        assert [r["id"] for r in ranked] == [
            "exact-barcode",
            "right-tracks",
            "wrong-tracks",
        ]

    def test_dynamic_release_includes_omits_unused_by_default(self):
        config["musicbrainz"]["genres"] = False
        config["musicbrainz"]["external_ids"] = {"discogs": False}
        config["import"]["languages"] = []

        includes = MusicBrainzAPI._default_release_includes()
        assert "genres" not in includes
        assert "tags" not in includes
        assert "url-rels" not in includes
        assert "aliases" not in includes

        config["musicbrainz"]["genres"] = True
        config["import"]["languages"] = ["en"]
        includes_enabled = MusicBrainzAPI._default_release_includes()
        assert "genres" in includes_enabled
        assert "tags" in includes_enabled
        assert "aliases" in includes_enabled

    def test_lookup_response_cache_deduplicates_http_calls(self, requests_mock):
        mb_api = MusicBrainzAPI()
        mb_api.clear_cache()
        rid = "12345678-1234-4123-8123-123456789012"
        mock = requests_mock.get(
            f"/ws/2/release/{rid}",
            json={"id": rid, "title": "Cached Album", "media": []},
        )

        r1 = mb_api.get_release(rid)
        r1["title"] = "Mutated By Caller"
        r2 = mb_api.get_release(rid)

        assert mock.call_count == 1
        assert r2["title"] == "Cached Album"


class TestRateLimitPerHost:
    def test_different_hosts_do_not_block_each_other(self, monkeypatch):
        adapter = RateLimitAdapter(rate_limit=0.5)
        monkeypatch.setattr(
            "beetsplug._utils.requests.HTTPAdapter.send",
            MagicMock(return_value="ok"),
        )
        sleep_mock = MagicMock()
        monkeypatch.setattr("beetsplug._utils.requests.time.sleep", sleep_mock)
        now = 100.0
        monkeypatch.setattr(
            "beetsplug._utils.requests.time.monotonic", lambda: now
        )

        req_a = requests.Request("GET", "https://host-a.example/x").prepare()
        req_b = requests.Request("GET", "https://host-b.example/y").prepare()

        adapter.send(req_a)
        adapter.send(req_b)
        assert sleep_mock.call_count == 0

        # Second request to same host must sleep
        adapter.send(req_a)
        assert sleep_mock.call_count == 1


class TestDatabaseAndStatsOptimizations:
    def test_path_query_exact_and_prefix_with_index(self, tmp_path: Path):
        lib = Library(tmp_path / "lib.db", tmp_path / "music")
        try:
            it1 = Item(path=str(tmp_path / "music" / "a" / "1.mp3").encode())
            it2 = Item(path=str(tmp_path / "music" / "a" / "2.mp3").encode())
            it3 = Item(path=str(tmp_path / "music" / "ab" / "1.mp3").encode())
            lib.add(it1)
            lib.add(it2)
            lib.add(it3)

            assert len(list(lib.items(PathQuery("path", it1.path)))) == 1
            dir_a = str(tmp_path / "music" / "a").encode()
            matched = list(lib.items(PathQuery("path", dir_a)))
            assert {i.id for i in matched} == {it1.id, it2.id}
        finally:
            lib._close()

    def test_sql_stats_matches_python_stats(self, tmp_path: Path, capsys):
        lib = Library(tmp_path / "lib.db", tmp_path / "music")
        try:
            items = [
                Item(
                    artist="A1",
                    albumartist="AA1",
                    album="Alb1",
                    title="T1",
                    length=120.5,
                    bitrate=320000,
                    path=b"/m/1.mp3",
                ),
                Item(
                    artist="A2",
                    albumartist="AA1",
                    album="Alb1",
                    title="T2",
                    length=240.0,
                    bitrate=192000,
                    path=b"/m/2.mp3",
                ),
            ]
            lib.add_album(items)
            lib.add(
                Item(
                    artist="A3",
                    albumartist="",
                    title="Singleton",
                    length=60.0,
                    bitrate=128000,
                    path=b"/m/3.mp3",
                )
            )

            show_stats(lib, [], exact=False, limit=None)
            fast_out = capsys.readouterr().out

            # Force fallback path using a high limit
            show_stats(lib, [], exact=False, limit=100)
            slow_out = capsys.readouterr().out

            assert fast_out == slow_out
        finally:
            lib._close()

    def test_lazy_subcommands_expose_metadata(self):
        names = {cmd.name for cmd in default_commands}
        assert {"import", "list", "stats", "version", "help"} <= names
        # Accessing parser resolves the backing command cleanly
        ls_cmd = next(c for c in default_commands if c.name == "list")
        assert ls_cmd.parser is not None
        assert callable(ls_cmd.func)
