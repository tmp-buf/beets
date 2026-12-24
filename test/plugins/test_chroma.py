from unittest.mock import MagicMock, patch

import pytest

from beets import logging, metadata_plugins
from beets.autotag import AlbumInfo, TrackInfo, assign_items, track_distance
from beets.library import Item
from beets.test.helper import ImportHelper, IOMixin, PluginMixin

acoustid = pytest.importorskip("acoustid", exc_type=ImportError)
chroma = pytest.importorskip("beetsplug.chroma", exc_type=ImportError)

TEST_TITLE_1 = "TEST_TITLE_1"
TEST_TITLE_2 = "TEST_TITLE_2"
FINGERPRINT_1 = "FP_1"
FINGERPRINT_1_CLOSE = "FP_1_CLOSE"
FINGERPRINT_2 = "FP_2"


@patch("acoustid.compare_fingerprints")
class TestChroma(IOMixin, PluginMixin, ImportHelper):
    plugin = "chroma"

    def setup_lib(self):
        item1 = Item(path="/file")
        item1.length = 30
        item1.title = TEST_TITLE_1
        item1.acoustid_fingerprint = FINGERPRINT_1
        item1.add(self.lib)

        item2 = Item(path="/file")
        item2.length = 30
        item2.title = TEST_TITLE_2
        item2.acoustid_fingerprint = FINGERPRINT_2
        item2.add(self.lib)

    def run_search(self, fp):
        return self.run_with_output("chromasearch", "-s", fp, "-f", "$title")

    def line_count(self, str_):
        return len(
            [line for line in str_.split("\n") if line.strip(" \n") != ""]
        )

    def compare_fingerprints(self, *args, **kwargs):
        if args[0][1] == args[1][1]:
            return 1

        if args[0][1] == FINGERPRINT_1_CLOSE and args[1][1] == FINGERPRINT_1:
            return 0.9

        return 0.1

    def test_chroma_search_exact(self, compare_fingerprints):
        self.setup_lib()
        compare_fingerprints.side_effect = self.compare_fingerprints

        output = self.run_search(FINGERPRINT_2)
        assert self.line_count(output) == 1
        assert TEST_TITLE_2 in output

        output = self.run_search(FINGERPRINT_1)
        assert self.line_count(output) == 1
        assert TEST_TITLE_1 in output

    def test_chroma_search_close(self, compare_fingerprints):
        self.setup_lib()
        compare_fingerprints.side_effect = self.compare_fingerprints

        output = self.run_search(FINGERPRINT_1_CLOSE)
        assert self.line_count(output) == 2
        assert TEST_TITLE_1 in output.split("\n")[0]


class TestAcoustidMatch:
    """Tests for acoustid_match() covering the force_fpcalc fix (#5171)."""

    def _make_log(self):
        log = MagicMock()
        log.error = MagicMock()
        return log

    @patch("beetsplug.chroma.acoustid.fingerprint_file")
    def test_fingerprint_file_called_with_force_fpcalc(self, mock_fp):
        """acoustid_match must pass force_fpcalc=True to avoid GStreamer fd leak."""
        mock_fp.return_value = (30, b"FINGERPRINT")
        with patch("beetsplug.chroma.acoustid.lookup") as mock_lookup:
            mock_lookup.return_value = {"status": "ok", "results": []}
            chroma.acoustid_match(self._make_log(), b"/fake/path.mp3")
        mock_fp.assert_called_once()
        _, kwargs = mock_fp.call_args
        assert kwargs.get("force_fpcalc") is True

    @patch("beetsplug.chroma.acoustid.fingerprint_file")
    def test_no_backend_falls_back_to_library(self, mock_fp):
        """When fpcalc is absent, acoustid_match falls back to the library."""
        mock_fp.side_effect = [acoustid.NoBackendError(), (30, b"FINGERPRINT")]
        with patch("beetsplug.chroma.acoustid.lookup") as mock_lookup:
            mock_lookup.return_value = {"status": "ok", "results": []}
            chroma.acoustid_match(self._make_log(), b"/fake/path.mp3")
        assert mock_fp.call_count == 2
        first_kwargs = mock_fp.call_args_list[0][1]
        assert first_kwargs.get("force_fpcalc") is True
        second_kwargs = mock_fp.call_args_list[1][1]
        assert "force_fpcalc" not in second_kwargs


