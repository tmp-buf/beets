from __future__ import annotations

import itertools
import os
import sys
import threading
import time
import webbrowser
from collections import Counter
from contextlib import AbstractContextManager, contextmanager
from itertools import chain
from typing import TYPE_CHECKING, Any, Literal
from weakref import WeakKeyDictionary

from beets import config, importer, logging, plugins, ui
from beets.autotag import (
    AlbumMatch,
    Proposal,
    Recommendation,
    TrackMatch,
    tag_album,
    tag_item,
)
from beets.importer import DuplicateAction, SingletonImportTask
from beets.library import Album
from beets.util import PromptChoice, displayable_path
from beets.util.color import colorize
from beets.util.units import human_bytes, human_seconds_short

from .display import show_change

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    import confuse

    from beets.autotag import Source
    from beets.importer import ImportSession, ImportTask
    from beets.library import AlbumOrItem, Item
    from beets.util import PathBytes
    from beets.util.color import ColorName

# Global logger.
log = logging.getLogger("beets")


class StatusLine:
    """A one-line spinner shown on a tty while a lookup runs and no prompt
    is on screen, so a slow metadata source doesn't look like a hang.
    """

    FRAMES = "\u280b\u2819\u2839\u2838\u283c\u2834\u2826\u2827\u2807\u280f"
    DELAY = 0.3  # Don't flicker for fast lookups.

    def __init__(self) -> None:
        self.enabled = sys.stdout.isatty()
        self.lock = threading.Lock()
        self.msg: str | None = None
        self.since = 0.0
        self.prompting = False
        self.shown = False
        self.thread: threading.Thread | None = None

    def _loop(self) -> None:
        for frame in itertools.cycle(self.FRAMES):
            with self.lock:
                if (
                    self.msg
                    and not self.prompting
                    and time.monotonic() - self.since > self.DELAY
                ):
                    line = f"{frame} {self.msg}"[: ui.term_width() - 1]
                    sys.stdout.write(f"\r\x1b[2K{colorize('text_faint', line)}")
                    sys.stdout.flush()
                    self.shown = True
            time.sleep(0.1)

    def _clear(self) -> None:
        # Caller holds the lock.
        if self.shown:
            sys.stdout.write("\r\x1b[2K")
            sys.stdout.flush()
            self.shown = False

    @contextmanager
    def busy(self, msg: str) -> Iterator[None]:
        if not self.enabled:
            yield
            return
        if self.thread is None:
            self.thread = threading.Thread(target=self._loop, daemon=True)
            self.thread.start()
        with self.lock:
            self.msg, self.since = msg, time.monotonic()
        try:
            yield
        finally:
            with self.lock:
                self.msg = None
                self._clear()

    @contextmanager
    def prompt(self) -> Iterator[None]:
        with self.lock:
            self.prompting = True
            self._clear()
        try:
            yield
        finally:
            with self.lock:
                self.prompting = False


