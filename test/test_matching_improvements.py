"""Tests for bulk-import matching quality improvements."""

from __future__ import annotations

import pytest

from beets import metadata_plugins
from beets.autotag import (
    AlbumInfo,
    Recommendation,
    Source,
    TrackInfo,
    assign_items,
    distance,
    string_dist,
    tag_album,
    track_distance,
)
from beets.autotag.source import infer_album_from_paths
from beets.library import Item
from beets.test.helper import PluginMixin
from beetsplug import fromfilename
from beetsplug.musicbrainz import MusicBrainzPlugin, _clean_search_album


class TestVADetection:
    def test_single_albumartist_with_feat_tracks_is_not_va(self):
        items = [
            Item(
                albumartist="Kendrick Lamar",
                artist="Kendrick Lamar",
                album="DAMN.",
                title="BLOOD.",
            ),
            Item(
                albumartist="Kendrick Lamar",
                artist="Kendrick Lamar feat. Rihanna",
                album="DAMN.",
                title="LOYALTY.",
            ),
            Item(
                albumartist="Kendrick Lamar",
                artist="Kendrick Lamar feat. U2",
                album="DAMN.",
                title="XXX.",
            ),
        ]
        assert Source.from_items(items).va_likely is False

    def test_no_albumartist_with_feat_tracks_is_not_va(self):
        items = [
            Item(artist="Daft Punk", album="RAM", title="Give Life Back"),
            Item(
                artist="Daft Punk feat. Pharrell Williams",
                album="RAM",
                title="Get Lucky",
            ),
            Item(
                artist="Daft Punk ft. Julian Casablancas",
                album="RAM",
                title="Instant Crush",
            ),
        ]
        assert Source.from_items(items).va_likely is False

    def test_dominant_artist_with_guest_skit_is_not_va(self):
        items = [
            Item(artist="Artist A", album="Album", title=f"Track {i}")
            for i in range(4)
        ] + [Item(artist="Guest B", album="Album", title="Interlude")]
        assert Source.from_items(items).va_likely is False

    def test_true_compilation_is_va(self):
        items = [
            Item(artist=f"Artist {i}", album="Hits 2020", title=f"Song {i}")
            for i in range(5)
        ]
        assert Source.from_items(items).va_likely is True

    def test_comp_flag_and_va_albumartist_are_va(self):
        comp_items = [
            Item(artist="Artist A", album="Album", title="One", comp=True),
            Item(artist="Artist A", album="Album", title="Two", comp=True),
        ]
        assert Source.from_items(comp_items).va_likely is True

        va_aa_items = [
            Item(
                albumartist="Various Artists",
                artist="Artist A",
                album="Album",
                title="One",
            ),
            Item(
                albumartist="Various Artists",
                artist="Artist A",
                album="Album",
                title="Two",
            ),
        ]
        assert Source.from_items(va_aa_items).va_likely is True


