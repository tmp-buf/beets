"""The 'list' command: query and show library contents."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from beets import ui

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from beets.library import LibModel, Library


class ListCLIOpts(Protocol):
    album: bool
    limit: int | None
    table: bool


ITEM_COLUMNS = (
    ("Artist", "$artist"),
    ("Album", "$album"),
    ("#", "$track"),
    ("Title", "$title"),
    ("Length", "$length"),
    ("Format", "$format"),
)
ALBUM_COLUMNS = (
    ("Album artist", "$albumartist"),
    ("Album", "$album"),
    ("Year", "$year"),
    ("Tracks", "$albumtotal"),
)


def _fit(text: str, width: int) -> str:
    return text if len(text) <= width else f"{text[: width - 1]}\u2026"


def print_table(
    objs: Iterable[LibModel], columns: Sequence[tuple[str, str]]
) -> None:
    """Print objects as column-aligned rows that fit the terminal."""
    rows = [[o.evaluate_template(t) for _, t in columns] for o in objs]
    if not rows:
        return
    headers = [h for h, _ in columns]
    widths = [
        max(len(r[i]) for r in [headers, *rows]) for i in range(len(headers))
    ]
    # shortcut: len() ignores wide (CJK) glyphs; columns may misalign for them.
    available = ui.term_width() - 2 * (len(widths) - 1)
    while sum(widths) > available and max(widths) > 6:
        widths[widths.index(max(widths))] -= 1
    ui.print_(
        ui.colorize(
            "text_faint",
            "  ".join(_fit(h, w).ljust(w) for h, w in zip(headers, widths)),
        )
    )
    for row in rows:
        ui.print_(
            "  ".join(_fit(c, w).ljust(w) for c, w in zip(row, widths)).rstrip()
        )


def list_items(
    lib: Library, query: Sequence[str], opts: ListCLIOpts, fmt: str = ""
) -> None:
    """Print out items in lib matching query. If album, then search for
    albums instead of single items.
    """
    if opts.album:
        for _album in lib.albums(query, limit=opts.limit):
            ui.print_(format(_album, fmt))
    else:
        for item in lib.items(query, limit=opts.limit):
            ui.print_(format(item, fmt))


def list_func(lib: Library, opts: ListCLIOpts, args: list[str]) -> None:
    if opts.table:
        if opts.album:
            print_table(lib.albums(args, limit=opts.limit), ALBUM_COLUMNS)
        else:
            print_table(lib.items(args, limit=opts.limit), ITEM_COLUMNS)
        return
    list_items(lib, args, opts)


list_cmd = ui.Subcommand("list", help="query the library", aliases=("ls",))
list_cmd.parser.set_usage(
    list_cmd.parser.get_usage().rstrip()
    + "\nExample: %prog -f '$album: $title' artist:beatles"
)
list_cmd.parser.add_all_common_options()
list_cmd.parser.add_limit_option()
list_cmd.parser.add_option(
    "-t",
    "--table",
    action="store_true",
    default=False,
    help="show results as an aligned table",
)
list_cmd.func = list_func
