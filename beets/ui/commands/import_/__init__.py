"""The `import` command: import new music into the library."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Protocol

from beets import config, logging, plugins, ui
from beets.exceptions import UserError
from beets.util import displayable_path, normpath, syspath

if TYPE_CHECKING:
    import optparse
    from collections.abc import Iterable, Iterator

    from beets.library import Library
    from beets.ui import SubcommandsOptionParser

# Global logger.
log = logging.getLogger("beets")


class ImportCLIOpts(Protocol):
    in_place: bool | None
    pretend: bool | None
    singletons: bool | None
    flat: bool | None
    copy: bool | None
    library: bool | None
    from_logfiles: list[str] | None
    retry_skipped: bool | None
    refresh: bool | None


def get_common_path(paths_string: str) -> str:
    """Return the common path of a string of paths separated by '; '.

    Handle paths that contain '; ' in their names.
    """
    chunks = paths_string.split("; ")
    if len(chunks) > 1 and os.path.isabs(chunks[0]):
        merged: list[str] = []
        for chunk in chunks:
            if not merged or os.path.isabs(chunk):
                merged.append(chunk)
            else:
                merged[-1] += "; " + chunk
        chunks = merged

    return os.path.commonpath(chunks)


def paths_from_logfile(path: str) -> Iterator[str]:
    """Parse the logfile and yield skipped paths to pass to the `import`
    command.
    """
    with open(path, encoding="utf-8") as fp:
        for i, line in enumerate(fp, start=1):
            verb, sep, paths = line.rstrip("\n").partition(" ")
            if not sep:
                raise ValueError(f"line {i} is invalid")

            # Ignore informational lines that don't need to be re-imported.
            if verb in {"import", "duplicate-keep", "duplicate-replace"}:
                continue

            if verb not in {"asis", "skip", "duplicate-skip"}:
                raise ValueError(f"line {i} contains unknown verb {verb}")

            yield get_common_path(paths)


def unresolved_skip_verbs(path: str) -> dict[str, str]:
    """Return the paths whose latest entry in the import log is a skip and
    that still exist on disk, mapped to that entry's verb, in the order they
    were first logged.
    """
    last: dict[str, str] = {}
    with open(path, encoding="utf-8") as fp:
        for line in fp:
            verb, _, paths = line.rstrip("\n").partition(" ")
            if paths and verb in {
                "asis",
                "skip",
                "duplicate-skip",
                "duplicate-keep",
                "duplicate-replace",
            }:
                last[get_common_path(paths)] = verb
    return {
        p: verb
        for p, verb in last.items()
        if verb in {"skip", "duplicate-skip"} and os.path.exists(syspath(p))
    }


def unresolved_skips(path: str) -> list[str]:
    """Return paths whose latest entry in the import log is a skip and
    that still exist on disk, in the order they were first logged.
    """
    return list(unresolved_skip_verbs(path))


def parse_logfiles(logfiles: list[str]) -> Iterator[str]:
    """Parse all `logfiles` and yield paths from it."""
    for logfile in logfiles:
        try:
            yield from paths_from_logfile(syspath(normpath(logfile)))
        except ValueError as err:
            raise UserError(
                f"malformed logfile {displayable_path(logfile)}: {err}"
            ) from err
        except OSError as err:
            raise UserError(
                f"unreadable logfile {displayable_path(logfile)}: {err}"
            ) from err


def open_import_log() -> logging.Handler | None:
    """Return a handler for the file in `import.log`, if one is set."""
    if config["import"]["log"].get() is None:
        return None
    logpath = syspath(config["import"]["log"].as_filename())
    try:
        return logging.FileHandler(logpath, encoding="utf-8")
    except OSError:
        raise UserError(
            f"Could not open log file for writing: {displayable_path(logpath)}"
        )


def import_files(
    lib: Library,
    paths: list[bytes],
    query: list[str] | None,
    retry_paths: Iterable[bytes] = (),
) -> None:
    """Import the files in the given list of paths or matching the
    query. Incremental imports don't leave out `retry_paths`.
    """
    # Check parameter consistency.
    if config["import"]["quiet"] and config["import"]["timid"]:
        raise UserError("can't be both quiet and timid")

    loghandler = open_import_log()

    # Never ask for input in quiet mode.
    if config["import"]["resume"].get() == "ask" and config["import"]["quiet"]:
        config["import"]["resume"] = False

    from .session import TerminalImportSession

    session = TerminalImportSession(lib, loghandler, paths, query)
    session.retry_paths.update(map(normpath, retry_paths))
    session.run()

    # Emit event.
    plugins.send("import", lib=lib, paths=paths)


# Options that `--in-place` cannot honour: it never changes files, looks
# anything up or asks. Maps the option's name to its flag for the message.
IN_PLACE_CONFLICTS = {
    "copy": "-c/--copy",
    "move": "-m/--move",
    "write": "-w/--write",
    "autotag": "-a/--autotag",
    "library": "-L/--library",
    "timid": "-t/--timid",
    "from_scratch": "--from-scratch",
    "group_albums": "-g/--group-albums",
    "search_ids": "-S/--search-id",
    "set_fields": "--set",
    "from_logfiles": "--from-logfile",
    "retry_skipped": "--retry-skipped",
}


def import_in_place_func(
    lib: Library, opts: ImportCLIOpts, args: list[str]
) -> None:
    """Handle `import --in-place`: add music without changing any file."""
    from beets.importer.inplace import import_in_place

    values = vars(opts)
    conflicts = [
        flag for key, flag in IN_PLACE_CONFLICTS.items() if values.get(key)
    ]
    if conflicts:
        raise UserError(
            f"--in-place never changes files or looks anything up, so it "
            f"can't be combined with {', '.join(conflicts)}"
        )
    if not args:
        raise UserError("no path specified")
    for path in args:
        if not os.path.exists(syspath(normpath(os.fsencode(path)))):
            raise UserError(f"no such file or directory: {path}")

    # Nothing may act on the user's import settings meanwhile.
    for key in ("copy", "move", "link", "hardlink", "reflink", "write"):
        config["import"][key] = False
    for key in ("autotag", "incremental", "resume", "delete"):
        config["import"][key] = False

    # A big collection takes a minute: show on a tty that it is working.
    from .session import StatusLine

    status = StatusLine()

    def progress(text: str) -> None:
        with status.lock:
            status.msg = text

    with status.busy("Looking for music"):
        result = import_in_place(
            lib,
            [os.fsencode(p) for p in args],
            pretend=bool(opts.pretend),
            singletons=bool(opts.singletons),
            flat=bool(opts.flat),
            progress=progress,
        )
    if opts.pretend:
        for line in result.lines:
            ui.print_(line)
    if result.tracks:
        what = [f"{result.albums} albums"]
        if result.singletons:
            what.append(f"{result.singletons} singletons")
        verb = "Would add" if opts.pretend else "Added"
        summary = f"{verb} {' and '.join(what)} ({result.tracks} tracks)"
        if result.joined:
            summary += f", {result.joined} of them to existing albums"
        if result.covers:
            summary += f"; {result.covers} covers recorded"
        ui.print_(f"{summary}. All are marked unverified.")
    else:
        ui.print_("Nothing new to add.")
    if result.known:
        ui.print_(f"{result.known} files were already in the library.")
    if result.unreadable:
        ui.print_(f"{result.unreadable} files could not be read.")
    if result.duplicates:
        ui.print_(
            "Albums that share artist and name with another album "
            f"(kept as separate entries): {len(result.duplicates)}"
        )
        for line in result.duplicates[:10]:
            ui.print_(f"  {line}")
        if len(result.duplicates) > 10:
            ui.print_(f"  ... and {len(result.duplicates) - 10} more")


def import_func(lib: Library, opts: ImportCLIOpts, args: list[str]) -> None:
    if opts.in_place:
        import_in_place_func(lib, opts, args)
        return

    config["import"].set_args(vars(opts))

    if opts.refresh:
        config["lookup_cache"]["refresh"] = True

    # Special case: --copy flag suppresses import_move (which would
    # otherwise take precedence).
    if opts.copy:
        config["import"]["move"] = False

    retry: list[str] = []
    if opts.library:
        query = args
        byte_paths = []
    else:
        query = None
        paths = args

        # The paths from the logfiles go into a separate list to allow handling
        # errors differently from user-specified paths.
        paths_from_logfiles = list(parse_logfiles(opts.from_logfiles or []))
        if opts.retry_skipped:
            if config["import"]["log"].get() is None:
                raise UserError("--retry-skipped needs import.log to be set")
            logpath = syspath(config["import"]["log"].as_filename())
            try:
                retry = unresolved_skips(logpath)
            except OSError as err:
                raise UserError(f"unreadable logfile {logpath}: {err}") from err
            if not retry and not paths:
                raise UserError("no skipped albums left to retry")
            paths_from_logfiles += retry

        if not paths and not paths_from_logfiles:
            raise UserError("no path specified")

        byte_paths = [os.fsencode(p) for p in paths]
        byte_paths_from_logfiles = [os.fsencode(p) for p in paths_from_logfiles]

        # Check the user-specified directories.
        for path in byte_paths:
            if not os.path.exists(syspath(normpath(path))):
                raise UserError(
                    f"no such file or directory: {displayable_path(path)}"
                )

        # Check the directories from the logfiles, but don't throw an error in
        # case those paths don't exist. Maybe some of those paths have already
        # been imported and moved separately, so logging a warning should
        # suffice.
        for path in byte_paths_from_logfiles:
            if not os.path.exists(syspath(normpath(path))):
                log.warning(
                    "No such file or directory: {}", displayable_path(path)
                )
                continue

            byte_paths.append(path)

        # If all paths were read from a logfile, and none of them exist, throw
        # an error
        if not byte_paths:
            raise UserError("none of the paths are importable")

    import_files(lib, byte_paths, query, [os.fsencode(p) for p in retry])


def _store_dict(
    option: optparse.Option,
    opt_str: str,
    value: str,
    parser: SubcommandsOptionParser,
) -> None:
    """Custom action callback to parse options which have ``key=value``
    pairs as values. All such pairs passed for this option are
    aggregated into a dictionary.
    """
    dest: str = option.dest  # type: ignore[assignment]
    option_values = getattr(parser.values, dest, None)

    if option_values is None:
        # This is the first supplied ``key=value`` pair of option.
        # Initialize empty dictionary and get a reference to it.
        setattr(parser.values, dest, {})
        option_values = getattr(parser.values, dest)

    try:
        key, value = value.split("=", 1)
        if not (key and value):
            raise ValueError
    except ValueError:
        raise UserError(
            f"supplied argument `{value}' is not of the form `key=value'"
        )

    option_values[key] = value


import_cmd = ui.Subcommand(
    "import", help="import new music", aliases=("imp", "im")
)
import_cmd.parser.add_option(
    "--in-place",
    dest="in_place",
    action="store_true",
    help=(
        "add the files where they are, without changing, copying or moving "
        "any file and without lookups; missing tags are inferred from names "
        "(database only) and everything is marked unverified"
    ),
)
import_cmd.parser.add_option(
    "-c",
    "--copy",
    action="store_true",
    default=None,
    help="copy tracks into library directory (default)",
)
import_cmd.parser.add_option(
    "-C",
    "--nocopy",
    action="store_false",
    dest="copy",
    help="don't copy tracks (opposite of -c). Use -M to also disable moving",
)
import_cmd.parser.add_option(
    "-m",
    "--move",
    action="store_true",
    dest="move",
    help="move tracks into the library (overrides -c)",
)
import_cmd.parser.add_option(
    "-M",
    "--nomove",
    action="store_false",
    dest="move",
    help="don't move tracks into the library (overrides -m)",
)
import_cmd.parser.add_option(
    "-w",
    "--write",
    action="store_true",
    default=None,
    help="write new metadata to files' tags (default)",
)
import_cmd.parser.add_option(
    "-W",
    "--nowrite",
    action="store_false",
    dest="write",
    help="don't write metadata (opposite of -w)",
)
import_cmd.parser.add_option(
    "-a",
    "--autotag",
    action="store_true",
    dest="autotag",
    help="infer tags for imported files (default)",
)
import_cmd.parser.add_option(
    "-A",
    "--noautotag",
    action="store_false",
    dest="autotag",
    help="don't infer tags for imported files (opposite of -a)",
)
import_cmd.parser.add_option(
    "-p",
    "--resume",
    action="store_true",
    default=None,
    help="resume importing if interrupted",
)
import_cmd.parser.add_option(
    "-P",
    "--noresume",
    action="store_false",
    dest="resume",
    help="do not try to resume importing",
)
import_cmd.parser.add_option(
    "-q",
    "--quiet",
    action="store_true",
    dest="quiet",
    help="never prompt for input: skip albums instead",
)
import_cmd.parser.add_option(
    "--quiet-fallback",
    type="string",
    dest="quiet_fallback",
    help="decision in quiet mode when no strong match: skip or asis",
)
import_cmd.parser.add_option(
    "-l",
    "--log",
    dest="log",
    help="file to log untaggable albums for later review",
)
import_cmd.parser.add_option(
    "-s",
    "--singletons",
    action="store_true",
    help="import individual tracks instead of full albums",
)
import_cmd.parser.add_option(
    "-t",
    "--timid",
    dest="timid",
    action="store_true",
    help="always confirm all actions",
)
import_cmd.parser.add_option(
    "-L",
    "--library",
    dest="library",
    action="store_true",
    help="retag items matching a query",
)
import_cmd.parser.add_option(
    "-i",
    "--incremental",
    dest="incremental",
    action="store_true",
    help="skip already-imported directories",
)
import_cmd.parser.add_option(
    "-I",
    "--noincremental",
    dest="incremental",
    action="store_false",
    help="do not skip already-imported directories",
)
import_cmd.parser.add_option(
    "-R",
    "--incremental-skip-later",
    action="store_true",
    dest="incremental_skip_later",
    help="do not record skipped files during incremental import",
)
import_cmd.parser.add_option(
    "-r",
    "--noincremental-skip-later",
    action="store_false",
    dest="incremental_skip_later",
    help="record skipped files during incremental import",
)
import_cmd.parser.add_option(
    "--from-scratch",
    dest="from_scratch",
    action="store_true",
    help="erase existing metadata before applying new metadata",
)
import_cmd.parser.add_option(
    "--flat",
    dest="flat",
    action="store_true",
    help="import an entire tree as a single album",
)
import_cmd.parser.add_option(
    "-g",
    "--group-albums",
    dest="group_albums",
    action="store_true",
    help="group tracks in a folder into separate albums",
)
import_cmd.parser.add_option(
    "--pretend",
    dest="pretend",
    action="store_true",
    help="just print the files to import",
)
import_cmd.parser.add_option(
    "-S",
    "--search-id",
    dest="search_ids",
    action="append",
    metavar="ID",
    help="restrict matching to a specific metadata backend ID",
)
import_cmd.parser.add_option(
    "--from-logfile",
    dest="from_logfiles",
    action="append",
    metavar="PATH",
    help="read skipped paths from an existing logfile",
)
import_cmd.parser.add_option(
    "--retry-skipped",
    dest="retry_skipped",
    action="store_true",
    help="re-import paths still marked skipped in the import log",
)
import_cmd.parser.add_option(
    "--refresh",
    dest="refresh",
    action="store_true",
    help="ignore cached metadata lookups and fetch fresh data",
)
import_cmd.parser.add_option(
    "--set",
    dest="set_fields",
    action="callback",
    callback=_store_dict,
    metavar="FIELD=VALUE",
    help="set the given fields to the supplied values",
)
import_cmd.func = import_func