class TestLookupUserKey:
    """AcoustID requires the user's API key on lookups from 2027 (#7196)."""

    @pytest.fixture(autouse=True)
    def _setup(self, config, monkeypatch):
        monkeypatch.setattr(chroma, "_warned_missing_apikey", False)
        monkeypatch.setattr(
            acoustid,
            "fingerprint_file",
            lambda *_, **__: (30.5, b"FINGERPRINT"),
        )
        self.config = config
        self.log = MagicMock()

    def test_key_sent_with_old_pyacoustid(self, monkeypatch):
        """pyacoustid without the `userkey` argument still sends the key."""

        def lookup(apikey, fingerprint, duration, meta, timeout=None):
            pytest.fail("lookup() would drop the user key")

        request = MagicMock(return_value={"status": "ok", "results": []})
        monkeypatch.setattr(acoustid, "lookup", lookup)
        monkeypatch.setattr(acoustid, "_api_request", request)
        self.config["acoustid"]["apikey"] = "my-key"

        chroma.acoustid_match(self.log, b"/file")

        (url, params, _), _ = request.call_args
        assert url.endswith("/lookup")
        assert params == {
            "format": "json",
            "client": chroma.API_KEY,
            "user": "my-key",
            "duration": 30,
            "fingerprint": "FINGERPRINT",
            "meta": "recordings releases",
        }
        self.log.warning.assert_not_called()

    def test_key_sent_with_new_pyacoustid(self, monkeypatch):
        keys = []

        def lookup(
            apikey, fingerprint, duration, meta, timeout=None, userkey=None
        ):
            keys.append(userkey)
            return {"status": "ok", "results": []}

        monkeypatch.setattr(acoustid, "lookup", lookup)
        self.config["acoustid"]["apikey"] = "my-key"

        chroma.acoustid_match(self.log, b"/file")

        assert keys == ["my-key"]

    def test_missing_key_warns_once_and_still_looks_up(self, monkeypatch):
        lookup = MagicMock(return_value={"status": "ok", "results": []})
        monkeypatch.setattr(acoustid, "lookup", lookup)

        chroma.acoustid_match(self.log, b"/file1")
        chroma.acoustid_match(self.log, b"/file2")

        assert lookup.call_count == 2
        self.log.warning.assert_called_once()
        assert "acoustid.apikey" in self.log.warning.call_args.args[0]

    def test_api_error_warns_once(self, monkeypatch, caplog):
        """A rejected key is visible, since it disables every lookup."""
        monkeypatch.setattr(chroma, "_reported_errors", set())
        error = {"code": 6, "message": "invalid user API key"}
        response = {"status": "error", "error": error}
        monkeypatch.setattr(
            acoustid, "_api_request", MagicMock(return_value=response)
        )
        self.config["acoustid"]["apikey"] = "wrong"
        log = logging.getLogger("beets.chroma_test")

        with caplog.at_level("DEBUG", logger=log.name):
            chroma.acoustid_match(log, b"/file1")
            chroma.acoustid_match(log, b"/file2")

        assert [
            r.levelname
            for r in caplog.records
            if "invalid user API key" in r.getMessage()
        ] == ["WARNING", "DEBUG"]


class TestFingerprintItem:
    """Tests for fingerprint_item() covering the force_fpcalc fix (#5171)."""

    def _make_log(self):
        log = MagicMock()
        log.info = MagicMock()
        return log

    @patch("beetsplug.chroma.acoustid.fingerprint_file")
    def test_fingerprint_file_called_with_force_fpcalc(self, mock_fp):
        """fingerprint_item must pass force_fpcalc=True."""
        mock_fp.return_value = (30, b"FINGERPRINT")
        item = MagicMock()
        item.length = 30
        item.acoustid_fingerprint = None
        item._db = None
        chroma.fingerprint_item(self._make_log(), item)
        mock_fp.assert_called_once()
        _, kwargs = mock_fp.call_args
        assert kwargs.get("force_fpcalc") is True

    @patch("beetsplug.chroma.acoustid.fingerprint_file")
    def test_no_backend_falls_back_to_library(self, mock_fp):
        """When fpcalc is absent, fingerprint_item falls back to the library."""
        mock_fp.side_effect = [acoustid.NoBackendError(), (30, b"FINGERPRINT")]
        item = MagicMock()
        item.length = 30
        item.acoustid_fingerprint = None
        item._db = None
        result = chroma.fingerprint_item(self._make_log(), item)
        assert result == "FINGERPRINT"
        assert mock_fp.call_count == 2


def _seed_acoustid_match(item_path: bytes = b"/fake/path.mp3") -> Item:
    """Seed the chroma module-level match cache as if acoustid had run."""
    chroma._matches[item_path] = (
        ["rec-id-1"],
        ["rel-id-1", "rel-id-1", "rel-id-1"],
    )
    return Item(path=item_path)