class TestScoringAndAssignment:
    def test_hyphenated_edition_suffixes_have_low_distance(self):
        d_remaster = string_dist(
            "Bohemian Rhapsody - Remastered 2011", "Bohemian Rhapsody"
        )
        d_unrelated = string_dist(
            "Bohemian Rhapsody - Something Else", "Bohemian Rhapsody"
        )
        assert d_remaster < d_unrelated
        assert d_remaster < 0.2

    def test_feat_variants_normalize_identically(self):
        assert (
            string_dist("Song (feat. Jay-Z)", "Song (featuring Jay-Z)") == 0.0
        )
        assert string_dist("Song (ft. Jay-Z)", "Song (featuring Jay-Z)") == 0.0

    def test_cross_field_feat_in_title_vs_artist_has_zero_title_penalty(self):
        item = Item(
            artist="Kendrick Lamar",
            title="LOYALTY. (feat. Rihanna)",
            track=6,
            length=227.0,
        )
        track = TrackInfo(
            artist="Kendrick Lamar feat. Rihanna",
            title="LOYALTY.",
            index=6,
            length=227.0,
        )
        dist = track_distance(item, track, incl_artist=False)
        assert dist == 0.0

    def test_media_synonyms_match_without_penalty(self):
        items = [
            Item(
                artist="Artist",
                album="Album",
                title="One",
                track=1,
                length=180.0,
                media="WEB",
            )
        ]
        digital_info = AlbumInfo(
            artist="Artist",
            album="Album",
            media="Digital Media",
            tracks=[TrackInfo(title="One", index=1, length=180.0)],
            va=False,
        )
        vinyl_info = AlbumInfo(
            artist="Artist",
            album="Album",
            media='12" Vinyl',
            tracks=[TrackInfo(title="One", index=1, length=180.0)],
            va=False,
        )
        source = Source.from_items(items)
        d_dig = distance(
            source.data, digital_info, list(zip(items, digital_info.tracks)), 0
        )
        d_vin = distance(
            source.data, vinyl_info, list(zip(items, vinyl_info.tracks)), 0
        )
        assert d_dig == 0.0
        assert d_vin > 0.0

    def test_barcode_and_isrc_scoring(self):
        items = [
            Item(
                artist="Artist",
                album="Album",
                title="One",
                track=1,
                length=180.0,
                barcode="012345678905",
                isrc="US-S1Z-99-00001",
            )
        ]
        matching = AlbumInfo(
            artist="Artist",
            album="Album",
            barcode="0012345678905",
            tracks=[
                TrackInfo(
                    title="One",
                    index=1,
                    length=180.0,
                    isrc="USS1Z9900001;GBAYE9900001",
                )
            ],
            va=False,
        )
        mismatched = AlbumInfo(
            artist="Artist",
            album="Album",
            barcode="9999999999999",
            tracks=[
                TrackInfo(
                    title="One", index=1, length=180.0, isrc="ZZZZZ9999999"
                )
            ],
            va=False,
        )
        source = Source.from_items(items)
        d_match = distance(
            source.data, matching, list(zip(items, matching.tracks)), 0
        )
        d_mismatch = distance(
            source.data, mismatched, list(zip(items, mismatched.tracks)), 0
        )
        assert d_match == 0.0
        assert d_mismatch > 0.1

    def test_va_assign_items_uses_track_artist(self):
        items = [
            Item(artist="Artist Beta", title="Untitled", length=200.0),
            Item(artist="Artist Alpha", title="Untitled", length=200.0),
        ]
        tracks = [
            TrackInfo(
                artist="Artist Alpha", title="Untitled", index=1, length=200.0
            ),
            TrackInfo(
                artist="Artist Beta", title="Untitled", index=2, length=200.0
            ),
        ]
        pairs, extra_i, extra_t = assign_items(items, tracks, incl_artist=True)
        assert not extra_i
        assert not extra_t
        assert {i.artist: t.artist for i, t in pairs} == {
            "Artist Alpha": "Artist Alpha",
            "Artist Beta": "Artist Beta",
        }

    def test_assign_items_disambiguates_by_isrc(self):
        items = [
            Item(title="Track", length=200.0, isrc="US-AAA-00-00002"),
            Item(title="Track", length=200.0, isrc="US-AAA-00-00001"),
        ]
        tracks = [
            TrackInfo(
                title="Track", index=1, length=200.0, isrc="USAAA0000001"
            ),
            TrackInfo(
                title="Track", index=2, length=200.0, isrc="USAAA0000002"
            ),
        ]
        pairs, _, _ = assign_items(items, tracks)
        assert {i.isrc: t.isrc for i, t in pairs} == {
            "US-AAA-00-00001": "USAAA0000001",
            "US-AAA-00-00002": "USAAA0000002",
        }

    def test_year_without_original_year_is_graceful(self):
        items = [
            Item(
                artist="Artist",
                album="Album",
                title="One",
                track=1,
                length=180.0,
                year=2020,
            )
        ]
        info = AlbumInfo(
            artist="Artist",
            album="Album",
            year=2021,
            original_year=None,
            tracks=[TrackInfo(title="One", index=1, length=180.0)],
            va=False,
        )
        source = Source.from_items(items)
        dist = distance(source.data, info, list(zip(items, info.tracks)), 0)
        # 1-year difference should not trigger a full 1.0 year penalty.
        assert dist._penalties["year"][0] < 0.2


