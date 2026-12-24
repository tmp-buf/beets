import os

from mediafile import MediaFile

from beets.test.helper import BeetsTestCase, IOMixin


class WriteTest(IOMixin, BeetsTestCase):
    def write_cmd(self, *args):
        return self.run_with_output("write", *args)

    def test_update_mtime(self):
        item = self.add_item_fixture()
        item["title"] = "a new title"
        item.store()

        item = self.lib.items().get()
        assert item.mtime == 0

        self.write_cmd()
        item = self.lib.items().get()
        assert item.mtime == item.current_mtime()

    def test_non_metadata_field_unchanged(self):
        """Changing a non-"tag" field like `bitrate` and writing should
        have no effect.
        """
        # An item that starts out "clean".
        item = self.add_item_fixture()
        item.read()

        # ... but with a mismatched bitrate.
        item.bitrate = 123
        item.store()

        output = self.write_cmd()

        assert output == ""

    def test_write_metadata_field(self):
        item = self.add_item_fixture()
        item.read()
        old_title = item.title

        item.title = "new title"
        item.store()

        output = self.write_cmd()

        assert f"{old_title} -> new title" in output

    def test_unknown_year_leaves_no_diff(self):
        item = self.add_item_fixture()
        item.update({"year": 0, "month": 5, "day": 3})
        item.store()

        self.write_cmd()

        assert self.write_cmd() == ""

    def test_foreign_ids_removed_once(self):
        item = self.add_item_fixture()
        item.read()
        media = MediaFile(item.filepath)
        media.mb_albumid = "12345"
        media.save()
        item.mb_albumid = "12345"
        item.store()

        assert "mb_albumid: 12345 ->" in self.write_cmd()
        assert self.write_cmd() == ""
        assert not MediaFile(item.filepath).mb_albumid
        # Reading the file back does not drop the ID either.
        os.utime(item.filepath, (2**31, 2**31))
        assert self.run_with_output("update") == ""
        assert self.lib.items().get().mb_albumid == "12345"
