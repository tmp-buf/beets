Command-Line Interface
======================

.. only:: man

    SYNOPSIS
    --------

    | **beet** [*args*...] *command* [*args*...]
    | **beet help** *command*

.. only:: html

    **beet** is the command-line interface to beets.

    You invoke beets by specifying a *command*, like so::

        beet COMMAND [ARGS...]

    The rest of this document describes the available
    commands. If you ever need a quick list of what's available, just
    type ``beet help`` or ``beet help COMMAND`` for help with a specific
    command.

    Beets also offers shell completion. For bash, see the `completion`_
    command; for zsh, see the accompanying `completion script`_ for the
    ``beet`` command.

Commands
--------

.. only:: html

    Here are the built-in commands available in beets:

    .. contents::
        :local:
        :depth: 1

    Also be sure to see the :ref:`global flags <global-flags>`.

.. _import-cmd:

import
~~~~~~

::

    beet import [-CMWAPRqst] [-l LOGPATH] PATH...
    beet import [options] -L QUERY

Add music to your library, attempting to get correct tags for it from
MusicBrainz.

Point the command at some music: directories, single files, or compressed
archives. The music will be copied to a configurable directory structure and
added to a library database. The command is interactive and will try to get you
to verify MusicBrainz tags that it thinks are suspect. See the :doc:`autotagging
guide </guides/tagger>` for detail on how to use the interactive tag-correction
flow.

Directories passed to the import command can contain either a single album or
many, in which case the leaf directories will be considered albums (the latter
case is true of typical Artist/Album organizations and many people's "downloads"
folders). The path can also be a single song or an archive. Beets supports
``zip`` and ``tar`` archives out of the box. To extract ``rar`` files, install
the rarfile_ package and the ``unrar`` command. To extract ``7z`` files, install
the py7zr_ package.

Optional command flags:

