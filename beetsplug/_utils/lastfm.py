"""Shared helpers for plugins that talk to the Last.fm API."""

from __future__ import annotations

import pylast

STATUS_PRO_REQUIRED = 33  # not known to pylast
BAD_KEY_STATUSES = {
    str(pylast.STATUS_INVALID_API_KEY),
    str(pylast.STATUS_API_KEY_SUSPENDED),
    str(STATUS_PRO_REQUIRED),
}


def describe_error(exc: pylast.PyLastError) -> str:
    """Return a readable message, with advice if the API key is the problem."""
    if not isinstance(exc, pylast.WSError):
        return str(exc)

    message = f"{exc.details} (error {exc.status})"
    if str(exc.status) in BAD_KEY_STATUSES:
        message += (
            ". Set lastfm.api_key to an API key owned by a Last.fm account "
            "with a Pro subscription"
        )
    return message
