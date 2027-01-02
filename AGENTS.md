# AGENTS.md

Guide for AI coding agents working in this customized Beets repository.

---

## 1. Repository & Branch Workflow

- **Remotes**: `origin` is upstream (`https://github.com/beetbox/beets.git`, fetch only); `fork` is `https://github.com/tmp-buf/beets.git` and the default push target (`remote.pushDefault = fork`).
- **Branch layout**:
  - `master`: Clean mirror of `origin/master`. **Never commit custom work directly to `master`.**
  - `perf-and-matching`: Active custom branch containing performance optimizations and bulk-import matching improvements, organized into logical commits.
- **Pulling upstream Beets upgrades**:
  ```bash
  git fetch origin
  git checkout master && git pull --ff-only
  git checkout perf-and-matching && git rebase master
  git push fork master && git push --force-with-lease fork perf-and-matching
  ```
  (Or `git merge master` and a plain push if you prefer not to rewrite published commit hashes.)
- Keep new commits focused and atomic by subsystem (CLI, core/templates, dbcore/library, importer, network/MB, autotag/matching, tests) so future rebases onto upstream remain clean.

---

## 2. Development Environment & Verification Commands

The repository uses `uv` with a local virtualenv at `.venv/` (Python 3.12, `requires-python >=3.11.5,<3.16`).

### Setup / Sync
```bash
uv sync --locked
```

### Tests
Always set `BEETSDIR` to a clean temporary directory so local user configs/plugins never pollute tests:
```bash
# Full test suite (~13–14s with xdist)
BEETSDIR=/tmp/beets_test_cfg .venv/bin/pytest -p no:cov -n auto -q --ignore=test/extra/test_release.py

# Fast targeted runs
BEETSDIR=/tmp/beets_test_cfg .venv/bin/pytest -p no:cov -q test/test_performance_optimizations.py test/test_matching_improvements.py
BEETSDIR=/tmp/beets_test_cfg .venv/bin/pytest -p no:cov -q test/autotag/ test/plugins/test_musicbrainz.py test/plugins/test_fromfilename.py
```

**Test suite notes:**
- `test/plugins/test_autobpm.py` fails at collection unless the `autobpm` extra (`librosa`) is installed.
- `test/extra/test_release.py::test_convert_rst_to_md` requires pre-built Sphinx HTML (`docs/_build/html/objects.inv`) and is expected to be ignored unless docs were built.
- `test/plugins/test_edit.py` (`EditCommandTest.*`) asserts that `mtime` changes after a mocked edit; on fast Linux filesystems with coarse mtime ticks under heavy `xdist` parallelism, it can occasionally flake when setup and edit occur within the same timestamp tick. Re-running `test/plugins/test_edit.py` verifies it directly.

### Formatting, Linting & Type Checking
```bash
# Format & lint
.venv/bin/ruff format --check --config=pyproject.toml beets/ beetsplug/ test/
.venv/bin/ruff check --config=pyproject.toml beets/ beetsplug/ test/

# Type checking (note strict modules in setup.cfg)
.venv/bin/mypy beets/autotag/ beets/metadata_plugins.py beets/plugins.py beetsplug/musicbrainz.py beetsplug/_utils/
```

**Strict mypy modules** (configured in `setup.cfg`):
- `beetsplug.musicbrainz`, `beetsplug.mbpseudo`, `beetsplug._utils`, `beetsplug.tidal.*`: `strict = true`
- `beets.plugins`, `beets.metadata_plugins`: `disallow_untyped_decorators = true`, `check_untyped_defs = true`
- `beets/util/functemplate.py:102` has a pre-existing upstream AST stub mismatch on Python 3.12 when mypy checks it directly.

### Benchmarking CLI Startup Note
- `.venv` installs the `docs` dev group, whose `sphinx_jinja2_compat.pth` adds ~195–205 ms to *bare* `python -c pass`. When measuring CLI startup overhead, always subtract bare `.venv/bin/python -c pass` from `.venv/bin/beet version` (or test in a clean venv without `docs`).

---

## 3. Architecture & Customizations Map

This branch carries two major sets of improvements on top of Beets 2.15.0: **performance optimizations** and **bulk-import matching quality improvements**. Preserve the invariants below when editing these modules.

