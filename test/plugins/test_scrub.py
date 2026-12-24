import pytest
from mediafile import Image, MediaFile
from mutagen.mp4 import MP4, MP4Cover

from beets.test import _common
from beets.test.helper import (
    AsIsImporterMixin,
    ImportHelper,
    PluginMixin,
    PluginTestHelper,
)


class TestScrubbedImport(AsIsImporterMixin, PluginMixin, ImportHelper):
    db_on_disk = True
    plugin = "scrub"

    def test_tags_not_scrubbed(self):
        with self.configure_plugin({"auto": False}):
            self.run_asis_importer(write=True)

        for item in self.lib.items():
            imported_file = MediaFile(item.filepath)
            assert imported_file.artist == "Tag Artist"
            assert imported_file.album == "Tag Album"

    def test_tags_restored(self):
        with self.configure_plugin({"auto": True}):
            self.run_asis_importer(write=True)

        for item in self.lib.items():
            imported_file = MediaFile(item.filepath)
            assert imported_file.artist == "Tag Artist"
            assert imported_file.album == "Tag Album"

    def test_tags_not_scrubbed_when_nowrite(self):
        """When --nowrite is passed, scrubbing should be skipped entirely."""
        with self.configure_plugin({"auto": True}):
            self.run_asis_importer(write=False)

        for item in self.lib.items():
            imported_file = MediaFile(item.filepath)
            assert imported_file.artist == "Tag Artist"
            assert imported_file.album == "Tag Album"


class TestScrubArt(PluginTestHelper):
    """Art which MediaFile cannot write must not lose the tags (#2498)."""

    db_on_disk = True
    plugin = "scrub"

    @pytest.mark.parametrize(
        "data, imageformat",
        [(b"BM" + b"\0" * 40, 27), (b"GIF89a" + b"\0" * 40, 12)],
        ids=["bmp", "gif"],
    )
    def test_mp4_unsupported_art_is_kept(self, data, imageformat):
        item = self.add_item_fixtures(ext="m4a")[0]
        mp4 = MP4(item.filepath)
        mp4["covr"] = [MP4Cover(data, imageformat)]
        mp4.save()

        self.run_command("scrub")

        assert MediaFile(item.filepath).title == item.title
        (cover,) = MP4(item.filepath)["covr"]
        assert bytes(cover) == data

    def test_unrestorable_art_is_logged(self, caplog, monkeypatch):
        item = self.add_item_fixtures(ext="ogg")[0]
        good = Image((_common.RSRC / "image-2x3.png").read_bytes())
        bad = Image(b"not an image")
        set_images = MediaFile.__dict__["images"].__set__

        class BadArtMediaFile(MediaFile):
            images = property(lambda _: [bad, good], set_images)

        monkeypatch.setattr("mediafile.MediaFile", BadArtMediaFile)

        self.run_command("scrub")

        mf = MediaFile(item.filepath)
        assert mf.title == item.title
        assert [i.data for i in mf.images] == [good.data]
        assert "could not restore unknown type art" in caplog.text
