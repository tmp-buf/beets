Doctor Plugin
=============

The ``doctor`` plugin audits your library for common problems and, with
``--fix``, offers to repair them. Plain ``beet doctor`` never changes anything.

Enable it in your configuration (see :ref:`using-plugins`) and run::

    beet doctor [--fix] [-y] [--length-threshold SECONDS] [-s DIR] [CHECK...]

Checks
------

Name a check to run only that one, for example ``beet doctor lengths art``. The
default is to run all of them.

``missing``
    Items whose file does not exist, grouped by folder. If a whole drive or the
    library directory is absent, the items are reported as unavailable instead.
    Fix: :ref:`relocate <relocate-cmd>` them.
``incomplete``
    Albums with fewer tracks than their track totals announce. Report only.
``art``
    Albums without (existing) cover art. Fix: fetch it with the ``fetchart``
    plugin, if loaded.
``year``
    Albums without ``original_year``. Fix: look up the release (like
    ``mbsync``) when the album has a release ID and set the year; albums
    without an ID are skipped with a hint to re-match them.
``untracked``
    Folders below the library directory with audio files the library does not
    know. Fix: shows the ``beet import`` command; never imports by itself.
``case``
    Sibling folders that differ only by case. Fix: merge them into the folder
    holding most items. Files are moved without ever overwriting: if a file of
    the same name exists in the target, it is left in place and reported. Item
    paths and cover paths are updated, emptied folders removed, and the
    database is backed up first. On case-insensitive file systems such folders
    cannot exist and nothing happens.
``lengths``
    Tracks whose audio length differs from the matched release's by more than
    ``length_threshold`` seconds, largest difference first. Hidden tracks and
    another version of the track are likely causes. Fix: shows the exact
    ``beet import -L album_id:ID`` commands (``id:ID`` for singletons) and, in
    a terminal, offers to run them. ``-y`` never runs them.

The reference length is ``matched_length``, which is stored when a match is
applied. Items from before that have no such field; for them the stored
``length`` is used when the item was matched (it then holds the source's
length). If a read or update is about to replace a stored length that differs by
more than 2 seconds from the audio's, the old value is kept as
``matched_length``. Items that were never matched are skipped. ``matched_length``
is a duration, is not written to files, and is not shown by ``beet ls`` unless
you ask for it, for example with ``-f '$matched_length'``.

Fixing
------

``--fix`` runs the fix of each check that found something. Every fix shows what
it would do and asks first. Use ``-y``/``--yes`` to answer yes to all, except
for starting imports. Without a terminal, nothing is changed unless ``-y`` is
given. ``-s``/``--search`` adds directories where ``missing`` looks for moved
files.

Configuration
-------------

.. code-block:: yaml

    doctor:
        length_threshold: 10

``length_threshold`` (seconds, default 10) can be overridden with
``--length-threshold``.

If a difference is fine, for example because of a hidden track, set the matched
length to the file's own length and the ``lengths`` check stops reporting it::

    beet modify -W -M id:123 matched_length=37:18
