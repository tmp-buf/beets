"""This module provides the default commands for beets' command-line
interface.
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

from beets.ui import Subcommand
from beets.util.deprecation import deprecate_imports

if TYPE_CHECKING:
    import optparse
    from collections.abc import Callable, Sequence

    from beets.library import Library
    from beets.ui import CommonOptionsParser

_COMMAND_SPECS: tuple[tuple[str, str, str, str, tuple[str, ...], bool], ...] = (
    (
        "fields",
        "fields_cmd",
        "fields",
        "show fields available for queries and format strings",
        (),
        False,
    ),
    (
        "help",
        "HelpCommand",
        "help",
        "give detailed help on a specific sub-command",
        ("?",),
        False,
    ),
    (
        "import_",
        "import_cmd",
        "import",
        "import new music",
        ("imp", "im"),
        False,
    ),
    ("list", "list_cmd", "list", "query the library", ("ls",), False),
    (
        "update",
        "update_cmd",
        "update",
        "update the library",
        ("upd", "up"),
        False,
    ),
    (
        "remove",
        "remove_cmd",
        "remove",
        "remove matching items from the library",
        ("rm",),
        False,
    ),
    (
        "stats",
        "stats_cmd",
        "stats",
        "show statistics about the library or a query",
        (),
        False,
    ),
    (
        "version",
        "version_cmd",
        "version",
        "output version information",
        (),
        False,
    ),
    (
        "modify",
        "modify_cmd",
        "modify",
        "change metadata fields",
        ("mod",),
        False,
    ),
    ("move", "move_cmd", "move", "move or copy items", ("mv",), False),
    (
        "write",
        "write_cmd",
        "write",
        "write tag information to files",
        (),
        False,
    ),
    (
        "relocate",
        "relocate_cmd",
        "relocate",
        "repoint items at files that were moved or renamed outside beets",
        (),
        False,
    ),
    (
        "skipped",
        "skipped_cmd",
        "skipped",
        "review albums and tracks the importer skipped",
        (),
        False,
    ),
    (
        "config",
        "config_cmd",
        "config",
        "show or edit the user configuration",
        (),
        False,
    ),
    (
        "cache",
        "cache_cmd",
        "cache",
        "inspect or clear the metadata lookup cache",
        (),
        False,
    ),
    (
        "completion",
        "completion_cmd",
        "completion",
        "print shell script that provides command line completion",
        (),
        True,
    ),
)

_COMMAND_MODULES = frozenset(spec[0] for spec in _COMMAND_SPECS)


class LazySubcommand(Subcommand):
    """Subcommand proxy that imports its backing module only when needed."""

    _module_name: str
    _attr_name: str
    _resolved: Subcommand | None

    def __init__(
        self,
        module_name: str,
        attr_name: str,
        name: str,
        help: str = "",  # noqa: A002
        aliases: Sequence[str] = (),
        hide: bool = False,
    ) -> None:
        self._module_name = module_name
        self._attr_name = attr_name
        self._resolved = None
        self.name = name
        self.aliases = aliases
        self.help = help
        self.hide = hide
        self._root_parser = None

    def _load(self) -> Subcommand:
        if self._resolved is None:
            mod = import_module(f"{__name__}.{self._module_name}")
            obj = getattr(mod, self._attr_name)
            cmd = obj() if isinstance(obj, type) else obj
            if self._root_parser is not None:
                cmd.root_parser = self._root_parser
            self._resolved = cmd
        return self._resolved

    @property  # type: ignore[override]
    def parser(self) -> CommonOptionsParser:
        return self._load().parser

    @parser.setter
    def parser(self, value: CommonOptionsParser) -> None:
        self._load().parser = value

    @property  # type: ignore[override]
    def func(self) -> Callable[[Library, Any, list[str]], Any]:
        return self._load().func

    @func.setter
    def func(self, value: Callable[[Library, Any, list[str]], Any]) -> None:
        self._load().func = value

    def print_help(self) -> None:
        self._load().print_help()

    def parse_args(self, args: list[str]) -> tuple[optparse.Values, list[str]]:
        return self._load().parse_args(args)

    @property
    def root_parser(self) -> optparse.OptionParser | None:
        return self._root_parser

    @root_parser.setter
    def root_parser(self, root_parser: optparse.OptionParser) -> None:
        self._root_parser = root_parser
        if self._resolved is not None:
            self._resolved.root_parser = root_parser


def __getattr__(name: str) -> Any:
    """Handle lazy command submodule access and deprecated imports."""
    if name in _COMMAND_MODULES:
        return import_module(f"{__name__}.{name}")

    return deprecate_imports(
        __name__,
        {
            "TerminalImportSession": "beets.ui.commands.import_.session",
            "PromptChoice": "beets.util",
        },
        name,
    )


# The list of default subcommands. This is populated with Subcommand
# objects that can be fed to a SubcommandsOptionParser.
default_commands: list[Subcommand] = [
    LazySubcommand(*spec) for spec in _COMMAND_SPECS
]


__all__ = ["LazySubcommand", "default_commands"]