class TerminalImportSession(importer.ImportSession):
    """An import session that runs in a terminal."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.status = StatusLine()
        self.tally: Counter[str] = Counter()
        self.skipped_paths: list[str] = []
        # Weak, so that finished tasks are not kept in memory.
        self._counted_as: WeakKeyDictionary[ImportTask, str] = (
            WeakKeyDictionary()
        )
        self.done = 0
        self.total: int | None = None

    def lookup_status(self, task: ImportTask) -> AbstractContextManager[None]:
        name = os.path.basename(task.paths[-1]) if task.paths else b""
        return self.status.busy(f"Looking up {displayable_path(name)}\u2026")

    def _count_tasks(self) -> None:
        """Count pending album/track tasks for the progress header."""
        from beets.importer.tasks import ImportTaskFactory

        total = 0
        for toppath in self.paths or []:
            for dirs, paths in ImportTaskFactory(toppath, self).paths():
                if self.config["singletons"]:
                    total += sum(
                        not self.already_imported(toppath, [p]) for p in paths
                    )
                elif not self.already_imported(toppath, dirs):
                    total += 1
        self.total = total

    def set_config(self, config: confuse.ConfigView) -> None:
        super().set_config(config)
        # Count in the background so the first lookup isn't delayed.
        if self.query is None:
            threading.Thread(target=self._count_tasks, daemon=True).start()

    def progress(self) -> str:
        """Return a `[n/total]` header for the next task."""
        self.done += 1
        total = "\u2026" if self.total is None else max(self.total, self.done)
        return colorize("text_faint", f"[{self.done}/{total}]")

    def choose_match(self, task: ImportTask) -> AlbumMatch | importer.Action:
        with self.status.prompt():
            return self._choose_match(task)

    def choose_item(
        self, task: SingletonImportTask
    ) -> TrackMatch | importer.Action:
        with self.status.prompt():
            return self._choose_item(task)

    def log_choice(self, task: ImportTask, duplicate: bool = False) -> None:
        super().log_choice(task, duplicate)
        if duplicate:
            self.tally["duplicates"] += 1
            # Skipping replaces the choice, so undo what was counted for it.
            counted = self._counted_as.pop(task, None)
            if task.skip and counted:
                self.tally[counted] -= 1
        elif task.choice_flag in (
            importer.Action.APPLY,
            importer.Action.RETAG,
            importer.Action.ASIS,
        ):
            asis = task.choice_flag is importer.Action.ASIS
            self._counted_as[task] = "as-is" if asis else "imported"
            self.tally[self._counted_as[task]] += 1
        if task.skip:
            self.tally["skipped"] += 1
            self.skipped_paths.append(displayable_path(task.paths, "; "))

    def run(self) -> None:
        start = time.monotonic()
        super().run()
        self.print_summary(time.monotonic() - start)

    def print_summary(self, elapsed: float) -> None:
        if not +self.tally:
            return
        ui.print_()
        ui.print_(colorize("text_faint", "\u2500" * min(ui.term_width(), 60)))
        rows: list[tuple[str, str, ColorName]] = [
            ("imported", "Imported", "text_success"),
            ("as-is", "As-is", "text_highlight_minor"),
            ("skipped", "Skipped", "text_warning"),
            ("duplicates", "Duplicates", "text_highlight_minor"),
        ]
        parts = [
            colorize(color, f"{label} {self.tally[key]}")
            for key, label, color in rows
            if self.tally[key]
        ]
        parts.append(f"Elapsed {human_seconds_short(elapsed)}")
        ui.print_("  ".join(parts))
        for path in self.skipped_paths:
            ui.print_(colorize("text_faint", f"  skipped: {path}"))
        if self.skipped_paths and config["import"]["log"].get() is not None:
            ui.print_("Retry them with: beet import --retry-skipped")

    def _choose_match(self, task: ImportTask) -> AlbumMatch | importer.Action:
        """Given an initial autotagging of items, go through an interactive
        dance with the user to ask for a choice of metadata. Returns an
        AlbumMatch object, ASIS, or SKIP.
        """
        # Show what we're tagging.
        ui.print_()

        path_str0 = displayable_path(task.paths, "\n")
        path_str = colorize("import_path", path_str0)
        items_str0 = f"({len(task.items)} items)"
        items_str = colorize("import_path_items", items_str0)
        ui.print_(" ".join([self.progress(), path_str, items_str]))

        # Let plugins display info or prompt the user before we go through the
        # process of selecting candidate.
        results = plugins.send(
            "import_task_before_choice", session=self, task=task
        )
        actions = [action for action in results if action]

        if len(actions) == 1:
            return actions[0]
        if len(actions) > 1:
            raise plugins.PluginConflictError(
                "Only one handler for `import_task_before_choice` may return "
                "an action."
            )

        # Take immediate action if appropriate.
        # TODO: introduce beets.autotag.Candidates to remove these assertions
        assert task.rec is not None
        assert task.candidates is not None
        action = _summary_judgment(task.rec)
        task.skip_auto = action == importer.Action.SKIP
        if action == importer.Action.APPLY:
            match = task.candidates[0]
            # TODO: introduce AlbumImportTask to remove this assertion
            assert isinstance(match, AlbumMatch)
            show_change(match, task.source)
            return match
        if action is not None:
            return action

        # Loop until we have a choice.
        while True:
            # Ask for a choice from the user. The result of
            # `choose_candidate` may be an `importer.Action`, an
            # `AlbumMatch` object for a specific selection, or a
            # `PromptChoice`.
            choices = self._get_choices(task)
            choice = choose_candidate(
                # TODO: introduce AlbumImportTask to remove this ignore
                task.candidates,  # type: ignore[arg-type]
                task.rec,
                task.source,
                task,
                choices=choices,
            )

            # We have a specific match selection.
            # or, basic choices that require no more action here.
            if isinstance(choice, AlbumMatch) or (
                isinstance(choice, importer.Action)
                and choice
                in (
                    importer.Action.SKIP,
                    importer.Action.ASIS,
                    importer.Action.RESCAN,
                )
            ):
                # Pass selection to main control flow.
                return choice

            # Plugin-provided choices. We invoke the associated callback
            # function.
            if isinstance(choice, PromptChoice) and choice.callback:
                post_choice = choice.callback(self, task)
                if isinstance(post_choice, importer.Action):
                    return post_choice
                if isinstance(post_choice, Proposal):
                    task.candidates = post_choice.candidates
                    task.rec = post_choice.recommendation
            else:
                # We have a candidate! Finish tagging. Here, choice is an
                # AlbumMatch object.
                assert isinstance(choice, AlbumMatch)
                return choice

    def _choose_item(
        self, task: SingletonImportTask
    ) -> TrackMatch | importer.Action:
        """Ask the user for a choice about tagging a single item. Returns
        either an action constant or a TrackMatch object.
        """
        ui.print_()
        ui.print_(self.progress(), displayable_path(task.item.path))

        # Take immediate action if appropriate.
        # TODO: introduce beets.autotag.Candidates to remove these assertions
        assert task.rec is not None
        assert task.candidates is not None
        action = _summary_judgment(task.rec)
        task.skip_auto = action == importer.Action.SKIP
        if action == importer.Action.APPLY:
            match = task.candidates[0]
            # TODO: introduce AlbumImportTask to remove this assertion
            assert isinstance(match, TrackMatch)
            show_change(match, task.source)
            return match
        if action is not None:
            return action

        while True:
            # Ask for a choice.
            choices = self._get_choices(task)
            choice = choose_candidate(
                # TODO: introduce AlbumImportTask to remove this ignore
                task.candidates,  # type: ignore[arg-type]
                task.rec,
                task.source,
                task,
                choices=choices,
            )

            # We have a specific match selection.
            # or, basic choices that require no more action here.
            if isinstance(choice, TrackMatch) or (
                isinstance(choice, importer.Action)
                and choice in (importer.Action.SKIP, importer.Action.ASIS)
            ):
                # Pass selection to main control flow.
                return choice

            # Plugin-provided choices. We invoke the associated callback
            # function.
            if isinstance(choice, PromptChoice) and choice.callback:
                post_choice = choice.callback(self, task)
                if isinstance(post_choice, importer.Action):
                    return post_choice
                if isinstance(post_choice, Proposal):
                    task.candidates = post_choice.candidates
                    task.rec = post_choice.recommendation

    def _report_item_summary(
        self,
        prefix: Literal["Old", "New"],
        items: list[Item],
        is_album: bool,
        other_bitrate: float | None = None,
    ) -> None:
        summary = summarize_items(items, not is_album)
        if other_bitrate is not None and items:
            # Green for the side with the better average bitrate.
            rate = _avg_bitrate(items)
            if rate != other_bitrate:
                better = rate > other_bitrate
                summary = colorize(
                    "text_success" if better else "text_warning", summary
                )
        ui.print_(f"{prefix}: {summary}")
        if dirs := sorted({os.path.dirname(i.path) for i in items}):
            ui.print_(
                colorize("text_faint", f"     {displayable_path(dirs, '; ')}")
            )
        if self.config["duplicate_verbose_prompt"].get(bool):
            for dup in items:
                print(f"  {dup}")

    def _get_duplicate_action_from_user(
        self, task: importer.ImportTask, found_duplicates: list[AlbumOrItem]
    ) -> str:
        """Decide what to do when a new album or item seems similar to one
        that's already in the library.
        """
        is_album = task.is_album
        log.warning("This {.source.type} is already in the library!", task)

        if config["import"]["quiet"]:
            # In quiet mode, don't prompt -- just skip.
            log.info("Skipping.")
            return "s"
        # Print some detail about the existing and new items so the
        # user can make an informed decision.
        new_items = task.imported_items()
        new_rate = _avg_bitrate(new_items) if new_items else None
        old_rates = []
        for duplicate in found_duplicates:
            old_items = (
                list(duplicate.items())
                if isinstance(duplicate, Album)
                else [duplicate]
            )
            if old_items:
                old_rates.append(_avg_bitrate(old_items))
            self._report_item_summary("Old", old_items, is_album, new_rate)

        self._report_item_summary(
            "New", new_items, is_album, max(old_rates) if old_rates else None
        )

        return ui.input_options(DuplicateAction.strict_options())

    def get_duplicate_action(
        self, task: importer.ImportTask, found_duplicates: list[AlbumOrItem]
    ) -> DuplicateAction:
        action = super().get_duplicate_action(task, found_duplicates)
        if action is DuplicateAction.ASK:
            with self.status.prompt():
                return DuplicateAction(
                    self._get_duplicate_action_from_user(task, found_duplicates)
                )  # type: ignore[call-arg]

        return action

    def should_resume(self, path: PathBytes) -> bool:
        return ui.input_yn(
            f"Import of the directory:\n{displayable_path(path)}\n"
            "was interrupted. Resume (Y/n)?"
        )

    def _get_choices(self, task: ImportTask) -> list[PromptChoice]:
        """Get the list of prompt choices that should be presented to the
        user. This consists of both built-in choices and ones provided by
        plugins.

        The `before_choose_candidate` event is sent to the plugins, with
        session and task as its parameters. Plugins are responsible for
        checking the right conditions and returning a list of `PromptChoice`s,
        which is flattened and checked for conflicts.

        If two or more choices have the same short letter, a warning is
        emitted and all but one choices are discarded, giving preference
        to the default importer choices.

        Returns a list of `PromptChoice`s.
        """
        # Standard, built-in choices.
        choices = [
            PromptChoice("s", "Skip", lambda s, t: importer.Action.SKIP),
            PromptChoice("u", "Use as-is", lambda s, t: importer.Action.ASIS),
        ]
        if task.is_album:
            choices += [
                PromptChoice(
                    "t", "as Tracks", lambda s, t: importer.Action.TRACKS
                ),
                PromptChoice(
                    "g", "Group albums", lambda s, t: importer.Action.ALBUMS
                ),
            ]
            # Withheld for "Group albums" output: grouped by tag, not by
            # directory, so there's nothing for a rescan to reconstruct.
            if task.toppath and not task.is_grouped:
                choices.append(
                    PromptChoice(
                        "r",
                        "Rescan directory",
                        lambda s, t: importer.Action.RESCAN,
                    )
                )
        choices += [
            # TODO: introduce beets.autotag.Candidates to remove these ignores
            #  context: Candidates is a Sequence which will be updated in place
            #  by manual_search and manual_id, with return types as None.
            PromptChoice("e", "Enter search", manual_search),  # type: ignore[arg-type]
            PromptChoice("i", "enter Id", manual_id),  # type: ignore[arg-type]
            PromptChoice("b", "aBort", abort_action),
        ]

        # Send the before_choose_candidate event and flatten list.
        extra_choices = list(
            chain(
                *plugins.send(
                    "before_choose_candidate", session=self, task=task
                )
            )
        )

        # Add a "dummy" choice for the other baked-in option, for
        # duplicate checking.
        all_choices = [
            PromptChoice("a", "Apply", lambda s, t: importer.Action.APPLY),
            *choices,
            *extra_choices,
        ]

        # Check for conflicts.
        short_letters = [c.short for c in all_choices]
        if len(short_letters) != len(set(short_letters)):
            # Duplicate short letter has been found.
            duplicates = [
                i for i, count in Counter(short_letters).items() if count > 1
            ]
            for short in duplicates:
                # Keep the first of the choices, removing the rest.
                dup_choices = [c for c in all_choices if c.short == short]
                for c in dup_choices[1:]:
                    log.warning(
                        "Prompt choice '{0.long}' removed due to conflict "
                        "with '{1[0].long}' (short letter: '{0.short}')",
                        c,
                        dup_choices,
                    )
                    extra_choices.remove(c)

        return choices + extra_choices


def _avg_bitrate(items: Sequence[Item]) -> float:
    return sum(item.bitrate for item in items) / len(items)


def summarize_items(items: Sequence[Item], singleton: bool) -> str:
    """Produces a brief summary line describing a set of items. Used for
    manually resolving duplicates during import.

    `items` is a list of `Item` objects. `singleton` indicates whether
    this is an album or single-item import (if the latter, them `items`
    should only have one element).
    """
    summary_parts = []
    if not singleton:
        summary_parts.append(f"{len(items)} items")

    format_counts: dict[str, int] = {}
    for item in items:
        format_counts[item.format] = format_counts.get(item.format, 0) + 1
    if len(format_counts) == 1:
        # A single format.
        summary_parts.append(items[0].format)
    else:
        # Enumerate all the formats by decreasing frequencies:
        for fmt, count in sorted(
            format_counts.items(),
            key=lambda fmt_and_count: (-fmt_and_count[1], fmt_and_count[0]),
        ):
            summary_parts.append(f"{fmt} {count}")

    if items:
        average_bitrate = sum([item.bitrate for item in items]) / len(items)
        total_duration = sum([item.length for item in items])
        total_filesize = sum([item.filesize for item in items])
        summary_parts.append(f"{int(average_bitrate / 1000)}kbps")
        if items[0].format == "FLAC":
            sample_bits = (
                f"{round(int(items[0].samplerate) / 1000, 1)}kHz"
                f"/{items[0].bitdepth} bit"
            )
            summary_parts.append(sample_bits)
        summary_parts.append(human_seconds_short(total_duration))
        summary_parts.append(human_bytes(total_filesize))

    return ", ".join(summary_parts)


def _summary_judgment(rec: Recommendation) -> importer.Action | None:
    """Determines whether a decision should be made without even asking
    the user. This occurs in quiet mode and when an action is chosen for
    NONE recommendations. Return None if the user should be queried.
    Otherwise, returns an action. May also print to the console if a
    summary judgment is made.
    """

    action: importer.Action | None
    if config["import"]["quiet"]:
        if rec == Recommendation.strong:
            return importer.Action.APPLY
        action = config["import"]["quiet_fallback"].as_choice(
            {"skip": importer.Action.SKIP, "asis": importer.Action.ASIS}
        )
    elif config["import"]["timid"]:
        return None
    elif rec == Recommendation.none:
        action = config["import"]["none_rec_action"].as_choice(
            {
                "skip": importer.Action.SKIP,
                "asis": importer.Action.ASIS,
                "ask": None,
            }
        )
    else:
        return None

    if action == importer.Action.SKIP:
        ui.print_("Skipping.")
    elif action == importer.Action.ASIS:
        ui.print_("Importing as-is.")
    return action


def choose_candidate(
    candidates: Sequence[AlbumMatch | TrackMatch],
    rec: Recommendation,
    source: Source,
    task: ImportTask,
    choices: list[PromptChoice] = [],
) -> AlbumMatch | TrackMatch | PromptChoice:
    """Ask the user for a selection of which candidate to use.

    Applies to both full albums and singletons (tracks). Candidates are either
    AlbumMatch or TrackMatch objects.

    `rec` is the autotagging recommendation for the candidates.
    `source` is the Source object describing the item or album being imported.
    `task` has its `selected_match` set to the candidate on screen while the
    user is prompted (None at the candidate list), so `PromptChoice`
    callbacks can act on it.
    `choices` is a list of `PromptChoice`s to be used in each prompt.

    Returns one of the following:
    * the result of the choice, which may be SKIP or ASIS
    * a candidate (an AlbumMatch/TrackMatch object)
    * a chosen `PromptChoice` from `choices`
    """
    # Build helper variables for the prompt choices.
    choice_opts = tuple(c.long for c in choices)
    choice_actions = {c.short: c for c in choices}
    task.selected_match = None

    # Zero candidates.
    sel: str | int
    if not candidates:
        if source.type == "track":
            ui.print_("No matching recordings found.")
        else:
            ui.print_(
                f"No matching release found for {len(source.items)} tracks."
            )
            ui.print_(
                "For help, see: "
                "https://beets.readthedocs.org/en/latest/faq.html#nomatch"
            )
        sel = ui.input_options(choice_opts)
        if sel in choice_actions:
            return choice_actions[sel]
        assert False

    # Is the change good enough?
    bypass_candidates = False
    if rec != Recommendation.none:
        match = candidates[0]
        bypass_candidates = True

    while True:
        # Display and choose from candidates.
        require = rec <= Recommendation.low

        if not bypass_candidates:
            task.selected_match = None
            # Display list of candidates.
            ui.print_("")
            ui.print_(f'Finding tags for {source.type} "{source.desc}".')

            ui.print_("  Candidates:")
            for i, match in enumerate(candidates):
                # Index, metadata, and distance.
                dist_color = match.distance.color
                line_parts = [
                    colorize(dist_color, f"{i + 1}."),
                    match.distance.string,
                    source_badge(match.info.data_source),
                    colorize(
                        dist_color if i == 0 else "text_highlight_minor",
                        f"{match.info.artist} - {match.info.name}",
                    ),
                ]
                if isinstance(match, AlbumMatch):
                    line_parts.append(track_count(match))
                ui.print_(f"  {' '.join(line_parts)}")

                # Penalties.
                if penalty_keys := match.distance.generic_penalty_keys:
                    if len(penalty_keys) > 3:
                        penalty_keys = [*penalty_keys[:3], "..."]
                    penalty_text = colorize(
                        "changed", f"\u2260 {', '.join(penalty_keys)}"
                    )
                    ui.print_(f"{' ' * 13}{penalty_text}")

                # Disambiguation
                if disambig := match.disambig_string:
                    ui.print_(f"{' ' * 13}{disambig}")

            # Ask the user for a choice.
            sel = ui.input_options(choice_opts, numrange=(1, len(candidates)))
            if isinstance(sel, int):  # Numerical selection.
                match = candidates[sel - 1]
                if sel != 1:
                    # When choosing anything but the first match,
                    # disable the default action.
                    require = True
            elif sel == "m":
                pass
            elif sel in choice_actions:
                return choice_actions[sel]
        bypass_candidates = False

        # Show what we're about to do.
        show_change(match, source)
        task.selected_match = match

        # Exact match => tag automatically if we're not in timid mode.
        if rec == Recommendation.strong and not config["import"]["timid"]:
            return match

        # Ask for confirmation.
        default = config["import"]["default_action"].as_choice(
            {"apply": "a", "skip": "s", "asis": "u", "none": None}
        )
        if default is None:
            require = True
        # Bell ring when user interaction is needed.
        if config["import"]["bell"]:
            ui.print_("\a", end="")
        while True:
            detail = config["import"]["detail"].get(bool)
            url = match.info.data_url
            extra_opts = ["uneXpand" if detail else "eXpand"]
            if url:
                extra_opts.append("open in Web")
            sel = ui.input_options(
                ("Apply", "More candidates", *choice_opts, *extra_opts),
                require=require,
                default=default,
            )
            if sel == "x":
                # Toggle unchanged-track detail for the rest of the session.
                config["import"]["detail"] = not detail
                show_change(match, source)
            elif sel == "w" and url:
                webbrowser.open(url)
            else:
                break
        if sel == "a":
            return match
        if sel in choice_actions:
            return choice_actions[sel]


SOURCE_BADGES = {"MusicBrainz": "MB"}


def source_badge(data_source: str | None) -> str:
    """Short `[MB]`-style tag naming the metadata source of a candidate."""
    name = SOURCE_BADGES.get(data_source or "", data_source or "?")
    return colorize("text_faint", f"[{name}]")


def track_count(match: AlbumMatch) -> str:
    """`12/12 tracks`, plus missing/unmatched counts when they differ."""
    total = len(match.info.tracks)
    text = f"{total - len(match.extra_tracks)}/{total} tracks"
    notes = []
    if match.extra_tracks:
        notes.append(f"{len(match.extra_tracks)} missing")
    if match.extra_items:
        notes.append(f"{len(match.extra_items)} unmatched")
    if not notes:
        return colorize("text_faint", text)
    return colorize("text_warning", " \u00b7 ".join([text, *notes]))


def manual_search(session: ImportSession, task: ImportTask) -> Proposal:
    """Get a new `Proposal` using manual search criteria.

    Input either an artist and album (for full albums) or artist and
    track name (for singletons) for manual search.
    """
    artist = ui.input_("Artist:", default=task.source.artist).strip()
    name = ui.input_(
        f"{task.source.type.capitalize()}:", default=task.source.name
    ).strip()

    method = tag_item if isinstance(task, SingletonImportTask) else tag_album
    return method(task.source, artist, name)


def manual_id(session: ImportSession, task: ImportTask) -> Proposal:
    """Get a new `Proposal` using a manually-entered ID.

    Input an ID, either for an album ("release") or a track ("recording").
    """
    prompt = f"Enter {task.source.type} ID:"
    search_id = ui.input_(prompt).strip()

    method = tag_item if isinstance(task, SingletonImportTask) else tag_album
    return method(task.source, search_ids=search_id.split())


def abort_action(session: ImportSession, task: ImportTask) -> None:
    """A prompt choice callback that aborts the importer."""
    raise importer.ImportAbortError()