class TestChromaCandidates(PluginMixin):
    """Regression tests for issue #6212: chroma must respect which metadata
    source plugins are enabled.

    When the musicbrainz plugin is not loaded, chroma must not produce any
    MusicBrainz-sourced candidates (via either ``candidates`` or
    ``item_candidates``). When it IS loaded, chroma resolves acoustid
    matches through the registered plugin instance.

    ``plugin`` is intentionally not set on the class so that
    :py:meth:`PluginMixin.load_plugins` honours explicit plugin-name
    arguments and each test can choose its own combination. The autouse
    fixture clears the ``@cache``-decorated metadata-source registry and
    the chroma match state between tests.
    """

    preload_plugin = False

    @pytest.fixture(autouse=True)
    def _setup_chroma(self):
        metadata_plugins.find_metadata_source_plugins.cache_clear()
        metadata_plugins.get_metadata_source.cache_clear()
        chroma._matches.clear()
        yield
        chroma._matches.clear()
        self.unload_plugins()
        metadata_plugins.find_metadata_source_plugins.cache_clear()
        metadata_plugins.get_metadata_source.cache_clear()

    def test_candidates_returns_empty_without_musicbrainz(self):
        self.load_plugins("chroma")
        plugin = chroma.AcoustidPlugin()
        item = _seed_acoustid_match()

        result = plugin.candidates(
            [item], artist="A", album="B", va_likely=False
        )

        assert list(result) == []

    def test_item_candidates_returns_empty_without_musicbrainz(self):
        self.load_plugins("chroma")
        plugin = chroma.AcoustidPlugin()
        item = _seed_acoustid_match()

        result = plugin.item_candidates(item, artist="A", title="B")

        assert list(result) == []

    def test_candidates_returns_mb_albums_with_musicbrainz(self, monkeypatch):
        self.load_plugins("chroma", "musicbrainz")

        fake_album = AlbumInfo(
            tracks=[], album_id="rel-id-1", album="Fake Album"
        )
        mb_plugin = metadata_plugins.get_metadata_source("musicbrainz")
        assert mb_plugin is not None
        monkeypatch.setattr(
            mb_plugin, "album_for_id", MagicMock(return_value=fake_album)
        )

        plugin = chroma.AcoustidPlugin()
        item = _seed_acoustid_match()

        result = list(
            plugin.candidates([item], artist="A", album="B", va_likely=False)
        )

        assert result == [fake_album]
        mb_plugin.album_for_id.assert_called_with("rel-id-1")

    def test_item_candidates_returns_mb_tracks_with_musicbrainz(
        self, monkeypatch
    ):
        self.load_plugins("chroma", "musicbrainz")

        fake_track = TrackInfo(title="Fake Track", track_id="rec-id-1")
        mb_plugin = metadata_plugins.get_metadata_source("musicbrainz")
        assert mb_plugin is not None
        monkeypatch.setattr(
            mb_plugin, "track_for_id", MagicMock(return_value=fake_track)
        )

        plugin = chroma.AcoustidPlugin()
        item = _seed_acoustid_match()

        result = list(plugin.item_candidates(item, artist="A", title="B"))

        assert result == [fake_track]
        mb_plugin.track_for_id.assert_called_with("rec-id-1")


class TestChromaDistance(PluginMixin):
    """Acoustid evidence affects candidate distance (#7230)."""

    preload_plugin = False

    @pytest.fixture(autouse=True)
    def _setup_chroma(self, monkeypatch):
        monkeypatch.setattr(chroma, "_matches", {})
        self.load_plugins("chroma")
        yield
        self.unload_plugins()

    @pytest.mark.parametrize(
        "track_id, data_source, expected_penalties",
        [
            ("rec-id-1", "MusicBrainz", [0.0]),
            ("other-id", "MusicBrainz", [1.0]),
            ("other-id", None, [1.0]),
            ("spotify-id", "Spotify", None),
            (None, "MusicBrainz", None),
        ],
    )
    def test_track_distance(self, track_id, data_source, expected_penalties):
        item = _seed_acoustid_match()
        item.title = "Title"
        info = TrackInfo(
            title="Title", track_id=track_id, data_source=data_source
        )

        dist = track_distance(item, info)

        assert dist._penalties.get("track_id") == expected_penalties

    @pytest.mark.parametrize(
        "track_ids", [["rec-1", "rec-2"], ["rec-2", "rec-1"]]
    )
    def test_assignment_uses_fingerprints(self, track_ids):
        """Fingerprints pair up tracks whose tags are indistinguishable."""
        paths = {b"/1": "rec-1", b"/2": "rec-2"}
        items = [Item(path=p, title="Untitled") for p in paths]
        for path, recording_id in paths.items():
            chroma._matches[path] = ([recording_id], [])
        tracks = [
            TrackInfo(title="Untitled", track_id=i, index=n)
            for n, i in enumerate(track_ids, 1)
        ]

        pairs, _, _ = assign_items(items, tracks)

        assert {i.path: t.track_id for i, t in pairs} == paths
