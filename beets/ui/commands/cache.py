"""The 'cache' command: inspect or clear the metadata lookup cache."""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

from beets import config, ui

if TYPE_CHECKING:
    import optparse

    from beets.library import Library


def _size(num: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if num < 1024 or unit == "GiB":
            return f"{num:.0f} {unit}" if unit == "B" else f"{num:.1f} {unit}"
        num /= 1024
    return ""  # pragma: no cover


def _when(stamp: float | None) -> str:
    if stamp is None:
        return "-"
    return time.strftime(config["time_format"].as_str(), time.localtime(stamp))


def cache_func(lib: Library, opts: optparse.Values, args: list[str]) -> None:
    from beetsplug._utils import lookup_cache

    cfg = config["lookup_cache"]
    path = Path(config.config_dir()) / lookup_cache.FILENAME
    cache = lookup_cache.open_cache(path)
    exists = path.exists()

    if opts.clear:
        if not exists:
            ui.print_("The lookup cache is already empty.")
            return
        stats = cache.stats() if not cache.disabled else {}
        what = (
            f"all {stats['entries']} entries ({_size(stats['bytes'])})"
            if stats
            else f"the unreadable cache file {path}"
        )
        if opts.pretend:
            ui.print_(f"Would delete {what}.")
            return
        if not opts.yes:
            if not sys.stdin.isatty():
                ui.print_(f"Would delete {what}. Pass -y to do it.")
                return
            if not ui.input_yn(f"Delete {what}? (Y/n)"):
                return
        cache.clear()
        ui.print_("Lookup cache cleared.")
        return

    if opts.clear_expired:
        if not exists:
            ui.print_("The lookup cache is empty.")
            return
        stats = cache.stats()
        expired = stats.get("expired", 0)
        if opts.pretend:
            ui.print_(f"Would delete {expired} expired entries.")
            return
        ui.print_(f"Deleted {cache.clear_expired()} expired entries.")
        return

    ui.print_(f"path:     {path}")
    ui.print_(
        "enabled:  "
        + ("yes" if cfg["enabled"].get(bool) else "no")
        + (" (refresh: reads ignored)" if cfg["refresh"].get(bool) else "")
    )
    ttl = cfg["ttl"]
    ui.print_(
        "ttl:      "
        f"lookup {ttl['lookup'].as_number():g}d, "
        f"search {ttl['search'].as_number():g}d, "
        f"empty {ttl['empty'].as_number():g}d"
    )
    if not exists:
        ui.print_("entries:  0 (no cache file yet)")
        return
    stats = cache.stats()
    if not stats:
        ui.print_(
            "The cache file is unreadable. `beet cache --clear` resets it."
        )
        return
    on_disk = sum(
        p.stat().st_size
        for p in (path, path.with_name(path.name + "-wal"))
        if p.exists()
    )
    ui.print_(
        f"entries:  {stats['entries']} ({stats['expired']} expired), "
        f"{_size(stats['bytes'])} of data, {_size(on_disk)} on disk "
        f"(cap {cfg['max_size'].as_number():g} MiB)"
    )
    for (source, kind), (count, size) in sorted(stats["by_source"].items()):
        ui.print_(f"  {source:<12} {kind:<7} {count:>7}  {_size(size or 0)}")
    ui.print_(
        f"oldest:   {_when(stats['oldest'])}\nnewest:   {_when(stats['newest'])}"
    )


cache_cmd = ui.Subcommand(
    "cache", help="inspect or clear the metadata lookup cache"
)
cache_cmd.parser.add_option(
    "--clear",
    action="store_true",
    help="delete all cached responses (asks first unless -y)",
)
cache_cmd.parser.add_option(
    "--clear-expired",
    dest="clear_expired",
    action="store_true",
    help="delete only expired responses",
)
cache_cmd.parser.add_option(
    "-p", "--pretend", action="store_true", help="show what would be deleted"
)
cache_cmd.parser.add_option(
    "-y", "--yes", action="store_true", help="do not ask for confirmation"
)
cache_cmd.func = cache_func
