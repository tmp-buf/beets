MusicBrainz Plugin
==================

The ``musicbrainz`` plugin extends the autotagger's search capabilities to
include matches from the MusicBrainz_ database.

.. _musicbrainz: https://musicbrainz.org/

Installation
------------

To use the ``musicbrainz`` plugin, enable it in your configuration (see
:ref:`using-plugins`)

.. _musicbrainz-config:

Configuration
-------------

This plugin can be configured like other metadata source plugins as described in
:ref:`metadata-source-plugin-configuration`.

Default
~~~~~~~

.. code-block:: yaml

    musicbrainz:
        host: musicbrainz.org
        https: no
        ratelimit: 1
        ratelimit_interval: 1.0
        extra_tags: []
        genres: no
        genres_tag: genre
        genres_max: 3
        genres_min_votes: 1
        external_ids:
            discogs: no
            bandcamp: no
            spotify: no
            deezer: no
            beatport: no
            tidal: no
        data_source_mismatch_penalty: 0.5
        search_limit: 5
        aliases_as_credits: no

.. conf:: host
    :default: musicbrainz.org

    The Web server hostname (and port, optionally) that will be contacted by beets.
    You can use this to configure beets to use `your own MusicBrainz database
    <https://musicbrainz.org/doc/MusicBrainz_Server/Setup>`__ instead of the
    `main server`_.

    The server must have search indices enabled (see `Building search indexes`_).

    Example:

    .. code-block:: yaml

        musicbrainz:
            host: localhost:5000

.. conf:: https
    :default: no

    Makes the client use HTTPS instead of HTTP. This setting applies only to custom
    servers. The official MusicBrainz server always uses HTTPS.

.. conf:: ratelimit
    :default: 1

    Controls the number of Web service requests per second. This setting applies only
    to custom servers. The official MusicBrainz server enforces a rate limit of 1
    request per second.

.. conf:: ratelimit_interval
    :default: 1.0

    The time interval (in seconds) for the rate limit. Only applies to custom servers.

.. conf:: enabled
    :default: yes

    .. deprecated:: 2.4 Add ``musicbrainz`` to the ``plugins`` list instead.

.. conf:: extra_tags
    :default: []

    By default, beets will use only the album and either artist or
    the MusicBrainz Various Artists ID to query MusicBrainz. Additional
    tags, including track count, can be queried by using the ``extra_tags``
    setting.

    This setting should improve the autotagger results if the metadata with the
    given tags match the metadata returned by MusicBrainz.

    Tags supported by this setting:

    * ``alias`` (also search for release aliases matching the query)
    * ``barcode``
    * ``catalognum``
    * ``country``
    * ``label``
    * ``media``
    * ``tracks`` (number of tracks on the release)
    * ``year``

    Example:

    .. code-block:: yaml

        musicbrainz:
            extra_tags: [alias, barcode, catalognum, country, label, media, tracks, year]

.. conf:: genres
    :default: no

    Use MusicBrainz genre tags to populate (and replace if it's already set) the
    ``genre`` tag. This will make it a list of all the genres tagged for the release
    and the release-group on MusicBrainz, separated by "; " and sorted by the total
    number of votes. This applies to new imports and re-imports. To fill in the
    genres of music that is already in your library, use :ref:`mbgenres-cmd`.

.. conf:: external_ids

    **Default**

    .. code-block:: yaml

        musicbrainz:
            external_ids:
                discogs: no
                spotify: no
                bandcamp: no
                beatport: no
                deezer: no
                tidal: no

    Set any of the ``external_ids`` options to ``yes`` to enable the MusicBrainz
    importer to look for links to related metadata sources. If such a link is
    available the release ID will be extracted from the URL provided and imported to
    the beets library.

    The library fields of the corresponding :ref:`autotagger_extensions` are used to
    save the data as flexible attributes (``discogs_album_id``, ``bandcamp_album_id``, ``spotify_album_id``,
    ``beatport_album_id``, ``deezer_album_id``, ``tidal_album_id``). On re-imports
    existing data will be overwritten.

.. conf:: genres_tag
    :default: genre

    Either ``genre`` or ``tag``. Specify ``genre`` to use just musicbrainz genre and
    ``tag`` to use all user-supplied musicbrainz tags.

.. conf:: genres_max
    :default: 3

    The most genres :ref:`mbgenres-cmd` stores per album or track (``0`` for no
    limit). Imports are not affected.

.. conf:: genres_min_votes
    :default: 1

    :ref:`mbgenres-cmd` ignores genres with fewer votes than this.

.. conf:: aliases_as_credits
    :default: no

    Use the "aliases" data from MusicBrainz as the value for ``*_credit`` fields.

.. _mbgenres-cmd:

Filling in genres: ``mbgenres``
-------------------------------

::

    beet mbgenres [-fpwW] [-n N] [--min-votes N] [QUERY]

Fills in the missing ``genres`` of albums and singletons that are already in your
library, using the curated MusicBrainz genres (or user tags, see ``genres_tag``).
No API key is needed.

- Albums with a release ID take the genres of the release and its release group,
  ordered by votes, from a single request. If MusicBrainz has none, the genres of
  the album artists are used. Singletons use their recording, then their artist.
  Artists are looked up once per run.
- The genres are stored on the album and on its tracks. Tracks that already have
  genres of their own are never replaced, and an album that has genres only fills
  the tracks that lack them, without any request.
- Nothing is erased when a lookup fails or finds nothing. After five failed
  requests in a row the command stops.
- IDs of other sources (Discogs, Deezer, ...) are not MusicBrainz IDs, and such
  albums and tracks are skipped.
- Press Ctrl-C to stop: everything finished so far is already stored.
- The lookup cache is bypassed (new responses are still stored), so genres that
  were voted in since the last run are found.

Options:

- ``-f``, ``--force``: replace existing genres, too. Tracks whose genres differ
  from those of their album are still kept.
- ``-p``, ``--pretend``: show what would be set, without storing or writing
  anything. Lookups are still made.
- ``-w``, ``--write`` / ``-W``, ``--nowrite``: write the new genres to the files,
  or not. The default is the ``import.write`` setting.
- ``-n``, ``--max N``: at most N genres (default ``genres_max``).
- ``--min-votes N``: ignore genres with fewer votes (default ``genres_min_votes``).

MusicBrainz allows about one request per second, so a run takes roughly one second
per album with genres to look up. The command prints an estimate first, a line for
every album, and a summary with the number of results per source.

.. include:: ./shared_metadata_source_config.rst

.. _building search indexes: https://wiki.musicbrainz.org/History:Development/Search_server_setup

.. _limited: https://musicbrainz.org/doc/XML_Web_Service/Rate_Limiting

.. _main server: https://musicbrainz.org/