- By default, the command copies files to your library directory and updates the
  ID3 tags on your music. In order to move the files, instead of copying, use
  the ``-m`` (move) option. When importing an archive with ``-m``, if all files
  are imported, the archive is removed from disk. If you'd like to leave your
  music files untouched, try the ``-C`` (don't copy), ``-M`` (don't move), and
  ``-W`` (don't write tags) options. You can also disable this behavior by
  default in the configuration file (below).
- Also, you can disable the autotagging behavior entirely using ``-A`` (don't
  autotag)---then your music will be imported with its existing metadata.
- During a long tagging import, it can be useful to keep track of albums that
  weren't tagged successfully---either because they're not in the MusicBrainz
  database or because something's wrong with the files. Use the ``-l`` option to
  specify a filename to log every time you skip an album or import it "as-is" or
  an album gets skipped as a duplicate. You can later review the file manually
  or import skipped paths from the logfile automatically by using the
  ``--from-logfile LOGFILE`` argument.
- Relatedly, the ``-q`` (quiet) option can help with large imports by
  autotagging without ever bothering to ask for user input. Whenever the normal
  autotagger mode would ask for confirmation, the quiet mode performs a fallback
  action that can be configured using the ``quiet_fallback`` configuration or
  ``--quiet-fallback`` CLI option. By default it pessimistically skips the file.
  Alternatively, it can be used as is, by configuring ``asis``.
- Speaking of resuming interrupted imports, the tagger will prompt you if it
  seems like the last import of the directory was interrupted (by you or by a
  crash). If you want to skip this prompt, you can say "yes" automatically by
  providing ``-p`` or "no" using ``-P``. The resuming feature can be disabled by
  default using a configuration option (see below).
- If you want to import only the *new* stuff from a directory, use the ``-i``
  option to run an *incremental* import. With this flag, beets will keep track
  of every directory it ever imports and avoid importing them again. This is
  useful if you have an "incoming" directory that you periodically add things
  to. To get this to work correctly, you'll need to use an incremental import
  *every time* you run an import on the directory in question---including the
  first time, when no subdirectories will be skipped. So consider enabling the
  ``incremental`` configuration option.
- If you don't want to record skipped files during an *incremental* import, use
  the ``--incremental-skip-later`` flag which corresponds to the
  ``incremental_skip_later`` configuration option. Setting the flag prevents
  beets from persisting skip decisions during a non-interactive import so that a
  user can make a decision regarding previously skipped files during a
  subsequent interactive import run. To record skipped files during incremental
  import explicitly, use the ``--noincremental-skip-later`` option.
- When beets applies metadata to your music, it will retain the value of any
  existing tags that weren't overwritten, and import them into the database. You
  may prefer to only use existing metadata for finding matches, and to erase it
  completely when new metadata is applied. You can enforce this behavior with
  the ``--from-scratch`` option, or the ``from_scratch`` configuration option.
- By default, beets will proceed without asking if it finds a very close
  metadata match. To disable this and have the importer ask you every time, use
  the ``-t`` (for *timid*) option.
- The importer typically works in a whole-album-at-a-time mode. If you instead
  want to import individual, non-album tracks, use the *singleton* mode by
  supplying the ``-s`` option.
- If you have an album that's split across several directories under a common
  top directory, use the ``--flat`` option. This takes all the music files under
  the directory (recursively) and treats them as a single large album instead of
  as one album per directory. This can help with your more stubborn multi-disc
  albums.
- Similarly, if you have one directory that contains multiple albums, use the
  ``--group-albums`` option to split the files based on their metadata before
  matching them as separate albums.
- If you want to preview which files would be imported, use the ``--pretend``
  option. If set, beets will just print a list of files that it would otherwise
  import.
- If you already have a metadata backend ID that matches the items to be
  imported, you can instruct beets to restrict the search to that ID instead of
  searching for other candidates by using the ``--search-id SEARCH_ID`` option.
  Multiple IDs can be specified by simply repeating the option several times.
- You can supply ``--set field=value`` to assign ``field`` to ``value`` on
  import. Values support the same template syntax as beets' :doc:`path formats
  <pathformat>`.

  These assignments will merge with (and possibly override) the
  :ref:`set_fields` configuration dictionary. You can use the option multiple
  times on the command line, like so:

.. code-block:: sh

    beet import --set genres="Alternative Rock" --set mood="emotional"

- ``--refresh`` ignores the :ref:`lookup cache <lookup-cache>` for this run:
  metadata is fetched from the sources again (and stored fresh). Equivalent to
  ``lookup_cache.refresh: yes``.

.. _import-in-place:

Importing in place
~~~~~~~~~~~~~~~~~~

::

    beet import --in-place [--pretend] [-s] [--flat] PATH...

``--in-place`` adds a collection to the library exactly where it is, for music
that online sources barely cover. It never changes a file: nothing is moved,
copied, linked, written, retagged, deleted or pruned, no clutter is removed and
no artwork is fetched, embedded or moved. This holds whatever your
configuration says (``move``, ``write``, ``incremental``, plugins and so on).
No plugin stage runs and nothing is looked up, so there is no network access.
It never asks anything and works without a terminal.

Combining it with ``-c``, ``-m``, ``-w``, ``-a``, ``-t``, ``-L``,
``--from-scratch``, ``-g``, ``-S``, ``--set``, ``--from-logfile`` or
``--retry-skipped`` is an error. ``--pretend`` prints what would be added;
``-s`` adds every track as a singleton; ``--flat`` treats everything below a
path as one album. Files outside the library directory are fine.

**Missing tags** (``title``, ``artist``, ``track``, ``album``, ``albumartist``,
``year`` and the disc of ``CD1``/``CD2`` folders) are filled in the database
only, from file and folder names. Tags that exist always win. This does not
need the :doc:`fromfilename </plugins/fromfilename>` plugin, but follows its
rules for file names (``03. Title``, ``Artist - Title``, ``01 - Artist -
Title``) and uses the same folder layouts as the importer (``[1997] Album``,
``Artist - (1997) Album [FLAC]``, ``CD1`` and so on). Some notes:

- In ``Genre/Artist/[1997] Album/03. Title.opus`` the artist is the folder
  above the album folder. That folder is not taken as the artist when it is a
  collection (a folder with albums nested two levels or more below it, such as
  a genre) or, for an album folder without a year or ``Artist - `` prefix, when
  it is the folder you import. Those albums get no artist unless the file names
  or tags have one.
- Folders named ``Various Artists`` (``va``, ...) make a compilation: the album
  artist is ``va_name``, ``comp`` is set and ``Artist - Title`` file names give
  each track its own artist.
- Loose files in a folder that also has album folders belong to that artist and
  are added as singletons without an album.
- A tagged album artist is kept; otherwise the folder artist is used if no
  tagged artist contradicts it, then the most common track artist.

**Unverified.** Every item and album gets the flexible attribute ``unverified:
yes``. It lives in the database only, never in files::

    beet ls unverified:1
    beet ls -a unverified:1

A match from a metadata source clears it: applying a candidate in a normal
``beet import`` (for instance ``beet import -L unverified:1``) or ``beet
mbsync``. Importing as-is keeps it.

**Cover art.** A cover file in the album folder (``cover``, ``folder``,
``front``, ``art``, ``album`` or your ``art_filename``, with the extension
``jpg``, ``jpeg``, ``png`` or ``gif``) is recorded as ``artpath`` where it is.
It is never copied or touched, but later commands treat it as the album's art:
``beet move`` moves it along with the album, ``beet remove -d`` deletes it with
the files, and replacing the art later (for instance with ``fetchart --force``)
removes the old file.

**Running it again** is safe: files that the library already has (also through
symlinks) are skipped and keep all their data, so only new files are added. A
new file in the folder of an existing album joins that album. Nothing is
recorded in the incremental history, so a later normal import of the same
folder is not skipped, and since the files are in the library already, they
are replaced in place, with their ``added`` date and custom fields kept.

**Duplicates.** Without prompts there is nobody to decide, and two folders with
the same name may be different editions, so albums with the same album artist
and name as an existing album (or another one of the same run) are added as
separate entries. The summary counts and lists them.

What later commands do with such items:

- ``beet update`` leaves them alone: the stored modification time says that the
  database is current, so the inferred values are not replaced by the empty
  tags. Once a file changes, ``update`` reads it again as usual.
- ``beet write``, and ``beet modify`` or ``beet mbsync`` without ``-W``, write
  the database values to the files, which includes the inferred ones. Use
  ``-W``, or leave out ``unverified:1`` items with ``^unverified:1``, if you
  don't want that.
- ``beet move`` moves them into the library directory like any other item.
  ``beet modify``, ``beet update`` and ``beet mbsync`` only move files that
  already are inside the library directory (``-M`` prevents that), so a
  collection that you import in place from your library directory may be
  renamed by them to match your path formats.
- Files in the library directory are not treated differently by the import
  itself: they stay where they are.

Speed: reading the tags dominates, about 70 s for 3500 Opus files on a cold
cache and a few seconds when run again.

.. _py7zr: https://pypi.org/project/py7zr/

.. _rarfile: https://pypi.org/project/rarfile/

.. only:: html

    .. _reimport:

    Reimporting
    ^^^^^^^^^^^

    The ``import`` command can also be used to "reimport" music that you've
    already added to your library. This is useful when you change your mind
    about some selections you made during the initial import, or if you prefer
    to import everything "as-is" and then correct tags later.

    Just point the ``beet import`` command at a directory of files that are
    already catalogged in your library. Beets will automatically detect this
    situation and avoid duplicating any items. In this situation, the "copy
    files" option (``-c``/``-C`` on the command line or ``copy`` in the
    config file) has slightly different behavior: it causes files to be *moved*,
    rather than duplicated, if they're already in your library. (The same is
    true, of course, if ``move`` is enabled.) That is, your directory
    structure will be updated to reflect the new tags if copying is enabled; you
    never end up with two copies of the file.

    Using ``-C`` (don't copy) in combination with ``-M`` (don't move) will retag
    music while leaving the files where they are. This is useful for players/music
    servers that get confused when an item changes path and tags at the same time.
    One can later use the :ref:`move-cmd` command to move items based on their new tags.

    The ``-L`` (``--library``) flag is also useful for retagging. Instead of
    listing paths you want to import on the command line, specify a :doc:`query
    string <query>` that matches items from your library. In this case, the
    ``-s`` (singleton) flag controls whether the query matches individual items
    or full albums. If you want to retag your whole library, just supply a null
    query, which matches everything: ``beet import -L``

    Note that, if you just want to update your files' tags according to
    changes in the MusicBrainz database, the :doc:`/plugins/mbsync` is a
    better choice. Reimporting uses the full matching machinery to guess
    metadata matches; ``mbsync`` just relies on MusicBrainz IDs.

.. _skipped-cmd:

skipped
~~~~~~~

::

    beet skipped [--above N] [PATH...]
    beet skipped --accept N [-p] [-y] [PATH...]
    beet skipped --review [PATH...]
    beet skipped --scan | --refresh | --forget [-y] [PATH...]

Review the albums and tracks that :ref:`import <import-cmd>` skipped, without
looking anything up again. Whenever a task is skipped (by you, by
``quiet_fallback`` or as a duplicate), beets saves the paths, the reason, the
five best candidates with all their metadata and a fingerprint of the files
(path, size, modification time) in ``skipped.db`` next to your configuration.
Nothing is saved for aborted imports or with ``--pretend``. The file is only a
cache: delete it whenever you like, and a problem with it (corruption, a lock)
never stops an import. An entry disappears once its files are imported or no
longer exist.

Without options the command lists the skips, best match first: the score, the
reason (``no-match``, ``weak-match``, ``close-matches``, ``duplicate`` or
``user``), the current tags and the best guess with its source, the penalties
and the number of missing or unmatched tracks. Scores are calculated again
from the saved candidates with your *current* ``match`` settings, so no network
access is needed. An entry whose files changed since the skip is shown as
``stale`` and has no score. ``PATH`` arguments limit the command to skips
inside those paths.

* ``--above N``: only list skips with a best match of at least N percent.
* ``--accept N``: show every skip with a recalculated match of at least N
  percent and import them all after one confirmation (``-y`` answers it;
  without a terminal and without ``-y`` the command only prints the list;
  ``-p`` only prints). Duplicates, stale entries and matches with missing or
  unmatched tracks are never included. The best match is applied; a duplicate
  that turns up meanwhile is skipped, whatever ``duplicate_action`` says.
* ``--review``: go through the skips one by one with the usual import prompt
  (all its options work), prefilled with the saved candidates. Stale entries
  and entries without candidates are looked up as usual. Needs a terminal.
* ``--scan``: for skips in ``import.log`` that have no entry yet, look up
  candidates and save them, without importing. Progress is shown; press
  ctrl-c to stop and run it again to continue where it left off. Only
  directories can be recovered from the log, and the entry's reason is
  derived from the lookup (or ``duplicate`` for ``duplicate-skip``).
* ``--refresh``: look the saved skips up again and save the result. This also
  sets ``lookup_cache.refresh`` to true for the run, if the configuration has a
  ``lookup_cache`` section, so that a response cache is bypassed.
* ``--forget``: drop the entries (of the given paths; all, after asking,
  without paths).

``--accept`` and ``--review`` run the regular importer with the saved candidates
instead of a lookup, so duplicate checks, plugin events, ``copy``/``move``,
``write`` and the ``incremental`` history work as in any import.

.. _list-cmd:

list
~~~~

::

    beet list [-apf] [-l LIMIT] QUERY

:doc:`Queries <query>` the database for music.

Want to search for "Gronlandic Edit" by of Montreal? Try ``beet list
gronlandic``. Maybe you want to see everything released in 2009 with
"vegetables" in the title? Try ``beet list year:2009 title:vegetables``. You can
also specify the sort order. (Read more in :doc:`query`.)

You can use the ``-a`` switch to search for albums instead of individual items.
In this case, the queries you use are restricted to album-level fields: for
example, you can search for ``year:1969`` but query parts for item-level fields
like ``title:foo`` will be ignored. Remember that ``artist`` is an item-level
field; ``albumartist`` is the corresponding album field.

Use the ``-l LIMIT`` (``--limit=LIMIT``) flag when you want to cap the maximum
number of items or albums that are returned. Many other commands that accept a
query also support this option. When another command already uses ``-l`` for a
different purpose, use the long ``--limit`` form instead.

The ``-p`` option makes beets print out filenames of matched items, which might
be useful for piping into other Unix commands (such as `xargs
<https://en.wikipedia.org/wiki/Xargs>`__). Similarly, the ``-f`` option lets you
specify a specific format with which to print every album or track. This uses
the same template syntax as beets' :doc:`path formats <pathformat>`. For
example, the command ``beet ls -af '$album: $albumtotal' beatles`` prints out
the number of tracks on each Beatles album. In Unix shells, remember to enclose
the template argument in single quotes to avoid environment variable expansion.

.. _remove-cmd:

remove
~~~~~~

::

    beet remove [-adf] [-l LIMIT] QUERY

Remove music from your library.

This command uses the same :doc:`query <query>` syntax as the ``list`` command.
By default, it just removes entries from the library database; it doesn't touch
the files on disk. To actually delete the files, use the ``-d`` flag. When the
``-a`` flag is given, the command operates on albums instead of individual
tracks.

Use ``-l``/``--limit`` to cap the matched items or albums before confirmation.

When you run the ``remove`` command, it prints a list of all affected items in
the library and asks for your permission before removing them. You can then
choose to abort (type ``n``), confirm (``y``), or interactively choose some of
the items (``s``). In the latter case, the command will prompt you for every
matching item or album and invite you to type ``y`` to remove the item/album,
``n`` to keep it or ``q`` to exit and only remove the items/albums selected up
to this point.

This option lets you choose precisely which tracks/albums to remove without
spending too much time to carefully craft a query. If you do not want to be
prompted at all, use the ``-f`` option.

.. _modify-cmd:

modify
~~~~~~

::

    beet modify [-IMWay] [-f FORMAT] [-l LIMIT] QUERY [FIELD=VALUE...] [FIELD+=VALUE...] [FIELD-=VALUE...] [FIELD!...]

Change the metadata for items or albums in the database.

Supply a :doc:`query <query>` matching the things you want to change and a
series of ``field=value`` pairs. For example, ``beet modify genius of love
artist="Tom Tom Club"`` will change the artist for the track "Genius of Love."
To remove fields (which is only possible for flexible attributes), follow a
field name with an exclamation point: ``field!``.

Values can also be *templates*, using the same syntax as :doc:`path formats
<pathformat>`. For example, ``beet modify artist='$artist_sort'`` will copy the
artist sort name into the artist field for all your tracks, and ``beet modify
title='$track $title'`` will add track numbers to their title metadata.

To adjust a multi-valued field, such as ``genres``, ``remixers``, ``lyricists``,
``composers``, or ``arrangers``, separate the values with |semicolon_space|. For
example, ``beet modify genres="rock; pop"``.

For these multi-valued fields, you can also use ``+=`` to add values and ``-=``
to remove values, instead of replacing the whole field. For example, ``beet
modify genres+=Funk`` adds "Funk" to the existing genres (without duplicating it
if already present), and ``beet modify genres-=Pop`` removes "Pop" from the
list, leaving the other values untouched. These operators are only valid for
multi-valued fields.

When modifying albums with ``-a``, multi-valued fields such as ``artists``,
``genres``, ``composers`` are also supported with the same semicolon-separated
syntax.

For compatibility, ``modify`` assignments and query expressions still accept
legacy singular names such as ``genre``, ``composer``, ``lyricist``,
``remixer``, and ``arranger``, but beets will warn and translate them to the
plural multi-valued fields. Prefer the plural field names in new commands.

The ``-a`` option changes to querying album fields instead of track fields and
also enables to operate on albums in addition to the individual tracks. Without
this flag, the command will only change *track-level* data, even if all the
tracks belong to the same album. If you want to change an *album-level* field,
such as ``year`` or ``albumartist``, you'll want to use the ``-a`` flag to avoid
a confusing situation where the data for individual tracks conflicts with the
data for the whole album.

Modifications issued using ``-a`` by default cascade to individual tracks. To
prevent this behavior, use ``-I``/``--noinherit``.

Items will automatically be moved around when necessary if they're in your
library directory, but you can disable that with ``-M``. Tags will be written to
the files according to the settings you have for imports, but these can be
overridden with ``-w`` (write tags, the default) and ``-W`` (don't write tags).

When you run the ``modify`` command, it prints a list of all affected items in
the library and asks for your permission before making any changes. You can then
choose to abort the change (type ``n``), confirm (``y``), or interactively
choose some of the items (``s``). In the latter case, the command will prompt
you for every matching item or album and invite you to type ``y`` to apply the
changes, ``n`` to discard them or ``q`` to exit and apply the selected changes.
This option lets you choose precisely which data to change without spending too
much time to carefully craft a query. To skip the prompts entirely, use the
``-y`` option.

Use ``-l``/``--limit`` to cap the matched items or albums before confirmation.

.. _move-cmd:

move
~~~~

::

    beet move [-capt] [-d DIR] [-l LIMIT] QUERY

Move or copy items in your library.

This command, by default, acts as a library consolidator: items matching the
query are renamed into your library directory structure. By specifying a
destination directory with ``-d`` manually, you can move items matching a query
anywhere in your filesystem. The ``-c`` option copies files instead of moving
them. As with other commands, the ``-a`` option matches albums instead of items.
The ``-e`` flag (for "export") copies files without changing the database.

To perform a "dry run", just use the ``-p`` (for "pretend") flag. This will show
you a list of files that would be moved but won't actually change anything on
disk. The ``-t`` option sets the timid mode which will ask again before really
moving or copying the files.

Use ``-l``/``--limit`` to cap the matched items or albums before moving,
copying, or previewing changes.

.. _update-cmd:

update
~~~~~~

::

    beet update [-F] FIELD [-e] EXCLUDE_FIELD [-aMpl] QUERY

Update the library (and, by default, move files) to reflect out-of-band metadata
changes and file deletions.

This will scan all the matched files and read their tags, populating the
database with the new values. By default, files will be renamed according to
their new metadata; disable this with ``-M``. Beets will skip files if their
modification times have not changed, so any out-of-band metadata changes must
also update these for ``beet update`` to recognise that the files have been
edited.

To perform a "dry run" of an update, just use the ``-p`` (for "pretend") flag.
This will show you all the proposed changes but won't actually change anything
on disk.

Use ``-l``/``--limit`` to cap the matched items or albums before reading files
and applying updates.

By default, all the changed metadata will be populated back to the database. If
you only want certain fields to be written, specify them with the ``-F`` flags
(which can be used multiple times). Alternatively, specify fields to *not* write
with ``-e`` flags (which can be used multiple times). For the list of supported
fields, please see ``beet fields``.

When an updated track is part of an album, the album-level fields of *all*
tracks from the album are also updated. (Specifically, the command copies
album-level data from the first track on the album and applies it to the rest of
the tracks.) This means that, if album-level fields aren't identical within an
album, some changes shown by the ``update`` command may be overridden by data
from other tracks on the same album. This means that running the ``update``
command multiple times may show the same changes being applied.

If a deleted file still exists under the same name somewhere in the library,
``update`` points you to ``beet relocate``, which repoints the item instead of
forgetting it.

.. _relocate-cmd:

relocate
~~~~~~~~

::

    beet relocate [-p] [-y] [-s DIR] [QUERY]

Repoint items whose file was moved or renamed outside of beets, so that they
keep their id, ``added`` date and flexible attributes. Files are never touched,
only the database changes.

``relocate`` finds the items matching ``QUERY`` whose file is gone and looks for
audio files below the library directory (and below every ``-s``/``--search``
directory) that no item uses. A file counts as the moved one when file name,
tags (MusicBrainz track ID, title, artist, album), format, bitrate and length
agree. A stored length that differs from the file does not rule it out, because
it may be the length of the matched release; titles must be equal, so "Seed" is
never confused with "Seed (2004 Version)". A file is only assigned to one item.
If several files fit equally well, or several items want the same file, the
items are listed as ``ambiguous`` and left alone. If the album cover moved along
with the tracks, ``artpath`` is repointed too.

The command first prints what it found, grouped by old and new folder, and asks
before changing anything. ``-p``/``--pretend`` only prints; ``-y``/``--yes``
applies without asking. Without a terminal, nothing is changed unless ``-y`` is
given. Before the first change the database is copied to
``library.db-before-relocate-DATE.bak``.

If the whole library directory (or the drive an item lives on) is absent, for
example because a disk is not mounted, those items are not reported as missing
and nothing is changed.

.. _write-cmd:

write
~~~~~

::

    beet write [-pfl] [QUERY]

Write metadata from the database into files' tags.

When you make changes to the metadata stored in beets' library database (during
import or with the :ref:`modify-cmd` command, for example), you often have the
option of storing changes only in the database, leaving your files untouched.
The ``write`` command lets you later change your mind and write the contents of
the database into the files. By default, this writes the changes only if there
is a difference between the database and the tags in the file.

You can think of this command as the opposite of :ref:`update-cmd`.

The ``-p`` option previews metadata changes without actually applying them.

The ``-f`` option forces a write to the file, even if the file tags match the
database. This is useful for making sure that enabled plugins that run on write
(e.g., the Scrub and Zero plugins) are run on the file.

Use ``-l``/``--limit`` to cap the matched items before writing tags.

.. _stats-cmd:

stats
~~~~~

::

    beet stats [-el] [QUERY]

Show some statistics on your entire library (if you don't provide a :doc:`query
<query>`) or the matched items (if you do).

By default, the command calculates file sizes using their bitrate and duration.
The ``-e`` (``--exact``) option reads the exact sizes of each file (but is
slower). The exact mode also outputs the exact duration in seconds.

Use ``-l``/``--limit`` to cap the matched items before calculating statistics.

.. _cache-cmd:

cache
~~~~~

::

    beet cache [--clear [-y] [-p]] [--clear-expired [-p]]

Show or reset the :ref:`lookup cache <lookup-cache>`. Without options it prints
the file location, the configured lifetimes, the number of entries per source
(MusicBrainz, Discogs, Deezer) and kind, how many are expired, and the size.

* ``--clear`` deletes the whole cache file, also when it is corrupt. It shows
  what it would delete and asks first; ``-y`` skips the question. Without a
  terminal (a pipe or cron job) it only prints and needs ``-y``. ``-p``
  (``--pretend``) only prints.
* ``--clear-expired`` deletes only entries past their lifetime.

.. _fields-cmd:

fields
~~~~~~

::

    beet fields

Show the item and album metadata fields available for use in :doc:`query` and
:doc:`pathformat`. The listing includes any template fields provided by plugins
and any flexible attributes you've manually assigned to your items and albums.

.. _config-cmd:

config
~~~~~~

::

    beet config [-pdc]
    beet config -e

Show or edit the user configuration. This command does one of three things:

- With no options, print a YAML representation of the current user
  configuration. With the ``--default`` option, beets' default options are also
  included in the dump.
- The ``--path`` option instead shows the path to your configuration file. This
  can be combined with the ``--default`` flag to show where beets keeps its
  internal defaults.
- By default, sensitive information like passwords is removed when dumping the
  configuration. The ``--clear`` option includes this sensitive data.
- With the ``--edit`` option, beets attempts to open your config file for
  editing—or, if you gave ``-c``, the first file you passed to it. It first
  tries the ``editor`` configuration option, followed by the ``$VISUAL`` and
  ``$EDITOR`` environment variables, and then a fallback option depending on
  your platform: ``open`` on OS X, ``xdg-open`` on Unix, and direct invocation
  on Windows.

.. _global-flags:

Global Flags
------------

Beets has a few "global" flags that affect all commands. These must appear
between the executable name (``beet``) and the command---for example, ``beet -v
import ...``.

- ``-l LIBPATH``: specify the library database file to use.
- ``-d DIRECTORY``: specify the library root directory.
- ``-v``: verbose mode; prints out a deluge of debugging information. Please use
  this flag when reporting bugs. You can use it twice, as in ``-vv``, to make
  beets even more verbose.
- ``-c FILE``: read a specified YAML :doc:`configuration file <config>`. This
  configuration works as an overlay: rather than replacing your normal
  configuration options entirely, the two are merged. Any individual options set
  in this config file will override the corresponding settings in your base
  configuration. Repeat the flag to stack several overlays, each one taking
  precedence over the ones before it.
- ``-p plugins``: specify a comma-separated list of plugins to enable. If
  specified, the plugin list in your configuration is ignored. The long form of
  this argument also allows specifying no plugins, effectively disabling all
  plugins: ``--plugins=``.
- ``-P plugins``: specify a comma-separated list of plugins to disable in a
  specific beets run. This will overwrite ``-p`` if used with it. To disable all
  plugins, use ``--plugins=`` instead.

Beets also uses the ``BEETSDIR`` environment variable to look for configuration
and data.

.. _completion:

Shell Completion
----------------

Beets includes support for shell command completion. The command ``beet
completion`` prints out a bash_ 3.2 script; to enable completion put a line like
this into your ``.bashrc`` or similar file:

::

    eval "$(beet completion)"

Or, to avoid slowing down your shell startup time, you can pipe the ``beet
completion`` output to a file and source that instead.

You will also need to source the bash-completion_ script, which is probably
available via your package manager. On OS X, you can install it via Homebrew
with ``brew install bash-completion``; Homebrew will give you instructions for
sourcing the script.

.. _bash: https://www.gnu.org/software/bash/

.. _bash-completion: https://github.com/scop/bash-completion

The completion script suggests names of subcommands and (after typing ``-``)
options of the given command. If you are using a command that accepts a query,
the script will also complete field names.

::

    beet list ar[TAB]
    # artist:  artist_credit:  artist_sort:  artpath:
    beet list artp[TAB]
    beet list artpath\:

(Don't worry about the slash in front of the colon: this is a escape sequence
for the shell and won't be seen by beets.)

Completion of plugin commands only works for those plugins that were enabled
when running ``beet completion``. If you add a plugin later on you will want to
re-generate the script.

zsh
~~~

If you use zsh, take a look at the included `completion script`_. The script
should be placed in a directory that is part of your ``fpath``, and ``not``
sourced in your ``.zshrc``. Running ``echo $fpath`` will give you a list of
valid directories.

Another approach is to use zsh's bash completion compatibility. This snippet
defines some bash-specific functions to make this work without errors:

::

    autoload bashcompinit
    bashcompinit
    _get_comp_words_by_ref() { :; }
    compopt() { :; }
    _filedir() { :; }
    eval "$(beet completion)"

.. _completion script: https://github.com/beetbox/beets/blob/master/extra/_beet

.. only:: man

    See Also
    --------

    ``https://beets.readthedocs.org/``

    :manpage:`beetsconfig(5)`
