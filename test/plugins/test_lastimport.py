"""Tests for the 'lastimport' plugin."""

from unittest.mock import Mock

import pytest

from beets.test.helper import PluginTestHelper
from beets.ui import UserError

pylast = pytest.importorskip("pylast")


class TestLastImport(PluginTestHelper):
    plugin = "lastimport"

    def test_api_error_is_a_user_error(self, monkeypatch):
        """A rejected API key gives a clear message, no traceback (#7195)."""
        error = pylast.WSError(None, "33", "Pro Required - no active Pro")
        monkeypatch.setattr(pylast._Request, "execute", Mock(side_effect=error))
        self.config["lastfm"]["user"] = "someone"

        with pytest.raises(UserError, match=r"Pro Required.*lastfm\.api_key"):
            self.run_command("lastimport")
