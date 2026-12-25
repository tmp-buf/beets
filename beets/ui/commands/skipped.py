"""The 'skipped' command: review albums and tracks the importer skipped."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from beets import config, importer, logging, plugins, ui
from beets.exceptions import UserError
from beets.importer import skipstore
from beets.importer.skipstore import SkipEntry, SkipStore, overlaps
from beets.importer.tasks import ImportTaskFactory
from beets.util import displayable_path, normpath, syspath
from beets.util.color import colorize

from .import_ import open_import_log, unresolved_skip_verbs
from .import_.session import TerminalImportSession, source_badge, track_count

if TYPE_CHECKING:
    from collections.abc import Iterator

    from beets.autotag import AlbumMatch, Proposal, Source, TrackMatch
    from beets.importer import ImportTask
    from beets.library import Library
    from beets.util.color import ColorName

# Global logger.
log = logging.getLogger("beets")

MODES = ("accept", "review", "forget", "scan", "refresh")


class SkippedCLIOpts(Protocol):
    above: float | None
    accept: float | None
    review: bool
    forget: bool
    scan: bool
    refresh: bool
    pretend: bool
    yes: bool


def percent(match: AlbumMatch | TrackMatch) -> float:
    """Return the similarity of `match` in percent."""
    return (1 - float(match.distance)) * 100


@dataclass
class View:
    """A saved skip together with its current state and scores."""

    entry: SkipEntry
    status: str  # "ok" or "stale"
    source: Source
    proposal: Proposal | None

    @property
    def best(self) -> AlbumMatch | TrackMatch | None:
        if self.proposal and self.proposal.candidates:
            return self.proposal.candidates[0]
        return None

    @property
    def score(self) -> float | None:
        return None if self.best is None else percent(self.best)

    @property
    def acceptable(self) -> bool:
        """Whether the best match may be imported without a look: nothing is
        missing or left over.
        """
        best = self.best
        if best is None or self.status != "ok":
            return False
        if self.entry.reason == "duplicate":
            return False
        return not (
            getattr(best, "extra_items", None)
            or getattr(best, "extra_tracks", None)
        )


def _source_of(entry: SkipEntry, items: list[Any]) -> Source:
    from beets.autotag import Source

    if entry.singleton:
        return Source.from_item(items[0])
    return Source.from_items(items)


def load_views(store: SkipStore, paths: list[bytes]) -> list[View]:
    """Return the entries under `paths` (all if empty), best score first.

    Entries whose files are all gone are not shown, and are removed from the
    store unless their parent folder is gone as well.
    """
    entries, bad = store.load()
    if bad:
        ui.print_(
            colorize(
                "text_warning",
                f"Ignoring {bad} unreadable entries in {store.path}.",
            )
        )
    views: list[View] = []
    gone: list[str] = []
    for entry in entries:
        if paths and not any(
            overlaps(p, q) for p in entry.paths for q in paths
        ):
            continue
        status = entry.status()
        if status == "gone":
            # With the parent folder gone too, a drive may just be unmounted.
            if any(
                os.path.isdir(syspath(os.path.dirname(p)))
                or os.path.isdir(syspath(os.path.dirname(os.path.dirname(p))))
                for p in entry.paths
            ):
                gone.append(entry.key)
            continue
        try:
            items = entry.load_items()
            proposal = entry.rescore(items) if status == "ok" else None
            views.append(
                View(entry, status, _source_of(entry, items), proposal)
            )
        except Exception as exc:
            # Keep it: the cause may be a plugin or a setting, not the entry.
            log.warning(
                "skipped entry {} unusable, left as it is: {}",
                displayable_path(entry.paths, "; "),
                exc,
            )
    if gone:
        store.delete(gone)
    views.sort(key=lambda v: (v.score is None, -(v.score or 0)))
    return views


def _guess(match: AlbumMatch | TrackMatch) -> str:
    info = match.info
    if hasattr(match, "mapping"):
        text = f"{info.artist} - {info.album}"
        if info.year:
            text += f" ({info.year})"
    else:
        text = f"{info.artist} - {info.title}"
    return text


def format_view(view: View) -> list[str]:
    """Return the lines that describe `view`."""
    entry, best = view.entry, view.best
    where = displayable_path(entry.paths, "; ")
    now = view.source.desc
    if view.status == "stale":
        head = colorize("text_warning", "stale ")
        guess = colorize("text_faint", "files changed; use --refresh")
    elif best is None:
        head = colorize("text_faint", "  --  ")
        guess = colorize("text_faint", "no candidates saved")
    else:
        score = percent(best)
        color: ColorName = (
            "text_success"
            if score >= 90
            else "text_warning"
            if score >= 70
            else "text_error"
        )
        head = colorize(color, f"{score:5.1f}%")
        guess = f"{_guess(best)} {source_badge(best.info.data_source)}"
        if hasattr(best, "mapping"):
            guess += f" {track_count(best)}"  # type: ignore[arg-type]
    reason = colorize("text_highlight_minor", f"{entry.reason:<13}")
    lines = [f"{head}  {reason} {now}  ->  {guess}"]
    if best is not None and view.status == "ok":
        penalties = ", ".join(f"{k} {v * 100:.0f}%" for k, v in best.distance)
        if penalties:
            lines.append(colorize("text_faint", f"        {penalties}"))
    lines.append(colorize("text_faint", f"        {where}"))
    return lines


def print_views(views: list[View]) -> None:
    for view in views:
        for line in format_view(view):
            ui.print_(line)


# ---------------------------------- Session ---------------------------------- #


class SkippedImportSession(TerminalImportSession):
    """Import session for saved skips.

    It rebuilds the skipped tasks from their files and injects the saved
    candidates, rescored with the current settings, instead of looking them
    up. Everything after that is the regular importer pipeline.
    """

    def __init__(
        self,
        lib: Library,
        loghandler: Any,
        views: list[View],
        accept: float | None = None,
        lookup_only: bool = False,
    ) -> None:
        super().__init__(lib, loghandler, [], None)
        self.views = views
        self.accept = accept
        # Reading files must not add extensions or remux them: nothing is
        # imported.
        self.lookup_only = lookup_only
        self.injectable = {
            v.entry.key: v.entry
            for v in views
            if v.status == "ok" and v.entry.candidates
        }
        self.total = len(views)

    def set_config(self, config: Any) -> None:
        # No directory walk to count: the tasks are known.
        importer.ImportSession.set_config(self, config)

    def produce_tasks(self) -> Iterator[Any]:
        for view in self.views:
            task = skipstore.build_task(view.entry, self)
            if task is None:
                log.warning(
                    "Cannot read {}", displayable_path(view.entry.paths, "; ")
                )
                continue
            yield from task.handle_created(self)

    def inject_candidates(self, task: ImportTask) -> bool:
        entry = self.injectable.get(skipstore.task_key(task))
        if entry is None:
            return False
        # Score against the files as read now, not the saved tags.
        proposal = entry.rescore(task.items)
        task.candidates, task.rec = proposal.candidates, proposal.recommendation
        return True

    def lookup(self, task: ImportTask) -> None:
        """Look `task` up as the import stage would, without importing."""
        plugins.send("import_task_start", session=self, task=task)
        task.lookup_candidates(self.config["search_ids"].as_str_seq())

    # Choosing

    def get_duplicate_action(
        self, task: ImportTask, found_duplicates: list[Any]
    ) -> importer.DuplicateAction:
        if self.accept is not None:
            # A bulk action never replaces or merges anything.
            return importer.DuplicateAction.SKIP
        return super().get_duplicate_action(task, found_duplicates)

    def _accept(self, task: ImportTask) -> Any:
        ui.print_(f"{self.progress()} {displayable_path(task.paths, '; ')}")
        best = task.candidates[0] if task.candidates else None
        assert self.accept is not None
        if (
            best is not None
            and percent(best) + 1e-9 >= self.accept
            and not getattr(best, "extra_items", None)
            and not getattr(best, "extra_tracks", None)
        ):
            ui.print_(f"  {percent(best):.1f}%  {_guess(best)}")
            return best
        ui.print_("  no longer a safe match, kept in the skipped list")
        # Not the user's choice: keep the reason the entry had.
        task.skip_auto = True
        return importer.Action.SKIP

    def choose_match(self, task: ImportTask) -> Any:
        if self.accept is not None:
            return self._accept(task)
        return super().choose_match(task)

    def choose_item(self, task: Any) -> Any:
        if self.accept is not None:
            return self._accept(task)
        return super().choose_item(task)


# --------------------------------- Subcommands ------------------------------- #


def _is_tty() -> bool:
    return bool(getattr(sys.stdin, "isatty", lambda: False)())


def _confirm(prompt: str, opts: SkippedCLIOpts, again: str) -> bool:
    """Ask for a go-ahead; never block without a terminal."""
    if opts.yes:
        return True
    if not _is_tty():
        ui.print_(f"Not a terminal. Run again with {again} to go ahead.")
        return False
    return ui.input_yn(prompt)


def _run_session(
    lib: Library,
    views: list[View],
    accept: float | None = None,
    review: bool = False,
) -> None:
    import_cfg = config["import"]
    import_cfg["resume"] = False
    import_cfg["group_albums"] = False
    if accept is not None:
        import_cfg["quiet"] = True
        import_cfg["timid"] = False
    elif review:
        import_cfg["quiet"] = False
        import_cfg["none_rec_action"] = "ask"
    session = SkippedImportSession(lib, open_import_log(), views, accept)
    session.run()
    plugins.send(
        "import",
        lib=lib,
        paths=[v.entry.toppath or v.entry.paths[0] for v in views],
    )


def do_accept(
    lib: Library, store: SkipStore, opts: SkippedCLIOpts, paths: list[bytes]
) -> None:
    threshold = float(opts.accept or 0)
    views = [
        v
        for v in load_views(store, paths)
        if v.acceptable and (v.score or 0) + 1e-9 >= threshold
    ]
    if not views:
        ui.print_(f"Nothing to accept at {threshold:g}% or more.")
        return
    print_views(views)
    ui.print_(f"{len(views)} to import at {threshold:g}% or more.")
    if opts.pretend:
        return
    if not _confirm(f"Import these {len(views)} (Y/n)?", opts, "--yes"):
        return
    _run_session(lib, views, accept=threshold)


def do_review(
    lib: Library, store: SkipStore, opts: SkippedCLIOpts, paths: list[bytes]
) -> None:
    views = load_views(store, paths)
    if not views:
        ui.print_("No skipped albums to review.")
        return
    if opts.pretend:
        print_views(views)
        return
    if not _is_tty():
        raise UserError("--review needs a terminal to ask you")
    _run_session(lib, views, review=True)


def do_forget(
    store: SkipStore, opts: SkippedCLIOpts, paths: list[bytes]
) -> None:
    if paths:
        count = store.delete_overlapping(paths)
    else:
        entries, bad = store.load()
        total = len(entries) + bad
        if not total:
            ui.print_("Nothing to forget.")
            return
        if not _confirm(
            f"Forget all {total} saved skips (y/N)?", opts, "--yes"
        ):
            return
        count = store.delete([e.key for e in entries])
        if bad:
            ui.print_(f"{bad} unreadable entries remain; delete {store.path}.")
    ui.print_(f"Forgot {count} skipped.")


def _lookup_and_save(
    store: SkipStore,
    session: SkippedImportSession,
    reason: str | None,
    source: str,
    task: ImportTask,
) -> SkipEntry:
    """Look `task` up and save it. `reason` is kept unless it follows from
    the candidates.
    """
    session.lookup(task)
    if reason is None or reason in skipstore.AUTO_REASONS:
        reason = skipstore.classify(task, False, True)
    entry = skipstore.entry_from_task(task, reason, source)
    store.save(entry)
    return entry


def _progress(i: int, n: int, where: str) -> None:
    ui.print_(colorize("text_faint", f"[{i}/{n}]") + f" {where}")


def _summary(entry: SkipEntry) -> str:
    n = len(entry.candidates)
    return f"  {n} candidate{'s' if n != 1 else ''} saved ({entry.reason})"


def do_scan(lib: Library, store: SkipStore, paths: list[bytes]) -> None:
    """Look up the skips of import.log that are not in the store yet."""
    if config["import"]["log"].get() is None:
        raise UserError("--scan needs import.log to be set")
    logpath = syspath(config["import"]["log"].as_filename())
    try:
        logged = unresolved_skip_verbs(logpath)
    except OSError as err:
        raise UserError(f"unreadable logfile {logpath}: {err}") from err

    known = [p for e in store.load()[0] for p in e.paths]
    todo = [
        (os.fsencode(p), verb)
        for p, verb in logged.items()
        if os.path.isdir(syspath(p))
        and not any(overlaps(os.fsencode(p), k) for k in known)
        and (not paths or any(overlaps(os.fsencode(p), q) for q in paths))
    ]
    if not todo:
        ui.print_("Nothing to scan: every skip in the log is saved already.")
        return

    config["import"]["incremental"] = False
    config["import"]["singletons"] = False
    session = SkippedImportSession(lib, None, [], lookup_only=True)
    session.set_config(config["import"])
    done = 0
    try:
        for i, (path, verb) in enumerate(todo, 1):
            _progress(i, len(todo), displayable_path(path))
            factory = ImportTaskFactory(path, session)
            for dirs, files in factory.paths():
                task = factory.album(files, dirs)
                if task is None:
                    continue
                # Pruning stops at the directory the user imported from.
                task.toppath = os.path.dirname(path)
                try:
                    entry = _lookup_and_save(
                        store,
                        session,
                        "duplicate" if verb == "duplicate-skip" else None,
                        "log",
                        task,
                    )
                except Exception as exc:
                    ui.print_(colorize("text_warning", f"  failed: {exc}"))
                    continue
                ui.print_(colorize("text_faint", _summary(entry)))
            done += 1
    except KeyboardInterrupt:
        ui.print_()
        ui.print_(
            f"Interrupted after {done} of {len(todo)}. "
            "Run --scan again to continue."
        )
        return
    ui.print_(f"Scanned {done} skipped. List them with: beet skipped")


def do_refresh(
    lib: Library, store: SkipStore, opts: SkippedCLIOpts, paths: list[bytes]
) -> None:
    """Look the saved skips up again."""
    if config["lookup_cache"].exists():
        config["lookup_cache"]["refresh"] = True
    views = load_views(store, paths)
    if not views:
        ui.print_("No skipped albums to refresh.")
        return
    config["import"]["incremental"] = False
    session = SkippedImportSession(lib, None, [], lookup_only=True)
    session.set_config(config["import"])
    done = 0
    try:
        for i, view in enumerate(views, 1):
            where = displayable_path(view.entry.paths, "; ")
            _progress(i, len(views), where)
            task = skipstore.build_task(view.entry, session)
            if task is None:
                ui.print_(colorize("text_warning", "  cannot read the files"))
                continue
            try:
                entry = _lookup_and_save(
                    store, session, view.entry.reason, view.entry.source, task
                )
            except Exception as exc:
                ui.print_(colorize("text_warning", f"  failed: {exc}"))
                continue
            ui.print_(colorize("text_faint", _summary(entry)))
            done += 1
    except KeyboardInterrupt:
        ui.print_()
        ui.print_(f"Interrupted after {done} of {len(views)}.")
        return
    ui.print_(f"Refreshed {done} skipped.")


def skipped_func(lib: Library, opts: SkippedCLIOpts, args: list[str]) -> None:
    chosen = [m for m in MODES if getattr(opts, m)]
    if len(chosen) > 1:
        raise UserError("choose one of " + ", ".join(f"--{m}" for m in MODES))
    if opts.accept is not None and not 0 <= opts.accept <= 100:
        raise UserError("--accept takes a percentage from 0 to 100")

    paths = [normpath(os.fsencode(a)) for a in args]
    store = SkipStore()

    if opts.accept is not None:
        do_accept(lib, store, opts, paths)
    elif opts.review:
        do_review(lib, store, opts, paths)
    elif opts.forget:
        do_forget(store, opts, paths)
    elif opts.scan:
        do_scan(lib, store, paths)
    elif opts.refresh:
        do_refresh(lib, store, opts, paths)
    else:
        views = load_views(store, paths)
        if opts.above is not None:
            views = [
                v
                for v in views
                if v.score is not None and v.score + 1e-9 >= opts.above
            ]
        if not views:
            ui.print_("No skipped albums saved.")
            return
        print_views(views)
        ui.print_(f"{len(views)} skipped.")


skipped_cmd = ui.Subcommand(
    "skipped", help="review albums and tracks the importer skipped"
)
skipped_cmd.parser.usage = "%prog [options] [PATH...]"
skipped_cmd.parser.add_option(
    "--above",
    type="float",
    metavar="N",
    help="only list skips whose best match is at least N percent",
)
skipped_cmd.parser.add_option(
    "--accept",
    type="float",
    metavar="N",
    help="import all skips whose best match is at least N percent, "
    "after one confirmation",
)
skipped_cmd.parser.add_option(
    "--review",
    action="store_true",
    help="go through the skips one by one with the import prompt",
)
skipped_cmd.parser.add_option(
    "--forget", action="store_true", help="drop saved skips (default: all)"
)
skipped_cmd.parser.add_option(
    "--scan",
    action="store_true",
    help="look up unresolved skips of import.log that are not saved yet",
)
skipped_cmd.parser.add_option(
    "--refresh", action="store_true", help="look the saved skips up again"
)
skipped_cmd.parser.add_option(
    "-p",
    "--pretend",
    action="store_true",
    help="with --accept or --review: only list what would be done",
)
skipped_cmd.parser.add_option(
    "-y", "--yes", action="store_true", help="don't ask for confirmation"
)
skipped_cmd.func = skipped_func
