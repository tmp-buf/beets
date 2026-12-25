"""The `relocate` command: repoint items at files that moved on disk."""

from __future__ import annotations

from typing import TYPE_CHECKING

from beets import ui
from beets.library import relocate
from beets.util import displayable_path

if TYPE_CHECKING:
    import optparse
    from collections.abc import Sequence

    from beets.library import Item, Library


def run_relocate(
    lib: Library,
    items: Sequence[Item],
    search: Sequence[str] = (),
    pretend: bool = False,
    yes: bool = False,
) -> int:
    """Find, preview and (after confirmation) apply moves for `items`.

    Return the number of items that were repointed.
    """
    plan = relocate.build_plan(lib, items, search)
    for root, lost in plan.unreachable.items():
        ui.print_(
            ui.colorize(
                "text_warning",
                f"{displayable_path(root)} is not available "
                f"({len(lost)} items). Is the drive mounted? Skipping them.",
            )
        )
    if not plan.missing_count:
        if not plan.unreachable:
            ui.print_("No items with missing files.")
        return 0
    ui.print_(
        f"{plan.missing_count} items with missing files: "
        f"{len(plan.moves)} found, {len(plan.ambiguous)} ambiguous, "
        f"{len(plan.unmatched)} not found."
    )
    for line in relocate.describe_plan(plan):
        ui.print_(line)
    for item, paths in plan.ambiguous:
        ui.print_(
            ui.colorize("text_warning", f"ambiguous: {item}")
            + "".join(f"\n    ? {displayable_path(p)}" for p in paths)
        )
    for item in plan.unmatched:
        ui.print_(ui.colorize("text_error", f"not found: {item}"))
    if not plan.moves and not plan.art:
        return 0
    if pretend:
        return 0
    if not yes:
        if not relocate.interactive():
            ui.print_("Not a terminal: nothing changed. Use -y to apply.")
            return 0
        if not ui.input_yn(f"Repoint {len(plan.moves)} items (y/n)?", True):
            return 0
    backup = relocate.apply_plan(lib, plan)
    ui.print_(f"Repointed {len(plan.moves)} items. Database backup: {backup}")
    return len(plan.moves)


def relocate_func(lib: Library, opts: optparse.Values, args: list[str]) -> None:
    run_relocate(
        lib, list(lib.items(args)), opts.search or (), opts.pretend, opts.yes
    )


relocate_cmd = ui.Subcommand(
    "relocate",
    help="repoint items at files that were moved or renamed outside beets",
)
relocate_cmd.parser.usage = "%prog [options] [QUERY...]"
relocate_cmd.parser.add_option(
    "-s",
    "--search",
    action="append",
    metavar="DIR",
    help="also look for moved files in DIR (repeatable)",
)
relocate_cmd.parser.add_option(
    "-p",
    "--pretend",
    action="store_true",
    help="show what would change, change nothing",
)
relocate_cmd.parser.add_option(
    "-y", "--yes", action="store_true", help="apply without asking"
)
relocate_cmd.func = relocate_func
