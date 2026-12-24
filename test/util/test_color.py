from unittest import TestCase

import pytest

from beets.util.color import color_split, colorize, uncolorize


@pytest.mark.parametrize(
    "setting, isatty, no_color, expect_color",
    [
        (None, True, False, True),
        (None, False, False, False),
        ("auto", True, False, True),
        ("auto", False, False, False),
        (True, False, False, True),
        (False, True, False, False),
        (None, True, True, False),
        (True, True, True, False),
    ],
)
def test_colorize_setting(
    monkeypatch, config, setting, isatty, no_color, expect_color
):
    """Without a setting, only a terminal gets colors (#2152, #5837)."""
    monkeypatch.setattr("sys.stdout.isatty", lambda: isatty)
    monkeypatch.delenv("NO_COLOR", raising=False)
    if no_color:
        monkeypatch.setenv("NO_COLOR", "1")
    if setting is None:
        config.clear()
        config.read(user=False)
    else:
        config["ui"]["color"] = setting

    text = colorize("text_error", "text")

    assert (text != "text") is expect_color
    assert uncolorize(text) == "text"


class ColorTestCase(TestCase):
    def test_uncolorize(self):
        assert uncolorize("test") == "test"
        txt = uncolorize("\x1b[31mtest\x1b[39;49;00m")
        assert txt == "test"
        txt = uncolorize("\x1b[31mtest\x1b[39;49;00m test")
        assert txt == "test test"
        txt = uncolorize("\x1b[31mtest\x1b[39;49;00mtest")
        assert txt == "testtest"
        txt = uncolorize("test \x1b[31mtest\x1b[39;49;00m test")
        assert txt == "test test test"

    def test_color_split(self):
        exp = ("test", "")
        res = color_split("test", 5)
        assert exp == res
        exp = ("\x1b[31mtes\x1b[39;49;00m", "\x1b[31mt\x1b[39;49;00m")
        res = color_split("\x1b[31mtest\x1b[39;49;00m", 3)
        assert exp == res