class TestMusicBrainzFallbackAndRanking(PluginMixin):
    plugin = "musicbrainz"

    def test_clean_search_album_strips_edition_and_format_noise(self):
        assert (
            _clean_search_album("OK Computer (2017 Remastered) [FLAC]")
            == "OK Computer"
        )
        assert (
            _clean_search_album("Abbey Road - Deluxe Edition") == "Abbey Road"
        )
        assert _clean_search_album("The Wall CD1") == "The Wall"

    def test_wider_pool_picks_exact_track_count_outside_top_5(
        self, monkeypatch
    ):
        mb = MusicBrainzPlugin()
        items = [
            Item(
                artist="Band",
                album="Classic",
                title=f"Track {i}",
                track=i,
                length=200.0,
                year=1997,
            )
            for i in range(1, 13)
        ]
        # Build 12 search hits where #12 (index 11) is the exact 12-track
        # Official 1997 release, while the first 11 are wrong track counts.
        hits = [
            {
                "id": f"rel-{i}",
                "score": 100 - i,
                "track_count": 20 + i,
                "status": "Official",
                "date": "2019",
                "media": [{"format": "CD", "track_count": 20 + i}],
            }
            for i in range(11)
        ]
        hits.append(
            {
                "id": "rel-exact",
                "score": 85,
                "track_count": 12,
                "status": "Official",
                "date": "1997-06-16",
                "media": [{"format": "CD", "track_count": 12}],
            }
        )

        seen_limits: list[int] = []
        fetched_ids: list[str] = []

        def fake_search(params):
            seen_limits.append(params.limit)
            return hits

        def fake_album_for_id(rid):
            fetched_ids.append(rid)
            return AlbumInfo(
                artist="Band",
                album="Classic",
                album_id=rid,
                tracks=[
                    TrackInfo(title=f"Track {i}", index=i) for i in range(1, 13)
                ],
                data_source="MusicBrainz",
            )

        monkeypatch.setattr(mb, "get_search_response", fake_search)
        monkeypatch.setattr(mb, "album_for_id", fake_album_for_id)

        first = next(iter(mb.candidates(items, "Band", "Classic", False)))
        assert seen_limits[0] >= 25
        assert first.album_id == "rel-exact"
        assert fetched_ids == ["rel-exact"]

    def test_barcode_shortcut_and_cleaned_title_fallback(self, monkeypatch):
        mb = MusicBrainzPlugin()
        queries: list[dict[str, str]] = []

        def fake_search(params):
            queries.append(dict(params.filters))
            if params.filters.get("release") == "ok computer":
                return [{"id": "rel-okc", "score": 100, "track_count": 2}]
            return []

        def fake_album_for_id(rid):
            return AlbumInfo(
                artist="Radiohead",
                album="OK Computer",
                album_id=rid,
                tracks=[
                    TrackInfo(title="Airbag", index=1, length=284.0),
                    TrackInfo(title="Paranoid Android", index=2, length=383.0),
                ],
                data_source="MusicBrainz",
            )

        monkeypatch.setattr(mb, "get_search_response", fake_search)
        monkeypatch.setattr(mb, "album_for_id", fake_album_for_id)

        items = [
            Item(
                artist="Radiohead",
                album="OK Computer (2017 Remastered) [FLAC]",
                title="Airbag",
                track=1,
                length=284.0,
            ),
            Item(
                artist="Radiohead",
                album="OK Computer (2017 Remastered) [FLAC]",
                title="Paranoid Android",
                track=2,
                length=383.0,
            ),
        ]
        found = list(
            mb.candidates(
                items,
                "Radiohead",
                "OK Computer (2017 Remastered) [FLAC]",
                False,
            )
        )
        assert [c.album_id for c in found] == ["rel-okc"]
        assert any(q.get("release") == "ok computer" for q in queries)

    def test_recording_fallback_when_album_tag_is_missing(self, monkeypatch):
        mb = MusicBrainzPlugin()

        def fake_search(params):
            if params.query_type == "track":
                return [
                    {
                        "id": "rec-1",
                        "releases": [{"id": "rel-recovered", "track_count": 2}],
                    }
                ]
            return []

        def fake_album_for_id(rid):
            return AlbumInfo(
                artist="Artist",
                album="Recovered Album",
                album_id=rid,
                tracks=[
                    TrackInfo(title="Distinctive Song Title", index=1),
                    TrackInfo(title="Another Long Track Name", index=2),
                ],
                data_source="MusicBrainz",
            )

        monkeypatch.setattr(mb, "get_search_response", fake_search)
        monkeypatch.setattr(mb, "album_for_id", fake_album_for_id)

        items = [
            Item(artist="Artist", album="", title="Distinctive Song Title"),
            Item(artist="Artist", album="", title="Another Long Track Name"),
        ]
        found = list(mb.candidates(items, "Artist", "", False))
        assert [c.album_id for c in found] == ["rel-recovered"]