### A. CLI Startup & Lazy Imports
- **`beets/ui/commands/__init__.py`**: Uses `LazySubcommand` proxies for all default commands plus module `__getattr__` fallback so command modules only import when invoked or inspected.
- **`beets/ui/commands/import_/__init__.py`**: Defers `TerminalImportSession` import until `import_files()`.
- **`beets/autotag/__init__.py`**: Lazily imports `.match` and `.source` via `__getattr__`.
  - **Invariant**: Keep `from .distance import ...` and `from .hooks import ...` eager — making `distance` lazy causes `from beets.autotag import distance` to collide with the submodule name `beets.autotag.distance` (`TypeError: 'module' object is not callable`).
- **`beets/autotag/match.py`**, **`beets/metadata_plugins.py`**, **`beetsplug/musicbrainz.py`**: Defer `numpy`, `lap`, `requests`, `unidecode`, and `MusicBrainzAPI` / `HTTPNotFoundError` imports until first use.

### B. Core Python Hot Paths, Templates & Plugin Caches
- **`beets/util/__init__.py`**:
  - `AttrDict.__init_subclass__` precomputes `_class_attrs`, `_cached_properties`, and `_has_custom_getattr`. `__getattribute__` takes a direct `dict.__getitem__` fast path when `not cls._has_custom_getattr and attr not in cls._class_attrs`.
  - **Invariant**: Keep `_has_custom_getattr` (required by `PseudoAlbumInfo.__getattr__`) and the `cached_property` `RuntimeError` wrapping (`#6558`).
  - `cached_classproperty.__get__` uses a single `try/except KeyError` lookup.
- **`beets/autotag/hooks.py`**: Replaced `deepcopy` with shallow dict copies in `correct_list_fields`, `Info.raw_data`, and `TrackInfo.merge_with_album`.
  - **Invariant**: `Info.__init__` iterates `for key, value in kwargs.items(): self[key] = value` (not `self.update(kwargs)`) so legacy singular fields (`genre`, `arranger`, etc.) trigger `Info.__setitem__`.
- **`beets/plugins.py`**: `_VersionedDict` / `_VersionedDictAttr` tracks mutations to plugin template dicts; `item_field_getters()`, `album_field_getters()`, and `template_funcs()` are cached by `(_template_cache_version, tuple(id(p) for p in _instances))`.
- **`beets/util/functemplate.py`**: Compiled `Template` stores `varnames` and `funcnames`; `evaluate_template()` skips building `_template_funcs()` when `tmpl.funcnames` is empty.
- **`beets/library/models.py`** & **`beets/dbcore/db.py`**:
  - `LibModel._fields` is computed once in `__init_subclass__`.
  - `Item._base_getters` / `Album._base_getters` use `operator.methodcaller(...)` (not bound methods!) so unit tests using `@patch("beets.library.Item.try_filesize")` continue to work.
  - `Item.__setitem__` uses O(1) `_all_mediafile_fields` / `_readonly_media_fields` frozensets instead of calling `MediaFile.fields()`.
  - `Item.destination()` LRU-caches parsed path-format queries (`_parse_path_query`).
  - `FormattedMapping` / `FormattedItemMapping` check keys lazily without materializing full key sets on every `format()` call.

### C. `dbcore` ORM, SQLite Indexes, `beet stats` & Output Buffering
- **`beets/dbcore/db.py`**:
  - `LazyDict` is a `__slots__`-based `Mapping` (replaces `UserDict`) sharing `_EMPTY_RAW`.
  - `Results` uses a `self._row_idx` cursor instead of $O(N^2)$ `self._rows.pop(0)`.
  - `Database._get_results()` avoids `GROUP BY`/subquery wrapping when no relation join exists, skips flex queries when `not rows`, queries the flex table directly on unfiltered scans, and chunks `entity_id IN (...)` in batches of 900 otherwise.
  - `Model.add()` uses single-statement `INSERT` + batched `mutate_many` for flex attrs; `Model.store()` batches flex inserts/deletes and skips fixed fields in deleted-flex cleanup.
- **`beets/dbcore/query.py`**: `PathQuery.col_clause()` uses an indexable `(path = ? OR (path >= ? AND path < ?))` range scan on case-sensitive filesystems.
- **`beets/library/models.py`** & **`beets/library/library.py`**:
  - SQLite indexes: `idx_item_path`, `idx_item_mb_trackid`, `idx_album_artist_album`, `idx_album_mb_albumid`.
  - Revision-scoped album cache (`Library._get_cached_album`) eliminates N+1 queries in `Item._cached_album`.
  - `Album.add()` checks indexed `self.items()` and inherits album fields onto any pre-existing items with `album_id == self.id` (preserves `TestWebPlugin.test_get_album_details`).
- **`beets/ui/commands/stats.py`**: Fast SQL aggregation path for `show_stats()` when `not exact`, `limit is None`, and the query compiles to a fast SQL clause.
- **`beets/ui/__init__.py`**: `print_()` flushes `sys.stdout.buffer` only when `sys.stdout.isatty()`.

