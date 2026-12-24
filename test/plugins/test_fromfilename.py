"""Tests for the fromfilename plugin."""

import os

import pytest
from mediafile import MediaFile

from beets.importer import Action
from beets.library import Item as LibItem
from beets.test.helper import AutotagImportHelper, AutotagStub, PluginMixin
from beetsplug import fromfilename


class Session:
    pass


class Item:
    def __init__(self, path):
        self.path = path
        self.track = 0
        self.artist = ""
        self.title = ""


class Task:
    def __init__(self, items):
        self.items = items
        self.is_album = True


@pytest.mark.parametrize(
    "song1, song2",
    [
        (
            (
                "/tmp/01 - The Artist - Song One.m4a",
                1,
                "The Artist",
                "Song One",
            ),
            (
                "/tmp/02. - The Artist - Song Two.m4a",
                2,
                "The Artist",
                "Song Two",
            ),
        ),
        (
            ("/tmp/01 The Artist - Song One.m4a", 1, "The Artist", "Song One"),
            ("/tmp/2. The Artist - Song Two.m4a", 2, "The Artist", "Song Two"),
        ),
        (
            ("/tmp/50 Cent - Song One.m4a", 50, "50 Cent", "Song One"),
            ("/tmp/50 Cent - Song Two.m4a", 50, "50 Cent", "Song Two"),
        ),
        (
            ("/tmp/01-The_Artist-Song_One.m4a", 1, "The_Artist", "Song_One"),
            ("/tmp/02.-The_Artist-Song_Two.m4a", 2, "The_Artist", "Song_Two"),
        ),
        (
            ("/tmp/01 - Song_One.m4a", 1, "", "Song_One"),
            ("/tmp/02. - Song_Two.m4a", 2, "", "Song_Two"),
        ),
        (
            ("/tmp/Song One by The Artist.m4a", 0, "The Artist", "Song One"),
            ("/tmp/Song Two by The Artist.m4a", 0, "The Artist", "Song Two"),
        ),
        (("/tmp/01.m4a", 1, "", "01"), ("/tmp/02.m4a", 2, "", "02")),
        (
            ("/tmp/Song One.m4a", 0, "", "Song One"),
            ("/tmp/Song Two.m4a", 0, "", "Song Two"),
        ),
        (
            ("/tmp/track01.m4a", 1, "", "track01"),
            ("/tmp/track 2.m4a", 2, "", "track 2"),
        ),
    ],
)
def test_fromfilename(song1, song2):
    """
    Each "song" is a tuple of path, expected track number, expected artist,
    expected title.

    We use two songs for each test for two reasons:
    - The plugin needs more than one item to look for uniform strings in paths
      in order to guess if the string describes an artist or a title.
    - Sometimes we allow for an optional "." after the track number in paths.
    """

    session = Session()
    item1 = Item(song1[0])
    item2 = Item(song2[0])
    task = Task([item1, item2])

    f = fromfilename.FromFilenamePlugin()
    f.filename_task(task, session)

    assert task.items[0].track == song1[1]
    assert task.items[0].artist == song1[2]
    assert task.items[0].title == song1[3]
    assert task.items[1].track == song2[1]
    assert task.items[1].artist == song2[2]
    assert task.items[1].title == song2[3]


@pytest.mark.parametrize(
    "name, expected",
    [
        ("01 The Artist - Song", (1, "The Artist", "Song")),
        # The artist stays whole, even though a later pattern takes the number.
        ("50 Cent - Song", (50, "50 Cent", "Song")),
    ],
)
def test_single_numbered_artist(name, expected):
    item = Item(f"/tmp/{name}.m4a")
    fromfilename.FromFilenamePlugin().filename_task(Task([item]), Session())
    assert (item.track, item.artist, item.title) == expected


@pytest.mark.parametrize(
    "artists, folder, expected",
    [
        (("Tagged", "Tagged"), "downloads/Album", ""),
        (("One", "Two"), "downloads/Album", ""),
        (("Band", "Band feat. X"), "Band/Album", "Band"),
        (("", ""), "Band/Album", "Band"),
    ],
)
def test_albumartist_from_directory(artists, folder, expected):
    """A folder that no tagged artist agrees with is not the album artist."""
    items = [
        LibItem(path=f"/x/{folder}/{n}.mp3".encode(), title="t", artist=artist)
        for n, artist in enumerate(artists)
    ]
    fromfilename.FromFilenamePlugin().filename_task(Task(items), Session())
    assert [i.albumartist for i in items] == [expected] * 2


class TestAsIsImport(PluginMixin, AutotagImportHelper):
    """Filled fields end up in as-is imported files (#5413, #5597)."""

    plugin = "fromfilename"
    matching = AutotagStub.NONE

    def _prepare(self):
        for name, title in (("untagged", None), ("tagged", "Tagged")):
            album = self.import_path / name
            album.mkdir()
            media = MediaFile(self.prepare_track_for_import(1, album))
            media.title = title
            media.artist = media.track = None
            media.save()
            os.rename(media.path, album / "01 Some Artist - Some Title.mp3")

    @pytest.mark.parametrize("write", [True, False])
    @pytest.mark.parametrize("autotag", [True, False])
    def test_writes_filled_fields(self, monkeypatch, autotag, write):
        self._prepare()
        written = []
        try_write = LibItem.try_write
        monkeypatch.setattr(
            "beets.library.Item.try_write",
            lambda item: written.append(item.path) or try_write(item),
        )
        self.setup_importer(autotag=autotag, write=write)
        self.importer.default_choice = Action.ASIS
        self.importer.run()

        item = self.lib.items("title:Some").get()
        assert (item.track, item.artist) == (1, "Some Artist")
        media = MediaFile(item.path)
        if write:
            assert (media.title, media.track) == ("Some Title", 1)
            assert media.artist == "Some Artist"
            assert item.mtime == item.current_mtime()
        else:
            assert not media.title
        # The tagged file and the originals are never rewritten.
        assert written == ([item.path] if write else [])
        source = (
            self.import_path / "untagged" / "01 Some Artist - Some Title.mp3"
        )
        assert not MediaFile(source).title