class TestDirectoryFallback:
    @pytest.mark.parametrize(
        "paths, expected",
        [
            (
                ["/music/Radiohead - (1997) OK Computer [FLAC]/01.flac"],
                ("Radiohead", "OK Computer", 1997),
            ),
            (
                [
                    "/music/Pink Floyd/1973 - The Dark Side of the Moon/CD1/01.flac"
                ],
                ("Pink Floyd", "The Dark Side of the Moon", 1973),
            ),
            (
                [
                    "/downloads/Pink Floyd - The Wall/CD1/01.mp3",
                    "/downloads/Pink Floyd - The Wall/CD2/01.mp3",
                ],
                ("Pink Floyd", "The Wall", None),
            ),
            (["/tmp/01 - Track One.mp3"], ("", "", None)),
        ],
    )
    def test_infer_album_from_paths(self, paths, expected):
        assert infer_album_from_paths(paths) == expected

    def test_tag_album_infers_search_terms_for_untagged_files(
        self, monkeypatch
    ):
        captured: list[tuple[str, str]] = []

        class StubPlugin:
            data_source = "Stub"
            data_source_mismatch_penalty = 0.0

            def candidates(self, items, artist, album, va_likely):
                captured.append((artist, album))
                yield AlbumInfo(
                    artist="Radiohead",
                    album="OK Computer",
                    album_id="rel-1",
                    tracks=[TrackInfo(title="Airbag", index=1, length=284.0)],
                    data_source="Stub",
                )

        monkeypatch.setattr(
            metadata_plugins,
            "find_metadata_source_plugins",
            lambda: [StubPlugin()],
        )

        items = [
            Item(
                path=b"/music/Radiohead - (1997) OK Computer [FLAC]/01.flac",
                title="Airbag",
                track=1,
                length=284.0,
            )
        ]
        proposal = tag_album(Source.from_items(items))
        assert captured == [("Radiohead", "OK Computer")]
        assert proposal.candidates[0].info.album == "OK Computer"
        assert proposal.recommendation != Recommendation.none

    def test_fromfilename_fills_missing_album_and_year_from_directory(self):
        class Task:
            is_album = True

            def __init__(self, items):
                self.items = items

        base = b"/music/Pink Floyd/1973 - Dark Side of the Moon/"
        items = [
            Item(path=base + b"01 - Speak to Me.flac"),
            Item(path=base + b"02 - Breathe.flac"),
        ]
        plugin = fromfilename.FromFilenamePlugin()
        plugin.filename_task(Task(items), None)  # type: ignore[arg-type]

        assert items[0].album == "Dark Side of the Moon"
        assert items[0].artist == "Pink Floyd"
        assert items[0].albumartist == "Pink Floyd"
        assert items[0].year == 1973
        assert items[0].title == "Speak to Me"
        assert items[1].title == "Breathe"