### D. Importer Pipeline & `ImportState`
- **`beets/importer/tasks.py`**: `ImportTask.manipulate_files()` moves items with `with_album=False, store=False` to keep destination memotables warm, stores all items in one transaction, moves album art once, and saves the album with `album.store(inherit=False)`.
- **`beets/importer/state.py`** & **`beets/importer/session.py`**: `ImportState` uses `pickle.HIGHEST_PROTOCOL` and a stat-validated (`(mtime_ns, size)`) process-local `_STATE_CACHE`; `already_imported()` instantiates one `ImportState()` per directory check.

### E. Network, Candidate Streaming & MusicBrainz Client
- **`beets/metadata_plugins.py`**:
  - `_yield_from_plugins` streams candidates lazily: single-plugin fast path skips `ThreadPoolExecutor`; multi-plugin path streams via `queue.Queue` + `threading.Event` cancel signal.
  - `_search_api()` accepts an optional `limit: int | None = None` override.
- **`beetsplug/_utils/musicbrainz.py`**:
  - Tight `_normalize_value()` replaces recursive `@singledispatchmethod`.
  - `_default_release_includes()` dynamically omits unused `genres`, `tags`, `url-rels`, `aliases` (keeps full `RELEASE_INCLUDES` if any `mb_album_extract`/`mb_track_extract` listener is registered).
  - Bounded per-instance LRU cache (256 entries, deep-copied on hit) in `_lookup()`.
  - `LimiterTimeoutSession` uses a plain `HTTPAdapter` (no redundant `RateLimitAdapter` lock).
- **`beetsplug/_utils/requests.py`**: `RateLimitAdapter` tracks rate limits per host (`urlsplit(url).netloc`) with per-host locks while preserving `_last_request_time` backwards compatibility.
- **`beetsplug/spotify.py`**, **`beetsplug/deezer.py`**: Reuse persistent `@cached_property` `requests.Session` instances for HTTP keep-alive.

### F. Autotagger Engine & Bulk-Import Matching Quality
- **`beets/autotag/source.py`**:
  - `Source.va_likely` respects uniform non-VA `albumartist`, strips trailing `feat.`/`ft.`/`featuring` credits before counting distinct artists, and treats a `>= 60%` dominant primary artist on 3+ track albums as non-VA.
  - `infer_album_from_paths()` extracts `(artist, album, year)` from common folder layouts (`Artist - (1997) Album [FLAC]/`, `Artist/1973 - Album/CD1/`, multi-disc `CD1`+`CD2`), skipping generic dirs (`/tmp`, `Music`, `Downloads`, etc.).
- **`beets/autotag/distance.py`** & **`beets/config_default.yaml`**:
  - Pre-compiled regexes and `PreparedString` / `prepare_string` / `prepared_string_dist` (ASCII shortcut, bitmask pattern filtering, zero-distance short-circuit).
  - Low-weight hyphenated edition/version suffix pattern (` - Remastered 2011`, ` - Deluxe`, ` - Radio Edit`, etc.) and `feat`/`ft` → `featuring` replacement.
  - Cross-field `feat.` resolution (`extract_feat_guest`, `resolve_cross_field_feat_titles`) eliminates false title penalties when `(feat. X)` is in title vs artist.
  - Normalized UPC/EAN `barcode` (`weight: 1.5`) and `isrc` (`weight: 2.0`) scoring; media family synonym normalization (`WEB`/`FLAC` ↔ `Digital Media`, `LP` ↔ `12" Vinyl`); graceful year ratio when `original_year` is missing.
- **`beets/autotag/match.py`**:
  - `assign_items(items, tracks, *, incl_artist=False)` pre-extracts metadata in $O(N + M)$ and computes the float cost matrix directly without allocating $N \times M$ `Distance` objects; `_add_candidate` passes `incl_artist=info.va`, and `assign_items` includes `track_artist`, cross-field `feat.` titles, and `isrc`.
  - `_can_early_stop()` stops candidate fetching in `tag_album`/`tag_item` once a `Recommendation.strong` match with zero preferred-option penalties arrives (unless `timid`).
  - `tag_album()` falls back to `infer_album_from_paths()` when both `search_artist` and `search_name` are empty.
- **`beetsplug/musicbrainz.py`**:
  - `candidates()` fetches a wider search pool (`min(max(search_limit * 5, 25), 100)`) in 1 HTTP call, pre-ranks hits via `_rank_release_search_results()` (barcode, catno, exact track count, preferred country/media/family, disc count, year, Official status, track diff, Lucene score), and yields lazily through a multi-stage fallback cascade:
    - Stage 0: direct `barcode:` lookup (when consensus barcode has >= 8 digits)
    - Stage 1: primary wider-pool search
    - Stage 2a: cleaned album/artist fallback (strips remaster/deluxe/format/disc/feat. noise)
    - Stage 2b: VA-assumption flip
    - Stage 2c: direct `catno:` lookup (when Stage 1 returned empty)
    - Stage 2d: artist-free `release + tracks` search (when Stage 1 returned empty)
    - Stage 2e: recording-title-to-release recovery (when album tag is empty)
- **`beetsplug/fromfilename.py`**:
  - Extracts missing `album`, `artist`, `albumartist`, and `year` from parent directory names via `infer_album_from_paths()` (checking `hasattr` for mock items in unit tests).
  - **Invariant**: Do **not** add `break` after `apply_matches(d, self._log)` in the filename pattern loop — `PATTERNS` intentionally cascades (e.g. extracting `track` in an earlier pattern and `title` in a later one for `/tmp/01.m4a`).

### G. Terminal UX & Library Hygiene
- **`beets/ui/commands/import_/session.py`**:
  - `TerminalImportSession` shows a `[n/total]` header (total counted in a daemon thread started from `set_config()`, honouring incremental/resume skips), tallies choices in `log_choice()`, and prints an end-of-run summary in `run()`.
  - `StatusLine` draws a tty-only spinner while `ImportSession.lookup_status(task)` (a no-op context in core, wrapped around `task.lookup_candidates` in `stages.lookup_candidates`) is active. `choose_match`/`choose_item`/duplicate prompts run inside `status.prompt()` so the spinner never overwrites prompt output.
  - Candidate list adds `source_badge()` (`[MB]`, `[Discogs]`) and `track_count()`; confirm prompt adds `eXpand`/`uneXpand` (toggles `import.detail`) and `open in Web` (only when `data_url`). Letters `x`/`w` were chosen because `d` (edit) and `o` (mbsubmit) are taken by plugins.
  - **Invariant**: upstream tests asserting the confirm-prompt option tuple (`test/test_plugins.py`, `test/plugins/test_mbsubmit.py`) and the match header divider (`test/ui/commands/test_import.py`) were updated for these changes; keep them in sync.
  - Duplicate prompt colours the side with the higher average bitrate and prints each side's folders.
- **`beets/ui/__init__.py`**: `input_(prompt, default=...)` pre-fills editable text via readline on a tty (used by "Enter search").
- **`beets/ui/commands/import_/__init__.py`**: `--retry-skipped` re-imports paths whose latest `import.log` entry is `skip`/`duplicate-skip` and that still exist (`unresolved_skips()`).
- **`beets/importer/tasks.py`**: `albums_in_dir()` also collapses subfolders numbered `1..N` (`01. Title`, `2 - Title`) into one album when the parent has no audio and every subfolder's first track has the same non-empty album tag (`_numbered_discs_share_album`).
- **`beets/ui/commands/list.py`** / **`stats.py`**: `beet ls -t/--table` (fixed column sets, truncates to terminal width); `beet stats` prints an aligned card plus a `Formats` breakdown (one extra `GROUP BY format` query on the fast path).
- **`beets/importer/skipstore.py`** & **`beets/ui/commands/skipped.py`**: `skipped.db` (own SQLite file in the config dir, versioned JSON rows, never pickle) is written from `ImportSession.log_choice` (skips, duplicate skips; not for `-L` queries, pretend, aborts, or tasks without items) and cleaned in `mark_done`. Writes must never raise. `beet skipped` rescoring uses `propose_albums`/`propose_tracks` in `autotag/match.py`; `--accept`/`--review` run `SkippedImportSession`, which rebuilds tasks from the saved files (`produce_tasks`) and injects candidates (`inject_candidates`, called from `stages.lookup_candidates`), so everything else is the normal pipeline.
- **`beets/importer/inplace.py`** (`beet import --in-place`): own code path, not the import pipeline: no plugin stage or event, no file operation, no lookup. It fills missing tags in the DB only (reusing `beetsplug.fromfilename` helpers and `infer_album_from_paths`), sets the typed flexible attribute `unverified` (`LibModel._types`), records cover files as `artpath` in place and sets `item.mtime` so `beet update` keeps the inferred values.
  - **Invariant**: `AlbumMatch`/`TrackMatch.apply_metadata`, `apply_album_metadata`, `ImportTask.reimport_metadata` (APPLY/RETAG) and `mbsync` call `mark_verified()`/drop the flag; keep them in sync.
- **`beetsplug/doctor.py`**: `beet doctor [CHECK...]` audit, which must never write anything (DB included) without `--fix`. Fixes preview, ask, never overwrite or delete files, and `-y` never starts imports.
- **`beets/library/relocate.py`** (`beet relocate`): repoints `path`/`artpath` only. A differing title, album (unless the track MBIDs agree) or MBID rules a file out; a length difference must not, since old libraries store the matched length. Ambiguous cases are listed, never guessed.
- **`matched_length`** (flexible, DB only): the matched source's track length, set in `AlbumMatch`/`TrackMatch.apply_metadata`, and saved by `Item` when an old stored length is replaced by the audio's. `doctor lengths` depends on it.
- **`beetsplug/_utils/lookup_cache.py`** (`lookup_cache.db` in the config dir, `beet cache`): raw GET responses of MusicBrainz, Discogs and Deezer. Never cache errors, credentials or account endpoints; failures disable the cache, never an import. Commands meant to bring data up to date (`mbsync`, `missing`, `mbgenres`, ...) call `refresh_reads()`.
- **`beetsplug/_utils/mbgenres.py`** (`beet mbgenres`) and **`beetsplug/_utils/dupreview.py`** (`beet duplicates --review`): genres are never erased on a failed or empty lookup; the last copy, or a file/cover another entry uses, is never deleted.
- **`beetsplug/discogs/__init__.py`**: OAuth/client setup is lazy via `__getattr__("discogs_client")`, so non-import commands never prompt.

### H. Upstream Issue Fixes (invariants)
- **IDs**: files' `mb_*` tags only ever hold MusicBrainz UUIDs. IDs of other sources live in the database only (`beets/util/id_extractors.py`, `Item.write`/`read`, `ImportTaskFactory.read_item`); a non-MB match never replaces an existing MBID, and album-level IDs are decided once per album. Plugins needing a source's own ID use `beetsplug/_utils/source_ids.py`.
- **Dates / length**: unknown years are removed from files, never written as `0000`; `length` always comes from the audio.
- **Duplicates**: every duplicate action except skip waits for in-flight tasks (`ImportSession.wait_for_in_flight`). Paths are compared through `Library.path_spellings` (symlinks). "Remove old" keeps files when no file operation is enabled.
- **Incremental history of split directories**: with the `group_albums` option only the albums are recorded, never the directory (new albums may be added to it later), and `group_albums` skips recorded ones. The "Group albums"/"as Tracks" prompt choices record the directory too.
- **Pruning**: use `Library.prune_dirs`, which protects tracked files, not `util.prune_dirs`, for library folders.
- **Album.items()** is ordered by disc and track. `beet update` stores albums with `inherit=False`.
- **Plugin hook**: `BeetsPlugin.track_penalties(item, info)` adds match penalties; `assign_items` and `track_distance` must both apply it.
- `ui.color` defaults to `auto` (tty only).
- Never use `git stash` with several worktrees: they share one stash list.

---

## 4. Coding Conventions & Subtle Pitfalls

1. **`TrackInfo` / `AlbumInfo` optional fields**: Because `Info` inherits from `AttrDict`, accessing an omitted optional key like `track_info.isrc` or `album_info.barcode` raises `AttributeError`. Always use `.get("isrc")` / `.get("barcode")` in matching/distance code.
2. **Distance weights**: Every penalty key passed to `Distance.add*()` must have a corresponding entry under `match.distance_weights` in `beets/config_default.yaml` (and use `weights.get(key, default)` defensively in hot loops where test configs may customize weights).
3. **Ruff `RUF001` (ambiguous Unicode)**: Avoid literal en-dash (`–`) in regexes/strings; use `\u2013` / `\u2014` escapes instead.
4. **Ruff `ISC004` / `RET504` / `PT018`**: Wrap implicit multiline string concatenations inside tuples/lists in parentheses, avoid unnecessary `x = ...; return x`, and split compound `assert a and b` statements in pytest files.
5. **Regression tests**:
   - Performance & cache behavior: `test/test_performance_optimizations.py`
   - Bulk-import matching behavior: `test/test_matching_improvements.py`
   - Terminal UX, `ls --table`, `doctor`, numbered multi-disc merge: `test/test_ux_improvements.py`
   - Core autotagger & MB tests: `test/autotag/`, `test/plugins/test_musicbrainz.py`, `test/plugins/test_fromfilename.py`, `test/test_metadata_plugins.py`
